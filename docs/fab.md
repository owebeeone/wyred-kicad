# `wyred_kicad.fab` — DRC + fab outputs, manifested

Delegates a laid-out KiCad board to a version-pinned fab pack: DRC, gerbers,
drill files, and a placement (pos) CSV, all via `kicad-cli` subprocesses, with
a manifest recording exactly what ran. There is no wyred logic beyond
invocation, manifesting, and exit-code discipline — board layout itself stays
delegated forever.

```text
python3 -m wyred_kicad.fab --board FILE.kicad_pcb --out DIR
```

## Flags

| flag | required | meaning |
|---|---|---|
| `--board FILE.kicad_pcb` | yes | input laid-out KiCad board |
| `--out DIR` | yes | output directory (`gerbers/`, `drill/`, `.pos.csv`, `.drc.json`, `fab_manifest.json` land here) |

A missing `--board` file exits 2.

## Stages

Each stage is one `kicad-cli` subprocess; the exact argv is recorded in the
manifest:

| stage | invocation | output |
|---|---|---|
| DRC | `kicad-cli pcb drc --exit-code-violations --format json` | `<stem>.drc.json` |
| gerbers | `kicad-cli pcb export gerbers` | `gerbers/` |
| drill | `kicad-cli pcb export drill --generate-map` | `drill/` |
| pos | `kicad-cli pcb export pos --format csv --units mm` | `<stem>.pos.csv` |

**DRC violations propagate as the wrapper's own nonzero exit.** The DRC
subprocess returncode — set nonzero by `--exit-code-violations` when the board
carries violations — is the authoritative "DRC failed" signal; the parsed
per-category counts (`violations`, `unconnected_items`, `schematic_parity`) are
the audit trail, not the verdict. Exit-code discipline is inherited from
`kicad_adapter`: a stage's success is judged by exit code plus non-empty output
only; `stderr` always carries harmless Fontconfig noise and is never inspected
for a verdict (a tail is surfaced to a human only when a stage genuinely fails).

## The manifest

`fab_manifest.json` records, per stage: the full
`kicad-cli version --format about` output (the version pin the design mandates —
format drift is real, the corpus spans KiCad 4→10), the exact argv of every
invocation, every exit code, and the sha256 of every produced file.

Determinism is honestly scoped: gerber and drill outputs embed creation dates,
so fab outputs are **manifested** (hashed, versioned, argv-recorded), never
byte-goldened. The manifest itself carries no wall-clock of the run — it is
deterministic apart from the recorded hashes, whose values vary only because
the hashed artifacts embed dates.

## Toolchain behavior and exit status

| situation | exit | what happens |
|---|---|---|
| `kicad-cli` absent | **0** | `KEXPORT_TOOLCHAIN_UNAVAILABLE`, loud note, no fab pack — a loud skip, never a silent green |
| present, DRC clean, every export produced output | **0** | full pack written |
| present, DRC reports violations | **1** | counts recorded; violations propagate |
| present, an export stage genuinely fails | **1** | failure tail noted in the manifest |
| `--board` file missing | **2** | argument error |

Only `KEXPORT_TOOLCHAIN_UNAVAILABLE` from the fixed vocabulary applies to fab: a
DRC violation is a board-quality fact recorded structurally (counts + nonzero
exit), **not** a new `KEXPORT_` code — the vocabulary is frozen by the proposal.
See the [KEXPORT codes](kexport-codes.md) index.

## Examples

Flag surface (toolchain-free):

<!-- pythonpath: wyred-kicad -->
```console
$ python3 -m wyred_kicad.fab --help
# expect: --board
```

A real fab pack needs a live `kicad-cli` and produces date-bearing,
non-deterministic gerbers, so it is shown as a transcript (captured on KiCad
10.0.4) and exercised by `tests/run_fab_tests.py`. This board — a hermetic
round-trip board with placeholder footprints and no real layout — has DRC
violations, so the wrapper exits 1, exactly as designed:

<!-- not-runnable: needs a live kicad-cli; DRC verdict is board-dependent and gerber/drill outputs embed dates (non-deterministic); exercised by wyred-kicad/tests/run_fab_tests.py, which loud-skips when the toolchain is absent -->
```console
$ python3 -m wyred_kicad.fab --board build/intent_01_sensor_node.kicad_pcb --out fab/
wyred_kicad.fab: intent_01_sensor_node -> gerbers(25) drill(2) pos(1) drc(39 viol) [kicad 10.0.4]: exit 1 -- see manifest notes
  NOTE: DRC reported 39 violation(s) (violations=13, unconnected_items=26, schematic_parity=0) -- the wrapper's exit is nonzero; DRC violations propagate.
```
