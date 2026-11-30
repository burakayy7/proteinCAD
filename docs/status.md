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
| sequence, seeing the ligand | LigandMPNN | **not deployed.** Runs on an Apple M4 (30 Nov), through the app's own job queue: sequences for a haem-bound chain and a tied ring, held residues kept, all four checkpoints, a bilayer bias. Nothing is published, built or run on AWS, and no CUDA card has seen it. It runs inside RFdiffusion3's environment, so it adds no image layer, only 42 MB of weights. See [ligandmpnn.md](ligandmpnn.md) |
| fold check | ESMFold | **runs.** 24 Nov: 0.45 Å / pLDDT 92 and 0.79 Å / pLDDT 95 on two designs |
| fold check | Boltz-1 | **runs.** One job, 29 Nov, over a two-state design: 53 Å from the backbone, pLDDT 71, so the design failed the check |
| predict a complex | Boltz-1 | **runs.** Four jobs, 29 Nov: two 140-residue designs, each with and without calcium, two samples a job, 89 s a job. No protein–protein interface has been predicted on it yet |
| score a site | PLACER | **failed once; fixed, not deployed.** One job, 29 Nov: `KeyError: 'N'`, because the image lacked three libraries openbabel needs. The cause is reproduced and fixed, with a second fault that rejected most PDB entries with a ligand. Both protocols run on an Apple M4 over ten inputs; CUDA needs the image rebuilt. See [placer.md](placer.md) |

## Putting parts together

| | model | hosted | anywhere else |
|---|---|---|---|
| dock into a ring, cage, sheet or onto an axle | RPXDock | **never run.** The routes, both images and the tables are written; none is deployed or published | every protocol on an Apple M4, 30 Nov, with the `ilv_h` table; two with `ailv_h`. `afilmv_ehl`, the only table that sees beta sheet, has never been loaded. See [rpxdock.md](rpxdock.md) |

Two things nothing here computes: an affinity, and whether a design works in a
tube.

## The agent

48 tools, the same set for the server agent and the browser one. Twelve campaigns
from October are written up in [`report/`](../report/README.md), and their
finding still stands: of 68 structures they produced, **one** was a complete
design. A later one, on 29 November, designed a calcium hinge whose second state
was a rotation the agent had typed in; that is why `switch_evidence` exists.

### The intra-chain ion-gated hinge, 30 November

| | state |
|---|---|
| Per-state `weight` on `fold_design`, negatives meaningful | in the tree, measured against a real model |
| `fold_design` refuses a rigid-body-only state pair unless a weight is negative | in the tree |
| `metal_site` — donors, coordination number, bond-valence sum, `across_split` | in the tree |
| States translated apart in the joined file, `keep_states_superposed` to undo | in the tree; **needs `cdk deploy`** to reach the hosted API, since it is `design.py` and so runs in the Lambda |
| `preference` on every multi-state design — realized preference against a shuffled control | in the tree; **needs an image rebuild**, since it is `colab_worker.py` |
| `group_distance` / `group_rotation` guiding potentials | implemented and gradient-tested; **needs an image rebuild** |
| Boltz-2 | **not started**; plan only, [`boltz2-plan.md`](boltz2-plan.md) |

**Nothing in this section has run on the hosted deployment.** `cdk deploy` and
`deploy/aws/worker/build.sh image` were both prepared and reviewed on 30 Nov —
the CDK diff is asset-hash churn only, no resource or permission changes — but
the deploy was not run, so the live site is still on the previous Lambda and the
`build-25` image.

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
| classic image fetched on demand | seen once, 29 Nov: the PLACER job above, on a machine booted split |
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
