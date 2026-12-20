# RFdiffusion3

The fifth engine, and the broadest: an all-atom diffusion model that denoises
every atom of a protein, side chains included, around whatever atoms it was told
to hold. [Foundry][repo], from the Institute for Protein Design;
`rc-foundry==1.0.0`, BSD, and the notice covers the weights as well as the code.

This file is about the integration. **How to use it** — protocols, selections,
contigs, what every metric means, worked calls — is
[web/rfd3-guide.md](../web/rfd3-guide.md), which is also what the agents read.

[repo]: https://github.com/RosettaCommons/foundry

## Why it is here

Three things nothing else in this build can do.

- **A symmetric ring around an axle that is not symmetric** (`rotor`). For a
  project about protein machines this is the one that matters: every other route
  to a rotor makes the ring and the axle separately and hopes they fit.
- **Conditions per atom** — touch this hydroxyl, bury this carbonyl, present the
  tips of these four residues and choose where in the sequence they go.
- **DNA, RNA and cyclic peptides**.

It also overtakes RFdiffusionAA at what that was added for: several ligands
rather than one, side chains, symmetry with a ligand, and a sequence that belongs
to its coordinates.

## Using it

**In the panel:** Design → `with` RFdiffusion3 → `make`. The `ligand` box takes
names (`HEM`), lists (`NAI,ACT`), one copy (`B301`) or every copy (`ZN*`).
`Add selection` puts whatever is selected in the viewport into an atom condition:
cmd-click two atoms of a ligand, choose *bury*, press it. `Preview spec` shows
the document the model would read, with every condition resolved, or says what is
wrong with it.

**From the agent:** `design_catalogue`, then `rfd3_guide`, then `build_spec` —
whose reply carries `model_input`, the same document — then `submit_design`.

**On a Mac, with no GPU and no account:**

    python3 proteincad/colab_worker.py setup --only rfd3     # 4 GB
    python3 -m proteincad

and an `rfd3` runner appears. Designs on it are free and do not stop for
approval. It is one engine and one stage: `fold_design` over its designs goes to
a runner with a GPU if there is one.

**On the hosted GPU**, in this order:

    cd deploy/aws/cdk && npx aws-cdk@2 deploy
    deploy/aws/worker/build.sh image                    # the environment
    deploy/aws/worker/build.sh weights rfdiffusion3     # 2.7 GB, once

and then a *new* machine: one that is up keeps the image it booted with.

## How a job becomes a run

`rfd3_plan` in `colab_worker.py`, and it is one function on purpose. The server
runs it to accept a job and the worker runs it to run one, so what is refused
and what is run cannot disagree. It resolves every residue, atom, ligand, contig
and condition against the file that was sent and returns upstream's
`InputSpecification`, the file itself, what is held, and the list of everything
wrong. The browser's `buildRfd3Spec` decides only which atoms travel and what the
picked residues mean.

Coming back, `rfd3_design` does four things: places the design where its held
atoms came from (a translation; the model does not turn the system), leaves out
chains that were held whole, marks carried-over residues in the B-factor column,
and gives each ligand its name and number back.

## What upstream do not say

Found by running it, and encoded:

| | |
| --- | --- |
| `redesign_motif_sidechains` does nothing in 1.0.0 | it returns the input unchanged and reports success: 40 of 40 residues identical. `redesign` writes the selections out instead |
| `is_symmetric_motif` defaults to true | which refuses a lone axle with *no possible symmetry*. `rotor` sets it false, names the axle as unsymmetric and puts the origin on the axis |
| partial diffusion holds everything by default | coordinates and sequence. `partial` frees both, and it returns no index map |
| residue numbers may not go down within a chain | one of upstream's own shipped examples fails on it. The file that is sent is sorted |
| a ligand sharing a chain with protein is renamed on the way in | so a selection by chain and number then names nothing. Each gets a chain of its own |
| `TIP` raises on proline, alanine, glycine, and on an atom the crystal lacks | resolved here against the atoms that are there |
| a gap inside a held chain is read as a bond | it is written as a chain break |
| a closed ring's own bond is counted as a clash | subtracted when the termini are within 1.5 A |
| some metrics are NaN | which is not JSON; dropped |
| `num_workers` defaults to 2 | sharing 64 MB of `/dev/shm` in a container. 0 here |
| partial diffusion cannot run on Apple's GPU | float64. It runs on the CPU there |
| the README says a Mac needs a fork | 1.0.0 does not |

## Two changes it needed elsewhere

**Stage two can hold residues.** ProteinMPNN redesigned whole chains, so an
active site would have been designed away with a good score. Residues an
RFdiffusion3 design carried over are held through `fold_design` automatically,
`hold` adds to them, and the reply says how many.

**A ligand's chain is no longer sequenced.** Any design holding a ligand failed
stage two with *no usable binder chain*, because every chain letter in the file
was taken for protein. This was true of RFdiffusionAA as well.

## What was verified, and what was not

On an Apple M4 with the published EMA weights at half precision, through this
code, 28 November 2026:

- every protocol ran: binder (picked and named atoms), ligand (fixed, free,
  renamed), enzyme (two ligands; and C2-symmetric), motif, monomer, symmetric
  (C4, D2), rotor (C3, C4), nucleic (RNA and DNA), macrocycle (free and bound),
  partial (free and against a target), redesign (all and some);
- held atoms came back to 0.000–0.001 A in every run that held any;
- the rotor's ring is C3 to 0.03 A, 0.004° from the axis asked for and 0.002 A
  off it, for an axle deliberately skewed and off-centre;
- at 200 steps an 80-residue monomer and a PD-L1 binder came back with no chain
  break, no clash and no flag, in 66 and 109 seconds;
- upstream's enzyme example gave 0.39, 1.41 and 0.50 A of motif error run their
  way and 2.05, 0.56 and 0.75 through here: the same range, and three of each is
  too few to say more;
- no network is needed, with sockets blocked, and nothing is written outside the
  job's directory.

Two of those outputs are `tools/fixtures/rfd3-*.json`, and the suites rebuild the
designs from them.

**On CUDA: one protocol, three times.** The first hosted jobs ran on 29 November
2026, on a T4, from the core image (`worker` 82adb8e202b3). All three were
`motif`, 140 residues at 200 steps:

| | designs | wall time |
| --- | --- | --- |
| a Ca²⁺ site, five residues held by their donor atoms | 3 | 156 s |
| the same, a different spacing | 6 | 217 s |
| two backbones held, the linker between them rebuilt | 2 | 86 s |

Wall time includes loading the checkpoint, and the first includes fetching it. So
bf16 on a T4 works and is not slow. Held atoms came back to 0.005 A in the two
site jobs and 0.029 A in the third.

**Still not verified on CUDA:** the other ten protocols, an L4, and where memory
runs out. Three jobs of one length are not enough to build a time estimate on, so
there still is none and no guard built on one.

## Not here

RFdiffusion3NA (designing nucleic acid), which ships in the same package.
LigandMPNN, the sequence step for every ligand design this engine makes, is here
now and runs in this engine's own environment: see [ligandmpnn.md](ligandmpnn.md).

## Where the code is

| what | where |
| --- | --- |
| constants, environment, probe | `colab_worker.py`, section `rfdiffusion3` |
| catalogue, planner, refusals | same file, `everything RFdiffusion3 can do` |
| runner, output handling | same file, `running RFdiffusion3`; `Rfd3Generator` |
| validation, local runner, stage two | `design.py`: `validate_rfd3_spec`, `Rfd3Runner`, `held_positions` |
| spec builder | `web/src/design/spec.js`, `buildRfd3Spec` |
| panel | `web/src/ui/design.js`; `selectionLines` in `web/src/app.js` |
| the manual | `web/rfd3-guide.md`, through the `rfd3_guide` tool |
| container, weights | `deploy/aws/worker/` |
