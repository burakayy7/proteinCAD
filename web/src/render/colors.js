// Colour schemes.
//
// Every scheme produces one Float32Array of RGB triples per structure, in
// linear space (that is what three.js vertex colours expect). The geometry
// builders just index into it, so adding a scheme never touches the builders.

import { ELEMENT_COLORS } from '../core/elements.js';
import { Kind, SS } from '../core/structure.js';

export const CHAIN_PALETTE = [
  0x4f9dff, 0xff7a5c, 0x5fd68a, 0xffd166, 0xc792ea, 0x4dd0e1,
  0xf78fb3, 0xa3d977, 0xffa94d, 0x8fa3ff, 0x7fdbca, 0xe0b0ff,
  0xd4a373, 0x9be9a8, 0xff9ff3, 0xb0bec5,
];

export const STRUCTURE_PALETTE = [
  0x6fb3ff, 0xff8f6b, 0x74e0a3, 0xffd97d, 0xcf9cf5, 0x5fd9e8,
];

const SS_COLORS = {
  [SS.HELIX]: 0xf26d6d,
  [SS.SHEET]: 0xf2c14e,
  [SS.COIL]: 0x8b98a9,
  [SS.TURN]: 0x7fd1b9,
};

const KIND_COLORS = {
  [Kind.PROTEIN]: 0x8fa8c8,
  [Kind.NUCLEIC]: 0xd9a066,
  [Kind.WATER]: 0x5b7ea8,
  [Kind.ION]: 0xc792ea,
  [Kind.LIGAND]: 0x7fd1b9,
  [Kind.UNKNOWN]: 0x9aa5b1,
};

// Kyte-Doolittle hydropathy, mapped to a blue (polar) -> gold (greasy) ramp.
const HYDROPATHY = {
  ILE: 4.5, VAL: 4.2, LEU: 3.8, PHE: 2.8, CYS: 2.5, MET: 1.9, ALA: 1.8, GLY: -0.4,
  THR: -0.7, SER: -0.8, TRP: -0.9, TYR: -1.3, PRO: -1.6, HIS: -3.2, GLU: -3.5,
  GLN: -3.5, ASP: -3.5, ASN: -3.5, LYS: -3.9, ARG: -4.5,
};

export const RESIDUE_PALETTE = {
  ALA: 0x8cd17d, ARG: 0x4f9dff, ASN: 0x5fd68a, ASP: 0xff6b6b, CYS: 0xffd166,
  GLN: 0x5fd68a, GLU: 0xff6b6b, GLY: 0xd8d8d8, HIS: 0x7fb3ff, ILE: 0x8cd17d,
  LEU: 0x8cd17d, LYS: 0x4f9dff, MET: 0xffd166, PHE: 0xc792ea, PRO: 0xffa94d,
  SER: 0x7fdbca, THR: 0x7fdbca, TRP: 0xc792ea, TYR: 0xc792ea, VAL: 0x8cd17d,
};

export const COLOR_SCHEMES = [
  { id: 'chain', label: 'Chain' },
  { id: 'entity', label: 'Protein / component' },
  { id: 'structure', label: 'Structure' },
  { id: 'ss', label: 'Secondary structure' },
  { id: 'element', label: 'Element' },
  { id: 'residue', label: 'Residue type' },
  { id: 'hydrophobicity', label: 'Hydrophobicity' },
  { id: 'bfactor', label: 'B-factor / pLDDT' },
  { id: 'opening', label: 'Unfolding energy', needs: 'opening' },
  { id: 'domains', label: 'Rigid domains', needs: 'morph' },
  { id: 'displacement', label: 'Distance moved', needs: 'morph' },
  { id: 'kind', label: 'Molecule type' },
  { id: 'uniform', label: 'Single colour' },
];

/**
 * Blue (opens only when the whole protein does) -> gold -> red (opens on its
 * own, cheaply). Deliberately not the B-factor ramp: a B-factor map and a
 * stability map invite being read as the same statement about floppiness, and
 * they are not -- one is how well the density was modelled and the other is a
 * free energy.
 */
function openingColor(t) {
  const clamped = Math.min(1, Math.max(0, t));
  return clamped < 0.5
    ? lerpHex(0xd43d3d, 0xf7c744, clamped * 2)
    : lerpHex(0xf7c744, 0x2f6fd0, (clamped - 0.5) * 2);
}

/**
 * A predicted shift: pale for nothing, through gold and orange to red at the top
 * of the scale. One sequential ramp, and not the B-factor or the unfolding one --
 * three maps that can be on screen together should not share a palette.
 */
export const SHIFT_STOPS = [0xaebdca, 0xffe08a, 0xff8a3d, 0xd0213f];

export function shiftColor(t) {
  const clamped = Math.min(1, Math.max(0, Number.isFinite(t) ? t : 0));
  const scaled = clamped * (SHIFT_STOPS.length - 1);
  const k = Math.min(SHIFT_STOPS.length - 2, Math.floor(scaled));
  return lerpHex(SHIFT_STOPS[k], SHIFT_STOPS[k + 1], scaled - k);
}

/**
 * The rigid parts of a conformational shift: one colour per domain, the
 * reference first.
 *
 * The reference domain is the part that holds still, so it gets the calm blue
 * and the parts that move get the warm colours -- which is the picture, before
 * any number is read: one lobe swings, the rest does not. Index 0 is always the
 * reference, whichever id it has, so "the blue one is the core" stays true for a
 * decomposition whose largest domain is not numbered 1.
 */
export const DOMAIN_PALETTE = [
  0x4f9dff, 0xff8f3a, 0x5fd68a, 0xc792ea, 0xffd166, 0xf78fb3, 0x7fdbca,
];

/** Linker, hinge residues, anything in no domain at all. */
export const LINKER_COLOR = 0x6b7280;

/**
 * How far each residue travels between the two states: pale for still, through
 * teal and blue to violet at the top of the scale.
 *
 * A fourth sequential ramp, and deliberately none of the other three. A
 * B-factor map, an unfolding map, a predicted shift and a measured displacement
 * are four different statements, and two of them can be on screen at the same
 * time; sharing a palette would invite reading one as the other.
 */
export const DISPLACEMENT_STOPS = [0xe3e9f0, 0x7fdbca, 0x4f9dff, 0xc792ea];

/**
 * The top of the displacement scale, in Angstroms, and it does not move.
 *
 * Absolute, like the predicted-shift scale and for the same reason: stretched
 * to its own maximum, a pair whose largest motion is 1.5 A of crystallographic
 * noise is painted exactly as hot as adenylate kinase's lid at 26 A, and the
 * colour then says nothing except "this is the biggest number in this file".
 * Fifteen Angstroms is a domain motion; anything past it saturates and the
 * panel prints the real figure beside the ramp.
 */
export const DISPLACEMENT_TOP = 15;

export function domainColor(id, reference = 1) {
  if (!id) return LINKER_COLOR;
  if (id === reference) return DOMAIN_PALETTE[0];
  // Keep slot 0 for the reference: the moving domains take the rest in order.
  const rank = id > reference ? id - 1 : id;
  return DOMAIN_PALETTE[1 + ((rank - 1) % (DOMAIN_PALETTE.length - 1))];
}

export function displacementColor(t) {
  const clamped = Math.min(1, Math.max(0, Number.isFinite(t) ? t : 0));
  const scaled = clamped * (DISPLACEMENT_STOPS.length - 1);
  const k = Math.min(DISPLACEMENT_STOPS.length - 2, Math.floor(scaled));
  return lerpHex(DISPLACEMENT_STOPS[k], DISPLACEMENT_STOPS[k + 1], scaled - k);
}

/**
 * What the two morph schemes read, per structure.
 *
 * `opening` and `shift` are handed their values through `ctx`, because the view
 * that owns the structure also owns those numbers. A conformational shift
 * belongs to neither structure on its own -- it is a statement about a PAIR --
 * so there is nowhere in a StructureView for it to live, and the panel that
 * builds it (ui/motion.js) is not allowed to reach into the renderer. So it is
 * registered here, against the structure being painted, and the scheme looks it
 * up. A WeakMap, so closing a structure forgets its colouring with it.
 *
 *   setMorphColoring(structure, {
 *     domain,        // Int16Array per residue index: 0 linker, else a domain id
 *     reference,     // the id of the domain that holds still
 *     displacement,  // Float32Array per residue index, in A; NaN = not paired
 *     top,           // the top of the displacement scale
 *   })
 *
 * `ctx.morphColoring` wins where it is given, so a test -- or a view that one
 * day carries its own -- can paint without touching module state at all.
 */
const MORPH_COLORING = new WeakMap();

export function setMorphColoring(structure, coloring) {
  if (!structure) return null;
  if (!coloring) {
    MORPH_COLORING.delete(structure);
    return null;
  }
  MORPH_COLORING.set(structure, coloring);
  return coloring;
}

export function morphColoring(structure) {
  return (structure && MORPH_COLORING.get(structure)) || null;
}

/** Grey for a residue with no measurement -- a proline, or an unscored chain. */
const NO_VALUE = 0x6b7280;

/** sRGB hex -> linear RGB triple. */
export function hexToLinear(hex, out = [0, 0, 0]) {
  out[0] = srgbToLinear(((hex >> 16) & 255) / 255);
  out[1] = srgbToLinear(((hex >> 8) & 255) / 255);
  out[2] = srgbToLinear((hex & 255) / 255);
  return out;
}

export function srgbToLinear(c) {
  return c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
}

export function linearToSrgb(c) {
  return c <= 0.0031308 ? c * 12.92 : 1.055 * Math.pow(c, 1 / 2.4) - 0.055;
}

export function hexString(hex) {
  return `#${(hex & 0xffffff).toString(16).padStart(6, '0')}`;
}

export function chainColor(structure, chainIndex, structureIndex = 0) {
  return CHAIN_PALETTE[(chainIndex + structureIndex * 5) % CHAIN_PALETTE.length];
}

/**
 * Colour per distinct molecule rather than per copy of it: in an assembly the
 * 33 copies of one hook protein all read as the same colour.
 */
export function entityColor(entityIndex) {
  return CHAIN_PALETTE[entityIndex % CHAIN_PALETTE.length];
}

export function structureColor(structureIndex) {
  return STRUCTURE_PALETTE[structureIndex % STRUCTURE_PALETTE.length];
}

function lerpHex(a, b, t) {
  const ar = (a >> 16) & 255, ag = (a >> 8) & 255, ab = a & 255;
  const br = (b >> 16) & 255, bg = (b >> 8) & 255, bb = b & 255;
  const r = Math.round(ar + (br - ar) * t);
  const g = Math.round(ag + (bg - ag) * t);
  const bl = Math.round(ab + (bb - ab) * t);
  return (r << 16) | (g << 8) | bl;
}

/** Blue -> pale -> red ramp used for B-factors. */
function bFactorColor(t) {
  return t < 0.5 ? lerpHex(0x3b6ff2, 0xf0f0f0, t * 2) : lerpHex(0xf0f0f0, 0xe04b4b, (t - 0.5) * 2);
}

/** The AlphaFold pLDDT palette. */
function plddtColor(v) {
  if (v >= 90) return 0x0053d6;
  if (v >= 70) return 0x65cbf3;
  if (v >= 50) return 0xffdb13;
  return 0xff7d45;
}

/**
 * @param {Structure} structure
 * @param {string} scheme id from COLOR_SCHEMES
 * @param {{structureIndex?: number, uniformColor?: number, chainOverrides?: Map<number, number>}} ctx
 * @returns {Float32Array} 3 linear floats per atom
 */
export function computeAtomColors(structure, scheme, ctx = {}) {
  const n = structure.atomCount;
  const out = new Float32Array(n * 3);
  const rgb = [0, 0, 0];
  const structureIndex = ctx.structureIndex || 0;
  const overrides = ctx.chainOverrides;

  const write = (i, hex) => {
    hexToLinear(hex, rgb);
    out[i * 3] = rgb[0]; out[i * 3 + 1] = rgb[1]; out[i * 3 + 2] = rgb[2];
  };

  // Per-chain and per-residue schemes are resolved once per residue.
  switch (scheme) {
    case 'element': {
      for (let i = 0; i < n; i++) write(i, ELEMENT_COLORS[structure.element[i]]);
      break;
    }
    case 'bfactor': {
      const looksLikePlddt = isPlddt(structure);
      let lo = Infinity, hi = -Infinity;
      for (let i = 0; i < n; i++) {
        const v = structure.bFactor[i];
        if (v < lo) lo = v;
        if (v > hi) hi = v;
      }
      if (!Number.isFinite(lo) || hi <= lo) { lo = 0; hi = 1; }
      for (let i = 0; i < n; i++) {
        const v = structure.bFactor[i];
        write(i, looksLikePlddt ? plddtColor(v) : bFactorColor((v - lo) / (hi - lo)));
      }
      break;
    }
    case 'uniform': {
      const hex = ctx.uniformColor === undefined ? 0x9fb4cc : ctx.uniformColor;
      for (let i = 0; i < n; i++) write(i, hex);
      break;
    }
    case 'opening': {
      // `openingValues` is dG_open per residue index, as a Map, and it covers
      // only the chain that was scored. Everything else is grey rather than
      // being given the bottom of the scale: a chain that was not measured is
      // not a chain that opens easily.
      const values = ctx.openingValues;
      // A structure that has no landscape falls back to chain colours rather
      // than going uniformly grey. The scheme is a global setting, so loading a
      // second structure while looking at a landscape must not turn it into a
      // featureless lump.
      if (!values || !values.size) {
        out.set(computeAtomColors(structure, 'chain', ctx));
        break;
      }
      let lo = Infinity;
      let hi = -Infinity;
      for (const value of values.values()) {
        if (value === null || !Number.isFinite(value)) continue;
        if (value < lo) lo = value;
        if (value > hi) hi = value;
      }
      if (!Number.isFinite(lo) || hi <= lo) { lo = 0; hi = 1; }
      // Everything still folded keeps its own colour, so the landscape is
      // visible in full the moment it is computed. Everything that opens at or
      // below the cursor's height is held at the hot end instead, which is what
      // makes dragging the plot read as a front melting through the molecule
      // rather than as the whole palette sliding at once.
      const cut = ctx.openingThreshold;
      for (const res of structure.residues) {
        const value = values.get(res.index);
        let hex = NO_VALUE;
        if (value !== undefined && value !== null && Number.isFinite(value)) {
          hex = cut !== undefined && cut !== null && value <= cut
            ? openingColor(0)
            : openingColor((value - lo) / (hi - lo));
        }
        for (let i = res.start; i <= res.end; i++) write(i, hex);
      }
      break;
    }
    case 'shift': {
      // `shiftValues` is one number per residue index, in ångströms and already
      // capped at the top of the scale (what compareMutant in core/shift.js
      // returns), null where nothing was measured. Absolute, not stretched to the
      // largest value: a prediction whose biggest shift is sampling noise must not
      // be painted as hot as one that really moved. A structure with no values
      // keeps chain colours, as 'opening' does.
      const values = ctx.shiftValues;
      if (!values || !values.length) {
        out.set(computeAtomColors(structure, 'chain', ctx));
        break;
      }
      const top = ctx.shiftMax > 0 ? ctx.shiftMax : 3;
      for (const res of structure.residues) {
        const value = values[res.index];
        const hex = value === null || value === undefined || !Number.isFinite(value)
          ? NO_VALUE : shiftColor(value / top);
        for (let i = res.start; i <= res.end; i++) write(i, hex);
      }
      break;
    }
    case 'domains': {
      // One colour per rigid part, grey for the linker. The panel's domain list
      // carries the same swatches, so "the orange one turns 54.5 degrees" is
      // read off the structure rather than looked up.
      const coloring = ctx.morphColoring || morphColoring(structure);
      if (!coloring || !coloring.domain) {
        out.set(computeAtomColors(structure, 'chain', ctx));
        break;
      }
      const reference = coloring.reference || 0;
      for (const res of structure.residues) {
        const hex = domainColor(coloring.domain[res.index] || 0, reference);
        for (let i = res.start; i <= res.end; i++) write(i, hex);
      }
      break;
    }
    case 'displacement': {
      // Angstroms travelled between the two states, on the fixed scale above --
      // not stretched to this pair's own maximum. A residue that was never
      // paired is grey rather than given the bottom of the scale: not measured
      // is not the same as did not move.
      const coloring = ctx.morphColoring || morphColoring(structure);
      if (!coloring || !coloring.displacement) {
        out.set(computeAtomColors(structure, 'chain', ctx));
        break;
      }
      const top = coloring.top > 0 ? coloring.top : DISPLACEMENT_TOP;
      for (const res of structure.residues) {
        const value = coloring.displacement[res.index];
        const hex = Number.isFinite(value) ? displacementColor(value / top) : NO_VALUE;
        for (let i = res.start; i <= res.end; i++) write(i, hex);
      }
      break;
    }
    default: {
      for (const res of structure.residues) {
        let hex;
        switch (scheme) {
          case 'chain': {
            hex = (overrides && overrides.get(res.chainIndex)) ??
              chainColor(structure, res.chainIndex, structureIndex);
            break;
          }
          case 'entity': hex = entityColor(res.entityIndex || 0); break;
          case 'structure': hex = structureColor(structureIndex); break;
          case 'ss': hex = res.kind === Kind.PROTEIN ? (SS_COLORS[res.ss] ?? SS_COLORS[SS.COIL]) : KIND_COLORS[res.kind]; break;
          case 'residue': hex = RESIDUE_PALETTE[res.name] ?? KIND_COLORS[res.kind]; break;
          case 'hydrophobicity': {
            const h = HYDROPATHY[res.name];
            hex = h === undefined ? 0x9aa5b1 : lerpHex(0x4f9dff, 0xffb347, (h + 4.5) / 9);
            break;
          }
          case 'kind': hex = KIND_COLORS[res.kind] ?? KIND_COLORS[Kind.UNKNOWN]; break;
          default: hex = 0x9fb4cc;
        }
        for (let i = res.start; i <= res.end; i++) write(i, hex);
      }
    }
  }

  // Ligands and ions keep element colours in the polymer-oriented schemes: a
  // haem or a zinc ion is much easier to read that way.
  if (scheme === 'chain' || scheme === 'structure' || scheme === 'ss') {
    for (const res of structure.residues) {
      if (res.kind === Kind.LIGAND || res.kind === Kind.ION) {
        for (let i = res.start; i <= res.end; i++) write(i, ELEMENT_COLORS[structure.element[i]]);
      }
    }
  }
  return out;
}

/** pLDDT files store 0-100 confidence in the B-factor column. */
function isPlddt(structure) {
  if (structure.atomCount === 0) return false;
  let min = Infinity, max = -Infinity;
  const step = Math.max(1, Math.floor(structure.atomCount / 500));
  for (let i = 0; i < structure.atomCount; i += step) {
    const v = structure.bFactor[i];
    if (v < min) min = v;
    if (v > max) max = v;
  }
  return min >= 0 && max <= 100 && max > 40 && /alphafold|_af|plddt|model_/i.test(structure.name + ' ' + (structure.source || ''));
}

/** Colour used to tint the current selection. */
export const SELECTION_COLOR = 0xffd54a;
export const HOVER_COLOR = 0xffffff;
