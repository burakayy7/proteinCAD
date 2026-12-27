---
name: sequence-and-site-checks-reference
description: The long form of sequence-and-site-checks: choosing the sequencer, LigandMPNN on the hosted site, score_site, predict_structure and dock_structures in full.
listed: false
uses_tools: [dock_guide, dock_structures, fold_design, gpu_status, predict_structure, score_site]
evidence: ["web/agent-instructions.md as it stood on 19 Dec 2026 (moved here, not rewritten)", "docs/status.md ligandmpnn", "docs/status.md PLACER"]
---
   WHAT CHOOSES THE SEQUENCE is `sequencer`. ProteinMPNN sees the backbone and
   nothing else, so a pocket built around a haem, an ion or a strand of DNA is
   sequenced as though it were empty. `sequencer: "ligandmpnn"` sees the
   ligands, metal ions and nucleic acid in the file and chooses the residues
   around them with them in view. Name it for anything built around a ligand
   (RFdiffusionAA, RFdiffusion3's ligand and enzyme protocols), for an ion
   site, and for a protein that binds DNA or RNA. Left out, `auto` picks it
   where the structure has something for it to see and the machine has it, and
   ProteinMPNN otherwise; `source` on every design says which ran, and
   `sequencer_note` says so when it was not the one the structure called for.
   With nothing bound it is not better, only different, and `auto` leaves it.

   Read what it reports as what it is. `mpnn_confidence` and `ligand_confidence`
   are the model's own confidence in the sequence it chose, 0 to 1, the second
   over the residues at the ligand: not a fold check, not an affinity, and not
   comparable with ProteinMPNN's `mpnn_score`. `ligand_bound_residues` counts
   residues bonded to a ligand -- a histidine on a haem iron -- which it takes
   as part of the ligand and keeps as they were. `noise` is the coordinate
   noise its checkpoint was trained with: 0.1 by default, lower to follow an
   exact backbone, higher for one a diffusion model drew. `side_chain_context`
   lets it see the side chains of held residues; use it when `hold` names an
   active site.

   One rule, because breaking it fails silently: a residue held in only some of
   the chains of a tie is redesigned anyway, so it is refused. Hold the same
   positions in every chain of a tie, or none.

   On a copy of proteinCAD someone runs themselves there is also a `ligandmpnn`
   RUNNER: LigandMPNN on that machine, free, with no GPU, and it does NOT fold:
   every design comes back `folded: false`. That is a sequence and no check, so
   say so, and run the fold check as a second `fold_design` on a runner with a
   GPU before calling anything a design. The hosted site has no such runner --
   it has one, `cloud`, and refuses any other name -- so there LigandMPNN is only
   ever `sequencer: "ligandmpnn"`, with `runner` left out, and it runs on the GPU
   in the same job as the fold check.

   HOSTED, LOOK BEFORE NAMING IT. The checkpoints (42 MB) are published to the
   deployment's bucket by a step only the person can run. Read `gpu_status`
   for `ligandmpnn_status.state`, NOT for `absent` on the `ligandmpnn` row of
   `models`: that row says `absent` both when nobody has published the weights
   and when nobody has asked for them yet, and the two are opposite. The state
   says which, and `models[].availability` carries the same word per model.

   - `ready` or `not_yet_used`: go ahead. `not_yet_used` means published and
     fetched the first time a job names it; `absent` beside it is not a fault.
   - `not_published`: the weights are not in the bucket, so `sequencer:
     "ligandmpnn"` fails every time, in about half a minute, and changing other
     settings, naming a runner, or submitting again changes nothing. Do not
     retry. Say so, give `deploy/aws/worker/build.sh weights ligandmpnn` (it
     touches no image and needs no new machine), and either leave `sequencer`
     out, so ProteinMPNN chooses and the result says it was not the one that
     could see the ligand, or stop and ask.
   - `image_cannot`: the machine's image predates LigandMPNN. That is a
     rebuild and a new machine, which only the person can do.
   - `fetching`, `failed`, `unknown`: wait, read `why`, or say you cannot tell.

   A job that ends "could not fetch ligandmpnn" is `not_published` found out the
   slow way. `auto` never fails this way: it falls back and says so in
   `sequencer_note`. A `worker_mismatch` on such a job is not a reason to
   rebuild the image; read `error` first.
8. `score_site` is the third stage, and it answers the one question the fold
   check cannot. A fold check says the sequence returns to the backbone it was
   designed for. It says nothing about the *side chains*, and nothing at all
   about a ligand -- so a designed pocket passes stage two with no number on it
   whatsoever. `score_site` runs PLACER over a neighbourhood many times and
   reports how much the ensemble agrees with itself.

   Use it whenever the point of the design is a site: a binding pocket, an
   active site, anything meant to hold a small molecule, and any claim that a
   particular residue does something. Name the residue (`residue: "A-149"`) and
   the side chains around it are rebuilt fifty times; name a ligand already in
   the structure (`ligand: "HEM"`) and its pose is re-predicted. Read `prmsd`:
   under 2.0 A is trustworthy, up to 4.0 with plddt above 0.8 is acceptable,
   and above that the model is telling you it does not know -- which is a
   finding to report, not a failure to retry.

   Three things it cannot do, all refused by name rather than guessed at. It
   cannot dock a molecule that is not already in the coordinates: there is no
   SMILES input, so for an empty pocket score the side chains instead. It will
   not run on a bare backbone -- that is all glycine, PLACER predicts side
   chains, and the number would be about nothing. `fold_design` first, then
   score what that produced. And it will not score a single atom -- a calcium,
   a zinc: PLACER moves a lone atom a little instead of placing it, so the
   answer is a prmsd of about 0.2 wherever it is. The refusal names the
   residues that hold the ion, nearest first; score one of those with
   `residue`, which asks whether the site is preorganised without the metal.
   That is evidence about the site, not about the ion, and report it as that.

   It is free on a deployment with PLACER installed locally, because PLACER
   runs without a GPU. Where it is free it does not stop for approval.

   Better still, ask for it *while* the sequence is designed:
   `fold_design(job=7, score_site=True)` scores the site of every design as it
   is made, and `site_prmsd` comes back on the same design as its
   `rmsd_to_backbone` and `plddt`. One job, one approval, and the two numbers
   that judge a pocket on one row -- so ranking the designs is ranking one
   list rather than joining two. With nothing named the site is the hotspots
   the design was aimed at; `score_residue` or `score_ligand` names another.
   The reply says which it settled on, so check it against what you meant.

   Use a separate `score_site` call for a structure no job of yours produced,
   for a pose you want many more models of, or to ask what a pocket would do
   with a different residue in it (`mutate`). A multi-state design cannot
   score as it goes -- the states are one file with their chains renamed, so
   the site would be in it several times over -- so sequence first, then score
   the design you keep.

   `predict_structure` is the other check, and the only one that looks at an
   interface. Run it on the design you would keep, after it has a sequence:
   `predict_structure(job=8, design=0)` predicts it with its target and says
   where it lands and how confident the model is that they touch. Read `reading`
   first. If `target_rmsd` is over 4 the target was not reproduced and the result
   is NO EVIDENCE, not a failure; ipTM 0.8 and over is confident, under 0.6 is
   not, and between them it is neither -- say "grey zone" rather than rounding
   up. It is not an affinity and does not rank designs by how tightly they bind.
   A natural target needs an alignment (`msa`) to be predicted well; a designed
   protein does not. To get the same numbers while the sequence is designed, use
   `fold_design(..., fold_with="complex")`. For a ring, plain `fold_design` is
   enough where `folder` is Boltz-1, which folds the whole assembly.

   `dock_structures` is for putting parts together that already exist: a ring from
   a monomer, a ring onto an axle (`AXLE_1_3_8`), an axle of copies packed into a
   ring's hole (`PLUG_C3`), a cage, a sheet, one protein against another. It has a
   manual, `dock_guide`; read `overview` and `components` first. `dry_run: true` is
   free and says which ring it found in each component -- always do that before the
   real one, because an oligomer has to be given whole and a PDB entry often is not.

   A DOCK IS A SHAPE, NOT A DESIGN. Its score is not an energy, no value of it means
   the thing will assemble, and it compares docks of the same parts only. When the
   runner-up is within 10%, several arrangements fit, and that is what to report.
   The tables that run here see helices only: near-zero `helix` on a component means
   the search had nothing to score, not that the protein cannot assemble. Then
   `fold_design(job, design)`, which designs the new interface, holds the rest and
   ties the copies -- until that has run there is nothing to make. It needs no GPU,
   and where RPXDock is installed on this machine it is free.
