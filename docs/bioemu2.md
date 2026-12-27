# BioEmu: an ensemble instead of a structure

Every other model in this build answers with **a** structure. BioEmu answers
with **many**: a diffusion model trained to draw from a system's equilibrium
distribution, so a sequence comes back as a pile of conformations and the
question becomes what is in the pile. That is the last stage of the workflow
this build is being pointed at — ProDiT draws the backbone, a sequence model
writes the sequence, Boltz-2 folds it to see whether the sequence *reaches* the
shape, and BioEmu asks whether that shape is the **only** one the sequence has.

**Nothing here has run.** Not on this Mac, which cannot run it at all, and not
on the hosted GPU, which has no card it has been shown to fit on. Everything
below was read from upstream's README, model card, `docs/` and paper on
26 December 2026; what is a quotation is in quotation marks and what is this
build's own decision says so. The first real job will find what that got wrong,
and this page is written so that it is obvious which lines to come back and fix.

[repo]: https://github.com/microsoft/bioemu2
[card]: https://huggingface.co/microsoft/bioemu2
[paper]: https://arxiv.org/abs/2611.27924

## Two models, and why both

| | BioEmu-2 | BioEmu-1 |
|---|---|---|
| id here | `bioemu2` | `bioemu1` |
| package | `bioemu2` 0.1.0rc0 (a pre-release, 20 Oct 2026) | `bioemu` |
| checkpoint | `bioemu2-preview`, 1.9 GB, about 500M parameters | `bioemu-v1.1`, 119 MB, about 31M |
| takes | protein, RNA, DNA, ligands (CCD code, SMILES or InChI), ions, modifications, any number of chains | one protein chain, "This code only supports sampling structures of monomers" |
| gives | heavy-atom structures | backbone frames (side chains and MD relaxation are separate steps) |
| upstream status | research preview; `bioemu2-preview` is the only checkpoint | "This repository is no longer maintained. Please check out BioEmu2." |

The reason both are offered rather than only the newer one is in BioEmu-2's own
paper, section 3.2: **"BioEmu1 is still best on single protein dynamics, likely
because it has been fine-tuned on experimental protein stabilities which is not
yet the case for the current BioEmu2 release."** A single designed chain is
exactly that case and is most of what this build makes, so offering only
BioEmu-2 would mean offering the worse model for the commonest job. BioEmu-2 is
still the default, because it is the maintained one and the only one that can
see a ligand, a second chain or a nucleic acid — which the plan refuses for
BioEmu-1 by name rather than sampling the protein alone and saying nothing.

## What a BioEmu ensemble is NOT

This is the part the agents are told, because the picture is persuasive and a
number on its own never carries the caveat.

- **Not molecular dynamics.** There is no time, no order of events, no rate and
  no barrier between the shapes. Upstream: *"The returned frames are
  independent samples, not a time series."* Their paper adds that kinetics
  remain "experimental" and that dynamics outputs should be read as qualitative
  hypotheses rather than quantitative kinetics, and that nearly all of the
  dynamics training data comes from MD of up to 1 μs.
- **Not free energies.** The model card's own heading is *"Uncalibrated
  ensembles"*: sampling frequency *"must not be interpreted as a calibrated
  Boltzmann probability or quantitative free energy"*. The paper's abstract
  quotes "free-energy errors near 1 kcal/mol across tested proteins and
  complexes" — **tested** proteins, which are deposited ones, not designs.
  Nothing has validated this model on a designed sequence, here or upstream.
- **Not a measurement.** Model card: *"Outputs are plausible hypotheses, not
  measurements."*
- **Not a count of states.** A cluster is a cut at a threshold somebody chose.
  Move the threshold and the number moves with it, which is why every reply
  reports the count at 1, 2 and 3 Å rather than one number.
- **Not evidence about your design, without a control.** The same model run on
  a scrambled sequence of the same length also produces an ensemble, with a
  spread and with clusters in it. This is the `switch_evidence` discipline
  (a screen that has never been shown to reject anything has not been shown to
  work) and the lesson behind *a second state must be sampled, not typed*: with
  no control the reply says, in a sentence, that nothing has been shown.

Upstream's other stated limits, recorded because they bear on how it would be
used here: quality "is expected to fall for shallow or poor MSAs"; it "does not
generate sequences, and it does not predict binding affinities"; it "may
struggle to produce physically plausible structures for extremely large
complexes (over 10k tokens)"; and branched glycans "are absent from current
model training data, so their generated structures are extrapolations".

## Can it run on the GPU this deployment has? Not shown.

Two of upstream's own statements disagree, and both are recorded in the refusal
rather than one being picked:

- the model card: *"with an 80 GB A100 being the smallest tested device"*;
- the README's tested-hardware list, which names **V100** (compute capability
  7.0), **T4** (7.5), **A100** and **RTX A6000** (8.0/8.6) and **B200** (10.0)
  — with no VRAM figure against any of them.

The README also says *"BioEmu2 requires Linux and an NVIDIA GPU; macOS and
Windows are not supported"*, *"GPUs with compute capability below 7.0 are not
supported"*, and that context-parallel sampling "requires at least four GPUs".
The paper's methods say batches of five were run on A100-80GB "and
out-of-memory cases were retried with lower batch-size and/or rerun on B200
GPUs". **No minimum VRAM is stated anywhere.**

This deployment's cards are a T4 (16 GB) and an L4 (24 GB) — `GPUS` in
`colab_worker.py`, and that list is the whole of what the system knows about
machines. So:

> **The gate.** A BioEmu job is refused on any machine whose VRAM is below
> `PROTEINCAD_BIOEMU_MIN_VRAM_GB`, which defaults to **80**, the figure the
> model card calls the smallest tested device. The refusal quotes both sources,
> names the roomiest machine this deployment actually offers (read from the
> catalogue, so it cannot name a type IAM would then refuse), and says the two
> ways to open the gate: **add a bigger instance type to `GPUS` and redeploy**,
> or **set `PROTEINCAD_BIOEMU_MIN_VRAM_GB` on the worker if you have measured
> that it fits** — and write down what you measured.

It is a refusal rather than a slow job because an out-of-memory crash costs a
boot, and because the honest answer to "does it fit in 16 GB?" is that nobody
here knows. A machine type this build has never heard of is **not** refused: an
unknown machine is not evidence that a job will fail, which is the rule
`engine_arch_problem` already follows.

Upstream's own levers for memory, if somebody tries: `precision` defaults to
`bf16-mixed` for the trunk embedding and denoising "always runs in float32";
then context parallelism (four GPUs); then tiled kernels, which the docs call
"a last resort" and say "trade speed for memory". `batch_size` defaults to
`num_samples`, which is the shape that runs out of memory first, so it is left
unset here unless a job asks.

## How a job becomes a run

`bioemu_plan` in `colab_worker.py`, and it is one function on purpose — the
same reason `rfd3_plan` is: the server runs it to accept a job and the worker
runs it to run one, so what is refused and what is run cannot disagree. It
resolves the model, the sample count, the steps, the batch size and the system,
and returns `problems` as a list of plain sentences.

The worker stage is `kind: "ensemble"`, which `Pipeline.route` sends to
`BioEmuGenerator`. Inside, it writes a request and runs `BIOEMU_SCRIPT` in the
BioEmu interpreter. The API is upstream's, quoted from their README and docs:

```python
from bioemu2 import EmuSession, System, load_model, save_frames
model = load_model(device="cuda", checkpoint="bioemu2-preview")
system = System.from_description(proteins=[{"sequence": "..."}])   # or System.from_cif(path)
session = EmuSession(system, model=model, mode="equilibrium")
save_frames(session.sample(num_samples=8, seed=..., batch_size=...), out)
```

`save_frames` writes **`samples.xtc`** (a trajectory) and **`topology.cif`**,
plus `physicality.json` with one entry per frame. Upstream's CLI equivalent is
`bioemu2 sample-equilibrium --pdb-id 1AKE --out outputs/adk`.

### The biggest unknown: getting the samples out

A `.xtc` is a compressed GROMACS trajectory and nothing in this project can
read one. **A pure-Python XTC reader was deliberately not written**: it is a
few hundred lines of bit-packing that could not be verified here against a real
file, and an unverified binary parser that looks right is exactly the failure
this project keeps writing down. So the worker converts, in the image, to a
multi-model PDB — and because **which converter the image will have is not
known**, it tries each of `PROTEINCAD_BIOEMU_CONVERTERS` (`mdtraj`, then
`mdanalysis`) in turn and reports in `metrics.converter` which one worked. If
none does, the job **fails** with the list of what it tried and the exception
from each; the `.xtc` is left where it is and nothing is substituted for the
samples. The probe refuses the environment up front if neither library is
importable, so this is found before a card is started rather than after.

Whether `mdtraj.load(xtc, top=topology.cif)` reads an mmCIF topology at all is
**unverified**. If it does not, the fix is upstream's `[viz]` extra or a
`topology.pdb`, and this paragraph is the one to come back and rewrite.

### What comes back

One design per job, not one per sample: `ensemble_<model>_<n>.pdb`, the whole
multi-model file, with `metrics` carrying the model, the checkpoint, the sample
count, the steps, the seed, the converter and `physicality`. One file rather
than two hundred because the reader takes a multi-model file, and because the
viewer reads the first model of one — so a page that knows nothing about
ensembles shows a sample instead of breaking.

## Reading the pile

`web/src/core/ensemble.js`, one implementation for both agents (the page runs
it directly, the server through `tools/agent_core.mjs` and
`headless.ensemble_summary`), so the two cannot report different numbers.
Nothing in it is new geometry: `pairStructures` does the pairing and the
heavy-atom fit, `kabschRotation` the Cα fit, both already in `web/src/core/`.

- **spread** — mean, median and worst Cα RMSD over every pair, the pair that is
  furthest apart by name, and the radius of gyration across the set.
- **clusters** — leader clustering in input order at `cluster_rmsd` (default
  2 Å), each group's representative replaced by its **medoid**, sizes and
  populations, and each group's distance to the largest. Deterministic: no
  random seeding, no k-means, so the same samples give the same groups every
  run and a test can depend on it. `clusters_at` repeats the count at 1, 2 and
  3 Å, because the count is a property of the cutoff as much as of the protein.
- **to_reference** — Cα and heavy-atom RMSD of every sample to the designed
  state (or to Boltz-2's prediction), which sample moves furthest and where, and
  `within`: how many samples are inside `near_rmsd` of it. A count at a cutoff,
  **not** a folded fraction and not a stability.
- **control** — the comparison, and the only part that is evidence. A control
  whose spread matches the design's gets the verdict *"this run has NOT
  distinguished the design from a sequence that should not fold"*.

## Using it

**From the agent:** `ensemble_check` — free, no GPU, reads an ensemble already
in the workspace. Playbook `bioemu-ensemble`. Submitting the sampling job
itself goes through the normal job path with `kind: "ensemble"`; on every
machine this deployment can currently start, that comes back as the refusal
above before anything boots.

**In the panel:** Motion tab → *Sampled ensemble*, which reads a multi-model
file that is open and shows the clusters, the spread and the control line.

**On this Mac:** nothing. There is no `setup --only bioemu2` and no local
runner, because upstream need Linux and an NVIDIA GPU and there is nothing here
that could be installed. The plan says so in upstream's own words rather than
failing later.

**Weights** are not in our bucket and there is no `build.sh weights bioemu`:
both packages fetch their checkpoint from Hugging Face on first use and cache
it (`HF_HUB_CACHE`, or `PROTEINCAD_BIOEMU_WEIGHTS` here). What is recorded in
`BIOEMU_WEIGHTS` is what Hugging Face publishes for each LFS object, read from
their API on 26 Dec 2026 — **nothing was downloaded, so no file here has been
hashed**:

| | path | bytes | sha256 (HF's LFS oid) | revision |
|---|---|---|---|---|
| BioEmu-2 | `checkpoints/bioemu2-preview/checkpoint.ckpt` | 2,047,661,181 | `3b4ba923…c07a81` | `dd4b0c1b…d75242` |
| BioEmu-1 | `checkpoints/bioemu-v1.1/checkpoint.ckpt` | 125,195,114 | `c2fa4e30…350fa2` | `1fec9d44…893e9e` |

BioEmu-1 also pulls about 3.5 GB of AlphaFold2/colabfold weights into
`~/.cache/colabfold` on first use, which its README states and which a
read-only container will have to be given a writable path for.

## Licence

MIT for **both** the code and the weights: the repository `LICENSE` is the
plain MIT text ("Copyright (c) Microsoft Corporation") and the model card's
licence field is `mit`. The card then says, *outside* the licence, "BioEmu-2 is
released for research purposes." and "We do not recommend using it in
commercial or real-world applications without further testing and
development.", and lists among out-of-scope uses "uses that violate applicable
law, export controls, or the Microsoft Acceptable Use Policy." Those are a
recommendation and an acceptable-use pointer rather than a term of the MIT
grant, and `docs/noncommercial.md` records the exact words and the tension
between them. `BIOEMU_LICENCE` in `colab_worker.py` is the constant
`tools/check_licences.py` watches.

## Checks

```sh
python3 tools/check_bioemu2.py     # the plan, the gate, a stand-in interpreter, the reader
python3 tools/check_agent.py       # ensemble_check in the loop
node tools/check_agent.mjs         # the same refusals in the page
```

`check_bioemu2.py` runs **no model**. The reader is checked against a planted
answer: calmodulin's C lobe is turned through exactly 0, 30 and 60° to make a
3/4/2 split, and the reader has to come back with three clusters of those sizes
and with the three unturned copies sitting on the reference. A rotation of the
*whole* molecule has to come back as 0.00 Å, which is the check an
implementation that forgets to superpose fails. The same samples as nine
separate files and as one multi-model file have to agree. The worker is checked
against a stand-in interpreter that answers the probe and nothing else, and the
refusal path is checked to append **no design at all** — an ensemble job that
cannot run must not leave something shaped like a result behind it.

## Where the code is

| what | where |
|---|---|
| constants, licence, weights, the gate, the plan, the runner | `colab_worker.py`, section `BioEmu: a sampled ensemble` |
| the stage | same file, `stages["ensemble"]` |
| the reader | `web/src/core/ensemble.js` |
| the action both agents call | `web/src/agent/core.js`, `ACTIONS.ensemble_summary` |
| the tool | `agent_tools.py` `ensemble_check`; `web/src/agent/tools.js`; `headless.ensemble_summary` |
| the panel | `web/src/ui/motion.js` |
| the playbook | `web/skills/bioemu-ensemble/SKILL.md` |

## What is still to do

1. Run one. Everything above is documentation turned into code.
2. Settle the trajectory conversion (the `.xtc` paragraph).
3. Find out what it actually needs in VRAM, on a card big enough to ask, and
   then put a measured number in `PROTEINCAD_BIOEMU_MIN_VRAM_GB` with the
   measurement beside it.
4. Decide whether BioEmu-1's backbone-only output needs its side-chain step
   (`bioemu[md]`) before `stereochemistry` or `relax_structure` can say
   anything about a sample.
5. An image. BioEmu is in neither the core nor the classic container and needs
   its own interpreter (Python 3.12+, a torch of its own); on the split-boot
   argument in `docs/boot-modes.md` it is a third pack, not a line in core.
