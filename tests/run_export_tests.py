#!/usr/bin/env python3
"""wyred-kicad exporter regression suite (WyredPlanKicadExport step 1.3).

Own entry point, subprocess style: the exporter under test is driven through
its real CLI (``python3 -m wyred_kicad.export``); parse-back and the fixtures
use the ported ``kicad_adapter``/``normalize``/``schema`` in-process. For each
of the golden L2 sets it exports, parses the ``.net`` back with the
hardened parser, and asserts the refdes set, per-pin net partition, pin
universe, net kinds, and footprint bindings match the source L2. It also
proves: the footprint ladder incl. the confessed STUBBED placeholder, net-name
escaping, the fail-closed unknown-role path, the two L1-only stems reported
skipped, double-export byte-identity, port-drift of the copied files, and
grammar conformance against a live kicad-cli reference (loud skip when absent).

    python3 wyred-kicad/tests/run_export_tests.py   # exits 0 iff all pass

Pure Python 3 stdlib.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile

# --- make wyred_kicad and the sibling tests/ importable regardless of cwd ----
_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(_HERE)  # wyred-kicad
_WZ = os.path.dirname(_REPO)  # wyred-wz
for _p in (_REPO, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import port_drift  # noqa: E402
from wyred_kicad import kicad_adapter, netwrite, normalize, schema_io  # noqa: E402
from wyred_kicad import export as kexport  # noqa: E402

GOLD = os.path.join(_WZ, "wyred-contract", "goldens", "ga019")
MAP = os.path.join(_REPO, "footprints", "ga019.map.json")
L2_SUFFIX = ".l2.json"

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


def _run_export(args, expect_zero=True):
    env = dict(os.environ)
    env["PYTHONPATH"] = _REPO + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, "-m", "wyred_kicad.export"] + args,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, text=True)
    if expect_zero and proc.returncode != 0:
        raise AssertionError(
            "export %s exited %d\nSTDOUT:%s\nSTDERR:%s"
            % (args, proc.returncode, proc.stdout, proc.stderr))
    return proc


def _stems():
    return sorted(
        os.path.basename(p)[: -len(L2_SUFFIX)]
        for p in os.listdir(GOLD) if p.endswith(L2_SUFFIX))


def _partition(nets):
    """Canonical partition: sorted list of sorted node tuples (name-agnostic)."""
    return sorted(tuple(sorted((r, p) for (r, p) in n.nodes)) for n in nets)


def _pin_universe(graph_components):
    return {c.refdes: sorted(t.name for t in c.terminals) for c in graph_components}


def _write_l2(path, components, nets):
    doc = {
        "components": [
            {
                "refdes": c["refdes"], "kind": c["kind"], "value": c.get("value", ""),
                "authored": c.get("authored", True), "logic_fn": c.get("logic_fn"),
                "attrs": c.get("attrs", {}),
                "terminals": [
                    {"name": t[0], "role": t[1], "function": "", "req_v": None,
                     "prov_v": None, "iface": None, "iface_member": None}
                    for t in c["terminals"]
                ],
            } for c in components
        ],
        "nets": [
            {"name": n["name"], "kind": n.get("kind", "signal"),
             "voltage": n.get("voltage"), "nodes": [list(x) for x in n["nodes"]]}
            for n in nets
        ],
        "escalations": [], "invariants": [],
    }
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh)


# ===========================================================================


def test_port_drift():
    print("port drift (recorded-duplications ledger)")
    ok_drift, notes = port_drift.verify()
    for n in notes:
        print("      %s" % n)
    ok(ok_drift, "ported files differ from harness copies only in recorded ways")


def test_tree_export_and_determinism(work):
    print("tree export + determinism + loud skips")
    out1 = os.path.join(work, "tree1")
    out2 = os.path.join(work, "tree2")
    # Census-derived expectation (WyredPlanIndex rule 4): one .net per golden
    # *.l2.json read live from the tree, never a literal — the golden census
    # changes exactly once (SPICE intent_10_spice_divider raised 16 L2 -> 17).
    n_l2 = len(_stems())
    p = _run_export(["--tree", GOLD, "--footprints", MAP, "--out", out1])
    ok(p.returncode == 0, "tree export exits 0")
    nets = sorted(f for f in os.listdir(out1) if f.endswith(".net"))
    ok(len(nets) == n_l2,
       "exactly %d .net files emitted (one per golden L2) (%d)" % (n_l2, len(nets)))

    summary = json.load(open(os.path.join(out1, "export_report.json")))
    ok(sorted(summary["skipped"]) == ["intent_03_addr_collision",
                                      "intent_07_voltage_mismatch"],
       "the two L1-only stems are reported skipped: %s" % sorted(summary["skipped"]))
    ok(all(L2_SUFFIX in r for r in summary["skipped"].values()),
       "each skip reason names the missing .l2.json")
    ok(summary["exported_count"] == n_l2 and not summary["tier_a"],
       "summary: %d exported, no Tier-A defects" % n_l2)

    _run_export(["--tree", GOLD, "--footprints", MAP, "--out", out2])
    files1 = {f for f in os.listdir(out1)}
    files2 = {f for f in os.listdir(out2)}
    ok(files1 == files2, "double export produces the same file set")
    identical = all(
        open(os.path.join(out1, f), "rb").read() == open(os.path.join(out2, f), "rb").read()
        for f in files1)
    ok(identical, "double export is byte-identical (determinism)")
    return out1


def test_roundtrip_all(out_dir):
    print("per-stem parse-back over all %d golden sets" % len(_stems()))
    fp_map = json.load(open(MAP))
    kinds_map = fp_map["kinds"]
    total_div = 0
    for stem in _stems():
        src = schema_io.load_l2(os.path.join(GOLD, stem + L2_SUFFIX))
        net_text = open(os.path.join(out_dir, stem + ".net")).read()
        g = kicad_adapter.parse_exported_netlist(net_text)
        report = json.load(open(os.path.join(out_dir, stem + ".kexport.json")))

        ok({c.refdes for c in g.components} == {c.refdes for c in src.components},
           "%s: refdes set round-trips" % stem)
        ok(_partition(g.nets) == _partition(src.nets),
           "%s: per-pin net partition round-trips" % stem)
        ok(_pin_universe(g.components) == _pin_universe(src.components),
           "%s: full pin universe (incl. unconnected) round-trips" % stem)

        # net kinds: parse-back kind is name-derived; must equal the heuristic,
        # and equal the source kind except for documented lossy divergences
        # (net kind is a name label a KiCad netlist does not carry).
        rt_by_part = {tuple(sorted((r, p) for (r, p) in n.nodes)): n.kind for n in g.nets}
        kind_bad = 0
        for n in src.nets:
            key = tuple(sorted((r, p) for (r, p) in n.nodes))
            rt = rt_by_part.get(key)
            heur = kicad_adapter._net_kind(n.name)[0]
            if rt != heur:
                kind_bad += 1
            elif rt != n.kind:
                total_div += 1
        ok(kind_bad == 0, "%s: every net kind round-trips to the name heuristic" % stem)

        # footprint bindings: golden corpus resolves entirely via the sidecar
        # kind-level defaults; zero placeholders.
        fp = report["footprints"]
        ok(set(fp) == {c.refdes for c in src.components},
           "%s: report binds a footprint for every component" % stem)
        binds_ok = all(
            fp[c.refdes]["source"] == "sidecar_kind"
            and fp[c.refdes]["token"] == kinds_map[c.kind]
            for c in src.components)
        ok(binds_ok, "%s: every footprint = sidecar kind default (no placeholders)" % stem)
        ok(report["stubbed"] == [] and report["codes"] == [],
           "%s: clean report (no STUBBED, no codes)" % stem)
    print("      (documented net-kind heuristic divergences across corpus: %d)" % total_div)


def test_footprint_ladder(work):
    print("footprint resolution ladder + confessed STUBBED placeholder")
    comps = [
        {"refdes": "R1", "kind": "resistor", "value": "1k",
         "terminals": [("1", "passive"), ("2", "passive")]},
        {"refdes": "R2", "kind": "resistor", "value": "2k",
         "attrs": {"footprint": "Lib:FromAttr"},
         "terminals": [("1", "passive"), ("2", "passive")]},
        {"refdes": "R3", "kind": "resistor", "value": "3k",
         "attrs": {"footprint": "Lib:Ignored", "footprint_lock": "Lib:Locked"},
         "terminals": [("1", "passive"), ("2", "passive")]},
        {"refdes": "C1", "kind": "capacitor", "value": "1u",
         "terminals": [("1", "passive"), ("2", "passive")]},
    ]
    nets = [
        {"name": "NET1", "kind": "signal", "nodes": [["R1", "1"], ["R2", "1"], ["C1", "1"]]},
        {"name": "NET2", "kind": "signal", "nodes": [["R1", "2"], ["R3", "1"]]},
        {"name": "NET3", "kind": "signal", "nodes": [["R2", "2"], ["R3", "2"], ["C1", "2"]]},
    ]
    fix_dir = os.path.join(work, "ladder")
    os.makedirs(fix_dir, exist_ok=True)
    l2 = os.path.join(fix_dir, "fixture.l2.json")
    _write_l2(l2, comps, nets)

    # (a) no map -> R1,C1 placeholder+STUBBED; R2 l2_attr; R3 pinned.
    out_a = os.path.join(fix_dir, "nomap")
    _run_export(["--l2", l2, "--out", out_a])
    rep = json.load(open(os.path.join(out_a, "fixture.kexport.json")))
    fp = rep["footprints"]
    ok(fp["R1"]["source"] == "placeholder" and fp["R1"]["token"] == "wyred_stub:resistor",
       "ladder rung 5: R1 confessed placeholder wyred_stub:resistor")
    ok(fp["C1"]["source"] == "placeholder" and fp["C1"]["token"] == "wyred_stub:capacitor",
       "ladder rung 5: C1 confessed placeholder wyred_stub:capacitor")
    ok(fp["R2"]["source"] == "l2_attr" and fp["R2"]["token"] == "Lib:FromAttr",
       "ladder rung 2: R2 resolves from attrs['footprint']")
    ok(fp["R3"]["source"] == "pinned" and fp["R3"]["token"] == "Lib:Locked",
       "ladder rung 1: R3 pinned lock beats the plain attr")
    ok(rep["stubbed"] == ["C1", "R1"], "STUBBED lists every placeholder refdes")
    ok(netwrite is not None and "KEXPORT_FOOTPRINT_STUBBED" in rep["codes"],
       "KEXPORT_FOOTPRINT_STUBBED code raised (Tier B confession)")
    ok("KEXPORT_UNKNOWN_ROLE" not in rep["codes"] and "KEXPORT_PARSE_FAIL" not in rep["codes"],
       "placeholder is a confession, not a Tier-A failure")
    ok(os.path.isfile(os.path.join(out_a, "fixture.net")),
       "stubbed export still writes a .net (confession, not refusal)")

    # (b) small map -> R1 sidecar_kind; C1 sidecar_refdes; R2/R3 unchanged.
    small_map = os.path.join(fix_dir, "map.json")
    json.dump({"kinds": {"resistor": "Lib:Rdef"},
               "refdes": {"fixture": {"C1": "Lib:Cover"}}},
              open(small_map, "w"))
    out_b = os.path.join(fix_dir, "withmap")
    _run_export(["--l2", l2, "--footprints", small_map, "--out", out_b])
    fp = json.load(open(os.path.join(out_b, "fixture.kexport.json")))["footprints"]
    got = {r: (fp[r]["source"], fp[r]["token"]) for r in fp}
    ok(got["R1"] == ("sidecar_kind", "Lib:Rdef"), "ladder rung 4: R1 sidecar kind default")
    ok(got["C1"] == ("sidecar_refdes", "Lib:Cover"), "ladder rung 3: C1 per-refdes override")
    ok(got["R2"] == ("l2_attr", "Lib:FromAttr"), "ladder rung 2 still wins over the map")
    ok(got["R3"] == ("pinned", "Lib:Locked"), "ladder rung 1 still wins over the map")


def test_net_name_escape(work):
    print("net-name escaping (KEXPORT_NET_NAME_ESCAPED)")
    comps = [{"refdes": "R1", "kind": "resistor", "value": "1k",
              "terminals": [("1", "passive"), ("2", "passive")]}]
    nets = [{"name": "N ET(1)", "kind": "signal", "nodes": [["R1", "1"]]},
            {"name": "CLEAN", "kind": "signal", "nodes": [["R1", "2"]]}]
    fix = os.path.join(work, "escape")
    os.makedirs(fix, exist_ok=True)
    l2 = os.path.join(fix, "esc.l2.json")
    _write_l2(l2, comps, nets)
    out = os.path.join(fix, "out")
    _run_export(["--l2", l2, "--footprints", MAP, "--out", out])
    rep = json.load(open(os.path.join(out, "esc.kexport.json")))
    ok(rep["escaped_nets"].get("N ET(1)") == "N%20ET%281%29",
       "space/paren net name percent-escaped deterministically")
    ok("KEXPORT_NET_NAME_ESCAPED" in rep["codes"], "KEXPORT_NET_NAME_ESCAPED recorded")
    # escaped name still parses back and preserves connectivity
    g = kicad_adapter.parse_exported_netlist(open(os.path.join(out, "esc.net")).read())
    ok(_partition(g.nets) == _partition(schema_io.load_l2(l2).nets),
       "escaped-name export still round-trips connectivity")


def test_unknown_role_fail_closed(work):
    print("unknown role fails closed (KEXPORT_UNKNOWN_ROLE, Tier A)")
    comps = [{"refdes": "U1", "kind": "mcu", "value": "X",
              "terminals": [("A", "bogus_role"), ("B", "passive")]}]
    nets = [{"name": "N1", "kind": "signal", "nodes": [["U1", "A"]]}]
    fix = os.path.join(work, "unknownrole")
    os.makedirs(fix, exist_ok=True)
    l2 = os.path.join(fix, "bad.l2.json")
    _write_l2(l2, comps, nets)
    out = os.path.join(fix, "out")
    p = _run_export(["--l2", l2, "--footprints", MAP, "--out", out], expect_zero=False)
    ok(p.returncode != 0, "unknown role -> nonzero exit (fail closed, gate-red)")
    rep = json.load(open(os.path.join(out, "bad.kexport.json")))
    ok("KEXPORT_UNKNOWN_ROLE" in rep["codes"], "KEXPORT_UNKNOWN_ROLE recorded in report")
    ok(not os.path.isfile(os.path.join(out, "bad.net")),
       "no .net written for a role outside TERMINAL_ROLES (never a silent passive)")


def test_syntax_reference(out_dir):
    print("syntax validation: parse-back + live kicad-cli grammar reference")
    core = ["design", "components", "libparts", "libraries", "nets"]

    def section_heads(text):
        root = normalize._sexpr_parse(text)
        heads = [normalize._atom(ch[0]) for ch in root[1:]
                 if isinstance(ch, list) and ch and not isinstance(ch[0], list)]
        return [h for h in heads if h in core], normalize._field(root, "version")

    # (b) full parse-back of every export succeeded in test_roundtrip_all;
    # here assert every export is a well-formed (export (version "E")) form.
    all_ok = True
    for stem in _stems():
        heads, ver = section_heads(open(os.path.join(out_dir, stem + ".net")).read())
        if heads != core or ver != "E":
            all_ok = False
            print("      %s heads=%s ver=%s" % (stem, heads, ver))
    ok(all_ok, "all %d exports are (export (version \"E\")) with the 5 core sections in order"
       % len(_stems()))

    cli = kicad_adapter.find_kicad_cli()
    if cli is None:
        skip("live kicad-cli grammar reference (%s) -- not verified against a "
             "real netlister" % kicad_adapter.UNAVAILABLE_NOTE)
        return
    work = tempfile.mkdtemp(prefix="kexp_ref_")
    sch = os.path.join(work, "probe.kicad_sch")
    with open(sch, "w", encoding="utf-8") as fh:
        fh.write(kicad_adapter._PROBE_KICAD_SCH)
    ref_net = os.path.join(work, "probe.net")
    proc = subprocess.run(
        [cli, "sch", "export", "netlist", "--format", "kicadsexpr", "-o", ref_net, sch],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ok(proc.returncode == 0 and os.path.getsize(ref_net) > 0,
       "kicad-cli produced a reference netlist (%s)" % cli)
    ref_heads, ref_ver = section_heads(open(ref_net).read())
    ok(ref_ver == "E", "live kicad-cli reference is dialect version \"E\"")
    ok(ref_heads == core,
       "our core section order matches the live kicad-cli reference: %s" % ref_heads)
    # our exports parse-back-agree with kicad's own parser path (sanity):
    g = kicad_adapter.parse_exported_netlist(
        open(os.path.join(out_dir, "intent_04_oscillator.net")).read())
    ok(len(g.components) == 6, "sanity: our export parses back to 6 components")


def main() -> int:
    print("wyred-kicad exporter test suite")
    work = tempfile.mkdtemp(prefix="kexp_tests_")
    try:
        test_port_drift()
        out_dir = test_tree_export_and_determinism(work)
        test_roundtrip_all(out_dir)
        test_footprint_ladder(work)
        test_net_name_escape(work)
        test_unknown_role_fail_closed(work)
        test_syntax_reference(out_dir)
    except AssertionError as exc:
        print("\nFAILED: %s" % exc)
        return 1
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    print("\nrun_export_tests: OK (%d checks, %d loud skips)" % (_CHECKS[0], _SKIPS[0]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
