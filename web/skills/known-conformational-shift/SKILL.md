---
name: known-conformational-shift
description: Two deposited states of one protein: find the other, pair by sequence, find the rigid parts, report the angle -- never as a trajectory.
triggers: ["conformational shift", "conformational change", "conformational states", "other state", "other conformation", "second state", "two conformations", "open and closed", "open state", "closed state", "apo and holo", "hinge motion", "domain motion", "domain movement", "which domain moves", "what moves", "hinge axis", "screw axis", "animate", "morph", "interpolate between", "adenylate kinase", "4ake", "1ank", "lid closes", "lid opens"]
uses_tools: [other_states, conformational_shift, shift_frame, open_structure, measure_structure, stereochemistry, structure_energy, compare_states, record_note]
evidence: ["docs/conformational-shift.md -- what the feature is and the four things it is not (no trajectory, no free energy, no order of events, no timescale)", "tools/check_known_shifts.mjs runs all 20 curated pairs through the pipeline; adenylate kinase 4AKE/1ANK is 214 residues paired at 100% identity, 3 domains, LID 54.53 deg, NMP 49.68 deg", "tools/check_agent.py (test_conformational_shift) and tools/check_agent.mjs: the round trip other_states -> conformational_shift -> shift_frame -> an existing tool, on both agents, with the refusals compared word for word", "NOT measured: no third, partially-shifted structure has been run through the path-accuracy test in this build, so the screw path is only shown to strain the chain less than the straight line -- not to pass nearer a real intermediate"]
min_hits: 1
---
WHEN: somebody has a real protein and wants to know what moves between two of its deposited states -- "show me how adenylate kinase closes", "what is the conformational change in 4AKE", "find the other state of this and animate it". NOT for two files of a design you built: that is `compare_states`, which pairs by residue number and wants you to name the core.

PROCEDURE

1. FIND THE SECOND STATE before anything else. `other_states` with the `pdb_id` you have. It answers twice: `curated` (a checked table of twenty two-state proteins -- what moves in one sentence, the chain to compare, a `hold_still`, and a published number where a source is named) and `same_sequence` (every RCSB entry of this sequence, each "state unknown until paired"). Read `answer`: it is written to be said out loud.
   - A curated row is the better partner. Use its `chain`.
   - A `same_sequence` row is a candidate and nothing more. Sequence identity says the same protein; it never says a different conformation. The entry that differs MOST once paired is the best candidate -- which you only learn in step 2.
   - "There is no other state deposited" is one of the answers. SAY IT and stop. Do not substitute a model, a prediction or a second copy of the same state.

2. MEASURE THE SHIFT. `conformational_shift` with `from` and `to` (workspace files or PDB ids -- it fetches and caches). Pass `chains` when a curated row names one, and always when the two states are two chains of ONE deposit (the catalytic subunits of F1-ATPase are chains D, E and F of 1BMF: without `chains` each chain pairs with itself and the answer is that nothing moves).

3. READ THE ANSWER IN THIS ORDER. Out of order it reads as a mechanism.
   - `paired.residues` and `paired.identity`. A pairing that caught almost nothing makes every number under it meaningless. `paired.copies_set_aside` names the crystallographic copies that were dropped: for 4AKE against 1ANK, comparing both copies gives 22.3 A of crystal packing instead of 7.2 A of hinge.
   - `domains`, each with its `ranges` and `fit_rmsd`. A domain whose own fit between the two states is poor changed SHAPE as well as position, and its single angle is that much of an approximation. Say the fit when you say the angle.
   - `motions`: `rotation` (degrees about that domain's own screw axis), `screw` (angstroms of slide along it -- near 0 is a pure hinge, large is a screw), `closure` (negative closes), `displacement`.
   - `hinges`: the residues between the parts. An EMPTY list is a legitimate answer -- two domains can abut directly along the chain -- not a missing result.
   - `warnings`, as written. Do not paraphrase them away.
   - `path.screw` against `path.linear`: the screw path's advantage is a difference of two measured numbers, and if the straight line wins the verdict says so.
   - ONE domain is a legitimate answer. It says the two states differ by a rigid-body placement or by nothing at all, and `other_states` may simply have offered you the same state twice.

4. ONLY IF A TOOL NEEDS A STRUCTURE: `shift_frame` at a fraction, which writes a file you can hand to `stereochemistry`, `structure_energy` or `measure_structure`. Ask for the fractions you need and no more -- each call rebuilds the pairing and the path.

5. A PERSON GETS THE SLIDER, NOT THE FILES. The viewer's Motion tab draws the same pair with a Play button. Say so when you report; the numbers are the evidence and the slider is the picture.

WHAT YOU MAY AND MAY NOT SAY. This is the part that gets it wrong.
- May: "the LID rotates 54.5 degrees about a hinge at A117 and A160-166 between 4AKE and 1ANK, and the core holds still to 1.4 A."
- May: "these are two measured structures; what is drawn between them is an interpolation."
- May NOT: "the protein passes through these conformations", "this is how it opens", "the LID closes first", "it takes nanoseconds", "the barrier is here". There is no trajectory in this, no free energy, no order of events and no timescale. A real transition may go round another way or through an intermediate neither endpoint shows, and nothing here would know.
- May NOT: read a clash or a strained bond in an intermediate frame as physical. An intermediate frame is a geometric construction; measuring it tells you about the construction. `quality_at_this_frame` is its cost as a construction and nothing else. Only fractions 0 and 1 are measured structures.
- May NOT: call a `same_sequence` entry "the other state" before it has been paired and superposed.

WHEN IT REFUSES
- "only one was named": `from` and `to` are both required, each a workspace file or a four-character PDB id.
- The sequence alignment is refused: the two entries are not the same protein at the identity asked for, or you named a chain that one of them does not have. Check `other_states` offered this partner before arguing with it.
- No rigid parts could be found: `conformational_shift` still reports what it worked out and why it stopped. Read `warnings` and say that, rather than retrying with different numbers until something comes back.

RECORD IT. `record_note` with the pair, the angles, the domain fits and the one sentence about what the picture is not. The next campaign reads that, and the caveat is the part that gets dropped first.
