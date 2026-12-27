# DynamicMPNN

**NOT RUN.** No checkpoint has been downloaded, no environment built, and no
sequence designed — on this Mac, on the hosted GPU, or anywhere else. Everything
below was read off upstream's own source on 26 December 2026 and encoded; the
code refuses what upstream would do quietly, and not one of those refusals has
been seen to fire against the real program. Read this page as *what was read*,
not as *what was seen*.

The sequence step that is given the protein more than once. ProteinMPNN and
LigandMPNN are each shown one set of coordinates; a two-state design reaches them
as a single file with the states renamed into extra chains and position *i* tied
to position *i*, which is a mechanism assembled out of a homo-oligomer's tie file.
DynamicMPNN was trained on the question instead — several conformations of one
protein in, one sequence out — and reports beating ProteinMPNN "by up to 25% on
decoy-normalized RMSD and by 12% on sequence recovery".

A third designer for stage two (`kind: fold`), not a new stage. From
[Alex-Abrudan/DynamicMPNN][upstream], paper [arXiv:2507.21938][paper]; the README's
BibTeX claims ICLR 2026, which the arXiv page does not mention.

[upstream]: https://github.com/Alex-Abrudan/DynamicMPNN
[paper]: https://arxiv.org/abs/2507.21938

## Why it is here

It is the sequence step of the workflow this build is being pointed at: ProDiT →
DynamicMPNN or LigandMPNN → Boltz-2 and BioEmu-2. The project's own goal is
machines — a rotor with a protonated and a deprotonated state, a hinge that opens
— and every one of those is a protein that has to be two shapes and one sequence.
That is exactly the question tied decoding approximates and this model was
trained on.

It is **not** a better ProteinMPNN. It is a different architecture (GVP-GNN), it
takes no weights, it holds no residues, it sees no ligands, and it reports no
score. Where those things matter, ProteinMPNN or LigandMPNN is the answer and
this one is refused by name.

## Using it

**From the agent:** `fold_design(states=[...], sequencer="dynamicmpnn")`. The
`states` list is the one that already existed — a structure and the chains to
design, per conformation — so nothing new has to be passed and all five places
already agree about what a state is.

`checkpoint` picks which of the five, and it is **not offered to the model**: it
is a real setting that a spec or the panel can carry, but nothing here has
measured a difference between the five files, so a model shown the choice could
only guess — and the prose it would cost is budget shared with every other tool.
If a difference is ever measured, the check that keeps it out is the one to
invert.

    fold_design states=[{"file": "closed.pdb", "chains": ["A"]},
                        {"file": "open.pdb",   "chains": ["A"]}]
                sequencer="dynamicmpnn" num_designs=8

The natural source of those two structures is the two-state machinery that is
already here: `other_states` finds the second deposit of a protein,
`conformational_shift` measures and writes the path between them, and
`switch_evidence` is what judges the result. See
[conformational-shift.md](conformational-shift.md).

**In the panel:** listed in *Design → Sequence and fold → sequence with* and
**not selectable**. A panel job is one structure; this model needs two, and the
panel has no two-state control. The option is drawn greyed with the reason rather
than left out, because a model nobody can see is a model nobody asks for.

**On a Mac:**

    python3 proteincad/colab_worker.py setup --only dynamicmpnn   # 180 MB of weights

fetches the five checkpoints and **prints, rather than runs,** the three commands
that build the environment. See [Where it runs](#where-it-runs) for why.

**On the hosted GPU:** it is not there, and no job can put it there. See
[Going hosted](#going-hosted).

## What `auto` does

**Nothing.** `auto` is unchanged, including on a multi-state job, which is the
one place it would be tempting:

| the job | `auto` runs |
|---|---|
| one structure, a ligand in it, LigandMPNN here | LigandMPNN, exactly as before |
| one structure, nothing bound | ProteinMPNN, exactly as before |
| **two conformations** | **ProteinMPNN**, exactly as before — with a note saying DynamicMPNN was installed and was not used |

Three reasons, and the first is enough.

1. **Nothing has run.** `auto` choosing it would move every two-state spec ever
   written onto an unrun model without anybody asking.
2. **It takes no weight.** A weighted two-state job — the switch case, the whole
   reason `tiedWeights` exists — would come back a sequence compatible with both
   states while the reply still called it a preference. That is the fault
   `NO_LIGANDMPNN_WEIGHTS` exists to refuse; making it the default would be worse
   than refusing it.
3. **Its designs have no score**, so the column they are sorted by would quietly
   empty.

So it is named or it does not run. What `auto` does instead is *say* it was
there: a multi-state job on a worker that has DynamicMPNN comes back with a
`sequencer_note` naming it. Advertise, do not switch.

## What comes back, and what does not

| | |
|---|---|
| `source` | `dynamicmpnn` |
| `sequence` | the one sequence, on every designed chain — which is the claim |
| `states`, `state_chains` | how many conformations, and which chains of the joined file they were |
| `checkpoint`, `sampling_mode` | which file, and whether the other chains came in as context |
| `sample_id` | upstream's own `sample_000`, so a row can be traced to its `samples.csv` |
| `reproducible` | **`false`**, always. See below |
| `mpnn_seed` | **`null`**, always. See below |
| `score_note` | why there is no number |
| ~~`mpnn_score`~~ | **absent.** Not null, not zero |
| ~~`mpnn_confidence`~~ | **absent** |

### There is no score

Upstream's sampler writes `samples/samples.csv` with three columns —
`sequence_id`, `sequence`, `length`. No log likelihood, no perplexity, no
recovery. The numbers in the paper come from a *second* path, `eval.af3_evaluate`,
which folds every sample with a local AlphaFold 3 and normalises against decoy
structures (`eval.decoys.state1/state2`). AF3 is not here.

So a DynamicMPNN design arrives with nothing on it, and that is reported rather
than papered over:

- `mpnn_score` is **absent from the metrics**, not set to zero. A zero sorts to
  the top of a column of negative log likelihoods, so a missing number must never
  be written as a number.
- The designs come back **in the order they were sampled**, not best first.
  Nothing here can rank them.
- What judges one instead is the `preference` block already beside every
  multi-state design: ProteinMPNN `--score_only` against each state, with the
  design's own shuffled sequence as the control, and the `realized` figure that
  is the design's margin minus the control's. A design whose margin its own
  shuffled control reproduces has realized nothing.
- The scorer is **ProteinMPNN, the model whose approximation of this question
  DynamicMPNN exists to replace.** A DynamicMPNN sequence that scores badly may be
  a worse sequence or may be a sequence ProteinMPNN would never have written, and
  nothing here can tell those apart. The caveat is attached to every such block
  (`PREFERENCE_CAVEATS["dynamicmpnn"]`).
- **Keep upstream's own discipline.** Their numbers are decoy-normalised; the
  comparable check here is a fold of *both* states with a decoy, which is what
  `switch_evidence` asks for and refuses to run without. Do not report a number
  for one of these designs without saying which model produced it and what the
  control was.

### There is no seed

Not in `evaluate.yaml`, not in `sampling.py`, and no `torch.manual_seed`
anywhere on the path that was read. (`af3.model_seeds` is AlphaFold 3's, not the
sampler's.) So "same seed, same sequences", which is true of both the other
designers here and is measured for LigandMPNN, is **not true of this one**: the
same job run twice gives different sequences and nothing in this code can make it
not. `reproducible: false` says so on every design.

## What it refuses, and why each one is a refusal

Everything in this table is something upstream's own pipeline would do *quietly*
rather than fail on. That is what makes each one worth refusing rather than
warning about.

| refused | what upstream does | the sentence |
|---|---|---|
| **three or more conformations** | The README says the single-chain checkpoints "support up to 5 conformational states (k=2,3,5 available)". The shipped pipeline does not: `configs/evaluate.yaml` declares `eval.targets.state1` and `eval.targets.state2`, and `eval/pipeline.py`'s `build_request` reads those two keys **by name** rather than looping over whatever is under `eval.targets`. A `state3` key is **silently ignored** — the answer comes back designed against the first two with nothing saying so | `TOO_MANY_DYNAMICMPNN_STATES` |
| **one conformation** | It would run. With one structure the model has nothing the other two do not do better | `NO_DYNAMICMPNN_ONE_STATE` |
| **a weight** | There is no per-state coefficient anywhere in the config. A weighted job would return a compatibility sequence while the reply called it a preference | `NO_DYNAMICMPNN_WEIGHTS` |
| **a held residue** | No fixed-position key exists at all. The hold would be dropped and the residue would come back changed | `NO_DYNAMICMPNN_HOLD` |
| **more than one designed chain per state** | Each target is one `pdb_path` and one `chain_id`. A ring in two conformations has no way of being asked for | `NO_DYNAMICMPNN_MANY_CHAINS` |
| **a chain in the joined file that no state claims** | It would be put in one state's file or another's, changing the neighbourhood the sequence is chosen against without failing. `stateChains` records only the designed chains, which is why `stateContextChains` was added beside it | `NO_DYNAMICMPNN_CONTEXT` |
| **conformations of different lengths** | `inputs.resolve_alignment` raises only when no explicit alignment was given; with one, lengths may differ. Nothing here sends an alignment, so unequal lengths are refused rather than aligned by a rule nobody chose | in `dynamicmpnn_plan` |
| **a membrane bias** | The config has `targets`, `alignment`, `decoys` and a sample count, and nothing that carries a per-residue bias | in `DynamicMPNN.design` |
| **a `k2` checkpoint for three states** | Nothing checks the checkpoint's k against the number of states | in `dynamicmpnn_checkpoint` |

A spec that names DynamicMPNN is refused in **three** places with the same
sentences: the agent, above the approval gate, where it is free; the spec
builder and `validate_fold_spec`, which keep it off the queue; and
`dynamicmpnn_plan` on the machine, which is the one the worker runs. The
duplication is deliberate — it is `ligandmpnn_plan`'s arrangement, so that what
is refused and what is run cannot disagree.

## Ligands

Unknown, and said to be unknown. None of the fetched files (`pipeline.py`,
`inputs.py`, `sampling.py`, `evaluate.yaml`, the example target config,
`environment.yml`, `pyproject.toml`) reads a HETATM record, and the README says
only that it "generates protein sequences". `structure_utils.py` was not read, so
that is an absence of evidence rather than a confirmed no. Nothing here claims it
ignores a ligand. **A design around a cofactor or an ion wants LigandMPNN**,
which is known to see one and has run.

## Where it runs

Not inside RFdiffusion3's interpreter, which is the thing that made LigandMPNN
free. Upstream's `environment.yml`:

    python=3.10, numpy<2, pytorch, pyg::pyg, pyg::pytorch-scatter,
    pyg::pytorch-cluster, graphein==1.7.6, pytorch-lightning>=2.0,
    hydra-core, omegaconf, loguru, wandb, biopython, beartype, jaxtyping

`rc-foundry` here is numpy 2.5.5 on python 3.12. `numpy<2` alone settles it: the
two cannot share an interpreter, and `pytorch-scatter` and `pytorch-cluster` are
compiled extensions built against one torch build each, so a mismatch is an
`ImportError` at load rather than a bad answer at run time. The probe looks for
exactly that and reports numpy 2 by the pin it breaks, because that failure is
the one most likely to look like something else.

So this is **a second environment with a second torch** — the thing the core
image was built to avoid — and therefore a real image layer and a real decision,
not a 180 MB download. `setup --only dynamicmpnn` does not build it: building a
conda environment from somebody else's lock-free `environment.yml` either works
or leaves a half-installed tree, and nothing here has run a single inference to
know which. It fetches the weights, checks them, and prints upstream's three
commands.

### The checkpoints

Five, **committed into the repository** rather than published to a weights host,
so the address is a raw file on a branch.

| file | bytes | git object id |
|---|---|---|
| `single_chain_k2.ckpt` | 25,846,212 | `0c9f457bfc561f5f090c69ab8c74d3caa6d5f791` |
| `single_chain_k3.ckpt` | 25,843,339 | `f1f77f35b9f7ac30ac8d98af7b1bc4b3695fbe14` |
| `single_chain_k5.ckpt` | 25,846,724 | `3d4c4b93347f2e087d463a016300937e525f7c50` |
| `multi_chain_reload.ckpt` | 51,387,680 | `867785cc72fb5a21dffaf9a8b07fe8b0e9bde23b` |
| `multi_chain_no_reload.ckpt` | 51,394,001 | `1e78937c113e95d35020be509ed72524ed09cf08` |

Read from the GitHub contents API on 26 Dec 2026. **Upstream publishes no
sha256**, so `sha256` is `None` in `DYNAMICMPNN_WEIGHTS` and the installer
refuses rather than inventing one. What it checks instead is the **git object
id** — `sha1("blob <length>\0" + the bytes) — which the API returns and any copy
of the file can be made to reproduce. It is weaker than sha256 and it is a real
hash: a file that changed under the address fails it, which is also the pin,
since `main` is not a revision.

`multi_chain_*` were trained with the whole deposit encoded and are listed as
2-state; `single_chain_k*` on k conformations of one chain. `reload` against
`no_reload` is per-epoch cluster resampling against static sampling. **Nothing
here has measured a difference between any of them**; the default is
`multi_chain_reload.ckpt` for no better reason than that it is the one upstream's
own example command names.

## How a job becomes a run

`dynamicmpnn_plan` in `colab_worker.py`, for `ligandmpnn_plan`'s reason: the host
runs it to accept a job and the worker runs it to run one.

The model is driven by **its console script**, not by a script written into a
temporary directory the way LigandMPNN is. `dynamicmpnn-evaluate` is
`dynamicmpnn.evaluate:main` under `@hydra.main(config_name="evaluate")`, so the
whole interface is `key=value` overrides on a command line; reaching past it into
`eval/pipeline.py` would mean running a private API of a program whose public one
has never been run here. No config file is written: every key a job sets is
already declared in `evaluate.yaml`, so plain overrides reach them.

What one job sends:

    eval.model_ref=<checkpoint>          eval.num_samples=<num_designs>
    eval.targets.state1.pdb_path=<file>  eval.targets.state1.chain_id=<chain>
    eval.targets.state2.pdb_path=<file>  eval.targets.state2.chain_id=<chain>
    eval.sampling_mode=single|multi      eval.af3_evaluate=false
    model.temperature=<samplingTemp>     output_dir=<work>/dynamicmpnn_out
    hydra.run.dir=<work>/dynamicmpnn_hydra   hydra.output_subdir=null

Four things in there are decisions and not transcriptions:

- **`hydra.run.dir` and `hydra.output_subdir`.** Hydra writes a run directory
  wherever it is told and `.hydra/` inside it; on the hosted worker everything
  outside the job's own temporary directory is read-only, so both are named
  rather than left to a default that is the current directory.
- **`model.temperature`.** Upstream's default is `null`, meaning whatever the
  checkpoint was saved with. This stage has always carried `samplingTemp`, default
  0.1, which is ProteinMPNN's convention and not this model's. It is sent, and
  recorded on every design so that "0.1" is visible as a choice somebody made.
- **`eval.af3_evaluate=false`**, by name, because the decoy-normalised path needs
  an AlphaFold 3 executable this deployment does not have.
- **A path holding `, [ ] { } : ' " \` or a space is refused**, because Hydra's
  own parser reads those as structure and the failure arrives two layers down as
  a grammar error.

One file per conformation is written, holding that state's designed chain and —
only when `stateContextChains` recorded them — its context chains. The states were
moved apart along x by `build_multistate_fold_spec` to get clear of one another,
which is harmless: nothing superposes anything, each state's file is read on its
own, and translating a whole state does not change the geometry inside it.

The answer is `<output_dir>/samples/samples.csv`, read with the standard
library's `csv`. **The header is checked rather than assumed**: a column that
moved would otherwise be read as a sequence, and a renamed column is refused with
"upstream's output format has changed and nothing should be read off it until the
change is understood".

## Licence

**Code: MIT.** The `LICENSE` file is the MIT text, "Copyright (c) 2026
DynamicMPNN contributors", and `pyproject.toml` declares
`license = { text = "MIT" }`; GitHub's API agrees (`spdx_id: MIT`).

**Weights: not stated.** The five `.ckpt` files are committed into that MIT
repository, so the repository licence is the only one attached to them — but
unlike LigandMPNN, whose README says in words that it covers "the code and model
parameters", nothing upstream says the MIT grant extends to the parameters.
Treat the code as MIT and the weights as unstated, and settle it before
publishing those files to the bucket, which is a redistribution. Nothing has
downloaded one yet, so there is time. Registered in
[noncommercial.md](noncommercial.md); `DYNAMICMPNN_LICENCE`.

Its own dependencies were not audited: `graphein==1.7.6`, `pyg`,
`pytorch-scatter`, `pytorch-cluster`, `pytorch-lightning`, `wandb`.

## What was measured

Nothing about the model. `tools/check_dynamicmpnn.py` passes 159 checks against
a stand-in entry point and a stand-in interpreter — the plan's refusals, the exact
Hydra override list, the samples reader's header check, the spec builders, the
local runner and a whole job through the real queue, the hosted API's refusal,
both agents' sentences word for word, and five mutation tests that break a guard
and assert the suite notices. `check_ligandmpnn.py` (123), `check_agent.py`
(1,385), `check_agent.mjs` (940), `check_server.py` (1,427), `check_cloud.py`
(1,101), `check_stack.py` (264) and `check.mjs` (715) still pass.

Every one of those says *this code does what was read off upstream's source*.
None says *this works*, and none can. `--run` designs for real where it is
installed, and has never been run.

**One real bug, found by running a job rather than a function.** The round-trip
test — build the spec the agent builds, put it through the queue, read the
designs back — died with `'NoneType' object has no attribute 'score_only'`.
`realized_preference` is handed `FoldGenerator.mpnn`, and a sequence-only runner
has no ProteinMPNN, so a multi-state job on one crashed *after* designing and
lost the sequences with it. **The `ligandmpnn` runner had exactly the same hole**
and nobody had hit it, because no multi-state LigandMPNN job has run locally. It
is now a sentence on every design (`NO_PREFERENCE_SCORER`) saying no preference
was measured and not to report one.

## What was not

- **Any run at all**, local or hosted. No checkpoint downloaded, no environment
  built, no sequence designed.
- **The five-state claim.** The README says the single-chain checkpoints take up
  to five conformations and the shipped evaluation pipeline takes two. Whether
  the model class itself handles k > 2, and what entry point would reach it, is
  unresolved — the model class was not read. Until it is, three states are
  refused.
- **Ligands.** See above: unknown, not confirmed absent.
- **Whether its sequences are better.** The paper's 25% and 12% are upstream's,
  on their benchmark, normalised against their decoys and folded with an
  AlphaFold 3 this project does not have. Nothing here reproduces any of it, and
  the `preference` block is ProteinMPNN's opinion of a DynamicMPNN sequence,
  which is not the same measurement.
- **Which checkpoint to use.** Five files, no comparison.
- **`sampling_mode: multi`.** The code path exists and needs
  `stateContextChains`, which `build_multistate_fold_spec` now writes; no job has
  used it.

## Going hosted

**It is not hosted and no job can make it so.** Unlike LigandMPNN, which needed
no new image layer because it ships inside RFdiffusion3's package, this one needs
an environment that is not in either image. Publishing the weights would not
help: a machine with the checkpoints and no code to read them is not a
DynamicMPNN, which is the distinction `ligandmpnn_status`'s `image_cannot` state
exists for.

What hosting it would take, in order, none of it done:

1. A conda (or uv) environment in the worker image: python 3.10, numpy 1, torch,
   `pyg` and its two compiled extensions built against that torch, `graphein`.
   That is a second torch in the image and the size of it has not been measured.
2. A Dockerfile assertion that `dynamicmpnn.evaluate` imports and the model
   constructs, as both existing Dockerfiles do for LigandMPNN.
3. `deploy/aws/worker/build.sh weights dynamicmpnn` — 180 MB, **after** the
   weights licence question above is settled.
4. `PROTEINCAD_DYNAMICMPNN_PYTHON` on the worker.
5. A new machine: one that is up keeps the image it booted with.

Until then, a hosted job naming `sequencer: dynamicmpnn` is accepted by the API
and refused by the worker with what is missing, which is the same shape as
LigandMPNN's 1 December failure. The page's agent refuses `runner: dynamicmpnn`
up front and says so.

## Where the code is

| what | where |
|---|---|
| constants, checkpoints, the probe, `auto`'s reasons | `colab_worker.py`, section `dynamicmpnn` |
| the plan and its refusals | same file, `dynamicmpnn_plan` |
| the host class and the samples reader | same file, `DynamicMPNN`, `dynamicmpnn_samples` |
| the git object id check | same file, `git_blob_sha1` |
| stage two choosing a designer | same file, `FoldGenerator.sequencer_for` |
| the ProteinMPNN caveat on a preference | same file, `PREFERENCE_CAVEATS` |
| setup | same file, `setup_dynamicmpnn`; `setup --only dynamicmpnn` |
| spec settings, the state checks, the local runner | `design.py`: `sequencer_check`, `validate_fold_spec`, `build_multistate_fold_spec`, `DynamicMpnnRunner` |
| the agent's schema and refusals | `agent_tools.py`, `fold_design`; the page's in `web/src/agent/tools.js` |
| the tests | `tools/check_dynamicmpnn.py` |

## Going back

Nothing existing was changed to depend on it. A spec that says nothing about the
designer runs as it always did, `auto` is byte for byte what it was, and the new
settings are left out of a spec unless set. Three shared lines were touched and
each is reversible on its own: `SEQUENCERS` gained a name, `models_for` maps the
new name, and `mpnn_score` became absent rather than null when a designer reports
none. To remove it: delete `tools/check_dynamicmpnn.py` and this page, and revert
the sections named above.
