#!/usr/bin/env python3
"""Prove that the footprint geometry in wyred-parts is enough to make a board.

    python3 tests/run_footprint_geometry_tests.py [--db DIR] [--verbose]

Each footprint is rebuilt with pcbnew from the JSON alone and laid over the original,
at the original's own place, angle and side. KiCad then measures the area where they
differ, per layer: pads (copper without holes, mask, paste), holes, drawings and
texts. Above LIMIT is a failure. The rebuilding shares no code with the extractor,
and damaged geometry must be caught by the same measurement.

Runs itself again under KiCad's Python. Without KiCad, wyred-parts or the reference
boards it prints SKIP and exits 0. Otherwise exit 0 iff all pass.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

REPO = Path(__file__).resolve().parents[1]
WORKSPACE = REPO.parent
LIBRARY = Path(os.environ.get(
    "WYRED_KICAD_FOOTPRINTS",
    "/Applications/KiCad/KiCad.app/Contents/SharedSupport/footprints"))
BOARDS = {
    "easyduino": ("easyduino", "Raspberry Pi Pico 2040/Easyduino_RP2040.kicad_pcb"),
    "watchy": ("watchy", "Watchy.kicad_pcb"),
    "libre-solar-mppt-2420-hc": ("libre-solar-mppt-2420-hc",
                                 "kicad/mppt-2420-hc.kicad_pcb"),
}
LIMIT = 0.1  # percent of the original's area
ERROR = 1000  # nm, how closely KiCad follows a curve with straight lines
LAYERS = {"front_print": "F_SilkS", "back_print": "B_SilkS", "front_fab": "F_Fab",
          "front_courtyard": "F_CrtYd", "back_courtyard": "B_CrtYd",
          "front_mask": "F_Mask", "back_mask": "B_Mask", "front_copper": "F_Cu"}
FAILED: List[str] = []


def ok(cond: bool, what: str, detail: str = "") -> None:
    print("%s %s%s" % ("ok  " if cond else "FAIL", what,
                       "" if cond else "  -- " + detail))
    if not cond:
        FAILED.append(what)


def nm(value: float) -> int:
    return int(round(value * 1e6))


def rebuild(pcbnew: Any, board: Any, shape: Dict[str, Any], ref: str,
            value: str) -> Any:
    """A footprint made only from the neutral geometry."""
    def vec(point: List[float]) -> Any:
        return pcbnew.VECTOR2I(nm(point[0]), nm(-point[1]))

    out = pcbnew.FOOTPRINT(board)
    out.SetReference(ref)
    out.SetValue(value)
    for field in out.GetFields():
        field.SetVisible(False)
    shapes = {"circle": pcbnew.PAD_SHAPE_CIRCLE, "rect": pcbnew.PAD_SHAPE_RECT,
              "oval": pcbnew.PAD_SHAPE_OVAL, "roundrect": pcbnew.PAD_SHAPE_ROUNDRECT}
    kinds = {"smd": pcbnew.PAD_ATTRIB_SMD, "through": pcbnew.PAD_ATTRIB_PTH,
             "hole": pcbnew.PAD_ATTRIB_NPTH, "edge": pcbnew.PAD_ATTRIB_PTH}
    planes = {"solid": pcbnew.ZONE_CONNECTION_FULL, "none": pcbnew.ZONE_CONNECTION_NONE,
              "relief": pcbnew.ZONE_CONNECTION_THERMAL}
    for item in shape["pads"]:
        pad = pcbnew.PAD(out)
        pad.SetNumber(item["number"])
        pad.SetAttribute(kinds[item["kind"]])
        pad.SetShape(shapes[item["shape"]])
        pad.SetSize(pcbnew.VECTOR2I(*map(nm, item["size"])))
        if "corner_ratio" in item:
            pad.SetRoundRectRadiusRatio(item["corner_ratio"])
        if "drill" in item:
            assert item["drill"]["offset"] == [0, 0]
            pad.SetDrillShape(pcbnew.PAD_DRILL_SHAPE_OBLONG
                              if item["drill"]["shape"] == "slot"
                              else pcbnew.PAD_DRILL_SHAPE_CIRCLE)
            pad.SetDrillSize(pcbnew.VECTOR2I(*map(nm, item["drill"]["size"])))
        layers = pcbnew.LSET()
        for key, short in (("copper", "Cu"), ("mask", "Mask"), ("paste", "Paste")):
            for side in item.get(key, []):
                if side != "inner":
                    layers.AddLayer(getattr(pcbnew, "%s_%s" % (side[0].upper(), short)))
        if "inner" in item.get("copper", []):
            for number in range(1, 31):
                layers.AddLayer(getattr(pcbnew, "In%d_Cu" % number))
        pad.SetLayerSet(layers)
        if "mask_margin" in item:
            pad.SetLocalSolderMaskMargin(nm(item["mask_margin"]))
        if "paste_margin" in item:
            pad.SetLocalSolderPasteMargin(nm(item["paste_margin"]))
        if "paste_ratio" in item:
            pad.SetLocalSolderPasteMarginRatio(item["paste_ratio"])
        if "clearance" in item:
            pad.SetLocalClearance(nm(item["clearance"]))
        if "plane" in item:
            pad.SetLocalZoneConnection(planes[item["plane"]])
        pad.SetPosition(vec(item["at"]))
        pad.SetOrientationDegrees(item["angle"])
        out.Add(pad)
    for item in shape["drawings"]:
        layer = getattr(pcbnew, LAYERS[item["layer"]])
        if item["kind"] == "text":
            text = pcbnew.PCB_TEXT(out)
            text.SetText(item["text"].replace("{reference}", ref)
                         .replace("{value}", value))
            text.SetLayer(layer)
            text.SetPosition(vec(item["at"]))
            text.SetTextSize(pcbnew.VECTOR2I(*map(nm, item["size"])))
            text.SetTextThickness(nm(item["width"]))
            across, down = item.get("align", ["centre", "centre"])
            text.SetHorizJustify({"left": pcbnew.GR_TEXT_H_ALIGN_LEFT,
                                  "centre": pcbnew.GR_TEXT_H_ALIGN_CENTER,
                                  "right": pcbnew.GR_TEXT_H_ALIGN_RIGHT}[across])
            text.SetVertJustify({"top": pcbnew.GR_TEXT_V_ALIGN_TOP,
                                 "centre": pcbnew.GR_TEXT_V_ALIGN_CENTER,
                                 "bottom": pcbnew.GR_TEXT_V_ALIGN_BOTTOM}[down])
            text.SetTextAngleDegrees(item["angle"])
            text.SetKeepUpright(item.get("upright", False))
            out.Add(text)
            continue
        kinds_ = {"line": pcbnew.SHAPE_T_SEGMENT, "arc": pcbnew.SHAPE_T_ARC,
                  "circle": pcbnew.SHAPE_T_CIRCLE, "polygon": pcbnew.SHAPE_T_POLY}
        drawn = pcbnew.PCB_SHAPE(out, kinds_[item["kind"]])
        if item["kind"] == "line":
            assert len(item["points"]) == 2
            drawn.SetStart(vec(item["points"][0]))
            drawn.SetEnd(vec(item["points"][1]))
        elif item["kind"] == "arc":
            drawn.SetArcGeometry(vec(item["start"]), vec(item["mid"]), vec(item["end"]))
        elif item["kind"] == "circle":
            drawn.SetCenter(vec(item["centre"]))
            drawn.SetEnd(vec([item["centre"][0] + item["radius"], item["centre"][1]]))
        else:
            chain = pcbnew.VECTOR_VECTOR2I()
            for point in item["points"]:
                chain.append(vec(point))
            drawn.SetPolyPoints(chain)
        drawn.SetFilled(item.get("filled", False))
        drawn.SetWidth(nm(item["width"]))
        drawn.SetLayer(layer)
        out.Add(drawn)
    return out


def place_like(pcbnew: Any, made: Any, original: Any) -> None:
    if original.IsFlipped():
        made.Flip(pcbnew.VECTOR2I(0, 0), pcbnew.FLIP_DIRECTION_TOP_BOTTOM)
    made.SetOrientation(original.GetOrientation())
    made.SetPosition(original.GetPosition())


def areas(pcbnew: Any, footprint: Any) -> Dict[str, Any]:
    """name -> the polygons KiCad would make for that layer."""
    out = {}
    holes = pcbnew.SHAPE_POLY_SET()
    for pad in footprint.Pads():
        if pad.HasHole():
            pad.TransformHoleToPolygon(holes, 0, ERROR, pcbnew.ERROR_INSIDE)
    holes.Simplify()
    out["holes"] = holes
    for name in ("F_Cu", "In1_Cu", "B_Cu", "F_Mask", "B_Mask", "F_Paste", "B_Paste"):
        poly = pcbnew.SHAPE_POLY_SET()
        footprint.TransformPadsToPolySet(poly, getattr(pcbnew, name), 0, ERROR,
                                         pcbnew.ERROR_INSIDE)
        poly.Simplify()
        if name.endswith("Cu"):
            poly.BooleanSubtract(holes)
        out["pads " + name] = poly
    for name in sorted(LAYERS.values()):
        layer = getattr(pcbnew, name)
        lines, words = pcbnew.SHAPE_POLY_SET(), pcbnew.SHAPE_POLY_SET()
        footprint.TransformFPShapesToPolySet(lines, layer, 0, ERROR,
                                             pcbnew.ERROR_INSIDE, False, True)
        footprint.TransformFPShapesToPolySet(words, layer, 0, ERROR,
                                             pcbnew.ERROR_INSIDE, True, False)
        for label, poly in (("drawn ", lines), ("texts ", words)):
            poly.Simplify()
            out[label + name] = poly
    return out


def difference(pcbnew: Any, made: Any, original: Any) -> Dict[str, float]:
    """name -> percent of the original's area that differs. Settings that have no
    area count as 100 % when they differ."""
    def settings(footprint: Any) -> List[Tuple[Any, ...]]:
        return sorted((str(p.GetNumber()), p.GetLocalClearance() or -1,
                       p.GetLocalZoneConnection()) for p in footprint.Pads())
    out = {"settings": 0.0 if settings(made) == settings(original) else 100.0}
    ours, theirs = areas(pcbnew, made), areas(pcbnew, original)
    for name, poly in theirs.items():
        whole = poly.Area()
        poly.BooleanXor(ours[name])
        wrong = poly.Area()
        out[name] = 100.0 * wrong / whole if whole else (100.0 if wrong else 0.0)
    return out


def originals(pcbnew: Any, records: Dict[str, Dict[str, Any]],
              tmp: str) -> Iterator[Tuple[str, Any, Any]]:
    """(token, board, footprint) for every copy that the evidence cites."""
    spare = pcbnew.NewBoard(str(Path(tmp) / "spare.kicad_pcb"))
    for token, rec in sorted(records.items()):
        cite = rec["evidence"]["geometry"]
        if cite["source"] != "kicad-footprints":
            continue
        folder, _, file = cite["ref"].partition("/")
        for angle, bottom in ((0, False), (33, False), (90, True)):
            footprint = pcbnew.FootprintLoad(str(LIBRARY / folder),
                                             file[:-len(".kicad_mod")])
            spare.Add(footprint)
            if bottom:
                footprint.Flip(footprint.GetPosition(),
                               pcbnew.FLIP_DIRECTION_TOP_BOTTOM)
            footprint.SetOrientationDegrees(angle)
            footprint.SetPosition(pcbnew.VECTOR2I(nm(50), nm(40)))
            yield token, spare, footprint
    for source, (folder, pcb) in BOARDS.items():
        board = pcbnew.LoadBoard(shutil.copy(
            str(WORKSPACE / "third-party" / folder / pcb), tmp))
        for footprint in board.GetFootprints():
            token = footprint.GetFPIDAsString()
            if records[token]["evidence"]["geometry"]["source"] == source:
                yield token, board, footprint


def worst(percent: Dict[str, float], *starts: str) -> float:
    return max(v for k, v in percent.items() if k.startswith(starts))


def odd_copy(rec: Dict[str, Any], ref: str) -> bool:
    """The record itself says that this one copy on the board is different."""
    return any(item["ref"].endswith(", on " + ref)
               for item in rec["geometry"].get("differences", []))


def damaged(shape: Dict[str, Any]) -> Iterator[Tuple[str, Dict[str, Any]]]:
    """Small faults that the measurement must notice, on a drilled footprint."""
    for label, change in (
            ("a pad moved by 0.01 mm", lambda p: p["at"].__setitem__(0, p["at"][0] + .01)),
            ("a drill 0.02 mm larger", lambda p: p["drill"].update(
                size=[v + .02 for v in p["drill"]["size"]])),
            ("a missing mask opening", lambda p: p["mask"].remove("back")),
            ("a mask margin of 0.02 mm", lambda p: p.update(mask_margin=.02)),
            ("a missing inner layer", lambda p: p["copper"].remove("inner"))):
        broken = copy.deepcopy(shape)
        change(broken["pads"][0])
        yield label, broken


def run(pcbnew: Any, db: Path, verbose: bool) -> None:
    records = {}
    for path in sorted((db / "footprints").rglob("*.json")):
        if not path.name.endswith(".geometry.json"):
            rec = json.loads(path.read_text(encoding="utf-8"))
            rec["geometry"] = json.loads(path.with_name(
                path.name[:-5] + ".geometry.json").read_text(encoding="utf-8"))
            records[rec["token"]] = rec
    best: Dict[str, Dict[str, float]] = {}
    drawn: Dict[str, float] = {}
    copies = 0
    with tempfile.TemporaryDirectory(prefix="wyred_geometry_") as tmp:
        for token, board, original in originals(pcbnew, records, tmp):
            # Not zero, so that a pad's own margin is told from the board's.
            board.GetDesignSettings().m_SolderMaskExpansion = nm(0.05)
            ref = original.GetReference()
            made = rebuild(pcbnew, board, records[token]["geometry"], ref,
                           original.GetValue())
            board.Add(made)
            place_like(pcbnew, made, original)
            got = difference(pcbnew, made, original)
            copies += 1
            pads = worst(got, "pads", "holes", "settings")
            if odd_copy(records[token], ref):
                ok(pads > LIMIT, "%s, %s: reported as different, and is"
                   % (token, ref))
                continue
            if token not in best or pads > worst(best[token], "pads", "holes",
                                                 "settings"):
                best[token] = got
            if verbose and worst(got, "drawn", "texts") > LIMIT:
                print("     %s %s: %s" % (token, ref, {
                    k: round(v, 3) for k, v in got.items() if v > LIMIT}))
            drawn[token] = min(drawn.get(token, 1e9), worst(got, "drawn", "texts"))
        for token in sorted(records):
            got = best.get(token, {"no original found": 100.0})
            detail = ", ".join("%s %.4f%%" % (k, v) for k, v in got.items()
                               if v > LIMIT and not k.startswith(("drawn", "texts")))
            ok(not detail, "%s: pads and holes" % token, detail)
            # Texts may be moved on one copy, so the closest copy counts.
            ok(drawn.get(token, 100.0) <= LIMIT, "%s: drawings" % token,
               "%.4f%%" % drawn.get(token, 100.0))
            if verbose:
                print("     %.5f%% pads and holes, %.5f%% drawings" % (
                    worst(got, "pads", "holes"), drawn.get(token, 100.0)))
        token = "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical"
        shape = records[token]["geometry"]
        for label, broken in damaged(shape):
            pair = []
            for item in (shape, broken):
                footprint = rebuild(pcbnew, board, item, "J1", "x")
                board.Add(footprint)
                pair.append(footprint)
            got = difference(pcbnew, pair[1], pair[0])
            ok(worst(got, "pads", "holes") > LIMIT, "damage is caught: " + label)
    top = max(worst(v, "pads", "holes") for v in best.values())
    print("%d footprints, %d copies measured; largest difference %.5f%% in pads and "
          "holes, %.5f%% in drawings and texts"
          % (len(best), copies, top, max(drawn.values())))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", type=Path, default=WORKSPACE / "wyred-parts" / "db")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()
    needed = [args.db / "footprints", LIBRARY] + [
        WORKSPACE / "third-party" / folder / pcb for folder, pcb in BOARDS.values()]
    missing = [str(path) for path in needed if not path.exists()]
    if missing:
        print("SKIP footprint geometry was NOT tested; missing: " + ", ".join(missing))
        return 0
    try:
        import pcbnew
    except ImportError:
        sys.path.insert(0, str(REPO))
        from wyred_kicad import boardbuild
        python = boardbuild.find_bundled_python()
        if python is None or os.environ.get("WYRED_GEOMETRY_CHILD"):
            print("SKIP footprint geometry was NOT tested: "
                  + boardbuild.UNAVAILABLE_NOTE)
            return 0
        return subprocess.run(
            [python, os.path.abspath(__file__)] + sys.argv[1:],
            env=dict(os.environ, WYRED_GEOMETRY_CHILD="1")).returncode
    run(pcbnew, args.db, args.verbose)
    print("RESULT: %s (%d failure(s))" % ("FAIL" if FAILED else "PASS", len(FAILED)))
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
