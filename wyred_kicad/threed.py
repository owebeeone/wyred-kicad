"""Board 3D via delegation: kicad-cli STEP export + raytraced renders.

    python3 -m wyred_kicad.threed BOARD.kicad_pcb --out DIR
    python3 -m wyred_kicad.threed --probe            # print capabilities JSON

Rung-1 of WyredWorkflowDesign.md §3.5 (WyredPlan3dRung1 step 2.1): thin,
pure-stdlib wrappers around ``kicad-cli pcb export step`` and ``pcb render``.
This module composes the toolchain by SUBPROCESS ONLY (boundary rule: no
engine/harness/klibs imports); the klibs resolver is a *second* independent
engine used only by the differential test, never imported here.

Design decisions baked in from the live 10.0.4 probes (WyredPlan3dRung1
"Observed local capabilities" + "Behavioral findings"):

  * **Capability-gated flags (finding: versions differ).** ``probe_capabilities``
    parses ``pcb export step --help`` / ``pcb render --help`` into feature sets
    and every wrapper gates its flags on them; below the documented version
    floor (design §6: KiCad >= 8) it hard-fails rather than guessing.
  * **Env-var hermetic model resolution (finding 3).** ``--define-var`` does
    NOT resolve ``${KICADx_3DMODEL_DIR}`` / ``${KISYS3DMOD}``; the *process*
    environment does. Wrappers set every model-dir var to the caller's model
    dirs (the klibs ``view/3dmodels`` for hermetic builds), never ``-D``.
  * **No silent absence (finding 2).** STEP export exits 0 while printing
    ``File not found`` for every unresolved model. Wrappers capture stdout+
    stderr, parse those lines into a confessed missing-model list, and write a
    provenance sidecar ``<out>.meta.json``; a non-zero exit or an absent output
    file is a hard failure.
  * **No golden hashes (finding 1 + step 2.2 measurement).** Renders were
    byte-identical back-to-back on the probe machine, but STEP export is NOT
    byte-stable (its FILE_NAME header embeds the output basename + a wall-clock
    timestamp, and the OpenCASCADE entity numbering is re-assigned per run), so
    no output hash is ever promoted to a golden. Determinism is measured and
    recorded (the smoke), never asserted.

The corpus trees are read-only: ``kicad-cli`` writes a ``<board>.kicad_prl``
sidecar next to its input, so callers exporting a read-only board must pass a
writable COPY. Pure Python 3 stdlib.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import time
from typing import Dict, List, Optional, Sequence, Tuple

from wyred_kicad import __version__

TOOL = "wyred-kicad threed %s" % __version__

# --- toolchain location (mirrors kicad_adapter.find_kicad_cli) ---------------
KICAD_CLI_ENV = "KICAD_CLI"
KICAD_CLI_FALLBACKS: Tuple[str, ...] = (
    "/opt/homebrew/bin/kicad-cli",
    "/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli",
)
UNAVAILABLE_NOTE = "kicad-cli unavailable"

# design §6: KiCad >= 8 exports STEP with tracks + supports pcb render. The
# WORKING floor observed locally is 10.0.4 (its exact flag set is the ground
# truth this module gates against); 8 is the documented hard minimum below which
# we refuse rather than assume. Re-probe on every install -- never assume flags.
VERSION_FLOOR: Tuple[int, int] = (8, 0)

# The hermetic-resolution channel (finding 3): every model-dir var kicad-cli
# consults, set to the caller's model dir(s). ${KIPRJMOD} is deliberately NOT
# here -- it is board-relative and klibs cannot provide it (confessed-missing).
MODEL_DIR_VARS: Tuple[str, ...] = (
    "KISYS3DMOD",
    "KICAD5_3DMODEL_DIR",
    "KICAD6_3DMODEL_DIR",
    "KICAD7_3DMODEL_DIR",
    "KICAD8_3DMODEL_DIR",
    "KICAD9_3DMODEL_DIR",
    "KICAD10_3DMODEL_DIR",
)

_FILE_NOT_FOUND = "File not found: "

#: Named viewpoint presets -> a FROZEN argv fragment for ``pcb render``.
#: iso = the standard 45-deg isometric (design "Observed capabilities": isometric
#: = ``--rotate '-45,0,45'``); iso_back flips the azimuth 180 deg to the far
#: corner. Each fragment is a constant so a preset name always means one camera.
RENDER_PRESETS: Dict[str, Tuple[str, ...]] = {
    "top": ("--side", "top"),
    "bottom": ("--side", "bottom"),
    "iso_front": ("--rotate", "-45,0,45", "--perspective"),
    "iso_back": ("--rotate", "-45,0,-135", "--perspective"),
}
DEFAULT_VIEWS: Tuple[str, ...] = ("top", "bottom", "iso_front", "iso_back")

DEFAULT_WIDTH = 1600
DEFAULT_HEIGHT = 900
DEFAULT_QUALITY = "basic"

_STEP_DETERMINISM_NOTE = (
    "STEP is NOT byte-stable: the FILE_NAME header embeds the output basename "
    "and a wall-clock timestamp, and OpenCASCADE re-assigns entity numbers per "
    "run (so even a header-stripped compare differs). No STEP sha256 is a golden."
)


# --- errors ------------------------------------------------------------------
class ThreedError(Exception):
    """Base class for threed wrapper failures."""


class ToolchainUnavailable(ThreedError):
    """kicad-cli could not be located (callers degrade with a LOUD skip)."""


class VersionTooOld(ThreedError):
    """kicad-cli was found but is below the documented version floor."""


class KicadCliError(ThreedError):
    """kicad-cli was invoked but failed (non-zero exit / missing output).

    ``returncode`` is the process exit code; a negative value means the process
    was killed by a signal (e.g. -6 == SIGABRT, kicad-cli/OpenCASCADE's
    occasional abort under load).
    """

    def __init__(self, msg: str, returncode: Optional[int] = None):
        super().__init__(msg)
        self.returncode = returncode


# --- capability probe --------------------------------------------------------
def find_kicad_cli(explicit: Optional[str] = None) -> Optional[str]:
    """Return an executable kicad-cli path, or ``None`` if not installed.

    Search order: an explicit path, ``$KICAD_CLI``, ``$PATH``, then the macOS
    fallbacks. Never raises -- callers turn ``None`` into a loud skip.
    """
    for cand in (explicit, os.environ.get(KICAD_CLI_ENV)):
        if cand and os.path.exists(cand) and os.access(cand, os.X_OK):
            return cand
    found = shutil.which("kicad-cli")
    if found:
        return found
    for cand in KICAD_CLI_FALLBACKS:
        if os.path.exists(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _parse_version(text: str) -> Tuple[int, ...]:
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text)
    if not m:
        return ()
    return tuple(int(g) for g in m.groups() if g is not None)


def _help_flags(cli: str, subcmd: Sequence[str]) -> frozenset:
    """The set of ``--long`` flags a subcommand's --help advertises."""
    proc = subprocess.run([cli, *subcmd, "--help"],
                          capture_output=True, text=True)
    blob = (proc.stdout or "") + "\n" + (proc.stderr or "")
    return frozenset(re.findall(r"--[a-z][a-z0-9-]+", blob))


@dataclasses.dataclass(frozen=True)
class Capabilities:
    """A probed kicad-cli's identity + gated feature sets."""

    cli: str
    version_str: str
    version: Tuple[int, ...]
    step_flags: frozenset
    render_flags: frozenset

    def has_step(self, flag: str) -> bool:
        return flag in self.step_flags

    def has_render(self, flag: str) -> bool:
        return flag in self.render_flags

    def as_dict(self) -> Dict:
        return {
            "cli": self.cli,
            "version_str": self.version_str,
            "version": list(self.version),
            "step_flags": sorted(self.step_flags),
            "render_flags": sorted(self.render_flags),
        }


def probe_capabilities(kicad_cli: Optional[str] = None) -> Capabilities:
    """Probe kicad-cli: version + STEP/render feature sets.

    Raises :class:`ToolchainUnavailable` when no binary is found and
    :class:`VersionTooOld` below :data:`VERSION_FLOOR`. Flags are read from the
    live ``--help`` (never assumed) so the wrappers adapt to the install.
    """
    cli = find_kicad_cli(kicad_cli)
    if cli is None:
        raise ToolchainUnavailable(UNAVAILABLE_NOTE)
    proc = subprocess.run([cli, "version"], capture_output=True, text=True)
    version_str = (proc.stdout or proc.stderr or "").strip().splitlines()[0] \
        if (proc.stdout or proc.stderr).strip() else ""
    version = _parse_version(version_str)
    if not version or version[:2] < VERSION_FLOOR:
        raise VersionTooOld(
            "kicad-cli %r at %s is below the floor %d.%d (design §6: KiCad >= 8)"
            % (version_str, cli, VERSION_FLOOR[0], VERSION_FLOOR[1]))
    return Capabilities(
        cli=cli, version_str=version_str, version=version,
        step_flags=_help_flags(cli, ("pcb", "export", "step")),
        render_flags=_help_flags(cli, ("pcb", "render")))


# --- shared helpers ----------------------------------------------------------
def _sha256_size(path: str) -> Tuple[str, int]:
    h = hashlib.sha256()
    size = 0
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def _png_dims(path: str) -> Tuple[int, int]:
    """(width, height) from a PNG IHDR, or (0, 0) if not a PNG."""
    with open(path, "rb") as fh:
        head = fh.read(24)
    if head[:8] != b"\x89PNG\r\n\x1a\n" or head[12:16] != b"IHDR":
        return (0, 0)
    return struct.unpack(">II", head[16:24])


def _confessed_missing(stdout: str, stderr: str) -> Tuple[List[str], int]:
    """Parse ``File not found`` lines into (sorted unique refs, raw count).

    kicad-cli prints one line per unresolved model *instance* (so a model used
    N times appears N times) with the UNEXPANDED ref (``${KICAD6_3DMODEL_DIR}/
    ...``); the unique set is what the resolver differential compares against.
    """
    refs: List[str] = []
    for line in (stdout + "\n" + stderr).splitlines():
        idx = line.find(_FILE_NOT_FOUND)
        if idx != -1:
            refs.append(line[idx + len(_FILE_NOT_FOUND):].strip())
    return sorted(set(refs)), len(refs)


def _model_dir_env(model_dirs: Optional[Sequence[str]]) -> Dict[str, str]:
    """The env overrides that point every model-dir var at ``model_dirs``.

    Empty/None -> no override (bundle/local mode: kicad-cli's own defaults).
    """
    if not model_dirs:
        return {}
    joined = os.pathsep.join(os.path.abspath(d) for d in model_dirs)
    return {var: joined for var in MODEL_DIR_VARS}


#: kicad-cli/OpenCASCADE occasionally aborts with a SIGNAL (e.g. SIGABRT) under
#: load rather than failing determinately. A signal-killed run (returncode < 0)
#: is retried up to this many times; a determinate non-zero EXIT is never
#: retried (it is a real error -- bad board, unusable input -- and hard-fails).
SIGNAL_RETRIES = 2


def _run_cli(argv: Sequence[str], env_overrides: Dict[str, str],
             signal_retries: int = SIGNAL_RETRIES):
    env = dict(os.environ)
    env.update(env_overrides)
    t0 = time.monotonic()
    proc = subprocess.run(list(argv), capture_output=True, text=True, env=env)
    attempts = 0
    while proc.returncode is not None and proc.returncode < 0 \
            and attempts < signal_retries:
        attempts += 1
        proc = subprocess.run(list(argv), capture_output=True, text=True, env=env)
    return proc, time.monotonic() - t0


def _write_sidecar(out_path: str, meta: Dict) -> str:
    sidecar = out_path + ".meta.json"
    with open(sidecar, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=2, sort_keys=True)
        fh.write("\n")
    return sidecar


# --- STEP export -------------------------------------------------------------
def export_step(pcb: str, out: str, *,
                include_tracks: bool = True, include_pads: bool = True,
                include_zones: bool = False, subst_models: bool = True,
                model_dirs: Optional[Sequence[str]] = None,
                caps: Optional[Capabilities] = None,
                kicad_cli: Optional[str] = None,
                extra_env: Optional[Dict[str, str]] = None) -> Dict:
    """Export ``pcb`` to a STEP model at ``out``; write ``<out>.meta.json``.

    ``--include-*`` flags are gated on the probe; model resolution rides the
    process env (finding 3), never ``-D``. Returns the sidecar meta dict. A
    non-zero exit or an absent output is a hard failure; ``File not found``
    warnings are captured and confessed, never silently passed (finding 2).

    NOTE: kicad-cli writes a ``<board>.kicad_prl`` next to ``pcb`` -- pass a
    writable copy when exporting a read-only corpus board.
    """
    if caps is None:
        caps = probe_capabilities(kicad_cli)
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)

    requested = []
    if include_tracks:
        requested.append("--include-tracks")
    if include_pads:
        requested.append("--include-pads")
    if include_zones:
        requested.append("--include-zones")
    if subst_models:
        requested.append("--subst-models")
    applied = [f for f in requested if caps.has_step(f)]
    unsupported = [f for f in requested if not caps.has_step(f)]

    argv = [caps.cli, "pcb", "export", "step", *applied]
    if caps.has_step("--force"):
        argv.append("--force")
    argv += ["--output", os.path.abspath(out), os.path.abspath(pcb)]

    env_overrides = _model_dir_env(model_dirs)
    if extra_env:
        env_overrides.update(extra_env)
    proc, wall = _run_cli(argv, env_overrides)
    missing, missing_raw = _confessed_missing(proc.stdout, proc.stderr)

    if proc.returncode != 0:
        raise KicadCliError(
            "kicad-cli pcb export step exited %d for %s\nSTDERR:\n%s"
            % (proc.returncode, pcb, (proc.stderr or "").strip()[-2000:]),
            returncode=proc.returncode)
    if not os.path.isfile(out):
        raise KicadCliError(
            "kicad-cli pcb export step exited 0 but produced no output at %s"
            % out)

    sha, size = _sha256_size(out)
    meta = {
        "kind": "step",
        "tool": TOOL,
        "kicad_cli": caps.cli,
        "kicad_cli_version": caps.version_str,
        "argv": argv,
        "env_overrides": env_overrides,
        "model_dirs": [os.path.abspath(d) for d in (model_dirs or [])],
        "include_flags_applied": applied,
        "include_flags_unsupported": unsupported,
        "input": {"pcb": os.path.abspath(pcb)},
        "output": {"path": os.path.abspath(out), "sha256": sha, "size": size},
        "returncode": proc.returncode,
        "wall_seconds": round(wall, 3),
        "confessed_missing": missing,
        "confessed_missing_count": len(missing),
        "confessed_missing_instances": missing_raw,
        "determinism_note": _STEP_DETERMINISM_NOTE,
    }
    meta["sidecar"] = _write_sidecar(out, meta)
    return meta


# --- renders -----------------------------------------------------------------
def render(pcb: str, out_dir: str, *,
           views: Sequence[str] = DEFAULT_VIEWS,
           width: int = DEFAULT_WIDTH, height: int = DEFAULT_HEIGHT,
           quality: str = DEFAULT_QUALITY, background: Optional[str] = None,
           model_dirs: Optional[Sequence[str]] = None,
           board_name: Optional[str] = None,
           caps: Optional[Capabilities] = None,
           kicad_cli: Optional[str] = None,
           extra_env: Optional[Dict[str, str]] = None) -> Dict:
    """Render ``pcb`` from each named preset into ``out_dir``.

    Output naming: ``<board>__<view>.png`` + a per-PNG ``<png>.meta.json``.
    ``--width``/``--height`` are the requested CANVAS; kicad-cli 10.0.4 auto-
    crops the image to the board's content bounding box, so the actual PNG is a
    little smaller than requested and varies per board/view -- both requested
    and measured dims are recorded in the sidecar. A non-zero exit or an absent
    PNG is a hard failure.
    """
    if caps is None:
        caps = probe_capabilities(kicad_cli)
    os.makedirs(out_dir, exist_ok=True)
    board = board_name or os.path.splitext(os.path.basename(pcb))[0]
    env_overrides = _model_dir_env(model_dirs)
    if extra_env:
        env_overrides.update(extra_env)

    results: List[Dict] = []
    for view in views:
        if view not in RENDER_PRESETS:
            raise ThreedError("unknown render preset %r (have: %s)"
                              % (view, ", ".join(sorted(RENDER_PRESETS))))
        out_png = os.path.join(out_dir, "%s__%s.png" % (board, view))
        argv = [caps.cli, "pcb", "render", *RENDER_PRESETS[view]]
        if caps.has_render("--quality"):
            argv += ["--quality", quality]
        if caps.has_render("--width"):
            argv += ["--width", str(width)]
        if caps.has_render("--height"):
            argv += ["--height", str(height)]
        if background and caps.has_render("--background"):
            argv += ["--background", background]
        argv += ["--output", os.path.abspath(out_png), os.path.abspath(pcb)]

        proc, wall = _run_cli(argv, env_overrides)
        missing, missing_raw = _confessed_missing(proc.stdout, proc.stderr)
        if proc.returncode != 0:
            raise KicadCliError(
                "kicad-cli pcb render (%s) exited %d for %s\nSTDERR:\n%s"
                % (view, proc.returncode, pcb,
                   (proc.stderr or "").strip()[-2000:]),
                returncode=proc.returncode)
        if not os.path.isfile(out_png):
            raise KicadCliError(
                "kicad-cli pcb render (%s) exited 0 but produced no PNG at %s"
                % (view, out_png))
        sha, size = _sha256_size(out_png)
        aw, ah = _png_dims(out_png)
        meta = {
            "kind": "render",
            "tool": TOOL,
            "view": view,
            "kicad_cli": caps.cli,
            "kicad_cli_version": caps.version_str,
            "argv": argv,
            "env_overrides": env_overrides,
            "model_dirs": [os.path.abspath(d) for d in (model_dirs or [])],
            "input": {"pcb": os.path.abspath(pcb)},
            "output": {"path": os.path.abspath(out_png),
                       "sha256": sha, "size": size},
            "requested_dims": {"width": width, "height": height},
            "actual_dims": {"width": aw, "height": ah},
            "quality": quality,
            "returncode": proc.returncode,
            "wall_seconds": round(wall, 3),
            "confessed_missing": missing,
            "confessed_missing_count": len(missing),
            "confessed_missing_instances": missing_raw,
        }
        meta["sidecar"] = _write_sidecar(out_png, meta)
        results.append(meta)
    return {"board": board, "renders": results}


# --- CLI ---------------------------------------------------------------------
def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="wyred_kicad.threed",
        description="STEP export + raytraced renders for a KiCad board "
                    "(kicad-cli delegation).")
    ap.add_argument("pcb", nargs="?", help="a .kicad_pcb board file")
    ap.add_argument("--out", metavar="DIR",
                    help="output directory for the STEP + renders")
    ap.add_argument("--model-dir", metavar="DIR", action="append", default=[],
                    help="a 3D-model dir the *_3DMODEL_DIR vars point at "
                         "(repeat for several; e.g. the klibs view/3dmodels). "
                         "Omit for the local kicad-cli default (non-hermetic).")
    ap.add_argument("--views", default=",".join(DEFAULT_VIEWS),
                    help="comma-separated render presets (%s)"
                         % ", ".join(sorted(RENDER_PRESETS)))
    ap.add_argument("--width", type=int, default=DEFAULT_WIDTH)
    ap.add_argument("--height", type=int, default=DEFAULT_HEIGHT)
    ap.add_argument("--quality", default=DEFAULT_QUALITY)
    ap.add_argument("--no-step", action="store_true", help="skip STEP export")
    ap.add_argument("--no-render", action="store_true", help="skip renders")
    ap.add_argument("--kicad-cli", metavar="PATH", help="explicit kicad-cli")
    ap.add_argument("--probe", action="store_true",
                    help="print the probed capabilities as JSON and exit")
    args = ap.parse_args(argv)

    try:
        caps = probe_capabilities(args.kicad_cli)
    except (ToolchainUnavailable, VersionTooOld) as exc:
        print("threed: %s" % exc, file=sys.stderr)
        return 2

    if args.probe:
        json.dump(caps.as_dict(), sys.stdout, indent=2, sort_keys=True)
        print()
        return 0

    if not args.pcb or not args.out:
        ap.error("pcb and --out are required unless --probe")
    if not os.path.isfile(args.pcb):
        print("threed: board not found: %s" % args.pcb, file=sys.stderr)
        return 1

    model_dirs = args.model_dir or None
    try:
        if not args.no_step:
            step_out = os.path.join(
                args.out, os.path.splitext(os.path.basename(args.pcb))[0]
                + ".step")
            m = export_step(args.pcb, step_out, model_dirs=model_dirs, caps=caps)
            print("STEP  %s  (%d bytes, %d missing model(s) confessed)"
                  % (m["output"]["path"], m["output"]["size"],
                     m["confessed_missing_count"]))
        if not args.no_render:
            r = render(args.pcb, args.out, views=args.views.split(","),
                       width=args.width, height=args.height,
                       quality=args.quality, model_dirs=model_dirs, caps=caps)
            for rm in r["renders"]:
                print("PNG   %s  (%d bytes, %dx%d)"
                      % (rm["output"]["path"], rm["output"]["size"],
                         rm["actual_dims"]["width"], rm["actual_dims"]["height"]))
    except ThreedError as exc:
        print("threed: %s" % exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
