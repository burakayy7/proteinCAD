---
name: point-mutation
description: Point mutation: scan a residue's alternatives free, predict mutant and wild type as a pair, compare; a shift is not stability.
triggers: ["point mutation", "point mutations", "point mutant", "mutate", "mutates", "mutated", "mutant", "mutants", "mutation", "mutations", "substitute", "substitution", "substitutions", "swap a residue", "swap residue", "change a residue", "change residue", "replace a residue", "replace residue", "alanine scan", "single residue", "one residue", "one amino acid", "single amino acid", "amino acid change", "change the amino acid", "to alanine", "to ala", "with alanine", "to tryptophan", "to trp"]
uses_tools: [mutate_residue, predict_structure, compare_mutant, wait_for, inspect_site, residue_geometry, measure_structure, score_site, record_note, open_structure]
evidence: ["docs/point-mutation.md (rotamer recovery measured by `node tools/check_mutate.mjs` on deposited crystal side chains, 22 Dec 2026)", "tools/check_agent.py test_point_mutation and tools/check_agent.mjs (pair, budget, refusals, same answers on both agents, stand-in predictions only)", "docs/point-mutation.md: Boltz-1 has never been run on a mutant pair here, so no real noise floor is known"]
min_hits: 1
---
WHEN: someone wants one residue (or a few) changed and asks what it does to the structure: "mutate residue 45 to tryptophan", "what happens if Leu 18 becomes Ala", "does this substitution fit", "make the point mutant and fold it". The person (or you) chooses the residue and the amino acid; the tools answer how it fits and, if you spend GPU time, whether the fold moves.

THREE THINGS, NEVER MIXED UP
- `mutate_residue` is a MODEL: one side chain placed on a backbone that does not move, in milliseconds, free. It says whether the new side chain fits where this backbone is. It is not a prediction, and not a stability change.
- `predict_structure` with `mutate` is a PREDICTION: the mutant and its wild type, made the same way, so the backbone can move. It costs GPU time and is the only step that shows a fold change.
- `compare_mutant` reads the SHIFT between them against how far two wild-type samples differ from each other. A predicted shift is not a change in stability, binding or function.

PROCEDURE
1. Look first, free: `open_structure` if there is no file, then `inspect_site`, `residue_geometry` or `measure_structure` on the residue (burial, neighbours, backbone angles). Name the chain and number the file uses; a wrong wild-type letter or number is refused with the residue it found.
2. SCAN before spending: `mutate_residue` with `scan: "A-45"` ranks the 19 alternatives by rigid-model fit and writes NO file. `fits` lists the ones that place without a clash. A scan that says nothing fits (a glycine at positive phi gives that): say so and stop. Do not spend a prediction on this position unless the person asked: a clash in a rigid model can vanish when the backbone moves, which is their call and not yours.
3. If the person wants the swap itself, `mutate_residue` with `changes` (`{"A-45": "TRP"}`, `A:L45W` or a list) writes a copy (`<file>-F45W.pdb`) and reports `clash_count`, `worst_overlap`, `contacts` lost and gained, `rotamer`, `warnings`. Say it is a model. `rotamer.chi2` null on a proline means its ring would not close on this backbone.
4. Pick a FEW candidates, not all 19. Each pair is two GPU jobs.
5. `predict_structure` with `file` (the ORIGINAL file, not the mutated copy) and `mutate`. It sends the wild type AND the mutant as a pair: same non-zero seed, chains, recycles and samples (default 2: one wild-type sample cannot show the predictor's own noise). It is approved once and counted as two jobs against the budget. It is refused above the gate when fewer than two are left.
6. A second, third mutant of the same file: `predict_structure` with `mutate` and `baseline_job` set to the finished wild-type job. One job, not two; the settings are taken from that wild type, and a call that asks for different samples, seed or recycles is refused by name. NEVER predict twice with identical settings: a repeated wild type is money for nothing.
7. `wait_for` BOTH jobs (the reply lists `jobs`). Then `compare_mutant` with `baseline` (the wild type) and `mutant`. It refuses by name an unfinished or failed job, a mutant with no mutations in its source, a baseline that carries some, and a pair that differs in seed, samples, recycles, model or file: those are not like for like, and a shift between them would be the difference in settings.

READING THE ANSWER: read `verdict` together with `limits`, every time.
- No shift is what most single substitutions give. Boltz-1 moves little for one substitution, so "no shift" is expected and is NOT evidence that the change does nothing.
- `noise` null means one wild-type sample: a shift cannot be told from sampling. Re-run with two samples.
- `moved.local` and `moved.distal` are residues past their own noise floor; `moved.*_total` counts the ones not listed. A shift beyond noise is something to check (another seed, `score_site` on the site), not a finding.
- The 1.0 A core cutoff and the 0.5 A noise minimum are conventions, not measurements. Boltz-1's sample-to-sample noise on a real mutant pair has not been measured here.

SAY WHAT WAS AND WAS NOT SHOWN: what you changed, what the model said about fit, what the prediction moved relative to the wild type's own sampling, and that none of it is a stability or affinity number. Never call a mutant "stabilising" or "destabilising" from this.

COST RULES: scan before any GPU; one wild type serves many mutants (`baseline_job`); no repeated identical jobs; stop and say so when the scan says no candidate fits. `score_site` has its own `mutate` argument (PLACER rebuilds a site's side chains with the substitution): a different question, whether the site stays determined, and not a fold change.

WHAT THE MODEL STEP GETS WRONG: it drops hydrogens, never relaxes the backbone, and a proline pucker matches the crystal only about 12 of 20 times; on deposited crystal side chains chi1 is recovered 87% of the time buried and 97% exposed, chi1 and chi2 together 62% buried and 70% exposed (within 40 degrees). A rotamer that "fits" is a plausible placement, not the one the protein takes.
