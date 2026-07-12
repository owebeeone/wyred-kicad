"""Round-trip differential: source L2 vs the KiCad-realized board's re-extraction.

WyredPlanKicadExport step 2.2. Turns the step-2.1 round-trip into a *verdict*:
the exporter's ``.net`` was realized into a board by KiCad's own engine
(:mod:`boardbuild`) and read back (:func:`pcb_extract.extract_pcb`); this module
compares that re-extraction against the SOURCE L2 and decides agreement.

    python3 -m wyred_kicad.differential --l2 FILE --roundtrip DIR

It reuses the ported tolerant comparator :func:`kicad_adapter.compare`
(component-overlap Jaccard + net-partition Rand index + named-net-merge
warnings) for its diagnostics, then applies a **tightened** acceptance:

  * Unlike the cross-*engine* board case the comparator was written for (real
    schematics carry testpoints/logos/fiducials that one path has and another
    does not), the exporter round-trip has NO legitimate extra-part noise:
    KiCad realizes exactly the netlist we handed it, via a hermetic footprint
    per component. So the pass bar is **exact partition agreement on the
    exported node universe**, not the 0.9 tolerance the comparator's own
    verdict uses. (A single node moved to another net leaves the Rand index at
    ~0.97 -- ``engines_agree`` under the tolerant verdict -- yet is a real
    exporter defect this stage must fire on.)

  * The comparison universe is the EXPORTED node universe (the (ref, pin)
    nodes carried on the source L2's nets). Any re-extracted node OUTSIDE that
    universe -- a pad a real footprint library would add beyond the logical
    pins (a "footprint-stub terminal") -- is EXCLUDED from the pass/fail
    decision **by this explicit rule and NAMED in the report**, never silently
    dropped. boardbuild is hermetic (one pad per logical pin, no library
    lookup), so this list is empty for the golden corpus; the rule is stated so
    a future library-backed builder cannot silently smuggle extra pads past the
    oracle.

Disagreement (any of: a component vanished or was invented; an exported node
dropped from the re-extraction; the shared-node partition is not identical; a
differently-named ground/power merge warning) is the Tier-A structured code
``KEXPORT_ROUNDTRIP_DISAGREE`` (proposal section 2) and a nonzero exit.

Toolchain-absent honesty: when the round-trip report carries
``KEXPORT_TOOLCHAIN_UNAVAILABLE`` (no board was realized), there is nothing to
compare -- this module re-emits that Tier-B code, prints a loud note, verdict
``not_performed``, and exits 0. It NEVER reports agreement it did not measure.

Intra-package imports only (``kicad_adapter``/``schema`` are ported into
wyred_kicad; wyred-contract *documents* are the only external dependency).
Pure Python 3 stdlib.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, List, Optional, Set, Tuple

from wyred_kicad import __version__
from wyred_kicad import kicad_adapter
from wyred_kicad import schema

DIFFERENTIAL_TOOL = "wyred-kicad %s" % __version__

# Structured report codes (ContractProposalKicadExport.md section 2).
CODE_ROUNDTRIP_DISAGREE = "KEXPORT_ROUNDTRIP_DISAGREE"   # Tier A (gate-red)
CODE_TOOLCHAIN_UNAVAILABLE = "KEXPORT_TOOLCHAIN_UNAVAILABLE"  # Tier B (confessed)

TIER_A_CODES = frozenset({CODE_ROUNDTRIP_DISAGREE})

#: The explicit, reported exclusion rule for footprint-stub terminals (nodes in
#: the re-extraction that are NOT in the exported node universe). Named in every
#: report so the exclusion is never silent.
EXCLUSION_RULE = (
    "footprint-stub terminals (re-extracted (ref,pin) nodes not present in the "
    "exported node universe -- e.g. pads a real footprint library would add "
    "beyond the logical pins) are EXCLUDED from the pass/fail decision by this "
    "rule and named in 'excluded_terminals'. boardbuild is hermetic, so this is "
    "normally empty."
)

_L2_SUFFIX = ".l2.json"


def _stem_of(l2_path: str) -> str:
    base = os.path.basename(l2_path)
    return base[: -len(_L2_SUFFIX)] if base.endswith(_L2_SUFFIX) else base


def _load_l2_graph(l2_path: str) -> schema.CanonicalGraph:
    """Load an ``*.l2.json`` (the neutral schema.to_json shape) as a graph."""
    with open(l2_path, "r", encoding="utf-8") as fh:
        return schema.from_json(json.load(fh))


def _node_universe(graph: schema.CanonicalGraph) -> Set[Tuple[str, str]]:
    """Every (ref, pin) node that sits on a net (the connectivity universe)."""
    out: Set[Tuple[str, str]] = set()
    for net in graph.nets:
        for node in net.nodes:
            out.add(tuple(node))
    return out


def _blocks(graph: schema.CanonicalGraph) -> Dict[Tuple[str, str], int]:
    """(ref, pin) -> index of the net carrying it (first occurrence wins)."""
    blocks: Dict[Tuple[str, str], int] = {}
    for i, net in enumerate(graph.nets):
        for node in net.nodes:
            blocks.setdefault(tuple(node), i)
    return blocks


def _partition_on(
    graph: schema.CanonicalGraph, universe: Set[Tuple[str, str]],
) -> List[Tuple[Tuple[str, str], ...]]:
    """Canonical net partition of ``graph`` restricted to ``universe`` nodes.

    Name-, kind-, role- and order-agnostic: a sorted list of sorted node
    tuples, exactly the connectivity fact. Two graphs partition ``universe``
    identically iff these are equal.
    """
    groups: Dict[int, List[Tuple[str, str]]] = {}
    for node, blk in _blocks(graph).items():
        if node in universe:
            groups.setdefault(blk, []).append(node)
    return sorted(tuple(sorted(g)) for g in groups.values())


def _fmt(node: Tuple[str, str]) -> str:
    return "%s:%s" % (node[0], node[1])


def _write_json(path: str, obj: Any) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, indent=2, sort_keys=True) + "\n")


def differential(l2_path: str, roundtrip_dir: str) -> Dict[str, Any]:
    """Differential source L2 vs the round-trip re-extraction; write + return report.

    Reads ``<roundtrip_dir>/<stem>.roundtrip.json`` (the step-2.1 report) and
    writes ``<roundtrip_dir>/<stem>.differential.json``. The returned report
    always carries an ``exit`` key (0 = agreement or loud degradation, 1 = a
    measured disagreement, 2 = a structural anomaly the driver should surface).
    """
    stem = _stem_of(l2_path)
    rt_path = os.path.join(roundtrip_dir, "%s.roundtrip.json" % stem)
    report_path = os.path.join(roundtrip_dir, "%s.differential.json" % stem)

    report: Dict[str, Any] = {
        "artifact": "%s%s" % (stem, _L2_SUFFIX),
        "stem": stem,
        "differential_tool": DIFFERENTIAL_TOOL,
        "roundtrip_report": "%s.roundtrip.json" % stem,
        "kicad_version": None,
        "exclusion_rule": EXCLUSION_RULE,
        "excluded_terminals": [],
        "missing_nodes": [],
        "codes": [],
        "notes": [],
    }

    if not os.path.isfile(rt_path):
        report["verdict"] = "not_performed"
        report["notes"].append(
            "no round-trip report at %s -- run wyred_kicad.roundtrip first" % rt_path)
        report["exit"] = 2
        _write_json(report_path, report)
        sys.stderr.write("wyred_kicad.differential: %s\n" % report["notes"][-1])
        return report

    with open(rt_path, "r", encoding="utf-8") as fh:
        rt = json.load(fh)
    tool = rt.get("toolchain") or {}
    report["kicad_version"] = tool.get("kicad_cli_version") or tool.get("pcbnew_version")

    extracted = rt.get("extracted") or {}
    rt_codes = rt.get("codes") or []

    # -- toolchain absent: nothing was realized; loud degradation, exit 0 -----
    if CODE_TOOLCHAIN_UNAVAILABLE in rt_codes or not extracted.get("graph"):
        if CODE_TOOLCHAIN_UNAVAILABLE in rt_codes:
            report["codes"].append(CODE_TOOLCHAIN_UNAVAILABLE)
            report["verdict"] = "not_performed"
            report["notes"].append(
                "%s: the round-trip realized NO board (KiCad toolchain absent); "
                "the source L2 was NOT differenced against a KiCad-realized "
                "board this run. Loud skip, never a silent 'agrees'."
                % CODE_TOOLCHAIN_UNAVAILABLE)
            report["exit"] = 0
            _write_json(report_path, report)
            print("wyred_kicad.differential: %s (%s) -- degraded loudly, exit 0"
                  % (stem, CODE_TOOLCHAIN_UNAVAILABLE))
            return report
        # No graph but the round-trip did NOT declare the toolchain absent: a
        # genuine build failure (round-trip should have exited nonzero and the
        # driver should have stopped). Surface it, never a pretend agreement.
        report["verdict"] = "not_performed"
        report["notes"].append(
            "round-trip report carries no re-extraction and no %s code "
            "(round-trip rc=%s) -- cannot difference; surfaced, not passed."
            % (CODE_TOOLCHAIN_UNAVAILABLE, rt.get("exit")))
        report["exit"] = 2
        _write_json(report_path, report)
        sys.stderr.write("wyred_kicad.differential: %s: %s\n"
                         % (stem, report["notes"][-1]))
        return report

    # -- the comparison -------------------------------------------------------
    src = _load_l2_graph(l2_path)
    ext = schema.from_json(extracted["graph"])

    exported_universe = _node_universe(src)
    reextract_universe = _node_universe(ext)
    missing = exported_universe - reextract_universe          # dropped nodes
    excluded = reextract_universe - exported_universe         # footprint-stub
    shared = exported_universe & reextract_universe

    # ported tolerant comparator: diagnostics + the named-net-merge warning
    cmp = kicad_adapter.compare(src, ext)

    partition_exact = _partition_on(src, shared) == _partition_on(ext, shared)

    report["compare"] = {
        "component_overlap": cmp["component_overlap"],
        "net_partition_similarity": cmp["net_partition_similarity"],
        "tolerant_verdict": cmp["verdict"],           # the 0.9-threshold verdict
        "shared_node_count": cmp["shared_node_count"],
        "components_only_in_l2": cmp["components_only_in_a"],
        "components_only_in_reextract": cmp["components_only_in_b"],
        "warnings": cmp["warnings"],
    }
    report["exported_node_count"] = len(exported_universe)
    report["reextracted_node_count"] = len(reextract_universe)
    report["missing_nodes"] = sorted(_fmt(n) for n in missing)
    report["excluded_terminals"] = sorted(_fmt(n) for n in excluded)
    report["partition_exact"] = partition_exact

    reasons: List[str] = []
    if cmp["components_only_in_a"]:
        reasons.append("components in L2 but not re-extracted: %s"
                       % cmp["components_only_in_a"])
    if cmp["components_only_in_b"]:
        reasons.append("components re-extracted but not in L2: %s"
                       % cmp["components_only_in_b"])
    if missing:
        reasons.append("exported nodes dropped from the re-extraction: %s"
                       % sorted(_fmt(n) for n in missing))
    if not partition_exact:
        reasons.append(
            "the shared-node net partition is NOT identical (net-partition "
            "similarity %.6f; exact agreement required for the exporter "
            "round-trip)" % cmp["net_partition_similarity"])
    if cmp["warnings"]:
        reasons.append("named-net merge/short: %s" % cmp["warnings"])

    if reasons:
        report["verdict"] = "roundtrip_disagrees"
        report["codes"].append(CODE_ROUNDTRIP_DISAGREE)
        report["disagreements"] = reasons
        report["exit"] = 1
    else:
        report["verdict"] = "roundtrip_agrees"
        report["exit"] = 0

    _write_json(report_path, report)

    # -- loud stdout ----------------------------------------------------------
    if excluded:
        print("  [%s] excluded %d footprint-stub terminal(s) by rule: %s"
              % (stem, len(excluded), ", ".join(report["excluded_terminals"])))
    if report["exit"] == 0:
        print("wyred_kicad.differential: %s -> roundtrip AGREES "
              "(%d exported nodes, exact partition; overlap %.3f)"
              % (stem, len(exported_universe), cmp["component_overlap"]))
    else:
        print("wyred_kicad.differential: %s -> %s (%s)"
              % (stem, CODE_ROUNDTRIP_DISAGREE, report["verdict"]))
        for r in reasons:
            print("    - %s" % r)
    return report


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python3 -m wyred_kicad.differential",
        description="Differential a source L2 against its KiCad round-trip "
                    "re-extraction (tightened: exact partition agreement).")
    ap.add_argument("--l2", metavar="FILE", required=True,
                    help="source .l2.json artifact (the exported graph's truth)")
    ap.add_argument("--roundtrip", metavar="DIR", required=True,
                    help="round-trip output dir holding <stem>.roundtrip.json")
    args = ap.parse_args(argv)

    if not os.path.isfile(args.l2):
        sys.stderr.write("differential: no such .l2.json file: %s\n" % args.l2)
        return 2
    if not os.path.isdir(args.roundtrip):
        sys.stderr.write("differential: no such --roundtrip dir: %s\n" % args.roundtrip)
        return 2
    report = differential(args.l2, args.roundtrip)
    return int(report.get("exit", 0))


__all__ = [
    "differential",
    "CODE_ROUNDTRIP_DISAGREE",
    "CODE_TOOLCHAIN_UNAVAILABLE",
    "TIER_A_CODES",
    "EXCLUSION_RULE",
]


if __name__ == "__main__":
    raise SystemExit(main())
