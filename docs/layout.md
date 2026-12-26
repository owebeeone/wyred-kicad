# `wyred_kicad.layout_read` and `wyred_kicad.layout_write` — board layout as plain files

`layout_read` takes a finished KiCad board apart into three files that hold no KiCad terms.
`layout_write` makes a KiCad board from those three files alone, so the same files can also
come from a placer or a router instead of an existing board.

```text
python3 -m wyred_kicad.layout_read BOARD.kicad_pcb --out DIR [--allow-loss]
python3 -m wyred_kicad.layout_write DIR/NAME --out DIR [--no-fill]
```

| flag | tool | meaning |
|---|---|---|
| `--out DIR` | both | output directory; required |
| `--allow-loss` | `layout_read` | write the files even when unknown content is left out |
| `--no-fill` | `layout_write` | leave the copper areas empty |

## Files

- **`NAME.board.json`**, **`NAME.layout.json`**, **`NAME.footprints.json`** — written by
  `layout_read`, read by `layout_write`. The formats are drafts and are not yet part of
  `wyred-contract`.
- **`NAME.kicad_pcb`**, **`NAME.kicad_pro`** — written by `layout_write`. The same input
  gives the same bytes.

`layout_read` lists what it leaves out, and stops on content it does not know unless
`--allow-loss` is given.

Tests: `tests/run_layout_tests.py` (about 20 s) reads and rewrites three real boards and
compares the results.
