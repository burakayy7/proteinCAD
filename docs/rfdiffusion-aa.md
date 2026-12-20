# RFdiffusionAA: designing around a ligand

[RFdiffusionAA][repo] is the all-atom fork of RFdiffusion, from the Baker lab.
It was the first engine in this build to condition on something that is not a
protein, and RFdiffusion3 is the second: the ligand's own atoms are present in the
denoising at every step, rather than being approximated by the protein residues
near them.

That is the gap it closes, and it was a real one. Up to this point a design
could be *aimed* at a pocket but never at the thing in it. `include ligands`
decided whether a cofactor's atoms survived the crop, and then no model in the
build looked at them — so a calcium site could be described, measured and
scored, and not designed. Everything else here draws a chain against a protein
surface, a motif, or nothing.

[repo]: https://github.com/baker-laboratory/rf_diffusion_all_atom

**It has not produced a design yet.** Five hosted jobs, 27–28 November 2026, each
got further than the last: an image from before the engine existed (twice), a
missing `fire` (twice), and then a read-only `cached_schedules` directory while
the sampler was being built. Every one of those is fixed in the code and the image
has been rebuilt since (`build-25`, 28 November), but no job has been submitted
against it. Until one is, "fixed" means "not seen failing" — and `build-25` would have failed
it again: it lacks the libraries openbabel's plugins need (see [placer.md](placer.md)),
and this engine reads its ligand through openbabel. The next image has them. RFdiffusion3 covers
most of what this was added for and does run; see [rfdiffusion3.md](rfdiffusion3.md).

Pinned at commit `f913a19`. BSD, University of Washington, and the notice says
in so many words that it covers "both the source code and model weights
referenced for download in the README" — which is what lets the checkpoint sit
in the weights bucket beside RFdiffusion's.

## Why it is here

The design goal for this project is protein machines with a specified
mechanical output, and the mechanical output of most real protein machines is
driven by a ligand: a metal ion, a nucleotide, a proton. A two-state hinge that
closes on Ca²⁺ is the canonical small example. Before this engine the pipeline
could do everything about that design *except* the part that makes it a switch.

It does not make the *coupling* real — see **What it will not do** — but it is
the first model here that puts the ion in the design rather than beside it.

## The two protocols

Upstream document two invocations, and these are them.

| id | what it does | what it needs |
| --- | --- | --- |
| `ligand` | Designs a protein of a given length around the ligand. Nothing of the original protein is kept. | the file, and the ligand's name |
| `ligand_motif` | The same, keeping the residues you picked exactly as they are — a site you already have, rebuilt into a new protein around the same ligand. | the file, the ligand, and a pick |

The step counts are upstream's own: **100** for `ligand`, **200** for
`ligand_motif`. They arrive as the protocol's defaults and as a
`run.setdefault` in the validator, so a spec written by hand gets them too.

A pick is useful in `ligand` mode even though it is not required: it is what
says *which copy* of the ligand, and it decides what the crop is taken around.

## The ligand is matched by name, and that is the trap

`aa_model.filter_het` keeps every HETATM record whose residue-name columns hold
the string it was given, hands the lot to openbabel as a **single molecule**,
and bonds it as one graph.

So two calciums in the crop are not "the calcium". They are one two-atom ligand
that does not exist, held together by a bond nobody drew — and the run finishes,
writes a design, and reports success. That is the one failure in this engine
that costs a design nobody can tell is wrong, so it is handled in three places:

- the spec builder (`web/src/design/spec.js`) chooses exactly **one** copy —
  the one nearest the residues you picked — writes only that copy into the file
  it sends, and records the ones it left out as `target.ligandDropped`;
- `chooseLigand` refuses, naming the candidates, when there are several and
  nothing says which;
- `rfaa_input_problems` refuses a file that still holds two, on the server
  before a card is started and again on the worker.

Two smaller rules of the same kind:

- **The input file must contain protein, even for a design that keeps none of
  it.** `make_indep` numbers the ligand with `arange(max(idx_prot), ...)`, and
  `max()` of an empty array raises five frames inside the sampler. So the crop
  travels with the ligand whatever the contig does with it, and a ligand-only
  file is refused with that sentence.
- **A covalently bonded ligand is refused upstream**, by `filter_het`, when a
  CONECT record joins a ligand atom to anything outside the ligand.

## The contig separates on commas

Both forks share a contig parser by descent and differ in one character.
RFdiffusion cuts a block's fragments on `/`; the all-atom fork cuts on `,`
(`con.split(",")` in its own `contigs.py`).

This is silent when it is wrong, twice over.

A slash-separated contig is not rejected: `10-40/A163-181/10-40` reads as a
single fragment starting with a digit, which means "generate that many
residues", so the motif is dropped and a protein is designed around the ligand
with no site in it. `validate_rfaa_spec` refuses a contig containing `/` for
exactly this reason.

And Hydra splits an unquoted list on commas, so
`contigmap.contigs=[10-120,A84-87,10-120]` arrives as a **three-element** list
whose first element is `10-120` — `contigs[0]` is all upstream reads, so the
run designs 120 residues of nothing. Upstream quote it in the README for this
reason. `rfaa_contig_arg` is the one place that quoting happens:

    contigmap.contigs=['10-120,A84-87,10-120']

## What it will not do

**It does not design a sequence.** Upstream's README says the sequence that
comes back "has no meaning, apart from the given motif". A backbone from this
engine has to go through stage two (`fold_design`) before it is a protein.

That step is **LigandMPNN** here, as upstream use it, where the machine has it —
[ligandmpnn.md](ligandmpnn.md). Where it does not, ProteinMPNN is the fallback and
is not ligand-aware, so the sequence is chosen without seeing the ion or cofactor
the backbone was built around. That is a real difference, not a detail, and each
design says which ran (`source`); the catalogue carries the caveat as
`needs_sequence_stage` so the panel and the agent quote the same sentence.

**It says nothing about binding.** It is a generative model, not a scorer.
There is no ΔG and no affinity here, and a design that looks like a site is not
evidence of one. `score_site` (PLACER) will tell you whether the site is
*determined*; nothing in this build will tell you what it is worth in kcal/mol.

**It has no symmetric protocol.** `make_indep` asserts `len(Ls) <= 2, 'multi
chain inference not implemented yet'` and bonds every protein residue to the
next with `get_protein_bond_feats(Ls[0])` — so there is no second chain for a
symmetry operator to act on, and a motif taken from two chains would come back
joined end to end. A C-symmetric ring has to come from RFdiffusion's `symmetry`
protocol, which has no ligand. The spec builder refuses a two-chain motif
rather than mangling it.

**One guiding potential, not eight.** `potentials/potentials.py` ends with
`implemented_potentials = {'ligand_ncontacts': ligand_ncontacts}`, and the
manager asserts on any other name before a model is loaded. RFdiffusion's
`monomer_ROG`, `binder_ncontacts` and the rest do not transfer; asking for one
is refused by `rfaa_option_problems` rather than by a crash.

**There is no time estimate for it.** The arithmetic in
`_check_it_can_finish` is a fit measured on RFdiffusion, and this is a bigger
network run for two to four times as many steps — so applying it would
underestimate, which is the dangerous direction: it would let through exactly
the jobs the GPU's one-hour limit kills. There is no guard rather than a
flattering one. `numDesigns` defaults to **1** for this engine, which is the
mitigation that does not require a number.

## It writes two caches inside its own checkout

This is the one thing about this engine that is purely an operational problem,
and it cost two GPU boots to find both halves of it.

`diffusion.py` computes two schedules and keeps them beside its own source:

| what | where | reached |
| --- | --- | --- |
| the IGSO3 rotational-diffusion tables | `<checkout>/cached_schedules` | building the sampler |
| the chi-angle beta schedule | `<checkout>/schedule_cache` | `Denoise`, per design |

Both paths are built from `os.path.dirname(os.path.abspath(__file__))`, and
**neither is reachable from the config**. That is the difference from plain
RFdiffusion, which grew `inference.schedule_directory_path` for exactly this
problem — the fork never did. There is no key to set, so on the hosted worker,
where the checkout is read-only, the run died:

    OSError: [Errno 30] Read-only file system:
      '/opt/rf_diffusion_all_atom/cached_schedules'

Fixing only the directory in that traceback would have moved the same failure
about a minute later into the run, because the second cache is not reached
until the first design is denoised. Both are handled:

* **The worker mounts a writable directory over each**, per job, out of the
  job's own scratch directory (`sqs_worker.WORK_DIRS`, `container_command`).
  The sources are created by the worker rather than left to docker, because
  the daemon creates a missing bind source as **root** and the container runs
  as the worker's uid — which turns `EROFS` into `EACCES` and no further.
* **The image precomputes both caches** at build time into
  `/opt/rfaa-schedule-cache`, and `rfaa_prepare_cache` copies them into the
  mounts before a run. A mount starts empty, and what upstream puts in it is a
  500×1000 table of floats per sigma schedule plus a chi schedule built by half
  a million torch calls in a Python loop — identical every job, and otherwise
  paid for in card time every job. The seed is built by calling upstream's own
  `Diffuser` and `get_chi_betaT`, so the filenames come from the code that will
  look for them rather than from a guess here.
* **`rfaa_prepare_cache` reports a directory it cannot write** instead of
  letting the run discover it. It tests by writing, not by asking: `os.access`
  answers from the mode bits, and the mode bits on a read-only bind mount are
  whatever the layer underneath says.

The seed is built by calling upstream's `Diffuser` and `get_chi_betaT`, not by
reimplementing their filenames — and one thing about that was checked rather
than assumed, because it decides whether the seed is worth anything.
`Sampler.assemble_config_from_chk` runs *before* the diffuser is built and
overwrites every key in the `diffuser` block with the value stored in the
checkpoint, re-applying only the command-line overrides on top. So the
parameters in the cache filename come from the weights, not from `base.yaml`.

The published checkpoint's `config_dict['diffuser']` was read to settle it —
a `.pt` is a zip, `data.pkl` is its first member at about 4.7 MB, and
`pickletools.genops` lists the constants without unpickling anything, so this
cost one range request rather than 1.3 GB. It agrees with `base.yaml` on all
five values the IGSO3 filename is made of (`min_sigma` 0.02, `min_b` 1.5,
`max_b` 2.5, `so3_schedule_type` linear, `T` 200 before our own override) and
differs on three that are not in it (`chi_type` `interp`, `aa_decode_steps`
**0**, `crd_scale` 0.25). The chi cache's name has no config in it at all:
`inference/utils.py` passes four literals.

If a future upstream bump breaks that agreement the cost is time, not
correctness: the name would not match, upstream would compute its own into the
writable mount, and the design would be the same. Nothing in this path can
produce a *wrong* schedule, because every parameter that determines a cache
file's contents is also in its name.

The seed covers the two step counts this build defaults to — 100 for a ligand
and 200 for a ligand with a motif, because the filename carries the step count.
A job that asks for some other `steps` computes its own schedule once, into the
writable mount; the build log prints how long that takes. Nothing breaks
without the seed, and the build step that makes it is deliberately allowed to
fail without failing the build: a missing seed costs time and only time.

One bound belongs with this. `Denoise.__init__` asserts
`max_chi_T >= aa_decode_steps` with `max_chi_T` a literal 160 and no message on
the assert, so a larger value is a bare `AssertionError` part-way into a run
that has already loaded the checkpoint. `aaDecodeSteps` is capped at 160 in the
option table, which is where that refusal is free.

## Running it

### On the GPU worker

    python3 -m proteincad.colab_worker setup --only rfaa

Four steps, and two of them are not like any other engine's.

The checkout is **`--recursive`**: upstream is a thin diffusion wrapper and the
model itself is the `lib/rf2aa` submodule, reached through a `rf2aa` symlink
beside the entry point. Without the submodule that symlink still exists and
points at nothing, so a checkout *looks* complete and every job dies on
`import rf2aa.chemical`. `diagnose()` checks the submodule by name for this
reason.

And **SE3Transformer comes from the checkout**, not from NVIDIA's monorepo:
RoseTTAFold-All-Atom vendors a copy at `rf2aa/SE3Transformer` and its own
Dockerfile installs that one with `--no-deps`. That pins it to the submodule
pin, and the `--no-deps` matters — the vendored `requirements.txt` asks for
`e3nn==0.3.3`, which would walk e3nn backwards under the rest of the stack.

The other two are the usual: its own virtualenv (a second torch, pinned to
whatever DGL has a wheel for, resolved by the same `resolve_dgl` RFdiffusion
uses) and the 1.3 GB checkpoint, size-checked after the download because a
truncated torch pickle loads without complaining and then fails at load with an
EOFError that names nothing.

Upstream's sanctioned install is an Apptainer image (`rf_se3_diffusion.sif`).
That is not available here: the hosted worker is already a container, and
nesting one needs privileges the ECS task does not have.

### On a Mac

Refused, with the reason. PLACER has a macOS path because upstream document an
mps fork of SE3Transformer and it is the one model here a laptop can usefully
run. There is no such fork for this one, the vendored SE3Transformer wants
CUDA, and a 32-block diffusion model over a hundred steps is not a laptop's
work. `setup --only rfaa` says so rather than installing a stack that cannot
run.

### On a hosted deployment

    deploy/aws/worker/build.sh image                    # the environment
    deploy/aws/worker/build.sh weights rfdiffusion_aa   # 1.3 GB, once

The image carries the checkout and the virtualenv; the checkpoint goes on the
mount at `/models/rfdiffusion_aa`, like Proteina's and unlike PLACER's, because
1.3 GB in a layer is 1.3 GB every deployment pulls whether or not it uses this
engine. `WITHOUT=rfaa deploy/aws/worker/build.sh image` ships without it, and
then a ligand job fails with a sentence naming that flag.

**Both commands, and the image one is the one that is forgotten.** `cdk deploy`
does not build the image. The first real RFdiffusionAA job ran against an image
built a month before the engine existed, and every layer of the system said yes
on the way down:

* the engine was in the panel's menu and in the agent's catalogue, because both
  are drawn from the Lambda, which `cdk deploy` had updated;
* the weights were published and the machine's model record said `ready`,
  because the host process is also from `cdk deploy` and it fetched exactly
  what the spec asked for -- the 1.3 GB checkpoint, onto the mount;
* a card was started and billed;
* and the container refused the job with *"this job needs the Base_ckpt.pt
  checkpoint and it is not on the weights mount. Present: nothing."*

That sentence is the plain RFdiffusion answer. `engine_of` resolves an engine
it does not recognise to the default one -- right for a spec with no `engine`
key at all, since every spec written before there was a second engine is an
RFdiffusion job, and wrong for a key naming an engine that arrived after the
image was built. So the job was quietly demoted, checked for a checkpoint this
engine does not use, and refused on a mount holding precisely the one it
needed. Reported as a weights problem, which it was not.

Three things now say so instead, and the first two happen before any money is
spent:

| when | what says it |
| --- | --- |
| before submitting | the machine is asked what its image is (`model_runner.py --report`) at startup. `gpu_cannot_run` carries a reason per engine, the panel shows it under the engine picker, and `gpu_status` hands it to the agent. `stale_image` is the banner. |
| in the container | an engine the image has never heard of is refused by name, with the build it is, rather than demoted to RFdiffusion. |
| after the job | `worker_mismatch` on the job record, which the hosted API did not send before this -- while the agent's instructions told it to read the absence of one as "the refusal is genuine". |

### And then the rebuild failed, for an unrelated reason

`deploy/aws/worker/build.sh image` was run three times after that -- 25, 26 and
27 November -- and each one ended `proteincad-image: FAILED in phase
COMPLETED`, so the image in ECR stayed the one from 22 October and nothing
above changed. The failure was reported against PLACER, two layers before
RFdiffusionAA's own, and it was not PLACER's fault either:

    /opt/placer/bin/python: No module named pip

repeated once per install -- torch, dgl, SE3Transformer, its dependencies, the
PLACER dependencies -- and then, in the gate after it,
`ModuleNotFoundError: No module named 'torch'`. Six dependency failures and a
missing torch, from one cause: **`uv venv` creates an environment with no pip
in it**, and every install in `colab_worker.py` goes through `pip()`, which is
`python -m pip`.

The reason it had never been seen is the reason it mattered so much. Four
engines need an interpreter; only two of them get one from this file:

| engine | where its environment comes from | pip |
| --- | --- | --- |
| ESM3 | `python3 -m venv --system-site-packages`, in the Dockerfile | seeded by venv |
| Proteina-Complexa | upstream's `build_uv_env.sh`, which installs with `uv pip` | never needed |
| PLACER | `uv venv`, in this file | **none** |
| RFdiffusionAA | `uv venv`, in this file | **none** |

The two with no pip are exactly the two engines that had never run. And it only
happens in the image: `uv venv` is chosen when `shutil.which("uv")` finds uv,
which on a Mac or a fresh Colab runtime it does not -- there the code falls back
to `python -m venv`, which seeds pip, and both engines set up correctly. The
Dockerfile installs uv on purpose, one line above, so that a managed 3.10 can
be fetched for wheels the system Python has no build for. The fix for one
problem was the cause of the other.

Three changes, in `colab_worker.py`:

* `venv_command` asks uv for `--seed`, which is what puts pip in the
  environment. It is a separate function so a check can read the command
  without spending two seconds making a virtualenv.
* `make_venv` is one function for both engines. They had a copy each, identical
  down to the timeout, which is why the missing flag would have had to be added
  twice to be added at all.
* `ensure_pip` runs before the first install, repairs a pip-less interpreter
  with `ensurepip` (which carries its own wheel, so it needs no network), and
  if it cannot, raises *once*, naming `--seed`, instead of letting every
  install below it fail separately. Nothing after it can work, so it is fatal
  rather than one more tolerated step.

Seven checks in `tools/check_server.py`, under *the virtualenv PLACER and
RFdiffusionAA are installed into*, hold all three.

### And then it failed again, on a version that does not exist

The next build — 28 November, 00:19 — got much further. torch, DGL, the NVIDIA
SE3Transformer and dllogger all installed, which is the first time any of that
had happened in the PLACER environment. It still failed, at the same gate, and
this time with:

    ModuleNotFoundError: No module named 'openbabel'

which is again not the cause. Fifteen lines above it, in pip's own output:

    ERROR: Could not find a version that satisfies the requirement e3nn==0.5.4
      (from versions: …, 0.5.1, 0.5.2, 0.5.3, 0.5.5, 0.5.6, …)
    ERROR: No matching distribution found for e3nn==0.5.4

**PyPI has never published e3nn 0.5.4.** The index goes 0.5.3, then 0.5.5. The
pin was in `PLACER_DEPS` *and* `RFAA_DEPS`, so RFdiffusionAA's own layer would
have failed on it two steps later for the same reason.

pip installs a group or none of it, so that one phantom pin also took
`openbabel-wheel`, `opt_einsum`, `networkx`, `pandas` and `scipy` with it — and
the gate reports whichever of them it imports first. Both of the builds that
chased openbabel were reading a symptom five packages downstream of the cause.

Three changes, and the second is the one that matters most:

* **the pin.** `e3nn==0.6.0`, in both tuples. Not the newest 0.5.x but the
  version this image is already proven on: the RFdiffusion layer installs
  `e3nn` unpinned, resolves it to 0.6.0, and passes its own import gate on
  `e3nn`, `se3_transformer` and `rfdiffusion.inference.model_runners` with the
  same cp310 interpreter and the same torch 2.6.0+cu124 these two environments
  get. It declares `torch>=2.2.0`, so installing it cannot move torch out from
  under DGL.
* **the summary line.** `attempt` prints only the first line of a failed step
  under *Steps that did not finish*, and `stream` put the command there — so
  the summary read `! placer dependencies: pip install … failed:` and said
  nothing about why. `first_error` now lifts pip's own `ERROR: ` line onto the
  front of the message. It matches no particular message, just the prefix pip
  puts every diagnosis behind, so it needs no table to keep current.
* **asking first.** `tools/check_pins.py` walks every module-level string
  tuple in `colab_worker.py` — discovered, not listed, because the first draft
  named nine tuples, got four names wrong, and silently checked three pins —
  and asks PyPI whether each `==` pin exists. `build.sh image` runs it before
  starting, so a pin the index has never heard of costs three seconds instead
  of thirty-five minutes. An unreachable index prints `??` and does not block:
  being offline is not evidence of a bad pin.

      $ python3 tools/check_pins.py
        ok   e3nn==0.6.0          PLACER_DEPS
        ok   opt_einsum==3.4.0    PLACER_DEPS
        ok   pandas==2.2.3        PLACER_DEPS
        3 pins exist, 0 do not

Six more checks in `tools/check_server.py`, under *a pinned dependency that
does not exist*.

### Asking the account instead of guessing

Three rounds of this were spent establishing the same three facts — is the
image old, did the rebuild run, is the failure from current code — and each one
cost a message. `tools/why_rfaa_failed.py` answers all three from the live
account in one command, and changes nothing:

    AWS_PROFILE=proteincad python3 tools/why_rfaa_failed.py

It prints the newest ECR image against the SSM-pinned digest, the last five
image builds and — for a failed one — **its own first complaints** rather than
the gate's downstream symptom, the machine record's `image_build` and
`image_engines`, and the most recent `ligand`/`ligand_motif` job with its
`error` and its `worker`. It matches those jobs on `mode`, not `engine`: the
record carries the protocol and a `spec_key` pointing into S3, and the engine
name is only inside that object.

## From the panel

Agent tab aside, the Design panel grows one row for this engine: **around**,
which lists the ligands and ions in the structure on screen with how many
copies of each there are. Ions are in that list although every other ligand
menu in the app excludes them — the server's `NOT_A_LIGAND` set drops a calcium
so that a list of things to *score* is not ninety waters, and here it is the
first thing anybody will want.

The hint under it is where the two consequences are stated: that only the copy
nearest your pick is sent, and that the sequence which comes back is a
placeholder.

## From the agent

`design_catalogue` lists it with its two protocols and every setting, like the
others. `build_spec` and `submit_design` take one extra argument:

    ligand: "CA"        # the residue name, as it appears in the coordinates

Leave it out and it is resolved when there is exactly one candidate; it is
never guessed between several. A dry run through `build_spec` comes back with
`ligands` (everything in the file that could be designed around), `chose`, and
— when copies were left out — `dropped` and `dropped_why`.

The honest workflow for a ligand-driven switch, end to end:

1. `search_pdb` / `open_structure` — a structure with the ion in its
   coordinates. `inspect_site` names what is there.
2. `build_spec` with `engine: "rfdiffusion_aa"` — free, and it is where the
   ligand ambiguity surfaces.
3. `submit_design`, then `wait_for`.
4. `fold_design` over the backbone — **not optional here**, and report the
   ProteinMPNN caveat above with the result.
5. `score_site` with `mode: "ligand"` — whether the site is determined. Not
   whether it binds.

## Where the code is

| what | where |
| --- | --- |
| the constants, the probe, the setup | `proteincad/colab_worker.py`, section `rfdiffusion-aa` |
| the catalogue: protocols, settings, refusals | same file, section `everything RFdiffusionAA can do` |
| the runner | `RFdiffusionAaGenerator`, a subclass of `RFdiffusionGenerator` |
| the spec builder (panel and agent both) | `web/src/design/spec.js`, `buildRfaaSpec` |
| the server's validation | `proteincad/design.py`, `validate_rfaa_spec` |
| the panel row | `web/src/ui/design.js`, `runSection` |
| the checks | `tools/check.mjs`, `tools/check_server.py`, `tools/check_agent.py`, `tools/check_agent.mjs`, `tools/check_cloud.py` |

The runner is a subclass rather than a sibling because this really is the same
script with different keys: upstream shares RFdiffusion's Hydra entry point,
its contig parser, its denoiser and its log lines. What is inherited is exactly
the part that is identical — the progress parsing, the exit-code translation,
and the contig check, which is told to cut on a comma. What is overridden is
everything about the model: the checkout, the single checkpoint, the ligand,
the quoted contig, and putting the design back on the ligand's own atoms rather
than on a motif's.
