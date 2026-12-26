"""Round-trip driver: exporter .net -> KiCad board -> re-extraction + report.

WyredPlanKicadExport step 2.1. Makes KiCad itself consume our ``.net`` and
hands back a ``schema.CanonicalGraph``, degrading loudly (never silently) when
the toolchain is absent.

    python3 -m wyred_kicad.roundtrip --net FILE --out DIR

Pipeline (all cross-tool composition is subprocess-only):

  1. Discover KiCad's bundled Python (:func:`boardbuild.find_bundled_python`)
     and ``kicad-cli`` (:func:`kicad_adapter.find_kicad_cli`).
  2. Build the board: run :mod:`boardbuild` under the bundled interpreter as a
     subprocess (KiCad's own engine realizes the netlist and writes the
     ``.kicad_pcb``).
  3. Re-extract that board via the ported :func:`pcb_extract.extract_pcb`
     (KiCad-authored file, our neutral read-back).
  4. Second, fully-KiCad-authored read-back leg when ``kicad-cli`` is present:
     ``kicad-cli pcb export ipcd356`` (KiCad's own netlist-of-the-board).
  5. Write ``<stem>.scene.json`` (:mod:`scene`), the board's geometry, so every
     board generated here can become an AnchorSCAD model in ``wyred-3d``.
  6. Write ``<stem>.roundtrip.json`` recording both KiCad version pins
     (``kicad-cli version --format about`` and the bundled ``pcbnew.Version()``)
     and asserting they agree.

Toolchain-absent behavior (the kicad_adapter graceful-degradation contract):
exit 0 with a report carrying ``KEXPORT_TOOLCHAIN_UNAVAILABLE`` and a loud note
-- never a pass-shaped silence. A genuine build failure while the toolchain IS
present is a hard error (nonzero exit), surfaced with the failure tail.

The differential verdict (source L2 vs this re-extraction) is step 2.2's job;
this driver only realizes the board and reports the read-back. Pure Python 3
stdlib; ``pcbnew`` is reached only via the boardbuild subprocess.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from wyred_kicad import __version__
from wyred_kicad import boardbuild
from wyred_kicad import kicad_adapter
from wyred_kicad import pcb_extract
from wyred_kicad import scene
from wyred_kicad import schema

ROUNDTRIP_TOOL = "wyred-kicad %s" % __version__

# Structured report codes (ContractProposalKicadExport.md section 2).
CODE_TOOLCHAIN_UNAVAILABLE = "KEXPORT_TOOLCHAIN_UNAVAILABLE"


def _stem_of(net_path: str) -> str:
    base = os.path.basename(net_path)
    return base[:-4] if base.endswith(".net") else base


def _kicad_cli_version(cli: str) -> Dict[str, Optional[str]]:
    """Return {plain, about} from ``kicad-cli version``; None on any failure.

    stderr is ignored (Fontconfig noise); success is judged by exit code +
    non-empty output only (the kicad_adapter rule).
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


def _ipcd356(cli: str, board_path: str, out_path: str) -> Dict[str, Any]:
    """KiCad's own netlist-of-the-board (a fully KiCad-authored read-back leg)."""
    try:
        proc = subprocess.run(
            [cli, "pcb", "export", "ipcd356", "-o", out_path, board_path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            timeout=120.0)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"attempted": True, "ok": False, "note": str(exc)}
    ok = (proc.returncode == 0
          and os.path.isfile(out_path) and os.path.getsize(out_path) > 0)
    return {"attempted": True, "ok": ok,
            "path": os.path.basename(out_path) if ok else None}


def _write_json(path: str, obj: Any) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, indent=2, sort_keys=True) + "\n")


def roundtrip(net_path: str, out_dir: str) -> Dict[str, Any]:
    """Run the round-trip for one ``.net``; write the report; return it.

    The returned report always carries an ``exit`` key (0 = success or loud
    degradation, 1 = a real failure with the toolchain present).
    """
    os.makedirs(out_dir, exist_ok=True)
    stem = _stem_of(net_path)
    report_path = os.path.join(out_dir, "%s.roundtrip.json" % stem)
    board_path = os.path.join(out_dir, "%s.kicad_pcb" % stem)

    bundled_py = boardbuild.find_bundled_python()
    cli = kicad_adapter.find_kicad_cli()

    report: Dict[str, Any] = {
        "net": os.path.basename(net_path),
        "roundtrip_tool": ROUNDTRIP_TOOL,
        "toolchain": {
            "bundled_python": bundled_py,
            "kicad_cli": cli,
            "pcbnew_version": None,
            "kicad_cli_version": None,
            "kicad_cli_about": None,
            "version_match": None,
        },
        "board": {"path": None, "built": False, "stats": {}},
        "extracted": {},
        "ipcd356": {"attempted": False, "ok": False},
        "codes": [],
        "notes": [],
    }

    # kicad-cli version pin (independent of the build leg).
    if cli is not None:
        ver = _kicad_cli_version(cli)
        report["toolchain"]["kicad_cli_version"] = ver["plain"]
        report["toolchain"]["kicad_cli_about"] = ver["about"]

    # -- toolchain absent: loud degradation, exit 0 -------------------------
    if bundled_py is None:
        report["codes"].append(CODE_TOOLCHAIN_UNAVAILABLE)
        report["notes"].append(
            "%s: %s -- round-trip NOT performed (no board realized). This is a "
            "loud skip, never a silent green." % (
                CODE_TOOLCHAIN_UNAVAILABLE, boardbuild.UNAVAILABLE_NOTE))
        report["exit"] = 0
        _write_json(report_path, report)
        print("wyred_kicad.roundtrip: %s (%s) -- degraded loudly, exit 0"
              % (CODE_TOOLCHAIN_UNAVAILABLE, boardbuild.UNAVAILABLE_NOTE))
        return report

    # -- build the board under the bundled interpreter ----------------------
    ok, info = boardbuild.build_board(net_path, board_path, python=bundled_py)
    result = info.get("result") or {}
    report["toolchain"]["pcbnew_version"] = result.get("pcbnew_version")
    report["board"]["stats"] = {
        k: result[k] for k in ("components", "nets", "pads", "connected_pads")
        if k in result}

    if not ok:
        # Toolchain present but the build genuinely failed: a hard error,
        # surfaced with the failure tail (never a pretend import). The
        # risk-logged fallback (parse-back-only + recorded deferral) is a
        # future-KiCad contingency a human elects, not an auto-pass here.
        report["board"]["built"] = False
        report["notes"].append(
            "board build FAILED with the toolchain present (rc=%s): %s"
            % (info.get("returncode"), info.get("stderr_tail", "").strip()[-400:]))
        report["exit"] = 1
        _write_json(report_path, report)
        sys.stderr.write(
            "wyred_kicad.roundtrip: board build FAILED for %s (rc=%s)\n%s\n"
            % (stem, info.get("returncode"), info.get("stderr_tail", "")))
        return report

    report["board"]["built"] = True
    report["board"]["path"] = os.path.basename(board_path)

    # version-pin assertion: bundled pcbnew vs kicad-cli (record both).
    pcbnew_ver = report["toolchain"]["pcbnew_version"]
    cli_ver = report["toolchain"]["kicad_cli_version"]
    if pcbnew_ver is not None and cli_ver is not None:
        match = (pcbnew_ver == cli_ver)
        report["toolchain"]["version_match"] = match
        if not match:
            report["notes"].append(
                "KiCad version pin MISMATCH: bundled pcbnew=%s vs kicad-cli=%s "
                "-- the board was realized by pcbnew; the ipcd356 leg used "
                "kicad-cli. Recorded, surfaced loudly." % (pcbnew_ver, cli_ver))

    # -- neutral read-back: ported pcb_extract ------------------------------
    graph = pcb_extract.extract_pcb(board_path)
    report["extracted"] = {
        "components": len(graph.components),
        "nets": len(graph.nets),
        "escalations": list(graph.escalations),
        "graph": schema.to_json(graph),
    }

    # -- second, fully-KiCad-authored read-back leg (when kicad-cli present) -
    if cli is not None:
        d356 = os.path.join(out_dir, "%s.d356" % stem)
        report["ipcd356"] = _ipcd356(cli, board_path, d356)

    # -- geometry for the AnchorSCAD model -----------------------------------
    # Footprints synthesized here name no 3D models, so there is nothing for
    # KiCad's 3D export to measure; the scene records the heights as unknown.
    try:
        report["scene"] = scene.write_scene(
            Path(board_path), Path(out_dir), models=False).name
    except scene.SceneError as exc:
        report["notes"].append("board geometry FAILED: %s" % exc)
        report["exit"] = 1
        _write_json(report_path, report)
        sys.stderr.write("wyred_kicad.roundtrip: board geometry FAILED for %s: %s\n"
                         % (stem, exc))
        return report

    report["exit"] = 0
    _write_json(report_path, report)

    print("wyred_kicad.roundtrip: %s -> %s (pcbnew %s): %d comps, %d nets, "
          "%d/%d pads connected; re-extracted %d comps / %d nets%s"
          % (stem, os.path.basename(board_path), pcbnew_ver,
             report["board"]["stats"].get("components", 0),
             report["board"]["stats"].get("nets", 0),
             report["board"]["stats"].get("connected_pads", 0),
             report["board"]["stats"].get("pads", 0),
             report["extracted"]["components"], report["extracted"]["nets"],
             "" if not report["ipcd356"].get("attempted")
             else " (ipcd356 %s)" % ("ok" if report["ipcd356"]["ok"] else "FAILED")))
    if graph.escalations:
        print("  NOTE: re-extraction escalations: %s"
              % "; ".join(e.split(":")[0] for e in graph.escalations))
    return report


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python3 -m wyred_kicad.roundtrip",
        description="Round-trip an exporter .net through KiCad's own engine.")
    ap.add_argument("--net", metavar="FILE", required=True,
                    help="input .net (the exporter's (export (version \"E\")) dialect)")
    ap.add_argument("--out", metavar="DIR", required=True,
                    help="output directory (board, report, ipcd356 land here)")
    args = ap.parse_args(argv)

    if not os.path.isfile(args.net):
        sys.stderr.write("roundtrip: no such .net file: %s\n" % args.net)
        return 2
    report = roundtrip(args.net, args.out)
    return int(report.get("exit", 0))


if __name__ == "__main__":
    raise SystemExit(main())
