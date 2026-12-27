# Rosetta FastDesign, on a laptop CPU

`proteincad/rosetta_design.py` runs PyRosetta's `FastDesign` over ref2015: pick the
positions to redesign, the ones to repack without changing identity, and the ones to
leave alone, and it hands back the new sequence, what changed, the score before and
after, per-residue energies, the wall time and a list of everything that was dropped.

**It runs on the CPU.** There is no GPU path and none is wanted: ref2015 is a pairwise
energy and the packer is simulated annealing over rotamers, so a laptop is the normal
place for this. It cannot run in a browser — PyRosetta is a 1.5 GB compiled extension —
so it belongs to the Python server and the hosted static site cannot reach it.

**PyRosetta was installed for the first time in this project on 26 December 2026**, and
FastDesign has now really run here. Everything below is measured on this machine unless
it says otherwise.

## The install

```bash
/opt/homebrew/bin/python3.11 -m venv venv      # NOT python3: 3.14 has no PyRosetta wheel
PATH="$PWD/venv/bin:$PATH" ./venv/bin/python -m proteincad.landscape setup-rosetta --yes
```

`--yes` answers the licence prompt without asking. It still prints the licence first, and
it is an acceptance of a non-commercial licence on behalf of whoever runs it: drop the
flag to be asked.

| | |
|---|---|
| PyRosetta | `2026.51+release.0bb7e2a08c`, wheel `cp311-cp311-macosx_12_0_arm64` |
| from | `west.rosettacommons.org/pyrosetta/release/release/PyRosetta4.Release.python311.m1.wheel/` |
| `pyrosetta-installer` | 0.1.2 (the 4 kB shim; the repo's `rosetta` extra) |
| numpy | 2.4.6 (the installer pulls it; PyRosetta needs it) |
| Python | 3.11.14 (Homebrew). **Not 3.14**, which is this repo's default `python3` and has no wheel |
| machine | MacBook Air, Apple M4, 10 cores (4+6), 16 GB, macOS 15.8.4 |
| threads | **one**. `multithreading:total_threads` is 1 in this build; the extra cores do nothing |
| download | 1.5 GB, about 4m41s at 8.8 MB/s. No account, no credentials |
| on disk | **2.8 GB** installed, and pip keeps another 2.8 GB of cache |

The licence is free for academic and non-profit use and **non-commercial**;
`setup-rosetta` prints it before downloading anything, and `docs/noncommercial.md` is the
register. The venv for this work lives in a scratch directory, not in the repository, and
nothing in `pyproject.toml` changed: PyRosetta is still an optional extra and the package
is still standard-library-only at import.

### `setup-rosetta` does not work inside a venv as written

The first attempt failed, and the reason is worth recording because it will happen to the
next person:

```
/bin/sh: pip: command not found
...
the PyRosetta download or install failed.
```

`pyrosetta_installer.install_pyrosetta()` shells out with `subprocess.check_call('pip
install <url>', shell=True)` — a bare `pip`, not `sys.executable -m pip`. Running a venv's
interpreter by path without activating the venv leaves `pip` off `PATH`, so the 1.5 GB
download succeeds and the install of it fails. Prepending the venv's `bin` to `PATH` fixes
it, as above. `setup_rosetta` in `proteincad/landscape.py` could pass
`env={**os.environ, "PATH": os.path.dirname(sys.executable) + os.pathsep + os.environ["PATH"]}`
to that subprocess and the documented one-command install would work in a venv; that is a
change to an existing file and was **not** made here.

## What has actually run

These are the 18 timed runs the estimate was fitted to, all on 26 December 2026, all on
the CPU, all one cycle unless noted. More designs have run than this — the `--run` check
does seven of its own every time it is run, and the command line another — but these are
the ones with a wall time behind the model. `est` is what `estimate()` says now, from the
final constants; `ratio` is est ÷ measured.

| run | designable | buried | est (s) | measured (s) | ratio |
|---|---|---|---|---|---|
| 1UBQ, 3 tail positions | 3 | 0 | 18.8 | 5.68 | 3.31 |
| 1UBQ, 4 surface | 4 | 0 | 24.6 | 12.47 | 1.97 |
| 1UBQ, 4 surface, 10 held | 4 | 0 | 23.8 | 9.40 | 2.53 |
| 1UBQ, 6 surface, 4 held | 6 | 0 | 35.7 | 28.05 | 1.27 |
| 1UBQ, 8 surface | 8 | 0 | 48.1 | 42.00 | 1.15 |
| **1UBQ, 6 surface + 4 core** | 10 | 4 | 200.2 | **190.2 / 197.5 / 199.9** | 1.00–1.05 |
| 1UBQ, 16 surface | 16 | 0 | 98.0 | **70.5 / 87.1** | 1.13–1.39 |
| 1UBQ, 16 surface + constraints | 16 | 0 | 98.0 | 60.0 | 1.63 |
| 1UBQ, 16 surface, 23 held | 16 | 0 | 90.6 | 46.32 | 1.96 |
| 1UBQ, 16 surface, backbone fixed | 16 | 0 | 73.7 | 31.54 | 2.34 |
| 1UBQ, 32 surface | 32 | 3 | 314.4 | 147.19 | 2.14 |
| 1UBQ, all 76 | 76 | 16 | 1154.8 | 478.99 | 2.41 |
| 1UBQ, 16 surface, **3 cycles** | 16 | 0 | 482.0 | 382.69 | 1.26 |
| 1CRN, 8 | 8 | 2 | 113.3 | 51.91 | 2.18 |
| 1CRN, 8, backbone fixed | 8 | 2 | 105.9 | 48.37 | 2.19 |
| 1CLL, 8 | 8 | 2 | 129.0 | 33.28 | 3.88 |

Ubiquitin is `tools/fixtures/rcsb/1ubq.pdb`, byte-identical to the file RCSB serves:
76 residues, 602 heavy atoms, 58 waters. Crambin is `data/samples/1crn.pdb` (46 residues).
Calmodulin is `tools/fixtures/rcsb/1cll.pdb` (144 residues present, numbered 4–147).

## What the timings showed

**Where the positions are matters more than how many.** Six surface positions on
ubiquitin cost 28 s. The same six plus four buried core positions (23, 26, 30, 56 —
21 to 23 neighbours each) cost 190, 198 and 200 s in three runs. Rosetta's
`extrachi_cutoff` defaults to 18 neighbours and `-ex1 -ex2` build their extra rotamers
only above it, so a buried designable position gets a far bigger rotamer set than a
surface one. That cutoff is a neighbour count, so `buried_positions()` predicts it from
the coordinates with no PyRosetta, and the estimate counts buried positions separately.

**But not proportionally, and this is not understood.** Designing all 76 positions, 16 of
them buried, cost 479 s — far less than sixteen times the four-buried figure. The
estimate uses the worst case (the 4-buried run), which is why it over-estimates the
all-76 run by 2.4x.

**The size of the protein barely matters at a fixed designable count.** 1CLL at 144
residues took 33 s for 8 positions; 1UBQ's 76 took 42 s; 1CRN's 46 took 52 s. The first
version of this module assumed a per-residue-of-the-pose cost. It was wrong, and there is
no such term now.

**How strained the input is matters, and cannot be known in advance.** Crambin scores
+873 REU before design — its three disulfides are read as free cysteines under
`-detect_disulf false` — and cost more than a protein three times its size.

**Cycles cost more than their count.** One cycle of a 16-position design took 70.5 s and
three took 382.7 — 5.4x, not 3x, because the first cycle starts from deposited
coordinates and the ones after it start from a structure the minimiser has already pulled
on. `cycle_units` is 2n−1, from that one pair of runs.

**Backbone minimisation is about half the cost**, on ubiquitin: 70.5 s with it, 31.5 s
without, for the same 16 positions.

**The same run twice is not the same wall time**: 70.5 s and 87.1 s for identical
arguments and the same seed, 1.23x apart. No digit after the first means anything.

## The fifteen-minute rule

The owner's rule from `docs/relax.md`, applied the same way: a run is estimated before it
starts, and one estimated over the line stops and asks. Here the estimate comes from
the designable count, how many of those are buried, how much may move and the cycles —
`estimate()` imports no PyRosetta, so the refusal works on a machine that could not run
the job at all.

**The line is fifteen minutes here, not the ten in `docs/relax.md`.** The owner chose
that number for FastDesign on 26 December 2026, and the reason is in the table above: the
estimate sits 1.00x to 3.9x above every run it was fitted to, so at ten minutes it was
stopping runs that take three. Designing all 76 positions of ubiquitin is estimated at
19.2 minutes and took 8 — still a request at fifteen, which is the one worth asking. A
32-position design is estimated at 5.2 minutes and took 2.5; at a ten-minute line,
widening a lid by a few positions crossed it. `REQUEST_OVER_SECONDS` is 900 and
`DEFAULT_LIMIT_MINUTES` is 15; the hour an `accept_long` run may take did not change. The
OpenMM pair in `assay_bridge.py` keeps its own ten.

The estimate sits **above every one of the 18 measured runs**, from 1.00x to 3.88x. That
asymmetry is deliberate: over-estimating a cheap run means being asked about a job that
would have been quick, while under-estimating one means a laptop busy for an hour nobody
agreed to. (The OpenMM bridge's estimate sits 2 to 14x above its runs.) The cost of it:
designing all 76 positions of ubiquitin is estimated at 19 minutes and actually took 8,
so it is refused unless `accept_long` is passed — and that is still true at fifteen
minutes, which is why the line was moved there and not further.

`fastdesign()` runs in this process and cannot be interrupted once the packer is inside
C++ — the estimate is the only thing between a laptop and an hour of heat.
`fastdesign_isolated()` is the version with teeth: the design runs in its own process
group and is killed at `max_minutes`, and a run whose estimate already exceeds its own
limit is refused before anyone waits for it. Both are run: the same three-position design
gave the same sequence and the same −261.03 REU in-process and through the child, and
asking for all 76 positions inside a one-minute limit was refused with "the estimate is
19.2 minutes and the limit set for this run is 1. Nothing was run."

**The kill at the limit has not been seen happen.** A run was never allowed to overrun its
limit on purpose, so the SIGTERM-then-SIGKILL path is written and checked only by the
refusal that comes before it.

## Holding a rigid region while a mobile one is designed

This is the one-sided "metastable lid" shape: a pre-organized binder held still, a
marginally stable segment designed against it. Two different mechanisms, and they are not
interchangeable.

**`fixed`** — those positions are not designed, their side chains are not repacked
(`PreventRepackingRLT`) and the minimiser moves neither their backbone nor their chi.
Measured: in every run with a held set, `fixed_max_chi_change` was **0.0°**.

That is *not* a promise about coordinates. Rosetta builds coordinates along the fold
tree, so a held residue downstream of a backbone the minimiser moved ends up somewhere
else in space with its torsions untouched. `fixed` holds identity and torsions;
`coordinate_constrain` holds position.

**`coordinate_constrain`** — a harmonic spring from each CA to where it started, through
Rosetta's own `CoordinateConstraintGenerator`. Measured on ubiquitin, 16 designable
positions with the backbone free, CA RMSD of residues 1–60 against the input:

| | CA RMSD of residues 1–60 |
|---|---|
| no constraints | **2.494 Å** |
| constrained, `sd` 0.5, weight 1.0 | **0.135 Å** |
| constrained, with Rosetta's ramping script (`ramp_constraints=True`) | 0.145 Å |

So the constraints work, and by a factor of 18. The constrained runs were also *faster*
(60 s against 87 s): the minimiser wanders less.

### Rosetta's own relax script ramps the constraints away

`MonomerDesign2019.txt`, which FastDesign uses by default, sets `coord_cst_weight` to
1.0, then 0.5, then 0.0, then 0.0 across each cycle's four stages — so the final
full-`fa_rep` repack and minimise, the one that decides the coordinates that come back,
runs with no coordinate constraint at all. For a relax that is the point. For
`coordinate_constrain` it is the opposite of what was asked for, and it would make a
caller's `constraint_weight` a weight that is zero when it matters.

So a constrained run here uses `CONSTANT_CONSTRAINT_SCRIPT`: that file verbatim, with
every `coord_cst_weight` at 1.0 and the cycle count written in literally. `relax_script`
in the reply says which script ran.

**How much it is worth: 0.135 Å against 0.145 Å, one run each.** The ramping script still
holds the region well, because the early stages place it and the final minimisation does
not move much. The honest summary is that having constraints at all is worth 18x and this
correction is worth about 7%, measured once.

### What this does not do

Only the closed state is designed. Nothing here says anything about the open state, and
a second state has to be sampled rather than assumed — `docs/conformational-shift.md`
and the `switch_evidence` gate are where that lives. A design made with a rigid region
held is not evidence that the region is rigid, or that the mobile one opens.

## In both agents' tools, as `fastdesign` (27 December 2026)

The owner approved a tool for this on 26–27 December 2026: owner-only, nothing hosted, no
worker kind, and PyRosetta still an optional extra rather than a dependency.

`proteincad/agent_tools.py` registers `fastdesign` with `file`, `designable`, `held`
(`fixed` is accepted too), `repack_only`, `coordinate_constrain`, `chain`, `cycles` and
`accept_long`. Each position set takes this module's own spelling (`A:44`, `A:40-48`,
`A:*`, or a list) **or** a selection expression (`chain A and resi 40-48`), which is
resolved through `headless.select`, the same selection language every other tool takes. It
always goes through `fastdesign_isolated`, never `fastdesign`: that is the only version
that can be stopped at a limit. The seed is fixed at 7, because a design nobody can
reproduce is a design nobody can check. The designed structure is written to the
campaign's workspace as `<file>-designed.pdb` and the reply carries `findings`,
`comparable_when`, the estimate and `estimate_ratio` — not the coordinates.

**Two gates, and they are different questions.** This module refuses a run over the line
unless `accept_long` is passed (the model being made to show a person the estimate), and
the agent's own approval gate then asks the person about that particular call. The tool is
registered `cost="long"` with a `free_when` that makes a run under the line need no click,
which is exactly what `relax_structure` does; `cost_of` can answer only with the declared
cost or "none", so a short run reads as free rather than as "cpu". Both refusals are
hoisted above the gate, so nobody is asked to accept a run that was never going to start.

**Which interpreter.** `PROTEINCAD_ROSETTA_PYTHON` names the Python that has PyRosetta;
with it unset the child is `sys.executable`, as before. The child starts at the repository
root with the root on `PYTHONPATH`, because another interpreter has no reason to know
where `proteincad` is. Absent both, the tool refuses by name with the one install command
and does nothing else: no stand-in, no mock result, no sequence.

**The page cannot run it.** `web/src/agent/tools.js` answers with
`NO_ROSETTA_DESIGN_IN_A_BROWSER`, which says a tab cannot reach PyRosetta at all (not that
it is uninstalled), names the local build and the install command word for word as this
module writes it, says nothing was designed, forbids standing a geometric number in its
place, and points at `soften_interface`, `segment_stability` and `fold_design` as what a
browser can do towards the same end. `tools/check_agent.mjs` lifts the command out of
`rosetta_design.py` and compares it.

**One real end-to-end call, 27 December 2026**, through `agent_tools.run_tool` on a
campaign workspace, on `tools/fixtures/rcsb/1ubq.pdb`, with the scratch venv named in
`PROTEINCAD_ROSETTA_PYTHON`: `designable` A:11–14, A:24, A:25; `held` given as the
selection `chain A and resi 23+26+30+56`; `coordinate_constrain` A:1-60.

| | |
|---|---|
| cost of the call | `none` — the estimate, 35.7 s, is under the line |
| wall | **12.03 s** in the child, 15.4 s through the tool (process start and the PyRosetta import are the difference); 14.66 s in the child on a second run of the same call |
| `estimate_ratio` | 2.97, and 2.44 on the second run |
| designed | 4 of 6 changed: A:12 T→V, A:14 T→V, A:24 E→A, A:25 N→D |
| held | all four unchanged, `fixed_max_chi_change` **0.0°** |
| constrained | 60 residues, 60 constraints, `rmsd_constrained` **0.125 Å** |
| score | +32.678 → **−248.148 REU** (−280.826), and that drop is the repack |
| written | `1ubq-designed.pdb`, 1,321 lines, 1,228 ATOM records (Rosetta's hydrogens) |
| reply | 7,784 characters, against the 24,000 a tool result may be |

The same call is a section of `tools/check_agent.py`'s `test_fastdesign`, and runs when an
interpreter with PyRosetta is named:

```sh
PROTEINCAD_ROSETTA_PYTHON=<venv>/bin/python python3 tools/check_agent.py
```

Both runs above are that section, twice: identical designs and identical scores from the
fixed seed, and 12.03 s against 14.66 s of wall time, which is the run-to-run spread the
table at the top of this file already records. Without the variable the section prints
`skipped` and says where the real coverage is; everything else in `test_fastdesign` runs
either way, against a stand-in that records what the engine was asked for and returns a
canned reply. The stand-in never leaves that file, and no check reads it as a design.

Nothing else has been through the tool: one structure, one pair of calls, one machine.

## Honest limits

- **Three proteins, one machine, one day.** Ubiquitin, crambin and calmodulin, all
  deposited crystal structures, on one Apple M4 laptop. No designed structure, no
  predicted structure and no complex has been through it.
- **ref2015 is a score, not a free energy.** Rosetta Energy Units. Not a binding energy,
  not a ΔΔG. Two numbers compare only when the score function, the PyRosetta version, the
  init flags, the cycle count and the designable and fixed sets all agree, and then only
  as a difference.
- **The score drop is mostly the relax, not the design.** Ubiquitin starts at +32.7 REU
  and lands between −251 and −301 in every run measured — including the run that designed
  only three tail residues (−294) and the one that designed all 76 (−301). The ~280 REU
  drop is repacking 76 side chains and minimising, which would happen with no design at
  all. **A lower total after FastDesign is not evidence that the design is better.**
- **Nothing is validated.** No designed sequence from this has been through Boltz, through
  MolProbity, through a predictor of any kind, or through an experiment. `score_delta` is
  the only number it produces and it means what the paragraph above says.
- **Cysteine is allowed by default**, because Rosetta's default is the canonical 20 and a
  silently different default is worse than a documented one. Pass `allowed_aas=NO_CYSTEINE`
  to exclude it.
- **Waters are always dropped** (`in:ignore_waters`); 58 went from 1UBQ and 139 from 1CLL.
  Ligands and ions are kept where Rosetta has a residue type: all four calcium ions and
  the ethanol of 1CLL were in the pose and were held. `findings` names what went and what
  stayed in every reply.
- **Non-commercial licence.** Free for academic and non-profit use; commercial use needs a
  paid licence from the University of Washington. `docs/noncommercial.md`.
- **Not hosted.** No worker kind, no Lambda route, nothing on the GPU machine and nothing
  the website can reach. It is in both agents' tool lists (below), and in the page that
  means a refusal and nothing else.
- **`allowed_aas` is not a tool argument.** The module takes it, the tool does not: a
  designed cysteine is a decision worth making in code rather than in a schema the model
  fills in, and nothing has been measured about either setting. Call the module directly
  (or the command line) for a cysteine-free design.
- **The install makes three older statements wrong, and they were not edited here** — and
  the tool of 27 Dec 2026 makes the third of them wronger, because it is now the thing a
  reader of that sentence would be using.
  `docs/rosetta-backend.md` ("nothing in this project has had PyRosetta installed"),
  `proteincad/stereo.py`'s own note, and the `stereochemistry` tool text in
  `proteincad/agent_tools.py` ("PyRosetta has never run here") all still say it has never
  been installed. It has, in a scratch venv — not in the interpreter those run under.
- **The two older PyRosetta call sites do not work with this build.**
  `proteincad/landscape.py:1105` and `proteincad/stereo.py:558` both call
  `pyrosetta.pose_from_pdbstring(text)`, and PyRosetta 2026.51 has no such attribute
  (nor `pose_from_pdb_string`). Measured: `stereo.rosetta_report` now returns
  `ran: false, why: "...module 'pyrosetta' has no attribute 'pose_from_pdbstring'..."`,
  which at least fails safe and says the fault may be its own. What exists is
  `pyrosetta.io.pose_from_pdbstring(pose, text)` and
  `core.import_pose.pose_from_pdbstring(pose, text)`, both of which fill a pose you pass
  rather than returning one — `_pose_from_pdb` in `rosetta_design.py` tries all of them in
  order. Neither existing file was changed from here.
- **`-ex1 -ex2` are not applied everywhere.** `extrachi_cutoff` is 18 neighbours, so a
  designed surface position gets the plain rotamer set. `-extrachi_cutoff 0` would widen
  it everywhere and would make every timing above wrong.
- **The per-residue terms are weighted.** `residue_total_energies(i)` is the raw energy
  map and `residue_total_energy(i)` is the weighted total; the first version of this
  module reported raw terms beside a weighted total, which did not add up and was not in
  REU. Caught in review, fixed, and the terms are multiplied by their ref2015 weights now.
- **The constraint anchor is the N-terminus**, not the centre of mass: `AddConstraints`
  adds no virtual root (checked). The constraints are still absolute and still work, as
  the table above shows; `addVirtualResAsRoot` would move the anchor but also appends a
  residue, which would have to happen before the task factory and movemap are built.

## Checks

```sh
python3 tools/check_rosetta_design.py          # 112 checks, no PyRosetta, nothing downloaded
<venv>/bin/python -I tools/check_rosetta_design.py --run     # 153, with a real FastDesign
```

**Run on 26 Dec 2026: 98 passed, 0 failed without `--run`; 139 passed, 0 failed with it.**
**Run again on 27 Dec 2026, after the fifteen-minute line and the interpreter variable
were added: 112 passed, 0 failed without `--run`; 153 passed, 0 failed with it** — the
fourteen new ones are the line itself (900 s, a 32-position design under it, the refusal's
wording coming from `over_the_line`) and `PROTEINCAD_ROSETTA_PYTHON` (an interpreter that
has PyRosetta, one that does not, and one that is not there, each answered without
importing anything).

Without `--run` nothing imports PyRosetta: `landscape.pyrosetta_ready` is patched both
ways, so the absent path is checked on a machine that has the library and the time rule is
checked on one that does not.

`--run` designs 1UBQ for real and checks that it ran on the CPU, that the estimate is
within 2x of the wall time (1.51x and 1.57x in two runs: 35.7 s estimated against 23.7 and
22.8 taken), that the held residues kept their identity and their torsions (0.0°), that
designed positions changed (A:12 T→V, A:14 T→S, A:24 E→A, A:25 N→D), that the score went
down (+32.678 → −256.761 REU), that the reply is JSON and that the PDB that comes back has
the sequence the reply claims. It also runs the same design through `fastdesign_isolated`,
in a child process and back through JSON, and checks it comes out identical. It needs an
interpreter with PyRosetta in it, which is not this repository's own, and took **6 min 5 s**
— most of it the control below.

The command line works too, against the same install:

```sh
<venv>/bin/python -m proteincad.rosetta_design status
<venv>/bin/python -m proteincad.rosetta_design estimate FILE.pdb designable=A:72,A:73,A:74
<venv>/bin/python -m proteincad.rosetta_design design  FILE.pdb designable=A:72,A:73,A:74 cycles=1 seed=7
```

That last one ran: 5.2 s, A:72 R→Y and A:74 R→Y, a score change of −293.708 REU
(+32.678 → −261.03), and a 1,318-line PDB in the JSON on stdout.

**Two controls, because a check that cannot fail is not evidence:**

- The held-residue logic is **broken on purpose** — `plan` is patched so the held set is
  still reported but never reaches the task factory — and the same assertion is confirmed
  to fail. Deterministic: it does not depend on the packer choosing to change anything.
- The same positions are then designed instead of held, to show they were free to change.
  Measured: residue 23 changes in that run, twice out of twice, so the held-residue result
  is about the holding and not about the protein.

Both ran again on 27 December 2026 and both still behave that way (`with the held set
dropped, the held-residue check FAILS`; `designing the held positions instead changes at
least one of them (changed: ['A:23'])`). The same day, the tool's own held path was broken
the same way — `agent_tools._fastdesign_numbers` made to accept `held` and send nothing —
and two checks in `test_fastdesign` failed with it, plus three refusals that depend on the
set reaching the engine; the file was restored byte for byte (same SHA-256). The approval
gate was broken too, by declaring the tool `cost="cpu"`, and nine checks failed, including
the one that says a 76-position design stops for the person.
