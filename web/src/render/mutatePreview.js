// What a staged point mutation looks like in the scene, and what a predicted
// shift looks like on a structure.
//
// The preview is an overlay, not a structure in the document. Two small
// StructureViews -- the new residue with the residues within a few ångströms of
// it, and the deposited residue it replaces drawn faintly -- sit in the viewer's
// `helpers` group, the one the picking pass skips, so a click on them falls
// through to the original and nothing here is ever exported, listed in the tree
// or chosen as the structure the tools act on. The original is not touched:
// removing the preview is removing two groups.
//
// The overlay follows the original when it is moved. The original's pose is a
// transform about its own centre, and the overlay's centre is not the same
// (it holds a few residues, not the whole chain), so the pose is copied with the
// difference between the two centres carried through it; `matchPose` is that
// arithmetic and tools/check_mutate_ui.mjs measures that an atom of the overlay
// and the same atom of the original land on the same world point after a move.
//
// Clashes are the ones core/mutate.js reported, drawn where they are: a line
// between the two atoms and a small red ball between them, bigger for a deeper
// overlap. They are the model's, not the predictor's.

import * as THREE from 'three';
import { StructureView } from './structureView.js';
import { StructureBuilder, Kind } from '../core/structure.js';
import { ELEMENT_COLORS, ELEMENT_H, elementIndex, elementSymbol } from '../core/elements.js';
import { hexToLinear } from './colors.js';

/** Residues this close to the changed one are drawn with it. */
export const NEAR = 5;

const NEW_CARBON = 0x2fd6c4;      // the side chain that is being proposed
const NEIGHBOUR_CARBON = 0x8fa0b5;
const WAS_CARBON = 0xffb86b;      // the deposited side chain, faint
const WAS_OPACITY = 0.4;
const CLASH_COLOR = 0xff3b30;

/* --------------------------------------------------------------- the pieces */

/**
 * Residues, other than the changed ones and waters, with a heavy atom within
 * `radius` of a heavy atom of a changed one, in structure order.
 */
export function neighbours(structure, changed, radius = NEAR) {
  const centre = new Set(changed);
  const points = [];
  for (const r of centre) {
    const res = structure.residues[r];
    if (!res) continue;
    for (let i = res.start; i <= res.end; i++) {
      if (structure.element[i] !== ELEMENT_H) points.push(structure.x[i], structure.y[i], structure.z[i]);
    }
  }
  const limit = radius * radius;
  const out = [];
  for (let r = 0; r < structure.residues.length; r++) {
    if (centre.has(r)) continue;
    const res = structure.residues[r];
    if (res.kind === Kind.WATER) continue;
    let near = false;
    for (let i = res.start; i <= res.end && !near; i++) {
      if (structure.element[i] === ELEMENT_H) continue;
      const x = structure.x[i], y = structure.y[i], z = structure.z[i];
      for (let k = 0; k < points.length; k += 3) {
        const dx = x - points[k], dy = y - points[k + 1], dz = z - points[k + 2];
        if (dx * dx + dy * dy + dz * dz <= limit) { near = true; break; }
      }
    }
    if (near) out.push(r);
  }
  return out;
}

/**
 * A new Structure holding only the listed residues, at the coordinates they
 * had. `residueMap` takes a residue index of `structure` to the index in the
 * new one.
 */
export function extract(structure, indices, name = 'part') {
  const builder = new StructureBuilder(name);
  const sorted = [...new Set(indices)].sort((a, b) => a - b);
  const residueMap = new Map();
  sorted.forEach((index, k) => {
    const res = structure.residues[index];
    const chain = structure.chains[res.chainIndex];
    residueMap.set(index, k);
    for (let i = res.start; i <= res.end; i++) {
      builder.addAtom({
        serial: structure.serial[i], name: structure.atomName[i], altLoc: structure.altLoc[i],
        resName: res.name, chainId: res.chainId || (chain && chain.id), resSeq: res.seq,
        insCode: res.insCode, x: structure.x[i], y: structure.y[i], z: structure.z[i],
        occupancy: structure.occupancy[i], bFactor: structure.bFactor[i],
        element: elementSymbol(structure.element[i]), hetero: res.hetero, entityId: res.entityId,
      });
    }
  });
  return { structure: builder.finish(), residueMap };
}

/**
 * Make `to` sit where `from` sits, given that each pivots about its own origin.
 * With the two at rest this leaves `to` at its own origin; moved or turned, it
 * carries the difference between the origins through the same rotation, so an
 * atom keeps one world position whichever of the two is asked.
 */
export function matchPose(from, fromOrigin, to, toOrigin) {
  to.quaternion.copy(from.quaternion);
  to.scale.copy(from.scale);
  to.position.copy(toOrigin).sub(fromOrigin).multiply(from.scale)
    .applyQuaternion(from.quaternion).add(from.position);
}

/** Follow `source`'s whole-structure and per-chain transforms with `target`. */
export function follow(source, target) {
  matchPose(source.group, source.origin, target.group, target.origin);
  for (const [id, unit] of target.units) {
    const other = source.units.get(id);
    if (other) matchPose(other.group, other.origin, unit.group, unit.origin);
  }
  target.group.updateMatrixWorld(true);
}

const CARBON = elementIndex('C');

function colourBy(view, highlighted, carbonHighlight, carbonOther) {
  const s = view.structure;
  const out = new Float32Array(s.atomCount * 3);
  const rgb = [0, 0, 0];
  for (const res of s.residues) {
    const on = highlighted.has(res.index);
    for (let i = res.start; i <= res.end; i++) {
      let hex = ELEMENT_COLORS[s.element[i]];
      if (s.element[i] === CARBON) hex = on ? carbonHighlight : carbonOther;
      hexToLinear(hex, rgb);
      out[i * 3] = rgb[0]; out[i * 3 + 1] = rgb[1]; out[i * 3 + 2] = rgb[2];
    }
  }
  view.atomColors = out;
  view.applyColors();
}

function atomOf(structure, residueIndex, atomName) {
  const res = structure.residues[residueIndex];
  if (!res) return -1;
  for (let i = res.start; i <= res.end; i++) if (structure.atomName[i] === atomName) return i;
  return -1;
}

/** Where each clash is, as two points and how deep, from what mutateResidue said. */
export function clashPairs(structure, results) {
  const byKey = new Map();
  structure.residues.forEach((res, index) => {
    const chain = structure.chains[res.chainIndex];
    const key = `${chain ? chain.id : '?'}|${res.seq}|${String(res.insCode || '').trim()}`;
    if (!byKey.has(key)) byKey.set(key, []);
    byKey.get(key).push(index);
  });
  const pairs = [];
  for (const result of results || []) {
    for (const clash of result.clashes || []) {
      const mine = atomOf(structure, result.residueIndex, clash.atom);
      const who = clash.other || {};
      const key = `${who.chain}|${who.number}|${String(who.insertion || '').trim()}`;
      // By name first. The fallback is for a residue that was swapped itself (the
      // clash can be with the swapped residue's own backbone, and the name it
      // carries was read before the swap) or by an earlier one of several.
      let theirs = -1;
      const candidates = byKey.get(key) || [];
      for (const index of [...candidates.filter((i) => structure.residues[i].name === who.name),
        ...candidates.filter((i) => structure.residues[i].name !== who.name)]) {
        theirs = atomOf(structure, index, who.atom);
        if (theirs >= 0) break;
      }
      if (mine < 0 || theirs < 0) continue;
      pairs.push({
        residueIndex: result.residueIndex, atom: clash.atom, other: who,
        overlap: clash.overlap, distance: clash.distance,
        a: [structure.x[mine], structure.y[mine], structure.z[mine]],
        b: [structure.x[theirs], structure.y[theirs], structure.z[theirs]],
      });
    }
  }
  return pairs;
}

/* ------------------------------------------------------------- the overlay */

export class MutationPreview {
  constructor(app) {
    this.app = app;
    this.source = null;       // the view the substitutions were staged on
    this.now = null;          // the proposed residues and what is around them
    this.was = null;          // the deposited residues, faint
    this.markers = null;      // THREE.Group of the clashes, inside `now`
    this.clashes = [];
    const move = () => this.sync();
    app.on('transform', move);
    app.on('gizmo-move', move);
  }

  get active() { return this.now !== null; }

  /**
   * Draw the overlay for a mutated structure. `structure` is what
   * `mutateStructure` returned, `changed` the residue indices that were swapped
   * (the same indices in both structures), `results` its per-residue results.
   */
  show({ view, structure, changed, results = [], radius = NEAR }) {
    this.clear();
    const near = neighbours(structure, changed, radius);
    const proposed = extract(structure, [...changed, ...near], `${structure.name}-preview`);
    const deposited = extract(view.structure, changed, `${view.structure.name}-was`);

    this.source = view;
    this.now = this.#draw(proposed.structure);
    colourBy(this.now, new Set(changed.map((r) => proposed.residueMap.get(r))), NEW_CARBON,
      NEIGHBOUR_CARBON);

    this.was = this.#draw(deposited.structure);
    colourBy(this.was, new Set(deposited.structure.residues.map((r) => r.index)), WAS_CARBON,
      WAS_CARBON);
    const ghost = this.was.instanceMaterial;
    ghost.transparent = true;
    ghost.opacity = WAS_OPACITY;
    ghost.depthWrite = false;
    ghost.needsUpdate = true;

    this.clashes = clashPairs(structure, results);
    this.#drawClashes(structure, changed);
    this.sync();
    return { atoms: proposed.structure.atomCount, residues: proposed.structure.residues.length,
      clashes: this.clashes.length };
  }

  #draw(structure) {
    const view = new StructureView(structure, 0, 0);
    view.representation = 'sticks';
    view.build();
    view.group.name = `mutation-preview:${structure.name}`;
    this.app.viewer.helpers.add(view.group);
    return view;
  }

  #drawClashes(structure, changed) {
    if (!this.clashes.length) return;
    const lines = new Float32Array(this.clashes.length * 6);
    const balls = new THREE.InstancedMesh(
      new THREE.IcosahedronGeometry(1, 1),
      new THREE.MeshBasicMaterial({ color: CLASH_COLOR, transparent: true, opacity: 0.55,
        depthTest: false }),
      this.clashes.length);
    const matrix = new THREE.Matrix4();
    this.clashes.forEach((c, k) => {
      lines.set([...c.a, ...c.b], k * 6);
      const radius = 0.25 + 0.4 * Math.min(Math.max(c.overlap || 0, 0), 1.5);
      matrix.makeScale(radius, radius, radius);
      matrix.setPosition((c.a[0] + c.b[0]) / 2, (c.a[1] + c.b[1]) / 2, (c.a[2] + c.b[2]) / 2);
      balls.setMatrixAt(k, matrix);
    });
    balls.instanceMatrix.needsUpdate = true;
    balls.frustumCulled = false;
    balls.renderOrder = 12;
    const geometry = new THREE.BufferGeometry();
    geometry.setAttribute('position', new THREE.BufferAttribute(lines, 3));
    const segments = new THREE.LineSegments(geometry, new THREE.LineBasicMaterial({
      color: CLASH_COLOR, transparent: true, opacity: 0.9, depthTest: false }));
    segments.frustumCulled = false;
    segments.renderOrder = 12;
    const group = new THREE.Group();
    group.name = 'mutation-clashes';
    group.add(segments, balls);
    // Inside the unit of the changed residue's chain, so it follows that chain.
    const first = structure.residues[changed[0]];
    const chain = first && structure.chains[first.chainIndex];
    const unit = (chain && this.now.units.get(chain.id)) || null;
    (unit ? unit.pivot : this.now.pivot).add(group);
    this.markers = group;
  }

  /** Put the overlay back where the original is, after it was moved. */
  sync() {
    if (!this.source || !this.now) return;
    follow(this.source, this.now);
    follow(this.source, this.was);
    this.app.viewer.requestRender();
  }

  /** Take the overlay away. The original was never touched. */
  clear() {
    for (const view of [this.now, this.was]) if (view) view.dispose();
    if (this.markers) {
      this.markers.traverse((node) => {
        if (node.geometry) node.geometry.dispose();
        if (node.material) node.material.dispose();
      });
      this.markers.removeFromParent();
    }
    const had = this.now !== null;
    this.now = this.was = this.markers = this.source = null;
    this.clashes = [];
    if (had) this.app.viewer.requestRender();
  }

  /** Colour one loaded view by the shift between a wild type and a mutant. */
  paint(view, values, max = 3) {
    view.setShift(values, max);
    view.setColorScheme('shift');
    this.app.viewer.requestRender();
  }
}
