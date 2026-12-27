# The design agent

Prompt it, and it researches, builds a job, runs it, measures what came back and
hands you a PDB file. It drives the same API the panels drive — there is no
privileged path to the GPU — and it keeps its working-out in a directory, so a
campaign outlives the tab, the context window and this process.

**It runs in two places.** On the website it runs in the page, with a key you
paste in; see [Two agents, one design](#two-agents-one-design). On your own
machine it runs in the server and is switched off until it has a key; the
checklist below is for that one. What each tool has and has not been run against
is in [status.md](status.md).

---

## Start here: switching it on

It runs on **OpenAI or Claude**, whichever you have credit for, and you can hold
both keys and switch under **Provider** in the Agent tab. The six steps below are
written for OpenAI; [for Claude](#using-claude) three things change.

Six steps, about five minutes, and only the first one costs anything.

**1. Put credit on the OpenAI account.** A key on an account with no credit is
not enough — the API bills separately from a ChatGPT subscription. Without
credit every turn fails with `insufficient_quota`, which the panel reports in
those words. [platform.openai.com/settings/organization/billing](https://platform.openai.com/settings/organization/billing)

**2. Make an API key** at [platform.openai.com/api-keys](https://platform.openai.com/api-keys).

**3. Save it to a file outside this repository, and lock it down.**

```sh
mkdir -p ~/.proteincad
printf %s "sk-…" > ~/.proteincad/openai-key
chmod 600 ~/.proteincad/openai-key
```

A file rather than an environment variable, for two reasons: every child process
inherits the environment, and a key typed into a shell outlives the session in
its history. `.gitignore` refuses `*openai-key*` and `*.key` as a backstop, but
the right place is out of the tree entirely.

**4. Start proteinCAD with it.**

```sh
cd ~/Documents/gitclones/proteinCAD
PROTEINCAD_OPENAI_KEY_FILE=~/.proteincad/openai-key python3 -m proteincad
```

**5. Open the viewer — with `?local=1`.**

```
http://127.0.0.1:8080/?local=1
```

This matters in *this* checkout. `web/config.json` exists here because the app
is also deployed, and that file points the viewer at the deployed API on AWS,
which has no agent routes. Without `?local=1` the page falls back to the agent
that runs in the browser: it works, but it asks for a key of its own, keeps its
campaigns in that browser, and uses the hosted GPU and quota rather than the
server you just started.

**6. Agent tab → Test the connection.** That asks the provider which models this key
can actually use and whether the configured one is among them. Worth doing once,
because the alternative is finding out three tool calls into a campaign, where a
wrong model name reads as the agent being broken.

Then type a goal and press Start.

### Using Claude

- **Credit and key.** API usage is billed to an organization in the Claude
  Console, separately from a claude.ai subscription. Max, Team and Ultra plans
  include monthly API credits, claimed on claude.ai. Make a key at
  [platform.claude.com/settings/keys](https://platform.claude.com/settings/keys)
  in the organization that holds the credit.
- **The file and the variable.**

  ```sh
  mkdir -p ~/.proteincad
  printf %s "sk-ant-…" > ~/.proteincad/anthropic-key
  chmod 600 ~/.proteincad/anthropic-key
  PROTEINCAD_ANTHROPIC_KEY_FILE=~/.proteincad/anthropic-key python3 -m proteincad
  ```

- **The model.** With only an Anthropic key it is `claude-opus-5-5` without
  being told. With both keys, press **Claude (Anthropic)** under Provider.

On the website there are no files: press **Claude (Anthropic)**, then paste the
key under **Your Anthropic API key**.

### Giving it a GPU

Steps 1–6 get you an agent that can research, crop, build and validate jobs,
scan landscapes and run designs on the `mock` runner — the whole pipeline, with
placeholder geometry and no GPU. For real RFdiffusion, ESM3 or
Proteina-Complexa it needs a model to run on, and the easiest one is the GPU
you already have: the deployed proteinCAD's.

Signing in makes this copy one of that deployment's users. Same queue, same
quotas, same on-demand instance, same idle shutdown — nothing extra is started
and nothing extra is billed. It appears as a `cloud` runner here.

**On the website**, signed in, open the Agent tab and press **Copy token for
the local agent**.

**On your machine**, in the Agent tab's **GPU** box, paste it and press **Use
the hosted GPU**. That is the whole handshake.

The token is checked before it is kept, so a bad paste is a message rather than
a runner that fails on the first job. It is written to `<data>/cloud-token`
with owner-only permissions, never returned to the browser, and good for about
a month — Cognito's refresh tokens last 30 days here, id tokens 8 hours, and the
refreshing is automatic.

Why a paste rather than a Sign in button: the deployment's user pool registers
`https://adumbra.burakayy.com/proteincad/` as its callback, so a page served
from `127.0.0.1` cannot complete the browser flow. Registering a localhost
callback would make a proper `proteincad login` command possible, and it is a
small CDK change — but it needs a `cdk deploy`, and this does not.

If you would rather not borrow it, the two alternatives are
`PROTEINCAD_EC2_INSTANCE` (an instance this server starts and stops for itself,
which needs AWS credentials and boto3 locally) and `PROTEINCAD_COMPUTE_URL` (any
worker already serving the contract, such as a Colab tunnel).

### Or no GPU at all

ESM3 is served over HTTP by the people who trained it, so there is a fourth
option that involves no GPU anywhere. Get a token from
[forge.evolutionaryscale.ai](https://forge.evolutionaryscale.ai) and write it to
`~/.proteincad/esm3-token` (mode 600, outside the repository, and `.gitignore`
has a `*-token` backstop for the day it is not). A `forge` runner appears, and
on a machine with no GPU it becomes the default — so the agent designs with a
real model rather than falling back to placeholder geometry.

It is the narrowest runner here and the agent is told so in `design_catalogue`,
under `runner_limits`:

- it runs **ESM3 only**. An RFdiffusion job is refused by name, before the
  approval is asked for, rather than quietly run as something else.
- it **cannot fold**. ProteinMPNN and ESMFold are not models it has, so
  `fold_design` is refused too. ESM3 returns its own `ptm` and `plddt` with
  every design, and the agent is told to report those as the model's confidence
  in its own answer rather than as an independent check — because that is what
  they are.

So `forge` designs backbones with a number attached, and closing the loop with
a second model's opinion still needs a GPU. That is a real limit and it is
stated rather than papered over.

The same token works on a GPU box. Set `PROTEINCAD_ESM3_TOKEN` on the worker and
it calls the hosted model instead of loading the 5.5 GB cache — which is 5.5 GB
that never has to be published to S3 first. The local path is unchanged, so the
offline container still works offline.

### First campaign: spend nothing

A campaign that names no runner goes to the best **real** one this deployment
has — `cloud` if you are signed in, else `remote`, else `ec2`, and `mock` only
when it has none. That is `preferred_runner`, resolved once at startup against
the runners that actually built, and `PROTEINCAD_RUNNER` overrides it.

It used to be a constant `mock`, which reads as right and is not: a server with
a working GPU was telling its own agent that placeholder geometry was the house
default, so designing for real was something the agent had to reach for
deliberately rather than the thing that happens by default. Nothing is spent by
this — the approval gate is per job and still asks every time.

To spend nothing, the dry run is `build_spec`, not a mock job. It is free and
instant and it runs the same validator the real job runs, so "accepted" means
accepted. A mock run checks nothing `build_spec` has not already checked and
leaves a placeholder structure behind that can be read later as a result:

> Open 1UBQ, find the hydrophobic patch around L44, and build a binder spec
> against it with build_spec. Tell me the contig and the hotspots it chose.

For the real thing, just ask, and it will pause for approval before spending:

> Design a binder against the exposed face of 1UBQ, fold-check the best designs,
> and give me the one with the lowest RMSD as a PDB.

And the one this was built for:

> Fetch 7CGO, work out which chains are the rotor and which are the axle, scan
> the rotational landscape, and tell me the barrier and whether the period
> matches the symmetry.

---

## If something is wrong

| what you see | what it means |
| --- | --- |
| the panel has a **Your API key** section on a copy you are running yourself | the viewer is talking to the deployed API, so the browser agent is driving. Add `?local=1` — see step 5 |
| "This server does not have the agent API" | the server was started from an older checkout. Stop it and run `python3 -m proteincad` again |
| `insufficient_quota` | the OpenAI account has no credit. Step 1 |
| "this key cannot use 'gpt-5.1'" | your account does not have that model. The message lists related ones it does have; pick another from the Model menu, or set `PROTEINCAD_AGENT_MODEL` |
| "Anthropic says this account has no API credit left" | the key's organization has no API credit. Check Billing at platform.claude.com; a claude.ai subscription on its own does not count |
| "Claude declined this request (… safety check)" | a safety classifier refused the turn and no fallback model took it. Protein work can trip the biology one. Reword, or pick another model under Provider |
| "the model's thread could not be continued" | not an error. The turn was replayed from the campaign record, with older tool results in their short form |
| "no API key is set" | step 3 or 4. The key is re-read when the page is reloaded, so you do not have to restart the server after adding one |
| "that sign-in has expired or been revoked" | the hosted-GPU token is older than 30 days, or you signed out. Copy a fresh one from the website |
| the agent only offers the `mock` runner, or every design comes back as poly-glycine | it has no real runner, so there is nothing else for a job to go to. Almost always an expired hosted-GPU sign-in: `design_catalogue` lists `real_runners`, and if that is empty, copy a fresh token from the website. See *Giving it a GPU* |
| "node is not installed" | the structural tools need it (see *The gap* below). Everything else still works. Install Node.js, or set `PROTEINCAD_NODE` |
| the campaign says "waiting for you" | it wants an approval, or it ran out of budget. Both are buttons in the Campaign section |
| a campaign reopened "blocked" after a restart | normal. It was mid-turn when the process stopped; say anything to it and it continues from the record |

### Settings

All optional; all configuration, never source.

| | | |
| --- | --- | --- |
| `PROTEINCAD_OPENAI_KEY_FILE` | a file holding the OpenAI key | unset |
| `PROTEINCAD_OPENAI_KEY` | or the key itself | unset |
| `PROTEINCAD_ANTHROPIC_KEY_FILE` | a file holding the Anthropic key | unset |
| `PROTEINCAD_ANTHROPIC_KEY` | or the key itself | unset |
| `PROTEINCAD_AGENT_MODEL` | model id; pins it, and the panel says so | `gpt-5.1`, or `claude-opus-5-5` with only an Anthropic key |
| `PROTEINCAD_AGENT_BASE_URL` | API root | each provider's own |
| `PROTEINCAD_AGENT_EFFORT` | reasoning effort: OpenAI `none`…`high`, Claude `low`…`max` | `high` |
| `PROTEINCAD_AGENT_WEB_SEARCH` | let it search the web | on |
| `PROTEINCAD_AGENT_STORE` | keep a thread between turns; off replays the campaign record each time | on |
| `PROTEINCAD_AGENT_TIMEOUT` | seconds per request | 300 |
| `PROTEINCAD_AGENT_MAX_TOKENS` | reply cap; Claude only, and at least 64000 at `xhigh` or `max` | 32000 |
| `PROTEINCAD_NODE` | which `node` to run the viewer core with | from `PATH` |
| `PROTEINCAD_CLOUD_URL` | the hosted API to borrow a GPU from | from `web/config.json` |
| `PROTEINCAD_CLOUD_TOKEN_FILE` | a file holding its refresh token | `<data>/cloud-token` |

`PROTEINCAD_AGENT_BASE_URL` pointing somewhere other than the provider's own
address is deliberately allowed: anything speaking one of these APIs answers,
and nothing here assumes whose it is.

### Choosing an effort

`PROTEINCAD_AGENT_EFFORT` was the only way to set it: the panel printed `effort
medium` in the status line, which reads as a setting, and there was no control
anywhere to change it. The route existed on the server shim and `setEffort`
existed in the browser agent — only the control was missing.

There is a picker now, next to the model, and it follows the same rules: a
preference, remembered across restarts, refused with the reason when the
deployment names one in the environment.

Behind it was a second bug that would have made the control useless. `refresh()`
rebuilds `Settings` from the environment, and it runs whenever the panel asks
about an agent with no key — every page load. The model was already carried
through that rebuild after exactly this bug; the effort was not, so a chosen
effort lasted until the next reload. Nothing had noticed, because there was no
way to choose one.

And the preference file was written as `{"model": name}` over the whole file,
which was fine while the model was the only preference and would have dropped
the effort the first time either changed. It merges now.

### Choosing a model

The menu is built from three things: the key's own answer about what it can
call, the short catalogue in `llm.py`, and whatever is configured right now. The
first wins when it exists, and getting it to exist is the part that kept going
wrong.

Three separate bugs made a newly released model invisible, and each needed its
own fix.

**The list was only fetched when somebody pressed *Test the connection*.** Until
then the menu was `SUGGESTED` — a handful of names written into `llm.py` months
earlier — and nothing in the panel said so. The panel now asks the key once, by
itself, as soon as there is a key to ask with, and labels the fallback *built-in
list, asking the key…* while it waits. A short menu has three different
meanings — no key, not asked yet, and genuinely short — and they are no longer
rendered identically.

**The deny-list matched substrings.** `NOT_AGENTS` exists so that speech, image
and embedding models do not clutter a menu of things that can hold a tool loop,
and it names what a model *is* rather than listing what is allowed, because an
allow-list is how a model released this morning is invisible this morning. But a
substring test calls `aurora-olive` an audio model, because "live" is inside
"olive". It matches whole hyphen-separated words now.

**And it hid what it matched.** That is the same failure mode as an allow-list,
only rarer and therefore harder to notice: these are matched against a *name*,
and a name is not a specification. So nothing is dropped any more —
`sorted_models` returns two lists, and the menu shows the second under *probably
not agents*. Being wrong about a name now costs an ordering rather than a model.

**And when asking the key failed, nothing said so.** `_ensure_models` swallows
its exception on purpose — a key with no credit should not make the whole agent
section fail to load — but it swallowed the *reason* too, so the panel fell back
to the built-in catalogue and looked exactly like an account with nothing newer
on it. It records why now, and the menu says `built-in list: cannot reach
https://… : timed out` instead of silently showing four stale names. A short
menu has four different meanings — no key, not asked yet, asked and refused, and
genuinely short — and they used to render identically.

A fourth thing was not a bug but had the same effect. A family whose name no
version can be read out of used to sort *below* everything, which on a
hundred-model key is the bottom of the menu underneath the models it replaced —
indistinguishable from not being offered. Those sort first now (`UNVERSIONED`),
on the grounds that an unfamiliar shape is far likelier to be new than ancient,
and that the two mistakes do not cost the same.



Two providers, and the model **name** picks between them — `claude-…` goes to
Anthropic over the Messages API, anything else to OpenAI over the Responses
API. Both keys may be set at once, and the one used follows the name, so
switching is a click in the panel rather than an edit and a restart.

One model is not enough for this. Choosing a protocol or reasoning about a
mechanism is a different kind of work from assembling a spec, and putting a
stronger model on the hard half is worth more than any amount of prompting.
The menu fills itself on first load — one `GET /models` per provider per
server start — so it shows what the key actually has without anyone pressing a
button. `llm.SUGGESTED` is only the fallback for before that answer arrives,
and the live list replaces it entirely. There is a text box beside the menu
for any id at all, because a model released this morning is usable this
morning and should not have to wait for a list to be updated. Which provider's
models are listed is the choice of the two buttons above the menu, and a
provider with no key can be chosen: that is how you get to its key box, or to
the variable to set.

### What differs on Claude

**The conversation.** OpenAI keeps it; the Messages API keeps nothing, so
proteinCAD does — the exact messages, appended to and never edited, in
`thread.json` beside the campaign on a server and in IndexedDB in the browser.
Tool results reach the model whole. (Before 16 December every Claude turn was
rebuilt from the event log, where long strings read `<N characters>`.) When the
thread is missing or refused, the turn is replayed from the log instead.

**What it costs.** Instructions and tools are cached for an hour and the growing
conversation for five minutes, so a turn mostly reads from the cache; the
Campaign section shows the share. Effort is the dial that moves the bill, and
`medium` is worth trying on routine work.

**Fallbacks are on.** A turn a safety classifier declines is retried on another
Claude model by the API itself (`fallbacks: "default"`), and the record says
which one answered.

**Progress notes.** What the model says between tool calls appears in the
transcript as it works.

Each of these is dropped and listed in the status line if a model or endpoint
refuses it, so an older model still runs.

Two things that list used to get wrong, and both made the panel look like
proof the account had nothing good: it was cut to the first 60 ids and it was
sorted alphabetically. On a key with 136 models the cut landed on `gpt-5.2`,
so every model newer than 5.1 was simply absent. Now nothing is truncated,
`model_rank` orders by what the version means rather than by spelling, and
`agent_capable` drops the entries that could never drive a tool loop — speech,
images, embeddings, moderation, video — by what they are rather than by an
allow-list, since an allow-list is exactly how a new model stays invisible.

What the two providers do not share is handled rather than hidden:

| | Responses (OpenAI) | Messages (Anthropic) |
| --- | --- | --- |
| server-side thread | yes — only new items are sent | **no** — the campaign log is replayed each turn, which is the same path as `STORE=off`, and prompt caching is what makes it cheap |
| hosted web search | `web_search` | `web_search_20250305` |
| reasoning | `reasoning.effort` | `thinking.budget_tokens`, mapped from the same effort dial |
| reply cap | not required | `max_tokens`, required |

Extended thinking has rules about being handed back its own thinking blocks
beside tool calls, and the campaign log does not keep them. Rather than guess
which turns are safe, it is sent; if the endpoint objects by name it is dropped
by the same degradation path `web_search` uses, remembered, and shown in the
panel's status line.

Two of these degrade rather than fail. If the endpoint refuses `web_search` or
`reasoning` for the chosen model, that capability is dropped and the turn is
retried once; the panel then shows it under `dropped` rather than pretending it
is still on. If the account forbids stored responses, the transcript is uploaded
each turn instead — slower, same answers.

---

**Playbooks, web fetch, and MCP.** Both providers get the same twenty-two playbooks
(`web/skills/`): short procedures, each from something that cost the owner turns,
loaded when the goal or a later message matches and listed in the prompt for the rest
(`list_skills`, `load_skill`), plus sixteen long-form references that only `load_skill`
fetches. The prompt itself is now 32 KB with the playbook list, not 118: what only some goals need
is in a playbook. On Claude the search tool is the newer
`web_search_20260318`, `web_fetch_20260318` can be switched on beside it (off by
default, and capped, because a fetched page is re-read every turn), and a refusal of
either costs only that tool. The same tools can be driven from Claude Code or Claude
Desktop over MCP, behind the same approval gate. None of this has met a real Claude
API yet; what is written, what was tested and how to run the one real check are in
[skills-and-mcp.md](skills-and-mcp.md), and what it is all for, where it works and what it
costs in tokens is in [whats-possible.md](whats-possible.md).

**Long conversations, and a loop of identical refusals.** A conversation that has grown
past about 90,000 tokens (or 40,500 with a cold cache) is folded: every older tool call
becomes one line, the person's messages, the model's notes and the ten newest calls stay
whole, and the provider's server-side thread is dropped so the next turn replays the fold.
It is a deterministic replay of the event log, not a model-written summary, so it costs no
extra call and rebuilds identically after a restart (`proteincad/compaction.py`,
`web/src/agent/compaction.js`). Switch it off with `PROTEINCAD_AGENT_COMPACT_AT=0` or
`?compact=0`. The same call refused three times in a row is no longer run: the second runs
with a note, the third is answered with the same refusal unrun, and the fourth stops the
campaign as blocked. Neither has met a real model; the detail is in
[whats-possible.md](whats-possible.md).

## What it can do

65 tools, each a wrapper around a door that already existed.

**Research** — `search_pdb` (the RCSB's own search API, with titles, method and
resolution), plus the provider's hosted web search when it is available.

**Structures** — `open_structure` (a PDB id, a file from this campaign or any
earlier one, or a design a job produced), `list_library` (everything it can open
by name, results first, each with its author's note), `list_campaigns` (the
earlier campaigns, and what each left), `inspect_site`, `measure_structure`, `crop_structure`,
`strip_ligand` (a copy with named ligands removed and the polymer proved
unchanged: the half of a holo/apo pair that `crop_structure` cannot make, because
it drops alternate conformers), `sequence_identity` (matched-position identity
between a design and its parent, by residue number, refusing rather than
aligning), `make_backbone`.

**Measuring one part** — `symmetry_axis`, `pore_profile`, `residue_geometry`,
`measure_interface`. These exist because a ring with nothing threaded through
it is the thing a symmetry run returns, and every question worth asking about
one had no tool: `assembly_axis` needs two parts and refused a lone ring,
`measure_structure` gives a single centre of mass for the whole assembly, and
asking `inspect_site` for `chain A and within 4.5 of chain B` answers "nothing
matches" when the two do not touch — which reads as a broken query rather than
as the finding. They are all instant, free, and run on the CPU.

`symmetry_axis` says whether a ring really is a Cn and how well its subunits
agree about the axis; `pore_profile` says whether anything could pass down the
middle, which for a rotary motor decides the design; `residue_geometry` puts
every residue in cylindrical coordinates about that axis, so the pore lining is
the smallest radius; `measure_interface` grades a contact on distance *and*
buried extent, because a bare backbone has no side chains and its subunits
genuinely sit four to six angstroms apart.

Sites are written in the viewer's own selection language — `chain A and resi
59-62`, `byres (within 4.5 of resn HEM)` — or as a list of residue labels. That
language is already a text interface to 3D state, which is exactly what an agent
wants.

**Designing** — `design_catalogue` (the same table the Design panel draws itself
from, so a setting that is not in it does not exist), `build_spec`,
`submit_design`, `fold_design`, and `score_site` (PLACER; see
[placer.md](placer.md)).

**Asking whether it binds** — `predict_structure`. Boltz-1 over a design with its
target, any workspace file, or chains it types: protein, DNA, RNA and small
molecules. It is the only tool here that looks at an interface, and its reply
carries one sentence, `reading`, saying which number decided it. A target that
was not itself reproduced is reported as no evidence either way rather than as a
failure. `predictor: boltz2` is the same program's newer checkpoint and the only
one that takes `templates` (a structure to aim at, which is what the two-state
screen needs) or answers `affinity_binder` for one small molecule; it has not run
on hardware here and its numbers are not Boltz-1's. See [boltz.md](boltz.md).

**Putting parts together** — `dock_structures`. RPXDock over two or three files or
designs: a ring, a cage, a sheet, a ring onto an axle. `dry_run` is free and says
which ring was found in each component. Free and local where RPXDock is installed,
and then it does not stop for approval. Its score is not an energy, its reply says
so every time, and publishing a dock says that its interface has no sequence yet.
`dock_guide` is its manual, on the same terms as the one below. See
[rpxdock.md](rpxdock.md).

`rfd3_guide` is the manual for RFdiffusion3, a section at a time. That engine has
eleven protocols and forty settings, most of which take atoms by name, and a
prompt long enough to explain them all would be read on every turn of every
campaign that never uses it. So the prompt says when to reach for it and seven
things that would cost a job, and the rest is a tool call: one file,
`web/rfd3-guide.md`, that both agents read and that a person can.
`tools/check_agent.py` holds it to the code — every setting, protocol and metric
it names has to exist, and every one that exists has to be explained.

**Other states, one residue, an ensemble, an energy** — `other_states`,
`conformational_shift` and `shift_frame` find the second deposited state of a
protein, measure what moved between the two (the rigid parts, the hinge, the axis,
the angle) and write a frame of the path as a file
([conformational-shift.md](conformational-shift.md)). `mutate_residue` puts one side
chain on the backbone as it is and `compare_mutant` reads a Boltz-1 mutant pair
against its wild type: a fit and a prediction, never a stability
([point-mutation.md](point-mutation.md)). `ensemble_check` reads a BioEmu ensemble
against a scrambled control; the sampler itself has never run
([bioemu2.md](bioemu2.md)). `relax_structure` and `structure_energy` are OpenMM, in
the server agent only, through the sibling `simulations` repository
([relax.md](relax.md)). `current_scene` says what is on screen.

**The queue** — `job_status`, `list_jobs`, `cancel_job`, `wait_for`,
`save_result`.

`fold_design` takes a job *or* any workspace file, which is what closes the
loop: a ring assembled with `make_ring` is the deliverable, and until it took a
file the one structure worth folding was the one structure stage two refused.
With a file, `chains` says which to design and the rest is held fixed and seen —
design the ring, let the axle keep its own sequence. `tie: true` makes every
designed chain come back with the *same* sequence, which a ring needs: untied,
N copies get N different sequences, and what comes back is N proteins that
merely share a shape rather than a homo-oligomer that can be made from one
gene.

`tie_groups` is the same idea for an assembly of more than one protein: a list
of chain groups, each sharing one sequence independently of the others. A C8
axle inside a C4 rotor is two homo-oligomers, and neither `tie` (one sequence
across all twelve chains — a different molecule) nor no tie at all (twelve
sequences) describes it. ProteinMPNN's tied-positions file has always had the
general form; only the one-group shorthand was reachable.

There is no target-free restriction left in stage two. A monomer is designed
against nothing and a symmetric ring against its own copies, which are each
other's context — both are ordinary uses of ProteinMPNN, and refusing them
meant the two things this pipeline makes from scratch, a Cn rotor out of
symmetry mode and a single chain out of ESM3, had no stage two at all.

**Assembling** — `make_ring`, `place`, `find_placement`, `merge_structures`.
The first three move chains around inside one file; `merge_structures` brings
separate files into one frame, each with its own transform and optional copies,
which is how an axle designed in one run gets put through a ring designed in
another. It keeps every atom and sequence as it finds them and returns the
chain ids each part ended up with, plus the clash count — a merge that
interpenetrates is not an assembly.

**Linking** — `link_lobes`. Two lobes designed apart and placed where they
belong are two chains, and RFdiffusion builds an output chain from one input
chain, so it cannot diffuse a linker between them (a contig that draws one chain
from two dies on the GPU with `Multiple chain IDs in chain`). `link_lobes` takes
the two lobes in the order the chain runs, writes them as one chain with exactly
the linker's room between them, measures the alpha-carbon gap between the
attachment points, refuses a linker too short to span it (n residues reach at
most (n + 1) × 3.8 Å), writes the contig, and queues a motif job. Because the
room is the linker, the design comes back under the numbers it went out under:
lobe one A1-74, linker A75-86, lobe two A87-152. `attach` is checked, not chosen
— a linker joins the end of a chain and this does not cut a lobe, so an interior
point is refused with the residues that would have to go. `dry_run` does
everything but the job. Nothing about a linker the model returns says it folds or
holds the lobes in the orientation they were placed in; that is stage two's
question, and `fold_design` on the job holds the lobes and designs the linker.

What makes the lobes come back is a fix in the worker, not in the tool.
`place_on_target` used to match the residues a design held to the file it was
sent by chain and number, which is right only for a chain that is held all the
way along. RFdiffusion renumbers a chain it builds from 1, so a held residue in
one is under a different number (lobe two of `A1-74/12-12/A101-166` is A87), and
a job that held part of its own chain came back unplaced, or placed with only
the built fragment returned. It now reads which input residue each held residue
is from the contig, as RFdiffusion's own `ContigMap` lays it out, returns every
chain the model built any of whole, and restores each held residue as the atoms
it was sent with. When the contig cannot be read back — a masked sequence
(`inpaint_seq`) looks built — it declines and says why, rather than guess.

`find_placement` is `place` with the sweep already in it, and it exists because
`place`'s own description ended with an instruction nobody was going to follow
properly: *sweep the radius and keep the smallest that clears*. That is a loop
of tool calls, one arrangement at a time, with no score to rank the survivors
by — so the arrangement that got used was the first one that did not clash
rather than the best one. `find_placement` runs the loop over radius, turn and
rise, scores every arrangement with the same packing measure the rotational
landscape uses, and writes the winner out as a file ready for `fold_design`.

Two decisions in it are worth naming. The winner is applied by handing the
numbers back to `place` rather than by transforming the coordinates a second
time, so the file it returns is the file `place` would return for the numbers it
reports — and `tools/check_agent.mjs` asserts that the arrangement it scored is
the arrangement it wrote, by re-counting the clashes through the other path. And
a part whose centroid is already *on* the axis has its radius left alone by
default: radius here means what it means in `place`, the distance of the moving
part's centroid from the axis, so sweeping it for a ring would shift the whole
ring sideways off its own axle. The reply says which it did, because a default
that silently does nothing is worse than no default.

**`require`, and the gap it closes.** Until 30 Nov 2026 the tool ranked by
packing and returned a shortlist, and that quietly put the caller's own
criterion outside the search. Packing says which arrangements *fit*. Whether the
two carboxylates that have to share a calcium come out four angstroms apart or
forty is a different question, and for a mechanism it is usually the only one
that matters. The only way to ask it was to read the `keep` rows, measure each
with `measure_interface`, find none of the five any good, and sweep again — so a
sweep of two thousand arrangements was decided by whichever five a score that
had never heard of the criterion ranked first. An agent doing that is
hand-checking a shortlist, not searching a space, and it showed up as rounds of
manual re-sweeping in a hinge campaign on 30 Nov 2026.

`require` is a list of conditions measured on *every* arrangement before the
ranking: `max_distance` and `min_distance` between two named sides, and
`min_contacts` within a `cutoff`. A side is named the way `measure_interface`
names one — chain ids, a selection, or residue labels — so the requirement is
written in the same vocabulary as the measurement that checks it afterwards.
`best_clear` then means clash-free *and* meets everything, and every row carries
the numbers it was judged on.

The diagnostics are half of it. When nothing passes, each requirement reports
`across_the_sweep`: the closest, the furthest and the most contacts any
arrangement in the whole sweep reached. That turns "0 of 2085" into which
condition excluded everything and by how much, which is the difference between
the next call being a decision and being another guess. Two shapes are refused
rather than measured: a side straddling the moving and staying parts, whose
distance to anything has no single value, and a sweep whose requirements would
cost more than six hundred million atom pairs — the closest approach is computed
exactly, over every pair, because `max_distance: 12` on two parts forty
angstroms apart is a question with an answer and a cell list only finds what is
inside one cell.

It is not docking. Three parameters in the cylindrical frame of a measured
axis, not six rigid-body degrees of freedom, and a packing score rather than an
energy. For a part that belongs on an axis those three *are* the arrangement,
which is the whole reason it is useful; for a part that does not,
`rotational_case` will have said so first.

**Putting an ion in the file** — `place_ion`. Every reader of a metal site here
reads the ion off the coordinates: `metal_site` refuses a file with no ion in
it, PLACER's `ligand` protocol re-places a ligand that is already there and
cannot dock a new one, and an RFdiffusion3 or RFdiffusionAA spec names a residue
the file has to contain. Nothing could put one there. A backbone from any engine
but those two comes back without the ion it was meant to hold, because the model
cannot see a ligand while it draws — so the only coordinated ion the campaign
record ever measured was a crystal's, and the brief says so in those words.

`place_ion(file, ion, at | position)` writes one HETATM record — element column,
residue name, chain, formal charge — into a new file and reports where it went,
what is nearest, and how many donor atoms are inside the 3 Å `metal_site`
counts. Three decisions are worth naming.

`at` is read **atom by atom**, which is the one place in `core.js` where a
selection is not expanded to whole residues. The centroid of residue 45 is a
point in the middle of residue 45, backbone included, and that is not where its
carboxylate holds a calcium. Measured on calmodulin 1CLL: the centroid of the
six oxygens that coordinate the first EF-hand calcium lands **0.38 Å** from
where the entry puts it, and `metal_site` then reads coordination number 6 and
bond-valence sum 2.20, inside CheckMyMetal's acceptable band. The centroid of
those same five residues taken whole lands 1.69 Å from one of their own oxygens
— impossible, and refused. The reply says how many atoms it averaged for exactly
that reason.

A clash is refused rather than written, and an ion needs its own idea of too
close: a donor at 2.4 Å is the point of the exercise and is well inside the
2.5 Å this build calls an overlap everywhere else. So O, N and S are refused
only below the distance at which one bond would carry the ion's entire formal
charge — R0 − 0.37 ln z, inverting the bond valence `metal_site` sums, 1.71 Å
for calcium–oxygen — and every other element is held off to 2.5 Å. That is a
test of whether the placement is *possible*; whether the shell is any good is
`metal_site`'s question, and doing it twice in two places is how two tools come
to disagree about one file. The refusal names every atom with the distance and
the floor it broke, and the hint depends on what `at` was read as, because
"name the coordinating atoms instead" is only useful advice when they were not
named already.

A refusal of a typed `position` also says where the nearest room is: the nearest
point to the one given that nothing is too close to, how far that is, and how many
donor atoms are within 3 A of it. It is only for `position`. A centroid is what a
selection averages to, not a point anybody chose, and moving it would hand back an
ion that is not at the centroid of what was named under a name that says it is;
the fix for a bad one is a better selection, which the hint says. The search goes
outward in 0.05 A steps along 252 fixed directions, takes the first radius where
any is clear, and among those the one with most room to its tightest floor. It does
not look at donors. A search that picked the point with the most of them, scored
afterwards by a bond-valence sum, would be a measurement that chose its own input.
The donors are counted after and reported, and with none the message says an ion there would sit in empty
space. The point is tested rounded to two decimals, because that is what comes
back, and every suggestion made in measurement (235 of 235) was accepted when sent
back.

Measured on 1CLL with its calciums taken out, calcium put a fixed distance from each
of the four real sites, 240 points a row: refused 0% at 0.25 A, 18% at 0.5 A, 52% at
0.75 A, 73% at 1 A, 82% at 1.5 A, 89% at 2 A. So a coordinate typed to a decimal
place, from anywhere less exact than a tool's own output, fails more often than it
works, and the brief to the agent now says to use `at`. Of the refused points up to
1 A from a site, the nearest clear point was within 1 A of the real site 18 times in
19, after a median move of 0.2 A, since a site is a cavity and the nearest room to a
point beside it is that cavity. Farther out that stops being true: of the 87
refused points up to 3 A away, 18 came back within 1 A of the site while 63 had
four or more donors, because calmodulin is acid all over. The donor count is a
report and not a verdict, and a move over 1 A is flagged as a point probably not
where it was meant. Calcium on a crystal only; no zinc site and no design has been
measured, and nobody has measured whether this makes the agent fail less.

The record goes in after the chosen chain's own atoms, never at the end of the
file. The reader starts a new chain at every change of chain id in file order,
so an ion appended at the end of a multi-chain file is a second chain — and
under chain A's id, a second chain also called A, which every tool that names
chains would then read. The file is otherwise the original text with one line
added: HELIX, SHEET, CONECT and every serial survive, because the only thing
wrong with the file was that it had no ion in it. An mmCIF source — which is
what the RCSB hands back — has no HETATM record to splice, so that one is
written out as PDB first and the reply says so.

The acceptance test is the round trip rather than the record. `tools/check_agent.py`
puts a calcium into apo calmodulin and then runs all three readers on the file:
`metal_site`, the PLACER ligand spec through `validate_spec`, and an
RFdiffusion3 `enzyme` spec naming that ligand, which comes back with the ion as
`Z1` in the document the model would read.

**Two states** — `compare_states`. The viewer can draw this as a slider (Motion
tab, "Two states"); the agent cannot see a picture, so it gets the same pairing
and superposition written down: which residues moved, how far, and how much of
the molecule stayed under an angstrom. `hold_still` is the argument that matters
— superposed on everything instead, two states report their motion smeared over
the whole molecule, and a designed open state comes back in the model's own
frame, so that offset is usually larger than the change it hides.

It also reports `moving_part`, the moved part superposed on *itself*, and
`architecture`, whether the two sides of the split are two lobes or one body with
a selection drawn through it. Both came out of a calcium-hinge campaign on 29
November 2026 whose "open state" was the closed one cut in half and turned by the
40° the agent had typed. The moved part fitted itself at 0.82 Å, so the second
state held nothing the first did not.

That test is a question about one backbone, and it was reachable only through a
second state — so a design had to come back, and an "open" state had to be made
for it, before anyone could ask whether the two-lobe architecture it was built
for ever existed. `measure_structure` now takes `split` (one lobe; the other is
the rest of the polymer) and `against` (the other lobe, when a linker should
belong to neither) and returns the same `architecture` block. One free call, on
the design as it comes back, before a sequence or a fold check.

`switch_evidence` is the gate after that. `compare_states` compares two files;
this asks whether one *sequence* reaches both states, given predictions of it
under each condition. It returns `sc_rmsd_switch`, which is the **worse** of the
two states, whether each condition lands nearer its own state, and a margin over
a decoy; without a decoy its verdict says the design has not been screened. Over
5 Å is not evidence. That campaign's design, scored this way, reached its closed
state at 0.96 Å and missed the open one by 7.48 Å.

**Strain, clashes and buried unsats** — `stereochemistry`. The agent asked for
this one by name: there was no MolProbity and no Phenix here, so a design could
not be checked for the things a reviewer checks first — whether the backbone is
strained, whether atoms sit on top of each other, whether a buried polar has
anything to bond to. It could report a bond-valence sum and a two-state screen
and nothing at all about stereochemistry.

What it is not is the whole design. A clashscore is defined over explicit
hydrogens that `reduce` adds and the radii that come with `probe`; a Ramachandran
or rotamer outlier is defined against reference distributions built from
thousands of deposited structures. None of that is in this build, so none of
those numbers is computed and **none of those words is used**. What is computed
is the geometry they are built on: φ, ψ, ω and χ1–χ4 as angles; non-bonded
heavy-atom van der Waals overlaps as a count and a rate; and buried nitrogens
and oxygens with no partner of the opposite kind nearby. Every threshold is a
convention the reply echoes, and the flags are only the ones that need no
reference data — a cis or twisted peptide bond, a positive φ at a non-glycine, a
χ1 away from every staggered position.

Three things fell out of building it that are worth recording, because each was
a plausible-looking wrong number first.

**An inverted dihedral looks like a dihedral.** The first version computed
(n1 × b̂2)·n2 where the convention is (n1 × n2)·b̂2, which is its negative, so
every angle came back mirrored: calmodulin's helices read φ +60, and 132 of its
144 residues were flagged as strained at positive φ. Nothing about the output
looked wrong. The check that catches it is on real data — a helical protein's φ
are negative — and that is what `tools/check.mjs` asserts.

**φ of +180 and −180 are one angle.** A planar extended backbone was flagged at
every residue until a margin was added, which is now a stated threshold
(`positive_phi_margin`, 30°): a residue measured at +175 is extended, not
left-handed. A synthetic two-residue peptide found this; calmodulin could not,
because nothing in it sits near the wrap.

**A metal is not a clash, and a hydrogen bond is not either.** Calcium sits about
2.4 Å from the oxygens that hold it, which is closer than any van der Waals sum,
so the first run reported calmodulin's four calcium sites as the worst clashes in
the structure. Ions are excluded now, and `metal_site` is what reads them. Two
polar atoms at hydrogen-bonding distance overlap their spheres by construction —
N and O sum to about 3.07 Å and a good hydrogen bond is 2.8 — so those pairs are
listed beside the count rather than inside it.

`interface: {between, and}` is the question a hinge poses rather than a chain:
the buried polars split into the ones buried wherever they are and the ones
buried *by the closure*, exposed when the other lobe is taken away. Those are the
ones a closed state pays for. It is the same pair of selections
`measure_interface` takes, and the two halves may not share a residue.

`backends` is the canonical half, and it is honest about being empty.
`proteincad/stereo.py` will ask `probe` or `phenix.molprobity` for a real
clashscore and PyRosetta for interface dG, per-residue `fa_rep` and its own
buried unsats — each reported absent with the one command that would get it, and
**nothing substituted while it is absent**. Neither has ever run in this project:
PyRosetta is the same install `scan_landscape`'s energy backend waits on, and no
machine here has had `probe`. The availability test is `landscape.pyrosetta_ready`,
lifted out of the landscape scorer so the two cannot disagree about whether
PyRosetta is usable, and the backbone hydrogen bonds come from
`backboneHydrogenBonds`, lifted out of the secondary-structure assignment for the
same reason. Both extractions left their callers' output unchanged, which the
suites assert.

The trap it is built around, and the reason to read `side_chains` first: a
backbone with no side chains cannot fail a side-chain test. Every engine here
returns poly-glycine, so a design before `fold_design` has no χ angles, no
side-chain polars and almost nothing to overlap — and a reply full of zeros reads
as a pass. It says NOTHING TO CHECK instead, and the verdict leads with it.

**Coupled, or two findings** — `coupling_plan`. Everything above is in silico,
and the two gates an ion-gated hinge passes are independent of each other. A
bond-valence sum says the shell is the shape zinc makes. `switch_evidence` says
one sequence reaches both states. Put the two in a report and they read as a
gated hinge; what they are is a protein that binds zinc and a protein that
hinges, and nothing in this build measures that those are the same event. The
agent asked for the experiment that would, which is where this came from: a
distance readout comparing populations under each condition, a binding
measurement that does not go through that readout, and the controls that tell a
real coupling from six other things that produce the same signal.

The reply is two kinds of thing and never lets them be read as one kind.
Computed: which residue pairs across `across` would report the motion, measured
in the predictions that already exist — per condition a range of C-beta distance
over the samples and a range of transfer efficiency, 1/(1 + (r/r0)^6), widened by
the dye's `reach` before anything is called separable, with the overlap reported
when they touch. Also a control pair inside `hold_still` that must *not*
separate, the donor-disrupting mutant's sequence, and the two predictions that
mutant needs as `switch_evidence` decoys. Not computed: `controls`, seven bench
measurements with every row marked `required_not_run`, and a `decision_rule`
that says coupling may be claimed only when all of them hold together.

Three things about its arguments are deliberate. `r0`, `reach` and
`kd_tolerance_fold` are required with no default, because each moves every
number that depends on it — and a dye pair named rather than measured is
refused, since there is no dye table in this build and no paper has been read
into it, which is the refusal `metal_site` makes for an ion whose bond-valence
parameters it does not have. `across` and `hold_still` are required too: a pair
that does not span the boundary is two residues on one lobe, and the control
pair comes out of the rigid one. And separability is judged on efficiency rather
than on distance, because the readout is efficiency: two distances 30 Å apart
that both sit at twice r0 differ in the third decimal place of E, and a ranking
on distance alone would put that pair first. A pair whose conditions both sit
outside 0.1–0.9 is flagged — a band read off the shape of the curve, not out of
a paper.

What it refuses is the other half of what it does. An apo state with the ion
still in the file, naming `strip_ligand`; a pair of states with no ion at all,
naming `place_ion`; one condition, or three; two conditions that expect the same
state; a prediction numbered differently from the reference, rather than
measuring the right-looking distance between the wrong two residues; a label
site that donates to the ion, that sits inside the shell clearance, that is
buried, or that is on the same lobe as the other end — each with the reason and
the number it failed against.

Two things it will not say, in `not_computed` every time. There are no
populations in it: the measurement it plans reports a distance distribution over
many molecules, and what this has is a handful of predicted structures, so
`separable` means those few widened ranges do not touch and nothing more. And it
does not say the mutant loses the site — that is the pre-registered prediction of
the experiment, which is the thing the bench measures.

The donor search is `metal_site`'s own, lifted into a shared `donorShell` so
that the two tools cannot come to different answers about who coordinates the
ion. `metal_site`'s replies and refusals are byte-identical across that
extraction, asserted in `tools/check.mjs` against a fixture generated from the
code as it stood before it. The tool has never been run on a design: there is no
zinc hinge design in this repository, the separable pair in the checks comes
from a synthetic two-lobe hinge built inside them, and the real geometry it is
read on — calmodulin, and the holo/apo pair `place_ion` writes — has one state.

**Switching** — `site_competition`, plus selections everywhere a part used to
have to be a chain. A LOCKR-style switch is a helical core with a latch helix
caged against it and a key peptide that displaces the latch by binding the same
groove harder, and the latch is *a stretch of the same chain as the core*. Every
interface and motion tool here keyed on chain ids, so that question could not be
put to any of them — not awkwardly, at all. `measure_interface`, `normal_modes`
and `site_competition` now take a selection on either side.

Two things fell out of allowing it that are worth recording. Two sides cut out
of one chain are joined by a peptide bond, and 1.3 Å of backbone would otherwise
be reported as the tightest contact a latch makes with its core — so residues
within `skip_adjacent` of the cut are excluded and the count of what was
excluded comes back. And `contacting_residues` used to be keyed by chain name,
which read nicely for two chains and silently lost half the answer when both
sides came out of one: the two keys collided and the second overwrote the first.
It is keyed `between` and `and` now.

`site_competition` is deliberately shaped around what can and cannot be settled.
`groove_overlap` — how much of the core surface the latch sits on the key also
touches — is decisive and geometric: if the key binds a different face there is
no competition and no amount of affinity tuning will make it switch. The contact
comparison is suggestive and is labelled as such. And the ΔΔG the design actually
turns on is not computed at all, for two reasons it states in every reply: there
is no energy function without PyRosetta, and even with one the comparison is not
ΔΔG against ΔΔG, because the latch is tethered and the key is free, so the latch
competes at an effective concentration that lives in the linker rather than in
the coordinates. A tool that quietly compared two interface energies would be
wrong in the direction that flatters the design.

**Bending** — `normal_modes`. An anisotropic network model: one node per
residue at its Cα, equal springs inside 15 Å, nothing else. It is here because
every other tool in this list holds the backbone rigid, and a mechanism is
specified by a *motion* — so until this existed, "does this scaffold hinge
where I need it to" could not be asked at all, let alone before a GPU job
rather than after one.

It takes a selection too, and gained a third motion for it: `open`, which
translates a part straight away from whatever is not moving, along the line
between the two centroids. `slide` and `turn` are measured about an axis and a
stretch of one chain has no symmetry to measure one from; `open` needs no axis,
which is what makes it the coordinate a latch actually has.

It answers two questions off one network. Where it hinges: the lowest modes of
a two-domain protein are its domain motions, `collectivity` separates those
from a terminus flapping, and `hinges` are the residues that stay still while
their neighbours move. And whether a joint is a joint: name the chains that are
supposed to move and it costs a rigid slide along the axis against a rigid turn
about it, which is the question "is this prismatic or revolute" reduced to one
ratio. That half needs no eigenproblem at all — the elastic energy of a named
displacement field is ½uᵀHu, one pass over the springs, exact.

Each mode also says which way it turns, because a guiding potential that swings
one domain against another wants an origin and an axis and only the origin was
obtainable (the mode vectors are not returned). `pivot_centroid` is the centre of
all the mode's hinges; `hinge_axis` is the relative rotation of the two sides of
that point that best fits the mode's displacement field, with `explained` saying
how well. Two sides, not one rotation: a network mode has no net rotation, so
when one domain turns the other turns back and a single fitted rotation comes
out near zero — a clean hinge looks like nothing to it. Fitted, and said to be;
`tools/check.mjs` recovers the axis of a synthetic hinge exactly, and the real
modes of a dumbbell it builds come out at 0.3–0.5 explained, which is what an
elastic network gives for a hinge that also deforms. That axis is also what
`moving` falls back on for a stretch of one chain (the mode in which that part
turns most like a rigid body, named in `joint.axis.source`), where `slide` and
`turn` used to be `null`. `parts` adds a `per_part` number to every mode, the
`per_chain` number for a selection, so the asymmetry between two lobes of one
monomer can be read at all.

**A hinge inside one chain.** `moving` could name a lobe, but it asked a
one-sided question — this lobe turns, the rest holds still — and put the cost and
the overlap of that motion side by side as if they described the same vector. A
candidate hinge reported `slide_over_turn` 5.20 (turning is five times cheaper
than sliding) with `turn_overlap` 0.043 (the soft modes hold none of it), and the
two numbers looked contradictory. They were not: they disagreed about how big the
motion was. A lobe turned about a point also moves its own centre of mass, which
a real mode never does and which costs nothing; the elastic energy is blind to it
and a cosine against the modes, which divides by the whole field, is not.
`hinge: {fixed, moving, pivot}` — three selections on the chain as it is, none of
it cut or relabelled, since the springs across a cut are the hinge — asks the
question properly: the two lobes counter-rotate about the pivot's centroid
(`share` 0.5; 1 is the old one-sided turn), the rigid-body part of that field is
projected out, and cost and overlap are of the same vector.

Counter-rotating is not enough on its own, and that was measured rather than
assumed. On a two-blob test structure 87% of the one-sided turn's squared size is
rigid motion, and counter-rotating only brings it to 76%, so the raw overlap goes
from 0.32 to 0.45; with the rigid part projected out they read 0.87 and 0.91. The
two are close and not equal, because the residues in neither lobe are held still
in both and are not the same share of each field. The old
`turn_overlap` equals the rigid-free overlap times √(1 − `rigid_share`) exactly
(0.9717 × √0.521 = 0.7014, against the 0.7013 `moving` reports for the same
field), which `tools/check.mjs` asserts, so the shortfall is accounted for to
four places and is not a story fitted to the numbers.

For every mode the block gives each lobe's `moves` (`per_chain`'s number) and
`deforms` (the share of its motion that is not a rigid motion of the lobe, a least
squares fit of a translation and a turn about its centroid), the mode's `overlap`
with the requested turn, and `turn`: the screw axis of the two lobes' relative
motion, which is two rigid fits and Chasles' theorem and not a fit to a pivot —
`direction`, the `point` on it nearest the pivot you named, `pivot_offset` (how
far it passes from that pivot, a real test of whether the mode hinges where you
said), `pitch` (0 is a pure hinge) and `kind`. This is the "soft mode's axis" the
brief tells the agent to compose with `group_rotation`; `hinge_axis` was a fit
that had to guess which residues were the two sides. `tools/check.mjs` recovers a
chosen axis, turn, pitch and offset to 1e-5 whether the motion is carried by one
lobe, split evenly, split unequally or drifting.

**What it can and cannot say.** Run on calmodulin's crystal structure (1CLL, the
fixture the linker work uses) with lobes 1–75 and 82–146 and the helix 76–81
between them, at 140 iterations: its three lowest modes are lobe rotations, each
lobe deforming under 0.01 and the screw axis within about 2 Å of the helix — one twist
about the line joining the lobes and two perpendicular bends — and the bend holds
the requested turn at 0.99. That is also the problem. Two rigid lobes turn
against each other about almost any axis through the pivot, so over six modes a
made-up axis `[1, 0, 0]` scored 0.991 as well, and the typical axis 0.992. The
total only says the lobes can turn against each other. So the reply carries
`typical_axis` (the same question over a fixed sweep of 64 axes through the same
pivot) and `reads_as` says an axis is "singled out" only when its best single mode
beats that median by 0.1: the fitted bend does (0.99 against 0.82), the made-up
axis does not (0.73). Two controls say it can say no: one compact domain
(ubiquitin) cut at 33/38, and an arbitrary split inside calmodulin's own N-lobe,
both come back at a best mode of 0.13–0.28 with the screw axes 11–21 Å from the
made-up pivot.

The caveats that remain. With no `axis` it is fitted from the modes, so the
overlap about it is a ceiling and the reply says so; naming the axis the design
means is the test the modes did not write. The thresholds behind `kind` (twist
above a cosine of 0.8 with the line between the lobes, bend below 0.5) and the
0.7 and 0.1 in `reads_as` are rules of thumb, calibrated against nothing but
these two proteins and a synthetic dumbbell, and were set after looking at them.
Nothing here has been run on a
design; a crystal and a test structure are not evidence about one. And it found a
problem it does not fix: at the default step count calmodulin's modes are
unconverged and its third-softest mode (eigenvalue 0.0098) is missing outright:
asked for six at the default the list runs 0.0017, 0.0046, 0.032, 0.053, and
0.0098 never appears. The block says NOT READ YET until
`iterations` is raised to 140, and the default itself is unchanged.

The numerics are in `web/src/core/modes.js` and are checked rather than
trusted: `tools/check.mjs` builds the Hessian column by column out of the same
matrix-vector product the solver uses, diagonalises it densely with the Jacobi
routine the landscape already had, and asserts the Lanczos result is the lowest
six eigenvalues of it — currently to a relative error of 1e-12. It also asserts
the six rigid-body motions cost nothing, which is the test that catches a sign
error in the product, and that ubiquitin's softest mode is its C-terminal tail,
which is the test that catches everything else.

Two refusals in it are the interesting part. A residue with no neighbour inside
the cutoff is a free particle and contributes three more zero modes; a network
in two pieces that do not touch contributes six. Either way the spurious modes
are the *smallest* eigenvalues, which is exactly what a search for the softest
motions returns — so a disconnected ring would be reported as having a
wonderfully soft lowest mode, that being the two halves of it falling off each
other. Both are refused with the pieces named, because by the time it is an
eigenvalue it looks like a result.

### A membrane

Nothing in RFdiffusion or ProteinMPNN knows what a membrane is. For a motor
driven by an ion gradient that is not a detail: the gradient exists *because* a
bilayer separates two compartments, so a rotor designed as a soluble bundle has
no reason to be in one. Left alone that is exactly what the pipeline produces —
a construct with the right shape and no hydrophobic belt.

`membrane` does the one thing that makes the rest possible: it says in
coordinates where the bilayer is. The normal defaults to the assembly's
measured symmetry axis, because a transmembrane rotor turns on the axis it
crosses the membrane along, and the slab is found one of two ways, which the
reply names:

| `how` | when | what it means |
| --- | --- | --- |
| `measured` | the structure already has side chains | the slab position and thickness whose interior is most hydrophobic, found by sliding a slab along the normal over 24–40 Å |
| `assumed` | the backbone carries no usable sequence | a bilayer where one would *have* to be for this to span one. Every protocol here returns poly-glycine until it is threaded, so this is the normal case for a new design — and it is a statement of intent, not a measurement |

The test for "is there a sequence here" is whether any single residue name
accounts for nearly all of it, not whether the alphabet is wide: a deliberate
design can be three residue types and still be a sequence.

Then the slab goes to `fold_design` as `membrane`, and that is the step that
actually designs a membrane protein. ProteinMPNN has one opening through which
anything it does not model can be said — `--bias_by_res_jsonl`, a number added
to every amino acid's logit at every position — so "this residue faces lipid"
becomes "here, push leucine up and glutamate down":

| zone | bias |
| --- | --- |
| hydrophobic core | `AILVFM` +1.0; `DEKRNQH` **−2.0** |
| headgroup band (±5 Å) | `WY` +0.75; `FKR` +0.25 |
| water | nothing at all |

The −2.0 is doing most of the work: burying a charge costs tens of kJ/mol to
desolvate, and that one term is much of the difference between a bundle that
inserts and one that aggregates. The headgroup favours are the interfacial
anchors real membrane proteins are full of — Trp and Tyr sit in the bands, Lys
and Arg reach through them to the phosphates.

The slab is passed as *geometry*, not as a list of residues, and the zones are
worked out in the worker from the coordinates of the file being designed. That
is deliberate: a residue list would have to be indexed the same way
ProteinMPNN indexes the same PDB, and the two disagreeing by one residue is a
bias applied to the wrong position with nothing in the run to show it happened.

### Two states, one sequence

A motor needs two shapes and one protein. An ion-driven rotor has a protonated
state and a deprotonated one with different preferred angles, and the sequence
is the same in both because it is one molecule. Designing against either shape
alone gives a sequence optimal for that one and arbitrary in the other, which
is the quiet way a mechanism stops being a mechanism.

`fold_design` takes `states` instead of `file`: the states go into one file as
extra chains and their corresponding positions into one tied group, so
ProteinMPNN combines the logits before choosing and what comes back scores in
both. It is the same tied-positions mechanism a homo-oligomer uses, saying a
different thing — and the difference matters, because tying all the chains of
both states together as one group would also tie the chains *within* each
state, which is a different and usually wrong claim.

For a rotor, make the second state with `place` (turn it by part of a step): the
two states *are* two positions of rigid chains. For anything that moves within a
chain, sample it instead, with `submit_design` mode `partial` on the first state
at several `partialT` and the most dissimilar result kept. A rotation somebody
typed is not a state, and `compare_states` says so when it sees one.
Corresponding chains must be named
in the same order in every state and be the same length; both are checked
before anything is queued, because the alternative is a GPU run that quietly
ties the overlap and returns a sequence for a protein nobody asked for.

### Mock is not a design method

The `mock` runner builds an ideal poly-glycine helical bundle by NeRF from
ideal torsions and — for a symmetric protocol — copies it about an axis. The
coordinates are real, so every measurement taken on them is true: a mock C10
ring really is C10, really has a measured axis, really has a 36° period. None
of that makes it a design. No model chose the fold and there is no sequence.

It used to ignore symmetry, which was worse than it sounds. The one instruction
a symmetric protocol is *made of* was dropped, so "sample a C10 capsule" came
back as a single 596-residue ribbon — and a ribbon reads as a ring, a shell or
a capsule depending only on what you were hoping for. Now the symmetry is
honoured and every mock design carries `placeholder: true` in its metrics, and
`submit_design` returns a warning saying what mock is.

The failure this guards against is a slow one. A real runner breaks, mock is
the only thing that still answers, and twenty tool calls later the campaign has
an assembly, a symmetry verdict and a contact count — every number true, and
the protein underneath chosen by nothing. In particular `SVD did not converge`
from inside RFdiffusion's sampler is intermittent and seed-dependent, not a
broken install; it now has an entry in the worker's hint table saying so, and
saying that it is not a reason to switch to mock.

**Designing, continued** — `assemble_complex` writes the finished two-part
structure of a binder job into the workspace: the target and the chain designed
against it, in one frame. A binder is diffused in the target's own frame, so
that is an assembly rather than a guess at one, and it is what makes a design
scannable as a rotor against an axle.

**The machine** — `gpu_status`, `gpu_start`, `gpu_stop`, `cpu_start`. The first
three drive an instance this server owns. Jobs sent to the `cloud` runner use
the hosted deployment's instead, which starts and stops itself.

`gpu_status` is also where the agent learns what hardware it has. On the
hosted deployment it carries `gpus` — every instance type the Start button
offers, with an hourly price and, in `cannot_run`, the engines that card is
too old for — and `gpu_cannot_run` for the machine running now. That is a
hardware fact rather than a load problem: an engine listed there will never
start on this machine, so an agent that retries it is burning the budget on a
job that cannot run. The catalogue is `GPUS` in `proteincad/colab_worker.py`,
and it is the single list the panel's menu, this answer and the stack's IAM
policy are all built from.

The agent cannot choose the card — starting and stopping the shared machine is
a person's control, for the same reason there is no stop button — but it does
not have to. Submitting a design starts a machine that can run its engine, so
the expensive card comes up only when something needs it. What the agent
should do is *say* when a run needs different hardware, and why.

`cpu_start` is the exception, and the reason it is one is worth being exact
about. The objection to `gpu_start` on a shared deployment is about ending
somebody's work and about the single card; a machine with **no** card in it
interrupts nothing and takes nothing away from a design. Stage three (PLACER)
is the only thing that runs on one — it picks its own device and its weights
are in the image — so `gpu_status` carries a `cpu` block where the deployment
has that fleet, and the agent may start one. It is charged to the signed-in
person's own daily start quota like every other start, and the tool's own
description carries the arithmetic that should stop it being the default
choice: a card scores a site in two minutes where eight cores take fifty, so
the card is both quicker and cheaper. The cardless machine is for when there
is no card to be had, or when the card should be left to design.

**Motion** — `assembly_axis` (which chains turn against which, and about what
axis), `scan_landscape`, `scan_status`, `landscape_backends`. This is the Motion
tab as a tool, and it is what makes a motor judgeable: a barrier, minima, and a
period to check against the symmetry.

`landscape_backends` is also the honest answer to "can this deployment give me
an energy". `geometric` is always there and measures clash and contact;
`rosetta` is a ddG in REU and needs PyRosetta, which is a 1.5 GB install and a
non-commercial licence on somebody's machine. So its unavailability is a thing
to ask the person for — `python3 -m proteincad.landscape setup-rosetta`, one
command, free, no credentials — and the message says that, because an agent
that treats it as a wall reports "energetic validation blocked" and stops
instead of asking for the one thing that unblocks it.

`assembly_axis` needs two parts by construction. Named a set of chains that
turns out to be the whole structure, it now measures them as one part and says
so, rather than letting its own guess fill in an axle out of the same chains
and refusing with "chain B is in both the rotor and the axle" — a message about
an argument the caller never passed. For a lone ring, ask `symmetry_axis`
directly.

`scan_landscape` scans the axis as well as the angle (`rise_min`, `rise_max`,
`rise_step`), and with the `rosetta` backend takes `repack: true`, which
rebuilds the side chains at every point. That is the difference between an
interface energy and another reading of the same steric wall the geometric
score already gives, and it is why it costs 10-60 s per point rather than under
one. Repacking was previously reachable only by editing a module constant.

**Arrangement** — `place` moves whole chains: a radius from the axis, an angle
about it, a rise along it, or an explicit vector. No design run can put a part
somewhere — `submit_design` builds a chain *against* something and `symmetry`
samples a symmetric set — so "put the stator 28 Å out at 40°, 8 Å up" had no
expression at all, and for a rotary motor that sentence is most of the design.
The axis defaults to the assembly's measured symmetry axis, the same one
`assembly_axis` reports, which is what makes an angle mean the same thing in
both. Note that it is deliberately *not* the long axis `make_ring` turns about:
once the ring exists the stationary part is a disc, and the long axis of a disc
lies in the disc, 90° from the axis the motor turns on. The reply carries the
clash count against everything that did not move.

**The bilayer** — `membrane` finds where a lipid bilayer sits across a
structure, and which residues are in its hydrophobic core, in the headgroup
bands, and in water. See *A membrane* below.

**The record** — `record_note`, `read_record` (this campaign's, or with
`campaign` an earlier one's: what it was asked, what it concluded, how it ended).
Both are read-only on earlier campaigns; see *Building on earlier work* below.

---

## Where the work happens

```
browser (Agent panel)          server                      elsewhere
  prompt ───────────────▶ POST /api/agent
  poll   ◀─────────────── GET  /api/agent/{id}?since=n
                               │
                               ├── llm.py ────────────────▶ the model
                               ├── agent_tools.py
                               │     ├── validate_spec ──▶ JobQueue ──▶ GPU
                               │     ├── ScanStore ──────▶ a scan process
                               │     └── headless.py ────▶ node (viewer core)
                               └── data/agents/<id>/
```

The loop runs on the server because that is where the key, the job queue and the
GPU are, and because a campaign has to survive a closed tab. The panel holds no
state: it shows a campaign and sends it the occasional sentence.

### The campaign

```
data/agents/<id>/
    campaign.json    goal, budget, what has been spent, provider thread id
    events.ndjson    append-only; every message, call and result, numbered
    notes.md         what the agent concluded, in its own words
    files/           its workspace
    artifacts/       what you download
```

`events.ndjson` is the whole synchronisation protocol. The browser holds a
sequence number and asks for what is new; the server never has to work out what
changed. The same log is what the campaign is replayed from when the provider's
stored thread expires — which is a normal event, not an error.

Two consequences worth stating plainly:

- **The conversation is not the state.** The provider's thread is an upload
  optimisation. If it vanishes, the campaign continues from the log.
- **A crash loses at most the step in flight.** A campaign caught mid-turn
  reopens blocked, with a note saying so, rather than appearing to still be
  running.

### What a campaign can reach

A campaign's `files/` is its own, but it is not all it can open. `open_structure`
— and every tool that takes a `file` — resolves a name against, in order:

1. this campaign's workspace,
2. **every earlier campaign on this server**, results first, then working files,
3. the `samples/` and cache directories.

`list_library` lists all of it. The extension is optional, because the names the
agent reads off the scene do not have one: ask for `de_novo_C3_motor_ring` and
you get `de_novo_C3_motor_ring.pdb`, copied into this campaign's workspace. A
name that matches nothing comes back with the names that would have.

This is what makes "carry on from the ring you built last time" a sentence the
agent can act on. It was added after a run where it could not: the model read
the right name off the scene, `open_structure` said the file did not exist, and
two turns in the campaign stopped and asked to be handed the file.

### Building on earlier work

A name is not much to build on. Checked against twelve real campaigns on disk
(17 December), what the library offered was a file name and where it came from.
What each campaign had written about it was on disk and not offered: a result
published with the note *"diagnostic RFdiffusion C4 backbone only: no designed
sequence, not a motor"*, the job that made it, and notes that recorded the dead
end the next campaign then asked to be pointed at. Two campaigns also held
different files called `c10_rotor_ring_tm_seq04.pdb`, one a published result
noted as mock, and a request by name took whichever came first without saying
there were two.

So an earlier campaign can now be found, read and opened from, and the agent is
told to do so whenever the goal builds on earlier work:

| tool | what it does |
| --- | --- |
| `list_campaigns` | the earlier campaigns, newest first: goal, status, date, results, jobs, how many notes. `query` keeps those that mention every word |
| `read_record` with `campaign` | one earlier campaign: its goal, **its own last words**, every note it wrote, its jobs, and each result with its note. An id, the start of one, or a few words of the title; words that fit several campaigns are refused with the candidates named |
| `list_library` with `campaign` / `query` / `limit` | files of one campaign, or those whose name or note matches. Results come before working files, so one campaign's sixty scratch files cannot push another's only design off the list |
| `open_structure` with `file` and `campaign` | that campaign's file, even when the workspace has one of the same name: it arrives under a different name rather than replacing it |

A file taken from an earlier campaign comes back with `from`: the campaign, its
kind (result or working file), the note its author left, the job and design that
made it and what it was made from. If another campaign has a *different* file of
the same name, `from.also_in` says so, and the one chosen is the published result
over a working file, then the newest.

Two rules that were wrong before and are not now. The workspace wins: a name with
no extension (the viewer's own spelling) is matched against this campaign's files
first, so what is on screen is never replaced by an earlier campaign's file of
the same name. And the browser agent resolves earlier campaigns' names in every
tool that takes a `file`, as the server one always did; it used to do so only in
`open_structure`.

What this does not do. Earlier campaigns are read-only, and only the ones this
server (or this browser) holds are reachable. Placeholder geometry stays marked
in the file's header, so a mock design does not become a real one by being
carried forward. And none of it is the `campaigns/` notebook at the repository
root: that is the coding sessions' memory, and the product agent does not read
it.

In the Agent tab, **Build on this** beside an earlier campaign starts the goal
with that campaign's id, so the agent is never left to guess which "previous run"
is meant.

### Deleting a chat

A campaign can be deleted, one at a time, by the person and not by the agent.
There was no way to before: the only copy was the folder under `data/agents/`
(or the page's IndexedDB), and the remedy was `rm -r` on an id.

| where | how |
| --- | --- |
| Agent tab, **Earlier campaigns** | **Delete** on each row. Greyed out while that campaign is working |
| Agent tab, **Campaign** | **Delete** beside Stop, for the one that is open. Hidden while it is working |
| Bob, the **Earlier** list | a small **×** on each row |
| the API | `POST /api/agent/{id}/delete`, answered with what went: `{deleted, title, results, files, notes}` |

Each asks first, in place ("Delete it" / "Keep it"), and says what goes with it:
the transcript, notes, workspace files and results, from this browser or from the
server. It cannot be undone.

What it will not do. A campaign that is **working** is refused (`400`, "stop it
first"), on the server by a live thread and in the browser by a running loop,
because a loop writing to a record whose folder has gone puts half of it back.
The status word is not the test: a server stopped mid-turn leaves `thinking` on
disk with nothing behind it, and that campaign can still be deleted. The server
also checks the folder before removing it: directly inside the store, not a link,
holding a campaign record. In the browser the key is owner and id, so one
account's request cannot reach another's. There is **no agent tool** for it:
the agent cannot delete a record, its own or an earlier campaign's. Once a campaign
is gone it is no longer offered by `list_campaigns` or `list_library`, and
`read_record` with its id says there is no such campaign.

Two things it does not touch. GPU jobs a campaign started are in the job queue,
not in the campaign, and keep their own lifetime. And the repository's
`campaigns/<id>/journal.jsonl` rows point at `data/agents/<id>/events.ndjson`:
delete a campaign that a journal row cites and the row stays, pointing at nothing.
The list in the panel shows the thirty newest; **Show older** reveals the rest of
that thirty.

**Hand over what is loaded** (the checkbox next to the prompt) sends the scene
twice over: once as the description `app.session()` produces, and once as
coordinates — one PDB per loaded structure, chain transforms applied, so the
agent gets the parts where *you* left them, under the names the scene uses. The
coordinates go to disk and never into the model's input; it reads the names from
the scene summary and opens what it needs. Bounded at 8 MB and 12 structures,
and every name is sanitised to something that cannot leave the campaign's own
directory.

### Money

Every tool declares what it costs. `cost: "gpu"` does not run until a human has
pressed Approve, and the approval is keyed on the *arguments* as well as the
tool — saying yes to four designs is not a standing yes to forty.

The cost follows the runner, not the tool: a design submitted to `mock` is local
arithmetic and free, and so is `build_spec`, which is the dry run that actually
checks something. A dry run that stopped for a click would teach everyone to
click without reading.

The budget is a hard stop — turns, tool calls and GPU jobs — and it counts
*attempts*, including failed ones. A model that has found a call it can get
wrong will make it again, and a counter that only moved on success would let
that run until the tokens ran out instead of until the budget did.

`gpu_jobs` defaults to **12** in both agents, raised from 4. The Agent tab and Bob
do not use that default: each sends **4** with a new campaign (the tab has a box
for it), so 12 applies to a campaign started through the API. The reason it was
raised is worth keeping. It is not
the money control — the approval gate is, and it is per job — it is the runaway
control. The budget is reported to the model every turn, and a design plus its
fold check is two jobs, so at 4 a campaign had two attempts and no room to
iterate. An agent that can see it has one job left rationally stops spending
and does its exploring on `mock`, which is exactly what happened: two real
runs hit an intermittent RFdiffusion crash, and the rest of the campaign was
built out of placeholder geometry. Twelve is four cycles.

`Do not ask before spending` skips the gate. It does not skip the budget.

---

## Why a big symmetric job never finished

A campaign asked for a de novo ion-driven rotary motor and spent five GPU jobs
without producing one. It is worth writing down, because four separate things
had to be fixed and only one of them was a prompt.

| Job | What it asked for | What happened |
|---|---|---|
| 2 | C10, `700-750` residues | `ValueError: Sequence length must be divisble by 10`, a minute in |
| 3 | C10, 720, `olig_contacts` | `TypeError: expected Tensor as element 0`, during sampling |
| 4 | C10, 720, 6 designs | killed at the 60 minute wall, partway through design 3 |
| 5 | C10, 720, 1 design | 12x slower machine, cancelled by hand after 81 minutes |
| 6 | ProteinMPNN on the mock ring | succeeded, and meant nothing |

The last row is the one that matters. After four failures the agent reached for
the placeholder ring already in its workspace, ran a **real** ProteinMPNN on it,
and saved the result. Nothing warned, because the mock warning keys off the
runner — which was `cloud` — and the marker the mock writer puts in the header
had already been stripped by `make_ring`, which composes a header of its own.

So the four fixes:

- **Divisibility** (`check_symmetry_divides`). RFdiffusion takes the low end of
  a length range and requires it to divide by the copies. Refused in the spec
  now, naming a length that works.
- **Arithmetic before the GPU** (`_check_it_can_finish`). RFdiffusion denoises
  every copy every step, so symmetry buys no speed: a C10 ring of 72-residue
  subunits costs what a 720-residue monomer costs, and cost goes as the square
  of the total length. 720 residues is ~25 s/step measured, so six designs is
  over two hours against a one hour wall. A job stopped at the wall returns
  nothing, so the hour buys exactly as much as not starting.
- **The rate it is actually going** (`_pace`, reported by `wait_for`). The
  estimate assumes a healthy machine. Job 5 ran twelve times slower than that
  and nothing said so. `wait_for` now reports `seconds_per_step` and
  `projected_total`, which would have flagged job 5 at ten minutes.
- **Provenance that survives the tools** (`mock_design.mark_placeholder`). The
  marker is carried through `crop_structure`, `make_ring` and `place`, and the
  file name convention is read as a second signal. `fold_design` returns
  `placeholder_input: true`, and `save_result` says so on the artifact.
- **Which build of the model code answered** (`colab_worker.code_version`,
  `jobs.Job.worker_mismatch`). The one that ended a campaign. A `cloud` job
  runs a container image built by its own step, so it can be any age at all
  relative to the tools calling it — and a refusal from an older image is
  indistinguishable, from the submitting side, from the model genuinely
  refusing. A standalone oligomer came back with *"the complex holds only the
  binder, so there is no target to design against"*, a sentence the worker had
  by then stopped containing, and the agent could only record the mismatch as
  a hypothesis. Now the worker hashes its own source, every job carries it as
  `worker`, and a job whose build is not this one carries `worker_mismatch`
  naming both and the single command that replaces the image. The agent's
  instructions say to quote it and stop rather than redesign around it, and
  `deploy/aws/status.sh` answers the same question before a card is booted.

  It was half-built. `jobs.Job.worker_mismatch` was a method on the local
  server's job object, and the hosted API -- the only path a cloud job takes,
  and the one the browser agent talks to -- returned `worker` and computed no
  mismatch at all. So the instruction above ("if there is NO `worker_mismatch`,
  the refusal is this code's") was reading a field nothing produced as a
  positive statement that the builds agreed. The first RFdiffusionAA job was
  refused by an image built before that engine existed, for the absence of a
  checkpoint belonging to a different engine, on a mount that held the right
  one -- and was reported as a weights problem. The sentences now live in
  `colab_worker.worker_mismatch` and both back ends call it, with a check that
  the hosted job shape still holds every key the local one does.
- **What the image can run, before a job is submitted** (`model_runner.py
  --report`, `sqs_worker.image_report`, `colab_worker.image_engine_problems`).
  The same fact as `worker`, moved to before the money. A machine runs two
  things built by two commands: `cdk deploy` ships the Lambda and the host
  process, and only `build.sh image` replaces the container the model runs in.
  So the catalogue the panel and the agent draw from could offer an engine the
  image had never heard of. The worker now asks the image at startup which
  engines it actually has an environment for -- which is not the engine table,
  because `WITHOUT=rfaa` ships an image that lists one it cannot run -- and the
  difference becomes a reason per engine in `gpu_cannot_run`, a sentence under
  the panel's engine picker, and `stale_image` in the machine record.

The cost model lives in `colab_worker.py` beside the command builder, calibrated
on that run's own measurements, and `PROTEINCAD_GPU_JOB_SECONDS` is the client's
copy of the worker's `JOB_TIMEOUT`. It is an order-of-magnitude guard, not a
promise — which is why the live rate check exists alongside it.

### A density map sizes the design

The viewer could load EMD-25575 and the agent could not: the handover writes
text, and a map is 32 MB of binary with no chains, no sequence and nothing to
select. `open_map` is the way across — an EMDB id or a workspace file, fetched
server-side through the same cache the viewer uses, handed to the node sidecar
**by path** rather than as JSON, because `io/ccp4.js` is a streaming reducer
and putting the array through a pipe would undo the one property that makes a
244 MB map affordable.

What comes back is numbers, never voxels. The useful one is `holds.residues`:
the volume inside the contour at about 0.81 Da per cubic Å and 110 Da per
residue. That is the setting the campaign kept guessing at — chain length is
what decides whether a job finishes, and a deposited map of the assembly being
designed answers it directly. EMD-25575, the D8-C4 designed rotor at 5.9 Å:

```
envelope  148.5 × 148.5 × 208.8 Å      volume 300,479 Å³
holds     ~243 kDa  ≈ 2,200 residues   (box is 461.7 Å and mostly empty)
```

`structure` on the same call reports the fraction of a structure's atoms
sitting on density above the contour, and says plainly when nothing lands
inside — a deposited map and a model share a frame only when the model was
fitted to that map, so a design built elsewhere scores zero for a reason that
is not about its quality. The scene handover now lists maps too, with the id
to open them by.

### Mock is refused, not discouraged

A campaign that asks for a protein may not use the mock runner at all: not to
design, not to choose a sequence, not to save a result — and not to run a real
ProteinMPNN over a placeholder backbone, which is the form the failure actually
took. `design_catalogue` reports `mock_allowed`. The only thing that permits it
is the person asking for a dry run in those words ("mock", "dry run", "smoke
test", "without the GPU"); bare "test" does not count, because "design a channel
to test my hypothesis" is a request for a protein.

The refusals are hoisted above the approval gate, so a call that cannot run
never costs a decision. Each one says what to do instead, because the honest
failure is a real answer: what was asked for, what was tried, the exact errors,
and what would need to change. A mock backbone cannot be ordered, expressed,
folded or tested — it is not a rough draft of a protein but a different object
in the same file format, and the person cannot tell by looking. That is what
makes handing one back worse than handing back nothing.

One thing that has changed since this rule was written: "no GPU" is no longer a
reason there is nothing real to run. A token in `~/.proteincad/esm3-token` makes
`forge` the default on a machine with no card at all, so the honest answer to
"design me a protein" on a laptop is an ESM3 backbone rather than an apology.
It does not close the loop — see *Or no GPU at all* — and the agent is told to
say which half it did.

### A ring of identical subunits is now folded

Where the machine has Boltz-1 the whole assembly is predicted together and the
metrics say `fold: "assembly"`. What follows is the ESMFold path.

ESMFold predicts one chain from one sequence, so every homo-oligomer used to
come back `folded: false` — the entire validation half of the loop missing for
exactly the assembly a rotor is. When the chains are tied, every subunit carries
the same sequence, so there is one fold to check and it is checked. The metrics
say `fold: "subunit"`: it answers whether the subunit holds its shape, not
whether the interfaces do, and the coordinates stay the whole ring.

### The shape that works

Not one shot. Small subunit, one design per job, then sequence, then assemble:

1. C10 at 40–60 residues a subunit — 400–600 total, ~9–16 minutes a design.
2. One design per job. Six jobs is six chances; six designs in one job is one
   deadline for all six.
3. `steps: 25` while exploring, 50 for the keepers.
4. `fold_design` with `tie: true`, and `membrane` first if it sits in a bilayer.
5. `place` the rotor against the stator, judged by the clash count — rather
   than asking one diffusion run to invent a two-component machine, which is
   not a protocol RFdiffusion has.

---

## The gap, and how it is crossed

The agent lives on the server and the scene model lives in the browser. That is
the part of this problem that gets underestimated: `web/src/core/` is a thousand
lines of geometry — bond perception, DSSP, the selection language, the crop, the
contig builder — and `proteincad/structure.py` is a much thinner parser meant for
measuring rather than editing.

Three ways across: port it to Python and keep two implementations; keep the agent
reasoning over derived facts and leave the browser the only place a scene exists;
or run the JavaScript in node.

The third is what is implemented. Those directories never import three.js and
never import `api.js` — `node tools/check.mjs` has relied on that all along — so
`tools/agent_core.mjs` runs them unchanged behind a one-request-per-process pipe,
and `proteincad/headless.py` is the Python side of it.

So the agent does not get its own crop or its own contig builder. `build_spec`
produces byte-for-byte the spec a person clicking Run would have sent, and then
`validate_spec` checks it like any other. The builder is what makes it correct;
the validator is what makes it safe.

---

## What is deliberately not there

- **An unattended overnight run, on the hosted site.** The hosted agent runs
  in the page (see *Two agents, one design* below), so closing the tab stops
  the loop between steps. GPU jobs keep running — they are queued server-side
  — and reopening the campaign picks it up where it is. What it cannot do is
  take the next decision while nobody is watching. That needs the local agent,
  whose loop is a thread in a server.
- **No sequence screening.** Autonomous generative design wants a screening step
  before anything leaves the system. Nothing here does that yet.
- **The scene is sent, not shared.** `POST /api/session` still throws its payload
  away; the agent gets the scene as a snapshot at the start of a campaign, and
  cannot move anything in the viewer afterwards.
- **No cost in currency.** The budget counts jobs, not dollars. Counting dollars
  means knowing the instance price, which is a deployment fact.
- **No docking.** `place` puts a part at a radius, an angle and a rise, and
  `find_placement` sweeps those three and ranks what clears by packing. Neither is
  six degrees of freedom and neither is an energy, so a placement is a geometric
  arrangement. `predict_structure` can be asked about the interface afterwards,
  and answers with a confidence rather than an affinity.
- **Two states, not a cycle.** `fold_design` with `states` gives one sequence
  that fits several conformations, which is the sequence half of a mechanism.
  `switch_evidence` then says whether that sequence reaches both.
  What is missing is the energetics *between* them: nothing computes the barrier
  from one state to the next, or which direction a gradient drives it. The
  rotational landscape in the Motion tab scans one rigid structure; it does not
  scan a transition between two designed states.
- **The bilayer is a slab, not a membrane.** `membrane` is a plane, a thickness
  and a per-position bias. There is no lipid, no electrostatics across the
  bilayer, and no check that the designed belt is continuous rather than striped
  — so it makes a transmembrane design possible and does not make it correct.
  That judgement is MD's.

---

## Testing it, without a key

```sh
python3 tools/check_agent.py
```

No key, no network, no credit: the provider is a scripted stand-in on loopback,
which is the only honest way to test a loop whose real version costs money per
turn and answers differently every time. It covers the approval gate, the budget,
replaying a campaign whose stored thread expired, the file boundary, every tool
answering, and the real node sidecar against real structures.

This is worth running before you spend anything, and it is what to run if the
agent misbehaves later — it will usually say which part is broken.

### What was verified when this was built

Written down because "it worked when I wrote it" is not evidence anybody can
check later:

- A full campaign driven in a browser against a scripted provider: opened 1UBQ,
  inspected the site, built a spec (contig `A1-73/0 60-80`), queued the job,
  saved `ubq-binder-01.pdb`, and loaded it back into the viewer from Results.
- The motor path on a C6-on-C3 fixture: symmetry measured off the coordinates,
  60° period derived from it, scan run to completion with descriptors.
- The approval gate stopping a GPU run, and a decline reaching the model as that
  call's answer rather than as a failure.
- Three fixes proved load-bearing by reintroducing each bug and confirming the
  suite caught it.

Four real bugs came out of writing those tests: a batch answered by a decline
never reached the model; the expired-thread detection did not match OpenAI's
actual wording; the budget counted only successes, so a model looping on a bad
call ran free; and `guessSplit` returns `{rotor: {chains}}` rather than an array,
which the assembly tool read as a list and would have called every motor "not
splittable".

`mock` is for building *this code*, not for building proteins. It exercises the
whole workflow — spec, transport, placement, metrics — with no GPU and no
money, which is what the suites above use it for. It is not a cheap model and a
campaign has no reason to prefer it: `build_spec` is the free check that a job
is well formed, and everything past that needs a real runner or it is not a
design.

---

## Two agents, one design

There are two agents now. They are the same agent in every way that shows.

| | on a laptop | on adumbra |
|---|---|---|
| the loop | a thread in `python3 -m proteincad` | this browser tab |
| the key | a file you own, read by the server | typed in, held in the page |
| the prompt | `web/agent-instructions.md` | the same file, fetched |
| the tools | `agent_tools.py` | the same schemas, from `agent-tools.json` |
| the geometry | `web/src/agent/core.js`, via node | `core.js`, imported |
| the GPU | your runner, or a borrowed cloud sign-in | the hosted API, with your quota |
| the record | `data/agents/<id>/` | IndexedDB, keyed by Cognito subject, and mirrored to the account while signed in |
| closing it | keeps going | stops between steps; resumes when reopened |

Three things are deliberately one copy rather than two, because they are what
an agent *is* and two of them would be two agents:

- **the prompt.** `web/agent-instructions.md`. `agent.py` reads it off disk;
  the page fetches it. It used to be a 435-line string inside `agent.py`.
- **the tool table.** `web/agent-tools.json`, generated by
  `python3 tools/export_agent_tools.py` from `agent_tools.py`, which stays the
  source of truth. `tools/push-adumbra.sh` refuses to publish a stale one, and
  `tools/check_agent.mjs` fails if a schema has no body behind it.
- **the geometry.** `web/src/agent/core.js` was `tools/agent_core.mjs`; that
  file is now a forty-line stdin/stdout shim over it. Both agents run the same
  crop, the same contig builder, the same symmetry measurement.

What is genuinely different is listed above and nowhere else. The honest ones:
PyRosetta cannot be reached from a browser, so a hosted `scan_landscape` is
geometric only and `landscape_backends` says so in those words; there is no
`mock` runner on the hosted API, which is the right way round; and
`gpu_start`/`gpu_stop` refuse, because a shared stop button is a way for one
signed-in person to kill somebody else's run. `cpu_start` goes the other way
— it refuses *locally*, where PLACER runs in a virtualenv for nothing, and
works on the hosted deployment, where the alternative is paying for a card to
do arithmetic that needs none.

### Where a hosted campaign is stored

In the browser, in IndexedDB, under `proteincad-agent`:

```
campaigns   the record: goal, budget, spend, status, thread id, notes
events      append-only, keyed [owner/id, seq] — the transcript
files       the workspace: structures fetched, crops, rings
artifacts   what you download
```

Everything is keyed by `owner/id`, where owner is the Cognito subject — so two
accounts sharing a browser keep separate sets, and signing out hides yours
rather than merging it with the next person's. `tools/check_agent.mjs` asserts
that one account cannot read the other's workspace.

It is not encrypted, and the panel says so rather than implying a safety it
does not have: IndexedDB is walled off per origin, which is the boundary, and
anyone with the machine unlocked is the person whose campaigns these are. The
same trust boundary as `data/` on a laptop.

IndexedDB is the working copy and, since 19 December 2026, no longer the only
one. While somebody is signed in, `web/src/agent/sync.js` keeps the account's
copy: the part of this section that used to say "it is per browser" and "nothing
syncs it" is gone, and the reasons it said so are still worth knowing, because
they are what the design pays for.

**What is kept, and where.** Per campaign, under `accounts/<sub>/campaigns/<id>/`
in the site's bucket: `state.json`, `thread.json`, `events/<first>-<last>.json`
(immutable segments, so a retry writes the same bytes), `files/<name>` and
`artifacts/<name>`. An index row per campaign and one row of settings sit in the
`Accounts` table beside the sealed API keys. The browser uploads each object
straight to S3 on a presigned POST signed for that name and size; the API
function never carries the bytes (`tickets` signs, `commit` lists S3 and records
the true size). Nothing but the signed-in person's own prefix can be written, and
only `ApiServiceRole` holds the rights (`tools/check_stack.py` asserts that
`Submit`, the waker and the worker have none).

**What it costs the person, in words.** What you asked and what the agent
answered is now in your proteinCAD account. It was not, and the panel and docs
used to say so. API keys are not in it: they have their own route, table and
KMS key, and a test (`check_agent.py`) fails if `sync.js` can name one.

**Studying chats later.** Three additions, made so that inputs can be set
against outcomes. A `result` event whose timeline form is shortened also carries
`full`, the text the model was sent (cut at 24,000 characters). The record holds
`effort`, `prompt_id` (changes when the instructions or tools do), `tools_used`,
`failed_calls` and `last_reply`. Each index row holds `outcome`: those facts as
compact JSON, at most 1,200 characters, so chats can be compared by reading the
`Accounts` table alone. None of this says whether a chat went well; nobody
records that judgement. Chats saved before this have none of it, signed-out
chats are never sent, and deleting a chat removes it.

**Which copy wins.** `state.rev`, a counter, never a clock. A device remembers
the revision it last had in step with the account; if the account has moved
since and this device has nothing unsaved it takes the account's copy, and if
both moved the device keeps its own and says so (the later save wins; there is
no merge). A campaign another device committed in a live status within three
minutes cannot be driven from this one, because two laptops running one
campaign would interleave its transcript; the refusal says how long ago it
last saved.

**What stays local.** A file over 25 MB, which the panel names. Campaigns
made while signed out are carried to the account the first time somebody signs
in on that browser. The sign-in itself stays in `sessionStorage`, so a laptop
restart asks for sign-in again, and then everything is there.

**Deleting** removes the account's copy first. If that fails nothing is
deleted anywhere, because deleting only the browser's copy would bring the
campaign back at the next sign-in.

A browser may still evict the working copy: the agent calls
`navigator.storage.persist()` at startup, which Chrome and Firefox grant to a
site you actually use. Signed in, that now costs a download, not the work.
Signed out, clearing site data removes it, and results should be downloaded.

### Your key, and what it costs

The key is yours. It goes into the box at the top of the Agent panel, and the
page uses it in exactly one place: the `Authorization` header of a request to
OpenAI or Anthropic. It is never put in a URL, never written into a campaign,
never logged. `tools/check_agent.py` asserts that against every file under
`web/src/agent/`, by shape rather than by prefix.

**Since 19 December 2026 there is one exception, and it is opt-in.** Signed in,
you can keep a key with your account (a tick box, on by default there) so that
it is waiting on any laptop you sign in on and survives a restart. Then
proteinCAD does hold it:

- Three routes, on the `api` function only: `GET /account/keys`,
  `POST /account/keys/{provider}` and `POST /account/keys/{provider}/delete`.
  The owner is the Cognito subject on the verified token. There is no field in
  which to name another.
- Sealed with a KMS key (`alias/proteincad-accounts`, rotating, about $1 a
  month) before it reaches DynamoDB, bound to its owner and provider, so a
  sealed value copied into another row will not open. It lives in its own
  table, `Accounts`, which has no expiry.
- Only the `api` function holds `kms:Decrypt` or the table. The GPU worker, the
  `submit` function and the waker hold neither, and `tools/check_stack.py` reads
  the rendered policy to prove it. It is in no job, spec, log line or error
  message; `tools/check_cloud.py` looks in each.
- Prompts and replies still go from the page to the provider. proteinCAD holds
  the key and nothing that was done with it.
- A deployment without the routes (one not yet redeployed) answers with a
  network failure the page reads as "keep it on this device, as before".

The account copy has to be decrypted for the page to use it, so a copy of the
key is in memory in the tab once fetched; and whoever administers the AWS
account can in principle use the KMS key. Both are the ordinary cost of "any
laptop can use it". The mitigation is the same as it ever was: a key scoped
and budgeted for this.

This works because both providers serve CORS to browser callers:

```
api.openai.com/v1/responses     access-control-allow-origin: *
api.anthropic.com/v1/messages   the same, with the direct-browser-access header
```

Where it rests is your choice: this tab (`sessionStorage`, the default), this
browser (`localStorage`), or, signed in, your account. The first two are not
encrypted. The real mitigation is the one
the provider gives you — a key scoped and budgeted for this, revocable in a
click — and the panel links to that page.

**The model bill is yours. The GPU bill is the deployment owner's.** Those are
different bills and only the first one follows the key — which is why there
are two tiers of allowance, set in `cdk.json`. **As shipped (20 December 2026)
the guest tier is zero, which closes the GPU to everybody who is not an owner**:
no job, no fold, no machine start, no weights download, a 403 that says the GPU is
not open to the public yet and that it will not change by trying again. It is a
different answer from a quota (a 429 that resets at midnight) on purpose: the
agent waits on a 429 and stops on a 403, and the prompt tells it so. The page
reads `quota.closed` and `quota.notice` and disables Run in the server's words;
`GET /health` carries `open_to_public` for the signed-out page. Raise the two
guest numbers to open it again.

| | owner | guest |
|---|---|---|
| jobs per day, each | none while `ownerQuotas` is `off` (else `dailyJobs`, 20) | `guestDailyJobs` (**0**) |
| jobs at once, each | none while `ownerQuotas` is `off` (else `concurrentJobs`, 2) | `concurrentJobs` |
| designs in one job | `ownerMaxDesigns` (64) while `ownerQuotas` is `off` (else `maxDesigns`, 8) | `maxDesigns` (8) |
| machine starts per day, each | none while `ownerQuotas` is `off` (else `machineStarts`, 5) | `machineStarts` |
| jobs per day, all of them together | — | `guestGlobalDailyJobs` (**0**) |
| the deployment's ceiling | `globalDailyJobs` (100) and `globalDailyLaunches` (20), which apply to both |

**The owner has no personal cap (20 December 2026).** Twenty jobs a day and two at a
time stopped an agent from finishing an experiment, so `proteincad:ownerQuotas` ships
as `off`. It lifts the three personal limits for a verified owner and nobody else,
and only when the value is exactly `off` and there is an owner list; anything else,
including a typo, keeps them. The page then says "no daily or at-once limit on this
account" instead of "N of 20", and the campaign is no longer cut to what is left of
the day (`quota.unlimited`; the server sends `null` for the numbers, so nothing can
do arithmetic on them). The two deployment-wide caps still bind the owner, the
waker keeps its own start cap, and the campaign's `gpu_jobs` budget and the approval
click are unchanged.

**How many designs a job holds is the agent's call.** The old eight was a guess made when
the site was open to anyone, and cut a job to about a fifth of what the one-hour wall
allows. The real bound is time: a job still running at the wall returns nothing, so the
hosted API now refuses an RFdiffusion job its calibrated estimate says cannot finish
(before a card starts, in the free `build_spec` dry run too) and names the count that
fits. The agent is told to take the smallest of what the question needs, what fits in
40 minutes, and what a one- or two-design pilot's measured seconds allow for the engines
with no estimate; to batch rather than split, since every job pays the model load again;
and that unneeded calls are a cost on the person's own model bill.

With the server not refusing, **the agent is the cap**, and it is told so: the
`YOU ARE THE CAP` paragraph of MONEY AND HONESTY in `web/agent-instructions.md`
(one written question per job, free tools and `read_record` first, one probe then
scale, designs in a job rather than jobs in a queue, one machine, stop at the answer,
say what was spent) and the playbooks `capacity-and-cost`,
`stall-recovery-and-unattended`, `preflight-and-triage`, `real-design-contract` and
`goal-to-protocol-brief`. It replaces "if you are unsure whether to spend a job,
spend it", which was written to stop campaigns finishing on `mock` and had become
permission to roam. What the rule must not do is the other thing: turn thrift into a
placeholder, or into asking leave for a job the plan already justifies. Neither is
measured on a real model yet; `tools/check_agent.py` only holds that the words are
there.

An owner is an email address on `proteincad:owners`, a comma-separated list.
Addresses rather than Cognito subjects, because a subject does not exist until
the account does; the address is safe to key on because the pool verifies it
with a code to the inbox and makes it unique, so it cannot be claimed by
somebody who does not hold it.

The guest pool sits *inside* the deployment ceiling rather than beside it, so
what this can cost in a day is still one number. Its point is ordering: ten
strangers cannot spend the whole day's budget before the person paying for it
has run anything.

It fails towards `guest` in all three of the ways it can be unsure — address
not listed, no `email` claim on the token, address not verified — because
guessing small costs somebody a smaller allowance and guessing large costs
somebody else money. The claim is only on the **id token**, so a client that
sends an access token is a guest no matter whose it is; that is the realistic
misconfiguration, and `GET /jobs` reports `quota.tier` so it shows up as a
word in the panel on the first job rather than a mystery on the third.

With no `owners` set there is no "everyone else", so the tier does not exist
and one allowance applies to all — which is what this was before.

```sh
npx aws-cdk@2 deploy -c proteincad:owners=you@example.com,colleague@example.com
npx aws-cdk@2 deploy -c proteincad:guestDailyJobs=1 -c proteincad:guestGlobalDailyJobs=4
npx aws-cdk@2 deploy -c proteincad:openSignUp=false   # or close it entirely
```

The agent reads this before it starts a campaign and cuts the campaign's own
GPU budget to what is actually left, so a guest gets a campaign that plans for
two runs instead of one that plans for twelve and takes a 429 on the third.

### Testing the hosted agent before publishing it

The browser agent runs against a local server too, which is the cheap way to
exercise it:

```sh
python3 -m proteincad                  # has the agent routes, so IT drives
```

To make the *browser* agent drive on a laptop, point the page at a deployment
(`web/config.json`) and open it normally — the rule is one line in `app.js`:
if `GET agent` answers, the server drives; otherwise the page does.

```sh
node tools/check_agent.mjs             # the browser agent: no key, no network
node tools/check_bob.mjs               # Bob, against a stand-in DOM
python3 tools/check_agent.py           # the local agent
python3 tools/check_cloud.py           # the hosted API
```

---

## Putting the panel on the live site

The Agent tab is part of `web/`, so it goes live with everything else:

```sh
cd ~/Documents/gitclones/proteinCAD
bash tools/push-adumbra.sh --check     # portability check, changes nothing
bash tools/push-adumbra.sh             # vendor web/ into the Adumbra site
```

The check now also verifies that `agent-instructions.md` and
`agent-tools.json` are both present and that the tool table matches
`proteincad/agent_tools.py`, because a stale copy of either is the quiet
failure: the page still loads, and the agent is simply a slightly different
agent from the one that was tested.

Nothing secret ships: no key is in the repository, and `push-adumbra.sh`
checks that `config.json` carries no credential as one of its own tests.

The page and the stack are separate deploys. A change to a route the agent calls
needs the stack as well:

```sh
cd deploy/aws/cdk && source .venv/bin/activate
npx aws-cdk@2 deploy
```

That does **not** rebuild a container. `deploy/aws/worker/build.sh image` and
`build.sh core` do, and are needed when `proteincad/colab_worker.py` changes.
