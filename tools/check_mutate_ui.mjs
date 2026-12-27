// The Mutate section of the inspector, in node:
//
//   node tools/check_mutate_ui.mjs
//
// What this can and cannot say. It builds the panel on tools/fake_dom.mjs (no
// layout, no CSS, no browser) and presses its buttons, so it proves what the
// panel DECIDES: when it shows, what it stages, what it sends, what it says when
// a send fails, what it does with a finished pair. It also runs the real
// three.js scene code (render/mutatePreview.js, StructureView, colors.js) and the
// real App, against a stand-in Viewer that has no GL context, so the geometry of
// the overlay, the following of a moved structure and the colours of a painted
// shift are measured. It does NOT show a pixel, a click on a canvas, the CSS, or
// a request reaching a server: nothing here has been seen in a browser.
//
// Every check that matters has a control, and the controls were run by editing
// the code under test: point this at a mutated COPY of web/ and the named checks
// fail.
//
//   CHECK_MUTATE_UI_SRC=/path/to/copy/of/web/src node tools/check_mutate_ui.mjs
//
// (the copy needs its sibling vendor/ for three.js). The modules under test and
// everything they import then come from that copy.

import { readFileSync } from 'node:fs';
import { register } from 'node:module';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { dirname, join } from 'node:path';
import { install } from './fake_dom.mjs';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const SRC = process.env.CHECK_MUTATE_UI_SRC || join(root, 'web/src');
const src = (path) => import(pathToFileURL(join(SRC, path)).href);

/* ------------------------------------------- three.js and a Viewer with no GL */

// `three` is an import-map entry in the page; in node it is a loader hook. The
// real Viewer needs a WebGL context, so app.js gets a stand-in with the same
// surface (a world, a helpers group, a render request) and nothing else.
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
    this.renderer = { domElement: { addEventListener() {}, removeEventListener() {},
      setPointerCapture() {}, style: {}, getBoundingClientRect: () => ({ width: 1, height: 1 }) } };
  }
  requestRender() { this.renders++; }
  updateBounds() {} frame() {} setBackground() {} setDepthCue() {} setAutoRotate() {} setSlab() {}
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

// What the server says, for the one App test that sends a request.
const sent = [];
let nextAnswer = () => ({ status: 200, body: { id: 7, kind: 'predict', status: 'queued' } });
globalThis.fetch = async (url, options = {}) => {
  const path = String(url);
  if (path.includes('config.json')) return reply(404, {});
  if (path.includes('api/health')) return reply(200, {});
  sent.push({ path, method: options.method || 'GET', body: options.body ? JSON.parse(options.body) : null });
  const answer = nextAnswer(path);
  return reply(answer.status, answer.body);
};
function reply(status, body) {
  return { ok: status >= 200 && status < 300, status, headers: { get: () => 'application/json' },
    json: async () => body, text: async () => JSON.stringify(body) };
}

const dom = install();
const THREE = await import(threeUrl);
const { mutateSection, coreSelection, valuesFor, pairsIn, plainFailure, INSTANT } = await src('ui/mutate.js');
const mutate = await src('core/mutate.js');
const shift = await src('core/shift.js');
const { parseStructure } = await src('io/load.js');
const { Kind } = await src('core/structure.js');
const { maskForResidue, compileSelection, describeSelection, countMask } = await src('core/selection.js');
const colors = await src('render/colors.js');
const { StructureView } = await src('render/structureView.js');
const previewModule = await src('render/mutatePreview.js');
const { App } = await src('app.js');

let passed = 0;
let failed = 0;
// A click handler that throws does so on a promise nobody holds. Node would end the run
// with a stack trace; say instead which part of the panel did it.
const unhandled = [];
process.on('unhandledRejection', (reason) => { unhandled.push(String((reason && reason.stack) || reason).split('\n').slice(0, 2).join(' | ')); });
function check(label, condition, detail = '') {
  if (condition) { passed++; console.log(`  ok   ${label}${detail ? `  (${detail})` : ''}`); }
  else { failed++; console.log(`  FAIL ${label}${detail ? `  (${detail})` : ''}`); }
}
const section = (name) => console.log(`\n${name}`);
const settle = async (n = 4) => { for (let i = 0; i < n; i++) await new Promise((r) => setImmediate(r)); };

const text = (name) => readFileSync(join(root, 'tools/fixtures/rcsb', `${name}.pdb`), 'utf8');
const UBQ = text('1ubq');
const CLL = text('1cll');
const ubq = () => parseStructure(UBQ, '1ubq.pdb');

function prng(seed) {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6D2B79F5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}
/** A prediction of `structure`: the same, with every atom shaken by up to `amount` Å. */
function shaken(structure, amount, seed) {
  const random = prng(seed);
  for (let i = 0; i < structure.atomCount; i++) {
    structure.x[i] += (random() - 0.5) * 2 * amount;
    structure.y[i] += (random() - 0.5) * 2 * amount;
    structure.z[i] += (random() - 0.5) * 2 * amount;
  }
  return structure;
}
const indexOfSeq = (structure, seq) => structure.residues.findIndex((r) => r.seq === seq && r.kind === Kind.PROTEIN);
const letters = (structure) => mutate.sequenceOf(structure, 'A');
const snapshot = (s) => [Array.from(s.x), Array.from(s.y), Array.from(s.z)];
const same = (a, b) => a.length === b.length && a.every((v, i) => v === b[i]);

/* ------------------------------------------------------------------ the fake app */

/**
 * The parts of App the section talks to, as plain recorders. `real` pieces are
 * the real selection arithmetic, so "one residue selected" means what it means
 * in the page.
 */
function makeApp(structure, name = '1UBQ') {
  const handlers = {};
  const view = {
    structure, label: name, name,
    chainMatrices: () => structure.chains.map(() => Array.from(new THREE.Matrix4().elements)),
  };
  const app = {
    views: [view], activeView: view, selection: new Map(), jobs: [],
    handlers,
    on(event, fn) { (handlers[event] = handlers[event] || []).push(fn); return this; },
    emit(event, payload) { for (const fn of handlers[event] || []) fn(payload, app); },
    describeSelection() {
      const parts = [];
      for (const [v, mask] of app.selection) parts.push({ view: v, ...describeSelection(v.structure, mask) });
      return parts;
    },
    selectAtoms(v, mask, how = 'replace') {
      if (how === 'replace') app.selection.clear();
      if (countMask(mask)) app.selection.set(v, mask);
      app.emit('selection');
    },
    selectLog: [],
    frameSelection() { app.framed = (app.framed || 0) + 1; },
    // the preview and the painter, as recorders
    mutationPreview: {
      shows: [], clears: 0, paints: [],
      show(arg) { this.shows.push(arg); return { clashes: 0 }; },
      clear() { this.clears++; },
      paint(v, values, max) { this.paints.push({ view: v, values, max }); },
    },
    // the prediction side
    design: { model: 'ec2' },
    predictCatalogue: { thresholds: {}, available: true, why: '' },
    predictAuth: false,
    async loadPredictCatalogue() { return app.predictCatalogue; },
    predictBlocker() {
      if (app.predictAuth) return 'Sign in to predict a complex. Boltz-1 runs on the hosted GPU, which needs an account; anyone can make one.';
      if (!app.predictCatalogue) return 'This server cannot predict a complex. Restart it: python3 -m proteincad';
      return app.predictCatalogue.available === false ? app.predictCatalogue.why : '';
    },
    predictSettings() { return { model: app.design.model, samples: 1, recycles: 3, seed: 0 }; },
    requests: [],
    failWith: null,
    nextId: 40,
    async predictStructure(v, settings) {
      if (app.failWith && app.failWith(settings, app.requests.length)) throw app.failWith(settings, app.requests.length);
      app.requests.push({ view: v, settings: JSON.parse(JSON.stringify(settings)) });
      const id = app.nextId++;
      const mutations = settings.mutate
        ? mutate.parseMutations(settings.mutate, v.structure).map((c) => ({
          chain: c.chain, number: c.number, insertion: c.insertion, id: c.chain,
          index: c.residueIndex, from: c.from, to: c.to }))
        : undefined;
      const job = { id, kind: 'predict', status: 'queued', progress: 0, total: settings.samples,
        designs: [], source: { file: v.structure.name, ...(mutations ? { mutations } : {}),
          ...(settings.group ? { group: settings.group } : {}) } };
      app.jobs.unshift(job);
      app.emit('design');
      return job;
    },
    cancelled: [],
    async cancelJob(id) { app.cancelled.push(id); },
    loads: [],
    predictions: new Map(),
    async loadDesign(jobId, index) {
      app.loads.push([jobId, index]);
      const made = app.predictions.get(jobId);
      if (!made) throw new Error(`design ${index} of job ${jobId} is not available`);
      const structure = made[index];
      const loaded = { structure, label: structure.name, visible: true,
        setVisible(v) { loaded.visible = v; }, chainMatrices: () => [] };
      app.views.push(loaded);
      app.emit('structures');
      return loaded;
    },
    landscape: [], morphs: [],
    setLandscapeKind(kind) { app.landscape.push(kind); },
    setMorph(a, b, hold) { app.morphs.push({ a, b, hold }); },
  };
  return { app, view };
}

const residueSelected = (app, view, seq) => app.selectAtoms(view, maskForResidue(view.structure,
  view.structure.residues[indexOfSeq(view.structure, seq)]));

/** A section on a fake app, with the engines counted and the scans held back until asked. */
function mount(structure, extra = {}) {
  const { app, view } = makeApp(structure);
  const counts = { scans: 0, compares: [], parses: 0 };
  const deferred = [];
  const deps = {
    scanResidue: (s, i, o) => { counts.scans++; return mutate.scanResidue(s, i, o); },
    compareMutant: (request, options) => { counts.compares.push(request); return shift.compareMutant(request, options); },
    defer: (fn) => deferred.push(fn),
    ...extra,
  };
  const container = document.createElement('div');
  dom.appendChild(container);
  const node = mutateSection(app, deps);
  container.appendChild(node);
  const flush = () => { while (deferred.length) deferred.shift()(); };
  return { app, view, node, counts, flush, deps };
}
const enter = (input) => input.fire('keydown', { key: 'Enter', stopPropagation() {} });
const tiles = (node) => node.querySelectorAll('mut-tile');
const tileOf = (node, to) => tiles(node).find((t) => t.getAttribute('data-to') === to);
const words = (node) => node.textContent;

/* ====================================================================== */

section('The section is there for one amino acid and not otherwise');
{
  const { app, view, node, flush } = mount(ubq());
  check('hidden while nothing is selected', !node.onScreen);
  residueSelected(app, view, 43);
  flush();
  check('shown for one selected residue', node.onScreen);
  check('and says which: chain, number, name', /A 43 LEU/.test(words(node)), words(node).slice(0, 60));

  app.selectAtoms(view, Uint8Array.from(view.structure.x, () => 1));
  check('hidden for the whole structure selected (many)', !node.onScreen);

  const two = new Uint8Array(view.structure.atomCount);
  for (const seq of [10, 11]) {
    const res = view.structure.residues[indexOfSeq(view.structure, seq)];
    for (let i = res.start; i <= res.end; i++) two[i] = 1;
  }
  app.selectAtoms(view, two);
  check('hidden for two residues', !node.onScreen);

  const water = view.structure.residues.findIndex((r) => r.kind === Kind.WATER);
  app.selectAtoms(view, maskForResidue(view.structure, view.structure.residues[water]));
  check('hidden for a water', !node.onScreen);

  app.selection.clear();
  app.emit('selection');
  check('hidden again when the selection is cleared', !node.onScreen);
}
{
  const { app, view, node } = mount(parseStructure(CLL, '1cll.pdb'));
  const calcium = view.structure.residues.findIndex((r) => r.kind === Kind.ION);
  const ligand = view.structure.residues.findIndex((r) => r.kind === Kind.LIGAND);
  check('the fixture has an ion to try', calcium >= 0, `ion at ${calcium}, ligand at ${ligand}`);
  app.selectAtoms(view, maskForResidue(view.structure, view.structure.residues[calcium]));
  check('hidden for an ion (not an amino acid)', !node.onScreen);
  if (ligand >= 0) {
    app.selectAtoms(view, maskForResidue(view.structure, view.structure.residues[ligand]));
    check('hidden for a ligand', !node.onScreen);
  }
}

section('Twenty tiles, the wild type off, a scan that is not repeated');
{
  const { app, view, node, counts, flush } = mount(ubq());
  residueSelected(app, view, 43);
  check('twenty tiles', tiles(node).length === 20, tiles(node).length);
  check('in six groups', node.querySelectorAll('mut-group').length === 6);
  const wild = tileOf(node, 'LEU');
  check('the wild type is there and cannot be chosen', wild.disabled && wild.has('wt'));
  check('every other tile can', tiles(node).filter((t) => !t.disabled).length === 19);
  check('the tiles are drawn before anything is scanned', counts.scans === 0);
  flush();
  check('then the residue is scanned once', counts.scans === 1, counts.scans);

  const rows = new Map(mutate.scanResidue(view.structure, indexOfSeq(view.structure, 43)).map((r) => [r.to, r]));
  let agree = 0;
  for (const tile of tiles(node)) {
    const row = rows.get(tile.getAttribute('data-to'));
    if (!row) continue;
    const badge = tile.querySelector('mut-badge').textContent;
    if (badge === (row.clash_count === 0 ? '✓' : String(row.clash_count))) agree++;
  }
  check('each tile carries the module\'s own clash count', agree === 19, `${agree} of 19`);
  check('some are clean and some clash (so the badge says something)',
    [...rows.values()].some((r) => r.clash_count === 0) && [...rows.values()].some((r) => r.clash_count > 0));

  tileOf(node, 'TRP').fire('mouseenter');
  const trp = rows.get('TRP');
  check('hovering a tile shows its row',
    node.querySelector('mut-detail').textContent.startsWith('TRP (tryptophan)')
    && node.querySelector('mut-detail').textContent.includes(`penalty ${trp.score.toFixed(2)}`),
    node.querySelector('mut-detail').textContent);
  tileOf(node, 'TRP').fire('mouseleave');
  check('and leaving it says what the swap is: a model',
    node.querySelector('mut-detail').textContent.includes(INSTANT));

  residueSelected(app, view, 44);
  flush();
  residueSelected(app, view, 43);
  flush();
  check('another residue is another scan, going back is not', counts.scans === 2, counts.scans);
}

section('Staging draws the model and leaves the structure alone');
{
  const structure = ubq();
  const before = snapshot(structure);
  const sequenceBefore = letters(structure);
  const { app, view, node, flush } = mount(structure);
  const preview = app.mutationPreview;
  residueSelected(app, view, 43);
  flush();
  tileOf(node, 'TRP').fire('click');
  check('one preview is drawn', preview.shows.length === 1, preview.shows.length);
  const shown = preview.shows[0];
  const at = indexOfSeq(structure, 43);
  check('it is the same structure with the new residue at that index',
    shown.structure.residues[at].name === 'TRP' && letters(shown.structure)[at] === 'W'
    && letters(shown.structure).split('').every((c, i) => i === at || c === sequenceBefore[i]));
  check('and it says which residue changed', shown.changed.length === 1 && shown.changed[0] === at);

  // Every atom of every OTHER residue is where it was.
  let moved = 0;
  structure.residues.forEach((res, r) => {
    if (r === at) return;
    const other = shown.structure.residues[r];
    for (let k = 0; k <= res.end - res.start; k++) {
      const i = res.start + k, j = other.start + k;
      if (structure.x[i] !== shown.structure.x[j] || structure.y[i] !== shown.structure.y[j]
        || structure.z[i] !== shown.structure.z[j]) moved++;
    }
  });
  check('no other atom moved', moved === 0, `${moved} moved`);
  check('the original structure is the same object and was not written to',
    shown.view === view && same(snapshot(structure).flat(), before.flat()) && letters(structure) === sequenceBefore);

  const row = node.querySelector('mut-row');
  check('the staged change is listed, with what it did',
    row && /A · L43W/.test(row.textContent) && /LEU → TRP/.test(row.textContent), row && row.textContent);
  const built = mutate.mutateStructure(structure, mutate.parseMutations({ 'A-43': 'TRP' }, structure));
  const warnings = built.results[0].warnings;
  check('the module\'s warnings are shown as they are',
    warnings.every((w) => words(node).includes(w)), `${warnings.length} warning(s)`);
  check('and so is its caveat', words(node).includes(built.caveat) && built.caveat.includes('not a prediction'));

  // second change, on another residue
  residueSelected(app, view, 8);
  flush();
  tileOf(node, 'ARG').fire('click');
  check('a second change is staged beside the first', node.querySelectorAll('mut-row').length === 2);
  const latest = preview.shows[preview.shows.length - 1];
  check('and the preview holds both',
    latest.changed.length === 2 && letters(latest.structure)[at] === 'W'
    && letters(latest.structure)[indexOfSeq(structure, 8)] === 'R');

  // remove the first
  node.querySelectorAll('mut-remove')[0].fire('click');
  check('each can be taken out on its own',
    node.querySelectorAll('mut-row').length === 1
    && preview.shows[preview.shows.length - 1].changed.length === 1
    && letters(preview.shows[preview.shows.length - 1].structure)[at] === 'L');

  const clearsBefore = preview.clears;
  node.querySelector('mut-toggle').fire('click');
  check('Remove preview takes the overlay out and keeps the list',
    preview.clears === clearsBefore + 1 && node.querySelectorAll('mut-row').length === 1
    && node.querySelector('mut-toggle').textContent === 'Show preview');
  node.querySelector('mut-toggle').fire('click');
  check('Show preview puts it back', preview.shows.length >= 4
    && node.querySelector('mut-toggle').textContent === 'Remove preview');

  const clears = preview.clears;
  node.querySelector('mut-reset').fire('click');
  check('Reset empties the list and takes the overlay out',
    node.querySelectorAll('mut-row').length === 0 && preview.clears === clears + 1);
  check('and the original is still exactly what it was',
    same(snapshot(structure).flat(), before.flat()) && letters(structure) === sequenceBefore);

  // clicking the staged tile again takes it back out
  tileOf(node, 'TRP').fire('click');
  const n = preview.shows.length;
  tileOf(node, 'TRP').fire('click');
  check('clicking the staged tile again unstages it',
    node.querySelectorAll('mut-row').length === 0 && preview.shows.length === n);
}

section('A change can be typed');
{
  const { app, view, node, flush } = mount(ubq());
  const input = node.querySelector('sel-input');
  input.value = 'A-43';
  enter(input);
  flush();
  check('A-43 selects the residue, and the panel follows',
    app.selection.has(view) && node.onScreen && /A 43 LEU/.test(words(node)));
  input.value = 'A-8-W';
  enter(input);
  check('A-8-W selects and stages it',
    node.querySelectorAll('mut-row').length === 1 && /A · L8W/.test(node.querySelector('mut-row').textContent),
    node.querySelector('mut-row') && node.querySelector('mut-row').textContent);
  input.value = 'A-999';
  enter(input);
  check('a residue that is not there is said so, in words',
    /not in 1UBQ/.test(node.querySelector('sel-error').textContent), node.querySelector('sel-error').textContent);
  input.value = 'A-8-X';
  enter(input);
  check('and so is a target that is not an amino acid', /20 standard|unknown/.test(node.querySelector('sel-error').textContent),
    node.querySelector('sel-error').textContent);
}

section('Predict the change sends two jobs that differ only by the substitution');
{
  const { app, view, node, flush } = mount(ubq());
  residueSelected(app, view, 43);
  flush();
  tileOf(node, 'TRP').fire('click');
  residueSelected(app, view, 8);
  flush();
  tileOf(node, 'ARG').fire('click');
  const shownBefore = app.mutationPreview.shows.length;

  check('it says what it costs: two jobs, a minute and a half each, boot if off',
    /2 jobs/.test(words(node)) && /minute and a half each/.test(words(node)) && /starting up if it is off/.test(words(node)));
  check('and why two samples: one wild-type sample cannot show the noise',
    /One wild-type sample cannot show/.test(words(node)));

  node.querySelector('mut-predict').fire('click');
  await settle();
  check('exactly two requests', app.requests.length === 2, app.requests.length);
  const [first, second] = app.requests.map((r) => r.settings);
  check('one carries the substitutions and one does not',
    Boolean(first.mutate) && second.mutate === undefined && !('mutate' in second));
  check('the mutant has every staged residue',
    JSON.stringify(first.mutate) === JSON.stringify({ 'A-43': 'TRP', 'A-8': 'ARG' }), JSON.stringify(first.mutate));
  check('the same seed, and not zero (zero is a random seed per job)',
    first.seed === second.seed && Number.isInteger(first.seed) && first.seed > 0, `${first.seed} / ${second.seed}`);
  check('the same group, of the kind the server accepts',
    first.group === second.group && /^[A-Za-z0-9_.-]{1,64}$/.test(first.group), first.group);
  check('the same samples, and two by default', first.samples === 2 && second.samples === 2);
  check('the same recycles and model', first.recycles === second.recycles && first.model === second.model
    && first.recycles === 3);
  check('the same chains: the one that holds the changes', first.chains === 'A' && second.chains === 'A');
  check('both are about the structure on screen', app.requests.every((r) => r.view === view));
  check('the preview is as it was', app.mutationPreview.shows.length === shownBefore
    && node.querySelectorAll('mut-row').length === 2);

  node.querySelector('mut-predict').fire('click');
  await settle();
  check('the same pair is not sent twice while it is running', app.requests.length === 2
    && /already running/.test(words(node)), words(node).slice(-200));
  app.jobs.forEach((job) => { job.status = 'done'; });
  app.emit('design');
  node.querySelector('mut-predict').fire('click');
  await settle();
  check('once it is over it can be asked again', app.requests.length === 4, app.requests.length);
  check('with a new seed and a new group', app.requests[2].settings.seed > 0
    && app.requests[2].settings.group !== first.group
    && app.requests[2].settings.seed === app.requests[3].settings.seed);
}
{
  const { app, view, node, flush } = mount(ubq());
  residueSelected(app, view, 43);
  flush();
  tileOf(node, 'TRP').fire('click');
  const samples = node.querySelector('mut-predict-box').querySelectorAll('num')[0];
  samples.value = '3';
  samples.fire('change');
  node.querySelector('mut-predict').fire('click');
  await settle();
  check('the samples are the person\'s, for both jobs', app.requests.length === 2
    && app.requests.every((r) => r.settings.samples === 3));
  samples.value = '99';
  samples.fire('change');
  check('and stop at four', samples.value === '4', samples.value);
  samples.value = '1';
  samples.fire('change');
  check('one sample says there is no noise floor',
    /One sample each: a shift cannot be told from sampling noise/.test(words(node)));
}

section('A send that cannot happen says why, and the preview stays');
async function failing(label, arrange, expect) {
  const { app, view, node, flush } = mount(ubq());
  residueSelected(app, view, 43);
  flush();
  tileOf(node, 'TRP').fire('click');
  const clears = app.mutationPreview.clears;
  const shows = app.mutationPreview.shows.length;
  arrange(app);
  node.querySelector('mut-predict').fire('click');
  await settle();
  const said = node.querySelector('mut-status').textContent;
  check(`${label}: nothing is queued that should not be`, expect.requests === undefined || app.requests.length === expect.requests,
    app.requests.length);
  check(`${label}: said in words`, expect.words.test(said), said);
  check(`${label}: the preview and the list are untouched`,
    app.mutationPreview.clears === clears && app.mutationPreview.shows.length === shows
    && node.querySelectorAll('mut-row').length === 1);
  return { app, node, said };
}
await failing('signed out (401/403 on the options route)', (app) => {
  app.predictAuth = true; app.predictCatalogue = null;
}, { requests: 0, words: /Sign in to predict a complex/ });
await failing('a server that cannot predict', (app) => { app.predictCatalogue = null; },
  { requests: 0, words: /cannot predict a complex/ });
await failing('no GPU', (app) => { app.predictCatalogue = { thresholds: {}, available: false, why: 'no GPU image is deployed here' }; },
  { requests: 0, words: /no GPU image is deployed here/ });
await failing('a 403 on the send (GPU closed to this account)', (app) => {
  app.failWith = () => new Error('server returned 403');
}, { requests: 0, words: /(Sign in|account).*server returned 403|server returned 403/ });
await failing('a missing route', (app) => { app.failWith = () => new Error('server returned 404'); },
  { requests: 0, words: /no way to predict a complex.*404/ });
await failing('the network', (app) => { app.failWith = () => new Error('Failed to fetch'); },
  { requests: 0, words: /Could not reach the server/ });
await failing('the stand-in model', (app) => { app.design.model = 'mock'; },
  { requests: 0, words: /stand-in that predicts nothing/ });
await failing('an alignment on the chain', (app) => {
  const base = app.predictSettings.bind(app);
  app.predictSettings = () => ({ ...base(), msa: { A: '>A\nMQI' } });
}, { requests: 0, words: /alignment/ });
{
  const { app, node } = await failing('the original refused after the mutant was taken', (app) => {
    app.failWith = (settings) => (settings.mutate ? null : new Error('server returned 403'));
  }, { words: /The original was not sent/ });
  check('the mutant that was queued is cancelled, so it does not run alone',
    app.cancelled.length === 1 && app.cancelled[0] === 40 && /was cancelled/.test(node.querySelector('mut-status').textContent),
    `${app.cancelled}`);
}
{
  // The deployed Lambda today predates point mutation: it takes `mutate`, ignores it, and queues a
  // wild type whose `source` carries no mutations. Sending the original after it would spend two
  // GPU jobs on the same prediction and then compare it with itself.
  const { app, node } = await failing('a server that predates point mutation', (app) => {
    const sends = app.predictStructure.bind(app);
    app.predictStructure = async (v, settings) => {
      const { mutate, ...asked } = settings;
      const job = await sends(v, asked);
      job.source = '';
      return job;
    };
  }, { requests: 1, words: /did not apply the change/ });
  check('the one job it queued is cancelled, and no wild type follows it',
    app.cancelled.length === 1 && app.cancelled[0] === 40 && app.requests.length === 1
    && /cancelled so it does not run/.test(node.querySelector('mut-status').textContent),
    `${app.cancelled} / ${app.requests.length}`);
}
{
  const { app, view, node, flush } = mount(ubq());
  residueSelected(app, view, 43);
  flush();
  tileOf(node, 'TRP').fire('click');
  const chains = node.querySelector('mut-predict-box').querySelectorAll('token')[0];
  chains.value = 'B';
  chains.fire('change');
  node.querySelector('mut-predict').fire('click');
  await settle();
  check('chains that leave out the changed one are refused',
    app.requests.length === 0 && /must include A/.test(node.querySelector('mut-status').textContent),
    node.querySelector('mut-status').textContent);
}
{
  const error = Object.assign(new Error('no answer came back from the server'), { name: 'NetworkError' });
  check('a network error is passed through in its own words', plainFailure(error).includes('no answer came back'));
}

section('What moved: rebuilt from the job list, so it is there after a reload');
const mutations = [{ chain: 'A', number: 43, insertion: '', id: 'A', index: 42, from: 'LEU', to: 'TRP' }];
function pair(group, over = {}) {
  const designs = (n) => Array.from({ length: n }, (_, i) => ({ name: `boltz_0${i + 1}`, metrics: { rank: i + 1 } }));
  const wild = { id: 11, kind: 'predict', status: 'done', progress: 2, total: 2, name: '1UBQ', designs: designs(2),
    source: { file: '1UBQ', group }, ...(over.wild || {}) };
  const mutant = { id: 12, kind: 'predict', status: 'done', progress: 2, total: 2, name: '1UBQ-L43W', designs: designs(2),
    source: { file: '1UBQ', mutations, group }, ...(over.mutant || {}) };
  return [mutant, wild];     // newest first, as the server lists them
}
/** Predictions for job ids 11 (wild type) and 12 (mutant), from the crystal. */
function predictions(app, { wildSamples = 2, renumber = 0 } = {}) {
  const wild = Array.from({ length: wildSamples }, (_, k) => {
    const s = shaken(ubq(), 0.15, 100 + k);
    s.name = `boltz_0${k + 1}`;
    return s;
  });
  const mutant = Array.from({ length: 2 }, (_, k) => {
    const base = ubq();
    const built = mutate.mutateStructure(base, mutate.parseMutations({ 'A-43': 'TRP' }, base)).structure;
    // a local move: a few residues around the site go 2.5 Å
    for (let r = indexOfSeq(built, 41); r <= indexOfSeq(built, 46); r++) {
      const res = built.residues[r];
      for (let i = res.start; i <= res.end; i++) built.x[i] += 2.5;
    }
    shaken(built, 0.15, 200 + k);
    if (renumber) for (const res of built.residues) res.seq += renumber;
    built.name = `boltz_0${k + 1}`;
    return built;
  });
  app.predictions.set(11, wild);
  app.predictions.set(12, mutant);
  return { wild, mutant };
}
{
  // "reload": a brand new section, a brand new app, the same list from the server
  const { app, view, node, counts } = mount(ubq());
  app.jobs = pair('mut-abc', { mutant: { status: 'running', progress: 1, stage: 'sampling', designs: [] } });
  app.emit('design');
  check('a pair found in the job list shows without anything being staged', node.onScreen && node.querySelectorAll('mut-card').length === 1);
  const card = () => node.querySelector('mut-card');
  check('it is the pair for that group and says which change', /L43W/.test(card().textContent) && /mut-abc/.test(card().textContent));
  check('it shows live progress: the mutant is running, 1 of 2, and what it is doing',
    /running 1\/2 · sampling/.test(card().textContent) && /wild type.*#11.*done/.test(card().textContent),
    card().textContent);
  check('nothing is loaded or compared yet, and nothing loads itself', app.loads.length === 0 && counts.compares.length === 0);

  app.jobs = pair('mut-abc', { mutant: { status: 'failed', error: 'Boltz-1 was killed: out of memory', designs: [] } });
  app.emit('design');
  check('a failed job shows the job\'s own error', /Boltz-1 was killed: out of memory/.test(card().textContent)
    && /did not finish/.test(card().textContent));
  check('and offers no comparison', !node.querySelector('mut-show'));

  app.jobs = pair('mut-abc');
  app.emit('design');
  check('both done: it waits to be asked, because a reload must not load four structures unasked',
    Boolean(node.querySelector('mut-show')) && app.loads.length === 0);

  const made = predictions(app);
  node.querySelector('mut-show').fire('click');
  await settle(8);
  check('asked, it loads all samples of both, best first',
    app.loads.map((l) => l.join(':')).join() === '11:0,11:1,12:0,12:1', app.loads.map((l) => l.join(':')).join());
  check('compareMutant got both wild-type samples and both mutant samples, the first as the best',
    counts.compares.length === 1 && counts.compares[0].baseline.length === 2 && counts.compares[0].mutant.length === 2
    && counts.compares[0].baseline[0] === made.wild[0] && counts.compares[0].mutant[0] === made.mutant[0]);
  check('and was told which residue changed',
    JSON.stringify(counts.compares[0].mutated) === JSON.stringify([{ chain: 'A', number: 43, insertion: '' }]));
  const result = shift.compareMutant({ baseline: made.wild, mutant: made.mutant,
    mutated: [{ chain: 'A', number: 43, insertion: '' }] });
  check('the card says what the module said: the verdict, word for word', card().textContent.includes(result.verdict));
  check('the core, the samples and the floor are the module\'s numbers',
    card().textContent.includes(`${result.core.core_rmsd.toFixed(2)} Å over ${result.core.core_residues} residues`)
    && /wild type 2, mutant 2/.test(card().textContent)
    && card().textContent.includes(`${result.summary.floor_median.toFixed(2)}–${result.summary.floor_max.toFixed(2)} Å`));
  check('the shift colours are painted on the first mutant sample, and nowhere else',
    app.mutationPreview.paints.length === 1 && app.mutationPreview.paints[0].view === app.views.find((v) => v.structure === made.mutant[0]));
  const paint = app.mutationPreview.paints[0];
  let wrong = 0;
  let painted = 0;
  for (const row of result.residues) {
    const j = indexOfSeq(made.mutant[0], row.number);
    painted++;
    if (paint.values[j] !== result.values[row.index]) wrong++;
  }
  check('with the module\'s own values, residue for residue', wrong === 0 && painted === result.residues.length && painted > 60,
    `${painted} residues, ${wrong} different`);
  check('on the module\'s scale', paint.max === result.scale.max && paint.max === 3);
  check('the legend says the scale and where the noise floor is',
    card().querySelector('mut-ramp') && card().querySelector('mut-floor')
    && card().textContent.includes('0 Å') && card().textContent.includes(`noise floor ${result.summary.floor_median.toFixed(2)} Å`));
  check('samples beyond the best are loaded but not drawn, and the views are named',
    app.views.filter((v) => v.visible === false).length === 2
    && app.views.some((v) => /wild type · sample 1/.test(v.label)) && app.views.some((v) => /L43W · sample 2/.test(v.label)));

  const local = result.moved.local;
  const rows = card().querySelectorAll('mut-moved-row');
  check('the residues that moved are listed, and the list is the module\'s',
    local.length > 0 && rows.length >= Math.min(10, local.length) && rows.some((r) => r.getAttribute('data-label') === local[0].label),
    `${local.length} near the site`);
  rows.find((r) => r.getAttribute('data-label') === local[0].label).fire('click');
  const selected = app.selection.get(app.views.find((v) => v.structure === made.mutant[0]));
  const row = result.residues.find((r) => r.label === local[0].label);
  const expect = made.mutant[0].residues[indexOfSeq(made.mutant[0], row.number)];
  check('clicking one selects that residue in the mutant and zooms to it',
    selected && selected[expect.start] === 1 && countMask(selected) === expect.end - expect.start + 1 && app.framed >= 1);

  card().querySelector('mut-drag').fire('click');
  check('the drag button pairs wild type and mutant and holds the core still',
    app.landscape.at(-1) === 'twostate' && app.morphs.length === 1
    && app.morphs[0].a.structure === made.wild[0] && app.morphs[0].b.structure === made.mutant[0]
    && app.morphs[0].hold === coreSelection(result.residues) && app.morphs[0].hold.length > 10, app.morphs[0] && app.morphs[0].hold);
  const mask = compileSelection(app.morphs[0].hold)(made.wild[0]);
  const inCore = result.residues.filter((r) => r.core).length;
  check('and that selection is the core, read by the selection language',
    describeSelection(made.wild[0], mask).residues === inCore, `${describeSelection(made.wild[0], mask).residues} of ${inCore}`);
}
{
  const { app, node, counts } = mount(ubq());
  app.jobs = pair('mut-one', { wild: { designs: [{ name: 'boltz_01', metrics: { rank: 1 } }] } });
  const made = predictions(app, { wildSamples: 1 });
  app.emit('design');
  node.querySelector('mut-show').fire('click');
  await settle(8);
  check('one wild-type sample: the card says there is no noise floor',
    /none: one wild-type sample/.test(node.querySelector('mut-card').textContent)
    && /one sample each: a shift here cannot be told from sampling noise|One wild-type sample/i.test(node.querySelector('mut-card').textContent),
    node.querySelector('mut-card').textContent.slice(0, 300));
  check('and does not draw a floor marker', !node.querySelector('mut-floor'));
  void made; void counts;
}
{
  const { app, node } = mount(ubq());
  app.jobs = pair('mut-bad');
  predictions(app, { renumber: 100 });
  app.emit('design');
  let thrown = null;
  try { node.querySelector('mut-show').fire('click'); await settle(8); } catch (e) { thrown = e; }
  check('numbering that does not match is shown, not thrown',
    thrown === null && /Not compared:/.test(node.querySelector('mut-card').textContent)
    && /A43/.test(node.querySelector('mut-card').textContent), node.querySelector('mut-card').textContent.slice(0, 260));
  check('and nothing is painted', app.mutationPreview.paints.length === 0);
  check('with a way to try again', Boolean(node.querySelector('mut-retry')));
}
{
  const { app, node } = mount(ubq());
  app.jobs = pair('mut-fake', { mutant: { designs: [{ name: 'boltz_01', metrics: { placeholder: true, rank: 1 } }] } });
  predictions(app);
  app.emit('design');
  node.querySelector('mut-show').fire('click');
  await settle(8);
  check('placeholder structures from the stand-in runner are not compared',
    app.loads.length === 0 && /placeholder structures/.test(node.querySelector('mut-card').textContent));
}
{
  const { app, view, node, flush } = mount(ubq());
  residueSelected(app, view, 43);
  flush();
  tileOf(node, 'TRP').fire('click');
  node.querySelector('mut-predict').fire('click');
  await settle();
  predictions(app);
  check('a pair sent from here is waiting on its jobs, not loading them',
    app.requests.length === 2 && app.loads.length === 0 && node.querySelectorAll('mut-card').length === 1);
  // the jobs finish: the server's records are the ones the section sent
  const mutantJob = app.jobs.find((j) => j.source.mutations);
  const wildJob = app.jobs.find((j) => !j.source.mutations);
  Object.assign(mutantJob, { status: 'done', id: 12, designs: [{ name: 'boltz_01', metrics: { rank: 1 } }, { name: 'boltz_02', metrics: { rank: 2 } }] });
  Object.assign(wildJob, { status: 'done', id: 11, designs: [{ name: 'boltz_01', metrics: { rank: 1 } }, { name: 'boltz_02', metrics: { rank: 2 } }] });
  app.emit('design');
  await settle(10);
  check('and when both are done it loads and compares them by itself',
    app.loads.length === 4 && app.mutationPreview.paints.length === 1 && /L43W/.test(node.querySelector('mut-card').textContent));
}
{
  const jobs = [...pair('g1'), { id: 5, kind: 'fold', status: 'done', source: { group: 'x' } },
    { id: 4, kind: 'predict', status: 'done', source: { file: 'a' } }];
  check('pairs are read from source.group and source.mutations alone',
    pairsIn(jobs).length === 1 && pairsIn(jobs)[0].baseline.id === 11 && pairsIn(jobs)[0].mutant.id === 12);
  check('a group with no wild-type job still has its mutant listed', pairsIn([pair('g2')[0]])[0].baseline === null);
}

{
  // valuesFor matches by chain, number and insertion code, not by position: a mutant whose
  // residue list is a different length must still get each residue's own number.
  const baseline = ubq();
  const cut = previewModule.extract(baseline, baseline.residues.map((_, i) => i).filter((i) => i >= 10), 'cut').structure;
  const rows = baseline.residues.filter((r) => r.kind === Kind.PROTEIN).map((r, k) => (
    { chain: 'A', number: r.seq, insertion: '', index: k }));
  const result = { residues: rows, values: rows.map((r) => r.number / 10) };
  const got = valuesFor(cut, result);
  const wrong = cut.residues.filter((r, j) => r.kind === Kind.PROTEIN && got[j] !== r.seq / 10).length;
  check('shift values follow the residue, not its position in the list',
    cut.residues.length === baseline.residues.length - 10 && wrong === 0 && got[0] === 1.1, `${wrong} wrong, first ${got[0]}`);
  const unknown = valuesFor(cut, { residues: [], values: [] });
  check('a residue nothing was computed for gets no number, not zero', unknown.every((v) => v === null));
}

section('The scene code, real three.js with no GL');
{
  const structure = ubq();
  const viewer = { world: new THREE.Group(), helpers: new THREE.Group(), requestRender() { this.renders = (this.renders || 0) + 1; } };
  const handlers = {};
  const app = { viewer, views: [], on(e, f) { (handlers[e] = handlers[e] || []).push(f); } };
  const view = new StructureView(structure, 1, 0);
  view.build();
  viewer.world.add(view.group);
  app.views.push(view);
  const preview = new previewModule.MutationPreview(app);
  const changes = mutate.parseMutations({ 'A-45': 'TRP', 'A-12': 'ARG' }, structure);
  const built = mutate.mutateStructure(structure, changes);
  const changed = changes.map((c) => c.residueIndex);
  const done = preview.show({ view, structure: built.structure, changed, results: built.results });

  check('the overlay is two groups, in helpers (which picking skips) and not in the world',
    viewer.helpers.children.length === 2 && viewer.world.children.length === 1
    && viewer.helpers.children.every((g) => /mutation-preview/.test(g.name)));
  check('the new residues are drawn as the new residues',
    preview.now.structure.residues.filter((r) => r.seq === 45 || r.seq === 12).map((r) => r.name).sort().join() === 'ARG,TRP');
  check('and the deposited ones, faint, are the deposited ones',
    preview.was.structure.residues.map((r) => r.name).sort().join() === 'PHE,THR'
    && preview.was.instanceMaterial.transparent && preview.was.instanceMaterial.opacity < 0.6);

  // who is drawn with them: every residue within 5 Å, and nothing that is not
  const dist = (a, b) => Math.hypot(a.x - b.x, a.y - b.y, a.z - b.z);
  const s = built.structure;
  const near = new Set();
  for (const r of changed) {
    const res = s.residues[r];
    for (let q = 0; q < s.residues.length; q++) {
      const other = s.residues[q];
      if (q === r || other.kind === Kind.WATER) continue;
      let hit = false;
      for (let i = res.start; i <= res.end && !hit; i++) {
        for (let j = other.start; j <= other.end; j++) {
          if (dist({ x: s.x[i], y: s.y[i], z: s.z[i] }, { x: s.x[j], y: s.y[j], z: s.z[j] }) <= 5
            && s.element[i] !== 1 && s.element[j] !== 1) { hit = true; break; }
        }
      }
      if (hit) near.add(q);
    }
  }
  const drawn = new Set(preview.now.structure.residues.map((r) => `${r.seq}${r.name}`));
  const expected = new Set([...near, ...changed].map((q) => `${s.residues[q].seq}${s.residues[q].name}`));
  check('the neighbours are exactly the residues within 5 Å of a swapped one',
    drawn.size === expected.size && [...expected].every((k) => drawn.has(k)), `${drawn.size} drawn, ${expected.size} expected`);
  check('coordinates in the overlay are the structure\'s own',
    preview.now.structure.residues.every((res) => {
      const q = s.residues.findIndex((r) => r.seq === res.seq && r.name === res.name);
      const a = s.residues[q];
      return res.end - res.start === a.end - a.start
        && preview.now.structure.x[res.start] === s.x[a.start] && preview.now.structure.z[res.end] === s.z[a.end];
    }));

  const ownResidue = built.results.some((r) => r.clashes.some((k) => k.other.number === structure.residues[r.residueIndex].seq
    && k.other.chain === structure.chains[structure.residues[r.residueIndex].chainIndex].id));
  check('one of the clashes is with the swapped residue\'s own backbone, the case the lookup has to handle', ownResidue);
  const total = built.results.reduce((n, r) => n + Math.min(r.clash_count, r.clashes.length), 0);
  check('every clash the module reported is a marker, between the two atoms it named',
    preview.clashes.length === total && total > 0, `${preview.clashes.length} markers, ${total} clashes`);
  const c = preview.clashes[0];
  check('and the line is as long as the module said (to its rounding)',
    Math.abs(Math.hypot(c.a[0] - c.b[0], c.a[1] - c.b[1], c.a[2] - c.b[2]) - c.distance) < 0.02,
    `${Math.hypot(c.a[0] - c.b[0], c.a[1] - c.b[1], c.a[2] - c.b[2]).toFixed(3)} vs ${c.distance}`);
  let ball = null;
  preview.markers.traverse((n) => { if (n.isInstancedMesh) ball = n; });
  check('with a red ball for each', ball && ball.count === preview.clashes.length);

  // move the original, and the overlay must follow it: the same atom, the same world point
  view.group.position.add(new THREE.Vector3(7, -3, 2));
  view.group.quaternion.setFromAxisAngle(new THREE.Vector3(1, 2, 3).normalize(), 0.8);
  const unit = view.units.get('A');
  unit.group.quaternion.setFromAxisAngle(new THREE.Vector3(0, 1, 0), 0.35);
  unit.group.position.x += 2;
  view.group.updateMatrixWorld(true);
  const bad = () => { for (const f of handlers.transform) f(); };
  bad();
  let worst = 0;
  for (const res of preview.now.structure.residues) {
    const original = structure.residues.find((r) => r.seq === res.seq && r.kind === Kind.PROTEIN);
    const a = view.atomWorldPosition(original.ca);
    const b = preview.now.atomWorldPosition(res.ca);
    worst = Math.max(worst, a.distanceTo(b));
  }
  for (const res of preview.was.structure.residues) {
    const original = structure.residues.find((r) => r.seq === res.seq);
    worst = Math.max(worst, view.atomWorldPosition(original.ca).distanceTo(preview.was.atomWorldPosition(res.ca)));
  }
  check('after the original is moved and turned, every overlay atom is on its original', worst < 2e-3, `worst ${worst.toExponential(1)} Å`);
  // and the clash markers are in the same frame
  const other = preview.clashes.find((k) => !changed.some((r) => structure.residues[r].seq === k.other.number));
  preview.markers.updateMatrixWorld(true);
  let markerOff = Infinity;
  if (other) {
    const res = structure.residues.find((r) => r.seq === other.other.number);
    let atom = -1;
    for (let i = res.start; i <= res.end; i++) if (structure.atomName[i] === other.other.atom) atom = i;
    markerOff = preview.markers.localToWorld(new THREE.Vector3(...other.b)).distanceTo(view.atomWorldPosition(atom));
  }
  check('and the clash markers moved with it: a marker end is on the atom it names, in the moved frame',
    markerOff < 1e-3, `off by ${markerOff}`);

  const frames = viewer.renders;
  preview.clear();
  check('clearing removes both groups and the markers, and asks for a frame',
    viewer.helpers.children.length === 0 && viewer.world.children.length === 1 && !preview.active && viewer.renders > frames);
  check('the original is still there, built, and unchanged in sequence',
    view.group.parent === viewer.world && letters(structure) === letters(ubq()));

  // the colours of a painted shift, from a real StructureView
  const painted = new StructureView(ubq(), 2, 1);
  painted.build();
  const values = new Array(painted.structure.residues.length).fill(null);
  values[3] = 0; values[4] = 1.5; values[5] = 3; values[6] = 99;
  preview.paint(painted, values, 3);
  const rgb = (hex) => colors.hexToLinear(hex);
  const at = (r) => Array.from(painted.atomColors.slice(painted.structure.residues[r].start * 3, painted.structure.residues[r].start * 3 + 3));
  const near3 = (a, b) => a.every((v, i) => Math.abs(v - b[i]) < 1e-5);
  check('the view is on the shift scheme and was given the values', painted.colorScheme === 'shift' && painted.shiftValues === values && painted.shiftMax === 3);
  check('a residue that did not move is the pale end of the ramp', near3(at(3), rgb(colors.SHIFT_STOPS[0])), at(3).join());
  check('one at the top of the scale is the red end', near3(at(5), rgb(colors.SHIFT_STOPS[3])));
  check('half way is between, not an end', !near3(at(4), at(3)) && !near3(at(4), at(5)));
  check('one beyond the scale does not go past the top', near3(at(6), at(5)));
  check('a residue nothing was measured for is grey, not the bottom of the scale',
    near3(at(10), rgb(0x6b7280)) && !near3(at(10), at(3)));
  const empty = new StructureView(ubq(), 3, 2);
  empty.build();
  empty.setColorScheme('shift');
  const chain = new StructureView(ubq(), 4, 2);
  check('a view with no values keeps chain colours, as the unfolding scheme does',
    near3(Array.from(empty.atomColors.slice(0, 3)), Array.from(chain.atomColors.slice(0, 3)))
    && !near3(Array.from(empty.atomColors.slice(0, 3)), rgb(0x6b7280)));
}

section('The real App: the request it sends, and the overlay it owns');
{
  const mk = () => ({ hidden: false, textContent: '' });
  const app = new App({ viewport: {}, labels: document.createElement('div'), loading: mk(), loadingText: mk() });
  check('the app has an overlay for the section to use',
    app.mutationPreview instanceof previewModule.MutationPreview && app.mutationPreview.app === app);
  const view = await app.loadText(UBQ, '1ubq.pdb');
  sent.length = 0;
  const job = await app.predictStructure(view, { chains: 'A', seed: 77, samples: 2, recycles: 3,
    group: 'mut-x', mutate: { 'A-43': 'TRP' }, model: 'ec2' });
  const post = sent.find((r) => r.method === 'POST');
  check('predictStructure posts to the predict route', post && /api\/predict$/.test(post.path), post && post.path);
  check('with the settings the caller chose, untouched',
    JSON.stringify(post.body.settings) === JSON.stringify({ chains: 'A', seed: 77, samples: 2, recycles: 3,
      group: 'mut-x', mutate: { 'A-43': 'TRP' }, model: 'ec2' }));
  check('and the structure on screen, as PDB text, with its name',
    /^ATOM  /m.test(post.body.pdb) && / LEU A\s+43 /.test(post.body.pdb) && post.body.name === '1UBQ',
    `${(post.body.pdb.match(/^(ATOM|HETATM)/gm) || []).length} atoms`);
  check('the job is in the list the cards are drawn from', app.jobs[0] === job && job.id === 7);

  nextAnswer = () => ({ status: 403, body: { error: 'the GPU is not open to this account' } });
  let said = '';
  try { await app.predictStructure(view, { chains: 'A', seed: 1 }); } catch (e) { said = e.message; }
  check('a 403 comes back as the server\'s own words', /the GPU is not open to this account/.test(said), said);
  nextAnswer = () => ({ status: 404, body: { error: 'no route' } });
  try { await app.predictStructure(view, { chains: 'A', seed: 1 }); } catch (e) { said = e.message; }
  check('a missing route comes back as a sentence about the server', /cannot predict a complex/.test(said), said);
  nextAnswer = () => ({ status: 200, body: { id: 7 } });

  // the real section on the real app: a real selection, a real overlay
  const container = document.createElement('div');
  dom.appendChild(container);
  const node = mutateSection(app);
  container.appendChild(node);
  check('on the real app, nothing selected is nothing shown', !node.onScreen);
  app.selectAtoms(view, maskForResidue(view.structure, view.structure.residues[indexOfSeq(view.structure, 43)]));
  check('one residue selected shows it', node.onScreen && /A 43 LEU/.test(words(node)));
  await new Promise((r) => setTimeout(r, 30));
  check('and the scan arrives by itself', tiles(node).filter((t) => t.querySelector('mut-badge').textContent).length === 19);
  const sticks = () => app.mutationPreview.now;
  const helpers0 = app.viewer.helpers.children.length;
  tileOf(node, 'TRP').fire('click');
  check('a tile draws the overlay in the real scene, and not in the document',
    app.mutationPreview.active && app.views.length === 1 && app.viewer.helpers.children.length === helpers0 + 2);
  check('the overlay\'s new residue is a tryptophan', sticks().structure.residues.some((r) => r.seq === 43 && r.name === 'TRP'));
  const before = app.viewer.renders;
  app.emit('transform');
  check('a move of the original is followed', app.viewer.renders > before);
  node.querySelector('mut-reset').fire('click');
  check('Reset takes it out of the real scene', !app.mutationPreview.active && app.viewer.helpers.children.length === helpers0);
  check('the structure on screen is still the crystal\'s', letters(view.structure) === letters(ubq()));

  // the section on the real inspector's line: createInspector must build it
  const { createInspector } = await src('ui/inspector.js');
  const holder = document.createElement('div');
  let built = null;
  try { createInspector(app, holder); built = holder; } catch (e) { built = e; }
  check('the inspector builds the section (one line in createInspector)',
    built === holder && holder.querySelectorAll('mut').length === 1, built instanceof Error ? built.message : '');
}

await settle(6);
section('Nothing the panel did went unhandled');
check('no rejected promise was left behind by a click', unhandled.length === 0, unhandled.join(' ; '));

console.log(`\n${passed} passed, ${failed} failed`);
process.exit(failed ? 1 : 0);
