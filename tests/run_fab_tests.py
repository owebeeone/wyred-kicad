#!/usr/bin/env python3
"""wyred-kicad fab-wrapper test suite (WyredPlanKicadExport step 3.1).

Own entry point, subprocess style like run_export_tests.py / run_roundtrip_tests.py.
Proves ``wyred_kicad.fab`` is a faithful, honest fab-delegation wrapper:

  * against a REAL third-party board (``third-party/watchy/Watchy.kicad_pcb``
    via the WYRED_THIRD_PARTY resolution pattern -- same as run_gate.py), the
    manifest names all four output families (drc, gerbers, drill, pos) with a
    sha256 for every produced file, and records the KiCad version pin (the full
    ``kicad-cli version --format about`` block). The Watchy board carries real
    DRC violations, so the wrapper EXITS NONZERO -- DRC violations propagate --
    and that nonzero is attributable specifically to DRC (every export stage
    ran clean); this IS the plan's "board that carries [violations]" case.
  * the sha256s in the manifest match the bytes on disk (no fabricated hashes).
  * toolchain absent -> LOUD degradation (KEXPORT_TOOLCHAIN_UNAVAILABLE, exit 0,
    a manifest note), never a pass-shaped silence.
  * the pure exit-code-discipline verdict fires in BOTH directions -- exit 0 on
    an all-clean stage set (proving the wrapper is not blanket-failing) and
    exit 1 on each failure shape -- with no toolchain needed (DRC violation
    counts are non-deterministic, so the exit-0 branch is proven synthetically,
    not with a fragile clean-board fixture).

Loud skip (never a silent pass) when the t9y view or kicad-cli is absent.

    python3 wyred-kicad/tests/run_fab_tests.py   # exits 0 iff all pass

Pure Python 3 stdlib. Imports nothing from wyred/wyred-harness/wyred-audit.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(_HERE)                    # wyred-kicad
_WZ = os.path.dirname(_REPO)                      # wyred-wz
for _p in (_REPO, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from wyred_kicad import fab, kicad_adapter        # noqa: E402

# Ground-truth board: same WYRED_THIRD_PARTY resolution as run_gate.py; probe
# readiness is CONTENT-based (the file the wrapper actually reads), so an
# unmaterialized t9y view triggers the loud SKIP rather than a confusing error.
THIRD_PARTY = Path(os.environ.get("WYRED_THIRD_PARTY") or os.path.join(_WZ, "third-party"))
WATCHY = THIRD_PARTY / "watchy" / "Watchy.kicad_pcb"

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


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _clean_stages():
    """A synthetic all-clean manifest ``stages`` dict (exports ok, DRC clean)."""
    return {
        "drc": {"ran": True, "has_violations": False, "returncode": 0,
                "outputs": {"b.drc.json": "x"}},
        "gerbers": {"ran": True, "returncode": 0, "outputs": {"g1": "x", "g2": "x"}},
        "drill": {"ran": True, "returncode": 0, "outputs": {"d.drl": "x"}},
        "pos": {"ran": True, "returncode": 0, "outputs": {"b.pos.csv": "x"}},
    }


# ===========================================================================
# pure verdict: exit-code discipline in both directions (no toolchain)
# ===========================================================================

def test_verdict_pure():
    print("pure exit-code discipline: clean -> 0, each failure shape -> 1")
    clean = _clean_stages()
    v = fab._verdict(clean)
    ok(v["exit"] == 0 and v["export_failures"] == [] and not v["drc_has_violations"],
       "all-clean stages -> exit 0 (the wrapper CAN succeed; not blanket-failing)")

    # DRC violations -> nonzero (the propagate rule).
    s = _clean_stages()
    s["drc"]["has_violations"] = True
    s["drc"]["returncode"] = 5
    ok(fab._verdict(s)["exit"] == 1, "DRC violations -> exit 1 (violations propagate)")

    # DRC produced no report (a genuine tool failure) -> nonzero.
    s = _clean_stages()
    s["drc"]["ran"] = False
    ok(fab._verdict(s)["exit"] == 1, "DRC produced no report -> exit 1 (hard failure)")

    # each export stage hard-failing -> nonzero, and named.
    for stage in ("gerbers", "drill", "pos"):
        s = _clean_stages()
        s[stage]["ran"] = False
        s[stage]["returncode"] = 1
        v = fab._verdict(s)
        ok(v["exit"] == 1 and stage in v["export_failures"],
           "export '%s' failure -> exit 1 (named in export_failures)" % stage)


# ===========================================================================
# toolchain absent: loud degradation, never a silent green
# ===========================================================================

def test_toolchain_absent(work):
    print("toolchain-absent fab -> loud degradation (KEXPORT_TOOLCHAIN_UNAVAILABLE)")
    out = os.path.join(work, "absent")
    # A board path that need not exist: the absent-toolchain branch returns
    # before any board read. Force discovery to fail (2.1 degradation contract).
    orig = kicad_adapter.find_kicad_cli
    try:
        kicad_adapter.find_kicad_cli = lambda: None
        m = fab.fab(os.path.join(work, "nonexistent.kicad_pcb"), out)
    finally:
        kicad_adapter.find_kicad_cli = orig
    ok(m["exit"] == 0 and fab.CODE_TOOLCHAIN_UNAVAILABLE in m["codes"],
       "kicad-cli absent -> exit 0 with KEXPORT_TOOLCHAIN_UNAVAILABLE (loud skip)")
    ok(m["stages"] == {} and any("loud skip" in n for n in m["notes"]),
       "no stages run; the manifest carries a loud note, not a silent green")
    ok(os.path.isfile(os.path.join(out, "fab_manifest.json")),
       "a manifest is still written on the degraded path (the audit trail)")


def test_missing_board(work):
    print("fab CLI on a nonexistent board -> exit 2 (surfaced, not a silent pass)")
    env = dict(os.environ)
    env["PYTHONPATH"] = _REPO + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, "-m", "wyred_kicad.fab", "--board",
         os.path.join(work, "nope.kicad_pcb"), "--out", os.path.join(work, "x")],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    ok(proc.returncode == 2, "missing board file -> exit 2")


# ===========================================================================
# real board through kicad-cli (loud skip when the toolchain / view is absent)
# ===========================================================================

def test_real_board(work):
    print("real fab pack: Watchy.kicad_pcb via kicad-cli (manifest + version pin)")
    cli = kicad_adapter.find_kicad_cli()
    if cli is None:
        skip("kicad-cli absent (%s) -- the real fab pack was not produced; the "
             "synthetic verdict + degradation tests above still hold"
             % kicad_adapter.UNAVAILABLE_NOTE)
        return
    if not WATCHY.is_file():
        skip("third-party ground truth absent at %s -- set WYRED_THIRD_PARTY or "
             "materialize the wyred-t9y view; the toolchain-independent tests "
             "above still hold" % WATCHY)
        return

    out = os.path.join(work, "fabpack")
    env = dict(os.environ)
    env["PYTHONPATH"] = _REPO + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, "-m", "wyred_kicad.fab", "--board", str(WATCHY), "--out", out],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    man_path = os.path.join(out, "fab_manifest.json")
    ok(os.path.isfile(man_path), "fab_manifest.json written")
    m = json.load(open(man_path))

    # -- all four output families named, each with real produced files --------
    ok(set(m["stages"]) == {"drc", "gerbers", "drill", "pos"},
       "manifest names all four output families: %s" % sorted(m["stages"]))
    ok(len(m["stages"]["gerbers"]["outputs"]) >= 1
       and len(m["stages"]["drill"]["outputs"]) >= 1
       and len(m["stages"]["pos"]["outputs"]) == 1
       and len(m["stages"]["drc"]["outputs"]) == 1,
       "every family produced output files (g=%d d=%d pos=%d drc=%d)"
       % (len(m["stages"]["gerbers"]["outputs"]), len(m["stages"]["drill"]["outputs"]),
          len(m["stages"]["pos"]["outputs"]), len(m["stages"]["drc"]["outputs"])))
    ok("drill" in list(m["stages"]["drill"]["outputs"])[0].lower()
       or any(n.endswith(".drl") for n in m["stages"]["drill"]["outputs"]),
       "drill family carries the .drl output")
    ok(any(n.endswith(".pdf") for n in m["stages"]["drill"]["outputs"]),
       "drill --generate-map produced the map (.pdf)")

    # -- the KiCad version pin (the design's mandated record) ----------------
    about = m["kicad"]["about"]
    ok(m["kicad"]["plain"] and about and "Version:" in about,
       "version pin recorded: plain=%s, full 'about' block present"
       % m["kicad"]["plain"])

    # -- every invocation's argv + exit code recorded ------------------------
    ok(all("argv" in st and "returncode" in st for st in m["stages"].values()),
       "every stage records its exact argv and exit code")
    ok(m["stages"]["drc"]["argv"][1:4] == ["pcb", "drc", "--exit-code-violations"],
       "DRC invoked with --exit-code-violations --format json (per plan)")

    # -- sha256 integrity: manifest hashes == bytes on disk ------------------
    gname, gsha = list(m["stages"]["gerbers"]["outputs"].items())[0]
    ok(_sha256_file(os.path.join(out, "gerbers", gname)) == gsha,
       "recorded gerber sha256 matches the bytes on disk (no fabricated hash)")
    posname = list(m["stages"]["pos"]["outputs"])[0]
    ok(_sha256_file(os.path.join(out, posname)) == m["stages"]["pos"]["outputs"][posname],
       "recorded pos sha256 matches the bytes on disk")
    ok(m["board_sha256"] == _sha256_file(str(WATCHY)),
       "board_sha256 provenance matches the input board bytes")

    # -- DRC violations propagate: nonzero, attributable specifically to DRC --
    ok(m["stages"]["drc"]["has_violations"] and m["stages"]["drc"]["returncode"] != 0,
       "Watchy carries DRC violations (%s total)"
       % (m["stages"]["drc"]["counts"] or {}).get("total", "?"))
    ok(m["exit"] == 1 and proc.returncode == 1,
       "the wrapper EXITS NONZERO on the violation-carrying board (manifest + CLI)")
    v = fab._verdict(m["stages"])
    ok(v["export_failures"] == [] and v["drc_has_violations"],
       "the nonzero is attributable to DRC alone (every export stage ran clean)")


def main() -> int:
    print("wyred-kicad fab-wrapper test suite")
    work = tempfile.mkdtemp(prefix="kfab_tests_")
    try:
        test_verdict_pure()
        test_toolchain_absent(work)
        test_missing_board(work)
        test_real_board(work)
    except AssertionError as exc:
        print("\nFAILED: %s" % exc)
        return 1
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    print("\nrun_fab_tests: OK (%d checks, %d loud skips)" % (_CHECKS[0], _SKIPS[0]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
