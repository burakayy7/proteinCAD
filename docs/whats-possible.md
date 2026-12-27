# What is possible now: playbooks, MCP, web tools, and what they cost in tokens

Written 20 December 2026, after the playbook, MCP and Claude-tool work, and brought up to
date the same day for the token work: a lean prompt, automatic compaction and a stop on
repeated refusals. How the pieces
are built and changed is in [skills-and-mcp.md](skills-and-mcp.md); the record of what has
actually run is [status.md](status.md). This page answers three questions: what can be
done, where, and what it costs.

Nothing below is on the deployed site until `web/` is pushed. Nothing has been tried
against a real Claude model: there was no Anthropic key on the machine that built it.

## Where each thing works

| | Bob on the site (browser) | The server agent on your own computer | Claude Code / Claude Desktop | An OpenAI client |
|---|---|---|---|---|
| **Playbooks** (twenty-two procedures and sixteen long-form references, preloaded by goal, `load_skill` for the rest) | after the push | yes, from the working tree | not needed: it reads them as MCP resources and prompts | yes, same prompt and same preloads as Claude |
| **The agent's tools over MCP** | no: a page cannot start a process on your computer | n/a: it is the server | yes, **local only** | not tried with any OpenAI client |
| **`web_search`** | both providers (as before) | both | n/a | yes |
| **`web_fetch`** (read a named page) | Claude only, **off**; `?web_fetch=1` on the page turns it on | Claude only, **off**; `PROTEINCAD_AGENT_WEB_FETCH=1` | n/a | no |
| **Switch the playbooks off, for a comparison run** | `?skills=0` on the page | `PROTEINCAD_AGENT_SKILLS=0` | n/a | same two |
| **Automatic compaction of a long conversation** | after the push; `?compact=0` off, `?compact_at=N` to tune | yes; `PROTEINCAD_AGENT_COMPACT_AT=N`, `0` off | n/a (the client manages its own context) | yes, both providers |
| **Stop on repeated identical refusals** | after the push | yes | yes (it is in the loop) | yes |
| **A `gap` note** (`record_note` kind `gap`: the structured report you used to carry by hand) | after the push | yes | yes | yes |

"After the push" means the site still serves the old files. The commands are at the end.

### Is the MCP server usable by agents on the live site?

No, and it does not need to be. The server is a program a client such as Claude Code
starts on your computer and talks to over standard input and output. A web page cannot
start one, so Bob cannot use it. Bob already has the same tools directly in the page.
What MCP adds is the other direction: a terminal or desktop assistant driving
proteinCAD with the same tools, playbooks and approval gate.

It has to run locally, from a checkout (`./proteincad-mcp`). What its tools reach is
whatever that computer is configured for, because it builds the same runners as the local
server: the mock design path and RPXDock if installed, and the hosted GPU only if this
checkout has the deployment's sign-in or an EC2/Colab worker configured. Through MCP that
last path has **not** been tried.

A remote MCP server (so a non-local client could use it) is not built. It would need
sign-in, since without it anyone who found the address could spend your GPU budget, and it
would need the same approval gate. It is a decision, not an afterthought.

## What it can do now

- **Start a goal with the right procedure in hand.** The goal and each later message
  are matched against twenty-two playbooks: the ten from before (preflight, GPU capacity,
  stalls, tool-gap reports, the real-design contract, goal to protocol, earlier campaigns,
  the ion-gated hinge, build by construction, axle and ring) and eight that came out of
  the prompt (choosing the engine, sequence and site checks, placing and assembling parts,
  bend and joint checks, a latch-and-key switch, two-state sequence design, ion-site tools,
  reading switch evidence) and four added since (known conformational shifts, point
  mutation, relax and energy, BioEmu ensembles). At most two are put in front of the model, once each, and the
  panel says which. The rest are listed in the prompt for `load_skill`.
- **Read the long form when a playbook is not enough.** Each of those eight names a
  `...-reference` playbook that holds, word for word, what the prompt used to say about
  that task. References are never listed in the prompt and never preloaded: only
  `load_skill` fetches them.
- **Keep a long run from burning tokens.** Once a conversation is long enough, the older
  part is replaced by a deterministic digest and the model keeps working (below).
- **Stop a loop of identical refused calls** without the model having to notice.
- **Drive proteinCAD from Claude Code or Claude Desktop** over MCP: every agent tool,
  `start_campaign`, `approve_spend`, the playbooks as resources and prompts. A GPU tool is
  refused with an approval key; it runs only if `approve_spend` is let through by you.
- **File a tool gap in one shape.** `record_note` kind `gap` with six fields, and the same
  block printed under "Gaps" in the report.
- **Read a named page on Claude**, when asked for, with a cap (below).
- **Compare a run with and without playbooks** by turning them off with one flag.

What it cannot do: it cannot prove the playbooks help (never run by a real model), cannot
be driven from a browser through MCP, and has never been connected to Claude Code or
Claude Desktop.

## What it costs in tokens

The numbers are estimates at about four characters a token, measured on what is actually
sent (the compact tool table and the assembled prompt) in this checkout, with
`python3 tools/measure_tokens.py`. `python3 tools/smoke_claude.py` prints the real count
once an Anthropic key exists. **None of this has been measured on a real model.**

**What every turn sends before the conversation says anything**

| | 19 Dec, before | now | |
|---|---|---|---|
| The prompt (`web/agent-instructions.md` plus the playbook list) | 121 KB, ~30,300 tokens | 26 KB, ~6,500 tokens | the long manuals moved to playbooks |
| The tool table (57 tools, compact) | 131 KB, ~32,700 tokens | 100 KB, ~25,000 tokens | fifteen long descriptions shortened |
| **Together** | **~63,100 tokens** | **~31,500 tokens** | **about half** |

The "now" column is what I measured on 20 December. **It has grown since, and the growth is
real:** a refusal paragraph and a long "you are the cap" section (the same advice as
`capacity-and-cost`) went into the prompt, and 65 tools (not 57) and 22 listed playbooks
(not 18) are described on every turn. On 26 December that is about **37,400 tokens**: ~8,100
for the prompt with its playbook list (32 KB) and ~29,300 for the tool table (117 KB). That
is 19% above the 20 December figure and 41% below the 19 December one.
`python3 tools/measure_tokens.py` prints today's figure; the 37,500-token test is the ceiling
(raised from 36,000 on 24 December, and about 70 tokens under it as this was written).

Nothing was deleted. The prompt text went word for word into references
(`web/skills/*-reference/`), and each shortened tool description is kept whole in a
`tool-manuals-*-reference`. A check against the old prompt found every backticked name,
every number with a unit and every quoted phrase still reachable somewhere (the prompt,
a playbook, a reference or a tool schema). What changed is **when it is read**: a goal
about a ring on an axle no longer pays for the hinge, the latch-and-key switch, the five
engines and the dock tables on every turn.

**What a goal adds, once**

| | size | when you pay |
|---|---|---|
| The playbook list in the prompt (22 lines) | ~5.3 KB, **~1,300 tokens** | every turn, normally from the cache (already counted above) |
| Playbooks preloaded for a goal | at most 2, at most 14 KB, **up to ~3,500 tokens** | once, then carried in the thread; typical goals 4 to 9 KB |
| A reference, when the model asks for it | 2 to 18 KB | once, when `load_skill` is called |
| `web_fetch` | nothing by default | only if switched on |

So a goal that matches two playbooks now carries about 37,400 + 3,500 = **41,000 tokens
before the conversation**, against about 63,000 plus nothing relevant preloaded before.

**What is not saved.** The thread still grows with every tool result, and in the twelve
recorded campaigns input was over 99% of all tokens, averaging 60,000 to 123,000 tokens a
turn in the long ones. Cutting the fixed part from 63,100 to 37,400 saves about
25,700 tokens on every one of those turns; it does nothing about the part that grows. That part is what compaction
is for.

### Automatic compaction

A conversation is folded when it has grown too long, on both providers and in both
agents. This is a **replay**, not a summary written by a model: no extra call, no
invented content, and the same fold is rebuilt identically after a restart.

- **When.** At the top of each step the agent reads the last turn's input size and
  subtracts the fixed part. It folds when the conversation is over 40,500 tokens (45% of
  the 90,000 default) **and** either over 90,000, or the provider's cache has gone cold
  (five minutes idle, so the next turn re-bills it anyway). It declines unless the fold
  would save at least a quarter, and it needs at least 16 tool calls to have anything to
  fold.
- **What is kept whole.** The goal and every message from the person; the ten newest tool
  calls with their results; the two newest playbooks; any results not yet answered.
- **What is folded.** Each older tool call becomes one line: its name, its arguments
  (140 characters) and `ok:` a digest of the answer or `REFUSED:` the refusal text. The
  sixty newest of those get a longer line. A `record_note` the model wrote becomes
  `- NOTE (kind): text`, so its findings and dead ends survive. The model's own earlier
  paragraphs are kept to 500 characters each. Older scenes, handovers and nudges are
  dropped or reduced to a pointer.
- **What this costs.** One cache miss at the moment of the fold. After it the prefix is
  stable again.
- **Knobs.** `PROTEINCAD_AGENT_COMPACT_AT=N` (tokens; `0`, `off`, `false` or `no` turns it
  off) on the server; `?compact=0` or `?compact_at=N` on the page. The panel shows
  `compacted N×` and the event log shows each fold with its before and after sizes.
- **Honest limits.** The thresholds (90,000, 45%, five minutes, ten calls) are reasoned
  defaults and have not been tuned. Whether a model does as well from the fold as from the
  full thread is **not measured**. A fold that loses something the model needed shows up
  as the model re-reading a file or repeating a call; the record keeps the full event log
  either way.

### Repeated identical refusals

On 30 November one campaign sent the same refused `submit_design` fifteen times and ran
out of turns. The harness now counts, per exchange with the person, calls with the same
tool, the same arguments and the same refusal:

| the Nth identical refused call | what happens |
|---|---|
| 2nd | runs, and the answer carries a note that this is the second |
| 3rd | **not run**; answered with the stored refusal and a line saying so |
| 4th | **not run**; the batch is answered, then the campaign stops as blocked and says why |

A success on the same call clears its count; a new message from the person clears all
of them. The model is told the rule in the prompt (`WHEN THE ROUTE IS BLOCKED`) and in the
`capacity-and-cost` playbook, but nothing depends on its obeying them.

**What is guarded**

- `web_fetch` is **off**. A page enters the conversation whole and is re-read on every
  later turn. When on, it is capped at 3 fetches per request and 6,000 tokens per page.
  Both are Messages API parameters (`max_uses`, `max_content_tokens`).
- Tests fail if what every turn sends passes 37,500 tokens, the prompt passes 30 KB, the
  tool prose passes 53 KB, the playbook list passes 5,300 characters, a playbook passes
  7,000 characters, a reference passes 22,000, or more than two are preloaded, so adding
  prose cannot quietly make every run dearer again.
- The list and the preloaded text are appended, never edited, and the list is sorted, so
  the cached prefix stays the same from turn to turn. A changed list costs one cache miss.

**How to see what a run spent.** The panel header shows `N k tokens (X% of input cached)`
for the campaign. A low cached share means the prefix was being re-billed; that matters
more than anything on this page.

**How to tell whether it helps.** Run one goal twice, with and without a switch
(`?skills=0` puts every reference back into the prompt, so the two runs have the same
information and differ only in where it sits; `?compact=0` for the fold), and compare tokens,
turns, GPU jobs and stop-check nudges. One pair is not evidence, and the effort setting must
match; the record of 26 campaigns already has an unresolved effort confound
([prompting-bob.md](prompting-bob.md)).

**The risk of the lean prompt.** A model that used to read the hinge rules on every goal
now reads them only if a playbook is preloaded or it calls `load_skill`. The triggers are
whole-word phrases, so a goal worded in a way none of them matches gets no preload, and
the prompt then relies on the playbook list and the model's own judgement. That is the
thing to watch in the first campaigns: a two-state design started with no playbook loaded.
The fix is a trigger phrase, not more prompt.

## Where the tokens are now

None is changed, because each alters what you have tuned. Each needs your decision.

1. **No campaign stops on tokens.** Budgets cover turns, tool calls and GPU jobs. A token
   budget, shown in the panel and refused past a cap you set, is the direct guard;
   compaction keeps a run cheaper but does not cap it.
2. **The tool table is still ~25,000 tokens.** Parameter descriptions are about half of
   it (`fold_design` alone 6 KB). Trimming them, or loading rarely used tools on demand,
   would cut every turn again; it changes what the model sees on every goal and wants a
   campaign to judge it.
3. **Thread growth between folds.** Tool results enter whole and are carried to the next
   fold. Cache-friendly, and why input per turn climbs in a long run.
4. **`web_search` has no per-request cap**, as before this work.

## To put the web side on the site

```sh
cd ~/Documents/gitclones/proteinCAD
python3 tools/export_skills.py     # lints the playbooks, regenerates skills/index.json
tools/push-adumbra.sh              # checks again, then copies web/ to ../adumbra
cd ../adumbra && git add -A public/proteincad && git commit -m "proteinCAD: playbooks, compaction, lean prompt" && git push
```

Push all of it together: the new tool table needs the new `tools.js`. A page without
`skills/` still loads and simply has no playbooks.
