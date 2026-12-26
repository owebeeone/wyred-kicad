"""Tests for ``wyred_kicad.route``, with small stand-ins for the router.

    python3 tests/run_route_tests.py

Uses a board made here: a bare hole, three pins and ground on both sides. The parts that
need KiCad are skipped, loudly, when it is not installed. The real router is not run.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT.parent / "wyred-contract/src")]

from wyred_kicad import route as r  # noqa: E402
from wyred_kicad.boardbuild import find_bundled_python  # noqa: E402
from wyred_kicad.layout_read import read_board  # noqa: E402

FAILED = []
LIMITS = {"clearance": 0.127, "track": 0.127, "neck": 0.127, "hole": 0.2, "ring": 0.15, "via": 0.5,
          "hole_to_hole": 0.25, "hole_to_copper": 0.3, "edge": 0.2, "micro_via": 0.2,
          "micro_via_hole": 0.1, "groove": 0.0, "mask_to_copper": 0.0, "print_gap": 0.0,
          "text_height": 0.7, "text_stroke": 0.12, "spokes": 1, "curve_error": 0.005}


def ok(good: bool, what: str) -> None:
    print(("ok   " if good else "FAIL ") + what)
    if not good:
        FAILED.append(what)


def small() -> dict:
    """The three neutral files of a 16 x 16 mm board with two layers."""
    def cls(name, nets, width, **more):
        return {"name": name, "nets": nets, "width": width, "clearance": 0.15, "via": 0.6,
                "via_hole": 0.3, "micro_via": 0.3, "micro_via_hole": 0.1, "pair_width": width,
                "pair_gap": 0.15, **more}

    def pad(kind, number, size, drill):
        return {"angle": 0.0, "at": [0.0, 0.0], "copper": ["front", "back", "inner"], "kind": kind,
                "mask": ["front", "back"], "number": number, "shape": "circle",
                "size": [size, size], "drill": {"offset": [0.0, 0.0], "shape": "round",
                                                "size": [drill, drill]}}

    def part(ref, at, link, pins):
        return {"designator": ref, "role": ref.lower(), "footprint": link, "at": at, "angle": 0.0,
                "side": "top", "fitted": True, "fixed": False, "value": "", "fields": {},
                "marks": [], "pins": pins}

    skin = [{"name": "%s_print", "kind": "print", "colour": "White"}, {"name": "%s_paste", "kind": "paste"},
            {"name": "%s_mask", "kind": "mask", "colour": "Green", "mm": 0.01}]
    layers = [dict(e, name=e["name"] % "top") for e in skin]
    layers += [{"name": "top", "kind": "copper", "copper_mm": 0.035, "use": "signal"},
               {"name": "d1", "kind": "dielectric", "make": "core", "mm": 1.51, "material": "FR4",
                "epsilon_r": 4.5, "loss_tangent": 0.02},
               {"name": "bottom", "kind": "copper", "copper_mm": 0.035, "use": "signal"}]
    layers += [dict(e, name=e["name"] % "bottom") for e in reversed(skin)]
    square = [[0, 0], [16, 0], [16, 16], [0, 16]]
    return {
        "board": {
            "format": "wyred.board/1", "thickness": 1.6, "layers": layers,
            "outline": {"line": 0.1, "points": square}, "limits": LIMITS, "pairs": [],
            "classes": [cls("Default", "others", 0.2), cls("supply", ["A"], 0.5)],
            "checks": {"lib_footprint_issues": "ignore", "lib_footprint_mismatch": "ignore",
                       "missing_courtyard": "ignore"},
            "check_reasons": {"lib_footprint_issues": "no library here"},
            "areas_round_outward": True, "finish": {"copper": "None", "impedance_controlled": False},
            "mask": {"margin": 0.0, "min_web": 0.0, "bridges_in_footprints": False},
            "paste": {"margin": 0.0, "ratio": 0.0},
            "vias": {"covered": ["top", "bottom"], "coated": [], "plugged": [], "capped": False,
                     "filled": False}, "sheet": {"size": "A4", "origin": [100, 100]}},
        "layout": {
            "format": "wyred.layout/1", "inputs": {}, "made_by": {}, "keepouts": [], "texts": [],
            "drawings": [], "vias": [],
            "parts": [part("H1", [8, 8], "x/hole", {}), part("P1", [3, 3], "x/pin", {"1": {"net": "A"}}),
                      part("P2", [13, 3], "x/pin", {"1": {"net": "A"}}),
                      part("P3", [3, 13], "x/pin", {"1": {"net": "GND"}})],
            "tracks": [{"net": "A", "layer": "top", "width": 0.5, "points": [[3, 3], [13, 3]]}],
            "areas": [{"net": "GND", "layers": ["top", "bottom"], "name": "GND", "priority": 0,
                       "points": [[0.5, 0.5], [15.5, 0.5], [15.5, 15.5], [0.5, 15.5]],
                       "clearance": 0.15, "min_width": 0.15, "connect": "relief", "relief_gap": 0.2,
                       "relief_width": 0.3, "islands": "remove"}]},
        "footprints": {"format": "wyred.footprints/1", "footprints": {
            "x/hole": {"library": "wyred:hole", "drawings": [], "pads": [pad("hole", "", 3.0, 3.0)]},
            "x/pin": {"library": "wyred:pin", "drawings": [], "pads": [pad("through", "1", 1.7, 1.0)]}}}}


def put(folder: Path, files: dict, change=None) -> Path:
    files = copy.deepcopy(files)
    if change:
        change(files)
    folder.mkdir(parents=True, exist_ok=True)
    for kind, value in files.items():
        (folder / ("B.%s.json" % kind)).write_text(json.dumps(value))
    return folder / "B"


def command(stem: Path, *args, **env):
    path = os.pathsep.join([str(ROOT), str(ROOT.parent / "wyred-contract/src")])
    run = subprocess.run([sys.executable, "-m", "wyred_kicad.route", str(stem), *map(str, args)],
                         env=dict(os.environ, PYTHONPATH=path, **env), text=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return run.returncode, run.stdout


def script(path: Path, text: str) -> Path:
    path.write_text("#!/bin/sh\n" + text + "\n")
    path.chmod(0o755)
    return path


def alive(word: str) -> bool:
    return any(word in line for line in subprocess.run(
        ["ps", "-axo", "command"], text=True, stdout=subprocess.PIPE).stdout.splitlines())


def widths() -> None:
    board, tracks = small()["board"], []
    for x, width, length in ((0, 0.127, 2), (2, 0.2, 1), (3, 0.5, 3)):
        tracks.append({"net": "A", "layer": "top", "width": width, "points": [[x, 0], [x + length, 0]]})
    found = r.thin_tracks(board, tracks)
    ok(len(found["thin"]) == 1 and "3.00 mm at 0.127" in found["thin"][0], "a thin piece is found, in one run")
    for neck, name in (((0.127, 3.0), "necks"), ((0.127, 2.9), "thin"), ((0.15, 3.0), "thin")):
        board["classes"][1]["neck"] = {"width": neck[0], "length": neck[1]}
        ok(len(r.thin_tracks(board, tracks)[name]) == 1, "a neck of %g mm, up to %g long: %s" % (*neck, name))
    board = small()["board"]
    ok(not any(r.thin_tracks(board, [dict(tracks[0], net="B", width=0.2)]).values()),
       "other signals have the usual width")


def settings(tmp: Path) -> None:
    for i, (code, level, want) in enumerate((
            ("unconnected_items", "ignore", 2), ("shorting_items", "warning", 2), ("clearance", "ignore", 2),
            ("clearence", "ignore", 2), ("courtyard_overlap", "error", 2), ("clearance", "error", 0),
            ("courtyards_overlap", "ignore", 0))):
        stem = put(tmp / ("s%d" % i), small(), lambda f: f["board"]["checks"].update({code: level}))
        code_, text = command(stem, "--check-settings")
        ok(code_ == want and ("ROUTE_CHECKS" in text) == (want == 2), "%s as %s: exit %d" % (code, level, want))


def processes(tmp: Path) -> None:
    began = time.monotonic()
    nap = "7%03d" % (os.getpid() % 1000)
    try:
        r._run([str(script(tmp / "nap", "sleep %s & sleep %s" % (nap, nap)))], 1)
        ok(False, "a time-out is an error")
    except r.RouteError as exc:
        ok(exc.code == "ROUTE_TIMEOUT" and time.monotonic() - began < 6, "a time-out is an error with a code")
    ok(not alive("sleep " + nap), "nothing it started is left")


def files(tmp: Path) -> None:
    code, text = command(tmp / "nope/B", "--check-only")
    ok(code == 2 and "ROUTE_FILES" in text and "Traceback" not in text, "a missing file: exit 2")
    for i, (what, change) in enumerate({
            "no parts": lambda f: f["layout"].pop("parts"), "no limits": lambda f: f["board"].pop("limits"),
            "a list for an object": lambda f: f.update(layout=[]),
            "no classes": lambda f: f["board"].update(classes=[]),
            "an unknown footprint": lambda f: f["layout"]["parts"][0].update(footprint="x/none")}.items()):
        code, text = command(put(tmp / ("f%d" % i), small(), change), "--check-only")
        ok(code == 2 and "Traceback" not in text, "%s: exit 2 %s" % (what, text.strip()[:90] if code != 2 else ""))


def boards(tmp: Path) -> None:
    good = put(tmp / "good", small())
    code, text = command(good, "--check-only")
    ok(code == 0 and "KiCad: 0 errors" in text, "the small board passes %s" % (text if code else ""))
    ok("check turned off: lib_footprint_issues: 4 hidden. no library here" in text,
       "checks that are off are listed, counted and explained")
    report = json.loads(Path("%s.check.json" % good).read_text())["wyred"]
    pcb = Path("%s.kicad_pcb" % good)
    ok(report["board_sha256"] == hashlib.sha256(pcb.read_bytes()).hexdigest(), "the report names its board")

    thin = put(tmp / "thin", small(), lambda f: f["layout"]["tracks"][0].update(width=0.127))
    code, text = command(thin, "--check-only")
    ok(code == 1 and "0 errors" in text and "too thin: A: 10.00 mm" in text,
       "a thin supply track that KiCad accepts: exit 1")
    cut = put(tmp / "cut", small(), lambda f: f["layout"].update(tracks=[]))
    code, text = command(cut, "--check-only")
    ok(code == 1 and "1 unconnected" in text, "a missing track: exit 1")

    # what KiCad only warns about unless told: holes that meet
    near = {"holes that overlap": [[11, 11], [11.05, 11]], "a hole on a hole": [[11, 11], [11, 11]],
            "a via in a pin's hole": [[3, 13]]}
    for i, (what, spots) in enumerate(near.items()):
        stem = put(tmp / ("h%d" % i), small(), lambda f: f["layout"].update(vias=[
            {"net": "GND", "at": at, "diameter": 0.6, "drill": 0.3} for at in spots]))
        code, text = command(stem, "--check-only")
        ok(code == 1 and "KiCad: " in text, "%s: exit 1 %s" % (what, text if code != 1 else ""))
    levels = json.loads(Path("%s.kicad_pro" % stem).read_text())["board"]["design_settings"]["rule_severities"]
    ok(all(levels.get(c) == "error" for c in r.FIRM), "every firm check is an error in the project")

    # an earlier good result must not survive a run that fails
    tools = tmp / "tools"
    tools.mkdir()
    script(tools / "kicad-cli", "exit 3")
    code, text = command(good, "--check-only", PATH="%s:%s" % (tools, os.environ["PATH"]))
    left = [p.name for p in good.parent.glob("B.*") if p.suffix != ".json" or "check" in p.name]
    ok(code == 2 and not left, "KiCad fails: exit 2, and no board or report is left %s"
       % ([code, left, text[-200:]] if code != 2 or left else ""))


def steps(tmp: Path) -> None:
    """The via steps, on a board whose holes need more room than its copper does."""
    stem = put(tmp / "steps", small())
    bare = r._write(r._read(stem), tmp, "bare")
    rules = tmp / "rules.json"
    board = small()["board"]
    rules.write_text(json.dumps({k: board[k] for k in ("limits", "classes")}))

    def project(path: Path) -> Path:
        path.with_suffix(".kicad_pro").write_bytes(bare.with_suffix(".kicad_pro").read_bytes())
        return path

    joined = project(tmp / "joined.kicad_pcb")
    text = r._step("stitch", bare, joined, "GND", rules)
    result = r.check(joined, tmp / "joined.json")
    count = len(read_board(joined)[1]["vias"])
    ok(count > 10 and not result["errors"], "%d ground vias, none too near the bare hole %s"
       % (count, result["errors"] or text.strip()))

    def plant(f):                                       # 0.1 mm from the hole's edge; one is fine
        f["layout"]["vias"] = [{"net": "GND", "at": [8 + 1.5 + 0.1 + 0.3, 8], "diameter": 0.6, "drill": 0.3},
                               {"net": "GND", "at": [13, 13], "diameter": 0.6, "drill": 0.3}]
    planted = r._write(r._read(put(tmp / "planted", small(), plant)), tmp, "planted")
    r.fill(planted)
    seen = r.check(planted, tmp / "planted.json")["errors"]
    pruned = project(tmp / "pruned.kicad_pcb")
    text = r._step("prune", planted, bare, tmp / "planted.json", pruned)
    left = [v["at"] for v in read_board(pruned)[1]["vias"]]
    ok(bool(seen) and "PRUNED 1" in text and len(left) == 1 and not r.check(pruned, tmp / "p.json")["errors"],
       "a via too near the hole is seen %s and removed" % seen)

    def narrow(f):
        f["layout"]["tracks"] = [
            {"net": "A", "layer": "top", "width": 0.127, "points": [[3, 3], [13, 3]]},
            {"net": "GND", "layer": "top", "width": 0.2, "points": [[5, 3.5], [7, 3.5]]}]
    slim = r._write(r._read(put(tmp / "slim", small(), narrow)), tmp, "slim")
    wide = project(tmp / "wide.kicad_pcb")
    r._step("widen", slim, wide, rules)
    got = max(t["width"] for t in read_board(wide)[1]["tracks"] if t["net"] == "A")
    ok(0.4 < got < 0.5 and "clearance" not in r.check(wide, tmp / "w.json")["errors"],
       "a thin track is widened as far as its neighbour allows: %.3f mm" % got)


def loose() -> dict:
    """The small board with a loose piece of ground copper between the bare hole and a track of
    signal B. Only the factory's smallest via fits in it, and only away from the hole."""
    files = small()
    prints = files["footprints"]["footprints"]
    chip = {"angle": 0.0, "at": [0.0, 0.0], "copper": ["front"], "kind": "smd", "mask": ["front"],
            "number": "1", "shape": "rect", "size": [0.3, 0.3]}
    prints["x/chip"] = {"library": "wyred:chip", "drawings": [], "pads": [chip]}
    parts = files["layout"]["parts"]
    for ref, at, link, net in (("P4", [10.2, 7.55], "x/chip", "GND"), ("P5", [13, 8], "x/pin", "B")):
        parts.append(dict(parts[1], designator=ref, role=ref.lower(), at=at, footprint=link,
                          pins={"1": {"net": net}}))
    return files


#: What a router might answer for that board: A too thin, and B fencing in the loose copper.
ANSWER = {"A": (0.2, [[(3, 3), (13, 3)]]),
          "B": (0.2, [[(9.55, 9.15), (10.62, 8.75), (10.62, 7.2), (9.55, 6.8)], [(10.62, 8), (13, 8)]])}


def session(path: Path) -> None:
    def wire(width, points):
        spots = " ".join("%d %d" % (round((100 + x) * 1e4), round((y - 100) * 1e4)) for x, y in points)
        return "(wire (path F.Cu %d %s))" % (round(width * 1e4), spots)

    nets = " ".join("(net %s %s)" % (net, " ".join(wire(width, p) for p in lines))
                    for net, (width, lines) in ANSWER.items())
    path.write_text("(session B.ses (base_design B.dsn) (placement (resolution um 10)) (was_is) "
                    "(routes (resolution um 10) (parser (host_cad x) (host_version x)) "
                    "(library_out) (network_out %s)))\n" % nets)


def whole_loop(tmp: Path) -> None:
    session(tmp / "answer.ses")
    router = script(tmp / "answers.sh", 'for a; do o="$a"; done; cp %s "$o"' % (tmp / "answer.ses"))

    def run_with(name: str, change=None):
        """Route with that answer. ``change`` may alter what a step is told."""
        stem, real, used = put(tmp / name, loose()), r._step, []

        def step(word, *args):
            text = real(word, *(change(word, args) if change else args))
            used.append((word, text.strip().splitlines()[-1] if text.strip() else ""))
            return text
        r._step = step
        try:
            result = r.route(stem, str(router), 5, 1)["passes"][-1]
        finally:
            r._step = real
        return result, json.loads(Path("%s.layout.json" % stem).read_text()), used

    result, layout, used = run_with("loop")
    wide = {t["width"] for t in layout["tracks"] if t["net"] == "A"}
    piece = [v for v in layout["vias"] if 9.7 < v["at"][0] < 10.6 and 7.3 < v["at"][1] < 8.7]
    ok(not r._faults(result) and wide == {0.5}, "a whole pass: the supply is widened, no faults %s %s"
       % (wide, result if r._faults(result) else ""))
    ok(len(piece) == 1, "the loose copper beside the hole is joined with one via %s" % (used if len(piece) != 1 else ""))

    careless = tmp / "careless.json"
    board = small()["board"]
    careless.write_text(json.dumps({"limits": dict(board["limits"], hole_to_copper=0.0),
                                    "classes": board["classes"]}))
    result, layout, used = run_with("careless", lambda word, args: (
        (*args[:-1], careless) if word == "stitch" else args))
    ok(("prune", "PRUNED 1") in used and not result["errors"],
       "with vias placed carelessly, the one too near the hole is taken out again %s"
       % (used if result["errors"] or ("prune", "PRUNED 1") not in used else ""))


def routers(tmp: Path) -> None:
    nap = "8%03d" % (os.getpid() % 1000)
    for name, text, code_, words in (
            ("silent", "echo hello", 2, "ROUTE_ROUTER"),
            ("garbage", 'for a; do o="$a"; done; echo nonsense > "$o"', 2, "ROUTE_TOOL")):
        stem = put(tmp / name, small())
        code, out = command(stem, "--router", script(tmp / (name + ".sh"), text))
        ok(code == code_ and words in out, "a %s router: exit %d, %s" % (name, code_, words))
    ok("hello" in (tmp / "silent/B.router.log").read_text(), "the router's log can still be read")
    code, out = command(put(tmp / "absent", small()), "--router", tmp / "absent.sh")
    ok(code == 2 and "ROUTE_ROUTER" in out, "no router: exit 2")
    grace, r.GRACE = r.GRACE, 0
    try:
        r.route(put(tmp / "hang", small()), str(script(tmp / "hang.sh", "sleep %s & wait" % nap)), 1, 1)
        ok(False, "a router that hangs is an error")
    except r.RouteError as exc:
        ok(exc.code == "ROUTE_TIMEOUT" and not alive("sleep " + nap), "a router that hangs is ended")
    finally:
        r.GRACE = grace


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="wyred-route-test.") as tmp:
        jobs, whole = [widths], []
        tests = [settings, processes, files]
        if find_bundled_python() and r.find_kicad_cli():
            tests += [boards, steps, routers]
            whole = [whole_loop]
        else:
            print("!!! SKIPPED: KiCad is not installed; boards, vias and routers were not tested")
        widths()
        with ThreadPoolExecutor(3) as pool:
            for i, job in enumerate(tests):
                folder = Path(tmp) / str(i)
                folder.mkdir()
                jobs.append(pool.submit(job, folder))
            for job in jobs[1:]:
                job.result()
        for job in whole:                               # alone: it puts itself between the steps
            job(Path(tmp))


if __name__ == "__main__":
    main()
    print("%s: %d failed" % ("FAIL" if FAILED else "PASS", len(FAILED)))
    raise SystemExit(1 if FAILED else 0)
