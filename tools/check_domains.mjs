// Checks for the domain and hinge search in web/src/core/domains.js.
//
//   node tools/check_domains.mjs
//
// The ground truth here is made, not found. A two-lobe toy is built from a
// lattice, one lobe is turned by exactly 37 degrees about a chosen axis through
// a chosen point, the whole second state is then moved somewhere else entirely,
// and the question is whether `findDomains` gives the 37 degrees, the axis and
// the point back. That is the only kind of check that can fail for the right
// reason: a hinge measured on a real pair has no known answer, and an axis drawn
// in the wrong place looks exactly as convincing as one drawn in the right one.
//
// The point on the axis is the number this file exists for. An angle that is a
// degree out is a slightly wrong animation; a point that is 20 A out is a rod
// through the wrong part of the protein, and nothing in the picture says so.
//
// Controls, because a green line should mean the method held and not that the
// question was easy:
//   * two states that differ by a rigid-body placement must report ONE domain,
//     not a hinge through the middle of a single body;
//   * a pure translation must come back as a translation (no rotation), not as a
//     small rotation about a far-off axis;
//   * the answer must not change when the second state is moved to another frame.
//
// Then the real pairs from data/cache: adenylate kinase and five more known
// hinge-bending pairs, printed rather than asserted, because the published
// numbers are what they are compared against and a passing assertion on a number
// nobody reads is worth nothing.

import { readFileSync, existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

import { parseStructure } from '../web/src/io/load.js';
import { Kind } from '../web/src/core/structure.js';
import { kabschRotation, rotationAbout } from '../web/src/core/landscape.js';
import { pairStructures } from '../web/src/core/morph.js';
import * as align from '../web/src/core/align.js';
import { findDomains, DomainError, DEFAULTS } from '../web/src/core/domains.js';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');

let passed = 0;
let failed = 0;
const skipped = [];
function check(label, condition, detail = '') {
  if (condition) { passed++; console.log(`  ok   ${label}${detail ? `  (${detail})` : ''}`); }
  else { failed++; console.log(`  FAIL ${label}${detail ? `  (${detail})` : ''}`); }
}
function section(name) { console.log(`\n${name}`); }

/* ------------------------------------------------------------------- the toy */

const SPACING = 5.0;          // A between lattice sites: about one residue per 125 A^3

/** The `count` lattice sites nearest a centre, walked nearest-neighbour so that
 *  consecutive residues are neighbours in space the way a chain's are. */
function blob(count, centre) {
  const reach = Math.ceil((count ** (1 / 3)) * 1.4) + 2;
  const sites = [];
  for (let i = -reach; i <= reach; i++) {
    for (let j = -reach; j <= reach; j++) {
      for (let k = -reach; k <= reach; k++) {
        sites.push([i * SPACING, j * SPACING, k * SPACING]);
      }
    }
  }
  sites.sort((a, b) => (a[0] ** 2 + a[1] ** 2 + a[2] ** 2) - (b[0] ** 2 + b[1] ** 2 + b[2] ** 2)
    || a[0] - b[0] || a[1] - b[1] || a[2] - b[2]);
  const chosen = sites.slice(0, count);
  // A walk, so the seeds along the chain are what they would be in a protein.
  const used = new Array(chosen.length).fill(false);
  let at = chosen.length - 1;              // an outer site: a chain starts at the surface
  used[at] = true;
  const order = [at];
  for (let step = 1; step < chosen.length; step++) {
    let best = -1;
    let bestD = Infinity;
    for (let i = 0; i < chosen.length; i++) {
      if (used[i]) continue;
      const d = (chosen[i][0] - chosen[at][0]) ** 2 + (chosen[i][1] - chosen[at][1]) ** 2
        + (chosen[i][2] - chosen[at][2]) ** 2;
      if (d < bestD) { bestD = d; best = i; }
    }
    used[best] = true;
    order.push(best);
    at = best;
  }
  return order.map((i) => [chosen[i][0] + centre[0], chosen[i][1] + centre[1],
    chosen[i][2] + centre[2]]);
}

function f8(value) { return value.toFixed(3).padStart(8); }

/** One Cα per residue, chain A, numbered from 1: enough for a pairing and a domain. */
function pdbOf(points) {
  const lines = [];
  for (let i = 0; i < points.length; i++) {
    lines.push(`ATOM  ${String(i + 1).padStart(5)}  CA  GLY A${String(i + 1).padStart(4)}    `
      + `${f8(points[i][0])}${f8(points[i][1])}${f8(points[i][2])}  1.00  0.00           C`);
  }
  lines.push('END');
  return lines.join('\n');
}

function turnAbout(point, axis, degrees, through) {
  const m = rotationAbout(axis, degrees);
  const p = [point[0] - through[0], point[1] - through[1], point[2] - through[2]];
  return [
    m[0][0] * p[0] + m[0][1] * p[1] + m[0][2] * p[2] + through[0],
    m[1][0] * p[0] + m[1][1] * p[1] + m[1][2] * p[2] + through[1],
    m[2][0] * p[0] + m[2][1] * p[1] + m[2][2] * p[2] + through[2],
  ];
}

function add(a, b, scale = 1) {
  return [a[0] + b[0] * scale, a[1] + b[1] * scale, a[2] + b[2] * scale];
}

function unit(a) {
  const n = Math.hypot(a[0], a[1], a[2]);
  return [a[0] / n, a[1] / n, a[2] / n];
}

function dot(a, b) { return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]; }

/** Degrees between two directions, with the sign kept: an animation turns one way. */
function between(a, b) {
  return (Math.acos(Math.max(-1, Math.min(1, dot(unit(a), unit(b))))) * 180) / Math.PI;
}

/** How far `p` sits off the line through `through` along `axis`. */
function offAxis(p, through, axis) {
  const u = unit(axis);
  const v = [p[0] - through[0], p[1] - through[1], p[2] - through[2]];
  const along = dot(v, u);
  return Math.hypot(v[0] - along * u[0], v[1] - along * u[1], v[2] - along * u[2]);
}

/** A rigid move of a whole state, so the answer cannot depend on the frame. */
function elsewhere(points) {
  const m = rotationAbout([0.37, -0.81, 0.45], 113);
  const t = [41.5, -27.25, 63.75];
  return points.map((p) => [
    m[0][0] * p[0] + m[0][1] * p[1] + m[0][2] * p[2] + t[0],
    m[1][0] * p[0] + m[1][1] * p[1] + m[1][2] * p[2] + t[1],
    m[2][0] * p[0] + m[2][1] * p[1] + m[2][2] * p[2] + t[2],
  ]);
}

/**
 * A two-lobe toy and its second state.
 *
 * Lobe A is bigger than lobe B on purpose: equal lobes make the choice of
 * reference a coin toss and a test should not depend on one. The linker turns by
 * a fraction of the angle, residue by residue, which is what a real linker does
 * and is why the test lets those five go either way.
 */
const LOBE_A = 80;
const LINKER = 5;
const LOBE_B = 55;
const AXIS = unit([0.3, 1, 0.2]);
const THROUGH = [15, 2, -1];
const ANGLE = 37;

function toy({ degrees = ANGLE, slide = 0, shift = null, rigid = false, sizes = null } = {}) {
  const [a, linkerCount, b] = sizes || [LOBE_A, LINKER, LOBE_B];
  const lobeA = blob(a, [0, 0, 0]);
  const lobeB = blob(b, [34, 0, 0]);
  const linker = [];
  for (let i = 0; i < linkerCount; i++) {
    const t = (i + 1) / (linkerCount + 1);
    linker.push([6 + t * 22, 1.5 * Math.sin(t * 3), -0.8 * t]);
  }
  const first = [...lobeA, ...linker, ...lobeB];
  const move = (p, weight) => {
    let out = degrees ? turnAbout(p, AXIS, degrees * weight, THROUGH) : p.slice();
    if (slide) out = add(out, AXIS, slide * weight);
    if (shift) out = add(out, shift, weight);
    return out;
  };
  const second = rigid ? first.map((p) => p.slice()) : [
    ...lobeA.map((p) => p.slice()),
    ...linker.map((p, i) => move(p, (i + 1) / (linkerCount + 1))),
    ...lobeB.map((p) => move(p, 1)),
  ];
  return {
    from: parseStructure(pdbOf(first), 'toy-from.pdb'),
    to: parseStructure(pdbOf(elsewhere(second)), 'toy-to.pdb'),
    lobeA: a,
    linker: linkerCount,
    lobeB: b,
  };
}

/** Residue indices 0-based into `from.residues`; lobe A is 0..a-1, lobe B is a+linker.. */
function coreOf(built, which) {
  const out = [];
  if (which === 'a') for (let i = 0; i < built.lobeA; i++) out.push(i);
  else for (let i = built.lobeA + built.linker; i < built.lobeA + built.linker + built.lobeB; i++) out.push(i);
  return out;
}

function run(built, options = {}) {
  const pairing = pairStructures(built.from, built.to);
  return { pairing, result: findDomains(built.from, built.to, pairing, options) };
}

function contains(residues, wanted) {
  const set = new Set(residues);
  return wanted.every((i) => set.has(i));
}

/* --------------------------------------------------------------- a known hinge */

section('a two-lobe toy with one lobe turned 37 degrees about a known axis');
{
  const built = toy();
  const { pairing, result } = run(built);
  check('the toy paired residue for residue', pairing.paired_residues === 140,
    `${pairing.paired_residues} of 140`);
  check('two domains', result.domains.length === 2,
    result.domains.map((d) => `${d.name} ${d.size}`).join(', '));
  const [one, two] = result.domains;
  check('the larger domain is the bigger lobe, and is the reference',
    result.reference === 1 && one && contains(one.residues, coreOf(built, 'a')),
    one ? `${one.name}: ${one.ranges}` : 'no domains');
  check('the second domain is the lobe that turned',
    two && contains(two.residues, coreOf(built, 'b')), two ? two.ranges : 'no second domain');
  check('neither lobe took a residue from the other',
    one.size + two.size + result.unassigned === 140
    && !coreOf(built, 'b').some((i) => one.residues.includes(i))
    && !coreOf(built, 'a').some((i) => two.residues.includes(i)),
    `core ${one.size}, domain 2 ${two.size}, ${result.unassigned} unassigned`);
  check('the five linker residues are shared out between them, not duplicated',
    one.size + two.size - LOBE_A - LOBE_B + result.unassigned === built.linker,
    `${one.size - LOBE_A} to the core, ${two.size - LOBE_B} to the lobe, `
    + `${result.unassigned} to neither`);
  const motion = result.motions[0];
  check('one motion, for the domain that is not the reference',
    result.motions.length === 1 && motion.domain === 2);
  check('the rotation is 37 degrees', Math.abs(motion.rotation - ANGLE) < 0.5,
    `${motion.rotation} deg, wanted ${ANGLE}`);
  check('the axis points the same way as the one it was turned about',
    between(motion.axis, AXIS) < 1, `${between(motion.axis, AXIS).toFixed(3)} deg apart`);
  check('the point lies on the axis it was turned about',
    offAxis(motion.point, THROUGH, AXIS) < 0.5,
    `${offAxis(motion.point, THROUGH, AXIS).toFixed(3)} A off the line`);
  check('the point is beside the molecule, not out at the origin',
    Math.hypot(...motion.point) < 60, `|point| = ${Math.hypot(...motion.point).toFixed(1)} A`);
  check('a hinge, with no screw translation along the axis', Math.abs(motion.screw) < 0.1,
    `${motion.screw} A along the axis`);
  // Not exactly zero: the linker residues each turned by a fraction of the angle,
  // and whichever domain absorbed them carries that fraction as its fit error.
  check('both domains came back rigid', result.domains.every((d) => d.fit_rmsd < 0.25),
    `fit rmsd ${result.domains.map((d) => d.fit_rmsd).join(', ')} A`);
  check('the lobe that turned is reported as having moved',
    motion.displacement > 5, `${motion.displacement} A mean Ca displacement`);
  check('the hinge residues are named, between the two domains',
    result.hinges.length === 1 && result.hinges[0].between.join('-') === '1-2',
    result.hinges.map((h) => h.label).join('; ') || 'none');
  check('nothing to warn about', result.warnings.length === 0, result.warnings.join(' '));
}

section('the same hinge with the second state left in its own frame');
{
  // The only difference from the pair above is that `to` is not moved anywhere:
  // the axis and the point are reported in the from frame either way, so the two
  // answers must agree. A transposed rotation somewhere in the superposition
  // would show up here and nowhere else.
  const built = toy();
  const moved = run(built).result.motions[0];
  const lobeA = blob(LOBE_A, [0, 0, 0]);
  const lobeB = blob(LOBE_B, [34, 0, 0]);
  const linker = [];
  for (let i = 0; i < LINKER; i++) {
    const t = (i + 1) / (LINKER + 1);
    linker.push([6 + t * 22, 1.5 * Math.sin(t * 3), -0.8 * t]);
  }
  const second = [
    ...lobeA,
    ...linker.map((p, i) => turnAbout(p, AXIS, ANGLE * ((i + 1) / (LINKER + 1)), THROUGH)),
    ...lobeB.map((p) => turnAbout(p, AXIS, ANGLE, THROUGH)),
  ];
  const same = {
    from: built.from,
    to: parseStructure(pdbOf(second), 'toy-to-same-frame.pdb'),
    lobeA: LOBE_A, linker: LINKER, lobeB: LOBE_B,
  };
  const here = run(same).result.motions[0];
  check('the same rotation in either frame', Math.abs(here.rotation - moved.rotation) < 0.01,
    `${here.rotation} vs ${moved.rotation}`);
  check('the same axis in either frame', between(here.axis, moved.axis) < 0.1,
    `${between(here.axis, moved.axis).toFixed(4)} deg apart`);
  check('the same axis point in either frame',
    offAxis(here.point, moved.point, moved.axis) < 0.05,
    `${offAxis(here.point, moved.point, moved.axis).toFixed(4)} A apart across the axis`);
}

section('a screw: the same rotation plus a slide along the axis');
{
  const built = toy({ slide: 6 });
  const { result } = run(built);
  const motion = result.motions[0];
  check('two domains', result.domains.length === 2,
    result.domains.map((d) => `${d.name} ${d.size}`).join(', '));
  check('the rotation is still 37 degrees', Math.abs(motion.rotation - ANGLE) < 0.5,
    `${motion.rotation} deg`);
  check('the axis is still the axis', between(motion.axis, AXIS) < 1,
    `${between(motion.axis, AXIS).toFixed(3)} deg apart`);
  check('the point is still on it', offAxis(motion.point, THROUGH, AXIS) < 0.5,
    `${offAxis(motion.point, THROUGH, AXIS).toFixed(3)} A off the line`);
  check('and the slide along the axis is measured, with its sign',
    Math.abs(motion.screw - 6) < 0.1, `${motion.screw} A, wanted 6`);
}

section('a pure translation: a slide with no rotation at all');
{
  const built = toy({ degrees: 0, shift: [0, 7, 0] });
  const { result } = run(built);
  check('still two domains', result.domains.length === 2,
    result.domains.map((d) => `${d.name} ${d.size}`).join(', '));
  const motion = result.motions[0];
  check('no rotation is reported', motion.rotation === 0, `${motion.rotation} deg`);
  check('the axis is the direction it slid', between(motion.axis, [0, 1, 0]) < 1,
    `[${motion.axis.join(', ')}]`);
  check('the distance is the distance it slid', Math.abs(motion.screw - 7) < 0.1,
    `${motion.screw} A, wanted 7`);
  check('and the point is beside the molecule rather than at infinity',
    Number.isFinite(motion.point[0]) && Math.hypot(...motion.point) < 100,
    `[${motion.point.join(', ')}]`);
}

section('the control: two states that differ only by where they were put');
{
  const built = toy({ rigid: true });
  const { result } = run(built);
  check('ONE domain, not a hinge through the middle of one body',
    result.domains.length === 1, result.domains.map((d) => `${d.name} ${d.size}`).join(', '));
  check('every paired residue is in it', result.domains[0].size === 140 && result.unassigned === 0,
    `${result.domains[0].size} residues, ${result.unassigned} unassigned`);
  check('no motions to report', result.motions.length === 0 && result.hinges.length === 0);
  check('and it says so in words', result.warnings.some((w) => /one domain only/.test(w)),
    result.warnings.join(' ').slice(0, 80));
}

section('a hinge too small to be a domain is linker, not a domain');
{
  const built = toy({ sizes: [80, 5, 12] });
  const { result } = run(built);
  check('the 12-residue lobe does not become a domain', result.domains.length === 1,
    result.domains.map((d) => `${d.name} ${d.size}`).join(', '));
  check('every one of its residues is unassigned instead',
    contains(result.linker, coreOf(built, 'b')),
    `${result.unassigned} unassigned, lobe of ${built.lobeB}`);
  check('and it is not swallowed by the core',
    !coreOf(built, 'b').some((i) => result.domains[0].residues.includes(i)));
  const small = findDomains(built.from, built.to, pairStructures(built.from, built.to),
    { minSize: 10 });
  check('lowering minSize finds it', small.domains.length === 2
    && contains(small.domains[1].residues, coreOf(built, 'b')),
    small.domains.map((d) => `${d.size}`).join(' + '));
  // Roughly, not exactly: a 12-residue domain cannot pick up two linker residues
  // that turned by two thirds of the angle without its own angle moving. That is
  // the honest reason minSize exists, and is what the 20-residue default buys.
  check('and the hinge it finds is roughly the same one',
    small.motions.length === 1 && Math.abs(small.motions[0].rotation - ANGLE) < 5
    && offAxis(small.motions[0].point, THROUGH, AXIS) < 3,
    small.motions.length ? `${small.motions[0].rotation} deg against ${ANGLE}, `
      + `${offAxis(small.motions[0].point, THROUGH, AXIS).toFixed(2)} A off the line, with `
      + `${small.domains[1].size - 12} linker residues in a domain of ${small.domains[1].size}`
      : 'none');
}

/* ----------------------------------------------------------------- refusals */

section('refusals');
function throwsDomain(fn) {
  try { fn(); } catch (error) { if (error instanceof DomainError) return error; throw error; }
  return null;
}
{
  const built = toy();
  const pairing = pairStructures(built.from, built.to);
  check('an unknown option is refused rather than ignored',
    /unknown option `minsize`/.test(throwsDomain(() => findDomains(built.from, built.to, pairing,
      { minsize: 10 }))?.message || ''));
  check('something that is not a structure is refused by name',
    /`from` is not a structure/.test(throwsDomain(() => findDomains('text', built.to,
      pairing))?.message || ''));
  check('something that is not a pairing is refused by name',
    /not a pairing/.test(throwsDomain(() => findDomains(built.from, built.to,
      { residues: [] }))?.message || ''));
  const tiny = toy({ sizes: [3, 1, 3] });
  check('too few paired residues is refused with the count',
    /not\s+enough to find anything/.test(throwsDomain(() => findDomains(tiny.from, tiny.to,
      pairStructures(tiny.from, tiny.to)))?.message || ''));
}

/* --------------------------------------------------------------- how long it takes */

section('speed');
{
  const big = toy({ sizes: [300, 6, 194] });
  const pairing = pairStructures(big.from, big.to);
  const started = Date.now();
  const result = findDomains(big.from, big.to, pairing);
  const took = Date.now() - started;
  check('500 paired residues in well under a second', took < 1000,
    `${took} ms, ${result.domains.map((d) => d.size).join(' + ')} residues`);
  check('and it still found the hinge', result.domains.length === 2
    && Math.abs(result.motions[0].rotation - ANGLE) < 0.5,
    `${result.motions.length ? result.motions[0].rotation : '-'} deg`);
}

/* --------------------------------------------------------------- the real pairs */

function cached(id) {
  const path = join(root, 'data/cache', `${id}.cif`);
  if (!existsSync(path)) return null;
  return parseStructure(readFileSync(path, 'utf8'), `${id}.cif`);
}

/**
 * One chain's protein residues, as a structure the pairing and the search can
 * read. Two entries of one protein usually hold more than one copy, and the
 * copies are not in the same relative pose: pairing all of them would report the
 * packing of the crystal as a domain motion.
 */
function oneChain(structure, id) {
  const x = [];
  const y = [];
  const z = [];
  const element = [];
  const atomName = [];
  const residues = [];
  for (const residue of structure.residues) {
    const chain = structure.chains[residue.chainIndex];
    if (!chain || chain.id !== id || residue.kind !== Kind.PROTEIN) continue;
    const start = x.length;
    let ca = -1;
    for (let a = residue.start; a <= residue.end; a++) {
      if (structure.atomName[a] === 'CA' && ca < 0) ca = x.length;
      x.push(structure.x[a]); y.push(structure.y[a]); z.push(structure.z[a]);
      element.push(structure.element[a]);
      atomName.push(structure.atomName[a]);
    }
    residues.push({
      ...residue, chainIndex: 0, chainId: id, start, end: x.length - 1, ca,
      index: residues.length,
    });
  }
  return {
    name: structure.name,
    chains: [{ id, residueStart: 0, residueEnd: residues.length - 1, kind: Kind.PROTEIN }],
    residues,
    x: Float32Array.from(x),
    y: Float32Array.from(y),
    z: Float32Array.from(z),
    element: Uint8Array.from(element),
    atomName,
    atomCount: x.length,
  };
}

/** Where the reported axis passes, relative to the residues that actually bend. */
function axisPlacement(from, result, motion) {
  const seqs = [];
  const points = [];
  for (const hinge of result.hinges) {
    if (!hinge.between.includes(motion.domain)) continue;
    for (const i of hinge.residues) {
      const residue = from.residues[i];
      if (!residue || residue.ca < 0) continue;
      seqs.push(residue.seq);
      points.push([from.x[residue.ca], from.y[residue.ca], from.z[residue.ca]]);
    }
  }
  if (!points.length) return null;
  let nearest = Infinity;
  let at = null;
  points.forEach((p, k) => {
    const d = offAxis(p, motion.point, motion.axis);
    if (d < nearest) { nearest = d; at = seqs[k]; }
  });
  return { nearest, at, count: points.length };
}

function readout(result, pairing, took, from = null) {
  console.log(`    paired ${pairing.paired_residues} residues, `
    + `${pairing.paired_atoms} atoms by ${pairing.paired_by || 'number'}`
    + `${pairing.identity === undefined ? '' : ` at ${(pairing.identity * 100).toFixed(0)}% identity`}`
    + `; ${took} ms`);
  console.log(`    reference: domain ${result.reference}; `
    + `${result.unassigned} residues in no domain`);
  for (const d of result.domains) {
    console.log(`    [${d.id}] ${d.name.padEnd(9)} ${String(d.size).padStart(3)} res  `
      + `fit ${d.fit_rmsd.toFixed(2)} A  Rg ${d.gyration.toFixed(1)} A  ${d.ranges}`);
  }
  for (const m of result.motions) {
    console.log(`     -> domain ${m.domain}: ${m.rotation.toFixed(1)} deg about `
      + `[${m.axis.map((v) => v.toFixed(3)).join(' ')}] through `
      + `(${m.point.map((v) => v.toFixed(1)).join(', ')})`);
    console.log(`        screw ${m.screw.toFixed(2)} A, mean displacement `
      + `${m.displacement.toFixed(2)} A, closure ${m.closure.toFixed(2)} A, `
      + `own fit ${m.fit_rmsd.toFixed(2)} A`);
    const placed = from && axisPlacement(from, result, m);
    if (placed) {
      console.log(`        the axis passes ${placed.nearest.toFixed(1)} A from the Ca of `
        + `residue ${placed.at}, the nearest of the ${placed.count} hinge residues`);
    }
  }
  for (const h of result.hinges) console.log(`     ~  hinge ${h.label}`);
  for (const w of result.warnings) console.log(`     !  ${w}`);
}

/* The control for the real pairs. A measured hinge has no known answer, so a
   printed 54 degrees cannot be checked the way the toy's 37 can. What can be
   checked is whether the angle is a property of the coordinates or an artefact of
   the search: fit the domain ranges these entries are usually described with --
   typed in, not found -- and measure the rotation between them directly. If the
   two numbers agree, the search is not what any disagreement with the literature
   is about. The ranges below are the commonly quoted boundaries for these three
   proteins, written here to be measured against, not quoted as a citation. */

const PUBLISHED = {
  '4ake>1ank': [
    { name: 'LID', reference: [[1, 29], [68, 117], [161, 214]], moving: [[118, 160]] },
    { name: 'NMP', reference: [[1, 29], [68, 117], [161, 214]], moving: [[30, 67]] },
  ],
  '1omp>1anf': [
    { name: 'N lobe', reference: [[114, 258], [316, 370]], moving: [[1, 109], [264, 309]] },
  ],
  '1ggg>1wdn': [
    { name: 'small lobe', reference: [[5, 84], [186, 222]], moving: [[90, 180]] },
  ],
};

const expand = (ranges) => ranges.flatMap(([a, b]) =>
  Array.from({ length: b - a + 1 }, (_, i) => a + i));

/** Paired Ca of the residues numbered in `seqs`, as two lists in the same order. */
function pickCa(from, to, pairing, seqs) {
  const want = new Set(seqs);
  const moving = [];
  const fixedTo = [];
  for (const entry of pairing.residues) {
    const a = from.residues[entry.index];
    const b = to.residues[entry.partner];
    if (!a || !b || !want.has(a.seq) || a.ca < 0 || b.ca < 0) continue;
    moving.push([from.x[a.ca], from.y[a.ca], from.z[a.ca]]);
    fixedTo.push([to.x[b.ca], to.y[b.ca], to.z[b.ca]]);
  }
  return { moving, fixedTo };
}

function centroid(points) {
  const c = [0, 0, 0];
  for (const p of points) { c[0] += p[0]; c[1] += p[1]; c[2] += p[2]; }
  return c.map((v) => v / Math.max(1, points.length));
}

function fitCa(moving, fixedTo) {
  const { matrix, angle } = kabschRotation(moving, fixedTo);
  const c0 = centroid(moving);
  const c1 = centroid(fixedTo);
  let sum = 0;
  for (let i = 0; i < moving.length; i++) {
    const p = [moving[i][0] - c0[0], moving[i][1] - c0[1], moving[i][2] - c0[2]];
    for (let r = 0; r < 3; r++) {
      const v = matrix[r][0] * p[0] + matrix[r][1] * p[1] + matrix[r][2] * p[2] + c1[r];
      sum += (v - fixedTo[i][r]) ** 2;
    }
  }
  return { matrix, angle, c0, c1, rmsd: Math.sqrt(sum / Math.max(1, moving.length)),
    n: moving.length };
}

/** The moving set's rotation relative to the reference set, by hand. */
function byHand(from, to, pairing, spec) {
  const reference = pickCa(from, to, pairing, expand(spec.reference));
  if (reference.moving.length < 3) return null;
  const fit = fitCa(reference.moving, reference.fixedTo);
  const picked = pickCa(from, to, pairing, expand(spec.moving));
  if (picked.moving.length < 3) return null;
  // The to state carried back into the from frame through the inverse of that fit.
  const back = picked.fixedTo.map((p) => {
    const q = [p[0] - fit.c1[0], p[1] - fit.c1[1], p[2] - fit.c1[2]];
    return [0, 1, 2].map((k) => fit.matrix[0][k] * q[0] + fit.matrix[1][k] * q[1]
      + fit.matrix[2][k] * q[2] + fit.c0[k]);
  });
  const moved = fitCa(picked.moving, back);
  return { reference: fit, moved, name: spec.name };
}

/** The sequence pairing, or null if this checkout has not got one yet. */
function pairedBySequence(from, to) {
  if (typeof align.matchChains !== 'function') return null;
  try {
    const matched = align.matchChains(from, to);
    if (!matched || !matched.pairs || !matched.pairs.length) return null;
    const pairing = pairStructures(from, to, { pairs: matched.pairs });
    if (pairing.paired_by !== 'sequence') return null;      // the option was ignored
    pairing.identity = matched.identity;
    return pairing;
  } catch (error) {
    console.log(`     (sequence pairing unavailable: ${error.message.slice(0, 70)})`);
    return null;
  }
}

/** Load a pair, find the domains, print everything. Returns null if a file is absent. */
function pair(fromId, toId, note, chain = 'A') {
  const first = cached(fromId);
  const second = cached(toId);
  if (!first || !second) {
    skipped.push(`data/cache/${first ? toId : fromId}.cif`);
    console.log(`  skipped ${fromId.toUpperCase()}/${toId.toUpperCase()}: not in data/cache`);
    return null;
  }
  const from = oneChain(first, chain);
  const to = oneChain(second, chain);
  console.log(`\n  ${fromId.toUpperCase()} -> ${toId.toUpperCase()}  (${note})`);
  // By sequence where `align.js` and the `pairs` option of `pairStructures` are
  // both there, which is the path the page takes: two entries of one protein
  // often disagree about the numbering, and pairing by number then pairs almost
  // nothing and reports a motion far too small. By number if they are not, so a
  // checkout without them still runs this file.
  const pairing = pairedBySequence(from, to) || pairStructures(from, to);
  const started = Date.now();
  const result = findDomains(from, to, pairing);
  const took = Date.now() - started;
  readout(result, pairing, took, from);
  for (const spec of PUBLISHED[`${fromId}>${toId}`] || []) {
    const hand = byHand(from, to, pairing, spec);
    if (!hand) continue;
    console.log(`     =  by hand on the quoted ranges, ${spec.name}: `
      + `${hand.moved.angle.toFixed(1)} deg over ${hand.moved.n} Ca `
      + `(own fit ${hand.moved.rmsd.toFixed(2)} A; reference ${hand.reference.n} Ca at `
      + `${hand.reference.rmsd.toFixed(2)} A)`);
    // Which found domain is this quoted one, and does it turn by the same amount?
    const want = new Set(expand(spec.moving));
    let best = null;
    for (const domain of result.domains) {
      const overlap = domain.residues.filter((i) => want.has(from.residues[i].seq)).length;
      if (!best || overlap > best.overlap) best = { domain, overlap };
    }
    const motion = best && result.motions.find((m) => m.domain === best.domain.id);
    check(`${fromId.toUpperCase()}/${toId.toUpperCase()} ${spec.name}: the found domain turns `
      + 'by what the quoted ranges turn by',
      !!motion && Math.abs(motion.rotation - hand.moved.angle) < 6,
      motion ? `${motion.rotation.toFixed(1)} found vs ${hand.moved.angle.toFixed(1)} by hand, `
        + `${best.overlap} of ${want.size} residues shared` : 'no motion for that domain');
  }
  return { from, to, pairing, result, took };
}

section('real pairs from data/cache');
{
  const ak = pair('4ake', '1ank', 'adenylate kinase, open -> closed');
  if (ak) {
    const { result } = ak;
    const core = new Set();
    for (const [lo, hi] of [[1, 29], [68, 117], [161, 214]]) {
      for (let s = lo; s <= hi; s++) core.add(s);
    }
    const seqs = (domain) => domain.residues.map((i) => ak.from.residues[i].seq);
    const largest = result.domains[0];
    const inCore = largest ? seqs(largest).filter((s) => core.has(s)).length : 0;
    check('at least two domains', result.domains.length >= 2,
      result.domains.map((d) => `${d.size}`).join(' + '));
    check('the largest domain is the published core, mostly',
      largest && inCore / core.size > 0.7,
      `${inCore} of the ${core.size} residues of 1-29/68-117/161-214, `
      + `${largest ? largest.size - inCore : 0} residues from elsewhere`);
    const lid = result.domains.find((d) => seqs(d).filter((s) => s >= 118 && s <= 167).length > 20);
    const lidMotion = lid && result.motions.find((m) => m.domain === lid.id);
    check('a domain overlapping the LID (118-167) turns by more than 20 degrees',
      !!lidMotion && lidMotion.rotation > 20,
      lidMotion ? `domain ${lid.id}: ${lidMotion.rotation} deg` : 'no moving LID domain');
    const nmp = result.domains.find((d) => d !== lid
      && seqs(d).filter((s) => s >= 30 && s <= 60).length > 15);
    const nmpMotion = nmp && result.motions.find((m) => m.domain === nmp.id);
    console.log(`    LID   -> ${lidMotion ? `${lidMotion.rotation} deg, screw ${lidMotion.screw} A` : 'not found as a domain'}`);
    console.log(`    NMP   -> ${nmpMotion ? `${nmpMotion.rotation} deg, screw ${nmpMotion.screw} A` : 'not found as a domain'}`);
  }

  const back = pair('1ank', '4ake', 'adenylate kinase, closed -> open: the same pair, swapped');
  if (ak && back) {
    // The angle and the slide are properties of the pair and come back the same
    // whichever state is called `from`. The axis and the point are not: they are
    // reported in the from structure's frame, and two PDB entries of one protein
    // are in different frames. A viewer must draw them with the structure they
    // belong to, and nothing in the numbers themselves would say so.
    const there = ak.result.motions.find((m) => m.domain === 2);
    const here = back.result.motions.find((m) => m.domain === 2);
    check('swapping the two states gives the same hinge angle',
      Math.abs(there.rotation - here.rotation) < 0.5,
      `${there.rotation} one way, ${here.rotation} the other`);
    check('and the same slide along the axis', Math.abs(there.screw - here.screw) < 0.1,
      `${there.screw} and ${here.screw} A: a right-handed screw run backwards is still `
      + 'right-handed');
    check('and the same residues in each domain',
      ak.result.domains.map((d) => d.ranges).join(' | ')
      === back.result.domains.map((d) => d.ranges).join(' | '),
      back.result.domains.map((d) => d.ranges).join(' | '));
    const apart = Math.acos(Math.max(-1, Math.min(1, Math.abs(dot(there.axis, here.axis)))));
    console.log(`    the two axes are ${((apart * 180) / Math.PI).toFixed(0)} degrees apart, `
      + 'which is right: each is in its own structure\'s frame');
  }
  pair('1ake', '4ake', 'adenylate kinase, a third entry: closed -> open');
  pair('1omp', '1anf', 'maltose binding protein, open -> closed');
  pair('2lao', '1lst', 'lysine/arginine/ornithine binding protein, open -> closed');
  pair('1ggg', '1wdn', 'glutamine binding protein, open -> closed');
  pair('1urp', '2dri', 'ribose binding protein, open -> closed');
  pair('1cfd', '1cll', 'calmodulin, apo -> calcium-bound');
}

console.log(`\n${passed} passed, ${failed} failed${skipped.length ? `, skipped: ${skipped.join(', ')}` : ''}`);
console.log(`thresholds: ${JSON.stringify(DEFAULTS)}`);
process.exit(failed ? 1 : 0);
