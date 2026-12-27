---
name: campaign-memory-and-reuse
description: Reuse earlier campaigns: find them, read their notes and dead ends, open their files under the author's own label, never repeat a dead end, say which campaign and file you built on.
triggers: ["previous campaign", "earlier campaign", "last time", "previous run", "earlier run", "earlier work", "previous work", "what worked", "where we left off", "left off", "resume", "reuse", "yesterday", "continue from"]
uses_tools: [list_campaigns, read_record, list_library, current_scene, open_structure, job_status, list_jobs, save_result, record_note, cancel_job, load_skill]
evidence: ["owner chat 2026-10-16", "owner chat 2026-12-17", "rotary-motor brief", "docs/prompting-bob.md section 5", "web/agent-instructions.md EARLIER WORK"]
min_hits: 1
---
WHEN. The goal builds on earlier work ("last time's ring", "the previous run", "job 7"), or you are about to design something an earlier campaign may have tried. Free: nothing here spends money.

STEPS
1. `list_campaigns` with `query` (a few words of the topic). Several fit: read their titles and dates and choose; do not guess and do not ask. None fit: say so and go on.
2. `read_record` with `campaign`: what it was asked, how it ended, its last words, every note (findings, decisions, DEAD ENDS), its jobs, each result with its author's note. Read the notes before any file. Write down for yourself: what to build on, what not to try. A number in an old note is that campaign's claim: quote it as "campaign X recorded", and measure again anything you hand over.
3. `list_library` with `campaign` for its files, each with its note and job. `list_library` is YOUR files; `current_scene` is THEIRS, what the viewer holds now. For "this", "the one on screen", call `current_scene` first; a `file` of null means it was never handed over: say so and ask them to tick "hand over what is loaded". Never answer that you lack their structure before calling it.
4. `open_structure` with `file` and `campaign`, or with `job` and `design` (the job id exactly as `list_jobs` returned it; `job_status` shows the spec that made it). Read `from`: the author's note and the job. A result noted diagnostic, UNSEQUENCED, mock or not a motor is exactly that, whatever the name says: build on it as that and label it so. `from.also_in` means two campaigns hold a file of that name; you got the newest, so pass `campaign` if you meant the other.
5. Before each new route, test your plan against the dead ends from step 2. A match means change the CAUSE (what was pinned, the engine, the split), not the seed. Example from rotary-motor: four enzyme backbones with seven donors pinned all missed by 1.63-2.64 A against 1 A; a fifth with the same pins is the same job.
6. Resuming this campaign: `read_record` with no `campaign`, then `list_library`. A file the record names that the library lacks: say so, and rebuild it from the record's job ids (`open_structure` with `job` and `design`), not from memory.
7. Write for the next campaign with `record_note` as it happens, not at the end, with kind finding, decision or dead-end: one sentence, then the number that settled it, the file or job id, and n. A dead end says what was tried, what it gave and what would have to change. Label results the same way when you `save_result`: the `note` is what a later campaign reads as `from`.
8. In the report: "built on campaign <id>, <title>: file <name> (its note: ...), job <id>", in the first paragraph. Nothing from earlier work goes in unlabeled.

DECIDE WITHOUT ASKING. Which campaign, which file, whether a name opens (the error lists names that would; read it). Never end a turn asking the person to put a file in the workspace.

STOP AND HAND OVER. If an earlier record shows your route already ended, say so in one message with the record id and take the route that differs.

READ-ONLY toward any campaign the person says is running or that `list_jobs` shows still running: reads only, no `cancel_job`, no resubmitting its jobs; opening a file copies it into yours and changes nothing of theirs.

DO NOT
- Repeat a recorded dead end or ask what `read_record` would tell you.
- Hand over an earlier campaign's file as this campaign's design.
- Treat a file's name as its label.

For the contract the report must meet, load real-design-contract with `load_skill`.
