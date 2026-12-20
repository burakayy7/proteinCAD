# What proteinCAD can do, and what has actually run

Checked on **29 November 2026** against the code, the AWS account and the hosted
job table. Every other document says how a thing works; this one says whether it
has ever worked, so a claim of "unrun" lives in one place and can be corrected in
one place.

To re-check it: `deploy/aws/status.sh` for the deployment,
`AWS_PROFILE=proteincad python3 tools/why_rfaa_failed.py` for the last ligand
job, and the job table itself for everything else. Job records expire after 30
days, so absence from the table is only evidence about the last month.

## Running in the browser, with nothing behind it

| | |
|---|---|
| Structures and EMDB density maps | works, on the website and locally |
| Styles, selection language, measuring, moving, rings, export | works |
| Local unfolding landscape (two models) | works |
| Rotational landscape, geometric score, 1-D and 2-D (`rise ±`) | works |
| Two-state slider | works |
| Torque, step, work, stiffness, axial force and travel | works, in the scorer's units: arbitrary unless PyRosetta scored the scan |
| Normal modes, placement search, switch checks | works, **through the agent only**; there is no panel |
| The agent, on the website | works, in the page, with your own OpenAI or Anthropic key |
| Campaigns and settings, kept with your account | **written, tested on stand-ins, not deployed (19 Dec).** While signed in, `web/src/agent/sync.js` saves each campaign (record, transcript, files, results, conversation) to `accounts/<sub>/campaigns/<id>/` in the bucket on presigned POSTs, with an index row per campaign; another laptop restores it on open. Seen: `check_cloud.py` (970) over fake DynamoDB/KMS/S3 (isolation, quota and guest tier, size ceilings, pagination, delete, 501 when not set up); `check_stack.py` (232) on the rendered template (only `Api` can touch `accounts/`, nothing under it expires, CORS gained `POST` and nothing else); `check_agent.mjs` (707) for upload, restore, failure and retry, over-quota, a 26 MB file, one-device-at-a-time, delete that fails, settings that exclude keys; and a **real Chrome tab against the real handler** with a stand-in S3 that enforces the policy: created a campaign, wiped every local byte, the campaign came back from the account with its file, binary file, result and conversation, another account saw nothing, delete removed the account's copy first. **Not seen:** a real S3 presigned POST from a browser (boto3 is not installed here; the bucket CORS and policy handling are the stand-in's), a real Cognito token, two real devices at once, or a bill. **A page pushed before the deploy** is quiet: a 404 (no such route) or 501 (nowhere to keep anything) from the index turns the mirror off with no error and no retries, and the panel says campaigns stay in this browser; checked with the real client against a real `Response`, not seen against the live API. The live site was in exactly that state on 19 Dec: an earlier build of this code went out at 17:08, and the deployed API answered 401 for `/account/keys` and 404 for `/account/campaigns` and `/account/prefs`. **Known edges:** two devices that both change a campaign while apart do not merge, the later save wins and the panel says so; a campaign that passes 2000 objects stops saving and says so; a theme or model restored from the account takes effect on the next load, not the first |
| Your API key, kept with your account | **written, tested on stand-ins, not deployed (19 Dec).** Three routes (`GET /account/keys`, `POST /account/keys/{provider}`, `.../delete`) on the `api` function, values sealed with a KMS key into their own DynamoDB table. Seen: `tools/check_cloud.py` and `tools/check_agent.mjs` against fake DynamoDB and a fake KMS; the rendered template through `tools/check_stack.py` (only `Api` holds the table and `kms:Decrypt`, and the check fails when `Submit` is given the key); and a real Chrome tab against the real handler over HTTP, signed in as two made-up accounts: saved, survived wiping every local byte, was invisible to the other account, and Forget removed it server-side. **Not seen:** a real KMS call, a real Cognito token, or the deployed API. Nothing is live until `cdk deploy`; a viewer pushed first falls back to keeping the key on the device |

## Design engines

"Hosted" is the deployment behind adumbra.burakayy.com. The RFdiffusion, ESM3 and
ESMFold rows ran on the classic image from 22 October, on both cards. `build-25` replaced it on
28 November, and of what is in that one only PLACER has been tried.

| engine | protocols | hosted | anywhere else |
|---|---|---|---|
| RFdiffusion | 6 | **runs.** `monomer`, `motif`, `symmetry` in the last 30 days | Colab, a worker of your own |
| RFdiffusion3 | 11 | **runs.** Three `motif` jobs on a T4 on 29 Nov, 200 steps at 140 residues: 2, 3 and 6 designs in 86, 156 and 217 s. The other ten protocols have not run on CUDA | all 11 on an Apple M4 |
| ESM3-open | 5 | **runs.** `generate` and `motif`, from local weights, 22 Nov | the `forge` API |
| RFdiffusionAA | 2 | **has never produced a design.** Five attempts, 27–28 Nov. The last got as far as building the sampler and died on a read-only cache directory. That is fixed in the code and the image has been rebuilt since; it has not been tried again | refused on a Mac |
| Proteina-Complexa | 3 | **has never produced a design.** One attempt, 24 Nov: `Environment not initialized`. Fixed in the code since, not tried again. Needs a `g6.xlarge`. Only `binder` has weights published | – |

## The stages after a backbone

| stage | model | hosted |
|---|---|---|
| sequence | ProteinMPNN | **runs** |
| sequence, seeing the ligand | LigandMPNN | **fails hosted: its weights were never published.** Runs on an Apple M4 (30 Nov), through the app's own job queue: sequences for a haem-bound chain and a tied ring, held residues kept, all four checkpoints, a bilayer bias. **1 Dec, the hosted T4:** three jobs naming it (Bob, campaign "when the gpu is ready, then,") each failed in about 32 s with `the weights manifest has no 'ligandmpnn'`. The code and image were current (`stale_build` and `stale_image` false); the 42 MB checkpoints were not in the bucket, which `build.sh weights ligandmpnn` puts there. No job has reached the container, so whether the image's `mpnn` package imports is still unknown, and no CUDA card has run it. **1 Dec, status:** a model with no record on the machine read `absent` both when its weights were unpublished and when nothing had asked for them yet, which is what cost Bob a campaign. The machine now says what the bucket lists (`published` on its record), every model carries `availability` (`published`, `not_published`, `unknown`, or what the record already said), and `ligandmpnn_status` gives one of `ready`, `not_yet_used`, `not_published`, `image_cannot`, `fetching`, `failed`, `unknown`. Tested against the fake AWS, both ways round; not yet seen on a live machine. It runs inside RFdiffusion3's environment, so it adds no image layer. See [ligandmpnn.md](ligandmpnn.md) |
| fold check | ESMFold | **runs.** 24 Nov: 0.45 Å / pLDDT 92 and 0.79 Å / pLDDT 95 on two designs |
| fold check | Boltz-1 | **runs.** One job, 29 Nov, over a two-state design: 53 Å from the backbone, pLDDT 71, so the design failed the check |
| predict a complex | Boltz-1 | **runs.** Four jobs, 29 Nov: two 140-residue designs, each with and without calcium, two samples a job, 89 s a job. No protein–protein interface has been predicted on it yet |
| score a site | PLACER | **runs; `pocket` only.** One job succeeded 30 Nov on a T4 (worker `eab185ebf93e`): site B-36, 30 samples, 3 kept, best prmsd 0.52 Å, 13 minutes from submit on a new split-boot machine. `pocket` excludes ligands, so it says nothing about a bound ion. `ligand` has not run on CUDA since the 29 Nov job failed with `KeyError: 'N'` (three libraries openbabel needs, plus a second fault that rejected most PDB entries with a ligand; both reproduced and fixed). **The fix is not in the live image:** `build-25` is from 28 Nov and the libraries were added to the Dockerfile on 30 Nov (commit `0e19270`), so `ligand` on any molecule would fail the same way until `deploy/aws/worker/build.sh image` is run; checked by dates, not by running it. **1 Dec: a single-atom ligand is refused by name at submission**, on every route that reaches PLACER, with the residues that hold it listed nearest first and `pocket` named as the protocol to use instead (a lone atom reads prmsd ≈ 0.2 wherever it is). Both protocols run on an Apple M4 over ten inputs. See [placer.md](placer.md) |

## Putting parts together

| | model | hosted | anywhere else |
|---|---|---|---|
| dock into a ring, cage, sheet or onto an axle | RPXDock | **never run.** The routes, both images and the tables are written; none is deployed or published | every protocol on an Apple M4, 30 Nov, with the `ilv_h` table; two with `ailv_h`. `afilmv_ehl`, the only table that sees beta sheet, has never been loaded. See [rpxdock.md](rpxdock.md) |

Two things nothing here computes: an affinity, and whether a design works in a
tube.

### Criteria inside the sweep, 30 November

`find_placement` ranked arrangements by packing and returned a shortlist, which
put the caller's own criterion outside the search: the only way to ask "and the
two donors that share the calcium must end up within 5 Å" was to read the five
rows the ranking returned, measure each with `measure_interface`, and sweep
again. It now takes `require` — conditions tested on every arrangement before
the ranking.

| | state |
|---|---|
| `require` on `find_placement`: `max_distance`, `min_distance`, `min_contacts` between two named sides | in the tree, 17 checks in `tools/check_agent.mjs`. Reaches the browser agent with `tools/push-adumbra.sh`; the Lambda does not run this code and needs no deploy |

Measured on the C4 rotor fixture (`data/agents/345cad555c8642f3`), one subunit
placed against the other three, a whole turn at 30°: **192 arrangements, 83
clash-free, 60 of those** also keeping A10 at least 25 Å from C10. The
best-packing clear arrangement, score −4.88, does **not** meet that; the best
that does scores −1.85. Those two numbers are the whole point — before this, the
first one was the answer and nothing in the reply said the criterion had been
missed.

Cost: 192 arrangements with two named residues a side is 180 ms, the same as the
sweep without them. A named site against a whole chain over 3231 arrangements is
1.6 s. Two whole chains over the same sweep is 2.2 billion atom pairs and is
refused, with the spelling that is not.

## The agent

55 tools, the same set for the server agent and the browser one. Twelve campaigns
from October are written up in [`report/`](../report/README.md), and their
finding still stands: of 68 structures they produced, **one** was a complete
design. A later one, on 29 November, designed a calcium hinge whose second state
was a rotation the agent had typed in; that is why `switch_evidence` exists.

### Building on earlier campaigns, 17 December

| | state |
|---|---|
| `list_campaigns`, `read_record` and `open_structure` of an earlier campaign's record and files; results listed with their notes and jobs | pass against stand-ins on both agents (`tools/check_agent.py`, `tools/check_agent.mjs`) |
| The same tools on a copy of the twelve real campaigns in `data/agents/` | ran: the campaigns, their notes, last words and notes on results come back, and a real name collision (`c10_rotor_ring_tm_seq04.pdb`, two different files) is reported |
| The in-page agent, through the real panel in Chrome: **Build on this**, then a campaign that lists, reads and opens | ran, with the model's replies scripted inside the page. Nothing was sent to a provider |
| A real model choosing to use them unprompted | **never run.** The instructions tell it to; whether it does has not been seen |
| On the deployed site | not pushed |

### Deleting a chat, 17 December

| | state |
|---|---|
| Delete on both agents: the server route and `AgentStore.delete`, the in-page route and `BrowserAgent.delete`. Refuses a working campaign, deletes a stale `thinking` one, removes events, files, results and the saved conversation, leaves other campaigns and other accounts alone, no agent tool for it | pass against stand-ins (`tools/check_agent.py`, `tools/check_agent.mjs`); turning off the working-campaign guard fails both. The panel's list and Bob's list are drawn in a fake DOM by `tools/check_bob.mjs` (asks first, Keep backs out, the question survives a redraw, a refusal is shown, **Show older**) |
| The panel in Chrome: Delete on an earlier row (asks, Keep backs out, Delete removes it and leaves nothing in IndexedDB), on the open campaign (the panel lets go of it), and Bob's × list | ran, on seeded campaigns in a throwaway origin; all of them removed afterwards |
| Deleting a campaign while it is actually mid-turn | **not run in a browser.** The button is disabled for it, so the refusal is covered by the tests only |
| On the deployed site | not pushed |

### Claude as the provider, 16 December

| | state |
|---|---|
| Server and browser agents on Claude: request shape, streaming, kept conversation, fallbacks, the provider buttons | pass against a stand-in (`tools/check_agent.py`, `tools/check_agent.mjs`) |
| A campaign through the real panel in Chrome | ran, with Anthropic's replies written by a stand-in inside the page |
| A call to the real Anthropic API | **never run.** Nothing here has seen a real reply |
| The same on the deployed site | not pushed |

### Stereochemistry: strain, clashes and buried unsats, 17 December

`stereochemistry`, the tool the agent asked for by name. Measures the geometry a
MolProbity-style check is built on and refuses to call any of it a clashscore or
an outlier. `web/src/core/stereo.js` is the first dihedral code in this build.

| | state |
|---|---|
| Torsions (φ, ψ, ω, χ1–χ4), the strain flags that need no reference data, heavy-atom overlaps, buried unsatisfied polars | in the tree, 34 checks in `tools/check.mjs`, 15 in `tools/check_agent.mjs`, 11 in `tools/check_agent.py` |
| `interface: {between, and}` — polars buried BY THE CLOSURE, by a second SASA pass with each half alone | in the tree; read on calmodulin's two lobes, 10 of them, 2 unsatisfied |
| `backboneHydrogenBonds`, lifted out of the secondary-structure assignment so both read one criterion | in the tree; the assignment's output is unchanged, asserted by the existing suites |
| `landscape.pyrosetta_ready`, lifted out of the landscape scorer | in the tree; `check_server.py` unchanged at 1386 |
| The same request through both agents | compared key by key: every measured number identical, `backends` differing only in why each is absent |
| **A clashscore** | **never computed.** `probe`, `reduce` and `phenix.molprobity` are on no machine in this project; the code that would drive them has never run |
| **Rosetta interface dG, `fa_rep`, Rosetta's own buried unsats** | **never computed.** PyRosetta is not installed — the same install `scan_landscape`'s energy backend waits on, and the same non-commercial licence |
| **Run on a design** | **never.** Read on calmodulin 1CLL and on synthetic cases built inside the checks |
| On the hosted site | **not pushed.** `web/` changed, so it needs `tools/push-adumbra.sh` |

**Three wrong numbers were produced and fixed while building it**, each of which
looked right:

- **The dihedral was mirrored.** (n1 × b̂2)·n2 instead of (n1 × n2)·b̂2 — its
  negative. Calmodulin's helices read φ +60 and 132 of 144 residues were flagged
  as strained. Caught by asserting what a helical protein's φ must be.
- **φ +180 and −180 are one angle.** A planar extended backbone was flagged at
  every residue; `positive_phi_margin` (30°, echoed) is the fix, and a synthetic
  two-residue peptide is what found it.
- **A metal is not a clash.** Calcium sits ~2.4 Å from its donors, closer than
  any van der Waals sum, so the first run reported calmodulin's four calcium
  sites as its worst clashes. Ions are excluded now; hydrogen-bonded polar pairs,
  which overlap by construction, are listed beside the count rather than in it.

**What the in-tree numbers are not.** No hydrogens are placed, so every overlap
is a heavy-atom overlap and most real clashes — hydrogen against hydrogen —
cannot appear at all: zero overlaps here is consistent with any clashscore. No
angle criterion is applied to the buried polars, because without hydrogens there
is no donor direction, so that count is a floor. And every threshold is a
convention this build chose: a design that trips none of them has passed this
tool and nothing else.

### How a coupled hinge would be tested, 16 December

`coupling_plan`, the tool after `metal_site` and `switch_evidence`: both of
those can pass on a design that binds zinc and, separately, hinges, which is two
findings and not the one the design is sold on. It returns the experiment that
would test them together — reporter pairs for a distance readout, a
donor-disrupting mutant, a control pair inside the rigid lobe, seven bench
controls and the rule that decides whether coupling may be claimed.

| | state |
|---|---|
| The action, in `web/src/agent/core.js`; both agents run it | in the tree, 62 checks in `tools/check.mjs`, 19 in `tools/check_agent.mjs`, 15 in `tools/check_agent.py` |
| `donorShell`, lifted out of `ACTIONS.metal_site` so both read one shell | in the tree. `metal_site`'s replies and refusals are **byte-identical** across the extraction, asserted against `tools/fixtures/metal-site-replies.json`, which was generated from the code as it stood before it |
| The same request through the Python tool and the browser tool | compared key by key, replies and refusals; identical |
| **Run on a design** | **never.** No zinc hinge design exists in this repository to run it on |
| A separable reporter pair | only on a **synthetic** two-lobe hinge built inside the checks: two straight runs of residues and a zinc between two aspartates. It proves the arithmetic and says nothing about a real design |
| Real geometry | calmodulin 1CLL, and the apo/holo pair `place_ion` writes. Both have ONE state, so neither can produce a separable pair; they are what the shell, the burial, the donor rejections and the mutant are read on |
| On the hosted site | **not pushed.** `web/` changed, so it needs `tools/push-adumbra.sh` |

**What is computed and what is not.** The distances are a C-beta proxy: a dye
sits at the end of a linker whose length is not in the coordinates, which is why
`reach` is required with no default and every range is widened by it before
anything is called separable. The efficiencies are 1/(1 + (r/r0)^6) per sample,
reported as ranges; `r0` is required with no default and **a dye pair named
instead of measured is refused**, because this build ships no dye table and
nothing has read one into it. `kd_tolerance_fold` is required for the same
reason: it is the acceptance criterion of the result.

**There are no populations in it.** The measurement it plans reports a distance
distribution over many molecules; what the tool has is a handful of predicted
structures, so `separable` means those widened ranges do not touch and nothing
more. No affinity, no free energy, nothing about whether the metal binds, and no
claim that the mutant loses the site — that is the pre-registered prediction.
Every row of `controls` reads `required_not_run`, which is the literal state of
each of them.

### Joining two lobes with a linker, 2 December

| | state |
|---|---|
| `link_lobes`: two lobes in, one chain out with exactly the linker's room, the gap measured, the contig written, a motif job queued | in the tree, both agents. `dry_run` plans it and writes the lobes file for free. **Reaches the browser agent with `tools/push-adumbra.sh`** |
| Worker: `place_on_target` reads which input residue each held residue is from the contig, returns every chain the model built any of whole, restores held residues as sent | in the tree; **needs an image rebuild**, since it is `colab_worker.py` |
| Stage two: a design that holds its own lobes is taken on as one chain, lobes fixed, target not joined a second time | in the tree; **needs `cdk deploy`**, since it is `design.py` and so runs in the Lambda |

**No linker has been diffused.** No job was submitted, on any card or on this Mac:
there was no RFdiffusion to run. What was checked, and against what:

- *The numbering.* RFdiffusion's own `ContigMap` and the numbering loop in
  `model_runners.sample_init` (copied verbatim) were run from an upstream checkout
  over 12 contigs at 40 seeds each. `designed_map` recovered which input residue
  each held residue is for **480 of 480** layouts. Seven of those layouts are in
  `tools/check_server.py` as tables, so the suite does not need the checkout.
- *The bug.* The same layouts through the previous `place_on_target`: the three
  tried came back **unplaced** (`the target would land 13.3 Å from where it was
  sent`, `29.3 Å`, and `only 0 of the design's target residues could be matched`),
  because it matched held residues by chain and number, which is right only for a
  chain held all the way along. RFdiffusion renumbers a chain it builds from 1:
  lobe two of `A1-74/8-16/A101-166` is A86–151 in the file. Where the numbers
  happened to agree -- `A1-74/21-21`, a lobe held at the start of its chain -- the
  design was placed and then returned as only what was built: **21 of 95 residues**,
  which is the "only the diffused fragment" in the report. The same file now returns
  all 95. Stage two had the same
  fault the other way round: given a design that held its lobes, it joined the
  target to it as well and produced two chains with each lobe in twice
  (291 residues for a 151-residue design, checked against `design.py` at HEAD).
- *The geometry.* On calmodulin (PDB 1CLL), N-lobe 5–64 and C-lobe 93–147 are
  **43.0 Å** apart, alpha carbon to alpha carbon. The shortest linker that can
  span that is 11 residues, the default is 14, and the crystal's own is 28. A
  length below 11 is refused with the arithmetic. The default is the shortest that
  spans at most 80% of its reach: a number from the geometry, **not** a measured
  optimum, and nothing here says an 11- or 14-residue linker closes.

What this does not establish: that RFdiffusion, given `A1-60/14-14/A75-129`,
produces a linker that closes, folds, or leaves the lobes where they were placed;
that the restored lobes survive a real run byte for byte (they do in the tests,
which write the file the way upstream's `writepdb` does); or anything about the
sequence designed over the result.

Left alone, and why: RFdiffusionAA places on its ligand (`place_on_ligand`) and
does not go through any of this. A ligand or ion in a lobe is not carried, because
RFdiffusion holds protein only; `not_carried` lists it. A held residue whose
sequence was masked (`inpaint_seq`) is not marked as held in the file, so it cannot
be told from a built one and the job is declined, with that reason, not placed by
guesswork. A lobe is one chain with no gaps in its numbering, and the tool does not
cut a lobe: `attach` must be the end, and says what would have to go if it is not.
A chain that was held all the way along, beside the design, is not returned — it
is in the scene already — and that is unchanged.

### Asking whether two lobes of one chain hinge, 2 December

| | state |
|---|---|
| `normal_modes` with `hinge: {fixed, moving, pivot}`: three selections on the chain as it is, per mode each lobe's `moves` and `deforms`, the overlap with the lobes counter-rotating about the pivot, and each mode's own screw axis (`turn`) | in the tree, both agents. **Reaches the browser agent with `tools/push-adumbra.sh`**; the Python tool is local and needs nothing deployed |

**No agent has used it.** What ran is the suites and four structures, none of them
a design:

- *The mechanism of the old disagreement* (`slide_over_turn` 5.2 beside
  `turn_overlap` 0.043), on a two-blob test structure: 87% of a one-sided turn's
  squared size is rigid motion, which costs nothing and which no mode can hold.
  Counter-rotating, the requested default, brings that to 76%, so on its own it
  moves the overlap only from 0.32 to 0.45. The old `turn_overlap` equals the
  rigid-free overlap times √(1 − `rigid_share`) to four places (0.9717 × √0.521 =
  0.7014, against 0.7013), which `tools/check.mjs` asserts.
- *Calmodulin 1CLL*, lobes 1–75 and 82–146, helix 76–81 as the pivot, 140
  iterations: the three lowest modes are rigid-lobe rotations (each lobe deforms
  under 0.01; screw axis within about 2 Å of the helix), one twist and two
  bends. The fitted bend holds the requested turn at 0.99 in one mode.
- *The total is not the number to read.* Over six modes a made-up axis scored
  0.991 and the median of 64 axes 0.992, because two rigid lobes turn against each
  other about almost any axis. The reply carries that median and says an axis is
  singled out only when its best single mode beats it by 0.1 (the fitted bend 0.99
  against 0.82; the made-up axis 0.73 and "does not single this axis out").
- *Two controls that should say no, and do.* Ubiquitin cut 33/38 and an arbitrary
  split inside calmodulin's N-lobe: best mode 0.13 and 0.28, screw axes 11–21 Å from
  the invented pivot, "no single mode is this turn".
- *The screw-axis maths* recovers a chosen axis, turn, pitch and pivot offset to
  1e-5 whether one lobe carries the motion, two share it evenly or unequally, or
  the whole structure drifts as well. Three deliberate breakages of the code (no
  projection, no lobe centroids in the relative translation, raw field instead of
  rigid-free) were each caught by several tests.

What this does not establish: that a *design* hinges. The thresholds behind `kind`
(twist above 0.8 against the line between the lobes, bend below 0.5) and the 0.7
and 0.1 in `reads_as` are rules of thumb set after looking at these structures. With
no `axis` the axis is fitted from the modes, so its overlap is a ceiling, and the
reply says so.

**A problem found on the way, not fixed:** at the default step count calmodulin's
modes do not converge and its third-softest (eigenvalue 0.0098) is missing: asked for
six, the list runs 0.0017, 0.0046, 0.032, 0.053. `iterations` 140 resolves it. The
`hinge` block says NOT READ YET while any mode is unconverged; the default itself,
and what `normal_modes` reports without `hinge`, is unchanged.

### A refused ion position says where the room is, 2 December

| | state |
|---|---|
| `place_ion` with a typed `position` that clashes: the refusal names the nearest clear point, how far it is from the one given, and how many donors it has within 3 A | in the working tree, uncommitted: 14 more checks in `tools/check_agent.mjs` (520 pass) and 2 in `tools/check_agent.py` (826 pass). Reaches the browser agent with `tools/push-adumbra.sh`; the Lambda does not run this code. `at` refusals are unchanged |

**Bob has not used it, and I have not read what Bob did.** The report that started
this was a zinc refused 2.42 A from a lysine CG (floor 2.5), which `place_ion` is
right to refuse. Why Bob chose those coordinates is not known: his runs are stored
only in the browser, and reading that profile was not asked for. What ran is the
tool, on one structure:

- *Reproduced.* With 1CLL's calciums, ethanol and waters taken out, a zinc at
  [-2.4, 37, 30.3] is refused as `A13 LYS CG at 2.42 A (floor 2.5)`. The new
  message gives [-2.36, 37.03, 30.39], 0.1 A away, with NO donor atom within 3 A,
  and says an ion there would be in empty space. Sent back, it is accepted, and
  `metal_site` on the file reads coordination 0 and "There is no site here."
- *How narrow a site is for a typed point,* 240 points a row, calcium put a fixed
  distance from each of the four real sites: refused 0% at 0.25 A, 18% at 0.5 A,
  52% at 0.75 A, 73% at 1 A, 82% at 1.5 A, 89% at 2 A.
- *Where the suggestion lands,* 120 points a row, up to 1, 1.5, 2 and 3 A from a
  real site. Every suggested point was accepted when sent back (235 of 235). Up to
  1 A, 19 were refused and 18 of them came back within 1 A of the real site, after
  a median move of 0.2 A. Farther out it stops meaning that: of the 87 refused up
  to 3 A away, 18 came back within 1 A of the site and 63 had four or more donors
  anyway, because calmodulin has four acid-lined pockets and plenty of acid
  surface. The donor count therefore does not show the site is the intended one,
  and the reply says so.
- *The nearest claim,* checked by a 0.2 A grid scan of everything closer than the
  suggestion less 0.15 A (925 points, none clear). Three deliberate faults were
  each caught: a floor admitted 0.3 A inside (3 checks), a search that ignores
  every clear point nearer than 1.5 A (4), and a centroid moved as well (1).
  A fourth, taking the clear point with the least room at that radius instead of
  the most, is not caught: nothing tests the tie-break, which only keeps the
  point about 0.02 A off the edge of a floor.

**What this does not establish:** that Bob fails less. Only calcium was measured,
on a crystal structure and on four EF hands; no zinc site and no design. The 0.2 A
median move and the 18-in-19 are for points within 1 A of a site, which says nothing
about where Bob's coordinates came from. If they were copied from another
structure's frame the suggestion will not help and the message says so only by
the size of the move. `at` is not changed, since a centroid is not a point anyone
chose.

### The intra-chain ion-gated hinge, 30 November

| | state |
|---|---|
| Per-state `weight` on `fold_design`, negatives meaningful | in the tree, measured against a real model |
| `fold_design` refuses a rigid-body-only state pair unless a weight is negative | in the tree |
| `metal_site` — donors, coordination number, bond-valence sum, `across_split` | in the tree |
| `place_ion` — one HETATM at a centroid or at coordinates, clash refused | in the tree, 52 checks in `tools/check_agent.mjs` and 12 in `tools/check_agent.py`. Reaches the browser agent with `tools/push-adumbra.sh`; the Lambda does not run this code and needs no deploy |
| States translated apart in the joined file, `keep_states_superposed` to undo | in the tree; **needs `cdk deploy`** to reach the hosted API, since it is `design.py` and so runs in the Lambda |
| `preference` on every multi-state design — realized preference against a shuffled control | in the tree; **needs an image rebuild**, since it is `colab_worker.py` |
| `group_distance` / `group_rotation` guiding potentials | implemented and gradient-tested; **needs an image rebuild** |
| Boltz-2 | **not started**; plan only, [`boltz2-plan.md`](boltz2-plan.md) |

**Nothing in this section has run on the hosted deployment.** `cdk deploy` and
`deploy/aws/worker/build.sh image` were both prepared and reviewed on 30 Nov —
the CDK diff is asset-hash churn only, no resource or permission changes — but
the deploy was not run, so the live site is still on the previous Lambda and the
`build-25` image.

#### An ion can be put into a design, 30 November

Nothing here could put an ion in a file, which is why the record holds a
measurement of E-cadherin's calcium and none of a design's: `metal_site`
refuses a file with no ion in it, PLACER's `ligand` protocol cannot dock a new
molecule, and a backbone from any engine but RFdiffusionAA or RFdiffusion3 comes
back without the metal it was meant to hold. `place_ion` writes one.

Measured against a crystal, on the fixture the `metal_site` checks already use
(`tools/fixtures/calmodulin-1cll.pdb`, PDB 1CLL, four EF-hand calciums). The
four calciums, the ethanol and the waters were stripped, leaving the apo
protein, and a calcium was placed back at the centroid of the six oxygens that
coordinate the first site — A20 OD1, A22 OD1, A24 OD1, A26 O, A31 OE1 and OE2:

| | |
|---|---|
| placed at | 0.38 Å from where 1CLL puts that calcium |
| `metal_site` on the result | coordination number 6, bond-valence sum **2.20**, inside CheckMyMetal's acceptable band (1.7–2.3) |
| `across: resi 1-25` | 3 donors either side, `spans: true` — the hinge question, asked of a design rather than of a crystal |
| the same five residues taken WHOLE | 1.69 Å from A20 OD1 against a floor of 1.71, refused |

The round trip, not the record, is what says the tool works, so the readers run
on the file it writes: `metal_site` as above, the PLACER `ligand` protocol, and an
RFdiffusion3 `enzyme` spec naming `CA`, which resolves to A301 and comes back
with the ion as `Z1` in the document the model would read. The PLACER reader
used to accept that spec; since 1 Dec it refuses it, by name, because the answer
it bought was a prmsd of 0.2 wherever the calcium was — see "A lone ion is
refused" in [placer.md](placer.md). What it asks for instead, `pocket` on a
residue that holds the ion, validates. None of this has run on a GPU: the design
that would use it has not been submitted.

#### Taking the ion out again, and measuring identity, 1 December

`strip_ligand` makes the other half of a holo/apo pair. It works on the lines of
the file, then reads the copy back and compares the polymer with the source's;
a copy that differs by an atom is not written. It exists because the obvious
route does not do this: `crop_structure` with ligands off and a radius covering
all of 1CLL **loses three polymer atoms** (the B position of Asp118), because it
rewrites the file from the parsed structure and the parser keeps one position of
an alternate conformer. On 1CLL, `strip_ligand CA` keeps all 1,133 ATOM lines
byte for byte and removes the four calciums; the ethanol and waters it was not
asked about are untouched. CONECT, LINK, ANISOU and TER records that point at a
removed atom go with it, tested on a synthetic file because 1CLL has none.
`sequence_identity` is matched-position identity, by residue number, refusing
rather than aligning. Both run in node and Python on the fixture; neither is a
GPU matter.

#### What the weight actually does

The measurement that matters, because it is the one that stops `weight: -0.5`
being read as "prefers closed". ProteinMPNN installed locally (CPU, throwaway
venv — the code it exercises is the tree's own `colab_worker.ProteinMPNN`, which
runs anywhere). Apo calmodulin 1CFC model 1, 148 residues, against the same
chain bent 40° about z through residue 76 — a **typed** second state, used here
to test the weight mechanism and not as a design. States separated, seed 37,
T = 0.1, scored with ProteinMPNN `--score_only` over 8 decoding orders, control
the mean of 5 shuffles of each design:

| weight on state 2 | design's own score | state 0 | state 1 | margin | control ± spread | realized |
|---|---|---|---|---|---|---|
| `+1` | 0.938 | 0.9801 | 0.9862 | 0.0060 | 0.0859 ± 0.0511 | −0.0799 |
| `0` | 0.971 | 1.0130 | 1.0276 | 0.0146 | 0.0685 ± 0.0372 | −0.0539 |
| `−0.5` | 1.184 | 1.1875 | 1.2477 | 0.0601 | 0.0631 ± 0.0360 | −0.0030 |
| `−1` | 3.545 | 3.5022 | 3.5928 | 0.0906 | 0.0293 ± 0.0281 | **+0.0613** |

The margin rises monotonically as the weight falls, so the weight reaches the
model and its sign is not inverted. But only `−1` beat its own shuffled control,
and only just — +0.0613 against 0.0559 of noise — while the sequence stopped
being protein-like. **At `−0.5` the design showed no preference that shuffling
its own residues did not show.** So a negative weight is a real mechanism with a
narrow useful range on a pair this similar, and the honest reading of a weighted
job is `preference`, not the weight.

Sequences from the two-state job at `[1, 1]` and `[1, -1]`, both **real
ProteinMPNN** through `colab_worker.ProteinMPNN` (seed 37, T = 0.1, 148 tied
positions, states separated):

| weights | mpnn_score | sequence |
|---|---|---|
| `[1, 1]` | 0.9378 | `PNELTPEEKEKIYKAFKKYDKDGDGTITFEDLKKILESLGINLSDEEIEKIKKELNKDGKGTINFEELLKIYQRYFGENSPRKKLLEEFKKYDKDKDGFITVEELKKAIKDMGLPVTDEEIEEILKKLNVEKDGKVPAEPVVELLVGP` |
| `[1, -1]` | 3.4800 | `WYRVLSCHAYELYPIAPYFLVMINKGRAIWKDLRAQLDMTPSWWIMYIDNDHEVSHELDNWEGGDWIDQRMFTMMYAPEGRPDDAVTWCASCMAFRMEQRCIHPASVCHVPAYGKYMEMWITQYKCDYSGFENKHPHCGRMCHCTICQ` |

The first is a recognisable EF-hand (`FKKYDKDGDGTITFEDL`). The second is not a
protein — cysteine- and tryptophan-rich, no helical pattern — which is what a
design score of 3.48 looks like written out.

#### The states were superposed, and now are not

Found while checking whether an ion could make one state holo and the other apo.
`fold_design` merged the states by rewriting the chain id and nothing else, so
two conformations of one protein went in at their deposited coordinates — on top
of each other. Measured on the 40° hinge above: **73 of 144 residues at exactly
0.00 Å from their own counterpart**, 76 within 2 Å, and a mean of **18.9 of each
residue's 48 nearest neighbours belonging to the other state**. ProteinMPNN
builds one k-nearest graph across every chain in a file, so two fifths of the
graph was a contact the model never saw in training.

They are now translated apart by one ångström more than the largest state's own
bounding-box diagonal, which is what makes every intra-state distance smaller
than every cross-state one. After: zero foreign neighbours, and the move is
rigid to 1e-14 Å, so no state's own score changes. Every multi-state design
before 30 Nov ran on the superposed geometry, including the 29 Nov calcium
hinge; `keep_states_superposed` reproduces it.

## The hosted deployment

| | on 29 Nov 2026 |
|---|---|
| stack | `proteincad`, us-east-1, updated 29 Nov 12:58 EST |
| boot mode | **split**: `core` at boot, the classic image when a job needs it |
| core image | 4.35 GB compressed; RFdiffusion3, ProteinMPNN, Boltz-1 |
| classic image | `build-25`, 22.1 GB compressed; all five engines, ESMFold, PLACER |
| power-on to ready | **173 s**, measured once, split. About 9 minutes classic |
| classic image fetched on demand | seen on a machine booted split: the PLACER jobs of 29 and 30 Nov. On 30 Nov the pull took about 7 minutes (still pulling 396 s into the job, past it by 455 s) |
| weights published | RFdiffusion, ProteinMPNN, ESMFold, ESM3, Proteina (`binder`), RFdiffusionAA, RFdiffusion3, Boltz-1: 32.8 GB |
| cards | `g4dn.xlarge` (T4), `g6.xlarge` (L4); both have run jobs. The core image has only run on the T4 |
| cardless fleet | configured (`c7i.2xlarge`, `c7i.4xlarge`); CloudTrail shows none ever started |
| the waker | reads the queue since its SQS fix; has never launched a machine. Every launch since 1 October came from a submit or a Start |
| sign-up | open, email confirmed |
| limits | owner 20 jobs a day; guest **2** a day and 10 across all guests; 2 at once; 100 across everyone; 5 machine starts each, 20 across everyone |
| idle shutdown | **seen once.** 29 Nov: last job ended 12:05:01, last heartbeat 12:20:03, then `Client.InstanceInitiatedShutdown`. Every unattended machine before it had lived to the 90-minute dead-man switch |
| machine shown as gone mid-job | fixed and deployed 29 Nov; **no machine has booted since**, so not yet seen |
| budget alarm | not set. `proteincad:budgetEmail` is empty |

## Tests

All twelve suites pass on 30 November. Each prints its own count; the numbers are not
repeated in prose because they were wrong in four files when this was written.

```sh
node tools/check.mjs && node tools/check_agent.mjs && node tools/check_bob.mjs
for s in server agent boltz dock cloud stack ligandmpnn; do python3 tools/check_$s.py; done
python3 tools/check_dock.py --run  # and dock for real, where RPXDock is installed
python3 tools/check_ligandmpnn.py --run  # and design for real, where LigandMPNN is installed
python3 tools/check_potentials.py  # the two added guiding potentials, needs torch
python3 tools/check_pins.py        # asks PyPI about every pinned dependency
```

None of them can show that a model runs. That is what the tables above are for.
