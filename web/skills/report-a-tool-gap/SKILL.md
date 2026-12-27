---
name: report-a-tool-gap
description: A step needs a tool, argument or behaviour you cannot find: prove it absent, keep working with the best workaround, file one structured gap note and repeat the block in the final report.
triggers: ["tool gap", "missing tool", "no tool for", "capability audit", "has no tool", "not exposed", "feature request", "gap report", "needs a new tool", "do you have the tools"]
uses_tools: [record_note, read_record, list_skills, load_skill, design_catalogue, rfd3_guide, find_placement, place_ion, link_lobes, normal_modes, strip_ligand, score_site]
evidence: [owner chat 2026-10-19, owner chat 2026-12-01, owner chat 2026-12-02, docs/prompting-bob.md 3.2, web/agent-instructions.md WORKING A PROBLEM]
min_hits: 1
---
WHEN. A step of the goal seems to need a tool, an argument or a behaviour you cannot find, or a tool refuses what you asked and its text does not say how to get it. Your own gap analyses were precise, and the owner copied them by hand into coding sessions about 30 times; `find_placement`'s `require`, `place_ion`'s `at`, `link_lobes`, the `hinge` of `normal_modes` and `strip_ligand` were each built from one. Make that copy unnecessary. But on 19 Oct the owner found that several "missing" tools already existed ("maybe the agent just can't see it"), so prove it first.

STEPS
1. Is it a gap, or one wrong field? Re-read the refusal, the tool's description and its parameter list. For an engine's settings, `design_catalogue` with `engine` and `mode` lists every one ("a setting that is not in here does not exist"); for RFdiffusion3 read the protocol's section of `rfd3_guide`. `list_skills` shows playbooks that already compose existing tools into the thing you want.
2. Compose before you conclude. The tools are building blocks, and a use their descriptions do not mention is still a use. Take the best workaround now and keep going on everything it unblocks. A gap is never a reason to end a turn on prose, and the note is a side effect of working, not the finish.
3. File ONCE, after the workaround's result is known so the note holds it. `read_record` first: do not file a gap already in the record. Then `record_note` with kind `gap` and this body, one line each, no "as above":

   TOOL: the tool, or "new tool".
   MISSING: the argument or behaviour, in one sentence, with a type or name if you can suggest one.
   EVIDENCE: each call (tool, arguments you passed, its call id or job id) and the error or number QUOTED, not paraphrased.
   TRIED: the workaround, how many calls or jobs it cost, and its result with numbers.
   UNBLOCKS: the step of the goal a fix would let you do, and what it would change.
   CHECKED: what you read to confirm it is absent (description, parameters, `design_catalogue`, `list_skills`).

   The 1 Dec report that became `require` had this shape: TOOL find_placement; MISSING a way to require a criterion inside the sweep, since it ranks by packing and exposes only a shortlist; EVIDENCE the sweeps, and the best-packing arrangement failing the criterion (C4 rotor, A10); TRIED re-sweeping by hand, three rounds; UNBLOCKS choosing the arrangement that passes instead of the best-packing one.
4. Put the same block, word for word, under "Gaps" in your final report. A browser campaign is kept in the browser and the person copies from the chat, so the report is where they will look. If the evidence changes later, file a second note starting "UPDATE" and the tool name rather than editing the first.

DO NOT file
- a deployment fault (stale image, weights, read-only path): that is a hand-over, load preflight-and-triage via `load_skill`;
- an honest refusal that is the tool working (mock refused for a real design, a lone ion refused by `score_site`, a gate that failed): that is a finding;
- a wish with no blocked step, or two notes for one gap;
- anything you can still do by composing tools. Say what you composed instead.
Do not ask whether to file. Do not stop because you filed.
