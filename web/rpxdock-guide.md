# RPXDock, in proteinCAD

The working manual for docking. Both agents read it through the `dock_guide` tool,
one section at a time; it is written to be read by a person too.

Where a number or a rule is upstream's it says so. Everything else was measured
against rpxdock 61264c6 with the published `ilv_h` table, on an Apple M4.

## overview

RPXDock takes proteins you already have and finds how they could fit together in an
architecture you name: a ring, a cage, a sheet, a ring on an axle, one protein
against another. It moves rigid bodies. It designs no backbone, predicts no
structure, and does not look at the sequence of what it is given -- it scores each
arrangement by whether the pairs of residues that end up facing each other, as
positions in space, are pairs the PDB has seen.

So it answers one question: **is there a way to put these shapes together that a
sequence could hold?** Stage two then has to find that sequence.

Reach for it when the parts exist and the assembly does not:

| you have | you want | architecture |
| --- | --- | --- |
| one protein, or a designed backbone | a ring of n | `C5` |
| a ring and an axle | where the ring sits, and how it is turned | `AXLE_1_3_8` |
| a ring with a hole | an axle of n copies that fills it | `PLUG_C3` |
| one ring | two of them face to face | `D3_3` |
| a trimer and a dimer | a cage | `T32`, `O32`, `I32` |
| two oligomers | a sheet | `P6_32` |
| two proteins | one against the other | `ASYM` |
| an arrangement already | its score, to compare a dock with | `SCORE` |

Not the tool for: designing around a patch (RFdiffusion, RFdiffusion3); a ring made
to fit an axle (RFdiffusion3's `rotor` designs the ring; this places one you have);
whether two natural proteins bind (it is blind to their sequences -- use
`predict_structure`).

The loop:

1. `open_structure` each part. An oligomer has to be the whole oligomer.
2. `dock_structures` with `dry_run: true`. Free and instant: it says which ring was
   found in each component and everything wrong with the request.
3. The same call without it, `wait_for`, and read `reading` and `clashes`.
4. `open_structure` the best and look at it.
5. `fold_design(job, design)`: a sequence for the new interface. See `after`.

It needs no GPU. Where it is installed on this machine the `rpxdock` runner is free
and does not stop for approval; on the hosted deployment it is a job like any other.

## architectures

| written | components | makes |
| --- | --- | --- |
| `C2` ... `C60` | one protein | a ring |
| `C3STACK` | one protein | two rings of 3, stacked as they form |
| `ASYM` | two proteins | one against the other |
| `AXLE_3` | two C3 oligomers | one slid along the other's axis |
| `AXLE_1_3_8` | a C3 and a C8 | the same, different folds. The `1` is upstream's |
| `PLUG_C3` | a protein, and a C3 ring | three copies packed in the ring's hole |
| `D3_3` | a C3 ring | two of them, face to face |
| `D3_2` | a C2 dimer | three dimers as a D3 |
| `D32` ... `D82` | a Cn ring and a dimer | a dihedral of two proteins |
| `T2 T3 O2 O3 O4 I2 I3 I5` | one oligomer | a cage |
| `T32 T33 O32 O42 O43 I32 I52 I53` | two oligomers, in that order | a cage |
| `O432 I532` | three oligomers, in that order | a cage |
| `P6_32 P6_62 P6_63 P4_42 P4_44 P3_33 P6_632` | two or three oligomers, in that order | a sheet |
| `SCORE` | two or three bodies, where they are | no search |

The digits in a cage or a sheet are the symmetry **each component arrives with**.
`T32` wants a trimer and then a dimer. Giving them the other way round is refused,
because the second is not C3.

## components

Each is an object: `{"file": "trimer.pdb"}` or `{"job": 8, "design": 0}`, and
optionally:

- `chains` -- which chains. Left out, all the protein. A crystal with two copies of
  a ring in it needs this: `"ABC"`.
- `site` -- residues that may be in the interface, `A10-40,A55`. Nothing else
  scores. Name them on any copy; it means all of them. Residues outside it still
  cannot be walked through.
- `flip` -- false keeps that component's end up. True, the default, tries both.
- `aligned` -- the chains given are ONE unit of the oligomer and its axis is already
  z through the origin. Only when you know it.

**An oligomer must be whole.** The axis is found from the copies: three chains for a
C3. A PDB entry is often one chain of a ring -- `make_ring` builds the rest, or open
the biological assembly. The reply's `components` says what was found: `fold`, the
chains taken as one `unit`, and `ring_rmsd`, how far the copies are from a perfect
ring. The assembly is built from copies of that unit, so a `ring_rmsd` over 1 means
what comes back is not quite what went in.

Refused, with the reason: copies that differ by more than 2.5 A; copies that climb
along the axis (a lock-washer); chains that do not divide; a unit over 1500
residues.

A backbone with no sequence (poly-glycine) is docked as poly-alanine, since glycine
does not take part and all of it would be left out. That is what this is for: dock
first, choose the sequence after.

## settings

| setting | default | what it does |
| --- | --- | --- |
| `num_docks` | 10 | how many come back, up to 32 |
| `table` | `ilv_h` | which residue pairs count. See `tables` |
| `beam` | 100000 | arrangements carried between stages. Raise it when the top docks keep changing |
| `apart` | 3.0 | angstroms two docks must differ by |
| `clash` | `auto` | see below |
| `radius` | 0-200 | cages, dihedrals, sheets: how far out each component is tried, `30-80` or `30-60,40-80` |
| `slide` | all | axle: how far along the axis, as centre to centre, `-30-30` |
| `flat` | false | ring: keep the protein upright, turn it about the ring axis only |
| `lie_flat` | 1 | ring: largest cosine between the long axis and the ring axis. 0.3 lays it down |
| `max_height` | 0 | most the components' distances along their axes may differ. 0 is no limit |
| `max_trim`, `trim_ends` | 0, `NC` | ring only: residues that may be cut from the ends |
| `termini_within` | 0 | keep docks that bring an N and a C terminus this close, for joining |
| `score_ss` | `EHL` | `H` ignores strands and loops |
| `several` | `min` | with more than one new interface, `min` ranks by the worst |
| `function` | `stnd` | `stnd mean median lin exp sasa_priority` |
| `leave_out` | `CGP` | residue types that take no part |
| `keep_clashes` | false | bring back docks that clash |

**`clash`.** How close backbones may come at each stage of the search. RPXDock ships
a list that starts at 5 A and ends at 1.5 -- backwards, for a first stage where each
sample stands for everything within nine angstroms of it. `auto` keeps that for a
search in every direction (`C`, `ASYM`, `PLUG`, stacks), where it does well, and uses
a list from 1 A to 3 for a search along an axis, where it does not: a rotor threaded
on an axle scored 99 that way and 47 the shipped way. If a ring search finds
nothing, try `lenient`.

Whatever the list, a dock whose backbone atoms come within 3.0 A of another body is
set aside and counted in `dropped`.

**When a search is too big** -- three components, or two large proteins -- the
starting grid is widened to fit in memory and the metrics say so in `notes`. A wide
grid misses docks. Narrow `radius` to get a fine one back.

## tables

| table | scores | size | memory |
| --- | --- | --- | --- |
| `ilv_h` | I, L, V pairs, helix on helix | 365 MB | 2.3 GB measured |
| `ailv_h` | the same with A | 476 MB | 2.3 GB measured |
| `afilmv_ehl` | every hydrophobic pair, strands and loops too | 5.7 GB | about 28 GB, estimated. Never run here |

**`ilv_h` and `ailv_h` see helices and nothing else.** A beta protein has nothing to
score with and the search comes back empty, or with docks made of the `contacts`
term alone; `helix` in the metrics is the share of each component that is helix.
That is not a failed protein. It is the wrong table, and the right one needs a
machine with the memory for it.

A score from one table does not compare with a score from another.

## reading

Every dock has `reading`, one sentence, and these:

- `score` -- upstream's. Higher is better. A sum over the residues in the interface
  of how often the PDB has pairs in those relative positions, plus a hundredth per
  contact. **It is not an energy, it has no units, and no value of it means the
  thing will assemble.** It grows with the size of the interface, so it compares
  docks of the same parts.
- `rpx` -- the pair half of it. Near zero with a large `ncontact` means the two
  surfaces touch and the table has nothing to say about them.
- `interface` -- residues with a CB within 8 A of another body's. Measured here, on
  the assembly that came back. These are the ones stage two designs.
- `clashes` -- backbone atom pairs under 3.0 A. Zero unless you asked to keep them.
- `closest` -- the nearest two backbone atoms, angstroms.
- `considered`, `dropped` -- distinct docks found; docks set aside for clashing.
- `next` -- the runner-up's score. Within 10% of the best is **not a clear winner**,
  and the honest report is that several arrangements fit.
- `subunits`, `written`, `whole` -- an icosahedral cage is too many chains for a PDB
  file. `whole: false` means the file holds one unit and everything touching it, with
  the rest as REMARK 350 BIOMT records, which PyMOL and ChimeraX read.
- `tied` -- which chains are copies of one protein.
- `site_touched` -- how many of the residues you named are in the interface.

**To know what a score is worth, measure something.** `SCORE` on a known interface
between the same kind of parts, or the same dock asked of a component with its
surface mutated or the wrong protein entirely. `SCORE` on a dock gives the dock's
own number back exactly, which is how to check the two are comparable.

## after

`fold_design(job, design)` takes a dock straight on. It designs **only the residues
in the new interface** and holds everything else, ties copies of one protein to one
sequence, and sees the whole assembly while it does it. A component that was a bare
backbone is designed all the way through.

- `hold: "A45,A48"` keeps more. `hold: "none"` designs every residue.
- Read `held` and `tied_groups` in the reply.
- The fold check folds one chain. It says a subunit is still itself with its new
  surface; it says nothing about the assembly. `predict_structure` on the sequenced
  design is the check that looks at the interface, up to the size it can hold.

Then, for a rotor: `scan_landscape` with the axle and the ring from the dock's file.
The dock is where the ring fits best by this score; the landscape is what it costs
to turn it.

## errors

| it says | it means |
| --- | --- |
| `needs it to be a C3 oligomer` | the file has one chain, or not a multiple of three. Give the whole ring |
| `is not a C3 ring: ...` | the chains are there and are not a ring. The reason follows |
| `do not sort into sets of 3 alike` | more than one kind of chain, unevenly. Name the ring's with `chains` |
| `nothing survived stage 1` | every starting arrangement clashes, or no scorable residue reaches another. A beta protein with `ilv_h`; a `site` facing inward; a `radius` too small |
| `this search starts from N positions` | too big for memory even widened. Narrow `radius` |
| `the ... score table is not in ...` | not downloaded. `setup --only rpxdock --rpxdock-tables ailv_h` |
| `every residue is one of CGP` | nothing is left to take part |
| `placeholder` | a mock structure. Docking one would be a dock of nothing |

## recipes

Where a C3 ring sits on a C3 axle, with the axle's own file left where it is:

    dock_structures(architecture="AXLE_3",
                    components=[{"file": "axle.pdb"}, {"file": "ring.pdb"}],
                    dry_run=true)

A trimer out of one face of a designed monomer, five docks:

    dock_structures(architecture="C3",
                    components=[{"job": 12, "design": 1, "site": "A5-40"}],
                    num_docks=5)

An axle of three copies built to fill a ring's hole:

    dock_structures(architecture="PLUG_C3",
                    components=[{"file": "helix_bundle.pdb"}, {"file": "ring.pdb"}])

What a known interface scores, to hold a dock against:

    dock_structures(architecture="SCORE",
                    components=[{"file": "7abc.pdb", "chains": "AB"},
                                {"file": "7abc.pdb", "chains": "CD"}])
