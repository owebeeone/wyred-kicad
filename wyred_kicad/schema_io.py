"""Minimal, local, dict-based reader for the EMIT_CONTRACT L2 shape.

wyred-kicad depends on wyred-contract *documents* only (CLAUDE.md), so the
exporter owns this small reader rather than importing harness/engine code. It
reads exactly the fields the exporter needs from an ``*.l2.json`` artifact --
the neutral-JSON serialization produced by ``schema.to_json`` and frozen in
``wyred-contract/goldens/ga019`` -- into plain dataclasses.

This is deliberately NOT the ported ``schema.py`` (which lives here for the
read-direction round-trip tests): the product path must not depend on the
test-heritage port. Pure Python 3 stdlib.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


@dataclass
class Terminal:
    """A single connection point on a component (subset of the L2 shape)."""

    name: str
    role: str
    function: str = ""
    req_v: Optional[float] = None
    prov_v: Optional[float] = None
    iface: Optional[str] = None
    iface_member: Optional[str] = None


@dataclass
class Component:
    """A single instance in the design (subset of the L2 shape)."""

    refdes: str
    kind: str
    value: str
    authored: bool = True
    terminals: List[Terminal] = field(default_factory=list)
    attrs: Dict[str, Any] = field(default_factory=dict)
    logic_fn: Optional[str] = None

    def terminal(self, name: str) -> Optional[Terminal]:
        for t in self.terminals:
            if t.name == name:
                return t
        return None


@dataclass
class Net:
    """A logical node: the set of terminals electrically joined (L2 subset)."""

    name: str
    kind: str
    voltage: Optional[float] = None
    nodes: List[Tuple[str, str]] = field(default_factory=list)


@dataclass
class L2Graph:
    """The parsed L2 artifact: components + nets."""

    components: List[Component] = field(default_factory=list)
    nets: List[Net] = field(default_factory=list)


def _terminal_from_dict(d: Dict[str, Any]) -> Terminal:
    return Terminal(
        name=str(d["name"]),
        role=str(d["role"]),
        function=str(d.get("function", "")),
        req_v=d.get("req_v"),
        prov_v=d.get("prov_v"),
        iface=d.get("iface"),
        iface_member=d.get("iface_member"),
    )


def _component_from_dict(d: Dict[str, Any]) -> Component:
    return Component(
        refdes=str(d["refdes"]),
        kind=str(d["kind"]),
        value=str(d.get("value", "")),
        authored=bool(d.get("authored", True)),
        terminals=[_terminal_from_dict(t) for t in d.get("terminals", [])],
        attrs=dict(d.get("attrs", {})),
        logic_fn=d.get("logic_fn"),
    )


def _net_from_dict(d: Dict[str, Any]) -> Net:
    nodes: List[Tuple[str, str]] = []
    for nd in d.get("nodes", []):
        # nodes serialize as [refdes, terminal_name]
        nodes.append((str(nd[0]), str(nd[1])))
    return Net(
        name=str(d.get("name", "")),
        kind=str(d.get("kind", "signal")),
        voltage=d.get("voltage"),
        nodes=nodes,
    )


def from_dict(data: Dict[str, Any]) -> L2Graph:
    """Build an :class:`L2Graph` from a decoded L2 JSON dict."""
    if not isinstance(data, dict):
        raise TypeError(
            "from_dict expects a decoded L2 dict, got %s" % type(data).__name__)
    return L2Graph(
        components=[_component_from_dict(c) for c in data.get("components", [])],
        nets=[_net_from_dict(n) for n in data.get("nets", [])],
    )


def load_l2(path: str) -> L2Graph:
    """Read an ``*.l2.json`` file into an :class:`L2Graph`."""
    with open(path, "r", encoding="utf-8") as fh:
        return from_dict(json.load(fh))


__all__ = ["Terminal", "Component", "Net", "L2Graph", "from_dict", "load_l2"]
