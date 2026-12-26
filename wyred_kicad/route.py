"""Connect a board that has positions but no tracks, using Freerouting, and check it in KiCad.

    python3 -m wyred_kicad.route DIR/NAME --router PROGRAM [--seconds N] [--passes N]
    python3 -m wyred_kicad.route DIR/NAME --check-only

Reads the three neutral files of ``layout_write``. The router's result goes back into
``NAME.layout.json`` as tracks and vias. The board is then written again from the three
files alone, and that board is the one KiCad checks: ``NAME.kicad_pcb`` and
``NAME.check.json``. Exit 0 means no errors and nothing unconnected.

The router's own count is never believed. Whatever KiCad rejects is removed and routed
again, up to ``--passes`` times, and loose pieces of ground copper are joined with vias.
On a Mac the router runs without network access.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional

from wyred_kicad.kicad_adapter import find_kicad_cli
from wyred_kicad.boardbuild import find_bundled_python
from wyred_kicad.layout_read import LayoutReadError, read_board, write_json
from wyred_kicad.layout_write import LayoutError, fill, write_board

STEPS = Path(__file__).with_name("_route_steps.py")
OFFLINE = "(version 1)(allow default)(deny network*)"


class RouteError(Exception):
    """Routing could not run at all. A board with faults is a result, not an error."""


def _read(stem: Path) -> Dict[str, Any]:
    return {k: json.loads(Path("%s.%s.json" % (stem, k)).read_text(encoding="utf-8"))
            for k in ("board", "layout", "footprints")}


def _write(files: Dict[str, Any], folder: Path, name: str) -> Path:
    pcb, project = write_board(files["board"], files["layout"], files["footprints"], name)
    (folder / (name + ".kicad_pro")).write_text(project, encoding="utf-8")
    path = folder / (name + ".kicad_pcb")
    path.write_text(pcb, encoding="utf-8")
    return path


def _step(*args: Any) -> str:
    python = find_bundled_python()
    if python is None:
        raise RouteError("KiCad's own Python was not found")
    run = subprocess.run([python, str(STEPS), *map(str, args)], text=True, timeout=600,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if run.returncode != 0:
        raise RouteError("step %s failed: %s" % (args[0], run.stderr.strip()[-400:]))
    return run.stdout


def check(pcb: Path, report: Path) -> Dict[str, Any]:
    """KiCad's design rule check, as {"errors", "warnings", "unconnected"} and the details."""
    cli = find_kicad_cli()
    if cli is None:
        raise RouteError("kicad-cli was not found")
    run = subprocess.run([cli, "pcb", "drc", "--format", "json", "--severity-all", "-o", str(report),
                          str(pcb)], text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         timeout=300)
    if run.returncode != 0 or not report.is_file():
        raise RouteError("KiCad could not check %s: %s" % (pcb.name, run.stdout.strip()[-300:]))
    found = json.loads(report.read_text(encoding="utf-8"))
    kinds = {level: Counter(v["type"] for v in found["violations"] if v["severity"] == level)
             for level in ("error", "warning")}
    return {"errors": dict(kinds["error"]), "warnings": dict(kinds["warning"]),
            "unconnected": len(found["unconnected_items"])}


def _faults(result: Dict[str, Any]) -> int:
    return sum(result["errors"].values()) + result["unconnected"]


def _router(program: str, folder: Path, name: str, layers: List[bool], seconds: int) -> None:
    session = folder / (name + ".ses")
    session.unlink(missing_ok=True)
    command = [program, "--user_data_path=%s" % (folder / "router"),
               "--usage_and_diagnostic_data.disable_analytics=true", "--gui.enabled=false",
               "--api_server.enabled=false", "--router.max_threads=1",
               "--router.job_timeout=00:%02d:%02d" % divmod(seconds, 60),
               "--router.layers.routable=" + ",".join(str(x).lower() for x in layers),
               "-de", "+".join(str(folder / (name + e)) for e in (".dsn", ".kicad_pro", ".kicad_pcb")),
               "-do", str(session)]
    if sys.platform == "darwin":
        command = ["/usr/bin/sandbox-exec", "-p", OFFLINE, *command]
    with open(folder / "router.log", "a", encoding="utf-8") as log:
        subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, timeout=seconds + 120)
    if not session.is_file():
        raise RouteError("the router gave no result; see %s" % (folder / "router.log"))


def route(stem: Path, program: str, seconds: int = 180, passes: int = 3) -> Dict[str, Any]:
    """Fill in the tracks and vias of ``stem``'s layout file."""
    files, name = _read(stem), stem.name
    files["layout"].update(tracks=[], vias=[])
    board = files["board"]
    layers = [e["use"] == "signal" for e in board["layers"] if e["kind"] == "copper"]
    poured = sorted({a["net"] for a in files["layout"]["areas"]
                     if {"top", "bottom"} <= set(a["layers"])})
    usual = next(c for c in board["classes"] if c["nets"] == "others")
    history = []
    with tempfile.TemporaryDirectory(prefix="wyred-route.") as tmp:
        folder = Path(tmp)
        base = _write(files, folder, "base")
        shutil.copyfile(base.with_suffix(".kicad_pro"), folder / (name + ".kicad_pro"))
        bare, dsn = folder / (name + ".kicad_pcb"), folder / (name + ".dsn")
        _step("export", base, dsn, bare)
        best = None
        for n in range(passes):
            _router(program, folder, name, layers, seconds if n == 0 else max(30, seconds // 3))
            routed = folder / ("routed%d.kicad_pcb" % n)
            shutil.copyfile(folder / (name + ".kicad_pro"), routed.with_suffix(".kicad_pro"))
            _step("load", base, folder / (name + ".ses"), routed)
            joined = routed
            for net in poured:
                target = folder / ("joined%d.kicad_pcb" % n)
                _step("stitch", joined, target, net, usual["via"], usual["via_hole"],
                      board["limits"]["via"], board["limits"]["hole"], usual["clearance"])
                joined = target
            shutil.copyfile(folder / (name + ".kicad_pro"), joined.with_suffix(".kicad_pro"))
            result = check(joined, folder / "joined.json")
            history.append(result)
            if best is None or _faults(result) < _faults(best[0]):
                best = (result, joined)
            if not _faults(result):
                break
            check(routed, folder / "routed.json")
            if n < passes - 1:
                fixed = folder / ("repaired%d.kicad_pcb" % n)
                shutil.copyfile(base.with_suffix(".kicad_pro"), fixed.with_suffix(".kicad_pro"))
                _step("repair", routed, folder / "routed.json", fixed)
                _step("export", fixed, dsn, bare)
        done = read_board(best[1])[1]
    files["layout"].update(tracks=done["tracks"], vias=done["vias"])
    files["layout"]["made_by"]["router"] = Path(program).name
    write_json(Path("%s.layout.json" % stem), files["layout"])
    return {"passes": history}


def finish(stem: Path) -> Dict[str, Any]:
    """Write the board from its three files, let KiCad fill the copper, and check it."""
    pcb = _write(_read(stem), stem.parent, stem.name)
    fill(pcb)
    return check(pcb, Path("%s.check.json" % stem))


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m wyred_kicad.route")
    ap.add_argument("stem", type=Path, help="DIR/NAME, without .board.json")
    ap.add_argument("--router", help="the Freerouting command-line program")
    ap.add_argument("--check-only", action="store_true", help="keep the tracks that are there")
    ap.add_argument("--seconds", type=int, default=180, help="limit for the first pass")
    ap.add_argument("--passes", type=int, default=3)
    args = ap.parse_args(argv)
    if bool(args.router) == args.check_only:
        ap.error("give either --router or --check-only")
    try:
        if args.router:
            history = route(args.stem, args.router, args.seconds, args.passes)["passes"]
            print("passes: " + "; ".join(
                "%d errors, %d unconnected" % (sum(h["errors"].values()), h["unconnected"])
                for h in history))
        result = finish(args.stem)
    except (RouteError, LayoutError, LayoutReadError) as exc:
        print("route: %s" % exc, file=sys.stderr)
        return 2
    print("KiCad: %d errors %s, %d unconnected, %d warnings %s" % (
        sum(result["errors"].values()), result["errors"] or "", result["unconnected"],
        sum(result["warnings"].values()), result["warnings"] or ""))
    return 1 if _faults(result) else 0


if __name__ == "__main__":
    sys.exit(main())
