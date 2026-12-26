"""Write a KiCad board from the three neutral layout files, and nothing else.

    python3 -m wyred_kicad.layout_write DIR/NAME --out DIR [--no-fill]

reads ``NAME.board.json``, ``NAME.layout.json`` and ``NAME.footprints.json`` (the form is
described in ``layout_read``) and writes ``NAME.kicad_pcb`` and ``NAME.kicad_pro``.

The same input always gives the same bytes: identifiers are made from what an item is
and its place in the list, never at random. The board text is written here, without
KiCad. KiCad is used only afterwards, to calculate the fill of the copper areas.

Nothing is guessed. An unknown word, a missing value, or a name that leads nowhere stops
the run with a message that says where it is. An optional word that is absent means
"not set"; it never stands for a number chosen here.
"""

from __future__ import annotations

import argparse
import difflib
import json
import math
import re
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from wyred_kicad.kicad_adapter import find_kicad_cli
from wyred_kicad.layout_read import (
    BOARD_FORMAT, BOARD_LAYERS, CLASS_KEYS, FOOTPRINTS_FORMAT, KEEPOUTS, LAYOUT_FORMAT, LIMITS,
    PAD_SHEETS, PART_LAYERS, PLANES, PURPOSES, VIA_FINISH, _turn180)

VERSION = "20260206"                       # KiCad 10
_IDS = uuid.UUID("5b0e2f0c-6f0e-5c53-9d38-1b6a3c1f7a10")
#: KiCad's fixed layer numbers; copper takes 0, 2 and 4, 6, 8 ...
_NUMBERS = {name: 2 * i + 1 for i, name in enumerate((
    "F.Mask", "B.Mask", "F.SilkS", "B.SilkS", "F.Adhes", "B.Adhes", "F.Paste", "B.Paste",
    "Dwgs.User", "Cmts.User", "Eco1.User", "Eco2.User", "Edge.Cuts", "Margin", "B.CrtYd",
    "F.CrtYd", "B.Fab", "F.Fab", *("User.%d" % i for i in range(1, 46))))}
_STACK_WORDS = {"print": "Silk Screen", "paste": "Solder Paste", "mask": "Solder Mask"}
#: Looks of a class in the schematic editor. KiCad wants them; a board does not use them.
_SCHEMATIC_STYLE = {"bus_width": 12, "wire_width": 6, "line_style": 0, "tuning_profile": "",
                    "pcb_color": "rgba(0, 0, 0, 0.000)", "schematic_color": "rgba(0, 0, 0, 0.000)"}


class LayoutError(Exception):
    """The input is not usable. The message says what and where."""


# --- checking ------------------------------------------------------------------------

def _keys(obj: Any, where: str, must: str, may: str = "") -> None:
    if not isinstance(obj, dict):
        raise LayoutError("%s: expected an object, got %r" % (where, obj))
    known = must.split() + may.split()
    for key in obj:
        if key not in known:
            near = difflib.get_close_matches(str(key), known, 1)
            raise LayoutError("%s: unknown word %r%s" % (
                where, key, "; did you mean %r?" % near[0] if near else ""))
    missing = [k for k in must.split() if k not in obj]
    if missing:
        raise LayoutError("%s: missing %s" % (where, ", ".join(missing)))


def _pick(table: Dict[Any, Any], key: Any, where: str, what: str) -> Any:
    try:
        return table[key]
    except (KeyError, TypeError):
        near = difflib.get_close_matches(str(key), [str(k) for k in table], 1)
        raise LayoutError("%s: no %s named %r%s" % (
            where, what, key, "; did you mean %r?" % near[0] if near else "")) from None


def _number(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise LayoutError("%s: expected a number, got %r" % (where, value))
    return value


def _positive(value: Any, where: str) -> float:
    if _number(value, where) <= 0:
        raise LayoutError("%s: must be more than zero, got %r" % (where, value))
    return value


def _xy(value: Any, where: str) -> List[float]:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise LayoutError("%s: expected a point [x, y], got %r" % (where, value))
    return [_number(v, where) for v in value]


# --- KiCad's text form ----------------------------------------------------------------

def _n(value: float) -> str:
    text = ("%.6f" % value).rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def _q(text: Any) -> str:
    return '"%s"' % str(text).replace("\\", "\\\\").replace('"', '\\"').replace(
        "\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")


def _f(head: str, *items: Any) -> str:
    """(head item item): numbers are formatted, strings are used as they are."""
    return "(%s)" % " ".join([head, *(_n(i) if isinstance(i, (int, float)) else i
                                      for i in items if i is not None)])


def _yes(value: Any) -> str:
    return "yes" if value else "no"


class _Frame:
    """Neutral coordinates -> KiCad ones. The opposite of ``layout_read._Frame``."""

    def __init__(self, layers: Dict[str, str], origin: Sequence[float] = (0.0, 0.0),
                 angle: float = 0.0, back: bool = False) -> None:
        self.layers, self.origin, self.angle, self.back = layers, origin, angle, back

    def xy(self, value: Any, where: str) -> Tuple[float, float]:
        x, y = _xy(value, where)
        return x + self.origin[0], self.origin[1] + (y if self.back else -y)

    def turn(self, degrees: float) -> float:
        return _turn180(self.angle + (-degrees if self.back else degrees))

    def layer(self, name: Any, where: str) -> str:
        return _pick(self.layers, name, where, "layer")

    def path(self, steps: Any, where: str, least: int = 3) -> str:
        """The (pts ...) of a polygon, with real arcs."""
        out, last = [], None
        for piece in _steps(steps, where, least):
            if len(piece) == 3:
                if last is not None:
                    out.pop()              # the arc states its own first point
                out.append(_f("arc", *(_f(k, *self.xy(p, where))
                                       for k, p in zip(("start", "mid", "end"), piece))))
                last = None
            else:
                last = piece[-1]
                out.append(_f("xy", *self.xy(last, where)))
        return _f("pts", *out)


def _steps(steps: Any, where: str, least: int) -> Iterable[List[Any]]:
    """The first point as [p], then [a, b] for a line and [a, middle, b] for an arc."""
    if not isinstance(steps, list) or not steps or isinstance(steps[0], dict):
        raise LayoutError("%s: a path starts with a point" % where)
    if len(steps) + sum(isinstance(s, dict) for s in steps) < least:
        raise LayoutError("%s: needs at least %d points" % (where, least))
    here = _xy(steps[0], where)
    yield [here]
    for i, step in enumerate(steps[1:], 1):
        spot = "%s, step %d" % (where, i)
        if isinstance(step, dict):
            _keys(step, spot, "through to")
            piece = [here, _xy(step["through"], spot), _xy(step["to"], spot)]
        else:
            piece = [here, _xy(step, spot)]
        here = piece[-1]
        yield piece


class _Writer:
    def __init__(self, board: Any, layout: Any, footprints: Any) -> None:
        self.board, self.layout = board, layout
        _keys(board, "board", "format outline thickness layers sheet mask paste vias limits "
              "checks areas_round_outward classes pairs", "about finish factory_origin check_reasons")
        _keys(layout, "layout", "format inputs made_by parts tracks vias areas keepouts texts "
              "drawings")
        _keys(footprints, "footprints", "format footprints")
        for name, value, want in (("board", board, BOARD_FORMAT), ("layout", layout, LAYOUT_FORMAT),
                                  ("footprints", footprints, FOOTPRINTS_FORMAT)):
            if value["format"] != want:
                raise LayoutError("%s: format is %r, this version reads %r"
                                  % (name, value["format"], want))
        self.footprints = footprints["footprints"]
        self.lines: List[str] = []
        for i, e in enumerate(board["layers"]):
            _keys(e, "board layer %r" % e.get("name", i), "name kind", " ".join(e))
            _pick({k: k for k in ("copper", "dielectric", *_STACK_WORDS)}, e["kind"],
                  "board layer %r" % e["name"], "kind")
        self.copper = [e["name"] for e in board["layers"] if e["kind"] == "copper"]
        if len(self.copper) < 2 or len(self.copper) % 2:
            raise LayoutError("board layers: an even number of copper layers is needed, got %d"
                              % len(self.copper))
        inner = ["In%d.Cu" % i for i in range(1, len(self.copper) - 1)]
        self.names = {**BOARD_LAYERS, **dict(zip(self.copper, ["F.Cu", *inner, "B.Cu"]))}
        _keys(board["sheet"], "board sheet", "size origin")
        self.page = _Frame(self.names, _xy(board["sheet"]["origin"], "board sheet origin"))
        self.nets = {pin["net"] for part in layout["parts"] if isinstance(part, dict)
                     for pin in part.get("pins", {}).values() if "net" in pin}

    def id(self, *what: Any) -> str:
        return _f("uuid", _q(uuid.uuid5(_IDS, "/".join(map(str, what)))))

    def net(self, name: Any, where: str) -> Optional[str]:
        """A net must be on some pin. "" states that a piece of copper has none."""
        if name == "":
            return None
        if name not in self.nets:
            _pick({n: 1 for n in self.nets}, name, where, "net")
        return _f("net", _q(name))

    # --- the board ---------------------------------------------------------------------

    def header(self) -> None:
        b = self.board
        self.lines += ["(version %s)" % VERSION, '(generator "wyred-kicad")',
                       _f("general", _f("thickness", _positive(b["thickness"], "board thickness")),
                          "(legacy_teardrops no)"),
                       _f("paper", *(_q(w) if i == 0 else w for i, w in
                                     enumerate(b["sheet"]["size"].split())))]
        about = b.get("about", {})
        _keys(about, "board about", "", "title date revision company comments")
        if about:
            self.lines.append(_f("title_block", *(
                _f(k, _q(about[n])) for k, n in (("title", "title"), ("date", "date"),
                                                 ("rev", "revision"), ("company", "company"))
                if n in about), *(_f("comment", i, _q(c))
                                  for i, c in enumerate(about.get("comments", ()), 1))))
        self.layer_table()
        self.setup()

    def layer_table(self) -> None:
        rows: List[str] = []
        listed: Dict[str, Any] = {}
        stack: List[Any] = []
        seen: set = set()
        for e in self.board["layers"]:
            where = "board layer %r" % e["name"]
            kind = e["kind"]
            _keys(e, where, "name kind" + {"copper": " use", "dielectric": " make mm material"}
                  .get(kind, ""), "title colour material epsilon_r loss_tangent "
                  + ("copper_mm" if kind == "copper" else "mm"))
            if e["name"] in seen:
                raise LayoutError("%s: listed twice" % where)
            seen.add(e["name"])
            if kind == "dielectric":
                stack.append((e, "dielectric %d" % (sum(s[0]["kind"] == "dielectric"
                                                        for s in stack) + 1), e["make"]))
                continue
            kicad = self.page.layer(e["name"], where)
            listed[kicad] = e
            face = "Top " if kicad[0] == "F" else "Bottom "
            stack.append((e, kicad, "copper" if kind == "copper" else face + _STACK_WORDS[kind]))
        used = {self.names.get(x.get("layer")) for x in
                self.layout["drawings"] + self.layout["texts"]}
        for i, name in enumerate(self.copper):
            kicad = self.names[name]
            number = 0 if i == 0 else 2 if kicad == "B.Cu" else 2 * i + 2
            use = _pick({k: k for k in ("signal", "power", "mixed", "jumper")},
                        listed[kicad]["use"], "board layer %r" % name, "use")
            rows.append(_f(str(number), _q(kicad), use, self.title(listed[kicad])))
        for kicad, number in _NUMBERS.items():
            if not kicad.startswith("User.") or kicad in used or kicad in listed:
                rows.append(_f(str(number), _q(kicad), "user", self.title(listed.get(kicad, {}))))
        self.lines.append(_f("layers", *rows))
        built = [s for s in stack if s[0]["kind"] == "dielectric"]
        if built and len(built) != len(self.copper) - 1:
            raise LayoutError("board layers: %d copper layers need %d dielectric layers between "
                              "them, or none at all" % (len(self.copper), len(self.copper) - 1))
        self.stack = stack if built else []

    @staticmethod
    def title(entry: Dict[str, Any]) -> Optional[str]:
        return _q(entry["title"]) if "title" in entry else None

    def finish_of(self, obj: Any, where: str) -> List[str]:
        _keys(obj, where, "", " ".join([*VIA_FINISH, "capped", "filled"]))
        out = []
        for key, name in VIA_FINISH.items():
            if key in obj:
                for side in obj[key]:
                    _pick({"top": 1, "bottom": 1}, side, where + " " + key, "side")
                out.append(_f(name, _f("front", _yes("top" in obj[key])),
                              _f("back", _yes("bottom" in obj[key]))))
        return out + [_f(name, _yes(obj[key])) for key, name in
                      (("capped", "capping"), ("filled", "filling")) if key in obj]

    def setup(self) -> None:
        b, out = self.board, []
        if self.stack:
            _keys(b.get("finish"), "board finish", "copper impedance_controlled",
                  "edge_plated")
            rows = []
            for e, name, kind in self.stack:
                mm = e.get("copper_mm" if e["kind"] == "copper" else "mm")
                rows.append(_f("layer", _q(name), _f("type", _q(kind)),
                               _f("color", _q(e["colour"])) if "colour" in e else None,
                               _f("thickness", mm) if mm is not None else None,
                               _f("material", _q(e["material"])) if "material" in e else None,
                               *(_f(k, e[k]) for k in ("epsilon_r", "loss_tangent") if k in e)))
            finish = b["finish"]
            out.append(_f("stackup", *rows, _f("copper_finish", _q(finish["copper"])),
                          _f("dielectric_constraints", _yes(finish["impedance_controlled"])),
                          "(edge_plating yes)" if finish.get("edge_plated") else None))
        elif "finish" in b:
            raise LayoutError("board finish: KiCad keeps it with the stack-up, so the layers "
                              "need their dielectrics too")
        _keys(b["mask"], "board mask", "margin min_web bridges_in_footprints")
        _keys(b["paste"], "board paste", "margin ratio")
        out += [_f("pad_to_mask_clearance", _number(b["mask"]["margin"], "board mask margin")),
                _f("solder_mask_min_width", _number(b["mask"]["min_web"], "board mask min_web")),
                _f("pad_to_paste_clearance", _number(b["paste"]["margin"], "board paste margin")),
                _f("pad_to_paste_clearance_ratio", _number(b["paste"]["ratio"], "board paste")),
                _f("allow_soldermask_bridges_in_footprints",
                   _yes(b["mask"]["bridges_in_footprints"])),
                *self.finish_of(b["vias"], "board vias")]
        if "factory_origin" in b:
            out.append(_f("aux_axis_origin", *self.page.xy(b["factory_origin"], "factory_origin")))
        self.lines.append(_f("setup", *out))

    def outline(self) -> None:
        edge = self.board["outline"]
        _keys(edge, "outline", "line", "points centre radius corner cutouts")
        width = _positive(edge["line"], "outline line")
        for i, loop in enumerate([edge, *edge.get("cutouts", ())]):
            where = "outline cutout %d" % (i - 1) if i else "outline"
            if i:
                _keys(loop, where, "", "points centre radius corner")
            if "centre" in loop:
                _keys(loop, where, "centre radius", "line cutouts")
                shapes = [{"kind": "circle", "centre": loop["centre"], "radius": loop["radius"]}]
            else:
                if "points" not in loop:
                    raise LayoutError("%s: missing points, or centre and radius" % where)
                pieces = list(_steps(_rounded(loop, where), where, 3))[1:]
                first = pieces[0][0]
                if math.dist(pieces[-1][-1], first) > 1e-6:
                    pieces.append([pieces[-1][-1], first])
                shapes = [{"kind": "line", "points": p} if len(p) == 2 else
                          dict(zip(("kind", "start", "mid", "end"), ("arc", *p))) for p in pieces]
            for j, shape in enumerate(shapes):
                self.lines.append(self.shape(dict(shape, layer="edge", width=width), "gr",
                                             self.page, where, ("outline", i, j)))

    # --- drawings and texts --------------------------------------------------------------

    def shape(self, s: Dict[str, Any], prefix: str, frame: _Frame, where: str,
              ident: Sequence[Any]) -> str:
        needs = {"line": "points", "arc": "start mid end", "circle": "centre radius",
                 "polygon": "points"}
        kind = s.get("kind") if isinstance(s, dict) else None
        _keys(s, where, "kind layer width " + _pick(needs, kind, where, "kind of drawing"),
              "filled style net fixed")
        if kind == "line":
            if len(s["points"]) != 2:
                raise LayoutError("%s: a line has two points" % where)
            shape = [_f(k, *frame.xy(p, where)) for k, p in zip(("start", "end"), s["points"])]
        elif kind == "arc":
            shape = [_f(k, *frame.xy(s[k], where)) for k in ("start", "mid", "end")]
        elif kind == "circle":
            x, y = frame.xy(s["centre"], where)
            shape = [_f("center", x, y), _f("end", x + _positive(s["radius"], where), y)]
        else:
            shape = [frame.path(s["points"], where)]
        if _number(s["width"], where) < 0:
            raise LayoutError("%s: width is negative" % where)
        style = _pick({k: k for k in ("solid", "dash", "dot", "dash_dot", "dash_dot_dot")},
                      s.get("style", "solid"), where, "line style")
        return _f(prefix + "_" + kind.replace("polygon", "poly"), *shape,
                  _f("stroke", _f("width", s["width"]), _f("type", style)),
                  _f("fill", _yes(s.get("filled"))) if kind in ("circle", "polygon") else None,
                  "(locked yes)" if s.get("fixed") else None,
                  _f("layer", _q(frame.layer(s["layer"], where))),
                  self.net(s["net"], where) if "net" in s else None, self.id(*ident))

    def text(self, t: Dict[str, Any], head: str, frame: _Frame, where: str,
             ident: Sequence[Any], in_part: bool = False) -> str:
        _keys(t, where, "text layer at angle size", "width align mirrored bold italic font "
              "line_spacing knockout fixed" + (" upright kind" if in_part else ""))
        angle = _number(t["angle"], where)
        angle = _turn180(frame.angle + (180 - angle if frame.back else angle))
        if t.get("upright"):               # KiCad's rule: never upside down
            angle = angle - 180 if angle > 90 else angle + 180 if angle <= -90 else angle
        across, down = t.get("align", ("centre", "centre"))
        just = [_pick({"left": "left", "right": "right", "centre": None}, across, where, "align"),
                _pick({"top": "top", "bottom": "bottom", "centre": None}, down, where, "align"),
                # KiCad turns the writing over only on layers that belong to one side.
                "mirror" if bool(t.get("mirrored")) != (
                    frame.back and t["layer"].startswith(("front_", "back_"))) else None]
        size = [_positive(v, where + " size") for v in _xy(t["size"], where)]
        return _f(head, _f("at", *frame.xy(t["at"], where), angle),
                  "(unlocked yes)" if in_part and not t.get("upright") else None,
                  _f("layer", _q(frame.layer(t["layer"], where)),
                     "knockout" if t.get("knockout") else None),
                  "(locked yes)" if t.get("fixed") else None, self.id(*ident),
                  _f("effects", _f("font", _f("face", _q(t["font"])) if "font" in t else None,
                                   _f("size", size[1], size[0]),
                                   _f("line_spacing", t["line_spacing"])
                                   if "line_spacing" in t else None,
                                   _f("thickness", t["width"]) if "width" in t else None,
                                   "(bold yes)" if t.get("bold") else None,
                                   "(italic yes)" if t.get("italic") else None),
                     _f("justify", *just) if any(just) else None))

    # --- parts ------------------------------------------------------------------------------

    def part(self, p: Dict[str, Any], where: str) -> None:
        _keys(p, where, "role footprint designator value at angle side fixed fitted fields marks "
              "pins", "in_parts_list in_placement_file in_circuit because")
        shape = _pick(self.footprints, p["footprint"], where, "footprint")
        spot = "footprint %r" % p["footprint"]
        _keys(shape, spot, "pads drawings library", "description keywords mount no_courtyard "
              "mask_bridges repeated_pads_join joined_pads models")
        back = _pick({"top": False, "bottom": True}, p["side"], where, "side")
        angle = _turn180(_number(p["angle"], where + " angle"))
        swap = {"F": "B", "B": "F"} if back else {"F": "F", "B": "B"}
        frame = _Frame({k: swap[v[0]] + v[1:] if v[:2] in ("F.", "B.") else v
                        for k, v in PART_LAYERS.items()}, angle=angle, back=back)
        role = p["role"]
        attr = [_pick({"smd": "smd", "through": "through_hole", None: None}, shape.get("mount"),
                      spot, "mount"),
                "allow_missing_courtyard" if shape.get("no_courtyard") else None,
                "allow_soldermask_bridges" if shape.get("mask_bridges") else None,
                None if p["fitted"] else "dnp",
                None if p.get("in_parts_list", True) else "exclude_from_bom",
                None if p.get("in_placement_file", True) else "exclude_from_pos_files",
                None if p.get("in_circuit", True) else "board_only"]
        rows = [_f("layer", _q(swap["F"] + ".Cu")), self.id("part", role),
                "(locked yes)" if p["fixed"] else None,
                _f("at", *self.page.xy(p["at"], where), angle),
                _f("descr", _q(shape["description"])) if "description" in shape else None,
                _f("tags", _q(shape["keywords"])) if "keywords" in shape else None]
        rows += self.fields(p, frame, where)
        rows.append(_f("attr", *attr) if any(attr) else None)
        rows.append(_f("duplicate_pad_numbers_are_jumpers", _yes(shape.get("repeated_pads_join"))))
        if "joined_pads" in shape:
            rows.append(_f("net_tie_pad_groups", *(_q(", ".join(g)) for g in shape["joined_pads"])))
        for i, d in enumerate(shape["drawings"]):
            at = "%s drawing %d" % (spot, i)
            if isinstance(d, dict) and d.get("kind") == "text":
                rows.append(self.text(d, "fp_text user %s" % _q(_unwords(d.get("text", ""))), frame,
                                      at, ("part", role, "drawing", i), True))
            else:
                rows.append(self.shape(d, "fp", frame, at, ("part", role, "drawing", i)))
        numbers = {pad.get("number") for pad in shape["pads"]}
        for number, pin in p["pins"].items():
            _pick({n: 1 for n in numbers}, number, where, "pad")
            _keys(pin, "%s pin %r" % (where, number), "", "net name kind")
        for i, pad in enumerate(shape["pads"]):
            rows.append(self.pad(pad, p["pins"].get(pad.get("number"), {}), frame,
                                 "%s pad %d" % (spot, i), ("part", role, "pad", i)))
        for m in shape.get("models", ()):
            _keys(m, spot + " model", "file offset turn scale", "hidden")
            rows.append(_f("model", _q(m["file"]), "(hide yes)" if m.get("hidden") else None,
                           *(_f(k, _f("xyz", *m[n])) for k, n in
                             (("offset", "offset"), ("scale", "scale"), ("rotate", "turn")))))
        self.lines.append(_f("footprint", _q(shape["library"]), *rows))

    def fields(self, p: Dict[str, Any], frame: _Frame, where: str) -> List[str]:
        """The part's words. Each is hidden unless a mark shows it."""
        shown = {}
        for i, mark in enumerate(p["marks"]):
            at = "%s mark %d" % (where, i)
            text = mark.get("text") if isinstance(mark, dict) else None
            name = {"{reference}": "Reference", "{value}": "Value"}.get(text)
            if name is None:
                found = re.fullmatch(r"\{field:(.+)\}", str(text))
                if not found:
                    raise LayoutError("%s: text must be {reference}, {value} or {field:NAME}, "
                                      "got %r" % (at, text))
                name = found.group(1)
                _pick(p["fields"], name, at, "field")
            if name in shown:
                raise LayoutError("%s: %s is already shown by another mark" % (at, text))
            shown[name] = (mark, at)
        out = []
        for name, value in (("Reference", p["designator"]), ("Value", p["value"]),
                            *p["fields"].items()):
            head = "property %s %s" % (_q(name), _q(value))
            if name in shown:
                out.append(self.text(shown[name][0], head, frame, shown[name][1],
                                     ("part", p["role"], "field", name), True))
            else:                          # never seen, so its place carries no information
                out.append(_f(head, "(at 0 0 0)", _f("layer", _q(frame.layers["front_fab"])),
                              "(hide yes)", self.id("part", p["role"], "field", name),
                              "(effects (font (size 1 1) (thickness 0.15)))"))
        return out

    def pad(self, pad: Dict[str, Any], pin: Dict[str, str], frame: _Frame, where: str,
            ident: Sequence[Any]) -> str:
        kinds = {"smd": "smd", "through": "thru_hole", "edge": "thru_hole", "hole": "np_thru_hole"}
        shapes = {"circle": "", "rect": "", "oval": "", "roundrect": "corner_ratio",
                  "trapezoid": "delta", "chamfer": "chamfer", "custom": "polygons anchor"}
        kind = pad.get("kind") if isinstance(pad, dict) else None
        attribute = _pick(kinds, kind, where, "kind of pad")
        shape = pad.get("shape")
        extra = _pick(shapes, shape, where, "pad shape")
        _keys(pad, where, "number shape at angle size kind %s %s" % (
            extra, "" if kind == "smd" else "drill"),
            "copper mask paste print mask_margin paste_margin paste_ratio clearance plane purpose "
            "offset relief_angle relief_width relief_gap unused_rings"
            + (" corner_ratio" if shape == "chamfer" else ""))
        flip = -1 if frame.back else 1
        size = [_positive(v, where + " size") for v in _xy(pad["size"], where)]
        out: List[Any] = [_f("at", *frame.xy(pad["at"], where),
                             frame.turn(_number(pad["angle"], where))), _f("size", *size)]
        if shape == "trapezoid":
            out.append(_f("rect_delta", pad["delta"][0], flip * pad["delta"][1]))
        shift = pad["drill"].get("offset") if kind != "smd" else pad.get("offset")
        move = _f("offset", -shift[0], flip * shift[1]) if shift and any(shift) else None
        if kind != "smd":
            _keys(pad["drill"], where + " drill", "shape size offset")
            slot = _pick({"round": None, "slot": "oval"}, pad["drill"]["shape"], where, "drill")
            hole = [_positive(v, where + " drill") for v in _xy(pad["drill"]["size"], where)]
            if not slot and hole[0] != hole[1]:
                raise LayoutError("%s: a round drill has two equal sizes" % where)
            out.append(_f("drill", slot, *(hole if slot else hole[:1]), move))
        elif move:
            out.append(_f("drill", move))
        purpose = "castellated" if kind == "edge" else pad.get("purpose")
        if purpose == "contact":
            attribute = "connect"
        elif purpose:
            out.append(_f("property", _pick({**PURPOSES, "castellated": "pad_prop_castellated"},
                                            purpose, where, "purpose")))
        layers = []
        for key, end in PAD_SHEETS.items():
            sides = pad.get(key, ())
            for side in sides:
                _pick({"front": 1, "back": 1, **({"inner": 1} if key == "copper" else {})}, side,
                      "%s %s" % (where, key), "side")
            if key == "copper" and not sides and kind == "hole":
                sides = ("inner",)         # a bare hole goes through every layer
            letters = {"front": "B" if frame.back else "F", "back": "F" if frame.back else "B",
                       "inner": "*"}
            both = "inner" in sides or (key != "copper" and len(sides) == 2)
            layers += [_q("*" + end)] if both else [_q(letters[s] + end) for s in sides]
        out.append(_f("layers", *layers))
        if "unused_rings" in pad:
            out += _rings(pad["unused_rings"], where)
        if "corner_ratio" in pad or shape == "chamfer":
            out.append(_f("roundrect_rratio", pad.get("corner_ratio", 0)))
        if shape == "chamfer":
            _keys(pad["chamfer"], where + " chamfer", "ratio corners")
            turned = {"top": "bottom", "bottom": "top"} if frame.back else {}
            out += [_f("chamfer_ratio", pad["chamfer"]["ratio"]), _f("chamfer", *(
                "%s_%s" % (turned.get(a, a), b)
                for a, b in (c.split("_") for c in pad["chamfer"]["corners"])))]
        if "net" in pin:
            out.append(self.net(pin["net"], where))
        out += [_f(k, _q(pin[n])) for k, n in (("pinfunction", "name"), ("pintype", "kind"))
                if n in pin]
        for key, name in (("mask_margin", "solder_mask_margin"),
                          ("paste_margin", "solder_paste_margin"),
                          ("paste_ratio", "solder_paste_margin_ratio"), ("clearance", "clearance")):
            if key in pad:
                out.append(_f(name, _number(pad[key], "%s %s" % (where, key))))
        if "plane" in pad:
            out.append(_f("zone_connect", _pick(PLANES, pad["plane"], where, "plane")))
        out += [_f(name, pad[key]) for key, name in (
            ("relief_width", "thermal_bridge_width"), ("relief_angle", "thermal_bridge_angle"),
            ("relief_gap", "thermal_gap")) if key in pad]
        if shape == "custom":
            own = _Frame({}, back=frame.back)
            out += [_f("options", "(clearance outline)", _f("anchor", _pick(
                {"rect": "rect", "circle": "circle"}, pad["anchor"], where, "anchor"))),
                _f("primitives", *(_f("gr_poly", own.path(p, where), "(width 0)", "(fill yes)")
                                   for p in pad["polygons"]))]
        return _f("pad", _q(pad["number"]), attribute,
                  "roundrect" if shape == "chamfer" else shape, *out, self.id(*ident))

    # --- copper --------------------------------------------------------------------------------

    def track(self, t: Dict[str, Any], i: int) -> None:
        where = "track %d" % i
        _keys(t, where, "net layer width points", "fixed because")
        layer = self.copper_layer(t["layer"], where)
        for j, piece in enumerate(list(_steps(t["points"], where, 2))[1:]):
            names = ("start", "end") if len(piece) == 2 else ("start", "mid", "end")
            self.lines.append(_f(
                "segment" if len(piece) == 2 else "arc",
                *(_f(k, *self.page.xy(p, where)) for k, p in zip(names, piece)),
                _f("width", _positive(t["width"], where + " width")),
                "(locked yes)" if t.get("fixed") else None, _f("layer", _q(layer)),
                self.net(t["net"], where), self.id("track", i, j)))

    def copper_layer(self, name: Any, where: str) -> str:
        return _pick({n: self.names[n] for n in self.copper}, name, where, "copper layer")

    def via(self, v: Dict[str, Any], i: int) -> None:
        where = "via %d" % i
        _keys(v, where, "net at diameter drill", "layers kind fixed free unused_rings finish because")
        kind = _pick({None: None, "blind": "blind", "micro": "micro", "buried": "buried"},
                     v.get("kind"), where, "kind of via")
        if _positive(v["drill"], where + " drill") >= _positive(v["diameter"], where + " diameter"):
            raise LayoutError("%s: the drill is as large as the via" % where)
        ends = [self.copper_layer(n, where)
                for n in v.get("layers", (self.copper[0], self.copper[-1]))]
        self.lines.append(_f(
            "via", kind, _f("at", *self.page.xy(v["at"], where)), _f("size", v["diameter"]),
            _f("drill", v["drill"]), _f("layers", *map(_q, ends)),
            *(_rings(v["unused_rings"], where) if "unused_rings" in v else ()),
            "(locked yes)" if v.get("fixed") else None, "(free yes)" if v.get("free") else None,
            *self.finish_of(v.get("finish", {}), where + " finish"),
            self.net(v["net"], where), self.id("via", i)))

    def area(self, a: Dict[str, Any], i: int, keepout: bool) -> None:
        where = "%s %d" % ("keepout" if keepout else "area", i)
        shared = "layers points"
        if keepout:
            _keys(a, where, shared + " bars", "cutouts name fixed because")
            for word in a["bars"]:
                _pick(KEEPOUTS, word, where, "thing to bar")
            rules = [_f("keepout", *(_f(n, "not_allowed" if k in a["bars"] else "allowed")
                                     for k, n in KEEPOUTS.items()))]
            head, fill = ["(connect_pads (clearance 0))", "(min_thickness 0.25)"], []
        else:
            _keys(a, where, shared + " net priority clearance min_width connect relief_gap "
                  "relief_width islands", "cutouts name fixed corners because")
            rules = []
            mode = _pick({"relief": None, "solid": "yes", "none": "no",
                          "relief_through_only": "thru_hole_only"}, a["connect"], where, "connect")
            head = [_f("priority", str(a["priority"])),
                    _f("connect_pads", mode, _f("clearance", _number(a["clearance"], where))),
                    _f("min_thickness", _positive(a["min_width"], where + " min_width"))]
            fill = [_f("thermal_gap", _number(a["relief_gap"], where)),
                    _f("thermal_bridge_width", _number(a["relief_width"], where))]
            if "corners" in a:
                _keys(a["corners"], where + " corners", "shape size")
                fill += [_f("smoothing", _pick({"round": "fillet", "cut": "chamfer"},
                                               a["corners"]["shape"], where, "corner shape")),
                         _f("radius", a["corners"]["size"])]
            if isinstance(a["islands"], dict):
                _keys(a["islands"], where + " islands", "remove_below_mm2")
                fill += ["(island_removal_mode 2)",
                         _f("island_area_min", a["islands"]["remove_below_mm2"])]
            else:
                fill.append(_f("island_removal_mode", _pick(
                    {"remove": "0", "keep": "1"}, a["islands"], where, "choice for islands")))
        layers = [self.page.layer(n, where) for n in a["layers"]]    # also mask or lettering
        if not layers:
            raise LayoutError("%s: no layers" % where)
        self.lines.append(_f(
            "zone", None if keepout else self.net(a["net"], where),
            "(locked yes)" if a.get("fixed") else None, _f("layers", *map(_q, layers)),
            self.id("keepout" if keepout else "area", i),
            _f("name", _q(a["name"])) if "name" in a else None, "(hatch edge 0.5)", *head, *rules,
            _f("fill", *fill) if fill else None,
            *(_f("polygon", self.page.path(p, where)) for p in [a["points"], *a.get("cutouts", ())])))

    # --- the files ------------------------------------------------------------------------------

    def pcb(self) -> str:
        lay = self.layout
        self.header()
        roles: set = set()
        for i, p in enumerate(lay["parts"]):
            role = p.get("role") if isinstance(p, dict) else None
            if role in roles:
                raise LayoutError("part %d: role %r is used twice" % (i, role))
            roles.add(role)
            self.part(p, "part %r" % (role or i))
        self.outline()
        for i, d in enumerate(lay["drawings"]):
            self.lines.append(self.shape(d, "gr", self.page, "drawing %d" % i, ("drawing", i)))
        for i, t in enumerate(lay["texts"]):
            self.lines.append(self.text(t, "gr_text %s" % _q(t.get("text", "")), self.page,
                                        "text %d" % i, ("text", i)))
        for i, t in enumerate(lay["tracks"]):
            self.track(t, i)
        for i, v in enumerate(lay["vias"]):
            self.via(v, i)
        for i, a in enumerate(lay["areas"]):
            self.area(a, i, False)
        for i, a in enumerate(lay["keepouts"]):
            self.area(a, i, True)
        return "(kicad_pcb\n\t%s\n)\n" % "\n\t".join(self.lines + ["(embedded_fonts no)"])

    def project(self, name: str) -> str:
        b, classes, owner = self.board, [], {}
        _keys(b["limits"], "board limits", " ".join(LIMITS))
        for i, c in enumerate(b["classes"]):
            where = "class %r" % (c.get("name", i) if isinstance(c, dict) else i)
            _keys(c, where, "name nets " + " ".join(CLASS_KEYS), "neck")
            if (c["nets"] == "others") != (c["name"] == "Default"):
                raise LayoutError('%s: the class named "Default", and only that one, has '
                                  'nets "others"' % where)
            for net in c["nets"] if c["nets"] != "others" else ():
                self.net(net, where)
                if net in owner:
                    raise LayoutError("%s: net %r is already in class %r"
                                      % (where, net, owner[net]["name"]))
                owner[net] = c
            classes.append({"name": c["name"], "priority": 2147483647 if c["nets"] == "others" else i,
                            **_SCHEMATIC_STYLE,
                            **{v: _number(c[k], where) for k, v in CLASS_KEYS.items()}})
        usual = [c for c in b["classes"] if c["nets"] == "others"]
        if len(usual) != 1:
            raise LayoutError('board classes: exactly one class must be named "Default"')
        for i, p in enumerate(b["pairs"]):
            self.pair(p, "pair %d" % i, owner, usual[0])
        for code, level in b["checks"].items():
            _pick({"error": 1, "warning": 1, "ignore": 1}, level, "check %r" % code, "level")
        return json.dumps({
            "board": {"design_settings": {
                "meta": {"version": 2}, "rule_severities": b["checks"],
                "rules": {v: b["limits"][k] for k, v in LIMITS.items()},
                "zones_allow_external_fillets": bool(b["areas_round_outward"])}},
            "meta": {"filename": name + ".kicad_pro", "version": 3},
            "net_settings": {"classes": classes, "meta": {"version": 5},
                             "netclass_assignments": {n: [c["name"]] for n, c in owner.items()},
                             "netclass_patterns": []},
        }, indent=2, sort_keys=True) + "\n"

    def pair(self, p: Dict[str, Any], where: str, owner: Dict[str, Any], usual: Any) -> None:
        """KiCad keeps a pair's sizes in its net class and finds the pair by its names."""
        _keys(p, where, "nets width gap")
        for net in p["nets"]:
            self.net(net, where)
            c = owner.get(net, usual)
            if (c["pair_width"], c["pair_gap"]) != (p["width"], p["gap"]):
                raise LayoutError("%s: KiCad keeps pair sizes per class, and class %r says width "
                                  "%s, gap %s" % (where, c["name"], c["pair_width"], c["pair_gap"]))
        a, b = p["nets"]
        if not any(a.endswith(x) and b == a[:-len(x)] + y
                   for x, y in (("+", "-"), ("P", "N"), ("-", "+"), ("N", "P"))):
            raise LayoutError("%s: KiCad only knows a pair by names that differ in a last +/- "
                              "or P/N, not %r and %r" % (where, a, b))


def _unwords(text: str) -> str:
    return text.replace("{reference}", "${REFERENCE}").replace("{value}", "${VALUE}")


def _rings(word: Any, where: str) -> List[str]:
    ends = _pick({"removed": False, "ends_only": True}, word, where, "choice for unused_rings")
    return ["(remove_unused_layers yes)", _f("keep_end_layers", _yes(ends))]


def _rounded(loop: Dict[str, Any], where: str) -> List[Any]:
    """Apply ``corner``: every corner becomes an arc of that radius."""
    points = loop["points"]
    if "corner" not in loop:
        return points
    radius = _positive(loop["corner"], where + " corner")
    if any(isinstance(p, dict) for p in points):
        raise LayoutError("%s: corner works only on straight edges" % where)
    points = [_xy(p, where) for p in points]
    out: List[Any] = []
    for i, p in enumerate(points):
        a, b = points[i - 1], points[(i + 1) % len(points)]
        la, lb = math.dist(a, p), math.dist(b, p)
        if not la or not lb:
            raise LayoutError("%s: the same point twice" % where)
        u, v = [(a[k] - p[k]) / la for k in (0, 1)], [(b[k] - p[k]) / lb for k in (0, 1)]
        half = math.acos(max(-1.0, min(1.0, u[0] * v[0] + u[1] * v[1]))) / 2
        if half > math.pi / 2 - 1e-6:
            continue                       # not a corner
        cut = radius / math.tan(half)
        if cut > min(la, lb) / 2 + 1e-9:
            raise LayoutError("%s: corner %s does not fit at %r" % (where, radius, p))
        mid = [u[k] + v[k] for k in (0, 1)]
        reach = (radius / math.sin(half) - radius) / math.hypot(*mid)
        out += [[p[k] + u[k] * cut for k in (0, 1)],
                {"through": [p[k] + mid[k] * reach for k in (0, 1)],
                 "to": [p[k] + v[k] * cut for k in (0, 1)]}]
    return out


def write_board(board: Any, layout: Any, footprints: Any, name: str) -> Tuple[str, str]:
    """The text of NAME.kicad_pcb (its copper areas not filled yet) and NAME.kicad_pro."""
    try:
        writer = _Writer(board, layout, footprints)
        return writer.pcb(), writer.project(name)
    except (AttributeError, TypeError, LookupError, ValueError) as exc:
        raise LayoutError("a value is missing or has the wrong form: %r" % exc) from exc


def fill(pcb: Path, cli: Optional[str] = None) -> None:
    """Let KiCad calculate the copper areas and save the board in its own form."""
    cli = cli or find_kicad_cli()
    if cli is None:
        raise LayoutError("kicad-cli was not found, so the copper areas cannot be filled")
    report = pcb.with_suffix(".fill.json")
    proc = subprocess.run([cli, "pcb", "drc", "--refill-zones", "--save-board", "--format", "json",
                           "-o", str(report), str(pcb)], text=True, timeout=300,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if proc.returncode != 0 or not report.is_file():
        raise LayoutError("KiCad could not fill %s: %s" % (pcb.name, proc.stdout.strip()[-300:]))
    report.unlink()


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m wyred_kicad.layout_write")
    ap.add_argument("stem", type=Path, help="DIR/NAME, without .board.json")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--no-fill", action="store_true", help="leave the copper areas empty")
    args = ap.parse_args(argv)
    name = args.stem.name
    try:
        files = []
        for kind in ("board", "layout", "footprints"):
            path = args.stem.parent / ("%s.%s.json" % (name, kind))
            try:
                files.append(json.loads(path.read_text(encoding="utf-8")))
            except ValueError as exc:
                raise LayoutError("%s is not JSON: %s" % (path.name, exc)) from exc
        pcb, project = write_board(*files, name)
        args.out.mkdir(parents=True, exist_ok=True)
        target = args.out / (name + ".kicad_pcb")
        target.write_text(pcb, encoding="utf-8")
        target.with_suffix(".kicad_pro").write_text(project, encoding="utf-8")
        if not args.no_fill:
            fill(target)
    except (LayoutError, OSError) as exc:
        print("LAYOUT WRITE ERROR: %s" % exc, file=sys.stderr)
        return 1
    print("wrote %s and .kicad_pro" % target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
