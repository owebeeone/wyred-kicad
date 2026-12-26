#!/usr/bin/env python3
"""wyred_kicad.scene acceptance on small hand-written boards, no KiCad needed.
``python3 tests/run_scene_tests.py``; exit 0 iff all pass."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wyred_kicad import scene as sc  # noqa: E402

FAILED = []


def ok(cond: bool, what: str) -> None:
    print("%s %s" % ("ok  " if cond else "FAIL", what))
    if not cond:
        FAILED.append(what)


def near(a, b, tol=0.002) -> bool:
    return all(abs(x - y) <= tol for x, y in zip(a, b)) and len(a) == len(b)


def edge(*p) -> str:
    return '(gr_line (start %g %g) (end %g %g) (layer "Edge.Cuts"))' % p


SQUARE = edge(10, 10, 30, 10) + edge(30, 20, 30, 10) + edge(30, 20, 10, 20) \
    + edge(10, 20, 10, 10)


def fp(ref="U1", at="15 12", layer="F.Cu", pads=None, name="L:F") -> str:
    return """(footprint "%s" (layer "%s") (at %s) (property "Reference" "%s")
      (property "Value" "V") %s)""" % (name, layer, at, ref, pads or
        '(pad "1" smd rect (at 2 1) (size 1 1) (net "A"))'
        '(pad "2" smd rect (at -2 1) (size 1 1) (net "B"))')


def scene(body: str):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "t.kicad_pcb"
        path.write_text("(kicad_pcb (general (thickness 1.2)) %s)" % body)
        return sc.build_scene(path)


def refused(body: str, words: str, what: str) -> None:
    try:
        scene(body)
        ok(False, what)
    except sc.SceneError as exc:
        ok(words in str(exc), "%s (%s)" % (what, exc))


s = scene(SQUARE + fp())
part = s["components"][0]
ok(s["thickness"] == 1.2 and len(s["outline"]) == 4, "outline joined from loose lines")
ok(near(part["at"], [5, 8]), "origin is the lower left corner, y up")
ok(near(part["pads"][0]["at"], [7, 7]), "pad position, unrotated")
ok(part["pads"][0]["net"] == "A", "pad net name")
ok(part["height"] is None and part["size_source"] == "pads", "unknown height stays null")
ok(any("height" in n for n in s["notes"]), "unknown heights are noted")

part = scene(SQUARE + fp(at="15 12 90"))["components"][0]
ok(near(part["pads"][0]["at"], [6, 10]), "pad position, turned 90 degrees")
ok(scene(SQUARE + fp(layer="B.Cu"))["components"][0]["side"] == "bottom", "bottom side")
RENAMED = "(layers (0 Top signal) (31 Bottom signal))"
ok([scene(RENAMED + SQUARE + fp(layer=n))["components"][0]["side"]
    for n in ("Top", "Bottom")] == ["top", "bottom"], "renamed copper layers")

s = scene(SQUARE + fp(ref="H1", name="MountingHole:M3",
                      pads='(pad "" np_thru_hole circle (at 0 0) (size 3 3) (drill 3))'))
ok(s["holes"] == [{"id": "H1", "component": "H1", "at": [5, 8], "diameter": 3}],
   "mounting hole found")

NEW = '(gr_arc (start 28 10) (mid 29.414214 10.585786) (end 30 12) (layer "Edge.Cuts"))'
OLD = '(gr_arc (start 28 12) (end 28 10) (angle 90) (layer Edge.Cuts))'
REST = edge(10, 10, 28, 10) + edge(30, 12, 30, 20) + edge(30, 20, 10, 20) \
    + edge(10, 20, 10, 10)
new, old = scene(REST + NEW)["outline"], scene(REST + OLD)["outline"]
ok(abs(abs(sc._area(new)) - (200 - 4 + 3.14159)) < 0.03, "rounded corner has the right area")
ok(abs(abs(sc._area(new)) - abs(sc._area(old))) < 0.001, "old and new arc formats agree")

s = scene(SQUARE + '(gr_circle (center 20 15) (end 22 15) (layer "Edge.Cuts"))')
ok(len(s["cutouts"]) == 1, "a circle inside the board is a cutout")
s = scene(fp() + fp(ref="U2", at="25 12"))
ok(s["outline_source"] == "parts" and any("no outline" in n for n in s["notes"]),
   "a missing outline is replaced and says so")
s = scene(SQUARE + fp() + fp(at="25 12"))
ok([p["id"] for p in s["components"]] == ["U1", "U1_2"], "repeated names stay distinct")

refused(edge(10, 10, 30, 10) + edge(30, 10, 30, 20), "open", "open outline refused")
refused(SQUARE + SQUARE.replace("(start 1", "(start 51").replace("(end 1", "(end 51")
        .replace("(start 3", "(start 53").replace("(end 3", "(end 53"),
        "separate", "two separate boards refused")
refused("", "neither", "empty board refused")
refused(SQUARE + fp() + fp() + fp(ref="U1_2"), "collide", "name collision refused")

# --- colours
coloured = ('(setup (stackup (layer "F.SilkS" (color "White")) (layer "F.Mask" (color "Black"))'
            '(layer "B.Mask" (thickness 0.01))))')
ok(scene(coloured + SQUARE + fp())["colours"]
   == {"coating": {"top": "Black", "bottom": None}, "printing": {"top": "White", "bottom": None}},
   "the board's own colours are read, and unstated ones are None")

# --- printing
ring = [[0, 0], [4, 0], [4, 4], [0, 4], [1, 1], [3, 1], [3, 3], [1, 3]]
faces = [0, 1, 5, 0, 5, 4, 1, 2, 6, 1, 6, 5, 2, 3, 7, 2, 7, 6, 3, 0, 4, 3, 4, 7]
loops = sorted(sc._outlines(ring, faces), key=sc._area)
ok([sc._area(p) for p in loops] == [-4.0, 16.0], "a letter with a hole keeps its hole")
flipped = [k for i in range(0, len(faces), 3) for k in reversed(faces[i:i + 3])]
ok(sorted(sc._area(p) for p in sc._outlines(ring, flipped)) == [-4.0, 16.0],
   "whichever way its triangles turn")

# --- copper
zone = ('(zone (layer "F.Cu") (min_thickness 0.2) %s (filled_polygon (layer "F.Cu")'
        ' (pts (xy 12 12) (xy 16 12) (xy 16 16))))')
s = scene(SQUARE + fp() + '(segment (start 11 11) (end 13 11) (width 0.3) (layer "B.Cu"))'
          '(segment (start 11 11) (end 13 11) (width 0.3) (layer "In1.Cu"))'
          '(via (at 14 15) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu"))' + zone % "")
face = s["copper"]
ok(face["bottom"]["tracks"] == [[1.0, 9.0, 3.0, 9.0, 0.3]] and not face["top"]["tracks"],
   "a track is on its own side")
layers = '(layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" power) (2 "B.Cu" signal))'
wire = '(segment (start 11 11) (end 13 11) (width 0.3) (layer "In2.Cu"))'
inner = scene(layers + SQUARE + fp() + wire)["copper"]["inner"]
ok([(i["name"], i["z"], len(i["tracks"])) for i in inner]
   == [("In1.Cu", 0.8, 0), ("In2.Cu", 0.4, 1)], "inner layers, spaced evenly")
stack = ('(setup (stackup (layer "F.Mask" (thickness 5)) (layer "F.Cu" (thickness 0.05))'
         '(layer "d1" (thickness 0.1)) (layer "In1.Cu" (thickness 0.1)) (layer "d2"'
         '(thickness 0.6)) (layer "In2.Cu" (thickness 0.1)) (layer "d3" (thickness 0.1))'
         '(layer "B.Cu" (thickness 0.05))))')
inner = scene(layers + stack + SQUARE + fp())["copper"]["inner"]
ok([i["z"] for i in inner] == [1.02, 0.18], "inner layers at their stack-up depths")
ok(face["vias"] == [{"at": [4.0, 5.0], "diameter": 0.6, "drill": 0.3}], "via")
ok(face["top"]["areas"][0]["points"][0] == [2.0, 8.0]
   and face["top"]["areas"][0]["grow"] == 0.1, "an old fill is widened to its real edge")
ok(scene("(version 20240108)" + SQUARE + fp() + zone % "")["copper"]["top"]["areas"][0]["grow"]
   == 0 and scene(SQUARE + fp() + zone % "(filled_areas_thickness no)")
   ["copper"]["top"]["areas"][0]["grow"] == 0, "a new fill is used as it is")
s = scene('(layers (0 "Top" signal) (31 "Bottom" signal))' + SQUARE + fp(layer="Bottom", pads=
          '(pad "1" smd roundrect (at 0 0 90) (size 2 1) (layers "Bottom") (roundrect_rratio 0.25))'
          '(pad "2" thru_hole circle (at 2 0) (size 1 1) (drill 0.5) (layers "*.Cu"))')
          + '(segment (start 11 11) (end 13 11) (width 0.3) (layer "Top"))')
pads = {q["pin"]: q for q in s["components"][0]["pads"]}
ok(pads["1"]["copper"] == ["bottom"] and pads["1"]["radius"] == 0.25
   and pads["1"]["angle"] == 90, "pad shape, turn and side, with renamed layers")
ok(pads["2"]["copper"] == ["top", "bottom"] and pads["2"]["radius"] == 0.5
   and len(s["copper"]["top"]["tracks"]) == 1, "through pad is on both sides")

print("%s: %d failed" % ("FAIL" if FAILED else "PASS", len(FAILED)))
raise SystemExit(1 if FAILED else 0)
