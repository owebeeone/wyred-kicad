# KEXPORT codes

The `KEXPORT_*` codes are the structured vocabulary the exporter, round-trip,
differential, and fab tools communicate through — surfaced on each tool's report
sidecar `codes` array and, for the confessions, printed loudly.

!!! note "This page is an index, not the definition"
    The code vocabulary and its tiers are **fixed by**
    `dev-docs/ContractProposalKicadExport.md §2`; the per-stem report shape that
    carries them is owned by `wyred-kicad/EXPORT.md §6`. This page lists the
    codes and points at where each fires so you can navigate — it does not
    define them. If it ever disagrees with those files, they win.

## Tiers

- **Tier A — gate-red.** A correctness defect. Tier-A codes are a **nonzero
  exit** wherever they fire and gate-red when the stage is wired into
  `run_gate`.
- **Tier B — confessed.** A recorded, counted, loudly-printed fact — an honest
  confession of a stub, an escape, or an absent toolchain. Tier-B codes are
  **never exit-affecting on their own** (the stage still exits 0).

## The vocabulary

| code | tier | emitted by | meaning |
|---|---|---|---|
| `KEXPORT_PARSE_FAIL` | A | `export` (reserved) | an emitted `.net` fails parse-back |
| `KEXPORT_ROUNDTRIP_DISAGREE` | A | `differential` | the KiCad-realized board disagrees with the source L2 (partition / refdes / pin set) |
| `KEXPORT_UNKNOWN_ROLE` | A | `export` | an L2 terminal role outside `TERMINAL_ROLES` reached the exporter — fail closed, never a silent `passive` |
| `KEXPORT_FOOTPRINT_STUBBED` | B | `export` | a component exported with the placeholder footprint; every instance is named |
| `KEXPORT_NET_NAME_ESCAPED` | B | `export` | a net name required deterministic escaping; original + escaped recorded |
| `KEXPORT_TOOLCHAIN_UNAVAILABLE` | B | `roundtrip`, `fab`, `differential` | KiCad absent; the stage was not performed (a loud skip, never a silent green) |

## Where each fires

- **`KEXPORT_PARSE_FAIL`** — reserved by the vocabulary for an emitted `.net`
  that will not parse back. The exporter defines it as Tier A; the exporter
  regression suite (`tests/run_export_tests.py`) is the current parse-back
  oracle, so the constant is reserved rather than raised inline.
- **`KEXPORT_ROUNDTRIP_DISAGREE`** — appended by `wyred_kicad.differential` when
  the tightened acceptance (exact partition agreement on the exported node
  universe) fails. Nonzero exit. See the
  [differential verdict](roundtrip.md#the-differential-verdict).
- **`KEXPORT_UNKNOWN_ROLE`** — raised by the netlist writer
  (`netwrite.UnknownRoleError`) and recorded by `wyred_kicad.export` when a
  terminal carries a role outside `schema.TERMINAL_ROLES`. The `.net` is failed
  closed. The seven `TERMINAL_ROLES` all have an explicit KiCad pintype mapping
  (`EXPORT.md §4`); "unknown" means genuinely outside that set.
- **`KEXPORT_FOOTPRINT_STUBBED`** — recorded by `wyred_kicad.export` when a
  component falls through the [resolution ladder](export.md#footprint-resolution-ladder)
  to rung 5 (`wyred_stub:<kind>`). Every stubbed refdes is named on stdout and
  in the report.
- **`KEXPORT_NET_NAME_ESCAPED`** — recorded by `wyred_kicad.export` when a net
  name needs deterministic percent-escaping to be KiCad-legal; the
  original→escaped mapping is recorded (`EXPORT.md §5`).
- **`KEXPORT_TOOLCHAIN_UNAVAILABLE`** — appended by `wyred_kicad.roundtrip`,
  `wyred_kicad.fab`, and `wyred_kicad.differential` when the KiCad toolchain is
  absent. The stage prints a loud note and exits 0.

## Not codes

A **DRC violation** is not a `KEXPORT_` code. `wyred_kicad.fab` records DRC
outcomes structurally (per-category counts plus a nonzero exit driven by
`kicad-cli --exit-code-violations`) rather than minting a code — the vocabulary
above is frozen by the proposal, and fab adds no ad-hoc codes. See the
[fab reference](fab.md) for how DRC violations propagate.
