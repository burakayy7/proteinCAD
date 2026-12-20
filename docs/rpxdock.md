# RPXDock

Docks proteins into an assembly: a ring, a cage, a sheet, a ring onto an axle, one
protein against another. Rigid bodies, scored by whether the residue pairs across
the new interface are ones the PDB has seen, whatever the sequence. Sheffler, Yang
et al., *PLOS Comput. Biol.* 2023; [willsheffler/rpxdock][repo] at `61264c6`, Apache 2.

This file is about the integration. **How to use it** is
[web/rpxdock-guide.md](../web/rpxdock-guide.md), which is also what the agents read
(`dock_guide`).

[repo]: https://github.com/willsheffler/rpxdock

## Why it is here

Nothing else in this build answers "which way do these parts fit together". The
landscape turns a rotor that is already on its axle, `find_placement` matches shapes,
`make_ring` copies without asking whether the copies touch, and RFdiffusion3's
`rotor` designs a new ring. `AXLE` is the search for where a ring you already have
should sit.

## Using it

    python3 proteincad/colab_worker.py setup --only rpxdock     # 90 s, 680 MB
    python3 -m proteincad

and an `rpxdock` runner appears. No GPU, no account, no PyRosetta; it needs a C++
compiler (`xcode-select --install`). **Panel:** Design → Dock. **Agent:**
`dock_structures`, with `dry_run` first. **API:** `POST /dock`, `POST /dock/validate`,
`GET /dock/options` (under `/api` locally). Remove it with
`rm -r ~/.proteincad/rpxdock`.

On the hosted deployment, in this order:

    cd deploy/aws/cdk && npx aws-cdk@2 deploy
    deploy/aws/worker/build.sh core                     # the image, split boot
    deploy/aws/worker/build.sh weights rpxdock_ilv_h    # 0.4 GB, once

and then a *new* machine. `build.sh image` is the same for the classic boot, which is
also what the cardless machine pulls.

## How a job becomes a dock

`dock_plan` in `colab_worker.py`, once: the server runs it to accept a job and the
worker runs it to run one. It finds the symmetry axis of each component from its
copies, moves it onto z, and returns everything wrong at once. Then a script under
RPXDock's own interpreter does the search, and comes back with where every copy of
every component goes.

Nothing that comes back is RPXDock's own PDB. The atoms that were handed in are
moved, so side chains and ligands survive, and the anchor of an axle, a pair or a
plug is put back where it stood. The B-factor column is 1.00 for a residue that keeps
its identity and 0.00 for one in the new interface, which is how stage two knows what
to design.

## What upstream do not say

Found by running it, and encoded. Each was measured before it was worked around.

| | |
| --- | --- |
| one-component cages and dihedrals score **zero** | the evaluator never sets the clash distance, so it is nine angstroms and nothing touches. A D3 from a dimer: 0.0 as shipped, 38.3 with it set |
| `D32` is drawn **thirty-two-fold** | 21,440 residues where there are 2,010 |
| the clash schedule runs backwards | 5 A at the coarsest stage, 1.5 at the finest. A rotor threaded on an axle: 47 that way, 99 the other. But a ring from one protein does better the shipped way, so `auto` is per protocol |
| a symmetric search leaves out four residues beside each glycine where an asymmetric one leaves out one | the option is dropped when a body is copied into its oligomer. The same interface scored 61.1 in the search and 78.0 in place; 97.445 and 97.445 with one rule |
| `O432` is read as a pair | no branch for three components |
| three components start from 124 million positions | 24 GB. The grid is widened until it fits, and the metrics say so |
| `PLUG` from the command line docks a finished oligomer | the library builds one out of monomers, which is the point, and is what is called |
| `PLUG` passes `None` to a compiled function | |
| `AXLE` looks from 0 to 100 A and never below | |
| a stack's `rpx` and `ncontact` are of a transform composed twice | dropped. Its first stage also has one radius to try; given a finer grid it works |
| `P6_632` cannot be filtered for duplicates | its frames are written for one dock and asked for with all of them |
| everything clashing reads as `bad strides, strides not supported` | an empty array |
| process pools on a Mac | spawn, from a script with no guard |
| a search on several threads returns a dict where one thread returns a Bunch | |
| poly-glycine has nothing to score | glycine takes no part, so an RFdiffusion backbone fails a bare assert. Docked as alanine |
| the shipped table is a test | ten PDB entries. The real ones are a 7.1 GB zip at the IPD that answers byte ranges, so one table is fetched at a time |
| willutil imports `_testcapi`, and its own tests | a distribution's Python has the first and a relocatable one does not |
| vendored Eigen 3.3.3 does not compile as C++20 on libc++, or on GCC 15 | three macros on a Mac, one word everywhere |

## What was verified, and what was not

On an Apple M4, 16 GB, through this code, 30 November 2026:

- **every protocol found docks**: `C`, `STACK`, `ASYM`, `AXLE`, `PLUG`, one- and
  two-component dihedrals, all eight one-component and all eight two-component cages,
  `O432` and `I532`, all seven sheets, `SCORE`. Not a two-component D7 or D8;
- **coordinates match RPXDock's own PDB files to 0.00 A** for `C3`, `C3STACK`,
  `ASYM`, `T3`, `I3`, `D3_2`, `T32`, `PLUG_C3` and `AXLE_3`, and contain them for the
  sheets, where more of the patch is written here;
- an axle came back within 0.002 A of where it was given, with a rotor on its axis to
  0.0° and 0.0 A; BIOMT records regenerate all 120 subunits of an I53;
- `SCORE` on a dock returns the search's own number: 97.445 for both (axle), 366.258
  for both (C2);
- a threaded axle whose rotor was known to fit was found again;
- rings are found when tilted and off centre, with the same score as when aligned;
- it runs with the network denied and nothing writable but its own directory;
- `ilv_h` and `ailv_h`: 16 to 45 s a job, 12 to 15 of them loading the table, 2.3 GB
  of memory;
- all fourteen C++ extensions build under clang 17, and pass GCC 15's front end with
  the flags a Linux build uses.

**Not verified:**

- **Nothing hosted.** Neither image has been built with it, and no job has run on
  AWS. The stack renders with the new routes; that is all that has been shown.
- The `afilmv_ehl` table has never been loaded. Its 28 GB is an estimate, and it is
  checked by CRC only. Until it runs, **a beta protein cannot be docked here.**
- No dock has been taken through a real ProteinMPNN. The job is built, accepted, and
  run against the mock.
- Whether a score here means anything about an experiment. Upstream's paper is the
  evidence for the method; nothing in this repository adds to it.

## Not here

Termini direction and access, and helix trimming, which need PyRosetta. The helix
protocol, crystals, nanodiscs, cages with a dihedral component, grid search, and the
secondary-structure filters. `dock_architecture` refuses each by name or as unknown.

willutil, which RPXDock cannot run without, carries no licence file. It is the same
author's and public. The image holds it; that is worth knowing before the image is
given to anybody.

## Where the code is

| what | where |
| --- | --- |
| architectures, options, planner, assembly, script, runner, install | `colab_worker.py`, section `docking: RPXDock` |
| spec, validation, `RpxDockRunner`, stage two on a dock | `design.py`: `build_dock_spec`, `build_dock_fold_spec` |
| routes | `api.py`, `cloud_api.py` |
| panel | `web/src/ui/design.js`, `dockSection`; `app.js`, `dockRows` |
| agents | `agent_tools.py` and `web/src/agent/tools.js`, `dock_structures` |
| container, tables | `deploy/aws/worker/`; `sqs_worker.dock_mounts`, added to a dock's container and no other |
| checks | `tools/check_dock.py`, and with `--run` a real search |
