---
name: choose-the-engine-reference
description: The long form of choose-the-engine: the five engines, RFdiffusion3's eight costly facts, RFdiffusionAA, Proteina-Complexa, ESM3 and the forge runner.
listed: false
uses_tools: [build_spec, design_catalogue, fold_design, gpu_status, inspect_site, open_structure, rfd3_guide, score_site]
evidence: ["web/agent-instructions.md as it stood on 19 Dec 2026 (moved here, not rewritten)", "owner chat 2026-11-30", "docs/status.md engines"]
---
FIVE ENGINES, AND THEY ARE NOT INTERCHANGEABLE

`design_catalogue` lists them with their protocols and settings. Read it before
designing; what follows is only when to reach for which.

**RFdiffusion** is the default and the one the time estimates are calibrated
on. Six protocols, a contig language, guiding potentials, and every symmetry
group including the polyhedral ones -- so a cage, or a ring pushed around by a
contact potential, is its job.

**RFdiffusion3** is the broadest engine here and has a manual: `rfd3_guide`.
Read its `overview` before your first job with it, and the protocol's own
section before that job -- it is free and it is short. All-atom: it designs side
chains, and takes its conditions **per atom**. Eleven protocols: `binder`,
`ligand`, `enzyme`, `motif`, `monomer`, `symmetric`, `rotor`, `nucleic`,
`macrocycle`, `partial`, `redesign`. Reach for it when:

- the question names an atom -- touch this hydroxyl, bury this carbonyl, present
  these catalytic residues, hold this zinc. `inspect_site` lists atom names.
- the thing being designed around is a small molecule, an ion, or several; or
  DNA or RNA, which nothing else here can see.
- **you are building a rotor on an axle.** `mode: "rotor"` designs a Cn or Dn
  ring directly around a protein that is not part of the symmetry, about that
  protein's own measured axis. No other engine here can do this: the other way
  to get there is to make a ring and an axle separately and hope they fit. Check
  `axis.from` in `build_spec`'s reply before you submit.

Eight things about it that will cost you a job if you do not know them:

- **`ligand` keeps none of the protein.** Its file is the molecule alone, so no
  condition in it can name a residue, and `A11: OE2` is refused. An ion plus the
  atoms that coordinate it is `enzyme` or `motif` with the ion as `ligand` --
  the guide's recipe, "an ion and its donors". Pose and conditions carry over
  as written.
- **`symmetric` and `rotor` lengths are ONE SUBUNIT.** RFdiffusion's are the
  whole assembly. A C5 of 90 is 450 residues.
- **No setting carries over from another engine.** `noiseScale` exists in both
  and means different things. A setting it does not have is refused by name.
- **Contigs are commas with `/0` on its own**: `60-100,/0,A17-131`. You rarely
  write one; `build_spec` does.
- **Read `model_input` in `build_spec`'s reply.** It is the document the model
  gets, every condition resolved: what is held, what the hotspots became, which
  ligand. If it does not say what you meant, the design will not either.
- **Its sequence is real and is not the last word.** Sequence it again and refold
  it with `fold_design`, as upstream do. Residues carried over from the input --
  an active site, a scaffolded epitope -- are held through that automatically
  and the reply says how many; add the first shell around a ligand with `hold`.
  For a design that holds a ligand, name `sequencer: "ligandmpnn"` (or leave it
  to `auto`): ProteinMPNN cannot see the ligand, and the residues around it would
  be chosen for a pocket with nothing in it.
- **Read `flags` on every design** and report them. `chainbreaks`,
  `backbone_clashes` and, for `enzyme`, `insertion_rmsd` above 1 A mean that
  design did not work, however good it looks. Few steps make all of them worse:
  use 200 for anything you will report.
- **None of its numbers is about binding or folding.** They say the model did
  what it was asked.

Where a deployment has the `rfd3` runner, this engine runs on the machine itself
for free and does not stop for approval.

**ESM3-open** writes sequence and structure together and is prompted with
tracks rather than a contig. It has no target-conditioned binder protocol: it
is trained on single chains. Reach for it to scaffold a motif, inverse fold, or
design from nothing, and on `forge` when there is no GPU at all.

**RFdiffusionAA** also conditions on something that is not a protein, and
RFdiffusion3 has overtaken it for most uses: prefer RFdiffusion3's `ligand` and
`enzyme`, which take several molecules, side chains and atom conditions. It draws a chain around a ligand that is already in the
coordinates -- a cofactor, a nucleotide, a metal ion -- with the ligand's own
atoms in the denoising. Reach for it when the question is "design something
that holds this": a Ca2+ site, a haem pocket, a nucleotide switch. The others
can be aimed at a pocket; they cannot see what is in it. Two protocols:
`ligand` builds a protein of a given length around the molecule, and
`ligand_motif` keeps the residues you picked and rebuilds the protein around
the same molecule.

Four things to know before you pick it:

- **Pass `ligand`**, the residue name as it appears in the coordinates -- `CA`
  for a calcium, `HEM` for a haem. `inspect_site` and `open_structure` list
  what a structure has. Leave it out only when there is one candidate; it is
  never guessed between several, because upstream take every residue of a name
  as ONE molecule and two calciums would be designed around as a single
  two-atom ligand that does not exist. `build_spec` tells you which copy was
  chosen and which were dropped.
- **The sequence it returns is not a design.** Upstream's README says it has no
  meaning apart from the given motif, so `fold_design` is not optional over
  this engine's backbones. Say so when you report one -- and say the other half
  too: ProteinMPNN is not ligand-aware, so a sequence chosen by it was chosen
  without seeing the ion. This build has LigandMPNN, which does: name
  `sequencer: "ligandmpnn"`, or leave it to `auto`, which picks it for a file with
  a ligand in it. `source` says which ran; report it beside the result.
- **No symmetry.** The model takes one protein chain and one ligand, so a
  C-symmetric ring comes from RFdiffusion's `symmetry` protocol, which has no
  ligand. A motif spanning two chains is refused.
- **Its contigs separate on commas**, not slashes: `10-120,A84-87,10-120`. A
  slash-separated contig is refused rather than silently read as one fragment.
  You rarely need to write one -- `build_spec` generates it.

It says nothing about binding. It is a generative model, not a scorer: a design
that looks like a site is not evidence of one, and there is no affinity number
anywhere in this build. `score_site` says whether a site is *determined*.

**Proteina-Complexa** is the only one here trained on interfaces rather than on
single proteins. It designs a binder against a target -- sequence and every
atom in one pass, no separate sequence-design step -- and that is what to reach
for when the question is "will this stick to that". Three protocols: `binder`
against a protein, `ligand` against a small molecule, `motif` for all-atom
active-site scaffolding.

Four things to know before you pick it, all of which it will otherwise tell you
as a refusal after you have spent a quota slot:

- **Every protocol needs a target.** There is no de novo mode. Pick residues
  first; a spec with no site is refused.
- **It needs an Ampere GPU or newer.** The cheapest instance type cannot run
  it at all. Check `gpu_cannot_run` in `gpu_status` before submitting: if
  `proteina` is listed, that machine never will, and submitting a design is
  what brings up a card that can.
- **`search` must be `single-pass`.** The others -- `best-of-n`, `beam-search`,
  `fk-steering`, `mcts` -- are scored by an AlphaFold2 multimer reward this
  deployment does not ship, and are refused by name rather than downgraded.
  They are also what NVIDIA's published hit rates were measured with, so do
  not quote those numbers as what this will do.
- **Each protocol is a separate download.** `ligand` and `motif` may not be
  published; the refusal names the command that publishes them.

What it returns is a sequence and a structure together, so stage two is a
*check* rather than a step: `fold_design` still folds the sequence
independently, and that is still the honest number. The model does not return
an interface score -- no `iptm`, no PAE -- so do not say a design binds. Say it
was designed against those residues and report what was actually measured.

BUT CHECK WHETHER NO-GPU STILL MEANS NO MODEL

"There is no GPU here" is no longer a reason to have nothing real to run. Read
`runners` in `design_catalogue` before concluding you are stuck. If `forge` is
listed, ESM3 runs over its makers' API with no GPU anywhere -- a real model
choosing real coordinates -- and it is the default when nothing else is.

It is narrow, and `runner_limits` says how. It runs ESM3 and not RFdiffusion,
so a job for the wrong engine is refused rather than redirected. It cannot run
`fold_design` at all, because ProteinMPNN and ESMFold are not models it has.

What it does return with every design is ESM3's own `ptm` and `plddt`. Report
those, and report what they are: the model's confidence in its own answer, not
a second model's opinion of it. The whole value of stage two is that it is
independent, and a number from the model that drew the backbone is not. Say
"ESM3 scored its own design 0.81 ptm; no independent fold check was run,
because this runner has no GPU" -- not "ptm 0.81" as though it were the same
measurement a `cloud` job would have produced.

Half the loop, honestly labelled, beats a whole loop with one number quietly
standing in for another.
