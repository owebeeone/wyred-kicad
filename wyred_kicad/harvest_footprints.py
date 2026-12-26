"""Save each footprint embedded in a board as a library file.

Run by harvest.py under KiCad's bundled Python; imports pcbnew and stdlib only.
KiCad itself undoes the placement (side, rotation, position), because a board
stores pad angles and mirrored layers relative to the board.
"""

import os
import re
import sys

import pcbnew


def main(pcb, out_dir):
    board = pcbnew.LoadBoard(pcb)
    # pcbnew.FootprintSave() guesses the format from existing files and fails on
    # an empty library, so name the format.
    writer = pcbnew.PCB_IO_MGR.FindPlugin(pcbnew.PCB_IO_MGR.KICAD_SEXP)
    saved = {}
    for footprint in board.GetFootprints():
        lib_id = footprint.GetFPID()
        lib = str(lib_id.GetLibNickname()) or "board"
        name = str(lib_id.GetLibItemName())
        if (lib, name) in saved:
            continue
        saved[(lib, name)] = True
        if footprint.IsFlipped():
            footprint.Flip(footprint.GetPosition(),
                           pcbnew.FLIP_DIRECTION_TOP_BOTTOM)
        footprint.SetOrientationDegrees(0)
        footprint.SetPosition(pcbnew.VECTOR2I(0, 0))
        footprint.SetReference("REF**")
        footprint.SetValue(name)
        for pad in footprint.Pads():
            pad.SetNetCode(0)
        folder = os.path.join(
            out_dir, re.sub(r"[^A-Za-z0-9._-]", "_", lib) + ".pretty")
        os.makedirs(folder, exist_ok=True)
        writer.FootprintSave(folder, footprint)
    print("SAVED %d" % len(saved))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
