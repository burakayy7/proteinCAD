# The lid-softening dial: `soften_interface`

A mobile lid attached to a rigid binder is only useful if it can come off again. This is
the free, instant measure of how hard it is stuck, reported as a **series of variants**
rather than one number, so the answer is an ordering you can act on.

**The one claim it carries is an ORDER between variants of one design measured the same
way.** It is not an on-rate, a Kd, a ddG, a stability or evidence that anything switches.
Nothing in this build predicts kinetics. Every reply says so, in `proxy`, in `limits` and
at the end of `verdict`, and `tools/check_agent.mjs` fails if those sentences go missing.

## Where the idea comes from, and what it actually says

Chang & Polizzi, *De novo design of small-molecule-induced conformational change*,
bioRxiv **preprint** 10.64898/2026.08.03.742366 (posted 4 Aug 2026). De novo binders for
the drug exatecan with a marginally stable lid that orders when it bridges the bound
drug. They weakened the lid-binder interface two ways, and **their evidence is bench
kinetics and crystallography, not computation**.

Quoted from the preprint's full text (read 26 Dec 2026):

- *"a single polar mutation in the interface can sufficiently shift the lid's
  conformational equilibrium and quicken the on-rate"* — Met93→Glu, on-rate up 30-fold
  to 37,000 M⁻¹s⁻¹, Kd 100 ± 10 pM.
- *"A series of truncations, which remove 0, 8, 11, or 14 residues from the C-terminus of
  circularly-permuted d6.4, systematically tunes interface strength"*, and the reason for
  the permutation: *"The terminus of d6.4's lid domain is positioned close to the ligand;
  so, to avoid perturbing lid-ligand interactions, we moved the terminus via circular
  permutation"*. On-rate across the series *"increased monotonically with the size of the
  deletion (from 10,000 to 57,000 M⁻¹s⁻¹)"*.

Three things that are **not** in the paper and must not be repeated as if they were:

- Not *"linearly"*. The paper says **monotonically**.
- Not *"generative models naturally pack buried hydrophobics"*. That sentence is not
  theirs. (It happens to hold for the one structure measured below — 9NZE's last helix
  buries 1,905 Å² of apolar area out of 2,290 — but that is one deposited structure, not
  a property of a method.)
- Not any in-silico prediction of an on-rate or a Kd, by Boltz, AF3 or anything else.
  Their numbers are measured on a bench.

Two corrections to things that were believed when this work started:

- **d6.9 is not a circular permutant of d6.4.** They are two independent designs from the
  same set (*"68% sequence identity of designable residues"*). The permutant is a separate
  construct, `d6.4cp`, and the truncation series is on it.
- **The preprint names the same mutant twice over.** The body text and Fig. 4A caption
  say `Met93→Glu93` / `d6.4M93E`; the Fig. 4B/4C captions and the kinetics methods say
  `d6.4M56E`. Which index is right cannot be settled from the accessible text. This is
  exactly why the tool **finds** the position from geometry instead of taking a number.

## What it measures

Given `segment` (the lid), `base` (what it rests on) and optionally `ligand`:

| per rung of the series | |
|---|---|
| `buried_area` | `A(segment) + A(base) − A(both)`, Shrake-Rupley, 1.4 Å probe, 92 points per atom, heavy atoms only. The area lost on **both** sides; `buried_area_per_side` is half of it. |
| `buried_area_apolar` / `_polar` | the same difference split by element (C, S, Se apolar). |
| `contacts_within_cutoff` | heavy-atom pairs within `cutoff` (4.5 Å). |
| `buried_hydrophobics` | apolar side chains the base buries past `min_buried_side_chain` (20 Å²). |
| `fraction_of_untruncated` | that rung's buried area over rung 0's. **This column is the dial.** |

Plus `softening_candidates`: apolar side chains ranked by how much of each the base
buries, away from the ligand — where a hydrophobic-to-polar substitution would take the
most grease out. The substitution is **located, not modelled**.

Three conventions that change the number and are echoed back in `convention`:

- **The ligand, the ions and the waters take no part in the surface.** The area is the
  *apo* lid-base interface — the interaction the paper weakened. With the drug in, a lid
  that touches its base only through the ligand would read as stuck to it.
- **A truncation deletes atoms.** Nothing relaxes, no side chain is re-placed, and the
  residues that remain keep the file's own coordinates. This is what `web/src/core/sasa.js`
  was built for (fixed coordinates, varying membership) and it is why a rung costs two
  surface evaluations instead of a prediction.
- **Residues within `skip_adjacent` (1) of the cut are dropped from the base entirely.**
  A lid cut out of one chain is joined to its base by a peptide bond, and that bond
  buries area that is the chain continuing. Dropped rather than merely uncounted: absent,
  they occlude nothing in either term and cancel out of the difference exactly.

A rung that would cut into residues within `ligand_shell` (4.5 Å) of the ligand is
**refused by row**, naming them, because that is a different binding site rather than a
looser lid. `allow_cut_into_ligand_shell: true` measures it anyway; the right answer is
usually to move the terminus, as the paper did.

## What was measured, and on what

`node /private/tmp/.../proto/validate.mjs` (scratchpad, not in the repo; the recipe is
the selections below). 1UBQ and 1CLL are `tools/fixtures/`; 4AKE, 1AKE and 9NZE were
fetched from `files.rcsb.org` into a scratchpad.

**1. Adenylate kinase, open against closed — a textbook pair.** 1AKE is closed with the
bisubstrate analogue AP5A; 4AKE is open and apo. The LID (118-167) packs on the
NMP-binding domain (30-59) only in the closed form:

| | LID vs NMP domain (30-59) | LID vs CORE (1-29, 60-117, 168-214) |
|---|---|---|
| **1AKE closed** | **552.2 Å², 59 pairs** | 993.1 Å², 124 pairs |
| **4AKE open** | **0.0 Å², 0 pairs** | 773.6 Å², 118 pairs |

The dial reads the closed lid-to-NMP interface as an interface and the open one as
nothing at all, in the right direction, with the "these bury nothing of each other"
verdict rather than a small number. The LID stays on the CORE in both, which is also
correct — that is the hinge it turns about. **n = 1 pair.**

**2. Ubiquitin's C-terminal tail (60-76) against the body (1-59)** — a real series:

| residues off the C-terminus | 0 | 8 | 11 | 14 |
|---|---|---|---|---|
| buried area, Å² | 1961.2 | 1204.4 | 694.9 | 442.8 |
| fraction of rung 0 | 1.000 | 0.614 | 0.354 | 0.226 |
| contacts | 294 | 181 | 97 | 49 |
| buried apolar side chains | 6 | 2 | 1 | 1 |

Candidates, most buried first: LEU A69 (103.7 Å²), LEU A67 (94.5), ILE A61 (87.9),
VAL A70 (61.7), LEU A71 (43.3), LEU A73 (22.3).

**3. Calmodulin 1CLL, resi 1-75 against resi 82-146** — the extended dumbbell, whose two
lobes do not touch: **0.0 Å², 0 pairs**, and the reply says there is no interface here to
soften. A dial that reported one here would be measuring its own input. The 11- and
14-residue rungs are refused for cutting into A67/A68/A71, which coordinate the calcium.

**4. 9NZE, exatecan-bound EPIC — the preprint's own parent scaffold** (*"Our design
process started with the 4-helix bundle, EPIC (pdb 9NZE)"*). Not a lidded design; EPIC has
no lid. But it is the real ligand (PDB chemical component `A1B7L`, exatecan) in the real
pocket, so the keep-away check runs on what it was written for. Last helix (112-148)
against the bundle (1-105): 2290.5 Å² buried, 1905 of it apolar, 244 pairs, 11 buried
apolar side chains. Rung 8 measures at 0.647 of that; **rungs 11 and 14 are refused**,
because they cut into A138/A139 and A135, within 4.5 Å of exatecan — which is the problem
the paper solved by circular permutation, reproduced from coordinates.

Timing: 12-33 ms per call on these structures (184-253 residues, four rungs each).

## What is NOT validated

- **The dial has never been run on the paper's own designs, and cannot be yet.** The
  crystal structures are deposited but embargoed. Verified at RCSB on 27 Dec 2026:

  | | accession | status | `files.rcsb.org` |
  |---|---|---|---|
  | d5.11, exatecan-free | 37RS | `HPUB`, deposited 2026-08-02 | 404 |
  | d5.11, exatecan-bound | 37RT | `HPUB` | 404 |
  | **d6.9, exatecan-bound** | **37RU** | `HPUB` | 404 |
  | **d6.4, exatecan-bound** | **37RV** | `HPUB` | 404 |

  So the test that would matter — does the proxy rank d6.9's lid-binder interface looser
  than d6.4's, as their on-rates (54,000 vs 1,300 M⁻¹s⁻¹) say it should? — **has not been
  run, and n = 0 on it.** There is also no deposited apo structure of either design, and
  none of the M93E mutant. AF3 predictions for all 24 designs are said to be at
  Zenodo 10.5281/zenodo.21780330; that was not fetched and is unverified.
- **No correlation with anything measured.** Four structures where the right answer is
  known by inspection is a direction check, not a calibration. There is no number here
  that maps a buried area onto a rate, an energy or a population, and none should be
  invented.
- **One conformation.** The tool does not show the segment is mobile and does not touch
  the open state. For that: `strip_ligand`, predict the apo sequence, and
  `compare_states` or `ensemble_check`.
- **Nothing relaxes.** A real truncation lets the rest of the lid move, and a shortened
  helix may simply unfold — which would read here as a smaller interface.
- **A substitution is not modelled.** `softening_candidates` says where the grease is, not
  what a polar residue there would cost. `mutate_residue` with `scan` is the next free
  step and it is a rigid-fit check, not a stability one.
- **Bare backbones read far looser.** Every engine here returns poly-glycine. Sequence
  first.

## Why a new tool rather than composing the ones there were

`measure_interface` gives contacts and closest approach but **no buried surface area**;
`crop_structure` crops by radius around a site, not "k residues off this segment's end",
and would not check the cut against the ligand; `mutate_residue` `scan` ranks by rigid
fit, not by how much apolar area the interface buries. Composing them would be roughly
four calls per rung over ~25 candidates and would still not produce a single ranked
series or the keep-away refusal. One action does it in 12-33 ms.

## Where the code is

One action, `ACTIONS.soften_interface` in `web/src/agent/core.js`, which both agents call:
the page through `geometryTool('soften_interface', ...)` in `web/src/agent/tools.js`, the
server through `headless.soften_interface` in `proteincad/headless.py` and the
`soften_interface` tool in `proteincad/agent_tools.py`. Every default, threshold and
refusal lives in the action, so there is one copy of each and the two agents cannot
answer differently. The long manual is `web/skills/tool-manuals-motion-reference`
(`TOOL: soften_interface`); the playbook is `web/skills/soften-a-lid-interface`.

Checks: `tools/check_agent.mjs`, sections `soften_interface: the tool both agents are
handed` and `soften_interface: the same request through both agents, and two known
answers` — which send one request through both and compare the replies key by key, hold
the four ground-truth numbers above, and compare four refusals word for word.
`tools/check_agent.py` runs it in the `plausible` loop. Mutation-tested three ways
(27 Dec 2026): swapping the signs in the buried-area difference fails three checks;
never refusing a cut into the ligand shell fails one; letting the page default
`skip_adjacent` while the server does not fails five, naming the divergent fields.

## Two budgets this moved

Both are ratchets with a comment where they are set. Flagged here because they are the
owner's numbers, not mine:

- `tools/check_agent.py`, the fixed per-turn prompt: **37,500 → 38,200 tokens**. It stood
  at 37,480 of 37,500 — twenty tokens, which no tool of any kind fits in. The whole long
  form was moved into `tool-manuals-motion-reference` first, as the rule there requires;
  what is left in the prompt is 660 characters of description plus twelve parameters,
  about 620 tokens.
- `tools/check_agent.py` and `tools/check_agent.mjs`, the playbook list in the prompt:
  **5,300 → 5,500 characters**. It stood at 5,275 with 23 playbooks listed;
  `soften-a-lid-interface` costs 208 characters, about 52 tokens.
