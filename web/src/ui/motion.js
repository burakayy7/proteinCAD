// The Motion tab: what a structure can do, as a coordinate you can drag along.
//
// Three landscapes, chosen by what is on screen (see KINDS below): a rotor
// turned against an axle, one chain's local unfolding, and -- the one with the
// longest section in this file -- a known conformational shift between two
// measured states. The third starts at "the conformational shift" below.
//
// Same shape as the Design tab, and for the same reason. The panel's job is to
// say which chains the question is about and hand that to the server; the
// server owns the scan. What comes back is a curve, and the curve is drawn in
// the strip under the viewport rather than in here, because a landscape wants
// the width and because dragging along it has to move the thing next to it.
//
// This panel holds the parts that are *settings* -- which chains, how fine, how
// scored -- plus the numbers read off the finished curve.

import * as THREE from 'three';
import { el, clear, fixed } from './dom.js';
import { LandscapePlot, RiseMap, ANGLE_AXIS, sequenceAxis, format } from './plot.js';
import { AXIS_MODES } from '../core/landscape.js';
import { riseGrid } from '../core/landscape-descriptors.js';
import { Kind, SS } from '../core/structure.js';
import {
  DISPLACEMENT_STOPS, DISPLACEMENT_TOP, LINKER_COLOR,
  displacementColor, domainColor, hexString, setMorphColoring,
} from '../render/colors.js';
import * as api from '../api.js';

const STATUS_MARK = { queued: '○', running: '◐', done: '●', failed: '✕', cancelled: '–' };
const STEPS = [45, 30, 20, 15, 10, 5, 2];

// The two landscapes the tab can show. They are listed with what they need
// rather than only what they are, because which one applies is decided by what
// is on screen: a lone protein has no rotor, and an assembly's rotation says
// nothing about whether any one chain breathes.
const KINDS = [
  {
    id: 'opening',
    label: 'Local unfolding',
    needs: 'one protein chain',
    blurb: 'Which parts of a single chain come apart on their own, as a free energy per '
      + 'residue. Works on any protein.',
  },
  {
    id: 'rotation',
    label: 'Rigid-body rotation',
    needs: 'two parts',
    blurb: 'One part turned through a whole revolution against another. Needs an assembly '
      + 'that can be split in two — a rotor and an axle.',
  },
  {
    id: 'twostate',
    label: 'Conformational shift',
    needs: 'two structures',
    blurb: 'Two measured states of one protein — 4AKE open and 1ANK closed — with the rigid '
      + 'parts found, the hinge drawn and a slider between them. Open one state and this '
      + 'finds the other.',
  },
];

export function createMotion(app, container, strip) {
  container.append(
    kindSection(app),
    twoStatePanel(app),
    openingPanel(app),
    rotationPanel(app),
    readoutSection(app),
    openingReadout(app),
    ensembleSection(app)
  );
  createStrip(app, strip);
  // One fetch for the scoring backends, so Rosetta can be offered greyed out
  // with the reason on it rather than failing when pressed.
  app.loadScanBackends();
}

function section(title, ...children) {
  return el('div.section', null, el('h3', null, title), ...children);
}

/* ------------------------------------------------------------ sampled ensemble */

// A file with several models in it is a pile of samples -- from BioEmu, or an
// NMR deposit -- and the viewer shows the FIRST of them and nothing else, which
// is the one thing somebody looking at it needs to be told. So this section
// appears only when the structure on screen came from such a file, says how
// many models it holds, says which one is drawn, and points at the tool that
// reads the pile. It does not cluster anything here: the reader
// (`web/src/core/ensemble.js`) needs every model's coordinates and the viewer
// kept only the first, so a panel that drew numbers would be drawing them for
// one sample. `ensemble_check` in either agent reads the file itself.
//
// Hidden whenever there is nothing to say, so a page that never meets an
// ensemble never shows it. See docs/bioemu2.md.
function ensembleSection(app) {
  const body = el('div');
  const node = section('Sampled ensemble', body);

  const draw = () => {
    const view = app.activeView || app.views[0];
    const structure = view && view.structure;
    const models = structure && Number(structure.modelCount || 0);
    node.hidden = !(models > 1);
    if (node.hidden) return;
    clear(body);
    body.append(
      el('div', null, `${structure.name} holds ${models} models. `
        + 'The viewer draws the first one; the others are in the file.'),
      el('div.muted', null, 'Ask the agent: '),
      el('code', null, `ensemble_check(samples="${structure.name}", reference=…, control=…)`),
      el('div.hint', null, 'A sampled ensemble is draws from a model, not a simulation: no '
        + 'time, no order of events, and the populations are not Boltzmann weights. The same '
        + 'model run on a scrambled sequence of the same length also gives a spread, so a '
        + 'control is needed before anything follows from these samples.')
    );
  };

  app.on('structures', draw);
  app.on('selection', draw);
  app.on('motion', draw);
  draw();
  return node;
}

/** A section that is only in the document when its landscape is the chosen one. */
function forKind(app, kind, node) {
  const draw = () => { node.hidden = app.landscapeKind !== kind; };
  app.on('motion', draw);
  draw();
  return node;
}

/* ------------------------------------------------------------ which landscape */

function kindSection(app) {
  const blurb = el('div.hint');
  const select = el('select.rep-select.wide', {
    title: 'Which degree of freedom the landscape is along',
    onchange: (event) => app.setLandscapeKind(event.target.value),
  }, KINDS.map((kind) => el('option', { value: kind.id }, kind.label)));

  const node = section('Landscape',
    el('div.row.tight', null, select), blurb);

  const draw = () => {
    select.value = app.landscapeKind;
    const kind = KINDS.find((entry) => entry.id === app.landscapeKind);
    clear(blurb);
    if (kind) blurb.append(el('div', null, kind.blurb));
    // Say when the choice was made for you, and on what grounds. A tab that
    // silently opens on a different landscape depending on what was loaded is
    // a tab that looks inconsistent; one that says "this is C30 on C26, so it
    // is a rotor" is one that has told you something about your structure.
    if (!app.landscapeKindPinned && app.landscapeKindWhy) {
      blurb.append(el('div.muted', null, `Chosen for you — ${app.landscapeKindWhy}. `
        + 'Pick one yourself and it will stop changing.'));
    }
  };
  app.on('motion', draw);
  draw();
  return node;
}

/* ----------------------------------------------- the conformational shift

   Two crystal structures of one protein, and the thing somebody wants to see
   is neither of them: it is what moved -- which lobe swung, about what axis,
   through what angle, and whether the rest held still. This is the surface for
   docs/conformational-shift.md. None of the arithmetic is here: pairing by
   sequence is core/align.js, the rigid parts are core/domains.js, the path is
   core/transition.js, and `app.setMorph` puts the three together. This panel
   decides what to ask for and what to put on screen.

   It reads top to bottom, in the order the questions arrive:

     where is the other state?       otherStateSection
     or pair two I already have      pairSection
     what was found                  foundSection
     show me                         animateSection
     and colour it                   viewSection

   THE CAVEAT HAS TO SURVIVE. The two ends are measured and everything between
   them is a geometric construction: not a trajectory, no timescale, no barrier,
   no order of events. A real transition may go round another way or through an
   intermediate neither endpoint shows, and nothing here would know. The picture
   is persuasive and a number alone never carries the caveat, so the sentence is
   on screen beside the slider rather than in a tooltip. What makes it an
   accurate approximation rather than a cartoon is measured and printed: the
   worst Calpha bond, the worst peptide C-N and the new clashes, for BOTH paths
   -- including every measure the path in force is the worse of the two on. A
   panel that hid the losing number would be a panel that lies.

   NOTHING IT DOES IS DESTRUCTIVE. `app.setMorph` snapshots the coordinates as
   loaded and `Reset` puts them back atom for atom. The three things this panel
   changes outside itself -- the colour scheme, which structures are visible and
   the rod in the scene -- are all remembered and put back when the morph goes.

   DEGRADABILITY. The working tree goes live as soon as it is pushed, so every
   section has to render with nothing loaded, with one structure, with a
   decomposition that failed, with the curated table missing and with the
   network down. Every draw is wrapped: one that throws says so in its own
   error line and the rest of the panel still draws.
*/

const SPEEDS = [0.5, 1, 2];
const COLOUR_BY = [
  { id: 'domains', label: 'rigid domains' },
  { id: 'displacement', label: 'distance moved' },
  { id: 'none', label: 'leave alone' },
];

/** How a closure reads: the module gives a signed change in centre distance. */
function closureWords(closure) {
  if (!Number.isFinite(closure) || Math.abs(closure) < 0.05) return 'no closure';
  return closure < 0
    ? `closes ${fixed(-closure, 1)} Å`
    : `opens ${fixed(closure, 1)} Å`;
}

/**
 * Which chain entries of `from` the sequence matching actually compared.
 *
 * `chains.chains[].from` are indices into `structure.chains`, and the index is
 * the only safe key: `structure.chains` is split by kind, so one letter is
 * usually several entries. Null when nothing was matched by sequence -- paired
 * by residue number there is no answer to this question, and a caller must not
 * act as though there were one.
 */
function comparedChains(morph) {
  const chains = morph && morph.chains;
  if (!chains || !chains.chains) return null;
  const compared = new Set();
  for (const entry of chains.chains) compared.add(entry.from);
  return compared;
}

/**
 * The polymer chains of `from` that were left out of the comparison: a
 * crystallographic copy, or a chain that `only` excluded because the caller
 * named which chains to compare.
 *
 * They matter to the picture, not just to the arithmetic. Nothing moves them --
 * they are not in the pairing, so every frame leaves them where the file put
 * them -- and a lobe standing perfectly still beside one that swings 25 Å reads
 * as a part of the protein that does not move. Hidden while the shift is on
 * screen, and back the moment it is cleared.
 */
function chainsLeftOut(morph) {
  const compared = comparedChains(morph);
  if (!compared) return [];
  const out = [];
  morph.from.structure.chains.forEach((chain, index) => {
    if (compared.has(index)) return;
    if (chain.kind !== Kind.PROTEIN && chain.kind !== Kind.NUCLEIC) return;
    out.push(index);
  });
  return out;
}

/**
 * How many residues of the from structure were never in the comparison.
 *
 * Which chains were compared is `chains.chains`, and anything outside it was
 * left out for a reason already said in its own words: a crystallographic copy
 * set aside, a chain `only` excluded because the caller named the chains, a
 * chain with no partner, a ligand the sequence matching never considered. None
 * of them is evidence of a numbering problem.
 *
 * Counted by chain INDEX, never by letter. `structure.chains` is split by kind,
 * so one letter is usually several entries (1ANK gives six), and the earlier
 * version of this read `chains.copies` -- a key that only exists when the whole
 * structure was matched. Pressing "show the shift to 1ANK" restricts the match
 * to chain A up front, so no copy is ever listed, nothing was subtracted, and
 * 4AKE's chain B made the flagship pair report that a quarter of it did not
 * pair. Found by looking at the page, not by a suite.
 */
function unpairedOnPurpose(morph) {
  const compared = comparedChains(morph);
  if (!compared) return 0;
  const structure = morph.from.structure;
  let count = 0;
  for (const res of structure.residues) {
    if (res.kind === Kind.WATER) continue;
    if (!compared.has(res.chainIndex)) count++;
  }
  return count;
}

/** The worst peptide C-N over the frames a quality run checked. */
function worstPeptide(quality) {
  const frames = (quality && quality.frames) || [];
  let worst = null;
  for (const frame of frames) {
    if (Number.isFinite(frame.worst_peptide)) {
      worst = worst === null ? frame.worst_peptide : Math.max(worst, frame.worst_peptide);
    }
  }
  return worst;
}

/**
 * The morph, if there is still something on screen to show it on.
 *
 * `app.remove` does not clear a morph, so closing one of the two states leaves
 * `app.morph` pointing at a view that has been disposed: drawn, the panel would
 * claim a pairing for a structure nobody can see, and the slider would call
 * `build()` on a disposed view. Every section here asks for the morph this way
 * instead, and a stale one reads as no morph at all.
 */
function liveMorph(app) {
  const morph = app.morph;
  if (!morph) return null;
  if (!app.views.includes(morph.from) || !app.views.includes(morph.to)) return null;
  return morph;
}

/** A draw that cannot take the panel down with it. */
function safely(problem, draw) {
  return () => {
    try {
      problem.textContent = '';
      draw();
    } catch (error) {
      try {
        problem.textContent = `This part could not be drawn: ${error && error.message
          ? error.message : error}. Everything else still works.`;
      } catch { /* there is nothing left to say it with */ }
    }
  };
}

function twoStatePanel(app) {
  const shift = shiftView(app);
  return forKind(app, 'twostate', el('div', null,
    otherStateSection(app),
    pairSection(app),
    foundSection(app),
    animateSection(app),
    viewSection(app, shift)
  ));
}

/* ---------------------------------------------------- what the scene shows

   The three things the panel changes in the viewport, in one place so that
   they are put back in one place. A morph is a statement about a PAIR, so none
   of it belongs to either structure: the colouring is registered against the
   structure being painted (render/colors.js), the rod is added to
   `viewer.helpers` from here, and the visibility of what was NOT compared is
   remembered so that clearing the morph restores exactly what was on screen.

   Why hiding is on by default. `pairStructures` superposes the from structure
   on the to structure, so the frames -- including fraction 0 -- are in the TO
   structure's frame. Chains that were not compared ride along with that
   superposition rigidly: the second copy of 4AKE in the asymmetric unit lands
   75 Å from where it was drawn, at every fraction. That is not a motion and
   showing it as one would be the single most misleading thing on this screen.
*/
function shiftView(app) {
  const state = {
    colorBy: 'domains',
    showAxis: true,
    onlyCompared: true,
    // What has been applied, and what to put back.
    painted: null,          // the morph the scene is currently dressed for
    schemeBefore: null,     // the colour scheme in force before we changed it
    hiddenViews: [],        // views we hid, to show again
    hiddenChains: [],       // [view, chainIndex] we hid, likewise
  };

  const rods = hingeRods(app);

  /** The residue-indexed arrays the two morph colour schemes read. */
  const coloringFor = (morph) => {
    const structure = morph.from.structure;
    const count = structure.residues.length;
    const domain = new Int16Array(count);
    const displacement = new Float32Array(count).fill(NaN);
    const decomposition = morph.decomposition;
    if (decomposition) {
      for (const d of decomposition.domains || []) {
        for (const index of d.residues) if (index >= 0 && index < count) domain[index] = d.id;
      }
    }
    let top = 0;
    for (const entry of morph.pairing.residues || []) {
      if (entry.index >= 0 && entry.index < count && Number.isFinite(entry.displacement)) {
        displacement[entry.index] = entry.displacement;
        top = Math.max(top, entry.displacement);
      }
    }
    return {
      domain,
      reference: decomposition ? decomposition.reference : 0,
      displacement,
      top: DISPLACEMENT_TOP,
      largest: top,
    };
  };

  const applyColors = (morph) => {
    if (!morph) return;
    const scheme = state.colorBy === 'none' ? null : state.colorBy;
    setMorphColoring(morph.from.structure, coloringFor(morph));
    if (!scheme) return;
    if (state.schemeBefore === null) state.schemeBefore = app.settings.colorScheme;
    if (app.settings.colorScheme !== scheme) app.updateSettings({ colorScheme: scheme });
    else morph.from.refreshColors();
    app.viewer.requestRender();
  };

  /**
   * Hide what was not compared, or show it again.
   *
   * Idempotent, and it only emits when something actually changed -- it is
   * called from a draw that runs on `structures`, and an unconditional emit
   * there is a loop.
   */
  const applyVisibility = (morph) => {
    const wantViews = [];
    const wantChains = [];
    if (morph && state.onlyCompared) {
      if (morph.to && app.views.includes(morph.to)) wantViews.push(morph.to);
      // Every polymer chain that was not compared, not only the ones
      // `representativeChains` listed as copies: when the caller names the
      // chains (the curated offers do, "chain A against chain A") the match is
      // restricted before it runs, so no copy is ever listed and 4AKE's chain B
      // used to sit in the middle of the animation holding still.
      for (const index of chainsLeftOut(morph)) wantChains.push([morph.from, index]);
    }
    const same = wantViews.length === state.hiddenViews.length
      && wantViews.every((view, k) => view === state.hiddenViews[k])
      && wantChains.length === state.hiddenChains.length
      && wantChains.every(([view, index], k) => view === state.hiddenChains[k][0]
        && index === state.hiddenChains[k][1]);
    if (same) return;

    for (const view of state.hiddenViews) if (app.views.includes(view)) view.setVisible(true);
    for (const [view, index] of state.hiddenChains) {
      if (app.views.includes(view)) view.setChainVisible(index, true);
    }
    for (const view of wantViews) view.setVisible(false);
    for (const [view, index] of wantChains) view.setChainVisible(index, false);
    state.hiddenViews = wantViews;
    state.hiddenChains = wantChains;
    app.viewer.requestRender();
    // So the structure list's eye agrees with the viewport.
    app.emit('structures');
  };

  /** Everything back as it was: called when the morph goes, or the tab leaves. */
  const release = () => {
    rods.hide();
    if (state.painted) setMorphColoring(state.painted.from.structure, null);
    if (state.schemeBefore !== null) {
      if (app.settings.colorScheme === 'domains' || app.settings.colorScheme === 'displacement') {
        app.updateSettings({ colorScheme: state.schemeBefore });
      }
      state.schemeBefore = null;
    }
    state.painted = null;
    applyVisibility(null);
  };

  /** Dress the scene for whatever `app.morph` is now. Safe to call repeatedly. */
  const follow = () => {
    const morph = app.landscapeKind === 'twostate' ? liveMorph(app) : null;
    if (!morph) { release(); return; }
    if (state.painted !== morph) {
      state.painted = morph;
      applyColors(morph);
    }
    applyVisibility(morph);
    if (state.showAxis) rods.show(morph);
    else rods.hide();
  };

  return {
    state,
    follow,
    release,
    /** A control was used: re-apply from scratch rather than diffing. */
    update(patch) {
      Object.assign(state, patch);
      const morph = app.landscapeKind === 'twostate' ? liveMorph(app) : null;
      if (patch.colorBy !== undefined && morph) {
        if (patch.colorBy === 'none') {
          if (state.schemeBefore !== null) {
            app.updateSettings({ colorScheme: state.schemeBefore });
            state.schemeBefore = null;
          }
        } else {
          applyColors(morph);
        }
      }
      follow();
    },
    coloringFor,
  };
}

/**
 * The hinge axis, as a rod through the molecule, with the angle on it.
 *
 * `decomposition.hinges` can be EMPTY for a perfectly real hinge -- it holds
 * the residues BETWEEN two domains along the chain, and two domains that abut
 * directly have none -- so the rod is drawn from the motion's own `axis` and
 * `point`, which every moving domain has.
 *
 * The frame. `point` and `axis` are in the from structure's coordinates as
 * loaded; the structure on screen during a morph has been superposed on the to
 * structure, so both are carried through `pairing.transform` before anything is
 * drawn. Without that the rod sits tens of Angstroms off the molecule and looks
 * like a mistake in the geometry rather than in the frame.
 *
 * The rod is static: the decomposition does not change as the slider moves, so
 * this is rebuilt when the pairing changes and not once per frame.
 */
function hingeRods(app) {
  const group = new THREE.Group();
  const material = new Map();
  let attached = false;
  let drawn = [];
  // Which morph the rods on screen were built for. The decomposition does not
  // change as the slider moves, so rebuilding per frame would be sixty
  // geometries a second for a picture that is identical each time.
  let builtFor = null;

  const labelLayer = () => (app.markers && app.markers.labelLayer) || null;

  const materialFor = (hex) => {
    if (!material.has(hex)) {
      material.set(hex, new THREE.MeshBasicMaterial({
        color: hex, transparent: true, opacity: 0.85, depthTest: false,
      }));
    }
    return material.get(hex);
  };

  const hide = () => {
    if (!drawn.length && !attached) return;
    for (const rod of drawn) {
      group.remove(rod.mesh);
      rod.mesh.geometry.dispose();
      const layer = labelLayer();
      if (rod.label && layer && layer.removeChild) {
        try { layer.removeChild(rod.label); } catch { /* already gone */ }
      }
    }
    drawn = [];
    builtFor = null;
    if (attached) {
      app.viewer.helpers.remove(group);
      attached = false;
    }
    app.viewer.requestRender();
  };

  const show = (morph) => {
    if (builtFor === morph && drawn.length) return;
    hide();
    builtFor = morph;
    const decomposition = morph && morph.decomposition;
    const transform = morph && morph.pairing && morph.pairing.transform;
    if (!decomposition || !transform || !(decomposition.motions || []).length) return;
    const structure = morph.from.structure;

    // The frame the structure is actually in while the morph is applied.
    const place = (p) => {
      const d = [p[0] - transform.fromCentre[0], p[1] - transform.fromCentre[1],
        p[2] - transform.fromCentre[2]];
      const m = transform.matrix;
      return new THREE.Vector3(
        m[0][0] * d[0] + m[0][1] * d[1] + m[0][2] * d[2] + transform.toCentre[0],
        m[1][0] * d[0] + m[1][1] * d[1] + m[1][2] * d[2] + transform.toCentre[1],
        m[2][0] * d[0] + m[2][1] * d[1] + m[2][2] * d[2] + transform.toCentre[2]
      );
    };
    const turn = (v) => {
      const m = transform.matrix;
      return new THREE.Vector3(
        m[0][0] * v[0] + m[0][1] * v[1] + m[0][2] * v[2],
        m[1][0] * v[0] + m[1][1] * v[1] + m[1][2] * v[2],
        m[2][0] * v[0] + m[2][1] * v[1] + m[2][2] * v[2]
      ).normalize();
    };

    // How long a rod has to be to pass through the molecule, from the structure
    // as it is on screen now.
    const centre = new THREE.Vector3();
    let count = 0;
    for (let i = 0; i < structure.atomCount; i++) {
      centre.x += structure.x[i]; centre.y += structure.y[i]; centre.z += structure.z[i];
      count++;
    }
    if (!count) return;
    centre.divideScalar(count);
    let radius = 0;
    for (let i = 0; i < structure.atomCount; i++) {
      radius = Math.max(radius, Math.hypot(structure.x[i] - centre.x,
        structure.y[i] - centre.y, structure.z[i] - centre.z));
    }
    const length = Math.max(12, radius * 2.1);

    const up = new THREE.Vector3(0, 1, 0);
    for (const motion of decomposition.motions) {
      if (!motion.axis || !motion.point) continue;
      const direction = turn(motion.axis);
      const on = place(motion.point);
      // Slide the reported point along its own line to the molecule's middle:
      // any point on the line is as correct, and this one is in the picture.
      const along = new THREE.Vector3().subVectors(centre, on).dot(direction);
      const middle = on.clone().addScaledVector(direction, along);
      const hex = domainColor(motion.domain, decomposition.reference);
      const mesh = new THREE.Mesh(
        new THREE.CylinderGeometry(0.4, 0.4, length, 10, 1, true),
        materialFor(hex)
      );
      mesh.position.copy(middle);
      mesh.quaternion.setFromUnitVectors(up, direction);
      mesh.renderOrder = 12;
      mesh.frustumCulled = false;
      group.add(mesh);

      const layer = labelLayer();
      let label = null;
      if (layer) {
        label = el('div.label.hinge-label', {
          style: { borderColor: hexString(hex) },
        }, `${fixed(motion.rotation, 1)}°`);
        layer.appendChild(label);
      }
      drawn.push({
        mesh,
        label,
        at: middle.clone().addScaledVector(direction, length * 0.5),
      });
    }
    if (drawn.length && !attached) {
      app.viewer.helpers.add(group);
      attached = true;
    }
    app.viewer.requestRender();
  };

  // One callback for the life of the page, as Markers does. It does nothing at
  // all while there is no rod.
  if (app.viewer.afterRender && app.viewer.afterRender.push) {
    app.viewer.afterRender.push(() => {
      if (!drawn.length) return;
      const element = app.viewer.renderer && app.viewer.renderer.domElement;
      if (!element || !element.getBoundingClientRect) return;
      const rect = element.getBoundingClientRect();
      const point = new THREE.Vector3();
      for (const rod of drawn) {
        if (!rod.label) continue;
        point.copy(rod.at).project(app.viewer.camera);
        const visible = point.z > -1 && point.z < 1;
        rod.label.style.display = visible ? '' : 'none';
        if (!visible) continue;
        rod.label.style.left = `${((point.x + 1) / 2) * rect.width}px`;
        rod.label.style.top = `${((1 - point.y) / 2) * rect.height}px`;
      }
    });
  }

  return { show, hide, count: () => drawn.length };
}

/* --------------------------------------------------------- the other state */

function otherStateSection(app) {
  const problem = el('div.sel-error');
  const status = el('div.hint');
  const list = el('div.shift-candidates');
  const state = { finding: false, found: null, opening: '', failed: '', subject: null };

  const find = async () => {
    const view = app.activeView || app.views[0];
    if (!view) return;
    state.finding = true;
    state.failed = '';
    state.found = null;
    state.subject = view;
    draw();
    try {
      state.found = await app.otherStates(view);
    } catch (error) {
      state.failed = String(error && error.message ? error.message : error);
    } finally {
      state.finding = false;
      draw();
    }
  };

  const open = async (candidate) => {
    state.opening = candidate.pdb_id;
    state.failed = '';
    draw();
    try {
      const from = state.subject && app.views.includes(state.subject) ? state.subject : null;
      await app.openOtherState(candidate, from ? { from } : {});
      // The frames are in the other state's frame, so fraction 0 is not where
      // the structure was drawn a moment ago: put it there and fit the view, or
      // the first touch of the slider teleports the molecule off screen.
      app.setMorphFraction(0);
      if (typeof app.frameAll === 'function') app.frameAll();
    } catch (error) {
      state.failed = String(error && error.message ? error.message : error);
    } finally {
      state.opening = '';
      draw();
    }
  };

  const button = el('button.btn.small.go.shift-find', { onclick: () => find() },
    'Find the other state');

  const node = section('The other state',
    el('div.row.tight', null, button),
    status, list, problem);

  const row = (candidate, trusted) => {
    const bits = [candidate.pdb_id];
    if (candidate.label) bits.push(`— ${candidate.label}`);
    if (candidate.ligand) bits.push(`(${candidate.ligand})`);
    if (!trusted && Number.isFinite(candidate.identity)) {
      bits.push(`— ${Math.round(candidate.identity * 100)}% identical`);
    }
    const detail = [];
    if (trusted) {
      if (candidate.note) detail.push(candidate.note);
    } else {
      if (candidate.method) detail.push(candidate.method);
      if (Number.isFinite(candidate.resolution)) detail.push(`${fixed(candidate.resolution, 2)} Å`);
      if (candidate.ligands && candidate.ligands.length) {
        detail.push(candidate.ligands.slice(0, 4).join(', '));
      }
      if (candidate.title) detail.push(candidate.title);
    }
    if (app.views.some((view) => app.pdbIdOf(view) === candidate.pdb_id)) {
      detail.unshift('already open — pairing it needs no download');
    }
    const press = el('button.shift-candidate', {
      disabled: Boolean(state.opening),
      title: trusted
        ? `Open ${candidate.pdb_id} and pair it with what is on screen`
        : `Open ${candidate.pdb_id} and pair it. Whether it is a different STATE is not `
          + 'known until it has been opened and superposed.',
      onclick: () => open(candidate),
    },
    el('span.shift-id', null, bits.join(' ')),
    state.opening === candidate.pdb_id ? el('span.muted', null, ' opening…') : null);
    const box = el('div.shift-row', null, press);
    if (detail.length) box.appendChild(el('div.hint', null, detail.join(' · ')));
    return box;
  };

  const draw = safely(problem, () => {
    clear(status);
    clear(list);
    const view = app.activeView || app.views[0];
    button.disabled = !view || state.finding || Boolean(state.opening);
    button.textContent = state.finding ? 'Looking…' : 'Find the other state';

    if (!view) {
      status.append(el('div', null, 'Open a structure first — 4AKE, say — and this looks for '
        + 'the other state of it.'));
      return;
    }
    const id = app.pdbIdOf(view);
    button.title = `Look for another deposited state of ${id || view.label}: the curated table `
      + 'first, then every PDB entry of the same sequence.';

    if (state.failed) {
      status.append(el('div.bad', null, state.failed));
    }
    if (state.finding) {
      status.append(el('div', null, `Looking for another state of ${id || view.label}. The `
        + 'curated table is instant; the sequence search asks the RCSB and takes a few '
        + 'seconds.'));
      return;
    }
    const found = state.found;
    if (!found) {
      status.append(el('div', null, `${id || view.label} is on screen. Press the button and `
        + 'this says whether another state of it has been deposited.'));
      return;
    }

    if (found.curated.length || (found.search || []).length) {
      status.append(el('div', null, `Other deposited states of ${found.of}. Pressing one `
        + 'opens it, pairs it with what is on screen by sequence, finds the rigid parts and '
        + 'builds the path — in one press.'));
    }
    const groups = new Map();
    for (const candidate of found.curated) {
      const key = candidate.entry ? candidate.entry.id : 'curated';
      if (!groups.has(key)) groups.set(key, { entry: candidate.entry, rows: [] });
      groups.get(key).rows.push(candidate);
    }
    for (const { entry, rows } of groups.values()) {
      if (entry) {
        list.append(el('div.shift-known', null,
          el('b', null, entry.protein),
          entry.organism ? el('span.muted', null, `, ${entry.organism}`) : null));
        if (entry.mechanism) list.append(el('div.hint', null, entry.mechanism));
      }
      for (const candidate of rows) list.append(row(candidate, true));
      const published = entry && entry.published;
      if (published && published.value) {
        list.append(el('div.hint', { title: published.source || '' },
          `Published: ${published.what} is ${published.value}.`));
      }
    }

    const search = found.search || [];
    if (search.length) {
      list.append(el('div.shift-head', null, 'Entries of the same sequence'));
      list.append(el('div.hint', null, 'Which of them is a different STATE is not known until '
        + 'one is opened and superposed — this is the PDB\'s answer to "what else has this '
        + 'sequence", ranked by identity, and nothing more.'));
      for (const candidate of search) list.append(row(candidate, false));
    }

    if (!found.curated.length && !search.length) {
      status.append(el('div', null, found.note || `Nothing else of ${found.of} was found.`));
    } else if (found.note && !found.curated.length) {
      list.append(el('div.hint', null, found.note));
    }
  });

  app.on('structures', draw);
  app.on('motion', draw);
  // The curated table is a static file; fetching it once is what makes the
  // answer instant when the button is pressed.
  Promise.resolve(app.loadKnownStates()).then(draw).catch(() => {});
  draw();
  return node;
}

/* ----------------------------------------------- two that are already open */

function pairSection(app) {
  const from = el('select.rep-select.wide', { title: 'The state to drag away from' });
  const to = el('select.rep-select.wide', { title: 'The state to drag towards' });
  const hold = el('input.sel-input', {
    type: 'text',
    placeholder: 'optional — chain A and resi 1-95',
    title: 'The part that is supposed not to move, as a selection expression. Leave it empty '
      + 'and the rigid parts are found instead, which is the right answer for a pair out of '
      + 'the PDB: nobody looking at 4AKE knows that its core is 1-29, 68-117, 161-214.',
  });
  const problem = el('div.sel-error');
  const status = el('div.hint');

  const pair = el('button.wide.shift-pair', {
    onclick: () => {
      problem.textContent = '';
      try {
        app.setMorph(app.views[Number(from.value)], app.views[Number(to.value)],
          { holdStill: hold.value });
        // See the note in otherStateSection: fraction 0 is in the other state's
        // frame, and the structure is not there until it is put there.
        app.setMorphFraction(0);
        if (typeof app.frameAll === 'function') app.frameAll();
      } catch (error) {
        problem.textContent = String(error && error.message ? error.message : error);
      }
    },
  }, 'Pair them');

  const node = section('Two states you have open',
    el('div.row.tight', null, el('span.muted', null, 'from'), from),
    el('div.row.tight', null, el('span.muted', null, 'to'), to),
    el('div.row.tight', null, el('span.muted', null, 'hold still'), hold),
    el('div.row.tight', null, pair),
    status, problem);

  const draw = safely(problem, () => {
    const chosen = { from: from.value, to: to.value };
    clear(from);
    clear(to);
    app.views.forEach((view, index) => {
      from.append(el('option', { value: String(index) }, view.label));
      to.append(el('option', { value: String(index) }, view.label));
    });
    // A previous choice is kept only while it still names a view, and `to` is
    // never allowed to be `from`: "0" is a truthy string, so the obvious
    // `chosen.to || fallback` kept a default picked while only one structure
    // was open and left both pickers on it.
    const valid = (value) => value !== '' && Number(value) >= 0
      && Number(value) < app.views.length;
    from.value = valid(chosen.from) ? chosen.from : '0';
    to.value = valid(chosen.to) && chosen.to !== from.value
      ? chosen.to
      : String(app.views.findIndex((_, index) => String(index) !== from.value));
    pair.disabled = app.views.length < 2;

    clear(status);
    if (app.views.length < 2) {
      status.append(el('div', null, 'Two states are two files. A design and the state it came '
        + 'from are both on disk, so open them both; for a pair out of the PDB, use the '
        + 'button above instead.'));
      return;
    }
    status.append(el('div', null, 'Paired by sequence where the two allow it, so different '
      + 'chain ids, a construct offset or a missing loop cost only the residues they touch. '
      + '“Hold still” is optional: left empty, the rigid parts are found and the largest is '
      + 'held.'));
  });

  app.on('structures', draw);
  app.on('motion', draw);
  draw();
  return node;
}

/* -------------------------------------------------------- what was found */

function foundSection(app) {
  const problem = el('div.sel-error');
  const list = el('dl.kv');
  const domains = el('div.shift-domains');
  const notes = el('div.hint');
  const node = section('What moved', list, domains, notes, problem);

  const draw = safely(problem, () => {
    clear(list);
    clear(domains);
    clear(notes);
    const morph = liveMorph(app);
    node.hidden = app.landscapeKind !== 'twostate' || !morph;
    if (node.hidden) return;

    const add = (key, value, title) => {
      if (value === null || value === undefined || value === '') return;
      list.append(el('dt', { title: title || '' }, key),
        el('dd', { title: title || '' }, value));
    };
    const { pairing, chains, decomposition } = morph;

    add('states', `${morph.from.label} → ${morph.to.label}`,
      'The slider runs from the first to the second');
    const identity = chains && Number.isFinite(chains.identity)
      ? `, ${Math.round(chains.identity * 100)}% identical` : '';
    add('paired', `${pairing.paired_residues} residues, by `
      + `${pairing.paired_by}${identity}`,
      pairing.paired_by === 'sequence'
        ? 'Matched by aligning the two sequences, so the two states need not agree on chain '
          + 'ids or residue numbers.'
        : 'Matched by chain and residue number. Two entries of one protein rarely agree on '
          + 'numbering — check the count before reading anything below.');
    if (chains && chains.copies && chains.copies.length) {
      add('copies set aside', chains.copies
        .map((copy) => `${copy.from_id}→${copy.to_id}`).join(', '),
        'Another copy of the same molecule in the asymmetric unit. How two copies sit in two '
        + 'crystals is not a conformational change, so they are not compared.');
    }
    add('held still', morph.heldAutomatically
      ? `${(decomposition && decomposition.domains.find((d) => d.id === decomposition.reference)
        || {}).name || 'the largest rigid part'} — found, not typed`
      : (morph.holdStill || 'every paired atom'),
      'Everything below is measured in this frame. Found by looking for the largest set of '
      + 'residues that keeps its internal distances between the two states, unless you typed '
      + 'one.');
    add('rmsd there', `${fixed(pairing.rmsd, 2)} Å`,
      'How well the part that is supposed to hold still actually does. Near zero means the '
      + 'two states really do share it; a large number means they do not, and everything '
      + 'else is measured against a frame that does not fit.');
    add('moves most', `${pairing.max_displacement.label}, `
      + `${fixed(pairing.max_displacement.distance, 1)} Å`,
      'The residue that travels furthest between the two states, after superposition');

    if (!decomposition) {
      notes.append(el('div.bad', null, 'The rigid parts could not be found, so there is no '
        + 'hinge and no screw path — the slider below is a straight line between the two '
        + 'states, atom by atom.'));
    } else {
      for (const domain of decomposition.domains) {
        const motion = (decomposition.motions || []).find((m) => m.domain === domain.id);
        const hex = domainColor(domain.id, decomposition.reference);
        const facts = [`${domain.size} residues`];
        if (motion) {
          facts.push(`turns ${fixed(motion.rotation, 1)}°`);
          facts.push(closureWords(motion.closure));
          if (Math.abs(motion.screw) >= 0.1) {
            facts.push(`slides ${fixed(motion.screw, 1)} Å along the axis`);
          }
          facts.push(`moves ${fixed(motion.displacement, 1)} Å`);
        } else {
          facts.push('holds still — everything else is measured against it');
        }
        facts.push(`fit ${fixed(domain.fit_rmsd, 2)} Å`);
        domains.append(el('div.shift-domain', {
          title: motion
            ? `${domain.name} turns ${fixed(motion.rotation, 2)}° about its screw axis and `
              + `slides ${fixed(motion.screw, 2)} Å along it. Its centre ends `
              + `${fixed(Math.abs(motion.closure), 2)} Å `
              + `${motion.closure < 0 ? 'nearer' : 'further from'} the reference domain. `
              + `${fixed(motion.fit_rmsd, 2)} Å of its displacement survives its own best fit: `
              + 'near zero means it was carried rather than reshaped.'
            : 'The reference domain: the largest rigid part, held still so that everything '
              + 'else is a motion relative to it.',
        },
        el('span.shift-swatch', { style: { background: hexString(hex) } }),
        el('span.shift-domain-name', null, domain.name),
        el('span.shift-ranges', null, domain.ranges),
        el('span.shift-facts', null, facts.join(' · '))));
      }
      if (decomposition.linker && decomposition.linker.length) {
        domains.append(el('div.shift-domain', {
          title: 'Residues in no rigid part. On the screw path each of them is carried by a '
            + 'blend of the transforms of the domains it lies between.',
        },
        el('span.shift-swatch', { style: { background: hexString(LINKER_COLOR) } }),
        el('span.shift-domain-name', null, 'linker'),
        el('span.shift-ranges', null, (decomposition.hinges || [])
          .map((hinge) => hinge.label).join('; ') || 'between the domains'),
        el('span.shift-facts', null, `${decomposition.linker.length} residues in no domain`)));
      }
      for (const warning of decomposition.warnings || []) {
        notes.append(el('div.shift-warn', null, warning));
      }
    }
    for (const trouble of morph.problems || []) {
      notes.append(el('div.shift-warn', null, trouble));
    }
    if (pairing.renamed) {
      notes.append(el('div', null, `${pairing.renamed} paired residues have different names in `
        + 'the two states, so these are two sequences on one backbone rather than one '
        + 'molecule in two shapes. That is normal for a design and worth knowing.'));
    }
    // "A quarter of it did not pair" is about residues inside the chains that
    // WERE compared. A crystallographic copy and a chain nobody asked to
    // compare are not evidence of a numbering problem -- and 4AKE's second copy
    // alone would otherwise trip this on the textbook pair.
    const setAside = unpairedOnPurpose(morph);
    if (pairing.unpaired.from_count - setAside > pairing.paired_residues / 4) {
      notes.append(el('div.bad', null, 'More than a quarter of the chains being compared did '
        + 'not pair. Check the chain ids and numbering before reading anything above: two '
        + 'states that pair almost nothing report a tiny motion, which reads as “it barely '
        + 'moves”.'));
    }
  });

  app.on('motion', draw);
  app.on('structures', draw);
  draw();
  return node;
}

/* ------------------------------------------------------------- the slider */

function animateSection(app) {
  const problem = el('div.sel-error');
  const slider = el('input.plot-slider.shift-slider', {
    type: 'range', min: '0', max: '100', step: '1', value: '0',
    title: 'Drag between the two states. 0 is the state on the left of “states” above, '
      + '100 the one on the right.',
    oninput: (event) => app.setMorphFraction(Number(event.target.value) / 100),
  });
  const at = el('span.mono.shift-at');
  const play = el('button.btn.small.go.shift-play', {
    onclick: () => app.playMorph(!(liveMorph(app) && app.morph.playing)),
  }, 'Play');
  const speed = el('select.rep-select.shift-speed', {
    title: 'How fast it runs, end to end. Two seconds at 1×.',
    onchange: (event) => app.playMorph(Boolean(liveMorph(app) && app.morph.playing),
      { speed: Number(event.target.value) }),
  }, SPEEDS.map((value) => el('option', { value: String(value) }, `${value}×`)));
  const reset = el('button.btn.small.shift-reset', {
    title: 'Put the structure back exactly as it was loaded, and forget the pairing',
    onclick: () => { slider.value = '0'; app.clearMorph(); },
  }, 'Reset');

  const paths = el('div.shift-paths');
  const now = el('div.hint.shift-now');
  const verdict = el('div.hint');
  const caveat = el('div.hint');

  const node = section('Animate',
    el('div.row.tight', null, slider),
    el('div.row.tight', null, play, reset,
      el('span.muted.opt', null, 'speed'), speed, at),
    paths, now, verdict, caveat, problem);

  /**
   * Change the path, with the structure put back first.
   *
   * `app.setMorphMethod` rebuilds the screw path from the structure as it is
   * NOW, and dragging has written a frame into it -- so switching away and back
   * mid-drag builds the new path on a frame instead of on the state as loaded,
   * and fraction 0 quietly stops being the from state (the adenylate kinase lid
   * ends up 18 Å from where it was deposited, with nothing on screen wrong).
   * The fix belongs in app.setMorphMethod; from here the only way to it is to
   * restore the snapshot app.setMorph took, which is what setMorphFraction does
   * on every drag anyway.
   */
  const switchTo = (method) => {
    const morph = liveMorph(app);
    if (!morph) return;
    const base = morph.base;
    const structure = morph.from.structure;
    if (base && structure) {
      structure.x.set(base.x);
      structure.y.set(base.y);
      structure.z.set(base.z);
    }
    app.setMorphMethod(method);
  };

  /**
   * Where along it we are. The slider follows the fraction rather than owning
   * it: Play, Reset, a fresh pairing and the agent can all move the morph, and
   * a thumb left where it was last dragged would be reporting a position the
   * structure is not in.
   */
  const drawFraction = safely(problem, () => {
    const morph = liveMorph(app);
    if (!morph) return;
    const want = String(Math.round((morph.fraction || 0) * 100));
    if (slider.value !== want) slider.value = want;
    at.textContent = `${Math.round((morph.fraction || 0) * 100)}%`;
    play.textContent = morph.playing ? 'Pause' : 'Play';
    play.title = morph.playing
      ? 'Stop it where it is'
      : 'Run it back and forth. It ping-pongs rather than jumping from the end back to the '
        + 'start, because a jump reads as a second, instant motion the other way.';
    if (String(speed.value) !== String(morph.speed)) speed.value = String(morph.speed);
  });

  const draw = safely(problem, () => {
    const morph = liveMorph(app);
    node.hidden = app.landscapeKind !== 'twostate' || !morph;
    if (node.hidden) return;
    drawFraction();

    clear(paths);
    clear(now);
    clear(verdict);
    clear(caveat);
    const quality = morph.quality;
    for (const [id, label, title] of [
      ['screw', 'rigid domains', 'Each rigid part is carried along its own screw axis — a '
        + 'rotation about the axis plus a slide along it — which is the motion a hinge makes. '
        + 'Every atom travels an arc and each domain\'s internal geometry is exact at every '
        + 'frame.'],
      ['linear', 'straight line', 'Every atom on a straight line between its two positions. '
        + 'The endpoints are crystallography and the middle is a chord instead of an arc, so '
        + 'bonds compress on the way.'],
    ]) {
      const numbers = quality && quality[id];
      const available = id === 'linear' || Boolean(morph.transition);
      const peptide = worstPeptide(numbers);
      const row = el('button.shift-path', {
        class: morph.method === id ? 'on' : '',
        disabled: !available,
        title: available ? title : 'No screw path: the rigid parts could not be found.',
        onclick: () => switchTo(id),
      },
      el('span.shift-path-name', null, label),
      el('span.shift-path-numbers', null, numbers
        ? `worst Cα ${fixed(numbers.worst_ca, 2)} Å · worst C–N `
          + `${peptide === null ? '—' : `${fixed(peptide, 2)} Å`} · `
          + `${numbers.new_clashes} new clashes`
        : (available ? 'not measured' : 'unavailable')));
      paths.append(row);
    }
    // What the path on screen right now costs, in the measuring module's own
    // sentence. This is the line that changes when the toggle is pressed.
    const here = quality && quality[morph.method];
    if (here && here.note) now.append(el('div', null, `This path: ${here.note}`));
    else if (!morph.transition) {
      now.append(el('div', null, 'This path is a straight line between the two states, atom '
        + 'by atom: there was no decomposition to follow screw axes from.'));
    }
    if (quality && quality.verdict) {
      verdict.append(el('div', null, quality.verdict));
    } else {
      verdict.append(el('div', null, 'The two paths were not measured against each other, so '
        + 'there is no number here to prefer one by.'));
    }
    caveat.append(el('div', null, 'Both ends are measured structures. Everything between them '
      + 'is a geometric construction: not a trajectory, no timescale, no order of events. A '
      + 'real transition may go round another way or through an intermediate neither endpoint '
      + 'shows, and nothing here would know.'));
  });

  // The fraction changes sixty times a second while Play runs; the paths, the
  // numbers and the caveat do not. Two listeners rather than one, so playing
  // does not rebuild half a panel per frame.
  app.on('motion', draw);
  app.on('morph', drawFraction);
  app.on('structures', draw);
  draw();
  return node;
}

/* ------------------------------------------------------------ what to show */

function viewSection(app, shift) {
  const problem = el('div.sel-error');
  const colour = el('select.rep-select.wide.shift-colour', {
    title: 'How the structure is coloured while the shift is on screen',
    onchange: (event) => { shift.update({ colorBy: event.target.value }); draw(); },
  }, COLOUR_BY.map((entry) => el('option', { value: entry.id }, entry.label)));
  const axis = el('input.shift-axis', {
    type: 'checkbox', checked: true,
    onchange: (event) => { shift.update({ showAxis: event.target.checked }); draw(); },
  });
  const only = el('input.shift-only', {
    type: 'checkbox', checked: true,
    onchange: (event) => { shift.update({ onlyCompared: event.target.checked }); draw(); },
  });
  const legend = el('div.shift-legend');
  const notes = el('div.hint');

  const node = section('Show',
    el('div.row.tight', null, el('span.muted.opt', null, 'colour'), colour),
    el('label.check', null, axis, 'hinge axis'),
    el('label.check', { title: 'The other state, and any crystallographic copy, are hidden '
      + 'while the shift is on screen. They are not in the comparison, and the superposition '
      + 'moves them as a block — which is not a motion but reads as one.' },
    only, 'only what was compared'),
    legend, notes, problem);

  const draw = safely(problem, () => {
    const morph = liveMorph(app);
    node.hidden = app.landscapeKind !== 'twostate' || !morph;
    if (node.hidden) {
      shift.follow();
      return;
    }
    if (colour.value !== shift.state.colorBy) colour.value = shift.state.colorBy;
    axis.checked = shift.state.showAxis;
    only.checked = shift.state.onlyCompared;
    shift.follow();

    clear(legend);
    clear(notes);
    if (shift.state.colorBy === 'displacement') {
      const stops = DISPLACEMENT_STOPS.map((hex) => hexString(hex)).join(', ');
      const coloring = shift.coloringFor(morph);
      legend.append(el('div.mut-ramp', {
        style: { background: `linear-gradient(90deg, ${stops})` },
      }));
      legend.append(el('div.mut-scale', null,
        el('span', null, '0 Å'),
        el('span.muted', null, `furthest ${fixed(coloring.largest, 1)} Å`),
        el('span', null, `${coloring.top}+ Å`)));
      notes.append(el('div', null, 'Ångströms travelled, on a fixed scale that does not '
        + 'stretch to this pair: a shift whose largest motion is 2 Å stays pale, which is the '
        + 'point. Grey is a residue that was never paired — not measured is not the same as '
        + 'did not move.'));
    } else if (shift.state.colorBy === 'domains') {
      notes.append(el('div', null, 'One colour per rigid part, matching the swatches above; '
        + 'the part that holds still is blue. Grey is anything in no rigid part — the linker, '
        + 'and any chain that was not compared.'));
    }
    if (shift.state.showAxis) {
      const motions = (morph.decomposition && morph.decomposition.motions) || [];
      notes.append(el('div', null, motions.length
        ? `${motions.length === 1 ? 'One rod' : `${motions.length} rods`} through the `
          + 'molecule: each moving part\'s own screw axis, with the angle it turns through. '
          + 'Any point on the line is as correct; it is drawn through the middle so it is in '
          + 'the picture.'
        : 'No axis to draw: nothing here turns about one.'));
    }
  });

  // No 'morph' here on purpose: nothing in this section depends on the
  // fraction, and rebuilding the legend per frame would mean rebuilding the
  // per-residue arrays behind it per frame too.
  app.on('motion', draw);
  app.on('structures', draw);
  app.on('settings', () => {
    // Somebody changed the colour menu in the toolbar. Follow it rather than
    // claiming the scene is painted by something it is not -- but only while
    // there is a shift on screen: restoring the scheme when a morph is cleared
    // would otherwise leave the panel set to "leave alone" for the next pair.
    if (!liveMorph(app)) return;
    const scheme = app.settings.colorScheme;
    const mine = scheme === 'domains' || scheme === 'displacement';
    if (mine && shift.state.colorBy !== scheme) shift.state.colorBy = scheme;
    else if (!mine && shift.state.colorBy !== 'none') shift.state.colorBy = 'none';
    if (colour.value !== shift.state.colorBy) colour.value = shift.state.colorBy;
  });
  draw();
  return node;
}

/* --------------------------------------------------------- rotor and axle */

function rotationPanel(app) {
  return forKind(app, 'rotation',
    el('div', null, componentSection(app), scanSection(app)));
}

function componentSection(app) {
  const status = el('div.hint');
  const rows = el('div');

  const node = section('Rotor and axle',
    el('div.row.tight', null,
      el('button.btn.small.go', {
        title: 'Split the active structure into two parts: two different molecules where '
          + 'there are two, otherwise one subunit against the rest of its own ring. A guess, '
          + 'and usually the right one — change it with From selection.',
        onclick: () => {
          const guess = app.guessComponents();
          if (!guess) app.emit('error', app.motionSplitProblem()
            || 'That structure cannot be split into two parts automatically — pick the '
               + 'chains yourself with From selection.');
        },
      }, 'Guess from molecules'),
      el('button.btn.small', {
        title: 'Forget both',
        onclick: () => app.clearComponents(),
      }, 'Clear')
    ),
    rows, status
  );

  const draw = () => {
    clear(rows);
    for (const [which, label, hint] of [
      ['rotor', 'Rotor', 'The part that turns'],
      ['axle', 'Axle', 'The part it turns against'],
    ]) {
      const chains = app.componentChains(which);
      rows.append(el('div.row.tight', null,
        el('span.muted.opt', { title: hint }, label),
        el('button.btn.small', {
          title: `Use the selected chains as the ${which}`,
          onclick: () => app.setComponentFromSelection(which),
        }, 'From selection'),
        el('span.mono.muted', {
          title: chains.join(' ') || 'nothing chosen',
        }, chains.length
          ? `${chains.length} chain${chains.length === 1 ? '' : 's'}: ${summarise(chains)}`
          : '—')
      ));
    }

    const problem = app.motionSplitProblem();
    const blockers = app.motionBlockers();
    if (problem) status.textContent = problem;
    else if (blockers.length) {
      status.textContent = 'Press Guess, or alt-click a chain and press From selection — '
        + `${blockers.join('; ')}.`;
    } else {
      status.textContent = 'Both parts chosen. The axis is measured from them where they '
        + 'have the symmetry for it, and chosen above where they do not.';
    }
  };

  app.on('motion', draw);
  app.on('structures', draw);
  app.on('selection', draw);
  draw();
  return node;
}

function summarise(chains) {
  return chains.length <= 6 ? chains.join(' ') : `${chains.slice(0, 5).join(' ')} +${chains.length - 5}`;
}

/* ------------------------------------------------------------------ the scan */

function scanSection(app) {
  const status = el('div.hint');
  const error = el('div.sel-error');
  const progress = el('div.scan-bar', null, el('i'));

  const stepSelect = el('select.rep-select', {
    title: 'How finely to sample the turn. Courbet et al. sampled every 45 degrees; 5 is '
      + 'fine enough to resolve lesser minima and still well under a minute for two '
      + 'components of a few thousand atoms.',
    onchange: (event) => app.updateMotion({ step: Number(event.target.value) }),
  }, STEPS.map((step) => el('option', { value: step, selected: step === app.motion.step },
    `${step}°  (${360 / step} points)`)));

  const axisSelect = el('select.rep-select.wide', {
    title: 'Which rotation to scan. Measured reads the axis off whatever symmetry the two '
      + 'parts have, which is right for a rotor on an axle and meaningless for a complex '
      + 'with none — there, the line joining the two centres is the turn that keeps them '
      + 'in contact.',
    onchange: (event) => app.updateMotion({ axis: event.target.value }),
  }, AXIS_MODES.map((mode) => el('option', {
    value: mode.id, selected: mode.id === app.motion.axis,
  }, mode.label)));

  const backendSelect = el('select.rep-select.wide', {
    title: 'What scores the interface at each angle',
    onchange: (event) => app.updateMotion({ backend: event.target.value }),
  });

  const backendNote = el('div.hint', { hidden: true });

  const riseInput = el('input.sel-input', {
    type: 'number', min: 0, max: 20, step: 0.5, value: app.motion.rise, style: { width: '56px' },
    title: 'Also slide the rotor along the axis by up to this many Angstroms either way, '
      + 'making a two-dimensional landscape. Zero means rotation only. Every step multiplies '
      + 'the work, so start at zero.',
    onchange: (event) => app.updateMotion({ rise: Math.max(0, Number(event.target.value) || 0) }),
  });

  const scanButton = el('button.btn.small.go', {
    onclick: async () => {
      error.textContent = '';
      try {
        await app.submitScan();
      } catch (problem) {
        error.textContent = problem.message;
      }
    },
  }, 'Scan');

  const cancelButton = el('button.btn.small', {
    title: 'Stop it. What has been computed is kept, and scanning again resumes from there.',
    onclick: () => app.cancelScan(),
  }, 'Stop');

  const node = section('Scan',
    el('div.row.tight', null, el('span.muted.opt', null, 'axis'), axisSelect),
    el('div.row.tight', null, el('span.muted.opt', null, 'step'), stepSelect),
    el('div.row.tight', null, el('span.muted.opt', null, 'score by'), backendSelect),
    backendNote,
    el('div.row.tight', null, el('span.muted.opt', null, 'rise ±'), riseInput,
      el('span.muted', null, 'Å')),
    el('div.row.tight', null, scanButton, cancelButton),
    progress, status, error
  );

  const draw = () => {
    const scan = app.landscape;
    const blockers = app.motionBlockers();
    const running = scan && ['queued', 'running'].includes(scan.status);
    scanButton.disabled = blockers.length > 0 || running;
    scanButton.title = blockers.length ? `Cannot scan: ${blockers.join('; ')}` : 'Run the scan';
    cancelButton.hidden = !running;

    if (app.scanBackends) {
      clear(backendSelect);
      for (const backend of app.scanBackends) {
        // Where it runs is on the label, because it is the difference between
        // a scan that happens now and one that needs a server and an account.
        const where = backend.where === 'browser' ? ' — here' : ' — server';
        backendSelect.append(el('option', {
          value: backend.id,
          selected: backend.id === app.motion.backend,
          disabled: !backend.available,
          title: backend.why || (backend.where === 'browser'
            ? `${backend.label}, in ${backend.unit}. Computed in this browser — nothing is `
              + 'uploaded and no account is needed.'
            : `${backend.label}, in ${backend.unit}. Runs on the Python server.`),
        }, backend.available ? backend.label + where : `${backend.label} — unavailable`));
      }
      backendSelect.value = app.motion.backend;
      const chosen = app.scanBackends.find((b) => b.id === app.motion.backend);
      if (chosen && !chosen.available) error.textContent = chosen.why;
      else if (chosen && chosen.where === 'server' && app.scanUnsupported) {
        error.textContent = app.scanUnsupported;
      }
      // Said once, under the menu, rather than left to be inferred from a
      // menu with one entry in it.
      backendNote.textContent = app.scanServerless || '';
      backendNote.hidden = !app.scanServerless;
    }
    // Every step of rise multiplies the work by one more whole turn, so say
    // what has actually been asked for rather than leaving it to be discovered.
    axisSelect.value = app.motion.axis;
    const rises = (Math.floor(Number(app.motion.rise) / (Number(app.motion.riseStep) || 1)) * 2) + 1;
    riseInput.title = Number(app.motion.rise) > 0
      ? `A two-dimensional scan: ${rises} heights at every angle, so ${rises}x the work. `
        + 'The curve shows the best height at each angle.'
      : 'Also slide the rotor along the axis by up to this many Angstroms either way, '
        + 'making a two-dimensional landscape. Zero means rotation only.';

    progress.hidden = !scan || !scan.total;
    if (scan && scan.total) {
      const done = Math.min(1, (scan.progress || 0) / scan.total);
      progress.firstChild.style.width = `${(done * 100).toFixed(1)}%`;
      progress.classList.toggle('running', !!running);
    }

    if (!scan) {
      status.textContent = blockers.length ? '' : (app.motion.backend === 'geometric'
        ? 'Ready. The geometric scan runs in this browser — nothing is uploaded, and a '
          + 'whole turn takes about a second.'
        : 'Ready. An identical scan is never run twice — the result is named after what '
          + 'went into it.');
      return;
    }
    const mark = STATUS_MARK[scan.status] || '·';
    const counted = scan.total ? ` ${scan.progress}/${scan.total} angles` : '';
    const ran = scan.where === 'browser' ? ' · in this browser' : '';
    status.textContent = `${mark} ${scan.status}${counted} · ${fixed(scan.elapsed, 1)}s${ran}`;
    error.textContent = scan.error || error.textContent;
  };

  app.on('motion', draw);
  api.ready.then(draw);
  draw();
  return node;
}

/* ------------------------------------------------------ the unfolding panel */

const PARTITIONS = [1, 3, 5];

function openingPanel(app) {
  const status = el('div.hint');
  const error = el('div.sel-error');
  const progress = el('div.scan-bar', null, el('i'));
  const chainRow = el('div.row.tight');

  const modelSelect = el('select.rep-select.wide', {
    title: 'What produces the free energy at each residue',
    onchange: (event) => app.updateOpening({ model: event.target.value }),
  });

  const partitionSelect = el('select.rep-select', {
    title: 'The chain is cut into folding units at its secondary structure boundaries, so '
      + 'every residue in a unit gets that unit\'s answer. Repeating the whole calculation '
      + 'with the boundaries shifted and averaging gives each residue a stability of its '
      + 'own. Each pass costs as much as the first.',
    onchange: (event) => app.updateOpening({ partitions: Number(event.target.value) }),
  }, PARTITIONS.map((count) => el('option', { value: count },
    count === 1 ? 'unit boundaries only' : `${count} shifted passes`)));

  const runButton = el('button.btn.small.go', {
    onclick: async () => {
      error.textContent = '';
      try {
        await app.runOpening();
      } catch (problem) {
        error.textContent = problem.message;
      }
    },
  }, 'Compute');

  const cancelButton = el('button.btn.small', {
    title: 'Stop it',
    onclick: () => app.cancelOpening(),
  }, 'Stop');

  const node = section('Unfolding landscape',
    chainRow,
    el('div.row.tight', null, el('span.muted.opt', null, 'model'), modelSelect),
    el('div.row.tight', null, el('span.muted.opt', null, 'detail'), partitionSelect),
    el('div.row.tight', null, runButton, cancelButton),
    progress, status, error
  );

  const draw = () => {
    const scan = app.openingScan;
    const running = scan && ['queued', 'running'].includes(scan.status);
    const blockers = app.openingBlockers().filter((reason) => !reason.includes('already'));
    runButton.disabled = blockers.length > 0 || running;
    runButton.title = blockers.length ? `Cannot compute: ${blockers.join('; ')}` : 'Run it';
    cancelButton.hidden = !running;

    clear(modelSelect);
    for (const model of app.openingModels()) {
      modelSelect.append(el('option', {
        value: model.id,
        selected: model.id === app.opening.model,
        title: model.id === 'contacts'
          ? 'Protection factor from the packing and hydrogen bonding at each amide, with two '
            + 'coefficients from the hydrogen-exchange literature. Milliseconds, any size of '
            + 'protein, and the model whose output has been checked against a known answer.'
          : 'A partial unfolding ensemble: the chain is cut into units, every combination of '
            + 'open and closed is given a free energy from its buried surface, and each '
            + 'segment\'s opening energy comes out of that. Seconds. It also says which '
            + 'segment gives way first and how cooperative the domain is.',
      }, model.label));
    }
    modelSelect.value = app.opening.model;
    partitionSelect.value = String(app.opening.partitions);
    // Shifting boundaries is an ensemble-model idea; the contact model already
    // answers per residue and has nothing to average.
    partitionSelect.disabled = app.opening.model !== 'ensemble';

    clear(chainRow);
    const domain = app.openingDomain();
    chainRow.append(
      el('span.muted.opt', { title: 'Which chain the landscape is about' }, 'chain'),
      el('button.btn.small', {
        title: 'Use the selected chain',
        onclick: () => app.setOpeningFromSelection(),
      }, 'From selection'),
      el('button.btn.small', {
        title: 'Back to the longest protein chain',
        onclick: () => app.updateOpening({ chains: null }),
        disabled: !app.opening.chains,
      }, 'Longest'),
      el('span.mono.muted', null, domain
        ? `${domain.chains.join(' ')} · ${domain.residues.length} res`
        : '—')
    );

    progress.hidden = !running;
    if (running) {
      progress.firstChild.style.width = `${((scan.progress || 0) * 100).toFixed(0)}%`;
      progress.classList.add('running');
    }

    if (blockers.length) { status.textContent = blockers.join('; '); return; }
    if (!scan) {
      status.textContent = app.opening.model === 'contacts'
        ? 'Ready. Runs in this browser in a few milliseconds — nothing is uploaded.'
        : 'Ready. A few hundred surface-area calculations, so a second or so for a small '
          + 'domain and longer for a long chain.';
      return;
    }
    const mark = STATUS_MARK[scan.status] || '·';
    status.textContent = `${mark} ${scan.status} · ${fixed(scan.elapsed, 2)}s · `
      + `${scan.request.residues} residues, ${scan.model.label.toLowerCase()}`;
    error.textContent = scan.error || error.textContent;
  };

  app.on('motion', draw);
  app.on('structures', draw);
  app.on('selection', draw);
  draw();
  return forKind(app, 'opening', node);
}

function openingReadout(app) {
  const list = el('dl.kv');
  const notes = el('div.hint');
  const node = section('What the curve says', list, notes);

  const draw = () => {
    clear(list);
    clear(notes);
    const result = app.openingResult();
    node.hidden = app.landscapeKind !== 'opening' || !result;
    if (node.hidden) return;

    const add = (key, value, title) => {
      if (value === null || value === undefined || value === '') return;
      list.append(el('dt', { title: title || '' }, key), el('dd', { title: title || '' }, value));
    };

    add('dG open', `${format(result.lowest)} to ${format(result.highest)} kcal/mol`,
      'The free energy of opening the local structure at a residue. This is what hydrogen-'
      + 'deuterium exchange measures, so these are predictions of a measurable number and '
      + 'not scores in arbitrary units. Real values run from under 1 to about 10.');
    add('median', `${format(result.median)} kcal/mol`);
    add('cooperativity', fixed(result.cooperativity, 2),
      'The fraction of the chain within one kcal/mol of the median. Near one is a domain '
      + 'that comes apart all at once; a low number is a domain with pieces that breathe '
      + 'independently of the rest. This is the quantity the HDX survey found to differ '
      + 'between domains sharing a fold and even a global stability.');
    if (result.global_dG !== null && result.global_dG !== undefined) {
      add('global dG', `${format(result.global_dG)} kcal/mol`,
        'What the ensemble makes of unfolding the whole chain. The weakest number here: '
        + 'across ten proteins it was not fitted to, this is out by about 9 kcal/mol RMS, '
        + 'because it is a small difference between two terms of ninety. Read it as an '
        + 'order of magnitude. The ordering above does not depend on it.');
    }
    if (result.native_fraction !== null && result.native_fraction !== undefined) {
      add('native', `${(result.native_fraction * 100).toFixed(0)}%`,
        'How much of the ensemble is the fully folded state. A real folded protein is above '
        + '95%; well below that means the energy function has this one coming apart, and the '
        + 'segment energies should be read as an ordering only.');
    }
    if (result.opens_first) {
      add('opens first', `${result.opens_first.label} (${format(result.opens_first.open_alone)})`,
        'The segment with the lowest opening energy — the first thing to give way, and the '
        + 'place to put a stabilising mutation.');
    }
    if (result.prolines) {
      add('no data', `${result.prolines} proline${result.prolines === 1 ? '' : 's'}`,
        'A proline has no backbone amide hydrogen, so it has nothing to exchange and no '
        + 'dG_open. Left as a gap in the curve rather than drawn as a zero.');
    }

    if (result.soft_segments && result.soft_segments.length) {
      notes.append(el('div', null, 'Least protected: '
        + result.soft_segments.map((seg) => `${seg.from}–${seg.to}`).join(', ')
        + '. These are the runs that open well before the rest of the fold does.'));
    }
    if (result.units && result.units.length) {
      notes.append(el('div', null, `Opening order: `
        + result.units.slice(0, 5).map((unit) => unit.label).join(' → ')
        + (result.units.length > 5 ? ' → …' : '') + '.'));
    }
    if (result.model === 'contacts') {
      notes.append(el('div', null, 'Scored from the packing and hydrogen bonding at each '
        + 'amide. It predicts how protected a residue is; it has no notion of segments '
        + 'opening together, so it cannot tell you whether the domain is cooperative. '
        + 'Switch to the ensemble model for that.'));
    }
    if (result.residual > 0.05) {
      notes.append(el('div', null,
        `${(result.residual * 100).toFixed(0)}% of the ensemble is in the most-open states `
        + 'that were enumerated, which means the states beyond them are not negligible and '
        + 'the truncation is showing. Treat the numbers as an ordering.'));
    }
    if (result.native_is_minimum === false) {
      notes.append(el('div', null, 'The energy function does not make the fully folded '
        + 'structure the most stable state of this chain. That is a result about the model, '
        + 'not about the protein — read the ordering and ignore the absolute values.'));
    }
    notes.append(el('div', null, 'The viewport is coloured by this curve: red opens easily, '
      + 'blue only when the whole chain does. Dragging the cursor sweeps the energy through '
      + 'the structure.'));
  };

  app.on('motion', draw);
  app.on('structures', draw);
  draw();
  return node;
}

/* -------------------------------------------------------------- the numbers */

function readoutSection(app) {
  const list = el('dl.kv');
  const notes = el('div.hint');
  // The one number here that validates the scorer rather than describing the
  // assembly, so it leads rather than sitting eighth in a list of eight. For a
  // deposited structure the pose in the file is the one nature picked: a scorer
  // worth anything puts it at or near the bottom of its own landscape, and a
  // poor rank is a result about the scoring function, not about the protein.
  const verdict = el('div.plot-verdict', { hidden: true });
  const node = section('What the curve says', verdict, list, notes);

  const draw = () => {
    clear(list);
    clear(notes);
    verdict.hidden = true;
    const scan = app.landscape;
    const descriptors = scan && scan.descriptors;
    const axis = scan && scan.axis;
    node.hidden = app.landscapeKind !== 'rotation' || !descriptors || !descriptors.complete;
    if (node.hidden) return;

    const add = (key, value, title) => {
      if (value === null || value === undefined || value === '') return;
      list.append(el('dt', { title: title || '' }, key), el('dd', { title: title || '' }, value));
    };

    // The axis first, because every other number is measured about it and a bad
    // one invalidates all of them.
    if (axis) {
      add('axis', axis.source || 'given',
        'Everything below is measured about this. A scan about the wrong axis is a curve '
        + 'that means nothing while looking perfectly reasonable.');
      const folds = [];
      if (axis.rotor_fold > 1) folds.push(`rotor C${axis.rotor_fold}`);
      if (axis.axle_fold > 1) folds.push(`axle C${axis.axle_fold}`);
      if (folds.length) add('symmetry', folds.join(', '), 'Measured from each component by '
        + 'superposing a chain onto its symmetry mates');
      if (axis.agreement !== null && axis.agreement !== undefined) {
        add('axis agree', `${fixed(axis.agreement, 2)}°`,
          'Angle between the axis the rotor implies and the axis the axle implies. A large '
          + 'number means the two parts do not share an axis and the scan is not measuring '
          + 'what it claims to.');
      }
    }

    add('period', `${fixed(descriptors.period, 1)}°`,
      'The spacing the curve actually repeats at, taken as the common divisor of every '
      + 'frequency carrying power — not the strongest frequency, which is the shape of one '
      + 'well rather than the spacing of them.');
    if (descriptors.expected_period) {
      // Three outcomes, not two. A scan too coarse to carry the frequency has
      // not failed the check, it has not run it — and a ✕ there would read as
      // the assembly disagreeing with its own symmetry.
      const verdict = !descriptors.period_resolvable ? ' — too coarse to check'
        : (descriptors.period_matches_symmetry ? ' ✓' : ' ✕');
      add('symmetry says', `${fixed(descriptors.expected_period, 1)}°${verdict}`,
        'What symmetry forces the period to be: 360 over the lowest common multiple of the '
        + 'two folds. This is a prediction the scan has to meet, not something read off it.');
    }
    add('wells', `${descriptors.deep_count} deep`
      + (descriptors.lesser_count ? `, ${descriptors.lesser_count} lesser` : ''),
      `Split at a prominence of ${fixed(descriptors.prominence_threshold, 2)}, a tenth of the `
      + 'range');
    add('barrier', fixed(descriptors.barrier_mean, 2), 'Mean height to climb out of a well, '
      + 'going forwards');
    add('depth range', fixed(descriptors.range, 2), 'Highest point minus lowest');
    add('asymmetry', descriptors.asymmetry === null ? '—' : fixed(descriptors.asymmetry, 3),
      'Forward barrier against reverse, averaged over the wells, from -1 to 1. Zero is a '
      + 'rotor equally happy to turn either way; away from zero is ratchet-like.');
    if (descriptors.deposited) {
      const { rank, of, is_minimum: isMinimum } = descriptors.deposited;
      add('as loaded', `rank ${rank} of ${of}${isMinimum ? ', in a well' : ''}`,
        'Where the orientation you loaded sits in its own landscape. For an experimental '
        + 'structure this is the one check that needs no reference curve: the deposited pose '
        + 'should be at or near the bottom, and a poor rank is a result about the scorer.');

      // Stated as a verdict, not just a rank. The three bands are the honest
      // reading: at the bottom the scorer agrees with the structure, in the
      // top tenth it is at least close, and below that the curve is evidence
      // about the scoring function.
      const share = of > 1 ? (rank - 1) / (of - 1) : 0;
      const tone = rank === 1 ? 'good' : (share <= 0.1 ? 'fair' : 'poor');
      const says = rank === 1
        ? `The orientation you loaded is the best of all ${of} scored`
        : (share <= 0.1
          ? `The orientation you loaded ranks ${rank} of ${of} — within the top tenth`
          : `The orientation you loaded ranks ${rank} of ${of}`);
      const because = rank === 1
        ? `${isMinimum ? ', and sits in a well' : ''}. The scorer agrees with the structure.`
        : (share <= 0.1
          ? '. Close enough to call the scorer consistent with the structure.'
          : '. For a deposited structure that is a result about the scorer rather than '
            + 'about the assembly — read the depths with that in mind.');
      clear(verdict);
      verdict.className = `plot-verdict ${tone}`;
      verdict.append(el('b', null, 'as loaded'), document.createTextNode(` ${says}${because}`));
      verdict.hidden = false;
    }

    // The derivatives, after the shape of the curve and before the caveats
    // about it. A torque and a stiffness are what a mechanism is specified in,
    // and they are the same curve read one and two times differentiated -- so
    // they belong beside it rather than in a tab of their own.
    const moves = scan && scan.mechanics;
    if (moves && moves.complete) {
      // Always spelt out, including when it is `a.u.` -- a bare "176.49/°" is a
      // number with no unit on it, which is the one thing nothing here prints.
      const u = ` ${moves.unit}`;
      add('torque', `${fixed(moves.peak_torque, 4)}${u}/°`,
        `The steepest the curve gets — minus its slope, at ${fixed(moves.peak_torque_angle, 1)}°. `
        + 'This is what pushes the rotor back towards a well, and in a rigid scan it is an '
        + 'upper bound: nothing here can move a side chain out of the way.');
      if (moves.stroke !== null) {
        add('step', `${fixed(moves.stroke, 1)}° × ${moves.steps_per_turn}`,
          'How far round it is from one deep well to the next, and how many of them there are '
          + 'in a turn. For a stepper this is the step size.');
      }
      if (moves.work_per_step !== null) {
        add('work / step', `${fixed(moves.work_per_step, 3)}${u}`,
          'What it costs to leave a deep well — the mean prominence. Whatever drives this '
          + 'mechanism has to deliver at least this much per step.');
      }
      if (moves.mean_stiffness !== null) {
        add('stiffness', `${fixed(moves.mean_stiffness, 5)}${u}/°²`,
          'Curvature at the bottom of a well: the torsional spring constant. A stiff well '
          + 'holds its orientation; a soft one lets it rattle.');
      }
      const axial = moves.axial;
      if (axial && axial.complete) {
        add('axial force', `${fixed(axial.force_peak, 4)}${u}/Å`,
          `Along the axis rather than about it, read at ${fixed(axial.at_angle, 1)}° — the best `
          + 'angle in the scan. This is the piston coordinate: minus the slope of the score '
          + 'against the slide.');
        add('travel', `${fixed(axial.travel, 2)} Å`,
          `How far it slides from the bottom before paying ${fixed(axial.travel_threshold, 3)}, `
          + 'a tenth of the depth range. The stroke of a linear joint, as far as this scan '
          + 'can resolve it.');
        if (axial.stiffness !== null) {
          add('axial stiffness', `${fixed(axial.stiffness, 4)}${u}/Å²`,
            'Curvature along the axis: the spring constant of the slide.');
        }
      }
      if (moves.physical) {
        add('in pN nm', `${fixed(moves.physical.torque_peak_pn_nm, 2)} pN nm/rad`,
          `${moves.physical.note}. Only available because this scan was scored in kcal/mol; `
          + 'the geometric backend has no units to convert.');
        if (moves.physical.axial_force_peak_pn !== null) {
          add('in pN', `${fixed(moves.physical.axial_force_peak_pn, 1)} pN`,
            'The axial force in piconewtons, which is the unit a single-molecule experiment '
            + 'would report it in.');
        }
      }
    }

    if (axis && axis.measured === false) {
      notes.append(el('div', null, 'This assembly has no symmetry to measure an axis from, '
        + `so the scan turned the rotor about ${axis.source}. That is a real degree of `
        + 'freedom and the curve is a real measurement of it, but it is a choice rather '
        + 'than a property of the structure — and symmetry forces no period here, so there '
        + 'is nothing to check the curve against.'));
    }
    if (descriptors.period_note) {
      notes.append(el('div', null, `Period: ${descriptors.period_note}.`));
    }
    if (descriptors.asymmetry === null && descriptors.asymmetry_note) {
      notes.append(el('div', null, `Asymmetry: ${descriptors.asymmetry_note}.`));
    }
    if (descriptors.clash_free_fraction < 0.5) {
      notes.append(el('div', null,
        `Only ${Math.round(descriptors.clash_free_fraction * 100)}% of the turn is clash-free. `
        + 'This assembly is interdigitated rather than free to rotate, so most of the curve is '
        + 'a steric wall and the well depths below are not comparable to a design that turns.'));
    }
    if (moves && moves.complete && !moves.physical) {
      notes.append(el('div', null, `Mechanics: ${moves.note} `
        + 'The step and the travel are lengths and angles, so those are real either way.'));
    }
    if (moves && moves.axial && moves.axial.complete && moves.axial.clipped) {
      notes.append(el('div', null, `Travel: ${moves.axial.note}.`));
    }
    if (scan.backend && scan.backend.id === 'geometric') {
      notes.append(el('div', null, 'Scored on geometry — buried area, overlap and gap, in '
        + 'arbitrary units. It finds the orientations that pack well. It is not a force field '
        + 'and these are not binding energies.'));
    }
  };

  app.on('motion', draw);
  draw();
  return node;
}

/* --------------------------------------------------------------- the strip */

/**
 * The plot, docked under the viewport.
 *
 * It lives inside the viewport rather than in the panel grid so that adding it
 * cannot disturb the three-column layout -- the same reason the labels and the
 * loading spinner are positioned in there. It is not present until there is a
 * curve to draw, because an empty chart taking a fifth of the viewport is worse
 * than no chart.
 */
function createStrip(app, strip) {
  const canvas = el('div.plot-area');
  const title = el('span.plot-title');
  const cursorLabel = el('span.mono.plot-angle');

  // One plot, two landscapes. Which one it is showing decides what a scrub
  // means -- turning the rotor, or moving along the chain -- so every control
  // in here asks `app.landscapeKind` rather than assuming.
  const showing = () => (app.landscapeKind === 'opening'
    ? (app.openingResult() ? 'opening' : null)
    : (app.landscape && app.landscape.points && app.landscape.points.length ? 'rotation' : null));

  const plot = new LandscapePlot(canvas, {
    onScrub: (value) => {
      if (app.landscapeKind === 'opening') app.setOpeningCursor(value);
      else app.setRotorAngle(value);
    },
  });

  // The second dimension, when there is one. Hidden for a rotation-only scan
  // rather than drawn one row tall, and never shown for the opening landscape,
  // which has no height axis to have.
  const riseArea = el('div.risemap-area', { hidden: true });
  const riseMap = new RiseMap(riseArea);

  const slider = el('input.plot-slider', {
    type: 'range', min: 0, max: 359, step: 1, value: 0,
    oninput: (event) => {
      if (app.landscapeKind === 'opening') app.setOpeningCursor(Number(event.target.value));
      else app.setRotorAngle(Number(event.target.value));
    },
  });

  const stepBy = (delta) => {
    if (showing() === 'opening') {
      app.setOpeningCursor(app.openingCursor + delta);
      return;
    }
    const points = (app.landscape && app.landscape.points) || [];
    if (!points.length) return;
    const angles = [...new Set(points.map((p) => p.angle))].sort((a, b) => a - b);
    const here = angles.indexOf(app.rotorAngle);
    const next = angles[((here < 0 ? 0 : here) + delta + angles.length) % angles.length];
    app.setRotorAngle(next);
  };

  /** Next feature of interest: a deep well, or the next soft segment. */
  const jump = (delta) => {
    if (showing() === 'opening') {
      const result = app.openingResult();
      // The segment boundaries are the interesting places on this curve: a
      // step between two stability tiers is where one structural element ends
      // and a less stable one begins.
      const edges = [...new Set(result.points
        .filter((point, index) => index === 0
          || point.score !== result.points[index - 1].score)
        .map((point) => point.index))].sort((a, b) => a - b);
      if (!edges.length) return;
      const ahead = delta > 0
        ? edges.find((i) => i > app.openingCursor)
        : [...edges].reverse().find((i) => i < app.openingCursor);
      app.setOpeningCursor(ahead === undefined ? edges[delta > 0 ? 0 : edges.length - 1] : ahead);
      return;
    }
    const minima = ((app.landscape || {}).descriptors || {}).minima || [];
    const deep = minima.filter((m) => m.deep).map((m) => m.angle).sort((a, b) => a - b);
    if (!deep.length) return;
    const ahead = delta > 0
      ? deep.find((a) => a > app.rotorAngle + 1e-6)
      : [...deep].reverse().find((a) => a < app.rotorAngle - 1e-6);
    app.setRotorAngle(ahead === undefined ? deep[delta > 0 ? 0 : deep.length - 1] : ahead);
  };

  const prevJump = el('button.btn.small.ghost', { onclick: () => jump(-1) }, '\u27e8\u27e8');
  const prevStep = el('button.btn.small.ghost', { onclick: () => stepBy(-1) }, '\u27e8');
  const nextStep = el('button.btn.small.ghost', { onclick: () => stepBy(1) }, '\u27e9');
  const nextJump = el('button.btn.small.ghost', { onclick: () => jump(1) }, '\u27e9\u27e9');
  const resetButton = el('button.btn.small.ghost', {
    onclick: () => {
      if (app.landscapeKind === 'opening') app.setOpeningCursor(0);
      else app.setRotorAngle(0);
    },
  }, 'Reset');

  strip.append(
    el('div.plot-head', null,
      title,
      el('span.group.right', null,
        prevJump, prevStep, cursorLabel, nextStep, nextJump, resetButton,
        el('button.icon', {
          title: 'Hide the landscape', onclick: () => { strip.hidden = true; app.viewer.resize(); },
        }, '\u00d7')
      )),
    canvas,
    riseArea,
    el('div.plot-foot', null, slider)
  );
  strip.hidden = true;

  const draw = () => {
    const kind = showing();
    const had = !strip.hidden;
    strip.hidden = !kind;
    if (had !== !strip.hidden) app.viewer.resize();
    if (strip.hidden) return;

    if (kind === 'opening') {
      const scan = app.openingScan;
      const result = app.openingResult();
      const axis = sequenceAxis(result.points);
      title.textContent = `${scan.request.name} chain ${scan.request.chains.join(' ')} \u2014 `
        + `${result.count} residues, ${scan.model.label.toLowerCase()}`;
      const here = result.points[app.openingCursor];
      plot.setData({
        points: result.points,
        minima: [],
        label: result.label,
        unit: result.unit,
        axis,
        threshold: here ? here.score : null,
        empty: 'No landscape yet \u2014 press Compute.',
        describe: (point) => [
          ['residue', `${point.name} ${point.seq}`],
          ['chain', point.chain],
          [result.label, point.score === null ? 'no amide'
            : `${format(point.score)} ${result.unit}`],
          ['structure', SS_LABEL[point.ss] || ''],
          ['contacts', point.contacts === undefined ? null : String(point.contacts)],
        ],
      });
      riseArea.hidden = true;
      strip.classList.remove('has-rise');
      prevJump.title = 'Previous segment boundary';
      nextJump.title = 'Next segment boundary';
      prevStep.title = 'Previous residue';
      nextStep.title = 'Next residue';
      resetButton.title = 'Back to the start of the chain';
      slider.title = 'Sweep along the chain. Everything that opens more easily than the '
        + 'residue under the cursor is coloured as open in the viewport.';
      slider.max = String(Math.max(0, result.points.length - 1));
      drawCursor();
      return;
    }

    const scan = app.landscape;
    const points = scan.points || [];
    const descriptors = scan.descriptors || {};
    const backend = scan.backend || {};
    title.textContent = `${(scan.request && scan.request.name) || 'Landscape'} \u2014 `
      + `${scan.progress}/${scan.total} angles`
      + (descriptors.period ? `, period ${fixed(descriptors.period, 1)}\u00b0` : '');
    plot.setData({
      points,
      minima: descriptors.minima || [],
      label: backend.label || 'score',
      unit: backend.unit || '',
      period: descriptors.period || 0,
      total: scan.total || points.length,
      axis: ANGLE_AXIS,
      empty: 'No landscape yet \u2014 choose a rotor and an axle, then Scan.',
    });
    // A scan with `rise ±` set scored a surface; the curve above plots the best
    // height at each angle, and this is the rest of it.
    const grid = riseGrid(points);
    const hadRise = !riseArea.hidden;
    riseArea.hidden = !grid;
    // The strip is a fixed height, so without this the map would be drawn in
    // space taken from the curve -- which is the view most scans only have.
    strip.classList.toggle('has-rise', !!grid);
    if (grid) riseMap.setData({ grid, axis: ANGLE_AXIS, unit: backend.unit || '' });
    if (hadRise !== !!grid) app.viewer.resize();
    prevJump.title = 'Previous deep well';
    nextJump.title = 'Next deep well';
    prevStep.title = 'Previous angle';
    nextStep.title = 'Next angle';
    resetButton.title = 'Back to the orientation as loaded';
    slider.title = 'Turn the rotor. The plot cursor and the assembly are the same control.';
    slider.max = '359';
    drawCursor();
  };

  const drawCursor = () => {
    if (showing() === 'opening') {
      const result = app.openingResult();
      const point = result.points[app.openingCursor];
      plot.setCursor(app.openingCursor);
      plot.threshold = point ? point.score : null;
      slider.value = String(app.openingCursor);
      cursorLabel.textContent = point
        ? `${point.name}${point.seq} \u00b7 ${format(point.score)}` : '';
      return;
    }
    plot.setCursor(app.rotorAngle);
    slider.value = String(Math.round(app.rotorAngle));
    cursorLabel.textContent = `${fixed(app.rotorAngle, 1)}\u00b0`;
  };

  app.on('motion', draw);
  app.on('structures', draw);
  app.on('motion-angle', drawCursor);
  app.on('opening-cursor', drawCursor);
  draw();
  return strip;
}

const SS_LABEL = { [SS.HELIX]: 'helix', [SS.SHEET]: 'strand', [SS.COIL]: 'coil', [SS.TURN]: 'turn' };
