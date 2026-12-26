# `wyred_kicad.route` — connect a board and check it

Takes the three files of [`layout_write`](layout.md), adds tracks and vias to
`NAME.layout.json` with the Freerouting command-line program, writes the KiCad board again
from the three files, and lets KiCad check it.

```text
python3 -m wyred_kicad.route DIR/NAME --router PROGRAM [--seconds N] [--passes N]
python3 -m wyred_kicad.route DIR/NAME --check-only
```

| flag | meaning |
|---|---|
| `--router PROGRAM` | the Freerouting command-line program; existing tracks are replaced |
| `--check-only` | keep the tracks in the file; only write, fill and check the board |
| `--seconds N` | limit for the first routing pass; default 180 |
| `--passes N` | how often to remove what KiCad rejects and route again; default 3 |

Layers whose `use` is not `signal` get no tracks. A supply poured on both outer layers is
joined with vias. On a Mac the router runs without network access.

## Files

- **`NAME.layout.json`** — read, and rewritten with `--router`.
- **`NAME.kicad_pcb`**, **`NAME.kicad_pro`** — the finished board.
- **`NAME.check.json`** — KiCad's design rule report.

Exit 0: no errors and nothing unconnected. Exit 1: the board has faults, listed. Exit 2: it
could not run.
