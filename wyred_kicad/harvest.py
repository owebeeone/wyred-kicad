"""Read a reference board and write what it says about its parts.

    python3 -m wyred_kicad.harvest --pcb B.kicad_pcb (--sch B.kicad_sch |
        --legacy-sch DIR --cache-lib L.lib) [--bom B.csv] --out H.json
        [--footprints-dir DIR]

The output is neutral JSON: components (reference, value, footprint, symbol,
pins, parts-list row) and footprints (pad numbers). It only repeats what the
files say. Deciding which real part a value means is the importer's job, in
wyred-parts.

--footprints-dir also saves each footprint as embedded in the board, under
KiCad's own Python. Those files carry the board's licence, so point it at a
git-ignored directory. Exit 0 on success, 1 on unusable input.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from wyred_kicad import boardbuild, kicad_adapter
from wyred_kicad.pcb_extract import _footprint_fields, _is_form, parse_sexpr

LIBRARY_ENV = "WYRED_KICAD_FOOTPRINTS"
LIBRARY_FALLBACK = ("/Applications/KiCad/KiCad.app/Contents/SharedSupport/"
                    "footprints")

#: legacy .lib electrical type letter -> the modern pin type name
_LEGACY_TYPES = {
    "I": "input", "O": "output", "B": "bidirectional", "T": "tri_state",
    "P": "passive", "U": "unspecified", "W": "power_in", "w": "power_out",
    "C": "open_collector", "E": "open_emitter", "N": "no_connect",
}

#: parts-list column -> neutral name; headers differ by project
_BOM_COLUMNS = {
    "reference": "refs", "references": "refs", "designator": "refs",
    "value": "value", "designation": "value", "description": "description",
    "manufacturer": "maker", "partnumber": "mpn", "remarks": "remarks",
    "lcsc": "lcsc",
}

Pin = Dict[str, str]


class HarvestError(Exception):
    """The input cannot be harvested honestly."""


def _pin(number: str, name: str, pintype: str) -> Pin:
    name = number if name in ("", "~") else name
    base = name.upper().strip("~{}")
    if base in kicad_adapter._GROUND_PIN_NAMES:
        role = "ground"
    else:
        role = kicad_adapter._role_from_pintype(pintype) or "passive"
    return {"number": number, "name": name, "role": role}


def _pin_order(pin: Pin) -> Tuple[int, str]:
    digits = pin["number"].isdigit()
    return (int(pin["number"]) if digits else sys.maxsize, pin["number"])


def _field(form: Any, head: str) -> str:
    for child in form[1:]:
        if _is_form(child, head):
            return child[1] if len(child) > 1 else ""
    return ""


def symbols_from_netlist(text: str) -> Dict[str, Dict[str, Any]]:
    """reference -> {symbol, pins} from a KiCad netlist export."""
    roots = [f for f in parse_sexpr(text) if _is_form(f, "export")]
    if not roots:
        raise HarvestError("not a KiCad netlist export")
    pins: Dict[str, List[Pin]] = {}
    out: Dict[str, Dict[str, Any]] = {}
    for section in roots[0][1:]:
        if _is_form(section, "libparts"):
            for part in section[1:]:
                name = "%s:%s" % (_field(part, "lib"), _field(part, "part"))
                forms = [f for f in part[1:] if _is_form(f, "pins")]
                pins[name] = [_pin(_field(p, "num"), _field(p, "name"),
                                   _field(p, "type"))
                              for f in forms for p in f[1:]]
        elif _is_form(section, "components"):
            for comp in section[1:]:
                source = [f for f in comp[1:] if _is_form(f, "libsource")][0]
                out[_field(comp, "ref")] = {
                    "symbol": "%s:%s" % (_field(source, "lib"),
                                         _field(source, "part"))}
    for item in out.values():
        item["pins"] = pins.get(item["symbol"], [])
    return out


def symbols_from_legacy(sheets: List[str], cache: str) -> Dict[str, Dict[str, Any]]:
    """The same, from KiCad 4/5 ``.sch`` sheets and their ``-cache.lib``."""
    pins: Dict[str, List[Pin]] = {}
    names: List[str] = []
    for line in cache.splitlines():
        words = line.split()
        if not words:
            continue
        if words[0] == "DEF":
            names = [words[1].lstrip("~")]
            pins[names[0]] = []
        elif words[0] == "X" and names:
            pin = _pin(words[2], words[1],
                       _LEGACY_TYPES.get(words[11], "unspecified"))
            # A symbol may draw one pin twice (body styles); keep one.
            if pin not in pins[names[0]]:
                pins[names[0]].append(pin)
    out: Dict[str, Dict[str, Any]] = {}
    for text in sheets:
        for block in text.split("$Comp\n")[1:]:
            block = block.split("$EndComp", 1)[0]
            first = re.match(r"L (\S+) (\S+)", block)
            if first is None:
                raise HarvestError("component block without an L line")
            symbol = first.group(1)
            # Reused sheets list each instance on an AR line; the L line then
            # holds only a placeholder such as "R?".
            refs = re.findall(r'^AR .*?Ref="([^"]+)"', block, re.M)
            for ref in refs or [first.group(2)]:
                if ref.startswith("#") or ref.endswith("?"):
                    continue
                key = symbol.replace(":", "_")
                if key not in pins:
                    raise HarvestError("%s uses %s, absent from the cache "
                                       "library" % (ref, symbol))
                out[ref] = {"symbol": symbol, "pins": pins[key]}
    return out


def read_bom(text: str) -> Dict[str, Dict[str, str]]:
    """reference -> its parts-list row, under neutral column names."""
    lines = text.lstrip("\ufeff").splitlines()
    delimiter = ";" if lines and lines[0].count(";") > lines[0].count(",") else ","
    rows = list(csv.reader(lines, delimiter=delimiter))
    head = [_BOM_COLUMNS.get(re.sub(r"[^a-z]", "", c.lower()), "")
            for c in rows[0]]
    if "refs" not in head:
        raise HarvestError("parts list has no reference column")
    out: Dict[str, Dict[str, str]] = {}
    for row in rows[1:]:
        item = {name: cell.strip() for name, cell in zip(head, row)
                if name and cell.strip()}
        for ref in re.split(r"[,\s]+", item.pop("refs", "")):
            if ref:
                out[ref] = item
    return out


def _library_pads(token: str, root: Optional[Path]) -> Optional[List[str]]:
    lib, _, name = token.partition(":")
    path = root / (lib + ".pretty") / (name + ".kicad_mod") if root else None
    if path is None or not path.is_file():
        return None
    return _pads(parse_sexpr(path.read_text(encoding="utf-8"))[0])


def _pads(footprint: Any) -> List[str]:
    return sorted({p[0] for p in _footprint_fields(footprint)[2] if p[0]},
                  key=lambda n: _pin_order({"number": n}))


def library_root() -> Optional[Path]:
    root = Path(os.environ.get(LIBRARY_ENV, LIBRARY_FALLBACK))
    return root if root.is_dir() else None


def harvest(pcb_text: str, symbols: Dict[str, Dict[str, Any]],
            bom: Dict[str, Dict[str, str]],
            library: Optional[Path]) -> Dict[str, Any]:
    boards = [f for f in parse_sexpr(pcb_text) if _is_form(f, "kicad_pcb")]
    if not boards:
        raise HarvestError("not a KiCad board")
    components: List[Dict[str, Any]] = []
    footprints: Dict[str, Dict[str, Any]] = {}
    for form in boards[0][1:]:
        if not (_is_form(form, "footprint") or _is_form(form, "module")):
            continue
        ref, value, _ = _footprint_fields(form)
        token, pads = form[1], _pads(form)
        item: Dict[str, Any] = {"ref": ref or "", "value": value or "",
                                "footprint": token, "pads": pads}
        item.update(symbols.get(ref or "", {}))
        if ref in bom:
            item["bom"] = bom[ref]
        components.append(item)
        if token not in footprints:
            standard = _library_pads(token, library)
            footprints[token] = {
                "pads": pads, "in_kicad_library": standard is not None,
                "pads_match_kicad_library": standard == pads}
        elif footprints[token]["pads"] != pads:
            raise HarvestError("%s: %s has different pads from another copy"
                               % (ref, token))
    on_board = {c["ref"] for c in components}
    components.sort(key=lambda c: (c["ref"], c["footprint"]))
    return {
        "components": components,
        "footprints": footprints,
        "only_in_schematic": sorted(set(symbols) - on_board),
        "only_in_parts_list": sorted(set(bom) - on_board),
    }


def _export_netlist(sch: Path) -> str:
    """Export from a copy, so KiCad writes nothing beside the original."""
    cli = kicad_adapter.find_kicad_cli()
    if cli is None:
        raise HarvestError(kicad_adapter.UNAVAILABLE_NOTE)
    with tempfile.TemporaryDirectory(prefix="wyred_harvest_") as tmp:
        for path in sch.parent.iterdir():
            if path.is_file() and (path.suffix in (
                    ".kicad_sch", ".kicad_pro", ".kicad_sym", ".lib")
                    or path.name == "sym-lib-table"):
                shutil.copy(str(path), tmp)
        out = Path(tmp) / "harvest.net"
        proc = subprocess.run(
            [cli, "sch", "export", "netlist", "-o", str(out),
             str(Path(tmp) / sch.name)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
        if proc.returncode != 0 or not out.is_file():
            raise HarvestError("kicad-cli could not netlist %s" % sch.name)
        return out.read_text(encoding="utf-8")


def save_footprints(pcb: Path, out_dir: Path) -> int:
    """Save each distinct embedded footprint. Returns how many."""
    python = boardbuild.find_bundled_python()
    if python is None:
        raise HarvestError(boardbuild.UNAVAILABLE_NOTE)
    out_dir.mkdir(parents=True, exist_ok=True)
    script = Path(__file__).with_name("harvest_footprints.py")
    with tempfile.TemporaryDirectory(prefix="wyred_harvest_") as tmp:
        copy = shutil.copy(str(pcb), tmp)
        proc = subprocess.run([python, str(script), copy, str(out_dir)],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, timeout=300)
    match = re.search(r"^SAVED (\d+)$", proc.stdout, re.M)
    if proc.returncode != 0 or match is None:
        raise HarvestError("footprint export failed:\n" + proc.stderr[-800:])
    return int(match.group(1))


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m wyred_kicad.harvest")
    ap.add_argument("--pcb", type=Path, required=True)
    source = ap.add_mutually_exclusive_group(required=True)
    source.add_argument("--sch", type=Path)
    source.add_argument("--legacy-sch", type=Path, metavar="DIR")
    ap.add_argument("--cache-lib", type=Path)
    ap.add_argument("--bom", type=Path)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--footprints-dir", type=Path)
    args = ap.parse_args(argv)
    try:
        if args.sch:
            symbols = symbols_from_netlist(_export_netlist(args.sch))
        elif args.cache_lib:
            sheets = [p.read_text(encoding="utf-8")
                      for p in sorted(args.legacy_sch.glob("*.sch"))]
            symbols = symbols_from_legacy(
                sheets, args.cache_lib.read_text(encoding="utf-8"))
        else:
            raise HarvestError("--legacy-sch needs --cache-lib")
        bom = read_bom(args.bom.read_text(encoding="utf-8")) if args.bom else {}
        pcb = args.pcb.read_text(encoding="utf-8")
        result = harvest(pcb, symbols, bom, library_root())
        result["inputs"] = {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (args.pcb, args.sch, args.cache_lib, args.bom) if path}
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(result, indent=2, sort_keys=True,
                                       ensure_ascii=False) + "\n",
                            encoding="utf-8")
        print("harvested %d components, %d footprints -> %s" % (
            len(result["components"]), len(result["footprints"]), args.out))
        if args.footprints_dir:
            print("saved %d footprints -> %s" % (
                save_footprints(args.pcb, args.footprints_dir),
                args.footprints_dir))
    except (HarvestError, OSError, ValueError) as exc:
        print("HARVEST ERROR: %s" % exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
