// Which part moved, found in the coordinates instead of typed in by hand.
//
// Two crystal structures of one protein in two states -- 4AKE open, 1ANK closed
// -- and the thing somebody wants to see is neither of them. It is what moved:
// which lobe swung, about what axis, through what angle, and whether the rest
// held still. Everything else in this app that can answer that asks the user to
// supply the answer first. The Motion tab wants the residues to hold still, and
// the published core of adenylate kinase is 1-29, 68-117, 161-214: nobody
// opening the molecule for the first time knows that, and asking for it is
// asking for the answer.
//
// Three quiet failures, and this file exists for all three.
//
//   **The typed core.** Superposing on a selection somebody typed makes that
//   selection the core, whatever the coordinates say. Draw the line through the
//   middle of a single rigid body and a hinge appears there, with an angle, an
//   axis and a confident picture -- `morph.js` says the same thing at its foot
//   about a second state that was a rotation somebody typed. Found domains can
//   disagree with the person looking at them. A typed core never can.
//
//   **Two domains where there is one.** Any method asked for two lobes will
//   return two lobes. If the two states differ by a rigid-body placement, or by
//   nothing, the honest answer is one domain and a sentence saying so, and that
//   is what comes back here -- not a 3 degree hinge through the middle of a
//   bundle.
//
//   **The axis with no point on it.** A rotation angle and an axis direction are
//   two thirds of a hinge. Without a point on the line, a viewer draws the rod
//   wherever it likes, and a hinge drawn in the wrong place is a picture of a
//   mechanism that is not there. The point is the part that is easy to get
//   subtly wrong -- it is not the domain centre, and it is not the midpoint of
//   anything -- so it is derived from the transform (Chasles) and checked
//   against a known answer in tools/check_domains.mjs.
//
// Method. A rigid body keeps all of its own internal distances, so the signal
// is the distance-difference matrix over paired Ca:
// `D(i,j) = |d_ij(from) - d_ij(to)|`. Within one domain it is about zero, and
// between two domains that moved with respect to each other it is large. Seeds
// are taken along the chain, grown while the worst D from the set to the next
// residue stays under `tolerance`, then refined by iterative Kabsch refit -- fit
// the set, keep what lies within the cutoff, refit, until the set stops
// changing. That refinement is the `robustSuperpose` discipline already in
// `shift.js`, kept here for the same reason it was needed there: a plain
// least-squares fit is dragged by the residues being measured, so a lobe that
// swung 15 A pulls the core's fit toward itself and the core then reports some
// of the lobe's motion. It is also staged the same way, and the staging matters.
// The per-seed refit uses the tight `cutoffFloor` only; a set that straddles the
// hinge has a large rms, and a cutoff proportional to that rms would keep
// everything and hand back the whole protein as one domain -- which is exactly
// the failure `shift.js` records from its first attempt. Only the winning set
// relaxes to `max(cutoffFloor, cutoffK x rms)`, so a genuinely noisy domain is
// not cut down to the floor.
//
// Domains are taken largest first; what no seed can grow past `minSize` is
// linker. Deterministic -- no random seeding, no k-means -- so the same pair
// gives the same domains on every run and a test can depend on the answer.
//
// What this is not: a domain here is a quasi-rigid part of *this pair of
// states*, not a structural or evolutionary domain. Two halves of one fold that
// happen to move together are one domain, and one fold that breathes is two.
// That is the right definition for drawing the motion and the wrong one for
// annotating the protein.
//
// Pure arithmetic, no three.js, no node built-ins: it runs in the browser, in
// node under tools/check_domains.mjs, and in the server agent through
// web/src/agent/core.js.

import { Kind } from './structure.js';
import { kabschRotation } from './landscape.js';

export class DomainError extends Error {}

/** Every convention in one place; they are echoed back as `thresholds`. */
export const DEFAULTS = Object.freeze({
  tolerance: 1.5,        // A: the worst distance-difference allowed inside one domain
  minSize: 20,           // residues: smaller than this is linker, not a domain
  maxDomains: 6,
  cutoffFloor: 1.0,      // A: a Ca this close to the fit belongs, whatever the rms
  cutoffK: 2.5,          // x the set's own rms: how far out a Ca may sit and stay
  maxIterations: 50,
  minFit: 1.2,           // A: above this a "rigid" domain changed shape and is flagged
});

/** Seed window lengths, in paired residues along the chain. */
const SEED_LENGTHS = [4, 8, 16];

/** Fewer paired Ca than this and there is nothing to find. */
const MIN_PAIRED = 8;

/** The distance-difference matrix is n x n, so there is a size past which this refuses. */
const MAX_PAIRED = 4000;

/** A folded globule of N residues measures about 2.2 x N^0.38 A across. */
const RG_SCALE = 2.2;
const RG_POWER = 0.38;
const RG_SLACK = 1.8;          // x that, before a domain counts as not compact

/** Below this many degrees there is no usable axis of rotation, only a direction. */
const ROTATION_FLOOR = 1e-3;

/** An axis this many molecule-radii away is a slide, not a hinge anybody can draw. */
const AXIS_REACH = 3;

/** Past this share of the paired residues in no domain, the domains are the minority. */
const LINKER_SHARE = 3;

/**
 * The quasi-rigid domains of a pair of states, and the screw motion of each.
 *
 * `pairing` is what `pairStructures(from, to)` returns. Its superposition is
 * ignored: the frame here is set by the reference domain, which is not known
 * until the domains are found.
 */
export function findDomains(from, to, pairing, options = {}) {
  const th = settings(options);
  const ca = alphaPairs(from, to, pairing);
  const n = ca.count;
  if (n < MIN_PAIRED) {
    throw new DomainError(`only ${n} residues have a paired Ca in both states, which is not `
      + 'enough to find anything. Check that the two structures were paired at all -- two '
      + 'entries of one protein numbered differently pair almost nothing.');
  }
  if (n > MAX_PAIRED) {
    throw new DomainError(`${n} paired residues: the distance-difference matrix is n x n and `
      + `this refuses above ${MAX_PAIRED} rather than allocate ${Math.round(n * n * 4 / 1e6)} MB. `
      + 'Pair one chain at a time.');
  }

  // Built once, and once only. `morph.js` records what happens when a table like
  // this is rebuilt inside the loop that reads it: unnoticeable on a small
  // bundle, minutes on a large one.
  const delta = differenceMatrix(ca.from, ca.to, n);

  const assignment = new Int32Array(n).fill(-1);
  const found = [];
  for (let round = 0; round < th.maxDomains; round++) {
    const pool = [];
    for (let i = 0; i < n; i++) if (assignment[i] < 0) pool.push(i);
    if (pool.length < th.minSize) break;
    const best = largestRigidSet(delta, n, Int32Array.from(pool), ca, th);
    if (!best || best.set.length < th.minSize) break;
    for (const i of best.set) assignment[i] = found.length;
    found.push(best);
  }

  // Largest first, and `assignment` has to follow. Each round already takes the
  // largest set out of a pool that only shrinks, so this sort barely moves
  // anything -- except when two domains come out the same size, where it breaks
  // the tie on the fit. That case is the one that matters: leaving `assignment`
  // pointing at the round order would label the hinge between domains 2 and 3
  // the wrong way round, and nothing in the output would look wrong.
  const order = found.map((_, k) => k)
    .sort((a, b) => found[b].set.length - found[a].set.length || found[a].rms - found[b].rms);
  const place = new Int32Array(found.length);
  order.forEach((was, now) => { place[was] = now; });
  for (let i = 0; i < n; i++) if (assignment[i] >= 0) assignment[i] = place[assignment[i]];
  const ranked = order.map((was) => found[was]);

  const warnings = [];
  const centre = centroidOf(ca.from);
  let radius = 0;
  for (const p of ca.from) radius = Math.max(radius, distance(p, centre));

  const domains = ranked.map((entry, k) => {
    const points = entry.set.map((i) => ca.from[i]);
    const rg = gyrationOf(points);
    return {
      id: k + 1,
      name: k === 0 ? 'core' : `domain ${k + 1}`,
      residues: entry.set.map((i) => ca.meta[i].index),
      ranges: rangesOf(entry.set.map((i) => ca.meta[i])),
      size: entry.set.length,
      fit_rmsd: round(entry.rms, 3),
      gyration: round(rg, 2),
      _set: entry.set,
      _rg: rg,
    };
  });

  const reference = domains.length ? domains[0].id : null;
  const motions = [];
  if (domains.length) {
    // Everything is measured in the from structure's frame, with the reference
    // domain superposed: so the to state's Ca are carried back through the
    // inverse of the reference fit, and every domain's own transform is then a
    // fit inside one frame. Composing matrices would do the same thing and is
    // where a transposed rotation hides, so it is done by fitting.
    const referenceFit = fitOn(ca.from, ca.to, domains[0]._set);
    const aligned = ca.to.map((q) => inverseTransform(referenceFit, q));
    const referenceCentreFrom = centroidOf(domains[0]._set.map((i) => ca.from[i]));
    const referenceCentreTo = centroidOf(domains[0]._set.map((i) => ca.to[i]));

    for (const domain of domains) {
      const set = domain._set;
      const fit = fitOn(ca.from, aligned, set);
      let sum = 0;
      let moved = 0;
      const moving = [0, 0, 0];
      for (const i of set) {
        applyTransform(fit, ca.from[i], moving);
        sum += squaredDistance(moving, aligned[i]);
        moved += distance(ca.from[i], aligned[i]);
      }
      const fitRmsd = Math.sqrt(sum / set.length);
      domain.fit_rmsd = round(fitRmsd, 3);      // the same number in one frame, so one place
      if (fitRmsd > th.minFit) {
        warnings.push(`${domain.name} did not fit well: ${fixed(fitRmsd, 2)} A rmsd when it is `
          + `fitted on itself between the two states, against a ${th.minFit} A limit. It changed `
          + 'shape as well as position, so treating it as one rigid body is an approximation '
          + 'with that much slack in it.');
      }
      const expected = RG_SCALE * (set.length ** RG_POWER);
      if (domain._rg > RG_SLACK * expected) {
        warnings.push(`${domain.name} is not compact: radius of gyration ${fixed(domain._rg, 1)} A `
          + `where a folded globule of ${set.length} residues measures about `
          + `${fixed(expected, 1)} A. It may be two pieces that happen to move together rather `
          + 'than one body.');
      }
      if (domain.id === reference) continue;

      const centreFrom = centroidOf(set.map((i) => ca.from[i]));
      const centreTo = centroidOf(set.map((i) => ca.to[i]));
      // The anchor only slides the reported point along the axis -- any point on
      // the line is as correct -- and it puts it where the hinge is rather than
      // wherever the coordinate origin happens to be, which for a PDB entry is
      // nowhere near the molecule.
      const anchor = midpoint(centreFrom, referenceCentreFrom);
      const screw = screwOf(fit, anchor);
      const reach = distance(screw.point, centre);
      if (screw.rotation > 0 && reach > AXIS_REACH * radius) {
        const radii = Math.round(reach / Math.max(1, radius));
        warnings.push(`${domain.name} turns by only ${fixed(screw.rotation, 1)} degrees, so its `
          + `screw axis passes ${Math.round(reach)} A from the molecule, which is ${radii} times `
          + 'its own radius. This motion is nearer a slide than a hinge, and an axis that far '
          + 'out is not worth drawing.');
      }
      motions.push({
        domain: domain.id,
        rotation: round(screw.rotation, 2),
        axis: screw.axis.map((v) => round(v, 4)),
        point: screw.point.map((v) => round(v, 2)),
        screw: round(screw.screw, 3),
        displacement: round(moved / set.length, 3),
        closure: round(distance(centreTo, referenceCentreTo)
          - distance(centreFrom, referenceCentreFrom), 3),
        fit_rmsd: round(fitRmsd, 3),
      });
    }
  }

  const linker = [];
  for (let i = 0; i < n; i++) if (assignment[i] < 0) linker.push(ca.meta[i].index);
  const hinges = hingesOf(ca, assignment, domains);

  if (!domains.length) {
    warnings.push('no rigid domain was found at all: no set of at least '
      + `${th.minSize} residues keeps its internal distances between these two states. Either `
      + 'the two structures are not the same molecule, or the whole thing changed shape, and '
      + 'in neither case is there a hinge to draw.');
  } else if (domains.length === 1) {
    warnings.push('one domain only: every paired residue that moves at all moves with the rest. '
      + 'These two states differ by a rigid-body placement or by nothing, so there is no hinge '
      + 'here. That is an answer, not a failure of the search.');
  }
  if (domains.length && linker.length > n / LINKER_SHARE) {
    warnings.push(`${linker.length} of ${n} paired residues are in no domain, which is more than `
      + `a ${LINKER_SHARE === 3 ? 'third' : `1/${LINKER_SHARE}`} of them. What is reported as `
      + 'domains is the part of this protein that held together, and it is not most of it: the '
      + 'rest changed shape rather than moving, and the interpolation will carry it rather than '
      + 'measure it.');
  }

  for (const domain of domains) { delete domain._set; delete domain._rg; }

  return {
    domains,
    reference,
    motions,
    hinges,
    linker,
    unassigned: linker.length,
    method: `distance-difference matrix over ${n} paired Ca, seeded along the chain in windows `
      + `of ${SEED_LENGTHS.join('/')} and grown while the worst difference to the set stays `
      + `under ${th.tolerance} A, then refined by iterative Kabsch refit (the robustSuperpose `
      + `discipline in shift.js: per-seed refits trim at ${th.cutoffFloor} A, only the winner `
      + `relaxes to ${th.cutoffK} x its own rms). Motions are the Chasles screw decomposition `
      + `of each domain's transform relative to domain ${reference === null ? '-' : reference}, `
      + "in the from structure's frame after superposition on that domain.",
    thresholds: { ...th },
    warnings,
  };
}

/* ------------------------------------------------------------------ the inputs */

function settings(options) {
  const th = { ...DEFAULTS };
  for (const key of Object.keys(options || {})) {
    if (!(key in DEFAULTS)) {
      throw new DomainError(`unknown option \`${key}\`. The options are `
        + `${Object.keys(DEFAULTS).join(', ')}.`);
    }
    const value = Number(options[key]);
    if (!Number.isFinite(value) || value <= 0) {
      throw new DomainError(`option \`${key}\` must be a positive number, not ${options[key]}`);
    }
    th[key] = value;
  }
  th.minSize = Math.max(3, Math.round(th.minSize));
  th.maxDomains = Math.max(1, Math.round(th.maxDomains));
  th.maxIterations = Math.max(1, Math.round(th.maxIterations));
  return th;
}

/**
 * The paired Ca, in chain order, with where each came from.
 *
 * Ca and not every atom: a side chain that flipped is not a domain boundary, and
 * the matrix is n x n in whatever is counted. Protein residues only -- a calcium
 * ion is a residue named CA holding an atom named CA, and it would otherwise
 * walk into the middle of a domain and stay rigid in both states.
 */
function alphaPairs(from, to, pairing) {
  if (!from || !from.x || !Array.isArray(from.residues)) {
    throw new DomainError('`from` is not a structure (parse the file first)');
  }
  if (!to || !to.x || !Array.isArray(to.residues)) {
    throw new DomainError('`to` is not a structure (parse the file first)');
  }
  if (!pairing || !Array.isArray(pairing.residues) || !pairing.atoms || !pairing.atoms.from) {
    throw new DomainError('`pairing` is not a pairing: call pairStructures(from, to) first and '
      + 'pass what it returns');
  }
  const fromPoints = [];
  const toPoints = [];
  const meta = [];
  for (const entry of pairing.residues) {
    const residue = from.residues[entry.index];
    if (!residue || residue.kind !== Kind.PROTEIN) continue;
    let a = -1;
    let b = -1;
    for (let k = 0; k < entry.atoms; k++) {
      const candidate = pairing.atoms.from[entry.first + k];
      if (from.atomName[candidate] !== 'CA') continue;
      a = candidate;
      b = pairing.atoms.to[entry.first + k];
      break;
    }
    if (a < 0) continue;
    const chain = from.chains[residue.chainIndex];
    fromPoints.push([from.x[a], from.y[a], from.z[a]]);
    toPoints.push([to.x[b], to.y[b], to.z[b]]);
    meta.push({
      index: entry.index,
      label: entry.label,
      chain: chain ? chain.id : '?',
      seq: residue.seq,
      chainIndex: residue.chainIndex,
    });
  }
  return { from: fromPoints, to: toPoints, meta, count: fromPoints.length };
}

/** |d_ij(from) - d_ij(to)| for every pair, as a flat n x n table. */
function differenceMatrix(fromPoints, toPoints, n) {
  const delta = new Float32Array(n * n);
  for (let i = 0; i < n; i++) {
    const p = fromPoints[i];
    const q = toPoints[i];
    for (let j = i + 1; j < n; j++) {
      const r = fromPoints[j];
      const s = toPoints[j];
      const a = Math.hypot(p[0] - r[0], p[1] - r[1], p[2] - r[2]);
      const b = Math.hypot(q[0] - s[0], q[1] - s[1], q[2] - s[2]);
      const value = Math.abs(a - b);
      delta[i * n + j] = value;
      delta[j * n + i] = value;
    }
  }
  return delta;
}

/* ------------------------------------------------------------------ the search */

/**
 * The biggest set of residues in `pool` that moves as one body.
 *
 * Every seed window is grown on the distance-difference matrix, the distinct
 * grown sets are refined against the tight cutoff, and the set that explains the
 * most residues wins (ties to the better fit). Only then is the cutoff allowed to
 * follow the winner's own scatter.
 */
function largestRigidSet(delta, n, pool, ca, th) {
  const grown = new Map();
  for (const length of SEED_LENGTHS) {
    if (length > pool.length) break;
    const stride = Math.max(1, length >> 1);
    for (let at = 0; at + length <= pool.length; at += stride) {
      const seed = pool.subarray(at, at + length);
      const set = growRigid(delta, n, seed, pool, th.tolerance);
      if (!set || set.length < 3) continue;
      // Keyed on the whole set, not on its ends and its size: most seeds inside one
      // body grow to the same set and refining it again would be wasted, but two
      // different sets can share a first residue, a last and a count, and dropping
      // one of those would lose a domain for no reason anybody could see.
      const key = set.join(',');
      if (!grown.has(key)) grown.set(key, set);
    }
  }
  if (!grown.size) return null;

  let best = null;
  for (const set of grown.values()) {
    const tight = tighten(ca.from, ca.to, pool, set, () => th.cutoffFloor, th.maxIterations);
    if (tight.set.length < 3) continue;
    if (!best || tight.set.length > best.set.length
      || (tight.set.length === best.set.length && tight.rms < best.rms)) best = tight;
  }
  if (!best) return null;
  return tighten(ca.from, ca.to, pool, best.set,
    (rms) => Math.max(th.cutoffFloor, th.cutoffK * rms), th.maxIterations);
}

/**
 * Grow a seed while the worst distance-difference from the set to the residue
 * being added stays under tolerance.
 *
 * Worst case rather than mean: one residue 6 A out of place has to keep the
 * domain out, and a mean over a hundred pairs would bury it. `worst[j]` is the
 * largest difference from j to anything in the set, which makes each addition a
 * single pass instead of a rescan of the whole set.
 */
function growRigid(delta, n, seed, pool, tolerance) {
  for (let a = 0; a < seed.length; a++) {
    for (let b = a + 1; b < seed.length; b++) {
      if (delta[seed[a] * n + seed[b]] > tolerance) return null;   // straddles a boundary
    }
  }
  const worst = new Float64Array(n);
  const inSet = new Uint8Array(n);
  const set = [];
  const add = (i) => {
    inSet[i] = 1;
    set.push(i);
    const row = i * n;
    for (let k = 0; k < pool.length; k++) {
      const j = pool[k];
      const value = delta[row + j];
      if (value > worst[j]) worst[j] = value;
    }
  };
  for (let k = 0; k < seed.length; k++) add(seed[k]);
  for (;;) {
    let pick = -1;
    let lowest = Infinity;
    for (let k = 0; k < pool.length; k++) {
      const j = pool[k];
      if (inSet[j]) continue;
      if (worst[j] < lowest) { lowest = worst[j]; pick = j; }
    }
    if (pick < 0 || lowest > tolerance) break;
    add(pick);
  }
  set.sort((a, b) => a - b);
  return set;
}

/**
 * Fit the set, keep what the cutoff allows, refit, until it stops changing.
 *
 * Residues may come back in as well as drop out -- the filter runs over the whole
 * pool, not over the current set -- so a domain the greedy growth stopped short
 * of is recovered here. `cutoffFor` is the staging: the tight floor while seeds
 * compete, the winner's own scatter afterwards.
 */
function tighten(fromPoints, toPoints, pool, start, cutoffFor, maxIterations) {
  let set = Array.from(start);
  const seen = new Set([set.join(',')]);
  let iterations = 0;
  let converged = false;
  const moving = [0, 0, 0];
  for (let pass = 0; pass < maxIterations; pass++) {
    iterations = pass + 1;
    const transform = fitOn(fromPoints, toPoints, set);
    const inSet = new Set(set);
    let sum = 0;
    let count = 0;
    const residual = new Float64Array(pool.length);
    for (let k = 0; k < pool.length; k++) {
      const i = pool[k];
      applyTransform(transform, fromPoints[i], moving);
      residual[k] = distance(moving, toPoints[i]);
      if (inSet.has(i)) { sum += residual[k] * residual[k]; count++; }
    }
    const cutoff = cutoffFor(Math.sqrt(sum / Math.max(1, count)));
    const next = [];
    for (let k = 0; k < pool.length; k++) if (residual[k] <= cutoff) next.push(pool[k]);
    if (next.length < 3) break;
    if (next.length === set.length && next.every((v, k) => v === set[k])) {
      converged = true;
      break;
    }
    const key = next.join(',');
    if (seen.has(key)) break;            // a cycle between two sets: stop on the current one
    seen.add(key);
    set = next;
  }
  const transform = fitOn(fromPoints, toPoints, set);
  let sum = 0;
  for (const i of set) {
    applyTransform(transform, fromPoints[i], moving);
    sum += squaredDistance(moving, toPoints[i]);
  }
  return { set, rms: Math.sqrt(sum / Math.max(1, set.length)), transform, iterations, converged };
}

/* ------------------------------------------------------------------- the screw */

/**
 * Chasles: every rigid motion is a rotation of theta about some line plus a slide
 * along that same line. The line is what a viewer draws as the hinge rod.
 *
 * The direction and the angle come out of the fit. The point is the part worth
 * deriving rather than guessing. For the map x -> Mx + T, a point p on the axis
 * is one the motion carries straight along the axis: Mp + T = p + (u.T)u, so
 * (M - I)p = -T_perp, where T_perp is the part of T across the axis. (M - I) is
 * singular -- it kills u -- but inside the plane across u it is a plane rotation
 * minus the identity and inverts in closed form. Writing p in the basis
 * {T_perp, u x T_perp} and solving gives
 *
 *     p = T_perp / 2 + cot(theta/2) (u x T_perp) / 2
 *
 * which is the point on the axis nearest the coordinate origin. Any point on the
 * line is as correct, so it is then slid along u to sit beside `anchor` -- the
 * origin of a PDB entry is nowhere near the molecule and a rod drawn through it
 * would be off screen.
 *
 * Near theta = 0 the cotangent runs away, and rightly: a body that barely turns
 * has its axis far off, and in the limit the motion is a translation with no
 * axis of rotation at all. That case is reported as a direction and a distance
 * rather than as a hinge with a huge radius.
 */
function screwOf(transform, anchor) {
  const { matrix, fromCentre, toCentre, angle, axis } = transform;
  // x -> M(x - fromCentre) + toCentre is x -> Mx + T.
  const mapped = applyMatrixTo(matrix, fromCentre);
  const t = [toCentre[0] - mapped[0], toCentre[1] - mapped[1], toCentre[2] - mapped[2]];
  if (!(angle > ROTATION_FLOOR)) {
    const length = Math.hypot(t[0], t[1], t[2]);
    return {
      rotation: 0,
      axis: length > 1e-9 ? [t[0] / length, t[1] / length, t[2] / length] : [0, 0, 1],
      point: anchor.slice(),
      screw: length,
    };
  }
  const u = unit(axis);
  const along = u[0] * t[0] + u[1] * t[1] + u[2] * t[2];
  const across = [t[0] - along * u[0], t[1] - along * u[1], t[2] - along * u[2]];
  const turned = cross(u, across);
  const cot = 1 / Math.tan((angle * Math.PI) / 360);
  const point = [
    0.5 * (across[0] + cot * turned[0]),
    0.5 * (across[1] + cot * turned[1]),
    0.5 * (across[2] + cot * turned[2]),
  ];
  const slide = (anchor[0] - point[0]) * u[0] + (anchor[1] - point[1]) * u[1]
    + (anchor[2] - point[2]) * u[2];
  return {
    rotation: angle,
    axis: u,
    point: [point[0] + slide * u[0], point[1] + slide * u[1], point[2] + slide * u[2]],
    screw: along,
  };
}

/* ------------------------------------------------------------------- reporting */

/** 'A1-29, A68-117, A161-214' from the residues of one domain, in chain order. */
function rangesOf(entries) {
  const parts = [];
  let start = null;
  let previous = null;
  const flush = () => {
    if (!previous) return;
    parts.push(start.seq === previous.seq ? `${start.chain}${start.seq}`
      : `${start.chain}${start.seq}-${previous.seq}`);
  };
  for (const entry of entries) {
    if (previous && entry.chain === previous.chain && entry.seq === previous.seq + 1) {
      previous = entry;
      continue;
    }
    flush();
    start = entry;
    previous = entry;
  }
  flush();
  return parts.join(', ');
}

/**
 * The residues between two different domains along the chain.
 *
 * A run of unassigned residues with one domain before it and another after it is
 * where the molecule bends; a run at a chain end, or one with the same domain on
 * both sides, is not. Chain boundaries stop a run: the last residue of one chain
 * and the first of the next are neighbours in the list and nowhere near each
 * other in space.
 */
function hingesOf(ca, assignment, domains) {
  const hinges = [];
  const name = (k) => (domains[k] ? domains[k].name : `domain ${k + 1}`);
  let run = [];
  let before = -1;
  for (let i = 0; i < ca.count; i++) {
    const chainBreak = i > 0 && ca.meta[i].chainIndex !== ca.meta[i - 1].chainIndex;
    if (chainBreak) { run = []; before = -1; }
    const domain = assignment[i];
    if (domain < 0) { run.push(i); continue; }
    if (before >= 0 && before !== domain && run.length) {
      hinges.push({
        between: [domains[before].id, domains[domain].id],
        residues: run.map((k) => ca.meta[k].index),
        label: `${rangesOf(run.map((k) => ca.meta[k]))}, between ${name(before)} and ${name(domain)}`,
      });
    }
    before = domain;
    run = [];
  }
  return hinges;
}

/* ---------------------------------------------------------------------- maths */

function fitOn(fromPoints, toPoints, indices) {
  const moving = [];
  const fixedTo = [];
  for (const i of indices) { moving.push(fromPoints[i]); fixedTo.push(toPoints[i]); }
  const { matrix, angle, axis } = kabschRotation(moving, fixedTo);
  return {
    matrix,
    fromCentre: centroidOf(moving),
    toCentre: centroidOf(fixedTo),
    angle,
    axis,
  };
}

function applyTransform({ matrix, fromCentre, toCentre }, p, out = [0, 0, 0]) {
  const px = p[0] - fromCentre[0];
  const py = p[1] - fromCentre[1];
  const pz = p[2] - fromCentre[2];
  out[0] = matrix[0][0] * px + matrix[0][1] * py + matrix[0][2] * pz + toCentre[0];
  out[1] = matrix[1][0] * px + matrix[1][1] * py + matrix[1][2] * pz + toCentre[1];
  out[2] = matrix[2][0] * px + matrix[2][1] * py + matrix[2][2] * pz + toCentre[2];
  return out;
}

/** The same transform the other way: a rotation matrix inverts by transposing. */
function inverseTransform({ matrix, fromCentre, toCentre }, p) {
  const px = p[0] - toCentre[0];
  const py = p[1] - toCentre[1];
  const pz = p[2] - toCentre[2];
  return [
    matrix[0][0] * px + matrix[1][0] * py + matrix[2][0] * pz + fromCentre[0],
    matrix[0][1] * px + matrix[1][1] * py + matrix[2][1] * pz + fromCentre[1],
    matrix[0][2] * px + matrix[1][2] * py + matrix[2][2] * pz + fromCentre[2],
  ];
}

function applyMatrixTo(m, p) {
  return [
    m[0][0] * p[0] + m[0][1] * p[1] + m[0][2] * p[2],
    m[1][0] * p[0] + m[1][1] * p[1] + m[1][2] * p[2],
    m[2][0] * p[0] + m[2][1] * p[1] + m[2][2] * p[2],
  ];
}

function centroidOf(points) {
  const out = [0, 0, 0];
  for (const p of points) { out[0] += p[0]; out[1] += p[1]; out[2] += p[2]; }
  const n = Math.max(1, points.length);
  return [out[0] / n, out[1] / n, out[2] / n];
}

function gyrationOf(points) {
  const c = centroidOf(points);
  let sum = 0;
  for (const p of points) sum += squaredDistance(p, c);
  return Math.sqrt(sum / Math.max(1, points.length));
}

function midpoint(a, b) {
  return [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2, (a[2] + b[2]) / 2];
}

function distance(a, b) {
  return Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2]);
}

function squaredDistance(a, b) {
  return (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2;
}

function unit(a) {
  const length = Math.hypot(a[0], a[1], a[2]);
  return length < 1e-12 ? [0, 0, 1] : [a[0] / length, a[1] / length, a[2] / length];
}

function cross(a, b) {
  return [
    a[1] * b[2] - a[2] * b[1],
    a[2] * b[0] - a[0] * b[2],
    a[0] * b[1] - a[1] * b[0],
  ];
}

function round(value, digits) {
  if (value === null || value === undefined || !Number.isFinite(value)) return null;
  const scale = 10 ** digits;
  const out = Math.round(value * scale) / scale;
  return out === 0 ? 0 : out;             // no -0 in a reply somebody reads
}

function fixed(value, digits) {
  return round(value, digits).toFixed(digits);
}
