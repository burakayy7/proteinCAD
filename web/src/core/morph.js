// Two states of one protein, and the path a slider drags along between them.
//
// Everything else in this app shows one structure at a time. A switch is not
// one structure: it is a closed state and an open state, and what somebody
// wants to see is not either of them but the *difference* -- which part moved,
// how far, and whether the rest stayed put. A latch that swings 14 Å while its
// core moves 0.4 is a mechanism; one where everything moves 5 Å is two models
// of the same thing that were never superposed.
//
// So this does three things, and the first two matter more than the one people
// ask for.
//
//   **Pair them.** Residue by residue, atom by atom, by chain and number. The
//   failures here are quiet: two states numbered differently pair almost
//   nothing and report a tiny motion, which reads as "it barely moves" rather
//   than as "these were not compared". What is unpaired is counted and named.
//
//   **Superpose them.** On a subset you choose -- for a latch, the core. Without
//   this the two states' rigid-body offset is counted as motion, and since a
//   designed open state usually comes back in the model's own frame, that
//   offset is normally much larger than the conformational change. Superposing
//   on the core is what makes "the latch moved 14 Å" a statement about the
//   latch.
//
//   **Interpolate.** Straight-line, per atom. This is the part to be careful
//   about describing: a Cartesian interpolation is not a physical path and the
//   intermediate frames are not conformations the protein passes through.
//   Bonds stretch and compress on the way. `strain` measures exactly how much,
//   at the midpoint, so the caveat comes with a number rather than as a
//   disclaimer.
//
// Pure arithmetic, no three.js: it runs in the browser, in node under
// tools/check.mjs, and in the agent through web/src/agent/core.js.

import { Kind } from './structure.js';
import { kabschRotation } from './landscape.js';

export class MorphError extends Error {}

/** A backbone bond is 3.8 Å between consecutive Cα; this is the strain yardstick. */
export const CA_BOND = 3.8;

/**
 * Match the atoms of two structures, superpose, and measure what moved.
 *
 * `on` is a list of residue indices into `from` to superpose on -- the part
 * that is supposed to hold still. Default is every paired residue, which is the
 * right answer when the whole thing is one rigid body moving and the wrong one
 * for a switch: give it the core.
 *
 * `pairs` is a residue-index pairing made elsewhere -- `matchChains` in align.js
 * returns one from a sequence alignment. Given it, the chain-and-number index is
 * skipped and those pairs are used instead; `paired_by` says which was used.
 */
export function pairStructures(from, to, options = {}) {
  const { on = null, pairs = null } = options;

  // A pairing made elsewhere. `matchChains` in align.js aligns the two
  // sequences and returns one, which is the only way to pair two entries out of
  // the PDB: they rarely agree on numbering and the index below would pair
  // almost nothing. Everything after the lookup is the same either way, and a
  // `from` residue absent from `pairs` is unpaired exactly as one missing from
  // the index is.
  const given = pairs ? new Map() : null;
  if (given) {
    for (const pair of pairs) {
      if (!pair) continue;
      const [i, j] = pair;
      if (from.residues[i] === undefined || to.residues[j] === undefined) continue;
      given.set(i, j);
    }
  }

  // Residues keyed by chain and number. Not by name as well: a switch's two
  // states may be the same backbone with different sequences on it, and
  // refusing to pair those would refuse the commonest case. The mismatch is
  // counted instead.
  const index = new Map();
  if (!given) {
    for (let i = 0; i < to.residues.length; i++) {
      const res = to.residues[i];
      if (res.kind === Kind.WATER) continue;
      const chain = to.chains[res.chainIndex];
      index.set(`${chain ? chain.id : '?'}|${res.seq}`, i);
    }
  }

  const fromAtoms = [];
  const toAtoms = [];
  const residues = [];
  const unpairedFrom = [];
  const pairedTo = new Set();
  let renamed = 0;

  for (let i = 0; i < from.residues.length; i++) {
    const res = from.residues[i];
    if (res.kind === Kind.WATER) continue;
    const chain = from.chains[res.chainIndex];
    const label = `${chain ? chain.id : '?'}${res.seq}`;
    const partnerIndex = given ? given.get(i) : index.get(`${chain ? chain.id : '?'}|${res.seq}`);
    if (partnerIndex === undefined) { unpairedFrom.push(label); continue; }
    const partner = to.residues[partnerIndex];
    pairedTo.add(partnerIndex);
    if (res.name !== partner.name) renamed++;

    // Atoms by name within the pair. A side chain present in one state and
    // absent in the other simply does not travel; the backbone, which is what
    // a morph is read for, is always there.
    const names = new Map();
    for (let a = partner.start; a <= partner.end; a++) {
      if (to.element[a] === 1) continue;
      names.set(to.atomName[a], a);
    }
    let matched = 0;
    const first = fromAtoms.length;
    for (let a = res.start; a <= res.end; a++) {
      if (from.element[a] === 1) continue;
      const other = names.get(from.atomName[a]);
      if (other === undefined) continue;
      fromAtoms.push(a);
      toAtoms.push(other);
      matched++;
    }
    if (!matched) { unpairedFrom.push(label); continue; }
    residues.push({ label, index: i, partner: partnerIndex, atoms: matched, first });
  }

  const unpairedTo = [];
  for (let i = 0; i < to.residues.length; i++) {
    const res = to.residues[i];
    if (res.kind === Kind.WATER || pairedTo.has(i)) continue;
    const chain = to.chains[res.chainIndex];
    unpairedTo.push(`${chain ? chain.id : '?'}${res.seq}`);
  }

  if (fromAtoms.length < 3) {
    if (given) {
      throw new MorphError('these two structures share fewer than three atoms across the '
        + `${given.size} residue pairs they were given, so there is nothing to morph between. `
        + 'The pairing came from a sequence alignment, so the chains do line up -- what is '
        + 'missing is coordinates. Check that the aligned residues have backbone atoms in both '
        + 'files.');
    }
    throw new MorphError('these two structures share fewer than three atoms with the same '
      + 'chain, residue number and atom name, so there is nothing to morph between. They '
      + 'are either different molecules or numbered differently -- check the chain ids and '
      + 'residue numbering first.');
  }

  // Superpose on the subset that is supposed to hold still.
  const chosen = on && on.length ? new Set(on) : null;
  const moving = [];
  const fixed = [];
  for (const entry of residues) {
    if (chosen && !chosen.has(entry.index)) continue;
    for (let k = 0; k < entry.atoms; k++) {
      const a = fromAtoms[entry.first + k];
      const b = toAtoms[entry.first + k];
      moving.push([from.x[a], from.y[a], from.z[a]]);
      fixed.push([to.x[b], to.y[b], to.z[b]]);
    }
  }
  if (moving.length < 3) {
    throw new MorphError('fewer than three atoms to superpose on. The residues named in '
      + '`on` are not among the ones these two structures share.');
  }
  const { matrix, angle, axis } = kabschRotation(moving, fixed);
  const fromCentre = centroidOf(moving);
  const toCentre = centroidOf(fixed);
  const transform = { matrix, fromCentre, toCentre, angle, axis };

  // What moved, after superposition. This is the number a morph is read for.
  let sum = 0;
  let subsetSum = 0;
  let subsetCount = 0;
  let worst = { label: '', distance: 0 };
  const point = [0, 0, 0];
  for (const entry of residues) {
    let most = 0;
    for (let k = 0; k < entry.atoms; k++) {
      const a = fromAtoms[entry.first + k];
      const b = toAtoms[entry.first + k];
      applyTransform(transform, from.x[a], from.y[a], from.z[a], point);
      const d2 = (point[0] - to.x[b]) ** 2 + (point[1] - to.y[b]) ** 2 + (point[2] - to.z[b]) ** 2;
      sum += d2;
      if (!chosen || chosen.has(entry.index)) { subsetSum += d2; subsetCount++; }
      most = Math.max(most, Math.sqrt(d2));
    }
    entry.displacement = round(most, 3);
    if (most > worst.distance) worst = { label: entry.label, distance: round(most, 3) };
  }

  const pairing = {
    atoms: { from: Int32Array.from(fromAtoms), to: Int32Array.from(toAtoms) },
    residues,
    transform,
    paired_residues: residues.length,
    paired_atoms: fromAtoms.length,
    paired_by: given ? 'sequence' : 'number',
    renamed,
    unpaired: {
      from: unpairedFrom.slice(0, 40),
      to: unpairedTo.slice(0, 40),
      from_count: unpairedFrom.length,
      to_count: unpairedTo.length,
    },
    superposed_on: chosen ? `${subsetCount} atoms of the residues named` : 'every paired atom',
    rmsd: round(Math.sqrt(subsetSum / Math.max(1, subsetCount)), 3),
    rmsd_all: round(Math.sqrt(sum / fromAtoms.length), 3),
    max_displacement: worst,
  };
  return pairing;
}

/**
 * Where `from`'s atoms sit at `fraction` of the way to `to`.
 *
 * Every atom is carried by the superposition, so the structure arrives in the
 * other state's frame whether or not it had a partner; the paired ones then
 * travel the rest of the way. An atom with no partner -- a side chain the other
 * state does not have -- rides along rigidly, which is the honest thing for it
 * to do and is why it is worth knowing how many of those there are.
 *
 * `out` is a frame to write into rather than allocate. A slider calls this on
 * every drag event and three Float32Arrays per frame is garbage nobody needs.
 */
export function morphInto(from, to, pairing, fraction, out = null) {
  const t = Math.max(0, Math.min(1, Number(fraction) || 0));
  const count = from.atomCount;
  const frame = out && out.x && out.x.length === count ? out : {
    x: new Float32Array(count),
    y: new Float32Array(count),
    z: new Float32Array(count),
  };

  const point = [0, 0, 0];
  for (let i = 0; i < count; i++) {
    applyTransform(pairing.transform, from.x[i], from.y[i], from.z[i], point);
    frame.x[i] = point[0]; frame.y[i] = point[1]; frame.z[i] = point[2];
  }

  const { from: fromAtoms, to: toAtoms } = pairing.atoms;
  for (let k = 0; k < fromAtoms.length; k++) {
    const a = fromAtoms[k];
    const b = toAtoms[k];
    frame.x[a] += (to.x[b] - frame.x[a]) * t;
    frame.y[a] += (to.y[b] - frame.y[a]) * t;
    frame.z[a] += (to.z[b] - frame.z[a]) * t;
  }
  frame.fraction = t;
  return frame;
}

/**
 * How badly the straight-line path distorts the chain, at its worst point.
 *
 * A Cartesian interpolation is not a physical path: two atoms that swing around
 * each other are taken through the chord rather than the arc, and the bond
 * between them is shorter in the middle than at either end. Everyone's morph
 * does this and most say nothing about it. Measuring it turns the caveat into a
 * number: consecutive Cα atoms are 3.8 Å apart in any real protein, so how far
 * the midpoint frame departs from 3.8 is how much the picture is a cartoon.
 *
 * Reported rather than corrected, because correcting it properly means an
 * internal-coordinate interpolation or a minimisation at every frame, and
 * neither belongs behind a slider.
 */
export function strain(from, to, pairing, fraction = 0.5) {
  const frame = morphInto(from, to, pairing, fraction);
  // Built once. It used to be rebuilt inside the bonded-in-both check, which is
  // O(atoms) per bond and so O(atoms²) over a chain -- unnoticeable on a
  // 90-residue bundle and minutes on a motor.
  const partner = new Map();
  for (let k = 0; k < pairing.atoms.from.length; k++) {
    partner.set(pairing.atoms.from[k], pairing.atoms.to[k]);
  }
  let worst = 0;
  let worstAt = '';
  let counted = 0;
  let skipped = 0;
  let sum = 0;
  for (let i = 1; i < from.residues.length; i++) {
    const previous = from.residues[i - 1];
    const res = from.residues[i];
    if (res.kind !== Kind.PROTEIN || previous.kind !== Kind.PROTEIN) continue;
    if (res.chainIndex !== previous.chainIndex) continue;
    if (res.seq !== previous.seq + 1) continue;          // a gap is not a bond
    const a = previous.ca;
    const b = res.ca;
    if (a === undefined || b === undefined || a < 0 || b < 0) continue;
    // Consecutive numbering is not proof of a bond. A model assembled out of
    // pieces, or a chain broken and renumbered, has neighbours in sequence that
    // are nowhere near each other -- and measuring how far those depart from
    // 3.8 Å reports the gap, every frame, as though the morph had caused it.
    // So a pair counts only if it is already a bond at both ends of the path.
    if (!bonded(from, a, b) || !bondedIn(to, partner, a, b)) { skipped++; continue; }
    const d = Math.hypot(frame.x[b] - frame.x[a], frame.y[b] - frame.y[a], frame.z[b] - frame.z[a]);
    const off = Math.abs(d - CA_BOND);
    sum += off;
    counted++;
    if (off > worst) {
      worst = off;
      const chain = from.chains[res.chainIndex];
      worstAt = `${chain ? chain.id : '?'}${res.seq}`;
    }
  }
  return {
    at_fraction: fraction,
    bonds_checked: counted,
    bonds_skipped: skipped,
    worst_departure: round(worst, 3),
    worst_at: worstAt,
    mean_departure: counted ? round(sum / counted, 3) : 0,
    note: counted === 0
      ? `no bonded Cα pairs to measure (${skipped} consecutive pairs are not bonded at `
        + 'either end), so nothing can be said about the path'
      : `consecutive Cα atoms sit 3.8 Å apart in any real protein. At the midpoint of a `
        + `straight-line morph the worst pair here is ${round(worst, 2)} Å off that. The `
        + 'intermediate frames are a picture of what moved, not conformations the protein '
        + 'passes through.',
  };
}

/** How far either side of 3.8 Å still counts as a peptide bond. */
const BOND_SLACK = 0.8;

function bonded(structure, a, b) {
  const d = Math.hypot(structure.x[b] - structure.x[a], structure.y[b] - structure.y[a],
    structure.z[b] - structure.z[a]);
  return Math.abs(d - CA_BOND) <= BOND_SLACK;
}

/** The same pair, in the other state, found through the pairing. */
function bondedIn(to, partner, a, b) {
  const x = partner.get(a);
  const y = partner.get(b);
  if (x === undefined || y === undefined) return false;
  return bonded(to, x, y);
}

/* ------------------------------------------------------------------- maths */

function applyTransform({ matrix, fromCentre, toCentre }, x, y, z, out) {
  const px = x - fromCentre[0];
  const py = y - fromCentre[1];
  const pz = z - fromCentre[2];
  out[0] = matrix[0][0] * px + matrix[0][1] * py + matrix[0][2] * pz + toCentre[0];
  out[1] = matrix[1][0] * px + matrix[1][1] * py + matrix[1][2] * pz + toCentre[1];
  out[2] = matrix[2][0] * px + matrix[2][1] * py + matrix[2][2] * pz + toCentre[2];
  return out;
}

function centroidOf(points) {
  const out = [0, 0, 0];
  for (const p of points) { out[0] += p[0]; out[1] += p[1]; out[2] += p[2]; }
  const n = Math.max(1, points.length);
  return [out[0] / n, out[1] / n, out[2] / n];
}

function round(value, digits) {
  const scale = 10 ** digits;
  return Math.round(value * scale) / scale;
}

/* ------------------------------------------- did the second state come from anywhere

   The failure this file could not catch until now is the one that reads best.
   Take a designed state, cut it in two, turn one half by forty degrees, rebuild
   the linker, and `pairStructures` reports a core that holds at 0.03 Å and a
   residue that moves 27 -- which is the signature of a mechanism and also the
   signature of a rotation somebody typed. The two are distinguishable, and the
   test is cheap: superpose the part that moved *on its own*. If it lands on
   itself, it did not change shape; it was carried. A second state that is the
   first one carried is not a second state, because the sequence design that
   follows is being asked to prefer a pose rather than a conformation.         */

/**
 * The part that was not held still, fitted on its own.
 *
 * `held` is the set of residue indices `pairStructures` superposed on. What is
 * left is fitted separately, and `fit_rmsd` is how much of its displacement
 * survives its own best superposition: near zero means it moved rigidly.
 */
export function rigidPart(from, to, pairing, held = null) {
  const chosen = held && held.length ? new Set(held) : null;
  const moving = [];
  const fixed = [];
  let residues = 0;
  for (const entry of pairing.residues) {
    if (chosen && chosen.has(entry.index)) continue;
    residues++;
    for (let k = 0; k < entry.atoms; k++) {
      const a = pairing.atoms.from[entry.first + k];
      const b = pairing.atoms.to[entry.first + k];
      moving.push([from.x[a], from.y[a], from.z[a]]);
      fixed.push([to.x[b], to.y[b], to.z[b]]);
    }
  }
  if (moving.length < 3) return null;
  const { matrix, angle, axis } = kabschRotation(moving, fixed);
  const transform = { matrix, fromCentre: centroidOf(moving), toCentre: centroidOf(fixed) };
  let sum = 0;
  const point = [0, 0, 0];
  for (let i = 0; i < moving.length; i++) {
    applyTransform(transform, moving[i][0], moving[i][1], moving[i][2], point);
    sum += (point[0] - fixed[i][0]) ** 2 + (point[1] - fixed[i][1]) ** 2
      + (point[2] - fixed[i][2]) ** 2;
  }
  return {
    residues,
    atoms: moving.length,
    fit_rmsd: round(Math.sqrt(sum / moving.length), 3),
    rotation: round(angle, 1),
    axis: axis.map((v) => round(v, 4)),
  };
}

/**
 * Two parts of one structure: are they separate lobes, or one interdigitated body?
 *
 * A two-domain hinge has two compact lobes whose centres are further apart than
 * the lobes are wide. A single bundle with a line drawn through the middle of it
 * has two halves whose centres are much closer than that -- and it will still
 * report a latch, an interface and a soft mode, because every one of those tools
 * takes the selection it is given. This is the test that says the architecture
 * asked for was never built, and it costs one pass.
 */
export function lobes(structure, pairing, held = null) {
  const chosen = held && held.length ? new Set(held) : null;
  const a = [];
  const b = [];
  for (const entry of pairing.residues) {
    const side = (chosen && chosen.has(entry.index)) ? a : b;
    for (let k = 0; k < entry.atoms; k++) {
      const atom = pairing.atoms.from[entry.first + k];
      side.push([structure.x[atom], structure.y[atom], structure.z[atom]]);
    }
  }
  if (a.length < 3 || b.length < 3) return null;
  const centreA = centroidOf(a);
  const centreB = centroidOf(b);
  const separation = Math.hypot(centreA[0] - centreB[0], centreA[1] - centreB[1],
    centreA[2] - centreB[2]);
  const spread = gyration(a) + gyration(b);
  return {
    separation: round(separation, 2),
    held_radius: round(gyration(a), 2),
    moving_radius: round(gyration(b), 2),
    // Two bodies that touch at one face have their centres about the sum of
    // their radii apart. Much less than that and they are inside each other.
    separate: separation > 0.9 * spread,
  };
}

function gyration(points) {
  const c = centroidOf(points);
  let sum = 0;
  for (const p of points) {
    sum += (p[0] - c[0]) ** 2 + (p[1] - c[1]) ** 2 + (p[2] - c[2]) ** 2;
  }
  return Math.sqrt(sum / points.length);
}

/**
 * TM-score of `from` against `to` over their paired Cα atoms.
 *
 * Length-normalised, so unlike an rmsd it is comparable between a 90-residue
 * design and a 400-residue one: 0.5 and over is the same fold, under about 0.3
 * is no better than a random pair. The published two-state screens report it
 * next to the rmsd for exactly that reason -- an rmsd of 5 Å means one thing on
 * a miniprotein and another on a hinge.
 *
 * Seeded on fragments and extended, which is the TM-align search. Not US-align:
 * the alignment is given here (same chain, same number), so only the
 * superposition is being optimised.
 */
export function tmScore(from, to, pairing) {
  const moving = [];
  const fixed = [];
  for (const entry of pairing.residues) {
    for (let k = 0; k < entry.atoms; k++) {
      const a = pairing.atoms.from[entry.first + k];
      if (from.atomName[a] !== 'CA') continue;
      const b = pairing.atoms.to[entry.first + k];
      moving.push([from.x[a], from.y[a], from.z[a]]);
      fixed.push([to.x[b], to.y[b], to.z[b]]);
      break;
    }
  }
  const n = moving.length;
  if (n < 4) return null;
  const d0 = Math.max(0.5, n > 21 ? 1.24 * Math.cbrt(n - 15) - 1.8 : 0.5);
  const cut = (d0 + 2) ** 2;
  let best = 0;
  const point = [0, 0, 0];
  for (const fraction of [0.25, 0.5, 1]) {
    const span = Math.max(4, Math.round(n * fraction));
    for (let start = 0; start + span <= n; start += Math.max(1, span >> 1)) {
      let index = [];
      for (let i = start; i < start + span; i++) index.push(i);
      for (let pass = 0; pass < 20; pass++) {
        const { matrix } = kabschRotation(index.map((i) => moving[i]),
          index.map((i) => fixed[i]));
        const transform = {
          matrix,
          fromCentre: centroidOf(index.map((i) => moving[i])),
          toCentre: centroidOf(index.map((i) => fixed[i])),
        };
        let score = 0;
        const next = [];
        for (let i = 0; i < n; i++) {
          applyTransform(transform, moving[i][0], moving[i][1], moving[i][2], point);
          const d2 = (point[0] - fixed[i][0]) ** 2 + (point[1] - fixed[i][1]) ** 2
            + (point[2] - fixed[i][2]) ** 2;
          score += 1 / (1 + d2 / (d0 * d0));
          if (d2 < cut) next.push(i);
        }
        best = Math.max(best, score / n);
        if (next.length < 4 || next.length === index.length) break;
        index = next;
      }
    }
  }
  return { tm: round(best, 3), d0: round(d0, 2), residues: n };
}
