"""Can the neutral layout files carry a whole finished board? Round trip and compare.

    python3 tests/run_layout_tests.py

Three real boards are read into the neutral files, written as new KiCad boards from
those files alone, and compared with the original by measures that do not use our own
code: KiCad's polygons per layer, its pads and nets, its design rule check, and the
factory files. Then boards damaged on purpose must be caught by the same comparison,
and bad input must be refused with a clear message.

Skips the board part, loudly, when KiCad is not installed.
"""

from __future__ import annotations

import collections
import copy
import csv
import json
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve()
THIRD = HERE.parents[2] / "third-party"
BOARDS = {"easyduino": THIRD / "easyduino/Raspberry Pi Pico 2040/Easyduino_RP2040.kicad_pcb",
          "watchy": THIRD / "watchy/Watchy.kicad_pcb",
          "libre-solar": THIRD / "libre-solar-mppt-2420-hc/kicad/mppt-2420-hc.kicad_pcb"}
TARGET = 0.1          # percent of a layer's area that may differ
NONE = collections.Counter()
LIMIT = 195           # KiCad's design rule check lists only about this many of one kind
SMALLEST = 0.001      # mm2: below this an area difference is rounding, not a shape
# mm2: one filled area may change by this much. KiCad's fill depends on random identifiers:
# the untouched Libre Solar board, converted twice, differs from itself by 0.0025 mm2.
FILL_NOISE = 0.005


# --- measuring, inside KiCad's own Python -------------------------------------------------

def turn_over(source, target):
    """Move every part to the other side, by KiCad's own hand, and drop the copper areas."""
    import pcbnew
    b = pcbnew.LoadBoard(source)
    for f in b.GetFootprints():
        f.Flip(f.GetPosition(), pcbnew.FLIP_DIRECTION_TOP_BOTTOM)
    for z in list(b.Zones()):
        b.Delete(z)
    assert pcbnew.SaveBoard(target, b)


def measure(ours, theirs):
    import pcbnew
    boards = [pcbnew.LoadBoard(p) for p in (ours, theirs)]
    out = {"layers": {}, "lists": {}}
    for layer in boards[0].GetEnabledLayers().Seq():
        polys = []
        for b in boards:
            s = pcbnew.SHAPE_POLY_SET()
            b.ConvertBrdLayerToPolygonalContours(layer, s)
            s.Simplify()
            polys.append(s)
        both = []
        for a, b in (polys, polys[::-1]):
            d = pcbnew.SHAPE_POLY_SET(a)
            d.BooleanSubtract(b)
            both.append(d.Area() / 1e12)
        out["layers"][pcbnew.LayerName(layer)] = [polys[0].Area() / 1e12,
                                                  polys[1].Area() / 1e12, sum(both)]

    def xy(v):
        return [v.x, v.y]

    def turn(item):
        return round(item.GetOrientationDegrees() % 360, 4)

    for i, b in enumerate(boards):
        lists = {"parts": [], "pads": [], "tracks": [], "vias": [], "holes": []}
        for f in b.GetFootprints():
            ref = f.GetReference()
            lists["parts"].append([ref, f.GetValue(), f.GetFPIDAsString(), f.GetLayerName(),
                                   xy(f.GetPosition()), turn(f), f.GetAttributes(), f.IsDNP(),
                                   f.IsLocked(), sorted((k.GetName(), k.GetText(), k.IsVisible())
                                                        for k in f.GetFields())])
            for p in f.Pads():
                lists["pads"].append([
                    ref, p.GetNumber(), p.GetNetname(), p.GetPinFunction(), p.GetPinType(),
                    xy(p.GetPosition()), turn(p), xy(p.GetSize()), xy(p.GetDrillSize()),
                    p.GetShape(), p.GetAttribute(), list(p.GetLayerSet().CuStack())])
                if p.GetDrillSize().x:
                    lists["holes"].append([xy(p.GetPosition()), xy(p.GetDrillSize()),
                                           p.GetAttribute()])
        for t in b.GetTracks():
            if t.GetClass() == "PCB_VIA":
                lists["vias"].append([t.GetNetname(), xy(t.GetPosition()),
                                      t.GetWidth(pcbnew.F_Cu), t.GetDrill()])
            else:
                lists["tracks"].append([t.GetNetname(), t.GetLayerName(), t.GetWidth(),
                                        sorted([xy(t.GetStart()), xy(t.GetEnd())])])
        rules = b.GetDesignSettings()
        lists["nets"] = [[str(n.GetNetname()), str(c.GetName()).replace(",Default", ""),
                          c.GetClearance(), c.GetTrackWidth(), c.GetViaDiameter(), c.GetViaDrill(),
                          c.GetDiffPairWidth(), c.GetDiffPairGap()]
                         for n in b.GetNetsByName().values() for c in [n.GetNetClassSlow()]]
        lists["settings"] = [[k, str(getattr(rules, k))] for k in dir(rules)
                             if k.startswith("m_") and "Dimension" not in k and isinstance(getattr(rules, k),
                                                                  (int, float, bool))]
        for name, rows in lists.items():
            out["lists"].setdefault(name, []).append(rows)
    print("MEASURED " + json.dumps(out))


if __name__ == "__main__" and sys.argv[1:2] == ["--measure"]:
    measure(*sys.argv[2:4])
    raise SystemExit(0)
if __name__ == "__main__" and sys.argv[1:2] == ["--turn-over"]:
    turn_over(*sys.argv[2:4])
    raise SystemExit(0)

sys.path.insert(0, str(HERE.parents[1]))
from wyred_kicad import layout_read as lr                                     # noqa: E402
from wyred_kicad import layout_write as lw                                    # noqa: E402
from wyred_kicad.boardbuild import find_bundled_python                        # noqa: E402
from wyred_kicad.kicad_adapter import find_kicad_cli                          # noqa: E402

FAILED = []


def ok(good, what):
    if not good:
        FAILED.append(what)
    print("%s %s" % ("PASS" if good else "FAIL", what))


# --- factory files --------------------------------------------------------------------------

def gerber(path):
    """Every flash, stroke and region with its aperture and net, in no order."""
    shapes, tools, macros, about = collections.Counter(), {}, {}, {}
    tool, here, region, mode = None, (0, 0), None, "G01"
    text = path.read_text(encoding="utf-8")
    for m in re.finditer(r"%([^%]*)%|([^*%]+)\*", text):
        extended, word = m.group(1), (m.group(2) or "").strip()
        if extended is not None:
            body = re.sub(r"\s", "", extended)
            if body.startswith("AM"):
                name, _, rest = body[2:].partition("*")
                macros[name] = rest
            elif body.startswith("ADD"):
                number, name, sizes = re.match(r"ADD(\d+)([^,*]+),?([^*]*)", body).groups()
                tools[number] = (macros.get(name, name), sizes)
            elif body.startswith("TO."):
                key, _, value = extended[3:].rstrip("*\n").partition(",")
                about[key] = value
            elif body.startswith("TD"):
                about.pop(body[3:].rstrip("*"), None) if len(body) > 3 else about.clear()
            continue
        if word.startswith(("G04", "%")):
            continue
        if word in ("G36", "G37"):
            if word == "G36":
                region = []
            elif region:
                # The same outline may start at another corner, or run the other way.
                ring = region[:-1] if region[0] == region[-1] else region
                k = ring.index(min(ring))
                a, b = ring[k:] + ring[:k], ring[k::-1] + ring[:k:-1]
                shapes["region", tuple(min(a, b)), str(sorted(about.items()))] += 1
                region = None
            continue
        if word in ("G01", "G02", "G03", "G75"):
            mode = word if word != "G75" else mode
            continue
        if re.fullmatch(r"D[1-9]\d+", word):
            tool = tools[word[1:]]
            continue
        move = re.fullmatch(r"(?:X(-?\d+))?(?:Y(-?\d+))?(?:I(-?\d+))?(?:J(-?\d+))?D0([123])", word)
        if not move:
            continue
        x, y, i, j, act = move.groups()
        to = (int(x) if x else here[0], int(y) if y else here[1])
        if region is not None:
            if act == "2" and region:
                raise ValueError("%s: a region with two outlines" % path.name)
            region.append(to)
        elif act == "3":
            shapes["flash", tool, to, str(sorted(about.items()))] += 1
        elif act == "1":
            ends = tuple(sorted((here, to))) if mode == "G01" else (here, to, i, j, mode)
            shapes["stroke", tool, ends, str(sorted(about.items()))] += 1
        here = to
    return shapes


def differ_drawn(a, b):
    """Like differ(), but a filled region may differ by rounding. KiCad's fill moves a few
    corners by some nanometres when the order of the copper changes."""
    def about(shape):
        ring = shape[1]
        area = sum(p[0] * q[1] - q[0] * p[1] for p, q in zip(ring, ring[1:] + ring[:1])) / 2e12
        xs, ys = zip(*ring)
        return [abs(area), *(v / 1e6 for v in (min(xs), min(ys), max(xs), max(ys)))]
    a, b = a - b, b - a
    left = [k for k in b.elements() if k[0] == "region"]
    count = sum(b.values()) - len(left)
    for shape in a.elements():
        twin = shape[0] == "region" and next((k for k in left if k[2] == shape[2] and all(
            abs(x - y) < limit for x, y, limit in zip(
                about(shape), about(k), (FILL_NOISE, *[SMALLEST] * 4)))), None)
        if twin:
            left.remove(twin)
        else:
            count += 1
    return count + len(left)


def drills(path):
    """Every hole: its size, plating and place."""
    sizes, holes, plated, tool = {}, collections.Counter(), "", None
    for line in path.read_text(encoding="utf-8").splitlines():
        if "TA.AperFunction" in line:
            plated = line.split("TA.AperFunction,")[1]
        elif re.match(r"T\d+C", line):
            sizes[line.split("C")[0]] = (float(line.split("C")[1]), plated)
        elif re.fullmatch(r"T\d+", line):
            tool = sizes.get(line)
        elif line.startswith("X"):
            holes[tool, line] += 1
    return holes


def run(argv):
    proc = subprocess.run(list(map(str, argv)), text=True, timeout=300,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise RuntimeError("%s: %s" % (argv[:4], (proc.stdout + proc.stderr).strip()[-400:]))
    return proc.stdout


def rule_name(v):
    """The kind of a violation. For copper that touches copper without a net, KiCad says
    "clearance" or "shorting_items" at random: changing only the identifiers in the
    original Watchy file changes how many of its nine such places get which name."""
    name = v["type"]
    if name in ("clearance", "shorting_items") and any(
            "[<no net>]" in i["description"] for i in v["items"]):
        name = "touches copper without a net"
    return "%s (%s)" % (name, v["severity"])


def job(path):
    """The factory's job file: size, layers, materials, colours, limits. Without dates."""
    def walk(value, where):
        if isinstance(value, dict):
            for k, v in value.items():
                if k == "FilesAttributes":      # empty extra layers of the user's own
                    v = [f for f in v if f["FileFunction"] != "Other,User"]
                if k not in ("CreationDate", "Path", "GUID", "ProjectId"):
                    yield from walk(v, where + "/" + k)
        elif isinstance(value, list):
            for v in value:
                yield from walk(v, where)
        else:
            yield where, str(value)
    return collections.Counter(walk(json.loads(path.read_text(encoding="utf-8")), ""))


def finish(pcb, factory=True):
    """Fill the copper areas, check the rules, and make the factory files."""
    cli, folder = find_kicad_cli(), pcb.parent / "factory"
    report = pcb.with_suffix(".drc.json")
    run([cli, "pcb", "drc", "--refill-zones", "--save-board", "--severity-all",
         "--format", "json", "-o", report, pcb])
    found = json.loads(report.read_text(encoding="utf-8"))
    counts = collections.Counter(
        rule_name(v) for v in found["violations"] + found["unconnected_items"])
    # KiCad stops after about 200 of one kind, at a place that varies from run to run.
    out = {"rules": collections.Counter({k: min(n, LIMIT) for k, n in counts.items()})}
    if factory:
        run([cli, "pcb", "export", "gerbers", "-o", str(folder) + "/", pcb])
        run([cli, "pcb", "export", "drill", "-o", str(folder) + "/", pcb])
        run([cli, "pcb", "export", "pos", "--format", "csv", "--units", "mm",
             "-o", folder / "places.csv", pcb])
        names = [p for p in sorted(folder.iterdir()) if p.suffix not in (".drl", ".csv", ".gbrjob")]
        out["gerbers"] = {p.name: gerber(p) for p in names}
        out["drills"] = sum((drills(p) for p in folder.glob("*.drl")), collections.Counter())
        out["job"] = sum((job(p) for p in folder.glob("*.gbrjob")), collections.Counter())
        out["places"] = collections.Counter(
            tuple(r) for r in csv.reader((folder / "places.csv").open(encoding="utf-8")))
    return out


def differ(a, b):
    """How many entries are in only one of two lists."""
    a, b = (collections.Counter(json.dumps(r) for r in x) if isinstance(x, list)
            else collections.Counter(x) for x in (a, b))
    return sum(((a - b) + (b - a)).values())


def measured(first, second):
    text = run([find_bundled_python(), HERE, "--measure", first, second])
    return json.loads(re.search(r"^MEASURED (.*)$", text, re.M).group(1))


def compare(first, second, factory=True, seen=None):
    """Every measure of two boards. ``seen`` saves measuring the first one again."""
    seen = seen or finish(first, factory)
    other = finish(second, factory)
    found = measured(first, second)
    out = {"layers": {}, "rules": differ(seen["rules"], other["rules"]),
           "rule_counts": [dict(seen["rules"]), dict(other["rules"])],
           "lists": {k: differ(*v) for k, v in found["lists"].items()},
           "counts": {k: len(v[0]) for k, v in found["lists"].items()}}
    for name, (a, b, off) in found["layers"].items():
        if a or b:
            out["layers"][name] = 0.0 if off < SMALLEST else 100 * off / max(a, b)
    if factory:
        names = set(seen["gerbers"]) | set(other["gerbers"])
        out["gerbers"] = {n: differ_drawn(seen["gerbers"].get(n, NONE), other["gerbers"].get(n, NONE))
                          for n in sorted(names)}
        out["gerber_counts"] = {n: sum(c.values()) for n, c in seen["gerbers"].items()}
        for k in ("drills", "places", "job"):
            out[k] = differ(seen[k], other[k])
            out["counts"][k + "_file"] = sum(seen[k].values())
    return out, seen


def write(folder, name, files):
    folder.mkdir(parents=True, exist_ok=True)
    pcb, project = lw.write_board(*files, name)
    target = folder / (name + ".kicad_pcb")
    target.write_text(pcb, encoding="utf-8")
    target.with_suffix(".kicad_pro").write_text(project, encoding="utf-8")
    return target


def round_trip(name, tmp):
    """Read, write and compare one real board. The original is hidden from the writer."""
    began, source = time.time(), BOARDS[name]
    *files, losses = lr.read_board(source)
    for kind, value in zip(("board", "layout", "footprints"), files):
        lr.write_json(tmp / ("%s.%s.json" % (name, kind)), value)
    files = [json.loads((tmp / ("%s.%s.json" % (name, k))).read_text(encoding="utf-8"))
             for k in ("board", "layout", "footprints")]
    old = tmp / name / "old"
    old.mkdir(parents=True)
    copied, _ = lr.current_copy(source, old)
    first = old / (name + ".kicad_pcb")
    copied.rename(first)
    copied.with_suffix(".kicad_pro").rename(first.with_suffix(".kicad_pro"))
    second = write(tmp / name / "new", name, files)
    result, seen = compare(first, second)
    # Reading our own board again must give the same files.
    again = lr.read_board(second)[:3]
    result.update(files=files, losses=losses, seen=seen, first=first, again=again,
                  seconds=time.time() - began)
    return result


# --- damage that must be found ----------------------------------------------------------------

def _pad_of(files, number="1"):
    """The first part with a net on this pad, and that pad's record."""
    for part in files[1]["parts"]:
        if "net" in part["pins"].get(number, {}):
            shape = files[2]["footprints"][part["footprint"]]
            return part, next(p for p in shape["pads"] if p["number"] == number)
    raise AssertionError("no such pad")


def move_track(files):
    track = next(t for t in files[1]["tracks"] if t["layer"] == "top" and
                 not isinstance(t["points"][1], dict))
    track["points"] = [[x + 0.05, y] for x, y in track["points"]]


def lose_via(files):
    files[1]["vias"].pop()


def wrong_net(files):
    part, _ = _pad_of(files)
    now = part["pins"]["1"]["net"]
    part["pins"]["1"]["net"] = next(p["net"] for q in files[1]["parts"]
                                    for p in q["pins"].values() if p.get("net", now) != now)


def resize_pad(files):
    _pad_of(files)[1]["size"][0] += 0.02


def turn_text(files):
    files[1]["texts"][0]["angle"] += 1


def shift_part(files):
    files[1]["parts"][3]["at"][0] += 0.001


def other_material(files):
    next(e for e in files[0]["layers"] if e["kind"] == "dielectric")["material"] = "FR408"


def other_limit(files):
    files[0]["limits"]["hole_to_hole"] += 0.01


# what must notice each: names of measures, "list:" from KiCad's objects
DAMAGE = [(move_track, ("list:tracks", "gerbers")), (lose_via, ("list:vias", "drills", "gerbers")),
          (wrong_net, ("list:pads", "gerbers", "rules")), (resize_pad, ("list:pads", "gerbers")),
          (turn_text, ("gerbers",)), (shift_part, ("list:parts", "places", "gerbers")),
          (other_material, ("job",)), (other_limit, ("list:settings",))]


def noticed(result, known=()):
    """The measures that found a difference."""
    out = {"list:" + k for k, n in result["lists"].items() if n}
    out |= {k for k in ("rules", "drills", "places", "job") if result.get(k)}
    if any(v >= TARGET for k, v in result["layers"].items() if k not in known):
        out.add("layers")
    if any(n for k, n in result["gerbers"].items()
           if not any(k.endswith("-%s.gbr" % w.replace(".", "_")) for w in known)):
        out.add("gerbers")
    return out


def damaged(trip, name, what, tmp):
    files = copy.deepcopy(trip["files"])
    what(files)
    return compare(trip["first"], write(tmp / what.__name__, name, files), seen=trip["seen"])[0]


def turned_over(name, trip, tmp):
    """Every part on the other side: our rule for the bottom against KiCad's own Flip."""
    folder = tmp / "flip" / name
    folder.mkdir(parents=True)
    theirs = folder / "theirs.kicad_pcb"
    run([find_bundled_python(), HERE, "--turn-over", trip["first"], theirs])
    files = copy.deepcopy(trip["files"])
    files[1]["areas"], files[1]["keepouts"] = [], []
    for part in files[1]["parts"]:
        part["side"] = "bottom" if part["side"] == "top" else "top"
        part["angle"] = -part["angle"]
    return measured(theirs, write(folder / "ours", name, files))


# --- a board with what the three real ones lack ---------------------------------------------------

def small_board():
    """Everything the format can say that no real board here uses. Written by hand."""
    at = {"angle": 0.0, "size": [1.0, 0.6], "copper": ["front"], "mask": ["front"]}
    pads = [
        dict(at, number="1", at=[-2.0, 1.0], shape="custom", anchor="rect", kind="smd", polygons=[
            [[0.0, 0.0], [1.0, 0.0], {"through": [0.853553, 0.353553], "to": [0.5, 0.5]}]]),
        dict(at, number="2", at=[0.0, 1.0], shape="chamfer", kind="smd", corner_ratio=0.1,
             chamfer={"ratio": 0.2, "corners": ["bottom_left", "top_left"]}),
        dict(at, number="3", at=[2.0, 1.0], shape="trapezoid", kind="smd", delta=[0.0, 0.2]),
        dict(at, number="4", at=[-2.0, -1.0], shape="rect", kind="smd", purpose="contact"),
        dict(at, number="5", at=[0.0, -1.0], shape="oval", kind="edge", angle=30.0,
             size=[1.6, 1.0], copper=["front", "back", "inner"], mask=["front", "back"],
             drill={"shape": "slot", "size": [0.8, 0.4], "offset": [0.1, 0.05]},
             unused_rings="ends_only", plane="relief_through_only", relief_angle=45.0),
        dict(at, number="", at=[2.0, -1.0], shape="circle", kind="hole", size=[1.0, 1.0],
             copper=["front", "back", "inner"], mask=["front", "back"],
             drill={"shape": "round", "size": [1.0, 1.0], "offset": [0.0, 0.0]})]
    shape = {"library": "test:odd", "pads": pads, "mount": "smd", "drawings": [
        {"kind": "text", "layer": "front_print", "text": "L {reference}", "at": [0.5, 2.0],
         "angle": 20.0, "size": [0.8, 1.0], "width": 0.15, "align": ["left", "top"]},
        {"kind": "arc", "layer": "back_print", "start": [-1.0, 0.0], "mid": [0.0, 1.0],
         "end": [1.0, 0.0], "width": 0.1, "style": "dash"}]}
    part = {"footprint": "odd", "value": "", "fixed": True, "fields": {"Maker": 'A "b" \\ c'},
            "pins": {n: {"net": net} for n, net in zip("12345", ("A", "B", "A", "B", "GND"))},
            "marks": [{"text": "{field:Maker}", "layer": "front_print", "at": [0.0, 0.0],
                       "angle": 0.0, "size": [1.0, 1.0], "width": 0.1, "upright": True}]}
    limits = {k: 0.1 for k in lr.LIMITS}
    limits.update(spokes=2, curve_error=0.005)
    sizes = {k: 0.3 for k in lr.CLASS_KEYS}
    copper = [e for i, n in enumerate(("top", "In1", "In2", "bottom"), 1) for e in (
        {"name": n, "kind": "copper", "use": "power" if n == "In1" else "signal", "copper_mm": 0.03,
         "title": "Sheet %d" % i},
        {"name": "d%d" % i, "kind": "dielectric", "make": "core", "material": "FR4", "mm": 0.2,
         "epsilon_r": 4.2, "loss_tangent": 0.01})]
    board = {
        "format": lr.BOARD_FORMAT, "thickness": 0.8, "sheet": {"size": "A4", "origin": [50.0, 90.0]},
        "outline": {"points": [[0, 0], [30, 0], [30, 20], [0, 20]], "corner": 2, "line": 0.1,
                    "cutouts": [{"centre": [15.0, 17.0], "radius": 1.0}]},
        "layers": [{"name": "top_print", "kind": "print", "colour": "White"},
                   {"name": "top_mask", "kind": "mask", "mm": 0.02, "colour": "Black"},
                   *copper[:-1], {"name": "bottom_mask", "kind": "mask", "mm": 0.02}],
        "finish": {"copper": "ENIG", "impedance_controlled": True, "edge_plated": True},
        "mask": {"margin": 0.05, "min_web": 0.1, "bridges_in_footprints": False},
        "paste": {"margin": -0.02, "ratio": -0.05},
        "vias": {"covered": ["top"], "coated": [], "plugged": [], "capped": False, "filled": True},
        "limits": limits, "checks": {"silk_overlap": "ignore"}, "areas_round_outward": False,
        "classes": [dict(sizes, name="Default", nets="others"), dict(sizes, name="P", nets=["GND"])],
        "pairs": []}
    area = {"net": "GND", "priority": 2, "clearance": 0.2, "min_width": 0.2, "relief_gap": 0.2,
            "relief_width": 0.3, "layers": ["top", "In2"], "connect": "relief_through_only",
            "points": [[1.0, 1.0], [29.0, 1.0], [29.0, 9.0]], "islands": {"remove_below_mm2": 2.0},
            "corners": {"shape": "cut", "size": 0.5}, "name": "low", "fixed": True}
    layout = {
        "format": lr.LAYOUT_FORMAT, "inputs": {}, "made_by": {}, "drawings": [],
        "parts": [dict(part, role="a", designator="U1", side="top", at=[7.0, 10.0], angle=30.0,
                       fitted=False, in_parts_list=False),
                  dict(part, role="b", designator="U2", side="bottom", at=[20.0, 10.0], angle=-70.0,
                       fitted=True, in_placement_file=False)],
        "texts": [{"text": "über\n50 Ω", "layer": "top_print", "at": [15.0, 3.0], "angle": 0.0,
                   "size": [1.0, 1.0], "width": 0.1, "knockout": True, "bold": True}],
        "tracks": [{"net": "A", "layer": "In1", "width": 0.2, "points": [
            [3.0, 4.0], [5.0, 4.0], {"through": [5.707107, 4.292893], "to": [6.0, 5.0]}]}],
        "vias": [{"net": "GND", "at": [10.0, 5.0], "diameter": 0.4, "drill": 0.2, "kind": "blind",
                  "layers": ["top", "In1"], "fixed": True, "finish": {"covered": []}}],
        "areas": [area],
        "keepouts": [{"layers": ["bottom"], "points": [[1.0, 12.0], [4.0, 12.0], [4.0, 15.0]],
                      "bars": ["tracks", "parts"]}]}
    return [board, layout, {"format": lr.FOOTPRINTS_FORMAT, "footprints": {"odd": shape}}]


def small_board_test(tmp):
    files = small_board()
    *again, losses = lr.read_board(write(tmp / "small", "small", files))
    want = copy.deepcopy(files)
    want[0]["outline"].pop("corner")             # comes back as the arcs it stands for
    corners = again[0]["outline"].pop("points")
    want[0]["outline"].pop("points")
    ok(len(corners) == 8 and {"through": [0.585786, 0.585786], "to": [2.0, 0.0]} in corners
       or {"through": [0.585786, 0.585786], "to": [0.0, 2.0]} in corners, "corner rounds the outline")
    first, second = want[1]["tracks"][0]["points"][:2], want[1]["tracks"][0]["points"][1:]
    want[1]["tracks"] = [dict(want[1]["tracks"][0], points=p) for p in (first, second)]
    for part in want[1]["parts"]:
        # The board file has no roles, so the reader makes them from the designators.
        part.update(footprint="test:odd", role=part["designator"].lower())
    want[2]["footprints"] = {"test:odd": want[2]["footprints"].pop("odd")}
    for board in (want[0], again[0]):
        board["checks"] = board["checks"]["silk_overlap"]
    for lay in (want[1], again[1]):
        lay.pop("inputs"), lay.pop("made_by")
        lay["tracks"].sort(key=lr._order)
    for shape in (want[2], again[2]):
        for group in shape["footprints"]["test:odd"].values():
            if isinstance(group, list):
                group.sort(key=lr._order)
    for name, a, b in zip(("board", "layout", "footprints"), want, again):
        off = [k for k in set(a) | set(b) if not lr._same(a.get(k), b.get(k))]
        ok(not off, "words that no real board uses come back: %s%s" % (name, "".join(
            "\n     %s\n  -> %s" % (a.get(k), b.get(k)) for k in off)))
    ok(not [k for k, v in losses.items() if v["reason"] is None], "nothing in it is left out")


# --- bad input -------------------------------------------------------------------------------------

def refusals():
    """Each bad file must be refused, and the message must say what and where."""
    def put(*path):
        *way, last, value = path

        def change(files):
            spot = files
            for step in way:
                spot = spot[step]
            if value is None:
                del spot[last]
            else:
                spot[last] = value
        return change

    odd = (2, "footprints", "odd")
    cases = [
        (put(1, "tracks", 0, "widht", 0.2), "track 0", "unknown word 'widht'", "'width'"),
        (put(1, "tracks", 0, "width", None), "track 0", "missing width"),
        (put(1, "tracks", 0, "width", "0.2"), "track 0", "expected a number"),
        (put(1, "tracks", 0, "layer", "In7"), "track 0", "no copper layer named 'In7'"),
        (put(1, "tracks", 0, "net", "GDN"), "track 0", "no net named 'GDN'", "'GND'"),
        (put(1, "tracks", 0, "points", [[0, 0]]), "track 0", "at least 2 points"),
        (put(1, "vias", 0, "net", "X"), "via 0", "no net named 'X'"),
        (put(1, "vias", 0, "drill", 0.5), "via 0", "as large as the via"),
        (put(1, "areas", 0, "clearance", None), "area 0", "missing clearance"),
        (put(1, "areas", 0, "islands", "some"), "area 0", "islands", "'some'"),
        (put(1, "keepouts", 0, "bars", ["track"]), "keepout 0", "'track'", "'tracks'"),
        (put(1, "parts", 0, "footprint", "odb"), "part 'a'", "no footprint named 'odb'", "'odd'"),
        (put(1, "parts", 0, "pins", "9", {"net": "A"}), "part 'a'", "no pad named '9'"),
        (put(1, "parts", 0, "side", "front"), "part 'a'", "no side named 'front'"),
        (put(1, "parts", 1, "role", "a"), "part 1", "used twice"),
        (put(1, "parts", 0, "marks", 0, "text", "U1"), "part 'a' mark 0", "{reference}"),
        (put(1, "texts", 0, "layer", "silk"), "text 0", "no layer named 'silk'"),
        (put(*odd, "pads", 0, "kind", "smt"), "footprint 'odd' pad 0", "'smt'", "'smd'"),
        (put(*odd, "pads", 1, "chamfer", None), "pad 1", "missing chamfer"),
        (put(*odd, "pads", 4, "drill", None), "pad 4", "missing drill"),
        (put(0, "limits", "track", None), "board limits", "missing track"),
        (put(0, "format", "wyred.board/9"), "board", "wyred.board/9"),
        (put(0, "outline", "corner", 11), "outline", "does not fit"),
        (put(0, "outline", "line", None), "outline", "missing line"),
        (put(0, "layers", 1, "kind", "cooper"), "board layer 'top_mask'", "'cooper'", "'copper'"),
        (put(0, "classes", 1, "nets", ["GND", "Q"]), "class 'P'", "no net named 'Q'"),
        (put(0, "pairs", [{"nets": ["A", "B"], "width": 0.3, "gap": 0.3}]), "pair 0", "+/-"),
        (put(0, "pairs", [{"nets": ["A", "B"], "width": 0.1, "gap": 0.3}]), "pair 0", "per class"),
        (put(1, "colour", "red"), "layout", "unknown word 'colour'"),
        (put(1, "parts", 0, []), "part 0", "expected an object"),
    ]
    good = small_board()
    ok(lw.write_board(*good, "x") == lw.write_board(*copy.deepcopy(good), "x"), "the good file is accepted")
    for change, *words in cases:
        files = small_board()
        change(files)
        try:
            lw.write_board(*files, "x")
            said = "accepted"
        except lw.LayoutError as exc:
            said = str(exc)
        ok(all(w in said for w in words), "refused: " + said)


def reader_refusals(tmp):
    """Content the reader does not know must stop it, not vanish."""
    pcb = write(tmp / "odd", "odd", small_board())
    text = pcb.read_text(encoding="utf-8")
    curve = ('(gr_curve (pts (xy 60 80) (xy 61 81) (xy 62 81) (xy 63 80)) (stroke (width 0.1) '
             '(type solid)) (layer "F.SilkS"))')
    pcb.write_text(text.replace("(embedded_fonts no)", curve + "(embedded_fonts no)"), encoding="utf-8")
    proc = subprocess.run([sys.executable, "-m", "wyred_kicad.layout_read", str(pcb), "--out",
                           str(tmp / "odd/out")], cwd=HERE.parents[1], text=True, capture_output=True)
    ok(proc.returncode == 1 and "board/gr_curve" in proc.stderr
       and not (tmp / "odd/out").exists(), "unknown content stops the reader: " + proc.stderr.strip())
    open_edge = re.sub(r"\(gr_line .*?\n", "\n", text, count=1)
    pcb.write_text(open_edge, encoding="utf-8")
    try:
        lr.read_board(pcb)
        said = "accepted"
    except lr.LayoutReadError as exc:
        said = str(exc)
    ok("outline is open" in said, "refused: " + said)


def same_bytes(tmp, name):
    """The command line, twice, with another hash seed each time."""
    texts = []
    for seed in "12":
        out = tmp / ("bytes" + seed)
        subprocess.run([sys.executable, "-m", "wyred_kicad.layout_write", str(tmp / name), "--out",
                        str(out), "--no-fill"], cwd=HERE.parents[1], check=True, capture_output=True,
                       env={"PYTHONHASHSEED": seed, "PATH": ""})
        texts.append([(out / (name + e)).read_bytes() for e in (".kicad_pcb", ".kicad_pro")])
    ok(texts[0] == texts[1] and texts[0][0], "%s: the same input gives the same bytes" % name)


# Named losses: layers where a difference is expected, with the reason.
KNOWN = {"easyduino": {"User.Drawings": "board/dimension"}}


def show(name, trip):
    known = KNOWN.get(name, {})
    print("--- %s: %.0f s, %s" % (name, trip["seconds"], ", ".join(
        "%d %s" % (n, k) for k, n in trip["counts"].items())))
    for layer, off in trip["layers"].items():
        print("    %-15s %9.5f %%  %s" % (layer, off, "known: " + known[layer]
                                          if layer in known else ""))
    print("    rules, original: %s" % trip["rule_counts"][0])
    print("    rules, rebuilt:  %s" % trip["rule_counts"][1])


def main():
    began = time.time()
    refusals()
    if not find_kicad_cli() or not find_bundled_python():
        print("SKIPPED: KiCad was not found, so no board was compared")
        return
    with tempfile.TemporaryDirectory(prefix="wyred-layout-test.") as folder, \
            ThreadPoolExecutor(4) as pool:
        tmp = Path(folder)
        small = [pool.submit(small_board_test, tmp), pool.submit(reader_refusals, tmp)]
        trips = dict(zip(BOARDS, pool.map(lambda n: round_trip(n, tmp), BOARDS)))
        for job_ in small:
            job_.result()
        flips = {n: pool.submit(turned_over, n, trips[n], tmp) for n in BOARDS}
        harm = [(what, must, pool.submit(damaged, trips["watchy"], "watchy", what, tmp))
                for what, must in DAMAGE]
        for name, trip in trips.items():
            show(name, trip)
            known = KNOWN.get(name, {})
            wrong = noticed(trip, known)
            ok(not wrong, "%s: every measure agrees%s" % (name, wrong or ""))
            ok(all(trip["layers"][k] > TARGET and why in trip["losses"]
                   for k, why in known.items()), "%s: known losses are reported" % name)
            ok(not [k for k, v in trip["losses"].items() if v["reason"] is None],
               "%s: nothing is left out without a reason" % name)
            a, b = trip["files"], trip["again"]
            b[1]["inputs"] = a[1]["inputs"]
            off = ["%s.%s" % (kind, k) for kind, x, y in zip(("board", "layout", "footprints"), a, b)
                   for k in x if not lr._same(x[k], y.get(k))]
            ok(not off, "%s: reading the new board gives the same files %s" % (name, off or ""))
            same_bytes(tmp, name)
        for name, flip in flips.items():
            found = flip.result()
            off = {k: round(100 * d / max(a, b), 3) for k, (a, b, d) in found["layers"].items()
                   if d >= SMALLEST and 100 * d / max(a, b) >= TARGET}
            pads = differ(*found["lists"]["pads"])
            off = {k: v for k, v in off.items() if k not in KNOWN.get(name, {})}
            ok(not off and not pads, "%s: all parts turned over, as KiCad does it %s %s"
               % (name, off or "", pads or ""))
        for what, must, done in harm:
            found = noticed(done.result())
            ok(set(must) <= found, "damage %s is caught by %s" % (what.__name__, ", ".join(sorted(found))))
    print("%.0f s" % (time.time() - began))


if __name__ == "__main__":
    main()
    print("%s: %d failed" % ("FAIL" if FAILED else "PASS", len(FAILED)))
    raise SystemExit(1 if FAILED else 0)
