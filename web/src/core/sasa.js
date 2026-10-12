// Solvent accessible surface area, Shrake & Rupley (1973).
//
// There is already a buried-area routine in landscape.js, but it answers a
// different question: how much of atom i is hidden by *the other component*.
// What the unfolding landscape needs is the absolute area of a chosen subset of
// atoms, split into apolar and polar, evaluated for several hundred different
// subsets of the same structure. So:
//
//   - The neighbour lists are built once. Coordinates never move here -- only
//     which atoms are present changes -- so the list of atoms that could
//     possibly occlude atom i is a property of the structure, computed once and
//     reused for every subset. This is what makes a few hundred evaluations
//     cheap enough to do while somebody waits.
//
//   - Areas come back split apolar/polar, because the two have opposite signs
//     in every surface-area energy function: burying carbon pays for folding,
//     burying nitrogen and oxygen costs.
//
// Hydrogens are ignored throughout. Deposited structures mostly do not have
// them, models mostly do, and a surface that changes depending on which you
// loaded is not a surface.

import { VDW_RADII, ELEMENT_H } from './elements.js';
import { SpatialGrid } from './grid.js';
import { spherePoints } from './landscape.js';

export const PROBE = 1.4;

// 92 points on the sphere is the sampling Shrake & Rupley used and it is still
// the usual choice: the error on an individual atom is a few percent, and what
// this module is asked for is always a sum over dozens of atoms, where those
// errors cancel rather than accumulate.
const SPHERE_POINTS = 92;

// Apolar by element index: carbon, sulfur, selenium. Everything else that
// reaches a protein surface -- N, O, P -- is polar. The split is the one the
// energy function needs and nothing finer: per-atom-type surface tensions exist
// but they are fitted alongside the rest of a force field, and borrowing one
// number out of such a set is worse than using neither.
const APOLAR_ELEMENTS = new Set([6, 16, 34]);

/**
 * Areas of atom subsets of one fixed set of coordinates.
 *
 * Construct once per structure, then call `area(mask)` for as many subsets as
 * you like. A subset is a Uint8Array over all atoms: an atom with a zero
 * neither gets an area nor occludes anybody, which is exactly what "this piece
 * of the chain is not folded" has to mean.
 */
export class SasaCalculator {
  /**
   * @param {Float32Array|Float64Array} x
   * @param {Float32Array|Float64Array} y
   * @param {Float32Array|Float64Array} z
   * @param {Uint8Array} element element index per atom
   * @param {{probe?: number, points?: number}} options
   */
  constructor(x, y, z, element, options = {}) {
    this.x = x; this.y = y; this.z = z;
    this.probe = options.probe === undefined ? PROBE : options.probe;
    this.count = x.length;

    const sphere = spherePoints(options.points || SPHERE_POINTS);
    this.sphere = sphere;
    this.samples = sphere.length / 3;

    // Radius already inflated by the probe, so the inner loop compares a point
    // on one expanded sphere against another expanded sphere directly.
    this.radius = new Float64Array(this.count);
    this.apolar = new Uint8Array(this.count);
    this.heavy = new Uint8Array(this.count);
    let maxRadius = 0;
    for (let i = 0; i < this.count; i++) {
      if (element[i] === ELEMENT_H) continue;
      this.heavy[i] = 1;
      this.radius[i] = (VDW_RADII[element[i]] || 1.7) + this.probe;
      this.apolar[i] = APOLAR_ELEMENTS.has(element[i]) ? 1 : 0;
      if (this.radius[i] > maxRadius) maxRadius = this.radius[i];
    }

    // Per-atom area at full exposure: the sphere it would have alone.
    this.full = new Float64Array(this.count);
    for (let i = 0; i < this.count; i++) {
      this.full[i] = 4 * Math.PI * this.radius[i] * this.radius[i];
    }

    this.#buildNeighbours(maxRadius);
  }

  /**
   * For each heavy atom, every other heavy atom whose expanded sphere it
   * overlaps -- flattened into one Int32Array with a start index per atom,
   * because a few thousand small arrays is a few thousand allocations and this
   * list is walked several hundred thousand times.
   */
  #buildNeighbours(maxRadius) {
    const { x, y, z, count } = this;
    const indices = [];
    for (let i = 0; i < count; i++) if (this.heavy[i]) indices.push(i);
    const grid = new SpatialGrid(x, y, z, Int32Array.from(indices), Math.max(3.2, maxRadius));
    const reach = 2 * maxRadius;

    const lists = new Array(count);
    let total = 0;
    for (const i of indices) {
      const ri = this.radius[i];
      const found = [];
      grid.near(x[i], y[i], z[i], reach, (j) => {
        if (j === i || !this.heavy[j]) return;
        const dx = x[i] - x[j], dy = y[i] - y[j], dz = z[i] - z[j];
        const limit = ri + this.radius[j];
        if (dx * dx + dy * dy + dz * dz < limit * limit) found.push(j);
      });
      lists[i] = found;
      total += found.length;
    }

    this.neighbourStart = new Int32Array(count + 1);
    this.neighbours = new Int32Array(total);
    let cursor = 0;
    for (let i = 0; i < count; i++) {
      this.neighbourStart[i] = cursor;
      if (lists[i]) {
        for (const j of lists[i]) this.neighbours[cursor++] = j;
      }
    }
    this.neighbourStart[count] = cursor;
  }

  /** Every heavy atom, as a subset. */
  allAtoms() {
    return Uint8Array.from(this.heavy);
  }

  /**
   * Area of one subset.
   *
   * @param {Uint8Array} mask 1 for atoms that are present
   * @param {Float64Array} [perAtom] filled with each atom's area when given
   * @returns {{apolar: number, polar: number, total: number}} in square Angstrom
   */
  area(mask, perAtom = null) {
    const { x, y, z, radius, sphere, samples, neighbours, neighbourStart } = this;
    let apolar = 0;
    let polar = 0;
    if (perAtom) perAtom.fill(0);

    for (let i = 0; i < this.count; i++) {
      if (!this.heavy[i] || !mask[i]) continue;
      const ri = radius[i];
      const cx = x[i], cy = y[i], cz = z[i];
      const from = neighbourStart[i], to = neighbourStart[i + 1];

      let exposed = 0;
      for (let s = 0; s < samples; s++) {
        const px = cx + sphere[s * 3] * ri;
        const py = cy + sphere[s * 3 + 1] * ri;
        const pz = cz + sphere[s * 3 + 2] * ri;
        let buried = false;
        for (let n = from; n < to; n++) {
          const j = neighbours[n];
          if (!mask[j]) continue;
          const dx = px - x[j], dy = py - y[j], dz = pz - z[j];
          const rj = radius[j];
          if (dx * dx + dy * dy + dz * dz < rj * rj) { buried = true; break; }
        }
        if (!buried) exposed++;
      }

      const value = this.full[i] * (exposed / samples);
      if (perAtom) perAtom[i] = value;
      if (this.apolar[i]) apolar += value;
      else polar += value;
    }
    return { apolar, polar, total: apolar + polar };
  }
}
