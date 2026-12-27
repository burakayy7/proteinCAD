---
name: fastdesign
description: Rosetta FastDesign on a CPU: which positions to design, what to hold in place, and what the REU number is not evidence of.
triggers: ["fastdesign", "fast design", "rosetta", "pyrosetta", "ref2015", "reu", "rosetta energy units", "repack", "repacking", "redesign the side chains", "redesign these residues", "design the interface residues", "energy function", "score the design", "rosetta score", "pack the core", "rotamer", "rotamers", "hold the base still", "coordinate constraint", "coordinate constraints", "keep the backbone where it is"]
uses_tools: [fastdesign, segment_stability, soften_interface, predict_structure, stereochemistry, submit_design, fold_design, record_note]
evidence: ["docs/rosetta-fastdesign.md: 18 timed runs on 1UBQ, 1CRN and 1CLL, 26 Dec 2026, one MacBook Air CPU -- the estimate, the burial finding and the constraint measurements all come from there", "tools/check_rosetta_design.py: 112 checks without PyRosetta; with --run a real FastDesign on 1UBQ, including the control where the held-residue logic is broken on purpose and the check fails", "measured on ubiquitin, 26 Dec 2026: 16 designable positions with residues 1-60 constrained moved 0.135 A, the same run unconstrained moved 2.494 A", "measured, same day: the total score lands between -251 and -301 REU whether 3 positions or all 76 are designed"]
min_hits: 1
---
WHEN: you have a structure, you want DIFFERENT AMINO ACIDS at named positions, and the structure is already the shape you want. It runs on this computer's CPU in minutes and costs no GPU. It is not a backbone generator (`submit_design`) and not a sequence designer for a whole chain (`fold_design`, which is MPNN on a GPU and is what you want for a fresh backbone).

WHAT IT CANNOT TELL YOU, and this is the whole of the reading:
- **The score drop is the relax, not the design.** Ubiquitin lands between -251 and -301 REU whether 3 positions are designed or all 76. Repacking the side chains and minimising does that on its own. So NEVER report `score_delta` as evidence that a design is good, and never rank two designs by it unless they were designed from the same input with the same sets, the same cycles and the same build (`comparable_when` says so in the reply).
- ref2015 is a score in Rosetta Energy Units: not a free energy, not a Kd, not a ddG, not a binding energy.
- Nothing here predicts switching, opening or kinetics. Only the state you handed it is designed.
- The sequence is unvalidated until something folds it. `predict_structure` on the designed file is the next step (`stereochemistry` reads its geometry), and until one of them has run say "designed, not validated".

HOW TO CALL IT
1. Name `designable` narrowly. Cost goes up with the square of the count, and faster still for BURIED positions: six surface positions on ubiquitin took 28 s, the same six plus four core positions took 190. The reply's `buried_designable` says which of yours Rosetta reads as buried.
2. Put the region you want untouched in `held`. That holds identity and side-chain torsions -- `fixed_max_chi_change` is 0.0 degrees when it worked -- and NOT coordinates.
3. If the requirement is that a region stays WHERE IT IS, use `coordinate_constrain` as well. Measured on ubiquitin: 0.135 A against 2.494 A for the same design unconstrained. Read `rmsd_constrained` in the reply rather than assuming it held.
4. Read `findings` before anything else. Waters are always dropped, and a ligand Rosetta has no residue type for is dropped too -- a metal site redesigned apo will choose residues that do not bind the metal.
5. `estimate_ratio` is the estimate over the real wall time. It is 1.0 to 3.9 on everything measured, always generous; a ratio far outside that means your run was not like the ones it was fitted to.

THE LID CASE this was written for: a rigid pre-organised base in `held` plus `coordinate_constrain`, and the mobile segment in `designable`. Only the CLOSED state is designed. That is a design, not a switch: `segment_stability` says whether the lid is marginally stable, `soften_interface` dials the interface, and neither this tool nor those is evidence that anything opens.

REFUSALS you may hit, and what they mean: no PyRosetta installed (it names the one install command -- ask the person, do not work around it, and do not stand anything in for the design); over 15 estimated minutes (show the person the estimate, then pass `accept_long`; they are asked as well); a position that is not in the file (the numbering is the FILE's, never Rosetta's pose numbering). In a browser it is refused outright and nothing on the page substitutes for it.

THE HONEST SENTENCE: "FastDesign changed <n> of <m> designable positions in <file> (<list>), with <k> residues held and <r> constrained; the total went from <a> to <b> REU in <t> s. That drop is mostly the repack, ref2015 is not a free energy, and the sequence has not been folded or tested." Log it with `record_note`.
