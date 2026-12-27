# Boltz-1

Predicts the structure of a complex from its sequences (protein, DNA, RNA and
small molecules) with a confidence for every interface. It is the first thing
here that says anything about whether two parts go together: ESMFold folds one
chain, and PLACER scores one site.

`boltz==2.2.1`, run as `--model boltz1`. MIT, code and weights.

## What has and has not been run

**It runs.** On 29 November 2026 it made its first predictions, on a T4 in the
hosted core image: four `predict` jobs (two 140-residue designs, each with and
without a calcium ion, two samples a job, 89 s a job) and one `fold` job over a two-state
design. All five came back with a structure and a confidence, and the readings
were what they should be: one "confident interface", one "grey zone", and a fold
check that failed its design at 53 Å. So the plumbing works, the files parse, and
the verdicts can say no.

**Not yet run:** a protein–protein interface, which is what this was added for;
DNA or RNA; an alignment; anything on an L4; and anything long enough to find
where a T4 runs out of memory. Peak memory was not recorded.

What was checked before that, and still holds:

- The dependencies resolve on linux/amd64 against torch 2.11.0, and were
  installed and imported on a Mac in the shared-torch layout the core image
  uses: torch came from the base interpreter and not a second copy.
- `rc-foundry` (RFdiffusion3) and `boltz` **cannot** share one environment:
  `requests>=2.33` against `requests==2.32.3`, so they have one each.
- The command, the file names, the JSON keys and the failure modes were read
  from boltz 2.2.1's source. `tools/check_boltz.py` runs our code against a
  stand-in that writes those files.
- Checkpoint and dictionary sizes and SHA-256s are the hub's own, at a pinned
  revision.

## Two places it is used

**`kind: "predict"`**: a design with its target, any structure, or chains you
type. Panel: *Predict a complex*, and a `predict` button on each sequenced
design. Agent: `predict_structure`. Routes: `POST /predict`,
`POST /jobs/{id}/designs/{n}/predict`, `GET /predict/options` (under `/api`
locally).

**The fold check in stage two**: `folder: boltz1 | esmfold | auto`.

- `auto` is Boltz-1 where the machine has it and ESMFold otherwise, so a
  classic machine does exactly what it always did. The metrics' `source` says
  which ran; the two models' numbers are not comparable.
- It predicts every designed chain together, so a ring or a two-chain binder gets
  an answer. Copies may come back in any order and are matched up.
- `foldWith: complex` folds the design against its target.
- A job that also scores sites (`scoreSite`) uses ESMFold: PLACER is in the other
  image.

## Reading it

`boltz_verdict` writes one sentence, `reading`, in this order:

1. `target_rmsd` over 4 A: the target was not reproduced. **No evidence either
   way**, usually because a natural protein was predicted with no alignment.
2. ipTM (`binder_iptm` when a binder is named): 0.8 and over confident, under 0.6
   probably not, between them neither. `ipae` under 10 is the usual bar.
3. `pose_rmsd`: how far the binder landed from where it was designed to be.

None of it is an affinity.

## Upstream traps the code exists for

| upstream | here |
|---|---|
| An input it cannot parse, and an out-of-memory, both **exit 0** with no file | a missing structure is the failure, with the printed reason found |
| A protein with no `msa` key is dropped | every protein says `empty` or names a file |
| Chains with one sequence are one entity; the first one's cyclic flag and modifications apply to all | differing ones are refused |
| Every ligand is written as `LIG`, residue 1 | names, chains and numbers are put back |
| A lone chain reports ipTM 0 | dropped, because it reads as a terrible interface |
| Kernels default on for capability >= 8 and need packages not installed | `--no_kernels` |
| One pocket, 6 A; no templates, contacts or affinity | refused or absent |
| A gap in a chain is invisible to it | split into two chains where the backbone breaks |

## Not done

- **No alignments are fetched.** The container has no network, and the public
  server upstream uses would be sent the sequence. An `a3m` file can be given.
- **No local runner** on a Mac.

# Boltz-2

The same package, the same interpreter, the same image layer: `boltz==2.2.1` is
Boltz-2's own code, and `--model` picks the checkpoint. Wired up on 26 December
2026 and **not run on any hardware** — not on a card, not on this Mac. Nothing
below has produced a number.

`predictor: boltz2` on a prediction, `folder: boltz2` on a fold check. Never what
`auto` settles on, and never substituted for Boltz-1: `source` on every metric
says which checkpoint ran, and the two models' numbers are not comparable.

## What it adds, and what it does not

**Templates.** `templates: [{pdb: <path>, chain_id: [...], template_id: [...]}]`
— field names read from `boltz/data/parse/schema.py`, not guessed. `chain_id` is
the chains of *this* job, `template_id` the chains inside the template file, and
`force` steers towards it but upstream refuses `force` without a `threshold`.
This is what the published two-state screen needs: predict the designed sequence
against each endpoint as a template and measure the drift from each.
`switch_evidence` takes `templated_on` per prediction, reports
`drift_from_template`, and refuses a templated design against an untemplated
decoy — that is not a control.

**An affinity, for one small molecule.** `properties: [{affinity: {binder: B}}]`
gives `affinity_pred_value` (log10 IC50 in µM, lower is tighter) and
`affinity_probability_binary`, from a second checkpoint (`boltz2_aff.ckpt`), for
the top-ranked structure only. Refused by name for a protein chain, for a bare
ion (the head was trained on small-molecule IC50 data), and where there is more
than one ligand. **It is not an interface affinity**: nothing here puts a number
on how tightly two proteins, or a binder and its target, hold each other, and
every `not_computed` that says so stays exactly as it is.

## The cache, which is not Boltz-1's

Read from upstream's `main.py`, and all three facts cost something:

| | |
|---|---|
| Boltz-1 reads `ccd.pkl`; Boltz-2 reads a `mols/` **directory** | nothing is shared, so the mount is `/models/boltz2` beside `/models/boltz1` |
| `download_boltz2` checks `mols.tar` **before** `mols/` | the archive is published too, or an offline container tries to fetch 1.9 GB |
| It checks `boltz2_aff.ckpt` on **every** run, affinity or not | the affinity checkpoint is not optional; a cache without it dies downloading |

So: 6.2 GB in the bucket (2.29 + 2.06 + 1.86), pinned at revision `6fdef46` with
the hub's own SHA-256s, and the machine unpacks the archive once after the
download (`sqs_worker._unpack_mols`) because the mount is read-only. That is
another 1.9 GB of the weights volume — check its free space before publishing:
`deploy/aws/worker/build.sh weights boltz2`. **No image rebuild.**

## What is still not known

Nothing has run, so: no memory figure, no time, and no answer to whether a T4
can do it at all — upstream runs Boltz-2 at `bf16-mixed` precision
(`main.py`), and a T4 is compute 7.5, which has no bfloat16. The L4 (8.9) does.
That is read from the source and has not been tested either way.
