# Playbooks (skills), MCP, and driving the agent from outside

Written 20 December 2026. What each piece is, where it lives, how to change it, and what
has and has not been run. The record of runs is [status.md](status.md); this page says
how the pieces fit.

## The idea

The design agent was a long prompt (118 KB, sent on every turn) and 55 tools. Both
providers got the same. Two things were missing (and a third, the size of the prompt itself,
was dealt with afterwards: see *Playbooks and references* below):

1. **Procedures that worked, kept out of the prompt until needed.** The prompt says
   *what is true*; it does not say *do these five things in this order, and when the
   third fails do the sixth without asking*. That second kind is what the owner kept
   supplying by hand: of 238 typed turns across 33 earlier sessions, the interventions
   were mostly a fault found only after a paid GPU job, the owner carrying Bob's gap
   reports to a coding session, and "are you sure". The playbooks are written to remove
   those, each with its evidence in its header.
2. **A way in for other drivers.** The tools were reachable only from the panel. Now an
   MCP client (Claude Code, Claude Desktop, anything that speaks the protocol) drives the
   same tools through the same gate.

None of this is provider-specific. Playbooks are plain text loaded by a tool, so Claude
and OpenAI get them the same way; that is also why this is where "the Claude side catches
up" was done: not in the request plumbing (already there), but in what the model is handed.

## Playbooks

`web/skills/<name>/SKILL.md`, shipped with `web/` so the page and the server read the same
bytes. The format is the one Claude Code and Claude's Agent Skills use (`name`,
`description`), plus `triggers`, `uses_tools`, `evidence`, `min_hits` and `listed`, which
they ignore.

### Playbooks and references

There are two kinds, and the difference is the `listed` header key.

| | playbook (`listed: true`, the default) | reference (`listed: false`) |
|---|---|---|
| What it is | a procedure, 3 to 7 KB: which tools in which order, what to read in each answer, what to decide without asking | the long form it was distilled from, kept **word for word**, up to 22 KB |
| In the prompt | one line each (`PLAYBOOKS`, sorted) | never |
| Preloaded for a goal | yes, the best two that match `triggers` | never; it has no triggers |
| Reached by | the match, or `load_skill` | `load_skill`, when a playbook says "LONG FORM: ..." |
| Limits (tests) | 7,000 characters; the list 5,000 | 22,000 characters (one `load_skill` answer is cut at 24,000) |

On 20 December the 118 KB prompt was divided along these lines. What every goal needs
(the order of work, WORKING A PROBLEM, WHEN THE ROUTE IS BLOCKED, the stop check, the
mock rules, the record, money) stayed in the prompt, 26 KB. The rest went, unchanged, into
eleven `*-reference` playbooks (the rotary motor, preflight, placing parts, bend and joint,
the latch-and-key switch, two-state design, ion-site tools, the hinge build order, switch
evidence, engines, sequence and site checks), and eight new playbooks were written as the
distilled procedure for each. The fifteen longest tool descriptions went the same way, into
three `tool-manuals-*-reference` playbooks, whole, with a short description left on the tool
that names its manual. A line-by-line check against the old prompt found no non-blank line
missing except the ones deliberately rewritten (the numbered list in HOW YOU WORK and the
paragraph on the cardless machine).

With the playbooks off (`PROTEINCAD_AGENT_SKILLS=0`, `?skills=0`) every reference is
appended to the prompt instead, so the run has the same information and differs only in
where it sits and what it costs. That is what makes an A/B on one goal meaningful.

- **In the prompt:** one line per playbook (`PLAYBOOKS`, appended once to the instructions,
  sorted, so the cached prefix does not move).
- **At the start:** `proteincad/agent.py` `preload_skills` matches the goal, and each later
  message from the person, against every listed playbook's `triggers` (whole words, case and
  hyphen blind). The best two are pasted in as a `skills` event (a stop-check-style note,
  not the person), once each, logged and replayed from the log if a provider thread is
  lost. The panel shows "playbooks loaded for this: ...".
- **On demand:** `list_skills` and `load_skill`. Loading one is recorded on the campaign.
- **The same in the page:** `web/src/agent/skills.js` is the browser twin, reading
  `web/skills/index.json`. Missing `skills/` means no playbooks, not a broken page.

### Adding or changing one

1. Write `web/skills/<name>/SKILL.md`. Every tool in backticks must exist and be listed
   in `uses_tools`; there must be `evidence` (a campaign, a document section, a dated
   owner request) and `triggers`. Procedure, not essay: tools in order, what to read in
   each answer, what to decide without asking, when to stop and what to hand over. Keep
   it under 7,000 characters; if it needs more, the rest is a `<name>-reference`
   (`listed: false`, no triggers) and the playbook ends with a LONG FORM line naming it.
   Prose that belongs to one task goes here, not into `web/agent-instructions.md`: that
   file is sent on every turn of every campaign.
2. `python3 tools/export_skills.py` lints (a tool that does not exist, a playbook with no
   evidence, an empty body all fail) and writes `web/skills/index.json`. `--check` is what
   `tools/push-adumbra.sh` runs.
3. `python3 tools/check_agent.py` and `node tools/check_agent.mjs` hold the two matchers
   to the same answer.

### What a playbook is not

Not a place to hide a rule that every goal needs. The stop check, the mock rules, the
rule that a number must come from a tool, and the order of work stay in the prompt,
because a goal that matches no playbook still needs them. The harness refers to some of
them by name, and `check_agent.py` holds a list of phrases that must stay in the prompt
itself (as opposed to being reachable somewhere).

## MCP

`python3 -m proteincad.mcp`, or `./proteincad-mcp` by absolute path from any directory.
Standard library, newline-delimited JSON-RPC over stdio. The repository's `.mcp.json`
registers it for Claude Code in this folder.

- **Tools:** all of `agent_tools.TOOLS`, run through the same `run_tool`, the same
  refusals, the same approval gate. Plus `start_campaign(goal)` (opens a campaign, the
  same directory the panel lists, and returns the matching playbooks in full) and
  `approve_spend(key)`.
- **Spending:** a GPU tool is refused with an `approval_key`; the person approves by
  letting `approve_spend` through in their client's own permission prompt. A client that
  auto-approves every call has decided that for itself.
- **Resources:** each playbook (`proteincad://skills/<name>`), the instructions.
  **Prompts:** each playbook, one slash command away.
- **Records:** every call and result is written to the campaign, so a campaign driven from a
  terminal shows up in the panel's list afterwards. `PROTEINCAD_MCP_CAMPAIGN=<id>` resumes one.
- **Not exposed:** no shell, no file access, nothing that is not already a tool the agent has.

Claude Desktop: `{"mcpServers": {"proteincad": {"command": "/path/to/proteinCAD/proteincad-mcp"}}}`.

Claude Code in this repository also has three project skills of its own in
`.claude/skills/`: `ship-proteincad` (which command puts which change live),
`add-agent-tool` (the five places a tool must agree) and `drive-proteincad` (the MCP
loop). Those are for the coder, not for Bob, and are not served on the site.

## Claude, specifically

What was already there and works the same as OpenAI: adaptive thinking with effort,
prompt caching at three points, server-side fallback on a declined turn, an append-only
thread, progress updates.

Changed 20 December:

- **Web tools.** `web_search_20260318` (was `20250305`), and `web_fetch_20260318` so the
  agent can read a page it was given. **Fetch is off by default**: a page enters the
  conversation whole and is re-read every later turn. `PROTEINCAD_AGENT_WEB_FETCH=1` (or
  `?web_fetch=1` on the page) turns it on, capped at 3 fetches a request and 6,000 tokens a
  page. A refusal moves a model to the older search type first and drops only fetch if that
  is what was refused; the panel lists what was dropped.
- **`record_note` takes `gap`.** The notes Bob wrote about a missing tool were free text
  the owner copied by hand; the `report-a-tool-gap` playbook gives them a shape, and on a
  server campaign `grep -h -A14 '^## gap' data/agents/*/notes.md` finds them.

Deliberately not done, and why:

- **`role: "system"` for the stop-check nudges.** A mid-conversation system message must
  follow a user message; the stop check arrives after an assistant turn, so it would be
  refused.
- **Tool search / deferred tools.** The tool schemas are about 129 KB as sent, roughly 32k tokens a turn
  (cached, so cheap, but they occupy context). Deferring the specialists is a real saving, and also a
  change to how reliably the model finds a tool; it needs a measured campaign, not a guess.
- **Context editing and compaction.** Long campaigns (870 calls) would benefit; the
  thread is append-only by design and the log replay is the fallback. Not touched.

## What has and has not run

- Run: the skills loader, matcher, both agents' wiring, the tools, the MCP server over a
  real stdio pipe (handshake, tool list, a tool call, the approval refusal), and the
  Claude request changes against the stand-in server. `check_agent.py` and
  `check_agent.mjs` hold all of it.
- **Never run:** anything against the real Claude API. No key was available when this was
  written, and the web-tool types were taken from the API documentation. `tools/smoke_claude.py`
  is the real check (three small requests, a few cents): it prints whether the API
  accepted each new tool type, whether the cache was read, and what the playbook index
  costs in tokens. Run it before believing any of the Claude lines above.
- **Never measured:** whether the lean prompt costs anything in behaviour. The prompt
  went from 121 KB to 26 KB and the tool table from 131 KB to 100 KB on 20 December; the
  figures are character counts, and no model has read the new prompt. The thing to watch
  is a two-state or ion goal that started with no playbook preloaded.
- **Never measured:** whether playbooks reduce the owner's interventions. The test is
  the next real campaign: how many playbooks were preloaded, whether `load_skill` was
  called for more, how many stop-check nudges fired, whether the agent pivoted without
  being told. Nothing here changes the harness's stop check.
- Nothing is live. The push block is in [whats-possible.md](whats-possible.md), which
  also says what all of this costs in tokens and how to switch the playbooks off
  (`PROTEINCAD_AGENT_SKILLS=0`, or `?skills=0` on the page) to compare a run without them.
