#!/usr/bin/env python3
"""wyred_kicad.harvest acceptance. Synthetic inputs only, so no KiCad install or
reference board is needed. ``python3 tests/run_harvest_tests.py``; exit 0 iff
all pass."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wyred_kicad import harvest as h  # noqa: E402

FAILED = []


def ok(cond: bool, what: str) -> None:
    print("%s %s" % ("ok  " if cond else "FAIL", what))
    if not cond:
        FAILED.append(what)


def refused(call, what: str) -> None:
    try:
        call()
        ok(False, what)
    except h.HarvestError:
        ok(True, what)


NET = """(export (version "E")
 (components (comp (ref "U1") (value "X") (libsource (lib "L") (part "P"))))
 (libparts (libpart (lib "L") (part "P") (pins
   (pin (num "1") (name "VSS") (type "power_in"))
   (pin (num "2") (name "") (type "input"))))))"""
CACHE = """DEF L_P U 0 0 Y Y 1 F N
X VCC 1 0 0 0 R 50 50 1 1 W
X ~ 2 0 0 0 R 50 50 1 1 P
ENDDEF"""
SHEET = """$Comp
L L:P U?
AR Path="/A/1" Ref="U1"  Part="1"
AR Path="/B/1" Ref="U2"  Part="1"
$EndComp
$Comp
L L:P #PWR1
$EndComp"""


def pcb(pads2: str = '(pad "2" smd rect)') -> str:
    return """(kicad_pcb
 (footprint "L:F" (property "Reference" "U1") (property "Value" "X")
   (pad "1" smd rect) (pad "1" smd rect) (pad "" np_thru_hole circle)
   (pad "2" smd rect))
 (footprint "L:F" (property "Reference" "U2") (property "Value" "X")
   (pad "1" smd rect) %s))""" % pads2


def main() -> int:
    net = h.symbols_from_netlist(NET)["U1"]
    ok(net["symbol"] == "L:P" and [p["role"] for p in net["pins"]]
       == ["ground", "signal"], "netlist: symbol, ground pin and signal pin")
    ok(net["pins"][1]["name"] == "2", "netlist: a nameless pin uses its number")
    old = h.symbols_from_legacy([SHEET], CACHE)
    ok(sorted(old) == ["U1", "U2"], "legacy: reused sheets give every instance")
    ok([p["role"] for p in old["U1"]["pins"]] == ["power_in", "passive"],
       "legacy: pin types are translated")
    refused(lambda: h.symbols_from_legacy([SHEET], ""),
            "legacy: a symbol missing from the cache is refused")
    comma = h.read_bom('Reference,Value,LCSC\n"R1 R2",1k,C1\n')
    semi = h.read_bom('"Designator";"Designation"\n"R1,R2";"1k"\n')
    ok(comma["R2"] == {"value": "1k", "lcsc": "C1"}
       and semi["R2"] == {"value": "1k"}, "parts list: both project styles")
    refused(lambda: h.read_bom("a,b\n1,2\n"),
            "parts list: no reference column is refused")
    got = h.harvest(pcb(), h.symbols_from_netlist(NET), comma, None)
    ok(got["footprints"]["L:F"]["pads"] == ["1", "2"],
       "board: repeated pads merge, unnumbered pads are left out")
    ok(got["only_in_parts_list"] == ["R1", "R2"],
       "board: parts-list lines with no component are reported")
    refused(lambda: h.harvest(pcb(""), {}, {}, None),
            "board: one footprint name with two pad sets is refused")
    with tempfile.TemporaryDirectory() as tmp:
        lib = Path(tmp) / "L.pretty"
        lib.mkdir()
        (lib / "F.kicad_mod").write_text('(footprint "F" (pad "1" smd rect))')
        fact = h.harvest(pcb(), {}, {}, Path(tmp))["footprints"]["L:F"]
        ok(fact["in_kicad_library"] and not fact["pads_match_kicad_library"],
           "board: a difference from KiCad's library is reported")
    print("RESULT: %s" % ("FAIL" if FAILED else "PASS"))
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
