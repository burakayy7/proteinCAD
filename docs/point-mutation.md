# Point mutation: choose a residue, see what happens to the shape

A person or an agent picks one residue and an amino acid to put there. Two different things come
back, and they must not be confused:

1. **A model, instantly and free** (`mutate_residue`, the Mutate panel): the new side chain placed
   on the backbone as it is. It says whether the side chain *fits where the backbone is*.
2. **A prediction, later, on a GPU** (`predict_structure` with `mutate`, then `compare_mutant`):
   Boltz-1 is asked for the mutant and for its wild type made the same way, and the two are
   compared. This is the only step in which the backbone is allowed to move.

Neither is a stability change, a binding affinity or an effect on function. Nothing here reports
one, and a reply that sounded like it would be wrong.

## What exists

**For a person: the Mutate section of the inspector** (`web/src/ui/mutate.js`): pick a residue and
an amino acid, see the instant model, ask for the prediction, see what moved. It uses the same
two modules the agents do (`web/src/core/mutate.js`, `web/src/core/shift.js`). Its own checks are
`tools/check_mutate_ui.mjs`; this document does not describe it further.

**For an agent: two tools and one argument.** The same on the server agent
(`proteincad/agent_tools.py`), in the in-page agent Bob (`web/src/agent/tools.js`) and over MCP
(`python3 -m proteincad.mcp` lists every tool in `agent_tools.TOOLS`, so nothing else was added).

| | cost | what it does |
|---|---|---|
| `mutate_residue` | free | `scan`: the 19 alternatives at one residue, ranked by rigid-model fit, **no file written**. `changes`: writes `<file>-F45W.pdb` and reports per change `rotamer`, `clash_count`, `worst_overlap`, `clashes`, `contacts` lost and gained, `warnings`. PDB or mmCIF in, PDB out. |
| `predict_structure` with `mutate` | GPU | Two jobs, the wild type and the mutant: same file, chains, recycles, samples (default 2) and one non-zero seed (drawn if none is given: seed 0 would draw a different one per job), one shared group. One approval, counted as two against `gpu_jobs`. `baseline_job` reuses a finished unmutated prediction of the same file and settings: one job per further mutant. |
| `compare_mutant` | free | Reads a finished pair: what moved after superposing on the part that held still, against how far two wild-type samples differ from each other. Returns the verdict, the limits sentence (always), the core and noise figures, and the residues that moved past their own floor (at most 8 near the site and 8 away, with the count of the rest). |

Refused by name, before anybody is asked to approve anything: a residue that is not one of the 20,
the residue it already is, a wrong wild-type letter, a chain or number the file does not have, a
`job` instead of a file, `baseline`/`baseline_job` with nothing to mutate, a `baseline_job` that is
unfinished, itself mutated, made from another file or chains, or made with settings this call
contradicts, and a pair that does not have two GPU jobs left in the budget. `compare_mutant`
refuses an unfinished or failed job (saying which), a mutant with no mutations in its source, a
baseline that carries some, and a pair that differs in model, samples, seed, recycles, steps,
potentials, chains or input file.

The playbook is `web/skills/point-mutation/SKILL.md`: look, scan, pick a few, predict as a pair,
wait for both, compare, read the verdict *with* its limits. Its cost rules: scan before any GPU
spend; one wild type serves many mutants; never two predictions with identical settings; stop and
say so when the scan says nothing fits.

Added to every turn's fixed prompt: about 1,200 tokens (the two tool descriptions and parameters,
the new `predict_structure` paragraph and parameters, one line in the playbook list).

## What has been measured

All from `node tools/check_mutate.mjs` and `python3 tools/check_mutate.py`, on deposited crystal
structures (ubiquitin, BPTI, calmodulin, lysozyme, CI2 and 1EJG), 22 Dec 2026.

- **Rotamer recovery**, within 40 degrees of the crystal side chain: chi1 87% for buried side
  chains and 97% for exposed ones; chi1 and chi2 together 62% buried, 70% exposed. The weights
  were chosen on ubiquitin, CI2 and BPTI; on the other three (calmodulin, lysozyme, 1EJG) chi1 is
  recovered 38 of 43 buried and 18 of 19 exposed.
- **Clash-free**: 103 of 112 deposited side chains are clash-free under the module's convention,
  96 of 112 when put back by the model.
- **Proline**: the pucker the model picks has the crystal's chi1 sign for 12 of 20 prolines. A
  proline whose ring cannot close on the backbone it is put on reports `chi2: null`, not a number.
- **Page and server agree**: the same rotamer for all 2,480 side chains tried, atoms within 1e-3 A,
  the same refusals in the same words (`tools/check_mutate.py` runs both on the same files).
- **The two agents agree**: the same request through the page's tool and the Python tool gives the
  same reply key for key, and the same refusal text word for word
  (`tools/check_agent.mjs`, section "point mutation"). The one difference is the file's content, not
  its name or numbers: the server edits the text in place and keeps records the page does not
  hold; the page rewrites ATOM and HETATM records.

## What has NOT been measured

- **Boltz-1 has never been run on a mutant pair here.** `compare_mutant` has only been run on
  stand-ins: a fixture with coordinate noise added, and the same with a substitution made by
  `mutate_residue`. Those show what the code does with such input. They say nothing about how far
  Boltz-1's samples differ from one another, how much it moves for one substitution, or whether
  what it moves is right.
- **The two thresholds are conventions.** The 1.0 A core cutoff (residues that agree after
  superposing) and the 0.5 A minimum noise floor were chosen, not measured. Every reply says so.
- **Boltz-1 moves little for one substitution**, so most pairs will show no shift. That is
  expected and is not evidence that the change does nothing. The replies and the playbook say it.
  The reverse also holds: a shift beyond noise is something to check (another seed, `score_site`
  on the site), not a finding.
- **A hosted pair needs a deployed server that applies `mutate`.** An older Lambda would ignore
  it and send the wild type twice. The page guards against that: it checks that the mutant's
  reply carries `source.mutations`, and if not cancels the job and refuses
  (`MUTATION_NOT_APPLIED`). That guard has only been run against a stand-in.
- **Not compared from the job record**: the job answer does not carry the chains or the full run
  settings, so seed, recycles, steps and potentials are read from the job's command line and its
  design metrics. When a job does not record one, `compare_mutant` lists it under `unchecked`, and
  `baseline_job` refuses by name.

## What the model step gets wrong

Hydrogens are dropped. The backbone never relaxes, so a substitution that clashes here may be
fine once it moves and one that fits may not be (which is why the playbook sends a person to the
prediction, and tells the agent not to spend it for them on a position that clashes). A side chain
that "fits" is a plausible placement, not the one the protein takes. A glycine at positive phi has
no alternative that fits at all (`A-10` in ubiquitin gives that), which a scan reports as `fits: []`.

## Where the code is

`proteincad/mutate.py` and `web/src/core/mutate.js` (twins), `proteincad/shift.py` and
`web/src/core/shift.js` (twins), `proteincad/agent_tools.py` and `web/src/agent/tools.js` (the
tools), `proteincad/agent.py` and `web/src/agent/loop.js` (a pair counts as two jobs). Checks:
`tools/check_mutate.{py,mjs}`, `tools/check_mutate_ui.mjs`, `tools/check_shift.{py,mjs}`,
`tools/check_agent.py` (`test_point_mutation`), `tools/check_agent.mjs`. The stand-ins they share
are `tools/mutant_stand_in.py` and `tools/mutation_driver.py`.
