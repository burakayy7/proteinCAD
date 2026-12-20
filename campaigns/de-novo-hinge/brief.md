# de-novo-hinge

Goal: A de novo two-lobe hinge in one chain, built by construction, then gated with zinc

Rounds 1 and 2 ran in the browser (Bob campaign `3e82c1be758f8e5c`, 20 Dec 2026): 8 GPU jobs
in all, no ion, no ligand, no trigger, in either round. No worker hash was captured here, so
nothing is in this ledger.

## Where the object stands

Four conditions have to hold at once and no design has had more than three:
per-lobe refold under 2 A; `architecture.separate` true; hinge `best_mode_overlap` >= 0.85
and >= 0.10 over `typical_axis`; and the PREDICTED inter-lobe arrangement within 30 degrees
of the design.

| | round 1 | r2 state 1 | r2 state 2, sequenced |
|---|---|---|---|
| contacts (4.5 A pairs) | 0 | 32 backbone, 9-25 folded | 128 over 25 residues |
| separate | true 28.37/19.97 | true 24.48/20.81 | **false** 19.60/20.32 |
| hinge overlap / typical | 0.9811/0.7175 | 0.9035/0.7328 | 0.5763/0.4864 |
| arrangement gate (30 deg) | – | 0 of 3 (73, 60, 52) | 2 of 3 (7.2, 21.7) |
| pLDDT / per-lobe rmsd | 86.5 / 0.43, 1.42 | 85.6 / 0.80, 0.73 | 88.3 / 0.63, 0.89 |

## What we believe now

- **Diffuse the second lobe AGAINST the first** (RFd3 `binder`, lobe A as target, hotspots on
  the closing face): two lobes folded in isolation have no complementary faces, which is what
  `min_contacts: 80` returning 0 clash-free of 2717 arrangements says as a number. Round 2's
  32 contacts were the lobes' TERMINAL residues, a join-region contact, not a packed face.
- **`separate: true` and a real interface are compatible; aim at 21-26 A centre to centre.**
  For lobes of Rg ~11.3 A the bar is 20.3 A and two such lobes only touch at ~29 A, so 21-26 A
  gives a 180-290 square angstrom patch and still passes (sphere approximation). Round 2's
  `separate: false` readings sat at 19.6 A, past touching and into each other.
- **Select on the arrangement gate, do not test for it afterwards.** It discriminates: 0 of 3
  on the loosely contacting backbone, 2 of 3 on the well-packed one. A backbone interface the
  sequence will not reproduce is worth nothing.
- **ONE sequence across both states, with `fold_design` `states`, tied position by position.**
  Round 2 ended with two conformations each carrying its own sequence: `sc_rmsd_switch`
  11.18 A, and `seq_state1` landed 2.844 A from the WRONG state, `selects_expected` false.
  Nothing before this call fixes that.
- **Fold one chain per job** (round 1 lost its lobe gate to a 4-chain file: `folded: false` on
  all six sequences). **Pre-rotate the second lobe about its own long axis** before sweeping,
  or no arrangement aims its N-terminus at the first lobe's C-terminus.
- **The gates are calibrated both ways.** Calmodulin 1CLL (control, never an input, and it is
  the OPEN extended form): separation 37.8 vs bar 21.36, overlap 0.9911 vs typical 0.8216,
  mode-1 collectivity 0.7181. Decoys, a split inside one lobe: `separate: false`, overlap
  0.23-0.31. Collectivity stays a LABEL (0.60-0.62 on real linkers).
- **Do not change the trigger metal and do not add it yet.** LigandMPNN has never run hosted;
  calcium's EF-hand mechanism is allosteric with no energy function here (and failed at
  insertion_rmsd 1.63-2.64 A); zinc His2Cys2 is the only geometric crosslink. There is still
  nowhere that is both a two-lobe boundary and a real coordination shell.
- **Budget:** ~35 s a design on the hosted T4, quota counts JOBS, 20 a day. A campaign started
  from the Bob chat box was capped at 4 jobs whatever the prompt approved; fixed on branch
  `claude/project-thread-22b37n` (test in `tools/check_bob.mjs`), NOT yet deployed, so ask Bob
  what his record caps him at.

## Open questions

- Can a binder-designed lobe B give 60+ contact pairs with lobe A while the pair stays in the
  21-26 A window? Unrun.
- Can one tied sequence reach both sampled states with the worse rmsd under ~3 A? Unrun.
- Round 2's two states differed by lobe deformation (held-lobe rmsd 1.57-2.83 A) about as much
  as by inter-lobe rotation (8.9-12.2 degrees), so neither is yet a rigid-body hinge motion.
- Only after those: four donors spanning the split, with a site that cannot form in the open
  state. Read `across_split` first.

## MD

Not yet, and the readiness test is the four conditions above holding at once on one sequence.
Round 3 is `research/hinge-v2/bob-prompt-round3.md` in the project files.
