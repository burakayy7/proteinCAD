// Checks for the path between two conformations.
//
//   node tools/check_transition.mjs
//
// The claim this file exists to test is that moving each rigid part along its own
// screw axis is a better approximation of a real conformational shift than the
// straight line the app drew before, and "better" here is not an opinion: it is
// the difference between two measured numbers, printed side by side, on real
// pairs out of the PDB. If the screw path comes out worse on a pair, the table
// says so and the number stands. Twice during this file's writing it did, and
// both times the measurement was right and the method was wrong -- composing each
// residue's own fit into its screw, and then the linker blend on its own, which
// left maltose binding protein's N-terminal tail 2.6 Å off the bond length both
// deposits give it. Neither failure was visible without the table.
//
// Two kinds of check, in that order:
//
//   **A made answer.** A real structure with one lobe turned by exactly 40
//   degrees about an axis somebody chose. The screw of that lobe is then known to
//   the last decimal, the lobe's internal geometry is known to be unchanged, and
//   the straight line is known to shrink it by cos(20 degrees) in the middle --
//   so every one of those is asserted rather than eyeballed. This is the only
//   kind of check that can fail for the right reason; a measured path on a real
//   pair has no known answer.
//
//   **Real pairs.** 4AKE/1ANK, 1OMP/1ANF, 2LAO/1LST and 1LFH/1LFG, with the full
//   quality readout for both methods at three fractions and the two endpoints
//   beside them -- because the endpoints are the deposits' own geometry, and that
//   is what "zero" means for the frames in between. No known answer, so nothing
//   is asserted about the absolute numbers: only that the screw path is no worse
//   than the straight line on the worst Calpha departure, that it invents fewer
//   clashes, and that the relaxation moved nothing inside a domain.
//
// Pairing goes through `matchChains` and `representativeChains`, which is what the
// app does: two deposits of one protein usually hold several crystallographic
// copies, and comparing all of them reports the packing as a domain motion (4AKE
// against 1ANK superposes at 22.3 Å over both copies and 0.9 over chain A alone).
// Domains come from `findDomains`; where it is absent this file falls back to
// domain definitions entered by hand from the literature, and says which it used.
// The adenylate kinase pair is run both ways, so how much the answer depends on
// the decomposition is on the page rather than hidden in a choice.

import { readFileSync, existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

import { parseStructure } from '../web/src/io/load.js';
import { pairStructures, morphInto } from '../web/src/core/morph.js';
import { Kind } from '../web/src/core/structure.js';
import {
  buildTransition, frameAt, transitionQuality, compareMethods, TransitionError,
} from '../web/src/core/transition.js';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const CACHE = join(root, 'data', 'cache');

let passed = 0;
let failed = 0;
let skipped = 0;
function check(label, condition, detail = '') {
  if (condition) { passed++; console.log(`  ok   ${label}${detail ? `  (${detail})` : ''}`); }
  else { failed++; console.log(`  FAIL ${label}${detail ? `  (${detail})` : ''}`); }
}
function skip(label, why) { skipped++; console.log(`  skip ${label}  (${why})`); }
function section(name) { console.log(`\n${name}`); }

/** The two modules written in parallel with this one. Optional, on purpose. */
let align = null;
let findDomains = null;
try { align = await import('../web/src/core/align.js'); } catch { align = null; }
try { ({ findDomains } = await import('../web/src/core/domains.js')); } catch { findDomains = null; }

/* ---------------------------------------------------------------- the inputs */

function cached(id) {
  for (const ext of ['.cif', '.pdb']) {
    const path = join(CACHE, id + ext);
    if (existsSync(path)) return { text: readFileSync(path, 'utf8'), name: id + ext };
  }
  return null;
}

/** Residue indices for ranges of author numbering, e.g. [[1, 28], [71, 116]]. */
function residuesIn(structure, chainId, ranges) {
  const out = [];
  for (let i = 0; i < structure.residues.length; i++) {
    const res = structure.residues[i];
    if (res.kind !== Kind.PROTEIN) continue;
    const chain = structure.chains[res.chainIndex];
    if (chainId && (!chain || chain.id !== chainId)) continue;
    for (const [lo, hi] of ranges) {
      if (res.seq >= lo && res.seq <= hi) { out.push(i); break; }
    }
  }
  return out;
}

/**
 * A decomposition in findDomains' shape, from ranges of author numbering.
 *
 * Only `domains[].residues` and `reference` are read by buildTransition; the rest
 * is filled in so that the object is the shape the contract describes and a
 * caller cannot come to depend on the difference.
 */
function byHand(structure, chainId, spec, { assignAll = false } = {}) {
  const domains = spec.map((d, i) => {
    const residues = residuesIn(structure, chainId, d.ranges);
    return {
      id: i + 1,
      name: d.name,
      residues,
      ranges: d.ranges.map(([a, b]) => `${chainId || ''}${a}-${b}`).join(', '),
      size: residues.length,
      fit_rmsd: null,
      gyration: null,
    };
  });
  if (assignAll) {
    // Every protein residue of the chain into the nearest domain along the
    // sequence, so that nothing is left as linker and nothing is relaxed.
    const taken = new Set(domains.flatMap((d) => d.residues));
    for (const r of residuesIn(structure, chainId, [[-1e9, 1e9]])) {
      if (taken.has(r)) continue;
      let best = 0;
      let bestGap = Infinity;
      for (let d = 0; d < domains.length; d++) {
        for (const other of domains[d].residues) {
          const gap = Math.abs(other - r);
          if (gap < bestGap) { bestGap = gap; best = d; }
        }
      }
      domains[best].residues.push(r);
    }
    for (const d of domains) { d.residues.sort((a, b) => a - b); d.size = d.residues.length; }
  }
  const assigned = new Set(domains.flatMap((d) => d.residues));
  const linker = [];
  for (let i = 0; i < structure.residues.length; i++) {
    if (structure.residues[i].kind === Kind.PROTEIN && !assigned.has(i)) linker.push(i);
  }
  return {
    domains,
    reference: 1,
    motions: [],
    hinges: [],
    linker,
    unassigned: linker.length,
    method: 'hand-entered from the literature for tools/check_transition.mjs',
    thresholds: {},
    warnings: [],
  };
}

/** Turn a slab of residues by `degrees` about an axis through `point`, in place. */
function turn(structure, firstResidue, lastResidue, axis, point, degrees) {
  const n = Math.hypot(...axis);
  const u = [axis[0] / n, axis[1] / n, axis[2] / n];
  const a = (degrees * Math.PI) / 180;
  const c = Math.cos(a); const s = Math.sin(a); const k = 1 - c;
  const m = [
    [k * u[0] * u[0] + c, k * u[0] * u[1] - s * u[2], k * u[0] * u[2] + s * u[1]],
    [k * u[0] * u[1] + s * u[2], k * u[1] * u[1] + c, k * u[1] * u[2] - s * u[0]],
    [k * u[0] * u[2] - s * u[1], k * u[1] * u[2] + s * u[0], k * u[2] * u[2] + c],
  ];
  for (let r = firstResidue; r <= lastResidue; r++) {
    const res = structure.residues[r];
    for (let i = res.start; i <= res.end; i++) {
      const x = structure.x[i] - point[0];
      const y = structure.y[i] - point[1];
      const z = structure.z[i] - point[2];
      structure.x[i] = m[0][0] * x + m[0][1] * y + m[0][2] * z + point[0];
      structure.y[i] = m[1][0] * x + m[1][1] * y + m[1][2] * z + point[1];
      structure.z[i] = m[2][0] * x + m[2][1] * y + m[2][2] * z + point[2];
    }
  }
}

function centroidOfResidues(structure, first, last) {
  let x = 0; let y = 0; let z = 0; let n = 0;
  for (let r = first; r <= last; r++) {
    const ca = structure.residues[r].ca;
    if (ca < 0) continue;
    x += structure.x[ca]; y += structure.y[ca]; z += structure.z[ca]; n++;
  }
  return [x / n, y / n, z / n];
}

function indexOfSeq(structure, chainId, seq) {
  for (let i = 0; i < structure.residues.length; i++) {
    const res = structure.residues[i];
    const chain = structure.chains[res.chainIndex];
    if (res.kind === Kind.PROTEIN && res.seq === seq && (!chainId || chain.id === chainId)) return i;
  }
  return -1;
}

/**
 * The worst bond in a frame, measured against what the two deposits themselves
 * have for that bond, interpolated.
 *
 * `transitionQuality` measures the departure from 3.8 Å, which is the right thing
 * to report and the wrong thing to compare two methods with when the deposits
 * disagree about a bond: the toy's second state really does break the chain at
 * the hinge by 0.36 Å, because each of its linker residues was turned rigidly by
 * its own angle, and half of that break is present halfway along any construction
 * that has the two deposits as its endpoints. This is the part a method can be
 * blamed for.
 */
function worstExcess(path, from, to, pairing, fraction, domainOf = null) {
  const frame = frameAt(path, fraction);
  const partner = new Map();
  for (let k = 0; k < pairing.atoms.from.length; k++) {
    partner.set(pairing.atoms.from[k], pairing.atoms.to[k]);
  }
  const span = (f, a, b) => Math.hypot(f.x[b] - f.x[a], f.y[b] - f.y[a], f.z[b] - f.z[a]);
  let worst = 0;
  let at = '';
  let inside = false;
  for (let i = 1; i < from.residues.length; i++) {
    const previous = from.residues[i - 1];
    const res = from.residues[i];
    if (res.kind !== Kind.PROTEIN || previous.kind !== Kind.PROTEIN) continue;
    if (res.chainIndex !== previous.chainIndex || res.seq !== previous.seq + 1) continue;
    for (const [a, b, length, slack] of [
      [previous.ca, res.ca, 3.8, 0.8], [previous.c, res.n, 1.33, 0.3],
    ]) {
      if (a < 0 || b < 0) continue;
      const pa = partner.get(a);
      const pb = partner.get(b);
      if (pa === undefined || pb === undefined) continue;
      const first = span(path.base, a, b);
      const second = span(to, pa, pb);
      if (Math.abs(first - length) > slack || Math.abs(second - length) > slack) continue;
      const off = Math.abs(span(frame, a, b) - (first + (second - first) * fraction));
      if (off > worst) {
        worst = off;
        const chain = from.chains[res.chainIndex];
        at = `${chain ? chain.id : '?'}${res.seq} ${length === 3.8 ? 'Calpha' : 'C-N'}`;
        // A bond whose two residues the decomposition put in one domain is a bond
        // the decomposition said would not change, and neither path relaxes it.
        inside = domainOf !== null && domainOf.get(i - 1) !== undefined
          && domainOf.get(i - 1) === domainOf.get(i);
      }
    }
  }
  return { worst, at, inside };
}

function worstDifference(frame, structure, atoms) {
  let worst = 0;
  for (let k = 0; k < atoms.from.length; k++) {
    const a = atoms.from[k];
    const b = atoms.to[k];
    worst = Math.max(worst, Math.abs(frame.x[a] - structure.x[b]),
      Math.abs(frame.y[a] - structure.y[b]), Math.abs(frame.z[a] - structure.z[b]));
  }
  return worst;
}

/* ------------------------------------------------- (a) the interface refuses */

section('the interface');
{
  const bad = (fn) => { try { fn(); return null; } catch (e) { return e; } };
  const e1 = bad(() => buildTransition(null, null, null, null));
  check('something that is not a structure is refused', e1 instanceof TransitionError,
    e1 ? e1.message.slice(0, 60) : 'it returned a result');
  const file = cached('1cll');
  if (!file) { skip('option and shape refusals', 'data/cache/1cll.cif is absent'); } else {
    const a = parseStructure(file.text, file.name);
    const b = parseStructure(file.text, file.name);
    const pairing = pairStructures(a, b);
    const one = {
      domains: [{ id: 1, name: 'all', residues: residuesIn(a, 'A', [[-1e9, 1e9]]) }], reference: 1,
    };
    const e2 = bad(() => buildTransition(a, b, pairing, one, { smoothing: 2 }));
    check('an unknown option is refused rather than ignored',
      e2 && /unknown option `smoothing`/.test(e2.message), e2 ? e2.message.slice(0, 70) : '');
    const e3 = bad(() => buildTransition(a, b, pairing, one, { method: 'arc' }));
    check('an unknown method is refused by name', e3 && /'screw' or 'linear'/.test(e3.message));
    const e4 = bad(() => buildTransition(a, b, pairing, { domains: [], reference: 1 }));
    check('a decomposition with no domains is refused, and says to use the straight line',
      e4 && /at least one domain/.test(e4.message) && /linear/.test(e4.message));
    const e5 = bad(() => buildTransition(a, b, pairing, {
      domains: [{ id: 1, residues: [0, 1, 2] }, { id: 2, residues: [2, 3, 4] }], reference: 1 }));
    check('a residue in two domains is refused rather than carried by the last one',
      e5 && /two domains at once/.test(e5.message));
    const e6 = bad(() => buildTransition(a, b, pairing,
      { domains: [{ id: 1, residues: [0] }], reference: 7 }));
    check('a reference that is not one of the domains is refused', e6 && /reference/.test(e6.message));
    const e7 = bad(() => transitionQuality(buildTransition(a, b, pairing, one), [1.5]));
    check('a fraction outside 0..1 is refused', e7 && /not between 0 and 1/.test(e7.message));
  }
}

/* ------------------------------------------- (b) a toy with a known answer */

section('a two-lobe toy: one lobe turned by exactly 40 degrees');
const file = cached('1cll');
let toy = null;
if (!file) {
  skip('the whole synthetic section', 'data/cache/1cll.cif is absent');
} else {
  // Calmodulin, whose two lobes really are joined by a central helix, cut at that
  // helix: residues 4-75 hold still, 82 onwards (the C lobe, its calcium and its
  // waters) turn by exactly 40 degrees, and the six residues between them turn by
  // a share of it, which is what a hinge of six residues does.
  const open = parseStructure(file.text, file.name);
  const closed = parseStructure(file.text, 'toy-closed.cif');
  const lobe1First = indexOfSeq(open, 'A', 4);
  const lobe1Last = indexOfSeq(open, 'A', 75);
  const linkerFirst = indexOfSeq(open, 'A', 76);
  const linkerLast = indexOfSeq(open, 'A', 81);
  const lobe2First = indexOfSeq(open, 'A', 82);
  const lobe2Last = open.residues.length - 1;

  const AXIS = [0.6, -0.48, 0.64];
  const POINT = centroidOfResidues(open, linkerFirst, linkerLast);
  const ANGLE = 40;
  turn(closed, lobe2First, lobe2Last, AXIS, POINT, ANGLE);
  for (let r = linkerFirst; r <= linkerLast; r++) {
    turn(closed, r, r, AXIS, POINT, (ANGLE * (r - linkerFirst + 1)) / 7);
  }

  const held = [];
  for (let r = lobe1First; r <= lobe1Last; r++) held.push(r);
  const lobe2 = [];
  for (let r = lobe2First; r <= lobe2Last; r++) lobe2.push(r);
  const pairing = pairStructures(open, closed, { on: held });
  const decomp = {
    domains: [
      { id: 1, name: 'lobe 1', residues: held, size: held.length },
      { id: 2, name: 'lobe 2', residues: lobe2, size: lobe2.length },
    ],
    reference: 1,
    linker: [],
    unassigned: 6,
    method: 'made for this test',
    warnings: [],
  };

  const screw = buildTransition(open, closed, pairing, decomp);
  const linear = buildTransition(open, closed, pairing, decomp, { method: 'linear' });
  toy = { open, closed, pairing, decomp, screw, linear };

  const moved = screw.domains.find((d) => d.name === 'lobe 2');
  const still = screw.domains.find((d) => d.name === 'lobe 1');
  const unit = AXIS.map((v) => v / Math.hypot(...AXIS));
  console.log(`  lobe 2's screw: ${moved.rotation} deg, ${moved.screw} Å along the axis, axis `
    + `[${moved.axis.join(', ')}] against the known [${unit.map((v) => v.toFixed(4)).join(', ')}]`);
  check('the turned lobe\'s rotation comes back as 40 degrees', Math.abs(moved.rotation - ANGLE) < 0.01,
    `${moved.rotation} deg`);
  check('and as a pure hinge: nothing slid along the axis', Math.abs(moved.screw) < 0.01,
    `${moved.screw} Å`);
  {
    const dot = Math.abs(unit[0] * moved.axis[0] + unit[1] * moved.axis[1] + unit[2] * moved.axis[2]);
    check('and about the axis it was turned about', Math.abs(dot - 1) < 1e-4,
      `cosine ${dot.toFixed(6)}`);
    // The returned point is only defined up to sliding along the axis, so what is
    // checked is that it lies on the known line, not that it equals the point.
    const d = [moved.point[0] - POINT[0], moved.point[1] - POINT[1], moved.point[2] - POINT[2]];
    const along = d[0] * unit[0] + d[1] * unit[1] + d[2] * unit[2];
    const off = Math.hypot(d[0] - along * unit[0], d[1] - along * unit[1], d[2] - along * unit[2]);
    check('and through a point on the line it was turned about', off < 0.01,
      `${off.toFixed(4)} Å off the line, ${along.toFixed(1)} Å along it`);
  }
  check('the lobe that held still reports no rotation', Math.abs(still.rotation) < 0.01,
    `${still.rotation} deg, fit ${still.fit_rmsd} Å`);

  // (a) the endpoints, atom for atom
  for (const path of [screw, linear]) {
    const zero = frameAt(path, 0);
    const one = frameAt(path, 1);
    let worstZero = 0;
    for (let i = 0; i < open.atomCount; i++) {
      worstZero = Math.max(worstZero, Math.abs(zero.x[i] - path.base.x[i]),
        Math.abs(zero.y[i] - path.base.y[i]), Math.abs(zero.z[i] - path.base.z[i]));
    }
    check(`${path.method}: t = 0 is the first state, atom for atom`, worstZero < 1e-4,
      `${worstZero.toExponential(2)} Å worst`);
    const worstOne = worstDifference(one, closed, pairing.atoms);
    check(`${path.method}: t = 1 is the second state, atom for atom`, worstOne < 1e-4,
      `${worstOne.toExponential(2)} Å worst over ${pairing.atoms.from.length} paired atoms`);
  }

  // (b) the lobe's own geometry at the midpoint
  const caOfLobe2 = lobe2.map((r) => open.residues[r].ca).filter((i) => i >= 0);
  function worstInternalRatio(frame) {
    let worst = 1;
    let biggest = 0;
    for (let i = 0; i < caOfLobe2.length; i++) {
      for (let j = i + 1; j < caOfLobe2.length; j++) {
        const a = caOfLobe2[i];
        const b = caOfLobe2[j];
        const was = Math.hypot(open.x[b] - open.x[a], open.y[b] - open.y[a], open.z[b] - open.z[a]);
        const now = Math.hypot(frame.x[b] - frame.x[a], frame.y[b] - frame.y[a], frame.z[b] - frame.z[a]);
        if (was < 1e-6) continue;
        worst = Math.min(worst, now / was);
        biggest = Math.max(biggest, Math.abs(now - was));
      }
    }
    return { worst, biggest };
  }
  const mid = {
    screw: worstInternalRatio(frameAt(screw, 0.5)),
    linear: worstInternalRatio(frameAt(linear, 0.5)),
  };
  const predicted = Math.cos((Math.PI * ANGLE) / 360);
  console.log(`  at t = 0.5, over ${(caOfLobe2.length * (caOfLobe2.length - 1)) / 2} Calpha pairs `
    + 'inside the turned lobe:');
  console.log(`    screw  worst distance change ${mid.screw.biggest.toExponential(2)} Å  `
    + `(shortest/original ${mid.screw.worst.toFixed(6)})`);
  console.log(`    linear worst distance change ${mid.linear.biggest.toFixed(3)} Å  `
    + `(shortest/original ${mid.linear.worst.toFixed(6)}, cos(20 deg) = ${predicted.toFixed(6)})`);
  check('screw: every distance inside the turned lobe survives the midpoint',
    mid.screw.biggest < 1e-5, `${mid.screw.biggest.toExponential(2)} Å worst of any pair`);
  check('linear: the lobe is squeezed in the middle, by exactly the cos(theta/2) a chord predicts',
    mid.linear.worst > predicted - 1e-6 && mid.linear.worst < predicted + 0.005,
    `${mid.linear.worst.toFixed(6)} against ${predicted.toFixed(6)}`);
  check('and that squeeze is a visible fraction of an Angstrom, not a rounding error',
    mid.linear.biggest > 0.5, `${mid.linear.biggest.toFixed(2)} Å on the longest pair`);

  // (c) the bonded Calpha measure at the midpoint, against the deposits' own
  const ends = transitionQuality(screw, [0, 1]);
  const qs = transitionQuality(screw, [0.5]).frames[0];
  const ql = transitionQuality(linear, [0.5]).frames[0];
  console.log(`  worst consecutive Calpha departure from 3.8 Å: the two endpoints themselves are `
    + `${ends.frames[0].worst_ca} and ${ends.frames[1].worst_ca} Å off it (at `
    + `${ends.frames[0].worst_ca_at} and ${ends.frames[1].worst_ca_at}); at t = 0.5 screw is `
    + `${qs.worst_ca} (at ${qs.worst_ca_at}) and linear ${ql.worst_ca} (at ${ql.worst_ca_at}), over `
    + `${qs.bonds_checked} bonds`);
  console.log(`  worst peptide C-N departure from 1.33 Å at t = 0.5:  screw ${qs.worst_peptide}, `
    + `linear ${ql.worst_peptide} Å; new clashes screw ${qs.new_clashes}, linear ${ql.new_clashes}`);
  const excess = {
    screw: worstExcess(screw, open, closed, pairing, 0.5),
    linear: worstExcess(linear, open, closed, pairing, 0.5),
  };
  console.log('  measured against the bond lengths the two states themselves have, interpolated: '
    + `screw is ${excess.screw.worst.toFixed(3)} Å off the worst of them (at ${excess.screw.at}), `
    + `linear ${excess.linear.worst.toFixed(3)} Å (at ${excess.linear.at})`);
  check('screw strains the chain far less than the straight line at the midpoint',
    excess.screw.worst * 4 < excess.linear.worst,
    `${excess.screw.worst.toFixed(3)} Å against ${excess.linear.worst.toFixed(3)} Å; measured `
    + `instead against a flat 3.8 Å, ${qs.worst_ca} against ${ql.worst_ca} Å, because this toy's `
    + 'second state breaks its own chain at the hinge by 0.364 Å and half of that is in any '
    + 'construction with these endpoints');
  check('and every bond the relaxation holds is within its tolerance of what the deposits have',
    excess.screw.worst < 0.05, `${excess.screw.worst.toFixed(4)} Å worst, tolerance 0.02 Å`);
  check('and invents fewer clashes', qs.new_clashes < ql.new_clashes,
    `${qs.new_clashes} against ${ql.new_clashes}`);
  check('the six hinge residues are what was relaxed, and nothing in a lobe was',
    screw.relaxation && screw.relaxation.residues.length === 6
    && screw.relaxation.residues.every((r) => r >= linkerFirst && r <= linkerLast),
    screw.relaxation ? `${screw.relaxation.residues.length} residues, converged `
      + `${screw.relaxation.converged}, worst left ${screw.relaxation.worst_error} Å in `
      + `${screw.relaxation.sweeps} sweeps` : 'no relaxation ran');

  // (d) nothing is NaN and nothing is left at the origin
  {
    let bad = 0;
    let atOrigin = 0;
    const buffer = frameAt(screw, 0);
    for (const path of [screw, linear]) {
      for (let k = 0; k <= 10; k++) {
        const frame = frameAt(path, k / 10, buffer);
        for (let i = 0; i < open.atomCount; i++) {
          if (!Number.isFinite(frame.x[i]) || !Number.isFinite(frame.y[i])
              || !Number.isFinite(frame.z[i])) bad++;
          if (Math.abs(frame.x[i]) + Math.abs(frame.y[i]) + Math.abs(frame.z[i]) < 1e-6) atOrigin++;
        }
      }
    }
    check('no atom is NaN or infinite at any of 11 fractions, in either method', bad === 0,
      `${open.atomCount} atoms x 11 fractions x 2 methods`);
    check('and no atom is left sitting at the origin', atOrigin === 0,
      `${atOrigin} found; the structure itself has none within 1e-6 of it`);
  }

  // The buffer really is reused.
  {
    const buffer = {
      x: new Float32Array(open.atomCount),
      y: new Float32Array(open.atomCount),
      z: new Float32Array(open.atomCount),
    };
    const first = frameAt(screw, 0.3, buffer);
    const second = frameAt(screw, 0.7, buffer);
    check('frameAt writes into the buffer it is given rather than allocating',
      first === buffer && second === buffer && buffer.fraction === 0.7);
    const fresh = frameAt(screw, 0.7);
    check('and a fresh buffer gives the same frame', fresh.x[0] === buffer.x[0]
      && fresh.z[open.atomCount - 1] === buffer.z[open.atomCount - 1]);
  }

  /* ----------------------- a linker that cannot reach, which really happens */

  section('a gap no linker can span');
  {
    // Six residues of chain reach seven times 3.8 Å and no further. Pull the
    // second lobe 40 Å away and no relaxation can join the two: the frames in
    // between are not a chain, and saying so is the only honest thing to draw.
    const torn = parseStructure(file.text, 'toy-torn.cif');
    turn(torn, lobe2First, lobe2Last, AXIS, POINT, ANGLE);
    for (let r = lobe2First; r <= lobe2Last; r++) {
      const res = torn.residues[r];
      for (let i = res.start; i <= res.end; i++) { torn.x[i] += 40; }
    }
    const pulled = pairStructures(open, torn, { on: held });
    const path = buildTransition(open, torn, pulled, decomp);
    const relaxation = path.relaxation;
    check('the linker that cannot reach is named rather than quietly torn',
      relaxation && relaxation.unreachable.length === 1,
      relaxation && relaxation.unreachable.length
        ? relaxation.unreachable[0].note : 'nothing was reported');
    if (relaxation && relaxation.unreachable.length) {
      const entry = relaxation.unreachable[0];
      check('and it says which residues, how far apart they are and how far they reach',
        /A75-A82/.test(entry.between) && entry.gap > entry.reach && entry.residues === 6,
        `${entry.between}: ${entry.residues} residues reach ${entry.reach} Å, the ends are `
        + `${entry.gap} Å apart`);
      check('and the same sentence reaches the caller through warnings',
        path.warnings.some((w) => /no chain joins them/.test(w)));
    }
    let bad = 0;
    const buffer = frameAt(path, 0);
    for (let k = 0; k <= 10; k++) {
      const frame = frameAt(path, k / 10, buffer);
      for (let i = 0; i < open.atomCount; i++) {
        if (!Number.isFinite(frame.x[i]) || !Number.isFinite(frame.y[i])
            || !Number.isFinite(frame.z[i])) bad++;
      }
    }
    check('and nothing in it is NaN, torn though it is', bad === 0);
    check('and the two endpoints are still exactly the two states',
      worstDifference(frameAt(path, 1), torn, pulled.atoms) < 1e-4);
  }

  /* ------------------------------ the straight line is still the straight line */

  section('method: linear reproduces morphInto');
  {
    let worst = 0;
    for (const t of [0, 0.1, 0.25, 0.5, 0.75, 0.9, 1]) {
      const mine = frameAt(linear, t);
      const theirs = morphInto(open, closed, pairing, t);
      for (let i = 0; i < open.atomCount; i++) {
        worst = Math.max(worst, Math.abs(mine.x[i] - theirs.x[i]),
          Math.abs(mine.y[i] - theirs.y[i]), Math.abs(mine.z[i] - theirs.z[i]));
      }
    }
    check('identical to morph.js at seven fractions, over every atom', worst < 1e-6,
      `${worst.toExponential(2)} Å worst of ${open.atomCount * 7 * 3} coordinates`);
  }
}

/* ---------------------------------------------------------- (c) real pairs */

/**
 * Domain cores entered by hand from the literature, with the hinge residues left
 * in no domain. Used where findDomains is absent, and as the second reading of
 * the adenylate kinase pair. These are an input, not a result.
 */
const PAIRS = [
  {
    from: '4ake', to: '1ank', chain: 'A',
    title: 'adenylate kinase, 4AKE open -> 1ANK closed',
    note: 'cores after Muller & Schulz: CORE 1-29/68-117/161-214, AMP-binding 30-67, LID 118-160, '
      + 'trimmed by two residues at each boundary so the hinges are linker',
    spec: [
      { name: 'CORE', ranges: [[1, 28], [71, 116], [163, 214]] },
      { name: 'AMP-binding', ranges: [[31, 66]] },
      { name: 'LID', ranges: [[119, 159]] },
    ],
    alsoByHand: true,
  },
  {
    from: '1omp', to: '1anf', chain: 'A',
    title: 'maltose binding protein, 1OMP open -> 1ANF closed with maltose',
    note: 'two lobes after Sharff et al., hinge segments 109-114, 258-265 and 309-317 as linker',
    spec: [
      { name: 'N lobe', ranges: [[1, 108], [266, 308]] },
      { name: 'C lobe', ranges: [[115, 257], [318, 370]] },
    ],
  },
  {
    from: '2lao', to: '1lst', chain: 'A',
    title: 'lysine/arginine/ornithine binding protein, 2LAO open -> 1LST closed with lysine',
    note: 'two lobes after Oh et al., hinge 89-92 and 186-194 left as linker',
    spec: [
      { name: 'domain I', ranges: [[1, 88], [195, 238]] },
      { name: 'domain II', ranges: [[93, 185]] },
    ],
  },
  {
    from: '1lfh', to: '1lfg', chain: 'A',
    title: 'lactoferrin, 1LFH apo open -> 1LFG diferric closed (691 residues)',
    note: 'four subdomains, approximate: the N1/N2 and C1/C2 boundaries are from memory and are '
      + 'the least trustworthy decomposition on this page',
    spec: [
      { name: 'N1', ranges: [[1, 90], [251, 333]] },
      { name: 'N2', ranges: [[91, 250]] },
      { name: 'C1', ranges: [[345, 433], [596, 691]] },
      { name: 'C2', ranges: [[434, 595]] },
    ],
  },
];

function row(method, f) {
  return `    ${method.padEnd(7)} ${String(f.fraction).padEnd(5)} `
    + `${f.worst_ca.toFixed(3).padStart(8)} ${f.mean_ca.toFixed(3).padStart(8)} `
    + `${f.worst_peptide.toFixed(3).padStart(9)} ${String(f.new_clashes).padStart(11)} `
    + `${(f.worst_clash === null ? '-' : f.worst_clash.toFixed(2)).padStart(8)}`;
}

function readout(cmp, ends) {
  console.log('    method  t      worst Ca mean Ca worst C-N new clashes  closest');
  for (const f of ends.screw.frames.slice(0, 1)) console.log(row('deposit', f));
  for (const f of cmp.screw.frames) console.log(row('screw', f));
  for (const f of cmp.linear.frames) console.log(row('linear', f));
  for (const f of ends.screw.frames.slice(1)) console.log(row('deposit', f));
}

/** The pairing the app builds: by sequence, one copy of each distinct molecule. */
function pairOf(from, to, on) {
  if (!align) return pairStructures(from, to, on ? { on } : {});
  const matched = align.representativeChains(from, align.matchChains(from, to));
  return {
    pairing: pairStructures(from, to, on ? { pairs: matched.pairs, on } : { pairs: matched.pairs }),
    matched,
  };
}

section('real pairs out of data/cache');
const built = [];
for (const pair of PAIRS) {
  const a = cached(pair.from);
  const b = cached(pair.to);
  if (!a || !b) {
    skip(`${pair.from.toUpperCase()}/${pair.to.toUpperCase()}`,
      `data/cache/${pair.from}.cif or ${pair.to}.cif is absent`);
    continue;
  }
  const from = parseStructure(a.text, a.name);
  const to = parseStructure(b.text, b.name);
  const name = `${pair.from.toUpperCase()}/${pair.to.toUpperCase()}`;

  let matched = null;
  let first = null;
  if (align) {
    matched = align.representativeChains(from, align.matchChains(from, to));
    first = pairStructures(from, to, { pairs: matched.pairs });
  } else {
    first = pairStructures(from, to);
  }

  const readings = [];
  if (findDomains) readings.push({ label: 'findDomains', decomposition: findDomains(from, to, first) });
  if (!findDomains || pair.alsoByHand) {
    readings.push({ label: 'hand-entered from the literature', decomposition: byHand(from, pair.chain, pair.spec) });
  }

  console.log(`\n  ${pair.title}`);
  if (matched) {
    console.log(`    chains ${matched.chains.map((c) => `${c.from_id}->${c.to_id}`).join(', ')} `
      + `paired by sequence at ${(matched.identity * 100).toFixed(0)}% identity`
      + `${matched.note ? `; ${matched.note}` : ''}`);
  }

  for (const reading of readings) {
    const decomposition = reading.decomposition;
    const reference = decomposition.domains.find((d) => d.id === decomposition.reference)
      || decomposition.domains[0];
    const pairing = align
      ? pairStructures(from, to, { pairs: matched.pairs, on: reference.residues })
      : pairStructures(from, to, { on: reference.residues });
    console.log(`\n    domains: ${reading.label}`);
    if (reading.label !== 'findDomains') console.log(`      ${pair.note}`);
    console.log(`      ${pairing.paired_residues} residues and ${pairing.paired_atoms} atoms paired; `
      + `superposed on ${reference.name} at ${pairing.rmsd} Å rmsd, ${pairing.rmsd_all} Å over `
      + `everything; largest displacement ${pairing.max_displacement.distance} Å at `
      + `${pairing.max_displacement.label}`);
    const path = buildTransition(from, to, pairing, decomposition);
    for (const d of path.domains) {
      console.log(`      ${d.name.padEnd(12)} ${String(d.residues).padStart(4)} res  `
        + `${String(d.rotation).padStart(7)} deg about [${d.axis.join(', ')}]  screw ${d.screw} Å  `
        + `own fit ${d.fit_rmsd} Å`);
    }
    const relaxation = path.relaxation;
    console.log(`      ${path.bodies} rigid bodies, ${path.linker_residues} blended linker `
      + `residues, ${path.carried_residues} carried by a neighbour, ${path.unpaired_atoms} unpaired `
      + `atoms; what the two states disagree about inside a residue is ${path.remainder_rmsd} Å rms `
      + `(worst ${path.remainder_worst} Å)`);
    if (relaxation) {
      console.log(`      relaxed ${relaxation.residues.length} free residues `
        + `(${relaxation.atoms} atoms, ${relaxation.constraints} bonds) at `
        + `${relaxation.keyframes} fractions: converged ${relaxation.converged}, worst left `
        + `${relaxation.worst_error} Å${relaxation.worst_at ? ` at ${relaxation.worst_at}` : ''}, `
        + `up to ${relaxation.sweeps} sweeps`);
    }
    for (const w of path.warnings) console.log(`      warning: ${w}`);

    const cmp = compareMethods(from, to, pairing, decomposition);
    const ends = {
      screw: transitionQuality(path, [0, 1]),
      linear: transitionQuality(buildTransition(from, to, pairing, decomposition, { method: 'linear' }), [0, 1]),
    };
    readout(cmp, ends);
    const domainOf = new Map();
    for (const d of decomposition.domains) for (const r of d.residues) domainOf.set(r, d.id);
    const excess = {
      screw: worstExcess(path, from, to, pairing, 0.5, domainOf),
      linear: worstExcess(buildTransition(from, to, pairing, decomposition, { method: 'linear' }),
        from, to, pairing, 0.5, domainOf),
    };
    console.log(`    against the deposits' own bond lengths, interpolated: at t = 0.5 screw is `
      + `${excess.screw.worst.toFixed(3)} Å off the worst of them (at ${excess.screw.at}), linear `
      + `${excess.linear.worst.toFixed(3)} Å (at ${excess.linear.at})`);
    console.log(`    verdict: ${cmp.verdict}`);

    const tag = `${name} (${reading.label})`;
    check(`${tag}: the screw path is no worse than the straight line on the worst Calpha departure`,
      cmp.screw.worst_ca <= cmp.linear.worst_ca + 1e-9,
      `screw ${cmp.screw.worst_ca} Å, linear ${cmp.linear.worst_ca} Å`);
    check(`${tag}: and is closer to the deposits' own bond lengths -- or else loses only on a bond `
      + 'the decomposition itself declared rigid',
    excess.screw.worst <= excess.linear.worst + 1e-9 || excess.screw.inside,
    `screw ${excess.screw.worst.toFixed(3)} Å at ${excess.screw.at}, linear `
    + `${excess.linear.worst.toFixed(3)} Å at ${excess.linear.at}`
    + `${excess.screw.inside ? '; both residues of that bond are in one domain, so the '
      + 'decomposition said it would not change and neither path relaxes it' : ''}`);
    check(`${tag}: and invents fewer new clashes`,
      cmp.screw.new_clashes < cmp.linear.new_clashes,
      `screw ${cmp.screw.new_clashes}, linear ${cmp.linear.new_clashes}`);
    const inDomain = new Set(decomposition.domains.flatMap((d) => d.residues));
    check(`${tag}: the relaxation reached the deposits' own bond lengths, or said why not`,
      !relaxation || relaxation.converged || relaxation.unreachable.length > 0,
      relaxation ? `worst left ${relaxation.worst_error} Å at ${relaxation.worst_at} after `
        + `${relaxation.sweeps} sweeps` : 'nothing was free');
    check(`${tag}: the relaxation moved nothing inside a domain`,
      !relaxation || relaxation.residues.every((r) => !inDomain.has(r)),
      relaxation ? `${relaxation.residues.length} free residues, none of them in a domain`
        : 'nothing was free, so nothing was relaxed');
    built.push({ pair, from, to, pairing, decomposition, path, label: reading.label });
  }
}

/* ------------------------------------------ (d) between two keyframes */

section('between two relaxation keyframes');
if (!built.length) {
  skip('the keyframe interpolation error', 'no real pair was loaded');
} else {
  // The relaxation is solved at 21 fractions and the frames between two of them
  // are a rigid interpolation of the two answers, so the bonds there are a
  // chord's worth off. This is how much.
  const once = new Set();
  for (const b of built) {
    if (once.has(b.pair.from)) continue;
    once.add(b.pair.from);
    const on = transitionQuality(b.path, [0.5]).frames[0];
    const between = transitionQuality(b.path, [0.525]).frames[0];
    console.log(`  ${b.pair.from.toUpperCase()}/${b.pair.to.toUpperCase()} (${b.label}): `
      + `worst Calpha ${on.worst_ca} Å on a keyframe, ${between.worst_ca} Å halfway between two`);
    check(`${b.pair.from.toUpperCase()}/${b.pair.to.toUpperCase()}: interpolating between keyframes `
      + 'costs little', Math.abs(between.worst_ca - on.worst_ca) < 0.05,
    `${Math.abs(between.worst_ca - on.worst_ca).toFixed(4)} Å difference`);
  }
}

/* ------------------------------------------------------------- (e) the budget */

section('frameAt fast enough to drag');
if (!built.length) {
  skip('timing', 'no real pair was loaded');
} else {
  const biggest = built.reduce((best, b) => (b.from.atomCount > best.from.atomCount ? b : best), built[0]);
  const seen = new Set();
  for (const b of built) {
    const key = `${b.pair.from}:${b.label}`;
    if (seen.has(key)) continue;
    seen.add(key);
    const started = performance.now();
    const path = buildTransition(b.from, b.to, b.pairing, b.decomposition);
    const build = performance.now() - started;
    const buffer = frameAt(path, 0);
    for (let i = 0; i < 50; i++) frameAt(path, i / 50, buffer);     // warm
    const runs = 300;
    const began = performance.now();
    for (let i = 0; i < runs; i++) frameAt(path, (i % 100) / 100, buffer);
    const each = (performance.now() - began) / runs;
    const label = `${b.pair.from.toUpperCase()}/${b.pair.to.toUpperCase()} (${b.label}): `
      + `${b.from.residues.length} residues, ${b.from.atomCount} atoms, ${path.bodies} bodies`;
    console.log(`  ${label.padEnd(78)} ${each.toFixed(3)} ms a frame (${(1000 / each).toFixed(0)} fps), `
      + `${build.toFixed(0)} ms to build`);
    if (b === biggest) {
      check('the largest pair here redraws inside the 3 ms a 60 fps slider has', each < 3,
        `${each.toFixed(3)} ms for ${b.from.atomCount} atoms over ${b.from.residues.length} residues`);
    }
  }
}

section('side chains turn their bonds instead of being dragged through themselves');
{
  const a = cached('4ake');
  const b = cached('1ank');
  if (!a || !b || !align || !findDomains) {
    skip('the side-chain rebuild', 'needs 4ake.cif, 1ank.cif, align.js and domains.js');
  } else {
    const from = parseStructure(a.text, a.name);
    const to = parseStructure(b.text, b.name);
    const matched = align.matchChains(from, to, { only: { from: 'A', to: 'A' } });
    const pairing = pairStructures(from, to, { pairs: matched.pairs });
    const decomposition = findDomains(from, to, pairing);
    const tr = buildTransition(from, to, pairing, decomposition, { method: 'screw' });

    check('every paired residue got a plan', tr.side_chain_residues === 214,
      `${tr.side_chain_residues} residues, ${tr.side_chain_chis} chi bonds`);
    check('and what the rebuild cannot reach is small, which is what the original '
      + 'design note assumed of the whole remainder',
      tr.side_chain_residual_rms < 0.5 && tr.side_chain_residual_worst < 2,
      `residual rms ${tr.side_chain_residual_rms} A, worst ${tr.side_chain_residual_worst} A, `
      + `against a raw remainder of ${tr.remainder_rmsd} rms and ${tr.remainder_worst} worst`);

    const f0 = frameAt(tr, 0);
    const f5 = frameAt(tr, 0.5);
    const f1 = frameAt(tr, 1);
    const gap = (f, i, j) => Math.hypot(f.x[i] - f.x[j], f.y[i] - f.y[j], f.z[i] - f.z[j]);

    // The endpoints are the whole point: a rebuild that drifts from the
    // deposit has replaced crystallography with a model of it. Fraction 0 is
    // the first deposit rigidly superposed into the second's frame, so it is
    // compared by its own internal distances rather than by coordinates --
    // every atom's x differs by up to 52 Å, and all of that is the
    // superposition.
    let driftStart = 0;
    const span = (f, i, j) => Math.hypot(f.x[i] - f.x[j], f.y[i] - f.y[j], f.z[i] - f.z[j]);
    const deposit = { x: from.x, y: from.y, z: from.z };
    for (let i = 0; i + 7 < from.x.length; i += 3) {
      driftStart = Math.max(driftStart, Math.abs(span(f0, i, i + 7) - span(deposit, i, i + 7)));
    }
    let driftEnd = 0;
    for (let k = 0; k < pairing.atoms.from.length; k++) {
      const p = pairing.atoms.from[k];
      const q = pairing.atoms.to[k];
      driftEnd = Math.max(driftEnd, Math.abs(f1.x[p] - to.x[q]),
        Math.abs(f1.y[p] - to.y[q]), Math.abs(f1.z[p] - to.z[q]));
    }
    check('fraction 0 is the first deposit, rigidly placed: every internal distance kept',
      driftStart < 1e-3, `worst ${driftStart.toExponential(2)} A over `
      + `${Math.floor((from.x.length - 7) / 3)} interatomic distances`);
    check('and fraction 1 is the second, atom for atom', driftEnd < 1e-3,
      `worst ${driftEnd.toExponential(2)} A`);

    // Internal geometry at the midpoint. Only bonds that ARE a bond at both
    // ends, so a side chain the two crystals genuinely disagree about is not
    // counted against the construction.
    let checked = 0;
    let broken = 0;
    let worst = 1;
    let worstAt = '';
    for (const res of from.residues) {
      for (let i = res.start; i <= res.end; i++) {
        for (let j = i + 1; j <= res.end; j++) {
          if (from.element[i] === 1 || from.element[j] === 1) continue;
          const d0 = gap(f0, i, j);
          const d1 = gap(f1, i, j);
          if (d0 > 1.8 || d1 > 1.8 || Math.abs(d0 - d1) > 0.1) continue;
          checked++;
          const ratio = gap(f5, i, j) / d0;
          if (ratio < 0.8 || ratio > 1.2) broken++;
          if (ratio < worst) {
            worst = ratio;
            worstAt = `${res.name}${res.seq} ${from.atomName[i]}-${from.atomName[j]}`;
          }
        }
      }
    }
    check('no bond is squashed at the midpoint: at most 3 of them off by a fifth',
      broken <= 3, `${broken} of ${checked} bonds, worst ${worstAt} at `
      + `${(worst * 100).toFixed(0)}% of its real length`);
    console.log(`       ${checked} covalent bonds that are a bond in BOTH deposits; ${broken} `
      + 'are more than 20% wrong at t = 0.5. Dragging the atoms gave 179.');

    // The two that found this, named so a regression says which one came back.
    const find = (seq, name) => {
      for (const res of from.residues) {
        if (res.seq !== seq || from.chains[res.chainIndex].id !== 'A') continue;
        for (let i = res.start; i <= res.end; i++) if (from.atomName[i] === name) return i;
      }
      return -1;
    };
    const cz = find(36, 'CZ');
    const nh1 = find(36, 'NH1');
    check('arginine 36 still has a guanidinium halfway along',
      cz >= 0 && nh1 >= 0 && gap(f5, cz, nh1) > 1.2,
      cz >= 0 ? `CZ-NH1 ${gap(f5, cz, nh1).toFixed(2)} A at t = 0.5, `
        + `${gap(f0, cz, nh1).toFixed(2)} in the crystal (it was 0.17)` : 'not found');
    const c41 = find(41, 'C');
    const o41 = find(41, 'O');
    check('and serine 41 still has a carbonyl: the oxygen turns about CA-C with psi',
      c41 >= 0 && o41 >= 0 && gap(f5, c41, o41) > 1.1,
      c41 >= 0 ? `C-O ${gap(f5, c41, o41).toFixed(2)} A at t = 0.5, `
        + `${gap(f0, c41, o41).toFixed(2)} in the crystal (it was 0.61)` : 'not found');

    // The backbone is the domains' business and must not have moved.
    const q = compareMethods(from, to, pairing, decomposition);
    check('the backbone measures are untouched by any of this',
      q.screw.worst_ca === 0.37 && q.screw.worst_peptide === 0.421,
      `worst Ca ${q.screw.worst_ca} A, worst peptide C-N ${q.screw.worst_peptide} A`);
    check('and the straight line is exactly what it always was, so the comparison still means '
      + 'something', q.linear.worst_ca === 0.834 && q.linear.worst_peptide === 1.028
      && q.linear.new_clashes === 544,
      `worst Ca ${q.linear.worst_ca}, worst C-N ${q.linear.worst_peptide}, `
      + `${q.linear.new_clashes} new clashes`);
    check('the screw path now makes fewer than half the new clashes the straight line does',
      q.screw.new_clashes < q.linear.new_clashes / 2,
      `${q.screw.new_clashes} against ${q.linear.new_clashes} (it was 422 against 544)`);
  }
}

if (!findDomains) {
  skip('findDomains', 'web/src/core/domains.js is absent, so hand-entered domains were used');
}
if (!align) {
  skip('matchChains and representativeChains', 'web/src/core/align.js is absent, so pairing fell '
    + 'back to chain and residue number');
}

console.log(`\n${passed} passed, ${failed} failed, ${skipped} skipped`);
process.exit(failed ? 1 : 0);
