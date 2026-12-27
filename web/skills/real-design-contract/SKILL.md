---
name: real-design-contract
description: Any goal asking for a new or de novo protein: each word defined by a test, banned inputs, real engine only, every deliverable fold-checked by a second model, n and hit rates, "verified by X; not verified: Z" first.
triggers: ["de novo", "new protein", "new proteins", "novel protein", "newly designed", "newly generated", "nanomachine", "nanomachines", "from scratch", "mechanical output", "real design", "real protein", "not a mock", "no mock"]
uses_tools: [record_note, design_catalogue, build_spec, submit_design, make_backbone, fold_design, predict_structure, sequence_identity, compare_states, save_result]
evidence: [report/README.md, "docs/prompting-bob.md 3.1 and 5", "owner chat 2026-10-18", "owner chat 2026-11-29", "rotary-motor brief", "owner chat 2026-12-20 (no per-person GPU cap on the owner account: the agent is the cap)"]
min_hits: 1
---
WHEN. The goal asks for a new protein or anything de novo. What you hand over will be read as the thing itself. In the first 12 campaigns 1 of 68 files was a complete design, and a placeholder backbone crossed four campaigns wearing a real sequence. From 26 campaigns; never tested against a control.

STEPS
1. Before the first design call, `record_note` kind plan: the contract, five lines.
   - OBJECT, and each load-bearing word as a test. "Design" = a sequence a model chose, folded back by a different model under 2 A with pLDDT above 80. "Hinge", "motion", "motor", "works": the goal's own test; with none, write the cheapest honest one and label it yours.
   - BANNED INPUTS. Where the goal lists them (no PDB parent, template, motif or partial-diffusion seed), that list is absolute: obeyed in 870 of 870 calls when it was written down. Where the goal says "de novo" and lists nothing, a natural protein may be a template, scaffold or control (your instructions allow it), but then say so HERE, name it, and the result is "derived from" it with `sequence_identity` quoted, never "de novo" (the owner, 29 Nov: "they aren't actually de novo ... almost identical"). Controls and references are read-only, never in a contig, motif, `states` or partial call.
   - MEASURED vs PINNED. A number a tool computed from the output is measured. One fixed by what you held (`fixedAtoms`, `motifAtoms`, a typed rotation) is pinned and reported as pinned.
   - FILE NAMES BY STATUS: UNVALIDATED (no independent fold check), SCREEN_FAIL (failed a screen you named), NOT_FOR_MD (not a start for simulation; say why), and mock or placeholder in the name of anything built on placeholder geometry.
   - REPORT FORM: step 6.
2. `design_catalogue`: read `mock_allowed`. Real engine only; `make_backbone` writes placeholder geometry too. `build_spec` the real spec, quote it back, then `submit_design`.
3. A failed or refused real job is data (WHEN THE ROUTE IS BLOCKED); never resubmit it unchanged or fall back to mock. If the real model cannot do it (size, time, budget, failure after you worked the problem), that is the headline: what was asked, what you tried, the exact errors, what would have to change.
4. Every deliverable: `fold_design` on the exact file you hand over, not an earlier version; `tie: true` for identical copies. `source` on each design says which model ran (name it: Boltz-1 and ESMFold numbers differ); `folder` picks the fold model. Read `rmsd_to_backbone` and `plddt`. `folded: false` is a sequence with no check; say so. A binding claim also needs `predict_structure`: the fold check never saw an interface.
5. Anything made from a parent: `sequence_identity` with `file_a` the parent, `file_b` the design; quote it as identity to its own parent. Near-identical backbones across a batch (the bar was TM-score above 0.9; no tool here computes it, so pair them with `compare_states` and no `hold_still`, and say what you used) mean the lever is wrong, not the count: change seed, protocol or length, not `num_designs`.
6. Hand over with `save_result` (name by status, `note` = one line on what it is and why). One table of ALL candidates: n and rate at each stage, zeros included ("0 of 8", never "none"; below about 15 does not make a route dead), what failed and why. First paragraph: "verified by X on Y; not verified: Z", X a tool, Y hosted or local, Z what nothing here can show (binding, coupling, expressibility, dynamics).

DECIDE WITHOUT ASKING
- A natural structure you opened is a reference or control; label it so and never deliver it.
- Mock only if the goal says dry run or mock; then say so in every file name.
- Write "coupling unmeasured", not "it switches".

STOP AND HAND OVER. Only for a change to WHAT is built (another engine, a gate dropped, different counts) or spend beyond budget. Otherwise finish; hand over the table even when every row failed.

DO NOT
- Send a job with no written question, or a bigger batch of a method that missed by a wide margin: nothing caps you on the owner's account, so you are the cap (`capacity-and-cost`).
- Call it a hinge, switch or motor before its own test passed.
- Give a natural F1-ATPase or calmodulin as the design (24 Nov).
- Design a sequence on mock geometry or on a ring built from it (rotary-motor C06-C08).
- Read a rate off one design per attempt (24 Nov).
- Count an imposed rotation as a second state (28-29 Nov).
