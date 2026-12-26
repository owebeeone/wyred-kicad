"""The parts of routing that need KiCad's own Python. Run by ``route.py``, never imported.

    _route_steps.py export BOARD DSN BARE
    _route_steps.py load BOARD SES OUT
    _route_steps.py repair BOARD REPORT OUT
    _route_steps.py widen BOARD OUT RULES
    _route_steps.py stitch BOARD OUT NET RULES
    _route_steps.py prune BOARD BEFORE REPORT OUT

RULES is a JSON file: the limits and classes of the neutral board file.
"""
import json
import math
import sys

import pcbnew

MM, V = pcbnew.FromMM, pcbnew.VECTOR2I
REMOVE = {"clearance", "via_dangling", "track_dangling", "hole_clearance", "shorting_items",
          "tracks_crossing", "copper_edge_clearance", "hole_to_hole", "annular_width"}


def is_via(t):
    return t.GetClass() == "PCB_VIA"


def refill(board):
    pcbnew.ZONE_FILLER(board).Fill(board.Zones())


def export(board, dsn, bare):
    """Write the router's input. Copper areas on layers with tracks are left out: the router
    would take every pad inside one as connected, and the fill does not always reach it."""
    for z in list(board.Zones()):
        if not z.GetIsRuleArea() and any(
                board.GetLayerType(layer) == pcbnew.LT_SIGNAL for layer in z.GetLayerSet().Seq()):
            board.Delete(z)
    refill(board)
    pcbnew.SaveBoard(bare, board)
    if not pcbnew.ExportSpecctraDSN(board, dsn):
        sys.exit("KiCad could not write the router's input")


def load(board, ses, out):
    """Take over the router's result. Vias the board came with are kept, each once."""
    own = [t.Duplicate() for t in board.GetTracks() if is_via(t) and t.IsLocked()]
    if not pcbnew.ImportSpecctraSES(board, ses):
        sys.exit("KiCad could not read the router's result")
    places = {(v.GetPosition().x, v.GetPosition().y) for v in own}
    for t in list(board.GetTracks()):
        if is_via(t) and any(abs(t.GetPosition().x - x) < 200 and abs(t.GetPosition().y - y) < 200
                             for x, y in places):
            board.Delete(t)
    for v in own:
        board.Add(v)
    refill(board)
    pcbnew.SaveBoard(out, board)


def repair(board, report, out):
    """Remove the tracks and vias that KiCad rejected, ready for another pass."""
    bad = []
    for v in json.load(open(report))["violations"]:
        if v["type"] in REMOVE:
            bad += [(i["pos"]["x"], i["pos"]["y"]) for i in v["items"]
                    if i["description"].startswith(("Via", "Track"))]
    gone = 0
    for t in list(board.GetTracks()):
        if t.IsLocked():
            continue
        ends = [t.GetPosition()] if is_via(t) else [t.GetStart(), t.GetEnd()]
        if any(abs(pcbnew.ToMM(p.x) - x) < 0.02 and abs(pcbnew.ToMM(p.y) - y) < 0.02
               for p in ends for x, y in bad):
            board.Delete(t)
            gone += 1
    refill(board)
    pcbnew.SaveBoard(out, board)
    print("REMOVED %d" % gone)


def width_of(rules, net):
    """The class of a signal: the one that names it, or else the usual one."""
    return next((c for c in rules["classes"] if c["nets"] != "others" and net in c["nets"]),
                next(c for c in rules["classes"] if c["nets"] == "others"))


def widen(board, out, rules):
    """Give every piece that the router drew too thin as much of its width as fits."""
    rules = json.load(open(rules))
    limits, done = rules["limits"], 0
    pads = [p for f in board.GetFootprints() for p in f.Pads()]
    tracks = list(board.GetTracks())
    outlines = [d for d in board.GetDrawings() if d.GetLayer() == pcbnew.Edge_Cuts]
    clearance = {}

    def apart(net):
        if net not in clearance:
            clearance[net] = width_of(rules, net)["clearance"]
        return clearance[net]

    def fits(t, layer):
        shape, code, own = t.GetEffectiveShape(layer), t.GetNetCode(), apart(t.GetNetname())
        for q in tracks:
            if q.GetNetCode() != code and q.IsOnLayer(layer) and shape.Collide(
                    q.GetEffectiveShape(layer), MM(max(own, apart(q.GetNetname()))) + 1000):
                return False
        for p in pads:
            if p.GetNetCode() == code and p.GetAttribute() != pcbnew.PAD_ATTRIB_NPTH:
                continue
            if p.IsOnLayer(layer) and shape.Collide(
                    p.GetEffectiveShape(layer), MM(max(own, apart(p.GetNetname()))) + 1000):
                return False
            if p.HasHole() and shape.Collide(p.GetEffectiveHoleShape(),
                                             MM(limits["hole_to_copper"]) + 1000):
                return False
        return not any(shape.Collide(d.GetEffectiveShape(), MM(limits["edge"]) + 1000)
                       for d in outlines)

    for t in tracks:
        if is_via(t):
            continue
        want, have = MM(width_of(rules, t.GetNetname())["width"]), t.GetWidth()
        if have >= want:
            continue
        layer, size = t.GetLayer(), want
        while size > have:
            t.SetWidth(size)
            if fits(t, layer):
                done += 1
                break
            size -= MM(0.025)
        else:
            t.SetWidth(have)
    refill(board)
    pcbnew.SaveBoard(out, board)
    print("WIDENED %d" % done)


def prune(board, before, report, out):
    """Take out the added vias that KiCad rejected. BEFORE is the board without them."""
    old = {(t.GetPosition().x, t.GetPosition().y)
           for t in pcbnew.LoadBoard(before).GetTracks() if is_via(t)}
    bad = [(i["pos"]["x"], i["pos"]["y"]) for v in json.load(open(report))["violations"]
           if v["severity"] == "error" for i in v["items"] if i["description"].startswith("Via")]
    gone = 0
    for t in list(board.GetTracks()):
        p = t.GetPosition()
        if is_via(t) and (p.x, p.y) not in old and any(
                abs(pcbnew.ToMM(p.x) - x) < 0.002 and abs(pcbnew.ToMM(p.y) - y) < 0.002
                for x, y in bad):
            board.Delete(t)
            gone += 1
    refill(board)
    pcbnew.SaveBoard(out, board)
    print("PRUNED %d" % gone)


def stitch(board, out, net, rules):
    """Join pieces of a poured supply with vias, wherever nothing else is near."""
    rules = json.load(open(rules))
    limits, usual = rules["limits"], width_of(rules, None)
    via, hole, small_via, small_hole = (
        MM(x) for x in (usual["via"], usual["via_hole"], limits["via"], limits["hole"]))
    clearance = MM(max([limits["clearance"]] + [c["clearance"] for c in rules["classes"]]))
    hole_gap, edge_gap = MM(limits["hole_to_copper"]), MM(max(limits["edge"], 0.25))
    refill(board)
    code = board.FindNet(net).GetNetCode()
    zones = [z for z in board.Zones() if z.GetNetCode() == code and not z.GetIsRuleArea()]
    pads = [p for f in board.GetFootprints() for p in f.Pads()]
    box, holes_apart = board.GetBoardEdgesBoundingBox(), MM(limits["hole_to_hole"])
    outer = (pcbnew.F_Cu, pcbnew.B_Cu)
    ring = [(0, 0)] + [(math.cos(a * math.pi / 4), math.sin(a * math.pi / 4)) for a in range(8)]
    added = []

    def fills(layer):
        return [z.GetFilledPolysList(layer) for z in zones if z.IsOnLayer(layer)]

    def clear(x, y, size, drill):
        """Is there room for a via here, on every layer?"""
        spot, half = V(int(x), int(y)), size // 2
        for t in board.GetTracks():
            if is_via(t):
                need = (drill + t.GetDrillValue()) // 2 + holes_apart
                if t.GetNetCode() != code:
                    need = max(need, half + t.GetWidth(pcbnew.F_Cu) // 2 + clearance,
                               half + t.GetDrillValue() // 2 + hole_gap,
                               drill // 2 + t.GetWidth(pcbnew.F_Cu) // 2 + hole_gap)
                if (t.GetPosition() - spot).EuclideanNorm() < need:
                    return False
            elif t.GetNetCode() != code and t.HitTest(
                    spot, max(half + clearance, drill // 2 + hole_gap)):
                return False
        for p in pads:                   # never in a pad: solder would run away into the hole
            apart = MM(0.1) if p.GetNetCode() == code else clearance
            if p.HitTest(spot, half + apart):
                return False
            if p.HasHole():
                need = drill // 2 + holes_apart
                if p.GetNetCode() != code or p.GetAttribute() == pcbnew.PAD_ATTRIB_NPTH:
                    need = max(need, half + hole_gap)
                if p.GetEffectiveHoleShape().Collide(spot, need + 1000):
                    return False
        edge = half + edge_gap
        return (box.GetLeft() + edge < x < box.GetRight() - edge
                and box.GetTop() + edge < y < box.GetBottom() - edge)

    def add(x, y, size, drill):
        v = pcbnew.PCB_VIA(board)
        v.SetPosition(V(int(x), int(y)))
        v.SetWidth(size)
        v.SetDrill(drill)
        v.SetNetCode(code)
        board.Add(v)
        added.append((x, y))

    def inside(polys, x, y, r):
        return all(any(q.Contains(V(int(x + r * c), int(y + r * s))) for q in polys)
                   for c, s in ring)

    top, bottom = (fills(layer) for layer in outer)
    x = box.GetLeft() + MM(0.7)
    while x < box.GetRight():
        y = box.GetTop() + MM(0.7)
        while y < box.GetBottom():
            if (all(math.hypot(x - a, y - b) > MM(2) for a, b in added)
                    and inside(top, x, y, via / 2) and inside(bottom, x, y, via / 2)
                    and clear(x, y, via, hole)):
                add(x, y, via, hole)
            y += MM(0.4)
        x += MM(0.4)
    missed = 0
    for layer in outer:
        for poly in fills(layer):
            for i in range(poly.OutlineCount()):
                o = poly.Outline(i)
                if any(is_via(t) and t.GetNetCode() == code and o.PointInside(t.GetPosition())
                       for t in board.GetTracks()) or any(
                        p.GetNetCode() == code and p.HasHole() and o.PointInside(p.GetPosition())
                        for p in pads):
                    continue
                b = o.BBox()
                spots = ((b.GetLeft() + MM(0.05) * i, b.GetTop() + MM(0.05) * j)
                         for i in range(int(b.GetWidth() / MM(0.05)) + 1)
                         for j in range(int(b.GetHeight() / MM(0.05)) + 1))
                for x, y in spots:
                    if o.PointInside(V(int(x), int(y))) and clear(x, y, small_via, small_hole):
                        add(x, y, small_via, small_hole)
                        break
                else:
                    missed += 1
    refill(board)
    pcbnew.SaveBoard(out, board)
    print("STITCHED %d, no room for %d" % (len(added), missed))


if __name__ == "__main__":
    step, source, *rest = sys.argv[1:]
    {"export": export, "load": load, "repair": repair, "stitch": stitch,
     "widen": widen, "prune": prune}[step](
        pcbnew.LoadBoard(source), *rest)
