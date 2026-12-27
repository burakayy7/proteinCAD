---
name: build-by-construction
description: When hit-rate arithmetic says the gates are a hopeless conjunction (0 of 52): make lobes apart, arrange them with your own criteria, join with a linker, sequence the one chain, test that it bends.
triggers: ["by construction", "build each half", "two lobes", "two compact lobes", "lobe", "lobes", "lobe test", "join the lobes", "link lobes", "linker between", "de novo hinge", "hinge protein", "conjunction", "flexible joint", "joined by a linker", "join two domains", "two existing domains", "stitch domains", "linker joining"]
uses_tools: [load_skill, read_record, record_note, design_catalogue, submit_design, wait_for, fold_design, compare_states, merge_structures, find_placement, measure_structure, link_lobes, assemble_complex, normal_modes, save_result]
evidence: ["docs/prompting-bob.md 3.1 3.3 3.6 6.3", "owner chat 2026-11-30", "owner chat 2026-12-02", "campaigns/rotary-motor brief", "docs/status.md link_lobes section"]
min_hits: 1
---
WHEN: the goal is a conjunction (two domains, a boundary, a site at once) and one generation run has failed it. 30 Nov, owner: "stop trying to get one diffusion run to invent a two-domain hinge. Build it by construction." 2 Dec: 0 of 52.

STEPS
1. Arithmetic, before spending. List every gate the object must pass together, each with its pass rate (`read_record`, this campaign and earlier ones, or one small job). Expected passes = designs x product of rates. 11/52 x 2/52 x 3/52 is about 1 in 2,100: 52 designs expected 0.02. Under one, restructure. `record_note` the product.
2. Lobes apart: `submit_design` mode `monomer`, 65-75 residues a lobe (`design_catalogue` names the engine), several designs a job (the daily limit counts jobs). Real runner only; a placeholder lobe is refused downstream. `fold_design` the best three at once, before any screen: refold under 2 A, pLDDT over 80.
3. One file, one chain per kept lobe: `merge_structures`.
4. Arrange: `find_placement` `move` the second lobe over `radius`, `turn`, `rise`; give `axis` {direction, point} if the pair has no symmetry. Put YOUR criteria in `require`: ends within linker reach (n residues span at most (n+1) x 3.8 A), contacts the lobes must make, a distance to keep. Read `best_clear` (null: widen `radius` or add `rise`), `top_is`, `clash_free` (a handful of hundreds is step-size luck). None pass: `required[].across_the_sweep` names the bound that excluded them and by how much; relax that one or sweep elsewhere. Never measure `top` rows by hand; the same sweep gives the same answer.
5. Lobe test on the arrangement, before anything later: `measure_structure` `split` = lobe one, `against` = lobe two. `separate` true means centres further apart than 0.9 x the two radii of gyration. False is one bundle with a line through it: re-arrange.
6. Join: `link_lobes` `lobes` [{file, chains}, {file, chains}] in chain order, `dry_run` true first. Read `gap`, `shortest_length`, `comfortable_length`, `numbering`; `attach` must be a chain end. Default `length` spans at most 80% of reach: geometry, not an optimum, say so. One length a job. The real run is GPU, behind approval: `wait_for`, then `assemble_complex` for the one chain. An ion in a lobe is not carried. No linker had been diffused as of docs/status.md; a `worker_mismatch` means an old image: quote both builds, do not redesign.
7. `fold_design` the joined chain: lobes held, only the linker designed. Judge PER LOBE: `compare_states`, design against fold, `hold_still` = that lobe, under 2 A, lobe pLDDT over 80. Whole-chain RMSD is mostly the hinge angle: report it, do not judge by it. The linker is a backbone, not shown to fold or to leave the lobes free: say so.
8. `normal_modes` on the folded chain, `hinge` {fixed, moving, pivot} from `numbering`, `iterations` 140; `converged` first. `collectivity` near 1 (near 0 is a loop flapping). Read `requested.best_mode_overlap` and `reads_as`, not `overlap` (a made-up axis scored 0.99 on calmodulin). `turn`: small `pivot_offset`, `pitch` near 0, `deforms` near 0. Hinge = lobe test + per-lobe refold + a mode that carries the turn. The bare-backbone network labels; the fold check is the evidence.

DECIDE WITHOUT ASKING
- Fix the route-change trigger before job one, e.g. "0 of 16 pass: partial diffusion of the best backbone, then unconditional monomers". 16 is the untested example in docs/prompting-bob.md; the goal's number wins.
- "0 of n" always with n: 0 of 5 leaves a 95% upper bound near 60% (3/n), 0 of 52 near 6%. Under about 15, do not call a route dead.
- A gate the best known example fails is a label. Run that control first, read-only, never in a contig or `states`.

STOP AND HAND OVER
- The person's: another engine, a dropped gate, spend past budget.
- Whatever the numbers: FASTA, folded full-atom model, bare backbone, pivot and lobe residues, one table of every candidate with every number, files named for what passed and failed (`save_result`). Nothing passes: the best by per-lobe RMSD, labelled so.
- This makes ONE state. A second is sampled, not typed: load ion-gated-hinge-two-state with `load_skill`.

DO NOT
- Write a contig across two chains (`A1-74/12-12/B1-66` dies inside RFdiffusion); use `link_lobes`.
- Screen backbones before sequencing (9 jobs 1 Dec, 6 on 2 Dec, no sequence).
- Re-sweep by hand (three rounds, 1 Dec).
