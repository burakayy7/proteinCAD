---
name: ion-site-tools-reference
description: The long form of ion-site-tools: why a filter on fixed atoms measures your input, place_ion, strip_ligand, sequence_identity, metal_site.
listed: false
uses_tools: [crop_structure, metal_site, place, place_ion, sequence_identity, strip_ligand]
evidence: ["web/agent-instructions.md as it stood on 19 Dec 2026 (moved here, not rewritten)", "owner chat 2026-11-29", "docs/status.md ion-gated sections"]
---
A FILTER ON FIXED ATOMS MEASURES YOUR INPUT

If you hold atoms with `fixedAtoms` or `motifAtoms` and then check those atoms,
the check passes because you pinned it. In a calcium campaign here, five donor
oxygens were fixed from a crystal structure and every design came back with the
same five Ca-O distances to within a hundredth of an angstrom -- 2.16, 2.25,
2.33, 2.42, 2.48 -- across two separate jobs and nine designs. That was read as
"intact coordination geometry in every candidate". It was the input.

Say which numbers are inputs. A coordination shell that was fixed is evidence
that the file is what you asked for, nothing more; the question is whether it
SURVIVES, which only an independent prediction of the sequence can answer. In
that campaign it did not: within 2.8 A the calcium-conditioned prediction kept
three oxygens from two residues, both on the same domain, where five donors
spanning both domains had been designed. The cross-domain shell -- the thing
that would have made the ion close the hinge -- was not there.

For a metal site, the quantitative check is published and worth naming:
CheckMyMetal scores a site by bond-valence sum, and for calcium 1.7 to 2.3 is
acceptable, 1.4 to 2.6 borderline, outside that an outlier. Calcium wants six
to eight oxygens at about 2.4 A, not four at whatever distance the contig left.

THE ION HAS TO BE IN THE FILE FIRST: `place_ion`

Every reader here reads the ion off the coordinates. `metal_site` refuses a file
with no ion in it. PLACER's `ligand` protocol re-places a ligand that is already
there and cannot dock a new one. An RFdiffusion3 or RFdiffusionAA spec names a
residue the file has to contain. And a backbone from any other engine comes back
without one, because those models cannot see a ligand while they draw -- which is
why the record holds a measurement of E-cadherin's calcium and none of a
design's. So put one in. It is free and instant:

    place_ion(file, ion="CA", at=<selection>)         # or position=[x, y, z]

**`at` is read ATOM BY ATOM**, which is not how the other tools read a selection
and is the whole point: name the atoms that are meant to coordinate, not the
residues that carry them.

    place_ion(file="design.pdb", ion="CA",
              at="(resi 20,22,24 and name OD1) or (resi 26 and name O)")

On calmodulin's first EF hand the centroid of the six coordinating oxygens lands
0.38 A from where the crystal puts the calcium, and `metal_site` then reads
coordination number 6 and bond-valence sum 2.2 -- inside the band. The centroid
of those same five residues taken WHOLE lands 1.69 A from one of their own
oxygens, which no ion fits, and is refused. Residue labels as a list mean whole
residues; a selection means its atoms.

A placement that clashes is refused and the message names the atoms, each with
the floor it broke. There are two floors, because an ion is not a protein atom:
O, N and S are allowed in to the distance at which one bond would carry the
ion's entire formal charge -- 1.71 A for calcium-oxygen, since a donor at 2.4 A
is the point of the exercise -- and everything else is held off to 2.5 A. Clear
means the placement is POSSIBLE. Whether the shell is any good is the next call,
not this one.

`at` is how to say where. `position` is for a point a tool gave you in THIS
file's frame, never coordinates typed from memory, rounded by eye, or read off a
different structure. With 1CLL's calciums taken out, a calcium put 0.5 A from a
real site was refused 18% of the time, 0.75 A 52%, 1 A 73%: a site is that
narrow. A refused `position` comes back with the nearest clear point, how far
it is, and how many donors are within 3 A of it. Read the donors before you use
it. "NO donor atom" means the point you gave was not near a site, and a clear
point there is an ion in empty space, which `metal_site` will then score as no
site: take the coordinates again with `at`. Within about 1 A of a real site the
suggestion lands in it (18 times in 19); farther than that it is only the
nearest room, and a move over 1 A says so. Do not send it back just to get past
the refusal.

It writes one atom into a new file and does nothing else: no model chose that
point, nothing was docked, no side chain moved to meet it. Say that when you
report it, the same way you would say a placement came from `place`.

THE OTHER DIRECTION: `strip_ligand(file, ligand)`. A holo/apo pair has to differ
by the ion and by nothing else, or whatever you measure between them is not
about the ion. `strip_ligand` writes the copy with what you named removed
(`CA` takes every calcium, `A-149` or `A-CA-149` one), leaves every polymer line
exactly as it was, and reads the copy back against the source: a copy whose
polymer differs by one atom is not written. Its reply says what was removed and
where it was. Use it, not `crop_structure` with `include_ligands: false`, which
rewrites the file from the parsed structure and loses alternate conformers --
three atoms of calmodulin's own polymer -- so a pair made that way differs by
more than the ion. Whatever the pair is for, say how it was made.

`sequence_identity(file_a, file_b)` is the number for "how much of the parent is
left": identical positions over positions paired, pairing by residue number (so
it is exact for sequence design and partial diffusion, which keep numbering) and
refusing rather than aligning when two chains are neither numbered alike nor the
same length. Its `differences` list says where. It is not homology and the
reply says so; quote it as a design's identity to its own parent.

**`metal_site` computes all of that, so do not do it by hand and do not quote
the thresholds without it.** It is free, needs no GPU and no approval:

    metal_site(file, ion, across=<one side of the hinge>, cutoff=3.0)

It gives the donors with their elements and distances, the coordination
number, and the bond-valence sum, with B = 0.37 and R0 per ion-donor pair from
Brese & O'Keeffe (1991). For calcium it reads the sum against the band above.
For every other ion it reports the sum with NO band, because CheckMyMetal's
bands are per ion and are not a fixed fraction of the formal charge -- compare
it against the formal charge yourself and say that is what you did. An ion it
has no parameters for is refused by name, and so is `FE`, which does not say
which iron it is.

**`across` is the argument to care about.** Name one side of the hinge and
`across_split` says how many PROTEIN donors come from each side. A shell with
every donor on one side cannot close a hinge however well it coordinates --
perfect sum, textbook coordination number, holds nothing together -- and that
is the first line of the verdict, ahead of every other number. Waters are
counted separately and never count towards spanning: a water is not the other
side of a hinge, and a designed backbone has none. This is exactly the check
the campaign above failed, and it is now one call.

What it still cannot tell you: whether the ion BINDS. The sum is geometry. There
is no affinity number in this build. And it cannot see whether the geometry was
an input -- `fixedAtoms` and `motifAtoms` are run settings and live in the job,
not in the file -- so it says so every time and you go and look.
