# wyred-kicad — KiCad adapters: PCB extraction, netlist export, round-trip. First of the per-EDA-tool adapter repos.

## Board geometry

`python3 -m wyred_kicad.scene BOARD.kicad_pcb --out DIR` writes the outline, holes,
components, pads, measured heights, copper on every layer, lettering, solder mask and
their colours as `<name>.scene.json`, plus a detailed
`<name>.glb`. `roundtrip` writes the scene for every board it generates. `wyred-3d`
turns it into an AnchorSCAD model.

## Board layout

`python3 -m wyred_kicad.layout_read BOARD.kicad_pcb --out DIR` reads a finished board into
`NAME.board.json`, `NAME.layout.json` and `NAME.footprints.json`, which hold no KiCad terms.
It lists what it leaves out, and stops on content it does not know.
`python3 -m wyred_kicad.layout_write DIR/NAME --out DIR` writes `NAME.kicad_pcb` and
`NAME.kicad_pro` from those three files alone; the same input gives the same bytes.
`python3 -m wyred_kicad.route DIR/NAME --router PROGRAM` connects a board that has positions
but no tracks, and checks it. See `docs/route.md`.

`tests/run_layout_tests.py` (about 20 s) does the round trip on three real boards and
compares the results. The formats are drafts.
