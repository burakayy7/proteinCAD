---
name: metastable-lid-reference
description: The long form of metastable-lid: what the Chang & Polizzi preprint does and does not say, verifying a preorganised binder, attaching a lid at a terminus or mid-chain, designing and settling the closed state, measuring whether the lid is soft, dialling the interface, every gate with what it proves, and the gaps that remain.
uses_tools: [build_spec, design_catalogue, rfd3_guide, submit_design, inspect_site, score_site, other_states, conformational_shift, strip_ligand, crop_structure, merge_structures, link_lobes, measure_structure, measure_interface, soften_interface, segment_stability, normal_modes, compare_states, residue_geometry, fold_design, fastdesign, predict_structure, switch_evidence, ensemble_check, stereochemistry, mutate_residue, landscape_backends, relax_structure, structure_energy, record_note, read_record, load_skill]
evidence: ["Chang, J. and Polizzi, N. F., 'De novo design of small-molecule-induced conformational change', bioRxiv 10.64898/2026.08.03.742366, posted 4 Aug 2026, PREPRINT. Read IN PARTS: the first ~40,000 and last ~90,000 characters of the full text were read verbatim on 27 Dec 2026; the middle ~100,000 only as a model summary; the PDF, figures and supplementary notes were NOT read", "RCSB, checked 26-27 Dec 2026: 37RV (d6.4 + exatecan), 37RU (d6.9 + exatecan), 37RS/37RT (d5.11) are deposited HPUB, embargoed, 404 at files.rcsb.org -- nothing in this repository has been validated against the paper's own structures", "owner brief 2026-12-26, attributed to Polizzi's group: the 'rigid binder', 'marginally stable lid' and 'design only the closed state' sentences, all UNVERIFIED", "docs/lid-softening-dial.md: what soften_interface measures, on 1UBQ, 1CLL, 1AKE/4AKE and 9NZE, and what is unvalidated", "docs/rosetta-fastdesign.md and tools/check_rosetta_design.py: 18 timed FastDesign runs on 1UBQ, 1CRN, 1CLL, one laptop CPU, 26 Dec 2026", "tools/check_segment_stability.mjs, tools/check.mjs, web/src/core/opening.js: the COREX-style ensemble, its ubiquitin calibration, the adenylate kinase probe", "web/skills/place-and-assemble-parts-reference: link_lobes insert_after, its four refusals, the 4AKE round trip", "docs/status.md: ensemble_check NOT RUN; relax_structure and structure_energy server-only", "web/skills/ion-gated-hinge-two-state, two-state-sequence-design, reading-switch-evidence, real-design-contract"]
listed: false
---
# One-sided lid engineering: the long form

The reference behind `metastable-lid`. Read section 1 before citing anybody and
section 9 before promising a step this build cannot take. The per-tool manuals are
not repeated here: `fastdesign`, `segment-stability`, `soften-a-lid-interface` and
`place-and-assemble-parts-reference` hold them.

## 1. What the source says, what it does not, and how much of it was read

**Chang, J. and Polizzi, N. F., "De novo design of small-molecule-induced
conformational change", bioRxiv `10.64898/2026.08.03.742366`, 4 August 2026.** A
**PREPRINT**; no peer-reviewed version was found. Say "preprint" every time you
cite it.

**How much was read, 27 Dec 2026.** Of the full text, **the first ~40,000 and the
last ~90,000 characters were read verbatim; the middle ~100,000 were not** -- what
is known of those is a model summary of the page, second-hand. The PDF, the
figures and the supplementary notes were never opened. Everything below is
**VERIFIED** (read verbatim) or **[summary]** (unconfirmed). Correct this if you
read the PDF.

### VERIFIED, read verbatim

- **The strategy**: a preorganised binder made ligand-responsive by adding a lid
  that closes over the bound drug. The binder is
  **EPIC** (PDB `9NZE`), a four-helix bundle binding **exatecan**.
- **How the lid was built**: placement seeded by a **PDB motif search** (QBITS, CA
  RMSD < 1.2 A), the placed element **extended with RFdiffusion**, lid joined to
  binder by a **flexible (GGS)n linker, n = 4-7**.
- **How it was sequenced**: lid and interface residues designed with
  **LASErMPNN**; ~**60,000 sequences** ranked by **AlphaFold3 interface PAE of the
  exatecan-free AND the bound prediction**; **24 tested**.
- **The open state was not ignored**: *"The lid of the drug-free protein must open
  to allow for ligand entry, which necessitates negative design."* It was handled
  implicitly, *"by sampling many diverse sequences and selecting those predicted
  to satisfy a closed structure with drug and an open structure sans drug"*.
- **The balance to strike**: the lid must interact with nearby surface residues
  *"but not so strongly as to induce lid closure in the absence of drug"*.
- **What locks the closed state**: a lid-ligand salt bridge *"formed only when the
  ligand is present"* fixes the helical register; without it the lid is predicted
  dissociated or register-shifted.
- **The bench says the lid partly associates even without ligand**: a slow
  on-rate, a high drug-free anisotropy. "Open when the drug is absent" is not a
  clean two-state picture even in their hands.
- **Tuning, and why**: *"Destabilizing the lid-binder interface would shift the
  conformational equilibrium of drug-free d6.4 towards a more open form."* Two
  strategies, **hydrophobic-to-polar substitution** and **lid truncation**. One
  polar mutation (**Met93 -> Glu** in the text, **M56E** in some captions;
  unresolved) raised the on-rate
  **30-fold, to 37,000 /M/s, Kd 100 +- 10 pM**. Truncations of **0, 8, 11 or 14
  residues** from the C-terminus of the **circularly permuted d6.4cp**
  *"systematically tunes interface strength"*, the permutation chosen so the
  truncated terminus sits **away from the ligand**.

### [summary], UNCONFIRMED -- never repeat these as the paper's words

- Sequence design is said to have **averaged amino-acid probabilities between a
  closed ligand-bound model and a lid-open model**, weights **0.0 / 0.5 / 0.8 /
  1.0**.
- The lid-open model is said to have been made by **translating the lid helix
  20 A**; the Fig. S10 legend, as summarised, instead says *"the same structure
  with the lid removed"*. **Not reconciled**, and neither was read in the original.
- On-rates across the truncation series are said to rise **"monotonically"**
  (10,000 to 57,000 /M/s). `docs/lid-softening-dial.md` records it as a verbatim
  quote read on 26 Dec; the sentence sits in the middle, not re-read verbatim. Cite
  the doc, not yourself. Never *"linearly"*.

### NOT FOUND in anything that was read

- **"Marginally stable."** Not in the paper. It is a gloss in this repository's
  own docs and tool prose, and it names a free energy nothing here computes.
- **"Rigid binder."** The paper says *preorganized*. Rigidity is a property to
  test (section 2), not one to assert.
- **Any in-silico prediction of an on-rate or a Kd.** Every rate and affinity
  there is measured on a bench.
- **Any claim that generative models naturally over-pack buried hydrophobics.**
  Not their sentence. It holds for the one structure measured here -- 9NZE's last
  helix buries 1,905 of 2,290 A^2 as apolar -- but that is one deposit, not a
  property of a method.

### The owner's brief, and their constructs

The 26 December brief says to design *the closed state only* while *tuning the
interface so the open state remains accessible*, attributed to Polizzi's group.
**That attribution is wrong as stated.** Hold two things at once: **one-sided
design stays the default here, justified by COST** -- the binder exists and holds
the ligand already, so the closed state is one interface instead of two folds, and
this build cannot afford two -- and **never say Polizzi prescribes it**. A typed
second state is coherent as a design objective and worthless as a measurement,
which is what sank the 29 November calcium hinge (`docs/status.md`).

- **d6.9 is not a circular permutant of d6.4**: separate designs from one set,
  *"68% sequence identity of designable residues"*. The permutant is `d6.4cp`, and
  the truncation series is on it.
- **Their structures are embargoed**: 37RV, 37RU, 37RS and 37RT are deposited
  `HPUB` and 404 at `files.rcsb.org` (checked 26-27 Dec 2026). There is no apo
  structure of any design and none of the mutant. **Nothing here has been
  validated against their designs: n = 0.** AlphaFold3 predictions for all 24 are
  said to be at Zenodo 10.5281/zenodo.21780330; not fetched.
- **Never carry a residue number across**: 9NZE has **Ala, not Met, at 93**, and
  the paper disagrees with its own captions. Find the position in your own
  structure with `softening_candidates`.

## 2. Verify the binder is preorganised

A claim about the **apo** pocket: that it already sits in the bound geometry, so
binding costs no reorganisation. Three tests, weakest first.

1. **Is the pose determined at all?** `score_site` `ligand` on the binder alone,
   before any lid. `prmsd` under 2.0 is trustworthy, to 4.0 with high plddt
   readable.
2. **Do its own soft modes open the pocket?** `normal_modes` on the binder alone,
   `parts` naming the pocket-lining residues (`inspect_site` resolves them). If
   the lowest two or three modes move the pocket apart this is **a hinge, not a
   preorganised binder**: `load_skill` ion-gated-hinge-two-state.
3. **Is there a deposited apo structure?** `other_states`, then
   `conformational_shift`, which pairs by sequence and finds the rigid parts; read
   `paired.residues` first. A pocket the same in both is the only real evidence
   available here.

**The trap.** `strip_ligand` does **not** make an apo structure: deleting atoms
relaxes nothing, so what comes back is the holo pocket with a hole in it and every
measurement on it flatters the design. Use it as an input with no ligand, never as
evidence about the apo state. With no apo deposit, write "preorganisation untested".

## 3. Attach the lid: a terminus, or mid-chain over the pocket

`link_lobes` joins two lobes into one chain -- the first's LAST residue to the
second's FIRST, `attach` checked rather than chosen -- and `dry_run: true` plans it
free. **A lid over a pocket cannot hang off a terminus**, and `insert_after` is
the answer: a residue of the FIRST lobe, after which the body is cut and the lid
goes in with a **linker at each end** (`attach` is then refused; `length` is one
number or `[n1, n2]`; two `junctions` replace `gap`).

**Four refusals the end-to-end mode has no use for**, each a design decision
rather than an obstacle: a cut inside ONE helix or strand
(`allow_cut_in_structure: true` does it anyway, which is a thing to say out loud);
**the reach, at each junction separately**; **the clash** of lid against held body
(`segment_fit`); and **the site** -- a junction within 4.5 A of a ligand or ion,
whose neighbours are about to be built by a model that holds no ligand.

**The hole.** The held body may have exactly ONE gap in its numbering, at the
insertion point. `crop_structure` cannot make it, because a crop keeps everything
between the ends of a span: a body in two pieces is **two crops put back together
with `merge_structures` and `as_chain`**.

**The linker is arithmetic, and unbuilt.** n residues span at most
(n + 1) x 3.8 A; a shorter `length` is refused with those numbers; left out it spans
at most 80% of its reach -- geometry, not a measured optimum. Until the GPU
job runs there is no linker, and what comes back is a backbone: not shown to fold,
and not shown to hold the lid where you put it. Keep the lid to a helix or hairpin;
longer than the binder is a second domain. `measure_interface`, ligand
against protein, says which face is still uncovered -- on a bare backbone pass
`cutoff: 8`, or the default finds nothing and that reads like a broken query.

Everything else, and the 4AKE round trip that checks it: playbook
`place-and-assemble-parts`, long form `place-and-assemble-parts-reference`.

## 4. Design the CLOSED state

RFdiffusion3, because the ligand's atoms must be in the denoising and the
conditions written per atom, and no other engine here sees a small molecule that
way (`load_skill` choose-the-engine).
`enzyme` or `motif`, the ligand as the ligand, 200 steps for anything you will
report. **Never mode `ligand`**: it keeps none of the protein, so no condition can
name a residue -- and the binder is the whole point. **Hold the entire binder**;
the only free residues are the lid and its linkers. `design_catalogue` has the
settings, one not in it does not exist, and `build_spec` first, quoting
`model_input.document`. Read and report `insertion_rmsd` (**above 1 A the binder
was rebuilt and the preorganisation you started from is gone, however good the
design looks**), `chainbreaks` and `backbone_clashes`.

## 5. Sequence the lid, then settle it

**Sequence.** `fold_design` with `hold` = every binder residue in the design
file's own numbering, `side_chain_context: true` so the sequencer sees those side
chains and not merely their backbone, `sequencer: ligandmpnn` so it sees the
ligand (ProteinMPNN cannot). `hold` fixes **identity** on a backbone that **cannot
move**: nothing repacks, nothing minimises.

**Settle.** `fastdesign` -- PyRosetta's FastDesign over ref2015 on a CPU -- is the
one energy function in this build. The lid and its interface go in `designable`;
the preorganised binder goes in **both** `held` and `coordinate_constrain`,
because `held` freezes identity and torsions but **not coordinates** (Rosetta
builds coordinates along the fold tree). Measured on ubiquitin, CA RMSD of
residues 1-60: **2.494 A unconstrained, 0.135 A constrained**; read
`rmsd_constrained`, not your intention, and anything unnamed is repacked,
not designed.

**What its number is not.** The **score drop is the relax, not the design**:
ubiquitin lands between **-251 and -301 REU whether 3 positions are designed or
all 76**. Never report `score_delta` as design quality. ref2015 is not a free
energy, a Kd or a ddG; nothing in it predicts switching, because only the state
handed to it is designed; and the sequence is **unvalidated until
`predict_structure` folds it**. Read `findings`: **waters always go, and so does a
ligand Rosetta has no residue type for**, which redesigns a drug or metal site apo.
Over a **15-minute estimate** it stops for the person and needs `accept_long`;
where PyRosetta is absent it is refused by name with one install command (ask,
never stand anything in); in a browser it is **refused outright**; the licence is
non-commercial. Nothing from it has been through Boltz, MolProbity or an
experiment. Playbook `fastdesign`, manual `tool-manuals-design-reference`.

## 6. Is the lid soft? `segment_stability`

**dG_open per residue in kcal/mol**, from a COREX-style partial-unfolding ensemble
and a contact model: the cost of the structure round a residue opening while the
rest stays folded, which is what hydrogen-deuterium exchange reports. Free,
seconds. **Trust the ranking, not the value** -- the reply's `caveat` says so in
the computing file's own words, and belongs in any report quoting a number.

Call it with **no `segment` first** and read `soft_segments`: on adenylate kinase
that alone finds the mobile LID in both states. Then name the lid and read
`softest_unit_rank`, `in_soft_segments`, `below_plateau_by`, and only then
`attached`. **Below the plateau** is the model saying that part opens locally
rather than by global unfolding; **on** it is a core element, and a lid reading
that way is welded on -- change the interface, not the number. Name **every**
chain packed against the lid, because the folded state is built only from the
residues analysed.

**What it refuses, and why that matters.** Cropping the lid out and running it
alone is the obvious move and it is wrong: on 4AKE's LID 118-167 in its own file,
global_dG comes back **-14.7 with native_fraction 0.000**, the model saying it
does not hold the piece folded. **No lid stability is ever reported**, and a bare
poly-glycine backbone is refused too.

**What it is not** (`not_computed` repeats it): no folding free energy of the
segment, no open/closed population, no Kd, rate or barrier, and **no ligand term
at all** -- a closed lid gets no credit for burying its ligand. Never write
"closing stabilises the lid by N kcal/mol". **A miss means nothing**: it finds
adenylate kinase's LID and misses its NMP domain, which is also mobile, so a
segment that is not soft **has not been shown rigid**. Playbook
`segment-stability`, manual `tool-manuals-shift-reference`.

## 7. Tune the interface so the open state stays reachable

`soften_interface`, free and instant: how hard the lid is stuck to what it rests
on, as a **series of variants** rather than a number. `segment` is the lid, `base`
what it sits on, `ligand` what it closes over. Per rung: buried area, its apolar
share, the contacts, and how many apolar side chains the base buries;
ligands, ions and waters take no part in the surface, so what it reports is the
**apo** lid-base interface, the one a bound ligand would bridge.

**Reading it.** Rung 0 is the structure as it stands and the rest is read against
it (`fraction_of_untruncated`). Near-zero buried area means the two parts do not
touch in this conformation: stop. Two rungs with identical area mean the cut
ran past the end of the interface. A **truncation** is modelled by deleting atoms
-- nothing relaxes, and a short helix that would really unfold reads as a smaller
interface instead. A **substitution** is not modelled at all, only located:
`softening_candidates` says where the grease is, not what a polar residue there
would cost, and `mutate_residue` `scan` is a rigid-fit check only. A rung cutting
within `ligand_shell` of the ligand is refused by row; the fix is **not**
`allow_cut_into_ligand_shell` but to move the terminus, by circular permutation or
by cutting the other end, and re-run -- exactly what the paper did.

**Measured, and not.** 1AKE closed reads the LID-to-NMP interface at 552.2 A^2 and
4AKE open at 0.0; 9NZE's last helix buries 2,290 A^2 and its 11- and 14-residue
rungs are refused for cutting within 4.5 A of exatecan -- the problem the paper
solved by permutation, reproduced from coordinates. **Four structures whose answer
is known by inspection is a direction check, not a calibration**, and the test that
would matter -- does the proxy rank d6.9's interface looser than d6.4's, as their
on-rates (54,000 against 1,300 /M/s) say -- **has not been run: the structures are
embargoed, n = 0.** Playbook `soften-a-lid-interface`, detail
`docs/lid-softening-dial.md`.

## 8. The open state, and the gates

**Sampling the open state honestly.** `submit_design` mode `partial` on the
closed, ligand-free file, the noise stepped, several designs at each value. Keep
the member whose **binder still matches itself** (`compare_states`, `hold_still` =
the binder) and whose **lid has moved**: `moving_part.fit_rmsd` near zero means
the lid was carried, not changed. A lid you translated is a **typed** state, and
`fold_design` `states` accepts it only with a **negative weight** -- its only
legitimate use. Read `preference.realized` and `verdict`, never `margin`: measured
here, at -0.5 the preference was indistinguishable from shuffling and at -1 the
sequence stopped being protein-like. `load_skill` two-state-sequence-design.

| # | Gate | Call | A pass proves | It does not prove |
|---|---|---|---|---|
| 1 | Binder preorganised | `score_site` `ligand`, `normal_modes`, `conformational_shift` | the pocket is determined and does not need the lid | anything about the lid |
| 2 | Lid covers the ligand | `measure_interface`, lid against ligand | geometry: there is a lid | affinity or closure |
| 3 | Binder survived | `insertion_rmsd` 1 A or less | the motif was kept | that the lid works |
| 4 | Architecture | `measure_structure` `split`, `compare_states` | lid and binder are two parts | anything designed |
| 5 | Lid is the soft part | `segment_stability` with `segment` | one model ranks the lid as opening locally | a stability, population or rate; a miss proves nothing |
| 6 | Lid can move | `normal_modes`, `moving` = the lid as a SELECTION | the softest motions include lifting it (`open_cost`, `open_overlap`) | a barrier, rate or population |
| 7 | Interface ordered | `soften_interface`, then `mutate_residue` `scan` | an ORDER between variants of one design | an on-rate, Kd or ddG |
| 8 | Fold check | `fold_design` on the exact file handed over | the sequence folds to this backbone (`rmsd_to_backbone`, `plddt`) | anything about the interface or the ligand |
| 9 | Site survived closure | `score_site` `ligand` with the lid ON | the lid did not shove the ligand | affinity |
| 10 | Both states reached | `predict_structure` holo and apo, then `switch_evidence` | `sc_rmsd_switch`, the WORSE state, `selects_expected`, a decoy that fails | a switch, or any occupancy |
| 11 | Stereochemistry | `stereochemistry` on the PREDICTED closed state, `interface` = lid against binder | `side_chains` first; the polars buried BY THE CLOSURE | more than "passed this tool" |

**Gate 6**: the lid is a stretch of the binder's own chain, so name it with a
**selection** (`chain A and resi 120-150`), never a chain id. **Gate 10's decoy is
not optional**: the lid interface mutated out, the lid
scrambled at the same composition, or your predictions scored with the states
swapped. A screen never shown to reject anything is not a screen, and
`switch_evidence` says so when the control is left out. Lead with the worse state:
a campaign once called "pLDDT 87.6 with calcium against 71.4 without" encouraging
when the open state was 7.5 A out, and the answer was no. **Boltz-1 has no
templates**, so a miss on both states may mean the sequence is wrong or only that
nothing told the predictor what to aim at: say that rather than scoring it a
failure. `boltz2` takes `templates` and has not run here; never mix the two
models' numbers.

**What each number proves**: the table's last two columns. What is **absent
entirely**: Kd, kon, koff, residence time, the lid's folding stability, the
open/closed population, and any number comparable to the preprint's. Do not report
one, and do not infer one from two runs.

## 9. Tool gaps, and what to say instead

File these with `read_record` first, then `record_note` kind `gap`, as
`report-a-tool-gap` sets out, and repeat them under "Gaps" in the report.

1. **No lid-stability free energy and no open/closed population.**
   `segment_stability` gives a **ranking** and refuses to report a segment's own
   stability; `reading-switch-evidence` names the population as `not_computed`.
   Occupancy is a free energy with a ligand coupling term in it, and nothing here
   computes one. Hence the refusal of the word "metastable".
2. **No interface ddG for a lid mutation.** `fastdesign` gives one number and it
   is dominated by the relax; `soften_interface` gives a buried-area proxy.
   Neither scores what Met -> Glu at a position costs the closed state, so the
   paper's own lever is reproducible here only as a ranked list of positions.
3. **No sampled apo ensemble.** `ensemble_check` (BioEmu) is wired and has **NOT
   RUN** on any machine this deployment can start. Until it, or a prediction of
   the apo sequence, has run, the open state is an assumption.
4. **No energy function away from a CPU.** `fastdesign` is PyRosetta, 1.5 GB of
   compiled extension: CPU only, **refused in a browser**, non-commercial.
   `relax_structure` and `structure_energy` are OpenMM, server-only, not Rosetta
   and not a binding energy. `landscape_backends` says what exists.
5. **No validation against the source.** The paper's structures are embargoed, so
   nothing here has been run on a real lidded design of theirs, and the
   comparison that would calibrate the dial cannot be made (section 7).
6. **The loop itself is untested.** No design agent has run binder -> lid ->
   closed-state design -> settle -> dial -> gates end to end on a real design.
   Say "untested" rather than implying a track record.

**The caveat to record with every Rosetta number.** Rosetta and PyRosetta are free
for academic, non-profit and government use and need a paid licence from the
University of Washington for commercial use, fee-for-service included
(`docs/noncommercial.md`). A Rosetta score is not a Kd, an off-rate or a residence
time, and `fastdesign` turns none of section 8's gates into evidence of switching.
