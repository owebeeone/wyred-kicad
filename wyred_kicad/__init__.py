"""wyred_kicad — L2 -> KiCad netlist exporter, round-trip oracle, fab wrappers.

Boundary (wyred-kicad/CLAUDE.md): depends on wyred-contract *documents* only;
no engine/harness imports. KiCad-specific knowledge stays here. Cross-repo
composition is subprocess-only.

Modules:
  schema.py / normalize.py / kicad_adapter.py  -- PORTED (file copies with
      import-path adjustments) from wyred-harness/harness; used read-direction
      by the exporter tests. See tests/port_drift.py for the recorded deltas.
  schema_io.py  -- minimal, local, dict-based reader for the EMIT_CONTRACT L2
      shape (owns its own reader rather than importing harness code).
  netwrite.py   -- the deterministic KiCad s-expression netlist writer.
  export.py     -- the exporter + CLI (python3 -m wyred_kicad.export).
"""

__version__ = "0.1.0"
