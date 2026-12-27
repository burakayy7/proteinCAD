# Relax and energy: OpenMM, through the `simulations` repository

Two tools in the server agent, `relax_structure` and `structure_energy`. **OpenMM is not in
proteinCAD.** A sibling repository, `simulations`, owns it: its own interpreter, its own
calibration, its own record of what has run. `proteincad/assay_bridge.py` is the whole of this
side: it hands a structure to `python3 -m assay run ... --json -`, reads the one JSON document
that comes back, and says what it found. Standard library only, like the rest of the package.

Where it looks: the folder in `PROTEINCAD_ASSAY`, else a folder named `simulations` next to this
repository's. If it is not there the tools refuse by name and nothing takes its place: there is
no relax and no energy without it.

## What the numbers are

AMBER14 force field, GBn2 implicit water, **CPU**, on this computer. Energy-minimised from the
file's own coordinates with hydrogens added; `restrain: heavy` (the default) holds the heavy atoms
near where they began, `none` lets them move.

- **Not Rosetta.** The units are OpenMM's kJ/mol (kcal/mol beside them), not Rosetta energy units,
  and not a binding energy or a free energy.
- **A difference or nothing.** Two energies compare only when the settings, the code revision, the
  OpenMM version and the platform agree, and then only as a difference. The reply says so
  (`comparable_when`).
- **Noisy.** Measured twice, on ubiquitin only: the `simulations` agent saw 88 kJ/mol across four
  identical unrestrained runs and 4.3 across four heavy-restrained ones; the bridge's own check
  (21 Dec) saw 34.4 and 1.8 between two runs of each. So: tens of kJ/mol unrestrained, a few
  with `restrain: heavy`. One protein, a few runs.
- **Ions, ligands and waters are always dropped** in implicit water. A calcium-site design is
  relaxed and scored *apo*; `findings` says what went.
- **Deposited crystal structures only.** No designed structure has been through it. A poly-glycine
  backbone runs, with a warning, and tells you little.
- **A big drop from `energy_before` is mostly clash removal**, not a better design.

Fixed, and not Bob's to choose, because they are the only combination that has run: platform
`CPU`, `water: implicit`, `forcefield: amber14`, `hydrogens: rebuild`. charmm36, amber99, vacuum,
explicit water, the GPU and a remote box have never produced an energy here.

## The ten-minute request

The owner's rule (20 Dec 2026): this is a laptop, and a run of hours heats it and takes its
memory. So a run is **estimated before it starts**, from the atom count:

| | seconds per atom (with hydrogens) |
|---|---|
| relax | 0.08, and 0.08 × atoms/2,201 per atom beyond 2,201 atoms |
| single-point energy | 0.005, extrapolated the same way |

Measured on this MacBook Air (`simulations`, 20 Dec 2026): a heavy-restrained relax took up to
0.021 s per atom, an unrestrained one up to 0.058 (ubiquitin, 71.5 s for 1,231 atoms), an energy up
to 0.0019, for structures of 642 to 2,201 atoms. The estimate sits above the worst of each because
how long a minimisation takes depends on how far it has to go. **Beyond 2,201 atoms it is an
extrapolation** that assumes time grows faster than the atom count (the implicit-solvent forces are
summed over every pair of atoms), and the request says so. A relax passes the ten-minute line at
about 4,000 atoms with hydrogens, roughly 250 residues.

- **Estimated over 10 minutes, or `max_minutes` over 10:** the call is cost `long`. It stops, the
  person is shown the estimate, the atom count, "this computer, not AWS" and the limit, and accepts
  or rejects it. An approval covers that request only.
- **A campaign told "do not ask me" does not accept it** (that setting approves GPU spending and
  nothing else): what is protected is the laptop, which a budget does not protect.
- **Every run has a wall-clock limit**: `max_minutes`, default 10, or 60 where a request was made;
  60 is the most. A run still going at the limit is stopped (the engine too, not only the program
  that started it) and comes back as an error. Nothing is returned for it.
- **One run at a time** from a process, so two never double the heat.
- Refused *before* anyone is asked: no `simulations` repository, a file that is not there or has no
  polymer atoms, a limit below the estimate, a limit outside 1 to 60, seed 0 (random: not
  repeatable), an unknown restraint. Nobody is asked to accept a run that could not start.
- **Nothing is ever sent to AWS from here.** The EC2 route in `simulations` is not configured and has
  never run.

The hosted site's agent cannot run either tool: both refuse by name, in the same words as the
server's other browser-only refusals, and say nothing was computed.

## Checks

```sh
python3 tools/check_assay_bridge.py          # 96 checks against a stand-in `assay`; no OpenMM
python3 tools/check_assay_bridge.py --run    # real OpenMM on six structures: run it from an agent in `simulations`
python3 tools/check_agent.py                 # the tools, the gate, the loop (test_relax_tools)
node tools/check_agent.mjs                   # the page's refusals
```

The stand-in (`tools/assay_stand_in.py`) answers with two real documents captured from
`simulations` (`tools/fixtures/assay/`). It was written
first with invented documents, and the first real run (21 Dec) crashed a check on it: the real
`findings` are `{level, text}` dicts and the invented ones were strings. The bridge now turns each
into `level: text`, and the stand-in serves the real shape. It fails in every way the contract allows: could not run,
refused, silent, not JSON, a contract number this code does not read, two runs, a structure
outside the run's folder, none at all, and a run that outlives its limit and starts a child. The
suite checks each ends in a sentence and never a number, and that no message names a folder of this
computer.

**`--run` is OpenMM, so it is run by an agent working in `simulations` (the owner's rule), not
from this repository.** It was run on 21 Dec: 143 checks, 0 failed, after the first attempt
crashed on the findings shape above. Its numbers are in `docs/status.md`. The estimate it
checks is 2 to 14 times above the wall time of a heavy-restrained relax, which is safe for the
ten-minute rule and means a borderline job may be flagged that would have taken two minutes.
Another OpenMM job (a different session's) was running on the same CPU during it: the bridge's
one-at-a-time lock covers this process only.

## Moving it off the laptop later

The contract is the same whether the engine runs here or elsewhere: `job.json` in, `result.json`
out. `simulations` has an EC2 route (`assay ... --where ec2`) that is not configured. Making it
hosted would mean a worker kind in `colab_worker.py`, the adapter in a worker image (a CodeBuild
rebuild), a read-only-filesystem audit, and a hosted smoke job: costs money and was deliberately
not done. Until then the browser agent has no relax.
