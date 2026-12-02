// Checks for the pure-JS core (parsers, model, selection, bonds, export).
// These modules never import three.js, so they run straight in node:
//
//   node tools/check.mjs
//
// Files under data/cache are optional; download them with
//   curl -o data/cache/4hhb.pdb https://files.rcsb.org/download/4HHB.pdb

import { readFileSync, existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

import { parseStructure } from '../web/src/core/../io/load.js';
import { Kind, SS, KIND_NAMES } from '../web/src/core/structure.js';
import { assignSecondaryStructure } from '../web/src/core/secondary.js';
import { select, describeSelection, countMask } from '../web/src/core/selection.js';
import { getBonds } from '../web/src/core/bonds.js';
import { writePDB, chainIdsFor } from '../web/src/io/write.js';
import {
  buildContigs, buildEsm3Spec, buildJobSpec, chainMask, contigChainProblems, contigsFor, cropSpans,
  ESM3_MODE_NEEDS, motifContigs, partialContigs,
  residuesForVolume, summariseSpec,
} from '../web/src/design/spec.js';
import { Ccp4Reader, Ccp4Error, parseCCP4 } from '../web/src/io/ccp4.js';
import { DensityMap } from '../web/src/core/density.js';
import { emdbId, emdbNumber, mapUrl, readEbiEntry } from '../web/src/io/emdb.js';
import {
  AXIS_MODES, angleList, axisForMode, centresAxis, detectAxis, expectedPeriod, riseList,
  scan, splitComponents,
} from '../web/src/core/landscape.js';
import { descriptors, riseGrid } from '../web/src/core/landscape-descriptors.js';
import { guessSplit, rotationalCase, RING_FOLD } from '../web/src/core/landscape.js';
import { SasaCalculator } from '../web/src/core/sasa.js';
import { ACTIONS } from '../web/src/agent/core.js';
import {
  counterRotation, displacementOf, elasticEnergy, elasticNetwork, lowestModes, motionCost,
  motionOfNodes, overlapWith, pivotOf, relativeMotion, rigidBasis, rigidFit, withoutRigid,
} from '../web/src/core/modes.js';
import {
  ContactModel, EnsembleModel, chooseDomain, foldingUnits, unitLabel,
  packStructure, unpackStructure, modelById, OPENING_MODELS,
} from '../web/src/core/opening.js';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');

let passed = 0;
let failed = 0;
const skipped = [];

function check(label, condition, detail = '') {
  if (condition) { passed++; console.log(`  ok   ${label}${detail ? `  (${detail})` : ''}`); }
  else { failed++; console.log(`  FAIL ${label}${detail ? `  (${detail})` : ''}`); }
}

function load(relative) {
  const path = join(root, relative);
  if (!existsSync(path)) { skipped.push(relative); return null; }
  const text = readFileSync(path, 'utf8');
  const t0 = performance.now();
  const s = parseStructure(text, relative);
  s.parseMs = performance.now() - t0;
  return s;
}

function section(name) { console.log(`\n${name}`); }

// --- crambin: small, single chain, has HELIX/SHEET records ------------------
section('1crn.pdb  (crambin, PDB format)');
const crn = load('data/samples/1crn.pdb');
if (crn) {
  check('atom count', crn.atomCount === 327, `${crn.atomCount} atoms in ${crn.parseMs.toFixed(1)} ms`);
  check('residue count', crn.residueCount === 46, `${crn.residueCount} residues`);
  check('single chain A', crn.chainCount === 1 && crn.chains[0].id === 'A');
  check('chain is protein', crn.chains[0].kind === Kind.PROTEIN);
  check('sequence starts TTCCPS', crn.chainSequence(crn.chains[0]).startsWith('TTCCPS'),
    crn.chainSequence(crn.chains[0]).slice(0, 12));
  check('backbone atoms cached', crn.residues.every((r) => r.ca >= 0 && r.n >= 0 && r.c >= 0));
  check('chain is fully linked', crn.residues.slice(0, -1).every((r) => r.linkNext));

  const fromRecords = crn.residues.map((r) => r.ss);
  const helixFromFile = fromRecords.filter((v) => v === SS.HELIX).length;
  check('HELIX records applied', helixFromFile > 0, `${helixFromFile} helix residues from file`);

  // Recompute with the built-in DSSP and compare with the deposited records.
  assignSecondaryStructure(crn, { force: true });
  const computed = crn.residues.map((r) => r.ss);
  let agree = 0;
  for (let i = 0; i < computed.length; i++) if (computed[i] === fromRecords[i]) agree++;
  const pct = (100 * agree) / computed.length;
  check('computed SS agrees with records', pct > 70, `${pct.toFixed(0)}% of residues agree`);
  const helices = computed.filter((v) => v === SS.HELIX).length;
  const sheets = computed.filter((v) => v === SS.SHEET).length;
  check('computed SS finds helix and sheet', helices > 5 && sheets > 1, `${helices} helix, ${sheets} sheet`);

  const bonds = getBonds(crn);
  check('bonds perceived', bonds.count > 320 && bonds.count < 360, `${bonds.count} bonds`);
  const disulfide = [];
  for (let k = 0; k < bonds.count; k++) {
    const a = bonds.a[k], b = bonds.b[k];
    if (crn.atomName[a] === 'SG' && crn.atomName[b] === 'SG') disulfide.push([a, b]);
  }
  check('3 disulfide bridges found', disulfide.length === 3, `${disulfide.length}`);

  // Round trip through the writer.
  const text = writePDB([{ structure: crn }]);
  const again = parseStructure(text, 'roundtrip.pdb');
  check('round trip keeps atoms', again.atomCount === crn.atomCount, `${again.atomCount}`);
  let maxDelta = 0;
  for (let i = 0; i < crn.atomCount; i++) {
    maxDelta = Math.max(maxDelta, Math.abs(crn.x[i] - again.x[i]), Math.abs(crn.y[i] - again.y[i]));
  }
  check('round trip keeps coordinates', maxDelta < 0.0011, `max delta ${maxDelta.toFixed(4)} A`);

  // Round trip with a transform applied (translate +10 in x).
  const moved = writePDB([{ structure: crn, matrix: [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 10, 0, 0, 1] }]);
  const movedStructure = parseStructure(moved, 'moved.pdb');
  check('transform applied on export', Math.abs(movedStructure.x[0] - crn.x[0] - 10) < 0.002,
    `${crn.x[0].toFixed(3)} -> ${movedStructure.x[0].toFixed(3)}`);
}

// --- haemoglobin: four chains plus haem groups and waters -------------------
section('4hhb.pdb  (haemoglobin, 4 chains + ligands)');
const hhb = load('data/cache/4hhb.pdb');
if (hhb) {
  check('atoms parsed', hhb.atomCount > 4500, `${hhb.atomCount} atoms in ${hhb.parseMs.toFixed(1)} ms`);
  const polymer = hhb.chains.filter((c) => c.kind === Kind.PROTEIN);
  check('four protein chains', polymer.length === 4, polymer.map((c) => c.id).join(','));
  const hem = hhb.residues.filter((r) => r.name === 'HEM');
  check('four haem ligands', hem.length === 4 && hem.every((r) => r.kind === Kind.LIGAND));
  const iron = hhb.residues.filter((r) => r.name === 'HEM').map((r) => hhb.atomInResidue(r, 'FE'));
  check('haem iron element resolved', iron.every((i) => i >= 0 && hhb.element[i] === 26));
  const water = hhb.residues.filter((r) => r.kind === Kind.WATER).length;
  check('waters classified', water > 100, `${water} waters`);

  check('selection: chain A', countMask(select(hhb, 'chain A')) > 1000);
  check('selection: protein and not water', countMask(select(hhb, 'protein and not water')) > 4000);
  const nearHem = select(hhb, 'byres (within 4.5 of resn HEM) and protein');
  const d = describeSelection(hhb, nearHem);
  check('selection: byres within 4.5 of HEM', d.residues > 30 && d.residues < 120,
    `${d.residues} residues across chains ${d.chains.join(',')}`);
  check('selection: name CA', countMask(select(hhb, 'name CA')) === hhb.residues.filter((r) => r.ca >= 0).length);
  check('selection: b > 40 is a subset', countMask(select(hhb, 'b > 40')) < hhb.atomCount);
  check('selection: parse error reported', (() => {
    try { select(hhb, 'chain A and nonsense'); return false; } catch { return true; }
  })());

  // Entities: distinct molecules, from COMPND records.
  const alpha = hhb.entities.find((e) => /ALPHA/i.test(e.name));
  const beta = hhb.entities.find((e) => /BETA/i.test(e.name));
  check('COMPND names the two globins', !!alpha && !!beta,
    [alpha && alpha.name, beta && beta.name].join(' / '));
  check('alpha is chains A and C', alpha && alpha.chains.join(',') === 'A,C', alpha && alpha.chains.join(','));
  check('beta is chains B and D', beta && beta.chains.join(',') === 'B,D', beta && beta.chains.join(','));
  const haem = hhb.entities.find((e) => e.name === 'HEM');
  check('haem is its own component', !!haem && haem.chains.length === 4,
    haem && `${haem.chains.length} copies`);
  check('water is one component', hhb.entities.some((e) => e.name === 'Water'));
  check('every residue has an entity', hhb.residues.every((r) => hhb.entities[r.entityIndex] !== undefined));

  // Tier three: with the COMPND records stripped, identical sequences must
  // still group -- this is the path for predicted models and design output.
  const stripped = parseStructure(
    readFileSync(join(root, 'data/cache/4hhb.pdb'), 'utf8')
      .split('\n').filter((l) => !l.startsWith('COMPND')).join('\n'),
    'nocompnd.pdb'
  );
  const grouped = stripped.entities.filter((e) => e.kind === Kind.PROTEIN);
  check('sequence fallback finds two proteins', grouped.length === 2,
    grouped.map((e) => `${e.name} [${e.chains.join(',')}]`).join(' / '));
  check('sequence fallback groups A with C', grouped.some((e) => e.chains.join(',') === 'A,C'));
}

// --- B-DNA dodecamer: nucleic acid classification ---------------------------
section('1bna.pdb  (B-DNA dodecamer)');
const bna = load('data/cache/1bna.pdb');
if (bna) {
  const nucleic = bna.chains.filter((c) => c.kind === Kind.NUCLEIC);
  check('two nucleic chains', nucleic.length === 2, nucleic.map((c) => c.id).join(','));
  const residues = bna.residues.filter((r) => r.kind === Kind.NUCLEIC);
  check('24 nucleotides', residues.length === 24, `${residues.length}`);
  check('phosphate backbone found', residues.filter((r) => r.p >= 0).length >= 22);
  check('base anchor found', residues.every((r) => r.base >= 0));
  check('strands linked', nucleic.every((c) => {
    let links = 0;
    for (let r = c.residueStart; r < c.residueEnd; r++) if (bna.residues[r].linkNext) links++;
    return links === c.residueEnd - c.residueStart;
  }));
}

// --- ubiquitin in mmCIF -----------------------------------------------------
section('1ubq.cif  (mmCIF format)');
const ubq = load('data/cache/1ubq.cif');
if (ubq) {
  check('format detected as cif', ubq.format === 'cif');
  check('atom count', ubq.atomCount === 660, `${ubq.atomCount} atoms in ${ubq.parseMs.toFixed(1)} ms`);
  check('76 protein residues', ubq.residues.filter((r) => r.kind === Kind.PROTEIN).length === 76);
  check('title parsed', ubq.title.length > 10, ubq.title.slice(0, 48));
  check('struct_conf applied', ubq.residues.some((r) => r.ss === SS.HELIX) && ubq.residues.some((r) => r.ss === SS.SHEET));
  check('sequence is ubiquitin', ubq.chainSequence(ubq.chains[0]).startsWith('MQIFVKTLTGK'),
    ubq.chainSequence(ubq.chains[0]).slice(0, 16));
}

// --- design job spec --------------------------------------------------------
section('design spec (built from what is on screen)');
if (crn) {
  const hotspots = crn.residues.filter((r) => r.seq >= 22 && r.seq <= 25).map((r) => r.index);
  const spans = cropSpans(crn, hotspots, 10);
  check('crop is one span on chain A', spans.length === 1 && spans[0].chain === 'A',
    spans.map((s) => `${s.chain}${s.from}-${s.to}`).join(','));
  check('crop is smaller than the whole chain',
    spans[0].to - spans[0].from + 1 < crn.residueCount,
    `${spans[0].to - spans[0].from + 1} of ${crn.residueCount} residues`);
  check('crop covers the picked residues', spans[0].from <= 22 && spans[0].to >= 25);

  const wide = cropSpans(crn, hotspots, 30);
  check('a larger radius takes more', (wide[0].to - wide[0].from) >= (spans[0].to - spans[0].from),
    `10 Å: ${spans[0].to - spans[0].from + 1}, 30 Å: ${wide[0].to - wide[0].from + 1}`);

  check('contig string is RFdiffusion shaped',
    buildContigs(spans, 60, 90) === `A${spans[0].from}-${spans[0].to}/0 60-90`,
    buildContigs(spans, 60, 90));
  check('two target chains get a chain break',
    buildContigs([{ chain: 'A', from: 1, to: 50 }, { chain: 'B', from: 3, to: 40 }], 70, 70)
      === 'A1-50/0 B3-40/0 70-70');

  const spec = buildJobSpec({
    structure: crn, label: '1CRN', hotspots, cropRadius: 10,
    lengthMin: 60, lengthMax: 90, numDesigns: 3, model: 'mock',
  });
  check('spec names the hotspots', spec.target.hotspots.join(',') === 'A22,A23,A24,A25',
    spec.target.hotspots.join(','));
  check('spec carries a target PDB', spec.target.pdb.includes('ATOM') && spec.target.atoms > 50,
    `${spec.target.atoms} atoms`);
  const cropped = parseStructure(spec.target.pdb, 'crop.pdb');
  check('the cropped target re-reads', cropped.atomCount === spec.target.atoms,
    `${cropped.atomCount} atoms, ${cropped.residueCount} residues`);
  check('the crop matches the contig range',
    cropped.residues[0].seq === spans[0].from &&
    cropped.residues[cropped.residueCount - 1].seq === spans[0].to);

  // A transform on the structure must follow through to the job.
  const shifted = buildJobSpec({
    structure: crn, label: '1CRN', hotspots, cropRadius: 10, lengthMin: 60, lengthMax: 90,
    chainMatrices: [[1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 25, 0, 0, 1]],
  });
  const moved = parseStructure(shifted.target.pdb, 'crop.pdb');
  check('the crop is written in scene coordinates',
    Math.abs(moved.x[0] - cropped.x[0] - 25) < 0.002,
    `${cropped.x[0].toFixed(2)} -> ${moved.x[0].toFixed(2)}`);

  check('volume converts to a residue count', residuesForVolume(133 * 80) === 80,
    `${residuesForVolume(133 * 80)} residues for 10,640 Å³`);
  check('no hotspots is an error', (() => {
    try { buildJobSpec({ structure: crn, label: 'x', hotspots: [] }); return false; } catch { return true; }
  })());

  // --- the other protocols --------------------------------------------------
  section('contigs for each RFdiffusion protocol');

  const motif = motifContigs(spans, 80, 120);
  check('motif scaffolding wraps the motif in flexible stretches',
    /^\d+-\d+\/A\d+-\d+\/\d+-\d+$/.test(motif), motif);
  {
    // The gaps exist to make the total land in the range asked for. Getting that
    // wrong is not an error anyone sees -- it is a design of the wrong size.
    const kept = motif.split('/').filter((p) => /^[A-Za-z]/.test(p))
      .reduce((n, p) => n + (+p.split('-')[1] - +p.slice(1).split('-')[0] + 1), 0);
    const pads = motif.split('/').filter((p) => /^\d/.test(p));
    const low = kept + pads.reduce((n, p) => n + +p.split('-')[0], 0);
    const high = kept + pads.reduce((n, p) => n + +p.split('-')[1], 0);
    check('and sizes them so the whole thing can land in the range asked for',
      low <= 80 + 1 && high >= 120 - 1, `${low}-${high} for 80-120`);
  }
  check('a motif on two chains gets a chain break between them',
    motifContigs([{ chain: 'A', from: 1, to: 10, runs: [[1, 10]] },
      { chain: 'B', from: 5, to: 9, runs: [[5, 9]] }], 60, 60)
      .includes('/0 '),
    motifContigs([{ chain: 'A', from: 1, to: 10, runs: [[1, 10]] },
      { chain: 'B', from: 5, to: 9, runs: [[5, 9]] }], 60, 60));

  // RFdiffusion refuses a partial-diffusion contig that is not exactly the
  // length of the input -- it has nowhere to diffuse an extra residue from --
  // so this is an invariant, not a preference.
  {
    const two = [{ chain: 'A', from: 1, to: 100, runs: [[1, 40], [45, 100]] },
      { chain: 'B', from: 1, to: 150, runs: [[1, 150]] }];
    const partial = partialContigs(two, ['A']);
    check('partial diffusion fixes the picked chain at its own length',
      partial === '96-96/0 B1-150', partial);
    // A fragment starting with a letter names residues, so it counts as the
    // span; one starting with a digit is a number of residues to generate, and
    // counts as itself. Reading them the same way is exactly the mistake that
    // makes a contig look right and be the wrong length.
    const total = partial.split(/[/\s]+/).filter(Boolean).filter((p) => p !== '0')
      .reduce((n, p) => {
        const [a, b] = p.replace(/^[A-Za-z]/, '').split('-');
        return n + (/^[A-Za-z]/.test(p) ? +b - +a + 1 : +a);
      }, 0);
    const input = two.reduce((n, s) => n + s.runs.reduce((m, [f, t]) => m + (t - f + 1), 0), 0);
    check('and the contig totals exactly the residues that were sent',
      total === input, `${total} contig residues, ${input} sent`);
    check('nothing picked diversifies all of it',
      partialContigs(two, []) === '96-96/0 150-150', partialContigs(two, []));
  }

  check('an unconditional monomer is just a length',
    contigsFor('monomer', [], 90, 110) === '90-110', contigsFor('monomer', [], 90, 110));
  check('a symmetric oligomer is too, because the length is the whole assembly',
    contigsFor('symmetry', spans, 200, 200) === '200-200');
  check('fold conditioning sends no contig — the scaffold files are the shape',
    contigsFor('scaffold', spans, 60, 90) === '');

  section('specs for each protocol');
  const mono = buildJobSpec({
    structure: crn, label: '1CRN', hotspots, mode: 'monomer',
    lengthMin: 90, lengthMax: 90, options: { steps: 30, guideScale: 2 },
  });
  check('a protocol that designs from nothing sends no target',
    mono.target.pdb === '' && mono.target.atoms === 0);
  check('and no hotspots, which would change which model runs',
    mono.target.hotspots.length === 0);
  check('the settings travel in run, named as the catalogue names them',
    mono.run.steps === 30 && mono.run.guideScale === 2, JSON.stringify(mono.run));
  check('the spec says which protocol it is', mono.mode === 'monomer');
  check('a monomer still needs a length', (() => {
    try {
      buildJobSpec({ structure: crn, label: 'x', hotspots, mode: 'monomer', lengthMin: 2, lengthMax: 1 });
      return false;
    } catch { return true; }
  })());

  const typed = buildJobSpec({
    structure: crn, label: '1CRN', hotspots, cropRadius: 10, lengthMin: 60, lengthMax: 90,
    contigs: '10-40/A22-25/10-40',
  });
  check('a typed contig wins over the generated one',
    typed.binder.contigs === '10-40/A22-25/10-40', typed.binder.contigs);
  check('and the generated one is still carried, so it can be put back',
    typed.binder.autoContigs.endsWith('/0 60-90'), typed.binder.autoContigs);
  check('an empty box means the generated one',
    buildJobSpec({ structure: crn, label: '1CRN', hotspots, cropRadius: 10,
      lengthMin: 60, lengthMax: 90, contigs: '   ' }).binder.contigs.endsWith('/0 60-90'));

  // One output chain has to come from one input chain. A contig written across
  // two parses, passes the server, boots a machine and then dies inside
  // RFdiffusion on `Multiple chain IDs in chain`; this is the refusal that
  // comes before the boot. The words are the server's, checked in check_agent.py.
  const across = 'A1-74/12-12/B1-66';
  const acrossWhy = contigChainProblems(across);
  check('a contig whose one chain draws from two input chains is refused',
    acrossWhy.length === 1 && acrossWhy[0].startsWith(`contig '${across}'`), acrossWhy[0]);
  check('and the refusal names both chains and the way forward',
    /chains A and B/.test(acrossWhy[0]) && acrossWhy[0].includes('merge_structures with as_chain')
      && acrossWhy[0].includes('A1-74/12-12/A101-166'), acrossWhy[0]);
  check('the same two chains as two output chains are fine',
    contigChainProblems('A1-74/0 B1-66').length === 0
      && contigChainProblems('A1-74/0/B1-66').length === 0);
  check('one chain with a linker and a gap in its numbers is fine',
    contigChainProblems('A1-74/12-12/A101-166').length === 0
      && contigChainProblems('10-40/A22-25/10-40/0 B1-9').length === 0);
  check('only the chain that mixes is named, among several',
    /chains A, B and C /.test(contigChainProblems('A1-5/B1-5/C1-5/0 20-30')[0])
      && contigChainProblems('A1-5/0 B1-5/C1-5/0 20-30')[0].includes('chains B and C '));
  check('no contig, or only lengths, has nothing to refuse',
    contigChainProblems('').length === 0 && contigChainProblems(undefined).length === 0
      && contigChainProblems('60-90').length === 0);
  check('the spec builder refuses a typed contig that does this', (() => {
    try {
      buildJobSpec({ structure: crn, label: '1CRN', hotspots, cropRadius: 10,
        lengthMin: 60, lengthMax: 90, contigs: 'A22-25/12-12/B1-6' });
      return false;
    } catch (error) { return /one output chain/.test(error.message); }
  })());
  check('and still takes the one it generates for two target chains',
    buildContigs([{ chain: 'A', from: 1, to: 50 }, { chain: 'B', from: 3, to: 40 }], 70, 70)
      .split(/\s+/).every((block) => contigChainProblems(block).length === 0));

  check('the preview survives a spec with no target',
    summariseSpec(mono).target.pdb.includes('nothing'), summariseSpec(mono).target.pdb);

  // --- the other engine ----------------------------------------------------
  // ESM3 is prompted with tracks rather than a contig, so almost nothing about
  // the spec is shared. What is shared is the question asked of the scene --
  // which residues did you point at -- and what the protocol does with them is
  // the whole difference between these cases.
  section('specs for the ESM3 engine');
  const scaffolded = buildEsm3Spec({
    structure: crn, label: '1CRN', hotspots, mode: 'motif', cropRadius: 10,
    lengthMin: 70, lengthMax: 70, options: { temperature: 0.7, plan: ['sequence:8'] },
  });
  check('the spec says which engine is to run it', scaffolded.engine === 'esm3');
  check('and it is still a backbone job, so stage two is unchanged',
    scaffolded.kind === 'binder');
  check('there is no contig, because the engine has none',
    scaffolded.binder.contigs === undefined, JSON.stringify(scaffolded.binder));
  check('the length range travels, since nothing else states the length',
    scaffolded.binder.lengthMin === 70 && scaffolded.binder.lengthMax === 70);
  check('the picked residues travel as the residues to keep',
    scaffolded.target.hotspots.length === hotspots.length);
  check('the settings travel in run, named as the catalogue names them',
    scaffolded.run.temperature === 0.7
    && JSON.stringify(scaffolded.run.plan) === '["sequence:8"]', JSON.stringify(scaffolded.run));
  check('a crop is sent, because the design is built onto this',
    scaffolded.target.atoms > 0 && scaffolded.target.atoms < crn.atomCount,
    `${scaffolded.target.atoms} of ${crn.atomCount}`);
  check('motif scaffolding needs residues to keep', (() => {
    try { buildEsm3Spec({ structure: crn, label: 'x', hotspots: [], mode: 'motif' }); return false; }
    catch { return true; }
  })());

  // The one that is not about a counterpart at all: the chain being inverse
  // folded is the design. Cropping it would ask for a sequence for a fragment
  // and then compare it against the fold of the whole thing.
  const inverse = buildEsm3Spec({
    structure: crn, label: '1CRN', hotspots, mode: 'inverse', cropRadius: 4,
  });
  check('inverse folding sends whole chains, not a crop around the site',
    inverse.target.atoms > scaffolded.target.atoms, `${inverse.target.atoms} atoms`);
  check('and sends no crop spans, because it did not crop',
    inverse.target.spans.length === 0);
  check('a radius it would have cropped by is ignored',
    buildEsm3Spec({ structure: crn, label: 'x', hotspots, mode: 'inverse', cropRadius: 30 })
      .target.atoms === inverse.target.atoms);

  const fromNothing = buildEsm3Spec({
    structure: crn, label: '1CRN', hotspots: [], mode: 'generate',
    lengthMin: 90, lengthMax: 90,
  });
  check('a design from nothing sends no structure',
    fromNothing.target.pdb === '' && fromNothing.target.atoms === 0);
  check('and the preview says so rather than reading as a failure',
    summariseSpec(fromNothing).target.pdb.includes('nothing'));
  check('structure prediction needs a sequence from somewhere', (() => {
    try { buildEsm3Spec({ structure: crn, label: 'x', hotspots: [], mode: 'predict' }); return false; }
    catch { return true; }
  })());
  check('and takes a typed one',
    buildEsm3Spec({ structure: crn, label: 'x', hotspots: [], mode: 'predict',
      options: { sequencePrompt: 'MKTAYIAKQ' } }).run.sequencePrompt === 'MKTAYIAKQ');
  check('a prompt that states the length excuses the range', (() => {
    try {
      buildEsm3Spec({ structure: crn, label: 'x', hotspots: [], mode: 'generate',
        lengthMin: 2, lengthMax: 1, options: { sequencePrompt: '____MKTAYIAKQ____' } });
      return true;
    } catch { return false; }
  })());

  check('whole-chain selection takes every atom of a picked chain',
    countMask(chainMask(crn, hotspots)) > 0
    && countMask(chainMask(crn, hotspots)) <= crn.atomCount);
  check('and nothing picked means the whole structure',
    countMask(chainMask(crn, [])) === countMask(chainMask(crn, hotspots)),
    'crambin is one chain, so these are the same selection');
}

// --- multi-character chain ids ----------------------------------------------
// mmCIF is happy with chains called `BL`; 7CGO has 219 of them. PDB has a single
// column for the chain, so the writer renames them -- and everything else in the
// spec has to use the new name or it describes a file that was never sent.
// RFdiffusion compounds it by reading a chain as one leading character:
// `int(subcon.split("-")[0][1:])` turns `BL20-266` into int("L20") and dies.
section('design spec with two-character chain ids');
{
  const lines = [];
  let serial = 1;
  for (const [chain, offset] of [['A', 0], ['B', 7]]) {
    for (let r = 20; r <= 34; r++) {
      // No residue 29: an unmodelled loop, as every experimental structure has.
      // 7CGO's chains jump 145 -> 157 and 283 -> 316.
      if (r === 29) continue;
      for (const [name, dx, dy] of [['N', 0, 0], ['CA', 1.0, 0.3], ['C', 2.0, 0], ['O', 2.2, 1.1]]) {
        lines.push('ATOM  ' + String(serial++).padStart(5) + ' ' + name.padEnd(4) + ' ALA '
          + chain + String(r).padStart(4) + '    '
          + ((r - 20) * 3.8 + dx).toFixed(3).padStart(8) + (offset + dy).toFixed(3).padStart(8)
          + (0).toFixed(3).padStart(8) + '  1.00  0.00          ' + name[0].padStart(2));
      }
    }
  }
  const pair = parseStructure(lines.join('\n') + '\nEND\n', 'pair.pdb');
  // Two characters, sharing a first letter, exactly as in the flagellar motor.
  pair.chains[0].id = 'BL';
  pair.chains[1].id = 'BM';

  const hotspots = pair.residues
    .filter((r) => r.chainIndex === 0 && r.seq >= 26 && r.seq <= 28)
    .map((r) => r.index);
  const spec = buildJobSpec({
    structure: pair, label: 'pair', hotspots, cropRadius: 12,
    lengthMin: 60, lengthMax: 100, numDesigns: 1,
  });

  const chainsInPdb = new Set();
  const residuesInPdb = new Set();
  for (const line of spec.target.pdb.split('\n')) {
    if (!line.startsWith('ATOM') && !line.startsWith('HETATM')) continue;
    chainsInPdb.add(line[21]);
    residuesInPdb.add(line[21] + line.slice(22, 26).trim());
  }

  check('both chains survive as distinct ids', chainsInPdb.size === 2,
    [...chainsInPdb].join(', '));
  check('the spec records what each chain was renamed to',
    JSON.stringify(spec.target.chainMap) === '{"BL":"B","BM":"A"}',
    JSON.stringify(spec.target.chainMap));

  const contigChains = [...spec.binder.contigs.matchAll(/([A-Za-z0-9])\d+-\d+\/0/g)].map((m) => m[1]);
  check('contigs name chains that are in the file sent',
    contigChains.length === 2 && contigChains.every((c) => chainsInPdb.has(c)),
    spec.binder.contigs);
  check('hotspots name residues that are in the file sent',
    spec.target.hotspots.length === 3 && spec.target.hotspots.every((h) => residuesInPdb.has(h)),
    spec.target.hotspots.join(','));

  check('RFdiffusion can parse the hotspots',
    spec.target.hotspots.every((h) => /^[A-Za-z0-9]\d+$/.test(h) && !Number.isNaN(parseInt(h.slice(1), 10))),
    spec.target.hotspots.join(','));

  // A numbering range is not a promise that every residue in it exists.
  // RFdiffusion asserts that it is -- `assert val in parsed_pdb["pdb_idx"]` --
  // so a span written end-to-end across an unmodelled loop is rejected.
  check('a gap splits the span into fragments', /\d-\d+\/[A-Za-z]/.test(spec.binder.contigs),
    spec.binder.contigs);
  const named = [];
  let sameChain = true;
  let ascending = true;
  for (const block of spec.binder.contigs.split(' ')) {
    const subcons = block.split('/').filter((p) => /^[A-Za-z]/.test(p));
    if (!subcons.length) continue;
    if (new Set(subcons.map((c) => c[0])).size !== 1) sameChain = false;
    const starts = subcons.map((c) => parseInt(c.slice(1).split('-')[0], 10));
    if (!starts.every((v, i) => i === 0 || starts[i - 1] < v)) ascending = false;
    for (const sub of subcons) {
      const [from, to] = sub.slice(1).split('-').map(Number);
      for (let n = from; n <= to; n++) named.push(sub[0] + n);
    }
  }
  check('every residue the contig names is in the file sent',
    named.length > 0 && named.every((r) => residuesInPdb.has(r)),
    `${named.length} residues named, ${named.filter((r) => !residuesInPdb.has(r)).length} absent`);
  // The two assertions in RFdiffusion's expand_sampled_mask.
  check('fragments in a block come from one chain', sameChain);
  check('fragments are in ascending order', ascending);
  check('the residue count skips the gaps', spec.target.residues === named.length,
    `${spec.target.residues} counted, ${named.length} named`);
}

// --- chain ids that are digits ----------------------------------------------
// A digit is legal in the chain column and mmCIF hands them out freely, but a
// chain id is also the first character of every "chain + residue number" label
// downstream, and `6316` cannot be split back into the two. RFdiffusion decides
// whether a contig fragment names a chain or a length to generate with exactly
// one test -- `subcon[0].isalpha()` -- so chain `6` turns `6316-319` into
// "generate between 6316 and 319 residues" and dies inside random.randint.
section('chain ids handed to a model');
{
  const letterOnly = (c) => /^[A-Za-z]$/.test(c);
  const lines = [];
  let serial = 1;
  for (const [chain, offset] of [['6L', 0], ['B', 7]]) {
    for (let r = 316; r <= 330; r++) {
      for (const [name, dx, dy] of [['N', 0, 0], ['CA', 1.0, 0.3], ['C', 2.0, 0], ['O', 2.2, 1.1]]) {
        lines.push('ATOM  ' + String(serial++).padStart(5) + ' ' + name.padEnd(4) + ' ALA '
          + chain[0] + String(r).padStart(4) + '    '
          + ((r - 316) * 3.8 + dx).toFixed(3).padStart(8) + (offset + dy).toFixed(3).padStart(8)
          + (0).toFixed(3).padStart(8) + '  1.00  0.00          ' + name[0].padStart(2));
      }
    }
  }
  const numbered = parseStructure(lines.join('\n') + '\nEND\n', 'numbered.pdb');
  numbered.chains[0].id = '6L';        // as an mmCIF asym id, truncating to `6`
  numbered.chains[1].id = 'B';

  const ids = chainIdsFor([{ structure: numbered }])[0];
  check('a chain whose name starts with a digit is renamed to a letter',
    /^[A-Za-z]$/.test(ids.get(0)), `6L -> ${ids.get(0)}`);
  check('a chain already named with a letter keeps it', ids.get(1) === 'B', ids.get(1));

  const hotspots = numbered.residues
    .filter((r) => r.chainIndex === 0 && r.seq >= 318 && r.seq <= 320)
    .map((r) => r.index);
  const spec = buildJobSpec({
    structure: numbered, label: 'numbered', hotspots, cropRadius: 12,
    lengthMin: 60, lengthMax: 100, numDesigns: 1,
  });

  // Mirrors RFdiffusion's own parse: a fragment is a chain only when it starts
  // with a letter, and everything else is a length range that has to be
  // satisfiable.
  const fragments = spec.binder.contigs.split(' ').flatMap((b) => b.split('/'))
    .filter((f) => f && f !== '0');
  const emptyRanges = fragments.filter((f) => {
    if (/^[A-Za-z]/.test(f)) return false;
    const [from, to] = f.split('-').map(Number);
    return !(from <= to);
  });
  check('every contig fragment is a chain or a satisfiable length',
    emptyRanges.length === 0, emptyRanges.join(', ') || spec.binder.contigs);
  check('contigs name the renamed chain, not the digit',
    !/(^| |\/)\d+-\d+\/0/.test(spec.binder.contigs), spec.binder.contigs);
  check('hotspots split back into a chain and a number',
    spec.target.hotspots.every((h) => /^[A-Za-z]\d+$/.test(h)),
    spec.target.hotspots.join(','));

  // A renamed chain must not take a letter that another chain is already
  // called, or the chain everyone knows as A is the one that moved.
  const mixed = { structure: { chains: [
    { index: 0, id: '6L' }, { index: 1, id: 'A' }, { index: 2, id: 'BL' }, { index: 3, id: 'B' },
  ] } };
  const settled = chainIdsFor([mixed])[0];
  check('a chain already called A keeps A', settled.get(1) === 'A', settled.get(1));
  check('and a chain already called B keeps B', settled.get(3) === 'B', settled.get(3));
  check('the renamed ones take what is left',
    new Set(settled.values()).size === 4
    && letterOnly(settled.get(0)) && letterOnly(settled.get(2)),
    [...settled.values()].join(', '));

  // A crop of one structure is a handful of chains, so letters never run out;
  // digits stay in the pool only for exporting an assembly with more than 52.
  const many = { structure: { chains: Array.from({ length: 60 }, (_, i) => ({ index: i, id: 'X' })) } };
  const wide = chainIdsFor([many])[0];
  check('digits are still used once the letters are gone',
    new Set(wide.values()).size === 60 && /\d/.test(wide.get(59)),
    `${new Set(wide.values()).size} distinct, last ${wide.get(59)}`);
}

// --- two parts written as one chain ----------------------------------------
// Two domains designed apart merge into two chains, and RFdiffusion will not
// diffuse a linker across two chains: its output chain draws from one input
// chain. `as_chain` writes parts as one chain, numbered so nothing repeats and
// with room between them -- so `A1-74/12-12/A101-166` is a contig that works.
section('parts merged into one chain');
{
  const lobe = (chain, runs, x0 = 0, ligand = null) => {
    const lines = [];
    let serial = 1;
    let at = 0;
    for (const [from, to] of runs) {
      for (let r = from; r <= to; r++, at++) {
        for (const [name, dx, dy] of [['N', 0, 0], ['CA', 1.0, 0.3], ['C', 2.0, 0], ['O', 2.2, 1.1]]) {
          lines.push('ATOM  ' + String(serial++).padStart(5) + ' ' + name.padEnd(4) + ' ALA '
            + chain + String(r).padStart(4) + '    '
            + (x0 + at * 3.8 + dx).toFixed(3).padStart(8) + dy.toFixed(3).padStart(8)
            + (0).toFixed(3).padStart(8) + '  1.00  0.00          ' + name[0].padStart(2));
        }
      }
    }
    if (ligand) {
      lines.push('HETATM' + String(serial++).padStart(5) + ' CA   CA  ' + chain
        + String(ligand).padStart(4) + '    ' + (x0 + 10).toFixed(3).padStart(8)
        + (8).toFixed(3).padStart(8) + (0).toFixed(3).padStart(8) + '  1.00  0.00          CA');
    }
    return { text: lines.join('\n') + '\nEND\n', name: `lobe-${chain}.pdb` };
  };
  const rows = (pdb) => pdb.split('\n').filter((line) => line.startsWith('ATOM'));
  const chainsOf = (pdb) => [...new Set(rows(pdb).map((line) => line[21]))];
  const numbersOf = (pdb, chain) => [...new Set(rows(pdb)
    .filter((line) => line[21] === chain).map((line) => Number(line.slice(22, 26))))];

  const apart = ACTIONS.merge({ parts: [
    { structure: lobe('A', [[1, 74]]) },
    { structure: lobe('A', [[1, 66]]), shift: [0, 0, 40] },
  ] });
  check('without as_chain two lobes are two chains, as they always were',
    chainsOf(apart.pdb).join('') === 'AB'
      && apart.parts[1].became.join('') === 'B' && !apart.chains, chainsOf(apart.pdb).join(''));

  const joined = ACTIONS.merge({ parts: [
    { structure: lobe('A', [[1, 74]]), as_chain: 'A' },
    { structure: lobe('A', [[1, 66]]), as_chain: 'A', shift: [0, 0, 40] },
  ] });
  check('with as_chain they are one chain', chainsOf(joined.pdb).join('') === 'A',
    chainsOf(joined.pdb).join(''));
  check('numbered so nothing repeats, with room between them',
    numbersOf(joined.pdb, 'A').length === 140
      && numbersOf(joined.pdb, 'A')[73] === 74 && numbersOf(joined.pdb, 'A')[74] === 101
      && numbersOf(joined.pdb, 'A')[139] === 166,
    numbersOf(joined.pdb, 'A').slice(72, 77).join(','));
  check('and the reply gives the ranges, per part and per chain',
    joined.parts[0].numbered.join() === 'A1-74' && joined.parts[1].numbered.join() === 'A101-166'
      && joined.chains.A.ranges.join() === 'A1-74,A101-166' && joined.chains.A.residues === 140
      && joined.chains.A.parts.join() === '1,2', JSON.stringify(joined.chains));
  check('and the contig that builds a linker across the room',
    joined.linker_contig_example === 'A1-74/12-12/A101-166', joined.linker_contig_example);
  check('which is a contig the spec check accepts',
    contigChainProblems(joined.linker_contig_example).length === 0);
  check('the chain is written in one stretch: no break between the parts',
    joined.pdb.split('\n').filter((line) => line.startsWith('TER')).length === 1);
  check('every atom is kept and the second part has not moved except as asked',
    rows(joined.pdb).length === 4 * 140 && joined.atoms === 4 * 140
      && joined.fit.fits && joined.parts[1].applied.shift.join() === '0,0,40');
  check('the second lobe is where it was put, and the first has not moved',
    Number(rows(joined.pdb)[4 * 74].slice(46, 54)) === 40
      && Number(rows(joined.pdb)[0].slice(46, 54)) === 0);

  // Gaps in a part's own numbering survive, because a contig written across a
  // gap that was never modelled is a different failure.
  const gapped = ACTIONS.merge({ parts: [
    { structure: lobe('A', [[5, 34], [40, 64]]), as_chain: 'A' },
    { structure: lobe('A', [[1, 20]]), as_chain: 'A', shift: [0, 0, 40] },
  ] });
  check('a gap inside a part stays a gap, and the next part starts at the next hundred',
    gapped.parts[0].numbered.join() === 'A1-30,A36-60'
      && gapped.parts[1].numbered.join() === 'A101-120', JSON.stringify(gapped.parts.map((p) => p.numbered)));

  // Names it does not own are not taken by it.
  const crowded = ACTIONS.merge({ parts: [
    { structure: lobe('A', [[1, 20]]), as_chain: 'A' },
    { structure: lobe('A', [[1, 20]]), as_chain: 'A', shift: [0, 0, 30] },
    { structure: lobe('A', [[1, 20]]), shift: [0, 0, 60] },
  ] });
  check('another part that was called A is renamed off it',
    crowded.parts[2].became.join('') === 'B' && chainsOf(crowded.pdb).join('') === 'AB',
    chainsOf(crowded.pdb).join(''));
  const named = ACTIONS.merge({ parts: [
    { structure: lobe('A', [[1, 20]]) },
    { structure: lobe('A', [[1, 20]]), as_chain: 'C', shift: [0, 0, 30] },
  ] });
  check('a part can become a chain none of the others has, and the rest keep their own',
    chainsOf(named.pdb).join('') === 'AC', chainsOf(named.pdb).join(''));
  const forced = chainIdsFor([{ structure: parseStructure(lobe('A', [[1, 5]]).text, 'x.pdb'),
                                chainId: 'A' },
                              { structure: parseStructure(lobe('A', [[1, 5]]).text, 'y.pdb') }]);
  check('chainIdsFor hands the forced name out first',
    forced[0].get(0) === 'A' && forced[1].get(0) === 'B', `${forced[0].get(0)} ${forced[1].get(0)}`);

  // The refusals are said where the mistake is.
  const refusal = (parts) => {
    try { ACTIONS.merge({ parts }); return ''; } catch (error) { return error.message; }
  };
  check('a name that is not one letter is refused',
    /single letter/.test(refusal([
      { structure: lobe('A', [[1, 5]]), as_chain: 'AB' }, { structure: lobe('B', [[1, 5]]) }])));
  check('so is a digit, which a contig would read as a length',
    /single letter/.test(refusal([
      { structure: lobe('A', [[1, 5]]), as_chain: '1' }, { structure: lobe('B', [[1, 5]]) }])));
  check('parts that share a chain have to be next to each other',
    /parts 1 and 3 both become chain A, but another part is between them/.test(refusal([
      { structure: lobe('A', [[1, 5]]), as_chain: 'A' }, { structure: lobe('B', [[1, 5]]) },
      { structure: lobe('A', [[1, 5]]), as_chain: 'A' }])));
  const collided = refusal([
    { structure: lobe('A', [[1, 74]], 0, 150), as_chain: 'A' },
    { structure: lobe('A', [[1, 66]], 0), as_chain: 'A' }]);
  check('a ligand numbered into the next part is refused, naming the way out',
    /part 2 would number ALA 150 on chain A, where part 1 already has CA 150/.test(collided)
      && /strip_ligand/.test(collided), collided.slice(0, 120));
  check('numbers past what four columns hold are refused',
    /four columns/.test(refusal(Array.from({ length: 5 }, () => (
      { structure: lobe('A', [[1, 2200]]), as_chain: 'A' })))));

  // `start_at` is what link_lobes uses to leave exactly the linker's room. It is
  // not in the tool's schema: the next part's first number, said outright.
  const atNinety = ACTIONS.merge({ parts: [
    { structure: lobe('A', [[1, 74]]), as_chain: 'A' },
    { structure: lobe('A', [[1, 66]]), as_chain: 'A', shift: [0, 0, 40], start_at: 90 },
  ] });
  check('start_at puts the next part exactly where it is told, not at the next hundred',
    atNinety.parts[1].numbered.join() === 'A90-155', atNinety.parts[1].numbered.join());
  check('and the example contig builds the room it was given, so the numbers hold',
    atNinety.linker_contig_example === 'A1-74/15-15/A90-155'
      && joined.linker_contig_example === 'A1-74/12-12/A101-166',
    atNinety.linker_contig_example);
  check('and without it the numbering is what it always was',
    joined.parts[1].numbered.join() === 'A101-166');
  check('start_at that would number backwards over the chain is refused',
    /asked to start at residue 74 of chain A/.test(refusal([
      { structure: lobe('A', [[1, 74]]), as_chain: 'A' },
      { structure: lobe('A', [[1, 20]]), as_chain: 'A', start_at: 74 }])));
  check('so is one with no chain to continue, and one that is not a number',
    /start_at/.test(refusal([
      { structure: lobe('A', [[1, 20]]), start_at: 30 }, { structure: lobe('B', [[1, 5]]) }]))
      && /start_at/.test(refusal([
        { structure: lobe('A', [[1, 74]]), as_chain: 'A' },
        { structure: lobe('A', [[1, 20]]), as_chain: 'A', start_at: 'ninety' }])));
}

// --- two lobes and the linker between them ----------------------------------
// Straight stand-in chains, 3.8 A to a residue along x, so every distance below is
// one that can be worked out by hand. Calmodulin, whose real linker is known, is
// held to the same arithmetic in check_agent.mjs and check_agent.py.
section('link_lobes: two lobes, one chain, room for the linker');
{
  const lobe = (chain, runs, ligand = false) => {
    const lines = [];
    let serial = 1;
    let at = 0;
    for (const [from, to] of runs) {
      for (let r = from; r <= to; r++, at++) {
        for (const [name, dx, dy] of [['N', 0, 0], ['CA', 1.0, 0.3], ['C', 2.0, 0], ['O', 2.2, 1.1]]) {
          lines.push('ATOM  ' + String(serial++).padStart(5) + ' ' + name.padEnd(4) + ' ALA '
            + chain + String(r).padStart(4) + '    '
            + (at * 3.8 + dx).toFixed(3).padStart(8) + dy.toFixed(3).padStart(8)
            + (0).toFixed(3).padStart(8) + '  1.00  0.00          ' + name[0].padStart(2));
        }
      }
    }
    if (ligand) {
      lines.push('HETATM' + String(serial++).padStart(5) + ' CA   CA  ' + chain + '9001    '
        + (5).toFixed(3).padStart(8) + (8).toFixed(3).padStart(8) + (0).toFixed(3).padStart(8)
        + '  1.00  0.00          CA');
    }
    return { text: lines.join('\n') + '\nEND\n', name: `lobe-${chain}.pdb` };
  };
  const rows = (pdb) => pdb.split('\n').filter((line) => line.startsWith('ATOM'));
  const numbersOf = (pdb) => [...new Set(rows(pdb).map((line) => Number(line.slice(22, 26))))];
  const said = (request) => {
    try { ACTIONS.link_lobes(request); return ''; } catch (error) { return error.message; }
  };
  // Lobe one is 74 residues, A1-74, its last alpha carbon at x = 73 * 3.8 + 1.0.
  // Lobe two starts `gap` angstroms further along the line.
  const END = 73 * 3.8 + 1.0;
  const pair = (gap, extra = {}, second = lobe('A', [[1, 66]])) => ({
    lobes: [{ structure: lobe('A', [[1, 74]]) },
            { structure: second, shift: [END + gap - 1.0, 0, 0] }],
    ...extra,
  });

  const plan = ACTIONS.link_lobes(pair(30));
  check('the gap is measured from the last alpha carbon to the first, along the real positions',
    plan.gap.distance === 30 && plan.gap.from === 'A74' && plan.gap.to === `A${plan.numbering.lobe_2.slice(1).split('-')[0]}`,
    JSON.stringify(plan.gap));
  check('the shortest linker is the one that just reaches: n residues span (n + 1) x 3.8 A',
    plan.gap.shortest_length === 7 && (7 + 1) * 3.8 >= 30 && (6 + 1) * 3.8 < 30,
    `${plan.gap.shortest_length}`);
  check('left to choose, it takes the shortest that spans at most 80% of its reach',
    plan.length === 9 && plan.length_was === 'chosen from the gap'
      && plan.gap.share_of_reach <= 0.8 && (8 + 1) * 3.8 * 0.8 < 30 && !plan.gap.tight,
    `${plan.length}, ${plan.gap.share_of_reach}`);
  check('the contig keeps both lobes and builds one linker between them',
    plan.contigs === 'A1-74/9-9/A84-149' && plan.residues === 74 + 9 + 66, plan.contigs);
  check('the room between the lobes is exactly the linker, so no number moves',
    plan.numbering.lobe_1 === 'A1-74' && plan.numbering.linker === 'A75-83'
      && plan.numbering.lobe_2 === 'A84-149', JSON.stringify(plan.numbering));
  check('each lobe says how to turn a number of its own file into the one it has here',
    plan.lobes[0].offset === 0 && plan.lobes[1].offset === 83 && plan.lobes[1].original === 'A1-66'
      && plan.lobes[1].numbered === 'A84-149');
  const numbers = numbersOf(plan.pdb);
  check('the file is one chain, with the linker\'s room empty, and every atom there',
    new Set(rows(plan.pdb).map((line) => line[21])).size === 1 && rows(plan.pdb)[0][21] === 'A'
      && numbers.length === 140 && numbers[73] === 74 && numbers[74] === 84
      && numbers[139] === 149 && rows(plan.pdb).length === 4 * 140
      && plan.pdb.split('\n').filter((line) => line.startsWith('TER')).length === 1,
    `${numbers.length} residues, ${rows(plan.pdb).length} atoms`);
  check('the second lobe is where it was placed and the first has not moved',
    Number(rows(plan.pdb)[0].slice(30, 38)) === 0
      && Math.abs(Number(rows(plan.pdb)[4 * 74 + 1].slice(30, 38)) - (END + 30)) < 0.01);
  check('which is a contig the spec check accepts', contigChainProblems(plan.contigs).length === 0);
  check('and the lobes are the only things in the file', !plan.pdb.includes('HETATM'));

  // The reach arithmetic, over a spread of gaps rather than the one.
  const off = [];
  for (let gap = 4; gap <= 150; gap += 3.71) {
    const got = ACTIONS.link_lobes(pair(gap));
    const n = got.gap.shortest_length;
    const reaches = (n + 1) * 3.8 >= gap - 1e-6;
    const lessFails = n === 1 || (n * 3.8 < gap - 1e-6);
    const comfortable = got.length >= n && got.gap.share_of_reach <= 0.8 + 1e-9;
    if (!(reaches && lessFails && comfortable)) off.push(`${gap.toFixed(1)}: ${n}/${got.length}`);
  }
  check('for every gap from 4 to 150 A the shortest linker reaches and one fewer does not',
    off.length === 0, off.slice(0, 3).join('; '));

  const tight = ACTIONS.link_lobes(pair(30, { length: 7 }));
  check('a length that only just reaches is allowed, and called tight',
    tight.length === 7 && tight.length_was === 'as asked' && /straight/.test(tight.gap.tight || ''),
    `${tight.gap.share_of_reach}`);
  const short = said(pair(30, { length: 6 }));
  check('one that cannot reach is refused with the arithmetic, before anything is run',
    /A74 to A\d+\) are 30 A apart/.test(short) && /3\.8/.test(short) && /shortest that can span them is 7/.test(short),
    short.slice(0, 130));
  check('a length that is not a count is refused',
    /1 or more/.test(said(pair(30, { length: 0 }))) && /1 or more/.test(said(pair(30, { length: 'long' }))));

  // Where the linker joins is checked, not chosen.
  check('the end of the chain can be named as a number or as a chain and number',
    ACTIONS.link_lobes({ ...pair(30), lobes: [
      { ...pair(30).lobes[0], attach: 74 }, { ...pair(30).lobes[1], attach: 'A1' }] }).contigs
      === plan.contigs);
  const interior = said({ ...pair(30), lobes: [{ ...pair(30).lobes[0], attach: 70 }, pair(30).lobes[1]] });
  check('a point inside the lobe is refused, naming the residues that would have to go',
    /first lobe/.test(interior) && /A71-74 \(4 residues\)/.test(interior) && /crop_structure/.test(interior),
    interior.slice(0, 140));
  const wrongEnd = said({ ...pair(30), lobes: [pair(30).lobes[0], { ...pair(30).lobes[1], attach: 66 }] });
  check('so is the far end of the second lobe',
    /second lobe/.test(wrongEnd) && /start of a chain/.test(wrongEnd) && /A1-65/.test(wrongEnd), wrongEnd.slice(0, 140));
  check('and a chain that is not in the lobe',
    /B/.test(said({ ...pair(30), lobes: [{ ...pair(30).lobes[0], attach: 'B74' }, pair(30).lobes[1]] })));

  // What a chain can be made of.
  check('a lobe with a hole in it is refused, not joined across the hole',
    /35-39/.test(said(pair(30, {}, lobe('A', [[1, 20]]))) || '') === false
      && /35-39/.test(said({ lobes: [{ structure: lobe('A', [[1, 34], [40, 74]]) },
        { structure: lobe('A', [[1, 66]]), shift: [END + 30 - 1, 0, 0] }] })));
  check('a lobe of two chains is asked which',
    /chain/.test(said({ lobes: [{ structure: { text: lobe('A', [[1, 30]]).text.replace('END\n', '')
      + lobe('B', [[1, 30]]).text, name: 'two.pdb' } }, pair(30).lobes[1]] })));
  const picked = ACTIONS.link_lobes({ lobes: [{ structure: { text: lobe('A', [[1, 74]]).text.replace('END\n', '')
      + lobe('B', [[1, 30]]).text, name: 'two.pdb' }, chains: 'A' }, pair(30).lobes[1]] });
  check('and with the chain named it is the same lobe', picked.contigs === plan.contigs
    && picked.lobes[0].chain === 'A', picked.contigs);
  check('one lobe is refused, and so are three',
    /exactly two/.test(said({ lobes: [pair(30).lobes[0]] }))
      && /exactly two/.test(said({ lobes: [...pair(30).lobes, pair(30).lobes[0]] })));
  check('a lobe laid over itself is refused as overlapping',
    /overlap/.test(said({ lobes: [{ structure: lobe('A', [[1, 74]]) }, { structure: lobe('A', [[1, 66]]) }] })));

  const withIon = ACTIONS.link_lobes({ lobes: [
    { structure: lobe('A', [[1, 74]], true) }, pair(30).lobes[1]] });
  check('a ligand in a lobe is named as not carried, and does not change the contig',
    withIon.not_carried.length === 1 && /CA/.test(withIon.not_carried[0])
      && /RFdiffusion holds protein/.test(withIon.not_carried_note)
      && withIon.contigs === plan.contigs && withIon.residues === plan.residues,
    JSON.stringify(withIon.not_carried));
  check('and a lobe with none says nothing of the kind', plan.not_carried === undefined);

  // A lobe can be turned or shifted into place, exactly as merge_structures does.
  const placed = ACTIONS.link_lobes({ lobes: [
    { structure: lobe('A', [[1, 74]]) },
    { structure: lobe('A', [[1, 66]]), shift: [END + 30 - 1.0, 0, 0] }] });
  const sameAgain = ACTIONS.link_lobes({ lobes: [
    { structure: lobe('A', [[1, 74]]) },
    { structure: lobe('A', [[1, 66]]), turn: 0, shift: [END + 30 - 1.0, 0, 0] }] });
  check('placing a lobe is the placement merge_structures does, and a turn of nothing changes nothing',
    placed.pdb === sameAgain.pdb && placed.gap.distance === 30);
}

// Which way a mode turns. A guiding potential that swings one domain against
// another wants an origin and an axis; the origin was obtainable (the hinges'
// centroid) and the axis was not, because the mode vectors are not returned.
// So each mode carries `pivot_centroid` and `hinge_axis`, fitted, and `parts`
// reports a selection the way `per_chain` reports a chain.
section('which way a mode turns');
{
  // Two 4x4x4 blobs of CA atoms joined by a short thick neck, along z. Chain
  // order runs blob, neck, blob, so the neck is where the hinges are.
  const dumbbell = () => {
    const pts = [];
    for (let k = 0; k < 4; k++) for (let j = 0; j < 4; j++) for (let i = 0; i < 4; i++) {
      pts.push([i * 4 - 6, j * 4 - 6, -30 + k * 4]);
    }
    for (let n = 0; n < 7; n++) {
      for (const [a, b] of [[-2, -2], [2, -2], [2, 2], [-2, 2]]) pts.push([a, b, -14 + n * 4]);
    }
    for (let k = 0; k < 4; k++) for (let j = 0; j < 4; j++) for (let i = 0; i < 4; i++) {
      pts.push([i * 4 - 6, j * 4 - 6, 14 + k * 4]);
    }
    return `${pts.map((p, n) => `ATOM  ${String(n + 1).padStart(5)}  CA  ALA A${String(n + 1).padStart(4)}    `
      + `${p[0].toFixed(3).padStart(8)}${p[1].toFixed(3).padStart(8)}${p[2].toFixed(3).padStart(8)}`
      + '  1.00  0.00           C  ').join('\n')}\nEND\n`;
  };
  const structure = parseStructure(dumbbell(), 'dumbbell.pdb');
  const network = elasticNetwork(structure, { cutoff: 9 });
  const lower = (i) => network.z[i] < -16;
  const upper = (i) => network.z[i] > 12;
  const pivot = [0, 0, -2];
  const hingeNodes = [];
  for (let i = 0; i < network.count; i++) if (Math.abs(network.z[i] - pivot[2]) < 3) hingeNodes.push(i);
  const magnitudes = (v) => {
    const m = new Float64Array(network.count);
    let mean = 0;
    for (let i = 0; i < network.count; i++) {
      m[i] = Math.hypot(v[i * 3], v[i * 3 + 1], v[i * 3 + 2]);
      mean += m[i];
    }
    return { m, mean: mean / network.count };
  };
  const turnedField = (omegaLower, omegaUpper) => {
    const v = new Float64Array(network.count * 3);
    for (let i = 0; i < network.count; i++) {
      const omega = lower(i) ? omegaLower : upper(i) ? omegaUpper : [0, 0, 0];
      const d = [network.x[i] - pivot[0], network.y[i] - pivot[1], network.z[i] - pivot[2]];
      v[i * 3] = omega[1] * d[2] - omega[2] * d[1];
      v[i * 3 + 1] = omega[2] * d[0] - omega[0] * d[2];
      v[i * 3 + 2] = omega[0] * d[1] - omega[1] * d[0];
    }
    return v;
  };

  // The case a single fitted rotation gets wrong: a network mode has no net
  // rotation, so when one blob turns +t the other turns -t, and one omega fitted
  // to the whole field comes out near zero -- a clean hinge looks like nothing.
  const both = turnedField([0.01, 0, 0], [-0.01, 0, 0]);
  const { m: bothM, mean: bothMean } = magnitudes(both);
  const clean = pivotOf(network, both, bothM, bothMean, hingeNodes);
  check('the pivot is the centroid of the hinges',
    clean.centroid.every((v, a) => Math.abs(v - pivot[a]) < 1e-9), clean.centroid.join(','));
  check('and a hinge whose two sides turn against each other gives the axis it turns about',
    Math.abs(Math.abs(clean.axis.direction[0]) - 1) < 1e-9
      && Math.abs(clean.axis.direction[1]) < 1e-9 && Math.abs(clean.axis.direction[2]) < 1e-9,
    clean.axis.direction.join(','));
  check('explaining all of it, on both sides',
    clean.axis.explained > 0.999999 && clean.axis.sides.join() === '48,48',
    `${clean.axis.explained} ${clean.axis.sides}`);
  check('with the sign made canonical, because a mode\'s own sign means nothing',
    clean.axis.direction[0] > 0
      && pivotOf(network, both.map((v) => -v), bothM, bothMean, hingeNodes).axis.direction[0] > 0);

  // One side still: the relative turn is the other side's turn.
  const one = turnedField([0, 0.02, 0], [0, 0, 0]);
  const { m: oneM, mean: oneMean } = magnitudes(one);
  const single = pivotOf(network, one, oneM, oneMean, hingeNodes);
  check('a hinge with one side still turns about that side\'s axis',
    Math.abs(single.axis.direction[1] - 1) < 1e-9 && single.axis.explained > 0.999999,
    `${single.axis.direction.join(',')} ${single.axis.explained}`);
  const lopsided = turnedField([0.03, 0, 0], [-0.01, 0, 0]);
  const { m: lopM, mean: lopMean } = magnitudes(lopsided);
  check('and an unequal pair finds the same axis, since each side has its own turn',
    Math.abs(pivotOf(network, lopsided, lopM, lopMean, hingeNodes).axis.direction[0] - 1) < 1e-9);

  // The fit is not an invention: a field with no rotation in it is not given one.
  const stretch = new Float64Array(network.count * 3);
  for (let i = 0; i < network.count; i++) stretch[i * 3 + 2] = lower(i) ? -0.01 : upper(i) ? 0.01 : 0;
  const { m: stretchM, mean: stretchMean } = magnitudes(stretch);
  const stretched = pivotOf(network, stretch, stretchM, stretchMean, hingeNodes);
  check('the two blobs pulling apart is not a turn, and says so',
    !stretched.axis || stretched.axis.explained < 0.1,
    stretched.axis ? String(stretched.axis.explained) : 'no axis');
  check('no hinges, no pivot', pivotOf(network, both, bothM, bothMean, []) === null);

  // The real modes of that structure, which are bends about the neck.
  const solved = lowestModes(network, 2);
  check('the lowest modes of the dumbbell pivot at its neck',
    solved.modes.every((mode) => mode.pivot && Math.abs(mode.pivot.centroid[2] - pivot[2]) < 3
      && Math.hypot(mode.pivot.centroid[0], mode.pivot.centroid[1]) < 2),
    solved.modes.map((mode) => mode.pivot && mode.pivot.centroid.map((v) => v.toFixed(1)).join(','))
      .join(' / '));
  check('and turn about an axis across it, not along it',
    solved.modes.every((mode) => mode.pivot.axis && Math.abs(mode.pivot.axis.direction[2]) < 0.2),
    solved.modes.map((mode) => mode.pivot.axis.direction.map((v) => v.toFixed(2)).join(',')).join(' / '));
  check('with an honest number for how much of the motion that turn is',
    solved.modes.every((mode) => mode.pivot.axis.explained > 0.05 && mode.pivot.axis.explained < 1),
    solved.modes.map((mode) => mode.pivot.axis.explained.toFixed(2)).join(' '));

  // displacementOf is per_chain's number for any group of residues.
  const modeOne = solved.modes[0];
  const everyone = Array.from({ length: network.count }, (_, i) => i);
  check('a part that is everything moves at the average, by definition',
    Math.abs(displacementOf(network, modeOne.vector, [everyone])[0] - 1) < 1e-3);
  const lobes2 = [everyone.filter(lower), everyone.filter(upper)];
  const shares = displacementOf(network, modeOne.vector, lobes2);
  check('and two lobes of one chain can be told apart',
    shares.length === 2 && shares.every((v) => v > 0), shares.join(' vs '));
}

{
  // Through the action, as the tool calls it.
  const pts = [];
  for (let k = 0; k < 4; k++) for (let j = 0; j < 4; j++) for (let i = 0; i < 4; i++) pts.push([i * 4 - 6, j * 4 - 6, -30 + k * 4]);
  for (let n = 0; n < 7; n++) for (const [a, b] of [[-2, -2], [2, -2], [2, 2], [-2, 2]]) pts.push([a, b, -14 + n * 4]);
  for (let k = 0; k < 4; k++) for (let j = 0; j < 4; j++) for (let i = 0; i < 4; i++) pts.push([i * 4 - 6, j * 4 - 6, 14 + k * 4]);
  const text = `${pts.map((p, n) => `ATOM  ${String(n + 1).padStart(5)}  CA  ALA A${String(n + 1).padStart(4)}    `
    + `${p[0].toFixed(3).padStart(8)}${p[1].toFixed(3).padStart(8)}${p[2].toFixed(3).padStart(8)}`
    + '  1.00  0.00           C  ').join('\n')}\nEND\n`;
  const ask = (more) => ACTIONS.modes({ structure: { text, name: 'dumbbell.pdb' }, modes: 3,
    cutoff: 9, ...more });
  const refused = (more) => { try { ask(more); return ''; } catch (error) { return error.message; } };

  const plain = ask({});
  check('every mode says where it pivots and which way, as plain numbers',
    plain.modes.every((mode) => mode.pivot_centroid === null || (mode.pivot_centroid.length === 3
      && (mode.hinge_axis === null || (mode.hinge_axis.direction.length === 3
        && mode.hinge_axis.point.join() === mode.pivot_centroid.join())))));
  check('and the reply does not carry the internal fit, which is not for sending',
    plain.modes.every((mode) => mode.pivot === undefined && mode.vector === undefined));
  check('and says the axis is fitted, not measured',
    /FITTED, not measured/.test(plain.note));
  check('with no parts asked for there is no per_part',
    plain.parts === undefined && plain.modes.every((mode) => mode.per_part === undefined));

  const parted = ask({ parts: ['resi 1-64', 'resi 93-156'] });
  check('parts are reported per mode, under what each was read as',
    parted.modes.every((mode) => Object.keys(mode.per_part).join('|') === 'resi 1-64|resi 93-156'
      && Object.values(mode.per_part).every((v) => v > 0)),
    JSON.stringify(parted.modes[0].per_part));
  check('and said back, with how many residues and nodes each has',
    parted.parts.length === 2 && parted.parts[0].read_as === 'selection'
      && parted.parts[0].residues === 64 && parted.parts[1].nodes === 64,
    JSON.stringify(parted.parts[0]));
  const whole = ask({ parts: ['A'] });
  check('a part can be chains, as per_chain has it, and the two agree',
    Object.keys(whole.modes[0].per_part).join() === 'chain A' && whole.parts[0].read_as === 'chains'
      && Math.abs(whole.modes[0].per_part['chain A'] - whole.modes[0].per_chain.A) < 1e-3,
    JSON.stringify(whole.modes[0].per_part));
  check('naming the same part twice is refused', /names `resi 1-64` twice/.test(
    refused({ parts: ['resi 1-64', 'resi 1-64'] })));
  check('so is a part with nothing in the network', /none of `parts\[0\]`/.test(
    refused({ parts: ['resi 400-410'] })) || /parts\[0\]/.test(refused({ parts: ['resi 400-410'] })),
    refused({ parts: ['resi 400-410'] }).slice(0, 90));
  check('and more than twelve', /at most 12/.test(refused({
    parts: Array.from({ length: 13 }, (_, k) => `resi ${k + 1}-${k + 2}`) })));

  // The joint, for a stretch of one chain: `slide_cost`, `turn_cost` and
  // `slide_over_turn` were all null here because no axis could be measured.
  const joint = ask({ moving: 'resi 93-156' }).joint;
  check('a moving selection that is a stretch of one chain now gets slide and turn',
    joint.slide_cost > 0 && joint.turn_cost > 0 && joint.slide_over_turn > 0,
    `${joint.slide_cost} ${joint.turn_cost} ${joint.slide_over_turn}`);
  check('about an axis that says it is fitted, from which mode, and how well',
    /^mode \d+'s hinge axis/.test(joint.axis.source) && /cosine \d/.test(joint.axis.source)
      && /explained/.test(joint.axis.source) && /fitted, not measured/.test(joint.note),
    joint.axis.source);
  const given = ask({ moving: 'resi 93-156', axis: { direction: [0, 0, 1], point: [0, 0, 0] } }).joint;
  check('an axis passed in is used as given, not replaced by the fit',
    !/hinge axis/.test(given.axis.source) && given.axis.direction.join() === '0,0,1',
    given.axis.source);

  // No mode found a hinge, so there is nothing to fit: say so, as before.
  const helix = [];
  for (let i = 0; i < 30; i++) {
    const t = (i * 100 * Math.PI) / 180;
    helix.push(`ATOM  ${String(i + 1).padStart(5)}  CA  ALA A${String(i + 1).padStart(4)}    `
      + `${(2.3 * Math.cos(t)).toFixed(3).padStart(8)}${(2.3 * Math.sin(t)).toFixed(3).padStart(8)}`
      + `${(1.5 * i).toFixed(3).padStart(8)}  1.00  0.00           C  `);
  }
  const none = ACTIONS.modes({ structure: { text: `${helix.join('\n')}\nEND\n`, name: 'helix.pdb' },
    modes: 2, cutoff: 9, moving: 'resi 16-30' }).joint;
  check('and with no hinge anywhere there is still no slide or turn, and it says why',
    none.axis === null && none.turn_cost === null && none.slide_over_turn === null
      && /none of the modes found a hinge/.test(none.note), none.note.slice(-120));
}

// A hinge inside one chain. `moving` could name a stretch of one chain, but it asked a
// one-sided question -- this lobe turns, the rest holds still -- and reported its
// cost and its overlap with the modes as if they were the same motion. They are
// not: the overlap divides by the whole field, and a lobe turned about a point
// also moves its own centre, which costs nothing and which no mode can hold. So a
// cheap turn (slide_over_turn 5.2) read as 0.04 of the soft modes. `hinge` names
// the two lobes and the pivot, counter-rotates them, and takes that drift out.
section('a hinge inside one chain');
{
  // The maths first, on motions whose answer is known.
  let seed = 7;
  const rnd = () => { seed = (seed * 16807) % 2147483647; return seed / 2147483647; };
  const cloud = 60;
  const net = { count: cloud, x: new Float64Array(cloud), y: new Float64Array(cloud), z: new Float64Array(cloud) };
  const left = [];
  const right = [];
  for (let i = 0; i < cloud; i++) {
    const side = i < cloud / 2 ? -1 : 1;
    net.x[i] = rnd() * 16 - 8 + side * 20; net.y[i] = rnd() * 16 - 8; net.z[i] = rnd() * 16 - 8;
    (side < 0 ? left : right).push(i);
  }
  const unit = (v) => { const n = Math.hypot(...v); return v.map((c) => c / n); };
  const dir = unit([0.3, -0.5, 0.8]);
  const P = [3, 4, -2];
  const theta = 0.02;
  const slide = 0.05;
  const cross = (a, b) => [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]];
  // The moving group gets `frac` of a screw about (dir, P), the other -(1 - frac) of
  // it, and everything drifts by `drift`: one relative motion, many ways to write it.
  const screwField = (frac, drift) => {
    const v = new Float64Array(cloud * 3);
    for (let i = 0; i < cloud; i++) {
      const f = right.includes(i) ? frac : -(1 - frac);
      const turn = cross(dir.map((c) => c * theta * f), [net.x[i] - P[0], net.y[i] - P[1], net.z[i] - P[2]]);
      for (let a = 0; a < 3; a++) v[i * 3 + a] = turn[a] + dir[a] * slide * f + drift[a];
    }
    return v;
  };
  const about = [10, 0, 5];
  const q = about.map((c, a) => c - P[a]);
  const along = q[0] * dir[0] + q[1] * dir[1] + q[2] * dir[2];
  const wantOffset = Math.hypot(...q.map((c, a) => c - along * dir[a]));
  for (const [frac, drift, label] of [[1, [0, 0, 0], 'one lobe turns'], [0.5, [0, 0, 0], 'two lobes counter-rotate'],
    [0.2, [1, 1, 1], 'unequal, and the whole thing drifting']]) {
    const v = screwField(frac, drift);
    const rel = relativeMotion(rigidFit(net, left, v), rigidFit(net, right, v), about);
    const sign = Math.sign(rel.direction[0] * dir[0] + rel.direction[1] * dir[1] + rel.direction[2] * dir[2]);
    check(`the screw axis of a relative motion is recovered, ${label}`,
      Math.hypot(...rel.direction.map((c, a) => c - sign * dir[a])) < 1e-5
        && Math.abs(rel.turn - theta) < 1e-6 && Math.abs(rel.pitch - slide / theta) < 1e-4
        && Math.abs(rel.offset - wantOffset) < 1e-3,
      `dir err ${Math.hypot(...rel.direction.map((c, a) => c - sign * dir[a])).toExponential(1)} `
        + `turn ${rel.turn.toFixed(5)} pitch ${rel.pitch.toFixed(4)} offset ${rel.offset.toFixed(4)} vs ${wantOffset.toFixed(4)}`);
  }
  const slid = new Float64Array(cloud * 3);
  for (let i = 0; i < cloud; i++) slid[i * 3] = 0.1;
  const together = relativeMotion(rigidFit(net, left, slid), rigidFit(net, right, slid), about);
  check('two lobes sliding together have no relative turn, so no axis is made up',
    together.direction === null && together.pitch === null && together.offset === null);

  const rigid = rigidFit(net, right, screwField(1, [0.3, -0.2, 0.1]));
  check('a lobe that moves as a rigid body deforms nothing, however far it goes',
    rigid.deforms < 1e-9, String(rigid.deforms));
  const breathing = new Float64Array(cloud * 3);
  const centre = rigidFit(net, right, breathing).centroid;
  for (const i of right) {
    breathing[i * 3] = net.x[i] - centre[0]; breathing[i * 3 + 1] = net.y[i] - centre[1];
    breathing[i * 3 + 2] = net.z[i] - centre[2];
  }
  check('and one that breathes is all deformation: nothing about it is rigid',
    rigidFit(net, right, breathing).deforms > 0.99, String(rigidFit(net, right, breathing).deforms));
  check('a lobe that does not move at all has no share to report, rather than 0 or NaN',
    rigidFit(net, left, screwField(1, [0, 0, 0])).deforms === null);
  const line = { count: 10, x: new Float64Array(10), y: new Float64Array(10), z: Float64Array.from({ length: 10 }, (_, i) => i * 3.8) };
  const straight = rigidFit(line, [...Array(10).keys()], new Float64Array(30).fill(0.01));
  check('nodes on one line do not break the fit, and have no turn about the line',
    straight.rotation.every(Number.isFinite) && Math.hypot(...straight.rotation) < 1e-12 && straight.deforms < 1e-12);

  // The two lobes of the dumbbell, through the primitives.
  const bell = [];
  for (let k = 0; k < 4; k++) for (let j = 0; j < 4; j++) for (let i = 0; i < 4; i++) bell.push([i * 4 - 6, j * 4 - 6, -30 + k * 4]);
  for (let n = 0; n < 7; n++) for (const [a, b] of [[-2, -2], [2, -2], [2, 2], [-2, 2]]) bell.push([a, b, -14 + n * 4]);
  for (let k = 0; k < 4; k++) for (let j = 0; j < 4; j++) for (let i = 0; i < 4; i++) bell.push([i * 4 - 6, j * 4 - 6, 14 + k * 4]);
  const bellText = `${bell.map((p, n) => `ATOM  ${String(n + 1).padStart(5)}  CA  ALA A${String(n + 1).padStart(4)}    `
    + `${p[0].toFixed(3).padStart(8)}${p[1].toFixed(3).padStart(8)}${p[2].toFixed(3).padStart(8)}`
    + '  1.00  0.00           C  ').join('\n')}\nEND\n`;
  const bellNet = elasticNetwork(parseStructure(bellText, 'dumbbell.pdb'), { cutoff: 9 });
  const lowerNodes = [];
  const upperNodes = [];
  for (let i = 0; i < bellNet.count; i++) { if (bellNet.z[i] < -16) lowerNodes.push(i); else if (bellNet.z[i] > 12) upperNodes.push(i); }
  const swing = { direction: [1, 0, 0], point: [0, 0, -2] };
  const basis = rigidBasis(bellNet);
  const dot = (a, b) => a.reduce((t, v, k) => t + v * b[k], 0);

  const oneSided = counterRotation(bellNet, lowerNodes, upperNodes, swing, 1);
  const turned = motionOfNodes(bellNet, upperNodes, swing, 'turn').field;
  check('share 1 is the one-sided turn the old question asked: the moving lobe only',
    oneSided.every((v, k) => Math.abs(v - turned[k]) < 1e-12));
  const evenly = counterRotation(bellNet, lowerNodes, upperNodes, swing, 0.5);
  const lowerTurn = motionOfNodes(bellNet, lowerNodes, swing, 'turn').field;
  check('and the default has the moving lobe turn +1/2 and the fixed lobe -1/2, nothing else moved',
    evenly.every((v, k) => Math.abs(v - (0.5 * turned[k] - 0.5 * lowerTurn[k])) < 1e-12)
      && evenly.every((v, k) => (upperNodes.includes(Math.floor(k / 3)) || lowerNodes.includes(Math.floor(k / 3))) || v === 0));

  const oneStripped = withoutRigid(bellNet, oneSided, basis);
  const evenStripped = withoutRigid(bellNet, evenly, basis);
  check('what is left once the rigid motions are taken out is orthogonal to all of them',
    basis.every((b) => Math.abs(dot(oneStripped.field, b)) < 1e-10 && Math.abs(dot(evenStripped.field, b)) < 1e-10));
  check('most of a one-sided turn is drift: the structure turning, which costs nothing',
    oneStripped.rigidShare > 0.8, oneStripped.rigidShare.toFixed(3));
  check('counter-rotating takes some of that out, but not all of it, so the default is not enough alone',
    evenStripped.rigidShare < oneStripped.rigidShare && evenStripped.rigidShare > 0.5,
    `${evenStripped.rigidShare.toFixed(3)} vs ${oneStripped.rigidShare.toFixed(3)}`);
  const pureRotation = new Float64Array(bellNet.count * 3);
  for (let i = 0; i < bellNet.count; i++) {
    const t = cross([0, 0, 1], [bellNet.x[i], bellNet.y[i], bellNet.z[i]]);
    pureRotation.set(t, i * 3);
  }
  check('a rigid motion of the whole thing is all drift, and nothing is left of it',
    withoutRigid(bellNet, pureRotation, basis).rigidShare > 0.999999);
  const quiet = lowestModes(bellNet, 3);
  const raw = overlapWith(quiet.modes, oneSided).cumulative;
  const stripped = overlapWith(quiet.modes, oneStripped.field).cumulative;
  check('against the modes, the same turn reads low raw and high once the drift is out',
    raw < 0.5 && stripped > 0.8, `raw ${raw} -> ${stripped}`);
  // Why a turn can read cheap and low-overlap at once: the energy of drift is zero, so
  // taking it out leaves the energy as it was and shrinks only the size it is
  // divided by. The cost per unit of motion rises by exactly 1 / (1 - drift).
  check('the drift costs nothing: taking it out leaves the elastic energy as it was',
    Math.abs(elasticEnergy(bellNet, oneSided) - elasticEnergy(bellNet, oneStripped.field)) < 1e-9,
    `${elasticEnergy(bellNet, oneSided)} vs ${elasticEnergy(bellNet, oneStripped.field)}`);
  check('so the cost per unit of motion of a one-sided turn is the true one shrunk by the drift',
    Math.abs(motionCost(bellNet, oneSided) * (1 / (1 - oneStripped.rigidShare))
      - motionCost(bellNet, oneStripped.field)) < 1e-9,
    `${motionCost(bellNet, oneSided).toFixed(5)} raw, ${motionCost(bellNet, oneStripped.field).toFixed(5)} stripped`);
}

{
  // The action. The dumbbell is one chain: a lobe (resi 1-64), a neck (65-92), a lobe (93-156).
  const pts = [];
  for (let k = 0; k < 4; k++) for (let j = 0; j < 4; j++) for (let i = 0; i < 4; i++) pts.push([i * 4 - 6, j * 4 - 6, -30 + k * 4]);
  for (let n = 0; n < 7; n++) for (const [a, b] of [[-2, -2], [2, -2], [2, 2], [-2, 2]]) pts.push([a, b, -14 + n * 4]);
  for (let k = 0; k < 4; k++) for (let j = 0; j < 4; j++) for (let i = 0; i < 4; i++) pts.push([i * 4 - 6, j * 4 - 6, 14 + k * 4]);
  const text = `${pts.map((p, n) => `ATOM  ${String(n + 1).padStart(5)}  CA  ALA A${String(n + 1).padStart(4)}    `
    + `${p[0].toFixed(3).padStart(8)}${p[1].toFixed(3).padStart(8)}${p[2].toFixed(3).padStart(8)}`
    + '  1.00  0.00           C  ').join('\n')}\nEND\n`;
  const hinge = { fixed: 'resi 1-64', moving: 'resi 93-156', pivot: 'resi 65-92' };
  const ask = (more, h = hinge) => ACTIONS.modes({ structure: { text, name: 'dumbbell.pdb' }, modes: 3,
    cutoff: 9, ...(h === null ? {} : { hinge: h }), ...more });
  const refused = (h, more = {}) => { try { ask(more, h); return ''; } catch (error) { return error.message; } };

  const r = ask({});
  const h = r.hinge;
  check('without `hinge` there is no hinge block, and the reply is as it was',
    ask({}, null).hinge === undefined && ask({}, null).joint === null);
  check('the three selections are read on the chain as it is, and said back',
    h.fixed.selection === 'resi 1-64' && h.fixed.nodes === 64 && h.moving.nodes === 64
      && h.pivot.nodes === 28 && h.fixed.read_as === 'selection',
    JSON.stringify([h.fixed, h.moving, h.pivot.nodes]));
  check('the pivot is the centroid of its residues, and the lobes are where they should be',
    h.pivot.point.every((v, a) => Math.abs(v - [0, 0, -2][a]) < 0.01)
      && h.geometry.lobe_centroids_apart === 44 && h.geometry.pivot_to_fixed === 22,
    JSON.stringify([h.pivot.point, h.geometry]));
  check('the network is the whole chain, not two halves of it',
    r.nodes === 156 && r.chains.join() === 'A');

  check('the requested motion is the two lobes counter-rotating by default, and says so',
    h.requested_motion.moving === 0.5 && h.requested_motion.fixed === -0.5
      && /counter-rotating equally/.test(h.requested_motion.read_as), JSON.stringify(h.requested_motion));
  check('every mode reports how much each lobe moves and how much it deforms',
    h.modes.length === 3 && h.modes.every((m) => m.fixed.moves > 0 && m.moving.moves > 0
      && m.fixed.deforms >= 0 && m.fixed.deforms <= 1 && m.moving.deforms >= 0 && m.moving.deforms <= 1),
    JSON.stringify(h.modes.map((m) => [m.fixed, m.moving])));
  check('and what `moves` says is the number per_part gives for the same selection',
    ask({ parts: ['resi 1-64'] }).modes.every((m, k) => Math.abs(m.per_part['resi 1-64'] - h.modes[k].fixed.moves) < 1e-9));
  check('the lowest mode turns the lobes rigidly about the neck: nothing deforms, nothing is off the pivot',
    h.modes[0].fixed.deforms < 0.01 && h.modes[0].moving.deforms < 0.01
      && h.modes[0].turn.pivot_offset < 0.5 && Math.abs(h.modes[0].turn.pitch) < 0.01,
    JSON.stringify(h.modes[0]));
  check('each mode gives the axis it turns about, as a point and a direction that can be handed back',
    h.modes.filter((m) => m.turn).every((m) => m.turn.direction.length === 3 && m.turn.point.length === 3
      && ['twist', 'bend', 'oblique turn'].includes(m.turn.kind)),
    JSON.stringify(h.modes.map((m) => m.turn && [m.turn.direction, m.turn.kind])));
  check('twist and bend are told apart by the line between the lobes: mode 1 twists, mode 2 bends',
    h.modes[0].turn.kind === 'twist' && h.modes[1].turn.kind === 'bend',
    h.modes.map((m) => m.turn && m.turn.kind).join(', '));
  check('a mode in which the lobes only move together has no axis, and says null rather than one',
    h.modes[2].turn === null, JSON.stringify(h.modes[2].turn));

  check('with no axis given it is fitted from the modes, and says what that makes the overlap',
    /^fitted, not given: mode 1's own axis/.test(h.axis.source) && /most the modes could say/.test(h.axis.source),
    h.axis.source.slice(0, 120));
  const bend = ask({}, { ...hinge, axis: h.modes[1].turn.direction }).hinge;
  check('an axis passed in is used as given, and the bend about it is found',
    bend.axis.source.startsWith('given') && bend.requested.best_mode === 2
      && bend.requested.best_mode_overlap > 0.95 && bend.axis.kind === 'bend',
    JSON.stringify(bend.requested));
  const handedBack = ask({}, { ...hinge, axis: { direction: h.modes[1].turn.direction, point: [50, 50, 50] } }).hinge;
  check('a mode\'s own axis object can be handed back, and its point is said not to be used',
    /was not used/.test(handedBack.axis.source)
      && handedBack.axis.point.every((v, a) => Math.abs(v - h.pivot.point[a]) < 1e-9),
    handedBack.axis.source);
  const across = ask({}, { ...hinge, axis: [1, 0, 0] }).hinge;
  check('an axis through the pivot that no mode turns about scores low, against what axes typically do',
    across.requested.best_mode_overlap < h.requested.best_mode_overlap
      && across.requested.typical_axis.tried === 64, JSON.stringify(across.requested));
  check('and the same question twice gives the same answer',
    JSON.stringify(ask({}).hinge) === JSON.stringify(ask({}).hinge));

  // The disagreement this exists to fix, with the mechanism and not just the symptom.
  const one = ask({}, { ...hinge, share: 1 }).hinge;
  const old = ask({ moving: 'resi 93-156', axis: { direction: one.axis.direction, point: one.pivot.point } }).joint;
  check('the old one-sided turn is the same field as share 1',
    old.turn_cost > 0 && old.moving === 'resi 93-156', `turn_overlap ${old.turn_overlap}`);
  check('and the joint note says why those overlaps read low beside the costs, and where to ask it properly',
    /divide by the whole one-sided field/.test(old.note) && /`hinge`/.test(old.note),
    old.note.slice(old.note.indexOf('They divide'), old.note.indexOf('They divide') + 80));
  check('and its overlap is the rigid-free overlap shrunk by the drift: raw = stripped x sqrt(1 - rigid_share)',
    Math.abs(old.turn_overlap - one.requested.overlap * Math.sqrt(1 - one.requested.rigid_share)) < 0.002,
    `${old.turn_overlap} vs ${(one.requested.overlap * Math.sqrt(1 - one.requested.rigid_share)).toFixed(4)}`);
  check('so a turn the modes hold at 0.97 was reading 0.70, and the new block says 0.97',
    old.turn_overlap < 0.75 && one.requested.overlap > 0.95,
    `${old.turn_overlap} -> ${one.requested.overlap}`);
  check('counter-rotating does less drift than one-sided, and the overlap barely depends on how the turn is shared',
    h.requested.rigid_share < one.requested.rigid_share
      && Math.abs(h.requested.overlap - one.requested.overlap) < 0.05,
    `${h.requested.rigid_share} vs ${one.requested.rigid_share}; ${h.requested.overlap} vs ${one.requested.overlap}`);

  // Unconverged modes are said to be, rather than read as if they were not.
  const rough = ask({ iterations: 8 });
  check('modes that have not converged make the block say NOT READ YET, and how to fix it',
    rough.hinge.converged === false && /^NOT READ YET/.test(rough.hinge.reads_as)
      && /iterations. 140/.test(rough.hinge.reads_as) && rough.hinge.modes.every((m) => m.converged === false),
    rough.hinge.reads_as.slice(0, 100));
  check('and converged ones do not say it', h.converged === true && !/NOT READ YET/.test(h.reads_as));

  // Refusals, in words.
  check('a hinge that is not an object is refused', /`hinge` is an object/.test(refused('resi 1-64')));
  for (const key of ['fixed', 'moving', 'pivot']) {
    const partial = { ...hinge };
    delete partial[key];
    check(`a hinge with no ${key} is refused, saying what a hinge is`,
      new RegExp(`\`hinge.${key}\` is missing`).test(refused(partial)) && /three selections/.test(refused(partial)));
  }
  check('a misspelt key is refused rather than ignored, naming what it takes',
    /no `fixed_lobe`/.test(refused({ ...hinge, fixed_lobe: 'resi 1-9' })) && /takes `fixed`/.test(refused({ ...hinge, fixed_lobe: 'x' })));
  check('lobes that overlap are refused with how many residues are shared and where the joint goes',
    /share 4 residues/.test(refused({ ...hinge, moving: 'resi 61-100' })) && /`pivot`/.test(refused({ ...hinge, moving: 'resi 61-100' })),
    refused({ ...hinge, moving: 'resi 61-100' }).slice(0, 110));
  check('a lobe of a few residues is refused: its own motion cannot be told from a point\'s',
    /at least 4/.test(refused({ ...hinge, fixed: 'resi 1-3' })), refused({ ...hinge, fixed: 'resi 1-3' }).slice(0, 100));
  check('a selection with nothing in the network is refused, naming it',
    /hinge\.pivot/.test(refused({ ...hinge, pivot: 'resi 400-410' })), refused({ ...hinge, pivot: 'resi 400-410' }).slice(0, 100));
  for (const bad of [-0.1, 1.5, 'half']) {
    check(`a share of ${JSON.stringify(bad)} is refused`, /from 0 to 1/.test(refused({ ...hinge, share: bad })));
  }
  for (const bad of [[0, 0, 0], [1, 2], 'z', {}]) {
    check(`an axis of ${JSON.stringify(bad)} is refused`, /`hinge.axis` is a direction/.test(refused({ ...hinge, axis: bad })));
  }
  check('the hinge can sit inside one lobe\'s own residues, as the interface of a domain pair does',
    ask({}, { fixed: 'resi 1-64', moving: 'resi 93-156', pivot: 'resi 60-70' }).hinge.pivot.nodes === 11);

  // A real two-lobe protein, and two splits that are not hinges. Calmodulin's lobes
  // (1-75, 82-146) are joined by a central helix and are the textbook case; the
  // other two are the same tool asked about a compact domain and about an
  // arbitrary split inside one lobe, where there is no hinge to find.
  const cam = readFileSync(join(root, 'tools/fixtures/calmodulin-1cll.pdb'), 'utf8');
  const camAsk = (h2, more = {}) => ACTIONS.modes({ structure: { text: cam, name: 'calmodulin-1cll.pdb' },
    modes: 6, iterations: 140, hinge: h2, ...more }).hinge;
  const lobesOfCam = { fixed: 'resi 1-75', moving: 'resi 82-146', pivot: 'resi 76-81' };
  const real = camAsk(lobesOfCam);
  check('calmodulin\'s three lowest modes are lobe rotations: rigid lobes, about the central helix',
    real.converged && real.modes.slice(0, 3).every((m) => m.fixed.deforms < 0.01 && m.moving.deforms < 0.01
      && m.turn.pivot_offset < 3 && Math.abs(m.turn.pitch) < 1),
    JSON.stringify(real.modes.slice(0, 3).map((m) => [m.fixed.deforms, m.moving.deforms, m.turn.pivot_offset])));
  check('one of them is a twist and two are bends, by their angle to the line between the lobes',
    real.modes.slice(0, 3).map((m) => m.turn.kind).sort().join() === 'bend,bend,twist',
    real.modes.slice(0, 3).map((m) => m.turn.kind).join());
  check('the fitted axis is a bend, held by one mode at 0.99, and that singles the axis out',
    real.axis.kind === 'bend' && real.requested.best_mode_overlap > 0.95
      && real.requested.best_mode_overlap - real.requested.typical_axis.best_mode_overlap > 0.1
      && /singles this axis out/.test(real.reads_as), real.reads_as.slice(0, 120));
  check('the total over six modes is near 1 for an axis that is made up, which is why it is not the number to read',
    camAsk(lobesOfCam).requested.typical_axis.overlap > 0.95
      && camAsk({ ...lobesOfCam, axis: [1, 0, 0] }).requested.overlap > 0.95,
    String(camAsk({ ...lobesOfCam, axis: [1, 0, 0] }).requested.overlap));
  const madeUp = camAsk({ ...lobesOfCam, axis: [1, 0, 0] });
  check('and a made-up axis is not singled out by its best mode, and the sentence says so',
    madeUp.requested.best_mode_overlap < real.requested.typical_axis.best_mode_overlap
      && /does not single this axis out/.test(madeUp.reads_as), madeUp.reads_as.slice(0, 160));
  const inside = camAsk({ fixed: 'resi 5-35', moving: 'resi 41-70', pivot: 'resi 36-40' });
  check('an arbitrary split inside one lobe is no hinge: no single mode is the turn, and its axes miss the pivot',
    inside.requested.best_mode_overlap < 0.5 && /^no single mode is this turn/.test(inside.reads_as)
      && inside.modes.filter((m) => m.turn).every((m) => m.turn.pivot_offset > 5 || m.overlap < 0.5),
    `${inside.requested.best_mode_overlap}: ${inside.reads_as.slice(0, 60)}`);
  const ubq = readFileSync(join(root, 'tools/fixtures/1ubq.pdb'), 'utf8');
  const compact = ACTIONS.modes({ structure: { text: ubq, name: '1ubq.pdb' }, modes: 6, iterations: 140,
    hinge: { fixed: 'resi 1-33', moving: 'resi 38-72', pivot: 'resi 34-37' } }).hinge;
  check('and neither is one compact domain cut in two',
    compact.requested.best_mode_overlap < 0.5 && /^no single mode is this turn/.test(compact.reads_as),
    String(compact.requested.best_mode_overlap));
  const fewer = camAsk(lobesOfCam, { iterations: 0, modes: 6 });
  check('at the default step count calmodulin does not converge, and the block refuses to read it',
    fewer.converged === false && /^NOT READ YET/.test(fewer.reads_as), fewer.reads_as.slice(0, 80));
}

// Are two parts of one structure separate lobes? `lobes` is that test, and it was
// reachable only through compare_states with a second state. A design has to be
// askable before one exists: `measure_structure` with `split` is the same test on
// one backbone.
section('two lobes, asked of one structure');
{
  const blob = (z0) => {
    const out = [];
    for (let i = 0; i < 4; i++) for (let j = 0; j < 4; j++) for (let l = 0; l < 4; l++) {
      out.push([i * 4 - 6, j * 4 - 6, z0 + l * 4]);
    }
    return out;
  };
  const write = (points, extra = []) => `${[...points.map((p, n) => `ATOM  ${String(n + 1).padStart(5)}  CA  ALA A${String(n + 1).padStart(4)}    `
    + `${p[0].toFixed(3).padStart(8)}${p[1].toFixed(3).padStart(8)}${p[2].toFixed(3).padStart(8)}`
    + '  1.00  0.00           C  '), ...extra].join('\n')}\nEND\n`;
  const linker = Array.from({ length: 6 }, (_, i) => [0, 0, -34 + i * 5]);
  const two = write([...blob(-50), ...linker, ...blob(0)]);
  const bundle = write(blob(0));
  const ask = (text, more) => ACTIONS.measure({ structure: { text, name: 'x.pdb' }, ...more });
  const refused = (text, more) => { try { ask(text, more); return ''; } catch (e) { return e.message; } };

  const apart = ask(two, { split: 'resi 1-64' }).architecture;
  check('two compact lobes with a gap between them are two lobes',
    apart.separate === true && apart.separation > apart.must_exceed,
    `${apart.separation} A apart against ${apart.must_exceed}`);
  check('and it says what each side was, and how many residues',
    apart.split === 'resi 1-64' && apart.held_residues === 64 && apart.other_residues === 70
      && apart.against === 'everything else that is polymer', JSON.stringify(apart).slice(0, 120));
  const cut = ask(bundle, { split: 'resi 1-32' }).architecture;
  check('one bundle with a line drawn through it is one body, and says so',
    cut.separate === false && /one body/.test(cut.reads_as) && /inside each other/.test(cut.reads_as),
    `${cut.separation} A apart against ${cut.must_exceed}`);

  // The linker belongs to neither lobe when both are named.
  const named = ask(two, { split: 'resi 1-64', against: 'resi 71-134' }).architecture;
  check('naming the second lobe leaves the linker out of both',
    named.other_residues === 64 && named.against === 'resi 71-134' && named.separate === true
      && Math.abs(named.separation - 50) < 0.5 && named.moving_radius < apart.moving_radius,
    `${named.separation} A, other lobe radius ${named.moving_radius} against ${apart.moving_radius}`);

  // The same numbers compare_states gives, for the same split: this is that
  // test, not another one that happens to be called the same.
  const states = ACTIONS.compare_states({
    closed: { text: bundle, name: 'a.pdb' }, open: { text: bundle, name: 'a.pdb' },
    hold_still: 'resi 1-32' }).architecture;
  check('and they are the numbers compare_states gives the same split, field for field',
    states.separation === cut.separation && states.held_radius === cut.held_radius
      && states.moving_radius === cut.moving_radius && states.separate === cut.separate,
    `${JSON.stringify(states)} vs ${cut.separation} ${cut.held_radius} ${cut.moving_radius}`);

  // A ligand does not move a centre.
  const ligand = 'HETATM 9001 CA    CA A 900     100.000 100.000 100.000  1.00  0.00          CA';
  const withLigand = ask(write([...blob(-50), ...linker, ...blob(0)], [ligand]),
    { split: 'resi 1-64' }).architecture;
  check('a ligand across the box is not counted in either lobe',
    withLigand.separation === apart.separation && withLigand.other_residues === 70,
    `${withLigand.separation} against ${apart.separation}`);

  // Chains are parts, as they are everywhere else.
  const chained = `${write(blob(-50)).replace(/END\n$/, '')}${write(blob(0)).replace(/ ALA A/g, ' ALA B')
    .replace(/^ATOM  (\d{5})/gm, (m, n) => `ATOM  ${String(Number(n) + 64).padStart(5)}`)}`;
  const byChain = ask(chained, { split: 'A' }).architecture;
  check('a chain is a lobe, read as chains', byChain.read_as === 'chains' && byChain.separate === true
    && byChain.held_residues === 64 && byChain.other_residues === 64,
    JSON.stringify(byChain).slice(0, 140));

  check('against without split is refused', /needs `split`/.test(refused(two, { against: 'resi 1-5' })));
  check('the same residues in both lobes are refused', /share 5 residues/.test(
    refused(two, { split: 'resi 1-10', against: 'resi 6-20' })));
  check('a split that is the whole polymer has nothing to be separate from', /nothing\s+left/.test(
    refused(two, { split: 'resi 1-134' })));
  check('a split that is only a ligand is not a lobe', /no protein or nucleic acid/.test(
    refused(write(blob(0), [ligand]), { split: 'resi 900' })));
  check('and no split means no architecture, and the rest of the reply as it was',
    ask(two, {}).architecture === undefined && ask(two, {}).geometry.radius_of_gyration > 0);
}

// --- flagellar motor-hook complex: the large-assembly stress test -----------
section('7cgo.cif  (Salmonella flagellar motor-hook complex, stress test)');
const big = load('data/cache/7cgo.cif');
if (big) {
  check('parsed under 12 s', big.parseMs < 12000, `${big.atomCount} atoms in ${(big.parseMs / 1000).toFixed(2)} s`);
  check('many chains', big.chainCount > 10, `${big.chainCount} chains, ${big.residueCount} residues`);
  const kinds = {};
  for (const c of big.chains) kinds[KIND_NAMES[c.kind]] = (kinds[KIND_NAMES[c.kind]] || 0) + 1;
  check('chains classified', Object.keys(kinds).length >= 1, JSON.stringify(kinds));
  const t0 = performance.now();
  assignSecondaryStructure(big, { force: true });
  const ssMs = performance.now() - t0;
  const helix = big.residues.filter((r) => r.ss === SS.HELIX).length;
  const sheet = big.residues.filter((r) => r.ss === SS.SHEET).length;
  check('secondary structure under 8 s', ssMs < 8000, `${(ssMs / 1000).toFixed(2)} s, ${helix} helix / ${sheet} sheet`);
  const t1 = performance.now();
  const bonds = getBonds(big);
  check('bond perception under 12 s', performance.now() - t1 < 12000,
    `${bonds.count} bonds in ${((performance.now() - t1) / 1000).toFixed(2)} s`);

  // 219 chains, but only a handful of distinct proteins.
  check('mmCIF entities are named', big.entities.length > 1 && big.entities.every((e) => e.name),
    `${big.entities.length} components`);
  const hook = big.entities.find((e) => /FlgE/.test(e.name));
  const rod = big.entities.find((e) => /FlgG/.test(e.name));
  check('hook protein FlgE found', !!hook && hook.chains.length === 33,
    hook && `${hook.name} × ${hook.chains.length}`);
  check('rod protein FlgG found', !!rod && rod.chains.length === 24,
    rod && `${rod.name} × ${rod.chains.length}`);
  const copies = big.entities.reduce((sum, e) => sum + e.chains.length, 0);
  check('components cover every chain', copies === big.chainCount, `${copies} of ${big.chainCount}`);
}

/* ------------------------------------------------------------- CCP4 maps */

section('a backbone trace, which is all some models have');
{
  // Plenty of cryo-EM and hybrid models are deposited as CA and nothing else
  // -- 3EZK is one. There is no peptide bond to measure, so without a CA-CA
  // fallback every residue is its own segment: the cartoon finds no run of two
  // to sweep along and draws nothing at all, and the structure loads to an
  // empty screen with no error to go on. The nucleic path has always had this
  // fallback; protein did not.
  const lines = [];
  for (let i = 0; i < 12; i++) {
    // 3.8 A apart along x, which is what a trans peptide gives.
    const x = (i * 3.8).toFixed(3).padStart(8);
    lines.push(`ATOM  ${String(i + 1).padStart(5)}  CA  ALA A${String(i + 1).padStart(4)}    ${x}   0.000   0.000  1.00  0.00           C`);
  }
  // A real break: the next residue is nowhere near the one before it.
  lines.push(`ATOM     13  CA  ALA A  40     900.000   0.000   0.000  1.00  0.00           C`);
  const trace = parseStructure(lines.join('\n') + '\nEND\n', 'trace.pdb');

  check('a CA-only file parses as protein',
        trace.residues.length === 13 && trace.residues.every((r) => r.kind === Kind.PROTEIN),
        `${trace.residues.length} residues`);
  const linked = trace.residues.filter((r) => r.linkNext).length;
  check('consecutive alpha carbons count as a continuous chain', linked === 11,
        `${linked} of 12 possible links`);
  check('and a real break is still a break', !trace.residues[11].linkNext,
        'residue 12 does not link to the one 900 A away');

  let best = 0, run = 1;
  for (let i = 0; i < trace.residues.length - 1; i++) {
    if (trace.residues[i].linkNext) run++; else { best = Math.max(best, run); run = 1; }
  }
  check('which gives the cartoon a run to sweep along', Math.max(best, run) >= 2,
        `longest run ${Math.max(best, run)}`);
}

section('Density maps');

/**
 * A CCP4 file built to order.
 *
 * `order` is MAPC/MAPR/MAPS: which crystal axis the fast, medium and slow
 * stored axis is. Writing the data out in that order and asking the reader to
 * put it back is the only way to be sure the permutation is handled, and it has
 * to be, because EMD-25575 -- the D8-C4 rotor this was built for -- is stored
 * (3, 2, 1) and a map read as though it were (1, 2, 3) comes out transposed
 * about its diagonal, which on a symmetric particle looks almost right.
 */
function makeCCP4({ order = [1, 2, 3], size = [4, 5, 6], mode = 2, little = true,
                    value = (x, y, z) => x * 100 + y * 10 + z, cell = null,
                    origin = [0, 0, 0], starts = [0, 0, 0], magic = true } = {}) {
  // 4 for a mode this writer does not know, so a file carrying an unsupported
  // mode still gets a well-formed header for the reader to reject it on.
  const bytesPer = { 0: 1, 1: 2, 2: 4, 6: 2 }[mode] ?? 4;
  const stored = [size[order[0] - 1], size[order[1] - 1], size[order[2] - 1]];
  const [nc, nr, ns] = stored;
  const cellA = cell || [size[0] * 1, size[1] * 2, size[2] * 3];
  const buffer = new ArrayBuffer(1024 + nc * nr * ns * bytesPer);
  const view = new DataView(buffer);
  view.setInt32(0, nc, little); view.setInt32(4, nr, little); view.setInt32(8, ns, little);
  view.setInt32(12, mode, little);
  view.setInt32(16, starts[0], little); view.setInt32(20, starts[1], little);
  view.setInt32(24, starts[2], little);
  view.setInt32(28, size[0], little); view.setInt32(32, size[1], little);
  view.setInt32(36, size[2], little);
  view.setFloat32(40, cellA[0], little); view.setFloat32(44, cellA[1], little);
  view.setFloat32(48, cellA[2], little);
  view.setInt32(64, order[0], little); view.setInt32(68, order[1], little);
  view.setInt32(72, order[2], little);
  view.setFloat32(196, origin[0], little); view.setFloat32(200, origin[1], little);
  view.setFloat32(204, origin[2], little);
  if (magic) {
    new Uint8Array(buffer, 208, 4).set([0x4d, 0x41, 0x50, 0x20]);  // 'MAP '
    view.setUint8(212, little ? 0x44 : 0x11);
  }
  let at = 1024;
  const index = [0, 0, 0];
  for (let s = 0; s < ns; s++) {
    for (let r = 0; r < nr; r++) {
      for (let c = 0; c < nc; c++) {
        index[order[0] - 1] = c; index[order[1] - 1] = r; index[order[2] - 1] = s;
        const v = value(index[0], index[1], index[2]);
        if (mode === 2) view.setFloat32(at, v, little);
        else if (mode === 1) view.setInt16(at, v, little);
        else if (mode === 6) view.setUint16(at, v, little);
        else view.setInt8(at, v);
        at += bytesPer;
      }
    }
  }
  return buffer;
}

function worstVoxel(map, want) {
  let worst = 0;
  let where = '';
  for (let z = 0; z < map.nz; z++) {
    for (let y = 0; y < map.ny; y++) {
      for (let x = 0; x < map.nx; x++) {
        const got = map.field[z * map.nx * map.ny + y * map.nx + x];
        const diff = Math.abs(got - want(x, y, z));
        if (diff > worst) { worst = diff; where = `(${x},${y},${z}) ${got} vs ${want(x, y, z)}`; }
      }
    }
  }
  return { worst, where };
}

{
  const unique = (x, y, z) => x * 100 + y * 10 + z;
  let wrong = 0;
  for (const order of [[1, 2, 3], [3, 2, 1], [2, 1, 3], [3, 1, 2], [1, 3, 2], [2, 3, 1]]) {
    const map = parseCCP4(makeCCP4({ order, value: unique }));
    const { worst } = worstVoxel(map, unique);
    const dims = `${map.nx}x${map.ny}x${map.nz}`;
    if (worst > 1e-6 || dims !== '4x5x6') wrong++;
  }
  check('all six MAPC/MAPR/MAPS orders put every voxel back where it belongs',
    wrong === 0, `${6 - wrong} of 6`);

  const transposed = parseCCP4(makeCCP4({ order: [3, 2, 1], value: unique }));
  check('a (3,2,1) map is not silently read as (1,2,3)',
    transposed.field[1] === unique(1, 0, 0), `got ${transposed.field[1]}, want 100`);
  check('and its voxel sizes follow the crystal axes, not the stored ones',
    Math.abs(transposed.voxel[0] - 1) < 1e-6 && Math.abs(transposed.voxel[1] - 2) < 1e-6
    && Math.abs(transposed.voxel[2] - 3) < 1e-6, transposed.voxel.join(', '));
}

{
  // Fed in awkward pieces: a header split in two, rows split across chunks.
  const buffer = makeCCP4({ order: [3, 2, 1], size: [7, 5, 6] });
  const bytes = new Uint8Array(buffer);
  const whole = parseCCP4(buffer);
  let worstStreamed = 0;
  for (const chunk of [1, 3, 17, 1000, 1024, 1023]) {
    const reader = new Ccp4Reader();
    for (let at = 0; at < bytes.length; at += chunk) {
      reader.push(bytes.subarray(at, Math.min(at + chunk, bytes.length)));
    }
    const streamed = reader.finish();
    for (let i = 0; i < whole.field.length; i++) {
      worstStreamed = Math.max(worstStreamed, Math.abs(streamed.field[i] - whole.field[i]));
    }
  }
  check('reading in chunks gives the same map as reading it whole',
    worstStreamed === 0, `worst difference ${worstStreamed}`);
}

{
  // Downsampling: a budget smaller than the map forces a stride, and a block
  // average has to preserve the mean exactly or every contour level shifts.
  const value = (x, y, z) => x + y + z;
  const big = parseCCP4(makeCCP4({ size: [8, 8, 8], value }));
  const small = parseCCP4(makeCCP4({ size: [8, 8, 8], value }), { budget: 100 });
  check('a map under the budget is kept at full resolution',
    big.stride === 1 && big.nx === 8, `stride ${big.stride}`);
  check('one over it is reduced by a whole-number stride',
    small.stride === 2 && small.nx === 4 && small.nz === 4,
    `stride ${small.stride}, ${small.nx}x${small.ny}x${small.nz}`);
  check('reducing preserves the mean, so contour levels do not move',
    Math.abs(small.mean - big.mean) < 1e-4, `${small.mean} vs ${big.mean}`);
  check('and the voxel grows with the stride, so the map keeps its size in space',
    Math.abs(small.voxel[0] - 2 * big.voxel[0]) < 1e-6,
    `${small.voxel[0]} vs ${big.voxel[0]}`);
  check('block averaging pulls the extremes in rather than pushing them out',
    small.min >= big.min - 1e-6 && small.max <= big.max + 1e-6,
    `[${small.min}, ${small.max}] inside [${big.min}, ${big.max}]`);
}

{
  const constant = () => 7;
  for (const [mode, label] of [[0, 'int8'], [1, 'int16'], [2, 'float32'], [6, 'uint16']]) {
    const map = parseCCP4(makeCCP4({ mode, value: constant }));
    check(`mode ${mode} (${label}) reads`, Math.abs(map.field[0] - 7) < 1e-6, `${map.field[0]}`);
  }
  const big = parseCCP4(makeCCP4({ little: false, value: (x, y, z) => x * 100 + y * 10 + z }));
  check('a big-endian map reads the same as a little-endian one',
    worstVoxel(big, (x, y, z) => x * 100 + y * 10 + z).worst < 1e-6);
  const headerless = parseCCP4(makeCCP4({ magic: false }));
  check('a file with no "MAP " marker is accepted if its dimensions read sensibly',
    headerless.nx === 4 && headerless.ny === 5 && headerless.nz === 6);
}

{
  // Where the map sits in space. Two places the origin can live, and a map put
  // at the wrong corner lines up with nothing.
  const fromField = parseCCP4(makeCCP4({ origin: [10, 20, 30] }));
  check('an ORIGIN record places the map', fromField.origin[0] === 10 && fromField.origin[2] === 30,
    fromField.origin.join(', '));
  const fromStart = parseCCP4(makeCCP4({ starts: [2, 3, 4] }));
  check('and NxSTART does when ORIGIN is zero, scaled by the voxel',
    Math.abs(fromStart.origin[0] - 2 * 1) < 1e-6 && Math.abs(fromStart.origin[1] - 3 * 2) < 1e-6
    && Math.abs(fromStart.origin[2] - 4 * 3) < 1e-6, fromStart.origin.join(', '));
}

{
  const truncated = new Uint8Array(makeCCP4()).subarray(0, 1024 + 40);
  const reader = new Ccp4Reader();
  reader.push(truncated);
  const partial = reader.finish();
  check('a map that was cut short says so rather than contouring a hole quietly',
    partial.complete === false && partial.rowsRead < partial.rowsExpected,
    `${partial.rowsRead} of ${partial.rowsExpected} rows`);

  let refused = null;
  try { parseCCP4(new ArrayBuffer(64)); } catch (error) { refused = error; }
  check('a file too short to hold a header is refused', refused instanceof Ccp4Error,
    refused && refused.message.slice(0, 48));

  let badMode = null;
  try { parseCCP4(makeCCP4({ mode: 4 })); } catch (error) { badMode = error; }
  check('an unsupported mode is named rather than read as rubbish',
    badMode instanceof Ccp4Error && /complex/.test(badMode.message), badMode && badMode.message.slice(0, 54));
}

{
  const map = new DensityMap(parseCCP4(makeCCP4({ size: [6, 6, 6], value: (x, y, z) => x + y + z })), 'EMD-1');
  check('sigma and level convert back and forth',
    Math.abs(map.sigmaForLevel(map.levelForSigma(2.5)) - 2.5) < 1e-6);
  check('with no recommended level it falls back to a few sigma',
    Math.abs(map.defaultLevel() - map.levelForSigma(3)) < 1e-9);
  map.recommended = 4.25;
  check("and uses EMDB's level when the entry carried one", map.defaultLevel() === 4.25);
  check('occupancy falls as the level rises',
    map.occupancy(map.min) === 1 && map.occupancy(map.max + 1) === 0);
  check('the box it covers is the grid times the voxel',
    Math.abs(map.bounds().max[0] - 5 * map.voxel[0]) < 1e-6, map.bounds().max.join(', '));
}

/* ------------------------------------------------------------------- EMDB */

{
  const yes = ['EMD-25575', 'emd-25575', 'emd_25575', 'EMD25575', '25575', 'emd 25575'];
  const no = ['4HHB', '9N49', '1BNA', '1CRN', '', 'EMD-', 'abcd', '2575'];
  check('EMDB ids are recognised however they are typed',
    yes.every((t) => emdbId(t) === 'EMD-25575'),
    yes.map((t) => `${t}->${emdbId(t)}`).find((s) => !s.endsWith('EMD-25575')) || 'all');
  // The one that matters: a four-character token is a PDB id, and quietly
  // fetching a density map for it would be worse than asking.
  check('and a PDB id is never mistaken for one', no.every((t) => emdbId(t) === null),
    no.find((t) => emdbId(t) !== null) || 'none');
  check('the number is pulled out for the URLs', emdbNumber('EMD-25575') === '25575'
    && mapUrl('emd_25575').endsWith('EMD-25575/map/emd_25575.map.gz'), mapUrl('25575'));

  const entry = readEbiEntry({
    admin: { title: 'D8-C4 computationally-designed Rotor' },
    map: { contour_list: { contour: [{ level: '2.0' }, { level: '1.35', primary: true }] } },
    crossreferences: { pdb_list: { pdb_reference: [{ pdb_id: '7t02' }] } },
    structure_determination_list: {
      structure_determination: [{
        image_processing: [{ final_reconstruction: { resolution: { valueOf_: '5.9' } } }],
      }],
    },
  });
  check('the primary contour level is the one taken', entry.contour === 1.35, `${entry.contour}`);
  check('the title and any fitted model come with it',
    entry.title.startsWith('D8-C4') && entry.fitted[0] === '7t02');
  check('and the resolution, from wherever EBI nested it this time',
    entry.resolution === 5.9, `${entry.resolution}`);
  const empty = readEbiEntry({});
  check('an entry document with nothing useful in it is not an error',
    empty.contour === null && empty.title === '' && empty.fitted.length === 0);
}

/* ------------------------------------------------- the rotational landscape */

section('Rotational landscape');

// The geometric scan exists in two languages: here, because it runs in the
// browser on a static deployment, and in proteincad/landscape.py, because
// PyRosetta cannot run in a browser and the server backend needs the same
// scaffolding. Two implementations of one piece of arithmetic drift, so both
// suites compute the landscape of one committed structure and assert one
// committed curve.
{
  const fixturePath = join(root, 'tools/fixtures/landscape-d8c4.json');
  const pdbPath = join(root, 'tools/fixtures/landscape-d8c4.pdb');
  if (!existsSync(fixturePath) || !existsSync(pdbPath)) {
    skipped.push('tools/fixtures/landscape-d8c4');
  } else {
    const fixture = JSON.parse(readFileSync(fixturePath, 'utf8'));
    const structure = parseStructure(readFileSync(pdbPath, 'utf8'), 'landscape-d8c4.pdb');
    const { rotor, axle } = splitComponents(structure, fixture.rotor, fixture.axle);
    const axis = detectAxis(rotor, axle);

    check('the rotor and axle come out of the structure whole',
      rotor.count === 40 && axle.count === 160, `${rotor.count} and ${axle.count} atoms`);
    check('a D8 axle does not drag the measured axis off z',
      Math.abs(Math.abs(axis.direction[2]) - 1) < 1e-4,
      axis.direction.map((v) => v.toFixed(5)).join(', '));
    check('the folds agree with the Python',
      axis.rotorFold === fixture.axis.rotor_fold && axis.axleFold === fixture.axis.axle_fold,
      `C${axis.rotorFold} on C${axis.axleFold}`);
    const expected = expectedPeriod(axis.rotorFold, axis.axleFold);
    check('and so does the period symmetry forces',
      expected === fixture.axis.expected_period, `${expected}`);

    const points = scan(rotor, axle, axis, angleList(fixture.step));
    const byAngle = new Map(fixture.points.map((p) => [p.angle, p]));

    // Not bit-identical, and it cannot be: this side reads coordinates out of
    // a Float32Array -- the viewer stores them that way on purpose -- while the
    // Python parses the same file to full precision. Buried area is a count of
    // sample points that fall outside an occluder, so a coordinate a ten
    // millionth of an Angstrom out can flip one of them. The bar is that the
    // difference stays far below anything the curve is read for.
    let worstScore = 0;
    let worstBsa = 0;
    let clashDiffs = 0;
    for (const point of points) {
      const want = byAngle.get(point.angle);
      if (!want) { worstScore = Infinity; break; }
      worstScore = Math.max(worstScore, Math.abs(point.score - want.score));
      worstBsa = Math.max(worstBsa, Math.abs(point.bsa - want.bsa));
      if (point.clashes !== want.clashes) clashDiffs++;
    }
    const range = fixture.descriptors.range;
    check('every angle scores what the Python scored',
      worstScore < 0.01 * range,
      `worst ${worstScore.toExponential(2)} on a range of ${range}`);
    check('and buries the same area',
      worstBsa < 2.0, `worst ${worstBsa.toFixed(2)} square Angstroms`);
    check('and counts the same clashes', clashDiffs === 0, `${clashDiffs} angles differ`);

    const said = descriptors(points, expected);
    const differing = Object.keys(fixture.descriptors).filter((key) => {
      const a = fixture.descriptors[key];
      const b = said[key];
      if (typeof a === 'number' && typeof b === 'number') return Math.abs(a - b) > 1e-3;
      return JSON.stringify(a) !== JSON.stringify(b);
    });
    check('and the curve is described the same way',
      differing.length === 0,
      differing.map((k) => `${k}: ${JSON.stringify(said[k])} vs ${JSON.stringify(fixture.descriptors[k])}`).join('; ') || 'all match');
    check('with the period symmetry forces, and known to be checkable',
      said.period === 45 && said.period_resolvable && said.period_matches_symmetry,
      `${said.period} degrees`);
  }
}

{
  // The period is the smallest turn that leaves the landscape looking the same,
  // measured by shifting. Reading it off the strongest frequency is wrong twice
  // over: a double-dipped well puts more power on the second harmonic, and a
  // sharp curve's harmonics alias back down below the Nyquist limit.
  const curve = (step, fn) => {
    const out = [];
    for (let i = 0; i < 360 / step; i++) {
      out.push({ angle: i * step, rise: 0, clashes: 0, score: fn(i * step) });
    }
    return out;
  };
  const sharp = (a) => Math.cos((a * 8 * Math.PI) / 180) + 0.4 * Math.cos((a * 16 * Math.PI) / 180);

  const fine = descriptors(curve(5, sharp), 45);
  check('a 45 degree period is found at 5 degree steps',
    fine.period === 45 && fine.period_matches_symmetry, `${fine.period}`);
  // The second harmonic is stronger than the fundamental here, which is what
  // breaks reading the period off the transform.
  const doubled = descriptors(curve(5, (a) => Math.cos((a * 16 * Math.PI) / 180)
    + 0.3 * Math.cos((a * 8 * Math.PI) / 180)), 45);
  check('a well with two dips in it does not halve the reported period',
    doubled.period === 45, `${doubled.period}, dominant order ${doubled.dominant_order}`);

  // 45 is not a whole number of 10s, so no shift ever compares like with like.
  const offGrid = descriptors(curve(10, sharp), 45);
  check('a period the sampling cannot land on is reported as unchecked, not failed',
    offGrid.period_resolvable === false && offGrid.period_matches_symmetry === false
    && /not a whole number/.test(offGrid.period_note), offGrid.period_note.slice(0, 56));
  const coarse = descriptors(curve(30, sharp), 45);
  check('and so is one the sampling is too coarse to resolve',
    coarse.period_resolvable === false && /cannot resolve|not a whole number/.test(coarse.period_note),
    coarse.period_note.slice(0, 56));

  const flat = descriptors(curve(10, () => 1), 0);
  check('a flat landscape claims no period at all', flat.period === 360, `${flat.period}`);
}

{
  // Most of the PDB has no symmetry to measure an axis from, and turning a
  // complex about an arbitrary one swings it off its own interface within a few
  // degrees. The line through both centres is the rotation that keeps them in
  // contact, and is what `Measured` has to fall back to.
  const pdb = readFileSync(join(root, 'tools/fixtures/landscape-d8c4.pdb'), 'utf8');
  const fixture = JSON.parse(readFileSync(join(root, 'tools/fixtures/landscape-d8c4.json'), 'utf8'));
  const structure = parseStructure(pdb, 'landscape-d8c4.pdb');
  const { rotor, axle } = splitComponents(structure, fixture.rotor, fixture.axle);

  // This one is coaxial, so the two centres coincide and that axis is undefined.
  check('two parts sharing a centre have no line between them to turn about',
    centresAxis(rotor, axle) === null, 'ring on an axle');
  const measured = detectAxis(rotor, axle);
  check('and a symmetric pair reports its axis as measured',
    measured.measured === true, measured.source);

  for (const mode of AXIS_MODES.map((m) => m.id)) {
    const chosen = axisForMode(mode, rotor, axle);
    if (mode === 'auto') {
      check('auto asks for no override', chosen === null);
      continue;
    }
    if (mode === 'centres') continue;  // undefined here, checked above
    const axis = detectAxis(rotor, axle, chosen);
    check(`the ${mode} axis can be asked for explicitly`,
      Math.abs(Math.hypot(...axis.direction) - 1) < 1e-9 && axis.measured === false,
      axis.source);
  }

  // A chosen axis must not carry a symmetry prediction: the two orientations
  // symmetry calls the same are not the same orientation about another axis.
  const offAxis = detectAxis(rotor, axle, axisForMode('x', rotor, axle));
  check('a chosen axis is never reported as measured', offAxis.measured === false);
  check('and the folds are still read, for the readout',
    offAxis.rotorFold === 4 && offAxis.axleFold === 8,
    `C${offAxis.rotorFold} on C${offAxis.axleFold}`);
}

{
  // Two parts that are genuinely offset: the centres axis is defined, points
  // from one to the other, and is what detectAxis falls back to.
  const pdb = [
    'ATOM      1  CA  ALA A   1      -8.000   0.000   0.000  1.00  0.00           C',
    'ATOM      2  CA  ALA A   2      -8.000   3.000   1.000  1.00  0.00           C',
    'ATOM      3  CA  ALA A   3      -6.000   1.000  -2.000  1.00  0.00           C',
    'ATOM      4  CA  ALA A   4      -7.000  -2.000   2.000  1.00  0.00           C',
    'TER',
    'ATOM      5  CA  ALA B   1       0.000   0.000   0.000  1.00  0.00           C',
    'ATOM      6  CA  ALA B   2       0.000   3.000  -1.000  1.00  0.00           C',
    'ATOM      7  CA  ALA B   3       2.000   1.000   2.000  1.00  0.00           C',
    'ATOM      8  CA  ALA B   4       1.000  -2.000  -2.000  1.00  0.00           C',
    'TER', 'END',
  ].join('\n');
  const structure = parseStructure(pdb, 'pair.pdb');
  const { rotor, axle } = splitComponents(structure, ['B'], ['A']);
  const found = centresAxis(rotor, axle);
  check('two offset parts do define a line between their centres', found !== null);
  // The two centroids are 8 Angstroms apart along x and half an Angstrom along
  // z, so the line between them is nearly but not exactly +x -- which is the
  // point: it follows the structure rather than snapping to an axis.
  check('and it points from the axle to the rotor',
    found && found.direction[0] > 0.99 && Math.abs(Math.hypot(...found.direction) - 1) < 1e-9,
    found && found.direction.map((v) => v.toFixed(3)).join(', '));
  const axis = detectAxis(rotor, axle);
  check('which is what a pair with no symmetry is scanned about',
    axis.measured === false && /joining the two centres/.test(axis.source), axis.source);
  check('and no period is predicted for it',
    expectedPeriod(axis.rotorFold, axis.axleFold) === 0 || axis.measured === false);
}

{
  // The rise control, which makes the landscape two-dimensional.
  check('no rise asked for is a single height', riseList(null).length === 1);
  check('a rise of two Angstroms either way at one-Angstrom steps is five heights',
    JSON.stringify(riseList({ min: -2, max: 2, step: 1 })) === JSON.stringify([-2, -1, 0, 1, 2]));
  let refused = null;
  try { riseList({ min: -50, max: 50, step: 0.5 }); } catch (error) { refused = error; }
  check('and a grid that would take all day is refused up front',
    refused !== null && /too many/.test(refused.message), refused && refused.message);

  const pdb = readFileSync(join(root, 'tools/fixtures/landscape-d8c4.pdb'), 'utf8');
  const fixture = JSON.parse(readFileSync(join(root, 'tools/fixtures/landscape-d8c4.json'), 'utf8'));
  const structure = parseStructure(pdb, 'landscape-d8c4.pdb');
  const { rotor, axle } = splitComponents(structure, fixture.rotor, fixture.axle);
  const axis = detectAxis(rotor, axle);
  const angles = angleList(fixture.step);
  const twoD = scan(rotor, axle, axis, angles, riseList({ min: -1, max: 1, step: 1 }));
  check('a two-dimensional scan visits every angle at every height',
    twoD.length === angles.length * 3, `${twoD.length} points`);
  check('and each point records the height it was scored at',
    new Set(twoD.map((p) => p.rise)).size === 3,
    [...new Set(twoD.map((p) => p.rise))].sort((a, b) => a - b).join(', '));
  const flat = scan(rotor, axle, axis, angles, [0]);
  const want = new Map(fixture.points.map((p) => [p.angle, p.score]));
  check('while a scan at zero rise is unchanged from the committed curve',
    flat.every((p) => Math.abs(p.score - want.get(p.angle)) < 1e-9));
}


// --- surface area ----------------------------------------------------------
section('solvent accessible surface area');
{
  // One carbon alone: the whole sphere at the probe-inflated radius. This is
  // the one case with a closed-form answer, so it is the one that says whether
  // the sampling and the radius are right rather than merely consistent.
  const lone = new SasaCalculator(
    Float32Array.from([0]), Float32Array.from([0]), Float32Array.from([0]),
    Uint8Array.from([6]));
  const area = lone.area(lone.allAtoms());
  const radius = 1.7 + 1.4;
  const exact = 4 * Math.PI * radius * radius;
  const close = (a, b) => Math.abs(a - b) <= 1e-6 * Math.max(1, Math.abs(b));
  check('a lone carbon has the area of its own sphere',
    close(area.total, exact), `${area.total.toFixed(3)} vs ${exact.toFixed(3)} A^2`);
  check('and carbon is counted as apolar', area.polar === 0 && area.apolar > 0);

  // Two carbons pushed into each other must lose area, and two far apart must
  // not. Nothing else in the module is checkable without a reference
  // implementation, but a burial that does not depend on distance would be.
  const pair = (gap) => new SasaCalculator(
    Float32Array.from([0, gap]), Float32Array.from([0, 0]), Float32Array.from([0, 0]),
    Uint8Array.from([6, 6]));
  const apart = pair(20);
  const touching = pair(2.5);
  check('two atoms far apart are each fully exposed',
    close(apart.area(apart.allAtoms()).total, 2 * exact));
  check('two overlapping atoms bury each other',
    touching.area(touching.allAtoms()).total < 2 * exact * 0.8,
    `${touching.area(touching.allAtoms()).total.toFixed(0)} of ${(2 * exact).toFixed(0)} A^2`);

  // Masking out an atom has to remove it as an occluder too, or "this piece is
  // unfolded" would still be casting a shadow on the piece that is folded.
  const mask = Uint8Array.from([1, 0]);
  check('a masked-out atom neither has area nor occludes',
    close(touching.area(mask).total, exact));
}

// --- the unfolding landscape ----------------------------------------------
section('local unfolding landscape');
{
  // Committed rather than pulled from the cache, because this is the check
  // that says the model works at all: ubiquitin's exchange pattern has been
  // known for decades, and a clean checkout silently skipping the one test
  // with an independent right answer would be the worst place to save 50 kB.
  const ubq = load('tools/fixtures/1ubq.pdb');
  if (!ubq) {
    skipped.push('tools/fixtures/1ubq.pdb');
  } else {
    assignSecondaryStructure(ubq);
    const domain = chooseDomain(ubq);
    check('the longest protein chain is chosen by default',
      domain.chains.length === 1 && domain.residues.length === 76,
      `chain ${domain.chains[0]}, ${domain.residues.length} residues`);

    const residues = domain.residues.map((i) => ubq.residues[i]);
    const units = foldingUnits(residues, { maxUnits: 14 });
    check('folding units tile the chain exactly once',
      units[0].first === 0 && units[units.length - 1].last === residues.length - 1
      && units.every((unit, i) => i === 0 || unit.first === units[i - 1].last + 1),
      `${units.length} units`);
    check('and none of them is longer than the cap',
      units.every((unit) => unit.last - unit.first + 1 <= 24));
    check('a unit is named after its secondary structure',
      /^(helix|strand|loop|turn|segment) \d+–\d+$/.test(unitLabel(residues, units[0])),
      unitLabel(residues, units[0]));
    check('fewer units are produced when fewer are asked for',
      foldingUnits(residues, { maxUnits: 6 }).length <= 6);

    // The contact model. Its coefficients are from the exchange literature and
    // its output is a free energy, so the band it lands in is a real check: a
    // measured dG_open runs from under 1 to about 10 kcal/mol, and a model
    // reporting 40 would be counting the wrong thing.
    const contact = new ContactModel().run(ubq, domain.residues);
    check('the contact model scores every residue', contact.points.length === 76);
    check('and lands in the measured dG_open band',
      contact.lowest > 0 && contact.highest > 4 && contact.highest < 15,
      `${contact.lowest.toFixed(1)} to ${contact.highest.toFixed(1)} kcal/mol`);
    check('prolines have no amide and so no measurement',
      contact.points.filter((p) => p.name === 'PRO').every((p) => p.score === null),
      `${contact.prolines} prolines`);

    // Ubiquitin is the right test case because the answer is known
    // independently: its C-terminal tail is the least protected part of the
    // molecule in every hydrogen-exchange study of it, and its core is the
    // most. A model that got this backwards would be worthless however
    // plausible its numbers looked.
    const ranked = contact.points.filter((p) => p.score !== null)
      .sort((a, b) => a.score - b.score);
    const softest = ranked.slice(0, 6).map((p) => p.seq);
    check('the C-terminal tail is the least protected part of ubiquitin',
      softest.filter((seq) => seq >= 72).length >= 3, `least protected: ${softest.join(' ')}`);
    const stiffest = ranked.slice(-8).map((p) => p.name);
    check('and the most protected residues are buried and hydrophobic',
      stiffest.filter((name) => ['ILE', 'LEU', 'VAL', 'PHE', 'ALA', 'MET'].includes(name)).length >= 2,
      `most protected: ${ranked.slice(-8).map((p) => `${p.name}${p.seq}`).join(' ')}`);

    // The ensemble model, whose product is the ordering rather than the
    // absolute energy.
    const ensemble = new EnsembleModel().run(ubq, domain.residues);
    check('the ensemble model agrees that the tail opens first',
      ensemble.opens_first.from >= 70,
      `${ensemble.opens_first.label} at ${ensemble.opens_first.open_alone.toFixed(2)} kcal/mol`);
    check('and that the long helix opens last',
      /23–34/.test(ensemble.units[ensemble.units.length - 1].label),
      `last: ${ensemble.units[ensemble.units.length - 1].label}`);
    check('every unit is accounted for in the opening order',
      ensemble.units.length === units.length);
    check('no residue is more protected than the whole chain is stable',
      ensemble.points.every((p) => p.score <= ensemble.global_dG + 1e-9),
      `global ${ensemble.global_dG.toFixed(2)} kcal/mol`);
    check('the fully folded state is the most stable one the model found',
      ensemble.native_is_minimum === true);
    check('and it holds nearly all of the population',
      ensemble.native_fraction > 0.9, `${(ensemble.native_fraction * 100).toFixed(0)}% native`);
    check('the truncated states carry a negligible share of the ensemble',
      ensemble.residual < 0.05, `${(ensemble.residual * 100).toFixed(2)}% in the outer shell`);
    check('a cooperative domain reads as cooperative',
      ensemble.cooperativity > 0.5, `cooperativity ${ensemble.cooperativity.toFixed(2)}`);

    // Shifting the unit boundaries and averaging has to give residues inside
    // one unit answers of their own -- that is the entire reason for doing it.
    // Counting distinct values is the wrong way to see it: dG_open saturates at
    // the global stability, so most of a cooperative domain sits on one plateau
    // however finely it is cut, and the resolution shows up as values that
    // move rather than as more of them.
    const averaged = new EnsembleModel({ partitions: 3 }).run(ubq, domain.residues);
    const moved = averaged.points.filter((p, i) =>
      Math.abs(p.score - ensemble.points[i].score) > 1e-6);
    check('shifted passes give residues inside a unit their own answer',
      moved.length > 0, `${moved.length} of 76 residues moved`);
    check('and the softest segment is resolved more finely, not less',
      averaged.lowest < ensemble.lowest + 1e-9,
      `${ensemble.lowest.toFixed(2)} at one pass, ${averaged.lowest.toFixed(2)} at three`);

    // What crosses to the worker has to be enough to reproduce the answer. A
    // model that quietly scored something different off the packed copy would
    // make the fast path and the slow path disagree.
    const packed = unpackStructure(packStructure(ubq));
    const viaWorker = new ContactModel().run(packed, domain.residues);
    check('the packed structure reproduces the landscape exactly',
      viaWorker.points.every((p, i) => p.score === contact.points[i].score));
    check('the default model is the one that runs anywhere',
      modelById('nonsense').id === OPENING_MODELS[0].id, OPENING_MODELS[0].id);
  }

  // A structure with no protein has no unfolding landscape, and has to say so
  // rather than produce an empty curve.
  const dna = load('data/cache/1bna.pdb');
  if (dna) {
    check('a nucleic acid has no protein domain to open',
      chooseDomain(dna).residues.length === 0);
  } else {
    skipped.push('data/cache/1bna.pdb');
  }
}


// --- which landscape a structure has --------------------------------------
section('choosing a landscape for what is loaded');
{
  // The Motion tab opens on the rotational scan or on unfolding depending on
  // the structure, so this decision is user-visible on every load and has to
  // be right in both directions. The cases that matter are the near misses: a
  // structure with several chains that is not a rotor must not be treated as
  // one just for having them.
  // Built here rather than loaded, so the positive case is covered on a clean
  // checkout without carrying an assembly around to prove it: n copies of one
  // chain in a ring, m copies of a different one down the middle.
  const ring = parseStructure(ringAndAxle(6, 3), 'ring.pdb');
  const split = guessSplit(ring);
  check('a two-component assembly splits without being told how',
    split !== null && split.rotor.chains.length === 6 && split.axle.chains.length === 3,
    split ? split.how : 'no split');
  check('the ring is the rotor, because it is the part there is more of',
    split.rotor.chains.length > split.axle.chains.length);
  const spun = rotationalCase(ring);
  check('and a ring on an axle opens on the rotational landscape',
    spun.kind === 'rotation' && spun.fold === 6, spun.why);
  const squat = rotationalCase(parseStructure(ringAndAxle(2, 2), 'c2.pdb'));
  check('two against two is an interface and does not',
    squat.kind === 'opening' && squat.fold === 2, squat.why);

  // The committed scan fixture is twenty chains of one sequence, so nothing
  // can tell its C4 rotor from its C16 axle without being told. Declining to
  // open on a rotational scan there is right: the automatic split would be a
  // single chain against the other nineteen, which is not the question the
  // assembly poses.
  const uniform = load('tools/fixtures/landscape-d8c4.pdb');
  if (uniform) {
    const verdict = rotationalCase(uniform);
    check('an assembly whose parts share one sequence is left to be split by hand',
      verdict.kind === 'opening', verdict.why);
  } else {
    skipped.push('tools/fixtures/landscape-d8c4.pdb');
  }

  const lone = load('tools/fixtures/1ubq.pdb');
  if (lone) {
    check('a single chain cannot be split at all', guessSplit(lone) === null);
    const verdict = rotationalCase(lone);
    check('so it opens on the unfolding landscape',
      verdict.kind === 'opening', verdict.why);
  }

  // Hemoglobin is two copies each of two subunits. It splits into two parts
  // happily and its symmetry is real, but a C2 is an interface and not a ring
  // -- opening the rotational scan on it would be wrong.
  const dimer = load('data/cache/4hhb.pdb');
  if (dimer) {
    const verdict = rotationalCase(dimer);
    check('a C2 assembly is an interface, not a rotor',
      verdict.kind === 'opening' && verdict.fold === 2, verdict.why);
    check('and the threshold is what makes it so', RING_FOLD === 3);
  } else {
    skipped.push('data/cache/4hhb.pdb');
  }

  // Three copies in the asymmetric unit is crystallography, not a rotor.
  const crystal = load('data/cache/1a2p.cif');
  if (crystal) {
    const verdict = rotationalCase(crystal);
    check('three crystallographic copies of a monomer are not a ring',
      verdict.kind === 'opening', verdict.why);
  }
}


/** n copies of one chain in a ring, m copies of a different one on the axis. */
function ringAndAxle(ringCopies, axleCopies) {
  const ids = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ';
  const lines = [];
  let serial = 1;
  let chain = 0;
  const spin = (x, y, deg) => {
    const a = (deg * Math.PI) / 180;
    return [x * Math.cos(a) - y * Math.sin(a), x * Math.sin(a) + y * Math.cos(a)];
  };
  const put = (res, seq, cid, x, y, z) => {
    lines.push(`ATOM  ${String(serial++).padStart(5)} CA   ${res} ${cid}${String(seq).padStart(4)}    `
      + x.toFixed(3).padStart(8) + y.toFixed(3).padStart(8) + z.toFixed(3).padStart(8)
      + '  1.00  0.00           C');
  };
  // Different residue counts give the two parts different sequences, which is
  // what makes them two entities and therefore splittable without being told.
  for (let k = 0; k < ringCopies; k++) {
    const cid = ids[chain++];
    for (let r = 0; r < 8; r++) {
      const [x, y] = spin(20 + (r % 2) * 1.5, r * 1.2, (k * 360) / ringCopies);
      put('ALA', r + 1, cid, x, y, r * 1.4);
    }
  }
  for (let m = 0; m < axleCopies; m++) {
    const cid = ids[chain++];
    for (let r = 0; r < 5; r++) {
      const [x, y] = spin(5 + (r % 2) * 0.8, r * 1.0, (m * 360) / axleCopies);
      put('GLY', r + 1, cid, x, y, r * 1.5);
    }
  }
  lines.push('END');
  return lines.join('\n');
}

// --- the second dimension of a scan ------------------------------------------
// `rise ±` scores a surface and the curve plots the best height at each angle,
// so the reduction that turns one into the other is where the two views can
// silently disagree.
section('the (angle, rise) grid');
{
  check('a rotation-only scan has no grid to draw',
    riseGrid([{ angle: 0, rise: 0, score: 1 }, { angle: 5, rise: 0, score: 2 }]) === null);
  check('and neither does an empty scan', riseGrid([]) === null);

  const points = [];
  for (const angle of [0, 10, 20]) {
    for (const rise of [-1, 0, 1]) {
      // A trough at rise 0 for every angle, deepest at 10 degrees.
      points.push({ angle, rise, score: Math.abs(rise) * 2 + (angle === 10 ? -5 : 0) });
    }
  }
  const grid = riseGrid(points);
  check('every height becomes a row, ascending',
    JSON.stringify(grid.rises) === '[-1,0,1]');
  check('every angle becomes a column, ascending',
    JSON.stringify(grid.angles) === '[0,10,20]');
  check('the range spans the whole surface, not one row',
    grid.low === -5 && grid.high === 2, `${grid.low}..${grid.high}`);
  check('a cell reads back the score at that pair', grid.cell(10, 0) === -5);
  check('and a pair nothing was scored at reads null, not zero',
    grid.cell(10, 7) === null);
  check('the best track is the height the curve above plots',
    [...grid.angles].every((a) => grid.best.get(a).rise === 0));
  check('and carries the score, so the two views cannot disagree',
    grid.best.get(10).score === -5);

  // A part-finished scan is the normal case: the panel draws while it runs.
  const partial = riseGrid([
    { angle: 0, rise: -1, score: 3 }, { angle: 0, rise: 0, score: 1 },
    { angle: 10, rise: -1, score: 4 },
  ]);
  check('a part-finished grid still draws what it has',
    partial.cell(0, 0) === 1 && partial.cell(10, 0) === null);
  check('and picks the best of what has arrived, not of what is coming',
    partial.best.get(10).rise === -1);

  // A score of null is what an unscorable point carries; it must not become
  // the minimum of a column.
  const holes = riseGrid([
    { angle: 0, rise: 0, score: null }, { angle: 0, rise: 1, score: 2 },
    { angle: 5, rise: 0, score: 1 }, { angle: 5, rise: 1, score: 9 },
  ]);
  check('an unscored point is skipped rather than treated as zero',
    holes.cell(0, 0) === null && holes.best.get(0).rise === 1);
  check('and the range ignores it too', holes.low === 1 && holes.high === 9);
}

console.log(`\n${passed} passed, ${failed} failed${skipped.length ? `, skipped: ${skipped.join(', ')}` : ''}`);
process.exit(failed ? 1 : 0);
