# wyred-kicad EXPORT conventions (normative for the exporter)

*Companion to `dev-docs/ContractProposalKicadExport.md` (the EDA-neutral
contract delta + code vocabulary). This document is KiCad-specific and lives
here because KiCad knowledge never leaks out of wyred-kicad (CLAUDE.md).
Status: DRAFT, lands with the proposal's acceptance. Every rule below is
normative for `wyred_kicad.export`; deviations are defects.*

Ground truth anchors: golden L2 shape (`wyred-contract/goldens/ga019/*.l2.json`),
the hardened parser `wyred-harness/harness/kicad_adapter.py` (dialect +
`_PINTYPE_ROLE` + `_GROUND_PIN_NAMES`), live `kicad-cli 10.0.4` export header.

## 1. Target dialect

`(export (version "E") ...)` — the KiCad s-expression netlist ("kicadsexpr"),
stable KiCad 5→10, parsed by kicad_adapter. Sections emitted, in order:
`design`, `components`, `libparts`, `libraries`, `nets`.

**Determinism rules (byte-identical double export is an acceptance gate):**
- NO `(date ...)` anywhere.
- `(design (source "<stem>.l2.json") (tool "wyred-kicad <exporter-version>"))`
  — source is the artifact stem + suffix, never an absolute path.
- Components sorted by refdes (natural sort: `C2` < `C10`); libparts sorted
  by `(lib, part)`; nets sorted by name; nodes within a net sorted by
  `(ref, pin)`; every list ordering is stated, none inherited from dict order.
- One canonical pretty-print (fixed indentation, one node per line); the
  writer is the single source of formatting.

## 2. Component mapping (L2 `Component` → `(comp ...)`)

```
(comp (ref <refdes>)
      (value <value>)                      ; "" allowed, emitted as ""
      (footprint <resolved token>)         ; ladder per proposal §3
      (libsource (lib "wyred") (part <libpart name, §3>))
      (property (name "wyred_kind") (value <kind>))
      (property (name "wyred_l1_role") (value <attrs.l1_role>)))  ; only when present
```
Properties are provenance for humans inside KiCad; the parser ignores them;
nothing downstream may depend on them.

## 3. Libpart synthesis

KiCad requires a `libparts` universe; wyred synthesizes it (no external
symbol libraries — hermetic):

- One libpart per distinct **(kind, pin-signature)**, where pin-signature =
  the sorted tuple of `(terminal.name, mapped pintype)`.
- `lib` = `"wyred"`. `part` = `<kind>` when the kind has one signature in
  this export; `<kind>__2`, `<kind>__3`, … for further signatures, numbered
  in sorted-signature order (deterministic, input-independent).
- Libpart pins: `(pin (num <terminal.name>) (name <terminal.name>)
  (type <pintype>))`. KiCad pin numbers are free strings, so terminal names
  ("VOUT", "GND", "1", "A1") pass through verbatim as BOTH num and name —
  this is what makes round-trip node identity exact: the adapter keys nodes
  as `(ref, pin)` and pin == terminal name.
- `libraries` section: the single `wyred` logical library with a `(uri)` of
  `"wyred://synthesized"`.

## 4. Terminal role → KiCad pintype (inverse of `_PINTYPE_ROLE`)

| L2 `Terminal.role` | exported pintype | round-trip note |
|---|---|---|
| `power_in` | `power_in` | exact |
| `power_out` | `power_out` | exact |
| `passive` | `passive` | exact |
| `signal` | `bidirectional` | exact at L2 altitude (adapter maps all in/out/bidi → `signal`; L2 never had the direction) |
| `logic_in` | `input` | **named lossy case**: collapses to `signal` on parse-back (adapter maps `input`→`signal`); a KiCad netlist does not carry logic *direction*. Same family as `signal`. |
| `logic_out` | `output` | **named lossy case**: collapses to `signal` on parse-back (adapter maps `output`→`signal`); a KiCad netlist does not carry logic *direction*. Same family as `signal`. |
| `ground` | `power_in` | **named lossy case**: KiCad has no ground pintype. Ground-ness survives round-trip via (a) pin NAME when it is in the adapter's `_GROUND_PIN_NAMES` (GND/VSS/AGND/DGND/PGND/GNDA/GNDD — true for the golden corpus) and (b) net kind from the net-name heuristic. A ground-role terminal whose name is NOT in that set round-trips as `power_in` — the differential must treat role drift on such terminals as a documented exclusion, listed per-terminal in the report, never silently. |
| anything else (outside `schema.TERMINAL_ROLES`) | — | `KEXPORT_UNKNOWN_ROLE`, fail closed |

> **Reconciliation note (added with the 1.2 build).** `logic_in`/`logic_out`
> are members of `schema.TERMINAL_ROLES` and appear in the frozen corpus
> (intent_08, intent_09), so they must map, not fail — consistent with the
> proposal §2 definition of `KEXPORT_UNKNOWN_ROLE` ("a role *outside*
> `TERMINAL_ROLES`"). The two rows above complete the table; "anything else"
> means genuinely outside `TERMINAL_ROLES`. All seven `TERMINAL_ROLES` now have
> an explicit mapping.

## 5. Nets and names

- `(net (code <1..N in sorted-name order>) (name <net name>)
  (node (ref ..) (pin ..) (pintype <node's terminal pintype>)))`.
- L2 net names are emitted **verbatim** (golden names — `+3V3`, `GND`,
  `I2C0_SDA` — are KiCad-legal). If a name contains characters outside
  KiCad's accepted set, apply deterministic percent-escaping (`%XX`), record
  original→escaped in the report, code `KEXPORT_NET_NAME_ESCAPED`. A `None`
  /empty net name is a hard error.
- Unwired terminals: emitted as single-node nets ONLY if the L2 carries them
  as nets; otherwise the terminal simply appears in no net (the adapter
  recovers the declared pin universe from libparts, so unconnected pins
  survive round-trip — that recovery is why libparts must be complete).

## 6. Report sidecar (`<stem>.kexport.json`)

Canonical JSON (`json.dumps(indent=2, sort_keys=True)` + trailing newline,
the house serialization). Keys: `artifact`, `source_sha256`,
`exporter_version`, `dialect: "export-E"`, `kicad_version` (when a toolchain
was consulted; else null), `footprints: {refdes: {token, source: pinned|
l2_attr|sidecar_refdes|sidecar_kind|placeholder}}`, `stubbed: [refdes...]`,
`escaped_nets: {original: escaped}`, `skipped: {stem: reason}` (tree mode),
`codes: [...]` (the proposal §2 vocabulary). The report is part of the
export's determinism surface: byte-identical across double export.

## 7. Sidecar footprint map (`footprints/ga019.map.json`)

`{ "kinds": {<kind>: <token>}, "refdes": {<stem>: {<refdes>: <token>}} }` —
rungs 4 and 3 of the ladder respectively. The committed ga019 map must cover
all 16 golden L2 sets with zero placeholders (placeholders stay exercised by
a test fixture, not the corpus).

## 8. Version floor

Exporter output targets the dialect as parsed by kicad_adapter (KiCad 5→10
stable) and is validated live against **KiCad ≥ 8** when a toolchain is
present; 10.0.4 is the observed development reference. Every toolchain
consultation records `kicad-cli version --format about` output.
