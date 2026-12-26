# `wyred_kicad.route` — connect a board and check it

Takes the three files of [`layout_write`](layout.md), adds tracks and vias to
`NAME.layout.json` with the Freerouting command-line program, writes the KiCad board again
from the three files, and lets KiCad check it.

```text
python3 -m wyred_kicad.route DIR/NAME --router PROGRAM [--seconds N] [--passes N]
python3 -m wyred_kicad.route DIR/NAME --check-only
python3 -m wyred_kicad.route DIR/NAME --check-settings
```

| flag | meaning |
|---|---|
| `--router PROGRAM` | the Freerouting command-line program; existing tracks are replaced |
| `--check-only` | keep the tracks in the file; only write, fill and check the board |
| `--check-settings` | only see whether `NAME.board.json` loosens a check that it may not |
| `--seconds N` | limit for the first routing pass; default 180 |
| `--passes N` | how often at most to remove what KiCad rejects and route again; default 3 |

Freerouting is a separate program: <https://github.com/freerouting/freerouting>. On a Mac it
runs without network access.

- Layers whose `use` is not `signal` get no tracks.
- Vias marked `fixed` were put there by the board's source, and stay.
- A supply poured on both outer layers is joined with vias, by the board's own limits. An added
  via that KiCad still rejects is taken out again.
- A piece the router drew too thin is widened as far as there is room.

## What counts as a fault

KiCad's errors, unconnected pins, and tracks thinner than their class asks. KiCad compares
widths only with the factory's limit, so this step compares them itself. A class may allow a
`neck`, a shorter and thinner piece; those are listed, not counted.

Checks for open connections, shorts and factory limits cannot be turned off. For any other check
that is off, the result shows how many cases it hides, and the reason if the board gives one.

## Files

- **`NAME.layout.json`** — read, and rewritten with `--router`.
- **`NAME.kicad_pcb`**, **`NAME.kicad_pro`** — the finished board.
- **`NAME.check.json`** — KiCad's design rule report. Its `wyred` entry adds thin tracks, allowed
  necks, hidden checks, and the SHA-256 of the board file it is about.
- **`NAME.router.log`** — what the router said, if it gave no result.

## Exit codes

| code | meaning |
|---|---|
| 0 | no faults |
| 1 | the board has faults, listed |
| 2 | it could not run. No board or report is left, not even an earlier one |

With exit 2 the message has a code: `ROUTE_FILES` (missing or damaged input), `ROUTE_TOOL`
(KiCad), `ROUTE_ROUTER`, `ROUTE_TIMEOUT` or `ROUTE_CHECKS` (a check that may not be loosened, or
that KiCad does not have). Input that has the right form but makes no sense, such as an unknown
layer, is reported in plain words.

Whatever this step starts is ended with it, also after a time-out.

Tests: `python3 tests/run_route_tests.py`. They use stand-ins for the router, never the real one.
