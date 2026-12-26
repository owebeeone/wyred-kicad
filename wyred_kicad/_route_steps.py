"""The parts of routing that need KiCad's own Python. Run by ``route.py``, never imported.

    _route_steps.py export BOARD DSN BARE
    _route_steps.py load BOARD SES OUT
    _route_steps.py repair BOARD REPORT OUT
    _route_steps.py stitch BOARD OUT NET VIA HOLE SMALL_VIA SMALL_HOLE CLEARANCE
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
    assert pcbnew.ExportSpecctraDSN(board, dsn), "KiCad could not write the router's input"


def load(board, ses, out):
    assert pcbnew.ImportSpecctraSES(board, ses), "KiCad could not read the router's result"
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
        ends = [t.GetPosition()] if is_via(t) else [t.GetStart(), t.GetEnd()]
        if any(abs(pcbnew.ToMM(p.x) - x) < 0.02 and abs(pcbnew.ToMM(p.y) - y) < 0.02
               for p in ends for x, y in bad):
            board.Delete(t)
            gone += 1
    refill(board)
    pcbnew.SaveBoard(out, board)
    print("REMOVED %d" % gone)


def stitch(board, out, net, via, hole, small_via, small_hole, clearance):
    """Join pieces of a poured supply with vias, wherever nothing else is near."""
    via, hole, small_via, small_hole, clearance = (
        MM(float(x)) for x in (via, hole, small_via, small_hole, clearance))
    refill(board)
    code = board.FindNet(net).GetNetCode()
    zones = [z for z in board.Zones() if z.GetNetCode() == code and not z.GetIsRuleArea()]
    pads = [p for f in board.GetFootprints() for p in f.Pads()]
    box, holes_apart = board.GetBoardEdgesBoundingBox(), MM(0.25)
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
                    need = max(need, half + t.GetWidth(pcbnew.F_Cu) // 2 + clearance)
                if (t.GetPosition() - spot).EuclideanNorm() < need:
                    return False
            elif t.GetNetCode() != code and t.HitTest(spot, half + clearance):
                return False
        for p in pads:                   # never in a pad: solder would run away into the hole
            apart = MM(0.1) if p.GetNetCode() == code else clearance
            if p.HitTest(spot, half + apart):
                return False
            if p.HasHole() and (p.GetPosition() - spot).EuclideanNorm() < (
                    drill // 2 + max(p.GetDrillSize().x, p.GetDrillSize().y) // 2 + holes_apart):
                return False
        edge = half + MM(0.25)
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
    {"export": export, "load": load, "repair": repair, "stitch": stitch}[step](
        pcbnew.LoadBoard(source), *rest)
