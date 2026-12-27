---
name: place-and-assemble-parts-reference
description: The long form of place-and-assemble-parts: merge_structures, two lobes in one chain, link_lobes, place, find_placement and its require criteria.
listed: false
uses_tools: [assemble_complex, assembly_axis, crop_structure, find_placement, fold_design, link_lobes, measure_interface, measure_structure, merge_structures, place, score_site, strip_ligand, submit_design]
evidence: ["web/agent-instructions.md as it stood on 19 Dec 2026 (moved here, not rewritten)", "docs/status.md link_lobes", "owner chat 2026-12-02"]
---
BUILDING AN ASSEMBLY OUT OF PARTS

`place` moves chains around inside one file. `merge_structures` puts SEVERAL
files into one, each where you say -- an axle designed in one run through a
ring designed in another, which is how a machine gets built component by
component. Each part takes `chains`, `turn`, `rise`, `shift`, and `copies` to
write it several times round the axis.

It returns the chain ids each part ended up with, because every later call
names them, and the clash count. Merging is arrangement: nothing was docked and
no interface was designed until you `fold_design` the result -- and nothing is
known about the *site* in it until you `score_site` that.

TWO LOBES, ONE CHAIN. Two domains designed apart merge into two chains, and that
is the wrong shape for one job: RFdiffusion builds an output chain from ONE
input chain, so it cannot diffuse a linker between two. Give each part
`as_chain: "A"` and they are written as one chain, `A`:

    merge_structures parts: [{file: "lobe1.pdb", as_chain: "A"},
                             {file: "lobe2.pdb", as_chain: "A", shift: [0, 0, 40]}]

`as_chain` is one letter, and it renumbers: the first part starts at 1, and the
next at the hundred after it, with at least 20 of room -- so lobes of 74 and 66
residues come out as `A1-74` and `A101-166`, nothing repeating, with a gap to
build into. A gap inside a part (an unmodelled loop) stays a gap, so a range
written across it is still wrong. The reply says what each part came out as
(`numbered`), what each chain holds (`chains`), and `linker_contig_example`:

    A1-74/12-12/A101-166

That contig, given as `contigs` of a motif job on the merged file, keeps both
lobes where they are and diffuses a 12-residue linker between them; change the
`12-12` for the linker you want, as a range if you want it sampled. The design
is then numbered from 1 along its one chain, so unless the linker is exactly as
long as the room, lobe two comes back under different numbers than it went out
under (here, A87 for the A101 that went in) -- and every later call that names a
residue has to know that. `link_lobes`, below, does this with the room made
exactly the linker so nothing moves. Before the GPU
sees it, `measure_structure` with `split: "resi 1-74"` and `against: "resi 101-166"`
says whether the two lobes you merged are two lobes (see the architecture check
below). Parts that share a
chain have to be next to each other in `parts`; and a ligand or ion in a part,
numbered past its chain, can land on the next part's numbers -- the refusal says
so, and `strip_ligand` takes it out first. Without `as_chain` nothing changes: a
part keeps its own chains, renamed only where two would collide.

LINKING TWO LOBES: `link_lobes`. Two lobes designed apart and placed where they
belong, and you want ONE chain with a linker between them. This is the tool; do
not build the contig by hand. Give it the two lobes in the order the chain runs
-- the first lobe's last residue is joined to the second's first, and to join the
other ends you put them the other way round:

    link_lobes lobes: [{file: "n-lobe.pdb"}, {file: "c-lobe.pdb"}]

Each lobe is one chain of a file (`chains` when the file has several; two placed
lobes in one file are `chains: "A"` and `chains: "B"`), and takes `turn`, `rise`,
`shift` and `axis` as `merge_structures` does. `attach` is the residue the linker
joins; it is checked, not chosen. It has to be the end of the lobe, because a
linker is drawn from the end of a chain and this does not cut a lobe -- if it is
not, the reply says which residues would have to go and how to cut them with
`crop_structure`.

What it does that merge_structures and a hand-written contig do not:

  - MEASURES THE GAP. The reply's `gap` is the alpha-carbon distance between the
    two attachment points, the reach a linker of each length has (consecutive
    alpha carbons are at most 3.8 A apart, so n residues span at most
    (n + 1) x 3.8 A), `shortest_length` and `comfortable_length`. A `length`
    below the shortest is refused with those numbers, free, before a card is
    booked. Left out, `length` is the shortest that spans at most 80% of its
    reach. That is a number from the geometry and not a measured optimum: say so
    if you report it. `gap.tight` appears when the length asked for needs a chain
    that is almost straight.
  - KEEPS THE NUMBERS. The room between the lobes is exactly the linker, so the
    design comes back numbered as it was sent: lobe one A1-74, linker A75-86,
    lobe two A87-152. `numbering` says so and each lobe's `offset` turns a
    number in its own file into the one it has now. The linker length is one
    number per job; for several lengths, run several jobs.
  - RETURNS ONE CHAIN WITH BOTH LOBES IN IT, as the atoms they went in with, side
    chains included, nothing moved. `assemble_complex` on the finished job writes
    it; each design's `metrics` has `held` (where each lobe came from and where it
    is) and `built` (the linker).

Run it with `dry_run: true` first. That writes the lobes file and returns the gap,
the contig and the numbering for free, which is when to measure the lobes
(`measure_structure` with `split` and `against`) and choose the length. The real
run is a GPU job and needs approval. A ligand or ion in a lobe is not carried
into the design: RFdiffusion holds protein only, and `not_carried` lists it. A lobe
with a gap in its own numbering is refused, and so are lobes that overlap.

After the linker is built, sequence design is `fold_design` on the job: the
lobes are held at the sequences they went in with and only the linker is
designed, which is what you want when the lobes were designed already. A linker
that came back is a backbone. It has not been shown to fold, to hold the lobes
in the orientation you placed them, or to leave them free to move; say that.

When you do sequence an assembly of more than one protein, use `tie_groups`,
not `tie`. A C8 axle inside a C4 rotor is two proteins; `tie` would demand one
sequence across all twelve chains and no tie at all returns twelve different
ones. One group per component gives two, each a proper homo-oligomer.

INSERTING A SEGMENT INTO THE MIDDLE OF A CHAIN: `link_lobes` with `insert_after`

Everything above joins the end of one lobe to the start of another, which is
what a chain is. A lid that has to sit over a pocket in the middle of a binder
cannot be hung off a terminus, and until this was added the tool refused any
attachment that was not a chain end. `insert_after` is the other arrangement:

    link_lobes lobes: [{file: "binder.pdb"}, {file: "lid.pdb"}]
               insert_after: "A121"

The FIRST lobe is the held body and `insert_after` is one of its residues: the
body is cut after that residue, the second lobe goes in, and a linker is built
at EACH end. The contig that comes out is still one linear chain on one input
chain -- `A1-121/3-3/A125-162/3-3/A166-220` -- so nothing about the job itself
is new. Chang & Polizzi (bioRxiv 10.64898/2026.08.03.742366) joined a de novo
lid to a rigid binder with a flexible (GGS)n linker, n = 4-7; the sequence is
`fold_design`'s to choose and not this tool's, which builds a backbone.

`attach` is not used with it and is refused if given: the segment is joined at
both of its own ends, and `insert_after` is the one place the body is cut.
`length` is one number for both linkers or `[n1, n2]`, one each; left out, each
junction takes its own length from its own gap, and the two gaps are usually
different. The reach arithmetic ((n + 1) x 3.8 A) runs at BOTH junctions, and
the reply carries two `junctions` in place of `gap`, each with `joins`,
`distance`, `shortest_length`, `comfortable_length` and `share_of_reach`.

FOUR REFUSALS the end-to-end mode has no use for:

  - THE ELEMENT. A cut between two residues of ONE helix or ONE strand breaks
    that element in two, and nothing holds the halves in register. The refusal
    names the element and its extent and offers the two loop ends either side of
    it. The deposited HELIX and SHEET records are used where a file has them and
    a compact DSSP where it does not. `allow_cut_in_structure: true` does it
    anyway, which is a thing to say out loud if you use it.
  - THE REACH, at each junction separately, with that junction's numbers.
  - THE CLASH. The segment against the held body: heavy-atom pairs closer than
    2.5 A, refused over 0.1 a pair per atom of the segment -- `merge_structures`'
    own count and its own threshold, measured over the segment alone because a
    small segment buried in a big body is a small fraction of the whole
    assembly's atoms and can pass the assembly's count while being inside it.
    The four residues the two linkers join are not counted: a linker's ends are
    meant to be close to what they join. `segment_fit` carries the number even
    when it passes.
  - THE SITE. A junction residue within 4.5 A of a ligand or an ion is part of
    that site, and the residues next to it are about to be built by a model that
    holds no ligand. Insert further away, or `strip_ligand` first if the ligand
    is not what the site is for.

THE HOLE. The held body may have exactly ONE gap in its numbering and it has to
be at the insertion point -- a loop already cut out to make room. Every other
gap is refused as before, because RFdiffusion reads a contig across a gap as
though the two sides were bonded. `crop_structure` cannot make that hole: a crop
keeps everything between the ends of a span, so a body in two pieces is two
crops put back together with `merge_structures` and `as_chain`.

WHAT COMES BACK. `numbering` is `body_1`, `linker_1`, `segment`, `linker_2`,
`body_2`. `lobes` is the three written parts in chain order, each with `role`,
`original`, `numbered` and `offset` (add it to a number in that part's own file
to get the number it has now). `cut` says which residue was cut after, which one
follows, and how many were already missing. `inserted_into` is the residue. None
of it says that the segment folds where it was put, that either linker closes,
or that the lid will open: it is geometry, and a GPU job still has to build it.

CHECKED AGAINST A PROTEIN NOBODY HERE CHOSE. Adenylate kinase 4AKE chain A, whose
LID is residues 122-159 (Beckstein et al. 2009, Figure 1, as recorded in
web/data/known-states.json). Cut the lid out, put it back with `insert_after`
A121, and the two junctions come back 3.79 and 3.81 A, which are the crystal's
own CA-CA bonds across them (3.794 and 3.812 measured in the deposited file);
`shortest_length` is 1 at both, the floor this tool can express, against a true
0 residues between the attachment points; and the segment clashes with the body
at 0 pairs. Putting a lid back into the protein it came from has to reproduce
that protein's geometry, or the tool is wrong.

PLACING A PART

No design run can put a part somewhere. `submit_design` builds a chain against
something and `symmetry` samples a symmetric set; neither answers "put the
stator 28 angstroms out from the axle, at 40 degrees, 8 angstroms up", which
for a motor is most of the design. `place` does: it moves whole chains in the
frame a motor is described in -- a radius from the axis, an angle about it, a
rise along it -- about the same axis `assembly_axis` reports.

It returns the clash count against everything that did not move. A placement
that interpenetrates is not a placement.

But do not run that sweep by hand. `find_placement` is `place` with the sweep
already in it: it scores every combination of radius, turn and rise with the
same packing measure the rotational landscape uses, ranks them, and writes the
best clash-free one out as a file. Reach for it whenever you do not already
know the arrangement, which is nearly always; keep `place` for when you do --
a number from the literature, or a position you are deliberately reproducing.

Three things to read in its reply rather than skip:

    best_clear        the answer: best-packing with no clashes. Null means
                      nothing in the sweep was clear, and the verdict says to
                      widen the radius outwards or add a rise
    top               the ranking. Several arrangements within a few per cent
                      of each other means the score is not deciding and
                      something else has to; one clear winner is a result
    clash_free        how much of the space was available at all. A handful
                      out of hundreds means the part barely fits anywhere and
                      the one that does may be an accident of the step size

Give `rise` for anything that has to sit at a particular height -- a stator
against a rotor in a membrane is clear only at the right height, and a sweep
that holds the height fixed cannot find that.

AND PUT YOUR OWN CRITERIA IN THE SWEEP

The packing score is not your criterion. It says which arrangements fit; it
says nothing about whether the two carboxylates that have to share a calcium
end up four angstroms apart or forty, and for a mechanism that is usually the
whole question. Do NOT answer it by reading `top` and measuring each row with
`measure_interface`: that is five arrangements out of two thousand, chosen by a
score that was not asked about your criterion, and it is how three rounds of
re-sweeping get spent arriving where one call could.

Put the criterion in the call. `require` is tested on EVERY arrangement, before
the ranking:

    find_placement(
      file: "hinge_and_latch.pdb",
      move: "B",
      radius: {min: 8, max: 26, step: 1},
      turn: {min: 0, max: 355, step: 5},
      rise: {min: -6, max: 6, step: 2},
      require: [
        {between: ["A41"], and: ["B18"], max_distance: 5},
        {between: "chain A and resi 30-60", and: "chain B", min_contacts: 20},
        {between: ["A41"], and: "chain B and resi 1-10", min_distance: 12}])

Each side is named the way `measure_interface` names one: chain ids ("B"), a
selection ("chain A and resi 30-60"), or residue labels (["A41"]) -- a single
residue is a LIST, not the string "A41". Then `max_distance` (they come at
least this close), `min_distance` (they stay at least this far apart),
`min_contacts` (this many heavy-atom pairs within `cutoff`, 4.5 A by default).
At least one, in any combination, and as many requirements as you like.

With `require` given, `best_clear` is the best-packing arrangement that is
clash-free AND meets all of them, `top` ranks only those, and `top_is` says
which set you are looking at. Every row carries `measured`, so the numbers your
criterion was judged on are in front of you rather than taken on trust.

Then read `required`, especially when nothing passed. Each entry says how many
arrangements met it and `across_the_sweep` -- the closest, the furthest and the
most contacts ANY of them reached. That is which condition excluded everything
and by how much, so the next call is a decision: relax that bound, or sweep
somewhere the geometry could satisfy it. Re-running the same sweep gives the
same answer, and the reply says so.

Two rules. A side has to be wholly on the part that moves or wholly on the part
that stays -- a group straddling both is refused, because half of it would be
carried by the arrangement and half would not. And both sides on one part is a
constant across the sweep; the reply says so rather than quietly passing
everything, because a requirement that cannot tell arrangements apart is not
filtering anything.

Placing is arrangement, not design: nothing about the new interface has been
chosen until you `fold_design` it, and `find_placement` says so in its own
reply for the same reason.
