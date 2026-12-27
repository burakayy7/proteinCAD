# ProDiT

The sixth engine, and the first here that can be aimed at a **function** rather
than at a geometry. One transformer over both modalities: the amino acids by
discrete diffusion, the coordinates by continuous diffusion, denoised together,
so a design arrives with its own sequence and needs no separate sequence step.
[bjing2016/ProDiT][repo] — Jing, Sappington, Bafna, Shah, Tang, Krishna,
Klivans, Diaz and Berger, *Nature Machine Intelligence* 2026 ([preprint][paper]).
MIT for the code; **nothing for the weights** (see [Licence](#licence)).

[repo]: https://github.com/bjing2016/ProDiT
[paper]: https://www.biorxiv.org/content/10.1101/2025.09.03.672144

## NOT RUN

**No ProDiT job has ever run: not on this Mac, not on a card, not on the hosted
worker.** The model has not been installed and the checkpoints have not been
downloaded. Everything in this file was read out of upstream's source at commit
`2de7036` (25 September 2026) and is labelled as read. The host side — the plan,
the config this writes, every refusal, and the reading-back of a design — is
covered by `tools/check_prodit.py` against a stand-in interpreter, which is a
test of this project's code and not of the model.

Two numbers below come from upstream's paper and are theirs, not measurements
here: generations were predicted functional for 463 of 915 GO terms, and the
321M model is about five times smaller than ESM3's 1.7B.

## Why it is here

Two things nothing else in this build does.

- **A Gene Ontology term as the design objective.** Every other engine here is
  asked for a shape — a binder against these residues, a pocket around this
  ligand, a ring of this symmetry. This one is asked for a *molecular function*
  and conditions on it directly.
- **Sequence and structure in one model, trained jointly.** ESM3 writes both
  too; this is a diffusion model over both, with the step count and the
  temperature of each modality as separate knobs, and a `skew` that says which
  one gets resolved first.

## The one thing to know before using it

**The structure it writes is a C-alpha trace.** `make_ca_prot` builds a
37-atom residue, sets atom 1 — CA — present and leaves the other thirty-six
absent, and every eval writes its PDB through it. `data.all_atom` is `false` in
all six configs upstream ship. There is no N, no C, no O and no side chain.

That matters because **ProteinMPNN and LigandMPNN cannot read it.** Both build
each residue's neighbourhood from N, CA, C and O; LigandMPNN *drops* a residue
missing any of them, silently, and reports a confidence for whatever is left
(see [ligandmpnn.md](ligandmpnn.md), "A residue bonded to a ligand is not a
residue to it", for the same mechanism). So:

| | |
| --- | --- |
| ProDiT → DynamicMPNN or LigandMPNN | **does not work.** A trace has no backbone for either to read |
| ProDiT → Boltz-2, Boltz-1, ESMFold | works: those take the *sequence*, which ProDiT designed |
| ProDiT → BioEmu | works, for the same reason |
| ProDiT → `score_site`, `relax`, clashscore | not meaningful on a trace |

The honest shape of the workflow is therefore **ProDiT → fold/predict the
sequence it wrote**, with no MPNN stage in between — ProDiT *is* the sequence
stage as well as the backbone stage. If a full-atom backbone is wanted before an
MPNN, something has to build one, and this repository has no such step.

`ca_only_problem` in `colab_worker.py` is what says all this in one sentence; a
`fold` job whose designed chains are a bare trace is refused with it before
anything is spent. A `model: "mock"` job is exempt, because this project's own
placeholder geometry is a trace by construction and the mock pipeline has always
sequenced it — a placeholder was never a claim about a protein.

## Using it

**In the panel:** Design → `with` ProDiT → pick a protocol → `make`. There is
nothing to load and nothing to pick: no target, no hotspots, no ligand. `Preview
spec` shows the eval block that will go into upstream's config, or says what is
wrong with it.

**From the agent:** `design_catalogue engine=prodit`, then
`load_skill prodit-reference`, then `build_spec`, then `submit_design`.

**On a machine of your own:**

    python3 proteincad/colab_worker.py setup --only prodit     # 4.8 GB
    python3 -m proteincad

and a `prodit` runner appears — **if** the install finishes, which nobody has
done. Unlike `rfd3` it is not in `REAL_RUNNERS`, so it is never the default: a
default that quietly changed which model draws a backbone, to one no job has
ever run on, is the one thing a default must not do. Ask for it by name.

**On the hosted GPU:** nothing is wired up. See [Going hosted](#going-hosted).

## The protocols

| id | upstream's eval | config | checkpoint | takes |
| --- | --- | --- | --- | --- |
| `codesign` | `CodesignEval` | `experiments/codesign/config.yaml` | 321M (4.8 GB) | a length |
| `function` | `FunctionConditioningEval` | `experiments/function/config.yaml` | 576M (8.6 GB) | a length and GO terms |
| `multistate` | `MultistateEditEval` | `experiments/lysozyme/config.yaml` | 576M | **refused** |

The pair — eval class *and* config file — is fixed and is not a setting,
because **the architecture lives in the config and not in the checkpoint**: 321M
is `dim: 768` with `attn_mask: 2`, 576M is `dim: 1024` with `attn_mask: null`,
and loading one under the other's config is a shape error a long way into the
load. Nothing here rewrites a `model:` key.

### Not offered, and why

- **`multistate`.** Upstream's protocol takes the starting protein as a `.npz`
  in their own packing plus a per-residue mask as a `.npy`, and the repository
  ships two of each — lysozyme (`1dpx_A`) and carbonic anhydrase (`6lux_A`) —
  and no program that makes either from a PDB. Writing one here would mean
  guessing their array names and dtypes, which is how a model silently designs
  against the wrong thing. It is listed in the catalogue, with that sentence,
  rather than left out: what is missing should be readable.
- **Unconditional structure generation**, the README's first example.
  `StructureGenerationEval.setup()` is `pass`, and the `run_batch` it inherits
  from `CodesignEval` then reads `self.struct_sched_fn`, which only the
  overridden `setup` builds. Read from the source as an AttributeError and not
  run. `codesign` does the same job and keeps the sequence.
- **Unconditional sequence generation.** `SequenceGenerationEval.compute_metrics`
  calls ESMFold in a second conda environment through
  `scripts/switch_conda_env.sh`, and its flag (`run_esmfold`) defaults to true.
- **Anything with a ligand.** `model.ligand` is `false` in every shipped config,
  so the published checkpoints have no ligand head; the ligand branch in
  `CodesignEval` wants a SMILES and upstream's `Ligand` class, which reads a
  chemical component dictionary (`data/boltz/ccd.pkl`) the repository does not
  ship. Refused by name. RFdiffusion3 and RFdiffusionAA remain the engines for a
  protein around a cofactor, an ion or a nucleotide.

## How a job becomes a run

There is no inference entry point. The repository is, in its own words,
"provided for *in silico* research reproducibility", and the only program in it
is `train.py`; a design run is

    python train.py --config <yaml> --validate --devices 1 --workers 0

— a PyTorch Lightning validation pass whose validation set is a generator.
Everything a job would want to say is a key in that YAML and not a flag. So
**this engine's job is a config file**, and `prodit_plan` writes it:

1. `prodit_plan(spec)` resolves the length, the step count, the temperatures,
   the terms and the seed, and returns the eval block plus the keys to set
   around it. One function, run by the server to accept a job and by the worker
   to run one, for `rfd3_plan`'s reason: what is refused and what is run cannot
   disagree. It touches no model, no checkout and no network, so the hosted API
   can run it on a machine with no ProDiT on it.
2. `PRODIT_CONFIG_SCRIPT` runs in ProDiT's interpreter — OmegaConf's job, and
   OmegaConf is not in this project's standard library — and loads *upstream's
   own config*, puts this job's eval block in place of their five, sets the keys
   in `PRODIT_OWNED`, makes their `splits/...` paths absolute, and saves the
   result resolved. Everything else in the file they wrote is untouched.
3. `train.py` runs from the job's own scratch directory with the checkout on
   `PYTHONPATH`, because `train.py` makes `workdir/<name>/` beside wherever it
   is started and in a container the checkout is a read-only layer.
4. Designs are picked up as they land. A batch is written together — the trace
   first, the FASTA after it — so the FASTA is what is waited for, and
   `prodit_design` then checks the length of the sequence against the length of
   the trace against the length that was asked for. A mismatch is reported on
   the design rather than dropped.

### Two flags that are the whole arrangement

Read out of `openprot/model/wrapper.py`, and they pull in opposite directions:

| | |
| --- | --- |
| `run_inf` | gates the **sampling**, in `validation_step_extra`. Must be **true** or nothing is generated at all — the name reads like the opposite |
| `run_metrics` | gates `compute_metrics`, where every number upstream report comes from. **False** here, because each of those shells out to a conda environment this project does not have (`eval` for ESMFold, `deepfri` for the GO recall, `chai` for Chai-1) or to a sibling checkout of DeepFRI |

`run_metrics` is read with a default of **true**, so leaving it out would run the
DeepFRI call on every GO job and fail after the designs had landed.
`FunctionConditioningEval.compute_metrics` has no flag of its own between it and
that call, so this one key is the only thing that stops it.

That is also why a ProDiT design arrives with **no self-consistency number**
beside it. The numbers this project puts on a design come from its own stages:
Boltz or ESMFold for the fold, PLACER for a site.

## What a job may change

`PRODIT_OWNED` in `colab_worker.py`. The settings a person or the agent may
send, all under `spec.run`:

| key | config key | notes |
| --- | --- | --- |
| `length` | `sample_length` | one exact number, not a range. Up to 512 |
| `steps` | `steps` | default is the protocol's: one per residue for `codesign`, 600 for `function` — upstream's own numbers for their own configs |
| `skew` | `skew` | which modality resolves first. 0 together, 1.0 structure first |
| `structTemp` | `struct.temp_factor` | 0.5 in every config upstream ship |
| `seqTempStart`, `seqTempEnd` | `seq.temp_start`, `seq.temp_end` | the sequence temperature is ramped between them |
| `goTerms` | `terms` | `function` only. Each term gets `numDesigns` designs of its own |
| `guidance` | `guidance` | `function` only. 3 is upstream's |
| `numDesigns`, `batchSize`, `seed` | `num_samples`, `batch`, `data.seed` | a batch is sampled and written together, so the batch size is also how often a design appears |

### Refusals

- a length under 16 or over 512 (`PRODIT_MAX_LENGTH`) — the attention is
  quadratic in the length and no card here has run this at all, so above that
  the only thing learned would be where the memory runs out;
- `goTerms` on a protocol that does not take them, or missing on `function`;
- a GO term outside the checkpoint's vocabulary, named, with the vocabulary's
  size. It is **not** substituted for a nearby one: a design for the wrong
  function scores as a design. The vocabulary is the keys of
  `splits/go_vocab.json` in the checkout; where that file cannot be read the
  plan says the terms were not checked rather than refusing them;
- a ligand, for the reason above;
- the `multistate` protocol.

Picked residues are not refused — they are ignored, with a note saying so,
because a spec built by the panel carries the view it was built from.

## The seed

**Upstream's `train.py` never calls `seed_everything`.** `data.seed` is set from
the job and recorded on every design so that the number is written down, and
whether it reaches the sampler has not been checked here. Two runs of the same
ProDiT job may not give the same designs. That is a difference from every other
engine in this build, where a repeated seed repeats the run.

## Licence

**The code is MIT**, copyright 2026 to the nine authors. The notice covers "the
Software and associated documentation files".

**The weights have no licence at all.** They are two files in a public Google
Cloud Storage bucket — `storage.googleapis.com/prodit/321M.ckpt` and `576M.ckpt`
— with no licence file beside them and no statement in the README, the paper or
the repository about what may be done with them. That is not the same as
permissive: it is unstated. It is registered in
[noncommercial.md](noncommercial.md) beside the other unresolved ones, and it is
why `collect_prodit` in `deploy/aws/worker/publish-weights.py` **refuses** to
mirror them into this project's bucket. The override is
`PROTEINCAD_PRODIT_WEIGHTS_LICENCE_CHECKED=yes`, which is there to be typed by
somebody who has read that row and got an answer, not by a build script.

There is also **no published sha256**. The bucket serves a CRC32C in its
`x-goog-hash` header, which is recorded in `PRODIT_WEIGHTS` beside the byte
count, and that is the whole of what can be verified against:

| file | bytes | CRC32C | parameters |
| --- | --- | --- | --- |
| `321M.ckpt` | 5,150,866,007 (4.8 GiB) | `5FcIUQ==` | 321M, `dim: 768` |
| `576M.ckpt` | 9,221,444,602 (8.6 GiB) | `TTbsrQ==` | 576M, `dim: 1024` |

Sizes from a HEAD request on 26 December 2026; both files were last modified 15
July 2025. They are large for their parameter counts because they are Lightning
*training* checkpoints: optimizer state and an EMA copy travel with them.

## Hardware

Nothing is measured, and three things are worth saying before a card is paid
for.

- **The 576M checkpoint is 8.6 GB and `g4dn.xlarge` has 16 GB of system RAM.**
  Lightning loads a checkpoint to CPU memory before it reaches the card, so the
  GO protocol — the interesting one — may not load on the cheapest machine at
  all. The 321M file is 4.8 GB and is the safer one. Neither has been tried.
- **Upstream's configs assume eight GPUs** and sample batches of 100. This sends
  `--devices 1` and a batch of however many designs were asked for.
- **Apple silicon is untried.** `prodit_device` returns `cpu` on a Mac, which is
  a refusal to claim rather than a preference: upstream ask for `precision:
  16-mixed`, Lightning would map `accelerator: auto` to `mps`, and nobody has
  run either. On the CPU a 300-residue GO design is 600 passes through a
  576M-parameter transformer, and that has not been timed.

## What upstream's dependency list leaves out

`networkx` (`openprot/utils/structure.py`), `tqdm` (`train.py`,
`openprot/model/wrapper.py`) and `pandas` (`openprot/evals/codesign.py`) are
imported at module scope and are not in the README's list. They are in
`PRODIT_DEPS`. `neptune` *is* in the list and is imported at the top of
`openprot/utils/logger.py`, so it is needed even though `logger.neptune` is
false in every config this writes; `NEPTUNE_MODE=offline` is set so that a
container with no network does not hang on it.

## Going hosted

**Nothing has been built and nothing has been published.** What it would take,
and none of it has been run:

```sh
cd deploy/aws/cdk && npx aws-cdk@2 deploy      # ships sqs_worker.py and cloud_api.py
deploy/aws/worker/build.sh image               # a new layer: the checkout and torch 2.2
deploy/aws/worker/build.sh weights prodit      # 4.8 GB -- REFUSED until the licence is settled
```

then a *new* machine, because one that is up keeps the image it booted with.
ProDiT is **not** in `CORE_ENGINES`, so it would live in the classic image and
cost no boot that does not use it. Three things are deliberately not done:

- **The Dockerfile layer is not written.** A third torch (2.2.0 on cu121, beside
  RFdiffusion's and RFdiffusion3's 2.11 on cu126) plus a 4.8 GB checkpoint is a
  real addition to a 22 GB image, and it is the owner's call.
- **No mount and no environment variable was added to the classic container.**
  `tools/check_cloud.py` asserts that command is byte-identical to the
  `refs/backup/before-boot-split` snapshot, which is the guard that keeps the
  boot split revertible. Adding `/models/prodit` and the three
  `PROTEINCAD_PRODIT_*` variables breaks it, so that goes in with the image
  layer and with the owner's decision about that invariant, not before. The
  shim (`deploy/aws/worker/model_runner.py`) *does* declare the three
  variables, so the container reads them the moment they are set.
- **The weights are not published**, and `collect_prodit` refuses to publish
  them. See [Licence](#licence).

Until the layer exists, a hosted ProDiT job is accepted by the API (the plan
runs anywhere) and then fails on the machine with the engine's own sentence,
naming the interpreter and the checkout.

## Where the code is

| what | where |
| --- | --- |
| constants, licence, environment, probe, the CA-only check | `colab_worker.py`, section `prodit` |
| protocols, settings, the plan, the config script, reading a design back | same file, `everything ProDiT can do` |
| the runner | same file, `running ProDiT`; `ProditGenerator` |
| install | same file, `setup_prodit`; `setup --only prodit` |
| validation, the local runner | `design.py`: `validate_prodit_spec`, `ProditRunner` |
| the fold-stage guard | `design.py`: `validate_fold_spec`, via `ca_only_problem` |
| what the agents read | `web/skills/prodit-reference/SKILL.md`, named by `choose-the-engine` |
| the tests | `tools/check_prodit.py` |

## Going back

Nothing existing was changed to depend on it. The one change outside this
engine's own surface is the C-alpha check in `validate_fold_spec`, which is a
guard on a file and not on an engine, and which exempts `mock`. To remove the
engine: delete `tools/check_prodit.py`, `docs/prodit.md` and
`web/skills/prodit-reference/`, and revert the sections named above.
