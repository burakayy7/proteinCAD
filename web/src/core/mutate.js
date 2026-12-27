// Point mutation: swap one residue's side chain for another on a FIXED backbone,
// instantly, in plain arithmetic.
//
// WHAT THIS IS. A model. The backbone does not move, nothing folds, nothing is
// minimised, and the side chain is the best of a few dozen idealised
// conformations (staggered chi angles, Engh & Huber bond lengths and angles)
// scored by how little it overlaps its neighbours. It says where a different
// residue COULD sit and whether it would fit without clashing. It says nothing
// about folding, stability, binding or function: a side chain that fits can
// still destabilise a protein, and one that clashes here may be fine once the
// backbone relaxes. The real question -- what the protein does with the change
// -- is for a structure predictor, and this exists so that the people and
// agents asking it can see which substitutions are even worth that GPU time.
//
// WHAT IS HERE.
//   parseMutations    "A-45-TRP", "A:L45W", {"A-45": "TRP"} -> checked changes,
//                     refusing by name anything that is not a swap of one of
//                     the 20 amino acids for another.
//   mutateResidue     one swap: the new atoms, the chosen rotamer, the clashes,
//                     the contacts lost and gained, and the warnings.
//   scanResidue       all 19 alternatives at one position, best first.
//   mutateStructure   a NEW Structure with the swaps applied; the input is
//                     never touched.
//
// Pure arithmetic, no three.js, no DOM: it runs in the browser and in node
// (tools/check_mutate.mjs), like morph.js and stereo.js.
//
// CONVENTIONS, ALL ECHOED in `thresholds` rather than hidden:
//   - heavy atoms only. A residue's own hydrogens are dropped; a neighbour's are
//     ignored. Overlaps are measured between heavy atoms, as stereo.js does.
//   - two atoms CLASH when they are closer than the sum of their van der Waals
//     radii minus 0.4 A (stereo.js's `min_overlap`), or, for a nitrogen/oxygen
//     pair, closer than 2.5 A (a hydrogen bond is 2.6-3.2 A, so the sum-of-radii
//     rule would call every one a clash).
//   - atoms three bonds apart or fewer are a molecule, not a clash. That includes
//     the atoms across the peptide bond: the previous residue's C and the next
//     residue's N and everything within three bonds of them.
//   - metal ions have a radius of 0.6 A, so a coordination bond at 2.0-2.4 A is
//     not a clash. A calcium is not an obstacle.
//   - waters are not obstacles; they are counted when the new side chain sits on
//     one, because a crystallographic water is a position, not a wall.

import { Kind, SS, StructureBuilder } from './structure.js';
import { COVALENT_RADII, VDW_RADII, ELEMENT_H, elementIndex, elementSymbol } from './elements.js';
import { CHI_ATOMS, dihedral } from './stereo.js';

export class MutateError extends Error {
  constructor(message, code = 'refused') {
    super(message);
    this.name = 'MutateError';
    this.code = code;
  }
}

// ---------------------------------------------------------------------------
// The 20.

const AA_ROWS = [
  ['A', 'ALA', 'alanine'], ['C', 'CYS', 'cysteine'], ['D', 'ASP', 'aspartate'],
  ['E', 'GLU', 'glutamate'], ['F', 'PHE', 'phenylalanine'], ['G', 'GLY', 'glycine'],
  ['H', 'HIS', 'histidine'], ['I', 'ILE', 'isoleucine'], ['K', 'LYS', 'lysine'],
  ['L', 'LEU', 'leucine'], ['M', 'MET', 'methionine'], ['N', 'ASN', 'asparagine'],
  ['P', 'PRO', 'proline'], ['Q', 'GLN', 'glutamine'], ['R', 'ARG', 'arginine'],
  ['S', 'SER', 'serine'], ['T', 'THR', 'threonine'], ['V', 'VAL', 'valine'],
  ['W', 'TRP', 'tryptophan'], ['Y', 'TYR', 'tyrosine'],
];

/** The 20 standard amino acids, three letters <-> one letter. */
export const AMINO = {
  /** [{ one, three, name }] in one-letter alphabetical order. */
  list: AA_ROWS.map(([one, three, name]) => ({ one, three, name })),
  /** Three-letter codes, in one-letter alphabetical order. */
  names: AA_ROWS.map((row) => row[1]),
  threeToOne: Object.fromEntries(AA_ROWS.map(([one, three]) => [three, one])),
  oneToThree: Object.fromEntries(AA_ROWS.map(([one, three]) => [one, three])),
  fullName: Object.fromEntries(AA_ROWS.map(([, three, name]) => [three, name])),
};

// Things that are not one of the 20 and that people type anyway, with what to
// say instead of "unknown".
const NOT_STANDARD = {
  HID: 'a histidine protonation state (HID/HIE/HIP are not residue types here: use HIS)',
  HIE: 'a histidine protonation state (HID/HIE/HIP are not residue types here: use HIS)',
  HIP: 'a histidine protonation state (HID/HIE/HIP are not residue types here: use HIS)',
  HSD: 'a histidine protonation state (use HIS)',
  HSE: 'a histidine protonation state (use HIS)',
  HSP: 'a histidine protonation state (use HIS)',
  MSE: 'selenomethionine (use MET)',
  SEC: 'selenocysteine',
  PYL: 'pyrrolysine',
  CYX: 'a disulfide-bonded cysteine (use CYS)',
  CYM: 'a deprotonated cysteine (use CYS)',
  ASH: 'a protonated aspartate (use ASP)',
  GLH: 'a protonated glutamate (use GLU)',
  LYN: 'a neutral lysine (use LYS)',
  UNK: 'an unknown residue',
  ASX: 'asparagine-or-aspartate',
  GLX: 'glutamine-or-glutamate',
};

/**
 * Turn a typed target ("W", "trp", "TRP") into its three-letter code, or refuse
 * by name. `text` is what the person typed, used in the message.
 */
export function aminoTarget(text) {
  const raw = String(text === undefined || text === null ? '' : text).trim();
  if (!raw) throw new MutateError('no target amino acid was given', 'no_target');
  const up = raw.toUpperCase();
  if (up === '*' || up === 'STOP' || up === 'TER' || up === 'END' || up === 'TAG'
    || up === 'TAA' || up === 'TGA') {
    throw new MutateError(`'${raw}' is a stop codon, not an amino acid: a point mutation swaps one `
      + 'residue for another, and truncating a chain is a different operation', 'stop');
  }
  if (up === '-' || up === 'DEL' || up === 'DELETION' || up === 'DELETE' || up === 'GAP') {
    throw new MutateError(`'${raw}' is a deletion, not an amino acid: a point mutation swaps one `
      + 'residue for another, and removing a residue is a different operation', 'deletion');
  }
  if (up === 'X' || up === 'XAA') {
    throw new MutateError(`'${raw}' means an unknown residue, which is not one of the 20 standard `
      + 'amino acids: name the amino acid you want', 'unknown');
  }
  if (up.length === 1) {
    if (AMINO.oneToThree[up]) return AMINO.oneToThree[up];
    throw new MutateError(`'${raw}' is not one of the 20 standard amino acids (ACDEFGHIKLMNPQRSTVWY)`,
      'not_standard');
  }
  if (up.length === 3) {
    if (AMINO.threeToOne[up]) return up;
    const why = NOT_STANDARD[up];
    throw new MutateError(`${up} is not one of the 20 standard amino acids${why ? `: it is ${why}` : ''}`,
      'not_standard');
  }
  throw new MutateError(`'${raw}' is not one of the 20 standard amino acids: write a one-letter code `
    + '(W) or a three-letter code (TRP)', 'not_standard');
}

// ---------------------------------------------------------------------------
// Ideal geometry.
//
// Bond lengths and angles are Engh & Huber (1991, 2001), as published for
// refinement restraints, entered here by hand. They were then compared with the
// median of every complete example in the six crystal structures in
// tools/fixtures/rcsb, and tools/check_mutate.mjs repeats that comparison on
// every run: a value that drifts from the crystal median by more than 0.03 A or
// 3 degrees fails there. Where the crystals disagreed with the first entry the
// crystal-supported value is the one below.

const chi = (k, off = 0) => ({ chi: k, off });

// Z-matrix rows, in PDB atom order. [name, element, bonded-to, angle-with,
// torsion-with, length, angle, torsion]: the atom sits `length` from its parent,
// at `angle` degrees to the angle atom, and at `torsion` degrees about the
// parent bond measured against the torsion atom. A torsion is a number, or
// chi(k, offset) meaning chi k plus a fixed offset.
const z = (name, element, parent, angleWith, torsionWith, length, angle, torsion) =>
  ({ kind: 'z', name, element, parent, angleWith, torsionWith, length, angle, torsion });
// A ring-closing atom: placed in the plane of `ref` at `rA` from `a` and `rB`
// from `b`, on the far side of the a-b line from `ref`. Rings that are built
// atom by atom accumulate rounding; closing them this way makes the closing
// bonds exact and puts the slack into an angle, where it is smallest.
const tri = (name, element, a, rA, b, rB, ref) =>
  ({ kind: 'tri', name, element, a, rA, b, rB, ref });

// [CA-CB length, N-CA-CB angle, C-CA-CB angle], by the residue being built.
const CB_GEOMETRY = {
  ALA: [1.521, 110.4, 110.5], ARG: [1.535, 110.6, 110.4], ASN: [1.532, 110.6, 110.4],
  ASP: [1.532, 110.6, 110.4], CYS: [1.526, 110.8, 111.5], GLN: [1.535, 110.6, 110.4],
  GLU: [1.535, 110.6, 110.4], HIS: [1.535, 110.6, 110.4], ILE: [1.540, 110.5, 109.1],
  LEU: [1.533, 110.4, 110.2], LYS: [1.535, 110.6, 110.4], MET: [1.535, 110.6, 110.4],
  PHE: [1.535, 110.6, 110.4], PRO: [1.531, 103.0, 110.1], SER: [1.525, 110.5, 110.1],
  THR: [1.540, 110.3, 111.6], TRP: [1.535, 110.6, 110.4], TYR: [1.535, 110.6, 110.4],
  VAL: [1.540, 111.5, 109.1],
};

// Which way round the second branch of a branched carbon goes. Chirality is a
// fact about L-amino acids, not a choice, and it is the kind of sign that is
// easy to enter mirrored; the values below were read off the crystal structures
// (circular mean of the dihedral difference over every complete residue) and
// tools/check_mutate.mjs rebuilds every side chain from its own measured chi
// angles and requires it to land on the crystal atoms.
// The offsets are not exactly +-120: that is the value for three bonds at equal
// angles to each other, and the tabulated angles at these carbons (110.5, 110.5
// and 110.9 at CB of valine, say) put the third bond at 123.4. The crystals say
// the same: circular mean of the measured offset over the six fixtures is
// 124.8 (Val), -125.6 (Ile), -122.2 (Thr), 121.7 (Leu).
const BRANCH = { VAL: 123.4, ILE: -123.2, THR: -120.7, LEU: 123.3 };

const SIDE = {
  ALA: [],
  GLY: [],
  SER: [z('OG', 'O', 'CB', 'CA', 'N', 1.417, 111.1, chi(1))],
  CYS: [z('SG', 'S', 'CB', 'CA', 'N', 1.812, 114.4, chi(1))],
  VAL: [
    z('CG1', 'C', 'CB', 'CA', 'N', 1.524, 110.5, chi(1)),
    z('CG2', 'C', 'CB', 'CA', 'N', 1.524, 110.5, chi(1, BRANCH.VAL)),
  ],
  THR: [
    z('OG1', 'O', 'CB', 'CA', 'N', 1.428, 109.6, chi(1)),
    z('CG2', 'C', 'CB', 'CA', 'N', 1.519, 110.5, chi(1, BRANCH.THR)),
  ],
  ILE: [
    z('CG1', 'C', 'CB', 'CA', 'N', 1.536, 110.4, chi(1)),
    z('CG2', 'C', 'CB', 'CA', 'N', 1.524, 110.5, chi(1, BRANCH.ILE)),
    z('CD1', 'C', 'CG1', 'CB', 'CA', 1.500, 113.8, chi(2)),
  ],
  LEU: [
    z('CG', 'C', 'CB', 'CA', 'N', 1.521, 116.3, chi(1)),
    z('CD1', 'C', 'CG', 'CB', 'CA', 1.514, 110.7, chi(2)),
    z('CD2', 'C', 'CG', 'CB', 'CA', 1.514, 110.7, chi(2, BRANCH.LEU)),
  ],
  MET: [
    z('CG', 'C', 'CB', 'CA', 'N', 1.509, 114.1, chi(1)),
    z('SD', 'S', 'CG', 'CB', 'CA', 1.807, 112.7, chi(2)),
    z('CE', 'C', 'SD', 'CG', 'CB', 1.774, 100.9, chi(3)),
  ],
  LYS: [
    z('CG', 'C', 'CB', 'CA', 'N', 1.521, 114.1, chi(1)),
    z('CD', 'C', 'CG', 'CB', 'CA', 1.520, 111.3, chi(2)),
    z('CE', 'C', 'CD', 'CG', 'CB', 1.508, 111.3, chi(3)),
    z('NZ', 'N', 'CE', 'CD', 'CG', 1.486, 111.9, chi(4)),
  ],
  ARG: [
    z('CG', 'C', 'CB', 'CA', 'N', 1.521, 114.1, chi(1)),
    z('CD', 'C', 'CG', 'CB', 'CA', 1.515, 111.3, chi(2)),
    z('NE', 'N', 'CD', 'CG', 'CB', 1.460, 112.0, chi(3)),
    z('CZ', 'C', 'NE', 'CD', 'CG', 1.329, 124.2, chi(4)),
    z('NH1', 'N', 'CZ', 'NE', 'CD', 1.326, 120.0, 0),
    z('NH2', 'N', 'CZ', 'NE', 'CD', 1.326, 120.0, 180),
  ],
  ASP: [
    z('CG', 'C', 'CB', 'CA', 'N', 1.512, 113.0, chi(1)),
    z('OD1', 'O', 'CG', 'CB', 'CA', 1.249, 118.4, chi(2)),
    z('OD2', 'O', 'CG', 'CB', 'CA', 1.249, 118.4, chi(2, 180)),
  ],
  ASN: [
    z('CG', 'C', 'CB', 'CA', 'N', 1.506, 112.6, chi(1)),
    z('OD1', 'O', 'CG', 'CB', 'CA', 1.235, 120.8, chi(2)),
    z('ND2', 'N', 'CG', 'CB', 'CA', 1.328, 116.4, chi(2, 180)),
  ],
  GLU: [
    z('CG', 'C', 'CB', 'CA', 'N', 1.517, 114.1, chi(1)),
    z('CD', 'C', 'CG', 'CB', 'CA', 1.515, 113.4, chi(2)),
    z('OE1', 'O', 'CD', 'CG', 'CB', 1.252, 118.4, chi(3)),
    z('OE2', 'O', 'CD', 'CG', 'CB', 1.252, 118.4, chi(3, 180)),
  ],
  GLN: [
    z('CG', 'C', 'CB', 'CA', 'N', 1.521, 114.1, chi(1)),
    z('CD', 'C', 'CG', 'CB', 'CA', 1.506, 112.6, chi(2)),
    z('OE1', 'O', 'CD', 'CG', 'CB', 1.235, 120.8, chi(3)),
    z('NE2', 'N', 'CD', 'CG', 'CB', 1.324, 116.4, chi(3, 180)),
  ],
  HIS: [
    z('CG', 'C', 'CB', 'CA', 'N', 1.492, 113.6, chi(1)),
    z('ND1', 'N', 'CG', 'CB', 'CA', 1.381, 123.2, chi(2)),
    z('CD2', 'C', 'CG', 'CB', 'CA', 1.353, 130.8, chi(2, 180)),
    z('CE1', 'C', 'ND1', 'CG', 'CB', 1.343, 108.0, 180),
    tri('NE2', 'N', 'CE1', 1.322, 'CD2', 1.380, 'CG'),
  ],
  PHE: [
    z('CG', 'C', 'CB', 'CA', 'N', 1.509, 113.8, chi(1)),
    z('CD1', 'C', 'CG', 'CB', 'CA', 1.383, 120.7, chi(2)),
    z('CD2', 'C', 'CG', 'CB', 'CA', 1.383, 120.7, chi(2, 180)),
    z('CE1', 'C', 'CD1', 'CG', 'CB', 1.388, 120.8, 180),
    z('CE2', 'C', 'CD2', 'CG', 'CB', 1.388, 120.8, 180),
    tri('CZ', 'C', 'CE1', 1.369, 'CE2', 1.369, 'CG'),
  ],
  TYR: [
    z('CG', 'C', 'CB', 'CA', 'N', 1.512, 113.9, chi(1)),
    z('CD1', 'C', 'CG', 'CB', 'CA', 1.387, 120.8, chi(2)),
    z('CD2', 'C', 'CG', 'CB', 'CA', 1.387, 120.8, chi(2, 180)),
    z('CE1', 'C', 'CD1', 'CG', 'CB', 1.389, 121.2, 180),
    z('CE2', 'C', 'CD2', 'CG', 'CB', 1.389, 121.2, 180),
    tri('CZ', 'C', 'CE1', 1.381, 'CE2', 1.381, 'CG'),
    z('OH', 'O', 'CZ', 'CE1', 'CD1', 1.374, 120.1, 180),
  ],
  TRP: [
    z('CG', 'C', 'CB', 'CA', 'N', 1.498, 113.6, chi(1)),
    z('CD1', 'C', 'CG', 'CB', 'CA', 1.365, 127.0, chi(2)),
    z('CD2', 'C', 'CG', 'CB', 'CA', 1.433, 126.6, chi(2, 180)),
    z('NE1', 'N', 'CD1', 'CG', 'CB', 1.381, 110.1, 180),
    tri('CE2', 'C', 'NE1', 1.370, 'CD2', 1.409, 'CG'),
    z('CE3', 'C', 'CD2', 'CG', 'CB', 1.398, 133.9, 0),
    z('CZ2', 'C', 'CE2', 'NE1', 'CD1', 1.394, 130.4, 180),
    z('CZ3', 'C', 'CE3', 'CD2', 'CG', 1.382, 118.8, 180),
    tri('CH2', 'C', 'CZ2', 1.368, 'CZ3', 1.400, 'CE2'),
  ],
  // Proline is not a Z-matrix: its ring closes on the backbone nitrogen. See
  // buildProline().
  PRO: [],
};

// Ideal angles that the construction above does not fix (they come out of it),
// listed so the check can hold the result to them: [a, centre, c, degrees].
const EXTRA_ANGLES = {
  VAL: [['CG1', 'CB', 'CG2', 110.9]],
  THR: [['OG1', 'CB', 'CG2', 109.3]],
  ILE: [['CG1', 'CB', 'CG2', 110.7]],
  LEU: [['CD1', 'CG', 'CD2', 110.8]],
  ARG: [['NH1', 'CZ', 'NH2', 120.0]],
  ASP: [['OD1', 'CG', 'OD2', 123.2]],
  ASN: [['OD1', 'CG', 'ND2', 122.8]],
  GLU: [['OE1', 'CD', 'OE2', 123.2]],
  GLN: [['OE1', 'CD', 'NE2', 122.8]],
  // The histidine ring is the crystal median over 18 well-ordered examples in 16
  // structures (the six fixtures and ten others in data/cache), because the
  // published ring angles as first entered here did not close a ring.
  HIS: [['CD2', 'CG', 'ND1', 106.0], ['ND1', 'CE1', 'NE2', 110.1], ['CE1', 'NE2', 'CD2', 108.8],
        ['NE2', 'CD2', 'CG', 108.4]],
  PHE: [['CD1', 'CG', 'CD2', 118.6], ['CD2', 'CE2', 'CZ', 120.0], ['CE1', 'CZ', 'CE2', 120.0],
        ['CG', 'CD2', 'CE2', 120.8]],
  TYR: [['CD1', 'CG', 'CD2', 118.4], ['CD2', 'CE2', 'CZ', 119.6], ['CE1', 'CZ', 'CE2', 119.8],
        ['CG', 'CD2', 'CE2', 121.2], ['CD1', 'CE1', 'CZ', 119.6], ['CE2', 'CZ', 'OH', 120.1]],
  TRP: [['CD1', 'CG', 'CD2', 106.3], ['NE1', 'CE2', 'CD2', 108.5], ['CE2', 'CD2', 'CG', 107.4],
        ['CE2', 'CD2', 'CE3', 118.7], ['NE1', 'CE2', 'CZ2', 130.4], ['CD2', 'CE2', 'CZ2', 121.1],
        ['CZ2', 'CH2', 'CZ3', 121.6], ['CE2', 'CZ2', 'CH2', 117.4], ['CE3', 'CZ3', 'CH2', 121.2],
        ['CD2', 'CE3', 'CZ3', 118.8], ['CZ3', 'CH2', 'CZ2', 121.6]],
};

// Proline: ideal bond lengths and angles, for the check and for the ring.
const PRO = {
  CA_CB: 1.531, CB_CG: 1.495, CG_CD: 1.502, N_CD: 1.474,
  C_N_CD: 125.0, // previous C - N - CD
  CA_N_CD: 111.7, CA_CB_CG: 104.5, CB_CG_CD: 106.1, CG_CD_N: 103.2,
  // Cgamma sits about 30 degrees either side of the plane; chi1 is -30 or +30.
  CHI1: 30,
};

// ---------------------------------------------------------------------------
// The rotamer library: staggered chi values, per residue, with the restrictions
// each chemistry has. Backbone-independent, deliberately coarse, deliberately
// small. sp3-sp3 bonds sit at -60, +60 or 180; a planar group's dihedral is
// swept every 30 degrees over the range that is not a repeat of itself.

const P3 = [-60, 60, 180];
const SWEEP = [-150, -120, -90, -60, -30, 0, 30, 60, 90, 120, 150, 180];
// A group with two equivalent ends (carboxylate, the phenyl ring) repeats every
// 180 degrees, so half the sweep is the whole of it.
const HALF = [-90, -60, -30, 0, 30, 60];
const RING_HALF = [0, 30, 60, 90, 120, 150];

const CHI_SETS = {
  ALA: [], GLY: [],
  SER: [P3], CYS: [P3], VAL: [P3], THR: [P3],
  ILE: [P3, P3], LEU: [P3, P3],
  MET: [P3, P3, P3],
  LYS: [P3, P3, P3, P3],
  ARG: [P3, P3, P3, [-90, 90, 180]],
  ASP: [P3, HALF],
  ASN: [P3, SWEEP],
  GLU: [P3, P3, HALF],
  GLN: [P3, P3, SWEEP],
  HIS: [P3, SWEEP],
  PHE: [P3, RING_HALF],
  TYR: [P3, RING_HALF],
  TRP: [P3, SWEEP],
  PRO: [],
};

// Chi2 of these is measured modulo 180 because the two ends of the group are
// the same chemical element: a phenyl ring flipped over is the same ring.
const CHI_REPEATS = { PHE: { 2: 180 }, TYR: { 2: 180 }, ASP: { 2: 180 }, GLU: { 3: 180 } };

// A prior on chi1, as population fractions for gauche+ (+60), trans (180) and
// gauche- (-60). Approximate trends recalled from published rotamer libraries
// (Lovell et al. 2000, Shapovalov & Dunbrack 2011) -- NOT fitted to the six
// fixtures and NOT backbone-dependent -- and weighted so that it breaks ties
// rather than overrules a clash.
const CHI1_PRIOR = {
  DEFAULT: { p: 0.20, t: 0.30, m: 0.50 },
  VAL: { p: 0.05, t: 0.65, m: 0.30 },
  ILE: { p: 0.15, t: 0.25, m: 0.60 },
  LEU: { p: 0.10, t: 0.30, m: 0.60 },
  THR: { p: 0.50, t: 0.10, m: 0.40 },
  SER: { p: 0.45, t: 0.30, m: 0.25 },
  CYS: { p: 0.15, t: 0.30, m: 0.55 },
};

// ---------------------------------------------------------------------------
// Compile each residue type once: atom indices, bonds, bond-separation matrix.

const BACKBONE_NAMES = ['N', 'CA', 'C', 'O'];
const POLAR_ELEMENTS = new Set([7, 8]);

const COMPILED = {};

function compile(name) {
  if (COMPILED[name]) return COMPILED[name];
  const side = SIDE[name];
  if (!side) throw new MutateError(`${name} is not one of the 20 standard amino acids`, 'not_standard');
  const names = [...BACKBONE_NAMES];
  const elements = [7, 6, 6, 8];
  if (name !== 'GLY') { names.push('CB'); elements.push(6); }
  const edges = [['N', 'CA'], ['CA', 'C'], ['C', 'O']];
  if (name !== 'GLY') edges.push(['CA', 'CB']);
  if (name === 'PRO') {
    names.push('CG', 'CD'); elements.push(6, 6);
    edges.push(['CB', 'CG'], ['CG', 'CD'], ['CD', 'N']);
  }
  const entries = [];
  const chiQuads = [];
  for (const row of side) {
    names.push(row.name);
    elements.push(elementIndex(row.element));
    if (row.kind === 'z') edges.push([row.parent, row.name]);
    else edges.push([row.a, row.name], [row.b, row.name]);
  }
  const at = (n) => {
    const k = names.indexOf(n);
    if (k < 0) throw new Error(`mutate.js table error: ${name} has no atom ${n}`);
    return k;
  };
  for (const row of side) {
    if (row.kind === 'z') {
      const angle = row.angle * Math.PI / 180;
      const torsion = row.torsion;
      const entry = {
        kind: 'z', index: at(row.name), parent: at(row.parent), angleWith: at(row.angleWith),
        torsionWith: at(row.torsionWith), length: row.length, cos: Math.cos(angle),
        sin: Math.sin(angle),
        chi: typeof torsion === 'object' ? torsion.chi - 1 : -1,
        offset: (typeof torsion === 'object' ? torsion.off : torsion) * Math.PI / 180,
      };
      entries.push(entry);
      if (typeof torsion === 'object' && torsion.off === 0) {
        chiQuads[torsion.chi - 1] = [row.torsionWith, row.angleWith, row.parent, row.name];
      }
    } else {
      entries.push({ kind: 'tri', index: at(row.name), a: at(row.a), rA: row.rA, b: at(row.b),
        rB: row.rB, ref: at(row.ref) });
    }
  }
  if (name === 'PRO') chiQuads.push(['N', 'CA', 'CB', 'CG'], ['CA', 'CB', 'CG', 'CD']);

  // Bond separation over the residue (and its O): breadth first from each atom.
  const n = names.length;
  const sep = Array.from({ length: n }, () => new Int16Array(n).fill(99));
  const adjacency = Array.from({ length: n }, () => []);
  for (const [a, b] of edges) {
    adjacency[at(a)].push(at(b));
    adjacency[at(b)].push(at(a));
  }
  for (let s = 0; s < n; s++) {
    sep[s][s] = 0;
    const queue = [s];
    for (let h = 0; h < queue.length; h++) {
      const u = queue[h];
      for (const v of adjacency[u]) {
        if (sep[s][v] === 99) { sep[s][v] = sep[s][u] + 1; queue.push(v); }
      }
    }
  }

  const sideNames = names.slice(BACKBONE_NAMES.length);
  const library = rotamerLibrary(name);
  COMPILED[name] = {
    name, names, elements, entries, edges, sep, sideNames, chiQuads, library,
    radius: Float64Array.from(elements, (e) => VDW_RADII[e]),
    polar: Uint8Array.from(elements, (e) => (POLAR_ELEMENTS.has(e) ? 1 : 0)),
    cb: name === 'GLY' ? -1 : names.indexOf('CB'),
    firstSide: BACKBONE_NAMES.length,
    index: new Map(names.map((nm, k) => [nm, k])),
  };
  return COMPILED[name];
}

function rotamerLibrary(name) {
  const sets = CHI_SETS[name] || [];
  if (!sets.length) return [[]];
  let out = [[]];
  for (const values of sets) {
    const next = [];
    for (const head of out) for (const v of values) next.push([...head, v]);
    out = next;
  }
  return out;
}

/** The ideal bonds and angles of a residue type: what the check measures against. */
export function idealGeometry(name) {
  const c = compile(name);
  const bonds = [];
  const angles = [];
  if (name !== 'GLY') {
    const [d, a1, a2] = CB_GEOMETRY[name];
    bonds.push(['CA', 'CB', d]);
    angles.push(['N', 'CA', 'CB', a1], ['C', 'CA', 'CB', a2]);
  }
  if (name === 'PRO') {
    bonds.push(['CB', 'CG', PRO.CB_CG], ['CG', 'CD', PRO.CG_CD], ['CD', 'N', PRO.N_CD]);
    angles.push(['CA', 'CB', 'CG', PRO.CA_CB_CG], ['CB', 'CG', 'CD', PRO.CB_CG_CD],
      ['CG', 'CD', 'N', PRO.CG_CD_N], ['CA', 'N', 'CD', PRO.CA_N_CD]);
  }
  for (const row of SIDE[name]) {
    if (row.kind === 'z') {
      bonds.push([row.parent, row.name, row.length]);
      angles.push([row.angleWith, row.parent, row.name, row.angle]);
    } else {
      bonds.push([row.a, row.name, row.rA], [row.b, row.name, row.rB]);
    }
  }
  for (const extra of EXTRA_ANGLES[name] || []) angles.push(extra);
  return { bonds, angles, atoms: c.sideNames.slice(), chi: c.chiQuads.map((q) => q.slice()) };
}

/** Names of the atoms a residue type has beyond the backbone, in PDB order. */
export function sideChainNames(name) { return compile(name).sideNames.slice(); }

/** The chi angles (as atom quadruples) of a residue type. */
export function chiDefinitions(name) { return compile(name).chiQuads.map((q) => q.slice()); }

// ---------------------------------------------------------------------------
// Small vector arithmetic on flat coordinate arrays.

const RAD = Math.PI / 180;

function nerf(W, d, a, b, c, length, cosT, sinT, torsion) {
  const ax = W[3 * a], ay = W[3 * a + 1], az = W[3 * a + 2];
  const bx = W[3 * b], by = W[3 * b + 1], bz = W[3 * b + 2];
  const cx = W[3 * c], cy = W[3 * c + 1], cz = W[3 * c + 2];
  let ux = cx - bx, uy = cy - by, uz = cz - bz;
  const ul = Math.hypot(ux, uy, uz);
  ux /= ul; uy /= ul; uz /= ul;
  const abx = bx - ax, aby = by - ay, abz = bz - az;
  let nx = aby * uz - abz * uy;
  let ny = abz * ux - abx * uz;
  let nz = abx * uy - aby * ux;
  const nl = Math.hypot(nx, ny, nz);
  nx /= nl; ny /= nl; nz /= nl;
  const mx = ny * uz - nz * uy;
  const my = nz * ux - nx * uz;
  const mz = nx * uy - ny * ux;
  const d1 = -length * cosT;
  const d2 = length * sinT * Math.cos(torsion);
  const d3 = length * sinT * Math.sin(torsion);
  W[3 * d] = cx + d1 * ux + d2 * mx + d3 * nx;
  W[3 * d + 1] = cy + d1 * uy + d2 * my + d3 * ny;
  W[3 * d + 2] = cz + d1 * uz + d2 * mz + d3 * nz;
}

function trilaterate(W, d, a, rA, b, rB, ref) {
  const ax = W[3 * a], ay = W[3 * a + 1], az = W[3 * a + 2];
  let ex = W[3 * b] - ax, ey = W[3 * b + 1] - ay, ez = W[3 * b + 2] - az;
  const D = Math.hypot(ex, ey, ez);
  ex /= D; ey /= D; ez /= D;
  const along = (rA * rA - rB * rB + D * D) / (2 * D);
  const h2 = rA * rA - along * along;
  const h = h2 > 0 ? Math.sqrt(h2) : 0;
  let vx = W[3 * ref] - ax, vy = W[3 * ref + 1] - ay, vz = W[3 * ref + 2] - az;
  const dot = vx * ex + vy * ey + vz * ez;
  vx -= dot * ex; vy -= dot * ey; vz -= dot * ez;
  const vl = Math.hypot(vx, vy, vz) || 1;
  vx /= vl; vy /= vl; vz /= vl;
  W[3 * d] = ax + along * ex - h * vx;
  W[3 * d + 1] = ay + along * ey - h * vy;
  W[3 * d + 2] = az + along * ez - h * vz;
}

/** The angle about p2-p3, in degrees, in (-180, 180]; the convention of stereo.js. */
export function dihedralOf(p1, p2, p3, p4) {
  const b1 = [p2[0] - p1[0], p2[1] - p1[1], p2[2] - p1[2]];
  const b2 = [p3[0] - p2[0], p3[1] - p2[1], p3[2] - p2[2]];
  const b3 = [p4[0] - p3[0], p4[1] - p3[1], p4[2] - p3[2]];
  const cross = (u, v) => [u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2],
    u[0] * v[1] - u[1] * v[0]];
  const dot = (u, v) => u[0] * v[0] + u[1] * v[1] + u[2] * v[2];
  const n1 = cross(b1, b2);
  const n2 = cross(b2, b3);
  const length = Math.hypot(b2[0], b2[1], b2[2]);
  if (!length) return null;
  const x = dot(n1, n2);
  const y = dot(cross(n1, n2), b2) / length;
  if (!x && !y) return null;
  return Math.atan2(y, x) * 180 / Math.PI;
}

function pointAt(W, k) { return [W[3 * k], W[3 * k + 1], W[3 * k + 2]]; }

function distanceOf(W, a, b) {
  return Math.hypot(W[3 * a] - W[3 * b], W[3 * a + 1] - W[3 * b + 1], W[3 * a + 2] - W[3 * b + 2]);
}

// Handedness of the beta carbon. L-amino acids have CB on the +(N-CA x C-CA)
// side; D-amino acids on the other. THIS SIGN IS THE ONE THAT IS EASY TO MIRROR
// and tools/check_mutate.mjs measures it against every non-glycine crystal CB.
const CB_HAND = 1;

/**
 * The beta carbon from N, CA and C alone: `length` from CA, at `angleN` to N and
 * `angleC` to C, on the L side. Writes into W[3*cb..].
 */
function placeCB(W, name, cb) {
  const [length, angleN, angleC] = CB_GEOMETRY[name];
  let ux = W[0] - W[3], uy = W[1] - W[4], uz = W[2] - W[5];
  let vx = W[6] - W[3], vy = W[7] - W[4], vz = W[8] - W[5];
  const ul = Math.hypot(ux, uy, uz), vl = Math.hypot(vx, vy, vz);
  ux /= ul; uy /= ul; uz /= ul; vx /= vl; vy /= vl; vz /= vl;
  const c = ux * vx + uy * vy + uz * vz;
  const k1 = Math.cos(angleN * RAD), k2 = Math.cos(angleC * RAD);
  const det = 1 - c * c;
  const p = (k1 - k2 * c) / det;
  const q = (k2 - k1 * c) / det;
  const inPlane = p * p + q * q + 2 * p * q * c;
  const r = CB_HAND * Math.sqrt(Math.max(0, (1 - inPlane) / det));
  const wx = p * ux + q * vx + r * (uy * vz - uz * vy);
  const wy = p * uy + q * vy + r * (uz * vx - ux * vz);
  const wz = p * uz + q * vz + r * (ux * vy - uy * vx);
  W[3 * cb] = W[3] + length * wx;
  W[3 * cb + 1] = W[4] + length * wy;
  W[3 * cb + 2] = W[5] + length * wz;
}

/**
 * Place the side chain of `name` on a backbone, at the given chi angles
 * (degrees). `bb` is `{N, CA, C, O?}`, each an [x, y, z]. Returns
 * `{ names, W }`: atom names and a flat coordinate array, backbone first. Not for
 * proline, whose ring needs the previous residue: see `buildProline`.
 */
export function buildSideChain(name, bb, chis = []) {
  if (name === 'PRO') {
    throw new MutateError('proline has no free chi angles: its ring closes on the backbone nitrogen, '
      + 'so it is built by buildProline', 'use_buildProline');
  }
  const c = compile(name);
  const W = new Float64Array(3 * c.names.length);
  for (let k = 0; k < 4; k++) {
    const p = bb[BACKBONE_NAMES[k]] || [NaN, NaN, NaN];
    W[3 * k] = p[0]; W[3 * k + 1] = p[1]; W[3 * k + 2] = p[2];
  }
  fillSideChain(c, W, chis);
  return { names: c.names.slice(), W };
}

function fillSideChain(c, W, chis) {
  if (c.cb >= 0) placeCB(W, c.name, c.cb);
  for (const e of c.entries) {
    if (e.kind === 'tri') {
      trilaterate(W, e.index, e.a, e.rA, e.b, e.rB, e.ref);
    } else {
      const torsion = (e.chi >= 0 ? chis[e.chi] * RAD : 0) + e.offset;
      nerf(W, e.index, e.torsionWith, e.angleWith, e.parent, e.length, e.cos, e.sin, torsion);
    }
  }
}

/**
 * Proline: CB off the backbone like any residue, CD off the previous carbonyl
 * (or, with no previous residue, off an assumed phi of -65), and CG where the
 * five-membered ring closes -- 1.495 A from CB and 1.502 A from CD. There are
 * two such places, the two puckers; chi1 is about +30 for one and -30 for the
 * other. If the ring cannot close at all, `open` says by how much.
 */
export function buildProline(bb, prev = null) {
  const c = compile('PRO');
  const W = new Float64Array(3 * c.names.length);
  for (let k = 0; k < 4; k++) {
    const p = bb[BACKBONE_NAMES[k]] || [NaN, NaN, NaN];
    W[3 * k] = p[0]; W[3 * k + 1] = p[1]; W[3 * k + 2] = p[2];
  }
  const CB = c.index.get('CB'), CG = c.index.get('CG'), CD = c.index.get('CD');
  placeCB(W, 'PRO', CB);
  // CD, in the plane of the peptide, trans to CA.
  const cosCN = Math.cos(PRO.C_N_CD * RAD), sinCN = Math.sin(PRO.C_N_CD * RAD);
  if (prev) {
    const V = new Float64Array(12);
    V.set(prev.CA, 0); V.set(prev.C, 3); V.set(bb.N, 6);
    nerf(V, 3, 0, 1, 2, PRO.N_CD, cosCN, sinCN, 0);
    W[3 * CD] = V[9]; W[3 * CD + 1] = V[10]; W[3 * CD + 2] = V[11];
  } else {
    const cosA = Math.cos(PRO.CA_N_CD * RAD), sinA = Math.sin(PRO.CA_N_CD * RAD);
    nerf(W, CD, 2, 1, 0, PRO.N_CD, cosA, sinA, (-65 + 180) * RAD);
  }
  // CG on the circle of points PRO.CB_CG from CB and PRO.CG_CD from CD.
  const D = distanceOf(W, CB, CD);
  let ex = (W[3 * CD] - W[3 * CB]) / D, ey = (W[3 * CD + 1] - W[3 * CB + 1]) / D,
    ez = (W[3 * CD + 2] - W[3 * CB + 2]) / D;
  const along = (PRO.CB_CG ** 2 - PRO.CG_CD ** 2 + D * D) / (2 * D);
  const h2 = PRO.CB_CG ** 2 - along * along;
  const open = h2 < 0 ? Math.sqrt(-h2) : 0;
  const h = h2 > 0 ? Math.sqrt(h2) : 0;
  // Reference direction: away from CA.
  let vx = W[3 * CB] - W[3], vy = W[3 * CB + 1] - W[4], vz = W[3 * CB + 2] - W[5];
  const dot = vx * ex + vy * ey + vz * ez;
  vx -= dot * ex; vy -= dot * ey; vz -= dot * ez;
  const vl = Math.hypot(vx, vy, vz) || 1;
  vx /= vl; vy /= vl; vz /= vl;
  const wx = ey * vz - ez * vy, wy = ez * vx - ex * vz, wz = ex * vy - ey * vx;
  const at = (t) => {
    const ct = Math.cos(t * RAD), st = Math.sin(t * RAD);
    return [
      W[3 * CB] + along * ex + h * (ct * vx + st * wx),
      W[3 * CB + 1] + along * ey + h * (ct * vy + st * wy),
      W[3 * CB + 2] + along * ez + h * (ct * vz + st * wz),
    ];
  };
  // The five ring angles at a given place for CG, as deviations from ideal.
  const ringAnglesAt = (g) => {
    const P = (k) => (k === 'CG' ? g : pointAt(W, c.index.get(k)));
    const ang = (u, v, w) => {
      const a = P(u), b = P(v), cc = P(w);
      const x = [a[0] - b[0], a[1] - b[1], a[2] - b[2]], y = [cc[0] - b[0], cc[1] - b[1], cc[2] - b[2]];
      const cosv = (x[0] * y[0] + x[1] * y[1] + x[2] * y[2]) / (Math.hypot(...x) * Math.hypot(...y));
      return Math.acos(Math.max(-1, Math.min(1, cosv))) / RAD;
    };
    return {
      CA_CB_CG: ang('CA', 'CB', 'CG'), CB_CG_CD: ang('CB', 'CG', 'CD'),
      CG_CD_N: ang('CG', 'CD', 'N'), CA_N_CD: ang('CA', 'N', 'CD'),
    };
  };
  const strainOf = (angles) => Math.max(
    Math.abs(angles.CA_CB_CG - PRO.CA_CB_CG), Math.abs(angles.CB_CG_CD - PRO.CB_CG_CD),
    Math.abs(angles.CG_CD_N - PRO.CG_CD_N), Math.abs(angles.CA_N_CD - PRO.CA_N_CD));
  // Two puckers: the least-strained place for CG on each side of the ring plane.
  const puckers = [];
  for (const [lo, hi] of [[0.5, 90], [-90, -0.5]]) {
    let bestT = lo, bestStrain = Infinity;
    for (let t = lo; t <= hi; t += 0.5) {
      const angles = ringAnglesAt(at(t));
      const strain = strainOf(angles) + 0.01 * (angles.CA_CB_CG - PRO.CA_CB_CG) ** 2;
      if (strain < bestStrain) { bestStrain = strain; bestT = t; }
    }
    const g = at(bestT);
    const P = Float64Array.from(W);
    P[3 * CG] = g[0]; P[3 * CG + 1] = g[1]; P[3 * CG + 2] = g[2];
    const angles = ringAnglesAt(g);
    puckers.push({ W: P, strain: strainOf(angles), angles });
  }
  const angleAtCG = Math.acos(Math.max(-1, Math.min(1,
    (PRO.CB_CG ** 2 + PRO.CG_CD ** 2 - D * D) / (2 * PRO.CB_CG * PRO.CG_CD)))) / RAD;
  return { names: c.names.slice(), puckers, open, ringAngle: angleAtCG, cbToCd: D };
}

// ---------------------------------------------------------------------------
// Thresholds.

export const MUTATE_DEFAULTS = {
  // Atoms within this distance of CA are the neighbours a new side chain can meet.
  shell: 12.0,
  // Two heavy atoms clash when closer than the sum of their radii minus this.
  // 0.4 is stereo.js's `min_overlap`.
  slack: 0.4,
  // ... except a nitrogen/oxygen pair, which clashes only inside this.
  polar_contact: 2.5,
  // Metal ions are this big, so that coordination is not a clash.
  ion_radius: 0.6,
  // Atoms this many bonds apart or fewer are not a clash.
  bond_separation: 3,
  // Score: each square angstrom of intrusion costs this much ...
  repulsion: 10,
  // ... each neighbour atom in contact earns this much (never counted in `score`) ...
  attraction: 0.04,
  // ... flat out to this far beyond contact distance, fading to zero at `contact_cut`.
  attraction_flat: 0.8,
  contact_cut: 5.0,
  // ... and the rotamer prior, per unit of -ln(population).
  prior: 0.3,
  // A clash this deep (van der Waals overlap, A) is worth a warning.
  severe_overlap: 1.0,
  // Residues with atoms this close to the side chain count as in contact.
  contact_distance: 4.0,
  // Proline allows phi in this range (deg).
  pro_phi_min: -100,
  pro_phi_max: -40,
  // A positive phi this far from +-180 is the left-handed region (stereo.js).
  positive_phi_margin: 30,
  // A ligand atom this close is a ligand contact; a metal this close is coordinated.
  ligand_contact: 4.0,
  metal_distance: 3.2,
  // Proline ring: how far the angle at CG may sit from its ideal before it is strained.
  pro_ring_strain: 12,
  // After the best staggered rotamer is chosen, each chi may move this far (deg) to
  // relieve overlap: real rotamers sit up to about 20 degrees off a staggered value.
  // 0 turns the polish off and leaves exactly the staggered library.
  refine_range: 20,
  // Rows returned per list.
  limit: 40,
};

function thresholdsFrom(options) {
  const given = [];
  const t = { ...MUTATE_DEFAULTS };
  for (const key of Object.keys(MUTATE_DEFAULTS)) {
    if (options && options[key] !== undefined) { t[key] = options[key]; given.push(key); }
  }
  return { t, given };
}

function echoThresholds(t, given) {
  const out = {};
  for (const key of Object.keys(MUTATE_DEFAULTS)) out[key] = t[key];
  out.given = given;
  out.note = 'CONVENTIONS, not measurements: the overlap rule, the radii, the rotamer set, the '
    + 'weights and the proline range are choices made here and stated. The only evidence behind '
    + 'them is the crystal-structure comparison in tools/check_mutate.mjs.';
  return out;
}

export const MODEL_CAVEAT = 'A side chain placed on a fixed backbone: a MODEL, not a prediction. '
  + 'The backbone did not move and nothing was minimised, so this says nothing about folding, '
  + 'stability, binding or function. A side chain that fits here can still destabilise the protein, '
  + 'and one that clashes here may be fine once the backbone relaxes.';

// ---------------------------------------------------------------------------
// Reading a site out of a structure.

const NONMETAL = new Set([1, 5, 6, 7, 8, 9, 14, 15, 16, 17, 33, 34, 35, 53]);
// Residue names that are a position without a chemistry: "unknown atom or ion",
// "unknown ligand". 5PTI has one 2.3 A from a tyrosine ring; it is an
// unassigned density, not an obstacle, so it is treated like a water.
const PLACEHOLDER = new Set(['UNX', 'UNL', 'UNK_']);
const MODIFIED = new Set(['MSE', 'SEC', 'PYL', 'HYP', 'CSO', 'PTR', 'SEP', 'TPO', 'KCX', 'LLP',
  'MLY', 'CME', 'CSD', 'OCS', 'SAC', 'ACE', 'NME']);

function labelOf(s, res) {
  const chain = s.chains[res.chainIndex];
  return `${chain ? chain.id : '?'}-${res.seq}${(res.insCode || '').trim()}`;
}

function whoIs(s, res, atom) {
  const chain = s.chains[res.chainIndex];
  return { chain: chain ? chain.id : '?', number: res.seq, insertion: (res.insCode || '').trim(),
    name: res.name, atom };
}

function atomIn(s, res, name) {
  for (let i = res.start; i <= res.end; i++) if (s.atomName[i] === name) return i;
  return -1;
}

function round(value, places = 2) {
  if (value === null || value === undefined || !Number.isFinite(value)) return null;
  const scale = 10 ** places;
  return Math.round(value * scale) / scale;
}

// Bond separation inside a neighbouring residue, from the atom that joins the
// peptide bond. Bonds are perceived the way bonds.js does: covalent radii plus
// 0.45 A.
function separationFrom(s, res, linkAtom) {
  const atoms = [];
  for (let i = res.start; i <= res.end; i++) if (s.element[i] !== ELEMENT_H) atoms.push(i);
  const out = new Map();
  out.set(linkAtom, 0);
  const queue = [linkAtom];
  for (let h = 0; h < queue.length; h++) {
    const u = queue[h];
    for (const v of atoms) {
      if (out.has(v)) continue;
      const cut = COVALENT_RADII[s.element[u]] + COVALENT_RADII[s.element[v]] + 0.45;
      const dx = s.x[u] - s.x[v], dy = s.y[u] - s.y[v], dz = s.z[u] - s.z[v];
      const d2 = dx * dx + dy * dy + dz * dz;
      if (d2 > cut * cut || d2 < 0.16) continue;
      out.set(v, out.get(u) + 1);
      queue.push(v);
    }
  }
  return out;
}

/**
 * Everything about the surroundings of one residue that a swap needs, read once
 * so that scanning nineteen alternatives does not read it nineteen times.
 */
export function prepareSite(structure, residueIndex, options = {}) {
  const s = structure;
  const { t, given } = thresholdsFrom(options);
  const res = s.residues[residueIndex];
  if (!res) throw new MutateError(`there is no residue with index ${residueIndex}`, 'not_found');
  const label = labelOf(s, res);
  if (res.kind !== Kind.PROTEIN) {
    throw new MutateError(`${label} is ${res.name}, which is not a protein residue`, 'not_protein');
  }
  const native = res.name.toUpperCase();
  if (!AMINO.threeToOne[native]) {
    const why = NOT_STANDARD[native] || (MODIFIED.has(native) ? 'a modified residue' : null);
    throw new MutateError(`${label} is ${native}${why ? `, ${why}` : ''}, which is not one of the 20 `
      + 'standard amino acids: side-chain swaps are only built for the standard residues',
    'not_standard');
  }
  const iN = atomIn(s, res, 'N'), iCA = atomIn(s, res, 'CA'), iC = atomIn(s, res, 'C');
  const missing = [];
  if (iN < 0) missing.push('N');
  if (iCA < 0) missing.push('CA');
  if (iC < 0) missing.push('C');
  if (missing.length) {
    throw new MutateError(`${label} ${native} is missing backbone atom${missing.length > 1 ? 's' : ''} `
      + `${missing.join(', ')}: a side chain cannot be placed without them`, 'missing_backbone');
  }
  const iO = atomIn(s, res, 'O');
  const iOXT = atomIn(s, res, 'OXT');

  const point = (i) => [s.x[i], s.y[i], s.z[i]];
  const bb = { N: point(iN), CA: point(iCA), C: point(iC), O: iO >= 0 ? point(iO) : null };

  const chain = s.chains[res.chainIndex];
  const prevRes = residueIndex > 0 ? s.residues[residueIndex - 1] : null;
  const nextRes = residueIndex + 1 < s.residues.length ? s.residues[residueIndex + 1] : null;
  const prev = prevRes && prevRes.chainIndex === res.chainIndex && prevRes.kind === Kind.PROTEIN
    && prevRes.linkNext && prevRes.c >= 0 ? prevRes : null;
  const next = nextRes && res.linkNext && nextRes.chainIndex === res.chainIndex
    && nextRes.kind === Kind.PROTEIN && nextRes.n >= 0 ? nextRes : null;
  const prevSep = prev ? separationFrom(s, prev, prev.c) : null;
  const nextSep = next ? separationFrom(s, next, next.n) : null;
  const prevCA = prev ? atomIn(s, prev, 'CA') : -1;

  const phi = prev ? dihedral(s, prev.c, iN, iCA, iC) : null;
  const psi = next ? dihedral(s, iN, iCA, iC, next.n) : null;

  // Neighbours: every heavy atom within the shell, ions and ligands included,
  // waters kept apart.
  const shell2 = t.shell * t.shell;
  const cx = s.x[iCA], cy = s.y[iCA], cz = s.z[iCA];
  const nx = [], ny = [], nz = [], nr = [], npolar = [], nres = [], natom = [], nlink = [], nsep = [];
  const waters = [];
  for (let i = 0; i < s.atomCount; i++) {
    if (i >= res.start && i <= res.end) continue;
    const element = s.element[i];
    if (element === ELEMENT_H) continue;
    const dx = s.x[i] - cx, dy = s.y[i] - cy, dz = s.z[i] - cz;
    if (dx * dx + dy * dy + dz * dz > shell2) continue;
    const r = s.residueOfAtom(i);
    if (r.kind === Kind.WATER || PLACEHOLDER.has(r.name)) { waters.push(i); continue; }
    let radius = VDW_RADII[element];
    if (r.kind === Kind.ION && !NONMETAL.has(element)) radius = t.ion_radius;
    let link = 0;
    let separation = 0;
    if (prev && r === prevRes) { link = 1; separation = prevSep.has(i) ? prevSep.get(i) : 99; }
    else if (next && r === nextRes) { link = 2; separation = nextSep.has(i) ? nextSep.get(i) : 99; }
    nx.push(s.x[i]); ny.push(s.y[i]); nz.push(s.z[i]);
    nr.push(radius);
    npolar.push(POLAR_ELEMENTS.has(element) && r.kind !== Kind.ION ? 1 : 0);
    nres.push(r.index);
    natom.push(i);
    nlink.push(link);
    nsep.push(separation);
  }

  // The native side chain, as deposited.
  const nativeAtoms = [];
  const hydrogens = [];
  for (let i = res.start; i <= res.end; i++) {
    if (s.element[i] === ELEMENT_H) { hydrogens.push(i); continue; }
    const nm = s.atomName[i];
    if (nm === 'N' || nm === 'CA' || nm === 'C' || nm === 'O' || nm === 'OXT') continue;
    nativeAtoms.push({ index: i, name: nm, x: s.x[i], y: s.y[i], z: s.z[i], element: s.element[i] });
  }
  const expected = compile(native).sideNames;
  const present = new Set(nativeAtoms.map((a) => a.name));
  const absent = expected.filter((nm) => !present.has(nm));
  const nativeChi = [];
  for (const quad of CHI_ATOMS[native] || []) {
    const idx = quad.map((nm) => atomIn(s, res, nm));
    if (idx.some((v) => v < 0)) break;
    nativeChi.push(dihedral(s, idx[0], idx[1], idx[2], idx[3]));
  }

  // What the native side chain is bonded to or coordinated by, other than the
  // peptide bond.
  const links = [];
  const ligands = new Set();
  const modifiedNeighbours = new Set();
  for (const a of nativeAtoms) {
    for (let j = 0; j < nx.length; j++) {
      const r = s.residues[nres[j]];
      const dx = a.x - nx[j], dy = a.y - ny[j], dz = a.z - nz[j];
      const d = Math.sqrt(dx * dx + dy * dy + dz * dz);
      const cov = COVALENT_RADII[a.element] + COVALENT_RADII[s.element[natom[j]]] + 0.45;
      if (d < cov && d > 0.4) {
        const partner = s.atomName[natom[j]];
        links.push({
          atom: a.name, other: whoIs(s, r, partner), distance: round(d),
          type: r.kind === Kind.ION || !NONMETAL.has(s.element[natom[j]]) ? 'metal'
            : (a.name === 'SG' && partner === 'SG' ? 'disulfide' : 'covalent'),
          neighbour: j,
        });
      } else if (d <= t.metal_distance && r.kind === Kind.ION && (a.element === 7 || a.element === 8
        || a.element === 16)) {
        links.push({ atom: a.name, other: whoIs(s, r, s.atomName[natom[j]]), distance: round(d),
          type: 'metal', neighbour: j });
      }
      if (d <= t.ligand_contact && r.kind === Kind.LIGAND) ligands.add(`${r.name} ${labelOf(s, r)}`);
      if (d <= t.contact_distance && r.kind === Kind.PROTEIN && MODIFIED.has(r.name)) {
        modifiedNeighbours.add(`${r.name} ${labelOf(s, r)}`);
      }
    }
  }

  // For each link, the bond separation from the partner atom to every neighbour in
  // the partner's residue: a disulfide makes SG' one bond from SG, and CB' two.
  const neighbourOf = new Map();
  for (let j = 0; j < natom.length; j++) neighbourOf.set(natom[j], j);
  for (const link of links) {
    link.reach = new Map();
    const partnerResidue = s.residues[nres[link.neighbour]];
    for (const [atom, sep] of separationFrom(s, partnerResidue, natom[link.neighbour])) {
      const j = neighbourOf.get(atom);
      if (j !== undefined) link.reach.set(j, sep);
    }
  }

  // Hydrogen bonds the backbone amide makes, for the proline warning.
  const amide = [];
  for (let j = 0; j < nx.length; j++) {
    if (nlink[j] || !npolar[j]) continue;
    const r = s.residues[nres[j]];
    if (r.kind !== Kind.PROTEIN && r.kind !== Kind.LIGAND) continue;
    if (s.element[natom[j]] !== 8) continue;
    const d = Math.hypot(bb.N[0] - nx[j], bb.N[1] - ny[j], bb.N[2] - nz[j]);
    if (d <= 3.3) amide.push({ other: whoIs(s, r, s.atomName[natom[j]]), distance: round(d) });
  }

  return {
    structure: s, residueIndex, residue: res, label, native, bb,
    atoms: { N: iN, CA: iCA, C: iC, O: iO, OXT: iOXT },
    chain: chain ? chain.id : '?',
    prev: prev ? { residue: prev, c: prev.c, ca: prevCA, CA: prevCA >= 0 ? point(prevCA) : null,
      C: point(prev.c) } : null,
    next: next ? { residue: next } : null,
    phi: phi === null ? null : phi, psi: psi === null ? null : psi,
    neighbours: {
      count: nx.length, x: Float64Array.from(nx), y: Float64Array.from(ny), z: Float64Array.from(nz),
      radius: Float64Array.from(nr), polar: Uint8Array.from(npolar), residue: Int32Array.from(nres),
      atom: Int32Array.from(natom), link: Uint8Array.from(nlink), sep: Int16Array.from(nsep),
    },
    waters,
    nativeAtoms, nativeChi, absent, hydrogens, links,
    ligands: [...ligands], modifiedNeighbours: [...modifiedNeighbours], amide,
    thresholds: t, given,
  };
}

// ---------------------------------------------------------------------------
// Scoring.

function pairContact(t, radiusA, radiusB, polarA, polarB) {
  if (polarA && polarB) return t.polar_contact;
  return radiusA + radiusB - t.slack;
}

/**
 * Score a placed residue against its surroundings. `W` is the working
 * coordinate array of `c` (backbone first). Returns `{ overlap, packing }`, and
 * with `list` the clashing pairs.
 */
function scorePlacement(site, c, W, to, list) {
  const t = site.thresholds;
  const nb = site.neighbours;
  const sepToN = c.sep[c.index.get('N')];
  const sepToC = c.sep[c.index.get('C')];
  const attractFlat = t.attraction_flat;
  const cut = t.contact_cut;
  const cut2 = cut * cut;
  const n = c.names.length;
  const sameAsNative = to === site.native;
  let overlap = 0;
  let packing = 0;
  for (let a = c.firstSide; a < n; a++) {
    const ax = W[3 * a], ay = W[3 * a + 1], az = W[3 * a + 2];
    if (ax !== ax) continue; // an atom the deposited residue does not have
    const ar = c.radius[a];
    const apolar = c.polar[a];
    for (let j = 0; j < nb.count; j++) {
      const dx = ax - nb.x[j], dy = ay - nb.y[j], dz = az - nb.z[j];
      const d2 = dx * dx + dy * dy + dz * dz;
      if (d2 > cut2) continue;
      if (nb.link[j]) {
        const reach = (nb.link[j] === 1 ? sepToN[a] : sepToC[a]) + 1 + nb.sep[j];
        if (reach <= t.bond_separation) continue;
      }
      const d = Math.sqrt(d2);
      const d0 = pairContact(t, ar, nb.radius[j], apolar, nb.polar[j]);
      if (d < d0) {
        if (sameAsNative && site.links.length && linkExcluded(site, c, a, j)) continue;
        const e = d0 - d;
        overlap += t.repulsion * e * e;
        if (list) {
          list.push({ a, other: j, distance: d, overlap: ar + nb.radius[j] - d, own: false });
        }
      } else {
        const room = d0 + attractFlat;
        packing -= t.attraction * (d <= room ? 1 : (cut - d) / (cut - room));
      }
    }
    // The residue's own backbone and the rest of its own side chain, more than
    // three bonds away.
    for (let b = 0; b < n; b++) {
      if (b === a || (b >= c.firstSide && b < a)) continue;
      if (W[3 * b] !== W[3 * b]) continue; // no O, or an atom the deposited residue lacks
      if (c.sep[a][b] <= t.bond_separation) continue;
      const dx = ax - W[3 * b], dy = ay - W[3 * b + 1], dz = az - W[3 * b + 2];
      const d2 = dx * dx + dy * dy + dz * dz;
      if (d2 > 36) continue;
      const d = Math.sqrt(d2);
      const d0 = pairContact(t, ar, c.radius[b], apolar, c.polar[b]);
      if (d < d0) {
        const e = d0 - d;
        overlap += t.repulsion * e * e;
        if (list) list.push({ a, other: b, distance: d, overlap: ar + c.radius[b] - d, own: true });
      }
    }
  }
  return { overlap, packing };
}

// When the residue being re-placed is the one that is bonded to something else (a
// disulfide partner, a sugar, a metal), atoms within `bond_separation` bonds of the
// partner through that bond are a molecule, not a clash.
function linkExcluded(site, c, a, j) {
  for (const link of site.links) {
    const sep = link.reach.get(j);
    if (sep === undefined) continue;
    const at = c.index.get(link.atom);
    if (at !== undefined && c.sep[a][at] + 1 + sep <= site.thresholds.bond_separation) return true;
  }
  return false;
}

function priorOf(name, chis, t) {
  if (!chis.length || name === 'PRO') return 0;
  const table = CHI1_PRIOR[name] || CHI1_PRIOR.DEFAULT;
  const v = ((chis[0] % 360) + 360) % 360;
  const gap = (x) => Math.min(Math.abs(v - x), 360 - Math.abs(v - x));
  const key = gap(60) <= gap(180) && gap(60) <= gap(300) ? 'p' : (gap(180) <= gap(300) ? 't' : 'm');
  return -Math.log(table[key]) * t.prior;
}

function rotamerLabel(name, chis) {
  if (name === 'PRO') return chis.length && chis[0] > 0 ? 'p' : 'm';
  if (!chis.length) return 'none';
  const letter = (v) => {
    const w = ((v % 360) + 360) % 360;
    if (w >= 30 && w < 120) return 'p';
    if (w >= 120 && w < 240) return 't';
    if (w >= 240 && w < 330) return 'm';
    return 'p';
  };
  const planar = {
    PHE: 2, TYR: 2, TRP: 2, HIS: 2, ASP: 2, ASN: 2, GLU: 3, GLN: 3,
  }[name] || 0;
  let out = '';
  chis.forEach((v, k) => {
    if (planar && k + 1 === planar) out += `${Math.round(v)}`;
    else if (name === 'ARG' && k === 3) out += `${Math.round(v)}`;
    else out += letter(v);
  });
  return out;
}

// ---------------------------------------------------------------------------
// One swap.

/** Fill `chis` from a built residue, by measuring it. */
function measureChis(c, W) {
  const out = [];
  for (const quad of c.chiQuads) {
    const p = quad.map((nm) => pointAt(W, c.index.get(nm)));
    out.push(dihedralOf(p[0], p[1], p[2], p[3]));
  }
  return out;
}

function chiGap(a, b, repeat = 360) {
  let gap = Math.abs(a - b) % repeat;
  if (gap > repeat / 2) gap = repeat - gap;
  return gap;
}

function clashRows(site, c, list) {
  const s = site.structure;
  const nb = site.neighbours;
  return list
    .map((p) => {
      let other;
      if (p.own) {
        other = whoIs(s, site.residue, c.names[p.other]);
        other.name = site.residue.name;
      } else {
        const r = s.residues[nb.residue[p.other]];
        other = whoIs(s, r, s.atomName[nb.atom[p.other]]);
      }
      return { atom: c.names[p.a], other, distance: round(p.distance), overlap: round(p.overlap) };
    })
    .sort((x, y) => y.overlap - x.overlap);
}

/**
 * Score the side chain AS DEPOSITED with the same scorer that places new ones,
 * so that the two can be compared on equal terms: what a swap's clash score
 * means is "how this compares with what a real structure does".
 *
 * @returns {{score, packing, clash_count, worst_overlap, clashes, atoms_scored}}
 */
export function scoreDeposited(structure, residueIndex, options = {}) {
  const site = options.site || prepareSite(structure, residueIndex, options);
  const c = compile(site.native);
  const W = new Float64Array(3 * c.names.length).fill(NaN);
  let scored = 0;
  for (let k = 0; k < c.names.length; k++) {
    const i = atomIn(structure, site.residue, c.names[k]);
    if (i < 0) continue;
    W[3 * k] = structure.x[i]; W[3 * k + 1] = structure.y[i]; W[3 * k + 2] = structure.z[i];
    if (k >= c.firstSide) scored++;
  }
  const list = [];
  const detail = scorePlacement(site, c, W, site.native, list);
  const clashes = clashRows(site, c, list);
  return { score: round(detail.overlap, 3), packing: round(detail.packing, 3),
    clash_count: clashes.length, worst_overlap: clashes.length ? clashes[0].overlap : 0, clashes,
    atoms_scored: scored };
}

/**
 * Build the best side chain of residue type `to` at a prepared site.
 * Returns the full result; see `mutateResidue`.
 */
function solveSite(site, to, options = {}) {
  const t = site.thresholds;
  const s = site.structure;
  const c = compile(to);
  const sameAsNative = to === site.native;
  const bb = site.bb;
  const prevBackbone = site.prev && site.prev.CA ? { CA: site.prev.CA, C: site.prev.C } : null;

  let best = null;
  const consider = (W, chis, index, extra) => {
    const detail = scorePlacement(site, c, W, to, null);
    const prior = priorOf(to, chis, t);
    const select = detail.overlap + detail.packing + prior + extra.penalty;
    if (!best || select < best.select) {
      best = { W: Float64Array.from(W), chis: chis.slice(), index, overlap: detail.overlap,
        packing: detail.packing, prior, select, ...extra };
    }
  };

  const work = new Float64Array(3 * c.names.length);
  const flags = [];
  let ring = null;
  if (to === 'PRO' && options.chi) {
    throw new MutateError('proline has no free chi angles to set: its ring closes on the backbone '
      + 'nitrogen and has two puckers', 'bad_chi');
  }
  if (to === 'PRO') {
    ring = buildProline(bb, prevBackbone);
    // An open ring is a failure and a strained one a cost; both are part of `score`.
    const cost = (pucker) => {
      if (ring.open > 0) return 20 + 100 * ring.open * ring.open;
      const excess = Math.max(0, pucker.strain - t.pro_ring_strain);
      return 0.01 * pucker.strain * pucker.strain + 0.05 * excess * excess;
    };
    ring.puckers.forEach((pucker, k) => {
      work.set(pucker.W);
      const chis = measureChis(c, work);
      pucker.penalty = cost(pucker);
      consider(work, chis, k, { penalty: pucker.penalty, pucker });
    });
  } else if (options.chi) {
    const chis = options.chi.map(Number);
    if (chis.length !== (CHI_SETS[to] || []).length) {
      throw new MutateError(`${to} has ${(CHI_SETS[to] || []).length} chi angle(s); ${chis.length} given`,
        'bad_chi');
    }
    work.set(buildSideChain(to, bb, chis).W);
    consider(work, chis, -1, { penalty: 0 });
  } else {
    for (let k = 0; k < c.library.length; k++) {
      for (let q = 0; q < 4; q++) { // N, CA, C, O
        const p = q === 0 ? bb.N : (q === 1 ? bb.CA : (q === 2 ? bb.C : bb.O || [NaN, NaN, NaN]));
        work[3 * q] = p[0]; work[3 * q + 1] = p[1]; work[3 * q + 2] = p[2];
      }
      fillSideChain(c, work, c.library[k]);
      consider(work, c.library[k], k, { penalty: 0 });
    }
  }

  // Polish: slide each chi a few degrees, keeping what lowers the selection score,
  // never further than `refine_range` from the staggered value it started at. There
  // is no torsional term, so the cap is what keeps these near-staggered.
  let refined = false;
  if (to !== 'PRO' && !options.chi && t.refine_range > 0 && best.chis.length) {
    const start = best.chis.slice();
    let cur = best.chis.slice();
    let curE = best.select;
    for (const step of [10, 5, 2.5]) {
      for (let round = 0; round < 3; round++) {
        let moved = false;
        for (let k = 0; k < cur.length; k++) {
          for (const d of [-step, step]) {
            const trial = cur.slice();
            trial[k] += d;
            if (Math.abs(trial[k] - start[k]) > t.refine_range + 1e-9) continue;
            for (let q = 0; q < 4; q++) {
              const p = q === 0 ? bb.N : (q === 1 ? bb.CA : (q === 2 ? bb.C : bb.O || [NaN, NaN, NaN]));
              work[3 * q] = p[0]; work[3 * q + 1] = p[1]; work[3 * q + 2] = p[2];
            }
            fillSideChain(c, work, trial);
            const detail = scorePlacement(site, c, work, to, null);
            const e = detail.overlap + detail.packing + priorOf(to, trial, t);
            if (e < curE - 1e-9) {
              cur = trial; curE = e; moved = true;
              best = { ...best, W: Float64Array.from(work), chis: trial.slice(), select: e,
                overlap: detail.overlap, packing: detail.packing };
              refined = true;
            }
          }
        }
        if (!moved) break;
      }
    }
  }

  const W = best.W;
  const list = [];
  const finalDetail = scorePlacement(site, c, W, to, list);

  const nb = site.neighbours;
  const clashes = clashRows(site, c, list);
  const worst = clashes.length ? clashes[0].overlap : 0;

  // Contacts, native against new. Each side chain's bond separation to the
  // peptide-bond atoms is read from its OWN residue graph.
  const contactsOf = (atoms, graph) => {
    const found = new Map();
    const cut2 = t.contact_distance * t.contact_distance;
    const sepN = graph.sep[graph.index.get('N')];
    const sepC = graph.sep[graph.index.get('C')];
    for (const a of atoms) {
      const k = graph.index.get(a.name);
      for (let j = 0; j < nb.count; j++) {
        const dx = a.x - nb.x[j], dy = a.y - nb.y[j], dz = a.z - nb.z[j];
        const d2 = dx * dx + dy * dy + dz * dz;
        if (d2 > cut2) continue;
        if (nb.link[j] && k !== undefined
          && (nb.link[j] === 1 ? sepN[k] : sepC[k]) + 1 + nb.sep[j] <= t.bond_separation) continue;
        const key = nb.residue[j];
        const d = Math.sqrt(d2);
        const known = found.get(key);
        if (!known || d < known.distance) {
          found.set(key, { atom: a.name, other: s.atomName[nb.atom[j]], distance: d,
            polar: POLAR_ELEMENTS.has(a.element) && nb.polar[j] === 1 });
        }
      }
      for (const w of site.waters) {
        const d = Math.hypot(a.x - s.x[w], a.y - s.y[w], a.z - s.z[w]);
        if (d > t.contact_distance) continue;
        const key = s.residueIndex[w];
        const known = found.get(key);
        if (!known || d < known.distance) {
          found.set(key, { atom: a.name, other: s.atomName[w], distance: d,
            polar: POLAR_ELEMENTS.has(a.element) });
        }
      }
    }
    return found;
  };
  const newAtoms = [];
  for (let k = c.firstSide; k < c.names.length; k++) {
    newAtoms.push({ name: c.names[k], x: W[3 * k], y: W[3 * k + 1], z: W[3 * k + 2],
      element: c.elements[k] });
  }
  const before = contactsOf(site.nativeAtoms, compile(site.native));
  const after = contactsOf(newAtoms, c);
  const describe = (map, keys) => keys.slice(0, t.limit).map((key) => {
    const r = s.residues[key];
    const v = map.get(key);
    return { residue: whoIs(s, r, v.other), kind: ['unknown', 'protein', 'nucleic', 'water', 'ion',
      'ligand'][r.kind], self_atom: v.atom, distance: round(v.distance), polar: v.polar };
  }).sort((x, y) => x.distance - y.distance);
  const lostKeys = [...before.keys()].filter((k) => !after.has(k));
  const gainedKeys = [...after.keys()].filter((k) => !before.has(k));
  const contacts = {
    lost: describe(before, lostKeys),
    gained: describe(after, gainedKeys),
    kept: [...after.keys()].filter((k) => before.has(k)).length,
    distance: t.contact_distance,
  };

  // Waters the new side chain sits on.
  const displaced = [];
  for (const w of site.waters) {
    for (const a of newAtoms) {
      const reach = a.element === 6 || a.element === 16 ? 2.6 : 2.2;
      if (Math.hypot(a.x - s.x[w], a.y - s.y[w], a.z - s.z[w]) < reach) {
        displaced.push(labelOf(s, s.residueOfAtom(w)));
        break;
      }
    }
  }

  // Warnings: things that make the model less trustworthy, not reasons to refuse.
  const warnings = [];
  const flag = (code, message) => { warnings.push(message); flags.push(code); };
  const phiText = site.phi === null ? null : `${round(site.phi, 0)}`;
  if (sameAsNative) {
    flag('same_as_native', `${site.label} is already ${to}: this re-places the native side chain `
      + 'from the library, which is how the library is measured, not a mutation.');
  }
  if (to === 'PRO') {
    if (site.phi === null) {
      flag('pro_no_phi', `${site.label}: there is no previous residue to measure phi against, so `
        + 'whether proline fits this backbone cannot be checked.');
    } else if (site.phi < t.pro_phi_min || site.phi > t.pro_phi_max) {
      flag('pro_phi', `${site.label} has phi ${phiText} deg; proline's ring holds phi between `
        + `${t.pro_phi_min} and ${t.pro_phi_max}, so this backbone would have to change for a `
        + 'proline to fit.');
    }
    if (ring && ring.open > 0) {
      flag('pro_ring_open', `the proline ring cannot close on this backbone: CB and CD are `
        + `${round(ring.cbToCd)} A apart and the two bonds between them reach at most `
        + `${round(PRO.CB_CG + PRO.CG_CD)} A. The side chain shown is the nearest it gets, with a `
        + 'broken ring.');
    } else if (best.pucker && best.pucker.strain > t.pro_ring_strain) {
      flag('pro_ring_strained', `the proline ring closes only with a ring angle `
        + `${round(best.pucker.strain, 0)} deg from ideal (limit ${t.pro_ring_strain}): this `
        + 'backbone does not suit a proline.');
    }
    if (site.amide.length) {
      const who = site.amide[0];
      flag('pro_loses_nh', `the backbone N-H of ${site.label} may donate a hydrogen bond to `
        + `${who.other.name} ${who.other.chain}-${who.other.number} ${who.other.atom} `
        + `(${who.distance} A); proline has no N-H, so that bond is lost.`);
    }
  }
  if (site.native === 'PRO' && to !== 'PRO') {
    flag('native_pro', `${site.label} is a proline: its ring fixed phi near -65 and removed the `
      + 'backbone N-H. The backbone is kept as it is, so the new residue inherits that phi and has '
      + 'no amide hydrogen modelled.');
  }
  if (site.native === 'GLY' && to !== 'GLY' && site.phi !== null && site.phi > 0
    && site.phi < 180 - t.positive_phi_margin) {
    flag('gly_positive_phi', `${site.label} is a glycine at phi ${phiText} deg, a left-handed `
      + 'conformation that glycine takes easily and the other 19 rarely do. The backbone is kept, '
      + 'so this side chain sits in a region it is seldom found in.');
  } else if (to !== 'GLY' && to !== 'PRO' && site.native !== 'GLY' && site.phi !== null
    && site.phi > 0 && site.phi < 180 - t.positive_phi_margin) {
    flag('positive_phi', `${site.label} has phi ${phiText} deg (left-handed), unusual for any residue `
      + 'but glycine; the native residue already sits there, so this is a property of the backbone.');
  }
  if (to === 'GLY' && site.native !== 'GLY') {
    flag('to_gly', `${site.label} becomes glycine: the side chain is removed entirely and the `
      + 'backbone, which was shaped around it, is not allowed to relax into the freedom glycine gives.');
  }
  for (const link of site.links) {
    if (link.type === 'disulfide') {
      if (!(sameAsNative && to === 'CYS')) {
        flag('disulfide', `${site.label} ${site.native} is disulfide-bonded to `
          + `${link.other.chain}-${link.other.number} (${link.distance} A); the swap breaks that `
          + 'bond and leaves its partner with a free thiol.');
      }
      break;
    }
  }
  const covalent = site.links.filter((l) => l.type === 'covalent');
  if (covalent.length && !sameAsNative) {
    const l = covalent[0];
    flag('covalent_link', `${site.label} ${l.atom} is covalently bonded to ${l.other.name} `
      + `${l.other.chain}-${l.other.number} ${l.other.atom} (${l.distance} A), a modification this `
      + 'swap removes.');
  }
  const metals = site.links.filter((l) => l.type === 'metal');
  if (metals.length && !sameAsNative) {
    const l = metals[0];
    flag('metal_site', `${site.label} ${l.atom} is ${l.distance} A from ${l.other.name} `
      + `${l.other.chain}-${l.other.number}; the swap changes or removes that coordination, and this `
      + 'model does not know whether the new residue can bind the metal.');
  }
  if (site.ligands.length && !sameAsNative) {
    flag('ligand_contact', `${site.label}'s side chain touches ${site.ligands.slice(0, 3).join(', ')}`
      + `${site.ligands.length > 3 ? ` and ${site.ligands.length - 3} more` : ''} (within `
      + `${t.ligand_contact} A); the swap changes those contacts and the model cannot say what that `
      + 'does to binding.');
  }
  if (site.modifiedNeighbours.length && !sameAsNative) {
    flag('modified_neighbour', `${site.label} sits against a modified residue `
      + `(${site.modifiedNeighbours.slice(0, 3).join(', ')}); the contact the swap changes is not one a `
      + 'standard-residue model describes well.');
  }
  if (worst > t.severe_overlap) {
    const top = clashes[0];
    flag('residual_overlap', `the best side chain found still overlaps ${top.other.name} `
      + `${top.other.chain}-${top.other.number} ${top.other.atom} by ${top.overlap} A (over `
      + `${t.severe_overlap} A): it does not fit this backbone without something moving.`);
  }
  if (site.absent.length && site.native !== to) {
    flag('incomplete_native', `the deposited ${site.native} at ${site.label} is missing `
      + `${site.absent.length} side-chain atom(s) (${site.absent.slice(0, 4).join(', ')}), so the `
      + 'contacts it makes, and the ones the swap loses, are under-counted.');
  }
  if (site.hydrogens.length) {
    flag('hydrogens_dropped', `${site.label}'s ${site.hydrogens.length} hydrogen atoms were dropped: `
      + 'this model places heavy atoms only.');
  }
  if (displaced.length) {
    flag('displaces_water', `the new side chain sits on ${displaced.length} crystallographic `
      + `water${displaced.length > 1 ? 's' : ''} (${displaced.slice(0, 4).join(', ')}); waters are `
      + 'not obstacles here, and whether they would move is not modelled.');
  }

  // Atoms: the backbone as it was, then the new side chain, in PDB order.
  const atoms = [];
  const s_ = site.atoms;
  const add = (name, element, x, y, z) => atoms.push({ name, element, x: round(x, 3),
    y: round(y, 3), z: round(z, 3) });
  add('N', 'N', bb.N[0], bb.N[1], bb.N[2]);
  add('CA', 'C', bb.CA[0], bb.CA[1], bb.CA[2]);
  add('C', 'C', bb.C[0], bb.C[1], bb.C[2]);
  if (bb.O) add('O', 'O', bb.O[0], bb.O[1], bb.O[2]);
  for (let k = c.firstSide; k < c.names.length; k++) {
    add(c.names[k], elementSymbol(c.elements[k]), W[3 * k], W[3 * k + 1], W[3 * k + 2]);
  }
  if (s_.OXT >= 0) add('OXT', 'O', s.x[s_.OXT], s.y[s_.OXT], s.z[s_.OXT]);

  const chiValues = best.chis.map((v) => round(v, 1));
  // A proline ring that cannot close puts CG on the line from CB to CD, so CA-CB-CG-CD is a torsion
  // of three collinear points: rounding noise, and a different noise in every maths library. No
  // number is better than a made-up one, and the same null on both sides.
  if (ring && ring.open > 0 && chiValues.length > 1) chiValues[1] = null;
  const score = round(finalDetail.overlap + (best.penalty || 0), 3);
  return {
    label: site.label,
    chain: site.chain,
    number: site.residue.seq,
    insertion: (site.residue.insCode || '').trim(),
    residueIndex: site.residueIndex,
    from: site.native,
    to,
    atoms,
    rotamer: { chi: chiValues, index: best.index, label: rotamerLabel(to, best.chis), refined },
    score,
    packing: round(finalDetail.packing, 3),
    clash_count: clashes.length,
    worst_overlap: worst,
    clashes: clashes.slice(0, t.limit),
    contacts,
    warnings,
    flags,
    native: {
      name: site.native, chi: site.nativeChi.map((v) => round(v, 1)), complete: !site.absent.length,
      missing_atoms: site.absent, phi: round(site.phi, 1), psi: round(site.psi, 1),
    },
    ring: ring ? { closes: ring.open === 0, strain: best.pucker ? round(best.pucker.strain, 1) : null,
      cb_to_cd: round(ring.cbToCd, 2) } : undefined,
    thresholds: echoThresholds(t, site.given),
    caveat: MODEL_CAVEAT,
  };
}

/**
 * Swap residue `residueIndex` for amino acid `to` (one or three letters) and
 * return the best side chain found on the fixed backbone.
 *
 * `options`: any threshold in `MUTATE_DEFAULTS`; `chi` (degrees, one per chi
 * angle) to build a specific rotamer instead of searching; `site` (from
 * `prepareSite`) to reuse a site read earlier.
 *
 * @returns {{label, chain, number, insertion, residueIndex, from, to,
 *   atoms: {name, element, x, y, z}[], rotamer: {chi: number[], index: number,
 *   label: string}, score: number, packing: number, clash_count: number,
 *   worst_overlap: number, clashes: {atom, other: {chain, number, insertion,
 *   name, atom}, distance, overlap}[], contacts: {lost, gained, kept, distance},
 *   warnings: string[], flags: string[], native, ring?, thresholds, caveat}}
 */
export function mutateResidue(structure, residueIndex, to, options = {}) {
  const target = aminoTarget(to);
  const site = options.site || prepareSite(structure, residueIndex, options);
  return solveSite(site, target, options);
}

/**
 * Every one of the 19 alternatives at one position, best first. Cheap: this is
 * what lets a person or an agent see which substitutions fit before asking for
 * a prediction. `score` is the clash penalty (0 is a clean fit; proline adds its
 * ring strain); ties break toward more packing contacts.
 *
 * @returns {{to, score, clash_count, worst_overlap, rotamer, packing, flags}[]}
 */
export function scanResidue(structure, residueIndex, options = {}) {
  const site = options.site || prepareSite(structure, residueIndex, options);
  const rows = [];
  for (const to of AMINO.names) {
    if (to === site.native) continue;
    const r = solveSite(site, to, options);
    rows.push({
      to, score: r.score, clash_count: r.clash_count, worst_overlap: r.worst_overlap,
      rotamer: r.rotamer, packing: r.packing, flags: r.flags,
    });
  }
  rows.sort((a, b) => a.score - b.score || a.packing - b.packing || (a.to < b.to ? -1 : 1));
  return rows;
}

/** `scanResidue` with the context an agent or a panel needs to read it. */
export function scanReport(structure, residueIndex, options = {}) {
  const site = options.site || prepareSite(structure, residueIndex, options);
  return {
    residue: { label: site.label, chain: site.chain, number: site.residue.seq,
      insertion: (site.residue.insCode || '').trim(), name: site.native, residueIndex,
      phi: round(site.phi, 1), psi: round(site.psi, 1), chi: site.nativeChi.map((v) => round(v, 1)) },
    alternatives: scanResidue(structure, residueIndex, { ...options, site }),
    thresholds: echoThresholds(site.thresholds, site.given),
    caveat: MODEL_CAVEAT,
  };
}

// ---------------------------------------------------------------------------
// Reading what somebody typed.

const RE_DASH = /^([A-Za-z0-9]+)-(-?\d+)([A-Za-z]?)-(\S{1,5})$/;
const RE_KEY = /^([A-Za-z0-9]+)-(-?\d+)([A-Za-z]?)$/;
const RE_NOTATION = /^(?:([A-Za-z0-9]+):)?([A-Za-z]{1,3})(-?\d+)(\S*)$/;

function wildTypeToken(text, where) {
  const up = text.toUpperCase();
  if (up.length === 1 && AMINO.oneToThree[up]) return AMINO.oneToThree[up];
  if (up.length === 3 && AMINO.threeToOne[up]) return up;
  const why = NOT_STANDARD[up];
  throw new MutateError(`${where}: '${text}' is not one of the 20 standard amino acids${why
    ? ` (it is ${why})` : ''}`, 'not_standard');
}

/** Split "AW" or "W" or "TRP" or "ATRP" after a residue number into [insertion, target]. */
function splitInsertion(rest, text) {
  if (!rest) throw new MutateError(`'${text}' names no target amino acid`, 'no_target');
  if (rest.length === 1 || rest.length === 3 || /^[*-]$/.test(rest)) return ['', rest];
  if (rest.length === 2 || rest.length === 4) {
    if (!/^[A-Za-z]/.test(rest)) {
      throw new MutateError(`cannot read '${text}': expected a target amino acid after the number`,
        'unreadable');
    }
    return [rest[0], rest.slice(1)];
  }
  throw new MutateError(`cannot read '${text}': expected a one- or three-letter target amino acid `
    + 'after the residue number', 'unreadable');
}

function splitList(raw) {
  return raw.split(/[\s,;]+/).map((x) => x.trim()).filter(Boolean);
}

function readOne(token) {
  let m = RE_DASH.exec(token);
  if (m) return { chain: m[1], number: parseInt(m[2], 10), insertion: m[3].toUpperCase(),
    wild: null, to: m[4], text: token };
  m = RE_NOTATION.exec(token);
  if (m) {
    const [insertion, to] = splitInsertion(m[4], token);
    return { chain: m[1] || null, number: parseInt(m[3], 10), insertion: insertion.toUpperCase(),
      wild: m[2], to, text: token };
  }
  throw new MutateError(`cannot read '${token}' as a mutation: use A-45-TRP, A:L45W, A:Leu45Trp, `
    + 'or L45W when the structure has one protein chain', 'unreadable');
}

function entriesOf(raw) {
  const out = [];
  const push = (item) => {
    if (typeof item === 'string') {
      for (const token of splitList(item)) out.push(readOne(token));
    } else if (item && typeof item === 'object' && !Array.isArray(item)) {
      for (const [key, value] of Object.entries(item)) {
        const m = RE_KEY.exec(key.trim());
        if (!m) {
          throw new MutateError(`cannot read the key '${key}': write it as <chain>-<number>, `
            + "for example 'A-45'", 'unreadable');
        }
        out.push({ chain: m[1], number: parseInt(m[2], 10), insertion: m[3].toUpperCase(),
          wild: null, to: String(value), text: `${key}: ${value}` });
      }
    } else if (Array.isArray(item)) {
      for (const sub of item) push(sub);
    } else {
      throw new MutateError(`cannot read a mutation from ${JSON.stringify(item)}`, 'unreadable');
    }
  };
  push(raw);
  return out;
}

/** Protein chain ids, once each, in file order. */
function proteinChainIds(s) {
  const seen = [];
  for (const res of s.residues) {
    if (res.kind !== Kind.PROTEIN) continue;
    const id = s.chains[res.chainIndex].id;
    if (!seen.includes(id)) seen.push(id);
  }
  return seen;
}

/**
 * Read mutations typed by a person or an agent and check them against a
 * structure. Accepts `{"A-45": "TRP"}`, `"A-45-TRP"`, `"A:L45W"`, `"A:Leu45Trp"`
 * and `"L45W"` (no chain: only when the structure has exactly one protein
 * chain), a list of any of these, or a comma/space-separated string of them.
 * The target is one letter or three, any case, one of the canonical 20.
 *
 * Refuses, by name, in an Error (`MutateError`, with a `.code`): a target that
 * is not one of the 20 (HID, HIE, HIP, MSE...), a stop or a deletion or `X`; the
 * wild-type residue as the target; a stated wild type that is not what the
 * structure has there; a residue that is not found or not a protein residue;
 * one position named twice; no chain given with more than one protein chain.
 *
 * @param {*} raw
 * @param {Structure} structure
 * @param {{defaultChain?: string}} options
 * @returns {{chain, number, insertion, residueIndex, from, to, label, name,
 *   fromOne, toOne}[]}
 */
export function parseMutations(raw, structure, options = {}) {
  const s = structure;
  const entries = entriesOf(raw);
  if (!entries.length) throw new MutateError('no mutation was given', 'empty');
  const chainIds = proteinChainIds(s);
  const out = [];
  const seen = new Map();
  for (const entry of entries) {
    let chainId = entry.chain;
    if (chainId === null) {
      chainId = options.defaultChain || null;
    }
    if (chainId === null) {
      if (chainIds.length === 0) {
        throw new MutateError(`'${entry.text}': this structure has no protein chain`, 'no_chain');
      }
      if (chainIds.length > 1) {
        throw new MutateError(`'${entry.text}' gives no chain and this structure has more than one `
          + `protein chain (${chainIds.join(', ')}): name the chain, for example `
          + `${chainIds[0]}-${entry.number}${entry.insertion}-${entry.to.toUpperCase()}`,
        'ambiguous_chain');
      }
      chainId = chainIds[0];
    }
    const to = aminoTarget(entry.to);
    const wild = entry.wild === null ? null : wildTypeToken(entry.wild, entry.text);

    let found = null;
    let other = null;
    for (let r = 0; r < s.residues.length; r++) {
      const res = s.residues[r];
      if (s.chains[res.chainIndex].id !== chainId || res.seq !== entry.number
        || (res.insCode || '').trim().toUpperCase() !== entry.insertion) continue;
      if (res.kind === Kind.PROTEIN) { found = { res, index: r }; break; }
      if (!other) other = res;
    }
    const where = `${chainId}-${entry.number}${entry.insertion}`;
    if (!found) {
      if (other) {
        throw new MutateError(`${where} is ${other.name}, which is not a protein residue `
          + `(${['unknown', 'protein', 'nucleic acid', 'water', 'ion', 'ligand'][other.kind]})`,
        'not_protein');
      }
      if (!s.chains.some((c) => c.id === chainId)) {
        throw new MutateError(`residue ${where} not found: this structure has no chain ${chainId} `
          + `(chains: ${[...new Set(s.chains.map((c) => c.id))].join(', ')})`, 'not_found');
      }
      const numbers = s.residues.filter((r) => s.chains[r.chainIndex].id === chainId
        && r.kind === Kind.PROTEIN).map((r) => r.seq);
      throw new MutateError(`residue ${where} not found in chain ${chainId}`
        + `${numbers.length ? ` (protein residues ${Math.min(...numbers)}-${Math.max(...numbers)})` : ''}`,
      'not_found');
    }
    const from = found.res.name.toUpperCase();
    if (!AMINO.threeToOne[from]) {
      const why = NOT_STANDARD[from] || (MODIFIED.has(from) ? 'a modified residue' : null);
      throw new MutateError(`${where} is ${from}${why ? `, ${why}` : ''}, which is not one of the 20 `
        + 'standard amino acids: point mutation is only built for the standard residues',
      'not_standard');
    }
    if (wild && wild !== from) {
      throw new MutateError(`${where} is ${from} in this structure, not ${wild}: numbering?`,
        'wild_type_mismatch');
    }
    if (to === from) {
      throw new MutateError(`${where} is ${from} in this structure and you asked for ${to}: that is `
        + 'already the wild-type residue, so there is nothing to change', 'same_residue');
    }
    if (seen.has(found.index)) {
      throw new MutateError(`${where} is named twice (${seen.get(found.index)} and `
        + `${entry.text}): one position takes one change`, 'duplicate');
    }
    seen.set(found.index, entry.text);
    out.push({
      chain: chainId, number: entry.number, insertion: entry.insertion,
      residueIndex: found.index, from, to, label: where,
      name: `${AMINO.threeToOne[from]}${entry.number}${entry.insertion}${AMINO.threeToOne[to]}`,
      fromOne: AMINO.threeToOne[from], toOne: AMINO.threeToOne[to],
    });
  }
  return out;
}

// ---------------------------------------------------------------------------
// A new structure.

function rebuild(source, changes, name) {
  const builder = new StructureBuilder(name);
  const byIndex = new Map(changes.map((c) => [c.residueIndex, c]));
  let nextSerial = 0;
  for (let i = 0; i < source.atomCount; i++) if (source.serial[i] > nextSerial) nextSerial = source.serial[i];
  const added = [];
  for (let r = 0; r < source.residues.length; r++) {
    const res = source.residues[r];
    const chain = source.chains[res.chainIndex];
    const change = byIndex.get(r);
    if (!change) {
      for (let i = res.start; i <= res.end; i++) {
        builder.addAtom({
          serial: source.serial[i], name: source.atomName[i], altLoc: source.altLoc[i],
          resName: res.name, chainId: res.chainId || chain.id, resSeq: res.seq,
          insCode: res.insCode, x: source.x[i], y: source.y[i], z: source.z[i],
          occupancy: source.occupancy[i], bFactor: source.bFactor[i],
          element: elementSymbol(source.element[i]), hetero: res.hetero, entityId: res.entityId,
        });
      }
      continue;
    }
    // The residue being swapped: the backbone keeps its serials, B-factors and
    // occupancies; new atoms take the mean B of the backbone they sit on.
    const keep = new Map();
    let b = 0, nb = 0;
    for (let i = res.start; i <= res.end; i++) {
      const nm = source.atomName[i];
      if (nm === 'N' || nm === 'CA' || nm === 'C' || nm === 'O' || nm === 'OXT') {
        keep.set(nm, i); b += source.bFactor[i]; nb++;
      }
    }
    const meanB = nb ? b / nb : 0;
    for (const atom of change.atoms) {
      const old = keep.get(atom.name);
      if (old !== undefined) {
        builder.addAtom({
          serial: source.serial[old], name: atom.name, altLoc: source.altLoc[old],
          resName: change.to, chainId: res.chainId || chain.id, resSeq: res.seq,
          insCode: res.insCode, x: atom.x, y: atom.y, z: atom.z,
          occupancy: source.occupancy[old], bFactor: source.bFactor[old], element: atom.element,
          hetero: res.hetero, entityId: res.entityId,
        });
      } else {
        const serial = ++nextSerial;
        added.push(serial);
        builder.addAtom({
          serial, name: atom.name, altLoc: '', resName: change.to, chainId: res.chainId || chain.id,
          resSeq: res.seq, insCode: res.insCode, x: atom.x, y: atom.y, z: atom.z, occupancy: 1,
          bFactor: meanB, element: atom.element, hetero: res.hetero, entityId: res.entityId,
        });
      }
    }
  }
  for (const [a, b] of source.explicitBonds || []) {
    const sa = source.serial[a], sb = source.serial[b];
    builder.addBond(sa, sb);
  }
  const out = builder.finish();
  out.title = source.title;
  out.format = source.format;
  out.modelCount = source.modelCount;
  if (source.cell) out.cell = { ...source.cell };
  if (source.hasSecondaryStructure) out.hasSecondaryStructure = true;
  for (let r = 0; r < out.residues.length; r++) {
    out.residues[r].ss = source.residues[r].ss;
    out.residues[r].entityIndex = source.residues[r].entityIndex;
  }
  for (let k = 0; k < out.chains.length; k++) {
    if (source.chains[k]) out.chains[k].entityIndex = source.chains[k].entityIndex;
  }
  out.entities = source.entities.map((e) => ({ ...e, chains: e.chains.slice(), atoms: 0 }));
  for (const res of out.residues) {
    const entity = out.entities[res.entityIndex];
    if (entity) entity.atoms += res.end - res.start + 1;
  }
  return out;
}

/**
 * Apply point mutations and return a NEW structure; the input is not touched.
 *
 * `changes` is the output of `parseMutations` (or anything `parseMutations`
 * reads, which is then parsed). Changes are applied one after another, in the
 * order given, each placed against the structure the earlier ones produced, so
 * two neighbouring swaps see each other's side chains; they are not optimised
 * together.
 *
 * @returns {{structure: Structure, results: object[], mapping: {
 *   atomOldToNew: Int32Array, atomNewToOld: Int32Array, changed: {residueIndex,
 *   label, from, to, removed: number[], added: number[]}[]}, caveat: string}}
 */
export function mutateStructure(structure, changes, options = {}) {
  const ready = Array.isArray(changes) && changes.length
    && changes.every((c) => c && typeof c === 'object' && Number.isInteger(c.residueIndex)
      && typeof c.to === 'string');
  const list = (ready ? changes : parseMutations(changes, structure, options))
    .map((c) => ({ ...c, to: aminoTarget(c.to) }));
  const seen = new Set();
  for (const change of list) {
    if (seen.has(change.residueIndex)) {
      throw new MutateError(`${change.label || `residue ${change.residueIndex}`} is named twice: one `
        + 'position takes one change', 'duplicate');
    }
    seen.add(change.residueIndex);
  }
  let current = structure;
  const results = [];
  for (const change of list) {
    const result = mutateResidue(current, change.residueIndex, change.to, options);
    results.push(result);
    current = rebuild(current, [{ residueIndex: change.residueIndex, to: change.to, atoms: result.atoms }],
      current.name);
  }
  // A change that arrived with no `name` (a hand-made one) is named from the structure: `PHE45TRP`.
  const nameOf = (c) => {
    if (c.name) return c.name;
    const res = structure.residues[c.residueIndex];
    return `${c.from || res.name}${c.number === undefined || c.number === null ? res.seq : c.number}${c.to}`;
  };
  current.name = options.name || `${structure.name}_${list.map(nameOf).join('_')}`;
  current.mutations = list.map((c, k) => ({ ...c, rotamer: results[k].rotamer, score: results[k].score,
    clash_count: results[k].clash_count }));
  current.parentId = structure.id;

  // Where every atom went: unchanged residues atom for atom, changed ones by name.
  const atomOldToNew = new Int32Array(structure.atomCount).fill(-1);
  const atomNewToOld = new Int32Array(current.atomCount).fill(-1);
  const changed = [];
  const byIndex = new Map(list.map((c) => [c.residueIndex, c]));
  for (let r = 0; r < structure.residues.length; r++) {
    const a = structure.residues[r], b = current.residues[r];
    const change = byIndex.get(r);
    if (!change) {
      for (let k = 0; k <= a.end - a.start; k++) {
        atomOldToNew[a.start + k] = b.start + k;
        atomNewToOld[b.start + k] = a.start + k;
      }
      continue;
    }
    const oldByName = new Map();
    for (let i = a.start; i <= a.end; i++) oldByName.set(structure.atomName[i], i);
    const added = [];
    const kept = new Set();
    for (let j = b.start; j <= b.end; j++) {
      const old = oldByName.get(current.atomName[j]);
      if (old !== undefined && !kept.has(old)) {
        atomOldToNew[old] = j; atomNewToOld[j] = old; kept.add(old);
      } else added.push(j);
    }
    const removed = [];
    for (let i = a.start; i <= a.end; i++) if (!kept.has(i)) removed.push(i);
    changed.push({ residueIndex: r, label: change.label || labelOf(structure, a), from: a.name,
      to: change.to, removed, added });
  }
  return { structure: current, results, mapping: { atomOldToNew, atomNewToOld, changed },
    caveat: MODEL_CAVEAT };
}

/** One-letter sequence of the protein residues of a chain (by id), or of the only one. */
export function sequenceOf(structure, chain) {
  const s = structure;
  const ids = proteinChainIds(s);
  let id = chain;
  if (id && typeof id === 'object') id = id.id;
  if (id === undefined || id === null) {
    if (ids.length !== 1) {
      throw new MutateError(`this structure has ${ids.length} protein chains (${ids.join(', ')}): `
        + 'name one', 'ambiguous_chain');
    }
    id = ids[0];
  }
  let out = '';
  for (const res of s.residues) {
    if (res.kind !== Kind.PROTEIN || s.chains[res.chainIndex].id !== id) continue;
    out += AMINO.threeToOne[res.name.toUpperCase()] || 'X';
  }
  return out;
}

/** Chi angles of a deposited residue, in degrees (what the library is measured against). */
export function measureChi(structure, residueIndex) {
  const res = structure.residues[residueIndex];
  const out = [];
  for (const quad of CHI_ATOMS[res.name.toUpperCase()] || []) {
    const idx = quad.map((nm) => atomIn(structure, res, nm));
    if (idx.some((v) => v < 0)) break;
    out.push(dihedral(structure, idx[0], idx[1], idx[2], idx[3]));
  }
  return out;
}

/** Chi comparison that knows which angles repeat (a phenyl ring flipped is the same ring). */
export function chiDifference(name, k, a, b) {
  const repeat = (CHI_REPEATS[name] || {})[k + 1] || 360;
  return chiGap(a, b, repeat);
}

export { CHI_SETS, CB_GEOMETRY, SIDE as SIDE_CHAINS, PRO as PROLINE };
