// The conformational-shift panel (Motion tab) and its one line in the
// inspector, in node:
//
//   node tools/check_shift_ui.mjs
//
// What this can and cannot say. It builds the real panel on tools/fake_dom.mjs
// (no layout, no CSS, no browser) against the REAL App with a stand-in Viewer
// that has no GL context, and presses its buttons -- so it proves what the
// panel DECIDES: when each section shows, what it says about a pairing, what
// the slider does to the coordinates, what Play does, which path the toggle
// puts in force, what the two colour schemes paint, and whether the hinge rod
// is in the scene or out of it. The structures are the real deposits in
// data/cache, so the numbers in here are adenylate kinase's own. It does NOT
// show a pixel, a click on a canvas, the CSS, or a request reaching a server.
//
// Every check that matters has a control, and the controls were run by editing
// the code under test: point this at a mutated COPY of web/ and the named
// checks fail.
//
//   CHECK_SHIFT_UI_SRC=/path/to/copy/of/web/src node tools/check_shift_ui.mjs
//
// (the copy needs its sibling vendor/ for three.js and its sibling data/ for
// known-states.json). The modules under test and everything they import then
// come from that copy. Which ones were actually checked that way is in the
// report that came with this file; the list is in CONTROLS below.
//
// Structures expected in data/cache (skipped cleanly, not failed, when absent):
//   for id in 4AKE 1ANK 1OMP 1ANF; do curl -o data/cache/${id:l}.cif \
//     https://files.rcsb.org/download/$id.cif; done

import { readFileSync, existsSync } from 'node:fs';
import { register } from 'node:module';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { dirname, join } from 'node:path';
import { install } from './fake_dom.mjs';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const SRC = process.env.CHECK_SHIFT_UI_SRC || join(root, 'web/src');
const src = (path) => import(pathToFileURL(join(SRC, path)).href);

// The checks whose failure was confirmed by breaking the code they test, and
// what was broken to confirm it. Twelve one-line edits to a copy of web/, one
// at a time, each run with CHECK_SHIFT_UI_SRC pointed at the copy.
const CONTROLS = [
  ['one copy, not two: 214 residues paired',
    'app.js: pair every chain instead of representativeChains'],
  ['and there is no false alarm about the copy not pairing',
    'motion.js: count the chains left out on purpose as a pairing failure'],
  ['three domains and a linker row', 'motion.js: drop the linker row'],
  ['the lid turns 54.5 degrees', 'motion.js: halve the angle it prints'],
  ['Reset puts every coordinate back exactly',
    'motion.js: forget the morph without putting the coordinates back'],
  ['Play ping-pongs rather than jumping back to 0',
    'app.js: a sawtooth instead of a ping-pong'],
  ['the toggle changes the path in force', 'motion.js: the toggle does nothing'],
  ['the core and each moving domain get their own colour',
    'colors.js: one colour for every domain'],
  ['A149 is painted hotter than A10',
    'colors.js: stretch the displacement scale to this pair\'s own maximum'],
  ['the lid turns about the rod: its distance to the axis is kept end to end',
    'motion.js: draw the axis in the from structure\'s own frame, unmapped'],
  ['the rod is taken out of the scene with the morph',
    'motion.js: leave the rod in the scene when the morph goes'],
  ['the offer does not appear for a structure that is not in the table',
    'app.js: look the curated table up by the wrong id'],
];

/* ------------------------------------------- three.js and a Viewer with no GL */

const STAND_IN_VIEWER = `
import * as THREE from 'three';
export class Viewer {
  constructor() {
    this.world = new THREE.Group();
    this.helpers = new THREE.Group();
    this.afterRender = [];
    this.camera = new THREE.PerspectiveCamera();
    this.controls = { enabled: true };
    this.renders = 0;
    this.frames = 0;
    this.renderer = { domElement: { addEventListener() {}, removeEventListener() {},
      setPointerCapture() {}, style: {}, getBoundingClientRect: () => ({ width: 800, height: 600 }) } };
  }
  requestRender() { this.renders++; }
  render() { for (const fn of this.afterRender) fn(); }
  updateBounds() {} frame() { this.frames++; } setBackground() {} setDepthCue() {}
  setAutoRotate() {} setSlab() {} resize() {}
  cameraBusy() { return false; }
}`;
const threeUrl = pathToFileURL(join(SRC, '..', 'vendor', 'three.module.js')).href;
register(`data:text/javascript,${encodeURIComponent(`
export async function resolve(specifier, context, next) {
  if (specifier === 'three') return { url: ${JSON.stringify(threeUrl)}, shortCircuit: true };
  if (specifier === './render/viewer.js') {
    return { url: ${JSON.stringify(`data:text/javascript,${encodeURIComponent(STAND_IN_VIEWER)}`)}, shortCircuit: true };
  }
  return next(specifier, context);
}`)}`, import.meta.url);

/* --------------------------------------------------------- what the net says */

const cache = (id) => join(root, 'data/cache', `${id.toLowerCase()}.cif`);
const have = (id) => existsSync(cache(id));
const text = (id) => readFileSync(cache(id), 'utf8');

const sent = [];
// The RCSB answers, swappable per check: a sequence search, the entry documents
// it names, and the coordinate files.
let searchAnswer = () => ({ status: 200, body: { result_set: [] } });
let entryAnswer = () => ({ status: 404, body: {} });
let serveFiles = true;

globalThis.fetch = async (url, options = {}) => {
  const path = String(url);
  sent.push(path);
  if (path.includes('known-states.json')) {
    const where = join(SRC, '..', 'data', 'known-states.json');
    if (!existsSync(where)) return reply(404, {});
    return reply(200, JSON.parse(readFileSync(where, 'utf8')));
  }
  if (path.includes('config.json')) return reply(404, {});
  if (path.includes('search.rcsb.org')) {
    const answer = searchAnswer(options);
    return reply(answer.status, answer.body);
  }
  if (path.includes('data.rcsb.org')) {
    const answer = entryAnswer(path);
    return reply(answer.status, answer.body);
  }
  const file = /files\.rcsb\.org\/download\/([A-Za-z0-9]+)\.cif/.exec(path);
  if (file) {
    if (!serveFiles || !have(file[1])) return reply(404, {});
    return { ok: true, status: 200, headers: { get: () => null },
      text: async () => text(file[1]), json: async () => ({}) };
  }
  return reply(404, {});
};
function reply(status, body) {
  return { ok: status >= 200 && status < 300, status, headers: { get: () => 'application/json' },
    json: async () => body, text: async () => JSON.stringify(body) };
}

/* ------------------------------------------------------------------ harness */

const dom = install();
// The landscape strip is drawn in SVG, and the strip is part of the tab whether
// this panel uses it or not. One line rather than a second fake DOM: an SVG
// element here is a plain node with attributes, which is all plot.js sets on it.
document.createElementNS = (namespace, tag) => document.createElement(tag);
const THREE = await import(threeUrl);
const { createMotion } = await src('ui/motion.js');
const { createInspector } = await src('ui/inspector.js');
const colors = await src('render/colors.js');
const { Kind } = await src('core/structure.js');
const { App } = await src('app.js');

let passed = 0;
let failed = 0;
const skipped = [];
const unhandled = [];
process.on('unhandledRejection', (reason) => {
  unhandled.push(String((reason && reason.stack) || reason).split('\n').slice(0, 2).join(' | '));
});
function check(label, condition, detail = '') {
  if (condition) { passed++; console.log(`  ok   ${label}${detail ? `  (${detail})` : ''}`); }
  else { failed++; console.log(`  FAIL ${label}${detail ? `  (${detail})` : ''}`); }
}
const section = (name) => console.log(`\n${name}`);
const note = (line) => console.log(`       ${line}`);
const settle = async (n = 6) => {
  for (let i = 0; i < n; i++) await new Promise((r) => setImmediate(r));
};
const wait = (ms) => new Promise((r) => setTimeout(r, ms));

const words = (node) => node.textContent;
const find = (node, cls) => node.querySelector(cls);
const all = (node, cls) => node.querySelectorAll(cls);
const rgb = (hex) => [((hex >> 16) & 255) / 255, ((hex >> 8) & 255) / 255, (hex & 255) / 255]
  .map(colors.srgbToLinear);
const near3 = (a, b, tol = 1e-5) => a.length === 3 && b.length === 3
  && a.every((v, i) => Math.abs(v - b[i]) < tol);

/** The panel, the inspector and the real app, on one fake document. */
function mount() {
  const mk = () => ({ hidden: false, textContent: '' });
  const app = new App({
    viewport: {}, labels: document.createElement('div'), loading: mk(), loadingText: mk(),
  });
  const container = document.createElement('div');
  const strip = document.createElement('div');
  dom.appendChild(container);
  dom.appendChild(strip);
  createMotion(app, container, strip);
  return { app, container, strip };
}

const residueOf = (structure, chain, seq) => structure.residues.findIndex((r) => (
  r.kind === Kind.PROTEIN && r.seq === seq
  && structure.chains[r.chainIndex] && structure.chains[r.chainIndex].id === chain));
const colorOfResidue = (view, index) => {
  const res = view.structure.residues[index];
  return Array.from(view.atomColors.slice(res.start * 3, res.start * 3 + 3));
};
const snapshot = (s) => [Array.from(s.x), Array.from(s.y), Array.from(s.z)];
const identical = (a, b) => a.length === b.length && a.every((row, i) => (
  row.length === b[i].length && row.every((v, k) => v === b[i][k])));

/* ====================================================================== */

section('The panel renders with nothing loaded, with one structure, and with two');
{
  const { app, container } = mount();
  app.setLandscapeKind('twostate');
  await settle();
  check('it builds at all with nothing open', container.childNodes.length > 0);
  check('and says where to start', /Open a structure first/.test(words(container)));
  check('the pairing section says two states are two files',
    /Two states are two files/.test(words(container)));
  check('nothing claims a pairing that does not exist',
    !find(container, 'shift-domains') || !find(container, 'shift-domains').onScreen);
  check('Find is disabled while there is nothing to find a state of',
    find(container, 'shift-find').disabled);
  check('Pair them is disabled with fewer than two structures',
    find(container, 'shift-pair').disabled);
}

if (!have('4ake') || !have('1ank')) {
  skipped.push('the adenylate kinase pair (data/cache/4ake.cif and 1ank.cif)');
} else {
  const { app, container } = mount();
  const open = await app.loadText(text('4ake'), '4ake.cif');
  await settle();
  check('with one structure, the panel offers to look for the other state',
    find(container, 'shift-find').disabled === false
    && /is on screen/.test(words(container)), app.pdbIdOf(open));
  note(`with one structure open the tab is on the "${app.landscapeKind}" landscape, so the `
    + 'shift sections are built but hidden until that menu says conformational shift (or a '
    + 'second state is opened, which switches it)');
  check('and still does not claim a pairing',
    !find(container, 'shift-domains').onScreen);

  const closed = await app.loadText(text('1ank'), '1ank.cif');
  await settle();
  check('two states of one protein open the shift landscape by themselves',
    app.landscapeKind === 'twostate', app.landscapeKindWhy);
  check('and the pairing button is live', !find(container, 'shift-pair').disabled);

  section('4AKE and 1ANK, paired by pressing the button');
  const before = snapshot(open.structure);
  find(container, 'shift-pair').fire('click');
  await settle();
  const morph = app.morph;
  check('the press built a morph', Boolean(morph));
  const said = words(find(container, 'shift-domains').parentElement);
  check('one copy, not two: 214 residues paired',
    /214 residues/.test(said) && !/428/.test(said),
    `${morph.pairing.paired_residues} paired`);
  check('and it says the pairing was by sequence', /by sequence/.test(said));
  check('the crystallographic copy is named as set aside',
    /copies set aside/.test(said) && /B→B/.test(said),
    (morph.chains.copies || []).map((c) => `${c.from_id}->${c.to_id}`).join(','));
  const rows = all(container, 'shift-domain');
  check('three domains and a linker row', rows.length === 4,
    rows.map((r) => words(r).slice(0, 18).trim()).join(' | '));
  const lid = rows.find((r) => /A118-157/.test(words(r)));
  check('the lid is a domain of its own, with its residue range', Boolean(lid),
    lid ? words(lid).replace(/\s+/g, ' ').slice(0, 90) : '');
  check('the lid turns 54.5 degrees', lid && /turns 54\.5°/.test(words(lid)),
    morph.decomposition.motions.map((m) => `d${m.domain} ${m.rotation}°`).join(', '));
  check('and it says which way it goes: the lid closes',
    lid && /closes 9\.7 Å/.test(words(lid)));
  const nmp = rows.find((r) => /A32-42/.test(words(r)));
  check('the second moving part is there too', nmp && /turns 49\.7°/.test(words(nmp)),
    nmp ? words(nmp).replace(/\s+/g, ' ').slice(0, 90) : '');
  check('the core is named as the part that holds still',
    rows.some((r) => /core/.test(words(r)) && /holds still/.test(words(r))));
  const moves = /moves most[\s\S]*?(A\d+), ([\d.]+) Å/.exec(said);
  const movesSeq = moves ? Number(moves[1].slice(1)) : -1;
  check('the residue that moves most is in the lid (A118-A167)',
    movesSeq >= 118 && movesSeq <= 167,
    moves ? `${moves[1]}, ${moves[2]} Å` : 'not found in the readout');
  check('the fit of each domain is printed', /fit 0\.53 Å/.test(said));
  check('the warning about the core is passed through as written',
    /core did not fit well/.test(said));
  // The copy is 214 of the 214 unpaired residues, so a naive "a quarter of it
  // did not pair" alarm fires on the textbook pair and on nothing else.
  check('and there is no false alarm about the copy not pairing',
    !/did not pair/.test(said),
    `${morph.pairing.unpaired.from_count} unpaired, all of them the copy`);
  note(`paired ${morph.pairing.paired_residues} at `
    + `${Math.round(morph.chains.identity * 100)}% identity, rmsd on the held part `
    + `${morph.pairing.rmsd} Å, moves most ${morph.pairing.max_displacement.label} `
    + `${morph.pairing.max_displacement.distance} Å`);
  note(`domains: ${morph.decomposition.domains.map((d) => `${d.name} (${d.size} res, fit `
    + `${d.fit_rmsd} Å)`).join('; ')}`);
  note(`motions: ${morph.decomposition.motions.map((m) => `domain ${m.domain} ${m.rotation}° `
    + `screw ${m.screw} Å closure ${m.closure} Å`).join('; ')}`);

  section('The slider moves the coordinates, and Reset puts them back');
  {
    const slider = find(container, 'shift-slider');
    const atZero = snapshot(open.structure);
    slider.value = '50';
    slider.fire('input', { target: slider });
    await settle();
    check('dragging the slider changes the fraction',
      Math.abs(app.morph.fraction - 0.5) < 1e-6, String(app.morph.fraction));
    check('and the coordinates with it', !identical(snapshot(open.structure), atZero));
    check('the readout follows the slider', /50%/.test(words(container)));
    slider.value = '100';
    slider.fire('input', { target: slider });
    await settle();
    // At 1 the moved structure sits on the other state: that is what the path
    // is built to do, and it is worth measuring rather than assuming.
    const to = app.morph.to.structure;
    const fromAtoms = app.morph.pairing.atoms.from;
    const toAtoms = app.morph.pairing.atoms.to;
    let worst = 0;
    for (let k = 0; k < fromAtoms.length; k++) {
      const a = fromAtoms[k];
      const b = toAtoms[k];
      worst = Math.max(worst, Math.hypot(open.structure.x[a] - to.x[b],
        open.structure.y[a] - to.y[b], open.structure.z[a] - to.z[b]));
    }
    check('at 100% every paired atom is within 0.1 Å of the other state', worst < 0.1,
      `worst ${worst.toFixed(3)} Å over ${fromAtoms.length} atoms`);
    note(`at fraction 1 the worst paired atom is ${worst.toFixed(3)} Å from 1ANK`);

    find(container, 'shift-reset').fire('click');
    await settle();
    check('Reset puts every coordinate back exactly',
      identical(snapshot(open.structure), before));
    check('and the morph is gone', app.morph === null);
    check('the sections that need a pairing hide themselves again',
      !find(container, 'shift-domains').onScreen);
  }

  section('Play runs it, and ping-pongs rather than jumping back to the start');
  {
    find(container, 'shift-pair').fire('click');
    await settle();
    app.setMorphFraction(0.9);
    find(container, 'shift-speed').value = '4';
    find(container, 'shift-speed').fire('change', { target: { value: '4' } });
    find(container, 'shift-play').fire('click');
    await settle();
    check('Play says it is playing', app.morph.playing
      && find(container, 'shift-play').textContent === 'Pause');
    const seen = [app.morph.fraction];
    for (let i = 0; i < 40 && app.morph && app.morph.playing; i++) {
      await wait(25);
      seen.push(app.morph.fraction);
    }
    const top = Math.max(...seen);
    const after = seen.slice(seen.indexOf(top));
    check('the fraction climbs to the far end', top > 0.95, `highest ${top.toFixed(3)}`);
    check('and then comes back down', Math.min(...after) < top - 0.1,
      `lowest after the turn ${Math.min(...after).toFixed(3)}`);
    let jumped = false;
    for (let i = 1; i < seen.length; i++) if (seen[i] - seen[i - 1] < -0.5) jumped = true;
    check('Play ping-pongs rather than jumping back to 0', !jumped,
      seen.map((f) => f.toFixed(2)).join(' '));
    find(container, 'shift-play').fire('click');
    const stopped = app.morph.fraction;
    await wait(80);
    check('Pause stops it where it is',
      !app.morph.playing && app.morph.fraction === stopped, stopped.toFixed(3));
    check('and the button says Play again', find(container, 'shift-play').textContent === 'Play');
  }

  section('The path toggle, and the numbers for both paths');
  {
    const paths = all(container, 'shift-path');
    check('both paths are offered', paths.length === 2,
      paths.map((p) => words(p).slice(0, 14)).join(' | '));
    check('the screw path is the one in force', app.morph.method === 'screw'
      && paths[0].has('on') && !paths[1].has('on'));
    // Not against fixed numbers: core/transition.js is being improved while this
    // is written, and a check that hard-codes 0.47 Å fails for the good reason.
    // What has to be true is that the panel prints what the measurement says --
    // every measure of BOTH paths, including the ones its own path loses on.
    const peptideOf = (id) => Math.max(...app.morph.quality[id].frames
      .map((f) => f.worst_peptide));
    const shown = (id, where) => {
      const q = app.morph.quality[id];
      return new RegExp(`worst Cα ${q.worst_ca.toFixed(2)} Å`).test(where)
        && new RegExp(`worst C–N ${peptideOf(id).toFixed(2)} Å`).test(where)
        && new RegExp(`${q.new_clashes} new clashes`).test(where);
    };
    const screwWords = words(paths[0]);
    const linearWords = words(paths[1]);
    check('each path carries its own worst Cα, worst C–N and new clashes',
      shown('screw', screwWords) && shown('linear', linearWords),
      `${screwWords.replace(/\s+/g, ' ')} || ${linearWords.replace(/\s+/g, ' ')}`);
    const losses = [
      ['worst Cα', app.morph.quality.screw.worst_ca, app.morph.quality.linear.worst_ca],
      ['worst C–N', peptideOf('screw'), peptideOf('linear')],
      ['new clashes', app.morph.quality.screw.new_clashes, app.morph.quality.linear.new_clashes],
    ];
    const worse = losses.filter(([, screw, linear]) => screw > linear);
    check('including every measure the path in force is WORSE on, printed as it stands',
      worse.every(([name, screw]) => new RegExp(`${name} ${typeof screw === 'number'
        && !Number.isInteger(screw) ? screw.toFixed(2) : screw}`).test(screwWords)),
      worse.length
        ? worse.map(([name, screw, linear]) => `${name}: screw ${screw} against linear ${linear}`)
          .join('; ')
        : 'on this pair the screw path is at least as good on all three');
    check('the comparison sentence is on screen as the module wrote it',
      /the screw path leaves the worst consecutive Calpha pair/.test(words(container)));
    check('and so is the caveat that neither path is a trajectory',
      /not a trajectory/.test(words(container)));
    const noteBefore = words(find(container, 'shift-now'));
    check('the line for the path in force is the measurement\'s own sentence',
      noteBefore.includes(app.morph.quality.screw.note));
    paths[1].fire('click');
    await settle();
    check('the toggle changes the path in force', app.morph.method === 'linear');
    const noteAfter = words(find(container, 'shift-now'));
    check('and the numbers shown for the path in force change with it',
      noteBefore !== noteAfter && noteAfter.includes(app.morph.quality.linear.note),
      `worst Cα ${app.morph.quality.screw.worst_ca} Å on the screw path against `
      + `${app.morph.quality.linear.worst_ca} Å on the straight line`);
    check('the toggle follows the choice', all(container, 'shift-path')[1].has('on')
      && !all(container, 'shift-path')[0].has('on'));
    all(container, 'shift-path')[0].fire('click');
    await settle();
    check('and back again', app.morph.method === 'screw');
    // Switching path mid-drag used to rebuild the screw path from the frame on
    // screen instead of from the state as loaded, which moved fraction 0 off
    // the open structure with nothing visibly wrong. See switchTo in motion.js.
    {
      const base = app.morph.base;
      app.setMorphFraction(0.5);
      all(container, 'shift-path')[1].fire('click');
      all(container, 'shift-path')[0].fire('click');
      await settle();
      app.setMorphFraction(0);
      const transform = app.morph.pairing.transform;
      const point = [0, 0, 0];
      let worst = 0;
      for (let i = 0; i < open.structure.atomCount; i += 11) {
        const d = [base.x[i] - transform.fromCentre[0], base.y[i] - transform.fromCentre[1],
          base.z[i] - transform.fromCentre[2]];
        for (let r = 0; r < 3; r++) {
          point[r] = transform.matrix[r][0] * d[0] + transform.matrix[r][1] * d[1]
            + transform.matrix[r][2] * d[2] + transform.toCentre[r];
        }
        worst = Math.max(worst, Math.hypot(open.structure.x[i] - point[0],
          open.structure.y[i] - point[1], open.structure.z[i] - point[2]));
      }
      check('switching path while part way along still leaves 0% on the open state',
        worst < 0.01, `worst atom ${worst.toFixed(3)} Å from where 4AKE was deposited`);
    }
    note(`screw: worst Cα ${app.morph.quality.screw.worst_ca} Å, `
      + `${app.morph.quality.screw.new_clashes} new clashes; `
      + `linear: worst Cα ${app.morph.quality.linear.worst_ca} Å, `
      + `${app.morph.quality.linear.new_clashes} new clashes`);
  }

  section('The two colour schemes');
  {
    check('both are offered in the scheme list, marked as needing a morph',
      colors.COLOR_SCHEMES.filter((s) => s.needs === 'morph').map((s) => s.id).join(',')
        === 'domains,displacement');
    check('the panel painted the scene by domain without being asked',
      app.settings.colorScheme === 'domains', app.settings.colorScheme);
    const core = residueOf(open.structure, 'A', 10);
    const nmp = residueOf(open.structure, 'A', 35);
    const lidRes = residueOf(open.structure, 'A', 149);
    const hinge = residueOf(open.structure, 'A', 117);
    const colour = (index) => colorOfResidue(open, index);
    check('the core and each moving domain get their own colour',
      near3(colour(core), rgb(colors.domainColor(1, 1)))
      && near3(colour(lidRes), rgb(colors.domainColor(2, 1)))
      && near3(colour(nmp), rgb(colors.domainColor(3, 1))),
      `core ${colors.hexString(colors.domainColor(1, 1))}, lid `
      + `${colors.hexString(colors.domainColor(2, 1))}, nmp `
      + `${colors.hexString(colors.domainColor(3, 1))}`);
    check('and they really are three different colours',
      !near3(colour(core), colour(lidRes)) && !near3(colour(lidRes), colour(nmp)));
    check('the hinge residue between them is grey',
      near3(colour(hinge), rgb(colors.LINKER_COLOR)), 'A117');

    const select = find(container, 'shift-colour');
    select.value = 'displacement';
    select.fire('change', { target: { value: 'displacement' } });
    await settle();
    check('choosing displacement repaints the scene', app.settings.colorScheme === 'displacement');
    const hot = colorOfResidue(open, lidRes);
    const cold = colorOfResidue(open, core);
    const byResidue = new Map(app.morph.pairing.residues.map((r) => [r.index, r.displacement]));
    check('A149 is painted hotter than A10',
      !near3(hot, cold)
      && near3(hot, rgb(colors.displacementColor(byResidue.get(lidRes) / colors.DISPLACEMENT_TOP)))
      && near3(cold, rgb(colors.displacementColor(byResidue.get(core) / colors.DISPLACEMENT_TOP))),
      `A149 moves ${byResidue.get(lidRes)} Å, A10 moves ${byResidue.get(core)} Å, on a fixed `
      + `0–${colors.DISPLACEMENT_TOP} Å scale`);
    check('the scale is absolute, not stretched: the furthest residue saturates it',
      near3(hot, rgb(colors.displacementColor(1))),
      `${byResidue.get(lidRes)} Å is past the ${colors.DISPLACEMENT_TOP} Å top`);
    check('and the legend says both the scale and the real maximum',
      /0 Å/.test(words(container)) && /furthest 26\.1 Å/.test(words(container))
      && /15\+ Å/.test(words(container)));
    select.value = 'none';
    select.fire('change', { target: { value: 'none' } });
    await settle();
    check('leave alone puts the scheme back where it was',
      app.settings.colorScheme === 'chain', app.settings.colorScheme);
    select.value = 'domains';
    select.fire('change', { target: { value: 'domains' } });
    await settle();
    check('and choosing a scheme again paints it again',
      app.settings.colorScheme === 'domains'
      && near3(colorOfResidue(open, lidRes), rgb(colors.domainColor(2, 1))));
  }

  section('The hinge rod is in the scene, and comes out again');
  {
    const helpers = app.viewer.helpers;
    const groups = helpers.children.filter((child) => child.children
      && child.children.length === 2 && child.children.every((m) => m.isMesh));
    check('one rod per moving domain is in the helpers group', groups.length === 1,
      `${helpers.children.length} helper children`);
    const rodGroup = groups[0];
    check('each rod is a mesh with geometry',
      Boolean(rodGroup) && rodGroup.children.every((m) => m.geometry));
    const measurable = Boolean(rodGroup) && rodGroup.children.length > 0
      && Boolean(app.morph && app.morph.decomposition);
    if (!measurable) {
      check('the lid turns about the rod: its distance to the axis is kept end to end',
        false, 'there was no rod in the scene to measure');
    } else {
    // The axis has to be in the frame the structure is drawn in: every Cα of the
    // moving domain keeps its distance to the rod if it does.
    const motion = app.morph.decomposition.motions.find((m) => m.domain === 2);
    const rod = rodGroup.children[0];
    const direction = new THREE.Vector3(0, 1, 0).applyQuaternion(rod.quaternion).normalize();
    const point = rod.position.clone();
    const lidDomain = app.morph.decomposition.domains.find((d) => d.id === 2);
    const alphas = lidDomain.residues.map((index) => {
      const res = open.structure.residues[index];
      for (let i = res.start; i <= res.end; i++) if (open.structure.atomName[i] === 'CA') return i;
      return -1;
    }).filter((i) => i >= 0);
    const radiusOf = () => alphas.map((i) => {
      const v = new THREE.Vector3(open.structure.x[i], open.structure.y[i], open.structure.z[i])
        .sub(point);
      return v.clone().sub(direction.clone().multiplyScalar(v.dot(direction))).length();
    });
    app.setMorphFraction(0);
    const r0 = radiusOf();
    app.setMorphFraction(1);
    const r1 = radiusOf();
    let worst = 0;
    for (let k = 0; k < r0.length; k++) worst = Math.max(worst, Math.abs(r0[k] - r1[k]));
    check('the lid turns about the rod: its distance to the axis is kept end to end',
      worst < 1.5, `worst change ${worst.toFixed(2)} Å over ${r0.length} Cα`);
    note(`the drawn axis holds the lid's radius to ${worst.toFixed(2)} Å between the two states`);
    }
    check('the angle is on the rod as a label in the viewport',
      app.markers.labelLayer.childNodes.some((n) => /54\.5°/.test(n.textContent)),
      app.markers.labelLayer.childNodes.map((n) => n.textContent).join(' '));
    app.viewer.render();
    check('and a render positions it, or hides it when it is behind the camera',
      app.markers.labelLayer.childNodes.every((n) => n.style.display !== undefined
        && (n.style.display === 'none' || n.style.left !== undefined)),
      app.markers.labelLayer.childNodes.map((n) => n.style.display || 'shown').join(', '));

    const box = find(container, 'shift-axis');
    box.fire('change', { target: { checked: false } });
    await settle();
    check('unticking the box takes the rod out',
      !helpers.children.includes(rodGroup)
      && !app.markers.labelLayer.childNodes.some((n) => /54\.5°/.test(n.textContent)));
    box.fire('change', { target: { checked: true } });
    await settle();
    check('and ticking it puts it back', helpers.children.includes(rodGroup));

    const children = helpers.children.length;
    find(container, 'shift-reset').fire('click');
    await settle();
    check('the rod is taken out of the scene with the morph',
      helpers.children.length === children - 1
      && !helpers.children.includes(rodGroup)
      && app.markers.labelLayer.childNodes.length === 0,
      `${helpers.children.length} helper children left`);
    check('and the colours are put back with it',
      app.settings.colorScheme === 'chain', app.settings.colorScheme);
  }

  section('What was not compared is hidden, and shown again');
  {
    find(container, 'shift-pair').fire('click');
    await settle();
    const copy = (app.morph.chains.copies || [])[0];
    check('the pairing set a copy aside to hide', Boolean(copy),
      copy ? `chain ${copy.from_id}` : 'no copy was set aside');
    check('the other state is hidden while the shift is on screen', closed.visible === false);
    check('and so is the crystallographic copy',
      Boolean(copy) && open.isChainVisible(copy.from) === false,
      copy ? `chain ${copy.from_id}` : '');
    if (copy) {
    check('the panel says why, in words', /only what was compared/.test(words(container)));
    const box = find(container, 'shift-only');
    box.fire('change', { target: { checked: false } });
    await settle();
    check('unticking the box shows them both again',
      closed.visible === true && open.isChainVisible(copy.from) === true);
    box.fire('change', { target: { checked: true } });
    await settle();
    check('and ticking it hides them again',
      closed.visible === false && open.isChainVisible(copy.from) === false);
    }
    find(container, 'shift-reset').fire('click');
    await settle();
    check('clearing the morph puts the visibility back',
      closed.visible === true && (!copy || open.isChainVisible(copy.from) === true));
  }

  section('An agent driving the app alone gets the same panel');
  {
    // No button is pressed here: this is app.setMorph as the agent tools call
    // it, and the panel has to follow or the agent and the person are looking
    // at two different things.
    app.setMorph(open, closed, {});
    app.setMorphFraction(0);
    await settle();
    check('the readout appeared without the panel being touched',
      find(container, 'shift-domains').onScreen
      && /214 residues/.test(words(container)));
    check('the rod went into the scene too',
      app.viewer.helpers.children.some((c) => c.children && c.children.length === 2));
    app.setMorphFraction(0.5);
    await settle();
    check('and the slider follows a fraction set from outside',
      find(container, 'shift-slider').value === '50');
    app.clearMorph();
    await settle();
  }

  section('Leaving the panel, and closing a state out from under it');
  {
    find(container, 'shift-pair').fire('click');
    await settle();
    const helpers = app.viewer.helpers.children.length;
    check('a pairing to leave', Boolean(app.morph)
      && find(container, 'shift-domains').onScreen);
    // Switching landscape is what "leaving the panel" means to this tab, and
    // app.setLandscapeKind clears the morph for the same reason.
    app.setLandscapeKind('opening');
    await settle();
    check('switching landscape puts the structure back and takes the rod out',
      app.morph === null && app.viewer.helpers.children.length === helpers - 1
      && app.markers.labelLayer.childNodes.length === 0
      && !find(container, 'shift-domains').onScreen);
    app.setLandscapeKind('twostate');
    await settle();
    find(container, 'shift-pair').fire('click');
    await settle();
    check('and it pairs again afterwards', Boolean(app.morph));
    // app.remove does not clear a morph, so the panel has to treat one whose
    // structures have gone as no morph rather than draw a pairing for them.
    const spare = await app.loadText(text('1ank'), '1ank.cif');
    app.remove(spare);
    await settle();
    check('a morph is still shown while both its states are open',
      find(container, 'shift-domains').onScreen);
    if (app.morph) app.remove(app.morph.to);
    await settle();
    check('closing one of the two states stops the panel claiming a pairing',
      !find(container, 'shift-domains').onScreen
      && !find(container, 'shift-slider').onScreen
      && app.viewer.helpers.children.length === helpers - 1,
      `${app.views.length} structures left`);
    check('and the panel says what to do instead, without throwing',
      /Two states are two files/.test(words(container)));
    await app.loadText(text('1ank'), '1ank.cif');
    await settle();
    app.clearMorph();
    await settle();
  }

  section('The curated offer in the inspector');
  {
    // Its own app with one structure: the offer is about whatever is active,
    // and this is the "somebody opens 4AKE" case the feature exists for.
    const { app: alone } = mount();
    await alone.loadText(text('4ake'), '4ake.cif');
    const holder = document.createElement('div');
    dom.appendChild(holder);
    createInspector(alone, holder);
    await settle(10);
    const offer = find(holder, 'shift-offer');
    check('the inspector built one offer section', Boolean(offer)
      && all(holder, 'shift-offer').length === 1);
    check('it appears for 4AKE and says what it is',
      offer.onScreen && /4AKE is the open state of Adenylate kinase/.test(words(offer)),
      words(offer).replace(/\s+/g, ' ').slice(0, 110));
    check('and offers the closed state by name',
      all(holder, 'shift-go').some((b) => b.getAttribute('data-pdb') === '1ANK'),
      all(holder, 'shift-go').map((b) => b.getAttribute('data-pdb')).join(', '));
    check('the mechanism sentence comes with it',
      /fold down over ATP/.test(words(offer)));
  }
  {
    // A structure that is not in the table: the offer must not be there at all.
    const { app: other } = mount();
    const holder = document.createElement('div');
    dom.appendChild(holder);
    await other.loadText(readFileSync(join(root, 'tools/fixtures/rcsb/1ubq.pdb'), 'utf8'),
      '1ubq.pdb');
    createInspector(other, holder);
    // Long enough for the lookup to have come back and decided: a check that
    // reads the node before the answer arrives passes whatever the code does.
    await wait(50);
    await settle(10);
    const offer = find(holder, 'shift-offer');
    check('the lookup had time to answer', other.knownStatesReady
      && (await other.otherStates(other.views[0], { search: false })).of === '1UBQ');
    check('the offer does not appear for a structure that is not in the table',
      offer && !offer.onScreen, offer ? words(offer) : 'no node at all');
  }
}

section('One press does the whole thing: find the state, open it, pair it');
if (!have('4ake') || !have('1ank')) {
  skipped.push('the one-press flow (needs 4ake.cif and 1ank.cif)');
} else {
  const { app, container } = mount();
  await app.loadText(text('4ake'), '4ake.cif');
  await settle();
  find(container, 'shift-find').fire('click');
  await settle(10);
  check('the curated table answered without a search',
    /Adenylate kinase/.test(words(container))
    && !sent.some((path) => path.includes('search.rcsb.org')),
    'no request to the sequence service was needed');
  const rows = all(container, 'shift-candidate');
  check('both deposited closed states are offered', rows.length === 2,
    rows.map((r) => words(r).trim()).join(' | '));
  const ank = rows.find((r) => /1ANK/.test(words(r)));
  check('the row reads as the feature was asked for',
    ank && /1ANK — closed \(AMP, AMP-PNP\)/.test(words(ank)), ank ? words(ank).trim() : '');
  ank.fire('click');
  for (let i = 0; i < 40 && !app.morph; i++) await wait(50);
  await settle(8);
  check('one press fetched 1ANK, loaded it and paired it',
    app.views.length === 2 && Boolean(app.morph)
    && app.pdbIdOf(app.morph.to) === '1ANK'
    && app.morph.pairing.paired_residues === 214,
    app.morph ? `${app.morph.pairing.paired_residues} residues paired` : 'no morph');
  check('the curated hold-still was used rather than guessed',
    app.morph.heldAutomatically === false && /resi 1-29/.test(app.morph.holdStill),
    app.morph.holdStill);
  check('and the structure is at fraction 0, where the slider says it is',
    app.morph.fraction === 0 && find(container, 'shift-slider').value === '0');
  // The curated row names chain A, so the match is restricted to A before it
  // runs and no crystallographic copy is ever listed: there is no `copies` key
  // to subtract. Chain B is still 214 unpaired residues, and the panel used to
  // read them as a numbering problem on the one pair the feature leads with.
  check('restricting to chain A leaves no copies list to subtract',
    app.morph.chains.chains.length === 1 && !app.morph.chains.copies
    && app.morph.pairing.unpaired.from_count >= 214,
    `${app.morph.chains.chains.length} chain pair, `
    + `${app.morph.pairing.unpaired.from_count} unpaired`);
  check('and the one-press flow raises no false alarm about chain B',
    !/did not pair/.test(words(find(container, 'shift-domains').parentElement)),
    'chain B was never in the comparison');
  // The same thing seen from the viewport. Nothing moves chain B -- it is not
  // in the pairing -- so left on screen it stands still through the whole
  // animation beside a lid that swings 25 A, and reads as a part of the protein
  // that does not move.
  const fromView = app.morph.from;
  const copyIndex = fromView.structure.chains
    .findIndex((chain, index) => chain.id === 'B' && chain.kind === Kind.PROTEIN
      && !app.morph.chains.chains.some((entry) => entry.from === index));
  check('chain B is a protein chain of 4AKE that was never compared', copyIndex >= 0,
    fromView.structure.chains.map((c) => `${c.id}/${c.kind}`).join(' '));
  check('and it is hidden in the viewport while the shift is on screen',
    fromView.isChainVisible(copyIndex) === false, `chain entry ${copyIndex}`);
  check('the other state is hidden too, so one structure animates alone',
    app.morph.to.visible === false);
  find(container, 'shift-reset').fire('click');
  await settle();
  check('and clearing the shift brings both back',
    fromView.isChainVisible(copyIndex) === true && app.morph === null,
    'visibility is restored, not left to the next pairing');
}

// A suppression nobody tests against swallows the alarm for good. Paired by
// residue number, nothing is set aside on purpose -- so haemoglobin's two spare
// chains are a real failure to pair and must still be reported.
section('The alarm still fires when the compared chains really do not pair');
if (!have('2hhb') || !have('1hho')) {
  skipped.push('the did-not-pair alarm (needs 2hhb.cif and 1hho.cif)');
} else {
  const { app, container } = mount();
  const tetramer = await app.loadText(text('2hhb'), '2hhb.cif');
  const dimer = await app.loadText(text('1hho'), '1hho.cif');
  await settle();
  app.setMorph(tetramer, dimer, { pairBy: 'number' });
  await settle();
  const said = words(find(container, 'shift-domains').parentElement);
  check('two of the four chains have no partner at all',
    app.morph.chains === null
    && app.morph.pairing.unpaired.from_count > app.morph.pairing.paired_residues / 4,
    `${app.morph.pairing.unpaired.from_count} unpaired against `
    + `${app.morph.pairing.paired_residues} paired`);
  check('and the panel says so', /did not pair/.test(said));
}

section('Degrading: no network, no table, a draw that throws');
{
  const { app, container } = mount();
  if (have('4ake')) {
    await app.loadText(text('4ake'), '4ake.cif');
    await settle();
    const broken = new Error('Could not reach the RCSB (failed to fetch). Nothing was changed.');
    const real = app.otherStates.bind(app);
    app.otherStates = async () => { throw broken; };
    find(container, 'shift-find').fire('click');
    await settle(8);
    check('a search that fails says so in the words it failed with',
      words(container).includes(broken.message), '');
    check('and the rest of the panel is still there',
      Boolean(find(container, 'shift-pair')) && Boolean(find(container, 'shift-domains'))
      && /Two states are two files/.test(words(container)));
    app.otherStates = real;

    if (have('1ank')) {
      await app.loadText(text('1ank'), '1ank.cif');
      await settle();
      find(container, 'shift-pair').fire('click');
      await settle();
      // Break what one section reads, and check the panel does not go blank.
      const keep = app.morph.pairing.max_displacement;
      app.morph.pairing.max_displacement = null;
      app.emit('motion');
      await settle();
      check('a section that throws says so and leaves the others standing',
        /This part could not be drawn/.test(words(container))
        && find(container, 'shift-slider').onScreen
        && all(container, 'shift-path').length === 2);
      app.morph.pairing.max_displacement = keep;
      app.emit('motion');
      await settle();
      check('and it draws again once the trouble is gone',
        !/This part could not be drawn/.test(words(container))
        && /moves most/.test(words(container)));
      app.clearMorph();
    }
  } else skipped.push('the degrading checks that need 4ake.cif');
}
{
  // No curated row, and a sequence search that finds nothing: still an answer.
  const { app, container } = mount();
  await app.loadText(readFileSync(join(root, 'tools/fixtures/rcsb/1ubq.pdb'), 'utf8'), '1ubq.pdb');
  await settle();
  searchAnswer = () => ({ status: 200, body: { result_set: [] } });
  find(container, 'shift-find').fire('click');
  await settle(10);
  check('"there is no other state deposited" is said, not left as an empty list',
    /no entry whose sequence matches/.test(words(container)),
    words(find(container, 'shift-find').parentElement.parentElement)
      .replace(/\s+/g, ' ').slice(0, 120));
}
{
  // The search half, with hits: offered under its own heading, with the caveat.
  const { app, container } = mount();
  await app.loadText(readFileSync(join(root, 'tools/fixtures/rcsb/1ubq.pdb'), 'utf8'), '1ubq.pdb');
  await settle();
  searchAnswer = () => ({ status: 200, body: { result_set: [
    { identifier: '1UBI_1', services: [{ service_type: 'sequence', nodes: [{ match_context: [
      { sequence_identity: 1, evalue: 0, mismatches: 0, alignment_length: 76 }] }] }] },
    { identifier: '1UBQ_1', services: [{ service_type: 'sequence', nodes: [{ match_context: [
      { sequence_identity: 1, evalue: 0, mismatches: 0, alignment_length: 76 }] }] }] },
  ] } });
  entryAnswer = (path) => ({ status: 200, body: {
    rcsb_id: /entry\/(\w+)/.exec(path)[1],
    struct: { title: 'UBIQUITIN AT 1.8 ANGSTROM' },
    exptl: [{ method: 'X-RAY DIFFRACTION' }],
    rcsb_entry_info: { resolution_combined: [1.8] },
  } });
  find(container, 'shift-find').fire('click');
  await settle(14);
  check('search hits are offered under their own heading',
    /Entries of the same sequence/.test(words(container))
    && all(container, 'shift-candidate').some((r) => /1UBI/.test(words(r))),
    all(container, 'shift-candidate').map((r) => words(r).trim()).join(' | '));
  check('labelled as entries of one sequence, not as states',
    /not known until[\s\S]*opened and superposed/.test(words(container)));
  check('and the entry the sequence came from is not offered as its own other state',
    !all(container, 'shift-candidate').some((r) => /1UBQ/.test(words(r))));
  searchAnswer = () => ({ status: 200, body: { result_set: [] } });
  entryAnswer = () => ({ status: 404, body: {} });
}

section('A second pair, to show nothing above is special to adenylate kinase');
if (!have('1omp') || !have('1anf')) {
  skipped.push('maltose-binding protein (data/cache/1omp.cif and 1anf.cif)');
} else {
  const { app, container } = mount();
  const open = await app.loadText(text('1omp'), '1omp.cif');
  await app.loadText(text('1anf'), '1anf.cif');
  await settle();
  find(container, 'shift-pair').fire('click');
  await settle();
  const morph = app.morph;
  check('maltose-binding protein pairs and decomposes', Boolean(morph)
    && morph.decomposition.domains.length >= 2,
    `${morph.pairing.paired_residues} residues, `
    + `${morph.decomposition.domains.length} domains`);
  const turning = morph.decomposition.motions[0];
  check('and the panel prints its hinge angle',
    new RegExp(`turns ${turning.rotation.toFixed(1)}°`).test(words(container)),
    `${turning.rotation}° about its screw axis`);
  note(`1OMP → 1ANF: ${morph.pairing.paired_residues} residues, `
    + `${morph.decomposition.domains.length} domains, `
    + `${morph.decomposition.motions.map((m) => `${m.rotation}°`).join(' and ')}, `
    + `moves most ${morph.pairing.max_displacement.label} `
    + `${morph.pairing.max_displacement.distance} Å`);
  check('with the same caveat on it', /not a trajectory/.test(words(container)));
  app.clearMorph();
}

/* ------------------------------------------------- two app-layer repairs

   Both of these were found by this file against the first wiring of app.js and
   both are fixed there now. They are checked here because this is where the
   App is built for real, and because each failed silently: nothing on screen
   looked wrong in either case.                                             */

section('Switching path part way along, and closing a state that is being dragged');
if (!have('4ake') || !have('1ank')) {
  skipped.push('the two app-layer repairs (needs 4ake.cif and 1ank.cif)');
} else {
  {
    // `setMorphMethod` used to rebuild the screw path from the coordinates as
    // they stood, so a path built while the lid was half shut took that half
    // shut lid as its own fraction 0.
    const { app } = mount();
    const from = await app.loadText(text('4ake'), '4ake.cif');
    const to = await app.loadText(text('1ank'), '1ank.cif');
    app.setLandscapeKind('twostate');
    app.setMorph(from, to);
    await settle();
    app.setMorphFraction(0);
    const atZero = snapshot(from.structure);
    app.setMorphFraction(0.5);
    app.setMorphMethod('linear');
    app.setMorphMethod('screw');
    app.setMorphFraction(0);
    const again = snapshot(from.structure);
    let worst = 0;
    for (let axis = 0; axis < 3; axis++) {
      for (let i = 0; i < atZero[axis].length; i++) {
        worst = Math.max(worst, Math.abs(atZero[axis][i] - again[axis][i]));
      }
    }
    note(`after dragging to 50%, switching path twice and coming back to 0%, the worst atom `
      + `is ${worst.toFixed(3)} A from where 0% put it the first time`);
    check('switching the path part way along still leaves 0% on the deposited state',
      worst < 1e-3, `${worst.toFixed(3)} A`);
  }

  {
    // Removing either state used to leave `app.morph` pointing at a disposed
    // view, and `clearMorph` then wrote coordinates into it.
    const { app } = mount();
    const from = await app.loadText(text('4ake'), '4ake.cif');
    const to = await app.loadText(text('1ank'), '1ank.cif');
    app.setLandscapeKind('twostate');
    app.setMorph(from, to);
    await settle();
    const base = snapshot(from.structure);
    app.setMorphFraction(0.6);
    app.remove(to);
    await settle();
    check('closing the state being dragged towards clears the pairing', app.morph === null);
    check('and puts the structure that was being dragged back where it was loaded',
      identical(base, snapshot(from.structure)));

    const again = await app.loadText(text('1ank'), '1ank.cif');
    app.setMorph(from, again);
    await settle();
    check('and a fresh pairing works afterwards', app.morph !== null
      && app.morph.pairing.paired_residues === 214,
      `${app.morph ? app.morph.pairing.paired_residues : 'none'} residues`);

    app.setMorphFraction(0.4);
    app.remove(from);
    await settle();
    check('closing the state being dragged FROM clears the pairing without touching a '
      + 'disposed view', app.morph === null);
  }
}

await settle(8);
section('Nothing the panel did went unhandled');
check('no rejected promise was left behind by a press', unhandled.length === 0,
  unhandled.join(' ; '));

if (skipped.length) {
  section('Skipped');
  for (const line of skipped) note(line);
}
const extra = skipped.length ? `, ${skipped.length} skipped` : '';
console.log(`\n${passed} passed, ${failed} failed${extra}`);
process.exit(failed ? 1 : 0);
