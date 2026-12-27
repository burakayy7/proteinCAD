---
name: relax-and-energy
description: Relax a structure or score it with OpenMM (`relax_structure`, `structure_energy`): what the numbers are not, what is always dropped, the ten-minute request, and that the hosted site's agent cannot run them.
triggers: ["relax", "relaxed", "minimize", "minimise", "minimization", "minimisation", "openmm", "single-point energy", "energy minim", "remove clashes", "remove the clashes", "fastrelax"]
uses_tools: [relax_structure, structure_energy, stereochemistry, fold_design, score_site, record_note, load_skill]
evidence: ["docs/relax.md", "simulations docs/status.md openmm.minimize and openmm.energy, 20 Dec 2026", "owner chat 2026-12-20 (the ten-minute request)"]
min_hits: 1
---
WHEN. Someone asks to relax, minimise or "get an energy for" a structure, or you want clashes and strain out of a design before measuring it. OpenMM runs in the sibling `simulations` repository on this computer's CPU; the browser agent on the hosted site cannot run either tool and says so. Do not put a contact or packing number in their place.

STEPS
1. `relax_structure` on a workspace file. Leave `restrain` at `heavy` (heavy atoms stay near where they started) unless the point is to let it move: `none` removes more strain and drifts more. `structure_energy` scores a file without moving it.
2. Read in this order: `judged` (pass, fail, incomplete; a fail still returns the file, with the failing check), `findings` (ions, ligands and waters are ALWAYS dropped, so a metal-site design is relaxed apo; say so), then `metrics.rmsd_after_minimization` and, for the relaxed copy, `stereochemistry` again.
3. The energy is OpenMM kJ/mol (kcal/mol beside it). It is NOT Rosetta's and is not a binding energy. Only a difference under identical `settings` and `engine` means anything; identical unrestrained runs differ by tens of kJ/mol (heavy-restrained: a few); a large drop from `energy_before` is mostly clash removal, not a better design. A small difference is "no evidence".
4. A relax is not evidence that a design folds or binds. Fold and site checks are `fold_design` and `score_site`.

GATES
- A run estimated over 10 minutes stops for the person to accept or reject. Do not shrink the input or drop chains to avoid asking: say what you wanted and let them decide. A "do not ask me" campaign does not approve these.
- `max_minutes` (1 to 60) is the time limit. A run stopped at the limit relaxed NOTHING: report that, never the unfinished file.
- Refused by name where the `simulations` repository is not installed: say so and stop; there is no stand-in.
