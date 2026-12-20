// Stereochemistry: the angles a backbone is strained by, the atoms that
// overlap, and the polar atoms with nothing to bond to.
//
// WHAT THIS IS NOT. It is not MolProbity. A clashscore is defined over
// explicit hydrogens placed by `reduce` and van der Waals radii that come with
// `probe`; a Ramachandran or rotamer outlier is defined against reference
// distributions built from thousands of deposited structures. Neither the
// hydrogens nor the reference data are in this build, so neither number is
// computed here and neither word is used. What IS here is the geometry those
// definitions are built on, measured honestly and reported with the threshold
// it was measured against:
//
//   torsions            phi, psi, omega and chi1..chi4, as angles. Flagged only
//                       where a flag needs no reference data at all -- a cis or
//                       twisted peptide bond, a positive phi at a non-glycine,
//                       an eclipsed chi1 -- and every threshold is echoed.
//   overlaps            non-bonded heavy atoms whose van der Waals spheres
//                       overlap, as a count and a rate. Heavy atoms only, this
//                       build's radii: a lower bound on what `probe` would find
//                       with hydrogens, and a different quantity from its
//                       clashscore rather than an approximation of it.
//   unsatisfied polars  buried nitrogens and oxygens with no hydrogen-bond
//                       partner. The backbone half reads the same Kabsch &
//                       Sander bonds the secondary-structure assignment reads,
//                       which is why that search was lifted out of it; the rest
//                       is a stated distance convention.
//
// The one thing to carry out of here: a structure with no side chains cannot
// fail a side-chain test. A poly-glycine backbone -- which is what every
// diffusion model returns before it is threaded -- has no chi angles, no
// side-chain polars and almost nothing to overlap, so it comes back with
// nothing to check rather than with zeros. Zeros read as a pass.

import { Kind } from './structure.js';
import { ELEMENT_H, VDW_RADII, elementSymbol } from './elements.js';
import { getBonds } from './bonds.js';
import { SpatialGrid } from './grid.js';
import { SasaCalculator } from './sasa.js';
import { backboneHydrogenBonds } from './secondary.js';

/** Backbone atoms, in the sense of "not part of a side chain". */
export const BACKBONE = new Set(['N', 'CA', 'C', 'O', 'OXT']);

/**
 * The atoms each chi angle is measured over, by residue name.
 *
 * IUPAC naming, which is a definition of which four atoms the angle is between
 * and not a measurement of anything, so there is nothing here to cite. Residues
 * with no rotatable side-chain bond (glycine, alanine) are absent rather than
 * empty, and a name this table does not know contributes no chi.
 */
export const CHI_ATOMS = {
  ARG: [['N', 'CA', 'CB', 'CG'], ['CA', 'CB', 'CG', 'CD'], ['CB', 'CG', 'CD', 'NE'],
        ['CG', 'CD', 'NE', 'CZ']],
  ASN: [['N', 'CA', 'CB', 'CG'], ['CA', 'CB', 'CG', 'OD1']],
  ASP: [['N', 'CA', 'CB', 'CG'], ['CA', 'CB', 'CG', 'OD1']],
  CYS: [['N', 'CA', 'CB', 'SG']],
  GLN: [['N', 'CA', 'CB', 'CG'], ['CA', 'CB', 'CG', 'CD'], ['CB', 'CG', 'CD', 'OE1']],
  GLU: [['N', 'CA', 'CB', 'CG'], ['CA', 'CB', 'CG', 'CD'], ['CB', 'CG', 'CD', 'OE1']],
  HIS: [['N', 'CA', 'CB', 'CG'], ['CA', 'CB', 'CG', 'ND1']],
  ILE: [['N', 'CA', 'CB', 'CG1'], ['CA', 'CB', 'CG1', 'CD1']],
  LEU: [['N', 'CA', 'CB', 'CG'], ['CA', 'CB', 'CG', 'CD1']],
  LYS: [['N', 'CA', 'CB', 'CG'], ['CA', 'CB', 'CG', 'CD'], ['CB', 'CG', 'CD', 'CE'],
        ['CG', 'CD', 'CE', 'NZ']],
  MET: [['N', 'CA', 'CB', 'CG'], ['CA', 'CB', 'CG', 'SD'], ['CB', 'CG', 'SD', 'CE']],
  PHE: [['N', 'CA', 'CB', 'CG'], ['CA', 'CB', 'CG', 'CD1']],
  PRO: [['N', 'CA', 'CB', 'CG'], ['CA', 'CB', 'CG', 'CD']],
  SER: [['N', 'CA', 'CB', 'OG']],
  THR: [['N', 'CA', 'CB', 'OG1']],
  TRP: [['N', 'CA', 'CB', 'CG'], ['CA', 'CB', 'CG', 'CD1']],
  TYR: [['N', 'CA', 'CB', 'CG'], ['CA', 'CB', 'CG', 'CD1']],
  VAL: [['N', 'CA', 'CB', 'CG1']],
};

/** Side-chain nitrogens and oxygens, by residue, and what each can do.
 *
 * `d` donates, `a` accepts, `da` both. A convention: histidine's two ring
 * nitrogens are written `da` because which of them carries the proton depends
 * on a tautomer that is not in the coordinates, and a hydroxyl both donates and
 * accepts. Nothing here is a protonation state -- it is which atoms could make
 * a hydrogen bond if the chemistry allowed, which is the most a file without
 * hydrogens supports.
 */
export const SIDE_CHAIN_POLARS = {
  ARG: { NE: 'd', NH1: 'd', NH2: 'd' },
  ASN: { OD1: 'a', ND2: 'd' },
  ASP: { OD1: 'a', OD2: 'a' },
  GLN: { OE1: 'a', NE2: 'd' },
  GLU: { OE1: 'a', OE2: 'a' },
  HIS: { ND1: 'da', NE2: 'da' },
  LYS: { NZ: 'd' },
  SER: { OG: 'da' },
  THR: { OG1: 'da' },
  TRP: { NE1: 'd' },
  TYR: { OH: 'da' },
};

/** What counts as polar for the contact classification. */
const POLAR_ELEMENTS = new Set(['N', 'O', 'S']);

/** Staggered chi1 sits at one of these; eclipsed is the gap between them. */
const STAGGERED = [-60, 60, 180];

/** Defaults, every one of them a convention this module states and echoes. */
export const STEREO_DEFAULTS = {
  // A peptide bond is planar; these are how far from planar counts as what.
  cis_limit: 30,
  twist_limit: 30,
  // How far chi1 may sit from a staggered well before it is called eclipsed.
  eclipsed_limit: 30,
  // How close to +-180 a phi may sit and NOT be read as positive. The two are
  // one angle: a residue measured at +175 is at -185, which is the ordinary
  // extended region and not the left-handed one. Without this margin a planar
  // extended backbone reads as strained at every residue, which is how this
  // threshold came to exist.
  positive_phi_margin: 30,
  // How much two van der Waals spheres may overlap before the pair is listed.
  min_overlap: 0.4,
  // Atoms this many bonds apart or fewer are not a clash, they are a molecule.
  bond_separation: 3,
  // Below this much solvent-accessible area an atom is called buried.
  buried_atom_sasa: 1.0,
  // Heavy-atom distance inside which a polar pair is counted as bonded.
  hbond_distance: 3.2,
  // Rows returned per list; the counts are over everything.
  limit: 40,
};

/** The angle about the b-c bond, in degrees, in (-180, 180]. */
export function dihedral(s, a, b, c, d) {
  const b1 = [s.x[b] - s.x[a], s.y[b] - s.y[a], s.z[b] - s.z[a]];
  const b2 = [s.x[c] - s.x[b], s.y[c] - s.y[b], s.z[c] - s.z[b]];
  const b3 = [s.x[d] - s.x[c], s.y[d] - s.y[c], s.z[d] - s.z[c]];
  const cross = (u, v) => [u[1] * v[2] - u[2] * v[1],
                           u[2] * v[0] - u[0] * v[2],
                           u[0] * v[1] - u[1] * v[0]];
  const dot = (u, v) => u[0] * v[0] + u[1] * v[1] + u[2] * v[2];
  const n1 = cross(b1, b2);
  const n2 = cross(b2, b3);
  const length = Math.hypot(b2[0], b2[1], b2[2]);
  if (!length) return null;
  const b2hat = b2.map((v) => v / length);
  const x = dot(n1, n2);
  // (n1 x n2) . b2hat, and in that order: the other order is its negative, and
  // the first run of this file had it, which mirrored every angle. Calmodulin's
  // helices came back at phi +60 and 132 of its 144 residues were flagged as
  // positive phi. An inverted dihedral is a plausible-looking number.
  const y = dot(cross(n1, n2), b2hat);
  if (!x && !y) return null;
  return (Math.atan2(y, x) * 180) / Math.PI;
}

/** How far an angle is from the nearest of several, allowing for the wrap. */
function offBy(angle, wells) {
  let best = 360;
  for (const well of wells) {
    let gap = Math.abs(angle - well) % 360;
    if (gap > 180) gap = 360 - gap;
    best = Math.min(best, gap);
  }
  return best;
}

/** An atom of a residue, by name, or -1. */
function atomNamed(s, res, name) {
  for (let i = res.start; i <= res.end; i++) {
    if (s.atomName[i] === name) return i;
  }
  return -1;
}

function labelOf(s, res) {
  const chain = s.chains[res.chainIndex];
  return `${chain ? chain.id : '?'}${res.seq}${res.insCode.trim()}`;
}

/**
 * Every backbone and side-chain torsion in the structure, with the flags that
 * need no reference distribution behind them.
 */
export function torsions(structure, options = {}) {
  const s = structure;
  const t = { ...STEREO_DEFAULTS, ...options };
  const rows = [];
  const counts = { cis_peptides: 0, cis_prolines: 0, twisted_peptides: 0,
                   positive_phi: 0, eclipsed_chi1: 0 };
  const flagged = [];
  let measured = 0;
  let sideChainAtoms = 0;

  const list = s.residues
    .map((res, index) => ({ res, index }))
    .filter(({ res }) => res.kind === Kind.PROTEIN);
  const at = new Map(list.map(({ index }, k) => [index, k]));

  for (let k = 0; k < list.length; k++) {
    const { res, index } = list[k];
    const name = res.name.toUpperCase();
    for (let i = res.start; i <= res.end; i++) {
      if (s.element[i] === ELEMENT_H) continue;
      if (!BACKBONE.has(s.atomName[i]) && s.atomName[i] !== 'CB') sideChainAtoms++;
    }
    const previous = k > 0 && list[k - 1].res.linkNext
      && list[k - 1].res.index + 1 === res.index ? list[k - 1].res : null;
    const next = k + 1 < list.length && res.linkNext
      && res.index + 1 === list[k + 1].res.index ? list[k + 1].res : null;

    const row = { residue: labelOf(s, res), residue_name: res.name,
                  phi: null, psi: null, omega: null, chi: [] };
    if (previous && previous.c >= 0 && res.n >= 0 && res.ca >= 0 && res.c >= 0) {
      row.phi = round(dihedral(s, previous.c, res.n, res.ca, res.c));
    }
    if (next && res.n >= 0 && res.ca >= 0 && res.c >= 0 && next.n >= 0) {
      row.psi = round(dihedral(s, res.n, res.ca, res.c, next.n));
    }
    if (previous && previous.ca >= 0 && previous.c >= 0 && res.n >= 0 && res.ca >= 0) {
      row.omega = round(dihedral(s, previous.ca, previous.c, res.n, res.ca));
    }
    const chiAtoms = CHI_ATOMS[name] || [];
    for (const four of chiAtoms) {
      const found = four.map((atom) => atomNamed(s, res, atom));
      if (found.some((i) => i < 0)) break;
      row.chi.push(round(dihedral(s, found[0], found[1], found[2], found[3])));
    }
    if (row.phi !== null || row.psi !== null) measured++;

    const flags = [];
    if (row.omega !== null) {
      const fromTrans = offBy(row.omega, [180]);
      const fromCis = offBy(row.omega, [0]);
      if (fromCis < t.cis_limit) {
        flags.push({
          kind: name === 'PRO' ? 'cis_proline' : 'cis_peptide',
          why: `the peptide bond before ${labelOf(s, res)} is cis (omega ${row.omega} deg, `
            + `within ${t.cis_limit} of zero)`
            + (name === 'PRO'
              ? '. Cis-proline is common in deposited structures and is not by itself a '
                + 'fault; it is listed because a design that did not intend one has one.'
              : '. A cis peptide at anything but a proline is rare, and a model that has '
                + 'produced one has usually produced it by accident.'),
        });
        if (name === 'PRO') counts.cis_prolines++; else counts.cis_peptides++;
      } else if (fromTrans >= t.twist_limit) {
        flags.push({
          kind: 'twisted_peptide',
          why: `omega ${row.omega} deg before ${labelOf(s, res)}: neither cis nor trans, `
            + `more than ${t.twist_limit} deg from planar. The peptide bond has partial `
            + 'double-bond character and does not twist this far without strain.',
        });
        counts.twisted_peptides++;
      }
    }
    if (row.phi !== null && name !== 'GLY'
      && row.phi > 0 && row.phi < 180 - t.positive_phi_margin) {
      flags.push({
        kind: 'positive_phi',
        why: `phi ${row.phi} deg at a ${res.name}. Positive phi is ordinary for glycine `
          + 'and strained for everything else; it is where a left-handed turn has been '
          + `built into a residue that cannot comfortably hold one. Measured more than `
          + `${t.positive_phi_margin} deg from +-180, which is one angle rather than two: a `
          + 'residue at +175 is extended, not left-handed.',
      });
      counts.positive_phi++;
    }
    if (row.chi.length && row.chi[0] !== null
      && offBy(row.chi[0], STAGGERED) > t.eclipsed_limit) {
      flags.push({
        kind: 'eclipsed_chi1',
        why: `chi1 ${row.chi[0]} deg, more than ${t.eclipsed_limit} deg from the nearest `
          + 'staggered position (-60, 60, 180). Eclipsed bonds are strained, and this is '
          + 'the one rotamer statement that can be made without a rotamer library.',
      });
      counts.eclipsed_chi1++;
    }
    if (flags.length) {
      row.flags = flags;
      flagged.push(row);
    }
    rows.push(row);
  }

  return {
    residues_measured: measured,
    chi_measured: rows.reduce((total, row) => total + row.chi.length, 0),
    counts,
    flagged: flagged.slice(0, t.limit),
    flagged_total: flagged.length,
    side_chain_atoms: sideChainAtoms,
    rows,
  };
}

/**
 * Non-bonded heavy atoms whose van der Waals spheres overlap.
 *
 * Bond separation is counted through the structure's own bonds, so a pair three
 * bonds apart is a molecule rather than a clash, and a disulfide is a bond
 * rather than two sulfurs on top of each other.
 */
export function overlaps(structure, options = {}) {
  const s = structure;
  const t = { ...STEREO_DEFAULTS, ...options };
  const bonds = getBonds(s);
  const adjacency = new Map();
  for (let i = 0; i < bonds.count; i++) {
    if (!adjacency.has(bonds.a[i])) adjacency.set(bonds.a[i], []);
    if (!adjacency.has(bonds.b[i])) adjacency.set(bonds.b[i], []);
    adjacency.get(bonds.a[i]).push(bonds.b[i]);
    adjacency.get(bonds.b[i]).push(bonds.a[i]);
  }
  // Within `bond_separation` bonds of `from`, by breadth first over a
  // neighbourhood that is a dozen atoms wide.
  const near = (from) => {
    const seen = new Set([from]);
    let front = [from];
    for (let step = 0; step < t.bond_separation; step++) {
      const next = [];
      for (const atom of front) {
        for (const other of adjacency.get(atom) || []) {
          if (seen.has(other)) continue;
          seen.add(other);
          next.push(other);
        }
      }
      front = next;
    }
    return seen;
  };

  const kindOf = new Int8Array(s.x.length).fill(-1);
  for (const res of s.residues) {
    for (let i = res.start; i <= res.end; i++) kindOf[i] = res.kind;
  }
  const heavy = [];
  let ions = 0;
  let hydrogens = 0;
  for (let i = 0; i < s.x.length; i++) {
    if (s.element[i] === ELEMENT_H) { hydrogens++; continue; }
    // An ion is excluded, not counted: a calcium sits about 2.4 A from the
    // oxygens that hold it, which is a coordination bond and shorter than any
    // van der Waals sum. Reported as a clash it would be the strongest "clash"
    // in every structure with a metal in it. Whether that shell is right is
    // `metal_site`'s question.
    if (kindOf[i] === Kind.ION) { ions++; continue; }
    heavy.push(i);
  }
  let maxRadius = 0;
  for (const i of heavy) maxRadius = Math.max(maxRadius, VDW_RADII[s.element[i]] || 1.7);
  const grid = new SpatialGrid(s.x, s.y, s.z, Int32Array.from(heavy), 2 * maxRadius);

  const found = [];
  const polar = [];
  const residueOf = new Int32Array(s.x.length).fill(-1);
  for (let r = 0; r < s.residues.length; r++) {
    for (let i = s.residues[r].start; i <= s.residues[r].end; i++) residueOf[i] = r;
  }
  for (const i of heavy) {
    const ri = VDW_RADII[s.element[i]] || 1.7;
    const skip = near(i);
    grid.near(s.x[i], s.y[i], s.z[i], ri + maxRadius, (j) => {
      if (j <= i || skip.has(j)) return;
      // Alternate conformations are never both there at once. 1CLL, which this
      // build's checks read, has two for one aspartate, and two conformers of
      // one side chain overlap each other by construction.
      if (s.altLoc[i] && s.altLoc[j] && s.altLoc[i] !== s.altLoc[j]) return;
      const rj = VDW_RADII[s.element[j]] || 1.7;
      const dx = s.x[i] - s.x[j];
      const dy = s.y[i] - s.y[j];
      const dz = s.z[i] - s.z[j];
      const distance = Math.sqrt(dx * dx + dy * dy + dz * dz);
      const over = ri + rj - distance;
      if (over <= t.min_overlap) return;
      const one = s.residues[residueOf[i]];
      const two = s.residues[residueOf[j]];
      const ei = elementSymbol(s.element[i]);
      const ej = elementSymbol(s.element[j]);
      // Two polar atoms at hydrogen-bonding distance overlap their van der
      // Waals spheres BY DESIGN -- N and O sum to about 3.07 A and a good
      // hydrogen bond is 2.8 -- so these are separated out rather than counted.
      // Keeping them in would report every hydrogen bond in the structure as a
      // clash; dropping them silently would hide a genuine polar clash.
      const polarPair = POLAR_ELEMENTS.has(ei) && POLAR_ELEMENTS.has(ej)
        && distance <= t.hbond_distance;
      (polarPair ? polar : found).push({
        atoms: [`${labelOf(s, one)} ${s.atomName[i]}`, `${labelOf(s, two)} ${s.atomName[j]}`],
        elements: [ei, ej],
        distance: round(distance),
        overlap: round(over),
        same_residue: residueOf[i] === residueOf[j],
      });
    });
  }
  found.sort((a, b) => b.overlap - a.overlap);
  polar.sort((a, b) => b.overlap - a.overlap);
  return {
    count: found.length,
    per_1000_heavy_atoms: heavy.length
      ? round((found.length * 1000) / heavy.length, 1) : null,
    heavy_atoms: heavy.length,
    hydrogens_in_file: hydrogens,
    ions_excluded: ions,
    worst: found.slice(0, t.limit),
    polar_contacts: {
      count: polar.length,
      note: `polar pairs within ${t.hbond_distance} A whose van der Waals spheres overlap. `
        + 'Hydrogen bonds do that by construction, so they are listed apart from the count '
        + 'above rather than inside it. A polar pair closer than a hydrogen bond is in the '
        + 'list above instead.',
      closest: polar.slice(0, 5),
    },
    thresholds: { min_overlap: t.min_overlap, bond_separation: t.bond_separation,
                  hbond_distance: t.hbond_distance },
  };
}

/**
 * Buried nitrogens and oxygens with no hydrogen-bond partner.
 *
 * `sides` is optional and is the question a hinge actually poses: give the two
 * halves as lists of residue indices and the answer separates the polars that
 * are buried wherever they are from the ones that are buried BY THE CLOSURE --
 * exposed when the other half is taken away, covered when it is there. Those
 * are the ones a closed state pays for, and the ones a reviewer asks about.
 */
export function unsatisfiedPolars(structure, options = {}) {
  const s = structure;
  const t = { ...STEREO_DEFAULTS, ...options };
  const bonds = getBonds(s);
  const adjacency = new Map();
  for (let i = 0; i < bonds.count; i++) {
    if (!adjacency.has(bonds.a[i])) adjacency.set(bonds.a[i], []);
    if (!adjacency.has(bonds.b[i])) adjacency.set(bonds.b[i], []);
    adjacency.get(bonds.a[i]).push(bonds.b[i]);
    adjacency.get(bonds.b[i]).push(bonds.a[i]);
  }
  const within = (from, steps) => {
    const seen = new Set([from]);
    let front = [from];
    for (let step = 0; step < steps; step++) {
      const next = [];
      for (const atom of front) {
        for (const other of adjacency.get(atom) || []) {
          if (seen.has(other)) continue;
          seen.add(other);
          next.push(other);
        }
      }
      front = next;
    }
    return seen;
  };

  // Which atoms are polar, and what each could do.
  const polar = [];
  const residueOf = new Int32Array(s.x.length).fill(-1);
  for (let r = 0; r < s.residues.length; r++) {
    const res = s.residues[r];
    for (let i = res.start; i <= res.end; i++) residueOf[i] = r;
    if (res.kind !== Kind.PROTEIN && res.kind !== Kind.WATER) continue;
    const name = res.name.toUpperCase();
    for (let i = res.start; i <= res.end; i++) {
      if (s.element[i] === ELEMENT_H) continue;
      const element = elementSymbol(s.element[i]);
      if (element !== 'N' && element !== 'O') continue;
      const atom = s.atomName[i];
      let role = null;
      let where = 'side_chain';
      if (res.kind === Kind.WATER) { role = 'da'; where = 'water'; }
      else if (atom === 'N') { role = name === 'PRO' ? null : 'd'; where = 'backbone'; }
      else if (atom === 'O' || atom === 'OXT') { role = 'a'; where = 'backbone'; }
      else role = (SIDE_CHAIN_POLARS[name] || {})[atom] || null;
      if (!role) continue;
      polar.push({ atom: i, residue: r, where, role, name: atom });
    }
  }

  // Burial, and -- when the two halves are named -- burial that only exists
  // because the two halves are together.
  const sasa = new SasaCalculator(s.x, s.y, s.z, s.element);
  const whole = sasa.allAtoms();
  const area = new Float64Array(s.x.length);
  sasa.area(whole, area);
  let alone = null;
  let sideOf = null;
  if (options.sides) {
    const { between = [], and = [] } = options.sides;
    sideOf = new Int8Array(s.x.length).fill(0);
    for (const r of between) {
      for (let i = s.residues[r].start; i <= s.residues[r].end; i++) sideOf[i] = 1;
    }
    for (const r of and) {
      for (let i = s.residues[r].start; i <= s.residues[r].end; i++) sideOf[i] = 2;
    }
    alone = new Float64Array(s.x.length);
    for (const which of [1, 2]) {
      const mask = Uint8Array.from(whole, (on, i) => (on && sideOf[i] === which ? 1 : 0));
      const part = new Float64Array(s.x.length);
      sasa.area(mask, part);
      for (let i = 0; i < s.x.length; i++) if (sideOf[i] === which) alone[i] = part[i];
    }
  }

  // The Kabsch & Sander bonds, for the backbone half: the same criterion the
  // secondary-structure assignment uses, read rather than redone.
  const ks = backboneHydrogenBonds(s);
  const ksDonor = new Set();
  const ksAcceptor = new Set();
  if (ks) {
    for (const key of ks.bonds) {
      const donor = Math.floor(key / ks.R);
      const acceptor = key % ks.R;
      // `donor` donates its carbonyl; `acceptor` offers its amide. The names
      // are the other way round from the hydrogen bond's own direction, which
      // is why they are unpacked into atoms here and not carried as residues.
      ksAcceptor.add(ks.list[donor].o);
      ksDonor.add(ks.list[acceptor].n);
    }
  }

  const byAtom = new Map(polar.map((entry) => [entry.atom, entry]));
  const polarGrid = new SpatialGrid(s.x, s.y, s.z,
    Int32Array.from(polar, (entry) => entry.atom), Math.max(3.2, t.hbond_distance * 2));

  const rows = [];
  const counts = { polar_atoms: polar.length, buried: 0, unsatisfied: 0,
                   buried_by_the_closure: 0, unsatisfied_at_the_interface: 0 };
  for (const entry of polar) {
    const buried = area[entry.atom] < t.buried_atom_sasa;
    const byClosure = Boolean(alone) && buried
      && alone[entry.atom] >= t.buried_atom_sasa;
    if (buried) counts.buried++;
    if (byClosure) counts.buried_by_the_closure++;
    if (!buried) continue;

    // Satisfied, by the backbone criterion or by a polar atom near enough.
    let partner = null;
    if (entry.where === 'backbone') {
      if (entry.name === 'N' && ksDonor.has(entry.atom)) partner = 'a backbone amide bond';
      if ((entry.name === 'O' || entry.name === 'OXT') && ksAcceptor.has(entry.atom)) {
        partner = 'a backbone carbonyl bond';
      }
    }
    if (!partner) {
      const skip = within(entry.atom, t.bond_separation);
      let nearest = Infinity;
      let nearestWho = '';
      polarGrid.near(s.x[entry.atom], s.y[entry.atom], s.z[entry.atom], t.hbond_distance * 2,
        (atom) => {
          const other = byAtom.get(atom);
          if (!other || other.atom === entry.atom || skip.has(other.atom)) return;
          // Its own residue does not satisfy it: a side chain folded back on its
          // own backbone is not a hydrogen bond this build can tell from an
          // accident of rotamer, and counting it would hide the buried polars
          // that matter. Stated, as a convention.
          if (other.residue === entry.residue) return;
          if (entry.role === 'd' && other.role === 'd') return;
          if (entry.role === 'a' && other.role === 'a') return;
          const dx = s.x[entry.atom] - s.x[other.atom];
          const dy = s.y[entry.atom] - s.y[other.atom];
          const dz = s.z[entry.atom] - s.z[other.atom];
          const distance = Math.sqrt(dx * dx + dy * dy + dz * dz);
          if (distance < nearest) {
            nearest = distance;
            nearestWho = `${labelOf(s, s.residues[other.residue])} ${other.name}`;
          }
        });
      if (nearest <= t.hbond_distance) {
        partner = `${nearestWho} at ${round(nearest)} A`;
      } else if (Number.isFinite(nearest)) {
        rows.push({
          atom: `${labelOf(s, s.residues[entry.residue])} ${entry.name}`,
          residue_name: s.residues[entry.residue].name,
          where: entry.where,
          role: entry.role === 'd' ? 'donor' : (entry.role === 'a' ? 'acceptor' : 'both'),
          sasa: round(area[entry.atom]),
          nearest_polar: `${nearestWho} at ${round(nearest)} A`,
          buried_by_the_closure: byClosure || undefined,
          side: sideOf ? (sideOf[entry.atom] === 1 ? 'between'
            : (sideOf[entry.atom] === 2 ? 'and' : 'neither')) : undefined,
        });
        counts.unsatisfied++;
        if (byClosure) counts.unsatisfied_at_the_interface++;
      }
    }
  }
  rows.sort((a, b) => a.sasa - b.sasa);
  return {
    counts,
    unsatisfied: rows.slice(0, t.limit),
    unsatisfied_total: rows.length,
    waters_in_file: s.residues.filter((res) => res.kind === Kind.WATER).length,
    backbone_bonds_read: ks ? ks.bonds.size : 0,
    thresholds: {
      buried_atom_sasa: t.buried_atom_sasa,
      hbond_distance: t.hbond_distance,
      bond_separation: t.bond_separation,
    },
  };
}

function round(value, places = 2) {
  if (value === null || value === undefined || !Number.isFinite(value)) return null;
  const scale = 10 ** places;
  return Math.round(value * scale) / scale;
}
