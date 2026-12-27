---
name: prodit-reference
description: The ProDiT engine in full: its three protocols, GO-term conditioning, why its output cannot go to a sequence designer, and everything about it that is unrun.
listed: false
uses_tools: [design_catalogue, build_spec, submit_design, job_status, fold_design, predict_structure, gpu_status, load_skill]
evidence: ["bjing2016/ProDiT at commit 2de7036, read 26 Dec 2026 (source, not a run)", "Jing, Sappington et al., Nature Machine Intelligence 2026", "docs/prodit.md"]
---
PRODIT HAS NEVER BEEN RUN HERE

Not on a Mac, not on a card, not on the hosted worker. The model is not
installed and the checkpoints are not downloaded. Everything below was read out
of upstream's source. Say so in any answer that reports a ProDiT design: the
first run is the measurement, and nothing in this build has one.

WHAT IT IS

One transformer over two diffusions: the amino acids discrete, the coordinates
continuous, denoised together. So it writes a sequence AND a shape, and there is
no separate sequence step after it -- ProDiT is stage one and stage two at once.
It is the only engine here that can be aimed at a MOLECULAR FUNCTION, as a Gene
Ontology term, instead of at a geometry.

It conditions on NOTHING IN THE SCENE. No target, no hotspots, no ligand, no
picked residues. If the goal names a thing to design against -- a protein
surface, a cofactor, an ion, DNA -- this is the wrong engine and
`choose-the-engine` says which is right. Picked residues are not refused; they
are ignored, and `build_spec` says so.

THE ONE THING THAT CHANGES WHAT YOU DO NEXT

The structure is a C-ALPHA TRACE: one atom a residue, no N, no C, no O, no side
chain (`data.all_atom` is false in every config upstream ship). ProteinMPNN and
LigandMPNN build each residue's neighbourhood from N, CA, C and O, and
LigandMPNN DROPS a residue missing any of them silently, reporting a confidence
for whatever is left. So:

- `fold_design` on a ProDiT design is REFUSED, by the file, before anything is
  spent. Do not look for a way round it. There is no backbone to sequence.
- What follows a ProDiT design is a fold or a prediction OF THE SEQUENCE IT
  WROTE: `predict_structure` with `metrics.sequence`, or a fold of that sequence.
  That is the independent check, and it is the same independent check every
  other engine's design gets.
- Never report a ProDiT trace as a model of a protein. Report it as a C-alpha
  trace plus a designed sequence, and report what the fold of that sequence
  said.

THE THREE PROTOCOLS

`codesign` -- a new protein of a given length from nothing, sequence and shape.
This is the one that stands where RFdiffusion3's `monomer` stands. 321M
checkpoint.

`function` -- the same, conditioned on one or more GO molecular-function terms
(`GO:0004089`). 576M checkpoint. Each term gets `numDesigns` designs of its OWN,
so two terms and four designs is eight designs: read `designs_expected` in
`build_spec`'s reply before you count. A term outside the checkpoint's
vocabulary is refused BY NAME and never substituted for a nearby one -- a design
for the wrong function scores exactly like a design for the right one. Upstream
report generations predicted functional for 463 of the 915 terms they tried;
that is a PREDICTOR's opinion in their paper, not an assay and not a measurement
here, so never quote it as what a design will do.

`multistate` -- REFUSED. Upstream's protocol needs the starting protein as a
`.npz` in their own packing plus a `.npy` mask, and ships two examples and no
program that makes either from a PDB. For two states of one protein use the
route that is built: RFdiffusion3 for the backbones, then the two-state
sequence playbook. Do not try to assemble the npz.

THE SETTINGS, ALL UNDER `run`

`length` is ONE EXACT NUMBER, not a range: a length range is read as its top end
and `build_spec` says which number was used. Up to 512; above that the job is
refused, because the attention is quadratic in the length and no card here has
run this at all.

`steps` defaults to the protocol's own: one per residue for `codesign`, 600 for
`function`. Both are upstream's numbers for upstream's configs.

`skew` says which modality resolves first -- 0 together, 1.0 structure ahead of
sequence. `structTemp`, `seqTempStart`, `seqTempEnd` are the two temperatures;
the sequence one is a ramp. `guidance` (function only) is how hard the term is
pushed; 3 is upstream's.

`seed` IS NOT A GUARANTEE HERE. Upstream's own entry point never calls
`seed_everything`. The seed is written into the config and recorded on every
design so the number exists, and whether it makes a run repeatable has not been
checked. Two runs of the same ProDiT job may differ -- which is not true of any
other engine in this build, so do not carry that assumption over.

WHAT COMES BACK, AND WHAT IT DOES NOT

Every design carries `sequence`, `length`, `backbone: "ca_only"`, the
checkpoint, the protocol, the steps, the seed, and `go_terms` where there were
any. A `mismatch` field appears when the trace and the sequence and the length
asked for do not agree, and a design carrying one is not a result.

There is NO self-consistency number, no scTM, no pLDDT and no designability
figure. Upstream compute all of those by shelling out to three other conda
environments (ESMFold, DeepFRI, Chai-1) which this project does not have, so
`run_metrics` is false and nothing is computed. Do not say a ProDiT design is
designable. Fold the sequence and report that.

COSTS AND REFUSALS WORTH KNOWING BEFORE SUBMITTING

- A ligand, in any form, is refused: the published checkpoints have no ligand
  head (`model.ligand` is false in every config upstream ship).
- There is no `prodit` runner unless somebody installed it, and it is never the
  default even then. Read `runners` in `design_catalogue`.
- The 576M checkpoint `function` needs is 8.6 GB, and the cheapest hosted
  machine has 16 GB of system RAM. Lightning loads a checkpoint to CPU memory
  first, so that protocol may not load there. Unmeasured, and worth saying
  before a card is paid for.
- Nothing is published for the hosted worker: a hosted ProDiT job will be
  refused by the machine, naming what has not been built.

LONG FORM: docs/prodit.md, which also has the licence position -- MIT code, and
weights with NO licence stated anywhere. If anybody asks whether a ProDiT design
may be used commercially, the answer is that the weights' terms are unstated,
not that they are permissive.
