---
name: tool-manuals-design-reference
description: The long form of the tool descriptions for fold_design, predict_structure, score_site, dock_structures and site_competition, word for word as they stood on 19 Dec 2026, plus the fastdesign manual, which was written here and has never been in the prompt.
listed: false
uses_tools: [dock_structures, fastdesign, fold_design, predict_structure, score_site, site_competition]
evidence: ["proteincad/agent_tools.py as it stood on 19 Dec 2026 (moved here, not rewritten)", "docs/rosetta-fastdesign.md: the 18 timed FastDesign runs of 26 Dec 2026 that every number in the fastdesign manual comes from"]
---
TOOL: dock_structures

Fit proteins you already have into an assembly: RPXDock. A ring from one
protein (`C5`), a ring onto an axle (`AXLE_1_3_8`), an axle of n copies built into a
ring's hole (`PLUG_C3`), a dihedral (`D3_3`, `D32`), a cage (`T32`, `O32`, `I32`), a
sheet (`P6_32`), two proteins against each other (`ASYM`). Rigid bodies, and blind to
sequence: it finds arrangements whose residue pairs, as positions, are ones the PDB
has seen. `SCORE` searches nothing and scores an arrangement as it stands.

This is the tool for PUTTING PARTS TOGETHER. `find_placement` searches by shape and
is faster and cruder; `make_ring` copies about an axis without asking whether the
copies touch; RFdiffusion3's `rotor` designs a ring to fit an axle, where this fits a
ring you have.

`components` in the architecture's order: `{"file": "trimer.pdb"}` or
`{"job": 8, "design": 0}`. An oligomer must be the WHOLE oligomer -- `T32` wants all
three chains of the trimer, then both of the dimer -- because its axis is found from
its copies. Options on each: `chains` ("ABC"), `site` ("A10-40,A55", the only
residues that may be in the interface), `flip` (false keeps that end up).

CALL IT WITH `dry_run: true` FIRST. It is free and instant, and says which ring was
found in each component, or why none was. Then without it, `wait_for`, and:

1. `reading` is one sentence. `clashes` should be 0.
2. `score` is NOT an energy and no value of it means a design will assemble. It
   compares docks of the same parts, with the same table, and nothing else. When
   `next` is within 10% of it, several arrangements fit and saying so is the result.
3. The default table sees HELICES ONLY. `helix` near 0 on a component means the
   search had nothing to score, not that the protein cannot assemble.
4. To know what a score is worth, `SCORE` a known interface or dock a decoy.

Then `fold_design(job, design)`, which designs the new interface, holds the rest and
ties the copies. A dock is a shape until that has been done; never report one as a
design. `dock_guide` is the manual.

Free and local where RPXDock is installed. No GPU.

TOOL: fold_design

Take a backbone on to stage two: design a sequence for it with ProteinMPNN
-- or LigandMPNN, see `sequencer` -- and fold that sequence back to see whether
it returns to the shape asked for. This is where the numbers that say whether a
design worked come from -- rmsd_to_backbone and plddt. Under 2 A with pLDDT
above 80 is the usual bar.

Takes either a `job` and `design`, or any `file` in the workspace -- including
one you assembled yourself with make_ring or assemble_complex, which is the only
way an assembly you built gets a sequence. With a file, `chains` says which to
design and everything else is held fixed and seen: for a rotor on an axle,
design the ring and let the axle keep its own sequence.

`tie` makes every designed chain come back with the SAME sequence. A ring is N
copies of one subunit, so tie it -- untied, N copies get N different sequences,
which is not a homo-oligomer and cannot be expressed from one gene.

`tie_groups` is `tie` for an assembly of more than one protein: a list of chain
groups, each of which comes back with one shared sequence, independent of the
others. A C8 axle threaded through a C4 rotor is TWO proteins -- pass
`[["A","B","C","D","E","F","G","H"], ["I","J","K","L"]]` and you get two
sequences, one per component, each a proper homo-oligomer. `tie` alone would
demand a single sequence for all twelve chains, which is a different molecule
from the one you designed, and no tie at all returns twelve different ones.
Use this whenever you are sequencing an assembly rather than a single part.

`membrane` takes the reply from the `membrane` tool and designs for the
bilayer: residues in the hydrophobic core are pushed toward the aliphatics and
hard away from buried charge, and the headgroup bands toward tryptophan and
tyrosine. Without it a transmembrane rotor is designed as though it were
soluble, which is the single commonest way an ion-driven motor comes out
unable to sit in a membrane at all.

`states` designs ONE sequence for the same backbone in SEVERAL conformations,
instead of `file`. A motor needs two shapes: an ion-driven rotor has a
protonated state and a deprotonated one with different preferred angles, and
the sequence has to be the same in both because it is one protein. Designing
against either shape alone gives a sequence that is optimal for that one and
arbitrary in the other. Pass `[{"file": ..., "chains": [...]}, ...]` -- the
chains are tied position by position in the order given, so corresponding
chains must be listed in the same order and be the same length. Two states are
the usual case and not a limit: three or more tie the same way.

Each state takes a `weight`, default 1, and THIS is what makes a switch. The
tied decoding sums the states' logits before it picks a residue, and the weight
is that state's coefficient in that sum. All-positive weights ask for a sequence
that suits every state at once -- COMPATIBILITY, which is not a switch and is
the thing most often mistaken for one. A NEGATIVE weight asks the sequence to
disfavour that conformation, and the magnitude is how much. For a hinge that
should sit closed, pass the closed state at 1 and the open state at something
negative:
`states=[{"file": closed, "weight": 1}, {"file": open, "weight": -0.5}]`.
A weight as negative as the positive one asks a sequence to fit one state and
actively break the other, which for two similar states is near a contradiction.
Measured on a 40-degree calmodulin hinge, 30 Nov 2026, as the weight on the
second state went +1, 0, -0.5, -1: the sequence's margin between the two states
rose 0.0060, 0.0146, 0.0601, 0.0906, so the weight does act and its sign is not
inverted -- but its own design score went 0.938, 0.971, 1.184, 3.545, and only
-1 beat its shuffled control, by +0.0613 against 0.0559 of noise. At -0.5 the
design showed no preference that shuffling its own residues did not show.
So the useful range is narrow and the cost is steep: read `preference` on each
design, never the weight, to say whether a sequence prefers a state.
`weights` and `weights_by_state` come back in the reply, so report what was
asked for rather than what was meant.

Weights need `sequencer: proteinmpnn`. LigandMPNN runs here through Foundry's
sampler, which ties chains by name and takes no per-chain coefficient, so a
weighted job naming it is refused rather than quietly returning a compatibility
sequence. That is a real cost for an ion site, which LigandMPNN is otherwise the
right model for: the way round it is an unweighted LigandMPNN pass to see the
ion and a weighted ProteinMPNN pass for the preference, read together.

Every design of a multi-state job carries `preference`, which is the
measurement the weight does not make for itself. It scores that design against
each state ON ITS OWN FILE -- so it is the one number here the states sharing a
file cannot distort -- and reports `states` (one score each), `prefers` (the
state the sequence actually suits, lowest score winning), `margin` (how far
clear of the next), `control` (the same margin for several shuffles of the same
sequence, mean and spread) and `realized` = margin - control margin, with a
`verdict` in words.

Read `realized`, not `margin`. The control holds composition fixed and destroys
the arrangement, so a margin the control reproduces belongs to the two
backbones -- one conformation is simply easier to write any sequence for -- and
not to the design. `verdict` says `within noise` when `realized` does not clear
the control's scatter plus the decoding-order spread, and that is the common
case: say so rather than quoting the margin.

The number is a mean negative log likelihood per residue, lower better. It is
NOT a free energy, not an affinity and not a fold check, and it comes from the
same model family that chose the sequence -- a model preferring its own output
is the weakest evidence there is, which is why the control is beside it. For a
LigandMPNN design it carries a `caveat`: the scorer is ProteinMPNN, which
cannot see the ion, so the number is backbone preference only.

`tie_groups` entries take the same weights, in the object form
`{"chains": [...], "weights": [...]}` -- one per chain, in the chains' order,
for designing against an alternative packing of an assembly.

`sequencer` chooses the model that picks the amino acids. ProteinMPNN is given
a backbone and nothing else, so a pocket built around a haem, an ion or a strand
of DNA is sequenced as though it were empty. `ligandmpnn` sees the ligands, metal
ions and nucleic acid in the file and chooses the residues around them with them
in view: name it for anything RFdiffusionAA or RFdiffusion3 built around a
ligand, for an ion site, and for a protein that binds DNA. `auto` (the default)
is LigandMPNN where the structure has something for it to see and the machine
has it, and ProteinMPNN otherwise -- `source` on every design says which ran, and
`sequencer_note` says so when it was not the one the structure called for. With
nothing bound LigandMPNN is not better, only different: it is a smaller
neighbourhood, and `auto` does not choose it then.

`noise` is the coordinate noise, in angstroms, that the LigandMPNN checkpoint was
trained with: 0.05, 0.1 (the default), 0.2 or 0.3. A low one follows the exact
backbone it is given; a high one tolerates a backbone that is not exact, which is
what a diffusion model draws. `side_chain_context` lets it see the side chains of
every residue that is held and not only their backbone -- use it when `hold`
names an active site. Both are LigandMPNN's own, and naming ProteinMPNN with
either is refused.

Read `mpnn_confidence` and `ligand_confidence` as the model's own confidence in
the sequence it chose, from 0 to 1, the second over the residues at the ligand.
They are not a fold check and not an affinity, and one number does not compare
across the two models. `ligand_bound_residues` counts residues bonded to a ligand
-- a histidine on a haem iron -- which LigandMPNN takes as part of the ligand and
so keeps as they were. `hold` residues are kept, with ONE rule for ties: a
residue held in only some of the chains of a tie group would be redesigned, with
nothing to say so, so that is refused -- hold the same positions in every chain
of the tie, or none.

The `ligandmpnn` runner is LigandMPNN on this machine, free, and it chooses
sequences and does NOT fold them: every design comes back `folded: false` with
the reason. When nothing here can fold, `fold_design` over a ligand design goes
there; the check that the sequence returns to its backbone is then a second job
on a runner with a GPU.

`score_site` runs stage three on each design as it is made, instead of
afterwards: PLACER rebuilds the side chains at the site and the spread comes
back as `site_prmsd` on the same design as the fold's own numbers, so the two
can be read together and ranked together. Use it whenever the point of the
design is a site -- a pocket, an active site, a residue that is meant to do
something -- because the fold check says nothing whatsoever about side chains,
and a designed pocket otherwise passes stage two with no number on it at all.
The site is the hotspots this design was aimed at unless `score_residue` or
`score_ligand` names another one. Read `site_prmsd` the way `score_site` says
to read prmsd: under 2.0 trustworthy, up to 4.0 with plddt over 0.8
acceptable, above that the model is saying it does not know. It is part of this
job, so it needs no second approval and costs no second queue slot. Costs
GPU.

TOOL: predict_structure

Predict the structure of a complex with Boltz-1: protein, DNA, RNA and
small molecules together, with a confidence for every interface.

This is the only tool that says anything about whether two things BIND. A fold
check says a sequence returns to its own shape; `score_site` says whether a site
is determined. Neither has seen the interface. Use this on the design you would
keep, after it has a sequence, before you report it.

Three ways to say what:

`job` and `design` -- a design this deployment made, predicted WITH the target it
was designed against. The usual one. Works on a `fold` job's design, and on an
RFdiffusion3 or ESM3 design, which carry a sequence.

`file` -- any structure in the workspace. Its sequences are read off it and the
answer is compared with it. `chains` picks some of them; `binder` says which are
the binder, so the interface numbers are about that side.

`entities` -- chains you type, with or without a file: `{"type": "protein",
"sequence": "..."}`, `dna`, `rna`, or `{"type": "ligand", "ccd": "ATP"}` or
`"smiles"`. `copies` makes a homo-oligomer. With a `file` they are added to it,
which is how to ask what a ligand does in a pocket.

HOW TO READ IT. Each design's `reading` is the verdict and says which number it
is. In order:
1. `target_rmsd` over 4: the target itself was not reproduced, so nothing about
   the interface is evidence, for or against. Report it as NO EVIDENCE, not as a
   failed design.
2. `binder_iptm` (or `iptm`): 0.8 and over confident, under 0.6 probably not, and
   between them not evidence either way -- say "grey zone", do not round up.
3. `ipae` under 10 is the usual bar, and `pose_rmsd` is how far the binder landed
   from where it was designed to be. Confident and 12 A away means it binds
   somewhere else.
NONE OF THESE IS AN AFFINITY. ipTM does not rank how tightly things bind.

NO ALIGNMENT unless you give one. A designed protein has no relatives, so that is
right for it. A natural target predicted from its sequence alone is often wrong,
which is what check 1 catches; `msa` takes `{"A": "file.a3m"}`, a workspace file
whose first sequence is that chain's. This tool cannot fetch one.

`pocket` lists residues a chain should sit against (`A45,A48`). One pocket for one
chain, within 6 A: that is the model's limit. It also has no templates, no contact
constraints and no affinity head. A pocket is an instruction, so a prediction that
obeys one is not evidence that the pocket is right.

Refused on a bare backbone, which would be a prediction of polyglycine. Costs
GPU.

TOOL: score_site

Stage three: is the site actually a site? Runs PLACER over a
neighbourhood of a structure many times and reports what the ensemble did.

This is the only thing here that says anything about a SIDE CHAIN. The fold
check says the sequence folds to the backbone it was designed for -- it says
nothing about whether the hole in the middle of it holds anything. Two
questions this answers and nothing else does:

`residue` -- the `pocket` protocol. Name a residue, as `chain-number` (`A-149`),
and the side chains around it are rebuilt fifty times over. The spread is the
answer: a designed pocket whose rotamers come back fifty different ways is not a
pocket. Needs no ligand, so it works on any design that has a sequence.

`ligand` -- the `ligand` protocol. Name a ligand that is ALREADY in the
structure, as `HEM` or `B-HEM-500`, and its pose is re-predicted with everything
else held fixed. Says whether the pose is determined by the pocket or merely
drawn in it.

PLACER CANNOT DOCK A NEW MOLECULE. There is no SMILES input and no way to hand
it a ligand that is not already in the coordinates. If the pocket is empty, use
`residue` and score the side chains instead.

How to read the answer, which is in the reply as `thresholds`: `prmsd` is the
model's own predicted deviation in angstroms and is the one to use. Under 2.0 is
trustworthy. Up to 4.0 is acceptable IF `plddt` and `plddt_pde` are above 0.8.
Above 4.0 the model is telling you it does not know -- report that as the
finding, not as a failure of the tool. `confident` is the share of the ensemble
that came in under 2.0, which is the figure to quote for a site.

REFUSED ON A BARE BACKBONE, with that reason. PLACER predicts side chains and a
backbone is all glycine, so it would return a confident number about nothing.
Run `fold_design` first, then score the design it produced.

Free when this deployment has the local `placer` runner -- PLACER's weights are
61 MB and it runs on a CPU, so it is the one real model here that costs nothing.
Costs GPU otherwise.

TOOL: site_competition

Does the key actually throw the latch off? The check for a LOCKR-style
switch, and for anything else where two things compete for one site.

Give the caged state -- `file`, with `core` and `latch` as selections -- and the
key-bound state as `open_file` with `key`. Selections, not chain ids: a latch is
usually a stretch of the same chain as the core it is caged against, which is
why `measure_interface` and `normal_modes` now take selections too.

**What this settles.** `groove_overlap` is the decisive one: how much of the
core surface the latch sits on the key also touches. If the key binds a
different face there is no competition and the switch cannot work by this
mechanism, whatever either interface looks like on its own -- and that is
knowable before anything is expressed or any GPU is spent. Under about 0.3 is a
redesign of the key, not a tuning problem.

**What it only suggests.** `contact_ratio`, which of the two makes more
contacts. Buried contact tracks affinity across similar interfaces and does not
decide it. Read it as a direction, never as an ordering.

**What it does not compute, and you must not imply it did.** The binding free
energies the design actually turns on. There is no energy function in this
build unless PyRosetta is installed locally. And even with one the comparison
is not simply ΔΔG against ΔΔG: the latch is *tethered* to the core by a loop and
the key is free in solution, so the latch competes at a high effective
concentration that the key has to beat on top of any affinity difference. That
term is a property of the linker, it is not in the coordinates, and ignoring it
flatters the design. The reply says all of this in `not_computed`; carry it into
anything you report.

It also returns `motion`: what it costs to lift the latch straight off in the
elastic network, and how much of that motion the softest modes account for. A
latch the model cannot move is not a latch however good the interface is.

Run it on bare backbones with `cutoff: 8`. Two helices pack with their axes
about 10 angstroms apart, so with no side chains on them the closest Cα pair is
5 to 6 angstroms and the default 4.5 sees nothing at all.

TOOL: fastdesign

PyRosetta's FastDesign: FastRelax with a design-enabled packer, so each cycle is
four rounds of rotamer packing and gradient minimisation over ref2015 in which
the packer may change which amino acid sits at a position. CPU only -- there is
no GPU path and none is wanted, because ref2015 is a pairwise energy and the
packer is simulated annealing over rotamers. It is the one energy function in
this build, and it is only here: PyRosetta is a 1.5 GB compiled extension, so a
browser cannot reach it and nothing hosted runs it. `docs/rosetta-fastdesign.md`
is the measured record behind every number below.

THE THREE SETS, and they are not interchangeable.
`designable` may change identity. `repack_only` keeps identity and re-places the
side chain; everything you do not name is already this, which is deliberate --
the alternative, designing whatever was unnamed, is how a protocol quietly
rewrites a binding site somebody meant to keep. `held` is prevented from
repacking and its backbone and chi are frozen in the movemap: measured,
`fixed_max_chi_change` is 0.0 degrees in every run with a held set. That is NOT
a promise about coordinates. Rosetta builds coordinates along the fold tree, so
a held residue downstream of a backbone the minimiser moved ends up somewhere
else in space with its torsions untouched.

`coordinate_constrain` is the one that holds POSITION: a harmonic spring from
each CA to where it started, through Rosetta's own CoordinateConstraintGenerator.
Measured on ubiquitin, 16 designable positions, backbone free, CA RMSD of
residues 1-60: 2.494 A unconstrained, 0.135 A constrained. Constrained runs were
also faster (60 s against 87 s) because the minimiser wanders less. Rosetta's own
FastDesign script ramps the constraint weight 1.0, 0.5, 0.0, 0.0 across each
cycle, so the final full-fa_rep repack -- the one that decides the coordinates
you get back -- would run unconstrained; this tool uses a copy with every
coord_cst_weight at 1.0 instead, and `relax_script` in the reply says which ran.
The scores are measured with a second, clean score function, so the constraint
penalty is not hiding inside them.

WHAT THE TIME DEPENDS ON. Where the positions are, more than how many: six
surface positions on ubiquitin cost 28 s and the same six plus four buried core
positions cost 190, 198 and 200 s, because -ex1 -ex2 build their extra rotamers
only above Rosetta's extrachi_cutoff of 18 neighbours. The size of the protein
barely matters at a fixed designable count (1CLL at 144 residues took 33 s for 8
positions where ubiquitin's 76 took 42). Cycles cost 2n-1, not n. Backbone
minimisation is about half the cost. The same run twice differed by 1.23x, so no
digit after the first means anything.

HONEST LIMITS. Three deposited crystal structures on one laptop, one day: no
designed structure, no predicted structure and no complex has been through it.
Cysteine is allowed, because Rosetta's default is the canonical 20 and a silently
different default is worse than a documented one. Waters always go. The licence
is non-commercial (`docs/noncommercial.md`). Nothing from it has been through
Boltz, MolProbity or an experiment, and `score_delta` is the only number it
produces.
