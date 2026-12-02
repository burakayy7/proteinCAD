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
| score a site | PLACER | **runs; `pocket` only.** One job succeeded 30 Nov on a T4 (worker `eab185ebf93e`): site B-36, 30 samples, 3 kept, best prmsd 0.52 Å, 13 minutes from submit on a new split-boot machine. `pocket` excludes ligands, so it says nothing about a bound ion. `ligand` has not run on CUDA since the 29 Nov job failed with `KeyError: 'N'` (three libraries openbabel needs, plus a second fault that rejected most PDB entries with a ligand; both reproduced and fixed). Both protocols run on an Apple M4 over ten inputs. See [placer.md](placer.md) |

## Putting parts together

| | model | hosted | anywhere else |
|---|---|---|---|
| dock into a ring, cage, sheet or onto an axle | RPXDock | **never run.** The routes, both images and the tables are written; none is deployed or published | every protocol on an Apple M4, 30 Nov, with the `ilv_h` table; two with `ailv_h`. `afilmv_ehl`, the only table that sees beta sheet, has never been loaded. See [rpxdock.md](rpxdock.md) |

Two things nothing here computes: an affinity, and whether a design works in a
tube.

### Criteria inside the sweep, 30 November

`find_placement` ranked arrangements by packing and returned a shortlist, which
put the caller's own criterion outside the search: the only way to ask "and the
two donors that share the calcium must end up within 5 Å" was to read the five
rows the ranking returned, measure each with `measure_interface`, and sweep
again. It now takes `require` — conditions tested on every arrangement before
the ranking.

| | state |
|---|---|
| `require` on `find_placement`: `max_distance`, `min_distance`, `min_contacts` between two named sides | in the tree, 17 checks in `tools/check_agent.mjs`. Reaches the browser agent with `tools/push-adumbra.sh`; the Lambda does not run this code and needs no deploy |

Measured on the C4 rotor fixture (`data/agents/345cad555c8642f3`), one subunit
placed against the other three, a whole turn at 30°: **192 arrangements, 83
clash-free, 60 of those** also keeping A10 at least 25 Å from C10. The
best-packing clear arrangement, score −4.88, does **not** meet that; the best
that does scores −1.85. Those two numbers are the whole point — before this, the
first one was the answer and nothing in the reply said the criterion had been
missed.

Cost: 192 arrangements with two named residues a side is 180 ms, the same as the
sweep without them. A named site against a whole chain over 3231 arrangements is
1.6 s. Two whole chains over the same sweep is 2.2 billion atom pairs and is
refused, with the spelling that is not.

## The agent

50 tools, the same set for the server agent and the browser one. Twelve campaigns
from October are written up in [`report/`](../report/README.md), and their
finding still stands: of 68 structures they produced, **one** was a complete
design. A later one, on 29 November, designed a calcium hinge whose second state
was a rotation the agent had typed in; that is why `switch_evidence` exists.

### Joining two lobes with a linker, 2 December

| | state |
|---|---|
| `link_lobes`: two lobes in, one chain out with exactly the linker's room, the gap measured, the contig written, a motif job queued | in the tree, both agents. `dry_run` plans it and writes the lobes file for free. **Reaches the browser agent with `tools/push-adumbra.sh`** |
| Worker: `place_on_target` reads which input residue each held residue is from the contig, returns every chain the model built any of whole, restores held residues as sent | in the tree; **needs an image rebuild**, since it is `colab_worker.py` |
| Stage two: a design that holds its own lobes is taken on as one chain, lobes fixed, target not joined a second time | in the tree; **needs `cdk deploy`**, since it is `design.py` and so runs in the Lambda |

**No linker has been diffused.** No job was submitted, on any card or on this Mac:
there was no RFdiffusion to run. What was checked, and against what:

- *The numbering.* RFdiffusion's own `ContigMap` and the numbering loop in
  `model_runners.sample_init` (copied verbatim) were run from an upstream checkout
  over 12 contigs at 40 seeds each. `designed_map` recovered which input residue
  each held residue is for **480 of 480** layouts. Seven of those layouts are in
  `tools/check_server.py` as tables, so the suite does not need the checkout.
- *The bug.* The same layouts through the previous `place_on_target`: the three
  tried came back **unplaced** (`the target would land 13.3 Å from where it was
  sent`, `29.3 Å`, and `only 0 of the design's target residues could be matched`),
  because it matched held residues by chain and number, which is right only for a
  chain held all the way along. RFdiffusion renumbers a chain it builds from 1:
  lobe two of `A1-74/8-16/A101-166` is A86–151 in the file. Where the numbers
  happened to agree -- `A1-74/21-21`, a lobe held at the start of its chain -- the
  design was placed and then returned as only what was built: **21 of 95 residues**,
  which is the "only the diffused fragment" in the report. The same file now returns
  all 95. Stage two had the same
  fault the other way round: given a design that held its lobes, it joined the
  target to it as well and produced two chains with each lobe in twice
  (291 residues for a 151-residue design, checked against `design.py` at HEAD).
- *The geometry.* On calmodulin (PDB 1CLL), N-lobe 5–64 and C-lobe 93–147 are
  **43.0 Å** apart, alpha carbon to alpha carbon. The shortest linker that can
  span that is 11 residues, the default is 14, and the crystal's own is 28. A
  length below 11 is refused with the arithmetic. The default is the shortest that
  spans at most 80% of its reach: a number from the geometry, **not** a measured
  optimum, and nothing here says an 11- or 14-residue linker closes.

What this does not establish: that RFdiffusion, given `A1-60/14-14/A75-129`,
produces a linker that closes, folds, or leaves the lobes where they were placed;
that the restored lobes survive a real run byte for byte (they do in the tests,
which write the file the way upstream's `writepdb` does); or anything about the
sequence designed over the result.

Left alone, and why: RFdiffusionAA places on its ligand (`place_on_ligand`) and
does not go through any of this. A ligand or ion in a lobe is not carried, because
RFdiffusion holds protein only; `not_carried` lists it. A held residue whose
sequence was masked (`inpaint_seq`) is not marked as held in the file, so it cannot
be told from a built one and the job is declined, with that reason, not placed by
guesswork. A lobe is one chain with no gaps in its numbering, and the tool does not
cut a lobe: `attach` must be the end, and says what would have to go if it is not.
A chain that was held all the way along, beside the design, is not returned — it
is in the scene already — and that is unchanged.

### Asking whether two lobes of one chain hinge, 2 December

| | state |
|---|---|
| `normal_modes` with `hinge: {fixed, moving, pivot}`: three selections on the chain as it is, per mode each lobe's `moves` and `deforms`, the overlap with the lobes counter-rotating about the pivot, and each mode's own screw axis (`turn`) | in the tree, both agents. **Reaches the browser agent with `tools/push-adumbra.sh`**; the Python tool is local and needs nothing deployed |

**No agent has used it.** What ran is the suites and four structures, none of them
a design:

- *The mechanism of the old disagreement* (`slide_over_turn` 5.2 beside
  `turn_overlap` 0.043), on a two-blob test structure: 87% of a one-sided turn's
  squared size is rigid motion, which costs nothing and which no mode can hold.
  Counter-rotating, the requested default, brings that to 76%, so on its own it
  moves the overlap only from 0.32 to 0.45. The old `turn_overlap` equals the
  rigid-free overlap times √(1 − `rigid_share`) to four places (0.9717 × √0.521 =
  0.7014, against 0.7013), which `tools/check.mjs` asserts.
- *Calmodulin 1CLL*, lobes 1–75 and 82–146, helix 76–81 as the pivot, 140
  iterations: the three lowest modes are rigid-lobe rotations (each lobe deforms
  under 0.01; screw axis within about 2 Å of the helix), one twist and two
  bends. The fitted bend holds the requested turn at 0.99 in one mode.
- *The total is not the number to read.* Over six modes a made-up axis scored
  0.991 and the median of 64 axes 0.992, because two rigid lobes turn against each
  other about almost any axis. The reply carries that median and says an axis is
  singled out only when its best single mode beats it by 0.1 (the fitted bend 0.99
  against 0.82; the made-up axis 0.73 and "does not single this axis out").
- *Two controls that should say no, and do.* Ubiquitin cut 33/38 and an arbitrary
  split inside calmodulin's N-lobe: best mode 0.13 and 0.28, screw axes 11–21 Å from
  the invented pivot, "no single mode is this turn".
- *The screw-axis maths* recovers a chosen axis, turn, pitch and pivot offset to
  1e-5 whether one lobe carries the motion, two share it evenly or unequally, or
  the whole structure drifts as well. Three deliberate breakages of the code (no
  projection, no lobe centroids in the relative translation, raw field instead of
  rigid-free) were each caught by several tests.

What this does not establish: that a *design* hinges. The thresholds behind `kind`
(twist above 0.8 against the line between the lobes, bend below 0.5) and the 0.7
and 0.1 in `reads_as` are rules of thumb set after looking at these structures. With
no `axis` the axis is fitted from the modes, so its overlap is a ceiling, and the
reply says so.

**A problem found on the way, not fixed:** at the default step count calmodulin's
modes do not converge and its third-softest (eigenvalue 0.0098) is missing: asked for
six, the list runs 0.0017, 0.0046, 0.032, 0.053. `iterations` 140 resolves it. The
`hinge` block says NOT READ YET while any mode is unconverged; the default itself,
and what `normal_modes` reports without `hinge`, is unchanged.

### The intra-chain ion-gated hinge, 30 November

| | state |
|---|---|
| Per-state `weight` on `fold_design`, negatives meaningful | in the tree, measured against a real model |
| `fold_design` refuses a rigid-body-only state pair unless a weight is negative | in the tree |
| `metal_site` — donors, coordination number, bond-valence sum, `across_split` | in the tree |
| `place_ion` — one HETATM at a centroid or at coordinates, clash refused | in the tree, 52 checks in `tools/check_agent.mjs` and 12 in `tools/check_agent.py`. Reaches the browser agent with `tools/push-adumbra.sh`; the Lambda does not run this code and needs no deploy |
| States translated apart in the joined file, `keep_states_superposed` to undo | in the tree; **needs `cdk deploy`** to reach the hosted API, since it is `design.py` and so runs in the Lambda |
| `preference` on every multi-state design — realized preference against a shuffled control | in the tree; **needs an image rebuild**, since it is `colab_worker.py` |
| `group_distance` / `group_rotation` guiding potentials | implemented and gradient-tested; **needs an image rebuild** |
| Boltz-2 | **not started**; plan only, [`boltz2-plan.md`](boltz2-plan.md) |

**Nothing in this section has run on the hosted deployment.** `cdk deploy` and
`deploy/aws/worker/build.sh image` were both prepared and reviewed on 30 Nov —
the CDK diff is asset-hash churn only, no resource or permission changes — but
the deploy was not run, so the live site is still on the previous Lambda and the
`build-25` image.

#### An ion can be put into a design, 30 November

Nothing here could put an ion in a file, which is why the record holds a
measurement of E-cadherin's calcium and none of a design's: `metal_site`
refuses a file with no ion in it, PLACER's `ligand` protocol cannot dock a new
molecule, and a backbone from any engine but RFdiffusionAA or RFdiffusion3 comes
back without the metal it was meant to hold. `place_ion` writes one.

Measured against a crystal, on the fixture the `metal_site` checks already use
(`tools/fixtures/calmodulin-1cll.pdb`, PDB 1CLL, four EF-hand calciums). The
four calciums, the ethanol and the waters were stripped, leaving the apo
protein, and a calcium was placed back at the centroid of the six oxygens that
coordinate the first site — A20 OD1, A22 OD1, A24 OD1, A26 O, A31 OE1 and OE2:

| | |
|---|---|
| placed at | 0.38 Å from where 1CLL puts that calcium |
| `metal_site` on the result | coordination number 6, bond-valence sum **2.20**, inside CheckMyMetal's acceptable band (1.7–2.3) |
| `across: resi 1-25` | 3 donors either side, `spans: true` — the hinge question, asked of a design rather than of a crystal |
| the same five residues taken WHOLE | 1.69 Å from A20 OD1 against a floor of 1.71, refused |

The round trip, not the record, is what says the tool works, so all three
readers run on the file it writes: `metal_site` as above, the PLACER `ligand`
spec through `validate_spec` with the one HETATM in its subject, and an
RFdiffusion3 `enzyme` spec naming `CA`, which resolves to A301 and comes back
with the ion as `Z1` in the document the model would read. None of this has run
on a GPU: the design that would use it has not been submitted.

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
| classic image fetched on demand | seen on a machine booted split: the PLACER jobs of 29 and 30 Nov. On 30 Nov the pull took about 7 minutes (still pulling 396 s into the job, past it by 455 s) |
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
