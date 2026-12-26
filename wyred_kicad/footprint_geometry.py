"""Write the full geometry of footprints as neutral JSON.

    python3 -m wyred_kicad.footprint_geometry --out G.json
        --board NAME ROOT PCB [LIBRARY.pretty ...]   (repeat for each board)
        [--also LIBRARY:NAME ...]

PCB and the libraries are paths below ROOT; ROOT itself is never written out. For
every footprint on a board this lists each copy that exists: KiCad's installed
library, the board's own library folders, and the copy embedded in the board. It
does not choose between them; wyred-parts does. --also adds installed footprints
that no board uses.

Units are mm, x right, y up, angles anticlockwise, for a part on the top. KiCad undoes
each placement itself (side, angle, position). Anything the format cannot express
stops the run, except drawings on other layers, which are counted in "left_out".

Runs itself again under KiCad's bundled Python. Exit 0 on success, 1 on a problem.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional

FORMAT = "wyred.footprint-geometry/1"
LIBRARY_ENV = "WYRED_KICAD_FOOTPRINTS"
LIBRARY_FALLBACK = ("/Applications/KiCad/KiCad.app/Contents/SharedSupport/"
                    "footprints")

_DRAWING_LAYERS = {"F_SilkS": "front_print", "B_SilkS": "back_print",
                   "F_Fab": "front_fab", "F_CrtYd": "front_courtyard",
                   "B_CrtYd": "back_courtyard", "F_Mask": "front_mask",
                   "B_Mask": "back_mask", "F_Cu": "front_copper"}


class GeometryError(Exception):
    """The source says something the neutral format cannot carry."""


def _mm(value: int) -> float:
    """Nanometres to mm, exact, and never "-0.0"."""
    return round(value / 1e6, 6) + 0.0


def _point(vec: Any) -> List[float]:
    return [_mm(vec.x), _mm(-vec.y)]


def _angle(degrees: float) -> float:
    """In (-180, 180]. KiCad also counts anticlockwise as seen on the screen."""
    turned = round(degrees, 6) % 360
    return (turned - 360 if turned > 180 else turned) + 0.0


def _own_or_footprint(pad: Any, footprint: Any, name: str) -> Any:
    """A pad's own setting, else its footprint's, else None (the board decides)."""
    own = getattr(pad, name)()
    return own if own is not None else getattr(footprint, name)()


def pad_record(pcbnew: Any, footprint: Any, pad: Any) -> Dict[str, Any]:
    where = "%s pad %r" % (footprint.GetFPIDAsString(), pad.GetNumber())
    shapes = {pcbnew.PAD_SHAPE_CIRCLE: "circle", pcbnew.PAD_SHAPE_RECT: "rect",
              pcbnew.PAD_SHAPE_OVAL: "oval",
              pcbnew.PAD_SHAPE_ROUNDRECT: "roundrect"}
    if pad.GetShape() not in shapes:
        raise GeometryError("%s: shape %s is not supported yet"
                            % (where, pad.GetShape()))
    if pad.Padstack().Mode() != pcbnew.PADSTACK.MODE_NORMAL:
        raise GeometryError("%s: a different shape on each layer" % where)
    offset = pad.GetOffset()
    if offset.x or offset.y:
        raise GeometryError("%s: hole away from the pad's centre is not "
                            "supported yet" % where)
    kinds = {pcbnew.PAD_ATTRIB_SMD: "smd", pcbnew.PAD_ATTRIB_CONN: "smd",
             pcbnew.PAD_ATTRIB_PTH: "through", pcbnew.PAD_ATTRIB_NPTH: "hole"}
    kind = kinds[pad.GetAttribute()]
    if pad.GetProperty() == pcbnew.PAD_PROP_CASTELLATED:
        kind = "edge"
    size, drill = pad.GetSize(), pad.GetDrillSize()
    out: Dict[str, Any] = {
        "number": pad.GetNumber(), "shape": shapes[pad.GetShape()],
        "at": _point(pad.GetPosition()),
        "angle": _angle(pad.GetOrientationDegrees()),
        "size": [_mm(size.x), _mm(size.y)], "kind": kind}
    if out["shape"] == "roundrect":
        out["corner_ratio"] = round(pad.GetRoundRectRadiusRatio(), 9)
    if kind != "smd":
        slot = pad.GetDrillShape() == pcbnew.PAD_DRILL_SHAPE_OBLONG
        out["drill"] = {"shape": "slot" if slot else "round",
                        "size": [_mm(drill.x), _mm(drill.y)], "offset": [0.0, 0.0]}
    layers = pad.GetLayerSet()
    for key, names in (
            ("copper", (("front", pcbnew.F_Cu), ("back", pcbnew.B_Cu),
                        ("inner", pcbnew.In1_Cu))),
            ("mask", (("front", pcbnew.F_Mask), ("back", pcbnew.B_Mask))),
            ("paste", (("front", pcbnew.F_Paste), ("back", pcbnew.B_Paste)))):
        # KiCad also lists copper for a bare hole. The hole removes it all, but the
        # board's mask margin applies only to pads that name copper, so it stays.
        sides = [side for side, layer in names if layers.Contains(layer)]
        if sides:
            out[key] = sides
    for key, name in (("mask_margin", "GetLocalSolderMaskMargin"),
                      ("paste_margin", "GetLocalSolderPasteMargin"),
                      ("clearance", "GetLocalClearance")):
        value = _own_or_footprint(pad, footprint, name)
        if value is not None:
            out[key] = _mm(value)
    ratio = _own_or_footprint(pad, footprint, "GetLocalSolderPasteMarginRatio")
    if ratio is not None:
        out["paste_ratio"] = round(ratio, 9)
    plane = pad.GetLocalZoneConnection()
    if plane == pcbnew.ZONE_CONNECTION_INHERITED:
        plane = footprint.GetLocalZoneConnection()
    if plane != pcbnew.ZONE_CONNECTION_INHERITED:
        names = {pcbnew.ZONE_CONNECTION_NONE: "none",
                 pcbnew.ZONE_CONNECTION_THERMAL: "relief",
                 pcbnew.ZONE_CONNECTION_FULL: "solid"}
        if plane not in names:
            raise GeometryError("%s: plane connection %s" % (where, plane))
        out["plane"] = names[plane]
    return out


def _outline_record(pcbnew: Any, shape: Any) -> Dict[str, Any]:
    kind = shape.GetShape()
    out: Dict[str, Any] = {"width": _mm(max(shape.GetWidth(), 0))}
    if kind == pcbnew.SHAPE_T_SEGMENT:
        out.update(kind="line", points=[_point(shape.GetStart()),
                                        _point(shape.GetEnd())])
    elif kind == pcbnew.SHAPE_T_ARC:
        out.update(kind="arc", start=_point(shape.GetStart()),
                   mid=_point(shape.GetArcMid()), end=_point(shape.GetEnd()))
    elif kind == pcbnew.SHAPE_T_CIRCLE:
        out.update(kind="circle", centre=_point(shape.GetCenter()),
                   radius=_mm(shape.GetRadius()))
    elif kind == pcbnew.SHAPE_T_RECT:
        (x0, y0), (x1, y1) = _point(shape.GetStart()), _point(shape.GetEnd())
        out.update(kind="polygon", points=[[x0, y0], [x1, y0], [x1, y1], [x0, y1]])
    elif kind == pcbnew.SHAPE_T_POLY:
        poly = shape.GetPolyShape()
        if poly.OutlineCount() != 1 or poly.HoleCount(0):
            raise GeometryError("a drawing with holes or several outlines")
        line = poly.Outline(0)
        out.update(kind="polygon", points=[
            _point(line.CPoint(i)) for i in range(line.PointCount())])
    else:
        raise GeometryError("drawing kind %s is not supported yet" % kind)
    if kind != pcbnew.SHAPE_T_SEGMENT and shape.IsAnyFill():
        out["filled"] = True
    return out


def _text_record(pcbnew: Any, text: Any, shown: str) -> Dict[str, Any]:
    size = text.GetTextSize()
    out = {"kind": "text", "text": shown, "at": _point(text.GetPosition()),
           "angle": _angle(text.GetTextAngleDegrees()),
           "size": [_mm(size.x), _mm(size.y)],
           "width": _mm(text.GetTextThickness())}
    across = {pcbnew.GR_TEXT_H_ALIGN_LEFT: "left",
              pcbnew.GR_TEXT_H_ALIGN_CENTER: "centre",
              pcbnew.GR_TEXT_H_ALIGN_RIGHT: "right"}[text.GetHorizJustify()]
    down = {pcbnew.GR_TEXT_V_ALIGN_TOP: "top",
            pcbnew.GR_TEXT_V_ALIGN_CENTER: "centre",
            pcbnew.GR_TEXT_V_ALIGN_BOTTOM: "bottom"}[text.GetVertJustify()]
    if (across, down) != ("centre", "centre"):
        out["align"] = [across, down]
    if text.IsKeepUpright():
        out["upright"] = True
    return out


def geometry(pcbnew: Any, footprint: Any) -> Dict[str, Any]:
    """One footprint, already lying on the top at angle 0 and position 0."""
    layers = {getattr(pcbnew, k): v for k, v in _DRAWING_LAYERS.items()}
    drawings, left_out = [], Counter()
    items = [(f, {"Reference": "{reference}", "Value": "{value}"}.get(
        f.GetName(), f.GetText())) for f in footprint.GetFields() if f.IsVisible()]
    items += [(g, None) for g in footprint.GraphicalItems()]
    if len(footprint.Zones()):
        raise GeometryError("%s: has its own copper area or keepout"
                            % footprint.GetFPIDAsString())
    for item, shown in items:
        if item.GetLayer() not in layers:
            left_out[pcbnew.LayerName(item.GetLayer())] += 1
            continue
        if isinstance(item, pcbnew.PCB_SHAPE):
            rec = _outline_record(pcbnew, item)
        elif isinstance(item, pcbnew.PCB_TEXT):
            words = {"${REFERENCE}": "{reference}", "${VALUE}": "{value}",
                     "%R": "{reference}", "%V": "{value}"}
            text = item.GetText()
            rec = _text_record(pcbnew, item, shown or words.get(text, text))
        else:
            raise GeometryError("drawing %s is not supported yet"
                                % type(item).__name__)
        drawings.append(dict(rec, layer=layers[item.GetLayer()]))
    pads = [pad_record(pcbnew, footprint, pad) for pad in footprint.Pads()]
    # Sorted, because KiCad does not promise an order.
    return {"pads": sorted(pads, key=lambda p: (_number_key(p["number"]), p["at"],
                                                json.dumps(p, sort_keys=True))),
            "drawings": sorted(drawings, key=lambda d: (
                d["layer"], json.dumps(d, sort_keys=True))),
            "left_out": dict(left_out)}


def _number_key(number: str) -> Any:
    return (int(number) if number.isdigit() else sys.maxsize, number)


def _straighten(pcbnew: Any, footprint: Any) -> None:
    if footprint.IsFlipped():
        footprint.Flip(footprint.GetPosition(), pcbnew.FLIP_DIRECTION_TOP_BOTTOM)
    footprint.SetOrientationDegrees(0)
    footprint.SetPosition(pcbnew.VECTOR2I(0, 0))


def _from_board(pcbnew: Any, path: Path) -> Dict[str, Dict[str, Any]]:
    """token -> the commonest geometry among its copies on this board. Copies whose
    pads differ from it are listed in "odd_copies"."""
    copies: Dict[str, List[Any]] = {}
    with tempfile.TemporaryDirectory(prefix="wyred_geometry_") as tmp:
        board = pcbnew.LoadBoard(shutil.copy(str(path), tmp))
        for footprint in sorted(board.GetFootprints(),
                                key=lambda f: f.GetReference()):
            _straighten(pcbnew, footprint)
            copies.setdefault(footprint.GetFPIDAsString(), []).append(
                (footprint.GetReference(), geometry(pcbnew, footprint)))
    out = {}
    for token, items in copies.items():
        pads = [json.dumps(rec["pads"], sort_keys=True) for _ref, rec in items]
        common = Counter(pads).most_common(1)[0][0]
        out[token] = dict(items[pads.index(common)][1])
        out[token]["odd_copies"] = [
            {"ref": ref, "pads": rec["pads"]}
            for (ref, rec), text in zip(items, pads) if text != common]
    return out


def extract(pcbnew: Any, boards: List[List[str]], also: List[str],
            library: Path) -> Dict[str, Any]:
    found: Dict[str, List[Dict[str, Any]]] = {}

    def add(token: str, board: Optional[str], ref: str, rec: Dict[str, Any]) -> None:
        found.setdefault(token, []).append(dict(rec, board=board, ref=ref))

    def load(folder: Path, name: str) -> Any:
        footprint = pcbnew.FootprintLoad(str(folder), name)
        if footprint is None:
            raise GeometryError("cannot read %s from %s" % (name, folder.name))
        _straighten(pcbnew, footprint)
        return geometry(pcbnew, footprint)

    for name, root, pcb, *own in boards:
        for token, rec in sorted(_from_board(pcbnew, Path(root) / pcb).items()):
            add(token, name, "%s, footprint %s" % (pcb, token), rec)
            nickname, _, item = token.partition(":")
            for folder in own:
                if Path(folder).stem == nickname and (
                        Path(root) / folder / (item + ".kicad_mod")).is_file():
                    add(token, name, "%s/%s.kicad_mod" % (folder, item),
                        load(Path(root) / folder, item))
    for token in sorted(set(found) | set(also)):
        nickname, _, item = token.partition(":")
        ref = "%s.pretty/%s.kicad_mod" % (nickname, item)
        if (library / ref).is_file():
            add(token, None, ref, load(library / (nickname + ".pretty"), item))
        elif token not in found:
            raise GeometryError("%s is not in KiCad's library" % token)
    return {"format": FORMAT, "kicad": pcbnew.GetBuildVersion(),
            "footprints": found}


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m wyred_kicad.footprint_geometry")
    ap.add_argument("--board", nargs="+", action="append", default=[],
                    metavar=("NAME ROOT PCB", "LIBRARY"))
    ap.add_argument("--also", action="append", default=[], metavar="LIBRARY:NAME")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args(argv)
    if any(len(item) < 3 for item in args.board):
        ap.error("--board needs NAME ROOT PCB")
    try:
        import pcbnew
    except ImportError:
        from wyred_kicad import boardbuild
        python = boardbuild.find_bundled_python()
        if python is None or os.environ.get("WYRED_GEOMETRY_CHILD"):
            print("GEOMETRY ERROR: " + boardbuild.UNAVAILABLE_NOTE, file=sys.stderr)
            return 1
        env = dict(os.environ, WYRED_GEOMETRY_CHILD="1")
        return subprocess.run([python, os.path.abspath(__file__)] + list(
            sys.argv[1:] if argv is None else argv), env=env).returncode
    library = Path(os.environ.get(LIBRARY_ENV, LIBRARY_FALLBACK))
    try:
        result = extract(pcbnew, args.board, args.also, library)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(result, indent=1, sort_keys=True,
                                       ensure_ascii=False) + "\n", encoding="utf-8")
    except (GeometryError, OSError) as exc:
        print("GEOMETRY ERROR: %s" % exc, file=sys.stderr)
        return 1
    print("wrote %d footprints, %d copies -> %s" % (
        len(result["footprints"]),
        sum(map(len, result["footprints"].values())), args.out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
