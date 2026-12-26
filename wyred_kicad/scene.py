"""Board geometry as a plain file: ``.kicad_pcb`` -> ``<stem>.scene.json``.

    python3 -m wyred_kicad.scene BOARD.kicad_pcb --out DIR [--no-models]

Works on any KiCad board, old or new format. ``wyred-3d`` reads the scene and
builds the AnchorSCAD model from it, so nothing outside this package needs to
understand KiCad files.

Coordinates are millimetres with x right, y UP and z up. The origin is the lower
left corner of the outline, on the BOTTOM face; the top face is at ``thickness``.
Angles are counter-clockwise degrees seen from above.

What a size is based on is always recorded, never implied:

  ``outline_source``  "board", or "parts" when the board has no outline and a
                      rectangle round its parts stands in for one.
  ``size_source``     "3d model", else the best drawn hint: "fab outline",
                      "courtyard" or "pads". Only a 3D model gives a height, so
                      otherwise ``height`` is null.

``height`` is measured outward from the face a component sits on, ``reach`` the other
way (pins and tabs), and ``through`` is how far that passes the opposite face.

Pure stdlib. Component sizes need ``kicad-cli``; without it every height is null
and ``notes`` says so.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import statistics
import struct
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from wyred_kicad.kicad_adapter import find_kicad_cli
from wyred_kicad.pcb_extract import _footprint_fields, parse_sexpr

FORMAT = "wyred.board-scene/2"
CHORD_ERROR = 0.01      # mm, when an arc becomes points
JOIN = 0.05             # mm, largest gap closed between outline segments
MOUNTING_DRILL = 2.0    # mm, smallest hole treated as a mounting hole
#: Variables that older KiCad versions used for the installed 3D models.
MODEL_VARS = ("KISYS3DMOD",) + tuple("KICAD%d_3DMODEL_DIR" % v for v in range(6, 11))

Point = Tuple[float, float]
Box = List[List[float]]     # [[x0, y0, z0], [x1, y1, z1]]


class SceneError(Exception):
    """The board cannot be described without guessing."""


# --- small geometry ---------------------------------------------------------

def _turn(p: Sequence[float], degrees: float) -> Point:
    """Rotate counter-clockwise, y up."""
    a = math.radians(degrees)
    return (p[0] * math.cos(a) - p[1] * math.sin(a),
            p[0] * math.sin(a) + p[1] * math.cos(a))


def _arc(centre: Point, start: Point, sweep: float) -> List[Point]:
    r = math.dist(centre, start)
    a0 = math.atan2(start[1] - centre[1], start[0] - centre[0])
    step = 2 * math.acos(max(0.0, 1 - CHORD_ERROR / r)) if r > CHORD_ERROR else 1.0
    n = max(2, math.ceil(abs(sweep) / step))
    return [(centre[0] + r * math.cos(a0 + sweep * i / n),
             centre[1] + r * math.sin(a0 + sweep * i / n)) for i in range(n + 1)]


def _arc_through(a: Point, m: Point, b: Point) -> List[Point]:
    d = 2 * (a[0] * (m[1] - b[1]) + m[0] * (b[1] - a[1]) + b[0] * (a[1] - m[1]))
    if abs(d) < 1e-9:
        return [a, b]
    s = [p[0] ** 2 + p[1] ** 2 for p in (a, m, b)]
    c = ((s[0] * (m[1] - b[1]) + s[1] * (b[1] - a[1]) + s[2] * (a[1] - m[1])) / d,
         (s[0] * (b[0] - m[0]) + s[1] * (a[0] - b[0]) + s[2] * (m[0] - a[0])) / d)
    angle = [math.atan2(p[1] - c[1], p[0] - c[0]) for p in (a, m, b)]
    sweep = (angle[2] - angle[0]) % (2 * math.pi)
    if (angle[1] - angle[0]) % (2 * math.pi) > sweep:
        sweep -= 2 * math.pi
    return _arc(c, a, sweep)[:-1] + [b]


def _area(loop: Sequence[Point]) -> float:
    return sum(p[0] * q[1] - q[0] * p[1]
               for p, q in zip(loop, list(loop[1:]) + [loop[0]])) / 2


def _inside(p: Point, loop: Sequence[Point]) -> bool:
    hit = False
    for a, b in zip(loop, list(loop[1:]) + [loop[0]]):
        if (a[1] > p[1]) != (b[1] > p[1]):
            if p[0] < a[0] + (p[1] - a[1]) * (b[0] - a[0]) / (b[1] - a[1]):
                hit = not hit
    return hit


def _bounds(points: Iterable[Sequence[float]]) -> List[List[float]]:
    columns = list(zip(*points))
    return [[min(c) for c in columns], [max(c) for c in columns]]


def _round(value: Any) -> Any:
    if isinstance(value, float):
        return round(value, 4) + 0.0
    if isinstance(value, (list, tuple)):
        return [_round(v) for v in value]
    if isinstance(value, dict):
        return {k: _round(v) for k, v in value.items()}
    return value


# --- KiCad forms --------------------------------------------------------------

def _sub(form: Any, head: str) -> Optional[List[Any]]:
    return next((c for c in form if isinstance(c, list) and c and c[0] == head), None)


def _xy(form: Any, head: str) -> Point:
    """A KiCad point with y turned to point up."""
    v = _sub(form, head)
    if v is None:
        raise SceneError("%s has no %s" % (form[0], head))
    return float(v[1]), -float(v[2])


def _layers(form: Any) -> List[str]:
    return [str(x) for h in ("layer", "layers") for x in (_sub(form, h) or [])[1:]]


def _bottom_copper(board: Any) -> List[str]:
    """Names of the bottom copper layer. Older boards could rename it, keeping id 31."""
    named = [str(x[1]) for x in (_sub(board, "layers") or [])[1:]
             if isinstance(x, list) and len(x) > 2 and str(x[0]) == "31"
             and x[2] in ("signal", "power", "mixed", "jumper")]
    return ["B.Cu"] + named


def _sides(board: Any) -> Dict[str, str]:
    """Outer copper layer name -> side. Older boards could rename both."""
    named = [str(x[1]) for x in (_sub(board, "layers") or [])[1:]
             if isinstance(x, list) and len(x) > 2 and str(x[0]) == "0"
             and x[2] in ("signal", "power", "mixed", "jumper")]
    return {**{n: "top" for n in ["F.Cu", *named]},
            **{n: "bottom" for n in _bottom_copper(board)}}


def _colours(board: Any) -> Dict[str, Dict[str, Any]]:
    """Coating and lettering colours the board asks for, as KiCad names or "#rrggbb".

    A colour the board does not state is None.
    """
    out: Dict[str, Dict[str, Any]] = {"coating": {"top": None, "bottom": None},
                                      "printing": {"top": None, "bottom": None}}
    for layer in (_sub(_sub(board, "setup") or [], "stackup") or [])[1:]:
        if not isinstance(layer, list) or layer[0] != "layer":
            continue
        face, _, kind = str(layer[1]).partition(".")
        what = {"Mask": "coating", "SilkS": "printing"}.get(kind)
        colour = _sub(layer, "color")
        if what and colour and face in ("F", "B"):
            out[what]["top" if face == "F" else "bottom"] = str(colour[1])
    return out


def _inner_layers(board: Any, thickness: float) -> List[Dict[str, Any]]:
    """Inner copper layers from the top down, each with the height of its middle.

    Heights come from the board's stack-up. Without one, layers are spaced evenly.
    """
    outer = _sides(board)
    names = [str(x[1]) for x in (_sub(board, "layers") or [])[1:]
             if isinstance(x, list) and len(x) > 2
             and x[2] in ("signal", "power", "mixed", "jumper") and str(x[1]) not in outer]
    stack = _sub(_sub(board, "setup") or [], "stackup") or []
    depth, found, down = 0.0, {}, False
    for layer in stack[1:]:
        if not isinstance(layer, list) or layer[0] != "layer":
            continue
        name, own = str(layer[1]), sum(float(t[1]) for t in layer if isinstance(t, list)
                                      and t[0] == "thickness")
        if outer.get(name) == "top":
            down = True
        elif outer.get(name) == "bottom":
            break
        elif down:
            found[name] = depth + own / 2
            depth += own
    if depth and all(n in found for n in names):
        share = [found[n] / depth for n in names]
        source = "stack-up"
    else:
        share = [(i + 1) / (len(names) + 1) for i in range(len(names))]
        source = "evenly spaced"
    return [{"name": n, "z": thickness * (1 - s), "z_source": source, "tracks": [], "areas": []}
            for n, s in zip(names, share)]


def _stroke(form: Any) -> List[Point]:
    """Any drawn KiCad shape as points; closed shapes repeat their first point."""
    kind = form[0].split("_", 1)[1]
    if kind == "line":
        return [_xy(form, "start"), _xy(form, "end")]
    if kind == "rect":
        (x0, y0), (x1, y1) = _xy(form, "start"), _xy(form, "end")
        return [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
    if kind == "circle":
        points = _arc(_xy(form, "center"), _xy(form, "end"), 2 * math.pi)
        return points[:-1] + [points[0]]
    if kind == "poly":
        points = [(float(p[1]), -float(p[2])) for p in _sub(form, "pts")[1:]
                  if p[0] == "xy"]
        return points + points[:1]
    if kind == "arc":
        if _sub(form, "mid"):
            return _arc_through(_xy(form, "start"), _xy(form, "mid"), _xy(form, "end"))
        # Before KiCad 6: "start" is the centre, and angles run clockwise.
        return _arc(_xy(form, "start"), _xy(form, "end"),
                    -math.radians(float(_sub(form, "angle")[1])))
    raise SceneError("cannot use %s in a board outline" % form[0])


def _loops(strokes: List[List[Point]]) -> List[List[Point]]:
    """Join strokes end to end. An outline that does not close is refused."""
    loops, left = [], [s for s in strokes if len(s) > 1]
    while left:
        chain = list(left.pop(0))
        while math.dist(chain[0], chain[-1]) > JOIN or len(chain) < 3:
            ends = [(math.dist(chain[-1], s[e]), i, e)
                    for i, s in enumerate(left) for e in (0, -1)]
            gap, i, e = min(ends, default=(math.inf, 0, 0))
            if gap > JOIN:
                raise SceneError("the board outline is open near x=%.3f y=%.3f"
                                 % (chain[-1][0], -chain[-1][1]))
            piece = left.pop(i)
            chain += (piece if e == 0 else piece[::-1])[1:]
        chain.pop()
        loops.append(chain if _area(chain) > 0 else chain[::-1])
    return sorted(loops, key=_area, reverse=True)


# --- component bodies, from KiCad's own 3D export ------------------------------

def _local_models(text: str, home: Path, library: Path) -> str:
    """Point each 3D model reference at a file that exists here, where one does.

    Boards from older KiCad versions name ``.wrl`` files through variables that are
    no longer set, while current KiCad installs the same models as ``.step``.
    """
    def fix(match: "re.Match[str]") -> str:
        name = match.group(2)
        for var in MODEL_VARS:
            name = name.replace("${%s}" % var, str(library))
        path = Path(name.replace("${KIPRJMOD}", str(home)))
        for candidate in (path.with_suffix(".step"), path):
            if candidate.is_file():
                return '%s"%s"' % (match.group(1), candidate)
        return match.group(0)

    return re.sub(r'(\(model\s+)"?([^"\n]+?)"?(?=\s*\n)', fix, text)


def export_glb(pcb: Path, out: Path, cli: str) -> List[str]:
    """Write the detailed mesh. Returns the 3D model files KiCad could not find.

    KiCad reads a temporary copy, because it also writes next to its input.
    """
    library = Path(cli).resolve().parents[1] / "SharedSupport" / "3dmodels"
    with tempfile.TemporaryDirectory(prefix="wyred-scene.") as tmp:
        copy = Path(tmp) / pcb.name
        copy.write_text(_local_models(pcb.read_text(encoding="utf-8"),
                                      pcb.resolve().parent, library), encoding="utf-8")
        proc = subprocess.run(
            [cli, "pcb", "export", "glb", "--subst-models", "--include-pads",
             "--include-tracks", "--include-zones", "--include-inner-copper",
             "--include-silkscreen", "--include-soldermask", "-f",
             "-o", str(out), str(copy)],
            text=True, timeout=300, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if proc.returncode != 0 or not out.is_file():
        raise SceneError("kicad-cli could not export %s: %s"
                         % (pcb.name, proc.stdout.strip()[-300:]))
    return re.findall(r"File not found: *(.+?)\s*$", proc.stdout, re.M)


def _matrix(node: Dict[str, Any]) -> List[List[float]]:
    if "matrix" in node:
        m = node["matrix"]
        return [[m[c * 4 + r] for c in range(4)] for r in range(3)]
    x, y, z, w = node.get("rotation", (0, 0, 0, 1))
    s, t = node.get("scale", (1, 1, 1)), node.get("translation", (0, 0, 0))
    r = [[1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
         [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
         [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]]
    return [[r[i][k] * s[k] for k in range(3)] + [t[i]] for i in range(3)]


def _apply(m: List[List[float]], p: Sequence[float]) -> List[float]:
    return [sum(m[i][k] * p[k] for k in range(3)) + m[i][3] for i in range(3)]


def glb_bodies(path: Path) -> Dict[str, List[Tuple[float, List[List[float]]]]]:
    """reference -> (height of its origin, corner points) per placed 3D model.

    Points are x, y up, z up in millimetres, on KiCad's page origin.
    """
    data = path.read_bytes()
    size = struct.unpack("<I", data[12:16])[0]
    doc = json.loads(data[20:20 + size])
    nodes = doc["nodes"]
    out: Dict[str, List[Tuple[float, List[List[float]]]]] = {}

    def corners(index: int, frames: List[Any], found: List[List[float]]) -> None:
        node = nodes[index]
        frames = frames + [_matrix(node)]
        for prim in doc["meshes"][node["mesh"]]["primitives"] if "mesh" in node else ():
            box = doc["accessors"][prim["attributes"]["POSITION"]]
            for i in range(8):
                p = [(box["max"] if i >> k & 1 else box["min"])[k] for k in range(3)]
                for m in reversed(frames):
                    p = _apply(m, p)
                found.append([1000 * p[0], -1000 * p[2], 1000 * p[1]])
        for child in node.get("children", ()):
            corners(child, frames, found)

    for root in doc["scenes"][doc.get("scene", 0)]["nodes"]:
        top = [_matrix(nodes[root])]
        for child in nodes[root].get("children", ()):
            name = nodes[child].get("name", "")
            found: List[List[float]] = []
            corners(child, top, found)
            if found:
                seat = 1000 * _apply(top[0], [row[3] for row in _matrix(nodes[child])])[1]
                out.setdefault("" if name.startswith("=>") else name,
                               []).append((seat, found))
    return out


# --- the scene ------------------------------------------------------------------

def _outlines(points: List[List[float]], corners: Sequence[int]) -> List[List[List[float]]]:
    """The edges of a flat triangulated shape: solid on the left, holes on the right."""
    spot = [tuple(round(v, 4) for v in p) for p in points]
    after: Dict[Any, List[Any]] = {}
    for i in range(0, len(corners), 3):
        a, b, c = (spot[k] for k in corners[i:i + 3])
        turn = (b[0] - a[0]) * (c[1] - a[1]) - (c[0] - a[0]) * (b[1] - a[1])
        if turn == 0:
            continue
        for p, q in ((a, b), (b, c), (c, a)) if turn > 0 else ((a, c), (c, b), (b, a)):
            if p in after.get(q, ()):       # shared with a neighbour, so not an edge
                after[q].remove(p)
            else:
                after.setdefault(p, []).append(q)
    loops = []
    for start in list(after):
        while after.get(start):
            loop, here = [start], after[start].pop()
            while here != start and after.get(here):
                loop.append(here)
                here = after[here].pop()
            if here == start and len(loop) > 2:
                loops.append([list(p) for p in loop])
    return loops


def glb_sheets(path: Path) -> Dict[str, Dict[str, List[List[List[float]]]]]:
    """Outlines of the lettering ("silkscreen") and coating ("soldermask") on each face.

    They are on KiCad's page origin. The coating's openings are KiCad's own, with their
    clearances and with vias covered or not as the board says.
    """
    data = path.read_bytes()
    size = struct.unpack("<I", data[12:16])[0]
    doc, base = json.loads(data[20:20 + size]), 28 + size
    kinds = {5121: ("B", 1), 5123: ("H", 2), 5125: ("I", 4), 5126: ("f", 4)}

    def numbers(index: int, width: int) -> List[Tuple[Any, ...]]:
        a = doc["accessors"][index]
        view = doc["bufferViews"][a["bufferView"]]
        code, wide = kinds[a["componentType"]]
        at = base + view.get("byteOffset", 0) + a.get("byteOffset", 0)
        step = view.get("byteStride") or width * wide
        return [struct.unpack_from("<%d%s" % (width, code), data, at + n * step)
                for n in range(a["count"])]

    out: Dict[str, Dict[str, List[List[List[float]]]]] = {
        kind: {"top": [], "bottom": []} for kind in ("silkscreen", "soldermask")}
    for mesh in doc.get("meshes", []):
        kind = mesh.get("name", "").rsplit("_", 1)[-1]
        if kind not in out:
            continue
        for prim in mesh["primitives"]:
            xyz = numbers(prim["attributes"]["POSITION"], 3)
            corners = [n[0] for n in numbers(prim["indices"], 1)]
            side = "top" if xyz and xyz[0][1] > 0 else "bottom"
            out[kind][side] += _outlines([[1000 * p[0], -1000 * p[2]] for p in xyz], corners)
    return out


def _drill(pad: Any) -> Optional[List[float]]:
    form = _sub(pad, "drill")
    size = [float(v) for v in (form or [])[1:]
            if isinstance(v, str) and re.fullmatch(r"[\d.]+", v)]
    return (size * 2)[:2] if size else None


def _pad_copper(pad: Any, sides: Dict[str, str]) -> Dict[str, Any]:
    """Which outer faces a pad is on, its turn, and its corner radius."""
    at, size = _sub(pad, "at"), [float(v) for v in _sub(pad, "size")[1:3]]
    layers = _layers(pad)
    on = {side for name, side in sides.items() if name in layers}
    if {"*.Cu", "F&B.Cu"} & set(layers):
        on = {"top", "bottom"}
    ratio = float((_sub(pad, "roundrect_rratio") or [0, 0])[1])
    radius = {"circle": 0.5, "oval": 0.5, "roundrect": ratio}.get(str(pad[3]), 0.0)
    return {"copper": sorted(on, reverse=True), "radius": radius * min(size),
            "angle": float(at[3]) if len(at) > 3 else 0.0}


def _draw_copper(form: Any, sides: Dict[str, str], copper: Dict[str, Any],
                 place: Any = lambda p: p) -> None:
    """Add a line, arc or filled shape that is drawn on an outer copper layer."""
    for side in {sides[n] for n in _layers(form) if n in sides}:
        points = [place(p) for p in _stroke(form)]
        width = _sub(form, "width") or _sub(_sub(form, "stroke") or [], "width")
        wide = float(width[1]) if width else 0.0
        fill = _sub(form, "fill")
        if form[0].endswith("_poly") and not (fill and fill[1] in ("no", "none")) \
                or fill and fill[1] in ("yes", "solid"):
            copper[side]["areas"].append({"points": points[:-1], "grow": wide / 2})
        elif wide:
            copper[side]["tracks"] += [[*a, *b, wide] for a, b in zip(points, points[1:])]


def _copper(board: Any, sides: Dict[str, str], thickness: float) -> Dict[str, Any]:
    """Tracks, filled areas and vias on every copper layer.

    ``sides`` gains the inner layers, whose key is their own name. Text drawn in copper,
    and pads of a custom shape beyond their stated size, are not included. Every via is
    taken to go right through.
    """
    out: Dict[str, Any] = {"top": {"tracks": [], "areas": []},
                           "bottom": {"tracks": [], "areas": []}, "vias": [],
                           "inner": _inner_layers(board, thickness)}
    faces = {**out, **{layer["name"]: layer for layer in out["inner"]}}
    sides.update({layer["name"]: layer["name"] for layer in out["inner"]})
    version = int((_sub(board, "version") or [0, 0])[1])
    for f in board:
        if not isinstance(f, list) or not f:
            continue
        kind = str(f[0])
        if kind == "segment" or kind == "arc":
            shaped = [("gr_line" if kind == "segment" else "gr_arc"), *f[1:]]
            _draw_copper(shaped, sides, faces)
        elif kind.startswith("gr_") and "text" not in kind and _sub(f, "layer"):
            if set(_layers(f)) & set(sides):
                _draw_copper(f, sides, faces)
        elif kind == "via":
            out["vias"].append({"at": _xy(f, "at"), "diameter": float(_sub(f, "size")[1]),
                                "drill": float((_sub(f, "drill") or [0, 0])[1])})
        elif kind == "zone":
            # Up to KiCad 7 a fill's edge is drawn min_thickness wide unless it says
            # otherwise. Later files always store the real edge.
            thick = _sub(f, "filled_areas_thickness")
            grow = 0.0 if version > 20221018 or thick and thick[1] == "no" \
                else float((_sub(f, "min_thickness") or [0, 0])[1]) / 2
            for poly in f:
                if isinstance(poly, list) and poly and poly[0] == "filled_polygon":
                    own = _layers(poly) or _layers(f)
                    points = [(float(p[1]), -float(p[2])) for p in _sub(poly, "pts")[1:]
                              if p[0] == "xy"]
                    for side in {sides[n] for n in own if n in sides}:
                        faces[side]["areas"].append({"points": points, "grow": grow})
    return out


def _component(fp: Any, ident: str, outer: Dict[str, str], sides: Dict[str, str],
               copper: Dict[str, Any]) -> Dict[str, Any]:
    ref, value, _ = _footprint_fields(fp)
    at = [float(v) for v in _sub(fp, "at")[1:4] if re.fullmatch(r"-?[\d.]+", str(v))]
    angle = at[2] if len(at) > 2 else 0.0
    where = (at[0], -at[1])

    def place(p: Point) -> Point:
        q = _turn(p, angle)
        return where[0] + q[0], where[1] + q[1]

    pads, drawn, strokes = [], {"F.CrtYd": [], "F.Fab": []}, []
    for c in fp:
        if not isinstance(c, list) or not c:
            continue
        if c[0] == "pad":
            net = _sub(c, "net")
            pads.append({"pin": str(c[1]), "net": str(net[-1]) if net else "",
                         "at": place(_xy(c, "at")), "plated": c[2] != "np_thru_hole",
                         "size": [float(v) for v in _sub(c, "size")[1:3]],
                         "drill": _drill(c), **_pad_copper(c, outer)})
        elif c[0].startswith("fp_") and c[0] != "fp_text" and c[0] != "fp_text_box":
            layers = _layers(c)
            if "Edge.Cuts" in layers:
                strokes.append([place(p) for p in _stroke(c)])
            if set(layers) & set(sides):
                _draw_copper(c, sides, copper, place)
            for name in drawn:
                if name in layers or name.replace("F.", "B.") in layers:
                    drawn[name] += _stroke(c)
    local = [_turn((p["at"][0] - where[0], p["at"][1] - where[1]), -angle) for p in pads]
    reach = [(x + s * p["size"][0] / 2, y + s * p["size"][1] / 2)
             for (x, y), p in zip(local, pads) for s in (-1, 1)]
    size, source = None, None
    for source, points in (("fab outline", drawn["F.Fab"]),
                           ("courtyard", drawn["F.CrtYd"]), ("pads", reach)):
        if points:
            size = _bounds(points)
            break
    return {"id": ident, "ref": ref or "", "value": value or "", "footprint": str(fp[1]),
            "side": "bottom" if any(sides.get(n) == "bottom" for n in _layers(fp))
            else "top",
            "at": where, "angle": angle, "pads": pads,
            "area": size, "size_source": source if size else None,
            "_edges": strokes}


def _fit_bodies(parts: List[Dict[str, Any]],
                found: Dict[str, List[Tuple[float, List[List[float]]]]]) -> Dict[str, float]:
    """Attach measured sizes, in each component's own unrotated frame, and return the
    height where each side's parts sit.

    KiCad's export adds copper and mask to the board, so its faces are not at 0 and
    ``thickness``. Heights are taken from where it seats the parts on each side.
    """
    seats: Dict[str, List[float]] = {"top": [], "bottom": []}
    mine: Dict[str, List[List[float]]] = {}
    for ref, models in found.items():
        same = [p for p in parts if p["ref"] == ref and ref]
        for seat, points in models if same else ():
            mid = [sum(c) / 2 for c in zip(*_bounds(points))]
            near = min(same, key=lambda p: math.dist(p["at"], mid[:2]))
            mine.setdefault(near["id"], []).extend(points)
            seats[near["side"]].append(seat)
    level = {side: statistics.median(v) for side, v in seats.items() if v}
    for part in parts:
        points = mine.get(part["id"])
        if not points:
            continue
        flat = [_turn((p[0] - part["at"][0], p[1] - part["at"][1]), -part["angle"])
                for p in points]
        low, high = min(p[2] for p in points), max(p[2] for p in points)
        seat = level[part["side"]]
        height, reach = (high - seat, seat - low) if part["side"] == "top" \
            else (seat - low, high - seat)
        part.update(area=_bounds(flat), size_source="3d model",
                    height=max(0.0, height), reach=max(0.0, reach))
    return level


def build_scene(pcb: Path, glb: Optional[Path] = None,
                missing: Sequence[str] = ()) -> Dict[str, Any]:
    text = pcb.read_text(encoding="utf-8")
    board = next((f for f in parse_sexpr(text)
                  if isinstance(f, list) and f and f[0] == "kicad_pcb"), None)
    if board is None:
        raise SceneError("%s is not a KiCad board" % pcb.name)
    general = _sub(board, "general") or []
    thickness = float((_sub(general, "thickness") or [0, 1.6])[1])
    notes: List[str] = []

    parts: List[Dict[str, Any]] = []
    seats: Dict[str, float] = {}
    seen: Dict[str, int] = {}
    sides = _sides(board)
    outer = dict(sides)
    copper = _copper(board, sides, thickness)
    faces = {**copper, **{layer["name"]: layer for layer in copper["inner"]}}
    for fp in board:
        if isinstance(fp, list) and fp and fp[0] in ("footprint", "module"):
            ref = _footprint_fields(fp)[0] or "unnamed"
            seen[ref] = seen.get(ref, 0) + 1
            if seen[ref] > 1:
                notes.append("%s appears more than once; one is named %s_%d"
                             % (ref, ref, seen[ref]))
            parts.append(_component(
                fp, ref if seen[ref] == 1 else "%s_%d" % (ref, seen[ref]), outer, sides,
                faces))
    ids = [p["id"] for p in parts]
    if len(set(ids)) != len(ids):
        raise SceneError("component names collide: %s"
                         % sorted({i for i in ids if ids.count(i) > 1}))

    strokes = [_stroke(f) for f in board if isinstance(f, list) and f
               and str(f[0]).startswith("gr_") and f[0] not in ("gr_text", "gr_text_box")
               and "Edge.Cuts" in _layers(f)]
    strokes += [s for p in parts for s in p.pop("_edges")]
    if glb is not None:
        seats = _fit_bodies(parts, glb_bodies(glb))
    for part in parts:
        part.setdefault("height", None)
        part["through"] = max(0.0, part.setdefault("reach", 0.0) - thickness)

    if strokes:
        loops, source = _loops(strokes), "board"
        for loop in loops[1:]:
            if not _inside(loop[0], loops[0]):
                raise SceneError("the file holds more than one separate board")
    elif parts:
        source = "parts"
        notes.append("the board has no outline, so a rectangle round its parts is used")
        reach = [(p["at"][0] + q[0], p["at"][1] + q[1]) for p in parts if p["area"]
                 for x in (0, 1) for y in (0, 1)
                 for q in [_turn((p["area"][x][0], p["area"][y][1]), p["angle"])]]
        (x0, y0), (x1, y1) = _bounds(reach or [p["at"] for p in parts])
        loops = [[(x0 - 1, y0 - 1), (x1 + 1, y0 - 1), (x1 + 1, y1 + 1), (x0 - 1, y1 + 1)]]
    else:
        raise SceneError("%s has neither an outline nor parts" % pcb.name)

    origin = _bounds(loops[0])[0]

    def shift(p: Sequence[float]) -> List[float]:
        return [p[0] - origin[0], p[1] - origin[1]]

    holes = []
    for part in parts:
        part["at"] = shift(part["at"])
        big = []
        for pad in part["pads"]:
            pad["at"] = shift(pad["at"])
            if pad["drill"] and min(pad["drill"]) >= MOUNTING_DRILL \
                    and (not pad["plated"] or "ountingHole" in part["footprint"]):
                big.append(pad)
        for n, pad in enumerate(big, 1):
            holes.append({"id": part["id"] if len(big) == 1 else "%s_%d" % (part["id"], n),
                          "component": part["id"], "at": pad["at"],
                          "diameter": min(pad["drill"])})
    for face in (copper["top"], copper["bottom"], *copper["inner"]):
        face["tracks"] = [[*shift(t[:2]), *shift(t[2:4]), t[4]] for t in face["tracks"]]
        for area in face["areas"]:
            area["points"] = [shift(p) for p in area["points"]]
    for via in copper["vias"]:
        via["at"] = shift(via["at"])
    sheets = {kind: {side: [[shift(p) for p in loop] for loop in found]
                     for side, found in faces_.items()}
              for kind, faces_ in (glb_sheets(glb) if glb is not None else {}).items()}
    empty: Dict[str, Any] = {"top": [], "bottom": []}
    if glb is None:
        notes.append("KiCad's 3D export was not run, so no component height is known")
    unknown = [p["id"] for p in parts if p["height"] is None and p["pads"]
               and p["id"] not in {h["component"] for h in holes}]
    if unknown and glb is not None:
        notes.append("no 3D model, so height is unknown: " + ", ".join(sorted(unknown)))
    return _round({
        "format": FORMAT, "name": pcb.stem, "units": "mm",
        "source": {"file": pcb.name, "sha256": hashlib.sha256(text.encode()).hexdigest()},
        "thickness": thickness, "outline": [shift(p) for p in loops[0]],
        "outline_source": source,
        "cutouts": [[shift(p) for p in loop] for loop in loops[1:]],
        "page_origin": list(origin), "holes": holes, "copper": copper,
        "printing": sheets.get("silkscreen", empty),
        "coating": sheets.get("soldermask", empty),
        "colours": _colours(board),
        "seats": seats,
        "components": sorted(parts, key=lambda p: p["id"]),
        "models_not_found": sorted(set(missing)), "notes": notes})


def write_scene(pcb: Path, out_dir: Path, models: bool = True) -> Path:
    """Write ``<stem>.scene.json``, plus ``<stem>.glb`` when KiCad can make one."""
    out_dir.mkdir(parents=True, exist_ok=True)
    cli = find_kicad_cli() if models else None
    glb, missing = None, []
    if cli:
        glb = out_dir / (pcb.stem + ".glb")
        missing = export_glb(pcb, glb, cli)
    scene = build_scene(pcb, glb, missing)
    path = out_dir / (pcb.stem + ".scene.json")
    text = json.dumps(scene, indent=1, sort_keys=True, ensure_ascii=False) + "\n"
    with tempfile.NamedTemporaryFile("w", dir=out_dir, delete=False,
                                     encoding="utf-8") as fh:
        fh.write(text)
    os.replace(fh.name, path)
    return path


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m wyred_kicad.scene",
                                 description=__doc__.split("\n")[0])
    ap.add_argument("pcb", type=Path)
    ap.add_argument("--out", type=Path, required=True, metavar="DIR")
    ap.add_argument("--no-models", action="store_true",
                    help="skip KiCad's 3D export; component heights stay unknown")
    args = ap.parse_args(argv)
    try:
        path = write_scene(args.pcb, args.out, not args.no_models)
    except (SceneError, OSError, subprocess.TimeoutExpired) as exc:
        sys.stderr.write("wyred_kicad.scene: %s\n" % exc)
        return 1
    scene = json.loads(path.read_text(encoding="utf-8"))
    print("wyred_kicad.scene: %s: %d components, %d with a measured height, %d holes"
          % (path, len(scene["components"]),
             sum(c["height"] is not None for c in scene["components"]),
             len(scene["holes"])))
    for note in scene["notes"]:
        print("  NOTE: " + note)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
