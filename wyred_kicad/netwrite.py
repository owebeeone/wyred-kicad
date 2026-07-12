"""Deterministic KiCad s-expression netlist writer (the ``(export (version "E"))``
dialect). Normative spec: ``wyred-kicad/EXPORT.md``. Every rule there is binding
here; the writer is the single source of formatting.

Output is byte-identical across repeated exports of the same input: no
wall-clock ``(date)``, ``(source)`` is the artifact stem (never an absolute
path), and every list ordering is stated (natural refdes/name sort, sorted
libparts, ``(ref, pin)`` node order) rather than inherited from dict order.

The emitted dialect is exactly what ``kicad_adapter.parse_exported_netlist``
(ported here) reads back, so connectivity round-trips: terminal names pass
through verbatim as KiCad pin ``num`` AND ``name`` (node identity is
``(ref, pin)`` with ``pin == terminal name``), and each component's full pin
universe is recovered from its synthesized libpart.

Pure Python 3 stdlib.
"""

from __future__ import annotations

import re
import string
from typing import Dict, List, Tuple

from wyred_kicad.schema_io import Component, L2Graph, Terminal


# --- Terminal role -> exported KiCad pintype (EXPORT.md section 4) -----------
# Inverse of kicad_adapter._PINTYPE_ROLE, with the lossy cases named:
#   * ``ground`` has no KiCad pintype -> exported as ``power_in``; ground-ness
#     survives round-trip only via a GND-family pin NAME (kicad_adapter's
#     _GROUND_PIN_NAMES) plus the net-name kind heuristic.
#   * ``signal`` -> ``bidirectional`` and ``logic_in``/``logic_out`` ->
#     ``input``/``output``; all three collapse to canonical ``signal`` on
#     parse-back (kicad_adapter maps input/output/bidirectional -> signal).
# Any role outside this map (i.e. outside schema.TERMINAL_ROLES) is
# KEXPORT_UNKNOWN_ROLE and fails closed -- never a silent ``passive``.
ROLE_TO_PINTYPE: Dict[str, str] = {
    "power_in": "power_in",
    "power_out": "power_out",
    "passive": "passive",
    "signal": "bidirectional",
    "ground": "power_in",
    "logic_in": "input",
    "logic_out": "output",
}

#: The single synthesized logical library (hermetic; no external symbol libs).
WYRED_LIB = "wyred"
WYRED_LIB_URI = "wyred://synthesized"

#: KiCad-legal net-name characters emitted verbatim; anything else is
#: deterministically percent-escaped (EXPORT.md section 5). The corpus never
#: triggers this (its names are all in-set), so the golden export stays clean.
_NET_NAME_SAFE = frozenset(string.ascii_letters + string.digits + "+-_./~$:")


class UnknownRoleError(ValueError):
    """A terminal role outside schema.TERMINAL_ROLES reached the exporter.

    Carries the offending refdes/terminal/role so the caller can emit the
    KEXPORT_UNKNOWN_ROLE report code and fail closed.
    """

    def __init__(self, refdes: str, terminal: str, role: str) -> None:
        self.refdes = refdes
        self.terminal = terminal
        self.role = role
        super().__init__(
            "unknown terminal role %r on %s.%s (outside TERMINAL_ROLES); "
            "fail closed, never a silent passive" % (role, refdes, terminal))


class NetNameError(ValueError):
    """A net carried a None/empty name (EXPORT.md section 5: a hard error)."""


# --- ordering helpers --------------------------------------------------------

def _natkey(s: str) -> Tuple:
    """Natural-sort key: 'C2' < 'C10'. Digit runs compare numerically.

    ``re.split`` always yields a string at even indices and a digit run at odd
    indices, so two keys never compare an int against a str at the same
    position.
    """
    parts = re.split(r"(\d+)", s)
    return tuple(int(p) if i % 2 else p for i, p in enumerate(parts))


def _node_key(node: Tuple[str, str]) -> Tuple:
    return (_natkey(node[0]), _natkey(node[1]))


# --- text helpers ------------------------------------------------------------

def _q(value) -> str:
    """Quote an atom, escaping backslash and double-quote (parser-reversible).

    Always quoted -- an empty string becomes ``""`` (round-trips to "")."""
    s = "" if value is None else str(value)
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def escape_net_name(name: str) -> str:
    """Percent-escape characters outside the KiCad-legal set (deterministic)."""
    out: List[str] = []
    for ch in name:
        if ch in _NET_NAME_SAFE:
            out.append(ch)
        else:
            for b in ch.encode("utf-8"):
                out.append("%%%02X" % b)
    return "".join(out)


# --- pintype / libpart synthesis ---------------------------------------------

def _pintype(term: Terminal, refdes: str) -> str:
    pt = ROLE_TO_PINTYPE.get(term.role)
    if pt is None:
        raise UnknownRoleError(refdes, term.name, term.role)
    return pt


Signature = Tuple[Tuple[str, str], ...]  # sorted tuple of (pin name, pintype)


def _signature(comp: Component) -> Signature:
    return tuple(sorted((t.name, _pintype(t, comp.refdes)) for t in comp.terminals))


def _assign_libparts(
    graph: L2Graph,
) -> Tuple[Dict[str, str], Dict[Tuple[str, str], Signature]]:
    """Assign one libpart per distinct (kind, pin-signature).

    Returns (refdes -> part name, (lib, part) -> signature). Part name is the
    kind for the kind's first signature (in sorted-signature order), then
    ``<kind>__2``, ``<kind>__3``, ... -- deterministic, input-order-independent.
    """
    sigs_by_kind: Dict[str, set] = {}
    comp_sig: Dict[str, Tuple[str, Signature]] = {}
    for comp in graph.components:
        sig = _signature(comp)
        comp_sig[comp.refdes] = (comp.kind, sig)
        sigs_by_kind.setdefault(comp.kind, set()).add(sig)

    part_of_sig: Dict[Tuple[str, Signature], str] = {}
    libpart_sig: Dict[Tuple[str, str], Signature] = {}
    for kind in sorted(sigs_by_kind):
        for idx, sig in enumerate(sorted(sigs_by_kind[kind])):
            part = kind if idx == 0 else "%s__%d" % (kind, idx + 1)
            part_of_sig[(kind, sig)] = part
            libpart_sig[(WYRED_LIB, part)] = sig

    part_of_refdes = {
        refdes: part_of_sig[(kind, sig)] for refdes, (kind, sig) in comp_sig.items()
    }
    return part_of_refdes, libpart_sig


# --- the writer --------------------------------------------------------------

def write_netlist(
    graph: L2Graph,
    footprint_of: Dict[str, str],
    *,
    source: str,
    tool: str,
) -> Tuple[str, Dict[str, str]]:
    """Serialize an :class:`L2Graph` to the KiCad ``(export (version "E"))``
    dialect.

    ``footprint_of`` maps refdes -> resolved footprint token (the ladder is the
    caller's; the writer only stamps the token). ``source`` is the ``(design
    (source ...))`` value (the artifact stem + suffix), ``tool`` the ``(tool
    ...)`` value.

    Returns ``(text, escaped_nets)`` where ``escaped_nets`` maps original ->
    escaped for any net name that required percent-escaping (empty for the
    golden corpus). Raises :class:`UnknownRoleError` / :class:`NetNameError`
    (both fail-closed) on their respective defects.
    """
    part_of_refdes, libpart_sig = _assign_libparts(graph)

    # (refdes, terminal name) -> exported pintype, for net node stamping.
    pintype_of: Dict[Tuple[str, str], str] = {}
    for comp in graph.components:
        for t in comp.terminals:
            pintype_of[(comp.refdes, t.name)] = _pintype(t, comp.refdes)

    lines: List[str] = ['(export (version "E")']

    # ---- design -------------------------------------------------------------
    lines.append("  (design")
    lines.append("    (source %s)" % _q(source))
    lines.append("    (tool %s))" % _q(tool))  # closes (tool and (design

    # ---- components (natural refdes order) ----------------------------------
    lines.append("  (components")
    for comp in sorted(graph.components, key=lambda c: _natkey(c.refdes)):
        part = part_of_refdes[comp.refdes]
        lines.append("    (comp (ref %s)" % _q(comp.refdes))
        lines.append("      (value %s)" % _q(comp.value))
        lines.append("      (footprint %s)" % _q(footprint_of[comp.refdes]))
        lines.append(
            "      (libsource (lib %s) (part %s))" % (_q(WYRED_LIB), _q(part)))
        kind_prop = "      (property (name %s) (value %s))" % (
            _q("wyred_kind"), _q(comp.kind))
        l1_role = comp.attrs.get("l1_role")
        if l1_role is None:
            lines.append(kind_prop + ")")  # extra ) closes the (comp
        else:
            lines.append(kind_prop)
            lines.append(
                "      (property (name %s) (value %s)))" % (  # closes property + (comp
                    _q("wyred_l1_role"), _q(str(l1_role))))
    lines.append("  )")  # closes (components

    # ---- libparts (sorted by (lib, part)) -----------------------------------
    lines.append("  (libparts")
    for lib, part in sorted(libpart_sig):
        sig = libpart_sig[(lib, part)]
        lines.append("    (libpart (lib %s) (part %s)" % (_q(lib), _q(part)))
        lines.append("      (pins")
        if sig:
            for i, (pin_name, pintype) in enumerate(sig):  # signature is sorted
                tail = "))" if i == len(sig) - 1 else ""  # last pin closes (pins + (libpart
                lines.append(
                    "        (pin (num %s) (name %s) (type %s))%s" % (
                        _q(pin_name), _q(pin_name), _q(pintype), tail))
        else:
            lines[-1] = lines[-1] + "))"  # empty (pins closes (pins + (libpart
    lines.append("  )")  # closes (libparts

    # ---- libraries ----------------------------------------------------------
    lines.append(
        "  (libraries (library (logical %s) (uri %s)))" % (
            _q(WYRED_LIB), _q(WYRED_LIB_URI)))

    # ---- nets (sorted by name; codes 1..N in that order) --------------------
    escaped_nets: Dict[str, str] = {}
    lines.append("  (nets")
    for code, net in enumerate(
            sorted(graph.nets, key=lambda n: _natkey(n.name or "")), start=1):
        if not net.name:
            raise NetNameError(
                "net with empty/None name (nodes=%r): a hard error" % (net.nodes,))
        emitted_name = net.name
        if any(ch not in _NET_NAME_SAFE for ch in net.name):
            emitted_name = escape_net_name(net.name)
            escaped_nets[net.name] = emitted_name
        lines.append(
            "    (net (code %s) (name %s)" % (_q(str(code)), _q(emitted_name)))
        nodes = sorted(net.nodes, key=_node_key)
        if nodes:
            for i, (ref, pin) in enumerate(nodes):
                tail = ")" if i == len(nodes) - 1 else ""  # last node closes (net
                pintype = pintype_of.get((ref, pin), "passive")
                lines.append(
                    "      (node (ref %s) (pin %s) (pintype %s))%s" % (
                        _q(ref), _q(pin), _q(pintype), tail))
        else:
            lines[-1] = lines[-1] + ")"  # empty (net closes on its own line
    lines.append("  )")  # closes (nets
    lines.append(")")  # closes (export

    return "\n".join(lines) + "\n", escaped_nets


__all__ = [
    "ROLE_TO_PINTYPE",
    "WYRED_LIB",
    "WYRED_LIB_URI",
    "UnknownRoleError",
    "NetNameError",
    "escape_net_name",
    "write_netlist",
]
