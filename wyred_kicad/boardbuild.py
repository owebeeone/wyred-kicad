"""netlist -> KiCad board realizer, run under KiCad's bundled Python (pcbnew).

WyredPlanKicadExport step 2.1. This module has two roles, kept strictly apart
so the product interpreter never needs pcbnew:

  * As a SCRIPT executed by KiCad's bundled interpreter (``python3
    boardbuild.py --net FILE --out FILE.kicad_pcb``): parses the ``.net``
    (the ``(export (version "E"))`` dialect the exporter emits), builds a
    board with ONE synthesized footprint per component and ONE pad per
    declared terminal, binds pads to nets, and saves the ``.kicad_pcb``.
    KiCad's own engine realizes the netlist and writes the file. This path
    imports ``pcbnew`` + stdlib ONLY -- no ``wyred_kicad`` import -- so it runs
    under Python 3.9 bundled with KiCad.

  * As an IMPORTED module (the product interpreter, Python 3.10): provides
    :func:`find_bundled_python` (interpreter discovery mirroring
    ``kicad_adapter.find_kicad_cli``: env override -> app-bundle fallback,
    ``None`` when absent) and :func:`build_board`, which runs THIS file as a
    subprocess under the discovered bundled interpreter. ``pcbnew`` is imported
    lazily inside the build path only, so importing this module in a normal
    interpreter never touches pcbnew.

Cross-repo/cross-interpreter composition is subprocess-only: KiCad is reached
only by running this file under the bundled interpreter, never by in-process
import from product code (RunnerSplit.md / wyred-kicad CLAUDE.md).

The board is a HERMETIC connectivity carrier: footprints are synthesized (no
external footprint-library lookup -- out of scope), the resolved footprint
binding token is stamped as the footprint's FPID for provenance, and pads carry
their pin name/type so the round-trip re-extraction recovers roles where KiCad
keeps them.

Pure Python 3 stdlib (+ pcbnew, only under the bundled interpreter).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple

# --- marker the subprocess prints so the driver can lift structured result ---
_RESULT_MARKER = "WYRED_BOARDBUILD_JSON "


# ===========================================================================
# Interpreter discovery (product side; mirrors kicad_adapter.find_kicad_cli)
# ===========================================================================

#: Env var naming KiCad's bundled Python (overrides the fallback search).
BUNDLED_PYTHON_ENV = "WYRED_KICAD_PYTHON"

#: Checked AFTER the env override, in order. The stock macOS app-bundle path.
BUNDLED_PYTHON_FALLBACKS: Tuple[str, ...] = (
    "/Applications/KiCad/KiCad.app/Contents/Frameworks/Python.framework/"
    "Versions/Current/bin/python3",
)

#: Graceful-degradation note callers surface when the bundled Python is absent
#: (the kicad_adapter UNAVAILABLE_NOTE contract, read-direction here).
UNAVAILABLE_NOTE = "KiCad bundled Python (pcbnew) unavailable"


def find_bundled_python() -> Optional[str]:
    """Return an executable path to KiCad's bundled Python, or ``None``.

    Search order: the :data:`BUNDLED_PYTHON_ENV` override, then
    :data:`BUNDLED_PYTHON_FALLBACKS` (the macOS app bundle). Never raises.
    """
    env = os.environ.get(BUNDLED_PYTHON_ENV)
    if env and os.path.isfile(env) and os.access(env, os.X_OK):
        return env
    for cand in BUNDLED_PYTHON_FALLBACKS:
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def build_board(
    net_path: str,
    out_pcb: str,
    *,
    python: Optional[str] = None,
    timeout: float = 300.0,
) -> Tuple[bool, Dict[str, Any]]:
    """Realize ``net_path`` into ``out_pcb`` via boardbuild under bundled Python.

    Returns ``(ok, info)``. ``ok`` is True iff a bundled interpreter was found,
    the subprocess exited 0, and a non-empty ``out_pcb`` was written (the
    kicad_adapter exit-code+output-file success rule; stderr is captured but
    NEVER inspected -- it always carries harmless "create wxApp" noise). When
    the bundled Python is absent, returns ``(False, {"unavailable": True, ...})``
    so the caller degrades loudly, never silently.
    """
    py = python or find_bundled_python()
    if py is None:
        return False, {"unavailable": True, "note": UNAVAILABLE_NOTE}

    os.makedirs(os.path.dirname(os.path.abspath(out_pcb)) or ".", exist_ok=True)
    argv = [py, os.path.abspath(__file__),
            "--net", os.path.abspath(net_path),
            "--out", os.path.abspath(out_pcb), "--json"]
    try:
        proc = subprocess.run(
            argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, {"unavailable": False, "note": "boardbuild timed out",
                       "python": py, "argv": argv}

    result: Dict[str, Any] = {}
    for line in proc.stdout.splitlines():
        if line.startswith(_RESULT_MARKER):
            try:
                result = json.loads(line[len(_RESULT_MARKER):])
            except json.JSONDecodeError:
                result = {}
    info: Dict[str, Any] = {
        "unavailable": False,
        "python": py,
        "argv": argv,
        "returncode": proc.returncode,
        "result": result,
    }
    # Success = exit 0 + non-empty output file (stderr is noise, never judged).
    ok = (proc.returncode == 0
          and os.path.isfile(out_pcb) and os.path.getsize(out_pcb) > 0)
    if not ok:
        # Surface the real error tail (last stderr lines) for the report; the
        # Fontconfig / wxApp noise is harmless but the tail names true failures.
        info["stderr_tail"] = "\n".join(proc.stderr.splitlines()[-8:])
    return ok, info


# ===========================================================================
# Minimal s-expression reader for the (export (version "E")) .net dialect
# (self-contained: this file runs under the bundled interpreter and must not
#  import wyred_kicad.normalize)
# ===========================================================================

_TOKEN_RE = re.compile(r'"(?:\\.|[^"\\])*"|\(|\)|[^\s()"]+')
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r"}

SExpr = Any  # str | List[SExpr]


def _unquote(tok: str) -> str:
    body = tok[1:-1]
    if "\\" not in body:
        return body
    out: List[str] = []
    i, n = 0, len(body)
    while i < n:
        ch = body[i]
        if ch == "\\" and i + 1 < n:
            out.append(_ESCAPES.get(body[i + 1], body[i + 1]))
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _parse_sexpr(text: str) -> List[SExpr]:
    root: List[SExpr] = []
    stack: List[List[SExpr]] = [root]
    for m in _TOKEN_RE.finditer(text):
        tok = m.group(0)
        if tok == "(":
            new: List[SExpr] = []
            stack[-1].append(new)
            stack.append(new)
        elif tok == ")":
            if len(stack) == 1:
                raise ValueError("unbalanced ')' at offset %d" % m.start())
            stack.pop()
        elif tok[0] == '"':
            stack[-1].append(_unquote(tok))
        else:
            stack[-1].append(tok)
    if len(stack) != 1:
        raise ValueError("unbalanced '(' -- %d unclosed" % (len(stack) - 1))
    return root


def _children(form: SExpr, head: str) -> List[SExpr]:
    """Direct child forms of ``form`` whose head atom == ``head``."""
    out: List[SExpr] = []
    if not isinstance(form, list):
        return out
    for ch in form[1:]:
        if isinstance(ch, list) and ch and ch[0] == head:
            out.append(ch)
    return out


def _first(form: SExpr, head: str) -> Optional[SExpr]:
    kids = _children(form, head)
    return kids[0] if kids else None


def _field(form: SExpr, head: str) -> Optional[str]:
    """The atom after a ``(head ATOM ...)`` direct child, or None."""
    ch = _first(form, head)
    if ch is not None and len(ch) >= 2 and isinstance(ch[1], str):
        return ch[1]
    return None


class _Comp:
    __slots__ = ("ref", "value", "footprint", "part")

    def __init__(self, ref: str, value: str, footprint: str, part: str) -> None:
        self.ref = ref
        self.value = value
        self.footprint = footprint
        self.part = part


def parse_netlist(text: str) -> Dict[str, Any]:
    """Parse the exporter's ``.net`` into the pieces the builder needs.

    Returns a dict with:
      ``components``  -- list of _Comp (ref, value, footprint token, libpart part)
      ``libpart_pins`` -- {(lib, part): [(num, name, type), ...]} declared pins
      ``comp_lib``    -- {ref: (lib, part)}
      ``nets``        -- list of (name, [(ref, pin, pintype), ...])
    """
    roots = _parse_sexpr(text)
    export = None
    for r in roots:
        if isinstance(r, list) and r and r[0] == "export":
            export = r
            break
    if export is None:
        raise ValueError("not an (export ...) netlist")

    # libparts: (lib, part) -> [(num, name, type)]
    libpart_pins: Dict[Tuple[str, str], List[Tuple[str, str, str]]] = {}
    libparts = _first(export, "libparts")
    for lp in _children(libparts, "libpart") if libparts else []:
        lib = _field(lp, "lib") or ""
        part = _field(lp, "part") or ""
        pins_form = _first(lp, "pins")
        pins: List[Tuple[str, str, str]] = []
        for pin in _children(pins_form, "pin") if pins_form else []:
            num = _field(pin, "num")
            if num is None:
                continue
            pins.append((num, _field(pin, "name") or "", _field(pin, "type") or ""))
        libpart_pins[(lib, part)] = pins

    # components
    components: List[_Comp] = []
    comp_lib: Dict[str, Tuple[str, str]] = {}
    comps_form = _first(export, "components")
    for comp in _children(comps_form, "comp") if comps_form else []:
        ref = _field(comp, "ref")
        if ref is None:
            continue
        value = _field(comp, "value") or ""
        footprint = _field(comp, "footprint") or ""
        ls = _first(comp, "libsource")
        lib = _field(ls, "lib") or "" if ls else ""
        part = _field(ls, "part") or "" if ls else ""
        comp_lib[ref] = (lib, part)
        components.append(_Comp(ref, value, footprint, part))

    # nets
    nets: List[Tuple[str, List[Tuple[str, str, str]]]] = []
    nets_form = _first(export, "nets")
    for net in _children(nets_form, "net") if nets_form else []:
        name = _field(net, "name") or ""
        nodes: List[Tuple[str, str, str]] = []
        for node in _children(net, "node"):
            ref = _field(node, "ref")
            pin = _field(node, "pin")
            if ref is None or pin is None:
                continue
            nodes.append((ref, pin, _field(node, "pintype") or ""))
        nets.append((name, nodes))

    return {
        "components": components,
        "libpart_pins": libpart_pins,
        "comp_lib": comp_lib,
        "nets": nets,
    }


# ===========================================================================
# The builder (pcbnew; bundled interpreter only)
# ===========================================================================

def _lib_id(pcbnew, token: str):
    """Build a LIB_ID from a ``<lib>:<name>`` binding token (SWIG 2-arg ctor).

    The token is opaque provenance (no library lookup): split on the FIRST
    colon; a token without a colon becomes ``("", token)``. Illegal chars are
    left to KiCad's own sanitizer.
    """
    if ":" in token:
        lib, name = token.split(":", 1)
    else:
        lib, name = "", token
    return pcbnew.LIB_ID(lib, name)


def _realize(pcbnew, parsed: Dict[str, Any]) -> Tuple[Any, Dict[str, Any]]:
    """Build a pcbnew BOARD from a parsed netlist. Returns (board, stats)."""
    board = pcbnew.BOARD()

    # (ref, pin) -> net name, from the net partition.
    pin_net: Dict[Tuple[str, str], str] = {}
    net_names: List[str] = []
    for name, nodes in parsed["nets"]:
        if name and name not in net_names:
            net_names.append(name)
        for ref, pin, _pt in nodes:
            pin_net[(ref, pin)] = name

    # one NETINFO_ITEM per distinct net name (KiCad assigns the code on Add).
    net_items: Dict[str, Any] = {}
    for name in net_names:
        ni = pcbnew.NETINFO_ITEM(board, name)
        board.Add(ni)
        net_items[name] = ni

    libpart_pins = parsed["libpart_pins"]
    comp_lib = parsed["comp_lib"]
    mm = pcbnew.FromMM
    n_pads = 0
    n_connected = 0

    for idx, comp in enumerate(parsed["components"]):
        fp = pcbnew.FOOTPRINT(board)
        fp.SetReference(comp.ref)
        fp.SetValue(comp.value)
        fp.SetFPID(_lib_id(pcbnew, comp.footprint or ("wyred:%s" % comp.part)))
        fp.SetPosition(pcbnew.VECTOR2I(mm(idx * 5.0), 0))
        board.Add(fp)

        pins = libpart_pins.get(comp_lib.get(comp.ref, ("", "")), [])
        for j, (num, pin_name, pin_type) in enumerate(pins):
            pad = pcbnew.PAD(fp)
            pad.SetNumber(num)
            pad.SetShape(pcbnew.PAD_SHAPE_CIRCLE)
            pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
            pad.SetSize(pcbnew.VECTOR2I(mm(0.5), mm(0.5)))
            pad.SetPosition(pcbnew.VECTOR2I(mm(idx * 5.0), mm(1.0 + j * 1.0)))
            pad.SetLayerSet(pad.SMDMask())
            if pin_name:
                pad.SetPinFunction(pin_name)
            if pin_type:
                try:
                    pad.SetPinType(pin_type)
                except Exception:  # pragma: no cover - defensive: unknown pintype
                    pass
            fp.Add(pad)
            n_pads += 1
            netname = pin_net.get((comp.ref, num))
            if netname is not None and netname in net_items:
                pad.SetNet(net_items[netname])
                n_connected += 1

    stats = {
        "components": len(parsed["components"]),
        "nets": len(net_names),
        "pads": n_pads,
        "connected_pads": n_connected,
        "pcbnew_version": pcbnew.Version(),
    }
    return board, stats


def _main_build(argv: Optional[List[str]] = None) -> int:
    """Bundled-interpreter entry point: read a .net, build + save a board."""
    ap = argparse.ArgumentParser(
        prog="boardbuild.py (KiCad bundled Python)",
        description="Realize an exporter .net into a .kicad_pcb via pcbnew.")
    ap.add_argument("--net", required=True, help="input .net (export dialect)")
    ap.add_argument("--out", required=True, help="output .kicad_pcb path")
    ap.add_argument("--json", action="store_true",
                    help="print a %s<json> result line on stdout" % _RESULT_MARKER)
    args = ap.parse_args(argv)

    import pcbnew  # bundled interpreter only; never at module import time

    with open(args.net, "r", encoding="utf-8") as fh:
        parsed = parse_netlist(fh.read())
    board, stats = _realize(pcbnew, parsed)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".", exist_ok=True)
    if not pcbnew.SaveBoard(args.out, board):
        sys.stderr.write("boardbuild: SaveBoard returned False\n")
        return 1
    stats["out"] = args.out
    if args.json:
        sys.stdout.write(_RESULT_MARKER + json.dumps(stats, sort_keys=True) + "\n")
        sys.stdout.flush()
    return 0


__all__ = [
    "find_bundled_python",
    "build_board",
    "parse_netlist",
    "BUNDLED_PYTHON_ENV",
    "UNAVAILABLE_NOTE",
]


if __name__ == "__main__":
    raise SystemExit(_main_build())
