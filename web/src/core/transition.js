// The path between two measured states: what the slider actually drags along.
//
// `morph.js` pairs two states, superposes them, and walks every atom down a
// straight line from one to the other. The endpoints of that walk are
// crystallography; the middle is a cartoon, and the cartoon is the part people
// look at. A straight line takes two atoms that swing around each other through
// the chord instead of the arc, so halfway through a 40 degree lobe swing every
// distance across that lobe is shorter by cos(20 degrees) -- six per cent, which
// is a lobe that visibly shrinks and springs back, peptide bonds that compress
// by a fifth of an Angstrom, and side chains that pass through each other on the
// way.
//
// A hinge does not do that. A hinge turns a rigid lobe about an axis. So this
// file takes the rigid parts somebody else has already found, works out what
// rigid motion carries each one from the first state to the second, and
// decomposes that motion into the only form it can take: a rotation through some
// angle about some axis, plus a slide along that same axis (Chasles' theorem --
// so the decomposition is a fact about the motion, not a model of it). At
// fraction t the lobe is turned by t of the angle and slid t of the way along.
// Every atom then travels an arc, and every distance inside the lobe is the
// distance it has in both crystal structures, at every frame in between.
//
// WHAT THIS IS NOT, and the reason every reply says so: it is a geometric
// construction between two measured endpoints. It is not a trajectory. There is
// no timescale here, no barrier, no order of events, no energy of any kind, and
// no claim that the protein ever occupies the frames in between. A real
// transition may go round the other way, swing one lobe before the other, pass
// through an intermediate that neither endpoint shows, or need a piece of the
// chain to come apart first. Nothing in this file would know. The picture is
// persuasive and the caveat does not survive being looked at, so the numbers
// come with it: `transitionQuality` measures how much the construction strains
// the chain, frame by frame, and `compareMethods` prints the straight line's
// numbers beside it -- because "better than a straight line" has to be a
// difference between two measured numbers rather than a claim in a header.
//
// The quiet failures each part is here to prevent:
//
//   **The chord.** Measured, not asserted. Both paths run through the same
//   quality harness and both are printed. If the screw path comes out worse on
//   a real pair, the table says so and the number stands.
//
//   **A residue bent in the middle.** Every *residue* is its own rigid body with
//   its own screw, never a bag of atoms on separate straight lines, so no frame
//   can show a stretched C-N bond inside a residue, a flattened ring or an
//   inverted Calpha. What is left over -- the part of a residue that genuinely
//   has a different shape in the two crystal structures, a flipped rotamer -- is
//   the only thing interpolated atom by atom, and that is the smallest it can be
//   while both ends still match the crystal exactly.
//
//   **Ends that do not match the crystal.** A domain fitted on itself lands near
//   the other state, not on it: 1.4 to 2.1 Å of adenylate kinase's displacement
//   survives its own best domain fit. Left alone, the slider would jump at t = 1
//   from the construction to the real structure. So each residue's own rigid fit
//   onto its second-state position is folded into its screw, and the atom-by-atom
//   remainder is faded in with smoothstep(t): zero at t = 0, all of it at t = 1,
//   half of it in the middle.
//
//   That last sentence used to end "half of it in the middle WHERE IT IS SMALL",
//   and for the backbone it is: 1.22 A mean over adenylate kinase's 856 paired
//   backbone atoms. For side chains it is not -- 1.92 A mean, worst 8.19 -- and
//   half of a rotamer change is a side chain inside itself. See sidechains.js:
//   every atom that is not N, CA or C is now carried on its own residue frame
//   and turned about its own chi bonds, so the only thing still interpolated
//   atom by atom is the backbone, plus the 0.30 A rms the rebuild cannot reach.
//
//   **An axis through the origin.** The point a screw returns on its axis is only
//   defined up to sliding along that axis, and for a body that does not rotate it
//   is not defined at all -- the equation that fixes it, (I - R)c = v, is
//   singular at R = I. Taking zero would put the blended axis of a linker next to
//   a stationary core through the coordinate origin, hundreds of Angstrom away,
//   and fling that linker across the screen. Every axis point is therefore slid
//   to the point on its own axis nearest the thing being carried -- which changes
//   no frame at all, since sliding along the axis is exactly cancelled by the
//   rotation -- and the blend between two of them is weighted by how much each
//   body actually turns, so a body with no real axis contributes none of it.
//
//   **Atoms with nowhere to go.** A side chain one state lacks, a ligand only one
//   state has, a metal, a water, a second copy of the chain the domain finder
//   said nothing about. Every atom is in exactly one body and the build refuses
//   to finish if the bodies do not account for all of them -- otherwise they sit
//   at the origin, in the middle of everything, and read as a clash rather than
//   as a bug.
//
//   **A chain torn at the hinge.** A lobe turning 54 degrees is often joined to
//   the core by one residue -- maltose binding protein's hinge is A111. Blending
//   the two screws across it by position alone gives that one residue a transform
//   neither neighbour agrees with, and the peptide bonds on both sides are pulled
//   apart: 2.6 Å off the length both deposits give them, which is not a strained
//   bond but a broken chain. So the blend is only a starting guess. The residues
//   in no domain are then relaxed back onto the bond lengths the two deposits
//   themselves have for them, as rigid bodies, against the domains held fixed.
//   Where no amount of relaxing can help -- n residues of chain reach at most
//   (n + 1) x 3.8 Å and the two ends are further apart than that -- the frame is
//   not returned as though it were a chain: the residues are named in
//   `relaxation.unreachable` and in `warnings`.
//
//   **A frame per drag event.** `frameAt` writes into a buffer the caller owns.
//   Three Float32Arrays per frame is garbage nobody needs; morph.js says the same
//   thing for the same reason.
//
// Pure arithmetic, ES modules, no three.js and no node built-ins: it runs in the
// browser, in node under tools/check_transition.mjs, and in the server agent
// through web/src/agent/core.js.

import { Kind } from './structure.js';
import { planSideChains, applySideChains, measureResidual } from './sidechains.js';
import { ELEMENT_H } from './elements.js';
import { kabschRotation } from './landscape.js';
import { CA_BOND } from './morph.js';
import { SpatialGrid } from './grid.js';

export class TransitionError extends Error {}

/** A trans peptide C-N bond, the second yardstick after morph.js's 3.8 Å Calpha. */
export const PEPTIDE_BOND = 1.33;

/** Heavy atoms closer than this are on top of each other. */
export const CLASH = 2.2;

// How far either side of a bond still counts as that bond. The Calpha figure is
// morph.js's, for morph.js's reason: consecutive residue numbers are not proof of
// a bond, and a pair that is not a bond at both ends of the path would report the
// chain break in the input, every frame, as though this path had caused it.
const CA_SLACK = 0.8;
const PEPTIDE_SLACK = 0.3;

// Below this a rotation is a translation. The axis point runs off to infinity as
// the angle goes to zero, and 6e-5 degrees over a 50 Å body moves an atom by
// 5e-5 Å, which nobody can see and the remainder absorbs.
const TINY_ANGLE = 1e-6;

// Past this the axis point is so far away that the arithmetic that puts it there
// has lost its meaning along with its precision; the motion is a translation.
const FAR_AXIS = 1e9;

const BACKBONE = new Set(['N', 'CA', 'C', 'O']);

/**
 * Build the path between two states, given the rigid parts.
 *
 * `pairing` is `pairStructures`'s output and `decomposition` is `findDomains`'s.
 * All that is read from the decomposition is which residues belong to which
 * domain and which domain is the reference. Each domain's screw is recomputed
 * here from the paired atoms rather than taken from `decomposition.motions`,
 * because what has to be applied is the whole transform and not just its axis,
 * and because recomputing it means the two files cannot quietly disagree about
 * which frame the axis was measured in.
 *
 * Everything is built in the frame `pairing.transform` puts `from` in -- the same
 * frame `morphInto` starts from, which is what lets `method: 'linear'` reproduce
 * it to the last bit. That matters more than it looks: a domain's screw depends
 * on the frame the first state is measured in, so a pairing superposed on
 * something other than the reference domain gives axes in a frame that is
 * nobody's rest frame. That case is detected and named in `warnings` rather than
 * quietly corrected, because correcting it would mean ignoring the pairing the
 * caller built.
 */
export function buildTransition(from, to, pairing, decomposition, options = {}) {
  for (const key of Object.keys(options || {})) {
    if (key !== 'method') {
      throw new TransitionError(`unknown option \`${key}\`. buildTransition takes \`method\` `
        + "only, which is 'screw' (default) or 'linear'.");
    }
  }
  const method = options.method === undefined ? 'screw' : options.method;
  if (method !== 'screw' && method !== 'linear') {
    throw new TransitionError(`\`method\` is 'screw' or 'linear', not ${JSON.stringify(method)}.`);
  }
  if (!from || !to || !Array.isArray(from.residues) || !Array.isArray(to.residues)) {
    throw new TransitionError('buildTransition takes two parsed structures; it was given '
      + 'something else.');
  }
  if (!pairing || !pairing.atoms || !pairing.atoms.from || !pairing.transform
      || !Array.isArray(pairing.residues)) {
    throw new TransitionError('buildTransition needs the pairing object from pairStructures '
      + '(it reads `atoms`, `residues` and `transform`).');
  }

  const atomCount = from.atomCount;
  const residueCount = from.residues.length;

  // The first state carried into the second's frame. Every body below moves
  // atoms out of this buffer, and it is the frame at t = 0.
  const base = {
    x: new Float32Array(atomCount),
    y: new Float32Array(atomCount),
    z: new Float32Array(atomCount),
  };
  {
    const { matrix, fromCentre, toCentre } = pairing.transform;
    for (let i = 0; i < atomCount; i++) {
      const px = from.x[i] - fromCentre[0];
      const py = from.y[i] - fromCentre[1];
      const pz = from.z[i] - fromCentre[2];
      base.x[i] = matrix[0][0] * px + matrix[0][1] * py + matrix[0][2] * pz + toCentre[0];
      base.y[i] = matrix[1][0] * px + matrix[1][1] * py + matrix[1][2] * pz + toCentre[1];
      base.z[i] = matrix[2][0] * px + matrix[2][1] * py + matrix[2][2] * pz + toCentre[2];
    }
  }

  // from-atom -> to-atom, for the remainder and for the quality harness's "was
  // this pair already this close in the other state" test.
  const partner = new Int32Array(atomCount).fill(-1);
  const slot = new Int32Array(atomCount).fill(-1);
  for (let k = 0; k < pairing.atoms.from.length; k++) {
    partner[pairing.atoms.from[k]] = pairing.atoms.to[k];
    slot[pairing.atoms.from[k]] = k;
  }
  const entryOf = new Array(residueCount).fill(null);
  for (const entry of pairing.residues) entryOf[entry.index] = entry;

  const warnings = [];
  const parts = [];
  const domains = [];
  let free = [];
  let blended = 0;
  let carried = 0;

  if (method === 'linear') {
    // morph.js's path, through this file's machinery so that both methods hand
    // the quality harness the same kind of frame. One body that does nothing and
    // a remainder that is the whole motion, faded in linearly: that is
    // `morphInto` written out. tools/check_transition.mjs pins the two together
    // bit for bit, so the comparison below cannot drift into comparing the screw
    // path against something that is no longer the app's straight line.
    parts.push({
      first: 0,
      last: atomCount - 1,
      carrier: { axis: [0, 0, 1], angle: 0, pitch: 0, point: [0, 0, 0] },
    });
  } else {
    const given = decomposition && Array.isArray(decomposition.domains)
      ? decomposition.domains : null;
    if (!given || !given.length) {
      throw new TransitionError('the screw path needs a decomposition with at least one domain '
        + '(findDomains returns `domains` and `reference`). With no rigid parts there is nothing '
        + "to carry rigidly; use method: 'linear' to get the straight line instead.");
    }

    // Which domain each residue belongs to, by its index in `from.residues`.
    const domainOf = new Int32Array(residueCount).fill(-1);
    for (let d = 0; d < given.length; d++) {
      const name = given[d].id === undefined ? d + 1 : given[d].id;
      for (const r of given[d].residues || []) {
        if (!(r >= 0 && r < residueCount)) {
          throw new TransitionError(`domain ${name} names residue index ${r}, which is not a `
            + `residue of the first structure (it has ${residueCount}). The decomposition and the `
            + 'structure do not match.');
        }
        if (domainOf[r] >= 0 && domainOf[r] !== d) {
          throw new TransitionError(`residue index ${r} is in two domains at once. A residue in `
            + 'two rigid bodies would be carried by whichever one was built last, silently.');
        }
        domainOf[r] = d;
      }
    }

    let reference = 0;
    if (decomposition.reference !== undefined && decomposition.reference !== null) {
      reference = given.findIndex((d) => d.id === decomposition.reference);
      if (reference < 0) {
        throw new TransitionError(`the decomposition names domain ${decomposition.reference} as `
          + 'the reference, and there is no domain with that id.');
      }
    } else {
      let best = -1;
      for (let d = 0; d < given.length; d++) {
        const size = (given[d].residues || []).length;
        if (size > best) { best = size; reference = d; }
      }
      warnings.push('the decomposition named no reference domain, so the largest one is used, and '
        + 'anything the domain finder could not place rides with it.');
    }
    if (given.length === 1) {
      warnings.push('one domain only: the two states differ by a rigid-body placement, or by '
        + 'nothing the domain finder could see, and every frame here is that one body turning.');
    }

    // Each domain's screw, from its own paired backbone atoms. Backbone rather
    // than every atom because a rotamer flip is not a domain motion, and a dozen
    // flipped side chains would drag the fit the whole lobe is carried by. A
    // domain with no backbone -- a ligand somebody called a domain -- falls back
    // to whatever atoms it has.
    const screws = [];
    for (let d = 0; d < given.length; d++) {
      const moving = [];
      const fixed = [];
      const spare = [[], []];
      let residues = 0;
      for (const entry of pairing.residues) {
        if (domainOf[entry.index] !== d) continue;
        residues++;
        for (let k = 0; k < entry.atoms; k++) {
          const a = pairing.atoms.from[entry.first + k];
          const b = pairing.atoms.to[entry.first + k];
          const p = [base.x[a], base.y[a], base.z[a]];
          const q = [to.x[b], to.y[b], to.z[b]];
          spare[0].push(p); spare[1].push(q);
          if (!BACKBONE.has(from.atomName[a])) continue;
          moving.push(p); fixed.push(q);
        }
      }
      const fellBack = moving.length < 3;
      const mv = fellBack ? spare[0] : moving;
      const fx = fellBack ? spare[1] : fixed;
      const label = given[d].name
        || `domain ${given[d].id === undefined ? d + 1 : given[d].id}`;
      if (mv.length < 3) {
        throw new TransitionError(`${label} has ${mv.length} paired atoms, and three are needed to `
          + 'fit a rigid body. Either the domain is smaller than the pairing, or the residues it '
          + 'names did not pair between the two states.');
      }
      const screw = screwBetween(mv, fx);
      screw.point = nearestOnAxis(screw, centroidOf(mv));
      screws.push(screw);
      let sum = 0;
      const point = [0, 0, 0];
      for (let i = 0; i < mv.length; i++) {
        applyScrew(screw, 1, mv[i], point);
        sum += (point[0] - fx[i][0]) ** 2 + (point[1] - fx[i][1]) ** 2 + (point[2] - fx[i][2]) ** 2;
      }
      domains.push({
        id: given[d].id === undefined ? d + 1 : given[d].id,
        name: label,
        kind: d === reference ? 'reference' : 'domain',
        residues,
        carried_residues: 0,
        rotation: round((screw.angle * 180) / Math.PI, 2),
        screw: round(screw.pitch, 2),
        axis: screw.axis.map((v) => round(v, 4)),
        point: screw.point.map((v) => round(v, 2)),
        fit_rmsd: round(Math.sqrt(sum / mv.length), 3),
        fitted_on: mv.length,
        fitted: fellBack ? 'every paired atom' : 'backbone atoms',
      });
    }

    // One carrier screw per residue. Domains carry their own; a run of residues
    // between two domains is blended across; a tail with one domain beside it
    // rides with that one; anything with no domain anywhere in its chain -- a
    // ligand chain, a water, a second copy of the protein nobody decomposed --
    // rides with the reference, which is the most defensible place to put
    // something there is no information about, and is counted so that nobody
    // mistakes it for a result.
    const carrier = new Array(residueCount).fill(null);
    for (let r = 0; r < residueCount; r++) {
      if (domainOf[r] >= 0) carrier[r] = screws[domainOf[r]];
    }
    let r = 0;
    while (r < residueCount) {
      if (domainOf[r] >= 0) { r++; continue; }
      const chain = from.residues[r].chainIndex;
      let end = r;
      while (end + 1 < residueCount && domainOf[end + 1] < 0
             && from.residues[end + 1].chainIndex === chain) end++;
      let before = -1;
      for (let k = r - 1; k >= 0; k--) {
        if (from.residues[k].chainIndex !== chain) break;
        if (domainOf[k] >= 0) { before = domainOf[k]; break; }
      }
      let after = -1;
      for (let k = end + 1; k < residueCount; k++) {
        if (from.residues[k].chainIndex !== chain) break;
        if (domainOf[k] >= 0) { after = domainOf[k]; break; }
      }
      const run = end - r + 1;
      for (let i = r; i <= end; i++) {
        if (before >= 0 && after >= 0 && before !== after) {
          // Weighted by how far along the linker the residue sits. Smoothstep
          // rather than a straight ramp so that the first and last residues of a
          // linker move with the domains they are bonded to instead of starting
          // to turn at once and straining both peptide bonds at the joints.
          const s = smoothstep((i - r + 1) / (run + 1));
          carrier[i] = blendScrews(screws[before], screws[after], s,
            residueCentroid(from, base, i));
          blended++;
        } else {
          const host = before >= 0 ? before : (after >= 0 ? after : reference);
          carrier[i] = screws[host];
          domains[host].carried_residues++;
          carried++;
        }
      }
      r = end + 1;
    }

    // One body per residue, carried by its domain's screw or by the blend.
    //
    // Two things were tried first and measured, and both are worse, which is why
    // the plain shared screw is what is here. Composing each residue's own rigid
    // fit into its screw and turning that takes adenylate kinase's worst Calpha
    // departure from 0.5 Å to 3.0, worse than the straight line: a correction of
    // an Angstrom moves the composite screw's *axis* by about an Angstrom, and
    // under a 50 degree turn an axis an Angstrom out of place puts an atom most
    // of an Angstrom out of place halfway round, in a direction that differs from
    // one residue to the next. Fitting only the backbone, or capping the
    // correction at 5, 10 or 20 degrees, is no better than leaving it out on the
    // worst-Calpha measure and worse on every other one. So the domain's screw is
    // shared by every residue of the domain, which keeps the domain exactly
    // rigid, and what is left over is faded in atom by atom.
    const relaxable = freeResidues(from, to, base, domainOf, partner);
    let previous = null;
    for (let i = 0; i < residueCount; i++) {
      const res = from.residues[i];
      if (previous && previous.carrier === carrier[i] && previous.last === res.start - 1
          && !relaxable.has(i) && !relaxable.has(previous.residue)) {
        // An unpaired run -- waters, a ligand chain -- riding the same screw with
        // nothing to relax. One body instead of hundreds.
        previous.last = res.end;
        continue;
      }
      const part = { first: res.start, last: res.end, carrier: carrier[i], residue: i };
      if (relaxable.has(i)) {
        part.free = true;
        part.centroid = residueCentroid(from, base, i);
      }
      parts.push(part);
      previous = part;
    }
    free = parts.filter((part) => part.free);
  }

  // Every atom in exactly one body, or the build does not finish. An atom in no
  // body is never written, and sits wherever the caller's buffer last had it --
  // at the origin in a fresh one, in the middle of everything, reading as a clash
  // rather than as a bug.
  {
    let placed = 0;
    let next = 0;
    for (const part of parts) {
      if (part.first !== next) {
        throw new TransitionError(`the rigid bodies do not tile the atoms: body at ${part.first} `
          + `follows one that ended at ${next - 1}. Atoms in no body would sit at the origin.`);
      }
      next = part.last + 1;
      placed += part.last - part.first + 1;
    }
    if (placed !== atomCount) {
      throw new TransitionError(`${atomCount - placed} of ${atomCount} atoms were left out of every `
        + 'rigid body, and would sit at the origin in every frame.');
    }
  }

  const transition = {
    method,
    from, to, pairing, decomposition,
    base, parts, partner, slot, free,
    atom_count: atomCount,
    paired_atoms: pairing.atoms.from.length,
    unpaired_atoms: atomCount - pairing.atoms.from.length,
    linear: method === 'linear',
    bodies: parts.length,
    domains,
    linker_residues: blended,
    carried_residues: carried,
    remainder: null,
    side_chains: null,
    side_chain_mask: null,
    warnings,
  };

  // What each paired atom is still short of once its body has gone all the way:
  // the part of this residue that is genuinely a different shape in the two
  // crystal structures, which no rigid motion can account for. Faded in with
  // smoothstep(t) -- linearly for the straight line, which is what makes the
  // straight line the straight line.
  {
    const scratch = {
      x: new Float32Array(atomCount), y: new Float32Array(atomCount), z: new Float32Array(atomCount),
    };
    placeBodies(transition, 1, scratch);
    const n = pairing.atoms.from.length;
    // Double rather than single precision: the straight line is
    // `base + t * (to - base)` and morph.js computes that difference in double.
    // Rounding the stored difference to single costs 2e-6 Å, which nobody can
    // see and which is enough to stop `method: 'linear'` being identical to
    // morphInto -- and being identical to it is the whole point of keeping it.
    const remainder = new Float64Array(3 * n);
    let sum = 0;
    let worst = 0;
    for (let k = 0; k < n; k++) {
      const a = pairing.atoms.from[k];
      const b = pairing.atoms.to[k];
      const dx = to.x[b] - scratch.x[a];
      const dy = to.y[b] - scratch.y[a];
      const dz = to.z[b] - scratch.z[a];
      remainder[3 * k] = dx; remainder[3 * k + 1] = dy; remainder[3 * k + 2] = dz;
      const d2 = dx * dx + dy * dy + dz * dz;
      sum += d2;
      if (d2 > worst) worst = d2;
    }
    transition.remainder = remainder;
    transition.remainder_rmsd = round(n ? Math.sqrt(sum / n) : 0, 3);
    transition.remainder_worst = round(Math.sqrt(worst), 3);
  }

  // Blend, then relax. The blend alone tears the chain where a lobe turning 54
  // degrees meets the core across one or two residues -- on maltose binding
  // protein's N-terminal tail it left a Calpha pair 2.6 Å off the 3.8 it has in
  // both deposits, which is not a strained bond but a broken chain. The blend is
  // only a starting guess; what makes the frames a chain is pulling the free
  // residues back onto the bond lengths the two deposits themselves have.
  transition.relaxation = method === 'screw' && free.length
    ? relax(transition, from, to, base)
    : null;
  if (transition.relaxation) {
    for (const sentence of transition.relaxation.warnings) warnings.push(sentence);
  }

  // Side chains turn their own bonds rather than being dragged atom by atom.
  // See web/src/core/sidechains.js: the remainder above is mostly a rotamer
  // that differs between the two deposits, and half of a rotamer change is not
  // half a side chain -- it is a side chain inside itself. The residual left
  // after the rebuild is measured here, by doing the rebuild at w = 1 against
  // a frame whose backbone has already arrived, and only that is faded in.
  if (method === 'screw') {
    const plan = planSideChains(from, to, pairing);
    if (plan) {
      transition.side_chains = plan;
      const mask = new Uint8Array(pairing.atoms.from.length);
      for (const k of plan.covered) mask[k] = 1;
      transition.side_chain_mask = mask;
      const arrived = measureResidual(plan, frameAt(transition, 1), to);
      transition.side_chain_residual_rms = round(arrived.rms, 3);
      transition.side_chain_residual_worst = round(arrived.worst, 3);
      transition.side_chain_residues = plan.residue_count;
      transition.side_chain_chis = plan.chi_count;
    }
  }

  if (method === 'screw') {
    const ref = domains.find((d) => d.kind === 'reference');
    if (ref && (Math.abs(ref.rotation) > 5 || ref.fit_rmsd > 2)) {
      warnings.push(`the pairing was not superposed on ${ref.name}: in this frame the reference `
        + `domain itself turns ${ref.rotation} degrees on the way, and ${ref.fit_rmsd} Å of its `
        + 'displacement survives its own fit. Every axis here is then measured in a frame that is '
        + 'nobody\'s rest frame, so they are not the hinge axes anyone would draw. Superpose the '
        + 'pairing on the reference domain\'s residues.');
    }
    for (const d of domains) {
      if (d.fit_rmsd > 1.2) {
        warnings.push(`${d.name} does not move rigidly: ${d.fit_rmsd} Å of its displacement `
          + 'survives its own best fit, so carrying it as one rigid body is an approximation of '
          + 'that size. Its atoms still arrive exactly, because the leftover is faded in across '
          + 'the middle frames, but a bond inside this domain can be pulled on the way and the '
          + 'relaxation does not touch it: the decomposition said this part would not change '
          + 'shape, and it does.');
      }
    }
  }

  transition.note = method === 'linear'
    ? 'the straight line: every paired atom walks the chord from one state to the other. Kept here '
      + 'so that the screw path can be compared against it rather than merely claimed to be better '
      + 'than it. The frames in between are not conformations the protein passes through.'
    : 'each rigid part is carried along its own screw axis -- a rotation about the axis plus a '
      + 'slide along it -- so every domain keeps the shape it has in both crystal structures at '
      + 'every frame, and the residues in no domain are pulled back onto the bond lengths the two '
      + 'structures themselves give them. What is interpolated atom by atom is only the '
      + `${transition.remainder_rmsd} Å rms by which the two structures disagree about the shape of `
      + 'a residue -- a turned side chain, mostly -- which is the least any construction with these '
      + 'two endpoints can interpolate. This is a geometric construction between two measured '
      + 'endpoints: not a trajectory, no timescale, no barrier, no order of events. A real '
      + 'transition may go round another way or through an intermediate neither endpoint shows, '
      + 'and nothing here would know.';

  return transition;
}

/**
 * The frame at fraction `t`, written into `out` if it fits.
 *
 * A slider calls this on every drag event, so it allocates nothing when handed a
 * buffer: one small matrix per rigid body, then one pass over the atoms.
 */
export function frameAt(transition, t, out = null) {
  if (!transition || !transition.parts || !transition.remainder) {
    throw new TransitionError('frameAt takes the object buildTransition returned.');
  }
  const f = Math.max(0, Math.min(1, Number(t) || 0));
  const n = transition.atom_count;
  const frame = out && out.x && out.x.length === n && out.y && out.z ? out : {
    x: new Float32Array(n), y: new Float32Array(n), z: new Float32Array(n),
  };
  const w = transition.linear ? f : smoothstep(f);
  placeBodies(transition, f, frame);

  const remainder = transition.remainder;
  const paired = transition.pairing.atoms.from;
  const owned = transition.side_chain_mask;
  for (let k = 0; k < paired.length; k++) {
    if (owned && owned[k]) continue;        // the rebuild below places this one
    const a = paired[k];
    frame.x[a] += w * remainder[3 * k];
    frame.y[a] += w * remainder[3 * k + 1];
    frame.z[a] += w * remainder[3 * k + 2];
  }
  // After the backbone, never before it: a side chain is hung off its own
  // placed N, CA and C.
  applySideChains(transition.side_chains, frame, w);
  frame.fraction = f;
  return frame;
}

/**
 * How much the construction strains the chain, frame by frame.
 *
 * Three measures, because three different things can go wrong and each of them
 * reads as success if only the other two are looked at:
 *
 *   Consecutive Calpha atoms are 3.8 Å apart in any real protein, so how far a
 *   frame departs from 3.8 is how much of the picture is invented. This is
 *   morph.js's `strain`, per frame, with the mean beside the worst.
 *
 *   The peptide C-N bond is 1.33 Å and is the bond that actually breaks in a bad
 *   morph: a Calpha pair can sit a respectable 3.8 Å apart with the peptide
 *   between them pulled out to 2.
 *
 *   New clashes: heavy atoms on top of each other in the middle that are not on
 *   top of each other in either endpoint. Only the new ones, because a crystal
 *   structure has close contacts of its own and counting those would report the
 *   input.
 *
 * Only pairs that are a bond at BOTH endpoints are counted, which is morph.js's
 * rule for morph.js's reason. The endpoints are worth measuring too and are not
 * in the default: at t = 0 and t = 1 these numbers are the crystal structures'
 * own, and they are what "zero" means for the frames in between.
 *
 * Run once, not per drag. The clash scan builds a spatial grid over the frame
 * (web/src/core/grid.js, the hash bond perception uses) and walks each atom's
 * own neighbourhood, which is linear in the atom count rather than quadratic --
 * 3000 atoms squared is four and a half million pairs a frame, and that would be
 * felt even here.
 */
export function transitionQuality(transition, fractions = [0.25, 0.5, 0.75]) {
  if (!transition || !transition.parts) {
    throw new TransitionError('transitionQuality takes the object buildTransition returned.');
  }
  const list = (Array.isArray(fractions) ? fractions : [fractions]).map(Number);
  for (const f of list) {
    if (!(f >= 0 && f <= 1)) throw new TransitionError(`fraction ${f} is not between 0 and 1.`);
  }
  const bonds = bondLists(transition);
  const buffer = {
    x: new Float32Array(transition.atom_count),
    y: new Float32Array(transition.atom_count),
    z: new Float32Array(transition.atom_count),
  };

  const frames = [];
  let worstCa = 0;
  let worstCaAt = '';
  let meanSum = 0;
  let worstPeptide = 0;
  let mostClashes = 0;
  for (const f of list) {
    const frame = frameAt(transition, f, buffer);
    let worst = 0;
    let at = '';
    let sum = 0;
    for (const bond of bonds.ca) {
      const off = Math.abs(distance(frame, bond.a, bond.b) - CA_BOND);
      sum += off;
      if (off > worst) { worst = off; at = bond.label; }
    }
    const mean = bonds.ca.length ? sum / bonds.ca.length : 0;
    let peptide = 0;
    let peptideAt = '';
    for (const bond of bonds.peptide) {
      const off = Math.abs(distance(frame, bond.a, bond.b) - PEPTIDE_BOND);
      if (off > peptide) { peptide = off; peptideAt = bond.label; }
    }
    const clashes = newClashes(transition, frame);
    frames.push({
      fraction: f,
      worst_ca: round(worst, 3),
      worst_ca_at: at,
      mean_ca: round(mean, 3),
      worst_peptide: round(peptide, 3),
      worst_peptide_at: peptideAt,
      new_clashes: clashes.count,
      worst_clash: clashes.worst,
      worst_clash_at: clashes.at,
      bonds_checked: bonds.ca.length,
      peptides_checked: bonds.peptide.length,
    });
    if (worst > worstCa) { worstCa = worst; worstCaAt = at; }
    if (peptide > worstPeptide) worstPeptide = peptide;
    if (clashes.count > mostClashes) mostClashes = clashes.count;
    meanSum += mean;
  }

  const note = bonds.ca.length === 0
    ? `no bonded Calpha pair survives the both-endpoints test (${bonds.skipped_ca} consecutive `
      + 'pairs are not a bond in one state or the other), so nothing can be said about this path. '
      + 'The two structures are probably numbered differently, or broken into pieces.'
    : `over ${list.length} frame${list.length === 1 ? '' : 's'}, the worst consecutive Calpha pair `
      + `is ${round(worstCa, 2)} Å off the 3.8 Å it has in both crystal structures (at `
      + `${worstCaAt}), the worst peptide C-N is ${round(worstPeptide, 2)} Å off 1.33, and at its `
      + `worst ${mostClashes} heavy-atom pair${mostClashes === 1 ? '' : 's'} come within `
      + `${CLASH} Å that are not that close in either endpoint. ${bonds.ca.length} Calpha bonds `
      + `and ${bonds.peptide.length} peptide bonds were measurable; ${bonds.skipped_ca} `
      + 'consecutive pairs were skipped because they are not a bond at both ends of the path. '
      + 'These numbers are the frames\' geometry and not their likelihood: the path is a '
      + 'construction between two measured endpoints, and the protein is not claimed to pass '
      + 'through it.';

  return {
    method: transition.method,
    frames,
    worst_ca: round(worstCa, 3),
    worst_ca_at: worstCaAt,
    mean_ca: round(list.length ? meanSum / list.length : 0, 3),
    worst_peptide: round(worstPeptide, 3),
    new_clashes: mostClashes,
    bonds_checked: bonds.ca.length,
    bonds_skipped: bonds.skipped_ca,
    peptides_checked: bonds.peptide.length,
    note,
  };
}

/**
 * Both paths, both sets of numbers, and a sentence that names them.
 *
 * This is the whole claim of the screw path and the only form it is allowed to
 * take. If the straight line comes out better, the verdict says that.
 */
export function compareMethods(from, to, pairing, decomposition) {
  const screwPath = buildTransition(from, to, pairing, decomposition, { method: 'screw' });
  const linearPath = buildTransition(from, to, pairing, decomposition, { method: 'linear' });
  const screw = transitionQuality(screwPath);
  const linear = transitionQuality(linearPath);

  const same = Math.abs(screw.worst_ca - linear.worst_ca) < 0.005;
  const better = screw.worst_ca < linear.worst_ca;
  const head = same
    ? 'the two paths strain the chain equally: both leave a consecutive Calpha pair '
      + `${round(screw.worst_ca, 2)} Å off 3.8`
    : better
      ? `the screw path leaves the worst consecutive Calpha pair ${round(screw.worst_ca, 2)} Å off `
        + `3.8 Å against the straight line's ${round(linear.worst_ca, 2)} Å`
      : `the straight line leaves the worst consecutive Calpha pair ${round(linear.worst_ca, 2)} Å `
        + `off 3.8 Å against the screw path's ${round(screw.worst_ca, 2)} Å, so on this pair the `
        + 'screw path is the worse of the two, and that is worth understanding before it is used';
  const verdict = `${head}; worst peptide C-N ${round(screw.worst_peptide, 2)} against `
    + `${round(linear.worst_peptide, 2)} Å off 1.33; mean Calpha departure `
    + `${round(screw.mean_ca, 3)} against ${round(linear.mean_ca, 3)} Å; new heavy-atom clashes `
    + `${screw.new_clashes} against ${linear.new_clashes}. Measured at fractions `
    + `${screw.frames.map((f) => f.fraction).join(', ')} over ${screw.bonds_checked} Calpha bonds. `
    + 'Both paths are geometric constructions between the same two measured endpoints; neither is '
    + 'a trajectory and neither says the protein passes through these frames.';

  return { screw, linear, verdict };
}

/* ------------------------------------------------------------------- bodies */

/**
 * Put every body where fraction `f` puts it: a domain along its screw, a relaxed
 * free residue from its keyframes. The atom-by-atom remainder is not added here,
 * because the relaxation moves bodies and a remainder is not a body's to move:
 * frameAt adds it afterwards, and the relaxation adds it only to look at.
 *
 * Allocation-free on purpose: two scratch buffers held on the transition, filled
 * and composed in place. A slider at 60 fps calls this sixty times a second, and
 * a 3x4 matrix per body per frame is a few thousand short-lived arrays a second
 * for no reason at all.
 */
function placeBodies(transition, f, frame) {
  const { base, parts } = transition;
  const bx = base.x; const by = base.y; const bz = base.z;
  const fx = frame.x; const fy = frame.y; const fz = frame.z;
  const a = transition.__a || (transition.__a = new Float64Array(12));
  for (let p = 0; p < parts.length; p++) {
    const part = parts[p];
    let use = a;
    if (part.keys) keysInto(part, f, a);
    else screwInto(part.carrier, f, a);
    const m00 = use[0]; const m01 = use[1]; const m02 = use[2];
    const m10 = use[3]; const m11 = use[4]; const m12 = use[5];
    const m20 = use[6]; const m21 = use[7]; const m22 = use[8];
    const tx = use[9]; const ty = use[10]; const tz = use[11];
    for (let i = part.first; i <= part.last; i++) {
      const x = bx[i]; const y = by[i]; const z = bz[i];
      fx[i] = m00 * x + m01 * y + m02 * z + tx;
      fy[i] = m10 * x + m11 * y + m12 * z + ty;
      fz[i] = m20 * x + m21 * y + m22 * z + tz;
    }
  }
  return frame;
}

/** A screw at fraction `f` as a 3x4 affine, written into `out[12]`. */
function screwInto(screw, f, out) {
  const ux = screw.axis[0]; const uy = screw.axis[1]; const uz = screw.axis[2];
  const a = screw.angle * f;
  const c = Math.cos(a); const s = Math.sin(a); const k = 1 - c;
  const m00 = k * ux * ux + c; const m01 = k * ux * uy - s * uz; const m02 = k * ux * uz + s * uy;
  const m10 = k * ux * uy + s * uz; const m11 = k * uy * uy + c; const m12 = k * uy * uz - s * ux;
  const m20 = k * ux * uz - s * uy; const m21 = k * uy * uz + s * ux; const m22 = k * uz * uz + c;
  const px = screw.point[0]; const py = screw.point[1]; const pz = screw.point[2];
  const slide = f * screw.pitch;
  out[0] = m00; out[1] = m01; out[2] = m02;
  out[3] = m10; out[4] = m11; out[5] = m12;
  out[6] = m20; out[7] = m21; out[8] = m22;
  out[9] = px + slide * ux - (m00 * px + m01 * py + m02 * pz);
  out[10] = py + slide * uy - (m10 * px + m11 * py + m12 * pz);
  out[11] = pz + slide * uz - (m20 * px + m21 * py + m22 * pz);
  return out;
}

/**
 * A relaxed body's placement at fraction `f`, from its keyframes.
 *
 * The relaxation is run at 21 fixed fractions inside buildTransition and each
 * free residue's answer is kept as a rotation and a translation, not as
 * coordinates: between two keyframes the rotation is slerped and the translation
 * lerped, so the residue is still exactly rigid at every fraction in between and
 * only its bond lengths to its neighbours are a chord's worth off. Over a
 * twentieth of the path that is at most 0.013 Å on the four pairs in
 * tools/check_transition.mjs, which prints it rather than assuming it.
 */
function keysInto(part, f, out) {
  const keys = part.keys;
  const span = (keys.length / 7) - 1;
  const s = f * span;
  let k = Math.floor(s);
  if (k >= span) k = span - 1;
  const alpha = s - k;
  const i = k * 7;
  const j = i + 7;
  const q = slerp(
    [keys[i], keys[i + 1], keys[i + 2], keys[i + 3]],
    [keys[j], keys[j + 1], keys[j + 2], keys[j + 3]],
    alpha,
  );
  const tx = keys[i + 4] + (keys[j + 4] - keys[i + 4]) * alpha;
  const ty = keys[i + 5] + (keys[j + 5] - keys[i + 5]) * alpha;
  const tz = keys[i + 6] + (keys[j + 6] - keys[i + 6]) * alpha;
  const w = q[0]; const x = q[1]; const y = q[2]; const z = q[3];
  const m00 = 1 - 2 * (y * y + z * z); const m01 = 2 * (x * y - w * z);
  const m02 = 2 * (x * z + w * y);
  const m10 = 2 * (x * y + w * z); const m11 = 1 - 2 * (x * x + z * z);
  const m12 = 2 * (y * z - w * x);
  const m20 = 2 * (x * z - w * y); const m21 = 2 * (y * z + w * x);
  const m22 = 1 - 2 * (x * x + y * y);
  const c = part.centroid;
  out[0] = m00; out[1] = m01; out[2] = m02;
  out[3] = m10; out[4] = m11; out[5] = m12;
  out[6] = m20; out[7] = m21; out[8] = m22;
  out[9] = c[0] + tx - (m00 * c[0] + m01 * c[1] + m02 * c[2]);
  out[10] = c[1] + ty - (m10 * c[0] + m11 * c[1] + m12 * c[2]);
  out[11] = c[2] + tz - (m20 * c[0] + m21 * c[1] + m22 * c[2]);
  return out;
}

/* ---------------------------------------------------------------- relaxing */

/** How many fractions the relaxation is solved at. */
const KEYFRAMES = 21;

/** Å. A bond this far off is not something anybody can see. */
const RELAX_TOLERANCE = 0.02;

const RELAX_SWEEPS = 2000;

// Taking each correction one and four fifths of the way rather than exactly all
// of the way. Projecting one bond at a time undoes a little of the bond before
// it, so the sweeps creep towards the answer rather than arriving; over-shooting
// cancels most of that creep. Measured on these four pairs, the worst case falls
// from 1563 sweeps to about 200, and the frames it converges to are the same
// ones -- it is the same answer, reached sooner. Anything at or past 2 diverges.
const OVER_RELAX = 1.8;

/**
 * The residues the relaxation is allowed to move: in no domain, and holding at
 * least one bond that is a bond in both deposits.
 *
 * The second half matters as much as the first. A crystallographic copy that
 * `representativeChains` set aside is in no domain either, and so is every water:
 * 4AKE has 214 such residues against 8 real linker ones. They have no bond to
 * anybody that both deposits agree on, so the relaxation has nothing to say
 * about them -- and making each of them its own rigid body would be two hundred
 * bodies and two hundred sets of keyframes to carry nothing.
 */
function freeResidues(from, to, base, domainOf, partner) {
  const free = new Set();
  const bonded = (a, b, length, slack) => {
    if (a < 0 || b < 0) return false;
    const pa = partner[a];
    const pb = partner[b];
    if (pa < 0 || pb < 0) return false;
    const first = Math.hypot(base.x[b] - base.x[a], base.y[b] - base.y[a], base.z[b] - base.z[a]);
    const second = Math.hypot(to.x[pb] - to.x[pa], to.y[pb] - to.y[pa], to.z[pb] - to.z[pa]);
    return Math.abs(first - length) <= slack && Math.abs(second - length) <= slack;
  };
  for (let i = 0; i < from.residues.length; i++) {
    if (domainOf[i] >= 0) continue;
    const res = from.residues[i];
    if (res.kind !== Kind.PROTEIN || res.ca < 0) continue;
    for (const j of [i - 1, i + 1]) {
      if (j < 0 || j >= from.residues.length) continue;
      const other = from.residues[j];
      if (other.kind !== Kind.PROTEIN || other.chainIndex !== res.chainIndex) continue;
      if (Math.abs(other.seq - res.seq) !== 1) continue;
      const [a, b] = j < i ? [other, res] : [res, other];
      if (bonded(a.ca, b.ca, CA_BOND, CA_SLACK)
          || bonded(a.c, b.n, PEPTIDE_BOND, PEPTIDE_SLACK)) { free.add(i); break; }
    }
  }
  return free;
}

/**
 * Pull the free residues back onto the bond lengths the two deposits have.
 *
 * Iterative projection, in the manner of SHAKE: take each bond in turn, work out
 * how far it is from where it should be, and move the residues on either side of
 * it to fix exactly that one bond; go round again until nothing is left to fix.
 * No matrices and no minimiser: it is a hundred or two atoms and tens to a few
 * hundred sweeps, a few milliseconds for the whole path.
 *
 * Three things make this honest rather than a smoothing pass:
 *
 *   The target is not 3.8 Å and 1.33 Å. It is what *these two deposits* have for
 *   *this* bond, interpolated between them. A cis peptide, a real strained bond,
 *   a slightly long one at 1.6 Å: all of those are facts about the structures and
 *   correcting them to a textbook number would be inventing geometry.
 *
 *   Nothing in a domain moves. Every correction is split between the two
 *   residues of a bond in proportion to how free they are, and a domain residue
 *   is an anchor with no freedom at all. The domains are what the screw axes
 *   were measured from, so moving them would be moving the answer.
 *
 *   Each free residue moves as a RIGID body -- a translation of the whole
 *   residue plus a rotation about its own centroid, in the proportion a rigid
 *   body would actually respond in -- so no amount of relaxing can stretch a bond
 *   or invert a centre inside a residue.
 *
 * When it cannot converge the frame is not quietly returned as though it had.
 * The commonest reason is arithmetic rather than numerical: n residues of chain
 * reach at most (n + 1) x 3.8 Å, and if the two anchors are further apart than
 * that there is no chain that joins them. That is checked directly and named.
 */
function relax(transition, from, to, base) {
  const { parts, pairing, partner, slot, free } = transition;
  const bodyOfResidue = new Map();
  for (const part of free) bodyOfResidue.set(part.residue, part);

  // Every bond with a free residue on at least one side, with the length it has
  // in each deposit.
  const constraints = [];
  for (let i = 1; i < from.residues.length; i++) {
    const previous = from.residues[i - 1];
    const res = from.residues[i];
    if (res.kind !== Kind.PROTEIN || previous.kind !== Kind.PROTEIN) continue;
    if (res.chainIndex !== previous.chainIndex || res.seq !== previous.seq + 1) continue;
    const freeA = bodyOfResidue.get(i - 1) || null;
    const freeB = bodyOfResidue.get(i) || null;
    if (!freeA && !freeB) continue;
    const chain = from.chains[res.chainIndex];
    const label = `${chain ? chain.id : '?'}${res.seq}`;
    for (const [a, b, length, slack] of [
      [previous.ca, res.ca, CA_BOND, CA_SLACK],
      [previous.c, res.n, PEPTIDE_BOND, PEPTIDE_SLACK],
    ]) {
      if (a < 0 || b < 0) continue;
      const pa = partner[a];
      const pb = partner[b];
      if (pa < 0 || pb < 0) continue;
      const dFrom = Math.hypot(base.x[b] - base.x[a], base.y[b] - base.y[a], base.z[b] - base.z[a]);
      const dTo = Math.hypot(to.x[pb] - to.x[pa], to.y[pb] - to.y[pa], to.z[pb] - to.z[pa]);
      // A pair that is not this bond at both ends of the path is a chain break in
      // the input, and pulling it to 3.8 Å would be building a chain the
      // crystallographer did not see.
      if (Math.abs(dFrom - length) > slack || Math.abs(dTo - length) > slack) continue;
      constraints.push({ a, b, dFrom, dTo, freeA, freeB, label });
    }
  }

  // n residues of chain reach (n + 1) x 3.8 Å and no further.
  const unreachable = [];
  for (const run of linkerRuns(from, bodyOfResidue, base, to, partner)) {
    const reach = (run.residues.length + 1) * CA_BOND;
    const worst = Math.max(run.gapFrom, run.gapTo);
    if (worst > reach) {
      unreachable.push({
        between: run.between,
        residues: run.residues.length,
        gap: round(worst, 2),
        reach: round(reach, 2),
        note: `${run.residues.length} residue${run.residues.length === 1 ? '' : 's'} of chain `
          + `reach ${round(reach, 1)} Å and the two ends of this linker are ${round(worst, 1)} Å `
          + 'apart, so no chain joins them. The frames between are not a chain here.',
      });
    }
  }

  const n = transition.atom_count;
  const work = { x: new Float64Array(n), y: new Float64Array(n), z: new Float64Array(n) };
  const keys = free.map(() => new Float64Array(KEYFRAMES * 7));
  let worstError = 0;
  let worstAt = '';
  let mostSweeps = 0;
  let converged = true;

  for (let k = 0; k < KEYFRAMES; k++) {
    const f = k / (KEYFRAMES - 1);
    placeBodies(transition, f, work);
    let result = { worst: 0, at: '', sweeps: 0 };
    // The two ends are the deposits themselves, atom for atom: every constraint
    // is already exactly what it should be and relaxing is a no-op. Setting them
    // from the blend rather than from a fit of the relaxed coordinates is what
    // keeps t = 0 and t = 1 exact to the last bit.
    if (k > 0 && k < KEYFRAMES - 1) {
      result = sweep(work, constraints, f, transition.remainder, slot);
    }
    for (let b = 0; b < free.length; b++) store(keys[b], k, free[b], base, work);
    if (result.worst > worstError) { worstError = result.worst; worstAt = result.at; }
    if (result.sweeps > mostSweeps) mostSweeps = result.sweeps;
    if (result.worst > RELAX_TOLERANCE) converged = false;
  }
  for (let b = 0; b < free.length; b++) free[b].keys = keys[b];

  const residues = free.map((part) => part.residue);
  const atoms = free.reduce((sum, part) => sum + (part.last - part.first + 1), 0);
  const warnings = [];
  for (const entry of unreachable) warnings.push(entry.note);
  if (!converged && !unreachable.length) {
    warnings.push(`the free residues could not be pulled onto the deposits' own bond lengths: `
      + `${round(worstError, 2)} Å is still left at ${worstAt} after ${RELAX_SWEEPS} sweeps. The `
      + 'frames in between are strained there by that much, and the picture should not be read as '
      + 'a chain at that residue.');
  }
  return {
    residues,
    atoms,
    constraints: constraints.length,
    keyframes: KEYFRAMES,
    tolerance: RELAX_TOLERANCE,
    converged,
    worst_error: round(worstError, 3),
    worst_at: worstAt,
    sweeps: mostSweeps,
    unreachable,
    warnings,
    note: `${residues.length} residues in no domain were pulled back onto the bond lengths the two `
      + `deposits have for them, at ${KEYFRAMES} fractions, as rigid bodies against the domains `
      + `held fixed. ${converged ? `Everything came within ${RELAX_TOLERANCE} Å` : 'It did not '
        + 'converge everywhere; see the warnings'}. Nothing inside a domain was moved.`,
  };
}

/** The runs of free residues, with how far apart the anchors at their ends are. */
function linkerRuns(from, bodyOfResidue, base, to, partner) {
  const runs = [];
  let i = 0;
  while (i < from.residues.length) {
    if (!bodyOfResidue.has(i)) { i++; continue; }
    let end = i;
    while (end + 1 < from.residues.length && bodyOfResidue.has(end + 1)
           && from.residues[end + 1].chainIndex === from.residues[i].chainIndex) end++;
    const before = i - 1;
    const after = end + 1;
    const anchored = (r) => r >= 0 && r < from.residues.length
      && from.residues[r].kind === Kind.PROTEIN && from.residues[r].ca >= 0
      && !bodyOfResidue.has(r) && from.residues[r].chainIndex === from.residues[i].chainIndex;
    if (anchored(before) && anchored(after)) {
      const residues = [];
      for (let r = i; r <= end; r++) residues.push(r);
      const chain = from.chains[from.residues[i].chainIndex];
      const a = from.residues[before].ca;
      const b = from.residues[after].ca;
      const pa = partner[a];
      const pb = partner[b];
      runs.push({
        residues,
        between: `${chain ? chain.id : '?'}${from.residues[before].seq}-`
          + `${chain ? chain.id : '?'}${from.residues[after].seq}`,
        gapFrom: Math.hypot(base.x[b] - base.x[a], base.y[b] - base.y[a], base.z[b] - base.z[a]),
        gapTo: pa >= 0 && pb >= 0
          ? Math.hypot(to.x[pb] - to.x[pa], to.y[pb] - to.y[pa], to.z[pb] - to.z[pa]) : 0,
        anchors: [before, after],
      });
    }
    i = end + 1;
  }
  return runs;
}

/** One pass of projection over every constraint, repeated until it settles. */
function sweep(work, constraints, f, remainder, slot) {
  const weight = smoothstep(f);
  let worst = 0;
  let at = '';
  let sweeps = 0;
  for (let pass = 0; pass < RELAX_SWEEPS; pass++) {
    sweeps = pass + 1;
    worst = 0;
    at = '';
    for (const c of constraints) {
      const sa = slot[c.a];
      const sb = slot[c.b];
      const ox = sa >= 0 ? weight * remainder[3 * sa] : 0;
      const oy = sa >= 0 ? weight * remainder[3 * sa + 1] : 0;
      const oz = sa >= 0 ? weight * remainder[3 * sa + 2] : 0;
      const px = sb >= 0 ? weight * remainder[3 * sb] : 0;
      const py = sb >= 0 ? weight * remainder[3 * sb + 1] : 0;
      const pz = sb >= 0 ? weight * remainder[3 * sb + 2] : 0;
      const ax = work.x[c.a] + ox; const ay = work.y[c.a] + oy; const az = work.z[c.a] + oz;
      const bx = work.x[c.b] + px; const by = work.y[c.b] + py; const bz = work.z[c.b] + pz;
      const dx = bx - ax; const dy = by - ay; const dz = bz - az;
      const d = Math.hypot(dx, dy, dz);
      if (d < 1e-9) continue;
      const target = c.dFrom + (c.dTo - c.dFrom) * f;
      const error = d - target;
      if (Math.abs(error) > worst) { worst = Math.abs(error); at = c.label; }
      if (Math.abs(error) < RELAX_TOLERANCE * 0.25) continue;
      const nx = dx / d; const ny = dy / d; const nz = dz / d;
      const ka = c.freeA ? response(work, c.freeA, c.a, nx, ny, nz) : 0;
      const kb = c.freeB ? response(work, c.freeB, c.b, nx, ny, nz) : 0;
      if (ka + kb < 1e-12) continue;
      const mu = OVER_RELAX * error / (ka + kb);
      if (c.freeA) push(work, c.freeA, c.a, nx, ny, nz, mu);
      if (c.freeB) push(work, c.freeB, c.b, nx, ny, nz, -mu);
    }
    if (worst < RELAX_TOLERANCE) break;
  }
  return { worst, at, sweeps };
}

/**
 * How far an atom of a rigid body moves along `n` per unit of pull on it.
 *
 * A rigid body answers a pull at one of its atoms with a translation of the whole
 * body and a rotation about its centroid, in a proportion its own inertia sets.
 * Using that proportion rather than translating alone is what makes the sweeps
 * settle in tens rather than thousands: a pull on a peptide nitrogen at the end
 * of a residue mostly turns the residue.
 */
function response(work, part, atom, nx, ny, nz) {
  const c = bodyCentre(work, part);
  const rx = work.x[atom] - c[0]; const ry = work.y[atom] - c[1]; const rz = work.z[atom] - c[2];
  const cx = ry * nz - rz * ny; const cy = rz * nx - rx * nz; const cz = rx * ny - ry * nx;
  const mass = part.last - part.first + 1;
  const length = Math.hypot(cx, cy, cz);
  let k = 1 / mass;
  if (length > 1e-9) {
    const inertia = momentAbout(work, part, c, cx / length, cy / length, cz / length);
    if (inertia > 1e-9) k += (length * length) / inertia;
  }
  return k;
}

function push(work, part, atom, nx, ny, nz, mu) {
  const c = bodyCentre(work, part);
  const rx = work.x[atom] - c[0]; const ry = work.y[atom] - c[1]; const rz = work.z[atom] - c[2];
  const cx = ry * nz - rz * ny; const cy = rz * nx - rx * nz; const cz = rx * ny - ry * nx;
  const mass = part.last - part.first + 1;
  const shift = mu / mass;
  for (let i = part.first; i <= part.last; i++) {
    work.x[i] += shift * nx; work.y[i] += shift * ny; work.z[i] += shift * nz;
  }
  c[0] += shift * nx; c[1] += shift * ny; c[2] += shift * nz;
  const length = Math.hypot(cx, cy, cz);
  if (length < 1e-9) return;
  const ux = cx / length; const uy = cy / length; const uz = cz / length;
  const inertia = momentAbout(work, part, c, ux, uy, uz);
  if (inertia < 1e-9) return;
  const angle = (mu * length) / inertia;
  const cosine = Math.cos(angle); const sine = Math.sin(angle); const k = 1 - cosine;
  for (let i = part.first; i <= part.last; i++) {
    const x = work.x[i] - c[0]; const y = work.y[i] - c[1]; const z = work.z[i] - c[2];
    const dot = ux * x + uy * y + uz * z;
    work.x[i] = c[0] + x * cosine + (uy * z - uz * y) * sine + ux * dot * k;
    work.y[i] = c[1] + y * cosine + (uz * x - ux * z) * sine + uy * dot * k;
    work.z[i] = c[2] + z * cosine + (ux * y - uy * x) * sine + uz * dot * k;
  }
}

function bodyCentre(work, part) {
  if (part.centre) return part.centre;
  const out = [0, 0, 0];
  const n = part.last - part.first + 1;
  for (let i = part.first; i <= part.last; i++) { out[0] += work.x[i]; out[1] += work.y[i]; out[2] += work.z[i]; }
  part.centre = [out[0] / n, out[1] / n, out[2] / n];
  return part.centre;
}

function momentAbout(work, part, c, ux, uy, uz) {
  let sum = 0;
  for (let i = part.first; i <= part.last; i++) {
    const x = work.x[i] - c[0]; const y = work.y[i] - c[1]; const z = work.z[i] - c[2];
    const dot = ux * x + uy * y + uz * z;
    sum += x * x + y * y + z * z - dot * dot;
  }
  return sum;
}

/** Keep one free residue's relaxed placement as a rotation and a translation. */
function store(keys, k, part, base, work) {
  part.centre = null;
  const moving = [];
  const fixed = [];
  for (let i = part.first; i <= part.last; i++) {
    moving.push([base.x[i], base.y[i], base.z[i]]);
    fixed.push([work.x[i], work.y[i], work.z[i]]);
  }
  const offset = k * 7;
  const centre = centroidOf(fixed);
  if (moving.length < 3) {
    keys[offset] = 1; keys[offset + 1] = 0; keys[offset + 2] = 0; keys[offset + 3] = 0;
  } else {
    const q = quaternionOf(kabschRotation(moving, fixed).matrix);
    keys[offset] = q[0]; keys[offset + 1] = q[1];
    keys[offset + 2] = q[2]; keys[offset + 3] = q[3];
  }
  keys[offset + 4] = centre[0] - part.centroid[0];
  keys[offset + 5] = centre[1] - part.centroid[1];
  keys[offset + 6] = centre[2] - part.centroid[2];
}

function residueCentroid(from, base, index) {
  const res = from.residues[index];
  let x = 0; let y = 0; let z = 0;
  const n = res.end - res.start + 1;
  for (let i = res.start; i <= res.end; i++) { x += base.x[i]; y += base.y[i]; z += base.z[i]; }
  return [x / n, y / n, z / n];
}

/* -------------------------------------------------------------------- screws */

/**
 * The screw that carries `moving` onto `fixed`: rotation `angle` about unit
 * `axis` through `point`, plus `pitch` Å slid along that axis.
 */
function screwBetween(moving, fixed) {
  const { matrix } = kabschRotation(moving, fixed);
  const p = centroidOf(moving);
  const q = centroidOf(fixed);
  // The fit is y = R(x - p) + q, so written as y = Rx + v the translation is
  // q - Rp.
  const v = [
    q[0] - (matrix[0][0] * p[0] + matrix[0][1] * p[1] + matrix[0][2] * p[2]),
    q[1] - (matrix[1][0] * p[0] + matrix[1][1] * p[1] + matrix[1][2] * p[2]),
    q[2] - (matrix[2][0] * p[0] + matrix[2][1] * p[1] + matrix[2][2] * p[2]),
  ];
  return screwOf(matrix, v);
}

/** y = Rx + v, as a screw. */
function screwOf(matrix, v) {
  const [w, qx, qy, qz] = quaternionOf(matrix);
  const sin = Math.hypot(qx, qy, qz);
  const angle = 2 * Math.atan2(sin, Math.min(1, Math.max(-1, w)));
  const translation = () => {
    const length = Math.hypot(v[0], v[1], v[2]);
    const axis = length > 1e-12 ? [v[0] / length, v[1] / length, v[2] / length] : [0, 0, 1];
    return { axis, angle: 0, pitch: length, point: [0, 0, 0] };
  };
  if (angle < TINY_ANGLE) return translation();
  const axis = [qx / sin, qy / sin, qz / sin];
  const pitch = axis[0] * v[0] + axis[1] * v[1] + axis[2] * v[2];
  // Whatever is left of the translation once the slide along the axis is taken
  // out has to be produced by the rotation itself, and that is what fixes where
  // the axis sits: solving (I - R)c = v_perp for c across the axis.
  const perp = [v[0] - pitch * axis[0], v[1] - pitch * axis[1], v[2] - pitch * axis[2]];
  const half = 1 / Math.tan(angle / 2);
  const cross = [
    axis[1] * perp[2] - axis[2] * perp[1],
    axis[2] * perp[0] - axis[0] * perp[2],
    axis[0] * perp[1] - axis[1] * perp[0],
  ];
  const point = [
    0.5 * perp[0] + 0.5 * half * cross[0],
    0.5 * perp[1] + 0.5 * half * cross[1],
    0.5 * perp[2] + 0.5 * half * cross[2],
  ];
  if (!Number.isFinite(point[0] + point[1] + point[2])
      || Math.hypot(point[0], point[1], point[2]) > FAR_AXIS) return translation();
  return { axis, angle, pitch, point };
}

const SCRATCH = new Float64Array(12);

/** Where fraction `f` of `screw` puts the point `p`. Build time only. */
function applyScrew(screw, f, p, out) {
  const m = screwInto(screw, f, SCRATCH);
  out[0] = m[0] * p[0] + m[1] * p[1] + m[2] * p[2] + m[9];
  out[1] = m[3] * p[0] + m[4] * p[1] + m[5] * p[2] + m[10];
  out[2] = m[6] * p[0] + m[7] * p[1] + m[8] * p[2] + m[11];
  return out;
}

/**
 * Slide a screw's axis point to the point on the axis nearest `g`.
 *
 * Free: the rotation leaves its own axis alone, so sliding the point along it is
 * cancelled exactly, at every fraction and not merely at the ends. Worth doing
 * because the point is what gets interpolated when two screws are blended and
 * what gets drawn when somebody asks where the hinge is, and a point a thousand
 * Angstrom up the axis is useless for both.
 */
function nearestOnAxis(screw, g) {
  if (screw.angle < TINY_ANGLE) return [g[0], g[1], g[2]];
  const { axis, point } = screw;
  const d = (g[0] - point[0]) * axis[0] + (g[1] - point[1]) * axis[1] + (g[2] - point[2]) * axis[2];
  return [point[0] + d * axis[0], point[1] + d * axis[1], point[2] + d * axis[2]];
}

/**
 * A screw part of the way between two screws, as seen from `g`.
 *
 * Quaternion slerp for the rotation -- a lerp of two rotation matrices is not a
 * rotation, and a residue carried by one would be sheared -- and a plain lerp for
 * the axis point and the pitch.
 *
 * The lerp of the two points is weighted by how much each screw actually turns as
 * well as by s. A domain that barely rotates has no meaningful axis: the equation
 * that fixes where the axis sits is singular at R = I, so for a reference domain
 * superposed on itself the axis is wherever the last digits of the fit put it. An
 * unweighted lerp hands a linker beside such a domain a few per cent of that, and
 * a few per cent of a meaningless point is a blended axis a couple of Angstrom
 * off the hinge, which swings the residue visibly. Weighting by the angle sends
 * the point to whichever flank is really turning, keeps s = 0 and s = 1 exact
 * (where the other weight is zero as well), and needs no threshold to do it. On
 * the pairs in tools/check_transition.mjs it changes the worst bond by a
 * thousandth of an Angstrom: it is here for the case it rules out, not for the
 * numbers it moves.
 */
function blendScrews(a, b, s, g) {
  const qa = quaternionFrom(a.axis, a.angle);
  const qb = quaternionFrom(b.axis, b.angle);
  const q = slerp(qa, qb, s);
  const sin = Math.hypot(q[1], q[2], q[3]);
  const angle = 2 * Math.atan2(sin, Math.min(1, Math.max(-1, q[0])));
  const axis = sin > 1e-12 ? [q[1] / sin, q[2] / sin, q[3] / sin] : [0, 0, 1];
  const pa = nearestOnAxis(a, g);
  const pb = nearestOnAxis(b, g);
  const wa = (1 - s) * Math.abs(a.angle);
  const wb = s * Math.abs(b.angle);
  const total = wa + wb;
  const share = total > 1e-12 ? wb / total : s;
  return {
    axis,
    angle,
    pitch: a.pitch + (b.pitch - a.pitch) * s,
    point: [
      pa[0] + (pb[0] - pa[0]) * share,
      pa[1] + (pb[1] - pa[1]) * share,
      pa[2] + (pb[2] - pa[2]) * share,
    ],
  };
}

/** Rotation matrix -> quaternion, with w >= 0 so the angle is in [0, 180]. */
function quaternionOf(m) {
  const trace = m[0][0] + m[1][1] + m[2][2];
  let w; let x; let y; let z;
  if (trace > 0) {
    const r = Math.sqrt(1 + trace); const s = 0.5 / r;
    w = 0.5 * r;
    x = (m[2][1] - m[1][2]) * s; y = (m[0][2] - m[2][0]) * s; z = (m[1][0] - m[0][1]) * s;
  } else if (m[0][0] >= m[1][1] && m[0][0] >= m[2][2]) {
    const r = Math.sqrt(1 + m[0][0] - m[1][1] - m[2][2]); const s = 0.5 / r;
    x = 0.5 * r;
    w = (m[2][1] - m[1][2]) * s; y = (m[0][1] + m[1][0]) * s; z = (m[0][2] + m[2][0]) * s;
  } else if (m[1][1] >= m[2][2]) {
    const r = Math.sqrt(1 - m[0][0] + m[1][1] - m[2][2]); const s = 0.5 / r;
    y = 0.5 * r;
    w = (m[0][2] - m[2][0]) * s; x = (m[0][1] + m[1][0]) * s; z = (m[1][2] + m[2][1]) * s;
  } else {
    const r = Math.sqrt(1 - m[0][0] - m[1][1] + m[2][2]); const s = 0.5 / r;
    z = 0.5 * r;
    w = (m[1][0] - m[0][1]) * s; x = (m[0][2] + m[2][0]) * s; y = (m[1][2] + m[2][1]) * s;
  }
  if (w < 0) { w = -w; x = -x; y = -y; z = -z; }
  const n = Math.hypot(w, x, y, z) || 1;
  return [w / n, x / n, y / n, z / n];
}

function quaternionFrom(axis, angle) {
  const h = angle / 2;
  const s = Math.sin(h);
  return [Math.cos(h), axis[0] * s, axis[1] * s, axis[2] * s];
}

function slerp(a, b, s) {
  let bw = b[0]; let bx = b[1]; let by = b[2]; let bz = b[3];
  let dot = a[0] * bw + a[1] * bx + a[2] * by + a[3] * bz;
  // Antipodal quaternions are the same rotation; taking the long way round
  // would turn a linker the wrong way through three hundred degrees.
  if (dot < 0) { bw = -bw; bx = -bx; by = -by; bz = -bz; dot = -dot; }
  if (dot > 0.9995) {
    const w = a[0] + (bw - a[0]) * s;
    const x = a[1] + (bx - a[1]) * s;
    const y = a[2] + (by - a[2]) * s;
    const z = a[3] + (bz - a[3]) * s;
    const n = Math.hypot(w, x, y, z) || 1;
    return [w / n, x / n, y / n, z / n];
  }
  const theta = Math.acos(Math.min(1, dot));
  const sn = Math.sin(theta);
  const ca = Math.sin((1 - s) * theta) / sn;
  const cb = Math.sin(s * theta) / sn;
  return [a[0] * ca + bw * cb, a[1] * ca + bx * cb, a[2] * ca + by * cb, a[3] * ca + bz * cb];
}

/** 0 at 0, 1 at 1, flat at both ends. */
function smoothstep(s) {
  const t = Math.max(0, Math.min(1, s));
  return t * t * (3 - 2 * t);
}

/* ------------------------------------------------------------------ measures */

/**
 * The bonds worth measuring: the ones that are a bond at BOTH endpoints.
 *
 * Built once per transition and cached, because the alternative -- asking per
 * frame -- is the quadratic mistake morph.js's `strain` has a comment about.
 */
function bondLists(transition) {
  if (transition.__bonds) return transition.__bonds;
  const { from, to, base, partner } = transition;
  const ca = [];
  const peptide = [];
  let skipped = 0;
  for (let i = 1; i < from.residues.length; i++) {
    const previous = from.residues[i - 1];
    const res = from.residues[i];
    if (res.kind !== Kind.PROTEIN || previous.kind !== Kind.PROTEIN) continue;
    if (res.chainIndex !== previous.chainIndex) continue;
    if (res.seq !== previous.seq + 1) continue;          // a gap is not a bond
    const chain = from.chains[res.chainIndex];
    const label = `${chain ? chain.id : '?'}${res.seq}`;
    if (previous.ca >= 0 && res.ca >= 0
        && bothEnds(base, to, partner, previous.ca, res.ca, CA_BOND, CA_SLACK)) {
      ca.push({ a: previous.ca, b: res.ca, label });
    } else {
      skipped++;
    }
    if (previous.c >= 0 && res.n >= 0
        && bothEnds(base, to, partner, previous.c, res.n, PEPTIDE_BOND, PEPTIDE_SLACK)) {
      peptide.push({ a: previous.c, b: res.n, label });
    }
  }
  const bonds = { ca, peptide, skipped_ca: skipped };
  transition.__bonds = bonds;
  return bonds;
}

function bothEnds(base, to, partner, a, b, length, slack) {
  if (Math.abs(distance(base, a, b) - length) > slack) return false;
  const pa = partner[a];
  const pb = partner[b];
  if (pa < 0 || pb < 0) return false;
  return Math.abs(distance(to, pa, pb) - length) <= slack;
}

/**
 * Heavy-atom pairs on top of each other in this frame and in neither endpoint.
 *
 * Hydrogens are left out because one state usually has them and the other does
 * not, and waters because they are not interpolated at all -- they ride with
 * whatever is beside them, so a water in the path of a swinging lobe is an
 * artefact of having nowhere to put it and would drown the count.
 *
 * Skipping any pair that is close in either endpoint costs nothing and takes
 * care of every covalent bond for free: a bond is 1.5 Å in both states. What is
 * left is pairs this path invented. That includes pairs inside one residue, and
 * it is only the straight line that can invent one of those, because it really
 * does squeeze a residue by cos(theta/2) in the middle -- which is the thing
 * being measured, so it is counted.
 */
function newClashes(transition, frame) {
  const { from, to, base, partner } = transition;
  let heavy = transition.__heavy;
  if (!heavy) {
    const list = [];
    for (const res of from.residues) {
      if (res.kind === Kind.WATER) continue;
      for (let a = res.start; a <= res.end; a++) {
        if (from.element[a] === ELEMENT_H) continue;
        list.push(a);
      }
    }
    heavy = Int32Array.from(list);
    transition.__heavy = heavy;
  }
  if (heavy.length < 2) return { count: 0, worst: null, at: '' };

  const limit = CLASH * CLASH;
  const grid = new SpatialGrid(frame.x, frame.y, frame.z, heavy, 2.4);
  let count = 0;
  let worst = Infinity;
  let at = '';
  for (let k = 0; k < heavy.length; k++) {
    const a = heavy[k];
    const ax = frame.x[a]; const ay = frame.y[a]; const az = frame.z[a];
    grid.near(ax, ay, az, CLASH, (b) => {
      if (b <= a) return;
      const dx = frame.x[b] - ax; const dy = frame.y[b] - ay; const dz = frame.z[b] - az;
      const d2 = dx * dx + dy * dy + dz * dz;
      if (d2 >= limit) return;
      const ex = base.x[b] - base.x[a]; const ey = base.y[b] - base.y[a];
      const ez = base.z[b] - base.z[a];
      if (ex * ex + ey * ey + ez * ez < limit) return;
      const pa = partner[a];
      const pb = partner[b];
      if (pa >= 0 && pb >= 0) {
        const tx = to.x[pb] - to.x[pa]; const ty = to.y[pb] - to.y[pa];
        const tz = to.z[pb] - to.z[pa];
        if (tx * tx + ty * ty + tz * tz < limit) return;
      }
      count++;
      const d = Math.sqrt(d2);
      if (d < worst) { worst = d; at = `${labelOf(from, a)} - ${labelOf(from, b)}`; }
    });
  }
  return { count, worst: count ? round(worst, 2) : null, at };
}

function labelOf(structure, i) {
  const res = structure.residues[structure.residueIndex[i]];
  const chain = structure.chains[res.chainIndex];
  return `${chain ? chain.id : '?'}${res.seq} ${structure.atomName[i]}`;
}

/* --------------------------------------------------------------------- maths */

function distance(frame, a, b) {
  return Math.hypot(frame.x[b] - frame.x[a], frame.y[b] - frame.y[a], frame.z[b] - frame.z[a]);
}

function centroidOf(points) {
  const out = [0, 0, 0];
  for (const p of points) { out[0] += p[0]; out[1] += p[1]; out[2] += p[2]; }
  const n = Math.max(1, points.length);
  return [out[0] / n, out[1] / n, out[2] / n];
}

function round(value, digits) {
  if (value === null || !Number.isFinite(value)) return value;
  const scale = 10 ** digits;
  return Math.round(value * scale) / scale;
}
