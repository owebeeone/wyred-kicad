#!/usr/bin/env python3
"""wyred-kicad 3D wrapper acceptance suite (WyredPlan3dRung1 step 2.1).

Own entry point, ``ok``/``skip`` style (matching run_export_tests.py). Exercises
``wyred_kicad.threed`` against the local kicad-cli and, for the hermetic leg,
the pinned klibs ``view/3dmodels``. Every toolchain/data dependency degrades
with a LOUD skip, never a silent pass:

  * kicad-cli absent            -> the whole toolchain-dependent block skips;
  * klibs resolver/view absent  -> the hermetic export + resolver DIFFERENTIAL
                                   skip (the pure-logic unit checks still run);
  * a t9y board absent          -> that board's checks skip.

The load-bearing check is the house-style DIFFERENTIAL: ``export_step``'s
confessed missing-model list (parsed from kicad-cli ``File not found``) must
EQUAL ``klibs.resolver``'s missing-exact set for the same board against the same
model dir -- two independent engines, one disagreement code (the step-1.3
differential, now wired here). Cross-repo composition is subprocess-only: klibs
is reached through its ``python3 -m klibs.resolver --json`` CLI and its
manifest, never imported.

    python3 wyred-kicad/tests/run_threed_tests.py    # exits 0 iff all pass

Corpus-safe: kicad-cli writes a ``.kicad_prl`` next to its input, so every board
is exported from a temp COPY; the read-only t9y corpus is never written.
Pure Python 3 stdlib.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(_HERE)          # wyred-kicad
_WZ = os.path.dirname(_REPO)            # wyred-wz
_LIMBO = os.path.dirname(_WZ)           # sibling root (holds wyred-klibs, wyred-t9y)
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

from wyred_kicad import threed  # noqa: E402

# t9y boards, via the wyred-wz/third-party symlink (WYRED_THIRD_PARTY override,
# run_gate.py's convention) -- content-based readiness.
THIRD_PARTY = os.environ.get("WYRED_THIRD_PARTY") or os.path.join(_WZ, "third-party")
BOARDS = {
    "watchy": os.path.join(THIRD_PARTY, "watchy", "Watchy.kicad_pcb"),
    "mppt-1210-hus": os.path.join(
        THIRD_PARTY, "libre-solar-mppt-1210-hus", "kicad", "mppt-1210-hus.kicad_pcb"),
    "mppt-2420-hc": os.path.join(
        THIRD_PARTY, "libre-solar-mppt-2420-hc", "kicad", "mppt-2420-hc.kicad_pcb"),
}
FIXDIR = os.path.join(_HERE, "fixtures", "threed_confessed")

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


def _klibs():
    """Locate the sibling wyred-klibs (external library) + its materialized
    packages3D view. Cross-repo composition is SUBPROCESS-ONLY: nothing here
    imports klibs -- the view path is read from its manifest (stdlib json) and
    the resolver is driven through its ``python3 -m klibs.resolver`` CLI.
    Returns ``(root, view)`` or ``None`` (LOUD-skip caller)."""
    root = os.environ.get("WYRED_KLIBS") or os.path.join(_LIMBO, "wyred-klibs")
    if not os.path.isfile(os.path.join(root, "klibs", "resolver.py")):
        return None
    try:
        m = json.load(open(os.path.join(root, "manifest.json")))
        view = os.path.join(root, "view", m["resolver"]["packages3d_view_root"])
    except (OSError, ValueError, KeyError):
        return None
    return (root, view) if os.path.isdir(view) else None


def _resolver_missing_cli(root: str, board: str, view: str):
    """The resolver's missing-exact set for ``board`` against ``view``, via its
    CLI (subprocess-only cross-repo composition; also exercises the resolver's
    ``--json`` contract). Returns a sorted list of refs whose exact path is
    absent from ``view``."""
    env = dict(os.environ)
    env["PYTHONPATH"] = root + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, "-m", "klibs.resolver", "--board", board,
         "--model-dir", view, "--json"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, text=True)
    if proc.returncode != 0:
        raise AssertionError("klibs.resolver CLI failed (%d): %s"
                             % (proc.returncode, proc.stderr))
    doc = json.loads(proc.stdout)
    return sorted(r["ref"] for r in doc["records"] if not r["exists"])


def _copy_board(board: str, work: str) -> str:
    dst = os.path.join(work, os.path.basename(board))
    shutil.copyfile(board, dst)
    return dst


# ===========================================================================


def test_pure_logic():
    print("pure-logic units (version parse, presets, PNG dims)")
    ok(threed._parse_version("10.0.4") == (10, 0, 4), "version '10.0.4' parses")
    ok(threed._parse_version("Version: 8.0.1, release build") == (8, 0, 1),
       "version parses out of a noisy line")
    ok(threed._parse_version("7.0.11")[:2] < threed.VERSION_FLOOR,
       "a 7.x install is below the documented floor (would hard-fail)")
    ok(threed._parse_version("10.0.4")[:2] >= threed.VERSION_FLOOR,
       "10.0.4 clears the floor")
    ok(set(threed.DEFAULT_VIEWS) == {"top", "bottom", "iso_front", "iso_back"},
       "four default render presets")
    ok(threed.RENDER_PRESETS["iso_front"] == ("--rotate", "-45,0,45", "--perspective"),
       "iso_front is the frozen -45,0,45 perspective fragment")
    # PNG dims helper on a hand-built 3x5 IHDR
    import struct
    png = (b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR"
           + struct.pack(">II", 3, 5) + b"\x08\x06\x00\x00\x00")
    tmp = tempfile.mktemp(suffix=".png")
    open(tmp, "wb").write(png)
    ok(threed._png_dims(tmp) == (3, 5), "PNG IHDR width/height parsed")
    os.unlink(tmp)
    # confessed-missing parser
    refs, raw = threed._confessed_missing(
        "File not found: ${A}/x.wrl\nnoise\n", "File not found: ${A}/x.wrl\n")
    ok(refs == ["${A}/x.wrl"] and raw == 2,
       "File-not-found parser dedupes to the unique set, counts instances")


def test_probe():
    print("capability probe")
    cli = threed.find_kicad_cli()
    if cli is None:
        skip("kicad-cli not found (%s) -- probe/export/render not exercised"
             % threed.UNAVAILABLE_NOTE)
        return None
    caps = threed.probe_capabilities()
    ok(caps.version_str.startswith("10.0.") or caps.version[:2] >= threed.VERSION_FLOOR,
       "probed version %s clears the floor" % caps.version_str)
    ok(caps.has_step("--include-tracks") and caps.has_step("--subst-models"),
       "STEP feature set includes --include-tracks + --subst-models")
    ok(caps.has_render("--rotate") and caps.has_render("--side"),
       "render feature set includes --rotate + --side")
    # capabilities JSON round-trips (the --probe CLI contract)
    ok(json.loads(json.dumps(caps.as_dict()))["version"] == list(caps.version),
       "capabilities serialize to JSON")
    return caps


def test_board(caps, klibs, board_id, work):
    board = BOARDS[board_id]
    if not os.path.isfile(board):
        skip("board %s absent at %s (t9y view not materialized?)" % (board_id, board))
        return
    print("board: %s" % board_id)
    copy = _copy_board(board, work)
    if klibs is None:
        # non-hermetic leg still proves STEP+render+sidecar; differential skips.
        root = view3d = None
        model_dirs = None
        skip("%s: klibs view absent -> hermetic differential not verified" % board_id)
    else:
        root, view3d = klibs
        model_dirs = [view3d]

    # -- STEP export + sidecar --------------------------------------------
    step_out = os.path.join(work, board_id + ".step")
    meta = threed.export_step(copy, step_out, model_dirs=model_dirs, caps=caps)
    ok(os.path.isfile(step_out) and os.path.getsize(step_out) > 1_000_000,
       "%s: STEP exists and is > 1 MB (%d bytes)" % (board_id, os.path.getsize(step_out)))
    sidecar = json.load(open(step_out + ".meta.json"))
    ok(sidecar["kicad_cli_version"].startswith("10.0."),
       "%s: sidecar records kicad-cli version %s" % (board_id, sidecar["kicad_cli_version"]))
    ok(sidecar["output"]["sha256"] and sidecar["output"]["size"] > 1_000_000
       and "argv" in sidecar and "wall_seconds" in sidecar,
       "%s: sidecar carries argv + sha256/size + wall time" % board_id)

    # -- the DIFFERENTIAL: kicad-cli confession == resolver missing set ----
    if model_dirs is not None:
        resolver_missing = _resolver_missing_cli(root, copy, view3d)
        confessed = sorted(sidecar["confessed_missing"])
        ok(confessed == resolver_missing,
           "%s: kicad-cli confessed-missing == resolver missing set (%d refs)"
           % (board_id, len(confessed)))
        ok(len(confessed) > 0,
           "%s: the confessed-missing set is non-empty (no silent absence)" % board_id)
        # and equals the checked-in expectation fixture
        fx = json.load(open(os.path.join(FIXDIR, board_id + ".missing.json")))
        ok(confessed == sorted(fx["confessed_missing"]),
           "%s: confessed-missing matches the checked-in fixture" % board_id)

    # -- renders: all presets, valid PNGs, dims within the requested canvas
    r = threed.render(copy, work, views=threed.DEFAULT_VIEWS,
                      width=800, height=450, model_dirs=model_dirs, caps=caps)
    ok(len(r["renders"]) == 4, "%s: 4 render presets produced" % board_id)
    for rm in r["renders"]:
        p = rm["output"]["path"]
        aw, ah = rm["actual_dims"]["width"], rm["actual_dims"]["height"]
        # kicad-cli 10.0.4 auto-crops to the board content bbox, so the PNG is a
        # little smaller than the requested canvas and varies per view -- assert
        # it FITS WITHIN the requested canvas and is within the crop margin
        # (observed <=32 px; 64 is safe). Exact-equality would be a false claim.
        ok(os.path.getsize(p) > 20_000 and threed._png_dims(p) == (aw, ah)
           and 0 < aw <= 800 and 0 < ah <= 450
           and aw >= 800 - 64 and ah >= 450 - 64,
           "%s/%s: PNG > 20 KB, valid header, %dx%d within requested 800x450"
           % (board_id, rm["view"], aw, ah))


def test_bad_pcb_nonzero(caps):
    print("deliberately bad pcb path -> nonzero exit")
    # via the module CLI (subprocess): a non-existent board must exit nonzero.
    env = dict(os.environ)
    env["PYTHONPATH"] = _REPO + os.pathsep + env.get("PYTHONPATH", "")
    work = tempfile.mkdtemp(prefix="threed_bad_")
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "wyred_kicad.threed",
             os.path.join(work, "no_such_board.kicad_pcb"), "--out", work],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, text=True)
        ok(proc.returncode != 0, "missing board -> CLI exits %d (nonzero)" % proc.returncode)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    # and export_step raises KicadCliError on a garbage board fed to kicad-cli
    if caps is not None:
        bad = tempfile.mktemp(suffix=".kicad_pcb")
        open(bad, "w").write("(not a real board)\n")
        raised = False
        try:
            threed.export_step(bad, tempfile.mktemp(suffix=".step"), caps=caps)
        except threed.KicadCliError:
            raised = True
        except threed.ThreedError:
            raised = True
        ok(raised, "export_step on a garbage board raises a ThreedError (hard fail)")
        os.unlink(bad)


def main() -> int:
    print("wyred-kicad threed (3D wrappers) test suite")
    work = tempfile.mkdtemp(prefix="threed_tests_")
    try:
        test_pure_logic()
        caps = test_probe()
        klibs = _klibs()
        if klibs is None:
            skip("klibs (WYRED_KLIBS?) or its packages3D view not present -- "
                 "hermetic differential not verified for any board")
        if caps is not None:
            for board_id in ("watchy", "mppt-1210-hus", "mppt-2420-hc"):
                test_board(caps, klibs, board_id, work)
        test_bad_pcb_nonzero(caps)
    except AssertionError as exc:
        print("\nFAILED: %s" % exc)
        return 1
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("\nrun_threed_tests: OK (%d checks, %d loud skips)" % (_CHECKS[0], _SKIPS[0]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
