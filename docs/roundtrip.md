# `wyred_kicad.roundtrip` — realize the netlist through KiCad

Makes KiCad itself consume the exporter's `.net` and hands back a neutral
re-extraction, degrading loudly (never silently) when the toolchain is absent.
This driver only **realizes and reports** the board; deciding whether the
re-extraction *agrees* with the source L2 is the
[differential verdict](#the-differential-verdict) below.

```text
python3 -m wyred_kicad.roundtrip --net FILE --out DIR
```

## Flags

| flag | required | meaning |
|---|---|---|
| `--net FILE` | yes | input `.net` (the exporter's `(export (version "E"))` dialect) |
| `--out DIR` | yes | output directory (board, report, ipcd356 land here) |

A missing `--net` file exits 2.

## Pipeline

All cross-tool composition is subprocess-only:

1. Discover KiCad's bundled Python (`boardbuild.find_bundled_python`) and
   `kicad-cli` (`kicad_adapter.find_kicad_cli`).
2. Build the board: run `boardbuild` under the **bundled** interpreter as a
   subprocess — KiCad's own engine realizes the netlist (one synthesized
   footprint per component, one pad per declared terminal) and writes the
   `.kicad_pcb`. The product interpreter never imports `pcbnew`.
3. Re-extract that board with the ported `pcb_extract.extract_pcb` (a KiCad
   file, our neutral read-back).
4. When `kicad-cli` is present, a second, fully KiCad-authored read-back leg:
   `kicad-cli pcb export ipcd356` (KiCad's own netlist-of-the-board).
5. Write `<stem>.roundtrip.json` recording both KiCad version pins
   (`kicad-cli version --format about` and the bundled `pcbnew.Version()`) and
   asserting they agree; a mismatch is recorded and surfaced loudly.

## Outputs

- **`<stem>.roundtrip.json`** — the round-trip report: toolchain pins, board
  stats, the neutral re-extraction (`schema.to_json`), the ipcd356 leg result,
  `codes`, and `notes`.
- **`<stem>.kicad_pcb`** — the realized board (plus KiCad's own `.kicad_pro` /
  `.kicad_prl` side files).
- **`<stem>.d356`** — the ipcd356 net list, when `kicad-cli` is present.

## Toolchain behavior and exit status

| situation | exit | what happens |
|---|---|---|
| bundled Python absent | **0** | `KEXPORT_TOOLCHAIN_UNAVAILABLE`, loud note, no board realized — a loud skip, never a silent green |
| toolchain present, build succeeds | **0** | board realized, re-extracted, reported |
| toolchain present, build **fails** | **1** | a hard error, surfaced with the failure tail |
| `--net` file missing | **2** | argument error |

Interpreter discovery honors the `WYRED_KICAD_PYTHON` environment override
before falling back to the macOS app bundle; `kicad-cli` is found on `$PATH`
first (see `EXPORT.md §8` on the version pin recorded from every consultation).

## Examples

Flag surface (toolchain-free):

<!-- pythonpath: wyred-kicad -->
```console
$ python3 -m wyred_kicad.roundtrip --help
# expect: --net
```

A real round-trip needs a live KiCad bundled Python, so it is shown as a
transcript (captured on KiCad 10.0.4) and exercised by
`tests/run_roundtrip_tests.py`, which loud-skips when the toolchain is absent:

<!-- not-runnable: needs a live KiCad bundled Python to realize the board; exercised by wyred-kicad/tests/run_roundtrip_tests.py, which loud-skips when the toolchain is absent -->
```console
$ python3 -m wyred_kicad.roundtrip --net build/intent_01_sensor_node.net --out build/
wyred_kicad.roundtrip: intent_01_sensor_node -> intent_01_sensor_node.kicad_pcb (pcbnew 10.0.4): 12 comps, 5 nets, 31/31 pads connected; re-extracted 12 comps / 5 nets (ipcd356 ok)
```

When no bundled Python is found, the same command degrades loudly and still
exits 0 (the loud-skip path cannot be forced on a toolchain-present machine, so
this too is a transcript):

<!-- not-runnable: illustrative degradation transcript; the loud-skip path only occurs when no KiCad toolchain is installed -->
```console
$ python3 -m wyred_kicad.roundtrip --net build/intent_01_sensor_node.net --out build/
wyred_kicad.roundtrip: KEXPORT_TOOLCHAIN_UNAVAILABLE (KiCad bundled Python (pcbnew) unavailable) -- degraded loudly, exit 0
```

## The differential verdict

`wyred_kicad.roundtrip` proves KiCad *can build* the netlist;
`wyred_kicad.differential` decides whether the board KiCad built still **means**
what the source L2 said. It reads the round-trip's re-extraction and compares
it against the source L2.

```text
python3 -m wyred_kicad.differential --l2 FILE --roundtrip DIR
```

| flag | required | meaning |
|---|---|---|
| `--l2 FILE` | yes | source `.l2.json` artifact (the exported graph's truth) |
| `--roundtrip DIR` | yes | round-trip output dir holding `<stem>.roundtrip.json` |

The acceptance is **tightened** relative to the general cross-engine board
comparator: because `boardbuild` is hermetic (one pad per logical pin, no
symbol-library lookup), the exporter round-trip has no legitimate extra-part
noise, so the pass bar is **exact partition agreement on the exported node
universe** — not a similarity tolerance. Re-extracted nodes outside that
universe are excluded by an explicit, **named** rule (empty for the golden
corpus), never silently dropped.

- **Disagreement** (a component vanished or was invented, an exported node
  dropped, the shared-node partition is not identical, or a differently-named
  ground/power merge) → `KEXPORT_ROUNDTRIP_DISAGREE` (Tier A) and a **nonzero
  exit**.
- **No board to compare** (the round-trip report carries
  `KEXPORT_TOOLCHAIN_UNAVAILABLE`) → the code is re-emitted, verdict
  `not_performed`, **exit 0**. It never reports agreement it did not measure.
- Missing `--l2` file or `--roundtrip` dir → exit 2.

It writes `<roundtrip_dir>/<stem>.differential.json`. The
`KEXPORT_ROUNDTRIP_DISAGREE` code is fixed by
`dev-docs/ContractProposalKicadExport.md §2` — see the
[KEXPORT codes](kexport-codes.md) index.

Flag surface (toolchain-free):

<!-- pythonpath: wyred-kicad -->
```console
$ python3 -m wyred_kicad.differential --help
# expect: --roundtrip
```

The verdict itself consumes a round-trip dir, so it is shown as a transcript
(captured on KiCad 10.0.4):

<!-- not-runnable: consumes a round-trip output dir that a live KiCad board build produces; exercised by wyred-kicad/tests/run_roundtrip_tests.py -->
```console
$ python3 -m wyred_kicad.differential --l2 intent_01_sensor_node.l2.json --roundtrip build/
wyred_kicad.differential: intent_01_sensor_node -> roundtrip AGREES (31 exported nodes, exact partition; overlap 1.000)
```
