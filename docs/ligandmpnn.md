# LigandMPNN

The sequence step that can see what a backbone was built around. ProteinMPNN is
given a backbone and nothing else, so a pocket drawn around a haem, an ion or a
strand of DNA is sequenced as though the pocket were empty. LigandMPNN takes the
nearest atoms of everything that is not protein as part of each residue's
neighbourhood, and chooses against them.

It is a second designer for stage two (`kind: fold`), not a new stage. Everything
around it — holding residues, tying copies, the bilayer, folding the result with
Boltz-1 or ESMFold, scoring a site — works the same with either.

From the Institute for Protein Design, MIT; the checkpoints are the ones
[dauparas/LigandMPNN][upstream] publishes. It runs from the copy that ships in
`rc-foundry`, RFdiffusion3's package.

[upstream]: https://github.com/dauparas/LigandMPNN

## Why it is here

The only model in this build that the ligand designs were missing. RFdiffusionAA
and RFdiffusion3 draw a protein around a cofactor or an ion; until this, the step
that chose the amino acids touching it never saw it. Every note on those engines
carried the same sentence — *the ProteinMPNN here is not ligand-aware* — and the
agent was told to say so beside each result.

For the project's own goal it is the ion-binding sites of a rotor and the DNA- or
cofactor-bound parts of a motor, where the residues that matter are exactly the
ones ProteinMPNN is blind to.

## Using it

**In the panel:** Design → *Sequence and fold* → `sequence with`. *Whichever is
there* is the default and means LigandMPNN where the structure holds a ligand,
an ion or nucleic acid and the machine has it, ProteinMPNN everywhere else.
LigandMPNN also takes a `noise` (below) and *side chains of held residues*.

A structure you have loaded can be sequenced from the same section: *sequence what is
loaded* names the structure, the chains to design (empty: every protein chain), the
residues to hold (*From selection* fills them from what is selected, protein residues
only) and whether the copies are tied, and **Sequence** sends it with the settings
above. Everything not designed is held fixed and seen. Added 20 Dec 2026: before it, the
panel reached LigandMPNN only from a button on a backbone a design job had drawn, so a
real protein with a haem or a metal bound could be sequenced by the agent
(`fold_design file=...`) and not by a person. It is the page's use of `POST /fold`, the
route the agent takes, local and hosted.

**From the agent:** `fold_design(..., sequencer="ligandmpnn")`, with `noise` and
`side_chain_context` beside it. Left out, `sequencer` is `auto`.

**A `.cif` in the workspace works, ligands included.** `fold_design file=4HHB.cif
chains=["A"]` designs chain A and holds the other chains and the haems as context,
because the server converts an mmCIF to PDB atom records (`design.as_pdb`) before
anything reads it. Until 21 Dec it did not: every line of an mmCIF atom loop begins
`ATOM`, so the file was accepted as PDB and the worker failed with
`no usable binder chain (asked for A; it holds A, C, G, H, L, M, P, S, T, V)`, those
letters being the first letters of residue names. The workaround that does *not* do
what was wanted is `crop_structure` on the chain: it keeps a ligand only where its
residue number falls inside the cropped span, so a haem numbered 142 beside a chain
that ends at 141 is dropped, and LigandMPNN runs with "no ligand, metal or nucleic
acid" to see (the first hosted job, 21 Dec, was exactly that). A structure whose
atoms are not in PDB columns and is not mmCIF is refused with that reason.

**On a Mac, with no GPU and no account:**

    python3 proteincad/colab_worker.py setup --only ligandmpnn     # 42 MB
    python3 -m proteincad

and a `ligandmpnn` runner appears. It needs RFdiffusion3's environment
(`setup --only rfd3`, which is where LigandMPNN lives) and installs it, without
that engine's 2.7 GB checkpoint, if it is not there. Designs on it are free and
do not stop for approval. It **chooses a sequence and does not fold it**: every
design says `folded: false` and why, and the check that the sequence returns to
its backbone is a second job on a runner with a GPU.

**On the hosted GPU:** see [Going hosted](#going-hosted). The weights are published and the
image and API are current (checked 20 Dec 2026); no job has run there since.

## What `auto` does

| the file holds | LigandMPNN is here | the job runs |
|---|---|---|
| a ligand, an ion or nucleic acid | yes | LigandMPNN |
| a ligand, an ion or nucleic acid | no | ProteinMPNN, and each design carries `sequencer_note` saying what it could not see |
| none of those | either | ProteinMPNN, as it always was |

Water does not count. A spec that names a designer gets that one, and if it is
not there the job fails and says what is missing: nothing is substituted, because
two models' numbers in one column is how a comparison goes wrong.

It is not a better ProteinMPNN. With nothing bound it has only a smaller
neighbourhood (32 neighbours against 48), which is why `auto` leaves it alone
there; naming it on a bare protein works and the design says there was nothing
for it to see.

## What comes back

On every design, beside the sequence:

| | |
|---|---|
| `source` | `ligandmpnn`, or `ligandmpnn+boltz1` / `+esmfold` once a fold was checked |
| `mpnn_score` | the mean negative log likelihood of the sequence it chose, over the residues it designed: ProteinMPNN's own definition, so a sort by it means the same; lower is better. **Not comparable across the two models** |
| `mpnn_confidence` | the same number as a probability, `exp(-mpnn_score)`. The model's confidence in its own answer, not a fold check and not an affinity |
| `ligand_confidence` | the same over the residues near a ligand. Absent when nothing was near one |
| `ligand_context` | what it could see: `HEM ×4, PO4 ×2`. Empty means nothing |
| `ligand_bound_residues` | residues LigandMPNN treated as part of the ligand and so did not design. They keep the identity they had |
| `noise`, `mpnn_seed` | which checkpoint, and the seed used; a job that sent none has one chosen and recorded, so it can be repeated |
| `sequencer_note` | said when it matters: no ligand to see, or `auto` fell back |

## Noise

The number in a checkpoint's name is how much coordinate noise it was trained
with, in ångströms: 0.05, 0.10 (the default), 0.20, 0.30. A model trained on
noisier coordinates is less tied to the exact backbone, which is the trade to
want for one a diffusion model drew and not a crystal.

On 4HHB chain A, eight sequences at T=0.1 from each checkpoint, native-sequence
recovery was 59.2, 61.6, 55.4 and 52.0%. That is the shape of the trade on a
structure that *is* a crystal, where the exact backbone is the right one to
trust. It says nothing about which is best for a designed backbone, which has no
native sequence to recover; that is not measured here.

## How a job becomes a run

`ligandmpnn_plan` in `colab_worker.py`, and it is one function for the reason
`rfd3_plan` is: the host runs it to accept a job and the worker runs it to run
one, so what is refused and what is run cannot disagree. The model itself runs in
a script (`LIGANDMPNN_SCRIPT`) in RFdiffusion3's interpreter, through the
package's `MPNNInferenceEngine` — its Python entry and not its command line, so a
design's confidences arrive as numbers and not as a header to parse. The host
reads the answer back, puts each sequence on the residue it belongs to *by number*
and not by position, and checks it.

Held residues are named to it by id (`A12`), tied copies by chain
(`homo_oligomer_chains`), the bilayer by a per-residue bias read off the same
zones ProteinMPNN's is.

## What upstream does that is easy to miss

Found by running it, and encoded:

| | |
|---|---|
| **A residue held in only some of a tie's chains is redesigned, silently** | Position 5 held in chains A and B of six tied came back ALA from GLY in both; held in all six it stayed GLY. Upstream's repository restores a held residue for each member after the group is sampled (`S_t * chain_mask + S_true * (1 - chain_mask)` in `model_utils.py`); the copy in `rc-foundry` did not, in these runs. Measured; the refactor's sampler was not traced to find out why. The plan refuses a hold that differs across a tie, and every held residue is compared with the input afterwards |
| **A residue bonded to a ligand is not a residue to it** | 4HHB's four proximal histidines, named in its `LINK` records, are atomized into the ligand context and leave the sequence: 570 tokens for 574 residues. They are put back as they were and counted in `ligand_bound_residues`. A residue missing N, CA, C or O is dropped the same way |
| Design scope is chains *or* residues, never both | A hold turns it into a list of the designed chains' residues without the held ones, built from the structure as it was parsed, so a residue the parser dropped is never named and then refused |
| Ids are letters and a non-negative number | A chain called `1`, or a residue numbered −5, cannot be named. Refused by name before the model is asked, rather than failing in a parser |
| Tied chains must be the same length | ProteinMPNN's tie file ties what overlaps and says nothing. This one refuses, with the lengths |
| The checkpoints are legacy-ordered | Loaded with `is_legacy_weights`, which re-orders them. The same files as upstream's repository |
| `sequence_recovery` is about the input's sequence | A backbone from RFdiffusion is all glycine, so it measures nothing and is not reported |
| The package prints two environment-variable complaints and a note about every chain with a ligand | Filtered from the log, kept out of failure messages |

## What was measured

On an Apple M4, CPU, 30 November 2026, through this code:

- **The haem is used.** 4HHB chain A (141 residues) with the other three chains
  and the four haems as context, 16 sequences at T=0.1, one backbone: LigandMPNN
  recovered **61.3%** of the native sequence and was **0.551** confident;
  Foundry's own ProteinMPNN (`proteinmpnn_v_48_020.pt`, the same loader), blind
  to the haem, **52.8%** and 0.477. One protein and one seed. It shows the
  context is used, not by how much, and it is not a benchmark of this project's
  ProteinMPNN checkout, which is a different implementation of the same model.
- **Held residues keep their identity**: 0 of 44 changed (eleven residues, four
  designs); with the held side chains as context, 0 of 16 (four residues, four
  designs). A fixed chain comes back identical to the input.
- **Ties work**: six chains tied came back with one sequence; untied, six.
  A residue held in every chain of a tie stayed held.
- **The bilayer reaches it**: 12.0 → 23.2 aliphatic residues of 30 on a ring
  subunit with the membrane bias, 4 designs each.
- **Same seed, same sequences**; a different seed, different ones. All four
  checkpoints load and design.
- **Through the app's own queue**: a fold job on the `ligandmpnn` runner for 4HHB
  chain A, then a tied ring, then ProteinMPNN named on it (refused by name).
- Eight sequences for a 141-residue chain took about five seconds end to end on
  the CPU; importing the package is about three of them.

**Again on 20 December 2026, after a fresh install** (the 30 Nov environment was gone
from this Mac: `~/.proteincad/` held only RPXDock). `setup --only ligandmpnn` built
Python 3.12 with torch 2.16, numpy 2.5.5 and rc-foundry 1.0.0 -- 1.6 GB for the
environment and 44 MB for the four checkpoints -- and `check_ligandmpnn.py --run` passed
all 136 checks, the 13 that run the model included. Then, through the entry points a
person and the agent use, 4HHB with its haems:

- **The agent**, over the MCP server (`start_campaign`, `open_structure`, `fold_design
  runner=ligandmpnn sequencer=ligandmpnn`, `wait_for`, `job_status`): four designs in 7 s,
  `ligand_context` `HEM ×4, PO4 ×2`, `ligand_confidence` 0.70, `folded: false` with the
  reason. The proximal histidine (residue 87) came back His in 16 of 16 designs, so the
  `LINK` gap below cost nothing on this chain, which is the model choosing His beside the
  iron and not the app keeping it.
- **A person**, in the real panel in Chrome (`?local=1`): the new *sequence what is
  loaded* control, chain A, eight sequences in about 10 s, Jobs reading "LigandMPNN saw
  HEM ×4, PO4 ×2 · best confidence 0.56 · at the ligand 0.68". The panel's own PDB export
  carries the haems, so it sees what the agent's file sees.

`tools/check_ligandmpnn.py` asserts all of the host side against a stand-in
interpreter; `--run` runs the model for real where it is installed.

## What was not

- **A hosted job.** The weights have been in the bucket since 1 Dec 2026 20:01 (the
  manifest lists `ligandmpnn`), the core image `build-6` (2 Dec 17:53) is newer than the last
  `colab_worker.py` edit, and the Lambdas were redeployed on 20 Dec; but no job has named
  LigandMPNN on the hosted machine since the three that failed on 1 Dec, so whether the
  image's `mpnn` package imports there, and on CUDA, is still unknown. The panel's new
  control posts to `/fold`, which the deployed API has (401 unauthenticated, not 404).
- **CUDA.** Everything above is the CPU. The script picks `cuda` when it is there
  and the batch is eight sequences at a time, but no card has seen it.
- **A designed backbone.** Every number is on a crystal structure or on placeholder
  geometry. How much `ligand_confidence` means for a diffusion-drawn pocket, and
  which noise to use there, are open.
- **A ligand design end to end.** An RFdiffusionAA or RFdiffusion3 backbone, around
  a real ligand, through `fold_design` with the fold checked, has not been run.
- **The effect of the held side chains as context.** It runs and holds identity;
  whether it improves a sequence is not measured.
- **A hold inside a tie of chains held differently.** Refused, not handled.
- **Natural structures through the app's job builder.** It keeps atom lines and
  drops a PDB's `LINK` records, so the histidines that bind a haem iron are
  designed and not kept, and `ligand_bound_residues` stays absent. Run directly on
  the file, as measured above, they are kept. A diffusion-drawn design has no
  `LINK` records, so nothing is lost for those. Found by driving the panel on
  4HHB: the same chain showed `HEM ×4, HIS ×4, PO4 ×2` and one bound residue direct,
  and `HEM ×4, PO4 ×2` and none through the app.

## Not here

- **Side-chain packing.** Upstream's repository has a second model that packs side
  chains onto a designed sequence (`ligandmpnn_sc_v_32_002_16.pt`). The `mpnn`
  package in `rc-foundry` has no packer, so it is not here; Boltz-1 and PLACER are
  what put side chains on a result.
- **Upstream's other models**: the two with a membrane label and SolubleMPNN. The
  bilayer here is a per-residue bias, the same one ProteinMPNN is given, not a
  model that was trained on membrane proteins.
- **Per-residue bias, omission, temperature and pair bias.** The engine takes all
  of them. Nothing here asks for them, and `omit` for cysteine is the one most
  likely to be wanted.

## Going hosted

LigandMPNN needs **no new image layer**: both the classic and the core image
carry RFdiffusion3's environment, and the package ships inside it. What is new is
the model code (`colab_worker.py` is baked into the image) and 42 MB of weights.

```sh
cd deploy/aws/cdk && npx aws-cdk@2 deploy          # ships sqs_worker.py and cloud_api.py; no new route
deploy/aws/worker/build.sh core                    # new colab_worker.py and model_runner.py; only the COPY layers rebuild
deploy/aws/worker/build.sh image                   # only if you boot classic, or run ESMFold or PLACER beside it
deploy/aws/worker/build.sh weights ligandmpnn      # 42 MB
```

Then a *new* machine: one that is up keeps the image it booted with.
`deploy/aws/status.sh` should show `ligandmpnn` among the machine's image tools; then
submit a fold with `sequencer: ligandmpnn` for a design that holds a ligand.

Until the weights are published `auto` stays on ProteinMPNN, and a job that *names*
LigandMPNN is accepted, then fails on the machine, in about half a minute and before a
container starts, with the command that publishes them in its own `error`. (The API does
not check: the Lambda's role reads `specs/` and `results/` only, and it was left that way
rather than widened for this.) A machine started from an image built before this has no
`ligandmpnn` in its tools and refuses the same way, naming `build.sh`. Both Dockerfiles
assert at build time that the package imports and the model constructs, which has not
been shown to have run on the deployed image.

**What happened on 1 December, the first hosted attempt.** `cdk deploy` and `build.sh
core` had been run and `build.sh weights ligandmpnn` had not. Bob named
`sequencer: "ligandmpnn"` three times; each job failed with the manifest naming nothing
called `ligandmpnn`, and `gpu_status` showed the model `failed` with the same words. Three
things made that cost more than it should have, and are fixed in the tree (deploy with
`cdk deploy`, and a new machine for the worker):

- the job's `error` said only "the machine record says why", so the reason was a second
  call away; it now carries the model's own reason and `build.sh weights ligandmpnn`;
- the job's `worker_mismatch` said to rebuild the image, which the job never reached and
  which would not have helped; a job turned away before a container now reports the code
  that turned it away, as `worker`, and the warning appears only when that code is stale;
- the worker read the manifest once, at boot, so publishing while a machine was up left
  it answering "no `ligandmpnn`" until it was replaced; a model the copy does not list is
  now asked about again, at most every half minute, so **publishing is enough and the
  machine is not replaced for it**. (The image is a different matter: a machine keeps the
  image it booted with.)

The agent was also told, by the instructions, that a `ligandmpnn` runner existed. It
does, on a copy somebody runs themselves, and not on the hosted site, where the
argument was dropped and the job queued on the GPU anyway. The hosted `fold_design` now
refuses a runner other than `cloud`, before asking for approval, and says LigandMPNN
is a `sequencer` there.

**Reading the status.** A model with no record on the machine used to read `absent`
both when its weights were not in the bucket and when nothing had asked for them yet.
Those want opposite things -- a command to run, and nothing at all -- so the machine now
says what the bucket lists (a `published` field on its record, re-read at most every half
minute, because the API's role cannot read `weights/` and was not widened to), and
`gpu_status` carries two readings of it:

| `ligandmpnn_status.state` | meaning | what to do |
| --- | --- | --- |
| `ready` | weights on the machine's disk, and the image has the code | nothing |
| `not_yet_used` | published, image has the code, not fetched yet | nothing: the first job that names it fetches them, and `absent` beside it is not a fault |
| `not_published` | not in the bucket | `build.sh weights ligandmpnn`; no new machine |
| `image_cannot` | the image predates LigandMPNN (checked first: weights with no code to read them are not a LigandMPNN) | a rebuild and a new machine |
| `fetching`, `failed` | a download under way, or its own reason | wait, or read `why` |
| `unknown` | no machine is up, or one that booted before the field existed | start one, or submit and read the job's `error` |

Every model also carries `availability` (`published`, `not_published`, `unknown`, or
what its record already said) with a `note`; `state` itself is unchanged, so the panel
draws what it always did. A machine that cannot read the manifest says nothing rather
than "empty", and a bucket with nothing in it says `none`.

To see that the weights took, read `ligandmpnn_status` (`gpu_status`, or the panel's
model list): `not_published` should become `not_yet_used` within half a minute of
publishing, and `ready` once a job has asked for it. Or

```sh
AWS_PROFILE=proteincad aws s3 cp s3://<bucket>/weights/manifest.json - | python3 -c \
  "import json,sys; print(sorted(json.load(sys.stdin)['models']))"
```

should list `ligandmpnn`. A `SUCCEEDED` build is not that evidence: this account has had
a publisher report success having uploaded nothing.

## Where the code is

| what | where |
|---|---|
| constants, checkpoints, `auto`, probe | `colab_worker.py`, section `ligandmpnn` |
| the plan and its refusals | same file, `ligandmpnn_plan` |
| the script and the host class | same file, `LIGANDMPNN_SCRIPT`, `LigandMPNN` |
| stage two choosing a designer | same file, `FoldGenerator.sequencer_for` |
| setup | same file, `setup_ligandmpnn`; `setup --only ligandmpnn` |
| spec settings, validation, the local runner | `design.py`: `sequencer_check`, `LigandMpnnRunner` |
| the tests | `tools/check_ligandmpnn.py` |

## Going back

Nothing existing was changed to depend on it. A spec that says nothing about the
designer runs as it always did on a machine without LigandMPNN, and the new
settings are left out of a spec unless set. To remove it: delete
`tools/check_ligandmpnn.py` and `docs/ligandmpnn.md`, and revert the sections
named above; the weights are a folder of four files.
