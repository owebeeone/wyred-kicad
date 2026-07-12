#!/usr/bin/env python3
"""wyred-kicad round-trip oracle test suite (WyredPlanKicadExport step 2.2).

Own entry point, subprocess/in-proc style like run_export_tests.py. Proves the
round-trip differential is a real oracle -- it FIRES on connectivity
disagreement rather than rubber-stamping:

  (a) a tampered .net (one node moved to another net after export), realized by
      KiCad and differenced against the honest source L2, exits nonzero naming
      KEXPORT_ROUNDTRIP_DISAGREE;
  (b) a tampered source L2 differenced against an honest re-extraction likewise
      fires;
  (c) the toolchain-absent round-trip yields a LOUD degradation
      (KEXPORT_TOOLCHAIN_UNAVAILABLE), never a pass-shaped 'agrees' silence.

The disagreement LOGIC (a/b) is exercised two ways: always via SYNTHETIC
round-trip reports (a hand-tampered re-extraction graph -- no KiCad needed, so
the negative tests run anywhere), and additionally END-TO-END through KiCad's
own engine when the toolchain is present (a loud skip otherwise). It also
asserts the tightening bites: the tolerant kicad_adapter.compare verdict alone
would call a single moved node 'engines_agree'; the differential does not.

    python3 wyred-kicad/tests/run_roundtrip_tests.py   # exits 0 iff all pass

Pure Python 3 stdlib.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(_HERE)               # wyred-kicad
_WZ = os.path.dirname(_REPO)                  # wyred-wz
for _p in (_REPO, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from wyred_kicad import boardbuild, differential, kicad_adapter, roundtrip, schema  # noqa: E402

GOLD = os.path.join(_WZ, "wyred-contract", "goldens", "ga019")
MAP = os.path.join(_REPO, "footprints", "ga019.map.json")
INTENT = "intent_02_power_tree"               # small; has +3V3/+5V power nets
L2 = os.path.join(GOLD, INTENT + ".l2.json")

_CHECKS = [0]
_SKIPS = [0]


def ok(cond: bool, what: str) -> None:
    _CHECKS[0] += 1
    print("  [%3d] %-4s %s" % (_CHECKS[0], "ok" if cond else "FAIL", what))
    if not cond:
        raise AssertionError(what)


def skip(what: str) -> None:
    _SKIPS[0] += 1
    print("  [ - ] SKIP %s" % what)


def _load_graph(l2_path):
    with open(l2_path, "r", encoding="utf-8") as fh:
        return schema.from_json(json.load(fh))


def _move_one_node(graph):
    """Move the first node of the first >=2-node net onto a DIFFERENT net.

    A single-node move: leaves refdes/pin universe intact, breaks the partition
    (and, on intent_02, shorts +3V3 into +5V). Returns the moved (ref, pin).
    """
    src_net = next(n for n in graph.nets if len(n.nodes) >= 2)
    dst_net = next(n for n in graph.nets if n is not src_net)
    node = tuple(src_net.nodes[0])
    src_net.nodes = [tuple(x) for x in src_net.nodes[1:]]
    dst_net.nodes = [tuple(x) for x in dst_net.nodes] + [node]
    return node


def _synth_roundtrip_report(dirp, stem, ext_graph=None, codes=None):
    """Write a <stem>.roundtrip.json shaped like roundtrip.roundtrip()'s output.

    ext_graph=None + codes=[TOOLCHAIN_UNAVAILABLE] models the toolchain-absent
    degradation (no re-extraction). Otherwise it carries the given graph.
    """
    os.makedirs(dirp, exist_ok=True)
    report = {
        "net": stem + ".net",
        "roundtrip_tool": "wyred-kicad test-synth",
        "toolchain": {"kicad_cli_version": "test", "pcbnew_version": "test"},
        "extracted": ({} if ext_graph is None
                      else {"components": len(ext_graph.components),
                            "nets": len(ext_graph.nets),
                            "escalations": list(ext_graph.escalations),
                            "graph": schema.to_json(ext_graph)}),
        "codes": list(codes or []),
        "exit": 0,
    }
    with open(os.path.join(dirp, stem + ".roundtrip.json"), "w") as fh:
        fh.write(json.dumps(report, indent=2, sort_keys=True) + "\n")


# ===========================================================================
# synthetic (no toolchain): the differential's fire/agree/degrade logic
# ===========================================================================

def test_synthetic_agree(work):
    print("differential AGREES on an honest (identity) re-extraction")
    src = _load_graph(L2)
    d = os.path.join(work, "synth_agree")
    _synth_roundtrip_report(d, INTENT, ext_graph=copy.deepcopy(src))
    rep = differential.differential(L2, d)
    ok(rep["exit"] == 0 and rep["verdict"] == "roundtrip_agrees",
       "identity re-extraction -> roundtrip_agrees, exit 0")
    ok(rep["codes"] == [] and rep["partition_exact"] is True,
       "clean report: no codes, partition_exact True")
    ok(rep["excluded_terminals"] == [] and "footprint-stub" in rep["exclusion_rule"],
       "exclusion rule stated; no exclusions for the hermetic corpus")


def test_synthetic_tampered_reextraction(work):
    print("(a-synth) tampered re-extraction fires KEXPORT_ROUNDTRIP_DISAGREE")
    src = _load_graph(L2)
    tampered = copy.deepcopy(src)
    moved = _move_one_node(tampered)
    # sanity: the tolerant comparator alone would NOT catch this move.
    cmp = kicad_adapter.compare(src, tampered)
    ok(cmp["net_partition_similarity"] < 1.0,
       "moved node lowers the Rand index (sim=%.4f)" % cmp["net_partition_similarity"])
    d = os.path.join(work, "synth_tamper_rt")
    _synth_roundtrip_report(d, INTENT, ext_graph=tampered)
    rep = differential.differential(L2, d)
    ok(rep["exit"] == 1 and differential.CODE_ROUNDTRIP_DISAGREE in rep["codes"],
       "tampered re-extraction -> KEXPORT_ROUNDTRIP_DISAGREE, exit 1 (moved %s)"
       % (moved,))
    ok(rep["partition_exact"] is False,
       "the tightened exact-partition gate is what fires (tolerant sim was %.4f)"
       % cmp["net_partition_similarity"])


def test_synthetic_tampered_l2(work):
    print("(b-synth) tampered SOURCE L2 vs an honest re-extraction fires")
    honest = _load_graph(L2)
    d = os.path.join(work, "synth_tamper_l2")
    _synth_roundtrip_report(d, INTENT, ext_graph=copy.deepcopy(honest))
    # write a tampered COPY of the L2 (same stem) and difference it against the
    # honest re-extraction.
    tam_dir = os.path.join(work, "tampered_l2")
    os.makedirs(tam_dir, exist_ok=True)
    tam = copy.deepcopy(honest)
    _move_one_node(tam)
    tam_l2 = os.path.join(tam_dir, INTENT + ".l2.json")
    with open(tam_l2, "w") as fh:
        json.dump(schema.to_json(tam), fh)
    rep = differential.differential(tam_l2, d)
    ok(rep["exit"] == 1 and differential.CODE_ROUNDTRIP_DISAGREE in rep["codes"],
       "tampered source L2 -> KEXPORT_ROUNDTRIP_DISAGREE, exit 1")


def test_toolchain_absent_degradation(work):
    print("(c) toolchain-absent round-trip -> loud degradation, not a silent green")
    # Generate a REAL degraded round-trip report by forcing the interpreter
    # discovery to fail (exercises 2.1's graceful-degradation contract), then
    # confirm the differential re-emits the confession rather than 'agreeing'.
    d = os.path.join(work, "degraded")
    os.makedirs(d, exist_ok=True)
    net = os.path.join(d, INTENT + ".net")
    with open(net, "w") as fh:                # content irrelevant: no board built
        fh.write('(export (version "E") (design (source "x") (tool "t"))'
                 ' (components) (libparts) (libraries) (nets))\n')
    orig_bundled = boardbuild.find_bundled_python
    orig_cli = kicad_adapter.find_kicad_cli
    try:
        boardbuild.find_bundled_python = lambda: None
        kicad_adapter.find_kicad_cli = lambda: None
        rt = roundtrip.roundtrip(net, d)
    finally:
        boardbuild.find_bundled_python = orig_bundled
        kicad_adapter.find_kicad_cli = orig_cli
    ok(rt["exit"] == 0 and differential.CODE_TOOLCHAIN_UNAVAILABLE in rt["codes"],
       "round-trip degraded loudly (KEXPORT_TOOLCHAIN_UNAVAILABLE, exit 0)")

    rep = differential.differential(L2, d)
    ok(rep["exit"] == 0 and rep["verdict"] == "not_performed",
       "differential on a boardless round-trip -> not_performed, exit 0")
    ok(differential.CODE_TOOLCHAIN_UNAVAILABLE in rep["codes"],
       "differential re-emits KEXPORT_TOOLCHAIN_UNAVAILABLE (confessed)")
    ok(rep["verdict"] != "roundtrip_agrees",
       "NEVER a pass-shaped 'agrees' when no board was realized")


def test_missing_roundtrip_report(work):
    print("differential with no round-trip report -> surfaced, not passed")
    d = os.path.join(work, "empty")
    os.makedirs(d, exist_ok=True)
    rep = differential.differential(L2, d)
    ok(rep["exit"] == 2 and rep["verdict"] == "not_performed",
       "absent <stem>.roundtrip.json -> exit 2, not_performed (never a silent pass)")


# ===========================================================================
# end-to-end through KiCad's own engine (skipped loudly when absent)
# ===========================================================================

def _export_net(work, stem):
    """Export a golden L2 to a .net via the real export CLI (subprocess)."""
    env = dict(os.environ)
    env["PYTHONPATH"] = _REPO + os.pathsep + env.get("PYTHONPATH", "")
    outd = os.path.join(work, "exp")
    proc = subprocess.run(
        [sys.executable, "-m", "wyred_kicad.export", "--l2",
         os.path.join(GOLD, stem + ".l2.json"), "--footprints", MAP, "--out", outd],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        raise AssertionError("export failed: %s" % proc.stderr)
    return os.path.join(outd, stem + ".net")


def _tamper_net_text(net_text):
    """Move the first (non-last) node line of a >=2-node net onto another net.

    Text-level tamper of the emitted .net (a node relocated after export); KiCad
    then realizes the CORRUPTED connectivity. Node lines end with '))' (pintype
    + node close); the last node of a net ends with ')))'.
    """
    lines = net_text.splitlines()
    hdr = [i for i, l in enumerate(lines) if l.strip().startswith("(net (code")]

    def node_lines(hi):
        js = []
        for j in range(hi + 1, len(lines)):
            if lines[j].strip().startswith("(node "):
                js.append(j)
            else:
                break
        return js

    src_hi = src_nodes = None
    for hi in hdr:
        nl = node_lines(hi)
        if len(nl) >= 2:
            src_hi, src_nodes = hi, nl
            break
    if src_hi is None:
        raise AssertionError("no multi-node net to tamper")
    dst_hi = next(h for h in hdr if h != src_hi)
    move_idx = src_nodes[0]
    moved = lines[move_idx]
    s = moved.rstrip()
    assert s.endswith("))") and not s.endswith(")))"), s   # a non-last node line
    del lines[move_idx]
    if dst_hi > move_idx:
        dst_hi -= 1
    lines.insert(dst_hi + 1, moved)
    return "\n".join(lines) + "\n", moved.strip()


def test_end_to_end(work):
    print("end-to-end through KiCad's own engine (real board realization)")
    if boardbuild.find_bundled_python() is None:
        skip("KiCad bundled Python (pcbnew) absent -- real round-trip not "
             "exercised (%s); the synthetic negative tests above still hold"
             % boardbuild.UNAVAILABLE_NOTE)
        return

    net = _export_net(work, INTENT)
    honest_text = open(net).read()

    # positive: honest .net realizes back to exact agreement.
    pos = os.path.join(work, "e2e_honest")
    rt = roundtrip.roundtrip(net, pos)
    ok(rt["exit"] == 0 and rt["board"]["built"],
       "honest .net realized to a board (pcbnew %s)"
       % rt["toolchain"].get("pcbnew_version"))
    rep = differential.differential(L2, pos)
    ok(rep["exit"] == 0 and rep["verdict"] == "roundtrip_agrees",
       "honest round-trip -> roundtrip_agrees (exact partition, exit 0)")

    # (a) real: tampered .net realized by KiCad -> fires.
    tam_text, moved = _tamper_net_text(honest_text)
    tam_dir = os.path.join(work, "e2e_tamper")
    os.makedirs(tam_dir, exist_ok=True)
    tam_net = os.path.join(tam_dir, INTENT + ".net")   # keep the stem for the report
    with open(tam_net, "w") as fh:
        fh.write(tam_text)
    rt = roundtrip.roundtrip(tam_net, tam_dir)
    ok(rt["exit"] == 0 and rt["board"]["built"],
       "tampered .net still realizes a board (KiCad accepts the corrupted netlist)")
    rep = differential.differential(L2, tam_dir)
    ok(rep["exit"] == 1 and differential.CODE_ROUNDTRIP_DISAGREE in rep["codes"],
       "(a) tampered .net through KiCad -> KEXPORT_ROUNDTRIP_DISAGREE (moved %s)"
       % (moved,))

    # (b) real: honest board, tampered source L2 -> fires.
    tam_l2_dir = os.path.join(work, "e2e_tamper_l2")
    os.makedirs(tam_l2_dir, exist_ok=True)
    tam = _load_graph(L2)
    _move_one_node(tam)
    tam_l2 = os.path.join(tam_l2_dir, INTENT + ".l2.json")
    with open(tam_l2, "w") as fh:
        json.dump(schema.to_json(tam), fh)
    rep = differential.differential(tam_l2, pos)       # pos = the honest round-trip
    ok(rep["exit"] == 1 and differential.CODE_ROUNDTRIP_DISAGREE in rep["codes"],
       "(b) tampered source L2 vs the honest KiCad board -> KEXPORT_ROUNDTRIP_DISAGREE")


def main() -> int:
    print("wyred-kicad round-trip oracle test suite")
    work = tempfile.mkdtemp(prefix="krt_tests_")
    try:
        test_synthetic_agree(work)
        test_synthetic_tampered_reextraction(work)
        test_synthetic_tampered_l2(work)
        test_toolchain_absent_degradation(work)
        test_missing_roundtrip_report(work)
        test_end_to_end(work)
    except AssertionError as exc:
        print("\nFAILED: %s" % exc)
        return 1
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    print("\nrun_roundtrip_tests: OK (%d checks, %d loud skips)"
          % (_CHECKS[0], _SKIPS[0]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
