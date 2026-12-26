"""Connect a board that has positions but no tracks, using Freerouting, and check it in KiCad.

Reads the three neutral files of ``layout_write``. The router's result goes back into
``NAME.layout.json`` as tracks and vias. The board is then written again from the three
files alone, and that board is the one KiCad checks: ``NAME.kicad_pcb`` and
``NAME.check.json``.

Exit 0: no errors, nothing unconnected, and every track as wide as its class asks.
Exit 1: the board has faults, listed. Exit 2: it could not run; no board or report is left.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional

from wyred_kicad.kicad_adapter import find_kicad_cli
from wyred_kicad.boardbuild import find_bundled_python
from wyred_kicad.layout_read import LayoutReadError, read_board, write_json
from wyred_kicad.layout_write import LayoutError, fill, write_board

STEPS = Path(__file__).with_name("_route_steps.py")
GRACE = 120                                 # seconds a router may take beyond its own limit
OFFLINE = "(version 1)(allow default)(deny network*)"

#: Never to be loosened: open connections, shorts, and what a factory cannot make.
FIRM = frozenset("""annular_width clearance copper_edge_clearance creepage drill_out_of_range
    hole_clearance hole_to_hole holes_co_located invalid_outline item_on_disabled_layer
    items_not_allowed microvia_drill_out_of_range padstack shorting_items
    through_hole_pad_without_hole track_width tracks_crossing unconnected_items via_diameter
    zone_has_empty_net zones_intersect""".split())
#: Every other check of KiCad 10.
OTHERS = frozenset("""connection_width copper_sliver courtyards_overlap diff_pair_gap_out_of_range
    diff_pair_uncoupled_length_too_long duplicate_footprints extra_footprint
    footprint_filters_mismatch footprint_symbol_field_mismatch footprint_symbol_mismatch
    footprint_type_mismatch isolated_copper length_out_of_range lib_footprint_issues
    lib_footprint_mismatch malformed_courtyard mirrored_text_on_front_layer missing_courtyard
    missing_footprint missing_tuning_profile net_conflict nonmirrored_text_on_back_layer
    npth_inside_courtyard pth_inside_courtyard silk_edge_clearance silk_over_copper silk_overlap
    skew_out_of_range solder_mask_bridge starved_thermal text_height text_on_edge_cuts
    text_thickness too_many_vias track_angle track_dangling track_not_centered_on_via
    track_on_post_machined_layer track_segment_length tuning_profile_track_geometries
    unresolved_variable via_dangling""".split())


class RouteError(Exception):
    """It could not run at all. A board with faults is a result, not an error."""

    def __init__(self, code: str, text: str) -> None:
        super().__init__("%s: %s" % (code, text))
        self.code = code


# --- other programs -------------------------------------------------------------------------

def _end(proc: subprocess.Popen) -> None:
    """End a program and everything it started. It was given a process group of its own."""
    for sign, wait in ((signal.SIGTERM, 3.0), (signal.SIGKILL, 1.0)):
        limit = time.monotonic() + wait
        while time.monotonic() < limit:
            try:
                os.killpg(proc.pid, sign)
            except (ProcessLookupError, PermissionError):
                proc.poll()
                return
            proc.poll()
            time.sleep(0.05)
    proc.wait(5)


def _run(command: List[str], seconds: float, out: Any = subprocess.PIPE) -> Any:
    """(exit code, output). Nothing it started outlives a time-out or a stop."""
    try:
        proc = subprocess.Popen(command, text=True, stdout=out, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, start_new_session=True)
    except OSError as exc:
        raise RouteError("ROUTE_TOOL", "cannot start %s: %s" % (command[0], exc)) from exc
    try:
        text, _ = proc.communicate(timeout=seconds)
    except subprocess.TimeoutExpired as exc:
        _end(proc)
        raise RouteError("ROUTE_TIMEOUT", "%s did not finish within %d s"
                         % (Path(command[0]).name, seconds)) from exc
    except BaseException:
        _end(proc)
        raise
    return proc.returncode, text or ""


def _stop_with_parent() -> None:
    """A build that started this can vanish without a word; then stop as well."""
    parent = os.getppid()

    def watch() -> None:
        while os.getppid() == parent:
            time.sleep(0.5)
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=watch, daemon=True).start()


def _step(*args: Any) -> str:
    python = find_bundled_python()
    if python is None:
        raise RouteError("ROUTE_TOOL", "KiCad's own Python was not found")
    code, text = _run([str(python), str(STEPS), *map(str, args)], 600)
    if code != 0:
        raise RouteError("ROUTE_TOOL", "step %s failed: %s" % (args[0], text.strip()[-400:]))
    return text


# --- the files ------------------------------------------------------------------------------

def _read(stem: Path) -> Dict[str, Any]:
    files = {}
    for kind in ("board", "layout", "footprints"):
        path = Path("%s.%s.json" % (stem, kind))
        try:
            files[kind] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RouteError("ROUTE_FILES", "cannot read %s: %s" % (path, exc)) from exc
    return files


def _write(files: Dict[str, Any], folder: Path, name: str) -> Path:
    # KiCad only warns about some of the firm checks, such as holes too close, unless told.
    board = dict(files["board"], checks={**files["board"]["checks"], **dict.fromkeys(FIRM, "error")})
    pcb, project = write_board(board, files["layout"], files["footprints"], name)
    (folder / (name + ".kicad_pro")).write_text(project, encoding="utf-8")
    path = folder / (name + ".kicad_pcb")
    path.write_text(pcb, encoding="utf-8")
    return path


def _replace(path: Path, value: Any) -> None:
    """Write a file in one step: a stop half-way leaves the old one."""
    fresh = path.with_name(path.name + ".new")
    write_json(fresh, value)
    os.replace(fresh, path)


# --- checking -------------------------------------------------------------------------------

def refuse_loose(board: Dict[str, Any]) -> None:
    """Refuse check settings that would hide a broken board, and names KiCad does not know."""
    for code, level in board.get("checks", {}).items():
        if code not in FIRM and code not in OTHERS:
            raise RouteError("ROUTE_CHECKS", "KiCad has no check named %r" % code)
        if code in FIRM and level != "error":
            raise RouteError("ROUTE_CHECKS", "%s cannot be loosened to %r: it finds broken "
                             "connections or things a factory cannot make" % (code, level))


def check(pcb: Path, report: Path) -> Dict[str, Any]:
    """KiCad's design rule check, as {"errors", "warnings", "unconnected"} and the details."""
    cli = find_kicad_cli()
    if cli is None:
        raise RouteError("ROUTE_TOOL", "kicad-cli was not found")
    report.unlink(missing_ok=True)
    code, text = _run([str(cli), "pcb", "drc", "--format", "json", "--severity-all", "-o",
                       str(report), str(pcb)], 300)
    if code != 0 or not report.is_file():
        raise RouteError("ROUTE_TOOL", "KiCad could not check %s: %s" % (pcb.name, text.strip()[-300:]))
    found = json.loads(report.read_text(encoding="utf-8"))
    kinds = {level: Counter(v["type"] for v in found["violations"] if v["severity"] == level)
             for level in ("error", "warning")}
    return {"errors": dict(kinds["error"]), "warnings": dict(kinds["warning"]),
            "unconnected": len(found["unconnected_items"]), "thin": [], "necks": []}


def thin_tracks(board: Dict[str, Any], tracks: List[Dict[str, Any]]) -> Dict[str, List[str]]:
    """Pieces thinner than their class asks. KiCad compares only with the factory's limit.

    A class may allow a ``neck``: a connected thin piece up to a length, not thinner than a
    width. Those are "necks"; all others are "thin".
    """
    usual = next(c for c in board["classes"] if c["nets"] == "others")
    of = {n: c for c in board["classes"] if c["nets"] != "others" for n in c["nets"]}
    runs: List[Dict[str, Any]] = []
    for t in tracks:
        want = of.get(t["net"], usual)
        if t["width"] >= want["width"] - 1e-6:
            continue
        flat = [q for p in t["points"] for q in
                ([p["through"], p["to"]] if isinstance(p, dict) else [p])]
        run = {"net": t["net"], "class": want, "width": t["width"],
               "mm": sum(math.dist(a, b) for a, b in zip(flat, flat[1:])),
               "ends": {(round(p[0], 3), round(p[1], 3)) for p in (flat[0], flat[-1])}}
        for other in [r for r in runs if r["net"] == run["net"] and r["ends"] & run["ends"]]:
            runs.remove(other)
            run.update(width=min(run["width"], other["width"]), mm=run["mm"] + other["mm"],
                       ends=run["ends"] | other["ends"])
        runs.append(run)
    out: Dict[str, List[str]] = {"thin": [], "necks": []}
    for r in sorted(runs, key=lambda r: (r["net"], -r["mm"])):
        neck = r["class"].get("neck")
        allowed = neck and r["width"] >= neck["width"] - 1e-6 and r["mm"] <= neck["length"] + 1e-6
        out["necks" if allowed else "thin"].append("%s: %.2f mm at %g mm wide, not %g" % (
            r["net"], r["mm"], round(r["width"], 4), r["class"]["width"]))
    return out


def _faults(result: Dict[str, Any]) -> int:
    return sum(result["errors"].values()) + result["unconnected"] + len(result["thin"])


def loosened(pcb: Path, board: Dict[str, Any]) -> List[str]:
    """What the board's own settings hide: each such check, its count and its reason."""
    codes = sorted(c for c, level in board["checks"].items() if level == "ignore")
    if not codes:
        return []
    with tempfile.TemporaryDirectory(prefix="wyred-check.") as tmp:
        copy = Path(tmp) / pcb.name
        shutil.copyfile(pcb, copy)
        project = json.loads(pcb.with_suffix(".kicad_pro").read_text(encoding="utf-8"))
        project["board"]["design_settings"]["rule_severities"].update({c: "warning" for c in codes})
        copy.with_suffix(".kicad_pro").write_text(json.dumps(project), encoding="utf-8")
        seen = check(copy, Path(tmp) / "all.json")
    why = board.get("check_reasons", {})
    return ["%s: %d hidden. %s" % (c, seen["warnings"].get(c, 0), why.get(c, "no reason given"))
            for c in codes]


# --- routing --------------------------------------------------------------------------------

def _router(program: str, folder: Path, name: str, layers: List[bool], seconds: int,
            keep_log: Path) -> None:
    session = folder / (name + ".ses")
    session.unlink(missing_ok=True)
    command = [program, "--user_data_path=%s" % (folder / "router"),
               "--usage_and_diagnostic_data.disable_analytics=true", "--gui.enabled=false",
               "--api_server.enabled=false", "--router.max_threads=1",
               "--router.job_timeout=%02d:%02d:%02d" % (
                   seconds // 3600, seconds // 60 % 60, seconds % 60),
               "--router.layers.routable=" + ",".join(str(x).lower() for x in layers),
               "-de", "+".join(str(folder / (name + e)) for e in (".dsn", ".kicad_pro", ".kicad_pcb")),
               "-do", str(session)]
    if shutil.which(program) is None:
        raise RouteError("ROUTE_ROUTER", "there is no program %s" % program)
    if sys.platform == "darwin":
        command = ["/usr/bin/sandbox-exec", "-p", OFFLINE, *command]
    log = folder / "router.log"
    try:
        with open(log, "a", encoding="utf-8") as text:
            _run(command, seconds + GRACE, text)
        if not session.is_file():
            raise RouteError("ROUTE_ROUTER", "the router gave no result; see %s" % keep_log)
    except RouteError:
        shutil.copyfile(log, keep_log)
        raise


def route(stem: Path, program: str, seconds: int = 180, passes: int = 3) -> Dict[str, Any]:
    """Fill in the tracks and vias of ``stem``'s layout file. Fixed vias stay."""
    files, name = _read(stem), stem.name
    board = files["board"]
    refuse_loose(board)
    files["layout"].update(tracks=[], vias=[v for v in files["layout"]["vias"] if v.get("fixed")])
    layers = [e["use"] == "signal" for e in board["layers"] if e["kind"] == "copper"]
    poured = sorted({a["net"] for a in files["layout"]["areas"]
                     if {"top", "bottom"} <= set(a["layers"])})
    # When it is stuck the router draws thinner, down to the project's limit for tracks. Its own
    # copy of the project says how thin the source allows, not how thin the factory can make.
    least = min(c.get("neck", c)["width"] for c in board["classes"])
    history = []
    with tempfile.TemporaryDirectory(prefix="wyred-route.") as tmp:
        folder = Path(tmp)
        base = _write(files, folder, "base")
        real = base.with_suffix(".kicad_pro").read_text(encoding="utf-8")
        project = json.loads(real)
        project["board"]["design_settings"]["rules"]["min_track_width"] = least
        rules = folder / "rules.json"
        rules.write_text(json.dumps({k: board[k] for k in ("limits", "classes")}), encoding="utf-8")
        bare, dsn = folder / (name + ".kicad_pcb"), folder / (name + ".dsn")

        def board_named(word: str) -> Path:
            path = folder / (word + ".kicad_pcb")
            path.with_suffix(".kicad_pro").write_text(real, encoding="utf-8")
            return path

        def judge(pcb: Path, report: str) -> Dict[str, Any]:
            result = check(pcb, folder / report)
            result.update(thin_tracks(board, read_board(pcb)[1]["tracks"]))
            return result

        def export(pcb: Path) -> None:
            _step("export", pcb, dsn, bare)             # KiCad writes a project of its own here
            bare.with_suffix(".kicad_pro").write_text(json.dumps(project), encoding="utf-8")

        export(base)
        best = None
        for n in range(passes):
            _router(program, folder, name, layers, seconds if n == 0 else max(30, seconds // 3),
                    Path("%s.router.log" % stem))
            raw, routed = board_named("raw%d" % n), board_named("routed%d" % n)
            _step("load", base, folder / (name + ".ses"), raw)
            _step("widen", raw, routed, rules)
            joined = routed
            for net in poured:
                target = board_named("joined%d" % n)
                _step("stitch", joined, target, net, rules)
                joined = target
            result = judge(joined, "joined.json")
            if result["errors"] and joined != routed:
                pruned = board_named("pruned%d" % n)
                if "PRUNED 0" not in _step("prune", joined, routed, folder / "joined.json", pruned):
                    joined, result = pruned, judge(pruned, "joined.json")
            history.append(result)
            if best is None or _faults(result) < _faults(best[0]):
                best = (result, joined)
            if not _faults(result):
                break
            if n < passes - 1:
                rejected = judge(routed, "routed.json")
                fixed = board_named("repaired%d" % n)
                gone = _step("repair", routed, folder / "routed.json", fixed)
                if "REMOVED 0" in gone and not rejected["unconnected"]:
                    break                               # another pass would change nothing
                export(fixed)
        done = read_board(best[1])[1]
    files["layout"].update(tracks=done["tracks"], vias=done["vias"])
    files["layout"]["made_by"]["router"] = Path(program).name
    _replace(Path("%s.layout.json" % stem), files["layout"])
    return {"passes": history}


def finish(stem: Path) -> Dict[str, Any]:
    """Write the board from its three files, let KiCad fill the copper, and check it.

    An earlier board and report go first, and a run that fails leaves none.
    """
    pcb, report = Path("%s.kicad_pcb" % stem), Path("%s.check.json" % stem)
    made = [report, pcb] + [Path("%s.%s" % (stem, e)) for e in ("kicad_pro", "kicad_prl", "fill.json")]
    for old in made:
        old.unlink(missing_ok=True)
    files = _read(stem)
    refuse_loose(files["board"])
    try:
        _write(files, stem.parent, stem.name)
        fill(pcb)
        result = check(pcb, report)
        # on the finished board: KiCad takes a track's signal from the pads it joins
        result.update(thin_tracks(files["board"], read_board(pcb)[1]["tracks"]))
        result["loosened"] = loosened(pcb, files["board"])
        found = json.loads(report.read_text(encoding="utf-8"))
        found["wyred"] = {k: result[k] for k in ("thin", "necks", "loosened")}
        found["wyred"]["board_sha256"] = hashlib.sha256(pcb.read_bytes()).hexdigest()
        _replace(report, found)
    except BaseException:
        for part in made:
            part.unlink(missing_ok=True)
        raise
    return result


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python3 -m wyred_kicad.route",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
        description="Connect a placed board with Freerouting, or check one that has tracks. Writes "
                    "NAME.kicad_pcb, NAME.kicad_pro and NAME.check.json beside the input. Exit 0: "
                    "no faults; 1: the board has faults; 2: it could not run.")
    ap.add_argument("stem", type=Path, help="DIR/NAME of the three input files, without .board.json")
    ap.add_argument("--router", metavar="PROGRAM", default=argparse.SUPPRESS,
                    help="route with this Freerouting command-line program; replaces the tracks")
    ap.add_argument("--check-only", action="store_true", default=argparse.SUPPRESS,
                    help="keep the tracks that are there, and only write, fill and check the board")
    ap.add_argument("--check-settings", action="store_true", default=argparse.SUPPRESS,
                    help="only see whether NAME.board.json loosens a check it may not; writes nothing")
    ap.add_argument("--seconds", type=int, default=180, help="time limit for the first routing pass")
    ap.add_argument("--passes", type=int, default=3,
                    help="how often at most to route, remove what KiCad rejects, and route again")
    args = ap.parse_args(argv)
    router = getattr(args, "router", None)
    if sum((router is not None, hasattr(args, "check_only"), hasattr(args, "check_settings"))) != 1:
        ap.error("give one of --router, --check-only and --check-settings")
    if args.seconds < 1 or args.passes < 1:
        ap.error("--seconds and --passes must be at least 1")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    if os.environ.get("WYRED_STOP_WITH_PARENT"):
        _stop_with_parent()
    try:
        if hasattr(args, "check_settings"):
            path = Path("%s.board.json" % args.stem)
            refuse_loose(json.loads(path.read_text(encoding="utf-8")))
            return 0
        if router:
            history = route(args.stem, router, args.seconds, args.passes)["passes"]
            print("passes: " + "; ".join(
                "%d errors, %d unconnected, %d too thin" % (
                    sum(h["errors"].values()), h["unconnected"], len(h["thin"])) for h in history))
        result = finish(args.stem)
    except (RouteError, LayoutError, LayoutReadError) as exc:
        print("route: %s" % exc, file=sys.stderr)
        return 2
    except (OSError, ValueError, LookupError, TypeError, AttributeError,
            subprocess.SubprocessError) as exc:
        print("route: ROUTE_FILES: a file is damaged or missing: %r" % exc, file=sys.stderr)
        return 2
    print("KiCad: %d errors %s, %d unconnected, %d warnings %s" % (
        sum(result["errors"].values()), result["errors"] or "", result["unconnected"],
        sum(result["warnings"].values()), result["warnings"] or ""))
    for title, lines in (("too thin", result["thin"]), ("allowed neck", result["necks"]),
                         ("check turned off", result["loosened"])):
        for line in lines:
            print("%s: %s" % (title, line))
    return 1 if _faults(result) else 0


if __name__ == "__main__":
    sys.exit(main())
