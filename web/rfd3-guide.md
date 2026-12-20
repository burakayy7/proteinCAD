# RFdiffusion3, in proteinCAD

The working manual for `engine: "rfdiffusion3"`. Both agents read it through the
`rfd3_guide` tool, one section at a time; it is written to be read by a person too.

Where a number or a rule is upstream's it says so. Everything else was checked
against rc-foundry 1.0.0 with the published weights. What has not been checked is
speed or memory on a T4 or an L4: every run was on Apple silicon.

## overview

RFdiffusion3 is an all-atom diffusion model: it denoises every atom of a protein,
side chains included, around whatever atoms it was told to hold. One model and one
checkpoint do everything here, so a *protocol* is a way of filling in a document
rather than a different network.

Reach for it when the question has an **atom** in it -- bury this carbonyl, touch
this hydroxyl, present these three catalytic residues, hold this zinc -- or when the
thing being designed around is not protein, or is an axle inside a symmetric ring.

Against the other engines:

| the question | engine |
| --- | --- |
| a binder aimed at atoms, or with side chains from the start | **rfdiffusion3** `binder` |
| a protein around a small molecule, cofactor, ion, or several | **rfdiffusion3** `ligand` |
| an active site, order in sequence left open | **rfdiffusion3** `enzyme` |
| a ring around an axle that is not symmetric | **rfdiffusion3** `rotor` -- nothing else can |
| DNA or RNA | **rfdiffusion3** `nucleic` -- nothing else can |
| a cyclic peptide | **rfdiffusion3** `macrocycle` -- nothing else can |
| tetrahedral, octahedral, icosahedral symmetry; guiding potentials; fold conditioning | rfdiffusion |
| no GPU and no Mac | esm3 on `forge` |

The loop, every time:

1. `open_structure`, then `inspect_site` on what you mean to use. It returns the atom
   names, which are what every condition here is written in.
2. `design_catalogue(engine="rfdiffusion3", mode=...)` for that protocol's settings.
3. `build_spec`. Free, instant, and the real check: the reply's `model_input.document`
   is exactly what the model will read. Read the contig, the hotspots, what is held.
4. `submit_design` with the same arguments, `wait_for`, and read the metrics and `flags`.
5. `fold_design` on the best. See `after`.

It runs on the hosted GPU, on a worker you point this at, and -- alone among the
backbone engines -- on a Mac, where the `rfd3` runner is free and does not stop for
approval.

## protocols

| mode | you give | it makes | the length is |
| --- | --- | --- | --- |
| `binder` | a target, 3-6 picked residues | a chain against that patch | the new chain |
| `ligand` | a file with the molecule, its name | a protein around it, **keeping none of the file's protein** | the whole protein |
| `enzyme` | picked residues, usually a ligand | a protein presenting their tips | the whole protein |
| `motif` | picked residues, optionally a ligand | a chain running through them in order | the whole protein |
| `monomer` | a length | a protein | the whole protein |
| `symmetric` | a length, `symmetry` | a Cn or Dn assembly | **one subunit** |
| `rotor` | an axle, `symmetry` | a ring around it | **one subunit of the ring** |
| `nucleic` | DNA or RNA | a protein against it | the new chain |
| `macrocycle` | a length, optionally a target and picks | a cyclic peptide | the ring |
| `partial` | a structure | variations on it | kept |
| `redesign` | a structure, optionally picks | residues and side chains on the same backbone | kept |

`monomer`, `symmetric`, and `macrocycle` without a target take no file.

## binder

`site` is the patch: three to six residues is upstream's range, and more than about a
dozen is a face rather than a patch. Each picked residue is turned into two atoms at
the end of its side chain, which is how upstream's own examples are written; name
them yourself with `hotspotAtoms` when you know better. A hotspot is an atom the
design should come within about 4.5 A of.

Good hotspots are large, hydrophobic, and exposed -- Phe, Trp, Leu, Ile, Met, Tyr --
in a shallow concave patch. Charged flat faces are hard for everybody.

The defaults are upstream's recommendation for binders: `stepScale` 3, `gamma0` 0.2,
`nonLoopy` on, origin 10 A out from the hotspots. They trade variety for hit rate. If
every design looks the same, raise `gamma0` towards 0.6, drop `stepScale` to 1.5, or
set `jitterOrigin` to 2-5.

Length: 50-120 is ordinary. Where the binder sits is `oriStrategy`, or exactly
`oriToken` in scene coordinates; a shape drawn in the viewport sets that for you.

The target is held exactly, side chains included, and is not in the file that comes
back -- it is in the scene already. To let target side chains move at the interface,
put them in `fixedAtoms` as `A56: BKBN`; to let the model change target residues,
`unfixedSequence`.

A cofactor in the target can come too: pass `ligand`.

## ligand

Pass `ligand`: a residue name (`HEM`), a chain and number for one copy (`B301`), a
list (`NAI,ACT`), or `ZN*` for every copy. With several copies and no more said, the
one nearest the picked residues is used and the reply says which were dropped. Two
zincs are two molecules here -- unlike RFdiffusionAA, which makes them one.

`ligandPose`:

- `fixed` (the default here) holds every ligand atom. Right for an ion, a haem, a
  bound cofactor, anything whose pose you trust. The design lands exactly on the site.
- `free` keeps the molecule and lets the model choose its conformation, which is how
  upstream's small-molecule examples run. The design is then placed by superposing the
  ligand, and `ligand_moved` says how well.

**`ligand` keeps none of the protein.** The file it sends holds the molecule and
nothing else, so every condition here can only name the ligand: a residue of the
protein (`A11: OE2`) is refused, however it is written -- `fixedAtoms`, `hotspotAtoms`,
`buried`, any of the eight. A `site` is not refused and is not kept either: here it
only says which copy of the ligand to use. If the job is an ion **and the atoms that coordinate
it**, that is not this protocol: it is `enzyme` or `motif` with the ion as `ligand`.
See "an ion and its donors" under recipes. A goal that says "RFdiffusion3 ligand,
donor oxygens fixed" is asking for that; it names the molecule, not the protocol.

Say what the pocket should do. `buried: "IAI: C22,C23,C25"` puts those atoms inside;
`exposed: "IAI: C1"` leaves an exit vector; an atom cannot be both. Add
`hbondDonor` / `hbondAcceptor` on the ligand's polar atoms, and `cfg` with `cfgScale`
2 if the conditions are not being met.

One trap: a ligand's three letters are looked up in the chemical component
dictionary. A molecule whose code belongs to something else dies with `could not
broadcast input array`. Set `customLigand` and it is sent under a name that is not a
code.

A single ion tells you where the design is and not which way round it is; the metrics
say so.

Then run `score_site(ligand=...)` on a sequenced design -- that is the number that
says whether the pocket is determined. Nothing here is an affinity.

## enzyme

The picked residues are the theozyme. By default only their **tips** are held -- the
functional end of each side chain -- and the model chooses the backbone that presents
them and where in the sequence each one falls. That freedom is the point: holding more
makes it harder.

- `motifAtoms: "tip"` (default), `"backbone"`, or `"all"`.
- `fixedAtoms` per residue, when you know the chemistry: `"A108: ND2,CG"`,
  `"A139: OG,CB,CA"`. What you list overrides the default for those residues only.
- `"NAI: "` (nothing after the colon) frees a ligand; `"ACT: OXT"` holds one atom of it.
- `unindex` overrides the order information: `A108,A139` independent, `A108-109` tied
  as neighbours, `A108,3,A112` three apart.

Length matters: 150-200 for four or five residues and a cofactor is upstream's range.
Too short and the site cannot be reached.

Judge it on `insertion_rmsd`: below 0.5 A is good, above 1 the site was not built.
`conjoined` above zero means one motif residue landed in two places. Expect to make
many and keep few.

Scaffolds keep their catalytic residues through `fold_design` automatically.

## motif

Indexed scaffolding: the picked residues, in number order, threaded along one chain
with new protein between. `motifAtoms` defaults to `all`. Use it for an epitope, a
helix-loop-helix, anything whose order and spacing is part of the answer; use `enzyme`
when they are not.

The contig is generated -- `29-34,A23-34,29-34` -- and `length` holds the total. Write
your own in `contigs` to change spacing or put two pieces in the other order.

## monomer

A protein of a given length from nothing. No file, no site. `length_min` and
`length_max` give a range each design draws from. `nonLoopy` for a compact fold.

It is the cheapest way to check a deployment can run this engine at all -- a
60-residue design at 50 steps -- and a poor way to make something useful: there is no
question in it. For a scaffold to put something on, use `motif` or `enzyme` and ask
for the something.

## symmetric

C2, C3, ... and D2, D3, .... Nothing else.

**The length is one subunit.** A C4 with length 80 is 320 residues, and that is what it
costs. RFdiffusion's `symmetry` protocol takes the total, so a number carried over is
wrong by the number of copies. `build_spec` returns the total in `notes`.

Every subunit comes back with the same sequence. `fold_design` with `tie: true` keeps
it that way; untied, N copies get N sequences, which is not a homo-oligomer.

Out of memory is the usual failure: lower the length, then the order, then
`lowMemory: true`. `batchSize` is 1 already.

For a symmetric **active site**, use `enzyme` or `motif` with `symmetry` set and a file
that already holds every copy arranged about the axis; its frames are read off the
chains in the file.

## rotor

A Cn or Dn ring built **around a protein that is not part of the symmetry**. This is
the rotor-on-an-axle protocol, and the only engine here that has it.

- Pick any residue of each chain that makes up the axle: `site: "chain A and resi 1"`.
  Whole chains are used. Pick nothing and all the protein is the axle -- so crop first
  with `crop_structure` if only part of it should be.
- `symmetry` is the ring's: `C3`, `C12`. The axle can have any symmetry or none.
- `length_min`/`length_max` are one subunit of the ring.
- The axis is measured from the axle: its own Cn axis where it has one, otherwise its
  long axis. `build_spec` returns `axis` and says which in `from`. Check it. A ring
  about the wrong axis is a ring that does not turn on the axle.

Upstream's own setting for this is a trap: `is_symmetric_motif` defaults to true, which
reads the symmetry off the input and refuses a lone axle. It is set to false here, the
axle is named as unsymmetric, and the origin is put on the axis -- checked to 0.01
degrees and 0.01 A.

What comes back is the ring alone, placed on the axle in the scene.
`merge_structures` or `assemble_complex` puts the two together, and `scan_landscape`
with the axle as one part and the ring as the other is the question this was for. A
mismatch of symmetry between ring and axle (C3 on C4, C5 on D8) is what gives a
stepping pattern; a ring on an axle of the same symmetry locks.

Watch `backbone_clashes`: a short subunit on a fat axle has nowhere to go. Rough sizing:
the ring's inner radius is set by the axle, and each subunit has to span 360/n of that
circumference, so a 15 A radius axle and a C3 ring wants 80 or more residues a subunit.

## nucleic

Protein against DNA or RNA. The strands are held, every base. All nucleic chains go
unless a pick says which; with a pick, the strands within the crop radius.

- A picked nucleotide becomes the hotspot and puts the origin 10 A out from it. Or give
  `oriToken` for the groove you want.
- Sequence specificity is hydrogen bonds to base edges, and has to be asked for:
  `hbondAcceptor: "A5: N7,O6"` (guanine, major groove), `hbondDonor: "A6: N6"` (adenine).
  Turn `cfg` on with `cfgScale` 2. Upstream measure whether they formed with HBPLUS,
  which is not installed here, so nothing comes back to say so: look with
  `measure_interface`.
- `nonLoopy` is on.
- To let the nucleic acid bend, free it: `fixedAtoms: "A1-10: "`.

DNA and RNA can be held, not designed. Generating them is RFdiffusion3NA, a different
model that is not here.

## macrocycle

A head-to-tail cyclic peptide. 7-16 residues is the ordinary range. With a file and a
`site` it is designed against those residues; without, on its own.

The ring is **encoded, not enforced**. No bond is written and closure is not
guaranteed, so `termini` comes back with each design: about 1.33 A is a closed peptide
bond, and above 2 A it is not a ring and the design is flagged.

Everything in the ring is new: no kept residues, no symmetry, no partial diffusion.
`fold_design` does not know the ring is closed, so its RMSD is a lower bound on nothing
-- say so when you report one.

## partial

Variations on a structure. `partialT` is **angstroms of noise**, not steps: start near
2, 5 is the default, 5 to 15 is upstream's working range, and the effect is not linear.
Residue numbers are kept.

The chains you pick a residue of vary; the others are held, so picking a residue of a
binder diversifies the binder against its target. Pick nothing and everything varies.
Their sequence is free by default; `unfixedSequence: "none"` keeps it and moves only
the coordinates.

`ca_rmsd_to_input` says how far it moved. Cannot be symmetric or cyclic here.

## redesign

The backbone stays and the model chooses residues and side chains. Pick the positions
to redesign and the rest are kept; pick nothing and all of it is redesigned.

Upstream have a flag for this, `redesign_motif_sidechains`, and in 1.0.0 it does
nothing: it returns the input unchanged and reports success. This protocol writes the
selections out instead.

Use it when a **ligand has to be seen** by the sequence design -- pass `ligand` -- and
you want RFdiffusion3's own redesign in one model. `fold_design` can do it too where
LigandMPNN is available (`sequencer`, left alone it is chosen from what the structure
holds), and ProteinMPNN, which cannot see a ligand, is the better designer for anything
that has none.

Two other things the same settings reach: `unfixedSequence: "none"` re-packs side
chains with the sequence kept, and on `partial` the same thing relaxes a structure
without changing its residues.

## selections

Eight settings name atoms, and they are all written the same way, one per line, or
with `;` between, or as an object:

    hotspotAtoms: "A56: CG,OH\nA115: CG,SD"
    hotspotAtoms: {"A56": "CG,OH", "A115": "CG,SD"}

- `A56` -- one residue, every atom. `A56-60` -- a range. `A56: CG,OH` -- those atoms.
- `A56: BKBN` -- N, CA, C, O. `A56: TIP` -- the functional end. `A56: ALL`.
- `NAI` -- every copy of that ligand this job is about. `B301` -- one. `NAI: ` with
  nothing after the colon -- none of its atoms.
- Chains and numbers are the ones in the file you passed.

`fixedAtoms` **overrides** the protocol's default for the residues it lists and leaves
the rest as they were. `buried`, `partiallyBuried` and `exposed` cannot overlap.
`hbondDonor` and `hbondAcceptor` need atoms named.

Every name is checked against the file before anything runs, and a wrong one is
refused with the atoms that are there. `inspect_site` lists them:
`atom_names: {"A56": {"residue": "TYR", "atoms": ["N","CA",...]}}`.

A condition can only be on something that is part of the design: kept in the contig,
unindexed, or a ligand this job names.

## contigs

You rarely need one; `build_spec` writes it. When you do:

    60-100,/0,A17-100,/0,A105-131

- Everything is separated by **commas**. A chain break is a piece of its own, `/0`.
  RFdiffusion's `A17-131/0 60-100` is refused by name.
- A bare number or range is new protein. A letter and numbers is kept from the file.
- Pieces with no `/0` between them are **bonded**, whatever the distance. `A100,A105`
  tells the model those two residues are neighbours -- which is why a gap in a held
  chain is written as a break.
- Every residue in a range must be in the file.
- Built chains are lettered A, B, C in the order they are written.
- `options.length` fixes the total of everything, kept residues included.
- `20-30R` or `20D` would be RNA or DNA, and is refused: that is another model.

## sampling

The main trade is designability against diversity.

| | `stepScale` | `gamma0` | `nonLoopy` |
| --- | --- | --- | --- |
| default | 1.5 | 0.6 | unset |
| upstream's low temperature | 3 | 0.2 | on |
| most varied | 1.0-1.5 | 0.6-1.0 | off or unset |

Higher `stepScale` and lower `gamma0` refold more often and look more alike. `nonLoopy`
on means more helix, less sheet, fewer loops. There is no other handle on secondary
structure.

`steps` is 200. Fewer is proportionally faster and visibly worse: at 25 steps designs
come back with chain breaks, clashes and half their residues alanine. Use a low count
only to check that a job *runs*.

`seed` 0 means "pick one"; the seed used is on every design, so a run can be repeated.

Make more designs rather than tuning one. Submit 4-8, keep what has no flags, vary.

`cfg` (classifier-free guidance) pushes on burial and hydrogen-bond conditions only,
and doubles the cost of a step. It is refused when there is nothing to push on.

## output

A design is a PDB in the scene's frame: the new chain, with side chains, and any ligand.
Held targets and axles are left out. Residues carried over from the input have B-factor
1 and built ones 0. `sequence` is real -- it is the one its side chains belong to -- and
is not the last word.

| metric | read it as |
| --- | --- |
| `flags` | what upstream's thresholds object to, in words. Empty is good |
| `fit_to_input` | how exactly the held atoms came back. Near 0 |
| `chainbreaks`, `backbone_clashes`, `sidechain_clashes` | 0 |
| `ca_deviation` | below 0.1 A |
| `insertion_rmsd` | enzyme: below 0.5 A good, above 1 not built |
| `join_point_rmsd` | enzyme: how the tips join the backbone. Low |
| `conjoined` | enzyme: 0 |
| `ligand_distance` | 2.5-4 A. Above 6 it was not built around |
| `ligand_clashes` | 0 |
| `helix`, `sheet`, `loop` | fractions of what was built. Loop above 0.6 is flagged |
| `alanine` | above 0.4 the model had little to say |
| `rg` | radius of gyration, A: how compact. A 100-residue globule is about 12 |
| `termini` | macrocycle: about 1.33 A |
| `ca_rmsd_to_input` | partial: how far it moved |
| `sampled` | the contig that was actually drawn from the ranges |
| `seed` | to repeat it |
| `held_residues` | how many residues were carried over |

None of these says it folds, and none says it binds. They say the model did what it was
asked.

## after

Upstream's own pipeline sequences the design again and refolds it, and so should
anything reported.

- `fold_design(job=..)` -- ProteinMPNN, or LigandMPNN where the design holds a ligand, an ion or
  nucleic acid and the machine has it (`sequencer`: `auto`, `proteinmpnn`, `ligandmpnn`), then
  Boltz-1 or ESMFold on the sequence alone. Under 2 A to the backbone with pLDDT over 80 is the
  usual bar. Each design's `source` says which sequence designer ran.
- Residues carried over from the input keep their identity through it. The reply's
  `held` says how many; `hold: "A108,A139"` adds to them, and `hold: "none"` frees them
  all.
- Symmetric or ring: `tie: true`.
- ProteinMPNN does not see a ligand and LigandMPNN does, so a design built around one wants the
  second: `auto` picks it where the machine has it, and `source: ligandmpnn` on the design is how
  to know. The first-shell residues are still worth holding for a site that has to survive:
  find them with `inspect_site` on `byres (within 5 of resn HEM)` over the design file, and pass
  them as `hold`. With `tie: true`, a held residue has to be held in EVERY chain of the tie --
  LigandMPNN redesigns one that is held in only some of them, so that is refused.
- `score_site` (PLACER) on the sequenced design, for a pocket.
- `rotor`: `merge_structures` with the axle, then `scan_landscape` and `normal_modes`.

RFdiffusion3 designs have side chains, so `score_site` runs on one directly. It is
worth doing before paying for stage two when the site is the point.

## errors

| what you see | what it is |
| --- | --- |
| "is not an RFdiffusion3 setting" | a setting from another engine. `noiseScale` exists in both and means different things; potentials do not exist here |
| "has no atom called" | the name is not in that residue. The message lists what is |
| "keeps none of the protein" | a residue was named in `ligand`, which sends only the molecule. `enzyme` or `motif`, with the same `ligand` and `ligandPose` |
| "there is no chain A in the file sent" | the structure has it and this protocol did not send it: `ligand` sends only the molecule. Otherwise a crop that missed the residue |
| "insertion codes" | two residues share a number. Renumber the chain |
| `could not broadcast input array` | the ligand's code is someone else's: `customLigand` |
| "no possible symmetry" | the input was declared symmetric and is not: turn `symmetricMotif` off |
| "No valid selections possible" | the total `length` cannot be reached with that contig |
| `Nonfinite coordinates` | the trajectory diverged. Another seed, then a lower `stepScale` |
| CUDA out of memory | shorter, then `lowMemory`, then a bigger card (`g6.xlarge`) |
| "the model image on this machine cannot run RFdiffusion3" | the container predates it. `deploy/aws/worker/build.sh image`, and a new machine |
| designs full of alanine and chain breaks | too few `steps`, or a problem with no solution |
| every design identical | `gamma0` too low, or a fixed `seed` |
| binder lands on the wrong side | `oriToken`, or hotspots that straddle an edge |

A failure is reported with the exception upstream raised. `worker_mismatch` on a job
means the machine ran an older copy of this code than the one you are talking to.

## recipes

**Binder against a patch**

    build_spec(engine="rfdiffusion3", mode="binder", file="pdl1.pdb",
               site=["A56","A115","A123"], length_min=60, length_max=90, num_designs=4)

**Same, at named atoms, from one side**

    options={"hotspotAtoms": "A56: CG,OH\nA115: CG,SD", "oriToken": "24,20,10"}

**Calcium site, nearest ion to a residue**

    build_spec(engine="rfdiffusion3", mode="ligand", file="1cll.cif",
               site="chain A and resi 20", ligand="CA", length_min=90, length_max=110)

**An ion and its donors** -- the atoms that coordinate it held, the rest built

Read the site first (`metal_site` gives the donors, `inspect_site` their atom names),
then pick the donor residues as `site` and name the atoms that touch the ion:

    build_spec(engine="rfdiffusion3", mode="enzyme", file="1edh.cif",
               site=["A11","A69","A100","A101","A103","A136"], ligand="A302",
               length_min=120, length_max=120,
               options={"ligandPose": "fixed", "steps": 200,
                        "fixedAtoms": "A11: OE2\nA69: OE1,OE2\nA100: OD1\nA101: O\nA103: OD1\nA136: OD1"})

`enzyme` leaves where each donor falls in the sequence to the model. `motif` fixes
their order and spacing, which is the choice when the spacing is the point (a site
split across two domains); add `contigs: "10-10,A11,20-20,A69,..."` and the
length range sets the total. Both hold the ion exactly (`Z1: ALL` in
`model_input.document`). With every donor listed in `fixedAtoms`, both hold only
those atoms; a picked residue you leave out is held by its tip under `enzyme` and
whole under `motif`. `model_input.document` is what to quote back.

**Haem pocket with an axial histidine**

    mode="enzyme", site="chain A and resi 87", ligand="HEM",
    length_min=140, length_max=160, options={"buried": "HEM: FE,NA,NB,NC,ND"}

**A C5 ring around an axle**

    mode="rotor", file="axle.pdb", site="chain A and resi 1",
    length_min=90, length_max=90, options={"symmetry": "C5"}

**DNA binder reading two guanines**

    mode="nucleic", file="1bna.pdb", site="chain A and resi 4", length_min=100,
    length_max=130, options={"hbondAcceptor": "A4: N7,O6", "cfg": true, "cfgScale": 2}

**Diversify a binder you like**

    mode="partial", file="best_complex.pdb", site="chain B and resi 1",
    num_designs=8, options={"partialT": 4}

**Redesign an interface, keep the rest**

    mode="redesign", file="design.pdb", site="byres (chain A and within 5 of chain B)"

**Cyclic peptide against a groove**

    mode="macrocycle", file="target.pdb", site=["A64"], length_min=10, length_max=14
