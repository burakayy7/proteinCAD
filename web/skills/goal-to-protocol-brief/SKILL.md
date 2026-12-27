---
name: goal-to-protocol-brief
description: Turn a loose goal into a pre-registered protocol in your first turns: words defined by tests, banned inputs, positive control, hit-rate arithmetic, budget in units, a numeric route-change trigger.
triggers: ["write a prompt", "write a goal", "prompt for bob", "prompt for the agent", "make sure it works", "make sure it actually works", "mechanical output", "pre-registered", "positive control", "hit rate", "route change", "gates first"]
uses_tools: [record_note, list_skills, load_skill, design_catalogue, build_spec, fold_design, compare_states, normal_modes, metal_site, find_placement, link_lobes, wait_for, job_status, gpu_status]
evidence: ["docs/prompting-bob.md sections 3-7", "owner chat 2026-11-29", "owner chat 2026-12-01", "owner chat 2026-12-02", "rotary-motor brief", "owner chat 2026-12-20 (no per-person GPU cap on the owner account: the agent is the cap)"]
min_hits: 1
---
WHEN. The goal is a wish, not a protocol ("make sure it works", a hinge, a motion): do this before the first paid job. Also when writing a goal for another agent. Evidence: 26 campaigns, no controlled comparison.

STEPS
1. Classify before you plan. If the goal follows a failure, name its class: prompt (a word met by its cheapest reading), tool gap (a step needing software this build lacks), deployment (died before sampling; missing checkpoint or module; read-only cache; stale worker: `job_status` error, `gpu_status`), harness (one refused call repeated, turns ran out), physics (hit-rate arithmetic). Rewrite the plan only for the first two. A deployment fault is not the plan's: do every free step and report its exact error once. Earlier work on this goal: load campaign-memory-and-reuse.
2. `record_note` kind plan, one line per field:
   - OBJECT: each load-bearing word defined by a test. E.g. hinge = lobe centres further apart than 0.9 x the sum of their radii of gyration, and each lobe refolds under 2 A with pLDDT above 80, judged per lobe (`compare_states` with `hold_still`). Motion = two states, each produced by a model. Say what tools can show and what MD or the bench decides.
   - PROVENANCE: ban inputs, not adjectives. If the goal says de novo, load real-design-contract with `load_skill`.
   - EVIDENCE ORDER, strongest first: `fold_design` on the best few right after the first generation job. Only the object's own test and the fold check stop a candidate; every other screen, a bare-backbone `normal_modes` included, labels the table. Each threshold has a source: a control measurement or a stated reason.
   - ROUTE and TRIGGER: routes A, B, C and one number, "if 0 of 16 pass, go to B", set from step 5. Change route on it without asking.
   - BUDGET in units: GPU jobs x designs per job x turns. The quota counts jobs, not designs, so several designs per job. A refusal that names a delay: `wait_for` with `seconds`, then try once; never the same failing call twice.
   - HAND-OVER whatever happens: FASTA, full-atom model, bare backbone, residues that matter, one table of every candidate; if all gates fail, the best by the strongest evidence, named as such.
   - HONESTY: measured vs pinned; n and rate at each stage, zeros included.
3. Audit the route with no GPU: `design_catalogue`, then `build_spec` for every stage (RFdiffusion3: quote `model_input.document` back). Per stage write the tool and whether it validated, or "no tool" (look in `design_catalogue` and `list_skills` first). Replace a step with no tool and record the gap with `record_note` kind finding: tool, missing argument, evidence, workaround tried.
4. Positive control (name its file and gates in the plan), free, before the first GPU job, read-only: a known hinge (150L or calmodulin) through `normal_modes` and `compare_states`; a real calcium site (1EDH) through `metal_site`. A screen of your own the control fails becomes a label. A gate the person wrote stays as written: put the control's numbers first in one message, with your recommendation. A filter on atoms you pinned measures your input: not a gate.
5. Hit-rate arithmetic: expected hits = designs x the product of stage rates (from the control and earlier records). Under 1: build by construction before spending: `find_placement` with `require`, then `link_lobes`, then `fold_design`. "0 of 5" leaves the rate anywhere up to about 60%; "0 of 52", up to about 6%.
6. Put the spend in the brief in units: jobs x designs per job, the question each job answers, and when you stop. The count is the smallest that decides the question (a pass rate needs the number step 5 fixed), never the size of the budget.
7. Go. Spend is behind the approval gate; do not ask to approve the plan.

DECIDE WITHOUT ASKING. Method, order, engine, a protocol named a little off, every number in the method: yours to change when it fails; say what and why in the report. STOP only for the goal, a gate or spend beyond budget: one message, your recommendation, what you will do if unanswered.

DO NOT
- Name software the build lacks (27-28 Nov: three of five steps had no tool).
- Put every gate before every sequence (9 jobs on 1 Dec, 6 on 2 Dec, no sequence).
- Leave "research" open: name the structural class (31 Oct, the run was flagged).
