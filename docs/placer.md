# PLACER: scoring a site

Stage three. The other two stages draw a backbone and give it a sequence; this
one asks whether the *site* in it is a site.

[PLACER](https://github.com/baker-laboratory/PLACER) — Protein-Ligand Atomistic
Conformational Ensemble Resolver, from the Baker lab — is a graph neural network
whose nodes are atoms rather than residues. Given a structure and a place in it,
it rebuilds the side chains and any ligand in a crop of about 600 atoms around
that place. It is stochastic, so running it repeatedly gives an ensemble, and
**the spread of that ensemble is the measurement**.

Reference: [Modeling protein–small molecule conformational ensembles with
PLACER](https://www.pnas.org/doi/abs/10.1073/pnas.2427161122), PNAS 2025;
preprint at [bioRxiv 2024.09.25.614868](https://www.biorxiv.org/content/10.1101/2024.09.25.614868v2).
Code and weights are BSD-3-Clause.

## What has run

**On the hosted GPU: one job, which failed, and the fix is not deployed yet.**
The first real job (29 November 2026, `ligand` on a calcium, T4) ended in
`KeyError: 'N'` from upstream's `pdbparser.py`. The cause, proven:

- openbabel's wheel bundles what its file-format plugins need **except** `libX11`,
  `libXext` and `libXrender`, which the manylinux rules say a system has. The image
  had none of them: 194 packages, no X library (read from its own `dpkg/status`).
- 122 of its 127 plugins, `sdf` and `pdb` among them, then fail to load. The module
  still imports, so the build's check passed. Every read returns an empty molecule
  and no error, and PLACER silences openbabel's log.
- PLACER builds each residue it reads through `sdf`. An alanine came back with no
  atoms, and the first peptide bond asked it for its `N`.

Hiding the plugins on a Mac reproduces that traceback line for line; restoring them
runs the same job to a score. The image now installs the three libraries, the build
reads an alanine and counts its atoms, and the probe and the run both ask openbabel
whether it can read anything before they start. RFdiffusionAA uses the same wheel
and would have met this next.

**On an Apple M4, through this code**, a model each: the job above; `pocket` on the
same design; `4HHB` (haem on the protein's own chain, and a pocket); `1EMA`
(selenomethionine); thrombin `1DWD` (insertion codes, and its inhibitor); `3HTB`
with JZ4; an NMR ensemble. All returned scores in the caller's numbering. Before
`placer_prepare`, every one of those PDB entries that was tried as it stood crashed.

**Not yet seen:** any of it on CUDA. That needs the image rebuilt.

### What is done to the file first

`placer_prepare` in `colab_worker.py`, run at submission and again in the worker:

| in an ordinary PDB file | what upstream did with it | now |
| --- | --- | --- |
| a ligand on a protein's chain | `AssertionError` | given a letter of its own |
| an insertion code | two residues read as one | renumbered, and put back |
| altlocs, several models | the last one won, or all at once | the first |
| a chain in two pieces | the second replaced the first | rejoined |
| a blank occupancy, or all zero | `ValueError`, or nothing observed | 1.00 |
| selenomethionine and the like | a loose ligand | part of the chain |
| `HIE`, `CYX`… | no template | the ordinary residue |
| DNA or RNA near the site | `KeyError 'N'` | refused, with the reason; far away, left out |
| one name for several ligands | **a random one for each model** | refused, naming them |
| a large assembly | all of it, every batch | residues within 35 A of the site |

### A lone ion is refused

Upstream nudge a one-atom ligand rather than taking it out and putting it back. So a
calcium comes back at prmsd 0.2, confident, wherever it lands: 1.6 to 2.5 A from its
designed position in four models of four. That number used to be bought with a
machine and a pull of the classic image, and then read *not judged*. Since 1 December
it is refused where the spec is made -- `site_absences`, which the standalone score,
the fold job's inline score and the worker all call, and `placer_prepare` as well --
naming the atom and giving the way out:

> A-CA-149 is a single atom. PLACER moves a lone atom a little rather than taking it
> out and putting it back, so it reports a prmsd of about 0.2 wherever the atom is: a
> confident number about nothing. Ask about a residue that holds it instead: protocol
> `pocket`, `residue` one of `A-26-THR` (O, 2.3 A), `A-31-GLU` (OE2, 2.4 A) ...

The residues are the polymer's nitrogen, oxygen and sulfur donors within 3.2 A of the
atom (the reach `metal_site` uses), nearest first, six at most. What `pocket` then says
is narrower than it sounds: it leaves ligands out, so it asks whether the residues
around the site are predicted to sit as designed *with nothing there to hold them* --
preorganisation. That is evidence about the site and not about the ion, and a report
should say so. An ion with two conformers is still one atom, because PLACER is shown
one. An ion that is *held* (`fixedLigand`) rather than predicted is not refused. A
larger ligand the model is sure of, more than 2 A from where it was drawn, still reads
*determined, and somewhere else*, and gets no tick.

The `ligand` protocol on a real molecule has not run on CUDA since 29 November, and the
image that would run it is `build-25` (28 November), built before the three X libraries
were added to the Dockerfile (30 November). Checked by dates, not by running it: until
`deploy/aws/worker/build.sh image` is run, `ligand` on a haem or an inhibitor should be
expected to fail the way the calcium did.

## Why it is here

The fold check — ProteinMPNN, then ESMFold or Boltz-1 — answers *self-consistency*: does
this sequence fold back to the backbone it was designed for. That is a real
question and it is not this one. It looks at Cα positions. It does not look at a
side chain, and it does not look at a ligand at all.

So before this, a designed binding pocket could come out of proteinCAD with a
pLDDT of 90, an RMSD of 1.2 Å, and nothing whatsoever said about whether the
pocket holds anything. "The fold check passed" means the chain is a protein. It
does not mean the hole in the middle of it is a site.

## The two protocols

| id | what you name | what comes back |
| --- | --- | --- |
| `pocket` | a residue, `A-149` | the side chains around it, rebuilt N times |
| `ligand` | a ligand already in the file, `HEM` or `B-HEM-500` | that ligand's pose, re-predicted N times |

`pocket` needs no ligand, which is what makes it usable on a design: a design
has no ligand in it yet. It is the protocol to reach for after stage two.

`ligand` needs one that is **already in the coordinates**. PLACER has no SMILES
input and cannot be handed a separate ligand file to dock — upstream are
explicit about this, and so is the refusal here. If the pocket is empty, score
the side chains instead.

Note that the two formats are not in the same order, and that is upstream's
parser, not a typo: a residue is `chain-number[-name]` and a ligand is
`chain-name-number`. Both are checked before a job is queued, by
`placer_site_problems` in `proteincad/colab_worker.py`.

## Reading the answer

Per model, PLACER reports `fape`, `lddt`, `rmsd`, `kabsch`, `prmsd`, `plddt` and
`plddt_pde`. The one to use is **`prmsd`** — the model's own predicted deviation
of atomic positions, in ångströms. Upstream's own guidance, which lives in one
place here (`PLACER_GOOD_PRMSD` and friends) so the panel, the API and the agent
cannot disagree:

- `prmsd < 2.0` — trustworthy.
- `prmsd < 4.0` — acceptable **if** `plddt` and `plddt_pde` are above 0.8, and
  if that is as good as it gets.
- above that — the model is saying it does not know where those atoms go. That
  is a finding about the design, not a failure of the tool.

Across the ensemble, the job also reports `prmsd_best`, `prmsd_median` and
`confident` — the share of models that came in under 2.0. `confident` is the
figure upstream's own advice is phrased in ("looking at 10% highest confidence
predictions when ranked by prmsd"), and it is the one to quote for a site.

Each returned model carries the per-atom prmsd **in its B-factor column**, so
colouring by B-factor in the viewer shows which atoms the ensemble disagreed
about. That is usually more informative than the summary number: a pocket can
be well determined everywhere except the one loop that matters.

## What it will not do

Two refusals, both deliberate, both by name:

**No docking of a new molecule.** See above. The sentence is a named constant,
`PLACER_NO_SMILES`, so the panel, the agent tool and the API all say the same
thing rather than three paraphrases of a FAQ entry.

**Not on a bare backbone.** RFdiffusion and every other backbone generator here
return a chain of glycines — a backbone has no sequence, so every residue comes
back as the one with no side chain. PLACER predicts side chains. Run on a
backbone it will happily produce fifty models and a confident prmsd, and the
number will be about nothing at all.

That is the same failure this project refuses elsewhere — a real model run over
a placeholder input, which looks like a result and is not — so it is a refusal
rather than a warning. `sequence_share` in `proteincad/design.py` measures it;
below a tenth non-glycine the job is rejected with stage two named as the way
past it.

## Running it

PLACER is unusual here in three ways, all of which make it easier to deploy than
anything else in this app.

**Its weights are in its repository.** 61 MB, under BSD-3-Clause, whose
copyright notice says in so many words that it covers "both the source code and
the model weights". So there is nothing to publish to S3, no entry in `MODELS`,
nothing in the weights manifest, and `models_for` returns an empty list for a
placer job. The checkout *is* the deployment.

**It runs without a GPU.** One to three seconds a model on a card; about a
minute a model on eight CPU cores; and on Apple silicon PLACER picks `mps`
itself. For a 50-model side-chain run that is a couple of minutes on a card and
under an hour on a laptop — which is slow, but it is an answer, and no other
model here gives one without a GPU.

**It needs no contig, no hotspots and no length.** The input is a structure and
a place in it, so it can be pointed at anything on screen.

### On this machine

```bash
python3 -m proteincad.colab_worker setup --only placer
```

That clones the pinned commit, builds a virtualenv of its own, and installs
torch, dgl, openbabel, e3nn and SE3Transformer into it. On a Mac both go under
`~/.proteincad/placer`, about 900 MB, and torch is 2.3.0: dgl's newest Mac wheel
has no library for 2.3.1. Its own environment
rather than the main one, for the reason the Dockerfile gives at length: the
torch here is pinned to the exact build DGL's wheels were compiled against, and
PLACER wants a different one. On macOS the install takes the CPU/mps path —
dgl from PyPI and the mps fork of SE3Transformer that upstream document.

Then the `placer` runner is offered whenever that environment actually works.
It is checked at startup rather than assumed, because a runner in the menu that
refuses every job is worse than one that is absent. Point the paths elsewhere
with `PROTEINCAD_PLACER_PYTHON` and `PROTEINCAD_PLACER_HOME`. On a Linux box of your own,
openbabel also needs `apt-get install libx11-6 libxext6 libxrender1`; the probe says
so if they are missing.

It is deliberately **not** in `REAL_RUNNERS`. That list is what `preferred_runner`
picks a default from, and a deployment whose only real runner were this one
would default every *design* job to a runner that refuses design jobs.

### On the GPU worker

Nothing to do beyond building the image: `WITH_PLACER=1` is the default, and
`deploy/aws/worker/build.sh image` brings it. There is no weights step, no mount
and no manifest entry — `--build-arg WITH_PLACER=0` leaves an image that fails a
placer job with a sentence naming that flag.

It is worth knowing that this layer is what failed every image build between 25
and 27 November 2026, with six `No module named pip` lines and then
`ModuleNotFoundError: No module named 'torch'` — and that it was not PLACER's
code, its wheels or DGL. `uv venv` makes an environment with no pip, and this
layer and RFdiffusionAA's are the two whose virtualenv `colab_worker.py` builds
itself. The account is in [rfdiffusion-aa.md](rfdiffusion-aa.md), under *And
then the rebuild failed, for an unrelated reason*, because that is the engine it
kept off the box; the fix (`uv venv --seed`, one `make_venv`, and `ensure_pip`
before the first install) covers both.

### On a hosted machine with no GPU at all

Because this stage needs no card, the hosted deployment has a second fleet for
it: `proteincad:cpuInstanceTypes` in `deploy/aws/cdk/cdk.json`, default
`c7i.2xlarge,c7i.4xlarge`. Set it empty and the deployment goes back to one
shape of machine.

A fleet, not a bigger menu — its own SQS queue, its own launch template, its
own machine record — and the asymmetry between the two is the whole design:

| | drains | runs |
| --- | --- | --- |
| GPU machine | both lanes | everything |
| CPU machine | the CPU lane only | stage three |

So a placer job is queued on the CPU lane, where a card will take it if one is
up (faster) and a CPU machine will take it if one is up instead. A design job
is queued on the GPU lane, which a cardless machine never reads — a c7i
claiming a design job would boot, claim, fail and delete the message, which is
the most expensive possible way to find out that it has no card.

**It is not the cheap way to score a site.** A model is one to three seconds on
a card and about a minute on eight cores, so a fifty-model ensemble is about
two minutes at $0.53/h against about fifty minutes at $0.36/h — pennies on the
card, thirty cents on the cores. Submitting a score with nothing running
therefore starts a *card*. The CPU machine earns its place in the two cases a
cheaper card cannot cover:

- **there is no card to be had.** Three zones with no g4dn left, or an account
  whose "Running On-Demand G and VT instances" quota is already spoken for.
  Before this fleet existed that was the end of the matter; now the launch
  falls back to a cardless machine and the job runs.
- **the card is busy designing.** Press Start on the CPU machine, or call
  `cpu_start` from the agent, and site scoring stops queueing behind stage one.

`cpu_start` is also the only machine the hosted agent may start itself. The
objection to `gpu_start` is about ending somebody's run and about the single
card; neither applies to a machine with no card in it, and it is charged to the
caller's own daily start quota like every other start.

## Inside stage two

A score in a job of its own is a second row that somebody has to join back up to
the design it is about, by name, out of a list. That join is where a good site
gets attributed to the wrong design — so the score can instead run *inside* the
sequence job, between one design and the next:

```
POST /api/jobs/7/designs/0/fold   {"scoreSite": true}
fold_design(job=7, score_site=True)              # the agent
"score the site of each design"                   # the panel, in Sequence and fold
```

Every design then carries `site_prmsd` beside its own `rmsd_to_backbone` and
`plddt`, and `rank` by either is a ranking of the same eight things.

**Where it looks.** The resolved site goes into the spec (`spec.score`), never
inferred twice. With a residue or ligand named it is that; with nothing named it
is the first hotspot the design was aimed at (`infer_site`), or the single ligand
in the structure if the protocol is `ligand` and there is exactly one. Two
ligands and it asks which — guessing between four haems costs a GPU minute per
design and answers a question nobody asked. A site that cannot be worked out is
refused at submission, so the message reaches whoever typed it.

**What is scored.** `place_prediction` returns the binder on its own: the target
lives in the job's input, not in the design. `stack_pdb` puts them back together
with the serials renumbered before PLACER sees them, because an interface site
scored with one side of it missing is a number about a different structure.

**The sample count is per design**, so the work is the product of the two. It
defaults to `PLACER_INLINE_SAMPLES` (20) rather than 50: comparing eight designs
needs each asked the same question the same number of times, not each asked
precisely. The hosted API divides `MAX_PLACER_SAMPLES` by the design count, so
one fold job cannot spend more GPU on scoring than one standalone score may.

**The metrics are prefixed.** `site_prmsd`, `site_prmsd_best`, `site_plddt`,
`site_confident`, `site_good`, `site_reading`, `site_models` — and the headline
`site_prmsd` is the ensemble's **median** where a standalone job leads with the
best model, because this number exists to compare designs and the best of twenty
samples is the tail of a distribution that moves with the sample count. The
prefix is not tidiness: stage two already reports a `plddt` from ESMFold and it
is not the same quantity as PLACER's.

**Every design is scored, not only the folded ones**, and the two are not
strictly comparable: a folded design is scored inside a prediction that has its
own side chains, while one that was only threaded is a backbone wearing a
sequence, so PLACER builds the whole neighbourhood. Both are legitimate
questions — the second is close to what PLACER was published for — but a table
that mixes them should be read with `folded` beside `site_prmsd`. Each design is
scored in its own working directory, because `sample` writes its output under a
fixed name and reads it back on a zero exit; sharing one directory is one exit
code away from reporting the previous design's ensemble as this one's.

**A failure lands on the design**, as `site_error`, and does not fail the job —
the sequences cost GPU minutes and are worth having. A job where nothing could be
scored says so in its own stage line, because "8 sequences" on a job that was
asked for site numbers reads as a job that worked. The mock runner refuses to
invent the number at all and says why.

**Not available for a multi-state design.** The states are tied into one file
with their chains renamed, so a site in it exists several times over in several
conformations at once; an ensemble around that is about a structure that does not
exist. Refused by name in both agent backends, above the approval gate so nobody
is asked to pay for it.

## From the agent

The tool is `score_site`. It takes a workspace `file` or a `job` and `design`,
plus `residue` or `ligand`; the protocol is inferred from which of those was
named. The reply carries the thresholds and a sentence saying how to read a
prmsd, so the rule travels with the answer rather than being something the model
has to remember from a tool description it read forty turns ago.

On a deployment with the local `placer` runner the call is **free** and does not
stop for approval — the cost gate and the submission resolve the runner through
the same function (`_score_runner`), so the gate cannot ask about one job and
start another.

## Where the code is

| what | where |
| --- | --- |
| constants, protocols, thresholds, the generator | `proteincad/colab_worker.py` (`PlacerGenerator`, `placer_*`) |
| spec building, validation, the local runner | `proteincad/design.py` (`build_placer_spec*`, `PlacerRunner`) |
| local routes | `proteincad/api.py` (`POST /api/placer`, `GET /api/placer/options`) |
| hosted routes | `proteincad/cloud_api.py` (`POST /placer`) |
| the agent tool | `proteincad/agent_tools.py` (`score_site`), mirrored in `web/src/agent/tools.js` |
| inside stage two | `colab_worker.py` (`FoldGenerator.site_scoring`, `score_site`, `infer_site`, `stack_pdb`), `design.py` (`fold_scoring`) |
| the panel | `web/src/ui/design.js` (`placerSection`, `placerVerdict`, `foldSiteVerdict`) |
| the image | `deploy/aws/worker/Dockerfile` (`WITH_PLACER`) |
| the fleet that needs no card | `cloud_api.py` (`FLEETS`, `lane_for`, `fleets_for`, `takes_work`), `colab_worker.py` (`CPUS`, `needs_gpu`) |
| its machine, and the worker on it | `deploy/aws/cdk/proteincad_stack.py` (`worker_template`, `boot_script`), `sqs_worker.py` (`PROTEINCAD_FLEET`) |
