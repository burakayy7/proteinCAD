---
name: ion-gated-hinge-two-state
description: One chain held closed by an ion bridging its lobes and open without it (Ca/Zn-gated hinge, any two-state switch): backbone round the ion, a SAMPLED second state, one sequence, the gates in the order that cannot fool you.
triggers: ["ion gated", "calcium gated", "zinc gated", "ca gated", "zn gated", "gated hinge", "calcium hinge", "zinc hinge", "two state", "apo holo", "apo and holo", "apo", "holo", "conformational switch", "second state", "closes around", "clamps shut", "clamp shut", "snaps shut", "closes when", "closes on", "locks shut", "domain closure", "ion triggered", "triggered by an ion", "triggered by a metal", "metal dependent", "ion dependent", "metal switch", "ion switch", "calcium sensor", "zinc sensor", "tweezer"]
uses_tools: [gpu_status, build_spec, rfd3_guide, design_catalogue, submit_design, place_ion, metal_site, strip_ligand, crop_structure, measure_structure, normal_modes, compare_states, fold_design, predict_structure, switch_evidence, stereochemistry, coupling_plan, load_skill, record_note]
evidence: ["owner chat 2026-11-29", "owner chat 2026-11-30", "owner chat 2026-12-02", "docs/prompting-bob.md 3.3-3.6", "campaigns/rotary-motor brief", "docs/status.md ion-gated sections", "RCSB 1CLL (Ca-bound X-ray) and 1CFD (Ca-free NMR): a natural apo/holo pair of one chain"]
min_hits: 1
---
THE IDEA: the ion is a staple, not a trigger. Donors from BOTH lobes hold it; take it out and nothing holds the lobes. So you need a site that spans the hinge, a second state a model produced, and one sequence that reaches both.

DONE MEANS, read off a model's output, never off what you pinned or typed:
1. Site: `metal_site` `across` = one lobe, on the PREDICTED closed state. Read `across_split` before the sum: donors all on one side staple nothing (calcium band 1.7-2.3 A). Pinned donors make the distances your input.
2. Switch: `switch_evidence` `sc_rmsd_switch` is the WORSE state's number (over 5 A is not evidence; the goal's bar wins, else name yours and why), and `selects_expected` holds for each condition.
3. A decoy fails (site mutated out, scrambled, or states swapped). A screen never shown to reject anything is not a screen.
4. The open state was sampled: `compare_states` `moving_part.fit_rmsd` near zero means a lobe was carried, not changed.
Then say "geometry right, one sequence reaches both states, coupling unmeasured, no bench run". Binding and motion passing apart are two findings; no affinity exists here.

FREE FIRST
- `build_spec` every GPU stage and quote `model_input.document`. `gpu_status`: read `ligandmpnn_status.state`, not `absent`.
- Controls, read-only, never as input. Calmodulin 1CLL: `strip_ligand` its calcium, `place_ion` back with `at`; `metal_site` should read coordination 6, sum about 2.2. Calmodulin Ca-free (1CFD) with 1CLL is a natural apo/holo pair of one chain: if the predictor cannot separate it, a design's miss says nothing about the design. A gate the control fails is a label, not a door.
- Hit rate: expected passes = designs x product of stage rates (zinc stage 11/52 x 2/52 x 3/52, about 1 in 2,100). Under one, or 0 of 16 on the backbone gate (`insertion_rmsd` 1 A or less, both sides in `across_split`, lobe test), change route now: fewer pinned donors, then `load_skill` build-by-construction. 16 is untested and the goal's number wins; under about 15 designs, 0 does not mean dead.

DEFAULT ROUTE: a first suggestion. Change it the moment it fails, and say what and why in one line.
- Backbone: `rfd3_guide` recipe "an ion and its donors"; `submit_design` engine rfdiffusion3, mode `enzyme` (`motif` when spacing is the point), the ion as `ligand`, `fixedAtoms` on 3-4 donors spanning both lobes (seven pinned gave `insertion_rmsd` 1.63-2.64 A), 200 steps. Never mode `ligand`: it sends no protein and refuses a donor atom. `insertion_rmsd` over 1 A means the site was not built.
- No ion in the file: `place_ion` with `at` = the coordinating ATOMS ("(resi 20,22,24 and name OD1) or ..."), never a typed `position`.
- Second state: `measure_structure` `split`/`against` first (lobe centres further apart than 0.9 x the two radii). Then `submit_design` mode `partial` on the closed, ion-free file, `partialT` stepped from about 3 to 12 (units differ by engine: `design_catalogue`), several designs per value; keep the member most unlike the reference whose lobes still match themselves (`compare_states`, `hold_still` per lobe). To aim it (RFdiffusion only, never run, an old image rejects it: drop the branch): `group_rotation`, origin and axis from ONE `normal_modes` `hinge` mode's `turn`, plus `group_distance`, `guideScale` 2.
- One sequence: `fold_design` `states` [closed with ion, open without], `sequencer` ligandmpnn, no weights. `not_published`: do not retry; use proteinmpnn with a negative `weight` on the open state and say it cannot see the ion. A weight is an objective, not a preference: read `preference.realized` and `verdict`, never `margin`.
- Predict: `predict_structure` with the ion and without, several `samples` each (Boltz-1 has no templates: a miss on both proves nothing). Apo copies by `strip_ligand`, not `crop_structure`. Fold the best three after the first job; backbone screens label the table, they are not doors.
- Then `switch_evidence` (`states`, `predictions` with `condition` and `expect`, `decoys`, `hold_still`), `stereochemistry` on the predicted closed state (`interface` = the two lobes; `side_chains` first), `coupling_plan` (`r0`, `reach`, `kd_tolerance_fold` come from the goal, never invented; absent, name them as missing).

NEVER: type a rotation as the open state (all six failed `architecture`; `fold_design` refuses it) · quote Ca-O distances you pinned · gate before you sequence (15 jobs, no sequence).

STOP when the change is another ion or engine, a dropped gate, or spend past budget: the person's. When every gate fails, hand over the FASTA, full-atom model, bare backbone, pivot and lobe residues, one table of every candidate with n and each stage's rate (zero too), files named for what failed; `record_note` each dead end.

DETAIL: `load_skill` two-state-sequence-design (weights, sampling the second state), ion-site-tools, reading-switch-evidence, bend-and-joint-check, sequence-and-site-checks, choose-the-engine. Long form: ion-gated-hinge-two-state-reference.
