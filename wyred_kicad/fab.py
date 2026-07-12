"""Fab delegation wrappers: DRC + gerbers + drill + pos via kicad-cli, manifested.

WyredPlanKicadExport step 3.1 -- the pure-delegation conveniences of the
workflow design's fab surface. No wyred logic beyond invocation, manifesting,
and exit-code discipline; board layout itself stays delegated forever.

    python3 -m wyred_kicad.fab --board FILE.kicad_pcb --out DIR

Runs, as subprocesses (cross-tool composition is subprocess-only), against the
board:

  * ``kicad-cli pcb drc --exit-code-violations --format json`` -> DRC report;
  * ``kicad-cli pcb export gerbers``                           -> gerbers/ ;
  * ``kicad-cli pcb export drill --generate-map``              -> drill/ ;
  * ``kicad-cli pcb export pos --format csv --units mm``       -> <stem>.pos.csv .

and writes ``fab_manifest.json`` recording, per the plan: the full
``kicad-cli version --format about`` output (the version pin the design
mandates -- format drift is real, the corpus spans KiCad 4->10), the exact
argv of every invocation, every exit code, and the sha256 of every produced
file. **DRC violations propagate as the wrapper's own nonzero exit.**

Exit-code discipline (inherited from kicad_adapter): a stage's success is
judged by exit code + non-empty output only; stderr always carries harmless
Fontconfig noise and is never inspected for a verdict (a tail is surfaced only
to a human when a stage genuinely fails). The DRC subprocess returncode -- set
nonzero by ``--exit-code-violations`` when the board carries violations -- is
the authoritative "DRC failed" signal; the parsed per-category counts are the
audit trail, not the verdict.

Determinism, honestly scoped (plan step 3.1): gerber/drill outputs embed
creation dates, so fab outputs are *manifested* (hashed, versioned,
argv-recorded), never byte-goldened. The manifest itself carries NO wall-clock
of this run -- it is deterministic apart from the recorded hashes (whose values
vary because the hashed artifacts embed dates).

Toolchain-absent behavior (the kicad_adapter graceful-degradation contract):
kicad-cli absent -> exit 0 with a manifest carrying ``KEXPORT_TOOLCHAIN_UNAVAILABLE``
and a loud note -- never a pass-shaped silence, never a silent green.

Pure Python 3 stdlib; KiCad reached only by subprocess.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple

from wyred_kicad import __version__
from wyred_kicad import kicad_adapter

FAB_TOOL = "wyred-kicad %s" % __version__

# Structured report code (ContractProposalKicadExport.md section 2). Only the
# toolchain-unavailable confession from the fixed vocabulary applies to fab; a
# DRC violation is a board-quality fact recorded structurally (counts + nonzero
# exit), NOT a new KEXPORT_ code -- the code vocabulary is frozen by the proposal.
CODE_TOOLCHAIN_UNAVAILABLE = "KEXPORT_TOOLCHAIN_UNAVAILABLE"

_TIMEOUT = 600.0


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _stem_of(board_path: str) -> str:
    base = os.path.basename(board_path)
    return base[:-10] if base.endswith(".kicad_pcb") else base


def _write_json(path: str, obj: Any) -> None:
    """House serialization (EXPORT.md section 6): canonical, sorted, newline."""
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, indent=2, sort_keys=True) + "\n")


def _kicad_version(cli: str) -> Dict[str, Optional[str]]:
    """Return {plain, about} from ``kicad-cli version``; None on any failure.

    ``about`` is the full multi-line version-pin block the design mandates be
    recorded on every KiCad-touching output. Success is judged by exit code +
    non-empty output only (stderr ignored -- the kicad_adapter rule).
    """
    out: Dict[str, Optional[str]] = {"plain": None, "about": None}
    for fmt in ("plain", "about"):
        try:
            proc = subprocess.run(
                [cli, "version", "--format", fmt],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                timeout=60.0)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if proc.returncode == 0 and proc.stdout.strip():
            out[fmt] = proc.stdout.strip()
    return out


def _run(argv: List[str]) -> Tuple[int, str]:
    """Run a kicad-cli invocation; return (returncode, stderr_tail).

    A -1 returncode marks a launch/timeout failure (OSError/TimeoutExpired) so
    the caller treats it as a hard stage failure. stderr is captured only to
    surface a human tail on a genuine failure -- never inspected for a verdict.
    """
    try:
        proc = subprocess.run(
            argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            timeout=_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return -1, str(exc)
    return proc.returncode, (proc.stderr or "")[-400:]


def _dir_outputs(dirp: str) -> Dict[str, str]:
    """{filename: sha256} for every regular file directly under ``dirp`` (sorted)."""
    out: Dict[str, str] = {}
    if not os.path.isdir(dirp):
        return out
    for name in sorted(os.listdir(dirp)):
        full = os.path.join(dirp, name)
        if os.path.isfile(full):
            out[name] = _sha256(full)
    return out


def _file_output(path: str) -> Dict[str, str]:
    """{basename: sha256} for a single produced file, or {} when absent/empty."""
    if os.path.isfile(path) and os.path.getsize(path) > 0:
        return {os.path.basename(path): _sha256(path)}
    return {}


def _verdict(stages: Dict[str, Any]) -> Dict[str, Any]:
    """Pure exit-code discipline over the manifest ``stages`` dict.

    Nonzero iff an export stage genuinely failed (toolchain present, no output)
    OR DRC produced no report OR DRC reported violations. Extracted as a pure
    function of the recorded stage facts so the verdict is testable in both
    directions without a toolchain (a clean board is not needed to prove the
    exit-0 branch, and DRC violation counts are non-deterministic).
    """
    export_failures = [n for n in ("gerbers", "drill", "pos")
                       if not stages[n]["ran"]]
    drc = stages["drc"]
    drc_ran = bool(drc["ran"])
    drc_has_violations = bool(drc["has_violations"])
    failed = bool(export_failures) or not drc_ran or drc_has_violations
    return {
        "exit": 1 if failed else 0,
        "export_failures": export_failures,
        "drc_ran": drc_ran,
        "drc_has_violations": drc_has_violations,
    }


def _drc_counts(report_path: str) -> Optional[Dict[str, int]]:
    """Parse the DRC JSON report into per-category counts; None if unparseable.

    Records are the audit trail, not the verdict -- the DRC subprocess exit code
    (``--exit-code-violations``) is what drives the wrapper's nonzero exit.
    """
    try:
        with open(report_path, "r", encoding="utf-8") as fh:
            rep = json.load(fh)
    except (OSError, ValueError):
        return None
    v = len(rep.get("violations") or [])
    u = len(rep.get("unconnected_items") or [])
    s = len(rep.get("schematic_parity") or [])
    return {"violations": v, "unconnected_items": u,
            "schematic_parity": s, "total": v + u + s}


# ---------------------------------------------------------------------------
# the wrapper
# ---------------------------------------------------------------------------

def fab(board_path: str, out_dir: str) -> Dict[str, Any]:
    """Run the fab pack for one board; write fab_manifest.json; return it.

    The returned manifest always carries an ``exit`` key: 0 = clean (DRC passed
    and every export produced output) or the loud toolchain-absent degradation;
    1 = DRC violations OR a genuine export stage failure with the toolchain
    present.
    """
    os.makedirs(out_dir, exist_ok=True)
    stem = _stem_of(board_path)
    manifest_path = os.path.join(out_dir, "fab_manifest.json")

    cli = kicad_adapter.find_kicad_cli()
    manifest: Dict[str, Any] = {
        "fab_tool": FAB_TOOL,
        "board": os.path.basename(board_path),
        "board_sha256": _sha256(board_path) if os.path.isfile(board_path) else None,
        "kicad": {"cli": cli, "plain": None, "about": None},
        "stages": {},
        "codes": [],
        "notes": [],
    }

    # -- toolchain absent: loud degradation, exit 0 -------------------------
    if cli is None:
        manifest["codes"].append(CODE_TOOLCHAIN_UNAVAILABLE)
        manifest["notes"].append(
            "%s: %s -- fab pack NOT produced (no DRC/gerbers/drill/pos). This "
            "is a loud skip, never a silent green." % (
                CODE_TOOLCHAIN_UNAVAILABLE, kicad_adapter.UNAVAILABLE_NOTE))
        manifest["exit"] = 0
        _write_json(manifest_path, manifest)
        print("wyred_kicad.fab: %s (%s) -- degraded loudly, exit 0"
              % (CODE_TOOLCHAIN_UNAVAILABLE, kicad_adapter.UNAVAILABLE_NOTE))
        return manifest

    ver = _kicad_version(cli)
    manifest["kicad"]["plain"] = ver["plain"]
    manifest["kicad"]["about"] = ver["about"]

    gerbers_dir = os.path.join(out_dir, "gerbers")
    drill_dir = os.path.join(out_dir, "drill")
    os.makedirs(gerbers_dir, exist_ok=True)
    os.makedirs(drill_dir, exist_ok=True)
    drc_path = os.path.join(out_dir, "%s.drc.json" % stem)
    pos_path = os.path.join(out_dir, "%s.pos.csv" % stem)

    # -- DRC ----------------------------------------------------------------
    drc_argv = [cli, "pcb", "drc", "--exit-code-violations", "--format", "json",
                "-o", drc_path, board_path]
    drc_rc, drc_err = _run(drc_argv)
    drc_outputs = _file_output(drc_path)
    drc_counts = _drc_counts(drc_path) if drc_outputs else None
    # The report was written iff drc_outputs is non-empty. With the report
    # present, a nonzero rc means violations (expected, propagates); no report
    # means the DRC tool itself failed (a hard error).
    drc_ran = bool(drc_outputs)
    drc_has_violations = drc_ran and drc_rc != 0
    manifest["stages"]["drc"] = {
        "argv": drc_argv,
        "returncode": drc_rc,
        "ran": drc_ran,
        "outputs": drc_outputs,
        "counts": drc_counts,
        "has_violations": drc_has_violations,
    }

    # -- gerbers ------------------------------------------------------------
    gerbers_argv = [cli, "pcb", "export", "gerbers", "-o", gerbers_dir, board_path]
    g_rc, g_err = _run(gerbers_argv)
    g_outputs = _dir_outputs(gerbers_dir)
    manifest["stages"]["gerbers"] = {
        "argv": gerbers_argv, "returncode": g_rc,
        "ran": g_rc == 0 and bool(g_outputs), "outputs": g_outputs,
    }

    # -- drill (with map) ---------------------------------------------------
    drill_argv = [cli, "pcb", "export", "drill", "--generate-map",
                  "-o", drill_dir + os.sep, board_path]
    d_rc, d_err = _run(drill_argv)
    d_outputs = _dir_outputs(drill_dir)
    manifest["stages"]["drill"] = {
        "argv": drill_argv, "returncode": d_rc,
        "ran": d_rc == 0 and bool(d_outputs), "outputs": d_outputs,
    }

    # -- pos ----------------------------------------------------------------
    pos_argv = [cli, "pcb", "export", "pos", "--format", "csv", "--units", "mm",
                "-o", pos_path, board_path]
    p_rc, p_err = _run(pos_argv)
    p_outputs = _file_output(pos_path)
    manifest["stages"]["pos"] = {
        "argv": pos_argv, "returncode": p_rc,
        "ran": p_rc == 0 and bool(p_outputs), "outputs": p_outputs,
    }

    # -- verdict: exit-code discipline --------------------------------------
    verdict = _verdict(manifest["stages"])
    for name, tail in (("gerbers", g_err), ("drill", d_err), ("pos", p_err)):
        if name in verdict["export_failures"]:
            manifest["notes"].append(
                "export stage '%s' FAILED with the toolchain present (rc=%s): %s"
                % (name, manifest["stages"][name]["returncode"], tail.strip()[-300:]))
    if not verdict["drc_ran"]:
        manifest["notes"].append(
            "DRC produced no report with the toolchain present (rc=%s): %s"
            % (drc_rc, drc_err.strip()[-300:]))
    if verdict["drc_has_violations"]:
        manifest["notes"].append(
            "DRC reported %s violation(s) (%s) -- the wrapper's exit is nonzero; "
            "DRC violations propagate." % (
                (drc_counts or {}).get("total", "?"),
                ", ".join("%s=%s" % (k, drc_counts[k])
                          for k in ("violations", "unconnected_items",
                                    "schematic_parity"))
                if drc_counts else "counts unparsed"))

    manifest["exit"] = verdict["exit"]
    _write_json(manifest_path, manifest)

    def _n(stage: str) -> int:
        return len(manifest["stages"][stage]["outputs"])

    print("wyred_kicad.fab: %s -> gerbers(%d) drill(%d) pos(%d) drc(%s) "
          "[kicad %s]: exit %d%s"
          % (stem, _n("gerbers"), _n("drill"), _n("pos"),
             "%d viol" % drc_counts["total"] if drc_counts else "no-report",
             ver["plain"], manifest["exit"],
             "" if not manifest["notes"] else " -- see manifest notes"))
    for note in manifest["notes"]:
        print("  NOTE: %s" % note)
    return manifest


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python3 -m wyred_kicad.fab",
        description="Delegate a laid-out KiCad board to a version-pinned fab "
                    "pack (DRC + gerbers + drill + pos), manifested.")
    ap.add_argument("--board", metavar="FILE.kicad_pcb", required=True,
                    help="input laid-out KiCad board")
    ap.add_argument("--out", metavar="DIR", required=True,
                    help="output directory (gerbers/, drill/, .pos.csv, "
                         ".drc.json, fab_manifest.json land here)")
    args = ap.parse_args(argv)

    if not os.path.isfile(args.board):
        sys.stderr.write("fab: no such board file: %s\n" % args.board)
        return 2
    manifest = fab(args.board, args.out)
    return int(manifest.get("exit", 0))


if __name__ == "__main__":
    raise SystemExit(main())
