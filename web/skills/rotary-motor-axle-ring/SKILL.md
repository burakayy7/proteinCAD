---
name: rotary-motor-axle-ring
description: A rotary motor is a ring of n copies on an axle, not a binder: size every run so it finishes, build axle, subunit and ring in steps, tie the sequence, read the landscape by period and barrier. Long form also covers density maps, membranes.
triggers: ["rotary", "protein motor", "molecular motor", "rotor", "axle", "stator", "c ring", "c4 rotor", "flagellar", "courbet", "make ring", "ring of copies", "ring around an axle", "turbine", "rotates", "rotating", "rotation around", "central rod", "ring of identical", "rotor and stator", "turns on an axle"]
uses_tools: [open_map, current_scene, build_spec, submit_design, wait_for, cancel_job, assemble_complex, make_ring, symmetry_axis, pore_profile, measure_interface, assembly_axis, find_placement, merge_structures, fold_design, landscape_backends, scan_landscape, scan_status, make_backbone, save_result, record_note, load_skill]
evidence: ["owner chat 2026-10-16", "owner chat 2026-10-18", "docs/prompting-bob.md 3.1 and 3.7", "benchmarks/REPORT.md", "campaigns/rotary-motor brief", "web/agent-instructions.md SIZE and MEASURING A RING"]
min_hits: 1
---
WHEN: the goal is a rotor turning on an axle (C-ring, flagellar-style rotor and stator). One chain against another is a binder, however good its metrics (15 Oct).

STEPS
1. SIZE FIRST: a run that cannot finish returns nothing, the common failure. Cost goes as the square of total residues; symmetry saves nothing. Measured: 720 residues ~25 s a step (~20 min a design at 50 steps), 480 ~11 s. Take per-chain length from `open_map` (`holds.residues` / subunits; `current_scene` names a map on screen), not by eye. Start at 40-60 residues a subunit for C10, `steps` 25 to explore. One design a job while a design takes ~10 min or more (one deadline per job); several for small parts. `build_spec` refuses over-limit jobs; if `wait_for` shows `projected_total` past the limit, `cancel_job` and resubmit smaller at once.
2. Parts, stepwise, never one shot, every one from a real runner: axle (`submit_design`), then the rotor subunit against it (mode `binder`, `assemble_complex`), then `make_ring` `repeat` the subunit, `keep` the axle, `copies` n tried in turn (3, 4, 5...). Keep the largest that fits: the reply says whether copies overlap. Or mode `symmetry` (fixed length divisible by n; `build_spec` refuses its two usual mistakes), or RFdiffusion3 `rotor` (length is ONE subunit; check `axis.from` in `build_spec`; run on a Mac only, never on CUDA).
3. Measure before any scan, free: `symmetry_axis` on the ring (`fold` = n, `measured` true, `axis_spread` near 0; fold 0 is no ring); `pore_profile` (`open_diameter` against the axle, ~10-20 A; 5 A is a closed barrel; bare backbone is an upper bound); `measure_interface` between neighbours; `assembly_axis` on the whole (`rotor_fold` 3 or more, `axis_measured` true; `landscape: "opening"` means no rotor yet).
4. Place with the criterion IN the sweep: `find_placement` `move`, `radius`, `turn`, `rise` (`rise` for anything that must sit at a height), `require` [{between, and, `max_distance` | `min_distance` | `min_contacts`}]. On the C4 rotor the best-packing arrangement FAILED the A10 criterion; measuring `top` rows by hand cost three rounds (1 Dec). `best_clear` null: widen `radius` or add `rise`. None pass: read `required[].across_the_sweep`. `top` rows within a few per cent: packing is not deciding. Parts from separate runs go into one file with `merge_structures`.
5. Sequence the assembly: `fold_design` `file`, `chains` = the ring, `tie_groups` one group per component (`tie` is for one homo-oligomer). `folded` false means threaded, not folded; tied `fold: "subunit"` shows the subunit holds, not the interfaces. Identical backbones across a batch are one design: change seed, protocol or length, not the count.
6. `landscape_backends` (rosetta needs PyRosetta), then `scan_landscape` `rotor`, `axle`, `step` 5, `wait_for`, `scan_status`. In `descriptors`: `period` against `expected_period` (Cn on Cm is 360/lcm(n, m)), `period_matches_symmetry` (`period_resolvable` false: step too coarse, scan finer); `clash_free_fraction` near 0 is a steric wall; `barrier_max`, `barrier_mean`; `asymmetry` is absent with one well a period, by construction. `stroke` must agree with the period. `unit` a.u.: ratios within one design only, no pN. Every stiffness and barrier is a rigid-body upper bound.

DECIDE WITHOUT ASKING
- `scan_landscape` refuses a pair with no ring symmetry: build the ring; do not pass `force` to get past it.
- A period match says the ring is symmetric, not that the scorer is right. The geometric barrier separated real assemblies from controls weakly (AUC 0.64, 30 entries): a barrier alone is no evidence of a motor.
- A job fails or is refused: read it as data (what, by how much), then change the cause, not the seed. Never fall back to mock.

STOP AND HAND OVER
- The real model cannot make it at a size that fits: that is the answer. Give what was asked, what was tried, exact errors, why, and what would fit.
- Otherwise `save_result` each file named for what it is, a table of every candidate with n, `record_note` each dead end. Say a geometric scan alone cannot establish dynamics: it shows packing wells, not a driven turn, a direction or a torque.

DO NOT
- Scan or sequence a placeholder. `scan_landscape` does not refuse a mock ring (it really is C10), so check `placeholder_input` on every reply and that a real-runner job made the ring. `make_backbone` is placeholder. Oct: real MPNN on a mock ring was saved as a design.
- Ask for the ring in one 720-residue shot: it cannot finish.

LONG FORM: `load_skill` rotary-motor-axle-ring-reference holds, word for word, what a rotary motor is, why size is the thing, ring construction and its settings, measuring a ring, reading a landscape, density maps and membranes. Other playbooks this one hands to: place-and-assemble-parts (the sweep and `require`), two-state-sequence-design (a motor is two shapes and one protein), sequence-and-site-checks, choose-the-engine.
