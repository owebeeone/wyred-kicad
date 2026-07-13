# `wyred_kicad.export` — L2 → KiCad netlist

Reads an `*.l2.json` artifact (or a whole tree of them), resolves each
component's footprint, and writes a deterministic KiCad s-expression netlist
`<stem>.net` plus a per-stem export report `<stem>.kexport.json`. It is a
post-emit consumer: it reads L2 from disk and writes only to its own `--out`
dir, consults **no** toolchain (`kicad_version` is always `null`), and is pure
Python-3 standard library.

```text
python3 -m wyred_kicad.export --l2  FILE  [--footprints MAP] --out DIR
python3 -m wyred_kicad.export --tree DIR  [--footprints MAP] --out DIR
```

## Flags

| flag | required | meaning |
|---|---|---|
| `--l2 FILE` | one of `--l2`/`--tree` | export a single `.l2.json` artifact |
| `--tree DIR` | one of `--l2`/`--tree` | export every `*.l2.json` under `DIR` |
| `--footprints MAP` | no | footprint sidecar map (JSON); omit to force placeholders |
| `--out DIR` | yes | output directory (created if absent) |

`--l2` and `--tree` are mutually exclusive and exactly one is required
(argparse rejects neither/both with exit 2).

## Outputs

- **`<stem>.net`** — the netlist, `(export (version "E") …)` — the dialect
  parsed by KiCad 5→10 (`EXPORT.md §1`). Written unless a Tier-A defect fails
  the artifact closed.
- **`<stem>.kexport.json`** — the per-stem report (footprint sources, stubbed
  refdes, escaped nets, `codes`). Its shape is owned by `EXPORT.md §6`; this
  page does not restate it.
- **`export_report.json`** (`--tree` only) — the tree summary: `exported`
  stems, `skipped` stems (the L1-only / L1-error cases that carry no
  `.l2.json`), and any per-stem `tier_a` hits.

Determinism is a contract, not an accident: a byte-identical double export is
an acceptance gate (`EXPORT.md §1` — no dates, every list ordering stated). The
report sidecar is part of that determinism surface.

## Footprint resolution ladder

Per component, first hit wins; the winning rung is recorded as the `source` in
the report. The order is normative in `dev-docs/ContractProposalKicadExport.md §3`
and detailed in `EXPORT.md §3`:

1. **`pinned`** — a locked footprint decision (`attrs["footprint_lock"]`).
2. **`l2_attr`** — `attrs["footprint"]` (the EMIT_CONTRACT delta, §1).
3. **`sidecar_refdes`** — the `--footprints` map's per-stem, per-refdes override.
4. **`sidecar_kind`** — the `--footprints` map's kind-level default.
5. **`placeholder`** — a confessed `wyred_stub:<kind>` token, always loud
   (`KEXPORT_FOOTPRINT_STUBBED`). There are no silent defaults.

The committed sidecar map `footprints/ga019.map.json` covers the ga019 golden
corpus with zero placeholders (`EXPORT.md §7`).

## Codes and exit status

The exporter emits the `KEXPORT_*` report codes on the report's `codes` array
and, for the confessed ones, on stdout/stderr. See the
[KEXPORT codes](kexport-codes.md) index for the full vocabulary and tiers. In
brief:

- **Tier A** (`KEXPORT_PARSE_FAIL`, `KEXPORT_ROUNDTRIP_DISAGREE`,
  `KEXPORT_UNKNOWN_ROLE`) → **exit 1**. A single artifact fails closed; in
  `--tree` mode any Tier-A hit across the tree fails the run.
- **Tier B** (`KEXPORT_FOOTPRINT_STUBBED`, `KEXPORT_NET_NAME_ESCAPED`) →
  confessions, printed loudly, exit unaffected (**0**).

## Examples

Verify the flag surface:

<!-- pythonpath: wyred-kicad -->
```console
$ python3 -m wyred_kicad.export --help
# expect: --footprints
# expect: --tree
```

Export a single golden L2 artifact with the committed ga019 footprint map (run
from the `wyred-kicad` repo root; output goes to a throwaway temp dir):

<!-- pythonpath: wyred-kicad -->
<!-- cwd: wyred-kicad -->
```console
$ out="$(mktemp -d)"; gold=../wyred-contract/goldens/ga019
$ python3 -m wyred_kicad.export --l2 "$gold/intent_01_sensor_node.l2.json" --footprints footprints/ga019.map.json --out "$out"
wyred_kicad.export: exported intent_01_sensor_node to /tmp/…
# expect: exported intent_01_sensor_node
```

Export the whole corpus tree. Stems that carry an L1 artifact but no `.l2.json`
(elaboration failed at L1) are **loudly skipped**, never silently dropped:

<!-- pythonpath: wyred-kicad -->
<!-- cwd: wyred-kicad -->
```console
$ out="$(mktemp -d)"
$ python3 -m wyred_kicad.export --tree ../wyred-contract/goldens/ga019 --footprints footprints/ga019.map.json --out "$out"
wyred_kicad.export: exported 17 L2 artifact(s) to /tmp/…
  SKIPPED 2 stem(s) with no .l2.json (loud, never silent):
    - intent_03_addr_collision: no .l2.json (L1-only / L1-error case: elaboration failed at L1, so no L2 to export)
    - intent_07_voltage_mismatch: no .l2.json (L1-only / L1-error case: elaboration failed at L1, so no L2 to export)
# expect: wyred_kicad.export: exported
# expect: SKIPPED
```
