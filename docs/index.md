# wyred-kicad — KiCad adapter reference

`wyred-kicad` is the first of the per-EDA-tool adapter repos: it turns a
wyred **L2** artifact into a KiCad netlist, round-trips that netlist back
through KiCad's own engine as an oracle, and delegates fab output and 3D views
to `kicad-cli`. It depends on `wyred-contract` *documents* only — no engine or
harness imports — and every cross-tool composition is **subprocess-only**, so
KiCad-specific knowledge never leaks out of this member.

!!! note "These pages are reference, never contract"
    The sources of truth stay where they are; these pages explain and link,
    they never restate a contract. A page that disagrees with one of these is
    a defect in the page:

    - **`wyred-kicad/EXPORT.md`** — the normative KiCad export conventions
      (target dialect, determinism rules, component/role/net mappings, the
      report sidecar shape, the footprint map).
    - **`dev-docs/ContractProposalKicadExport.md`** — the EDA-neutral contract
      delta (§1, the optional `attrs["footprint"]`), the report **code
      vocabulary + tiers** (§2), and the footprint-resolution ladder order (§3).
    - **`wyred-contract/EMIT_CONTRACT.md`** and the schemas under
      **`wyred-contract/schemas/`** (`l2.schema.json` et al.) — the artifact
      contract these tools read and write.

## The command surface

Every tool is invoked as `python3 -m wyred_kicad.<module>`. Each has its own
reference page:

| tool | does | needs KiCad? | page |
|---|---|---|---|
| `wyred_kicad.export` | L2 JSON → deterministic `.net` + report | no (pure stdlib) | [export](export.md) |
| `wyred_kicad.roundtrip` | `.net` → KiCad board → neutral re-extraction | yes (loud-degrades) | [round-trip](roundtrip.md) |
| `wyred_kicad.differential` | source L2 vs the round-trip's re-extraction → verdict | only to compare | [round-trip](roundtrip.md#the-differential-verdict) |
| `wyred_kicad.fab` | laid-out board → DRC + gerbers + drill + pos, manifested | yes (loud-degrades) | [fab](fab.md) |
| `wyred_kicad.threed` | board → STEP model + raytraced renders | yes (hard-fails) | [3D](threed.md) |
| `wyred_kicad.scene` | laid-out board → geometry file for the 3D model | yes | [scene](scene.md) |
| `wyred_kicad.layout_read` | laid-out board → three plain layout files | yes | [layout](layout.md) |
| `wyred_kicad.layout_write` | three plain layout files → `.kicad_pcb` | yes | [layout](layout.md) |

The structured report codes every tool can emit (the `KEXPORT_*` vocabulary)
have a dedicated index: [KEXPORT codes](kexport-codes.md).

## The pipeline

```text
 L2 (.l2.json)
     │  wyred_kicad.export
     ▼
 .net  ──────────────────────────────────► wyred_kicad.roundtrip
 (export (version "E"))                          │  KiCad realizes the board
                                                 ▼
                                          .kicad_pcb ──► wyred_kicad.differential  (verdict vs source L2)
                                                 │
                       ┌─────────────────────────┴─────────────────────────┐
                       ▼                                                     ▼
                 wyred_kicad.fab                                     wyred_kicad.threed
            DRC · gerbers · drill · pos                          STEP model · raytraced PNGs
```

`export` and `differential` are pure Python-3 standard library and touch no
toolchain. `roundtrip`, `fab`, and the comparison leg of `differential`
**degrade loudly** when KiCad is absent — they emit `KEXPORT_TOOLCHAIN_UNAVAILABLE`,
print a note, and exit 0 (a loud skip, never a silent green). `threed` is the
exception: it **hard-fails** (exit 2) when no usable `kicad-cli` is found,
because there is no netlist-level artifact to fall back to. The validated
toolchain floor is **KiCad ≥ 8** (`EXPORT.md §8`); 10.0.4 is the development
reference.

## About the runnable examples

Fenced `console` blocks whose first line starts `$ ` are executed by the
wyred-docs doc-test runner (`wyred-docs/tests/run_doc_tests.py`); a failing
example is a red run. Because that runner is fail-closed and **cannot skip**,
the examples split cleanly:

- **Executed** — the toolchain-free surface: every `--help`, and the whole
  `export` path (it consults no toolchain). These pass on any machine with
  Python 3 and the workspace, KiCad or not.
- **Transcript (`<!-- not-runnable: … -->`)** — anything that needs KiCad to
  *run* a board build, DRC, STEP export, or render. Their exit code and output
  depend on a live, version-pinned toolchain (and, for fab/3D, are
  non-deterministic), so they are shown as captured transcripts and exercised
  instead by the member's own suites — `tests/run_roundtrip_tests.py`,
  `tests/run_fab_tests.py`, `tests/run_threed_tests.py` — which loud-skip when
  the toolchain is absent.

A full pipeline run on one corpus board looks like this (captured on the
KiCad 10.0.4 development reference):

<!-- not-runnable: end-to-end transcript; the round-trip/fab/3D legs need a live KiCad toolchain — see tests/run_{roundtrip,fab,threed}_tests.py -->
```console
$ python3 -m wyred_kicad.export --l2 intent_01_sensor_node.l2.json --footprints footprints/ga019.map.json --out build/
wyred_kicad.export: exported intent_01_sensor_node to build/
$ python3 -m wyred_kicad.roundtrip --net build/intent_01_sensor_node.net --out build/
wyred_kicad.roundtrip: intent_01_sensor_node -> intent_01_sensor_node.kicad_pcb (pcbnew 10.0.4): 12 comps, 5 nets, 31/31 pads connected; re-extracted 12 comps / 5 nets (ipcd356 ok)
$ python3 -m wyred_kicad.differential --l2 intent_01_sensor_node.l2.json --roundtrip build/
wyred_kicad.differential: intent_01_sensor_node -> roundtrip AGREES (31 exported nodes, exact partition; overlap 1.000)
```
