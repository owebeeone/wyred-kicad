# wyred-kicad — boundary rules

- Depends on wyred-contract only (reads/writes contract artifacts + KiCad files). No engine or harness imports.
- Port source: /Users/owebeeone/limbo/elecscad/rl/harness/pcb_extract.py + kicad_adapter.py .
- KiCad-specific knowledge stays HERE — never leaks into wyred or wyred-contract.
