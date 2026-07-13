# `wyred_kicad.threed` — STEP model + raytraced renders

Thin, pure-stdlib wrappers around `kicad-cli pcb export step` and
`kicad-cli pcb render`. It composes the toolchain by subprocess only and gates
every flag on a live capability probe, so it adapts to the installed
`kicad-cli` rather than assuming one.

```text
python3 -m wyred_kicad.threed BOARD.kicad_pcb --out DIR
python3 -m wyred_kicad.threed --probe            # print capabilities JSON
```

## Flags

| flag | meaning |
|---|---|
| `pcb` (positional) | a `.kicad_pcb` board file (required unless `--probe`) |
| `--out DIR` | output directory for the STEP + renders (required unless `--probe`) |
| `--model-dir DIR` | a 3D-model dir the `*_3DMODEL_DIR` vars point at; repeat for several. Omit for the local `kicad-cli` default (non-hermetic) |
| `--views VIEWS` | comma-separated render presets (default `top,bottom,iso_front,iso_back`) |
| `--width WIDTH` | requested render canvas width (default 1600) |
| `--height HEIGHT` | requested render canvas height (default 900) |
| `--quality QUALITY` | render quality (default `basic`) |
| `--no-step` | skip STEP export |
| `--no-render` | skip renders |
| `--kicad-cli PATH` | explicit `kicad-cli` binary |
| `--probe` | print the probed capabilities as JSON and exit |

### Render presets

`--views` names come from a frozen table, so a preset name always means one
camera: **`top`**, **`bottom`**, **`iso_front`** (45° isometric,
`--rotate '-45,0,45' --perspective`), **`iso_back`** (azimuth flipped 180° to
the far corner). An unknown preset is an error.

## Capability gating

`--probe` parses `pcb export step --help` and `pcb render --help` into feature
sets; every wrapper gates its flags on them (`--include-*`, `--quality`,
`--width`/`--height`, `--background`, `--force` are applied only when the probe
advertises them). Below the documented floor — **KiCad ≥ 8** (`EXPORT.md §8`) —
the probe raises rather than guessing. Re-probe on every install; the flag set
is never assumed.

## Hermetic model resolution

`kicad-cli`'s `--define-var` does **not** expand the model-dir variables
(`${KICADx_3DMODEL_DIR}`, `${KISYS3DMOD}`); the *process environment* does. So
`--model-dir` sets every model-dir var in the environment to your dirs (e.g. a
klibs `view/3dmodels` tree for hermetic builds) — never `-D`. `${KIPRJMOD}` is
deliberately not provided: it is board-relative and shows up in the
confessed-missing list rather than being faked.

STEP export exits 0 while printing `File not found:` for every unresolved model
instance. The wrapper captures stdout+stderr, parses those lines into a
**confessed** missing-model list, and writes it into the sidecar — a non-zero
exit or an absent output file is a hard failure, but an unresolved model is
confessed, never silently passed.

## Determinism

STEP is **not** byte-stable (its `FILE_NAME` header embeds the output basename
and a wall-clock timestamp, and OpenCASCADE re-assigns entity numbers per run),
and while renders were byte-identical back-to-back on the probe machine, no
output hash is ever promoted to a golden. Determinism is **measured and
recorded** in the sidecars, never asserted. `kicad-cli`/OpenCASCADE also
occasionally aborts with a signal under load; a signal-killed run is retried a
couple of times, while a determinate non-zero exit is a real error and
hard-fails.

## Outputs

- **`<board>.step`** + **`<board>.step.meta.json`** — the model and its
  provenance sidecar (argv, env overrides, applied/unsupported flags, sha256 +
  size, confessed-missing list, the determinism note).
- **`<board>__<view>.png`** + **`<png>.meta.json`** per view — each render and
  its sidecar (requested vs measured dims — `kicad-cli` auto-crops to the
  board's bounding box, so the actual PNG is a little smaller than requested).

!!! warning "Read-only corpus boards"
    `kicad-cli` writes a `<board>.kicad_prl` next to its input, so a caller
    exporting a read-only board must pass a **writable copy**.

## Exit status

Unlike `export`/`roundtrip`/`fab`, `threed` does **not** loud-degrade to exit 0
when the toolchain is missing — there is no netlist-level fallback for a 3D
render, so it hard-fails:

| situation | exit |
|---|---|
| `kicad-cli` unavailable, or below the KiCad ≥ 8 floor | **2** |
| board not found, or a `kicad-cli` stage fails | **1** |
| success (`--probe`, or STEP + renders written) | **0** |

`--probe` and `--kicad-cli` honor the `KICAD_CLI` environment override when
locating the binary.

## Examples

Flag surface (toolchain-free — argparse handles `--help` before any probe):

<!-- pythonpath: wyred-kicad -->
```console
$ python3 -m wyred_kicad.threed --help
# expect: --probe
# expect: --model-dir
```

`--probe`, STEP export, and renders all need a live `kicad-cli ≥ 8` and produce
environment-dependent (STEP: non-deterministic) output, so they are shown as
transcripts (captured on KiCad 10.0.4) and exercised by
`tests/run_threed_tests.py`:

<!-- not-runnable: --probe needs a live kicad-cli >= 8 and prints install-specific flag sets; exercised by wyred-kicad/tests/run_threed_tests.py -->
```console
$ python3 -m wyred_kicad.threed --probe
{
  "cli": "/opt/homebrew/bin/kicad-cli",
  "render_flags": ["--background", "--perspective", "--quality", "--rotate", "--side", "--width", …],
  "step_flags": ["--force", "--include-pads", "--include-tracks", "--subst-models", …],
  "version": [10, 0, 4],
  "version_str": "10.0.4"
}
```

<!-- not-runnable: STEP export + render need a live kicad-cli >= 8; STEP output is non-deterministic and renders are environment-dependent; exercised by wyred-kicad/tests/run_threed_tests.py -->
```console
$ python3 -m wyred_kicad.threed build/intent_01_sensor_node.kicad_pcb --out 3d/ --views top
STEP  /…/3d/intent_01_sensor_node.step  (83885 bytes, 0 missing model(s) confessed)
PNG   /…/3d/intent_01_sensor_node__top.png  (11098 bytes, 1568x872)
```
