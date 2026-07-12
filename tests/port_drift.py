"""Port-drift ledger + verifier (WyredPlanIndex "recorded duplications" rule).

``schema.py`` / ``normalize.py`` / ``kicad_adapter.py`` are PORTED (file copies)
from ``wyred-harness/harness`` into ``wyred_kicad/`` -- the third home of this
read-direction code (harness keeps its frozen copies; audit carries independent
ports). To keep the duplication honest, this module records EXACTLY how each
ported file differs from its harness source and asserts nothing else drifted:
``harness_text`` + the recorded deltas must reconstruct ``ported_text`` byte for
byte. Any unrecorded edit (in either copy) fails the check the F3 way -- silent
divergence is caught, not tolerated.

``pcb_extract.py`` is ported in step 2.1 (the round-trip read-back leg). Its
drift row below records, beyond the import-path adjustment, ONE additive,
behavior-preserving capability: reading the KiCad 10 board format (>= 20260206),
which drops pad net CODES and writes the name-only pad form ``(net "NAME")``.
boardbuild emits exactly this format, so the round-trip needs it; numeric-code
(net <id> <name>) boards take the original branches and are byte-for-byte
unaffected. The connectivity-only mandate (placement's geometry smoke is NOT
ported) is the fifth recorded delta.

Pure Python 3 stdlib. When the harness sibling checkout is absent the verify is
a LOUD skip (UNAVAILABLE pattern), never a silent pass.
"""

from __future__ import annotations

import os
from typing import Dict, List, Optional, Tuple

# Each entry: ported filename -> ordered list of (harness_substr, ported_substr).
# Applying the replacements to the harness text (each anchor must occur exactly
# once) must reproduce the ported text exactly.
DELTAS: Dict[str, List[Tuple[str, str]]] = {
    # schema.py is a byte-identical copy (stdlib-only imports; nothing to adjust).
    "schema.py": [],
    # normalize.py: one import-path adjustment (flat -> package).
    "normalize.py": [
        ("from schema import (", "from wyred_kicad.schema import ("),
    ],
    # kicad_adapter.py: import-path adjustments + one deferred import.
    "kicad_adapter.py": [
        # flat imports -> package imports; the pcb_extract top-level import is
        # removed here and deferred into _named_power_nodes (next delta), because
        # pcb_extract is a step-2.1 port and must not be a step-1.3 dependency.
        (
            "import normalize\n"
            "from pcb_extract import classify_net as _classify_net_name\n"
            "from schema import CanonicalGraph, Component, Net, Terminal",
            "from wyred_kicad import normalize\n"
            "from wyred_kicad.schema import CanonicalGraph, Component, Net, Terminal",
        ),
        # deferred pcb_extract import inside _named_power_nodes (see above).
        (
            '    ground/power rails participate in the named-net-merge check."""\n'
            "    out: Dict[Tuple[str, str], str] = {}",
            '    ground/power rails participate in the named-net-merge check."""\n'
            "    # PORT DELTA (wyred-kicad): deferred import of pcb_extract.classify_net.\n"
            "    # pcb_extract is ported in step 2.1; deferring here keeps kicad_adapter\n"
            "    # importable for step 1.3 (parse_exported_netlist) without it. See\n"
            "    # tests/port_drift.py for the recorded-delta ledger.\n"
            "    from wyred_kicad.pcb_extract import classify_net as _classify_net_name\n"
            "    out: Dict[Tuple[str, str], str] = {}",
        ),
    ],
    # pcb_extract.py: import-path adjustment + an additive, behavior-preserving
    # capability for the KiCad 10 name-only pad net form, + the connectivity-only
    # drop of the placement geometry smoke. See this module's docstring.
    "pcb_extract.py": [
        # 1. import-path adjustment (flat harness -> package).
        (
            "from schema import CanonicalGraph, Component, Net, Terminal",
            "from wyred_kicad.schema import CanonicalGraph, Component, Net, Terminal",
        ),
        # 2. capture the KiCad 10 name-only pad net form (net "NAME").
        (
            "                    if len(sub) >= 3 and isinstance(sub[2], str):\n"
            "                        net_name = sub[2]\n",
            "                    if len(sub) >= 3 and isinstance(sub[2], str):\n"
            "                        net_name = sub[2]\n"
            "                    elif net_id is None and isinstance(sub[1], str):\n"
            "                        # PORT DELTA (wyred-kicad): the KiCad 10 board\n"
            "                        # format (>= 20260206) drops pad net CODES,\n"
            "                        # writing the name-only pad form (net \"NAME\").\n"
            "                        # Capture the name so the round-trip (boardbuild\n"
            "                        # emits exactly this format) re-extracts\n"
            "                        # connectivity. Additive: (net <id> <name>)\n"
            "                        # boards take the branch above and are\n"
            "                        # unaffected. See tests/port_drift.py.\n"
            "                        net_name = sub[1]\n",
        ),
        # 3. name -> synthetic-id map init (paired with delta 4).
        (
            "    placeholder_ids: set = set()      # nets with NO name anywhere (F8)\n",
            "    placeholder_ids: set = set()      # nets with NO name anywhere (F8)\n"
            "    # PORT DELTA (wyred-kicad): name -> synthetic-id map for the KiCad 10\n"
            "    # name-only pad net form (see _footprint_fields + tests/port_drift.py).\n"
            "    name_ids: Dict[str, int] = {}\n",
        ),
        # 4. synthesize a stable NEGATIVE id per name-only net so the id-keyed
        #    machinery is reused verbatim. Additive: numeric-code boards skip it.
        (
            "        for (pad_name, net_id, net_name, pintype) in pads:\n"
            "            if net_id == 0:\n"
            "                net_id = None                  # net 0 == \"no net\" in KiCad\n",
            "        for (pad_name, net_id, net_name, pintype) in pads:\n"
            "            if net_id == 0:\n"
            "                net_id = None                  # net 0 == \"no net\" in KiCad\n"
            "            if net_id is None and net_name:\n"
            "                # PORT DELTA (wyred-kicad): KiCad 10 name-only nets carry\n"
            "                # no code; synthesize a stable NEGATIVE id per name (never\n"
            "                # collides with real declared ids) so the id-keyed grouping\n"
            "                # below is reused verbatim. Additive: numeric-code boards\n"
            "                # never reach here. See tests/port_drift.py.\n"
            "                net_id = name_ids.setdefault(net_name, -(len(name_ids) + 1))\n"
            "                declared.setdefault(net_id, net_name)\n",
        ),
        # 5. connectivity-only: placement's geometry smoke is NOT ported.
        (
            "    # -- 3. GEOMETRY extension smoke (WyredPlanPlacement step 2.1) -----------\n"
            "    # The placement-geometry extractor (pcb_geometry.py) rides on THIS\n"
            "    # module's s-expression parser. Exercising its shared smoke here keeps the\n"
            "    # new synthetic-dialect + real-board (Watchy/MPPT) geometry checks inside\n"
            "    # the pcb_extract smoke entry point, as the step 2.1 acceptance requires,\n"
            "    # while leaving every connectivity check above untouched. Imported inside\n"
            "    # __main__ so the module-level pcb_extract<-pcb_geometry import stays one\n"
            "    # way (additive-only: pcb_extract never depends on pcb_geometry at load).\n"
            "    print()\n"
            "    from pcb_geometry import run_geometry_smoke\n"
            "    run_geometry_smoke(check)\n",
            "    # GEOMETRY extension smoke (placement's pcb_geometry.py) is NOT ported\n"
            "    # into wyred-kicad: this copy is CONNECTIVITY-ONLY (WyredPlanIndex\n"
            "    # \"recorded duplications\" rule). If the round-trip ever needs geometry\n"
            "    # it is re-ported, not imported, and joins the drift ledger. See\n"
            "    # tests/port_drift.py.\n",
        ),
    ],
}


def _default_harness_dir() -> str:
    # tests/port_drift.py -> wyred-kicad -> wyred-wz -> wyred-harness/harness
    here = os.path.dirname(os.path.abspath(__file__))
    wyred_kicad = os.path.dirname(here)
    wyred_wz = os.path.dirname(wyred_kicad)
    return os.path.join(wyred_wz, "wyred-harness", "harness")


def _ported_dir() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(os.path.dirname(here), "wyred_kicad")


def verify(
    harness_dir: Optional[str] = None,
    ported_dir: Optional[str] = None,
) -> Tuple[bool, List[str]]:
    """Return ``(ok, notes)``. ``ok`` is True on a clean drift check OR a loud
    skip (harness absent); False only on real, unrecorded drift.
    """
    harness_dir = harness_dir or os.environ.get("WYRED_HARNESS_DIR") or _default_harness_dir()
    ported_dir = ported_dir or _ported_dir()
    notes: List[str] = []

    if not os.path.isdir(harness_dir):
        notes.append(
            "SKIP: harness port-source dir absent (%s) -- port-drift NOT verified "
            "(loud skip, never a silent pass). Set WYRED_HARNESS_DIR to enable."
            % harness_dir)
        return True, notes

    ok = True
    for fname, deltas in DELTAS.items():
        hpath = os.path.join(harness_dir, fname)
        ppath = os.path.join(ported_dir, fname)
        if not os.path.isfile(hpath):
            notes.append("FAIL: harness source missing: %s" % hpath)
            ok = False
            continue
        if not os.path.isfile(ppath):
            notes.append("FAIL: ported file missing: %s" % ppath)
            ok = False
            continue
        with open(hpath, "r", encoding="utf-8") as fh:
            harness_text = fh.read()
        with open(ppath, "r", encoding="utf-8") as fh:
            ported_text = fh.read()

        reconstructed = harness_text
        bad_anchor = False
        for old, new in deltas:
            n = reconstructed.count(old)
            if n != 1:
                notes.append(
                    "FAIL: %s: delta anchor occurs %d times (expected 1): %r"
                    % (fname, n, old[:60]))
                ok = False
                bad_anchor = True
                break
            reconstructed = reconstructed.replace(old, new, 1)
        if bad_anchor:
            continue
        if reconstructed == ported_text:
            notes.append(
                "ok: %s differs from harness copy only in %d recorded delta(s)"
                % (fname, len(deltas)))
        else:
            ok = False
            notes.append(
                "FAIL: %s has UNRECORDED drift from the harness copy "
                "(reconstruction != ported). Update the port or record the delta."
                % fname)
    return ok, notes


__all__ = ["DELTAS", "verify"]
