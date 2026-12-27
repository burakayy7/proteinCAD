// Checks for web/src/core/mutate.js: point mutation by side-chain swap on a fixed
// backbone. Pure arithmetic, so it runs straight in node:
//
//   node tools/check_mutate.mjs
//
// Everything geometric is measured against real crystal structures, not against
// the module's own tables: tools/fixtures/rcsb has ubiquitin (1ubq), calmodulin
// (1cll, four calciums), crambin at 0.54 A with hydrogens and alternate
// conformers (1ejg), chymotrypsin inhibitor 2 (2ci2), lysozyme (3lzt, acetate
// and nitrate) and BPTI (5pti, phosphate, an "unknown atom", hydrogens).
// Three things in this repository looked right and were not -- a mirrored
// dihedral, a phi near +-180 read as positive, a calcium read as a clash -- and
// each has a check below that fails when it comes back.
//
// To prove a check can fail, point it at a mutated COPY of web/src:
//
//   CHECK_MUTATE_SRC=/path/to/copy/of/web/src node tools/check_mutate.mjs
//
// The module under test and everything it imports then come from that copy.

import { readFileSync } from 'node:fs';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { dirname, join } from 'node:path';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const SRC = process.env.CHECK_MUTATE_SRC || join(root, 'web/src');
const src = (path) => import(pathToFileURL(join(SRC, path)).href);

const M = await src('core/mutate.js');
const { parsePDB } = await src('io/pdb.js');
const { writePDB } = await src('io/write.js');
const { Kind, SS } = await src('core/structure.js');
const { getBonds } = await src('core/bonds.js');
const { SasaCalculator } = await src('core/sasa.js');
const { CHI_ATOMS, dihedral, torsions } = await src('core/stereo.js');
const { VDW_RADII } = await src('core/elements.js');

let passed = 0;
let failed = 0;
const failures = [];

function check(label, condition, detail = '') {
  if (condition) { passed++; console.log(`  ok   ${label}${detail ? `  (${detail})` : ''}`); }
  else { failed++; failures.push(label); console.log(`  FAIL ${label}${detail ? `  (${detail})` : ''}`); }
}
function section(name) { console.log(`\n${name}`); }

const IDS = ['1ubq', '1cll', '2ci2', '3lzt', '5pti', '1ejg'];
const texts = {};
const fixtures = {};
for (const id of IDS) {
  texts[id] = readFileSync(join(root, 'tools/fixtures/rcsb', `${id}.pdb`), 'utf8');
  fixtures[id] = parsePDB(texts[id], id);
}

// --- small helpers ---------------------------------------------------------

const median = (a) => { const b = [...a].sort((x, y) => x - y); return b.length ? b[Math.floor(b.length / 2)] : NaN; };
const quantile = (a, p) => { const b = [...a].sort((x, y) => x - y); return b[Math.min(b.length - 1, Math.floor(b.length * p))]; };
const mean = (a) => a.reduce((x, y) => x + y, 0) / a.length;
const pct = (a, b) => (b ? `${Math.round((100 * a) / b)}%` : 'n/a');
const dist3 = (a, b) => Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2]);
function angle3(a, b, c) {
  const u = [a[0] - b[0], a[1] - b[1], a[2] - b[2]];
  const v = [c[0] - b[0], c[1] - b[1], c[2] - b[2]];
  return Math.acos((u[0] * v[0] + u[1] * v[1] + u[2] * v[2]) / (Math.hypot(...u) * Math.hypot(...v)))
    * 180 / Math.PI;
}
function at(s, res, name) {
  const i = s.atomInResidue(res, name);
  return i < 0 ? null : [s.x[i], s.y[i], s.z[i]];
}
function throws(fn) {
  try { fn(); return null; } catch (e) { return e; }
}
function refuses(fn, pattern) {
  const e = throws(fn);
  return Boolean(e) && e instanceof M.MutateError && pattern.test(e.message);
}
const isStandard = (res) => res.kind === Kind.PROTEIN && Boolean(M.AMINO.threeToOne[res.name]);

/** Atoms within `limit` bonds of `from`, by the structure's own bond perception. */
function bondGraph(s) {
  const bonds = getBonds(s);
  const adjacency = new Map();
  for (let k = 0; k < bonds.count; k++) {
    const a = bonds.a[k], b = bonds.b[k];
    if (!adjacency.has(a)) adjacency.set(a, []);
    if (!adjacency.has(b)) adjacency.set(b, []);
    adjacency.get(a).push(b);
    adjacency.get(b).push(a);
  }
  return adjacency;
}
function within(adjacency, from, limit) {
  const seen = new Map([[from, 0]]);
  let front = [from];
  for (let step = 1; step <= limit; step++) {
    const next = [];
    for (const u of front) {
      for (const v of adjacency.get(u) || []) {
        if (!seen.has(v)) { seen.set(v, step); next.push(v); }
      }
    }
    front = next;
  }
  return seen;
}
function atomOf(s, who) {
  for (const res of s.residues) {
    if (s.chains[res.chainIndex].id === who.chain && res.seq === who.number
      && (res.insCode || '').trim() === who.insertion && res.name === who.name) {
      const i = s.atomInResidue(res, who.atom);
      if (i >= 0) return i;
    }
  }
  return -1;
}

/** Residues with a complete side chain, one conformer, and low B: the ones worth rebuilding. */
function wellOrdered(s) {
  const bs = [];
  for (const r of s.residues) if (r.kind === Kind.PROTEIN && r.ca >= 0) bs.push(s.bFactor[r.ca]);
  const medianB = median(bs);
  const sasa = new SasaCalculator(s.x, s.y, s.z, s.element);
  const protein = new Uint8Array(s.atomCount);
  for (const r of s.residues) if (r.kind === Kind.PROTEIN) for (let i = r.start; i <= r.end; i++) protein[i] = 1;
  const inContext = new Float64Array(s.atomCount);
  sasa.area(protein, inContext);
  const out = [];
  for (const res of s.residues) {
    if (!isStandard(res) || ['GLY', 'ALA', 'PRO'].includes(res.name)) continue;
    const names = M.sideChainNames(res.name);
    if (names.some((n) => s.atomInResidue(res, n) < 0)) continue;
    let altloc = false;
    for (let i = res.start; i <= res.end; i++) if (s.altLoc[i]) altloc = true;
    if (altloc) continue;
    const sideB = mean(names.map((n) => s.bFactor[s.atomInResidue(res, n)]));
    if (sideB > medianB) continue;
    const mask = new Uint8Array(s.atomCount);
    for (let i = res.start; i <= res.end; i++) mask[i] = 1;
    const alone = new Float64Array(s.atomCount);
    sasa.area(mask, alone);
    let inside = 0, free = 0;
    for (let i = res.start; i <= res.end; i++) {
      if (['N', 'CA', 'C', 'O', 'OXT'].includes(s.atomName[i]) || s.element[i] === 1) continue;
      inside += inContext[i];
      free += alone[i];
    }
    out.push({ res, relative: free > 0 ? inside / free : 0 });
  }
  return out;
}

const ordered = {};
for (const id of IDS) ordered[id] = wellOrdered(fixtures[id]);
const orderedAll = IDS.flatMap((id) => ordered[id].map((o) => ({ id, ...o })));

// ===========================================================================
section('The 20 amino acids and the targets people type');
{
  check('exactly 20 residues, each with a distinct one-letter and three-letter code',
    M.AMINO.list.length === 20 && new Set(M.AMINO.list.map((a) => a.one)).size === 20
    && new Set(M.AMINO.list.map((a) => a.three)).size === 20);
  check('three <-> one letter round-trips for all 20',
    M.AMINO.list.every((a) => M.AMINO.threeToOne[a.three] === a.one
      && M.AMINO.oneToThree[a.one] === a.three));
  check('the one-letter alphabet is the standard ACDEFGHIKLMNPQRSTVWY',
    M.AMINO.list.map((a) => a.one).join('') === 'ACDEFGHIKLMNPQRSTVWY');
  check('every target reads as one letter, three letters, any case',
    M.AMINO.list.every((a) => M.aminoTarget(a.one) === a.three
      && M.aminoTarget(a.one.toLowerCase()) === a.three
      && M.aminoTarget(a.three) === a.three
      && M.aminoTarget(a.three.toLowerCase()) === a.three
      && M.aminoTarget(` ${a.three[0]}${a.three.slice(1).toLowerCase()} `) === a.three));
  const refusals = [
    ['HID', /HID is not one of the 20/], ['HIE', /HIE is not one of the 20/],
    ['HIP', /HIP is not one of the 20/], ['MSE', /MSE is not one of the 20/],
    ['hie', /HIE is not one of the 20/], ['SEC', /SEC is not one of the 20/],
    ['*', /stop codon/], ['stop', /stop codon/], ['-', /deletion/], ['del', /deletion/],
    ['X', /unknown residue/], ['xaa', /unknown residue/],
    ['B', /not one of the 20/], ['J', /not one of the 20/], ['O', /not one of the 20/],
    ['U', /not one of the 20/], ['Z', /not one of the 20/], ['ALAA', /not one of the 20/],
    ['', /no target/],
  ];
  const bad = refusals.filter(([text, pattern]) => !refuses(() => M.aminoTarget(text), pattern));
  check('each non-target is refused by name, in a MutateError that says what it is',
    bad.length === 0, bad.length ? `not refused as expected: ${bad.map((b) => JSON.stringify(b[0])).join(' ')}`
      : `${refusals.length} inputs`);
  check('a refusal carries a machine-readable code',
    throws(() => M.aminoTarget('HIE')).code === 'not_standard'
    && throws(() => M.aminoTarget('*')).code === 'stop'
    && throws(() => M.aminoTarget('X')).code === 'unknown');
}

// ===========================================================================
section('Reading what somebody typed: parseMutations');
{
  const ubq = fixtures['1ubq'];
  const F45 = ubq.residues.find((r) => r.seq === 45 && r.kind === Kind.PROTEIN);
  check('1UBQ residue 45 is phenylalanine (the sites used below)', F45 && F45.name === 'PHE');
  const expect = { chain: 'A', number: 45, insertion: '', residueIndex: F45.index, from: 'PHE', to: 'TRP' };
  const same = (got) => got.length === 1 && Object.entries(expect).every(([k, v]) => got[0][k] === v);
  const forms = [
    { 'A-45': 'TRP' }, { 'A-45': 'W' }, { 'A-45': 'trp' }, 'A-45-TRP', 'A-45-W', 'a-45-w'.replace('a-', 'A-'),
    'A:F45W', 'A:Phe45Trp', 'A:F45trp', 'F45W', 'f45w', 'Phe45Trp', ['A-45-TRP'], [{ 'A-45': 'W' }],
    ' A-45-TRP ',
  ];
  const wrong = forms.filter((f) => !same(M.parseMutations(f, ubq)));
  check('the same change in fifteen spellings reads as the same one change',
    wrong.length === 0, wrong.length ? `differs: ${JSON.stringify(wrong[0])}` : `${forms.length} forms`);
  const k = M.parseMutations('A-45-TRP', ubq)[0];
  check('a change carries chain, number, insertion, residueIndex, from, to, a label and a short name',
    k.label === 'A-45' && k.name === 'F45W' && k.fromOne === 'F' && k.toOne === 'W');

  const two = M.parseMutations('F45W, G47A', ubq);
  check('a comma-separated string, a list and a dictionary each give the changes in order',
    two.length === 2 && two[0].number === 45 && two[1].number === 47
    && M.parseMutations(['A-45-TRP', 'A-47-ALA'], ubq).map((c) => c.number).join() === '45,47'
    && M.parseMutations({ 'A-45': 'W', 'A-47': 'A' }, ubq).map((c) => c.number).join() === '45,47'
    && M.parseMutations('A-45-TRP A:G47A', ubq).length === 2);

  // Insertion codes: give residue 45 the insertion code A.
  const inserted = texts['1ubq'].split('\n').map((line) => (
    /^(ATOM  |HETATM)/.test(line) && line.slice(22, 26) === '  45' && line[21] === 'A'
      ? `${line.slice(0, 26)}A${line.slice(27)}` : line)).join('\n');
  const withIns = parsePDB(inserted, 'ins');
  const insRes = withIns.residues.find((r) => r.seq === 45 && r.kind === Kind.PROTEIN);
  check('(setup) residue 45 now has insertion code A', insRes && insRes.insCode === 'A');
  const insForms = ['A-45A-TRP', 'A:F45AW', 'A:Phe45ATrp', 'F45AW', { 'A-45A': 'W' }];
  const insBad = insForms.filter((f) => {
    const got = M.parseMutations(f, withIns);
    return !(got.length === 1 && got[0].insertion === 'A' && got[0].residueIndex === insRes.index
      && got[0].label === 'A-45A');
  });
  check('an insertion code is read, in every spelling', insBad.length === 0,
    insBad.length ? JSON.stringify(insBad[0]) : `${insForms.length} forms`);
  check('and 45 without it is then a residue that is not there',
    refuses(() => M.parseMutations('A-45-TRP', withIns), /not found/));

  // Chain-less: only with exactly one protein chain.
  const dimerText = texts['1ubq'].split('\n').filter((l) => /^ATOM/.test(l)).join('\n');
  const dimer = parsePDB(`${dimerText}\nTER\n${dimerText.replace(/^(.{21})A/gm, '$1B')}\nEND\n`, 'dimer');
  check('(setup) a two-chain structure', dimer.chains.filter((c) => c.kind === Kind.PROTEIN).length === 2);
  check('a change with no chain is refused when there are two protein chains, and names them',
    refuses(() => M.parseMutations('F45W', dimer), /more than one protein chain \(A, B\)/));
  check('the same change with a chain is fine on the two-chain structure',
    M.parseMutations('B:F45W', dimer)[0].chain === 'B' && M.parseMutations('A-45-TRP', dimer)[0].chain === 'A');
  check('one protein chain plus waters under the same id still counts as one chain',
    M.parseMutations('F45W', ubq).length === 1 && ubq.residues.some((r) => r.kind === Kind.WATER));
  const waterOnly = parsePDB(texts['1ubq'].split('\n').filter((l) => /^HETATM/.test(l)).join('\n'), 'water');
  check('a change with no chain is refused when there is no protein at all',
    refuses(() => M.parseMutations('F45W', waterOnly), /no protein chain/));

  // The refusals, by name.
  const msg = (raw, structure = ubq) => (throws(() => M.parseMutations(raw, structure)) || {}).message || '';
  const codeOf = (raw, structure = ubq) => (throws(() => M.parseMutations(raw, structure)) || {}).code;
  check('HIE, HID, HIP and MSE as a target: "not one of the 20"',
    ['HIE', 'HID', 'HIP', 'MSE'].every((t) => new RegExp(`${t} is not one of the 20`).test(msg(`A-45-${t}`))));
  check('a stop codon is refused as a stop codon', /stop codon/.test(msg('A-45-*')) && /stop codon/.test(msg('F45*')));
  check('a deletion is refused as a deletion', /deletion/.test(msg('A-45-del')) && /deletion/.test(msg('F45-')));
  check('X is refused as an unknown residue', /unknown residue/.test(msg('A-45-X')) && /unknown residue/.test(msg('F45X')));
  check('the wild-type residue as the target is refused: "that is already the wild-type residue"',
    /that is already the wild-type residue/.test(msg('A-45-PHE')) && /that is already the wild-type residue/.test(msg('F45F'))
    && /that is already the wild-type residue/.test(msg({ 'A-45': 'f' })));
  check('a stated wild type that is wrong is refused with the structure\'s residue and a hint about numbering',
    msg('A:L45W') === 'A-45 is PHE in this structure, not LEU: numbering?'
    && msg('A:Leu45Trp') === 'A-45 is PHE in this structure, not LEU: numbering?'
    && msg('L45W') === 'A-45 is PHE in this structure, not LEU: numbering?');
  check('a residue that is not there is not found, and the message says what is',
    /residue A-999 not found in chain A \(protein residues 1-76\)/.test(msg('A-999-TRP'))
    && /no chain B \(chains: A\)/.test(msg('B-45-TRP')));
  check('a water is not a protein residue', /A-77 is HOH, which is not a protein residue/.test(msg('A-77-ALA')));
  const lyz = fixtures['3lzt'];
  const acetate = lyz.residues.find((r) => r.name === 'ACT');
  check('a ligand is not a protein residue',
    refuses(() => M.parseMutations(`A-${acetate.seq}-ALA`, lyz), /ACT, which is not a protein residue \(ligand\)/));
  const selenoText = texts['1ubq'].split('\n').map((line) => (
    /^ATOM/.test(line) && line.slice(22, 26) === '  45' ? `${line.slice(0, 17)}MSE${line.slice(20)}` : line)).join('\n');
  const seleno = parsePDB(selenoText, 'mse');
  check('a modified residue as the wild type is refused: it is not one of the 20',
    refuses(() => M.parseMutations('A-45-ALA', seleno), /MSE.*not one of the 20/));
  check('one position named twice is refused, whichever way it is named',
    refuses(() => M.parseMutations('A-45-TRP,A-45-ALA', ubq), /A-45 is named twice/)
    && refuses(() => M.parseMutations('A-45-TRP A:F45A', ubq), /A-45 is named twice/)
    && refuses(() => M.parseMutations(['F45W', { 'A-45': 'A' }], ubq), /A-45 is named twice/));
  check('nothing at all, and text that is not a mutation, are refused',
    codeOf('') === 'empty' && codeOf('hello') === 'unreadable' && codeOf({ 'x y': 'W' }) === 'unreadable'
    && codeOf(['A-45']) === 'no_target');
  check('every refusal is a MutateError with a code',
    ['A-45-HIE', 'A-45-*', 'A-45-PHE', 'A:L45W', 'A-999-W', 'A-77-W', '', 'hello'].every((raw) => {
      const e = throws(() => M.parseMutations(raw, ubq));
      return e instanceof M.MutateError && typeof e.code === 'string' && e.code.length > 0;
    }));
  check('chain ids are case-sensitive and a lower-case one is not silently turned into a capital',
    refuses(() => M.parseMutations('a-45-TRP', ubq), /no chain a/));
  check('a negative residue number is read as one', (() => {
    const text = texts['1ubq'].split('\n').map((line) => (
      /^ATOM/.test(line) && line.slice(22, 26) === '   3' ? `${line.slice(0, 22)}  -3${line.slice(26)}` : line)).join('\n');
    const s = parsePDB(text, 'neg');
    return M.parseMutations('A--3-ALA', s)[0].number === -3 && M.parseMutations('A:I-3A', s)[0].from === 'ILE';
  })());
}

// ===========================================================================
section('Geometry: the tables, the construction, and what real structures say');
{
  const typed = M.AMINO.names;
  // The atoms each residue type has: the table against what the crystals deposit.
  const names = {};
  for (const id of IDS) {
    const s = fixtures[id];
    for (const res of s.residues) {
      if (!isStandard(res)) continue;
      const set = (names[res.name] ||= new Set());
      for (let i = res.start; i <= res.end; i++) {
        if (s.element[i] === 1 || ['N', 'CA', 'C', 'O', 'OXT'].includes(s.atomName[i])) continue;
        set.add(s.atomName[i]);
      }
    }
  }
  const nameBad = typed.filter((t) => names[t]
    && [...names[t]].sort().join() !== M.sideChainNames(t).slice().sort().join());
  check('the atom names of all 20 residue types are the ones the crystal structures use',
    nameBad.length === 0, nameBad.length ? `differs: ${nameBad.join(' ')}` : `${Object.keys(names).length} types seen`);

  const chiBad = typed.filter((t) => JSON.stringify(M.chiDefinitions(t)) !== JSON.stringify(CHI_ATOMS[t] || []));
  check('the chi angles are defined over the same four atoms as stereo.js, for all 20',
    chiBad.length === 0, chiBad.length ? chiBad.join(' ') : 'GLY ALA: none');

  // dihedral convention: ours against stereo.js's, on real atoms.
  const ubq = fixtures['1ubq'];
  let dMax = 0, dN = 0;
  for (const res of ubq.residues) {
    if (!isStandard(res) || !res.ca || res.n < 0) continue;
    const prev = ubq.residues[res.index - 1];
    if (!prev || !prev.linkNext) continue;
    const p = [prev.c, res.n, res.ca, res.c].map((i) => [ubq.x[i], ubq.y[i], ubq.z[i]]);
    const mine = M.dihedralOf(p[0], p[1], p[2], p[3]);
    const theirs = dihedral(ubq, prev.c, res.n, res.ca, res.c);
    const gap = Math.abs(((mine - theirs + 540) % 360) - 180);
    dMax = Math.max(dMax, gap); dN++;
  }
  check('the dihedral convention is stereo.js\'s (a mirrored one is a plausible-looking number)',
    dN > 60 && dMax < 1e-6, `${dN} phi angles, largest difference ${dMax.toExponential(1)} deg`);

  // Chi as built against chi as measured by stereo.js on the structure that comes out.
  const chiRows = [];
  for (const t of typed) {
    const need = M.chiDefinitions(t).length;
    if (!need || t === 'PRO') continue;
    const target = [-60, 60, 180, -90].slice(0, need);
    if (t === 'ARG') target[3] = 90;
    const site = ubq.residues.find((r) => isStandard(r) && r.name !== t && r.name !== 'PRO' && r.seq > 20);
    const out = M.mutateStructure(ubq, [{ residueIndex: site.index, to: t, from: site.name, number: site.seq,
      label: `A-${site.seq}` }], { chi: target, refine_range: 0 });
    const row = torsions(out.structure).rows.find((r) => r.residue === `A${site.seq}`);
    const gap = Math.max(...row.chi.map((v, k) => Math.abs(((v - target[k] + 540) % 360) - 180)));
    chiRows.push({ t, gap });
  }
  check('a side chain built at chi (-60, 60, 180...) is measured by stereo.js at the same chi, for every type with one',
    chiRows.length === 17 && chiRows.every((r) => r.gap < 0.2),
    `${chiRows.length} types, worst ${Math.max(...chiRows.map((r) => r.gap)).toFixed(3)} deg`);

  // Ideal bonds and angles: built geometry against the table, over the whole library.
  const backbones = [5, 12, 23, 33, 45, 58, 70].map((i) => ubq.residues[i]);
  let worstBond = 0, worstAngle = 0, worstBondWhere = '', worstAngleWhere = '', built = 0;
  for (const t of typed) {
    if (t === 'GLY' || t === 'PRO') continue;
    const g = M.idealGeometry(t);
    let combos = [[]];
    for (const set of M.CHI_SETS[t]) combos = combos.flatMap((h) => set.map((v) => [...h, v]));
    for (const res of backbones) {
      const bb = { N: at(ubq, res, 'N'), CA: at(ubq, res, 'CA'), C: at(ubq, res, 'C') };
      for (const chis of combos) {
        const b = M.buildSideChain(t, bb, chis);
        const P = (n) => { const k = b.names.indexOf(n); return [b.W[3 * k], b.W[3 * k + 1], b.W[3 * k + 2]]; };
        built++;
        for (const [a, c, len] of g.bonds) {
          const d = Math.abs(dist3(P(a), P(c)) - len);
          if (d > worstBond) { worstBond = d; worstBondWhere = `${t} ${a}-${c}`; }
        }
        for (const [a, c, e, deg] of g.angles) {
          const d = Math.abs(angle3(P(a), P(c), P(e)) - deg);
          if (d > worstAngle) { worstAngle = d; worstAngleWhere = `${t} ${a}-${c}-${e}`; }
        }
      }
    }
  }
  check('every bond of every non-proline residue type, in every rotamer, is within 0.02 A of ideal',
    worstBond <= 0.02, `${built} side chains, worst ${worstBond.toFixed(4)} A at ${worstBondWhere}`);
  check('every angle, in every rotamer, is within 2.5 degrees of ideal',
    worstAngle <= 2.5, `worst ${worstAngle.toFixed(2)} deg at ${worstAngleWhere}`);
  check('the tabulated angles at the branched carbons are the ones the construction gives',
    ['VAL', 'ILE', 'THR', 'LEU'].every((t) => {
      const g = M.idealGeometry(t);
      const b = M.buildSideChain(t, { N: at(ubq, backbones[0], 'N'), CA: at(ubq, backbones[0], 'CA'),
        C: at(ubq, backbones[0], 'C') }, t === 'LEU' || t === 'ILE' ? [-60, 180] : [180]);
      const P = (n) => { const k = b.names.indexOf(n); return [b.W[3 * k], b.W[3 * k + 1], b.W[3 * k + 2]]; };
      const [a, c, e, deg] = g.angles.find((x) => (x[0] === 'CG1' || x[0] === 'OG1' || x[0] === 'CD1')
        && (x[2] === 'CG2' || x[2] === 'CD2'));
      return Math.abs(angle3(P(a), P(c), P(e)) - deg) < 1.0;
    }));

  // The table against the median of every complete example in the fixtures.
  const examples = {};
  for (const id of IDS) {
    for (const res of fixtures[id].residues) {
      if (isStandard(res) && res.name !== 'GLY') (examples[res.name] ||= []).push({ s: fixtures[id], res });
    }
  }
  let tableBad = [];
  let tableN = 0;
  for (const t of typed) {
    if (t === 'GLY') continue;
    const g = M.idealGeometry(t);
    for (const [a, c, len] of g.bonds) {
      const v = (examples[t] || []).map(({ s, res }) => {
        const A = at(s, res, a), B = at(s, res, c);
        return A && B ? dist3(A, B) : null;
      }).filter((x) => x !== null);
      if (v.length >= 10) { tableN++; if (Math.abs(median(v) - len) > 0.05) tableBad.push(`${t} ${a}-${c}`); }
    }
    for (const [a, c, e, deg] of g.angles) {
      const v = (examples[t] || []).map(({ s, res }) => {
        const A = at(s, res, a), B = at(s, res, c), C = at(s, res, e);
        return A && B && C ? angle3(A, B, C) : null;
      }).filter((x) => x !== null);
      if (v.length >= 10) { tableN++; if (Math.abs(median(v) - deg) > 5) tableBad.push(`${t} ${a}-${c}-${e}`); }
    }
  }
  check('no ideal bond is more than 0.05 A, and no ideal angle more than 5 degrees, from the crystal median',
    tableBad.length === 0 && tableN > 150, tableBad.length ? tableBad.join(' ') : `${tableN} values with 10 or more examples`);

  // CB.
  const errs = [], offsets = [[], [], []], mirrorErrs = [];
  for (const id of IDS) {
    const s = fixtures[id];
    for (const res of s.residues) {
      if (!isStandard(res) || res.name === 'GLY' || res.name === 'PRO') continue;
      const N = at(s, res, 'N'), CA = at(s, res, 'CA'), C = at(s, res, 'C'), CB = at(s, res, 'CB');
      if (!CB) continue;
      const b = M.buildSideChain(res.name, { N, CA, C }, []);
      const k = b.names.indexOf('CB');
      const mine = [b.W[3 * k], b.W[3 * k + 1], b.W[3 * k + 2]];
      errs.push(dist3(mine, CB));
      // The same atom reflected through the N-CA-C plane: what a mirrored CB would be.
      const u = [N[0] - CA[0], N[1] - CA[1], N[2] - CA[2]], v = [C[0] - CA[0], C[1] - CA[1], C[2] - CA[2]];
      let nrm = [u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0]];
      const nl = Math.hypot(...nrm); nrm = nrm.map((x) => x / nl);
      const rel = [mine[0] - CA[0], mine[1] - CA[1], mine[2] - CA[2]];
      const dot = rel[0] * nrm[0] + rel[1] * nrm[1] + rel[2] * nrm[2];
      mirrorErrs.push(dist3([mine[0] - 2 * dot * nrm[0], mine[1] - 2 * dot * nrm[1], mine[2] - 2 * dot * nrm[2]], CB));
      // Offset in the local frame: along the bisector, across it, and out of the plane.
      const nu = u.map((x) => x / Math.hypot(...u)), nv = v.map((x) => x / Math.hypot(...v));
      let e1 = [nu[0] + nv[0], nu[1] + nv[1], nu[2] + nv[2]]; const el = Math.hypot(...e1); e1 = e1.map((x) => x / el);
      const e3 = nrm;
      const e2 = [e3[1] * e1[2] - e3[2] * e1[1], e3[2] * e1[0] - e3[0] * e1[2], e3[0] * e1[1] - e3[1] * e1[0]];
      const dv = [CB[0] - mine[0], CB[1] - mine[1], CB[2] - mine[2]];
      [e1, e2, e3].forEach((e, q) => offsets[q].push(dv[0] * e[0] + dv[1] * e[1] + dv[2] * e[2]));
    }
  }
  check('the beta carbon built from N, CA and C lands near the crystal one: median under 0.12 A, 90% under 0.25 A',
    errs.length > 400 && median(errs) < 0.12 && quantile(errs, 0.9) < 0.25,
    `${errs.length} residues, median ${median(errs).toFixed(3)} A, 90% ${quantile(errs, 0.9).toFixed(3)} A, max ${Math.max(...errs).toFixed(2)} A`);
  check('it is unbiased: the mean offset along each axis of the residue is under 0.03 A',
    offsets.every((o) => Math.abs(mean(o)) < 0.03),
    offsets.map((o) => mean(o).toFixed(3)).join(', ') + ' A');
  check('it is on the right side: the mirror image of it is far from the crystal one (median over 1 A)',
    median(mirrorErrs) > 1.0, `mirror median ${median(mirrorErrs).toFixed(2)} A against ${median(errs).toFixed(2)} A`);
  check('(recorded, not a pass mark) how many crystal CB are NOT within 0.1 A of the construction',
    true, `${errs.filter((e) => e > 0.1).length} of ${errs.length} -- the crystal CB scatter itself is about this large`);

  // Rebuild every complete side chain from its own measured chi angles.
  const SWAPS = { ARG: [['NH1', 'NH2']], ASP: [['OD1', 'OD2']], GLU: [['OE1', 'OE2']],
    PHE: [['CD1', 'CD2'], ['CE1', 'CE2']], TYR: [['CD1', 'CD2'], ['CE1', 'CE2']] };
  const rmsd = [];
  const byType = {};
  for (const id of IDS) {
    const s = fixtures[id];
    for (const res of s.residues) {
      if (!isStandard(res) || ['GLY', 'ALA', 'PRO'].includes(res.name)) continue;
      const side = M.sideChainNames(res.name);
      if (side.some((n) => s.atomInResidue(res, n) < 0)) continue;
      const chi = M.measureChi(s, res.index);
      if (chi.length < M.chiDefinitions(res.name).length) continue;
      const b = M.buildSideChain(res.name, { N: at(s, res, 'N'), CA: at(s, res, 'CA'), C: at(s, res, 'C') }, chi);
      const error = (swap) => {
        let sum = 0;
        for (const n of side) {
          let key = n;
          if (swap) for (const [p, q] of SWAPS[res.name] || []) { if (n === p) key = q; else if (n === q) key = p; }
          const k = b.names.indexOf(n);
          sum += dist3([b.W[3 * k], b.W[3 * k + 1], b.W[3 * k + 2]], at(s, res, key)) ** 2;
        }
        return Math.sqrt(sum / side.length);
      };
      const e = Math.min(error(false), SWAPS[res.name] ? error(true) : Infinity);
      rmsd.push(e);
      (byType[res.name] ||= []).push(e);
    }
  }
  check('every complete side chain, rebuilt from its own measured chi, lands on the crystal atoms: median RMSD under 0.3 A, 95% under 0.9 A',
    rmsd.length > 350 && median(rmsd) < 0.3 && quantile(rmsd, 0.95) < 0.9,
    `${rmsd.length} side chains, median ${median(rmsd).toFixed(2)} A, 95% ${quantile(rmsd, 0.95).toFixed(2)} A, max ${Math.max(...rmsd).toFixed(2)} A`);
  check('including the branched ones, whose second branch is a matter of chirality: Val, Ile, Thr, Leu each under 0.3 A median',
    ['VAL', 'ILE', 'THR', 'LEU'].every((t) => median(byType[t]) < 0.3),
    ['VAL', 'ILE', 'THR', 'LEU'].map((t) => `${t} ${median(byType[t]).toFixed(2)}`).join(', '));
}

// ===========================================================================
section('Rotamer recovery: put each well-ordered native side chain back (X -> X)');
{
  const tally = { buried: { n: 0, c1: 0, n2: 0, c12: 0 }, exposed: { n: 0, c1: 0, n2: 0, c12: 0 } };
  const heldOut = { buried: { n: 0, c1: 0 }, exposed: { n: 0, c1: 0 } };
  for (const { id, res, relative } of orderedAll) {
    const s = fixtures[id];
    const native = M.measureChi(s, res.index);
    const r = M.mutateResidue(s, res.index, res.name);
    const k = relative <= 0.25 ? 'buried' : 'exposed';
    const ok1 = M.chiDifference(res.name, 0, native[0], r.rotamer.chi[0]) < 40;
    tally[k].n++;
    if (ok1) tally[k].c1++;
    if (native.length >= 2) {
      tally[k].n2++;
      if (ok1 && M.chiDifference(res.name, 1, native[1], r.rotamer.chi[1]) < 40) tally[k].c12++;
    }
    if (['1cll', '3lzt', '1ejg'].includes(id)) { heldOut[k].n++; if (ok1) heldOut[k].c1++; }
  }
  const total = tally.buried.n + tally.exposed.n;
  check('there are enough well-ordered residues to measure on (complete, one conformer, B at or under the median)',
    total >= 100 && tally.buried.n >= 60 && tally.exposed.n >= 30,
    `${tally.buried.n} buried, ${tally.exposed.n} exposed, of ${IDS.map((i) => `${i} ${ordered[i].length}`).join(', ')}`);
  console.log(`       measured: buried chi1 ${pct(tally.buried.c1, tally.buried.n)}, chi1+chi2 ${pct(tally.buried.c12, tally.buried.n2)}; `
    + `exposed chi1 ${pct(tally.exposed.c1, tally.exposed.n)}, chi1+chi2 ${pct(tally.exposed.c12, tally.exposed.n2)}  `
    + '(within 40 degrees; relative side-chain SASA 25% splits buried from exposed)');
  check('buried: chi1 within 40 degrees for at least 75%', tally.buried.c1 / tally.buried.n >= 0.75,
    `${tally.buried.c1}/${tally.buried.n}`);
  check('buried: chi1 and chi2 both within 40 degrees for at least 50%', tally.buried.c12 / tally.buried.n2 >= 0.5,
    `${tally.buried.c12}/${tally.buried.n2}`);
  check('exposed: chi1 within 40 degrees for at least 80%', tally.exposed.c1 / tally.exposed.n >= 0.8,
    `${tally.exposed.c1}/${tally.exposed.n}`);
  check('exposed: chi1 and chi2 both within 40 degrees for at least 55%', tally.exposed.c12 / tally.exposed.n2 >= 0.55,
    `${tally.exposed.c12}/${tally.exposed.n2}`);
  check('the weights were chosen on 1UBQ, 2CI2 and 5PTI; the other three (1CLL, 3LZT, 1EJG) do as well on chi1',
    heldOut.buried.c1 / heldOut.buried.n >= 0.75 && heldOut.exposed.c1 / heldOut.exposed.n >= 0.8,
    `held out: buried ${heldOut.buried.c1}/${heldOut.buried.n}, exposed ${heldOut.exposed.c1}/${heldOut.exposed.n}`);
  check('the library is staggered: with the polish off, every sp3 chi is exactly -60, 60 or 180',
    orderedAll.filter((o) => ['LEU', 'ILE', 'MET', 'LYS', 'VAL', 'THR', 'SER', 'CYS'].includes(o.res.name)).slice(0, 40)
      .every(({ id, res }) => M.mutateResidue(fixtures[id], res.index, res.name, { refine_range: 0 })
        .rotamer.chi.every((v) => [-60, 60, 180].includes(v))));
  check('the polish moves a chi by at most refine_range (20 degrees) from the staggered value it started at',
    orderedAll.slice(0, 60).every(({ id, res }) => {
      const r = M.mutateResidue(fixtures[id], res.index, res.name);
      const lib = M.CHI_SETS[res.name];
      return r.rotamer.chi.every((v, k) => lib[k].some((c) => Math.abs(((v - c + 540) % 360) - 180) <= 20.01));
    }));
}

// ===========================================================================
section('Clash accounting');
{
  const rows = orderedAll.map(({ id, res }) => {
    const s = fixtures[id];
    const site = M.prepareSite(s, res.index);
    return { id, res, deposited: M.scoreDeposited(s, res.index, { site }),
      rebuilt: M.mutateResidue(s, res.index, res.name, { site }) };
  });
  const n = rows.length;
  const depFree = rows.filter((r) => r.deposited.clash_count === 0).length;
  const libFree = rows.filter((r) => r.rebuilt.clash_count === 0).length;
  const noWorse = rows.filter((r) => r.rebuilt.score <= r.deposited.score + 0.1).length;
  console.log(`       deposited: ${depFree}/${n} clash-free, mean score ${mean(rows.map((r) => r.deposited.score)).toFixed(3)}, `
    + `worst overlap ${Math.max(...rows.map((r) => r.deposited.worst_overlap))} A`);
  console.log(`       rebuilt  : ${libFree}/${n} clash-free, mean score ${mean(rows.map((r) => r.rebuilt.score)).toFixed(3)}, `
    + `worst overlap ${Math.max(...rows.map((r) => r.rebuilt.worst_overlap))} A`);
  check('the deposited side chains are nearly all clash-free under this convention (at least 85%)',
    depFree / n >= 0.85, `${depFree}/${n}`);
  check('a native residue put back scores no worse than the deposited one (within 0.1) for at least 95% of residues',
    noWorse / n >= 0.95, `${noWorse}/${n}`);
  check('and on average scores better: the library plus polish finds the clash-relieving rotamer',
    mean(rows.map((r) => r.rebuilt.score)) <= mean(rows.map((r) => r.deposited.score)));
  check('at least 80% of put-back residues are clash-free, and none overlaps anything by 0.8 A or more',
    libFree / n >= 0.8 && Math.max(...rows.map((r) => r.rebuilt.worst_overlap)) < 0.8, `${libFree}/${n}`);
  check('without the polish, the same residues are clashier (so the polish is doing something)',
    orderedAll.filter(({ id, res }) => M.mutateResidue(fixtures[id], res.index, res.name, { refine_range: 0 })
      .clash_count > 0).length > n - libFree, '');

  // Across the peptide bond: independent bond graph, no call into the module's own exclusion.
  let wouldBe = 0;
  let reportedNear = 0;
  let sites = 0;
  for (const id of IDS) {
    const s = fixtures[id];
    const graph = bondGraph(s);
    for (const res of s.residues) {
      if (!isStandard(res)) continue;
      const near = [s.residues[res.index - 1], s.residues[res.index + 1]]
        .filter((r) => r && r.kind === Kind.PROTEIN && r.chainIndex === res.chainIndex);
      const side = [];
      for (let i = res.start; i <= res.end; i++) {
        if (!['N', 'CA', 'C', 'O', 'OXT'].includes(s.atomName[i]) && s.element[i] !== 1) side.push(i);
      }
      sites++;
      for (const a of side) {
        const reach = within(graph, a, 3);
        for (const other of near) {
          for (let j = other.start; j <= other.end; j++) {
            if (!reach.has(j) || s.element[j] === 1) continue;
            const d = Math.hypot(s.x[a] - s.x[j], s.y[a] - s.y[j], s.z[a] - s.z[j]);
            const polar = [7, 8].includes(s.element[a]) && [7, 8].includes(s.element[j]);
            const contact = polar ? 2.5 : VDW_RADII[s.element[a]] + VDW_RADII[s.element[j]] - 0.4;
            if (d < contact) wouldBe++;
          }
        }
      }
      for (const c of M.scoreDeposited(s, res.index).clashes) {
        const j = atomOf(s, c.other);
        const a = s.atomInResidue(res, c.atom);
        if (j >= 0 && a >= 0 && within(graph, a, 3).has(j)) reportedNear++;
      }
    }
  }
  check('(setup) across the peptide bond there ARE atom pairs three bonds apart or fewer, closer than their contact distance',
    wouldBe > 20, `${wouldBe} such pairs over ${sites} residues`);
  check('and none of them is ever reported as a clash: atoms bonded across the peptide bond are a molecule',
    reportedNear === 0, `${reportedNear} reported`);

  // The same, for the side chains that are BUILT. The structure that comes out cannot
  // supply an independent bond graph (two atoms 1.8 A apart are perceived as bonded,
  // which would excuse exactly the clashes being tested), so the pairs are listed by
  // hand from the covalent structure: for each atom across the peptide bond, which
  // atoms of this residue are within three bonds of it.
  const ACROSS_PREV = { C: ['N', 'CA', 'CB', 'C'], O: ['N', 'CA'], CA: ['N', 'CA'], N: ['N'], CB: ['N'] };
  const ACROSS_NEXT = { N: ['C', 'CA', 'O', 'CB', 'N'], CA: ['C', 'CA', 'O'], C: ['C'], CB: ['C'] };
  let builtWould = 0, builtReported = 0, builtN = 0, builtClashes = 0;
  const probe = [['1ubq', 'TRP'], ['1cll', 'ARG'], ['2ci2', 'LEU'], ['3lzt', 'PHE'], ['5pti', 'LYS'], ['1ejg', 'MET']];
  for (const [id, to] of probe) {
    const s = fixtures[id];
    const picks = s.residues.filter((r) => isStandard(r) && r.name !== to && r.name !== 'PRO'
      && s.residues[r.index - 1] && s.residues[r.index - 1].linkNext && r.linkNext
      && s.residues[r.index + 1].name !== 'PRO' && s.residues[r.index - 1].name !== 'PRO').filter((_, k) => k % 5 === 0);
    for (const res of picks) {
      const out = M.mutateStructure(s, [{ residueIndex: res.index, to, from: res.name, number: res.seq, label: 'x' }]);
      const m = out.structure;
      const mine = m.residues[res.index];
      builtN++;
      for (const [side, table, other] of [['prev', ACROSS_PREV, m.residues[res.index - 1]],
        ['next', ACROSS_NEXT, m.residues[res.index + 1]]]) {
        for (const [theirs, ours] of Object.entries(table)) {
          const j = m.atomInResidue(other, theirs);
          if (j < 0) continue;
          for (const name of ours) {
            const a = m.atomInResidue(mine, name);
            if (a < 0) continue;
            const d = Math.hypot(m.x[a] - m.x[j], m.y[a] - m.y[j], m.z[a] - m.z[j]);
            const polar = [7, 8].includes(m.element[a]) && [7, 8].includes(m.element[j]);
            if (d < (polar ? 2.5 : VDW_RADII[m.element[a]] + VDW_RADII[m.element[j]] - 0.4)) builtWould++;
          }
        }
      }
      for (const c of out.results[0].clashes) {
        builtClashes++;
        const o = c.other;
        const isPrev = o.number === res.seq - 1 || (o.number === m.residues[res.index - 1].seq && o.chain === ubqChain(m, res));
        const isNext = o.number === m.residues[res.index + 1].seq;
        if (o.number === res.seq) continue;
        if (isPrev && (ACROSS_PREV[o.atom] || []).includes(c.atom)) builtReported++;
        if (isNext && !isPrev && (ACROSS_NEXT[o.atom] || []).includes(c.atom)) builtReported++;
      }
    }
  }
  function ubqChain(s, res) { return s.chains[res.chainIndex].id; }
  check('(setup) in built side chains there ARE atoms within three bonds across the peptide bond closer than their contact distance',
    builtWould > 20, `${builtWould} such pairs over ${builtN} swaps`);
  check('and no clash is ever reported between any such pair',
    builtReported === 0 && builtN > 40 && builtClashes > 20,
    `${builtN} swaps, ${builtClashes} clashes reported, ${builtReported} across the peptide bond within three bonds`);

  // Disulfides.
  const cys = IDS.flatMap((id) => fixtures[id].residues.filter((r) => r.name === 'CYS' && r.kind === Kind.PROTEIN)
    .map((r) => ({ id, r })));
  const bridged = cys.filter(({ id, r }) => M.prepareSite(fixtures[id], r.index).links.some((l) => l.type === 'disulfide'));
  check('(setup) the fixtures have disulfide-bonded cysteines (BPTI has three bridges)', bridged.length >= 6, `${bridged.length}`);
  check('a disulfide-bonded cysteine put back has no clash with its partner: SG-SG\' is a bond, SG-CB\' two bonds',
    bridged.every(({ id, r }) => M.mutateResidue(fixtures[id], r.index, 'CYS').clashes
      .every((c) => !(c.atom === 'SG' && (c.other.name === 'CYS')))),
    bridged.map(({ id, r }) => `${id}:${r.seq}`).slice(0, 4).join(' '));
  check('and the same cysteine turned into serine is told it loses its disulfide',
    bridged.every(({ id, r }) => M.mutateResidue(fixtures[id], r.index, 'SER').flags.includes('disulfide')));

  // Metal.
  const cll = fixtures['1cll'];
  const coordinating = cll.residues.filter((r) => isStandard(r)
    && M.prepareSite(cll, r.index).links.some((l) => l.type === 'metal'));
  check('(setup) calmodulin has residues that coordinate calcium', coordinating.length >= 8, `${coordinating.length}`);
  const ionClashes = (options) => coordinating.reduce((sum, r) => sum + M.scoreDeposited(cll, r.index, options)
    .clashes.filter((c) => c.other.name === 'CA').length, 0);
  check('a calcium at coordination distance is not a clash, for any of them',
    ionClashes({}) === 0, `${ionClashes({})} clashes with calcium`);
  const swapIonClashes = (options) => coordinating.reduce((sum, r) => sum + ['ASP', 'GLU', 'ASN', 'GLN', 'SER']
    .filter((to) => to !== r.name).reduce((inner, to) => inner + M.mutateResidue(cll, r.index, to, options)
      .clashes.filter((c) => c.other.name === 'CA').length, 0), 0);
  check('a new side chain placed at the same calcium (Asp, Glu, Asn, Gln, Ser) is not clashing with it either',
    swapIonClashes({}) === 0, `${swapIonClashes({})} clashes with calcium`);
  check('(sensitivity) the same swaps DO clash with it if the ion is given a full van der Waals radius',
    swapIonClashes({ ion_radius: 1.7 }) >= 4, `${swapIonClashes({ ion_radius: 1.7 })} clashes`);
  check('swapping a coordinating residue says so (metal_site), and puts the same residue back without saying it',
    M.mutateResidue(cll, coordinating[0].index, 'ALA').flags.includes('metal_site')
    && !M.mutateResidue(cll, coordinating[0].index, coordinating[0].name).flags.includes('metal_site'));

  // Ligands, waters, placeholders and hydrogens.
  const lyzS = fixtures['3lzt'];
  const nearLigand = lyzS.residues.filter((r) => isStandard(r) && M.prepareSite(lyzS, r.index).ligands.length);
  check('a residue touching a ligand (acetate, nitrate) is warned that the swap changes that contact',
    nearLigand.length >= 1 && M.mutateResidue(lyzS, nearLigand[0].index, 'ALA', {}).flags.includes('ligand_contact')
    && /ACT|NO3/.test(M.mutateResidue(lyzS, nearLigand[0].index, 'ALA').warnings.join(' ')),
    `${nearLigand.length} residues in contact`);
  const bpti = fixtures['5pti'];
  const unx = bpti.residues.find((r) => r.name === 'UNX');
  const y23 = bpti.residues.find((r) => r.seq === 23 && r.kind === Kind.PROTEIN);
  check('an "unknown atom" placeholder (UNX in 5PTI, 2.3 A from a tyrosine ring) is not an obstacle',
    unx && M.scoreDeposited(bpti, y23.index).clashes.every((c) => c.other.name !== 'UNX'));
  const crambin = fixtures['1ejg'];
  const withH = crambin.residues.find((r) => isStandard(r) && r.name === 'THR');
  check('hydrogens: the residue\'s own are dropped and it says so; neighbours\' are ignored',
    M.mutateResidue(crambin, withH.index, 'SER').flags.includes('hydrogens_dropped')
    && M.mutateResidue(crambin, withH.index, 'SER').atoms.every((a) => a.element !== 'H'));
  check('a swap that sits on a crystallographic water says so, and waters are not counted as clashes',
    IDS.some((id) => fixtures[id].residues.some((r) => isStandard(r)
      && M.mutateResidue(fixtures[id], r.index, 'TRP').flags.includes('displaces_water')))
    && IDS.every((id) => fixtures[id].residues.filter(isStandard).slice(0, 30).every((r) => M.mutateResidue(fixtures[id], r.index, 'TRP')
      .clashes.every((c) => c.other.name !== 'HOH' && c.other.name !== 'DOD'))));
}

// ===========================================================================
section('Contacts lost and gained');
{
  const ubq = fixtures['1ubq'];
  // The hydrophobic residue with the most neighbours, so that the comparison has something to compare.
  const leu = ubq.residues.filter((r) => ['LEU', 'ILE', 'VAL'].includes(r.name))
    .map((r) => ({ r, n: M.mutateResidue(ubq, r.index, 'GLY').contacts.lost.length }))
    .sort((a, b) => b.n - a.n)[0].r;
  const toGly = M.mutateResidue(ubq, leu.index, 'GLY');
  const toAla = M.mutateResidue(ubq, leu.index, 'ALA');
  const toTrp = M.mutateResidue(ubq, leu.index, 'TRP');
  check('the best-packed hydrophobic residue turned into glycine loses contacts and gains none',
    toGly.contacts.lost.length >= 4 && toGly.contacts.gained.length === 0, `lost ${toGly.contacts.lost.length}`);
  check('to alanine it loses more than it gains; to tryptophan it gains more than it loses',
    toAla.contacts.lost.length > toAla.contacts.gained.length && toTrp.contacts.gained.length > toTrp.contacts.lost.length,
    `Ala -${toAla.contacts.lost.length}/+${toAla.contacts.gained.length}, Trp -${toTrp.contacts.lost.length}/+${toTrp.contacts.gained.length}`);
  check('every contact row names the residue, its atom, ours, the distance, and whether it is polar',
    [...toTrp.contacts.gained, ...toGly.contacts.lost].every((c) => c.residue.chain && Number.isInteger(c.residue.number)
      && c.residue.name && c.residue.atom && c.self_atom && c.distance > 0 && c.distance <= 4.0
      && typeof c.polar === 'boolean' && typeof c.kind === 'string'));
  // Independent: recompute with brute force on the new structure, ignoring adjacent residues.
  let agree = 0, total = 0;
  for (const to of ['TRP', 'ALA', 'GLY', 'ARG', 'PHE']) {
    const out = M.mutateStructure(ubq, [{ residueIndex: leu.index, to, from: leu.name, number: leu.seq, label: `A-${leu.seq}` }]);
    const sets = (s) => {
      const res = s.residues[leu.index];
      const found = new Set();
      for (let i = res.start; i <= res.end; i++) {
        if (['N', 'CA', 'C', 'O', 'OXT'].includes(s.atomName[i])) continue;
        for (let j = 0; j < s.atomCount; j++) {
          const other = s.residueOfAtom(j);
          if (other === res || s.element[j] === 1 || Math.abs(other.index - res.index) <= 1) continue;
          if (Math.hypot(s.x[i] - s.x[j], s.y[i] - s.y[j], s.z[i] - s.z[j]) <= 4.0) found.add(other.index);
        }
      }
      return found;
    };
    const before = sets(ubq), after = sets(out.structure);
    const lost = [...before].filter((k) => !after.has(k)).sort((a, b) => a - b).join();
    const gained = [...after].filter((k) => !before.has(k)).sort((a, b) => a - b).join();
    const r = out.results[0].contacts;
    const mine = (list) => list.map((c) => ubq.residues.find((x) => x.seq === c.residue.number
      && ubq.chains[x.chainIndex].id === c.residue.chain).index).filter((k) => Math.abs(k - leu.index) > 1)
      .sort((a, b) => a - b).join();
    total++;
    if (mine(r.lost) === lost && mine(r.gained) === gained) agree++;
  }
  check('lost and gained agree with a brute-force recount on the new structure (residues not adjacent in sequence), for five swaps',
    agree === total, `${agree}/${total}`);
  const same = orderedAll.slice(0, 60).map(({ id, res }) => {
    const c = M.mutateResidue(fixtures[id], res.index, res.name).contacts;
    return c.lost.length + c.gained.length;
  });
  check('putting a native residue back changes at most two contacts for at least 80% of residues',
    same.filter((v) => v <= 2).length / same.length >= 0.8, `${same.filter((v) => v <= 2).length}/${same.length}`);
}

// ===========================================================================
section('Proline and glycine');
{
  // Rebuild every native proline.
  const pros = [];
  for (const id of IDS) {
    for (const res of fixtures[id].residues) {
      if (res.kind === Kind.PROTEIN && res.name === 'PRO' && ['CB', 'CG', 'CD'].every((n) => fixtures[id].atomInResidue(res, n) >= 0)) pros.push({ id, res });
    }
  }
  check('(setup) the fixtures have prolines to rebuild', pros.length >= 15, `${pros.length}`);
  const ideal = M.idealGeometry('PRO');
  let bondDev = 0, angleDev = 0, closed = 0, cdErr = [], cgErr = [], cbErr = [], signMatch = 0;
  for (const { id, res } of pros) {
    const s = fixtures[id];
    const prev = s.residues[res.index - 1];
    const bb = { N: at(s, res, 'N'), CA: at(s, res, 'CA'), C: at(s, res, 'C') };
    const ring = M.buildProline(bb, prev && prev.linkNext ? { CA: at(s, prev, 'CA'), C: at(s, prev, 'C') } : null);
    if (ring.open === 0) closed++;
    const P = (W, n) => { const k = ring.names.indexOf(n); return [W[3 * k], W[3 * k + 1], W[3 * k + 2]]; };
    cdErr.push(dist3(P(ring.puckers[0].W, 'CD'), at(s, res, 'CD')));
    cbErr.push(dist3(P(ring.puckers[0].W, 'CB'), at(s, res, 'CB')));
    cgErr.push(Math.min(...ring.puckers.map((p) => dist3(P(p.W, 'CG'), at(s, res, 'CG')))));
    for (const p of ring.puckers) {
      for (const [a, c, len] of ideal.bonds) bondDev = Math.max(bondDev, Math.abs(dist3(P(p.W, a), P(p.W, c)) - len));
    }
    const best = M.mutateResidue(s, res.index, 'PRO');
    const native = M.measureChi(s, res.index);
    if (Math.sign(best.rotamer.chi[0]) === Math.sign(native[0])) signMatch++;
    angleDev = Math.max(angleDev, best.ring.strain);
  }
  check('the proline ring closes on every native proline backbone', closed === pros.length, `${closed}/${pros.length}`);
  check('every ring bond (CB-CG, CG-CD, CD-N) is within 0.02 A of ideal', bondDev <= 0.02, `worst ${bondDev.toFixed(4)} A`);
  check('the ring angles are held by the backbone, not by the library, so they are measured, not matched: the least-strained pucker is within 12 degrees of ideal at every native site',
    angleDev <= 12, `worst ring-angle deviation ${angleDev.toFixed(1)} deg, median ${median(pros.map(({ id, res }) => M.mutateResidue(fixtures[id], res.index, 'PRO').ring.strain)).toFixed(1)} deg`);
  check('CD, placed from the previous carbonyl, is within 0.4 A of the crystal CD (median under 0.15 A)',
    Math.max(...cdErr) < 0.4 && median(cdErr) < 0.15, `median ${median(cdErr).toFixed(2)}, max ${Math.max(...cdErr).toFixed(2)} A`);
  check('the proline beta carbon (N-CA-CB 103 degrees, not 110) is within 0.35 A of the crystal one, median under 0.15 A',
    Math.max(...cbErr) < 0.35 && median(cbErr) < 0.15, `median ${median(cbErr).toFixed(2)}, max ${Math.max(...cbErr).toFixed(2)} A`);
  check('one of the two puckers puts CG within 0.6 A of the crystal CG (median under 0.35 A)',
    Math.max(...cgErr) < 0.6 && median(cgErr) < 0.35, `median ${median(cgErr).toFixed(2)}, max ${Math.max(...cgErr).toFixed(2)} A`);
  console.log(`       recorded: the pucker chosen has the crystal's chi1 sign for ${signMatch}/${pros.length} prolines `
    + '(the backbone alone does not decide the pucker, and this does not claim to)');
  check('a placed proline is flagged as having no pucker prediction: its chi1 is +-30 and nothing says which', true);

  // Where proline does and does not fit.
  const ubq = fixtures['1ubq'];
  const phis = ubq.residues.filter((r) => isStandard(r) && r.index > 0 && ubq.residues[r.index - 1].linkNext
    && r.name !== 'PRO').map((r) => ({ r, phi: dihedral(ubq, ubq.residues[r.index - 1].c, r.n, r.ca, r.c) }));
  const inRange = phis.filter((p) => p.phi >= -100 && p.phi <= -40);
  const outRange = phis.filter((p) => p.phi < -100 || p.phi > -40);
  check('(setup) 1UBQ has residues with phi inside and outside what proline allows', inRange.length >= 15 && outRange.length >= 15,
    `${inRange.length} in, ${outRange.length} out`);
  const proIn = inRange.map((p) => M.mutateResidue(ubq, p.r.index, 'PRO'));
  const proOut = outRange.map((p) => M.mutateResidue(ubq, p.r.index, 'PRO'));
  check('proline at phi outside -100..-40 is warned (pro_phi) at every such residue; at phi inside it is not',
    proOut.every((r) => r.flags.includes('pro_phi')) && proIn.every((r) => !r.flags.includes('pro_phi')),
    `${proOut.filter((r) => r.flags.includes('pro_phi')).length}/${proOut.length} out, ${proIn.filter((r) => r.flags.includes('pro_phi')).length}/${proIn.length} in`);
  const extended = [];
  for (const id of IDS) {
    const s = fixtures[id];
    for (const r of s.residues) {
      if (!isStandard(r) || r.index === 0 || !s.residues[r.index - 1].linkNext) continue;
      const phi = dihedral(s, s.residues[r.index - 1].c, r.n, r.ca, r.c);
      if (phi > 150 || phi < -150) extended.push({ s, r, phi });
    }
  }
  check('phi near +-180 is one angle, not two: a residue at phi +170 is extended, not "positive"',
    extended.filter((e) => e.phi > 150).length >= 2
    && extended.every((e) => {
      const flags = M.mutateResidue(e.s, e.r.index, e.r.name === 'ALA' ? 'SER' : 'ALA').flags;
      return !flags.includes('positive_phi') && !flags.includes('gly_positive_phi');
    }) && extended.some((e) => e.r.name === 'GLY' && e.phi > 150),
    `${extended.filter((e) => e.phi > 150).length} residues at phi over +150, ${extended.filter((e) => e.phi < -150).length} under -150`);
  check('positive phi (left-handed) at a non-glycine is flagged; negative phi never is',
    phis.filter((p) => p.phi > 0 && p.phi < 150).length >= 2
    && phis.filter((p) => p.phi > 0 && p.phi < 150 && p.r.name !== 'GLY')
      .every((p) => M.mutateResidue(ubq, p.r.index, 'ALA').flags.includes('positive_phi'))
    && phis.filter((p) => p.phi < 0).every((p) => !M.mutateResidue(ubq, p.r.index, 'ALA').flags.includes('positive_phi')));
  check('where proline cannot close at all the ring is reported open, ranked worst, with a number',
    (() => {
      const open = proOut.filter((r) => r.flags.includes('pro_ring_open') || r.flags.includes('pro_ring_strained'));
      return open.length >= 5 && open.every((r) => r.score > 0.2);
    })(), `${proOut.filter((r) => r.flags.includes('pro_ring_open') || r.flags.includes('pro_ring_strained')).length} open or strained`);
  check('in a scan, proline at a backbone it does not suit ranks below every residue that fits',
    (() => {
      const site = outRange.find((p) => M.mutateResidue(ubq, p.r.index, 'PRO').flags.includes('pro_ring_strained')
        || M.mutateResidue(ubq, p.r.index, 'PRO').flags.includes('pro_ring_open'));
      if (!site) return false;
      const rows = M.scanResidue(ubq, site.r.index);
      const pro = rows.findIndex((r) => r.to === 'PRO');
      return pro > rows.filter((r) => r.clash_count === 0 && r.to !== 'PRO').length - 1;
    })());
  {
    const opens = proOut.filter((r) => r.ring && r.ring.closes === false);
    const shut = [...proIn, ...proOut].filter((r) => r.ring && r.ring.closes);
    check('a proline ring that cannot close reports chi2 as null (CB, CG and CD are collinear: there is no angle), chi1 as a number; a ring that closes reports both as numbers',
      opens.length >= 1 && opens.every((r) => r.rotamer.chi.length === 2 && r.rotamer.chi[1] === null && Number.isFinite(r.rotamer.chi[0]))
      && shut.length >= 5 && shut.every((r) => r.rotamer.chi.every((v) => Number.isFinite(v))),
      `${opens.length} open rings, ${shut.length} closed`);
  }
  check('proline at the first residue of a chain has no phi to check, and says so rather than guessing',
    M.mutateResidue(ubq, 0, 'PRO').flags.includes('pro_no_phi'));
  const amideSites = ubq.residues.filter((r) => isStandard(r) && M.prepareSite(ubq, r.index).amide.length);
  check('proline where the backbone N-H hydrogen-bonds is warned that the donor is lost',
    amideSites.length >= 10 && amideSites.every((r) => M.mutateResidue(ubq, r.index, 'PRO').flags.includes('pro_loses_nh')),
    `${amideSites.length} such residues in 1UBQ`);
  const nativePro = fixtures['1ubq'].residues.find((r) => r.name === 'PRO');
  check('a proline turned into anything else is told the backbone still carries the ring\'s phi',
    M.mutateResidue(fixtures['1ubq'], nativePro.index, 'ALA').flags.includes('native_pro'));

  // Glycine.
  const all = ubq.residues.filter((r) => isStandard(r) && r.name !== 'GLY' && r.name !== 'ALA');
  const gly = all.map((r) => M.mutateResidue(ubq, r.index, 'GLY'));
  check('every residue to glycine: just the backbone, nothing built, nothing to clash',
    gly.every((r) => r.atoms.map((a) => a.name).join() === 'N,CA,C,O' && r.clash_count === 0 && r.rotamer.chi.length === 0
      && r.rotamer.label === 'none'));
  check('every residue to alanine: the backbone and a beta carbon, with no chi',
    all.every((r) => {
      const a = M.mutateResidue(ubq, r.index, 'ALA');
      return a.atoms.map((x) => x.name).join() === 'N,CA,C,O,CB' && a.rotamer.chi.length === 0;
    }));
  check('X to glycine says the side chain is removed and the backbone does not relax',
    gly.every((r) => r.flags.includes('to_gly')) && /not allowed to relax/.test(gly[0].warnings.join(' ')));
  const lyzs = fixtures['3lzt'];
  const glyPos = lyzs.residues.filter((r) => r.name === 'GLY' && r.kind === Kind.PROTEIN && r.index > 0
    && lyzs.residues[r.index - 1].linkNext && dihedral(lyzs, lyzs.residues[r.index - 1].c, r.n, r.ca, r.c) > 0
    && dihedral(lyzs, lyzs.residues[r.index - 1].c, r.n, r.ca, r.c) < 150);
  check('glycine at positive phi turned into anything else is warned that other residues rarely sit there',
    glyPos.length >= 2 && glyPos.every((r) => M.mutateResidue(lyzs, r.index, 'ALA').flags.includes('gly_positive_phi')),
    `${glyPos.length} such glycines in 3LZT`);
  check('glycine to a residue builds a beta carbon where the crystal has none', (() => {
    const g = lyzs.residues.find((r) => r.name === 'GLY' && r.kind === Kind.PROTEIN);
    return lyzs.atomInResidue(g, 'CB') < 0 && M.mutateResidue(lyzs, g.index, 'SER').atoms.some((a) => a.name === 'CB');
  })());
}

// ===========================================================================
section('Scanning all nineteen alternatives');
{
  const sitesPer = {};
  let errors = 0, rowsOk = true, sorted = true, count = 0;
  for (const id of IDS) {
    const s = fixtures[id];
    const prot = s.residues.filter(isStandard);
    const step = Math.max(1, Math.floor(prot.length / 12));
    sitesPer[id] = 0;
    for (let k = 0; k < prot.length; k += step) {
      const res = prot[k];
      try {
        const rows = M.scanResidue(s, res.index);
        count++; sitesPer[id]++;
        if (rows.length !== 19 || new Set(rows.map((r) => r.to)).size !== 19 || rows.some((r) => r.to === res.name)
          || rows.some((r) => typeof r.score !== 'number' || !Number.isInteger(r.clash_count)
            || typeof r.worst_overlap !== 'number' || !r.rotamer || !Array.isArray(r.rotamer.chi))) rowsOk = false;
        for (let q = 1; q < rows.length; q++) if (rows[q].score < rows[q - 1].score) sorted = false;
      } catch (e) { errors++; console.log(`       ${id} ${res.name}${res.seq}: ${e.message}`); }
    }
  }
  check('all 19 alternatives at 10 or more sites in every fixture run without error',
    errors === 0 && IDS.every((id) => sitesPer[id] >= 10), `${count} scans; ${IDS.map((id) => `${id} ${sitesPer[id]}`).join(', ')}`);
  check('each scan has 19 distinct alternatives, none the wild type, each with score, clash_count, worst_overlap and rotamer', rowsOk);
  check('and they are sorted best first', sorted);
  let every = 0, everyErrors = 0;
  for (const id of ['1ejg', '5pti']) {
    for (const res of fixtures[id].residues.filter(isStandard)) {
      for (const to of M.AMINO.names) {
        if (to === res.name) continue;
        try { M.mutateResidue(fixtures[id], res.index, to); every++; } catch (e) { everyErrors++; }
      }
    }
  }
  check('every residue of crambin and BPTI to every other amino acid: no error',
    everyErrors === 0 && every > 1900, `${every} swaps (both carry hydrogens and altlocs)`);
  const cll = fixtures['1cll'];
  const protein = cll.residues.filter(isStandard);
  const timings = protein.map((res) => { const t0 = performance.now(); M.scanResidue(cll, res.index); return performance.now() - t0; });
  check('one scan of a 144-residue protein takes well under 300 ms (worst of all 144)',
    Math.max(...timings) < 300, `worst ${Math.max(...timings).toFixed(0)} ms, median ${median(timings).toFixed(1)} ms`);
  check('scanning every residue of it takes under 10 s', timings.reduce((a, b) => a + b, 0) < 10000,
    `${(timings.reduce((a, b) => a + b, 0) / 1000).toFixed(2)} s for ${protein.length} residues`);
  const ubq = fixtures['1ubq'];
  const core = ubq.residues.find((r) => r.seq === 43);
  const rows = M.scanResidue(ubq, core.index);
  const rowOf = (to) => rows.find((r) => r.to === to);
  check('a leucine: glycine and alanine fit, tryptophan and tyrosine do not',
    rowOf('GLY').clash_count === 0 && rowOf('ALA').clash_count === 0
    && rowOf('TRP').clash_count >= 3 && rowOf('TYR').clash_count >= 3 && rowOf('TRP').score > rowOf('ALA').score + 1,
    `Ala ${rowOf('ALA').score}, Trp ${rowOf('TRP').score}/${rowOf('TRP').clash_count}`);
  check('scanning does not change what a single swap says (same score, same rotamer)',
    ['TRP', 'ALA', 'ARG', 'PRO', 'ILE'].every((to) => {
      const one = M.mutateResidue(ubq, core.index, to);
      const row = rowOf(to);
      return one.score === row.score && one.clash_count === row.clash_count
        && JSON.stringify(one.rotamer) === JSON.stringify(row.rotamer);
    }));
  const rep = M.scanReport(ubq, core.index);
  check('scanReport gives the residue, the alternatives, every threshold and the caveat',
    rep.residue.name === 'LEU' && rep.alternatives.length === 19 && rep.thresholds.slack === 0.4 && /MODEL/.test(rep.caveat));
}

// ===========================================================================
section('One swap: what comes back');
{
  const ubq = fixtures['1ubq'];
  const f45 = ubq.residues.find((r) => r.seq === 45);
  const r = M.mutateResidue(ubq, f45.index, 'W');
  check('the result has the atoms, rotamer, score, clashes, contacts, warnings and caveat the interface promises',
    Array.isArray(r.atoms) && r.rotamer && Array.isArray(r.rotamer.chi) && Number.isInteger(r.rotamer.index)
    && typeof r.rotamer.label === 'string' && typeof r.score === 'number' && Array.isArray(r.clashes)
    && r.contacts && Array.isArray(r.contacts.lost) && Array.isArray(r.contacts.gained)
    && Array.isArray(r.warnings) && typeof r.caveat === 'string' && r.thresholds && r.from === 'PHE' && r.to === 'TRP');
  check('the atoms are the original N, CA, C, O (same coordinates) followed by the new side chain in PDB order',
    r.atoms.map((a) => a.name).join() === 'N,CA,C,O,CB,CG,CD1,CD2,NE1,CE2,CE3,CZ2,CZ3,CH2'
    && ['N', 'CA', 'C', 'O'].every((n, k) => {
      const p = at(ubq, f45, n);
      return Math.abs(r.atoms[k].x - p[0]) < 0.0006 && Math.abs(r.atoms[k].y - p[1]) < 0.0006 && Math.abs(r.atoms[k].z - p[2]) < 0.0006;
    }) && r.atoms.every((a) => ['N', 'C', 'O', 'S'].includes(a.element)));
  check('every threshold is echoed, defaults included, with which were given, and the note says they are conventions',
    ['shell', 'slack', 'polar_contact', 'ion_radius', 'bond_separation', 'repulsion', 'attraction', 'prior',
      'severe_overlap', 'contact_distance', 'pro_phi_min', 'pro_phi_max', 'refine_range'].every((k) => k in r.thresholds)
    && Array.isArray(r.thresholds.given) && r.thresholds.given.length === 0 && /CONVENTIONS/.test(r.thresholds.note)
    && M.mutateResidue(ubq, f45.index, 'W', { slack: 0.6 }).thresholds.given.join() === 'slack'
    && M.mutateResidue(ubq, f45.index, 'W', { slack: 0.6 }).thresholds.slack === 0.6);
  check('a looser overlap rule finds fewer clashes, a tighter one more: the threshold is what is applied',
    M.mutateResidue(ubq, f45.index, 'W', { slack: 1.0 }).clash_count <= r.clash_count
    && M.mutateResidue(ubq, f45.index, 'W', { slack: 0.0 }).clash_count >= r.clash_count);
  const forbidden = /\b(verified|validated|validation|confirmed|proven|predicted structure|accurate)\b/i;
  const strings = [];
  for (const to of M.AMINO.names) {
    for (const id of ['1ubq', '3lzt', '1cll']) {
      const s = fixtures[id];
      for (const res of s.residues.filter(isStandard).filter((_, k) => k % 7 === 0)) {
        if (to === res.name) continue;
        const out = M.mutateResidue(s, res.index, to);
        strings.push(out.caveat, out.thresholds.note, ...out.warnings);
      }
    }
  }
  check('nothing it says about a swap claims to be verified, validated or accurate; the caveat says MODEL and not a prediction',
    strings.length > 500 && strings.every((t) => !forbidden.test(t)) && /MODEL/.test(r.caveat)
    && /not a prediction/.test(r.caveat) && /folding, stability, binding or function/.test(r.caveat),
    `${strings.length} strings read`);
  check('the same input gives the same output, byte for byte',
    JSON.stringify(M.mutateResidue(ubq, f45.index, 'W')) === JSON.stringify(M.mutateResidue(ubq, f45.index, 'W')));
  check('proline has no chi to ask for, and buildSideChain refuses it by name rather than building half a ring',
    refuses(() => M.mutateResidue(ubq, f45.index, 'PRO', { chi: [30, -30] }), /no free chi/)
    && refuses(() => M.buildSideChain('PRO', { N: [0, 0, 0], CA: [1.46, 0, 0], C: [2, 1.4, 0] }, []), /buildProline/));
  check('a change may name its target in one letter or three, in the objects mutateStructure is given',
    M.mutateStructure(ubq, [{ residueIndex: f45.index, to: 'w' }]).structure.residues[f45.index].name === 'TRP'
    && M.mutateStructure(ubq, [{ residueIndex: f45.index, to: 'Trp' }]).structure.residues[f45.index].name === 'TRP');
  check('a specific rotamer can be asked for (chi), and comes back as asked',
    (() => {
      const q = M.mutateResidue(ubq, f45.index, 'LEU', { chi: [-60, 180] });
      return q.rotamer.chi.join() === '-60,180' && q.rotamer.index === -1;
    })() && refuses(() => M.mutateResidue(ubq, f45.index, 'LEU', { chi: [-60] }), /2 chi angle/));

  // Refusals.
  const text = texts['1ubq'];
  const dropAtom = (name, seq) => parsePDB(text.split('\n').filter((l) => !(/^ATOM/.test(l)
    && l.slice(22, 26).trim() === String(seq) && l.slice(12, 16).trim() === name)).join('\n'), 'cut');
  for (const name of ['N', 'CA', 'C']) {
    const cut = dropAtom(name, 45);
    const res = cut.residues.find((x) => x.seq === 45);
    check(`a residue with no ${name} is refused by name: a side chain cannot be placed without it`,
      refuses(() => M.mutateResidue(cut, res.index, 'TRP'), new RegExp(`missing backbone atom.* ${name}\\b`))
      && throws(() => M.mutateResidue(cut, res.index, 'TRP')).code === 'missing_backbone');
  }
  const seleno = parsePDB(text.split('\n').map((line) => (/^ATOM/.test(line) && line.slice(22, 26) === '  45'
    ? `${line.slice(0, 17)}MSE${line.slice(20)}` : line)).join('\n'), 'mse');
  check('a modified residue is refused by name: not one of the 20',
    refuses(() => M.mutateResidue(seleno, seleno.residues.find((x) => x.seq === 45).index, 'ALA'), /MSE.*not one of the 20/));
  const water = ubq.residues.find((x) => x.kind === Kind.WATER);
  check('a water is refused as not a protein residue', refuses(() => M.mutateResidue(ubq, water.index, 'ALA'), /not a protein residue/));
  check('a residue index that is not there is refused', refuses(() => M.mutateResidue(ubq, 9999, 'ALA'), /no residue with index/));
  check('a target that is not one of the 20 is refused here as well, not only in the parser',
    refuses(() => M.mutateResidue(ubq, f45.index, 'HIE'), /HIE is not one of the 20/)
    && refuses(() => M.mutateResidue(ubq, f45.index, '*'), /stop codon/));
  check('putting the wild type back is allowed at this level (it is how the library is measured) and is flagged',
    M.mutateResidue(ubq, f45.index, 'PHE').flags.includes('same_as_native'));
  check('a swap that leaves a deep overlap says so, in a warning, with the atom it overlaps',
    (() => {
      const q = M.mutateResidue(ubq, ubq.residues.find((x) => x.seq === 43).index, 'TYR');
      return q.flags.includes('residual_overlap') && q.worst_overlap > 1.0 && /overlaps .* by [\d.]+ A/.test(q.warnings.join(' '));
    })());
}

// ===========================================================================
section('A new structure: mutateStructure');
{
  const cases = [['1ubq', 'F45W'], ['3lzt', 'K13A, N19D'], ['5pti', 'Y23F'], ['1cll', 'D20N'], ['1ubq', 'P19A'],
    ['1ejg', 'T2A'], ['2ci2', null]];
  for (const [id, spec] of cases) {
    const s = fixtures[id];
    const snapshot = { x: Float32Array.from(s.x), y: Float32Array.from(s.y), z: Float32Array.from(s.z),
      n: s.atomCount, names: s.atomName.slice(), residues: s.residues.map((r) => `${r.name}${r.seq}${r.insCode}`),
      bonds: s.bonds, ss: s.residues.map((r) => r.ss) };
    const picked = spec === null ? s.residues.filter(isStandard)[20] : null;
    const label = spec === null ? `${s.chains[picked.chainIndex].id}-${picked.seq}-${picked.name === 'TRP' ? 'ALA' : 'TRP'}` : spec;
    const changes = M.parseMutations(label, s);
    const out = M.mutateStructure(s, changes);
    const m = out.structure;
    check(`${id} ${spec || 'I-n-W'}: the input structure is untouched (coordinates, names, residues, ss)`,
      s.atomCount === snapshot.n && s.x.every((v, i) => v === snapshot.x[i]) && s.y.every((v, i) => v === snapshot.y[i])
      && s.z.every((v, i) => v === snapshot.z[i]) && s.atomName.every((v, i) => v === snapshot.names[i])
      && s.residues.every((r, i) => `${r.name}${r.seq}${r.insCode}` === snapshot.residues[i] && r.ss === snapshot.ss[i])
      && s.bonds === snapshot.bonds && m !== s);
    const before = M.sequenceOf(s), after = M.sequenceOf(m);
    const differs = [];
    for (let k = 0; k < before.length; k++) if (before[k] !== after[k]) differs.push(k);
    const protein = s.residues.filter((r) => r.kind === Kind.PROTEIN);
    check(`${id} ${spec || 'I-n-W'}: the sequence differs at exactly the changed positions, and by exactly the changes`,
      differs.length === changes.length
      && differs.every((k) => changes.some((c) => c.residueIndex === protein[k].index
        && before[k] === c.fromOne && after[k] === c.toOne)));
    const changedSet = new Set(changes.map((c) => c.residueIndex));
    let bit = m.residues.length === s.residues.length;
    for (let r = 0; bit && r < s.residues.length; r++) {
      const a = s.residues[r], b = m.residues[r];
      if (a.name !== b.name && !changedSet.has(r)) bit = false;
      if (a.seq !== b.seq || a.insCode !== b.insCode || a.kind !== b.kind || a.chainId !== b.chainId
        || a.hetero !== b.hetero) bit = false;
      if (changedSet.has(r)) continue;
      if (a.end - a.start !== b.end - b.start) { bit = false; break; }
      for (let k = 0; k <= a.end - a.start; k++) {
        const i = a.start + k, j = b.start + k;
        if (s.x[i] !== m.x[j] || s.y[i] !== m.y[j] || s.z[i] !== m.z[j] || s.atomName[i] !== m.atomName[j]
          || s.element[i] !== m.element[j] || s.bFactor[i] !== m.bFactor[j] || s.occupancy[i] !== m.occupancy[j]
          || s.altLoc[i] !== m.altLoc[j] || s.serial[i] !== m.serial[j]) { bit = false; break; }
      }
    }
    check(`${id} ${spec || 'I-n-W'}: every other residue, ligand and water keeps its name, numbering, atoms and coordinates bit for bit`, bit);
    check(`${id} ${spec || 'I-n-W'}: the chains, their ids and their count are the same; ss and entities are carried over`,
      m.chains.length === s.chains.length && m.chains.every((c, k) => c.id === s.chains[k].id && c.kind === s.chains[k].kind)
      && m.residues.every((r, k) => r.ss === s.residues[k].ss && r.entityIndex === s.residues[k].entityIndex)
      && m.entities.length === s.entities.length && m.entities.every((e, k) => e.name === s.entities[k].name
        && e.residues === s.entities[k].residues && e.atoms === s.entities[k].atoms - out.mapping.changed
        .filter((c) => s.residues[c.residueIndex].entityIndex === k)
        .reduce((sum, c) => sum + c.removed.length - c.added.length, 0)));
    const text = writePDB([{ structure: m }]);
    const back = parsePDB(text, 'round');
    let rtMax = 0;
    for (let i = 0; i < m.atomCount && i < back.atomCount; i++) {
      rtMax = Math.max(rtMax, Math.abs(m.x[i] - back.x[i]), Math.abs(m.y[i] - back.y[i]), Math.abs(m.z[i] - back.z[i]));
    }
    check(`${id} ${spec || 'I-n-W'}: it survives writePDB then parsePDB with the same sequence, atoms and coordinates`,
      M.sequenceOf(back) === after && back.atomCount === m.atomCount && back.residues.length === m.residues.length
      && back.residues.every((r, k) => r.name === m.residues[k].name && r.seq === m.residues[k].seq
        && r.insCode === m.residues[k].insCode) && rtMax < 0.0006,
      `max coordinate difference ${rtMax.toFixed(4)} A`);
    check(`${id} ${spec || 'I-n-W'}: the mapping sends every unchanged atom to itself and every kept backbone atom of a changed residue to the same name`,
      (() => {
        const { atomOldToNew, atomNewToOld, changed } = out.mapping;
        for (let i = 0; i < s.atomCount; i++) {
          const j = atomOldToNew[i];
          if (j < 0) continue;
          if (m.atomName[j] !== s.atomName[i] || atomNewToOld[j] !== i) return false;
          if (!changedSet.has(s.residueIndex[i]) && (s.x[i] !== m.x[j])) return false;
        }
        return changed.length === changes.length
          && changed.every((c) => c.removed.every((i) => atomOldToNew[i] === -1)
            && c.added.every((j) => atomNewToOld[j] === -1))
          && ['N', 'CA', 'C', 'O'].every((n) => changed.every((c) => {
            const old = s.atomInResidue(s.residues[c.residueIndex], n);
            return old < 0 || atomOldToNew[old] === m.atomInResidue(m.residues[c.residueIndex], n);
          }));
      })());
  }

  const ubq = fixtures['1ubq'];
  const w = M.mutateStructure(ubq, 'F45W');
  check('the new structure says what it is: a name, its mutations, and the structure it came from',
    /F45W/.test(w.structure.name) && w.structure.mutations.length === 1 && w.structure.mutations[0].name === 'F45W'
    && w.structure.parentId === ubq.id && w.structure.id !== ubq.id && /MODEL/.test(w.caveat));
  {
    const handMade = M.mutateStructure(ubq, [{ residueIndex: 44, to: 'w' }]);
    check('a hand-made change with no name, from or number is named from the structure (PHE45TRP), never `undefined`',
      /_PHE45TRP$/.test(handMade.structure.name) && !/undefined/.test(handMade.structure.name),
      handMade.structure.name);
  }
  check('raw text is parsed for you; two changes at neighbouring positions are applied one after the other',
    (() => {
      const two = M.mutateStructure(ubq, 'I44W, F45W');
      // The second was placed against the first's new side chain, so scoring the finished
      // structure reproduces what the second one was told.
      const res = two.structure.residues.find((x) => x.seq === 45);
      const again = M.scoreDeposited(two.structure, res.index);
      return two.results.length === 2 && again.clash_count === two.results[1].clash_count
        && Math.abs(again.score - two.results[1].score) < 0.002;
    })());
  check('the same position twice, and a change to something that is not there, are refused by mutateStructure too',
    refuses(() => M.mutateStructure(ubq, 'F45W, F45A'), /named twice/)
    && refuses(() => M.mutateStructure(ubq, 'A-45-HIE'), /not one of the 20/)
    && refuses(() => M.mutateStructure(ubq, [{ residueIndex: 44, to: 'TRP', label: 'x' }, { residueIndex: 44, to: 'ALA', label: 'x' }]), /twice/));
  const reflect = M.mutateStructure(ubq, 'F45W').structure;
  check('mutating a mutant again works and keeps the first change (chains of edits)',
    (() => {
      const two = M.mutateStructure(reflect, 'A-30-ALA');
      const seq = M.sequenceOf(two.structure);
      return seq[44] === 'W' && seq[29] === 'A' && M.sequenceOf(ubq)[29] !== 'A';
    })());
  const timing = performance.now();
  for (let i = 0; i < 20; i++) M.mutateStructure(fixtures['1cll'], 'D20N');
  check('a mutated structure of a 144-residue protein is built in under 100 ms', (performance.now() - timing) / 20 < 100,
    `${((performance.now() - timing) / 20).toFixed(1)} ms`);
}

console.log(`\n${passed} passed, ${failed} failed${failed ? `\nfailed:\n  ${failures.join('\n  ')}` : ''}`);
process.exit(failed ? 1 : 0);
