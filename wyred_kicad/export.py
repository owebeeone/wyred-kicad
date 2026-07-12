"""L2 JSON -> KiCad netlist exporter + CLI.

    python3 -m wyred_kicad.export --l2 FILE  [--footprints MAP] --out DIR
    python3 -m wyred_kicad.export --tree DIR [--footprints MAP] --out DIR

Reads an ``*.l2.json`` artifact (or a whole tree of them), resolves each
component's footprint via the ladder (EXPORT.md section 3 / proposal section 3),
writes a deterministic ``<stem>.net`` (netwrite) plus a per-stem export report
``<stem>.kexport.json`` (EXPORT.md section 6). In ``--tree`` mode a tree summary
``export_report.json`` records exported stems and the loudly-skipped stems that
carry no ``.l2.json`` (the L1-only / L1-error cases).

Post-emit consumer only: reads L2 from disk, writes to its own ``--out`` dir;
never touches ``wyred-examples/out/`` or ``wyred-contract/goldens/``. Consults
no toolchain (``kicad_version`` is null). Pure Python 3 stdlib.
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import sys
from typing import Any, Dict, List, Optional, Tuple

from wyred_kicad import __version__
from wyred_kicad import netwrite
from wyred_kicad.schema_io import Component, L2Graph, load_l2

EXPORTER_VERSION = __version__
TOOL = "wyred-kicad %s" % EXPORTER_VERSION
DIALECT = "export-E"

# Structured report codes (proposal section 2). Tier A -> nonzero exit.
CODE_PARSE_FAIL = "KEXPORT_PARSE_FAIL"
CODE_ROUNDTRIP_DISAGREE = "KEXPORT_ROUNDTRIP_DISAGREE"
CODE_UNKNOWN_ROLE = "KEXPORT_UNKNOWN_ROLE"
CODE_FOOTPRINT_STUBBED = "KEXPORT_FOOTPRINT_STUBBED"
CODE_NET_NAME_ESCAPED = "KEXPORT_NET_NAME_ESCAPED"
CODE_TOOLCHAIN_UNAVAILABLE = "KEXPORT_TOOLCHAIN_UNAVAILABLE"

TIER_A_CODES = frozenset({CODE_PARSE_FAIL, CODE_ROUNDTRIP_DISAGREE, CODE_UNKNOWN_ROLE})

_L2_SUFFIX = ".l2.json"


def _stem_of(path: str) -> str:
    """``.../intent_04_oscillator.l2.json`` -> ``intent_04_oscillator``."""
    return os.path.basename(path)[: -len(_L2_SUFFIX)]


def _tree_stem(filename: str) -> str:
    """Strip a trailing ``.<kind>.json`` to recover the artifact stem."""
    return re.sub(r"\.[^.]+\.json$", "", filename)


# --- footprint resolution ladder (proposal section 3) ------------------------

def resolve_footprint(
    comp: Component, sidecar: Dict[str, Any], stem: str,
) -> Tuple[str, str]:
    """Return ``(token, source)`` for a component; first hit wins.

    Ladder (normative order):
      1. ``pinned``        -- a pinned/locked footprint decision (lock class
         ``footprint``). Surfaced on the open ``attrs`` dict as
         ``attrs["footprint_lock"]`` (a token string); dormant for the frozen
         corpus, which carries no footprint locks.
      2. ``l2_attr``       -- ``attrs["footprint"]`` (the EMIT_CONTRACT delta).
      3. ``sidecar_refdes``-- the sidecar map's per-stem, per-refdes override.
      4. ``sidecar_kind``  -- the sidecar map's kind-level default.
      5. ``placeholder``   -- confessed ``wyred_stub:<kind>`` + a loud
         KEXPORT_FOOTPRINT_STUBBED. No silent defaults: rung 5 is always loud.
    """
    lock = comp.attrs.get("footprint_lock")
    if isinstance(lock, str) and lock:
        return lock, "pinned"
    attr = comp.attrs.get("footprint")
    if isinstance(attr, str) and attr:
        return attr, "l2_attr"
    refmap = (sidecar.get("refdes") or {}).get(stem) or {}
    if comp.refdes in refmap:
        return str(refmap[comp.refdes]), "sidecar_refdes"
    kinds = sidecar.get("kinds") or {}
    if comp.kind in kinds:
        return str(kinds[comp.kind]), "sidecar_kind"
    return "wyred_stub:%s" % comp.kind, "placeholder"


def load_sidecar(path: Optional[str]) -> Dict[str, Any]:
    if not path:
        return {}
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("footprint map %s is not a JSON object" % path)
    return data


# --- one artifact ------------------------------------------------------------

def export_artifact(
    l2_path: str, sidecar: Dict[str, Any], out_dir: str,
) -> Dict[str, Any]:
    """Export one L2 artifact. Writes ``<stem>.net`` (unless a Tier-A defect
    fails it closed) and ``<stem>.kexport.json``; returns the report dict.
    """
    stem = _stem_of(l2_path)
    with open(l2_path, "rb") as fh:
        raw = fh.read()
    source_sha256 = hashlib.sha256(raw).hexdigest()
    graph: L2Graph = load_l2(l2_path)

    footprints: Dict[str, Dict[str, str]] = {}
    stubbed: List[str] = []
    footprint_of: Dict[str, str] = {}
    for comp in graph.components:
        token, src = resolve_footprint(comp, sidecar, stem)
        footprints[comp.refdes] = {"token": token, "source": src}
        footprint_of[comp.refdes] = token
        if src == "placeholder":
            stubbed.append(comp.refdes)

    codes: set = set()
    escaped_nets: Dict[str, str] = {}
    net_text: Optional[str] = None
    try:
        net_text, escaped_nets = netwrite.write_netlist(
            graph, footprint_of, source="%s%s" % (stem, _L2_SUFFIX), tool=TOOL)
    except netwrite.UnknownRoleError as exc:
        codes.add(CODE_UNKNOWN_ROLE)
        sys.stderr.write("[KEXPORT_UNKNOWN_ROLE] %s: %s\n" % (stem, exc))

    if stubbed:
        codes.add(CODE_FOOTPRINT_STUBBED)
    if escaped_nets:
        codes.add(CODE_NET_NAME_ESCAPED)

    report: Dict[str, Any] = {
        "artifact": "%s%s" % (stem, _L2_SUFFIX),
        "source_sha256": source_sha256,
        "exporter_version": EXPORTER_VERSION,
        "dialect": DIALECT,
        "kicad_version": None,  # the exporter consults no toolchain
        "footprints": footprints,
        "stubbed": sorted(stubbed),
        "escaped_nets": escaped_nets,
        "skipped": {},  # tree-level concept; empty per-stem
        "codes": sorted(codes),
    }

    if net_text is not None:
        with open(os.path.join(out_dir, "%s.net" % stem), "w", encoding="utf-8") as fh:
            fh.write(net_text)
    _write_json(os.path.join(out_dir, "%s.kexport.json" % stem), report)

    # Loud confessions on stdout (never silent).
    if stubbed:
        print("  [%s] KEXPORT_FOOTPRINT_STUBBED: %d placeholder footprint(s): %s"
              % (stem, len(stubbed), ", ".join(sorted(stubbed))))
    if escaped_nets:
        print("  [%s] KEXPORT_NET_NAME_ESCAPED: %s"
              % (stem, ", ".join("%s->%s" % kv for kv in sorted(escaped_nets.items()))))
    return report


def _write_json(path: str, obj: Any) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, indent=2, sort_keys=True) + "\n")


# --- tree mode ---------------------------------------------------------------

_SKIP_REASON = (
    "no %s (L1-only / L1-error case: elaboration failed at L1, "
    "so no L2 to export)" % _L2_SUFFIX
)


def export_tree(tree_dir: str, sidecar: Dict[str, Any], out_dir: str) -> Dict[str, Any]:
    """Export every ``*.l2.json`` under ``tree_dir``; record loud skips.

    Returns the tree summary (also written as ``export_report.json``).
    """
    l2_paths = sorted(glob.glob(os.path.join(tree_dir, "*" + _L2_SUFFIX)))
    l2_stems = {_stem_of(p) for p in l2_paths}
    # Universe of designs = every stem carrying an L1 artifact.
    universe = {
        _tree_stem(os.path.basename(p))
        for p in glob.glob(os.path.join(tree_dir, "*.l1.json"))
    } | l2_stems
    skipped = {
        stem: _SKIP_REASON for stem in sorted(universe - l2_stems)
    }

    exported: List[str] = []
    tier_a_hits: Dict[str, List[str]] = {}
    for p in l2_paths:
        stem = _stem_of(p)
        report = export_artifact(p, sidecar, out_dir)
        exported.append(stem)
        hits = [c for c in report["codes"] if c in TIER_A_CODES]
        if hits:
            tier_a_hits[stem] = hits

    summary = {
        "exporter_version": EXPORTER_VERSION,
        "dialect": DIALECT,
        "kicad_version": None,
        "tree": os.path.basename(os.path.normpath(tree_dir)),
        "exported": sorted(exported),
        "exported_count": len(exported),
        "skipped": skipped,
        "tier_a": tier_a_hits,
    }
    _write_json(os.path.join(out_dir, "export_report.json"), summary)

    print("wyred_kicad.export: exported %d L2 artifact(s) to %s"
          % (len(exported), out_dir))
    if skipped:
        print("  SKIPPED %d stem(s) with no %s (loud, never silent):"
              % (len(skipped), _L2_SUFFIX))
        for stem in sorted(skipped):
            print("    - %s: %s" % (stem, skipped[stem]))
    return summary


# --- CLI ---------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python3 -m wyred_kicad.export",
        description="Export L2 JSON artifact(s) to KiCad netlists.")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--l2", metavar="FILE", help="single .l2.json artifact")
    src.add_argument("--tree", metavar="DIR", help="directory of *.l2.json artifacts")
    ap.add_argument("--footprints", metavar="MAP", default=None,
                    help="footprint sidecar map (JSON); omit to force placeholders")
    ap.add_argument("--out", metavar="DIR", required=True, help="output directory")
    args = ap.parse_args(argv)

    os.makedirs(args.out, exist_ok=True)
    sidecar = load_sidecar(args.footprints)

    if args.tree:
        summary = export_tree(args.tree, sidecar, args.out)
        tier_a = summary["tier_a"]
        if tier_a:
            sys.stderr.write("Tier-A defects (gate-red): %s\n" % json.dumps(tier_a))
            return 1
        return 0

    report = export_artifact(args.l2, sidecar, args.out)
    if any(c in TIER_A_CODES for c in report["codes"]):
        sys.stderr.write("Tier-A defect (gate-red): %s\n" % report["codes"])
        return 1
    print("wyred_kicad.export: exported %s to %s" % (_stem_of(args.l2), args.out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
