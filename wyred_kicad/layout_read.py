"""Read a finished KiCad board into the three neutral layout files.

    python3 -m wyred_kicad.layout_read BOARD.kicad_pcb --out DIR [--allow-loss]

writes ``NAME.board.json`` (the board and its limits), ``NAME.layout.json`` (where
everything is) and ``NAME.footprints.json`` (the geometry of each footprint used).
``layout_write`` turns the three back into a KiCad board.

Units are mm and degrees anticlockwise, x right, y UP, from the lower left of the
outline. A part on the bottom is drawn as if on the top, turned over top to bottom
(y becomes -y), and then turned by its ``angle`` as seen from above. That is KiCad's
own angle, the same as in the scene file.

Nothing is dropped in silence. Everything in the board file that does not reach the
neutral files is counted in ``losses``, with the reason. Content this module does not
know has no reason, and stops the run unless ``--allow-loss`` is given.

KiCad itself first rewrites a temporary copy in its current format, so boards from
old versions work. That needs KiCad's bundled Python. The source is only read.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from wyred_kicad import __version__
from wyred_kicad.boardbuild import UNAVAILABLE_NOTE, find_bundled_python
from wyred_kicad.pcb_extract import parse_sexpr

BOARD_FORMAT, LAYOUT_FORMAT = "wyred.board/1", "wyred.layout/1"
FOOTPRINTS_FORMAT = "wyred.footprints/1"
JOIN = 0.05        # mm, largest gap closed between outline pieces
SAME = 6e-6        # mm, KiCad's own rounding between two copies of one footprint

# --- names shared with layout_write ----------------------------------------------

_SIDED = {"print": "SilkS", "mask": "Mask", "paste": "Paste", "fab": "Fab",
          "courtyard": "CrtYd", "adhesive": "Adhes"}
_PLAIN = {"edge": "Edge.Cuts", "drawings": "Dwgs.User", "notes": "Cmts.User",
          "margin": "Margin", "extra_1": "Eco1.User", "extra_2": "Eco2.User",
          **{"user_%d" % i: "User.%d" % i for i in range(1, 46)}}


def layer_names(front: str, back: str, copper: str) -> Dict[str, str]:
    """neutral name -> KiCad name, for every layer that is not copper."""
    out = dict(_PLAIN)
    for side, letter in ((front, "F"), (back, "B")):
        out.update({"%s_%s" % (side, k): "%s.%s" % (letter, v)
                    for k, v in _SIDED.items()})
        if copper:
            out["%s_%s" % (side, copper)] = letter + ".Cu"
    return out


BOARD_LAYERS = layer_names("top", "bottom", "")
PART_LAYERS = layer_names("front", "back", "copper")

LIMITS = {
    "clearance": "min_clearance", "track": "min_track_width",
    "hole": "min_through_hole_diameter", "ring": "min_via_annular_width",
    "via": "min_via_diameter", "edge": "min_copper_edge_clearance",
    "hole_to_copper": "min_hole_clearance", "hole_to_hole": "min_hole_to_hole",
    "micro_via": "min_microvia_diameter", "micro_via_hole": "min_microvia_drill",
    "text_height": "min_text_height", "text_stroke": "min_text_thickness",
    "print_gap": "min_silk_clearance", "neck": "min_connection",
    "spokes": "min_resolved_spokes", "groove": "min_groove_width",
    "mask_to_copper": "solder_mask_to_copper_clearance", "curve_error": "max_error"}
CLASS_KEYS = {
    "clearance": "clearance", "width": "track_width", "via": "via_diameter",
    "via_hole": "via_drill", "micro_via": "microvia_diameter",
    "micro_via_hole": "microvia_drill", "pair_width": "diff_pair_width",
    "pair_gap": "diff_pair_gap"}
PURPOSES = {"bga": "pad_prop_bga", "fiducial_board": "pad_prop_fiducial_glob",
            "fiducial_part": "pad_prop_fiducial_loc", "test_point": "pad_prop_testpoint",
            "heatsink": "pad_prop_heatsink", "mechanical": "pad_prop_mechanical",
            "press_fit": "pad_prop_pressfit"}
PLANES = {"none": "0", "relief": "1", "solid": "2", "relief_through_only": "3"}
VIA_FINISH = {"covered": "tenting", "coated": "covering", "plugged": "plugging"}
PAD_SHEETS = {"copper": ".Cu", "mask": ".Mask", "paste": ".Paste", "print": ".SilkS"}
KEEPOUTS = {"areas": "copperpour", "tracks": "tracks", "vias": "vias", "pads": "pads",
            "parts": "footprints"}

# Content that is left out on purpose. The first matching pattern gives the reason.
LEFT_OUT = [(re.compile(p + "$"), why) for p, why in (
    (r"board/(version|generator|generator_version|embedded_fonts)", "file header"),
    (r"board/general/legacy_teardrops", "file header"),
    (r"board/setup/(pcbplotparams|grid_origin)", "settings of the KiCad editor"),
    (r"board/group", "groups only help editing"),
    (r"board/dimension", "dimension drawings are notes, not part of the made board"),
    (r"area/(filled_polygon|filled_areas_thickness)", "the fill is calculated again"),
    (r"area/(hatch|placement|fill/filled)", "settings of the KiCad editor"),
    (r"(part/pad|via)/zone_layer_connections", "the fill is calculated again"),
    (r"keepout/(connect_pads|min_thickness|fill|filled_areas_thickness|hatch|placement|net)",
     "has no meaning for a keep-out"),
    (r"part/(path|sheetname|sheetfile|units)", "link to the KiCad schematic, now the role"),
    (r"part/(embedded_fonts|placed)", "file header"),
    (r"part/hidden_text", "hidden text cannot be seen on the board"),
    (r"class/(priority|.*color|line_style|wire_width|bus_width|tuning_profile"
     r"|diff_pair_via_gap)", "settings of the KiCad editor"),
    (r"rules/(use_height_for_length_calcs|allow_.*|solder_mask_.*)",
     "old or repeated setting"),
)]


class LayoutReadError(Exception):
    """The board cannot be expressed in the neutral files."""


Point = Tuple[float, float]


def _r(value: float) -> float:
    return round(value, 6) + 0.0


def _turn180(degrees: float) -> float:
    """In (-180, 180]."""
    a = round(degrees, 6) % 360
    return (a - 360 if a > 180 else a) + 0.0


class _Losses(dict):
    def add(self, path: str, count: int = 1) -> None:
        self[path] = self.get(path, 0) + count

    def report(self) -> Dict[str, Dict[str, Any]]:
        return {path: {"count": n, "reason": next(
            (why for rx, why in LEFT_OUT if rx.match(path)), None)}
            for path, n in sorted(self.items())}


class _Form:
    """One s-expression whose unread children are reported by :meth:`done`."""

    def __init__(self, form: List[Any], path: str, lost: _Losses) -> None:
        self.kind, self.path, self.lost = form[0], path, lost
        self.words = [x for x in form[1:] if isinstance(x, str)]
        self.kids: Dict[str, List[List[Any]]] = {}
        for x in form[1:]:
            if isinstance(x, list) and x:
                self.kids.setdefault(x[0], []).append(x)
        self.seen: set = set()

    def all(self, name: str, path: Optional[str] = None) -> List["_Form"]:
        self.seen.add(name)
        return [_Form(f, path or self.path + "/" + name, self.lost)
                for f in self.kids.get(name, [])]

    def one(self, name: str) -> Optional["_Form"]:
        return next(iter(self.all(name)), None)

    def word(self, name: str) -> Optional[str]:
        form = self.one(name)
        return form.words[0] if form and form.words else None

    def num(self, name: str) -> Optional[float]:
        word = self.word(name)
        return None if word is None else float(word)

    def nums(self, name: str) -> List[float]:
        form = self.one(name)
        return [float(w) for w in form.words] if form else []

    def flag(self, name: str) -> bool:
        form = self.one(name)
        return form is not None and (not form.words or form.words[0] == "yes")

    def done(self) -> None:
        for name, forms in self.kids.items():
            if name not in self.seen and name != "uuid":    # identifiers are made again
                self.lost.add(self.path + "/" + name, len(forms))


class _Frame:
    """KiCad coordinates -> neutral ones, for the board or for one part."""

    def __init__(self, layers: Dict[str, str], origin: Point = (0.0, 0.0),
                 angle: float = 0.0, back: bool = False) -> None:
        self.origin, self.angle, self.back = origin, angle, back
        self.layers = layers

    def point(self, xy: Any) -> List[float]:
        y = float(xy[1]) - self.origin[1]
        return [_r(float(xy[0]) - self.origin[0]), _r(y if self.back else -y)]

    def turn(self, degrees: float) -> float:
        d = degrees - self.angle
        return _turn180(-d if self.back else d)

    def text_turn(self, degrees: float) -> float:
        d = degrees - self.angle
        return _turn180(180 - d if self.back else d)

    def layer(self, name: str) -> Optional[str]:
        return self.layers.get(name)

    def path(self, pts: _Form) -> List[Any]:
        """A list of points. An arc is {"through": middle, "to": end}."""
        out: List[Any] = []
        for form in pts.raw:
            if form[0] == "xy":
                out.append(self.point(form[1:3]))
            else:
                start, mid, end = (self.point(next(f for f in form[1:] if f[0] == k)[1:])
                                   for k in ("start", "mid", "end"))
                if not out or _end(out[-1]) != start:
                    out.append(start)
                out.append({"through": mid, "to": end})
        return out


def _end(step: Any) -> List[float]:
    return step["to"] if isinstance(step, dict) else step


def _path_of(form: _Form, frame: _Frame) -> List[Any]:
    pts = form.one("pts")
    pts.raw = [f for f in next(iter(form.kids["pts"]))[1:]]
    return frame.path(pts)


# --- drawings and texts ------------------------------------------------------------

def _shape(form: _Form, frame: _Frame) -> Optional[Dict[str, Any]]:
    kind = form.kind.split("_", 1)[1]
    layer = frame.layer(form.word("layer") or "")
    if layer is None or kind not in ("line", "arc", "circle", "rect", "poly"):
        return None
    out: Dict[str, Any] = {"layer": layer}
    if kind == "line":
        # KiCad does not promise which end of a line comes first.
        out.update(kind="line", points=sorted(
            [frame.point(form.nums("start")), frame.point(form.nums("end"))]))
    elif kind == "arc":
        ends = sorted([frame.point(form.nums("start")), frame.point(form.nums("end"))])
        out.update(kind="arc", start=ends[0], mid=frame.point(form.nums("mid")), end=ends[1])
    elif kind == "circle":
        centre, rim = form.nums("center"), form.nums("end")
        out.update(kind="circle", centre=frame.point(centre), radius=_r(math.dist(centre, rim)))
    elif kind == "rect":
        (x0, y0), (x1, y1) = (frame.point(form.nums(k)) for k in ("start", "end"))
        out.update(kind="polygon", points=[[x0, y0], [x1, y0], [x1, y1], [x0, y1]])
    else:
        out.update(kind="polygon", points=_path_of(form, frame))
    fill = form.word("fill")
    if fill in ("yes", "solid"):
        out["filled"] = True
    elif fill not in (None, "no", "none"):
        form.lost.add(form.path + "/fill_" + fill)
    stroke = form.one("stroke")
    out["width"] = stroke.num("width")
    style = stroke.word("type")
    if style not in ("solid", "default"):
        out["style"] = style
    if form.word("net"):
        out["net"] = form.word("net")
    if form.flag("locked"):
        out["fixed"] = True
    form.done()
    return out


def _text(form: _Form, frame: _Frame, words: str, in_part: bool) -> Optional[Dict[str, Any]]:
    layer, effects = frame.layer(form.word("layer") or ""), form.one("effects")
    font = effects.one("font") if effects else None
    if layer is None or font is None:
        return None
    at = form.nums("at")
    out: Dict[str, Any] = {
        "layer": layer, "text": words, "at": frame.point(at),
        "angle": frame.text_turn(at[2] if len(at) > 2 else 0.0),
        "size": font.nums("size")[::-1]}
    # KiCad leaves the stroke out when it follows from the size.
    width = font.num("thickness")
    if width is not None:
        out["width"] = width
    if in_part and not form.flag("unlocked"):
        out["upright"] = True
        out["angle"] = _r(out["angle"] % 180)
    just = effects.one("justify")
    given = just.words if just else []
    align = [next((w for w in given if w in ("left", "right")), "centre"),
             next((w for w in given if w in ("top", "bottom")), "centre")]
    if align != ["centre", "centre"]:
        out["align"] = align
    if ("mirror" in given) != (frame.back and layer.startswith(("front_", "back_"))):
        out["mirrored"] = True
    for key in ("bold", "italic"):
        if font.flag(key):
            out[key] = True
    for key, name in (("font", "face"), ("line_spacing", "line_spacing")):
        if font.word(name):
            out[key] = font.word(name) if key == "font" else font.num(name)
    if "knockout" in (form.one("layer").words[1:]):
        out["knockout"] = True
    if form.flag("locked"):
        out["fixed"] = True
    form.seen.add("render_cache")
    font.done()
    effects.done()
    form.done()
    return out


# --- parts ----------------------------------------------------------------------------

def _pad(form: _Form, frame: _Frame, shared: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, str]]:
    number, attribute, shape = (form.words + [""])[:3]
    at, size = form.nums("at"), form.nums("size")
    out: Dict[str, Any] = {"number": number, "at": frame.point(at), "size": size[:2],
                           "angle": frame.turn(at[2] if len(at) > 2 else 0.0),
                           "shape": shape, **shared}
    own = _Frame({}, back=frame.back)      # the pad's own axes
    ratio = form.num("roundrect_rratio")
    if shape == "roundrect":
        out["corner_ratio"] = ratio
    chamfer = form.one("chamfer")
    if chamfer:
        flip = {"top": "bottom", "bottom": "top"} if frame.back else {}
        out["shape"], out["chamfer"] = "chamfer", {
            "ratio": form.num("chamfer_ratio"),
            "corners": sorted("%s_%s" % (flip.get(a, a), b) for a, b in
                              (w.split("_") for w in chamfer.words))}
    if shape == "trapezoid":
        delta = form.nums("rect_delta")
        out["delta"] = [delta[0], -delta[1] if frame.back else delta[1]]
    if shape == "custom":
        options = form.one("options")
        out["anchor"] = options.word("anchor")
        if options.word("clearance") != "outline":
            form.lost.add("part/pad/options_clearance")
        out["polygons"] = []
        for kind, group in form.one("primitives").kids.items():
            for item in group:
                prim = _Form(item, "part/pad/primitives/" + kind, form.lost)
                if kind != "gr_poly" or prim.word("fill") not in ("yes", "solid"):
                    form.lost.add("part/pad/primitives/" + kind)
                elif prim.num("width"):
                    form.lost.add("part/pad/primitives/gr_poly/width")
                else:
                    out["polygons"].append(_path_of(prim, own))
    out["kind"] = {"smd": "smd", "connect": "smd", "thru_hole": "through",
                   "np_thru_hole": "hole"}[attribute]
    purpose = form.word("property")
    if purpose == "pad_prop_castellated":
        out["kind"] = "edge"
    elif purpose:
        out["purpose"] = {v: k for k, v in PURPOSES.items()}[purpose]
    if attribute == "connect":
        out["purpose"] = "contact"
    drill = form.one("drill")
    if drill:
        sizes = [float(w) for w in drill.words if w != "oval"]
        offset = own.point(drill.nums("offset") or (0.0, 0.0))
        if sizes:
            out["drill"] = {"shape": "slot" if "oval" in drill.words else "round",
                            "size": (sizes * 2)[:2], "offset": [-v + 0.0 for v in offset]}
        elif offset != [0, 0]:
            out["offset"] = [-v + 0.0 for v in offset]
    layers = form.one("layers").words
    for key, end in PAD_SHEETS.items():
        on = [n[:-len(end)] for n in layers if n.endswith(end)]
        near, far = ("B", "F") if frame.back else ("F", "B")
        sides = [s for s, letter in (("front", near), ("back", far))
                 if {letter, "*", "F&B"} & set(on)] + ["inner"] * (key == "copper" and "*" in on)
        if sides:
            out[key] = sides
    for name in layers:
        if not name.endswith(tuple(PAD_SHEETS.values())):
            form.lost.add("part/pad/layers/" + name)
    for key, name in (("mask_margin", "solder_mask_margin"),
                      ("paste_margin", "solder_paste_margin"),
                      ("paste_ratio", "solder_paste_margin_ratio"),
                      ("clearance", "clearance"), ("relief_angle", "thermal_bridge_angle"),
                      ("relief_width", "thermal_bridge_width"), ("relief_gap", "thermal_gap")):
        value = form.num(name)
        if value is not None:
            out[key] = value
    plane = form.word("zone_connect")
    if plane is not None:
        out["plane"] = {v: k for k, v in PLANES.items()}[plane]
    if form.flag("remove_unused_layers"):
        out["unused_rings"] = "ends_only" if form.flag("keep_end_layers") else "removed"
    form.seen.add("keep_end_layers")
    pin = {key: form.word(name) for key, name in
           (("net", "net"), ("name", "pinfunction"), ("kind", "pintype"))}
    form.done()
    return out, {k: v for k, v in pin.items() if v}


def _same(a: Any, b: Any) -> bool:
    if isinstance(a, dict):
        return isinstance(b, dict) and a.keys() == b.keys() \
            and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return isinstance(b, list) and len(a) == len(b) and all(map(_same, a, b))
    if isinstance(a, float) or isinstance(b, float):
        return isinstance(b, (int, float)) and abs(a - b) <= SAME
    return a == b


def _order(item: Dict[str, Any]) -> str:
    """A sort key that KiCad's last-digit rounding seldom changes."""
    return json.dumps(json.loads(json.dumps(item), parse_float=lambda s: round(float(s), 3) + 0.0),
                      sort_keys=True)


def _words(text: str) -> str:
    return text.replace("${REFERENCE}", "{reference}").replace("${VALUE}", "{value}")


def _part(form: _Form, base: _Frame, kicad: Dict[str, str]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """One footprint of the board -> (its place and wiring, its geometry)."""
    at, back = form.nums("at"), form.word("layer") == "B.Cu"
    angle = at[2] if len(at) > 2 else 0.0
    if back:
        kicad = {("B" + k[1:] if k[0] == "F" else "F" + k[1:]) if k[:2] in ("F.", "B.") else k: v
                 for k, v in kicad.items()}
    frame = _Frame(kicad, angle=angle, back=back)
    part: Dict[str, Any] = {
        "at": base.point(at), "angle": _turn180(angle), "side": "bottom" if back else "top",
        "fixed": form.flag("locked"), "fields": {}, "marks": [], "pins": {}}
    shape: Dict[str, Any] = {"drawings": [], "pads": []}
    attr = form.one("attr")
    words = attr.words if attr else []
    part["fitted"] = "dnp" not in words
    for word, key in (("exclude_from_bom", "in_parts_list"),
                      ("exclude_from_pos_files", "in_placement_file"),
                      ("board_only", "in_circuit")):
        if word in words:
            part[key] = False
    for word, key, value in (("smd", "mount", "smd"), ("through_hole", "mount", "through"),
                             ("allow_missing_courtyard", "no_courtyard", True),
                             ("allow_soldermask_bridges", "mask_bridges", True)):
        if word in words:
            shape[key] = value
    for key, name in (("description", "descr"), ("keywords", "tags")):
        if form.word(name):
            shape[key] = form.word(name)
    if form.flag("duplicate_pad_numbers_are_jumpers"):
        shape["repeated_pads_join"] = True
    ties = form.one("net_tie_pad_groups")
    if ties:
        shape["joined_pads"] = [re.split(r"\s*,\s*", g) for g in ties.words]
    for prop in form.all("property", "part/field"):
        name, value = prop.words[:2]
        if name in ("Datasheet", "Description") and not value:
            pass                           # KiCad adds these two to every part
        elif name in ("Reference", "Value"):
            part["designator" if name == "Reference" else "value"] = value
        else:
            part["fields"][name] = value
        if "at" not in prop.kids:
            continue
        if prop.flag("hide"):
            form.lost.add("part/hidden_text")
            continue
        mark = _text(prop, frame, "{%s}" % name.lower() if name in ("Reference", "Value")
                     else "{field:%s}" % name, True)
        if mark is None:
            form.lost.add("part/field/layer")
        else:
            part["marks"].append(mark)
    for kind in ("fp_line", "fp_arc", "fp_circle", "fp_rect", "fp_poly", "fp_text"):
        for item in form.all(kind, "part/" + kind):
            if kind == "fp_text" and item.flag("hide"):
                form.lost.add("part/hidden_text")
                continue
            made = _text(item, frame, _words(item.words[1]), True) if kind == "fp_text" \
                else _shape(item, frame)
            if made is None:
                form.lost.add("part/%s/layer" % kind)
            else:
                shape["drawings"].append({"kind": "text", **made} if kind == "fp_text" else made)
    shared = {key: form.num(name) for key, name in
              (("mask_margin", "solder_mask_margin"), ("paste_margin", "solder_paste_margin"),
               ("paste_ratio", "solder_paste_margin_ratio"), ("clearance", "clearance"))
              if name in form.kids}
    plane = form.word("zone_connect")
    if plane is not None:
        shared["plane"] = {v: k for k, v in PLANES.items()}[plane]
    for item in form.all("pad", "part/pad"):
        pad, pin = _pad(item, frame, shared)
        shape["pads"].append(pad)
        if pin and part["pins"].setdefault(pad["number"], pin) != pin:
            raise LayoutReadError("%s: pads numbered %r carry different nets or names"
                                  % (part.get("designator"), pad["number"]))
    models = []
    for item in form.all("model", "part/model"):
        x, y, z = (item.one(k).nums("xyz") for k in ("offset", "rotate", "scale"))
        models.append({"file": item.words[0], "offset": x, "turn": y, "scale": z,
                       **({"hidden": True} if item.flag("hide") else {})})
        item.done()
    if models:
        shape["models"] = models
    shape["drawings"].sort(key=_order)
    shape["pads"].sort(key=lambda p: (not p["number"].isdigit(), p["number"].zfill(9), _order(p)))
    form.done()
    return part, shape


# --- outline ---------------------------------------------------------------------------

def _outline(shapes: List[Dict[str, Any]], lost: _Losses) -> Dict[str, Any]:
    """Join the drawn pieces of the edge into closed paths, still in page coordinates."""
    loops: List[Dict[str, Any]] = []
    left: List[List[Any]] = []             # each: [first point, step, step ...]
    for s in shapes:
        if s["kind"] == "circle":
            loops.append({"centre": s["centre"], "radius": s["radius"]})
        elif s["kind"] == "polygon":
            loops.append({"points": s["points"]})
        elif s["kind"] == "line":
            left.append(list(s["points"]))
        else:
            left.append([s["start"], {"through": s["mid"], "to": s["end"]}])
    left.sort(key=json.dumps)

    def reverse(piece: List[Any]) -> List[Any]:
        a, b = piece[0], piece[1]
        return [_end(b), {"through": b["through"], "to": a} if isinstance(b, dict) else a]

    while left:
        chain = left.pop(0)
        while len(chain) < 3 or math.dist(chain[0], _end(chain[-1])) > JOIN:
            here = _end(chain[-1])
            ends = [(math.dist(here, p[0] if e == 0 else _end(p[-1])), i, e)
                    for i, p in enumerate(left) for e in (0, 1)]
            gap, i, e = min(ends, default=(math.inf, 0, 0))
            if gap > JOIN:
                raise LayoutReadError("the board outline is open near x=%.3f y=%.3f"
                                      % (here[0], -here[1]))
            if gap > 1e-6:
                lost.add("outline/closed_gap")
            piece = left.pop(i)
            chain.append((reverse(piece) if e else piece)[1])
        if math.dist(chain[0], _end(chain[-1])) > 1e-6:
            lost.add("outline/closed_gap")
        if not isinstance(chain[-1], dict):
            chain.pop()                    # the last line back to the start is understood
        loops.append({"points": chain})
    if not loops:
        raise LayoutReadError("the board has no outline")
    boxes = [_box(p) for p in loops]
    order = sorted(range(len(loops)), key=lambda i: (
        -(boxes[i][2] - boxes[i][0]) * (boxes[i][3] - boxes[i][1]), boxes[i]))
    outer = boxes[order[0]]
    for i in order[1:]:
        b = boxes[i]
        if b[0] < outer[0] or b[1] < outer[1] or b[2] > outer[2] or b[3] > outer[3]:
            raise LayoutReadError("the file holds two separate boards")
    out = dict(loops[order[0]])
    if order[1:]:
        out["cutouts"] = [loops[i] for i in order[1:]]
    widths = sorted({s["width"] for s in shapes})
    out["line"] = widths[-1]
    if len(widths) > 1:
        lost.add("outline/line_widths")
    return out


def arc_points(a: List[float], m: List[float], b: List[float]) -> Tuple[Point, float, float, float]:
    """(centre, radius, first angle, sweep) of the arc from a through m to b, radians."""
    d = 2 * (a[0] * (m[1] - b[1]) + m[0] * (b[1] - a[1]) + b[0] * (a[1] - m[1]))
    if abs(d) < 1e-12:
        raise ValueError("the three points of an arc are on one line")
    s = [p[0] ** 2 + p[1] ** 2 for p in (a, m, b)]
    c = ((s[0] * (m[1] - b[1]) + s[1] * (b[1] - a[1]) + s[2] * (a[1] - m[1])) / d,
         (s[0] * (b[0] - m[0]) + s[1] * (a[0] - b[0]) + s[2] * (m[0] - a[0])) / d)
    t = [math.atan2(p[1] - c[1], p[0] - c[0]) for p in (a, m, b)]
    sweep = (t[2] - t[0]) % (2 * math.pi)
    if (t[1] - t[0]) % (2 * math.pi) > sweep:
        sweep -= 2 * math.pi
    return c, math.dist(c, a), t[0], sweep


def _box(loop: Dict[str, Any]) -> List[float]:
    if "centre" in loop:
        (x, y), r = loop["centre"], loop["radius"]
        return [x - r, y - r, x + r, y + r]
    points, last = [], loop["points"][0]
    for step in loop["points"]:
        if isinstance(step, dict):
            c, r, t0, sweep = arc_points(last, step["through"], step["to"])
            points += [(c[0] + r * math.cos(q * math.pi / 2), c[1] + r * math.sin(q * math.pi / 2))
                       for q in range(4)
                       if ((q * math.pi / 2 - t0) * (1 if sweep > 0 else -1)) % (2 * math.pi)
                       <= abs(sweep)]
        last = _end(step)
        points.append(tuple(last))
    xs, ys = zip(*points)
    return [min(xs), min(ys), max(xs), max(ys)]


def _moved(value: Any, by: Point) -> Any:
    """Move every point in an outline."""
    if isinstance(value, dict):
        return {k: v if k in ("radius", "line") else _moved(v, by) for k, v in value.items()}
    if value and isinstance(value[0], (int, float)):
        return [_r(value[0] - by[0]), _r(value[1] - by[1])]
    return [_moved(v, by) for v in value]


# --- the board and its limits ------------------------------------------------------------

def _finish_of(form: _Form) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key, name in VIA_FINISH.items():
        sides = form.one(name)
        if sides:
            out[key] = [side for side, k in (("top", "front"), ("bottom", "back"))
                        if sides.flag(k)]
    for key, name in (("capped", "capping"), ("filled", "filling")):
        if name in form.kids:
            out[key] = form.flag(name)
    return out


def _layers(root: _Form, setup: _Form) -> Tuple[List[Dict[str, Any]], Dict[str, str]]:
    """(the layer list from top to bottom, KiCad copper name -> neutral name)."""
    given = {f[1]: f for f in next(iter(root.kids["layers"]))[1:]}
    root.seen.add("layers")
    copper = sorted((n for n in given if n.endswith(".Cu")), key=lambda n: (
        n == "B.Cu", n != "F.Cu", int(re.sub(r"\D", "", n) or 0)))
    names = {n: {"F.Cu": "top", "B.Cu": "bottom"}.get(n, n[:-3]) for n in copper}
    names.update({v: k for k, v in BOARD_LAYERS.items()})

    def entry(kicad: str) -> Dict[str, Any]:
        out: Dict[str, Any] = {"name": names[kicad], "kind": "copper"
                               if kicad.endswith(".Cu") else names[kicad].split("_")[1]}
        if out["kind"] == "copper":
            out["use"] = given[kicad][2]
        # KiCad's own display name is not a choice of the board's author.
        if len(given[kicad]) > 3 and given[kicad][3] != kicad.replace("SilkS", "Silkscreen"):
            out["title"] = given[kicad][3]
        return out

    stack = setup.one("stackup")
    if stack is None:
        order = ["F.SilkS", "F.Paste", "F.Mask", *copper, "B.Mask", "B.Paste", "B.SilkS"]
        return [entry(n) for n in order if n in given], names
    out, gap = [], 0
    for layer in stack.all("layer", "board/stackup"):
        kicad, kind = layer.words[0], layer.word("type")
        if kicad in given:
            item = entry(kicad)
        else:
            gap += 1
            item = {"name": "d%d" % gap, "kind": "dielectric", "make": kind}
        for key, name in (("colour", "color"), ("material", "material")):
            if layer.word(name):
                item[key] = layer.word(name)
        for key, name in (("copper_mm" if item["kind"] == "copper" else "mm", "thickness"),
                          ("epsilon_r", "epsilon_r"), ("loss_tangent", "loss_tangent")):
            if layer.num(name) is not None:
                item[key] = layer.num(name)
        if len(layer.words) > 1:
            layer.lost.add("board/stackup/sublayer")
        layer.done()
        out.append(item)
    return out, names


def _classes(project: Dict[str, Any], used: Dict[str, str], lost: _Losses) -> List[Dict[str, Any]]:
    out = []
    for item in project["net_settings"]["classes"]:
        name = item["name"]
        one: Dict[str, Any] = {"name": name, "nets": "others" if name == "Default" else
                               sorted(n for n, c in used.items() if c == name)}
        one.update({k: item[v] for k, v in CLASS_KEYS.items() if item.get(v) is not None})
        for key in set(item) - set(CLASS_KEYS.values()) - {"name"}:
            lost.add("class/" + key)
        out.append(one)
    known = {c["name"] for c in out}
    for name in {c for c in used.values() if c not in known}:
        raise LayoutReadError("a net is in several classes at once: %s" % name)
    return out


def _pairs(classes: List[Dict[str, Any]], used: Dict[str, str]) -> List[Dict[str, Any]]:
    """KiCad has no word for a pair: two nets are one when only +/- or P/N differs."""
    by_name = {c["name"]: c for c in classes}
    out = []
    for net in sorted(used):
        for plus, minus in (("+", "-"), ("_P", "_N")):
            other = net[:-len(plus)] + minus
            if net.endswith(plus) and other in used and used[net] == used[other]:
                c = by_name[used[net]]
                out.append({"nets": [net, other], "width": c["pair_width"], "gap": c["pair_gap"]})
    return out


# --- the whole file ------------------------------------------------------------------------

_UPGRADE = """
import json, sys, pcbnew
board = pcbnew.LoadBoard(sys.argv[1])
assert pcbnew.SaveBoard(sys.argv[1], board)
nets = {str(n.GetNetname()): str(n.GetNetClassName()) for n in board.GetNetsByName().values()}
print("NETS " + json.dumps(nets))
"""


def current_copy(pcb: Path, folder: Path, python: Optional[str] = None) -> Tuple[Path, Dict[str, str]]:
    """Copy a board and its project into ``folder`` and let KiCad bring both up to date.

    Returns the copy and the net class of every net, as KiCad works it out.
    """
    python = python or find_bundled_python()
    if python is None:
        raise LayoutReadError(UNAVAILABLE_NOTE)
    for ending in (".kicad_pcb", ".kicad_pro", ".pro"):
        source = pcb.with_suffix(ending)
        if source.is_file():
            shutil.copyfile(source, folder / source.name)
    copy = folder / pcb.name
    proc = subprocess.run([python, "-c", _UPGRADE, str(copy)], text=True, timeout=120,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    nets = re.search(r"^NETS (.*)$", proc.stdout, re.M)
    if proc.returncode != 0 or not nets:
        raise LayoutReadError("KiCad could not read %s: %s" % (pcb.name, proc.stderr.strip()[-300:]))
    # KiCad adds ",Default" when a class leaves some editor setting open.
    return copy, {k: re.sub(r"(?<=.),Default$", "", v)
                  for k, v in json.loads(nets.group(1)).items() if k}


def read_board(pcb: Path, python: Optional[str] = None) -> Tuple[Dict[str, Any], ...]:
    """Return (board, layout, footprints, losses)."""
    pcb = Path(pcb)
    with tempfile.TemporaryDirectory(prefix="wyred-layout.") as tmp:
        copy, net_class = current_copy(pcb, Path(tmp), python)
        text = copy.read_text(encoding="utf-8")
        project = json.loads(copy.with_suffix(".kicad_pro").read_text(encoding="utf-8"))
    return _read(text, project, net_class, hashlib.sha256(pcb.read_bytes()).hexdigest())


def _read(text: str, project: Dict[str, Any], net_class: Dict[str, str],
          digest: str) -> Tuple[Dict[str, Any], ...]:
    lost = _Losses()
    root = _Form(parse_sexpr(text)[0], "board", lost)
    setup = root.one("setup")
    layers, names = _layers(root, setup)
    page = _Frame(names)

    # Drawings first, because the outline gives the origin.
    shapes = [s for k in ("gr_line", "gr_arc", "gr_circle", "gr_rect", "gr_poly")
              for s in ((_shape(f, page), f) for f in root.all(k, "drawing/" + k))]
    for made, form in shapes:
        if made is None:
            lost.add(form.path + "/layer")
    drawn = [s for s, _ in shapes if s]
    outline = _outline([s for s in drawn if s["layer"] == "edge"], lost)
    box = _box(outline)
    corner = (_r(box[0]), _r(box[1]))      # y up
    base = _Frame(names, origin=(corner[0], -corner[1] + 0.0))
    drawings = []
    for s in drawn:
        if s["layer"] != "edge":
            drawings.append({k: _moved(v, corner) if k in
                             ("points", "start", "mid", "end", "centre") else v
                             for k, v in s.items()})

    # --- the board
    general, rules = root.one("general"), project["board"]["design_settings"]
    board: Dict[str, Any] = {
        "format": BOARD_FORMAT, "outline": _moved(outline, corner),
        "thickness": general.num("thickness"), "layers": layers,
        "sheet": {"size": " ".join(root.one("paper").words), "origin": list(base.origin)}}
    general.done()
    title = root.one("title_block")
    if title:
        board["about"] = {k: title.word(n) for k, n in (
            ("title", "title"), ("date", "date"), ("revision", "rev"), ("company", "company"))
            if title.word(n)}
        comments = [c.words[1] for c in title.all("comment")]
        if comments:
            board["about"]["comments"] = comments
        title.done()
    stack = setup.one("stackup")
    if stack:
        stack.seen.add("layer")
        board["finish"] = {"copper": stack.word("copper_finish"),
                           "impedance_controlled": stack.flag("dielectric_constraints")}
        if stack.flag("edge_plating"):
            board["finish"]["edge_plated"] = True
        stack.done()
    board["mask"] = {
        "margin": setup.num("pad_to_mask_clearance") or 0.0,
        "min_web": setup.num("solder_mask_min_width") or 0.0,
        "bridges_in_footprints": setup.flag("allow_soldermask_bridges_in_footprints")}
    board["paste"] = {"margin": setup.num("pad_to_paste_clearance") or 0.0,
                      "ratio": setup.num("pad_to_paste_clearance_ratio") or 0.0}
    board["vias"] = _finish_of(setup)
    if "aux_axis_origin" in setup.kids:
        board["factory_origin"] = base.point(setup.nums("aux_axis_origin"))
    setup.done()
    board["limits"] = {k: rules["rules"][v] for k, v in LIMITS.items() if v in rules["rules"]}
    for key in set(rules["rules"]) - set(LIMITS.values()):
        lost.add("rules/" + key)
    for _ in rules.get("drc_exclusions") or ():
        lost.add("rules/accepted_violation")
    board["checks"] = dict(rules["rule_severities"])
    board["areas_round_outward"] = bool(rules.get("zones_allow_external_fillets"))
    board["classes"] = _classes(project, net_class, lost)
    board["pairs"] = _pairs(board["classes"], net_class)

    # --- the layout
    parts, footprints = _parts(root, base, lost)
    layout: Dict[str, Any] = {
        "format": LAYOUT_FORMAT, "inputs": {"kicad_board": "sha256:" + digest},
        "made_by": {"reader": "wyred-kicad " + __version__}, "parts": parts,
        "drawings": drawings, "texts": [], "tracks": [], "vias": [], "areas": [], "keepouts": []}
    for form in root.all("gr_text", "text"):
        made = _text(form, base, form.words[0], False)
        layout["texts"].append(made) if made else lost.add("text/layer")
    for form in root.all("segment", "track") + root.all("arc", "track"):
        start, end = base.point(form.nums("start")), base.point(form.nums("end"))
        step = {"through": base.point(form.nums("mid")), "to": end} if form.kind == "arc" else end
        track = {"net": form.word("net") or "", "layer": names[form.word("layer")],
                 "width": form.num("width"), "points": [start, step]}
        if form.flag("locked"):
            track["fixed"] = True
        form.done()
        layout["tracks"].append(track)
    for form in root.all("via", "via"):
        layout["vias"].append(_via(form, base, board["vias"]))
    for form in root.all("zone", "area"):
        kind, made = _area(form, base)
        layout[kind].append(made)
    root.done()
    for kind in ("drawings", "texts", "tracks", "vias", "areas", "keepouts"):
        layout[kind].sort(key=_order)      # KiCad's order follows its random identifiers
    return board, layout, {"format": FOOTPRINTS_FORMAT, "footprints": footprints}, lost.report()


def _via(form: _Form, base: _Frame, usual: Dict[str, Any]) -> Dict[str, Any]:
    ends = [base.layers[n] for n in form.one("layers").words]
    out: Dict[str, Any] = {"net": form.word("net") or "", "at": base.point(form.nums("at")),
                           "diameter": form.num("size"), "drill": form.num("drill")}
    if form.words:
        out["kind"] = form.words[0]
    if ends != ["top", "bottom"]:
        out["layers"] = ends
    for key, name in (("fixed", "locked"), ("free", "free")):
        if form.flag(name):
            out[key] = True
    if form.flag("remove_unused_layers"):
        out["unused_rings"] = "ends_only" if form.flag("keep_end_layers") else "removed"
    form.seen.add("keep_end_layers")
    finish = {k: v for k, v in _finish_of(form).items() if usual.get(k) != v}
    if finish:
        out["finish"] = finish
    form.done()
    return out


def _area(form: _Form, base: _Frame) -> Tuple[str, Dict[str, Any]]:
    layers = (form.one("layers") or form.one("layer")).words
    form.seen |= {"layer", "layers"}
    copper = [v for k, v in base.layers.items() if k.endswith(".Cu")]
    named = []
    for name in layers:
        named += {"*.Cu": copper, "F&B.Cu": ["top", "bottom"]}.get(name) or [base.layers[name]]
    out: Dict[str, Any] = {"layers": [n for n in copper if n in named]
                           + [n for n in named if n not in copper]}
    polygons = form.all("polygon")
    out["points"] = _path_of(polygons[0], base)
    if len(polygons) > 1:
        out["cutouts"] = [_path_of(p, base) for p in polygons[1:]]
    if form.word("name"):
        out["name"] = form.word("name")
    if form.flag("locked"):
        out["fixed"] = True
    rules = form.one("keepout")
    if rules:
        out["bars"] = [k for k, n in KEEPOUTS.items() if rules.word(n) == "not_allowed"]
        form.path = "keepout"
        form.done()
        return "keepouts", out
    connect, fill = form.one("connect_pads"), form.one("fill")
    out.update({
        "net": form.word("net") or "", "priority": int(form.num("priority") or 0),
        "clearance": connect.num("clearance"), "min_width": form.num("min_thickness"),
        "connect": {"yes": "solid", "no": "none", "thru_hole_only": "relief_through_only"}[
            connect.words[0]] if connect.words else "relief",
        "relief_gap": fill.num("thermal_gap"), "relief_width": fill.num("thermal_bridge_width")})
    smooth = fill.word("smoothing")
    if smooth:
        out["corners"] = {"shape": {"fillet": "round", "chamfer": "cut"}[smooth],
                          "size": fill.num("radius")}
    islands = int(fill.num("island_removal_mode") or 0)
    out["islands"] = {0: "remove", 1: "keep"}.get(islands) \
        or {"remove_below_mm2": fill.num("island_area_min")}
    fill.done()
    form.done()
    return "areas", out


def _parts(root: _Form, base: _Frame, lost: _Losses) -> Tuple[List[Any], Dict[str, Any]]:
    kicad = {v: k for k, v in PART_LAYERS.items()}
    made = []
    for form in root.all("footprint", "part"):
        made.append((form.words[0], *_part(form, base, kicad)))
    made.sort(key=lambda m: (re.sub(r"\d+", lambda n: n.group().zfill(6),
                                    m[1].get("designator", "")), m[1]["at"]))
    parts, footprints, roles = [], {}, set()
    for library, part, shape in made:
        shape["library"] = library
        key = library
        n = 1
        while key in footprints and not _same(footprints[key], shape):
            n += 1                         # a copy that was changed by hand on the board
            key = "%s#%d" % (library, n)
        footprints.setdefault(key, shape)
        stem = re.sub(r"\W+", "_", part.get("designator") or "part").strip("_").lower() or "part"
        role, n = stem, 1
        while role in roles:
            n += 1
            role = "%s_%d" % (stem, n)
        roles.add(role)
        parts.append({"role": role, "footprint": key, **part})
    return parts, footprints


def write_json(path: Path, value: Any) -> None:
    text = json.dumps(value, indent=1, sort_keys=True, ensure_ascii=False)
    # Keep short lists of plain values, such as points, on one line.
    text = re.sub(r"\[\s+((?:[^\[\]{}\"]|\"[^\"\\\n]*\")+?)\s+\]", lambda m: "[%s]" % re.sub(
        r"\s*\n\s*", " ", m.group(1)), text)
    path.write_text(text + "\n", encoding="utf-8")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m wyred_kicad.layout_read")
    ap.add_argument("board", type=Path)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--allow-loss", action="store_true",
                    help="write the files even when unknown content is left out")
    args = ap.parse_args(argv)
    try:
        *files, losses = read_board(args.board)
    except (LayoutReadError, OSError) as exc:
        print("LAYOUT READ ERROR: %s" % exc, file=sys.stderr)
        return 1
    unknown = [p for p, v in losses.items() if v["reason"] is None]
    for path, v in losses.items():
        print("left out: %-45s %5d  %s" % (path, v["count"], v["reason"] or "NOT SUPPORTED"))
    if unknown and not args.allow_loss:
        print("LAYOUT READ ERROR: content that is not supported: " + ", ".join(unknown),
              file=sys.stderr)
        return 1
    args.out.mkdir(parents=True, exist_ok=True)
    for kind, value in zip(("board", "layout", "footprints"), files):
        write_json(args.out / ("%s.%s.json" % (args.board.stem, kind)), value)
    print("wrote %s.{board,layout,footprints}.json" % os.path.join(args.out, args.board.stem))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
