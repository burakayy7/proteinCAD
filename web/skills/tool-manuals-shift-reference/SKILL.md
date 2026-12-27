---
name: tool-manuals-shift-reference
description: The long form of the tool descriptions for other_states, conformational_shift and shift_frame, word for word as they stood on 24 Dec 2026, the day they were written, and for segment_stability as it stood on 27 Dec 2026.
listed: false
uses_tools: [conformational_shift, other_states, segment_stability, shift_frame]
evidence: ["proteincad/agent_tools.py as it stood on 24 Dec 2026 (moved here, not rewritten)", "docs/conformational-shift.md -- what the feature is and the four things it is not"]
---
TOOL: other_states

The other deposited state of a protein, if there is one. Free, no GPU.
Give `pdb_id` (the entry you have, e.g. 4AKE) or `file` (a workspace structure,
whose longest protein chain is the sequence searched). Two answers.

`curated`: twenty proteins whose two states are textbook, each checked against
the deposited titles and the literature. A row carries what moves in one
sentence, the chain to compare (pass it as `chains`: two states are sometimes
two chains of ONE deposit), a `hold_still`, and a published number only where a
source is named. Not being in the table says nothing about the protein -- it is
a short list, not a survey.

`same_sequence`: every RCSB entry of this sequence, each labelled "same
sequence, state unknown until paired". That is the whole truth of it: identity
says the same protein and never a different conformation. Only pairing and
superposing says which, and the entry that differs MOST is the best candidate.
`search: false` answers from the table alone and reaches no network.

"There is no other state deposited" is one of the answers, it is in `answer` as
a sentence, and saying it is the job: an empty list reported as silence is the
failure here. Nothing here is a conformational change -- no angle, no domains,
no path. Those are `conformational_shift`. Playbook
`known-conformational-shift`.

TOOL: conformational_shift

What moved between two DEPOSITED states of one protein: the rigid parts,
the hinge, the axis and the angle. Free, no GPU. `from` and `to` are workspace
files or PDB ids; `other_states` finds the second one.

Use this and NOT `compare_states` whenever the two states are real deposits.
`compare_states` is for two files of a DESIGN whose core you can name: it pairs
by chain and residue number and wants `hold_still`. Two PDB entries of one
protein rarely agree on numbering -- an offset, a missing loop, a tag -- so
pairing them by number pairs almost nothing and reports a tiny motion, which
reads as "it barely moves" rather than as "these were never compared". Here
pairing is by SEQUENCE, the crystallographic copies are collapsed (4AKE against
1ANK is 7.2 A of hinge over one copy and 22.3 A of crystal packing over both),
and the rigid parts are FOUND rather than given.

Read `paired.residues` first -- a pairing that caught almost nothing makes every
number below meaningless -- then each domain's `fit_rmsd` (a domain that does
not fit itself changed shape as well as position, so its angle is that much of
an approximation), then `warnings` as written. ONE domain is a legitimate answer
and says the two states differ by a rigid-body placement or not at all; an empty
`hinges` is legitimate too, because domains can abut directly. `path` costs both
the screw path and the straight line, so the better one is a difference of two
numbers.

WHAT IT DOES NOT PROVE: this is an interpolation between two measured endpoints.
Report "the LID rotates 54.5 degrees between these two deposits". Do NOT report
that the protein passes through these conformations, that this is how it opens,
in what order anything happens, or how long it takes -- no trajectory, no free
energy, no barrier, no timescale, and a real transition may go round another way
or through an intermediate neither endpoint shows. An angle between two deposits
is never a stroke, a step or a rate.

The viewer draws the same pair as a slider (Motion tab): give a person that.
`shift_frame` writes one frame as a file. Playbook `known-conformational-shift`.

TOOL: shift_frame

Write one intermediate frame of the path between two states to the
workspace as a structure file, so a conformational shift is composable rather
than a picture: the file goes to `stereochemistry`, `structure_energy`,
`measure_structure` or anything else that takes a structure. Free, no GPU.
`conformational_shift`'s arguments plus `fraction`.

AN INTERMEDIATE FRAME IS A GEOMETRIC CONSTRUCTION, SO MEASURING IT TELLS YOU
ABOUT THE CONSTRUCTION AND NOT ABOUT THE PROTEIN. A clash or a strained bond at
fraction 0.5 is a property of the interpolation between two crystal structures:
not an energy barrier, no claim that any protein has this shape, and never
evidence about the transition. Only fractions 0 and 1 are measured structures,
and those two are the ones worth scoring. Anything that was not compared -- a
crystallographic copy set aside, a ligand, the waters -- rides rigidly with the
part that holds still, so it is in the file and it is not a result.

`quality_at_this_frame` is this frame's own cost: how far the worst consecutive
Calpha pair and the worst peptide C-N sit from the lengths they have in both
crystal structures, and how many heavy-atom pairs clash here and in neither
endpoint. Each call rebuilds the pairing and the path, so ask for the fractions
you need and no more; a person should be given the slider, not a stack of files.
Playbook `known-conformational-shift`.

TOOL: segment_stability

Which stretch of a chain gives way first: dG_open per residue in kcal/mol, from a COREX-style partial-unfolding ensemble and a contact model (`web/src/core/opening.js`; dG_open is what hydrogen-deuterium exchange reports, RT ln(protection factor)). Free, no GPU, seconds -- 3 s for a 214-residue chain, 12 s for a 1000-residue one. THE LID TOOL: on adenylate kinase `soft_segments` over the whole chain found the mobile LID unaided in both the open and the closed state, and the LID's folding units were the cheapest in the molecule to open on their own (12.2 and 16.1, against 30-49 kcal/mol for the core helices).

TRUST THE RANKING, NOT THE VALUE -- the reply carries the model's own sentence about this in `caveat`, and it belongs in any report that quotes a number from here. `segment` (a selection -- the lid) adds `attached`: dG_open averaged over those residues WITH THE REST OF THE CHAIN PRESENT, the folding units it covers with `open_alone` and each one's rank in the chain, and whether it sits on or below the global plateau. Below the plateau is this model saying that part opens locally rather than through global unfolding, which is what a marginally stable lid looks like; on the plateau is what a core element looks like.

WHAT IT IS NOT, and `not_computed` in the reply says it again. No lid stability: running the ensemble over a segment's residues ALONE is the obvious move and it is wrong -- measured here on adenylate kinase's LID cropped out, it returns a negative global_dG with native_fraction 0.000, the model saying it does not hold the piece folded at all -- so this tool never runs it and never reports one, and it refuses any structure whose folded state fails that check. No open/closed population, no Kd, no rate, no barrier: for those the honest surrogates are `normal_modes` `open_cost` and `open_overlap`, which are gamma*A^2 with gamma unset and therefore ratios within one structure. No ligand term: protein heavy atoms only, so a closed lid gets no credit for burying its ligand and two states holding different ligands are NOT comparable on these numbers. The open microstate is "this unit has come apart and is solvated as a peptide", never "the lid swung away while staying folded".

DO NOT USE IT on a bare backbone from a design engine (poly-glycine has no side chains, so there is no buried surface to weigh; a run whose `residual` says the truncation failed is refused outright), to rank two designs by absolute kcal/mol, or as evidence that something switches (that is `switch_evidence`). It is a protein model: no nucleic acid, no ligand, no membrane. The ensemble sees ONLY the residues it is given, so name every chain packed against the lid in `chain` or that chain is scored as if it were alone -- the contact model does see them, and disagreement between the two is worth reading. A segment that does NOT come out soft has not been shown to be rigid: on adenylate kinase this finds the LID and misses the NMP domain, which is also mobile. Playbook `segment-stability`.
