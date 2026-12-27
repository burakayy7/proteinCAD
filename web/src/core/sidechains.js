// Side chains along the path: rotate the bonds, do not drag the atoms.
//
// `transition.js` carries each rigid domain along its own screw axis and then
// fades in, atom by atom, the part of the motion the domain's rigid fit could
// not explain. Its own design note calls that remainder "small ... where it is
// measured". For the backbone it is: 1.22 Å mean over adenylate kinase's 856
// paired backbone atoms. For side chains it is not. A residue whose rotamer
// differs between the two deposits has two placements that do not average to
// anything real, and halfway between them the side chain collapses: 288 of 800
// paired side-chain atoms carry a remainder over 2 Å, the worst 8.19 Å, and at
// t = 0.5 arginine 36's CZ-NH1 bond -- 1.33 Å in both crystals -- measured
// 0.17 Å. MolProbity clashscore for chain A went 15.6 at t = 0 to 134.9 in the
// middle and back to 14.4. The animation was showing atoms inside each other.
//
// The fix is the same idea the domains already use, one level down. A side
// chain is not a cloud of independent atoms; it is a short rigid tree whose
// only freedom is rotation about its chi bonds. So:
//
//   1. Take the residue's side chain as it stands in the FIRST deposit, with
//      that crystal's own bond lengths and angles -- not an ideal library's.
//   2. Carry it rigidly on the residue's own backbone frame, wherever the
//      domain screw and the backbone remainder have put N, CA and C.
//   3. Turn each chi bond by its own share of the difference between the two
//      deposits' chi angles.
//
// Every frame is then the first crystal's side chain at an interpolated set of
// torsions: bond lengths and angles are exactly the deposit's, at every t,
// because nothing but a rotation is ever applied to them. What is left over at
// t = 1 -- the two crystals disagreeing about a bond length, or a ring flip no
// chi can express -- is small, and only that is faded in linearly.
//
// This does not claim the side chain passes through these rotamers. It claims
// that every frame is a physically possible side chain, which the straight line
// between two rotamers is not.

import { CHI_ATOMS } from './stereo.js';
import { Kind } from './structure.js';

// N, CA and C are the frame: the domain screw and the backbone remainder place
// them, and everything here hangs off them. The carbonyl oxygen is NOT one of
// them. It swings about the CA-C bond with psi, and a peptide plane that flips
// between the two deposits collapses its C=O exactly as a turned side chain
// collapses: on adenylate kinase, serine 41's 1.23 A carbonyl measured 0.61 A
// at the midpoint after the side chains were fixed and before this was. So it
// is carried as a one-bond branch, like any other.
const FRAME_ATOMS = new Set(['N', 'CA', 'C']);

/** The carbonyl's own torsion, turned about CA-C like a chi angle. */
const CARBONYL = ['N', 'CA', 'C', 'O'];

/** Heavy atoms closer than this inside one residue are taken to be bonded. */
export const BONDED = 1.95;

/**
 * Proline's ring closes on its own backbone nitrogen, so turning chi1 would
 * break the CD-N bond rather than move a free branch. It rides rigidly.
 */
const NO_FREE_CHI = new Set(['PRO']);

const RAD = Math.PI / 180;

/** The shortest way round from a to b, in degrees, in (-180, 180]. */
export function turnBetween(a, b) {
  let d = (b - a) % 360;
  if (d > 180) d -= 360;
  if (d <= -180) d += 360;
  return d;
}

function dihedralAt(x, y, z, p1, p2, p3, p4) {
  const b1 = [x[p2] - x[p1], y[p2] - y[p1], z[p2] - z[p1]];
  const b2 = [x[p3] - x[p2], y[p3] - y[p2], z[p3] - z[p2]];
  const b3 = [x[p4] - x[p3], y[p4] - y[p3], z[p4] - z[p3]];
  const cross = (u, v) => [u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2],
    u[0] * v[1] - u[1] * v[0]];
  const dot = (u, v) => u[0] * v[0] + u[1] * v[1] + u[2] * v[2];
  const n1 = cross(b1, b2);
  const n2 = cross(b2, b3);
  const len = Math.hypot(b2[0], b2[1], b2[2]);
  if (!len) return null;
  const xx = dot(n1, n2);
  const yy = dot(cross(n1, n2), b2) / len;
  if (!xx && !yy) return null;
  return Math.atan2(yy, xx) / RAD;
}

/**
 * The residue's own right-handed frame: origin at CA, first axis towards N,
 * the third normal to the N-CA-C plane. Three atoms fix it exactly, so nothing
 * here is a fit and nothing is lost.
 */
function frameOf(x, y, z, n, ca, c) {
  let e1x = x[n] - x[ca], e1y = y[n] - y[ca], e1z = z[n] - z[ca];
  const l1 = Math.hypot(e1x, e1y, e1z);
  if (!l1) return null;
  e1x /= l1; e1y /= l1; e1z /= l1;
  const vx = x[c] - x[ca], vy = y[c] - y[ca], vz = z[c] - z[ca];
  let e3x = e1y * vz - e1z * vy, e3y = e1z * vx - e1x * vz, e3z = e1x * vy - e1y * vx;
  const l3 = Math.hypot(e3x, e3y, e3z);
  if (!l3) return null;                       // N, CA and C in a line: no frame
  e3x /= l3; e3y /= l3; e3z /= l3;
  const e2x = e3y * e1z - e3z * e1y, e2y = e3z * e1x - e3x * e1z, e2z = e3x * e1y - e3y * e1x;
  return { ox: x[ca], oy: y[ca], oz: z[ca], e1x, e1y, e1z, e2x, e2y, e2z, e3x, e3y, e3z };
}

/** Which atoms of this residue can be reached from `start` without crossing `block`. */
function reachable(count, bonds, start, block) {
  const seen = new Uint8Array(count);
  seen[start] = 1;
  const stack = [start];
  while (stack.length) {
    const a = stack.pop();
    for (let b = 0; b < count; b++) {
      if (b === block || seen[b] || !bonds[a * count + b]) continue;
      seen[b] = 1;
      stack.push(b);
    }
  }
  return seen;
}

/**
 * Work out, once, how every paired residue's side chain should be rebuilt.
 *
 * Returns null when there is nothing to do, so a caller can test the plan
 * rather than ask whether it is empty.
 */
export function planSideChains(from, to, pairing) {
  const residues = [];
  const covered = new Set();                       // paired-atom slots this plan owns

  for (const entry of pairing.residues || []) {
    const res = from.residues[entry.index];
    const partner = to.residues[entry.partner];
    if (!res || !partner) continue;
    if (res.kind !== Kind.PROTEIN) continue;
    if (res.name !== partner.name) continue;       // two sequences, not one shape

    // The residue's heavy atoms, and where each one's partner is.
    const names = [];
    const atoms = [];
    const slots = [];                              // k into pairing.atoms, or -1
    const partnerOf = new Map();
    for (let k = entry.first; k < entry.first + entry.atoms; k++) {
      partnerOf.set(pairing.atoms.from[k], { to: pairing.atoms.to[k], k });
    }
    for (let a = res.start; a <= res.end; a++) {
      if (from.element[a] === 1) continue;
      const hit = partnerOf.get(a);
      names.push(from.atomName[a]);
      atoms.push(a);
      slots.push(hit ? hit.k : -1);
    }
    const count = atoms.length;
    const index = new Map(names.map((name, i) => [name, i]));
    const n = index.get('N');
    const ca = index.get('CA');
    const c = index.get('C');
    if (n === undefined || ca === undefined || c === undefined) continue;

    const moving = [];
    for (let i = 0; i < count; i++) if (!FRAME_ATOMS.has(names[i])) moving.push(i);
    if (!moving.length) continue;                  // nothing but a bare frame

    const frame = frameOf(from.x, from.y, from.z, atoms[n], atoms[ca], atoms[c]);
    if (!frame) continue;

    // Side-chain atoms in that frame. Rigid for the whole path.
    const local = new Float64Array(3 * moving.length);
    for (let m = 0; m < moving.length; m++) {
      const a = atoms[moving[m]];
      const dx = from.x[a] - frame.ox, dy = from.y[a] - frame.oy, dz = from.z[a] - frame.oz;
      local[3 * m] = dx * frame.e1x + dy * frame.e1y + dz * frame.e1z;
      local[3 * m + 1] = dx * frame.e2x + dy * frame.e2y + dz * frame.e2z;
      local[3 * m + 2] = dx * frame.e3x + dy * frame.e3y + dz * frame.e3z;
    }

    // Who is bonded to whom, read off this crystal rather than assumed.
    const bonds = new Uint8Array(count * count);
    for (let i = 0; i < count; i++) {
      for (let j = i + 1; j < count; j++) {
        const p = atoms[i], q = atoms[j];
        const d = Math.hypot(from.x[p] - from.x[q], from.y[p] - from.y[q], from.z[p] - from.z[q]);
        if (d > 0 && d < BONDED) { bonds[i * count + j] = 1; bonds[j * count + i] = 1; }
      }
    }

    // The carbonyl first, then one turn per chi the two deposits both show.
    // Proline keeps its chi angles: its ring closes on the backbone nitrogen,
    // so turning chi1 would pull CD off N. It rides rigidly on the frame
    // instead, which keeps the ring exactly as the crystal has it.
    const quads = [CARBONYL];
    if (!NO_FREE_CHI.has(res.name)) quads.push(...(CHI_ATOMS[res.name] || []));
    const turns = [];
    for (const quad of quads) {
      const first = quad === CARBONYL;
      const here = quad.map((name) => index.get(name));
      if (here.some((i) => i === undefined)) { if (first) continue; break; }
      const there = quad.map((name) => {
        for (let a = partner.start; a <= partner.end; a++) {
          if (to.atomName[a] === name) return a;
        }
        return -1;
      });
      if (there.some((i) => i < 0)) { if (first) continue; break; }
      const before = dihedralAt(from.x, from.y, from.z,
        atoms[here[0]], atoms[here[1]], atoms[here[2]], atoms[here[3]]);
      const after = dihedralAt(to.x, to.y, to.z, there[0], there[1], there[2], there[3]);
      if (before === null || after === null) { if (first) continue; break; }
      const turn = turnBetween(before, after);
      // Atoms past the bond, as positions in `moving`.
      const seen = reachable(count, bonds, here[2], here[1]);
      const distal = [];
      for (let m = 0; m < moving.length; m++) if (seen[moving[m]]) distal.push(m);
      if (!distal.length) { if (first) continue; break; }
      turns.push({ b: here[1], c: here[2], turn, distal: Int32Array.from(distal) });
    }

    const slotsMoving = Int32Array.from(moving.map((i) => slots[i]));
    for (const k of slotsMoving) if (k >= 0) covered.add(k);
    residues.push({
      label: entry.label,
      name: res.name,
      n: atoms[n], ca: atoms[ca], c: atoms[c],
      atoms: Int32Array.from(moving.map((i) => atoms[i])),
      partners: Int32Array.from(moving.map((i) => {
        const hit = partnerOf.get(atoms[i]);
        return hit ? hit.to : -1;
      })),
      slots: slotsMoving,
      // Which position in `moving` holds each chi bond's two ends, or -1 for a
      // backbone atom, whose placed position is read from the frame instead.
      turns: turns.map((t) => ({
        b: moving.indexOf(t.b), bAtom: atoms[t.b],
        c: moving.indexOf(t.c), cAtom: atoms[t.c],
        turn: t.turn, distal: t.distal,
      })),
      local,
      residual: null,
    });
  }

  if (!residues.length) return null;
  const chis = residues.reduce((sum, r) => sum + r.turns.length, 0);
  return { residues, covered, chi_count: chis, residue_count: residues.length };
}

/**
 * Put every planned side chain where fraction `w` says, writing into `frame`.
 *
 * The backbone must already be placed: this reads N, CA and C out of the frame
 * and hangs the side chain off them.
 */
export function applySideChains(plan, frame, w) {
  if (!plan) return;
  const { x, y, z } = frame;
  for (const r of plan.residues) {
    const f = frameOf(x, y, z, r.n, r.ca, r.c);
    if (!f) continue;
    const px = new Float64Array(r.atoms.length);
    const py = new Float64Array(r.atoms.length);
    const pz = new Float64Array(r.atoms.length);
    for (let m = 0; m < r.atoms.length; m++) {
      const l1 = r.local[3 * m], l2 = r.local[3 * m + 1], l3 = r.local[3 * m + 2];
      px[m] = f.ox + l1 * f.e1x + l2 * f.e2x + l3 * f.e3x;
      py[m] = f.oy + l1 * f.e1y + l2 * f.e2y + l3 * f.e3y;
      pz[m] = f.oz + l1 * f.e1z + l2 * f.e2z + l3 * f.e3z;
    }
    // Then turn the chi bonds, in order, about wherever they now are.
    for (const t of r.turns) {
      const angle = w * t.turn * RAD;
      if (!angle) continue;
      const bx = t.b >= 0 ? px[t.b] : x[t.bAtom];
      const by = t.b >= 0 ? py[t.b] : y[t.bAtom];
      const bz = t.b >= 0 ? pz[t.b] : z[t.bAtom];
      let ax = (t.c >= 0 ? px[t.c] : x[t.cAtom]) - bx;
      let ay = (t.c >= 0 ? py[t.c] : y[t.cAtom]) - by;
      let az = (t.c >= 0 ? pz[t.c] : z[t.cAtom]) - bz;
      const len = Math.hypot(ax, ay, az);
      if (!len) continue;
      ax /= len; ay /= len; az /= len;
      const cos = Math.cos(angle), sin = Math.sin(angle), k = 1 - cos;
      for (let i = 0; i < t.distal.length; i++) {
        const m = t.distal[i];
        const dx = px[m] - bx, dy = py[m] - by, dz = pz[m] - bz;
        const dot = ax * dx + ay * dy + az * dz;
        px[m] = bx + dx * cos + (ay * dz - az * dy) * sin + ax * dot * k;
        py[m] = by + dy * cos + (az * dx - ax * dz) * sin + ay * dot * k;
        pz[m] = bz + dz * cos + (ax * dy - ay * dx) * sin + az * dot * k;
      }
    }
    const residual = r.residual;
    for (let m = 0; m < r.atoms.length; m++) {
      const a = r.atoms[m];
      x[a] = px[m] + (residual ? w * residual[3 * m] : 0);
      y[a] = py[m] + (residual ? w * residual[3 * m + 1] : 0);
      z[a] = pz[m] + (residual ? w * residual[3 * m + 2] : 0);
    }
  }
}

/**
 * What the rebuild cannot reach: the two crystals' own disagreement about bond
 * lengths, and anything a chi angle does not describe. Measured once, by doing
 * the rebuild at w = 1 against a frame whose backbone is already the second
 * state's, and faded in linearly -- this is the remainder the original design
 * note was right about, now that it really is small.
 */
export function measureResidual(plan, frame, to) {
  if (!plan) return { worst: 0, rms: 0 };
  let worst = 0, sum = 0, n = 0;
  for (const r of plan.residues) {
    const residual = new Float64Array(3 * r.atoms.length);
    for (let m = 0; m < r.atoms.length; m++) {
      const b = r.partners[m];
      if (b < 0) continue;
      const a = r.atoms[m];
      const dx = to.x[b] - frame.x[a], dy = to.y[b] - frame.y[a], dz = to.z[b] - frame.z[a];
      residual[3 * m] = dx; residual[3 * m + 1] = dy; residual[3 * m + 2] = dz;
      const d2 = dx * dx + dy * dy + dz * dz;
      sum += d2; n++;
      if (d2 > worst) worst = d2;
    }
    r.residual = residual;
  }
  return { worst: Math.sqrt(worst), rms: n ? Math.sqrt(sum / n) : 0 };
}
