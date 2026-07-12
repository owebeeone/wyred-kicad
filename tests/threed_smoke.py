#!/usr/bin/env python3
"""Three-board 3D smoke (WyredPlan3dRung1 step 2.2).

Runs the step-2.1 wrappers (``wyred_kicad.threed``) over the format-spanning
t9y trio -- watchy (KiCad 7 format), mppt-1210-hus + mppt-2420-hc (KiCad 5
format) -- twice: once HERMETIC (models resolved against the pinned klibs
``view/3dmodels``) and once against the LOCAL kicad-cli bundle. It records both
sidecars, the per-file sha256 across a double run, and the hermetic-vs-local
diff into a smoke report (JSON + Markdown) in the out dir.

Advisory, not oracle (design §5): nothing here touches goldens, the artifact
tree, or the gate. All outputs land under a gitignored scratch dir (default
``wyred-kicad/scratch/threed_smoke``); the read-only t9y corpus boards are
copied before kicad-cli runs (it writes a ``.kicad_prl`` next to its input), so
``wyred-t9y materialize.py --check`` still passes afterward.

DETERMINISM IS MEASURED, NOT ASSERTED. Re-running each STEP export / render
twice and recording the sha256s is the point; no hash is ever promoted to a
golden or a gate check. Observed on the build machine: renders are byte-
identical back-to-back; STEP is NOT byte-stable -- its FILE_NAME header embeds
the output basename + a wall-clock timestamp AND OpenCASCADE re-assigns entity
numbers per run, so even a header-stripped compare differs. The report says so.

What IS asserted (mechanical acceptance): per board and per leg, STEP > 500 KB
and >= 3 render PNGs each > 20 KB with valid headers; and the hermetic
confessed-missing list equals the checked-in per-board fixture.

    python3 wyred-kicad/tests/threed_smoke.py [--out DIR]   # exits 0 iff all pass

Pure Python 3 stdlib.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import shutil
import sys
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(_HERE)          # wyred-kicad
_WZ = os.path.dirname(_REPO)            # wyred-wz
_LIMBO = os.path.dirname(_WZ)
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

from wyred_kicad import threed  # noqa: E402

THIRD_PARTY = os.environ.get("WYRED_THIRD_PARTY") or os.path.join(_WZ, "third-party")
FIXDIR = os.path.join(_HERE, "fixtures", "threed_confessed")
BOARDS = [
    ("watchy", "KiCad 7 format",
     os.path.join(THIRD_PARTY, "watchy", "Watchy.kicad_pcb")),
    ("mppt-1210-hus", "KiCad 5 format",
     os.path.join(THIRD_PARTY, "libre-solar-mppt-1210-hus", "kicad",
                  "mppt-1210-hus.kicad_pcb")),
    ("mppt-2420-hc", "KiCad 5 format",
     os.path.join(THIRD_PARTY, "libre-solar-mppt-2420-hc", "kicad",
                  "mppt-2420-hc.kicad_pcb")),
]

_FAILS = []


def _check(cond: bool, what: str) -> None:
    status = "ok" if cond else "FAIL"
    print("    [%-4s] %s" % (status, what))
    if not cond:
        _FAILS.append(what)


def _klibs_view():
    """The klibs packages3D view dir (external library), read from its manifest
    with stdlib json -- no klibs import (cross-repo composition stays
    subprocess/data-only; the smoke asserts against a checked-in fixture, not
    the resolver). Returns the view dir or None."""
    root = os.environ.get("WYRED_KLIBS") or os.path.join(_LIMBO, "wyred-klibs")
    try:
        m = json.load(open(os.path.join(root, "manifest.json")))
        view = os.path.join(root, "view", m["resolver"]["packages3d_view_root"])
    except (OSError, ValueError, KeyError):
        return None
    return view if os.path.isdir(view) else None


def _leg(caps, board_copy, board_id, leg_dir, model_dirs):
    """One export+render leg; returns the recorded slice."""
    os.makedirs(leg_dir, exist_ok=True)
    step_out = os.path.join(leg_dir, board_id + ".step")
    step_meta = threed.export_step(board_copy, step_out, model_dirs=model_dirs, caps=caps)
    r = threed.render(board_copy, leg_dir, views=threed.DEFAULT_VIEWS,
                      model_dirs=model_dirs, caps=caps)
    return {
        "model_dirs": step_meta["model_dirs"],
        "step": {"path": step_meta["output"]["path"],
                 "sha256": step_meta["output"]["sha256"],
                 "size": step_meta["output"]["size"],
                 "confessed_missing": step_meta["confessed_missing"],
                 "confessed_missing_count": step_meta["confessed_missing_count"]},
        "renders": [{"view": rm["view"], "path": rm["output"]["path"],
                     "sha256": rm["output"]["sha256"], "size": rm["output"]["size"],
                     "requested_dims": rm["requested_dims"],
                     "actual_dims": rm["actual_dims"]}
                    for rm in r["renders"]],
    }


def _determinism(caps, board_copy, board_id, det_dir, model_dirs):
    """Measure (do NOT assert) byte-stability: STEP x2 and one render x2."""
    os.makedirs(det_dir, exist_ok=True)
    s1 = threed.export_step(board_copy, os.path.join(det_dir, "run1.step"),
                            model_dirs=model_dirs, caps=caps)["output"]["sha256"]
    s2 = threed.export_step(board_copy, os.path.join(det_dir, "run2.step"),
                            model_dirs=model_dirs, caps=caps)["output"]["sha256"]
    r1 = threed.render(board_copy, det_dir, views=("top",), board_name="run1",
                       model_dirs=model_dirs, caps=caps)["renders"][0]["output"]["sha256"]
    r2 = threed.render(board_copy, det_dir, views=("top",), board_name="run2",
                       model_dirs=model_dirs, caps=caps)["renders"][0]["output"]["sha256"]
    return {
        "step": {"run1_sha256": s1, "run2_sha256": s2,
                 "byte_identical": s1 == s2,
                 "note": threed._STEP_DETERMINISM_NOTE},
        "render_top": {"run1_sha256": r1, "run2_sha256": r2,
                       "byte_identical": r1 == r2,
                       "note": "renders carry no filename/timestamp; observed "
                               "byte-identical here, but no render hash is a "
                               "golden (may differ on other machines/GPUs)"},
    }


def _hermetic_vs_local(hermetic, local):
    hm = set(hermetic["step"]["confessed_missing"])
    lo = set(local["step"]["confessed_missing"])
    return {
        "step_size_hermetic": hermetic["step"]["size"],
        "step_size_local": local["step"]["size"],
        "confessed_only_hermetic": sorted(hm - lo),
        "confessed_only_local": sorted(lo - hm),
        "confessed_identical": hm == lo,
    }


def _assert_leg(board_id, leg_name, leg):
    _check(leg["step"]["size"] > 500_000,
           "%s/%s: STEP > 500 KB (%d bytes)" % (board_id, leg_name, leg["step"]["size"]))
    good = [r for r in leg["renders"]
            if r["size"] > 20_000 and r["actual_dims"]["width"] > 0
            and r["actual_dims"]["height"] > 0]
    _check(len(good) >= 3,
           "%s/%s: >= 3 render PNGs > 20 KB with valid headers (%d/%d)"
           % (board_id, leg_name, len(good), len(leg["renders"])))


def _markdown(report):
    lines = ["# threed smoke report (WyredPlan3dRung1 step 2.2)", "",
             "- kicad-cli: `%s` (%s)" % (report["kicad_cli"], report["version"]),
             "- generated: %s" % report["generated"],
             "- determinism: %s" % report["determinism_summary"], ""]
    for bid, b in report["boards"].items():
        lines.append("## %s (%s)" % (bid, b["format"]))
        for leg in ("hermetic", "local"):
            L = b[leg]
            lines.append("- **%s** STEP %d B `%s…` · renders: %s"
                         % (leg, L["step"]["size"], L["step"]["sha256"][:12],
                            ", ".join("%s %dx%d %dB" % (r["view"],
                                      r["actual_dims"]["width"], r["actual_dims"]["height"],
                                      r["size"]) for r in L["renders"])))
        d = b["determinism"]
        lines.append("- determinism: STEP byte-identical=%s (run1 `%s…` run2 `%s…`); "
                     "render byte-identical=%s"
                     % (d["step"]["byte_identical"], d["step"]["run1_sha256"][:12],
                        d["step"]["run2_sha256"][:12], d["render_top"]["byte_identical"]))
        hv = b["hermetic_vs_local"]
        lines.append("- hermetic-vs-local: confessed_identical=%s "
                     "(only-hermetic=%d only-local=%d); STEP size h=%d l=%d"
                     % (hv["confessed_identical"], len(hv["confessed_only_hermetic"]),
                        len(hv["confessed_only_local"]), hv["step_size_hermetic"],
                        hv["step_size_local"]))
        lines.append("")
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="threed_smoke", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=os.path.join(_REPO, "scratch", "threed_smoke"),
                    help="output dir (gitignored; default wyred-kicad/scratch/threed_smoke)")
    args = ap.parse_args(argv)

    cli = threed.find_kicad_cli()
    if cli is None:
        bang = "!" * 70
        print(bang)
        print("!!! SKIPPED: threed smoke -- %s. STEP/render NOT exercised."
              % threed.UNAVAILABLE_NOTE)
        print("!!! (install KiCad 10.x / set %s to a kicad-cli binary)" % threed.KICAD_CLI_ENV)
        print(bang)
        return 0
    caps = threed.probe_capabilities(cli)
    view = _klibs_view()
    if view is None:
        print("!" * 70)
        print("!!! klibs view/3dmodels not materialized -- hermetic leg falls back")
        print("!!! to the local bundle; the hermetic differential is NOT verified.")
        print("!!! (run `python3 materialize.py --3d-from-board <pcb>` in wyred-klibs)")
        print("!" * 70)

    out = os.path.abspath(args.out)
    os.makedirs(out, exist_ok=True)
    report = {
        "tool": threed.TOOL, "kicad_cli": caps.cli, "version": caps.version_str,
        "generated": datetime.datetime.now().isoformat(timespec="seconds"),
        "hermetic_model_dir": view,
        "determinism_summary": ("renders byte-identical back-to-back on this "
                                "machine; STEP NOT byte-stable (FILE_NAME header "
                                "+ OpenCASCADE entity renumbering) -- no hash is "
                                "a golden or gate check"),
        "boards": {},
    }
    work = tempfile.mkdtemp(prefix="threed_smoke_")
    try:
        for board_id, fmt, board in BOARDS:
            print("board: %s (%s)" % (board_id, fmt))
            if not os.path.isfile(board):
                bang = "!" * 70
                print(bang)
                print("!!! SKIPPED board %s: not present at %s" % (board_id, board))
                print("!!! (t9y view not materialized) -- NOT smoke-tested this run")
                print(bang)
                continue
            board_copy = os.path.join(work, os.path.basename(board))
            shutil.copyfile(board, board_copy)
            bdir = os.path.join(out, board_id)

            hermetic = _leg(caps, board_copy, board_id, os.path.join(bdir, "hermetic"),
                            [view] if view else None)
            local = _leg(caps, board_copy, board_id, os.path.join(bdir, "local"), None)
            det = _determinism(caps, board_copy, board_id, os.path.join(bdir, "determinism"),
                               [view] if view else None)
            hv = _hermetic_vs_local(hermetic, local)

            b = {"format": fmt, "board_file": board, "hermetic": hermetic,
                 "local": local, "determinism": det, "hermetic_vs_local": hv}
            report["boards"][board_id] = b

            _assert_leg(board_id, "hermetic", hermetic)
            _assert_leg(board_id, "local", local)
            # confessed-missing (hermetic) == checked-in fixture
            fx_path = os.path.join(FIXDIR, board_id + ".missing.json")
            if view and os.path.isfile(fx_path):
                fx = json.load(open(fx_path))
                _check(sorted(hermetic["step"]["confessed_missing"])
                       == sorted(fx["confessed_missing"]),
                       "%s: hermetic confessed-missing == checked-in fixture (%d)"
                       % (board_id, fx["confessed_missing_count"]))
            # the report structurally records the double-run sha256 + h-vs-l diff
            _check("run1_sha256" in det["step"] and "run2_sha256" in det["step"]
                   and "confessed_identical" in hv,
                   "%s: report records double-run sha256 + hermetic-vs-local diff"
                   % board_id)
    finally:
        shutil.rmtree(work, ignore_errors=True)

    json_path = os.path.join(out, "smoke_report.json")
    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2, sort_keys=True)
        fh.write("\n")
    md_path = os.path.join(out, "smoke_report.md")
    with open(md_path, "w", encoding="utf-8") as fh:
        fh.write(_markdown(report))

    print("-" * 70)
    print("smoke report: %s" % json_path)
    print("              %s" % md_path)
    if _FAILS:
        print("threed_smoke: FAIL (%d assertion(s))" % len(_FAILS))
        for f in _FAILS:
            print("  - %s" % f)
        return 1
    print("threed_smoke: PASS (%d board(s); determinism measured & recorded)"
          % len(report["boards"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
