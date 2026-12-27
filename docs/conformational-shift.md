# Known conformational shifts

Two crystal structures of the same protein in two states — 4AKE open and 1ANK
closed — and the thing somebody wants to see is neither of them. It is what
moved: which lobe swung, about what axis, through what angle, and whether the
rest held still. This is the machinery for that, and the interface is a slider
with a Play button.

The existing two-state slider (Motion tab) was built for *designs*: two files the
user already has, paired by chain and residue number, superposed on a selection
the user types, interpolated in a straight line. Each of those three is wrong for
a pair out of the PDB:

* **Numbering.** Two entries of one protein rarely agree. Different chain ids,
  construct offsets, missing loops, expression tags, selenomethionine, a His-tag.
  Pairing by number pairs almost nothing and reports a tiny motion, which reads
  as "it barely moves" rather than as "these were never compared".
* **The held part.** Nobody looking at 4AKE knows that the core is
  1–29, 68–117, 161–214. Asking them to type it is asking for the answer.
* **The path.** A straight line between two states takes every atom through a
  chord instead of an arc. Bonds compress in the middle; a 45° lobe swing
  shortens the lobe visibly on the way. The endpoints are crystallography and
  the middle is a cartoon.

So: pair by sequence, find the domains instead of being told them, and move each
domain along its own screw axis, which is the motion a hinge actually makes.

## How to see one

In the browser, at `https://adumbra.burakayy.com/proteincad/`:

1. Type a PDB id into the **PDB / EMDB ID** box at the top and press **Fetch**.
   `4AKE` is the worked example; any of the 20 ids in
   `web/data/known-states.json` works, and so does anything else.
2. Look at the **Inspect** tab on the right. If the entry is in the table it
   already says what state it is in and offers the others —
   *Show the shift to 1ANK (closed) →*. Press that and skip to step 5.
3. Not in the table? Open the **Motion** tab and press **Find the other state**.
   The curated table answers at once; otherwise it asks the RCSB for entries of
   the same sequence and says plainly that sequence identity cannot tell you
   which of them is a different conformation.
4. Already have both files open — a deposit and a prediction, two designs —
   then the Motion tab shows **two states you have open** and a **Pair them**
   button. Leave *hold still* empty unless you know better than the
   decomposition.
5. Read **What moved** before touching the slider: how many residues paired,
   which part held still and how well, which residue moves furthest, and one
   row per rigid domain with its rotation, its closure and its own fit.
6. Drag the **slider**, or press **Play**. The 3D viewer animates: the viewer's
   own Style menu still applies, so cartoon, sticks, space-fill and surface all
   follow the path. The hinge axis is drawn through the molecule with its angle
   on it, and the colour menu switches to rigid domains — change it to
   *distance moved* to see the same thing as a heat map.
7. **Reset** puts the coordinates back exactly as loaded. Nothing the panel does
   is destructive.

Under **Animate**, "rigid domains" and "straight line" are both offered with
their worst Cα bond, worst peptide C–N and new-clash count beside them. That is
there to be checked, not admired: switch between them and watch the numbers.

For an agent, the same three steps are `other_states` (what else is deposited),
`conformational_shift` (pair, decompose, measure) and `shift_frame` (write one
frame of the path as a file). See "Agent surface" below.

## What this is and is not

It **is** an interpolation between two measured endpoints, with the rigid parts
kept rigid. Every frame between 0 and 1 is a geometric construction.

It is **not** a trajectory, a free energy, a mechanism, or a statement that the
protein passes through these conformations. There is no barrier here, no order
of events, no timescale. A real transition may go round a different way, pass
through an intermediate neither endpoint shows, or require a partial unfolding.
Nothing here would know. Every reply says so, because the picture is persuasive
and the number alone never carries the caveat.

What makes it an *accurate approximation* rather than a cartoon is a measurable
claim and is measured: domains stay rigid to their own fit rmsd, peptide bonds
stay within a stated tolerance of 3.8 Å (Cα) and 1.33 Å (C–N) at every frame,
no new atom clash appears that is in neither endpoint, and — where a third,
partially-shifted structure of the same protein exists — the path passes closer
to it than the straight line does. That last one is the only test that can fail
honestly, so it is the one that is run and recorded.

## Modules

Pure arithmetic, no three.js, no node built-ins: they run in the browser, in
node under `tools/check.mjs`, and in the server agent through
`web/src/agent/core.js`.

### `web/src/core/align.js` — pair by sequence

```js
alignSequences(seqA, seqB, options?) -> {
  pairs,        // [[i, j], ...] indices into the two sequences, ascending
  identity,     // fraction over aligned positions, 0..1
  aligned,      // count of paired positions
  gaps,         // number of gap openings
  score,
}

matchChains(from, to, options?) -> {
  chains: [{ from, to, from_id, to_id, identity, aligned, length_from, length_to }],
  pairs,        // [[fromResidueIndex, toResidueIndex], ...] over every matched chain
  identity,     // over all pairs
  unmatched_from, unmatched_to,   // chain ids with no partner
  note,
}
```

Needleman–Wunsch, affine gaps, BLOSUM62. Chains are matched greedily on
alignment score, best pair first, so a two-chain open state against a one-chain
closed state matches the right one rather than A to A by position. Residue
indices are indices into `structure.residues`, which is what `pairStructures`
wants.

`options`: `{ gapOpen = -11, gapExtend = -1, minIdentity = 0.6, kinds = [Kind.PROTEIN] }`.
Below `minIdentity` a chain pair is refused and named, because two different
proteins aligned at 20% identity will still produce an alignment and a morph.

### `morph.js` — `pairStructures(from, to, { on, pairs })`

One new option. `pairs` is a residue-index pairing from `matchChains`; given
one, the chain/number index is skipped and those pairs are used instead. Atom
matching within a pair, the superposition, the displacements and every returned
key are unchanged. Without `pairs` the old path runs exactly as before.

`pairing.paired_by` is `'sequence'` or `'number'` so a reply can say which.

### `web/src/core/domains.js` — find the rigid parts

```js
findDomains(from, to, pairing, options?) -> {
  domains: [{
    id,            // 1, 2, 3 ... largest first
    name,          // 'core' for the reference, else 'domain 2' (callers may rename)
    residues,      // [fromResidueIndex, ...]
    ranges,        // 'A1-29, A68-117, A161-214'
    size,          // residues
    fit_rmsd,      // Å, this domain fitted on itself between the two states
    gyration,      // Å, how compact it is
  }],
  reference,       // id of the domain everything else is measured against (the largest)
  motions: [{
    domain,        // id
    rotation,      // degrees about the screw axis, 0..180
    axis,          // unit vector, in the FROM structure's frame after superposition on the reference
    point,         // a point on the screw axis, same frame: axis + point draw the hinge
    screw,         // Å translated ALONG the axis: 0 is a pure hinge, large is a screw
    displacement,  // Å, mean Cα displacement of this domain after the reference superposition
    closure,       // Å, change in centre-to-centre distance to the reference domain (negative = closes)
    fit_rmsd,      // Å, what survives this domain's own fit: near 0 means it was carried, not reshaped
  }],
  hinges: [{ between, residues, label }],   // the residues in neither domain, between two along the chain
  linker,          // [fromResidueIndex, ...] in no domain at all
  unassigned,      // count
  method,
  thresholds,
  warnings,        // plain sentences: 'one domain only', 'domain 2 is not compact', ...
}
```

Method, and why this one. A rigid body preserves all of its internal distances,
so the signal is the distance-difference matrix over paired Cα:
`Δ(i,j) = |d_ij(from) − d_ij(to)|`. Residues of one domain have Δ ≈ 0 to each
other and Δ large to the other domain. Seeds are taken along the chain, grown by
adding the residue whose worst Δ to the set stays under tolerance, then refined
by iterative Kabsch refit — fit the set, drop what deviates by more than
`k × rms`, refit, until it stops changing (the `robustSuperpose` discipline
already in `shift.js`, for the same reason: a plain least-squares fit is dragged
by the residues being measured). Domains are taken largest first; what is left
over after no seed can grow past `minSize` is linker.

Deterministic — no random seeding, no k-means — so the same pair gives the same
domains every run, which a test can depend on.

`options` / `thresholds`:
`{ tolerance = 1.5 (Å, Δ within a domain), minSize = 20, maxDomains = 6, cutoffFloor = 1.0, cutoffK = 2.5, maxIterations = 50, minFit = 1.2 }`.

A single domain is a legitimate answer and says the two states differ by a
rigid-body placement or by nothing. It is reported as a warning rather than
forced into two.

### `web/src/core/transition.js` — the path

```js
buildTransition(from, to, pairing, decomposition, options?) -> transition
frameAt(transition, t, out?) -> { x, y, z, fraction }       // reuses `out`
transitionQuality(transition, fractions?) -> {
  method,
  frames: [{ fraction, worst_ca, worst_ca_at, mean_ca, worst_peptide, new_clashes, worst_clash }],
  worst_ca, mean_ca, new_clashes,      // over every frame checked
  note,
}
compareMethods(from, to, pairing, decomposition) -> { screw: quality, linear: quality, verdict }
```

`options.method` is `'screw'` (default) or `'linear'`.

Linear is `morphInto`, unchanged, kept beside the new path so the improvement is
a difference of two numbers rather than a claim.

Screw: each domain's transform between the two states is decomposed into a screw
— a rotation of θ about an axis, plus a translation along that axis (Chasles).
At fraction t the domain is rotated by tθ about that same axis and translated
t·d along it. Every atom of a domain therefore travels an arc, the domain's
internal geometry is exact at every frame, and at t = 1 it lands on the other
state to within the domain's own `fit_rmsd`.

Residues in no domain are carried by a blend: the screw transforms of the
flanking domains, weighted by how far along the linker the residue sits
(smoothstep), composed as quaternion slerp for the rotation and lerp for the
point and the pitch. **Each residue is moved as a rigid body** by its own
transform, so every bond, angle and chirality *inside* a residue is exact at
every frame and only the peptide bonds between residues can strain — which is
exactly what `transitionQuality` measures.

A blend alone is not enough, and the first build of this measured why. A lobe
turning 54° is joined to the core by one to three residues — MBP's hinge is the
single residue A111 — so neighbouring residues get very different transforms and
the peptide between them is not strained but torn: 9.26 Å off a 3.8 Å Cα–Cα bond
on MBP, against the straight line's 2.67. So the blend is only a starting guess,
and it is followed by a **relaxation**: iterative projection (SHAKE-style, no
matrices) over the residues in no domain, with the domains as anchors, restoring
each Cα–Cα and C–N length to the value interpolated between the two deposits'
own lengths — not to a textbook 3.8 and 1.33, so that a real deviation is not
"corrected" into a different geometry. Each correction moves a residue as a
rigid body. Domain atoms are never touched, which is asserted in the tests.
That took MBP from 9.26 Å to 0.33.

This runs at 21 keyframes inside `buildTransition` (1–6 ms), each free residue's
answer kept as a quaternion and a translation and slerped between keyframes, so
a residue is exactly rigid at every fraction and not only on a keyframe. The
error from interpolating between keyframes is measured and printed: 0.000 to
0.013 Å. `frameAt` is then 0.013–0.042 ms a frame.

When the relaxation cannot converge — the anchors further apart than n linker
residues can span, the rule `link_lobes` already states ((n+1) × 3.8 Å) — the
frame is not quietly returned torn. `relaxation.unreachable` is set and a plain
sentence names the residues and the two distances.

A residual correction makes the ends exact: whatever a domain's rigid motion
does not explain is faded in atom by atom with `smoothstep(t)`, so t = 0 is the
from state and t = 1 is the to state, atom for atom, with the error pushed into
the middle where it is small and reported (`remainder_rmsd`). Atoms with no
partner (a side chain one state lacks, a ligand) ride along with their residue's
transform rigidly, which is the honest thing for them to do.

### `web/data/known-states.json` + `web/src/core/knownstates.js` — the other state

One curated table, read by the page and by Python. Entries are what the
literature says, with the source named; nothing is invented and nothing
unsourced carries a number.

```json
{
  "note": "...",
  "entries": [{
    "id": "adenylate-kinase",
    "protein": "Adenylate kinase",
    "organism": "Escherichia coli",
    "mechanism": "one sentence in plain words",
    "states": [
      {"pdb_id": "4AKE", "chain": "A", "label": "open", "ligand": null, "note": "apo"},
      {"pdb_id": "1ANK", "chain": "A", "label": "closed", "ligand": "AMP, AMP-PNP"}
    ],
    "hold_still": "chain A and resi 1-29+68-117+161-214",
    "published": {"what": "...", "value": "...", "source": "..."},
    "source": "PDB entry titles + <citation>"
  }]
}
```

```js
knownPartners(pdbId) -> [{ entry, state, partners: [...] }]     // '4AKE' -> the 1ANK row
knownEntry(id) -> entry
listKnown() -> entries
```

Pure lookup, no fetch. The search that is not a lookup — "find me other entries
of this sequence" — is `web/src/io/partners.js`:

```js
searchPartners(sequence, options?) -> [{ pdb_id, identity, title, ligands, method, resolution }]
```

RCSB `sequence` service at ≥ 90% identity, then each candidate is fetched,
paired and superposed, and they are ranked by Cα rmsd: the *most different*
entry of the same sequence is the best candidate for the other state. Entries
under about 1 Å rmsd are the same state again and are labelled as such rather
than hidden, because "there is no other state deposited" is an answer.

## Interface

Motion tab, "Two states", rebuilt as a guided flow and renamed "Conformational
shift": find the other state, what moved, animate, show. With one structure open
it offers the other state; with two it pairs them; with a pairing it shows the
domains, the hinge axis drawn through the molecule, and a slider with Play.
Nothing it does is destructive — the coordinates as loaded are snapshotted once
and Reset puts them back, which is checked by comparing the arrays.

The Inspect tab carries one quiet line when the open structure is in the table —
*4AKE is the open state of adenylate kinase. Show the shift to 1ANK (closed) →* —
because that is the whole feature in one press for the commonest case. For a
protein that is not in the table the same press lives in the Motion tab, and the
Motion tab now opens on this landscape whenever two open structures are the same
protein by sequence, or the one open structure has a curated partner.

Two colourings come with it: by rigid domain (the picture that explains the
mechanism) and by distance moved, on an absolute scale so a small shift is not
painted as hot as a large one.

**One structure animates, alone.** While a shift is on screen the 3D viewer
hides the other state and every polymer chain of the first that was not in the
comparison — "only what was compared", on by default, and a tick-box away from
off. The reason is that nothing moves those chains: they are not in the pairing,
so every frame leaves them exactly where the file put them, and a lobe standing
perfectly still beside one that swings 25 Å reads as a part of the protein that
does not move. Which chains were compared is read from `chains.chains` by chain
*index*. The first version read `chains.copies`, a key that only
`representativeChains` writes — and the curated offers name the chains, so the
match is restricted before it runs and no copy is ever listed. On the one pair
the feature leads with, 4AKE's chain B therefore stayed on screen and the panel
also called it a numbering problem. Both were found by opening the page, with
every suite green; both are now mutation-tested in `check_shift_ui.mjs`.

`tools/check_shift_ui.mjs` builds the real panel on a fake DOM with a stand-in
viewer and presses its buttons: 122 checks, fourteen of them mutation-tested
against a deliberately broken copy of `web/`.

## Agent surface

Three tools, on both agents, on the usual contract: same arguments, the same
refusals word for word (`tools/check_agent.mjs` compares them),
`tools/export_agent_tools.py` regenerated, playbook
`web/skills/known-conformational-shift/` and the long manuals in
`web/skills/tool-manuals-shift-reference/`.

* **`other_states`** — the curated row, then entries of the same sequence from
  the RCSB, each labelled "same sequence, state unknown until paired". "There is
  no other state deposited" is one of the answers and is said as a sentence.
* **`conformational_shift`** — the analysis: how the residues paired, the copies
  set aside, the domains with their ranges and fits, each moving domain's
  rotation, axis, point, screw and closure, the hinges, what moves most, and the
  path quality for both methods.
* **`shift_frame`** — one frame of the path written to the workspace as a
  structure file, so the shift composes with `stereochemistry`,
  `structure_energy` and `measure_structure`. Its description says, in capitals,
  that measuring an intermediate frame measures the construction and not the
  protein.

`compare_states` keeps its job — two files of a *design* whose core you name —
and now says so, pointing here for deposited pairs.

The round trip is tested rather than assumed, in both agents:
`other_states('4AKE')` → `conformational_shift` on the partner and chain that
reply offered → 214 residues, 3 domains, LID 54.53° → `shift_frame` at 0.5 →
that file through `measure_structure` and `stereochemistry`.

Adding three tools did not fit the prompt budget, which was 99.6% full. The
three long manuals moved to the reference above, `compare_states` and
`scan_landscape` were condensed into theirs, and the owner then re-baselined the
three ratchets in `tools/check_agent.py` from 36,000/50,000/5,000 to
37,500/53,000/5,300, with the reason recorded there.

## What has actually run

Measured on 24 December 2026, on this Mac, in node. `docs/status.md` is the
short record; this is the long one, including the results that came out flat.

### The rotations, against the literature

`node tools/check_known_shifts.mjs` runs all 20 curated pairs through the whole
pipeline — pair by sequence, collapse the copies, find the domains, measure the
motion. 20 of 20 produce an answer; 60 checks pass. Where a published number
exists for the same two entries:

| pair | found here | published | source |
|---|---|---|---|
| glutamine-binding protein 1GGG→1WDN | 56.4° | 55.7° (DynDom, same two entries) | Biophys J 97:2541 (2009), PMID 19883597 |
| maltose-binding protein 1OMP→1ANF | 36.0°, screw −0.8 Å | 35° hinge + 8° twist | Sharff 1992, PMID 1420181 |
| adenylate kinase 4AKE→1ANK, LID | 54.5° | ~51.8° | the AK transition literature |
| alcohol dehydrogenase 8ADH→6ADH | 9.7° | 10° | Colonna-Cesari 1986, PMID 3771574 |

Domain boundaries land on the published hinges rather than near them: GlnBP's
two domains part at 88/89 and 182/183 against a published hinge of 87–89 and
181–184; MBP's single hinge residue is A111 and the screw axis passes 2.1 Å
from its Cα; adenylate kinase's largest domain holds 126 of the 133 residues of
the quoted core.

Two conventions exist for the adenylate kinase split and they disagree. The
commonly quoted one is CORE 1–29/68–117/161–214, NMP 30–67, LID 118–167; the one
in `known-states.json` is Beckstein 2009's CORE 1–29/60–121/160–214, NMP 30–59,
LID 122–159. The search here finds A118–157 for the LID, which is the first
convention's boundary. Neither is wrong; they are different papers, and the
table cites the one it uses.

Also measured, because each was a quiet failure waiting to happen:

* **Crystallographic copies.** 4AKE and 1ANK are both dimers in the asymmetric
  unit. Compared whole, they report 22.3 Å rmsd and name a chain-B residue as
  the biggest mover; one copy of each molecule reports 7.2 Å and names A149,
  inside the LID. The 22.3 Å is how two copies sit in two crystals.
* **Pairing by sequence against pairing by number.** On all seven cached pairs
  that agree on their numbering, the two give the *same* pairs, label for label
  — which is the only correctness reference available, since the numbering is
  trustworthy there. On the same protein renumbered the way a different
  construct would be (+500, chain renamed), pairing by number refuses outright
  and pairing by sequence takes all 370 residues at an rmsd of 0.000 Å.
* **Two chains of one deposit.** F1-ATPase's βTP and βE are chains F and E of
  1BMF; restricted to those chains the search finds the C-terminal domain
  rotating 28.7°.

### The path, against structures nobody built it from

`node tools/validate_shifts.mjs` takes the two endpoints, builds the path, and
asks of every OTHER deposit of the same protein how close the path passes to
it. The control is the one that matters: the closer of the two endpoints. A
path whose nearest point is no better than simply picking the nearer endpoint
has said nothing about the middle.

**Maltose-binding protein, 1OMP→1ANF, 17 further deposits.** The path passes
closer than the nearer endpoint for 13 of 17. Measured on the moving lobe after
superposing on the core — the number the claim is actually about — 1DMB is 0.39 Å
from the path and 1.07 Å from the nearer endpoint, 1MPC 0.30 against 0.70, 2H25
3.38 against 5.87. The interpolation passes through the region the intermediate
structures occupy.

**Adenylate kinase, 4AKE→1ANK, 25 further deposits: inconclusive, and that is
the result.** 23 of the 25 sit at one end of the path or the other (closest
approach at t = 0.00 or 1.00), where every interpolation agrees by construction.
The deposited ensemble for this protein is bimodal — open or closed, nothing in
between — so it cannot tell two paths apart. Nothing was concluded from it.

**Rigid domains against a straight line** barely registers in this test: over
the MBP ensemble the screw path is closer for 8 and further for 3 on the lobe
measure, with identical medians, and over AK it is a wash. That is expected
rather than disappointing. Two paths with the same endpoints differ *in the
middle*, and the middle is where almost nothing is deposited.

So the case for the screw path rests on what is measurable about the frames
themselves, and there it is not close. `node tools/check_transition.mjs`, worst
departure of a bonded consecutive Cα pair from the length the two deposits
themselves have, over fractions 0.25/0.5/0.75:

| pair | rigid domains | straight line | new clashes |
|---|---|---|---|
| maltose-binding protein 1OMP/1ANF | **0.33 Å** | 2.67 Å | 268 vs 382 |
| lactoferrin 1LFH/1LFG | **0.18 Å** | 1.96 Å | 608 vs 1197 |
| LAO-binding protein 2LAO/1LST | **0.14 Å** | 0.49 Å | 121 vs 389 |
| adenylate kinase 4AKE/1ANK | **0.45 Å** | 0.65 Å | 445 vs 625 |

The straight line's failure is not a wobble, it is geometry, and it can be
predicted exactly: a rigid lobe rotated by θ has its chord shortened by
cos(θ/2) at the midpoint. On a test case built by turning calmodulin's C lobe
through exactly 40°, the straight line shortens the lobe's internal distances to
**0.939692** of their length where cos(20°) is **0.939693** — six figures — while
the screw path changes them by 2.3 × 10⁻⁶ Å. That is what "the intermediate
frames are a cartoon" means quantitatively, and it is the part a slider shows.

The same test recovers the planted 40° rotation as 40.00°, its axis direction to
a cosine of 1.000000, and a point on its axis to 0.0058 Å.

### What has not been done

* **Side chains turn their own chi bonds; the backbone does not yet.** The
  first version interpolated every atom in Cartesian space, and at the midpoint
  side chains collapsed: 179 of the 2919 covalent bonds that are a bond in
  BOTH deposits were more than 20 % wrong at t = 0.5, A36 ARG CZ-NH1 shrank
  from 1.33 Å to 0.17, and MolProbity clashscore for chain A went 15.6 -> 134.9
  -> 14.4 across the path. `web/src/core/sidechains.js` now carries every atom
  that is not N, CA or C on its residue's own frame and rotates it about its
  own chi bonds -- the carbonyl oxygen included, about CA-C with psi -- so bond
  lengths and angles are the deposit's exactly, at every frame, by
  construction. Measured after: **1** bond of 2919 over 20 % wrong (a proline
  ring pucker at 77 %), ARG36's guanidinium 1.34 Å, clashscore **15.6 -> 54.9
  -> 14.4**, new clashes in the quality harness 422 -> 209 against the straight
  line's unchanged 544. Over all 20 curated pairs: 4645 broken bonds of 107871
  (4.31 %) -> 428 (0.40 %). The endpoints did not move and the straight line is
  bit-identical, which is what makes the comparison between the two paths worth
  printing. Cost: 0.041 -> 0.18 ms a frame for the largest pair, still 5695 fps.
* **What is left is the backbone frame.** N, CA and C are still placed by the
  domain screw plus the Cartesian remainder, so in a pair whose transition is
  very far from rigid the N-CA and CA-C bonds can still be pulled: 137 of the
  remaining 428 are in 1SU4->1IWO, the calcium pump, and the frame distortion
  drags the carbonyl with it. The showcase pairs are clean -- 4AKE->1AKE 2
  bonds, 1OMP->1ANF 3, 1BMF 1. The fix is the same idea once more: place each
  residue's N, CA and C as a rigid triangle fitted onto their remainder
  targets. Not done, because it moves atoms the relaxation has already placed
  and would need the backbone measures re-proved.
* **The midpoint still clashes between residues, and always will.** 54.9 is not
  15. The remaining overlaps are whole side chains passing through each other
  as the domains swing (A1 MET CE against A3 ILE HD11, 1.79 Å), which no
  interpolation between two endpoints can avoid without repacking at each
  frame. An intermediate frame is still not a structural model.
* No frame has been through a force field; "no new clashes" is a 2.2 Å
  heavy-atom criterion, not a validation.
* The curated table is 20 proteins, each checked against the deposited titles
  and the primary literature. Nine carry a published number; eleven deliberately
  carry none, because none could be verified from a source that could be read.
* Seen in a browser on 26 Dec, on the live site and on a local copy: one press
  from Inspect builds the whole shift, the slider and Play animate the cartoon
  in the 3D viewer (0 → 1 → back, ping-pong) with no console error, and the
  three agent tools run in the page. All six representations follow the path:
  measured on the rendered geometry rather than on the coordinates, sampling
  the vertex and instance arrays at fraction 0 and fraction 1 — cartoon 21.3 Å
  of travel at the furthest sample, trace 21.6, ball-and-stick 21.4, sticks
  21.4, space-fill 20.9, and the surface remeshed (1432 samples against 1425).
  What that pass did *not* cover: any pair but 4AKE→1ANK and 1OMP→1ANF, and any
  browser but Chrome.
