---
name: latch-key-switch
description: A switch that does not turn (LOCKR: core, caged latch helix, key peptide): selections not chains, the order of checks, showing the motion, and the free-energy comparison you must say you could not settle.
triggers: ["lockr", "latch", "key peptide", "caged helix", "latch and key", "switch not a motor", "cage and key", "compare states", "two states viewer", "show the motion", "hides a peptide", "caged", "key is added", "latch helix", "opens when a peptide binds"]
uses_tools: [measure_interface, normal_modes, site_competition, fold_design, switch_evidence, compare_states, landscape_backends, load_skill]
evidence: ["web/agent-instructions.md as it stood on 19 Dec 2026 (distilled, long form in the reference)", "docs/status.md site_competition", "docs/status.md compare_states"]
min_hits: 1
---
WHEN: the mechanism is a competition, not a motion. A rigid helical core, a weakly bound LATCH helix caged against it, a short KEY peptide that binds the same groove slightly harder and throws the latch off. All-helical, one chain of 100-130 residues plus a peptide, no symmetry.

THE LATCH IS NOT A CHAIN. It is a stretch of the same chain as its core, so name it with a SELECTION, never a chain id: `measure_interface`, `normal_modes` and `site_competition` take `chain A and resi 100-130`. Both sides from one chain: `skipped_adjacent` says how many residue pairs either side of the cut were ignored (the peptide bond latch-to-core is 1.3 A and is not packing).

ORDER
1. Is the latch caged: `measure_interface`, latch against core. On a bare backbone pass `cutoff: 8` (two helices pack about 10 A apart; with no side chains the closest Ca pair is 5 to 6, so the default finds NOTHING).
2. Can the latch move: `normal_modes` with `moving` = the latch. `open_cost` is what lifting it straight off takes (needs no axis); `open_overlap` says whether the structure's own softest motions are that motion. A latch the model cannot move is not a latch.
3. Does the key compete: `site_competition`. `groove_overlap` is the decisive number and the one to lead with, because it can be settled here: if the key touches less than about a third of the core surface the latch sits on, they are not competing for one site and NO affinity tuning will make it switch: a redesign of the key, known before a GPU runs.
4. One sequence, both states: `fold_design` with several states ties position i of each to position i of the others. A sequence designed against the closed state alone is arbitrary in the open one: the quiet way a mechanism stops being a mechanism.
5. Did that sequence reach both: `switch_evidence` on predictions of it under each condition. The number is the WORSE state's; a decoy goes with it (see `ion-gated-hinge-two-state`, `reading-switch-evidence`). This is the gate; everything above is preparation.

SHOWING THE MOTION: you cannot see a picture; the person can, and for a mechanism the picture is most of what they want.
- `compare_states` gives numbers: which residues moved, how far, the share under 1 A, whether the part you said holds still does. Give `hold_still` (the core, for a latch): without it the states are superposed on everything and a designed open state comes back in the model's own frame, so the offset hides the change. "The latch moves 14 A and the core 0.3" is a mechanism; "everything moves 6 A" is two models never compared.
- Read `unpaired` FIRST. Two states numbered differently pair almost nothing and report a small motion, which reads "it barely moves" instead of "never compared": that failure otherwise reaches your report as a finding.
- The picture: the viewer's Motion tab, third landscape, **Two states**: load both states, name the part that holds still, press Pair them, drag the slider. Say so in the report, with both files named.
- Caveat: the in-between frames are a straight-line interpolation, not a pathway. `strain_at_midpoint` = how far the worst backbone bond departs from 3.8 A halfway along (about 1 A for a large hinge). The ends are real structures; the middle is a cartoon; nothing here predicts the route.

WHAT YOU CANNOT SETTLE, AND MUST SAY
- The switch turns on a free-energy comparison (key binds the core slightly tighter than the latch). Not computable here; the reply says so in `not_computed` every time: carry it into the report.
- No energy function unless PyRosetta is installed (local, non-commercial licence): `landscape_backends` says whether. Contacts and buried area are geometry: they say what packs, and across two interfaces of different chemistry they do not say which binds tighter.
- Even with an energy function it is not ddG against ddG: the latch is TETHERED by a loop and the key is free, so the latch competes at a high effective concentration the key must beat on top of any affinity difference. That term belongs to the linker, is not in the coordinates, and ignoring it flatters the design in the direction you would most like to believe.
- So the honest report: latch caged (numbers), can open (numbers), key competes for the same groove (number); whether it binds hard enough to win is the experiment, or PyRosetta locally with the tether argued separately. Never hand over "it will switch" on a contact count.

LONG FORM: `load_skill` latch-key-switch-reference is the full text this was cut from.
