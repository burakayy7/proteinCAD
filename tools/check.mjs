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
  buildContigs, buildEsm3Spec, buildJobSpec, buildProteinaSpec, buildRfaaSpec, buildRfd3Spec,
  chainMask, rfd3ContigsFor, rfd3Ligands, RFD3_MODE_NEEDS,
  chooseLigand, contigChainProblems, contigsFor, cropSpans,
  ESM3_MODE_NEEDS, PROTEINA_MODE_NEEDS, RFAA_MODE_NEEDS, ligandsIn, motifContigs,
  partialContigs, residuesForVolume, rfaaMotifContigs, summariseSpec, parseEntities,
  FOLDER_NEEDS, LIGANDMPNN_NOISE, foldNeeds, sequenceModel, sequencerSettings,
} from '../web/src/design/spec.js';
import { Ccp4Reader, Ccp4Error, parseCCP4 } from '../web/src/io/ccp4.js';
import { DensityMap } from '../web/src/core/density.js';
import { emdbId, emdbNumber, mapUrl, readEbiEntry } from '../web/src/io/emdb.js';
import {
  AXIS_MODES, GeometricScorer, angleList, axisForMode, centresAxis, detectAxis, expectedPeriod,
  riseList, scan, splitComponents,
} from '../web/src/core/landscape.js';
import { descriptors, mechanics, riseGrid } from '../web/src/core/landscape-descriptors.js';
import {
  ModesError, counterRotation, displacementOf, elasticNetwork, elasticEnergy, gershgorinBound,
  hessianProduct, lowestModes, motionCost, motionOfNodes, overlapWith, pivotOf, relativeMotion,
  rigidBasis, rigidFit, rigidMotion, withoutRigid,
} from '../web/src/core/modes.js';
import {
  MorphError, lobes, morphInto, pairStructures, rigidPart, strain, tmScore,
} from '../web/src/core/morph.js';
import { jacobiEigen } from '../web/src/core/landscape.js';
import {
  componentAxis, guessSplit, rotationalCase, singleComponent, RING_FOLD,
} from '../web/src/core/landscape.js';
import { SasaCalculator } from '../web/src/core/sasa.js';
import { torsions } from '../web/src/core/stereo.js';
import { ACTIONS } from '../web/src/agent/core.js';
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
  const cam = load('tools/fixtures/calmodulin-1cll.pdb');
  check('residue count shown to people leaves out waters, ions and ligands',
    cam.polymerCounts().protein === 144 && cam.residueCount === 153,
    `${cam.polymerCounts().protein} of ${cam.residueCount} residues`);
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

  // A list a person or a model types with spaces is the same list. Inside a
  // bracket it used to answer `missing ")"`, which sends a reader to count
  // brackets that were fine; `resi 59+60` selected residue 59 and said nothing.
  {
    const count = (expr) => countMask(select(hhb, expr));
    const said = (expr) => { try { select(hhb, expr); return ''; } catch (e) { return e.message; } };
    check('selection: a list with spaces after the commas is the same list',
      count('(resi 10, 12, 14)') === count('(resi 10,12,14)') && count('resi 10,12,14') > 0);
    check('selection: spaces round a range dash are the same range',
      count('(resi 10 - 20)') === count('resi 10-20') && count('resi 10-20') > 0);
    check('selection: the same for chain, resn and name lists',
      count('chain A, B') === count('chain A,B') && count('(resn HEM, ALA)') === count('resn HEM,ALA')
        && count('(name CA, CB)') === count('name CA,CB'));
    check('selection: plus joins numbers as in PyMOL, and both of them are selected',
      count('resi 10+12') === count('resi 10,12') && count('resi 10+12') > count('resi 10'));
    check('selection: a number list that is not one is refused, not read as its first number',
      /bad number range "5\/6"/.test(said('resi 5/6')));
    check('selection: an insertion code still reads as its number',
      count('resi 52A') === count('resi 52'));
    check('selection: a stray word in a bracket is named, with the way out',
      /found "GLY"/.test(said('(resn ALA GLY)')) && /commas/.test(said('(resn ALA GLY)')));
    check('selection: "to" is not a range and the message says what is',
      /found "to"/.test(said('(resi 59 to 62)')) && /resi 59-62/.test(said('(resi 59 to 62)')));
    check('selection: an unclosed bracket says the expression ended',
      /ends before/.test(said('(chain A and resi 5')));
    check('selection: a stray close bracket is not blamed on a list',
      /no "\(" before it/.test(said('chain A)')) && !/commas/.test(said('chain A)')));
    check('selection: a comparison without spaces is told how to be written',
      /"b > 70"/.test(said('(b>70)')));
    check('selection: a bracketed term after a list is still a term',
      count('(chain A, B) and (resi 10, 12)') === count('chain A,B and resi 10,12'));
  }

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

  // Proteina-Complexa. The reason this engine gets its own builder rather than
  // a flag on one of the others is that it is the only one trained on
  // interfaces: there is no unconditional protocol, so every job carries a
  // target, and the target is read as residue ranges off the file it is sent.
  section('specs for the Proteina-Complexa engine');
  const complexa = buildProteinaSpec({
    structure: crn, label: '1CRN', hotspots, mode: 'binder', cropRadius: 10,
    lengthMin: 70, lengthMax: 110, numDesigns: 2,
    options: { search: 'single-pass', batchSize: 8 },
  });
  check('the spec says which engine is to run it', complexa.engine === 'proteina');
  check('and it is still a backbone job, so stage two is unchanged',
    complexa.kind === 'binder');
  check('there is no contig, because this engine has none',
    complexa.binder.contigs === undefined, JSON.stringify(complexa.binder));
  check('the length range travels, since nothing else states the length',
    complexa.binder.lengthMin === 70 && complexa.binder.lengthMax === 110);
  check('the picked residues travel as the hotspots to aim at',
    complexa.target.hotspots.length === hotspots.length);
  check('the settings travel in run, named as the catalogue names them',
    complexa.run.search === 'single-pass' && complexa.run.batchSize === 8,
    JSON.stringify(complexa.run));
  check('a crop is sent, because target_input is read off the file',
    complexa.target.atoms > 0 && complexa.target.atoms < crn.atomCount,
    `${complexa.target.atoms} of ${crn.atomCount}`);
  check('with the spans that crop produced, which name the ranges',
    complexa.target.spans.length > 0);

  // Active-site scaffolding builds around what it is given, so cropping it
  // would ask the model to rebuild a fragment -- the same distinction the ESM3
  // builder draws between motif and inverse.
  const ame = buildProteinaSpec({
    structure: crn, label: '1CRN', hotspots, mode: 'motif', cropRadius: 4,
  });
  check('scaffolding an active site sends whole chains, not a crop',
    ame.target.atoms > complexa.target.atoms, `${ame.target.atoms} atoms`);
  check('and sends no crop spans, because it did not crop',
    ame.target.spans.length === 0);

  check('every protocol needs a target, because the model has no de novo mode', (() => {
    try { buildProteinaSpec({ structure: null, label: 'x', hotspots: [1], mode: 'binder' }); return false; }
    catch (e) { return e.message.includes('designs against a target'); }
  })());
  check('and the refusal points at the engines that do design from nothing', (() => {
    try { buildProteinaSpec({ structure: null, label: 'x', hotspots: [], mode: 'binder' }); return false; }
    catch (e) { return e.message.includes('ESM3') && e.message.includes('monomer'); }
  })());
  check('picking nothing is refused for every protocol',
    ['binder', 'ligand', 'motif'].every((mode) => {
      try { buildProteinaSpec({ structure: crn, label: 'x', hotspots: [], mode }); return false; }
      catch { return true; }
    }));
  check('an unusable length range is refused', (() => {
    try {
      buildProteinaSpec({ structure: crn, label: 'x', hotspots, mode: 'binder',
        lengthMin: 200, lengthMax: 10 });
      return false;
    } catch (e) { return e.message.includes('length range'); }
  })());

  // RFdiffusionAA. The engine that conditions on something that is not a
  // protein, which means the spec has one field no other spec has -- which
  // molecule -- and three ways of getting it wrong that upstream does not
  // catch. Built on a synthetic structure rather than a cached PDB because
  // every one of those three is about how many copies of a residue NAME the
  // file holds, and that has to be set exactly.
  section('specs for the RFdiffusionAA engine');
  const withIons = (count) => {
    const lines = [];
    let serial = 0;
    for (let r = 1; r <= 20; r += 1) {
      for (const [atom, element] of [['N', 'N'], ['CA', 'C'], ['C', 'C'], ['O', 'O']]) {
        serial += 1;
        lines.push('ATOM  ' + String(serial).padStart(5) + ' ' + atom.padEnd(4)
          + ' GLY A' + String(r).padStart(4) + '    '
          + (r * 3.0).toFixed(3).padStart(8) + (atom === 'CA' ? 1 : 0).toFixed(3).padStart(8)
          + '   0.000  1.00  0.00          ' + element.padStart(2));
      }
    }
    // Two calciums, far enough apart that "the one nearest what was picked" is
    // a question with an answer: one beside residue 2, one beside residue 19.
    const places = [[6, 201], [57, 202]];
    for (let i = 0; i < count; i += 1) {
      serial += 1;
      lines.push('HETATM' + String(serial).padStart(5) + ' CA    CA A'
        + String(places[i][1]).padStart(4) + '    '
        + places[i][0].toFixed(3).padStart(8) + '   4.000   0.000  1.00  0.00          CA');
    }
    return parseStructure(lines.join('\n') + '\nEND\n', 'ions.pdb');
  };

  const oneIon = withIons(1);
  check('an ion is a candidate, although every other ligand menu excludes it',
    ligandsIn(oneIon).length === 1 && ligandsIn(oneIon)[0].name === 'CA'
      && ligandsIn(oneIon)[0].ion === true,
    JSON.stringify(ligandsIn(oneIon)));

  const ligandSpec = buildRfaaSpec({
    structure: oneIon, label: 'ions', hotspots: [], mode: 'ligand',
    lengthMin: 150, lengthMax: 150, cropRadius: 12,
  });
  check('a ligand job names its engine, so the server reads the right table',
    ligandSpec.engine === 'rfdiffusion_aa' && ligandSpec.kind === 'binder');
  check('the one thing the model must be told is the residue name',
    ligandSpec.target.ligand === 'CA', ligandSpec.target.ligand);
  check('and the instance it resolved to is recorded, not just the name',
    ligandSpec.target.ligandResidue.seq === 201
      && ligandSpec.target.ligandResidue.atoms === 1,
    JSON.stringify(ligandSpec.target.ligandResidue));
  check('no hotspots are sent: this model has no interface conditioning',
    ligandSpec.target.hotspots.length === 0);
  check('the contig is the length to build, because the protein is not kept',
    ligandSpec.binder.contigs === '150-150', ligandSpec.binder.contigs);
  // The reason the crop travels at all: `make_indep` numbers the ligand from
  // the last protein residue, so a file with no protein raises inside the
  // sampler. The contig keeps none of it.
  const sent = parseStructure(ligandSpec.target.pdb, 'sent.pdb');
  check('protein travels with the ligand even though the contig keeps none of it',
    sent.residues.some((r) => r.kind === Kind.PROTEIN),
    `${sent.residueCount} residues`);
  check('and the ligand itself is in the file, which is the whole input',
    ligandSpec.target.pdb.includes('HETATM') && ligandsIn(sent).length === 1);
  check('nothing was picked, so the crop is taken around the ligand',
    ligandSpec.target.spans.length === 1);

  // The expensive mistake. `filter_het` keeps every HETATM of the name and
  // hands the lot to openbabel as ONE molecule, so two calciums are a
  // two-atom ligand that does not exist -- and the run finishes and reports
  // success. Refused rather than guessed when nothing says which.
  const twoIons = withIons(2);
  check('two copies of a name with nothing picked is refused, not guessed', (() => {
    try {
      buildRfaaSpec({ structure: twoIons, label: 'x', hotspots: [], mode: 'ligand',
        lengthMin: 150, lengthMax: 150 });
      return false;
    } catch (e) { return e.message.includes('more than one candidate'); }
  })());
  const nearFirst = twoIons.residues.filter((r) => r.seq === 2 && r.kind === Kind.PROTEIN)
    .map((r) => r.index);
  const chosen = chooseLigand(twoIons, nearFirst, 'CA');
  check('with a residue picked, the copy nearest it is the one chosen',
    chosen.seq === 201, `${chosen.chain}${chosen.seq}`);
  check('and the copies that were dropped are recorded, not silently gone',
    chosen.dropped.join(',') === 'A202', chosen.dropped.join(','));
  const picked = buildRfaaSpec({
    structure: twoIons, label: 'x', hotspots: nearFirst, mode: 'ligand',
    lengthMin: 150, lengthMax: 150, cropRadius: 20,
  });
  check('exactly one copy reaches the file, whatever the crop radius was',
    ligandsIn(parseStructure(picked.target.pdb, 'one.pdb')).length === 1,
    `${ligandsIn(parseStructure(picked.target.pdb, 'one.pdb')).length} in the file`);
  check('and the spec says which were left out',
    picked.target.ligandDropped.join(',') === 'A202');

  check('a name that is not in the structure is refused, with what is', (() => {
    try {
      buildRfaaSpec({ structure: oneIon, label: 'x', hotspots: [], mode: 'ligand',
        ligand: 'HEM', lengthMin: 150, lengthMax: 150 });
      return false;
    } catch (e) { return e.message.includes('no HEM') && e.message.includes('CA'); }
  })());
  check('a structure with nothing to design around is refused', (() => {
    try {
      buildRfaaSpec({ structure: crn, label: 'x', hotspots: [], mode: 'ligand',
        lengthMin: 150, lengthMax: 150 });
      return false;
    } catch (e) { return e.message.includes('no ligand or ion'); }
  })());
  check('the motif protocol needs residues picked, because they are the motif', (() => {
    try {
      buildRfaaSpec({ structure: oneIon, label: 'x', hotspots: [], mode: 'ligand_motif',
        lengthMin: 150, lengthMax: 150 });
      return false;
    } catch (e) { return e.message.includes('residues to keep'); }
  })());

  // One character, and getting it wrong is silent: the all-atom fork splits a
  // block's fragments on commas, and a slash-separated contig reads as a
  // single fragment that starts with a digit -- "generate that many residues"
  // -- so the motif is dropped and nothing says so.
  check('the motif contig separates fragments with commas, not slashes',
    rfaaMotifContigs([{ chain: 'A', chainIndex: 0, from: 84, to: 87, runs: [[84, 87]] }],
      150, 150) === '73-73,A84-87,73-73',
    rfaaMotifContigs([{ chain: 'A', chainIndex: 0, from: 84, to: 87, runs: [[84, 87]] }], 150, 150));
  check('and the pads are sized so the whole thing lands on the length asked for', (() => {
    const text = rfaaMotifContigs([{ chain: 'A', chainIndex: 0, from: 84, to: 87, runs: [[84, 87]] }],
      150, 150);
    const total = text.split(',').reduce((sum, part) => sum
      + (/^\d+-\d+$/.test(part) ? Number(part.split('-')[0])
        : Number(part.split('-')[1]) - Number(part.slice(1).split('-')[0]) + 1), 0);
    return total === 150;
  })());
  // `make_indep` flattens every protein residue into one chain and bonds it
  // consecutively, so a motif from two chains comes back joined end to end.
  check('a motif spanning two chains is refused rather than bonded together', (() => {
    try {
      rfaaMotifContigs([{ chain: 'A', chainIndex: 0, from: 1, to: 4, runs: [[1, 4]] },
        { chain: 'B', chainIndex: 1, from: 9, to: 12, runs: [[9, 12]] }], 150, 150);
      return false;
    } catch (e) { return e.message.includes('one protein chain and one ligand'); }
  })());

  const motifSpec = buildRfaaSpec({
    structure: oneIon, label: 'x', hotspots: nearFirst, mode: 'ligand_motif',
    lengthMin: 120, lengthMax: 120, cropRadius: 12,
  });
  check('the motif protocol pins the total length, as upstream do',
    motifSpec.run.length === '120-120', String(motifSpec.run.length));
  check('and its contig names the chain in the file that was sent',
    motifSpec.binder.contigs.includes(`A${motifSpec.target.spans[0].from}-`),
    motifSpec.binder.contigs);

  check('both protocols need a file, and only one of them needs a pick',
    RFAA_MODE_NEEDS.ligand.target === 'required'
      && RFAA_MODE_NEEDS.ligand.site === 'optional'
      && RFAA_MODE_NEEDS.ligand_motif.site === 'required');
  // The searches are refused on the server, where the message can name what
  // AF2 would cost. Checking it here too would be the same rule in two places.
  check('a search this build cannot run is not refused here, but passed on',
    buildProteinaSpec({ structure: crn, label: 'x', hotspots, mode: 'binder',
      options: { search: 'best-of-n' } }).run.search === 'best-of-n');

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

    // The derivatives of the same curve. Same fixture, same reason: a torque
    // computed one way here and another way in the Python is two answers to
    // one question, and the one the panel prints would be whichever host the
    // scan happened to run on.
    const moved = mechanics(points, GeometricScorer.unit);
    const mechDiffs = Object.keys(fixture.mechanics).filter((key) => {
      const a = fixture.mechanics[key];
      const b = moved[key];
      if (typeof a === 'number' && typeof b === 'number') return Math.abs(a - b) > 1e-3;
      return JSON.stringify(a) !== JSON.stringify(b);
    });
    check('and differentiated the same way as the Python',
      mechDiffs.length === 0,
      mechDiffs.map((k) => `${k}: ${JSON.stringify(moved[k])} vs ${JSON.stringify(fixture.mechanics[k])}`).join('; ') || 'all match');
    // Symmetry forces the step as hard as it forces the period: a C4 on a D8
    // has eight indistinguishable wells, so the stroke is the period and every
    // well is the same depth. A mechanics that disagreed with the symmetry it
    // was handed would be wrong whatever the fixture said.
    check('and reads the step off the same symmetry the period comes from',
      moved.stroke === said.period && moved.steps_per_turn === said.deep_count,
      `${moved.stroke}° step, ${moved.steps_per_turn} of them`);
    check('with every well of a symmetric assembly equally stiff',
      new Set(moved.wells.map((w) => w.stiffness)).size === 1,
      [...new Set(moved.wells.map((w) => w.stiffness))].join(', '));
    check('and no physical units claimed off an arbitrary score',
      moved.physical === null && moved.unit === 'a.u.', `${moved.unit}`);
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

// The mechanics against closed forms rather than against a fixture. Every
// number here is a derivative of a curve whose derivative is known on paper, so
// a sign error or a factor of two in the step cannot hide behind "well, that is
// what the other implementation says too". The same assertions, with the same
// constants, are in tools/check_server.py.
{
  const STEP = 2.5;              // divides 360, and puts the steepest point on the grid
  const FOLD = 4;                // cos(4 theta): four wells a turn, 90 degrees apart
  const CURVE = 0.04;            // the axial parabola, 0.04 z^2
  const radPerDeg = (FOLD * Math.PI) / 180;

  const points = [];
  for (let i = 0; i < 360 / STEP; i++) {
    const angle = i * STEP;
    for (let rise = -3; rise <= 3; rise++) {
      points.push({ angle, rise, score: Math.cos(radPerDeg * angle) + CURVE * rise * rise });
    }
  }
  const moved = mechanics(points, 'a.u.');

  // A central difference of cos(r theta) is -sin(r theta) sin(r h) / h, which
  // peaks at r theta = pi/2 -- on the grid, by choice of step.
  const peak = Math.sin(radPerDeg * STEP) / STEP;
  check('peak torque is the central difference of a cosine, to the digit',
    Math.abs(moved.peak_torque - round6(peak)) < 1e-9,
    `${moved.peak_torque} vs ${round6(peak)}`);
  const period = 360 / FOLD;
  check('and it is found at the steepest point of that cosine',
    moved.peak_torque_angle === period / 4 || moved.peak_torque_angle === 360 - period / 4,
    `${moved.peak_torque_angle}° of a ${period}° period`);

  // The second difference at a minimum of cos(r theta) is 2(1 - cos(r h)) / h^2.
  const curvature = (2 * (1 - Math.cos(radPerDeg * STEP))) / (STEP * STEP);
  check('well stiffness is the second difference of that cosine',
    moved.wells.length === FOLD
      && Math.abs(moved.mean_stiffness - round6(curvature)) < 1e-9,
    `${moved.wells.length} wells, ${moved.mean_stiffness} vs ${round6(curvature)}`);
  check('and a four-fold curve steps every ninety degrees',
    moved.stroke === 90 && moved.steps_per_turn === FOLD,
    `${moved.stroke}° × ${moved.steps_per_turn}`);

  // A parabola's central differences are exact: the force is -2c z and the
  // stiffness 2c, whatever the step.
  const axial = moved.axial;
  check('the axial force is the exact derivative of the parabola it was given',
    Math.abs(axial.force_peak - 2 * CURVE * 2) < 1e-9 && Math.abs(axial.force_peak_at_rise) === 2,
    `${axial.force_peak} at ${axial.force_peak_at_rise} A`);
  check('and the axial stiffness is its exact curvature',
    Math.abs(axial.stiffness - 2 * CURVE) < 1e-9, `${axial.stiffness}`);
  // The well is 0.04 z^2 deep and the threshold is a tenth of the depth range,
  // which is 2 for a cosine: so +/-2 A is inside it and +/-3 A is not.
  check('and the travel is how far it slides before paying a tenth of the range',
    axial.travel === 4 && axial.clipped === false,
    `${axial.travel} A, threshold ${axial.travel_threshold}`);
  check('with the rise it is read at named, not averaged away',
    axial.at_angle === period / 2 && axial.rise_at_minimum === 0,
    `angle ${axial.at_angle}, bottom at ${axial.rise_at_minimum}`);

  // Arbitrary units stay arbitrary; kcal/mol becomes piconewtons.
  check('an arbitrary score is given no physical units',
    moved.physical === null, JSON.stringify(moved.physical));
  const real = mechanics(points, 'kcal/mol');
  check('and kcal/mol is converted at 6.9477 pN nm per kcal/mol',
    Math.abs(real.physical.torque_peak_pn_nm
      - round4(real.peak_torque * (180 / Math.PI) * 6.9477)) < 1e-4
    && Math.abs(real.physical.axial_force_peak_pn
      - round4(real.axial.force_peak * 69.477)) < 1e-4,
    `${real.physical.torque_peak_pn_nm} pN nm, ${real.physical.axial_force_peak_pn} pN`);

  // A resumed scan missing angles has no even grid, and a slope taken across
  // the gap would be a smaller number reported in the same field.
  const gapped = mechanics(points.filter((p) => p.angle !== 10), 'a.u.');
  check('an uneven grid is refused rather than differentiated across its gaps',
    gapped.complete === false && /even grid/.test(gapped.why), gapped.why || 'answered anyway');
}

function round6(value) { return Math.round(value * 1e6) / 1e6; }
function round4(value) { return Math.round(value * 1e4) / 1e4; }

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

  // RFdiffusion numbers a symmetric assembly straight through its chains --
  // A is 1-120, B is 121-240 -- so a subunit shares no residue number with its
  // own symmetry mate. Superposing on absolute numbering then pairs nothing,
  // and every de novo ring this project makes measured as fold 0, no symmetry,
  // axis unmeasured: the Motion tab would not open a scan on one and
  // `assembly_axis` reported a C4 rotor as not a rotor.
  const runOn = parseStructure(ringAndAxle(4, 0, { continuous: true }), 'rf.pdb');
  const straight = componentAxis(singleComponent(runOn, ['A', 'B', 'C', 'D']));
  check('a ring numbered straight through its chains is still measured as a ring',
    straight !== null && straight.fold === 4,
    straight ? `C${straight.fold}` : 'no symmetry found');
  check('and its axis is the one the copies were made about',
    straight !== null && Math.abs(Math.abs(straight.direction[2]) - 1) < 1e-6,
    straight ? straight.direction.map((v) => v.toFixed(3)).join(', ') : '');

  // The same ring numbered per chain must come out identically: the fallback
  // is a second attempt, not a replacement, so nothing that worked changes.
  const perChain = parseStructure(ringAndAxle(4, 0), 'perchain.pdb');
  const restarted = componentAxis(singleComponent(perChain, ['A', 'B', 'C', 'D']));
  check('and numbering each chain from one gives the same answer',
    restarted !== null && restarted.fold === 4,
    restarted ? `C${restarted.fold}` : 'no symmetry found');

  // One part on its own is the question a lone ring poses, and asking it used
  // to mean naming the same chains as both halves of a pair, which refused.
  let refused = '';
  try {
    splitComponents(runOn, ['A', 'B'], ['B', 'C']);
  } catch (error) { refused = error.message; }
  check('overlapping halves are still refused, and say which chain',
    refused.includes('chain B'), refused);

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
function ringAndAxle(ringCopies, axleCopies, options = {}) {
  const ids = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ';
  const lines = [];
  let serial = 1;
  let chain = 0;
  // `continuous` numbers residues straight through the chains the way
  // RFdiffusion writes a symmetric assembly, rather than restarting each one.
  let counter = 0;
  const numberOf = (r) => (options.continuous ? ++counter : r + 1);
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
      put('ALA', numberOf(r), cid, x, y, r * 1.4);
    }
  }
  for (let m = 0; m < axleCopies; m++) {
    const cid = ids[chain++];
    for (let r = 0; r < 5; r++) {
      const [x, y] = spin(5 + (r % 2) * 0.8, r * 1.0, (m * 360) / axleCopies);
      put('GLY', numberOf(r), cid, x, y, r * 1.5);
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


/* ------------------------------------------------- elastic-network modes */

section('elastic-network modes');

// A 20-residue alpha helix of CA atoms: 1.5 A rise, 100 degrees a residue,
// 2.3 A radius. Small enough that the whole Hessian can be diagonalised
// densely, which is what makes the Lanczos checkable rather than merely
// plausible.
function helixPdb(n, chain = 'A') {
  const lines = [];
  for (let i = 0; i < n; i++) {
    const t = (i * 100 * Math.PI) / 180;
    const x = 2.3 * Math.cos(t);
    const y = 2.3 * Math.sin(t);
    const z = 1.5 * i;
    lines.push(`ATOM  ${String(i + 1).padStart(5)}  CA  ALA ${chain}`
      + `${String(i + 1).padStart(4)}    ${x.toFixed(3).padStart(8)}`
      + `${y.toFixed(3).padStart(8)}${z.toFixed(3).padStart(8)}  1.00  0.00           C  `);
  }
  return `${lines.join('\n')}\nTER\nEND\n`;
}

{
  const structure = parseStructure(helixPdb(20), 'helix.pdb');
  const network = elasticNetwork(structure, { cutoff: 9 });
  check('one node per residue, at its CA',
    network.count === 20 && network.pairs.count > 0,
    `${network.count} nodes, ${network.pairs.count} springs`);
  check('and every node has a neighbour, or it would be a free particle',
    Math.min(...network.degree) > 0, `least connected has ${Math.min(...network.degree)}`);

  // The six motions that cost nothing. This is the test that the signs in
  // `hessianProduct` are right: get one wrong and a translation of the whole
  // network stretches springs, which would show up as the softest mode in
  // every structure analysed thereafter.
  const basis = rigidBasis(network);
  const worstRigid = Math.max(...basis.map((v) => Math.abs(elasticEnergy(network, v))));
  check('a three-dimensional network has six motions that cost nothing',
    basis.length === 6 && worstRigid < 1e-20,
    `${basis.length} of them, worst ${worstRigid.toExponential(1)}`);

  // The Hessian, built column by column out of the product that is all the
  // solver ever uses, and diagonalised densely.
  const dimension = network.count * 3;
  const dense = Array.from({ length: dimension }, () => new Array(dimension).fill(0));
  const probe = new Float64Array(dimension);
  for (let column = 0; column < dimension; column++) {
    probe.fill(0);
    probe[column] = 1;
    const product = hessianProduct(network, probe);
    for (let row = 0; row < dimension; row++) dense[row][column] = product[row];
  }
  let asymmetry = 0;
  for (let i = 0; i < dimension; i++) {
    for (let j = 0; j < dimension; j++) {
      asymmetry = Math.max(asymmetry, Math.abs(dense[i][j] - dense[j][i]));
    }
  }
  check('the Hessian the product implies is symmetric',
    asymmetry < 1e-12, asymmetry.toExponential(1));

  const solved = jacobiEigen(dense, 400000);
  const ascending = [...solved.values].sort((a, b) => a - b);
  check('and positive semi-definite, with exactly six zeros',
    Math.abs(ascending[5]) < 1e-9 && ascending[6] > 1e-6,
    `sixth ${ascending[5].toExponential(1)}, seventh ${ascending[6].toFixed(6)}`);
  check('and no larger than the Gershgorin bound the shift is taken from',
    gershgorinBound(network) > ascending[dimension - 1],
    `bound ${gershgorinBound(network).toFixed(3)} vs largest ${ascending[dimension - 1].toFixed(3)}`);

  // The decisive one: the Lanczos, against the dense answer it is approximating.
  const got = lowestModes(network, 6);
  const trueValues = ascending.slice(6, 12);
  const worst = Math.max(...got.modes.map((mode, i) =>
    Math.abs(mode.eigenvalue - trueValues[i]) / trueValues[i]));
  check('the lowest six modes are the lowest six eigenvalues of that Hessian',
    worst < 1e-6, `worst relative error ${worst.toExponential(1)}`);
  check('and every one of them says it converged',
    got.modes.every((mode) => mode.converged),
    got.modes.map((mode) => mode.residual.toExponential(0)).join(' '));
  check('a mode overlaps itself exactly',
    Math.abs(overlapWith([got.modes[0]], got.modes[0].vector).cumulative - 1) < 1e-9);
  check('collectivity is a share, so it lies between one residue and all of them',
    got.modes.every((mode) => mode.collectivity > 1 / network.count - 1e-9
      && mode.collectivity <= 1 + 1e-9),
    got.modes.map((mode) => mode.collectivity).join(' '));

  // A cutoff too small to reach the next residue leaves free particles, which
  // would contribute three spurious zero modes each -- reported as the softest
  // motions in the structure.
  let refused = '';
  try { elasticNetwork(structure, { cutoff: 1.5 }); } catch (error) {
    refused = error instanceof ModesError ? error.message : `wrong type: ${error}`;
  }
  check('a cutoff that leaves free particles is refused, not analysed',
    /no neighbour within/.test(refused), refused.slice(0, 60) || 'analysed anyway');

  // Two pieces that do not touch have twelve zero modes rather than six, and
  // the extra six -- the pieces drifting apart -- are the smallest eigenvalues
  // there are. So a disconnected network does not give a poor answer, it gives
  // a confident wrong one, and it is refused for that reason.
  const apart = parseStructure(
    `${helixPdb(12, 'A').replace(/\nTER\nEND\n/, '')}\n`
    + helixPdb(12, 'B').replace(/^(ATOM.{26})(.{8})/gm,
      (whole, head, x) => `${head}${(Number(x) + 400).toFixed(3).padStart(8)}`),
    'apart.pdb');
  let split = '';
  try { elasticNetwork(apart, { cutoff: 9 }); } catch (error) { split = error.message; }
  check('and so is a network in two pieces that do not touch',
    /falls into 2 pieces/.test(split), split.slice(0, 64) || 'analysed anyway');
}

{
  // Ubiquitin, whose softest elastic-network mode is a known answer: the
  // C-terminal tail, which is why the protein can be conjugated at all. A
  // model that got this wrong would be wrong about every hinge it reported.
  const path = join(root, 'tools/fixtures/1ubq.pdb');
  if (!existsSync(path)) {
    skipped.push('tools/fixtures/1ubq.pdb');
  } else {
    const structure = parseStructure(readFileSync(path, 'utf8'), '1ubq.pdb');
    const network = elasticNetwork(structure, {});
    const solved = lowestModes(network, 4);
    check('ubiquitin builds a 76-node network at the default cutoff',
      network.count === 76, `${network.count} nodes`);
    const first = solved.modes[0];
    check('and its softest mode is the C-terminal tail, which is the known answer',
      first.moves_most.slice(0, 3).every((row) => Number(row.residue.slice(1)) >= 73),
      first.moves_most.slice(0, 3).map((row) => row.residue).join(', '));
    check('reported as a local motion rather than a collective one',
      first.collectivity < 0.1, `collectivity ${first.collectivity}`);
    check('and the modes get stiffer in order',
      solved.modes.every((mode, i) => i === 0 || mode.eigenvalue >= solved.modes[i - 1].eigenvalue),
      solved.modes.map((mode) => mode.eigenvalue.toFixed(3)).join(' < '));
  }
}

{
  // The joint question: slide one part along the axis, turn it about the same
  // axis, and compare. Done on the cross-check fixture, which is a C4 ring on a
  // D8 axle -- and the answer there is that neither motion is cheap, because
  // those blobs interdigitate. The test is of the machinery, and of the one
  // thing that must hold whatever the structure: moving everything is free.
  const path = join(root, 'tools/fixtures/landscape-d8c4.pdb');
  const fixturePath = join(root, 'tools/fixtures/landscape-d8c4.json');
  if (!existsSync(path) || !existsSync(fixturePath)) {
    skipped.push('tools/fixtures/landscape-d8c4 (modes)');
  } else {
    const fixture = JSON.parse(readFileSync(fixturePath, 'utf8'));
    const structure = parseStructure(readFileSync(path, 'utf8'), 'd8c4.pdb');
    const network = elasticNetwork(structure, { cutoff: 15 });
    const axis = { direction: [0, 0, 1], point: [0, 0, 0] };

    const everything = rigidMotion(network, [...new Set(network.chainOf)], axis, 'slide');
    check('a rigid motion of the whole network costs nothing',
      Math.abs(elasticEnergy(network, everything.field)) < 1e-18,
      elasticEnergy(network, everything.field).toExponential(1));
    const everyTurn = rigidMotion(network, [...new Set(network.chainOf)], axis, 'turn');
    check('and neither does turning all of it',
      Math.abs(elasticEnergy(network, everyTurn.field)) < 1e-16,
      elasticEnergy(network, everyTurn.field).toExponential(1));

    // Moving one part against the rest does cost something, and that is the
    // measurement. Both numbers scale with the spring constant, so what is
    // asserted is that they are positive and finite, not what they are.
    const slide = motionCost(network, rigidMotion(network, fixture.rotor, axis, 'slide').field);
    const turn = motionCost(network, rigidMotion(network, fixture.rotor, axis, 'turn').field);
    check('moving one part against the rest does not',
      slide > 0 && turn > 0 && Number.isFinite(slide) && Number.isFinite(turn),
      `slide ${slide.toFixed(4)}, turn ${turn.toFixed(4)}`);

    // Scaling a motion must not change the comparison between two motions.
    const doubled = new Float64Array(network.count * 3);
    const once = rigidMotion(network, fixture.rotor, axis, 'slide').field;
    for (let i = 0; i < doubled.length; i++) doubled[i] = once[i] * 7.5;
    check('and the cost is normalised, so the size of the motion drops out',
      Math.abs(motionCost(network, doubled) - slide) < 1e-9,
      `${motionCost(network, doubled).toFixed(6)} vs ${slide.toFixed(6)}`);

    let refused = '';
    try { rigidMotion(network, fixture.rotor, axis, 'wobble'); } catch (error) {
      refused = error.message;
    }
    check('and a motion with no definition is refused',
      /not a motion/.test(refused), refused.slice(0, 50));
  }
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
  check('and its note says why the overlaps read low beside the costs, and where the same turn is asked properly',
    /divide by the whole one-sided field/.test(joint.note) && /`hinge`/.test(joint.note),
    joint.note.slice(joint.note.indexOf('They divide'), joint.note.indexOf('They divide') + 80));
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
  check('and a joint with no axis has no turn to read low, so its note does not explain one',
    !/divide by the whole one-sided field/.test(none.note), none.note.slice(0, 80));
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

/* --------------------------------------------------- morphing two states */

section('morphing between two states');

// A 30-residue helix, and the same helix with residues 16-30 swung 90 degrees
// about residue 15. That is a hinge: a real conformational difference, as
// against a rigid-body one, which is what a latch opening is.
function bentHelixPdb(n, bendFrom, degrees) {
  const points = [];
  for (let i = 0; i < n; i++) {
    const t = (i * 100 * Math.PI) / 180;
    points.push([2.3 * Math.cos(t), 2.3 * Math.sin(t), 1.5 * i]);
  }
  if (degrees) {
    const pivot = points[bendFrom - 1];
    const a = (degrees * Math.PI) / 180;
    for (let i = bendFrom; i < n; i++) {
      const dx = points[i][0] - pivot[0];
      const dz = points[i][2] - pivot[2];
      points[i] = [pivot[0] + dx * Math.cos(a) - dz * Math.sin(a), points[i][1],
        pivot[2] + dx * Math.sin(a) + dz * Math.cos(a)];
    }
  }
  return `${points.map((p, i) => `ATOM  ${String(i + 1).padStart(5)}  CA  ALA A`
    + `${String(i + 1).padStart(4)}    ${p[0].toFixed(3).padStart(8)}`
    + `${p[1].toFixed(3).padStart(8)}${p[2].toFixed(3).padStart(8)}`
    + '  1.00  0.00           C  ').join('\n')}\nTER\nEND\n`;
}

{
  const closed = parseStructure(bentHelixPdb(30, 15, 0), 'closed.pdb');
  const open = parseStructure(bentHelixPdb(30, 15, 90), 'open.pdb');
  const stem = [];
  closed.residues.forEach((res, index) => { if (res.seq <= 15) stem.push(index); });

  const pairing = pairStructures(closed, open, { on: stem });
  check('every residue pairs when the two states are one molecule',
    pairing.paired_residues === 30 && pairing.unpaired.from_count === 0
      && pairing.unpaired.to_count === 0,
    `${pairing.paired_residues} paired`);

  // Superposing on the half that is meant to hold still is what makes the
  // other half's motion a measurement rather than an artefact of the frame.
  check('superposing on the stem puts it exactly back, and the tip moves',
    pairing.rmsd < 1e-6 && pairing.max_displacement.distance > 30,
    `stem rmsd ${pairing.rmsd}, tip ${pairing.max_displacement.label} `
    + `moves ${pairing.max_displacement.distance} A`);

  // The same two structures superposed on everything instead: the motion is
  // smeared over the whole molecule and the stem is no longer still. This is
  // the mistake the `on` argument exists to prevent, so it is worth asserting
  // that it really is a different answer.
  const naive = pairStructures(closed, open);
  check('and superposing on everything instead smears the motion over all of it',
    naive.rmsd > pairing.rmsd && naive.max_displacement.distance
      < pairing.max_displacement.distance,
    `rmsd ${naive.rmsd} against ${pairing.rmsd}`);

  // The endpoints have to be the endpoints, or the slider is showing something
  // that is not either state.
  const start = morphInto(closed, open, pairing, 0);
  const end = morphInto(closed, open, pairing, 1);
  let worstEnd = 0;
  let worstStart = 0;
  for (let k = 0; k < pairing.atoms.from.length; k++) {
    const a = pairing.atoms.from[k];
    const b = pairing.atoms.to[k];
    worstEnd = Math.max(worstEnd, Math.hypot(end.x[a] - open.x[b], end.y[a] - open.y[b],
      end.z[a] - open.z[b]));
    // At zero it is the superposed closed state, so compare against that
    // rather than against the file: the frame has deliberately moved.
    worstStart = Math.max(worstStart, Math.abs(
      Math.hypot(start.x[a] - start.x[pairing.atoms.from[0]],
        start.y[a] - start.y[pairing.atoms.from[0]],
        start.z[a] - start.z[pairing.atoms.from[0]])
      - Math.hypot(closed.x[a] - closed.x[pairing.atoms.from[0]],
        closed.y[a] - closed.y[pairing.atoms.from[0]],
        closed.z[a] - closed.z[pairing.atoms.from[0]])));
  }
  check('at the far end every paired atom lands on its partner',
    worstEnd < 1e-4, `worst ${worstEnd.toExponential(1)} A`);
  check('and at the near end the closed state is rigid, only moved into the other frame',
    worstStart < 1e-3, `worst internal distance changed by ${worstStart.toExponential(1)} A`);

  // The honesty: a straight-line path is not a physical one, and the midpoint
  // is where it is least physical. Symmetric about the middle, and near zero at
  // both ends, because the endpoints are real structures.
  const at = (f) => strain(closed, open, pairing, f).worst_departure;
  check('a straight-line morph strains the chain most at its midpoint',
    at(0.5) > at(0.25) && at(0.25) > at(0) && at(0.5) > 1,
    `${at(0)} → ${at(0.25)} → ${at(0.5)} A off a 3.8 A bond`);
  check('and not at all at either end, because those are real structures',
    at(0) < 0.1 && at(1) < 0.1, `${at(0)} and ${at(1)}`);
  check('symmetrically, since the path is a straight line',
    Math.abs(at(0.25) - at(0.75)) < 1e-9, `${at(0.25)} against ${at(0.75)}`);

  // A pair of residues that are consecutive in numbering but nowhere near each
  // other is not a bond, and measuring how far it departs from 3.8 A would
  // report the gap as strain in every frame.
  // Residue 16 moved 90 A away without renumbering, so 15-16 and 16-17 are
  // consecutive in the file and nowhere near each other in space.
  const split = parseStructure(bentHelixPdb(30, 15, 0).split('\n').map((line) => (
    line.startsWith('ATOM') && Number(line.slice(22, 26)) === 16
      ? line.slice(0, 30) + (Number(line.slice(30, 38)) + 90).toFixed(3).padStart(8)
        + line.slice(38)
      : line)).join('\n'), 'split.pdb');
  const far = pairStructures(split, split);
  const report = strain(split, split, far, 0.5);
  check('consecutive numbering is not taken as proof of a bond',
    report.bonds_skipped > 0 && report.worst_departure < 0.1,
    `${report.bonds_checked} measured, ${report.bonds_skipped} skipped`);

  let refused = '';
  try {
    pairStructures(closed, parseStructure(
      bentHelixPdb(30, 15, 0).replace(/ A /g, ' Z '), 'other.pdb'));
  } catch (error) {
    refused = error instanceof MorphError ? error.message : `wrong type: ${error}`;
  }
  check('two structures that share no numbering are refused, not morphed',
    /nothing to morph between/.test(refused), refused.slice(0, 56) || 'morphed anyway');
}

// Three measurements on a pair of states that the pairing alone cannot make,
// and that decide whether a two-state design is a design at all.
{
  const closed = parseStructure(bentHelixPdb(40, 20, 0), 'closed.pdb');
  const open = parseStructure(bentHelixPdb(40, 20, 90), 'open.pdb');
  const stem = [];
  closed.residues.forEach((res, index) => { if (res.seq < 20) stem.push(index); });
  const pairing = pairStructures(closed, open, { on: stem });

  // The tail of this fixture was turned about residue 20 and otherwise left
  // alone, so fitting it on itself has to put it exactly back. That is the test
  // that separates a conformational change from a part that was carried -- and
  // the fixture is the carried case, which is what makes it the right assertion.
  const carried = rigidPart(closed, open, pairing, stem);
  check('a part turned and not otherwise changed fits itself exactly',
    carried.fit_rmsd < 1e-6 && Math.abs(carried.rotation - 90) < 1e-3,
    `${carried.rotation} deg, fits itself to ${carried.fit_rmsd} A`);

  // The same test on a state whose tail really did change shape: bent at 30
  // rather than at 20, so the part past residue 20 is not the same piece of
  // geometry any more and no single rigid move takes one to the other.
  const kinked = parseStructure(bentHelixPdb(40, 30, 40), 'kinked.pdb');
  const changed = rigidPart(closed, kinked, pairStructures(closed, kinked, { on: stem }),
    stem);
  check('and a part that changed shape does not',
    changed.fit_rmsd > 1, `fits itself to ${changed.fit_rmsd} A`);

  // Two bodies meeting at a face have their centres about the sum of their
  // radii apart; a selection drawn through one body has two parts whose centres
  // nearly coincide. The second is what every one of the calcium-hinge designs
  // was, while being measured as though it were the first -- and the test has to
  // separate them, because `measure_interface` and `normal_modes` will both
  // answer about "the two domains" either way.
  const endToEnd = lobes(closed, pairing, stem);
  check('two parts meeting at a face are two lobes',
    endToEnd.separate === true,
    `centres ${endToEnd.separation} A apart, radii ${endToEnd.held_radius} `
    + `and ${endToEnd.moving_radius}`);

  const alternate = [];
  closed.residues.forEach((res, index) => { if (res.seq % 2) alternate.push(index); });
  const interleaved = lobes(closed, pairStructures(closed, open, { on: alternate }),
    alternate);
  check('and a selection drawn through one body is not',
    interleaved.separate === false,
    `centres ${interleaved.separation} A apart, radii ${interleaved.held_radius} `
    + `and ${interleaved.moving_radius}`);

  // TM-score: 1 against itself, and length-normalised, so the same rmsd on a
  // short chain and a long one do not read the same.
  const self = pairStructures(closed, closed);
  check('TM-score of a structure against itself is 1',
    tmScore(closed, closed, self).tm === 1);
  const fold = tmScore(closed, open, pairing);
  check('and a 90 degree hinge is no longer the same fold',
    fold.tm > 0.3 && fold.tm < 0.7, `TM ${fold.tm} with d0 ${fold.d0}`);
}

/* ------------------------------------------------------------ RFdiffusion3 */

console.log('\nRFdiffusion3 jobs');
{
  const atom = (serial, name, res, chain, seq, x, y, z, het = false, element = name[0]) =>
    (het ? 'HETATM' : 'ATOM  ') + String(serial).padStart(5) + ' '
    + (element.length === 2 ? name.padEnd(4) : ` ${name}`.padEnd(4)) + ' ' + res.padStart(3)
    + ` ${chain}${String(seq).padStart(4)}    `
    + [x, y, z].map((v) => v.toFixed(3).padStart(8)).join('')
    + '  1.00  0.00          ' + element.padStart(2);
  const protein = (chain, count, dx = 0, skip = []) => {
    const rows = [];
    for (let i = 1; i <= count; i++) {
      if (skip.includes(i)) continue;
      for (const [j, name] of ['N', 'CA', 'C', 'O', 'CB'].entries()) {
        rows.push(atom(rows.length + 1, name, 'ALA', chain, i, dx + 3.8 * i + 0.3 * j,
          1.1 * Math.sin(i) + 0.4 * j, 1.1 * Math.cos(i)));
      }
    }
    return rows;
  };
  const nucleic = (chain, count, start = 1) => {
    const rows = [];
    for (let i = 0; i < count; i++) {
      for (const [j, name] of ['P', "C1'", "O3'", "C3'", 'N7'].entries()) {
        rows.push(atom(rows.length + 1, name, 'DG', chain, start + i, 3.4 * i + 0.2 * j, 2 * j, 0));
      }
    }
    return rows;
  };
  const read = (...groups) => parseStructure([...groups.flat(), 'END'].join('\n') + '\n', 't.pdb');
  const at = (structure, chain, ...seqs) => structure.residues
    .filter((r) => structure.chains[r.chainIndex].id === chain && seqs.includes(r.seq))
    .map((r) => r.index);
  const build = (mode, structure, hotspots = [], extra = {}) => buildRfd3Spec({
    structure, label: 't', hotspots, mode, lengthMin: 60, lengthMax: 80, ...extra,
  });
  const refuses = (run, words) => {
    try { run(); return false; } catch (error) { return words.test(error.message); }
  };

  const target = read(protein('A', 24));
  const binder = build('binder', target, at(target, 'A', 10, 11));
  check('a binder spec names its engine, so the server reads the right tables',
    binder.engine === 'rfdiffusion3' && binder.kind === 'binder');
  check('its contig is commas, new chain first, with a break on its own',
    binder.binder.contigs === '60-80,/0,A7-14' || /^60-80,\/0,A\d+-\d+$/.test(binder.binder.contigs),
    binder.binder.contigs);
  check('the picked residues are both what was picked and what to aim at',
    binder.target.picked.join() === 'A10,A11' && binder.target.hotspots.join() === 'A10,A11');
  const gappy = read(protein('A', 24, 0, [12]));
  check('a missing residue is a chain break, because the model would bond across it',
    /A\d+-11,\/0,A13/.test(build('binder', gappy, at(gappy, 'A', 10)).binder.contigs),
    build('binder', gappy, at(gappy, 'A', 10)).binder.contigs);
  check('a binder with nothing picked is refused', refuses(() => build('binder', target),
    /three to six/));
  check('an unknown protocol is refused by name, not built as another',
    refuses(() => build('nonsense', target), /no protocol called nonsense/));

  const held = read(protein('A', 24),
    [atom(901, 'ZN', 'ZN', 'A', 101, 10, 4, 0, true, 'ZN'),
      atom(902, 'ZN', 'ZN', 'A', 102, 80, 4, 0, true, 'ZN'),
      atom(903, 'C1', 'LIG', 'A', 103, 14, 4, 0, true, 'C'),
      atom(904, 'O1', 'LIG', 'A', 103, 15, 4, 0, true, 'O')]);
  const one = build('ligand', held, at(held, 'A', 3), { ligand: 'ZN' });
  check('a name with two copies is the one nearest the pick, and the other is recorded',
    one.target.ligands.length === 1 && one.target.ligands[0].seq === 101
      && one.target.ligandDropped.join() === 'A102', JSON.stringify(one.target.ligands));
  check('and only it is in the file: no protein, no other ligand',
    !/ALA/.test(one.target.pdb) && !/LIG/.test(one.target.pdb)
      && one.target.pdb.split('\n').filter((l) => l.startsWith('HETATM')).length === 1);
  check('a star is every copy, and several names are several molecules',
    rfd3Ligands(held, [], 'ZN*,LIG').chosen.length === 3);
  check('a chain and number is that one', rfd3Ligands(held, [], 'A102').chosen[0].seq === 102);
  check('several copies with nothing picked is refused with the ways out',
    refuses(() => build('ligand', held, [], { ligand: 'ZN' }), /ZN\* for all of them/));
  check('what is on screen maps to what is in the file',
    one.target.ligandMap.A101 && one.target.ligand === one.target.ligandMap.A101,
    JSON.stringify(one.target.ligandMap));
  check('a pick around a ligand only says which copy, and is not sent as residues',
    one.target.picked.length === 0);

  const site = build('enzyme', held, at(held, 'A', 3, 4, 9), { ligand: 'LIG' });
  check('an active site has no contig: where it falls in the sequence is the model’s',
    site.binder.contigs === '' && site.target.picked.join() === 'A3,A4,A9');
  const motif = build('motif', target, at(target, 'A', 8, 9, 10, 14));
  check('an indexed motif threads its pieces with new protein between',
    /^(\d+-\d+),A8-10,\1,A14,\1$/.test(motif.binder.contigs), motif.binder.contigs);

  const axle = read(protein('A', 24), protein('B', 24, 120));
  const rotor = build('rotor', axle, at(axle, 'A', 1), { options: { symmetry: 'C5' } });
  check('a ring is built around the whole of the chains that were picked',
    rotor.binder.contigs === '60-80,/0,A1-24', rotor.binder.contigs);
  check('about an axis measured from them, which says what it is',
    Math.abs(Math.abs(rotor.target.axis.direction[0]) - 1) < 0.05
      && /no symmetry of its own/.test(rotor.target.axis.from),
    JSON.stringify(rotor.target.axis));
  check('and the axle’s residues are not hotspots', rotor.target.hotspots.length === 0);
  const ring = (() => {
    const rows = [];
    for (let k = 0; k < 3; k++) {
      const angle = (2 * Math.PI * k) / 3;
      for (let i = 1; i <= 12; i++) {
        for (const [j, name] of ['N', 'CA', 'C', 'O', 'CB'].entries()) {
          const x = 12 + 1.5 * Math.sin(1.7 * i) + 0.4 * j;
          const y = 1.5 * Math.cos(1.7 * i) + 0.2 * j;
          rows.push(atom(rows.length + 1, name, 'ALA', 'ABC'[k], i,
            x * Math.cos(angle) - y * Math.sin(angle),
            x * Math.sin(angle) + y * Math.cos(angle), 1.5 * i + 0.1 * j));
        }
      }
    }
    return read(rows);
  })();
  const onRing = build('rotor', ring, [], { options: { symmetry: 'C4' } });
  check('an axle with symmetry is turned about its own axis',
    onRing.target.axis.fold === 3 && Math.abs(Math.abs(onRing.target.axis.direction[2]) - 1) < 1e-3,
    JSON.stringify(onRing.target.axis));

  const dna = read(nucleic('A', 8), nucleic('B', 8, 9));
  check('against nucleic acid the strands come first, as upstream write it',
    build('nucleic', dna).binder.contigs === 'A1-8,/0,B9-16,/0,60-80',
    build('nucleic', dna).binder.contigs);
  check('and protein is not mistaken for it',
    refuses(() => build('nucleic', target), /no DNA or RNA/));
  check('a protocol that designs from nothing needs nothing loaded',
    build('monomer', null).target.pdb === '' && build('symmetric', null).binder.contigs === '');
  check('a cyclic peptide can be free, or against a pick',
    build('macrocycle', target).target.pdb === ''
      && build('macrocycle', target, at(target, 'A', 10)).binder.contigs.startsWith('60-80,/0,A'));
  const two = read(protein('A', 12), protein('B', 12, 4));
  const vary = build('partial', two, at(two, 'B', 5));
  check('partial diffusion sends the chain that varies whole, and its neighbour as context',
    vary.target.spans.some((s) => s.chain === 'B' && s.from === 1 && s.to === 12)
      && vary.target.spans.some((s) => s.chain === 'A'),
    JSON.stringify(vary.target.spans.map((s) => [s.chain, s.from, s.to])));
  check('redesign keeps every residue, as fixed pieces',
    build('redesign', two).binder.contigs === 'A1-12,/0,B1-12', build('redesign', two).binder.contigs);

  const drawn = { centre: [1, 2, 3], shape: 'box' };
  check('a drawn shape is where a binder goes, because this engine can be told',
    build('binder', target, at(target, 'A', 10), { volume: drawn }).run.oriToken === '1,2,3');
  check('an origin that was typed wins over it',
    build('binder', target, at(target, 'A', 10),
      { volume: drawn, options: { oriToken: '9,9,9' } }).run.oriToken === '9,9,9');
  check('and around a ligand the origin is the ligand',
    build('ligand', held, [], { ligand: 'LIG', volume: drawn }).run.oriToken === undefined);
  check('every protocol says what it needs',
    Object.values(RFD3_MODE_NEEDS).every((n) => n.target && n.hotspots && n.ligand && n.site));
  check('a contig no protocol has is empty rather than another’s',
    rfd3ContigsFor('monomer', [], [], 60, 80) === '');
  check('a free-form override is refused: there is nothing for it to be',
    refuses(() => build('monomer', null, [], { options: { extra: ['a=b'] } }), /no free-form/));
  const long = structuredClone ? build('binder', read(protein('A', 24)), [9]) : null;
  check('the spec is plain data, so it can be queued', !long || JSON.stringify(long).length > 100);
}

{
  console.log('\nchains typed for a prediction');
  const read = (text) => parseEntities(text);
  check('a plain FASTA is a protein', read('>x\nacd\nef').entities[0].sequence === 'ACDEF'
    && read('>x\nacd').entities[0].type === 'protein');
  check('and so is a bare sequence', read('ACDE').entities[0].sequence === 'ACDE');
  const many = read('>protein copies=2 cyclic\nACD\n>rna\nACGU\n>ligand smiles\nCCO').entities;
  check('copies and a closed ring are read off the header',
        many[0].copies === 2 && many[0].cyclic === true);
  check('a ligand keeps its case, because SMILES has one', many[2].smiles === 'CCO'
        && read('>ligand smiles\nc1ccccc1').entities[0].smiles === 'c1ccccc1');
  check('a ligand that does not say how it is named is asked',
        read('>ligand\nCCO').problems.length === 1);
  check('an empty chain is a problem and not a job', read('>protein\n').problems.length === 1);
  check('and an empty box is neither', !read('').problems.length && !read('').entities.length);
}

{
  console.log('\nwhat chooses the sequence');
  const plain = { folder: 'auto', foldWith: 'binder', sequencer: 'auto', noise: '', sideChains: false,
                  model: 'ec2' };
  check('a panel that says nothing sends nothing, so an older job is the job it was',
        Object.keys(sequencerSettings(plain)).length === 0);
  check('and so does one from before there was a choice at all',
        Object.keys(sequencerSettings({ folder: 'auto', model: 'ec2' })).length === 0);
  check('naming LigandMPNN sends the name and nothing else while nothing else is set',
        JSON.stringify(sequencerSettings({ ...plain, sequencer: 'ligandmpnn' }))
          === '{"sequencer":"ligandmpnn"}');
  const full = sequencerSettings({ ...plain, sequencer: 'ligandmpnn', noise: 0.2, sideChains: true });
  check('its noise and its side-chain context go with it, as numbers and booleans',
        full.noise === 0.2 && full.sideChains === true && full.sequencer === 'ligandmpnn',
        JSON.stringify(full));
  check('the default noise typed in as a number is still a number that was said',
        sequencerSettings({ ...plain, sequencer: 'ligandmpnn', noise: 0.1 }).noise === 0.1);
  check('an empty noise box is not nought', !('noise' in sequencerSettings(
        { ...plain, sequencer: 'ligandmpnn', noise: '' })));
  check('ProteinMPNN sends its name and none of LigandMPNN’s, even if they are still set',
        JSON.stringify(sequencerSettings({ ...plain, sequencer: 'proteinmpnn', noise: 0.3, sideChains: true }))
          === '{"sequencer":"proteinmpnn"}');
  check('and left to choose it sends none of them either, so a leftover cannot reach a job',
        Object.keys(sequencerSettings({ ...plain, sequencer: 'auto', noise: 0.3, sideChains: true })).length === 0);
  check('every noise the panel offers is a checkpoint, and 0.1 is the default',
        JSON.stringify(LIGANDMPNN_NOISE) === '[0.05,0.1,0.2,0.3]');

  const machine = { fold_needs: ['proteinmpnn', 'esmfold'] };
  check('stage two needs what it always did, with nothing said',
        JSON.stringify(foldNeeds(plain, machine)) === JSON.stringify(['proteinmpnn', 'esmfold']),
        JSON.stringify(foldNeeds(plain, machine)));
  check('Boltz-1 asked for by name is ProteinMPNN and Boltz-1',
        JSON.stringify(foldNeeds({ ...plain, folder: 'boltz1' }, machine)) === JSON.stringify(FOLDER_NEEDS.boltz1));
  check('LigandMPNN named replaces ProteinMPNN in what is fetched, and nothing else',
        JSON.stringify(foldNeeds({ ...plain, sequencer: 'ligandmpnn', folder: 'boltz1' }, machine))
          === JSON.stringify(['ligandmpnn', 'boltz1']));
  check('against the target is Boltz-1 whatever the folder says, with LigandMPNN too',
        JSON.stringify(foldNeeds({ ...plain, sequencer: 'ligandmpnn', foldWith: 'complex', folder: 'esmfold' }, machine))
          === JSON.stringify(['ligandmpnn', 'boltz1']));
  check('and left to choose, the panel does not guess: it names ProteinMPNN as it always did',
        foldNeeds({ ...plain, sequencer: 'auto' }, machine).includes('proteinmpnn'));
  check('the machine’s own answer is used when the folder is left open, with LigandMPNN swapped in',
        JSON.stringify(foldNeeds({ ...plain, sequencer: 'ligandmpnn' }, { fold_needs: ['proteinmpnn', 'boltz1'] }))
          === JSON.stringify(['ligandmpnn', 'boltz1']));
  check('and the machine’s list is not changed by being asked',
        JSON.stringify(machine.fold_needs) === JSON.stringify(['proteinmpnn', 'esmfold']));

  const here = ['mock', 'rfd3', 'ligandmpnn'];
  const abilities = { mock: { fold: true, sequence: true }, rfd3: { fold: false, sequence: false },
                      ligandmpnn: { fold: false, sequence: true } };
  const go = (design, runners = here, said = abilities) => sequenceModel(design, runners, said);
  check('a design drawn on this machine is sequenced by LigandMPNN on this machine',
        go({ model: 'rfd3', sequencer: 'auto' }) === 'ligandmpnn');
  check('and so when LigandMPNN is named',
        go({ model: 'rfd3', sequencer: 'ligandmpnn' }) === 'ligandmpnn');
  check('but ProteinMPNN named is not sent to a runner that does not have it',
        go({ model: 'rfd3', sequencer: 'proteinmpnn' }) === 'rfd3');
  check('a runner that folds keeps its job: the check is the point of stage two',
        go({ model: 'ec2', sequencer: 'auto' }, ['ec2', 'ligandmpnn'], { ec2: { fold: true } }) === 'ec2');
  check('the mock is not asked for LigandMPNN’s answer, which it would invent',
        go({ model: 'mock', sequencer: 'ligandmpnn' }) === 'ligandmpnn'
        && go({ model: 'mock', sequencer: 'auto' }) === 'mock');
  check('nothing changes where the server has no such runner',
        go({ model: 'rfd3', sequencer: 'ligandmpnn' }, ['mock', 'rfd3']) === 'rfd3'
        && go({ model: 'ec2', sequencer: 'ligandmpnn' }, []) === 'ec2');
  check('a server too old to say what its runners do is asked by name',
        go({ model: 'rfd3', sequencer: 'auto' }, here, null) === 'ligandmpnn'
        && go({ model: 'cloud', sequencer: 'auto' }, ['cloud', 'ligandmpnn'], null) === 'cloud');
  check('and the runner that is already the one is left alone',
        go({ model: 'ligandmpnn', sequencer: 'auto' }) === 'ligandmpnn');

  // The panel itself imports three.js and cannot be run here, so what is held is that
  // it is wired to the functions above and does not do these things its own way.
  const app = readFileSync(join(root, 'web/src/app.js'), 'utf8');
  const panel = readFileSync(join(root, 'web/src/ui/design.js'), 'utf8');
  check('every fold the panel sends carries the sequencer settings, through one function',
        /foldCheck\(\) \{[\s\S]*?sequencerSettings\(this\.design\)[\s\S]*?\n  \}/.test(app));
  check('and the sequence button asks where it goes before it posts',
        /foldDesign\([^)]*\) \{\s*const response = await api\.post\([^,]+,\s*\{[^}]*sequenceModel\(this\.design, this\.runners, this\.runnerAbilities\)/
          .test(app));
  check('the weights it waits for are the ones foldNeeds says, not a copy of them',
        /kind === 'fold'\s*\? foldNeeds\(this\.design, machine\)/.test(app)
        && !/boltz1: \['proteinmpnn', 'boltz1'\]/.test(app));
  check('the panel remembers which runners the server has and what they do',
        /app\.runners = runners/.test(panel) && /app\.runnerAbilities = health\.runner_abilities/.test(panel));
  check('and draws LigandMPNN’s settings only when it is the one named',
        /ligandRow\.hidden = app\.design\.sequencer !== 'ligandmpnn'/.test(panel));

  // A structure that is on screen can be sequenced, not only a backbone a job drew.
  // It is the route the agent's `fold_design file=...` takes, with the same
  // settings, so LigandMPNN is reachable for a protein with a ligand bound.
  const loaded = /async foldStructure\([^)]*\) \{[\s\S]*?\n  \}\n/.exec(app);
  check('the panel can sequence a loaded structure, through POST /fold',
        Boolean(loaded) && /api\.post\('fold',/.test(loaded[0]));
  check('with the sequencer settings, the runner and the scoring a finished backbone gets',
        Boolean(loaded) && /\.\.\.this\.foldCheck\(\)/.test(loaded[0])
        && /\.\.\.this\.foldScoring\(\)/.test(loaded[0])
        && /sequenceModel\(this\.design, this\.runners, this\.runnerAbilities\)/.test(loaded[0]));
  check('and only a hold or a tie that was asked for',
        Boolean(loaded) && /String\(hold \|\| ''\)\.trim\(\) \? \{ hold:/.test(loaded[0])
        && /tie \? \{ tied: true \}/.test(loaded[0]));
  check('a server too old to have the route is told to restart, as for a finished backbone',
        Boolean(loaded) && /no route/.test(loaded[0]) && /restart it/.test(loaded[0]));
  check('the hold from a selection is protein residues only, so a haem is never "held"',
        /selectionAsHold\(view\) \{[\s\S]*?res\.kind !== Kind\.PROTEIN\) continue/.test(app));
  check('the section offers it, and refuses an empty selection by saying so',
        /sequence what is loaded/.test(panel) && /app\.foldStructure\(view,/.test(panel)
        && /Select some protein residues on that structure first/.test(panel));
  check('and the hint no longer says a design must be run first',
        !/'Run a design first —/.test(panel));
}

/* ------------------------------------------- saying what is happening */

{
  section('A job somebody else sent is seen, and says what it is doing');

  const { createJobWatch, WATCH_MS } = await import('../web/src/job-watch.js');
  const { activitySection, describeActivity, describeOutcome } = await import(
    '../web/src/ui/activity.js');

  // Timers by hand: `run` fires the one that is waiting and says how long it
  // was to have waited.
  const rig = ({ hosted = false } = {}) => {
    const r = { server: [], local: [], asked: 0, hidden: false, signedIn: true, status: 200 };
    const waiting = new Map();
    let next = 0;
    r.watch = createJobWatch({
      refresh: async () => {
        r.asked += 1;
        if (r.status === 200) r.local = r.server.slice();
        return r.status;
      },
      jobs: () => r.local,
      hosted: () => hosted,
      worthAsking: () => r.signedIn,
      hidden: () => r.hidden,
      setTimer: (fn, ms) => { waiting.set(++next, { fn, ms }); return next; },
      clearTimer: (id) => { waiting.delete(id); },
    });
    r.pending = () => waiting.size;
    r.run = async () => {
      const [[id, timer]] = [...waiting];
      waiting.delete(id);
      await timer.fn();
      return timer.ms;
    };
    r.wait = () => [...waiting.values()][0].ms;
    return r;
  };

  const w = rig();
  w.watch.soon();
  await w.run();
  check('an idle page goes on asking', w.pending() === 1 && w.wait() === WATCH_MS.idle);
  w.server = [{ id: 'a', status: 'running' }];       // sent by Bob, not by this page
  await w.run();
  check('so a job this page never sent turns up', w.local.length === 1);
  check('and it is then watched closely', w.wait() === WATCH_MS.busyLocal);
  w.watch.soon(1500); w.watch.soon(1500); w.watch.soon();
  check('asking to look sooner never starts a second chain', w.pending() === 1);
  w.server = [{ id: 'a', status: 'done' }];
  await w.run();
  check('a finished job slows it down without stopping it',
        w.pending() === 1 && w.wait() === WATCH_MS.idle);

  const far = rig({ hosted: true });
  far.server = [{ id: 'a', status: 'queued' }];
  far.watch.soon();
  await far.run();
  check('a hosted API is asked less often, since each ask is billed',
        far.wait() === WATCH_MS.busyHosted && WATCH_MS.busyHosted > WATCH_MS.busyLocal);

  const away = rig();
  away.hidden = true;
  away.watch.soon();
  await away.run();
  check('a hidden tab with nothing running does not ask', away.asked === 0 && away.pending() === 1);
  away.local = [{ id: 'a', status: 'running' }];
  await away.run();
  check('a hidden tab with something running does', away.asked === 1);

  const out = rig();
  out.signedIn = false;
  out.watch.soon();
  await out.run();
  check('signed out, it waits without asking', out.asked === 0 && out.pending() === 1);

  const lost = rig();
  lost.status = 0;
  lost.watch.soon();
  await lost.run();
  check('a server that did not answer is asked again', lost.pending() === 1);

  const none = rig();
  none.status = 404;
  none.watch.soon();
  await none.run();
  check('a page with no job routes behind it stops', none.pending() === 0);

  // The record DynamoDB held on 30 Nov 2026, while the Design tab showed nothing.
  const placer = {
    id: '1b747ed0151b4fa7b7c0b5e6a20581c1', kind: 'placer', status: 'running',
    progress: 0, total: 3, created: 1000, elapsed: 396,
    source: { file: 'ca_hinge_terminal_outer' },
    stage: 'downloading the model software this job needs, about 22 GB, once per machine',
  };
  const card = { state: 'ready', gpu_name: 'Tesla T4', models: [] };
  const pulling = describeActivity(placer, { jobs: [placer], machine: card });
  check('the image download is said in words, with the model it is for',
        /PLACER/.test(pulling.title) && /22 GB, once per machine\.$/.test(pulling.phase));
  check('it claims no percentage, because nothing counted one',
        pulling.fraction === null && /no percentage/.test(pulling.note) && !pulling.count);
  check('and says the machine is there', /Tesla T4.*reporting/.test(pulling.live) && !pulling.warn);

  const fetching = describeActivity(
    { ...placer, stage: 'fetching the models this job needs' },
    { jobs: [], machine: { ...card, models: [
      { id: 'placer', label: 'PLACER', state: 'downloading', bytes: 5e8, total: 2e9 }] } });
  check('a model download shows the share the machine counted',
        fetching.fraction === 0.25 && /PLACER: 500 MB of 2\.0 GB/.test(fetching.count));

  const sampling = describeActivity(
    { ...placer, kind: 'binder', stage: 'design 2 of 4: step 25 of 50' }, { machine: card });
  check('diffusion steps become a share of the whole run', sampling.fraction === 0.375);

  const queued = { ...placer, status: 'queued', stage: '' };
  const booting = describeActivity(queued, {
    jobs: [queued],
    machine: { state: 'booting', stage: 'pulling the model image', step: 3, steps: 4 } });
  check('a queued job says which boot step it is waiting on',
        /Step 3 of 4: pulling the model image/.test(booting.phase) && booting.fraction === 0.75);
  const behind = describeActivity(queued,
    { jobs: [{ id: 'ffffffff00', status: 'running' }, queued], machine: card });
  check('or which job it is behind', /#ffffffff is running/.test(behind.phase));
  const cpu = describeActivity(queued, {
    jobs: [queued], machine: { state: 'gone', cpu: { state: 'booting', stage: 'starting' } } });
  check('a machine with no card counts as one on its way',
        /Waiting for the machine to start/.test(cpu.phase));

  const orphan = describeActivity(placer, { machine: { state: 'gone' } });
  check('a running job with no machine reporting is called out', /may be stuck/.test(orphan.warn));
  check('but not on a copy with no shared machine, or when it cannot be seen',
        !describeActivity(placer, { machine: null }).warn);
  check('a failure keeps its reason',
        /KeyError/.test(describeOutcome({ ...placer, status: 'failed', error: "KeyError: 'N'" }).error));

  // The section itself, in just enough DOM.
  const { install } = await import('./fake_dom.mjs');
  install();
  const heard = {};
  const app = {
    jobs: [], machine: card, machineReach: { ok: true }, jobsSeen: 0,
    on: (name, fn) => { (heard[name] = heard[name] || []).push(fn); },
  };
  const emit = () => heard.design.forEach((fn) => fn());
  let clock = 1396e3;
  const node = activitySection(app, { now: () => clock });
  check('with nothing running the section is not there', node.hidden === true);

  // The ticker is real; every redraw that ends with nothing busy clears it.
  app.jobs = [placer];
  emit();
  const text = () => node.textContent;
  check('a job appears with its phase and how long since it was sent',
        node.hidden === false && /about 22 GB/.test(text()) && /6m36s/.test(text()));
  const first = node.querySelector('.now-job');
  app.jobs = [{ ...placer, stage: 'fetching the models this job needs' }];
  emit();
  check('a redraw keeps the same nodes, so the moving bar does not restart',
        node.querySelector('.now-job') === first && /Fetching the models/.test(text()));

  const waitingJobs = ['c', 'b'].map((id) => ({ id, kind: 'binder', status: 'queued' }));
  app.jobs = [...waitingJobs, ...app.jobs];
  emit();
  check('jobs behind the running one are counted, not stacked up',
        node.querySelectorAll('.now-job').length === 1 && /2 more waiting\./.test(text()));

  app.jobs = [{ ...placer, status: 'done', elapsed: 540, designs: [{}, {}, {}] }];
  emit();
  check('when it finishes it says so instead of vanishing',
        node.hidden === false && /finished after 9m00s, 3 models/.test(text()));
  node.querySelectorAll('.btn').find((b) => /Dismiss/.test(b.textContent)).fire('click');
  check('and goes away when dismissed', node.hidden === true);

  const old = activitySection(
    { ...app, jobs: [{ ...placer, status: 'done' }] }, { now: () => clock });
  check('a job that was already over when the page opened is not announced', old.hidden === true);

  // Wiring, held by reading: app.js imports three.js and cannot be run here.
  const appSource = readFileSync(join(root, 'web/src/app.js'), 'utf8');
  const panelSource = readFileSync(join(root, 'web/src/ui/design.js'), 'utf8');
  check('the panel starts the watch when it is built', /app\.followJobs\(\);/.test(panelSource));
  check('the job list redraws only on news, so asking often closes nothing',
        /if \(said !== this\.jobsSaid\) \{[\s\S]{0,80}this\.emit\('design'\)/.test(appSource));
  check('and the section is put first in the Design tab',
        /container\.append\(happening,/.test(panelSource));
}

/* ------------------------------------- the bench test of a coupled hinge

   Two sources of geometry here, and the labels say which is which. The
   SYNTHETIC hinge is two straight runs of residues either side of a pivot with
   a zinc between two aspartates: it exercises the arithmetic and it is not a
   protein, so a separable pair found in it is a statement about this code and
   about nothing else. Calmodulin is real, has real calcium sites, and has ONE
   state, so it cannot produce a separable pair at all -- it is here for the
   shell, the burial, the donors and the refusals.                           */

section('coupling_plan: what a reporter pair would read, and what is not computed');
{
  // A synthetic two-lobe hinge. `angle` turns lobe two about the pivot, which
  // is the hinge; `jitter` is a deterministic wobble, standing in for samples
  // of one condition; `renumber` shifts the numbering, to check that a
  // prediction is PAIRED rather than looked up by number.
  const hinge = (options = {}) => {
    const {
      angle = 15, ion = true, jitter = 0, seed = 1, renumber = 0, chain = 'A', lobe = 12,
    } = options;
    let state = (seed * 2654435761) % 2147483647;
    const noise = () => {
      state = (state * 48271) % 2147483647;
      return ((state / 2147483647) - 0.5) * 2 * jitter;
    };
    const lines = ['HEADER    SYNTHETIC HINGE'];
    const donorOxygen = [];
    let serial = 0;
    const atom = (name, resName, seq, element, p) => {
      if (name === 'OD1') donorOxygen.push(p);
      serial++;
      lines.push(`ATOM  ${String(serial).padStart(5)} ${name.padEnd(4)} ${resName.padEnd(3)} `
        + `${chain}${String(seq + renumber).padStart(4)}    `
        + `${(p[0] + noise()).toFixed(3).padStart(8)}${(p[1] + noise()).toFixed(3).padStart(8)}`
        + `${(p[2] + noise()).toFixed(3).padStart(8)}  1.00  0.00          `
        + `${element.padStart(2)}  `);
    };
    const PIVOT = [4, 0, 0];
    const turn = (p, degrees) => {
      const t = (degrees * Math.PI) / 180;
      const dx = p[0] - PIVOT[0];
      const dy = p[1] - PIVOT[1];
      return [PIVOT[0] + dx * Math.cos(t) - dy * Math.sin(t),
              PIVOT[1] + dx * Math.sin(t) + dy * Math.cos(t), p[2]];
    };
    const backbone = (seq, resName, ca, rotate) => {
      const place = (offset) => {
        const p = [ca[0] + offset[0], ca[1] + offset[1], ca[2] + offset[2]];
        return rotate ? turn(p, angle) : p;
      };
      atom('N', resName, seq, 'N', place([-1.2, 0.5, 0]));
      atom('CA', resName, seq, 'C', place([0, 0, 0]));
      atom('C', resName, seq, 'C', place([1.2, 0.5, 0]));
      atom('O', resName, seq, 'O', place([1.4, 0.6, 1.1]));
      if (resName !== 'GLY') atom('CB', resName, seq, 'C', place([0, -1.5, 0.2]));
    };
    for (let i = 1; i <= lobe; i++) {
      backbone(i, i === lobe ? 'ASP' : (i % 3 === 0 ? 'SER' : 'LEU'),
               [-(lobe - i) * 3.8, 0, 0], false);
      if (i === lobe) {
        atom('CG', 'ASP', i, 'C', [1.0, -2.6, 0.2]);
        atom('OD1', 'ASP', i, 'O', [2.4, -1.1, 0.2]);
        atom('OD2', 'ASP', i, 'O', [1.2, -3.8, 0.2]);
      }
    }
    for (let j = 51; j <= 50 + lobe; j++) {
      backbone(j, j === 51 ? 'ASP' : (j % 4 === 0 ? 'THR' : 'ALA'),
               [PIVOT[0] + (j - 50) * 3.8, 0, 0], true);
      if (j === 51) {
        atom('CG', 'ASP', j, 'C', turn([PIVOT[0] + 3.8 + 1.0, -2.6, 0.2], angle));
        atom('OD1', 'ASP', j, 'O', turn([PIVOT[0] + 3.8 - 1.9, -1.1, 0.2], angle));
        atom('OD2', 'ASP', j, 'O', turn([PIVOT[0] + 3.8 + 1.2, -3.8, 0.2], angle));
      }
    }
    if (ion) {
      const at = [0, 1, 2].map((k) => (donorOxygen[0][k] + donorOxygen[1][k]) / 2);
      serial++;
      lines.push(`HETATM${String(serial).padStart(5)} ZN   ZN  ${chain} 301    `
        + `${at[0].toFixed(3).padStart(8)}${at[1].toFixed(3).padStart(8)}`
        + `${at[2].toFixed(3).padStart(8)}  1.00  0.00          ZN  `);
    }
    lines.push('END');
    return lines.join('\n');
  };

  const CLOSED = 15;
  const OPEN = 105;
  const sample = (condition, expect, angle, ion, seed, extra = {}) => ({
    condition,
    expect,
    name: `${condition}-${seed}`,
    structure: { text: hinge({ angle, ion, jitter: 0.25, seed, ...extra }), name: `${seed}.pdb` },
  });
  const plan = (changes = {}) => {
    const request = {
      states: [
        { name: 'closed', structure: { text: hinge({ angle: CLOSED, ion: true }), name: 'closed.pdb' } },
        { name: 'open', structure: { text: hinge({ angle: OPEN, ion: false }), name: 'open.pdb' } },
      ],
      predictions: [
        sample('zinc', 'closed', CLOSED, true, 1),
        sample('zinc', 'closed', CLOSED + 1, true, 2),
        sample('zinc', 'closed', CLOSED - 1, true, 3),
        sample('apo', 'open', OPEN, false, 4),
        sample('apo', 'open', OPEN - 2, false, 5),
        sample('apo', 'open', OPEN + 2, false, 6),
      ],
      ion: 'ZN',
      across: 'resi 1-12',
      hold_still: 'resi 1-12',
      r0: 54,
      reach: 10,
      kd_tolerance_fold: 3,
      ...changes,
    };
    for (const key of Object.keys(changes)) {
      if (changes[key] === undefined) delete request[key];
    }
    return request;
  };
  const refusalOf = (changes) => {
    try { ACTIONS.coupling_plan(plan(changes)); return ''; }
    catch (error) { return error.message; }
  };

  // The arithmetic, before anything is read off it.
  const half = 1 / (1 + (54 / 54) ** 6);
  check('transfer efficiency is a half at r0, by construction', half === 0.5);

  const good = ACTIONS.coupling_plan(plan());
  const best = good.pairs[0];
  check('SYNTHETIC: a two-state hinge gives a separable reporter pair',
        best.separable === true && best.efficiency_gap > 0.1,
        `${best.pair.join('/')} gap ${best.efficiency_gap}`);
  check('and it spans the boundary rather than sitting on one lobe',
        best.residues[0].side === 'in' && best.residues[1].side === 'out');
  check('each condition comes back as a RANGE of efficiency, never one value',
        Object.values(best.per_condition).every((entry) => Array.isArray(entry.efficiency)
          && entry.efficiency.length === 2 && entry.efficiency[0] <= entry.efficiency[1]));
  check('the ranges are widened by `reach` before the gap is taken',
        best.per_condition.zinc.r_widened[0]
          === Math.round((best.per_condition.zinc.r.min - 10) * 100) / 100
        && best.per_condition.zinc.r_widened[1]
          === Math.round((best.per_condition.zinc.r.max + 10) * 100) / 100);
  check('the ion is read from the state that holds it, and the other is the apo one',
        good.states.holo === 'closed' && good.states.apo === 'open'
        && good.conditions.holo === 'zinc' && good.conditions.apo === 'apo');
  check('the shell is reported as spanning, which is what makes it a conditional staple',
        good.shell.spans === true && good.shell.donors_inside > 0
        && good.shell.donors_elsewhere > 0);
  check('the control pair comes out of `hold_still` and does not separate',
        good.control_pair && good.control_pair.separable === false
        && good.control_pair.must_not_separate === true
        && /nearest r0/.test(good.control_pair.chosen_by),
        good.control_pair && good.control_pair.pair.join('/'));
  check('every candidate it turned down is counted by reason, not listed one by one',
        good.rejected.donates_to_the_ion === 2
        && good.rejected.inside_the_shell_clearance === 2
        && !Array.isArray(good.rejected),
        JSON.stringify(good.rejected));
  check('and the counts add up to what it did not use',
        good.candidates.considered - good.candidates.usable
          === Object.values(good.rejected).reduce((a, b) => a + b, 0));
  // The mutant and the readout must not be the same mutation, and the way that
  // is guaranteed is that a donor is never a candidate: so no reported pair,
  // and no control pair, can name one.
  const donorResidues = good.mutant.donors.map((row) => row.residue);
  check('no reported pair, and no control pair, is a residue the mutant would remove',
        donorResidues.length === 2
        && good.pairs.every((pair) => pair.pair.every((end) => !donorResidues.includes(end)))
        && good.control_pair.pair.every((end) => !donorResidues.includes(end)),
        donorResidues.join(', '));

  // The pessimistic reading, in three ways it can go.
  const swallowed = ACTIONS.coupling_plan(plan({ reach: 40 }));
  check('a dye reach that swallows the motion is NOT separable, and says by how much',
        swallowed.pairs[0].separable === false
        && swallowed.pairs[0].efficiency_overlap > 0
        && swallowed.candidates.separable_pairs === 0,
        `overlap ${swallowed.pairs[0].efficiency_overlap}`);
  const flat = ACTIONS.coupling_plan(plan({ r0: 8 }));
  check('a wide distance change far above r0 is not separable either: E is flat there',
        flat.pairs[0].separable === false && flat.pairs[0].in_sensitive_range === false
        && flat.candidates.separable_pairs === 0,
        JSON.stringify(flat.pairs[0].per_condition.zinc.efficiency));
  check('and the flag says the gap would be arithmetic rather than a readout',
        (flat.pairs[0].flags || []).some((f) => /outside the range where E can be read/.test(f)));
  const sameTwice = ACTIONS.coupling_plan(plan({
    states: [
      { name: 'closed', structure: { text: hinge({ angle: CLOSED, ion: true }), name: 'closed.pdb' } },
      { name: 'open', structure: { text: hinge({ angle: CLOSED, ion: false }), name: 'open.pdb' } },
    ],
    predictions: [
      sample('zinc', 'closed', CLOSED, true, 1),
      sample('zinc', 'closed', CLOSED, true, 2),
      sample('zinc', 'closed', CLOSED, true, 3),
      sample('apo', 'open', CLOSED, false, 4),
      sample('apo', 'open', CLOSED, false, 5),
      sample('apo', 'open', CLOSED, false, 6),
    ],
  }));
  check('the same structure twice separates nothing',
        sameTwice.candidates.separable_pairs === 0
        && sameTwice.pairs.every((pair) => pair.separable !== true));

  const thin = ACTIONS.coupling_plan(plan({
    predictions: [sample('zinc', 'closed', CLOSED, true, 1), sample('apo', 'open', OPEN, false, 4)],
  }));
  check('one sample a condition is not a range: separable is null, with the reason',
        thin.pairs[0].separable === null
        && /under `min_samples`/.test(thin.pairs[0].separable_withheld)
        && thin.candidates.separable_pairs === 0);

  const wrongWay = ACTIONS.coupling_plan(plan({
    predictions: [
      sample('zinc', 'closed', OPEN, true, 1),
      sample('zinc', 'closed', OPEN - 2, true, 2),
      sample('zinc', 'closed', OPEN + 2, true, 3),
      sample('apo', 'open', CLOSED, false, 4),
      sample('apo', 'open', CLOSED + 1, false, 5),
      sample('apo', 'open', CLOSED - 1, false, 6),
    ],
  }));
  check('predictions that land on the wrong state make nothing separable',
        wrongWay.predictions_select_states.all === false
        && wrongWay.pairs.every((pair) => pair.separable === null)
        && /do not select their own states/.test(wrongWay.pairs[0].separable_withheld));
  check('and the count agrees with the pairs, so neither can be quoted against the other',
        wrongWay.candidates.separable_pairs === 0);

  check('a prediction numbered differently is refused, not measured on the wrong residues',
        /cannot be paired/.test(refusalOf({
          predictions: [
            sample('zinc', 'closed', CLOSED, true, 1, { renumber: 500 }),
            sample('zinc', 'closed', CLOSED, true, 2),
            sample('zinc', 'closed', CLOSED, true, 3),
            sample('apo', 'open', OPEN, false, 4),
            sample('apo', 'open', OPEN, false, 5),
            sample('apo', 'open', OPEN, false, 6),
          ],
        })) && /residue numbering/.test(refusalOf({
          predictions: [
            sample('zinc', 'closed', CLOSED, true, 1, { renumber: 500 }),
            sample('zinc', 'closed', CLOSED, true, 2),
            sample('zinc', 'closed', CLOSED, true, 3),
            sample('apo', 'open', OPEN, false, 4),
            sample('apo', 'open', OPEN, false, 5),
            sample('apo', 'open', OPEN, false, 6),
          ],
        })));

  // The three numbers with no default, and the two selections.
  check('`r0` missing is refused by name, and says why it cannot be defaulted',
        /`r0` is the Förster distance/.test(refusalOf({ r0: undefined }))
        && /NO DEFAULT/.test(refusalOf({ r0: undefined })));
  check('a dye pair by NAME is refused rather than looked up in a table nobody read',
        /is a number, not "Cy3\/Cy5"/.test(refusalOf({ r0: 'Cy3/Cy5' }))
        && /ships no dye table/.test(refusalOf({ r0: 'Cy3/Cy5' })));
  check('`reach` missing is refused, as the whole allowance for the C-beta proxy',
        /`reach` is how far the dye can sit/.test(refusalOf({ reach: undefined }))
        && /NO DEFAULT/.test(refusalOf({ reach: undefined })));
  check('`kd_tolerance_fold` missing is refused, and named as the acceptance criterion',
        /acceptance criterion/.test(refusalOf({ kd_tolerance_fold: undefined })));
  check('and a tolerance under one is refused as a titration nobody has run',
        /at least 1/.test(refusalOf({ kd_tolerance_fold: 0.5 })));
  check('`across` missing is refused: a pair on one lobe reports nothing',
        /`across` names ONE SIDE/.test(refusalOf({ across: undefined })));
  check('`hold_still` missing is refused: the control pair comes out of it',
        /control pair comes out of/.test(refusalOf({ hold_still: undefined })));
  check('`ion` missing is refused in metal_site\u2019s words',
        /`ion` names the metal/.test(refusalOf({ ion: undefined })));

  check('an apo state with the ion still in it is refused, naming strip_ligand',
        /both states hold ZN/.test(refusalOf({
          states: [
            { name: 'closed', structure: { text: hinge({ angle: CLOSED, ion: true }), name: 'c.pdb' } },
            { name: 'open', structure: { text: hinge({ angle: OPEN, ion: true }), name: 'o.pdb' } },
          ],
        })) && /strip_ligand/.test(refusalOf({
          states: [
            { name: 'closed', structure: { text: hinge({ angle: CLOSED, ion: true }), name: 'c.pdb' } },
            { name: 'open', structure: { text: hinge({ angle: OPEN, ion: true }), name: 'o.pdb' } },
          ],
        })));
  check('and a pair of states with no ion at all is refused, naming place_ion',
        /place_ion/.test(refusalOf({
          states: [
            { name: 'closed', structure: { text: hinge({ angle: CLOSED, ion: false }), name: 'c.pdb' } },
            { name: 'open', structure: { text: hinge({ angle: OPEN, ion: false }), name: 'o.pdb' } },
          ],
        })));
  check('one condition is refused: a readout recorded once reports nothing about the ion',
        /exactly two conditions/.test(refusalOf({
          predictions: [sample('zinc', 'closed', CLOSED, true, 1),
                        sample('zinc', 'closed', CLOSED, true, 2),
                        sample('zinc', 'closed', CLOSED, true, 3)],
        })));
  check('three conditions are refused as a titration this does not read',
        /three conditions is a titration/.test(refusalOf({
          predictions: [...plan().predictions, sample('more zinc', 'closed', CLOSED, true, 9)],
        })));
  check('two conditions expecting one state are refused',
        /nothing in this comparison is about the ion/.test(refusalOf({
          predictions: plan().predictions.map((p) => ({ ...p, expect: 'closed' })),
        })));

  // A pair the caller picked themselves.
  check('`label_sites` on a donor is refused, and says it is the mutant\u2019s own residue',
        /donates to A-ZN-301/.test(refusalOf({ label_sites: ['A12', 'A60'] }))
        && /same mutation/.test(refusalOf({ label_sites: ['A12', 'A60'] })));
  check('a label inside the shell clearance is refused with its distance and the threshold',
        /inside the `shell_clearance` of 8 A/.test(refusalOf({ label_sites: ['A11', 'A60'] })),
        refusalOf({ label_sites: ['A11', 'A60'] }).slice(0, 60));
  check('two labels on one lobe are refused',
        /both on the same side of `across`/.test(refusalOf({ label_sites: ['A2', 'A3'] })));
  check('a label that is not a residue here is refused, with how labels are written',
        /is not a residue of closed/.test(refusalOf({ label_sites: ['A99', 'A60'] })));
  const asked = ACTIONS.coupling_plan(plan({ label_sites: ['A5', 'A58'] }));
  check('a pair that passes replaces the tool\u2019s own choice, and is marked as given',
        asked.pairs[0].given === true && asked.pairs[0].pair.join('/') === 'A5/A58');
  check('`limit` caps the rows, and the ranking behind them is over every candidate',
        ACTIONS.coupling_plan(plan({ limit: 3 })).pairs.length === 3
        && ACTIONS.coupling_plan(plan({ limit: 3 })).candidates.pairs_ranked > 3);

  // Every threshold echoed, and the defaults named as assumptions.
  check('every threshold is echoed, defaults included',
        good.thresholds.r0 === 54 && good.thresholds.reach === 10
        && good.thresholds.kd_tolerance_fold === 3 && good.thresholds.shell_clearance === 8
        && good.thresholds.buried_sasa === 20 && good.thresholds.min_samples === 3
        && good.thresholds.limit === 12 && good.thresholds.donor_cutoff === 3
        && Array.isArray(good.thresholds.sensitive_range));
  check('the three with no default are named as such',
        good.thresholds.required_of_you.join(',') === 'r0,reach,kd_tolerance_fold');
  check('and the defaults that were used are listed, and called assumptions',
        good.thresholds.defaults_used.length === 4
        && /ASSUMPTIONS/.test(good.thresholds.note));

  // The mutant.
  check('the donor search is the shared one: each donor says which side it is on',
        good.mutant.donors.length === 2
        && good.mutant.donors.every((row) => row.side === 'in' || row.side === 'out'));
  const mixed = good.mutant.donors.find((row) => row.atoms.includes('N'));
  check('a residue donating through both its side chain and its backbone keeps the backbone',
        mixed.substitution === 'ASN' && mixed.keeps_main_chain_donor.join() === 'N'
        && /still donates/.test(mixed.why),
        JSON.stringify(good.mutant.donors.map((d) => [d.residue, d.atoms, d.substitution])));
  check('the substitution rule is echoed, and called a convention',
        good.mutant.substitution_rule.ASP === 'ASN'
        && good.mutant.substitution_rule.GLU === 'GLN'
        && good.mutant.substitution_rule.CYS === 'SER'
        && good.mutant.substitution_rule.HIS === 'ALA'
        && /CONVENTION, not a finding/.test(good.mutant.substitution_rule_note));
  const whole = good.mutant.sequences.find((s) => s.name === 'all_side_chain_donors');
  check('the all-donors mutant carries every substitution it says it does',
        whole && whole.changes.length === 2
        && whole.chains[0].sequence.length === 24
        && whole.chains[0].sequence[11] === 'N' && whole.chains[0].sequence[12] === 'N',
        whole && whole.chains[0].sequence);
  check('and each single-donor mutant changes exactly one position',
        good.mutant.sequences.filter((s) => s.name !== 'all_side_chain_donors')
          .every((s) => s.changes.length === 1));
  check('the predictions the mutant needs are named as decoys for switch_evidence',
        good.mutant.predictions_needed.length === 2
        && good.mutant.predictions_needed.every((row) => row.as === 'decoy')
        && /switch_evidence/.test(good.mutant.how_to_use_them));
  check('nothing claims the mutant loses the site',
        /PRE-REGISTERED PREDICTION/.test(good.mutant.claims_nothing)
        && /NOTHING HERE SAYS THE MUTANT LOSES THE SITE/.test(good.mutant.claims_nothing));

  // The half that is not computed, and must never read as though it were.
  check('every bench control is required_not_run',
        good.controls.length === 7
        && good.controls.every((row) => row.status === 'required_not_run'));
  check('and no control carries a pass, an ok or a verdict of its own',
        good.controls.every((row) => Object.keys(row).join(',')
          === 'control,question,method,status'),
        [...new Set(good.controls.flatMap((row) => Object.keys(row)))].join(','));
  check('the controls are the seven that were asked for',
        good.controls.map((row) => row.control).join(' | ').includes('binding, by a method')
        && good.controls.some((row) => /chelator/.test(row.control))
        && good.controls.some((row) => /still folded/.test(row.control))
        && good.controls.some((row) => /still a monomer/.test(row.control))
        && good.controls.some((row) => /acting on the dyes/.test(row.control)));
  check('the decision rule is all six clauses, with the tolerance in it, and unevaluated',
        good.decision_rule.all_of.length === 6 && good.decision_rule.evaluated === false
        && good.decision_rule.all_of.some((line) => /3-fold/.test(line)));
  check('`not_computed` leads with populations and names the affinity it has not got',
        /NO POPULATIONS/.test(good.not_computed[0])
        && good.not_computed.some((line) => /No affinity/.test(line))
        && good.not_computed.some((line) => /CHECKLIST FOR A BENCH SCIENTIST/.test(line)));
  check('and the verdict ends on what exists today being the separate observations',
        /binding and motion observed separately/.test(good.verdict));

  // Calmodulin: real geometry, one state, four real calcium sites.
  const camPath = join(root, 'tools/fixtures/calmodulin-1cll.pdb');
  const camText = existsSync(camPath) ? readFileSync(camPath, 'utf8') : '';
  if (!camText) skipped.push('tools/fixtures/calmodulin-1cll.pdb (coupling_plan)');
  else {
    const camApo = camText.split('\n')
      .filter((line) => !(line.startsWith('HETATM') && line.slice(17, 20).trim() === 'CA'))
      .join('\n');
    const real = ACTIONS.coupling_plan({
      states: [{ name: 'holo', structure: { text: camText, name: 'cam.pdb' } },
               { name: 'apo', structure: { text: camApo, name: 'apo.pdb' } }],
      predictions: [1, 2, 3].map((n) => ({ condition: 'calcium', expect: 'holo',
        name: `ca-${n}`, structure: { text: camText, name: `h${n}.pdb` } }))
        .concat([4, 5, 6].map((n) => ({ condition: 'no calcium', expect: 'apo',
          name: `apo-${n}`, structure: { text: camApo, name: `a${n}.pdb` } }))),
      ion: 'A-CA-149', across: 'resi 1-75', hold_still: 'resi 1-75',
      r0: 54, reach: 10, kd_tolerance_fold: 3,
    });
    check('REAL: calmodulin\u2019s C-lobe calcium is held entirely by one side of resi 1-75',
          real.shell.spans === false && real.shell.coordination_number === 7
          && real.shell.bond_valence_sum === 2,
          `${real.shell.donors_inside} in, ${real.shell.donors_elsewhere} out`);
    check('and the verdict leads with that, before any pair',
          /held entirely by one side/.test(real.verdict)
          && real.verdict.indexOf('held entirely') < 40);
    check('a real protein turns residues down for burial as well as for the shell',
          real.rejected.buried > 10 && real.rejected.inside_the_shell_clearance > 5
          && real.rejected.donates_to_the_ion === 5,
          JSON.stringify(real.rejected));
    check('a backbone carbonyl among the donors is reported as not removable',
          real.mutant.not_removable.includes('A26')
          && real.mutant.donors.find((row) => row.residue === 'A26').main_chain_only === true
          && /no substitution takes this donor away/
            .test(real.mutant.donors.find((row) => row.residue === 'A26').why));
    check('and the carboxylate donors get the substitution the rule names',
          real.mutant.donors.filter((row) => row.residue_name === 'ASP')
            .every((row) => row.substitution === 'ASN')
          && real.mutant.donors.find((row) => row.residue_name === 'GLU').substitution === 'GLN');
    check('one state twice cannot produce a separable pair, however real the geometry',
          real.candidates.separable_pairs === 0);
    check('calmodulin has no native cysteine, which is why it is labelled by this chemistry',
          real.native_cysteines.count === 0);
  }

  // The refactor: `metal_site` reads exactly what it read before `donorShell`
  // was lifted out of it. The fixture was generated from the code as it stood
  // before the extraction -- `tools/fixtures/metal-site-replies.json`.
  const beforePath = join(root, 'tools/fixtures/metal-site-replies.json');
  const before = existsSync(beforePath)
    ? JSON.parse(readFileSync(beforePath, 'utf8')) : {};
  const withIon = (resn) => ['HEADER    TEST',
    'ATOM      1  OD1 ASP A   1      10.000  10.000  12.300  1.00  0.00           O  ',
    'ATOM      2  OD2 ASP A   1      10.000  12.300  10.000  1.00  0.00           O  ',
    `HETATM    3 ${resn.padEnd(4)} ${resn.padEnd(3)} A 100      10.000  10.000  10.000  1.00  0.00          ${resn.slice(0, 2).padStart(2)}  `,
    'END'].join('\n');
  const cases = camText ? {
    'cam A-CA-149': { structure: { text: camText, name: 'cam.pdb' }, ion: 'A-CA-149' },
    'cam A-CA-149 across lobe one': {
      structure: { text: camText, name: 'cam.pdb' }, ion: 'A-CA-149', across: 'resi 1-75',
    },
    'cam A-CA-149 at 2.6': {
      structure: { text: camText, name: 'cam.pdb' }, ion: 'A-CA-149', cutoff: 2.6,
    },
    'cam A-CA-5': { structure: { text: camText, name: 'cam.pdb' }, ion: 'A-CA-5' },
    'zinc beside two carboxylate oxygens': {
      structure: { text: withIon('ZN'), name: 'zn.pdb' }, ion: 'ZN', across: 'resi 1',
    },
    'refusal: no ion named': { structure: { text: camText, name: 'cam.pdb' } },
    'refusal: four calciums': { structure: { text: camText, name: 'cam.pdb' }, ion: 'CA' },
    'refusal: not in the file': { structure: { text: camText, name: 'cam.pdb' }, ion: 'ZN' },
    'refusal: a cutoff that is not one': {
      structure: { text: camText, name: 'cam.pdb' }, ion: 'A-CA-149', cutoff: 'wide',
    },
    'refusal: oxidation state unsaid': {
      structure: { text: withIon('FE'), name: 'fe.pdb' }, ion: 'FE',
    },
    'refusal: no parameters here': {
      structure: { text: withIon('HG'), name: 'hg.pdb' }, ion: 'HG',
    },
  } : {};
  let drifted = '';
  for (const [label, request] of Object.entries(cases)) {
    let now;
    try { now = { reply: ACTIONS.metal_site(request) }; }
    catch (error) { now = { refused: error.message }; }
    if (JSON.stringify(now) !== JSON.stringify(before[label])) drifted = label;
  }
  check('metal_site says exactly what it said before donorShell was lifted out of it',
        Object.keys(cases).length === 11 && Object.keys(before).length === 11 && !drifted,
        drifted || `${Object.keys(cases).length} replies and refusals compared`);
}

/* -------------------------------- strain, overlaps and buried unsatisfied polars

   Two sources again, and the labels say which. Calmodulin 1CLL is real, has
   real side chains and real calcium, and is what the torsions, the overlaps
   and the buried polars are read on. The small structures built inline are
   SYNTHETIC: they exist to make one geometry happen on purpose -- a cis
   peptide, a pair of atoms on top of each other, a backbone with no side
   chains at all -- and they are not proteins.                                */

section('stereochemistry: measured geometry, and the words it refuses to use');
{
  const atomLine = (n, name, res, seq, element, x, y, z, alt = ' ') =>
    `ATOM  ${String(n).padStart(5)} ${name.padEnd(4)}${alt}${res.padEnd(3)} `
    + `A${String(seq).padStart(4)}    ${x.toFixed(3).padStart(8)}${y.toFixed(3).padStart(8)}`
    + `${z.toFixed(3).padStart(8)}  1.00  0.00          ${element.padStart(2)}  `;

  // Two linked residues in one plane. Which side the second alpha carbon sits
  // decides cis from trans, and nothing else about the geometry changes.
  const peptide = (secondY) => ['HEADER    SYNTHETIC', 
    atomLine(1, 'N', 'ALA', 1, 'N', -1.2, 0.5, 0),
    atomLine(2, 'CA', 'ALA', 1, 'C', 0, 0, 0),
    atomLine(3, 'C', 'ALA', 1, 'C', 1.2, 0.5, 0),
    atomLine(4, 'O', 'ALA', 1, 'O', 1.4, 0.6, 1.1),
    atomLine(5, 'CB', 'ALA', 1, 'C', 0, -1.5, 0.2),
    atomLine(6, 'N', 'ALA', 2, 'N', 2.3, 0, 0),
    atomLine(7, 'CA', 'ALA', 2, 'C', 3.2, secondY, 0),
    atomLine(8, 'C', 'ALA', 2, 'C', 4.4, 0.5, 0),
    atomLine(9, 'O', 'ALA', 2, 'O', 4.6, 0.6, 1.1),
    atomLine(10, 'CB', 'ALA', 2, 'C', 3.2, secondY - 1.5, 0.2),
    'END'].join('\n');
  const check1 = (text, request = {}) =>
    ACTIONS.stereochemistry({ structure: { text, name: 'synthetic.pdb' }, ...request });

  const cisReply = check1(peptide(-0.8));
  check('SYNTHETIC: a cis peptide bond is flagged, with its omega and the threshold',
        cisReply.torsions.counts.cis_peptides === 1
        && /omega 0 deg, within 30 of zero/.test(cisReply.torsions.flagged[0].flags[0].why),
        cisReply.torsions.flagged[0].flags[0].kind);
  const transReply = check1(peptide(0.8));
  check('and the same backbone the other way round is trans, and flagged for nothing',
        transReply.torsions.counts.cis_peptides === 0
        && transReply.torsions.flagged_total === 0,
        JSON.stringify(transReply.torsions.counts));
  check('phi of +-180 is ONE angle: a planar extended backbone is not called positive phi',
        transReply.torsions.counts.positive_phi === 0
        && transReply.thresholds.positive_phi_margin === 30);
  const twisted = check1(peptide(0.8), { twist_limit: 5 });
  check('a tighter `twist_limit` is obeyed, and echoed as the convention it is',
        twisted.thresholds.twist_limit === 5
        && twisted.thresholds.given.includes('twist_limit'));
  check('a threshold that is not a number is refused, and says why they all exist',
        (() => {
          try { check1(peptide(0.8), { min_overlap: 'tight' }); return ''; }
          catch (error) { return error.message; }
        })().includes('convention this build states'));

  // Atoms on top of each other, and atoms that are simply bonded.
  const clashing = ['HEADER    SYNTHETIC',
    atomLine(1, 'N', 'ALA', 1, 'N', 0, 0, 0),
    atomLine(2, 'CA', 'ALA', 1, 'C', 1.45, 0, 0),
    atomLine(3, 'C', 'ALA', 1, 'C', 2.0, 1.4, 0),
    atomLine(4, 'O', 'ALA', 1, 'O', 3.2, 1.6, 0),
    atomLine(5, 'CB', 'ALA', 1, 'C', 2.0, -1.0, 1.0),
    // A second residue 20 A away, except for one atom put 2.6 A from the first
    // residue's C-beta: past every covalent cutoff, so nothing is bonded, and
    // 0.8 A inside the van der Waals sum of two carbons. At 1 A apart -- which
    // this case tried first -- the bond detector calls it a bond and the pair
    // is skipped, correctly.
    atomLine(6, 'N', 'ALA', 40, 'N', 22, 0, 0),
    atomLine(7, 'CA', 'ALA', 40, 'C', 23.45, 0, 0),
    atomLine(8, 'C', 'ALA', 40, 'C', 24.0, 1.4, 0),
    atomLine(9, 'O', 'ALA', 40, 'O', 25.2, 1.6, 0),
    atomLine(10, 'CB', 'ALA', 40, 'C', 2.0, -1.0, 3.6),
    'END'].join('\n');
  const clash = check1(clashing);
  check('SYNTHETIC: two non-bonded atoms 1 A apart are reported as an overlap',
        clash.overlaps.count === 1
        && clash.overlaps.worst[0].atoms.join(' ').includes('A40 CB'),
        JSON.stringify(clash.overlaps.worst[0] || {}).slice(0, 90));
  check('and the atoms that are merely bonded to each other are not',
        clash.overlaps.worst.every((pair) => !pair.atoms.join(' ').includes('A1 N')),
        String(clash.overlaps.count));
  check('the overlap count comes with a rate and with the radii being this build\u2019s',
        clash.overlaps.per_1000_heavy_atoms === 100
        && /NOT A CLASHSCORE/.test(clash.overlaps.note));

  // Real geometry: 1CLL, four calcium sites, 144 residues, mostly helix.
  const camPath = join(root, 'tools/fixtures/calmodulin-1cll.pdb');
  const camText = existsSync(camPath) ? readFileSync(camPath, 'utf8') : '';
  if (!camText) skipped.push('tools/fixtures/calmodulin-1cll.pdb (stereochemistry)');
  else {
    const cam = ACTIONS.stereochemistry({ structure: { text: camText, name: 'cam.pdb' } });
    const rows = torsions(parseStructure(camText, 'cam.pdb')).rows;
    const measured = rows.filter((row) => row.phi !== null);
    const negative = measured.filter((row) => row.phi < 0).length;
    const alpha = rows.filter((row) => row.phi !== null && row.psi !== null
      && row.phi > -90 && row.phi < -40 && row.psi > -70 && row.psi < -20).length;
    // The regression test for an inverted dihedral. Mirrored, calmodulin reads
    // 132 of 144 residues at positive phi and two in the alpha region, which is
    // exactly what the first run of stereo.js reported.
    check('REAL: calmodulin\u2019s phi are negative, as a helical protein\u2019s are',
          negative > measured.length * 0.9 && cam.torsions.counts.positive_phi === 0,
          `${negative} of ${measured.length} negative`);
    check('and most of it sits in the alpha region, which is what 1CLL is',
          alpha > 80, `${alpha} residues`);
    check('every peptide bond in it reads trans',
          cam.torsions.counts.cis_peptides === 0 && cam.torsions.counts.cis_prolines === 0
          && cam.torsions.counts.twisted_peptides === 0);
    check('its side chains are there, and chi was measured on them',
          cam.side_chains.present === true && cam.side_chains.chi_angles_measured === 282,
          String(cam.side_chains.chi_angles_measured));
    check('eclipsed chi1 is reported where it is, as the one rotamer statement available',
          cam.torsions.counts.eclipsed_chi1 === 21
          && /without a rotamer library/.test(
            cam.torsions.flagged.find((row) => (row.flags || [])
              .some((f) => f.kind === 'eclipsed_chi1')).flags
              .find((f) => f.kind === 'eclipsed_chi1').why),
          String(cam.torsions.counts.eclipsed_chi1));

    check('the four calciums are excluded from the overlaps rather than reported as clashes',
          cam.structure.ions_excluded_from_overlaps === 4
          && cam.overlaps.worst.every((pair) => !pair.elements.includes('Ca')),
          `${cam.overlaps.count} overlaps`);
    // This read 5 while the ions were being counted as hydrogens: `heavy`
    // stopped meaning "everything but hydrogen" when ions were excluded from
    // it, and the difference was still being reported as the hydrogen count.
    // 1CLL has exactly one hydrogen in it.
    check('the hydrogen count is hydrogens, not hydrogens plus whatever else was excluded',
          cam.structure.hydrogens_in_file
            === camText.split('\n').filter((line) => /^(ATOM|HETATM)/.test(line)
              && line.slice(76, 78).trim() === 'H').length,
          String(cam.structure.hydrogens_in_file));
    check('and polar pairs at hydrogen-bonding distance are listed apart, not counted',
          cam.overlaps.polar_contacts.count > 0
          && /by construction/.test(cam.overlaps.polar_contacts.note));
    check('alternate conformations do not overlap each other: 1CLL has two for A118',
          cam.overlaps.worst.every((pair) => !(pair.atoms[0].startsWith('A118')
            && pair.atoms[1].startsWith('A118'))));

    check('buried polars are counted, and the unsatisfied ones listed with the gap',
          cam.buried_unsatisfied_polars.counts.buried > 100
          && cam.buried_unsatisfied_polars.unsatisfied_total > 0
          && /at \d/.test(cam.buried_unsatisfied_polars.unsatisfied[0].nearest_polar),
          JSON.stringify(cam.buried_unsatisfied_polars.counts));
    check('the backbone half reads the hydrogen bonds the SS assignment already found',
          cam.buried_unsatisfied_polars.backbone_bonds_read > 50
          && /not a second one/.test(cam.buried_unsatisfied_polars.note),
          String(cam.buried_unsatisfied_polars.backbone_bonds_read));
    check('an exposed terminus is not among the buried',
          cam.buried_unsatisfied_polars.unsatisfied.every((row) => row.atom !== 'A1 N'));
    check('and the reply says the count is a floor, because no angle is measured',
          /UNDER-counts/.test(cam.buried_unsatisfied_polars.note));

    const lobes = ACTIONS.stereochemistry({
      structure: { text: camText, name: 'cam.pdb' },
      interface: { between: 'resi 1-75', and: 'resi 82-146' },
    });
    check('`interface` separates the polars buried BY THE CLOSURE from the rest',
          lobes.buried_unsatisfied_polars.at_the_interface.buried_by_the_closure > 0
          && lobes.interface.between === 'resi 1-75'
          && lobes.interface.residues[0] === 72,
          JSON.stringify(lobes.buried_unsatisfied_polars.at_the_interface
            && lobes.buried_unsatisfied_polars.at_the_interface.buried_by_the_closure));
    check('and a residue cannot be on both sides of the closure it is buried by',
          (() => {
            try {
              ACTIONS.stereochemistry({ structure: { text: camText, name: 'cam.pdb' },
                interface: { between: 'resi 1-80', and: 'resi 70-146' } });
              return '';
            } catch (error) { return error.message; }
          })().includes('not two halves'));
    check('an `interface` written as anything but two halves is refused, naming both',
          (() => {
            try {
              ACTIONS.stereochemistry({ structure: { text: camText, name: 'cam.pdb' },
                interface: 'resi 1-75' });
              return '';
            } catch (error) { return error.message; }
          })().includes('`{between, and}`'));
  }

  // The trap: a backbone with no side chains cannot fail a side-chain test.
  const backbone = ['HEADER    SYNTHETIC'];
  for (let i = 1; i <= 8; i++) {
    const x = (i - 1) * 3.6;
    backbone.push(atomLine(i * 4 - 3, 'N', 'GLY', i, 'N', x - 1.2, 0.5, 0));
    backbone.push(atomLine(i * 4 - 2, 'CA', 'GLY', i, 'C', x, 0, 0));
    backbone.push(atomLine(i * 4 - 1, 'C', 'GLY', i, 'C', x + 1.2, 0.5, 0));
    backbone.push(atomLine(i * 4, 'O', 'GLY', i, 'O', x + 1.4, 0.6, 1.1));
  }
  backbone.push('END');
  const bare = check1(backbone.join('\n'));
  check('a poly-glycine backbone says NOTHING TO CHECK rather than reporting zeros',
        bare.side_chains.present === false
        && /NOTHING TO CHECK/.test(bare.side_chains.note)
        && /every residue is GLY/.test(bare.side_chains.note),
        bare.side_chains.note.slice(0, 60));
  check('and the verdict leads with it, before any count',
        bare.verdict.startsWith('NOTHING TO CHECK')
        && /empty buckets, not clean ones/.test(bare.verdict));
  check('its chi count is zero because there is no side chain to measure one on',
        bare.side_chains.chi_angles_measured === 0
        && bare.torsions.counts.eclipsed_chi1 === 0);

  // What it must never claim.
  const words = JSON.stringify(transReply);
  check('no count, flag or verdict is called a clashscore or an outlier',
        !/clashscore":/i.test(words) && !/ramachandran":/i.test(words)
        && !/rotamer_outlier/i.test(words)
        && !/"validated/i.test(words)
        && !/outliers?":/i.test(words));
  check('and `not_computed` says each of those is absent, in those words',
        /NO CLASHSCORE/.test(transReply.not_computed[0])
        && /Ramachandran outlier percentage/.test(transReply.not_computed[0])
        && /rotamer outlier percentage/.test(transReply.not_computed[0]));
  check('it says no hydrogens were placed, and what that hides',
        transReply.not_computed.some((line) => /No hydrogens/.test(line)
          && /hydrogen against hydrogen/.test(line)));
  check('and that passing this tool is passing this tool and nothing else',
        transReply.not_computed.some((line) => /good enough to build/.test(line)
          && /conventions rather\s+than measurements/.test(line)));

  check('every threshold is echoed, defaults included, with which were given',
        transReply.thresholds.min_overlap === 0.4
        && transReply.thresholds.hbond_distance === 3.2
        && transReply.thresholds.buried_atom_sasa === 1
        && transReply.thresholds.bond_separation === 3
        && transReply.thresholds.cis_limit === 30
        && Array.isArray(transReply.thresholds.given)
        && /CONVENTION/.test(transReply.thresholds.note));

  check('all three canonical backends are reported absent, with what each would need',
        transReply.backends.length === 3
        && transReply.backends.map((row) => row.id).join(',') === 'probe,cctbx,rosetta'
        && transReply.backends.every((row) => row.available === false && row.how_to_install)
        && /install\.sh/.test(transReply.backends.find((row) => row.id === 'cctbx').how_to_install)
        && transReply.backends.find((row) => row.id === 'rosetta').how_to_install
          === 'python3 -m proteincad.landscape setup-rosetta',
        transReply.backends.map((row) => row.id).join(', '));
  check('and nothing is substituted for them: no number comes back in their rows',
        transReply.backends.every((row) => row.clashscore === undefined
          && row.total_score === undefined));
  check('the page says it cannot run them, rather than that they are missing',
        transReply.backends.every((row) => /not asked here/.test(row.why)));
}

console.log(`\n${passed} passed, ${failed} failed${skipped.length ? `, skipped: ${skipped.join(', ')}` : ''}`);
process.exit(failed ? 1 : 0);
