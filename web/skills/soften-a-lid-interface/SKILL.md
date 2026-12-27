---
name: soften-a-lid-interface
description: A mobile lid stuck shut on a rigid binder, or one that never closes: loosen the lid-base interface one dial at a time, by a polar substitution or by truncating the lid's far end.
triggers: ["lid", "mobile lid", "metastable lid", "lid closes", "lid opens", "lid stuck", "stuck shut", "always closed", "never closes", "locked shut", "too tight", "too loose", "hinge too tight", "soften", "loosen", "weaken the interface", "interface strength", "tune the interface", "truncate", "truncation series", "shorten the helix", "trim the lid", "hydrophobic to polar", "polar mutation", "buried hydrophobic", "unstick", "on-rate", "faster binding", "slow switching", "conformational equilibrium", "induced fit", "ligand bridges", "marginally stable domain", "one sided design", "attach a lid"]
uses_tools: [soften_interface, measure_interface, mutate_residue, crop_structure, strip_ligand, measure_structure, normal_modes, compare_states, stereochemistry, ensemble_check, predict_structure, record_note, load_skill]
evidence: ["Chang & Polizzi, bioRxiv preprint 10.64898/2026.08.03.742366 (read 26 Dec 2026): the Met93->Glu substitution and the 0/8/11/14-residue C-terminal truncation series of circularly-permuted d6.4", "docs/lid-softening-dial.md: what soften_interface measures, on which structures, and what is unvalidated", "tools/check_agent.mjs section 'soften_interface': calmodulin 1CLL's two lobes bury 0 A^2, ubiquitin's tail dials 1961 -> 443 A^2 over the paper's four rungs", "RCSB 9NZE (exatecan-bound EPIC, released): a C-terminal truncation of its last helix hits the ligand shell at 11 residues, which is the problem the preprint solved by circular permutation"]
min_hits: 1
---
THE IDEA, and why it is cheaper than two-state design: do not design two global folds. Start from a rigid, pre-organised binder and hang a marginally stable mobile domain -- a lid -- off one terminus. Design ONLY the closed state. Then tune the lid-base interface so the open state stays reachable. One state to design, one dial to turn.

WHAT YOU MAY CONCLUDE FROM THIS SKILL: an ORDER between variants of one design. Nothing here is a rate, a Kd, a ddG or evidence that anything switches. No tool in this build predicts kinetics; the work this comes from measured on-rates on a bench.

THE DIAL, free and instant
`soften_interface` with `file`, `segment` (the lid) and `base` (what it rests on). It returns, for the structure as it stands and for each truncation rung: buried surface area between the two, how much of it is apolar, contacts, and how many apolar side chains the base buries. Plus `softening_candidates`: the apolar side chains the base buries, biggest first, away from the ligand.

Read it in this order:
1. `series` rung 0. Buried area near zero means the two parts do not touch in this conformation -- stop, you are not measuring a lid on a base. A high apolar fraction is a tightly greased interface, which is what tends to make opening slow.
2. `series` rungs 8, 11, 14 (or whatever you passed as `truncate`). The `fraction_of_untruncated` column IS the dial. Two rungs with identical buried area means the cut has run past the end of the interface: those are not different variants, and a deeper cut buys nothing.
3. `softening_candidates`, then `mutate_residue` with `scan` at the top one. That ranks the 19 alternatives by rigid-model fit -- whether a polar side chain even places there -- before any GPU is paid for. The substitution itself is NOT modelled by either tool.

TWO DIALS, AND WHICH TO TURN FIRST
- **One polar substitution** at a buried or semi-buried apolar position in the lid-base interface. Cheapest, changes nothing about the fold, and it is the dial the source turned first.
- **Truncating the lid's far end**, a few residues at a time. Changes the amount of buried surface without touching the pocket -- IF the end you cut is away from the ligand. `soften_interface` refuses a rung that cuts into residues within `ligand_shell` of the ligand and names them. When it refuses, the fix is not `allow_cut_into_ligand_shell`: it is to move the terminus (circular permutation) or to cut from the other end, which is exactly what the source did. Re-run the dial on the permuted model.

NEVER
- Never report a buried area, a contact count or a candidate position as an on-rate, a Kd, a ddG, a stability or evidence of switching. Say "a geometric proxy, ranked" and say which rung.
- Never call the segment a lid because this tool measured it. It reads ONE conformation: it does not show the segment moves, and the open state is not measured at all.
- Never trust a truncation series run on a bare backbone. Every engine here returns poly-glycine; with no side chains the interface reads several hundred square angstroms looser than the threaded structure will. Sequence first.
- Never let the dial stand in for the apo population. `soften_interface` deletes atoms; it does not relax, and a truncated helix may simply unfold.
- Never carry a residue number across from the source. Its preprint calls the same mutant M93E in the text and M56E in the figure captions, and its designs are not deposited. Find the position in YOUR structure with `softening_candidates`.

WHAT TO RUN AFTER IT, in cost order
- `stereochemistry` with `interface` = the lid and the base, on the PREDICTED closed state: whether the softened interface left a buried polar unsatisfied.
- `measure_interface` on the same two parts for closest approach and the distance bands, which the dial does not report.
- `normal_modes` with `hinge`, to ask whether the lid is on a joint at all rather than merely touching.
- `strip_ligand` then `predict_structure` on the apo sequence, and `compare_states` or `ensemble_check` against the designed closed state, for any claim about the open state. Until one of those has run, the open state is an assumption.
- `record_note` the rung you chose and the number you chose it on, so the next session does not re-measure it.

CONTROLS WORTH THE MINUTE: run the dial on a deposited pair whose answer you know before you trust it on a design. Calmodulin (1CLL) chain A resi 1-75 against resi 82-146 must come back at zero buried area -- the extended dumbbell's lobes do not touch -- and a dial that reports an interface there is measuring its own input. `crop_structure` is NOT how to make the truncated variant to show somebody: the dial does it by deleting atoms internally and writes no file.

DETAIL: docs/lid-softening-dial.md for what was measured and what is unvalidated; `load_skill` bend-and-joint-check for the joint question, reading-switch-evidence for the two-state gates this skill does not replace.
