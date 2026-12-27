// The agent's structural half: one implementation, two hosts.
//
// This was `tools/agent_core.mjs`, which the Python agent runs as a subprocess
// over a pipe. It is here instead because there are now two agents -- the one
// on the server, with a key in a file, and the one in the page, with a key the
// person typed -- and the second cannot spawn a process.
//
// So the file moved and the pipe became a shim. `tools/agent_core.mjs` is forty
// lines of stdin/stdout over this module; `web/src/agent/tools.js` imports it
// directly. Neither owns it, so neither can drift from the other: a fix to the
// crop is a fix to both agents, and `measure_interface` cannot mean one thing
// on a laptop and another on the website.
//
// Everything here is pure: no three.js, no api.js, no node built-ins. That is
// the same rule `web/src/core/`, `io/` and `design/` already follow -- it is
// what let the Python agent run them in node in the first place -- and the one
// place it bites is reading a density map, which `readMap` explains.
//
//     import { run } from './core.js';
//     const reply = await run({ action: 'summary', structure: { text, name } });
//
// The reply is always an object. A `Fault` is the answer to a bad question and
// is meant to be shown to a person; anything else is this file's own bug.

import { parseStructure } from '../io/load.js';
import { Kind, KIND_NAMES, SS, residueLetter } from '../core/structure.js';
import {
  SelectionError, describeSelection, expandToResidues, select,
} from '../core/selection.js';
import {
  buildEsm3Spec, buildJobSpec, buildProditSpec, buildProteinaSpec, buildRfaaSpec, buildRfd3Spec,
  contigChainProblems,
  cropMask, cropSpans, ligandsIn, summariseSpec,
  ESM3_MODE_NEEDS, MODE_NEEDS, PRODIT_MODE_NEEDS, PROTEINA_MODE_NEEDS, RFAA_MODE_NEEDS,
  RFD3_MODE_NEEDS,
} from '../design/spec.js';
import {
  Component, GeometricScorer, axisForMode, componentAxis, detectAxis, expectedPeriod,
  guessSplit, inertiaAxis, rotationalCase, singleComponent, splitComponents,
} from '../core/landscape.js';
import {
  ModesError, counterRotation, displacementOf, elasticNetwork, lowestModes, motionCost,
  motionOfNodes, overlapWith, relativeMotion, rigidBasis, rigidFit, withoutRigid,
} from '../core/modes.js';
import { MorphError, lobes, pairStructures, rigidPart, strain, tmScore } from '../core/morph.js';
// The known-conformational-shift half: pair two deposits by sequence, find the
// rigid parts instead of being told them, and carry each along its own screw
// axis. One implementation for both agents, as everything else here is.
import { AlignError, matchChains, representativeChains } from '../core/align.js';
import { DomainError, findDomains } from '../core/domains.js';
import {
  TransitionError, buildTransition, compareMethods, frameAt, transitionQuality,
} from '../core/transition.js';
import { describeKnown, knownPartners, listKnown, normalizeId } from '../core/knownstates.js';
// Reading a sampled ensemble (BioEmu-2, BioEmu-1): the spread, the clusters,
// the distance to the designed state, and the control without which none of it
// is evidence. See docs/bioemu2.md.
import {
  EnsembleError, compareEnsembles, splitModels, summariseEnsemble,
} from '../core/ensemble.js';
import { describePartners } from '../io/partners.js';
import { chainIdsFor, writePDB } from '../io/write.js';
import { ELEMENT_H, elementSymbol } from '../core/elements.js';
import { DensityMap } from '../core/density.js';
import { SasaCalculator } from '../core/sasa.js';
import { SpatialGrid } from '../core/grid.js';
// The local unfolding landscape: dG_open per residue, which stretch of a chain
// comes apart first. The Motion panel has had this since it was written and
// neither agent could reach it; `segment_stability` is the wire.
import {
  ContactModel, EnsembleModel, RANKING_CAVEAT, chooseDomain,
} from '../core/opening.js';
import {
  // Aliased: this file has its own `overlaps`, for two components of an
  // assembly, which is a different question from two atoms on top of each other.
  STEREO_DEFAULTS, overlaps as vanDerWaalsOverlaps, torsions as backboneTorsions,
  unsatisfiedPolars,
} from '../core/stereo.js';

/* ------------------------------------------------------------------ reading */

function parse(request) {
  const given = request.structure || {};
  const text = String(given.text || '');
  if (!text.trim()) throw new Fault('no structure text was sent');
  return parseStructure(text, given.name || 'structure.pdb');
}

/** A refusal with a message meant for a person, as opposed to a bug. */
export class Fault extends Error {}

/**
 * Which residues a site means.
 *
 * Two spellings, because the agent and the viewer point at residues in
 * different ways. A string is a selection expression -- the language in
 * core/selection.js, `chain A and resi 59-62`, `byres (within 4.5 of resn HEM)`
 * -- which is the text interface to 3D state that an agent wants. A list is
 * `["A59", "A60"]` labels, which is what a spec carries and therefore what
 * comes back from a previous step.
 */
function siteResidues(structure, site) {
  if (site === undefined || site === null || site === '') return [];
  if (Array.isArray(site)) return labelResidues(structure, site);

  let mask;
  try {
    mask = select(structure, String(site));
  } catch (error) {
    if (error instanceof SelectionError) {
      const shown = String(site).length > 160 ? `${String(site).slice(0, 160)}...` : String(site);
      throw new Fault(`that site expression does not parse: ${error.message} (the expression was: ${shown})`);
    }
    throw error;
  }
  if (!mask) throw new Fault('that site expression selected nothing');
  const residues = residueIndices(structure, expandToResidues(structure, mask));
  if (!residues.length) throw new Fault(`nothing in this structure matches "${site}"`);
  return residues;
}

function labelResidues(structure, labels) {
  const wanted = new Set(labels.map((text) => String(text).trim()).filter(Boolean));
  const found = [];
  const seen = new Set();
  structure.residues.forEach((res, index) => {
    const chain = structure.chains[res.chainIndex];
    const label = `${chain ? chain.id : '?'}${res.seq}`;
    if (!wanted.has(label)) return;
    seen.add(label);
    found.push(index);
  });
  const missing = [...wanted].filter((label) => !seen.has(label));
  if (missing.length) {
    throw new Fault(`this structure has no residue ${missing.slice(0, 8).join(', ')}`
      + (missing.length > 8 ? ` (and ${missing.length - 8} more)` : ''));
  }
  return found;
}

function residueIndices(structure, mask) {
  const out = [];
  structure.residues.forEach((res, index) => {
    for (let i = res.start; i <= res.end; i++) {
      if (mask[i]) { out.push(index); return; }
    }
  });
  return out;
}

/**
 * The same residues written as spans: `["A118-167", "A200"]`.
 *
 * For anything that takes a selection covering tens of residues and has to say
 * back what it read. Fifty labels in a reply is not something anybody reads;
 * the span is, and it is the form a selection expression is written in anyway.
 */
function residueSpans(structure, residues) {
  const out = [];
  let run = null;
  for (const index of [...residues].sort((a, b) => a - b)) {
    const res = structure.residues[index];
    const chain = structure.chains[res.chainIndex];
    const id = chain ? chain.id : '?';
    if (run && run.chain === id && res.index === run.lastIndex + 1) {
      run.to = res.seq;
      run.lastIndex = res.index;
      continue;
    }
    if (run) out.push(run);
    run = { chain: id, from: res.seq, to: res.seq, lastIndex: res.index };
  }
  if (run) out.push(run);
  return out.map((span) => `${span.chain}${span.from}${span.to === span.from ? '' : `-${span.to}`}`);
}

function labelsFor(structure, residues) {
  return residues.map((index) => {
    const res = structure.residues[index];
    const chain = structure.chains[res.chainIndex];
    return `${chain ? chain.id : '?'}${res.seq}`;
  });
}

/* ------------------------------------------------------------------ actions */

export const ACTIONS = {};

/**
 * What is in this structure -- chains, what each one is, secondary structure.
 *
 * Richer than the server's own `analyse_structure`, and on purpose: this side
 * has run DSSP, so "chain A is 76 residues, 31% helix" is available without
 * anybody computing it twice.
 */
ACTIONS.summary = (request) => {
  const structure = parse(request);
  const chains = structure.chains.map((chain) => {
    const residues = structure.residues.filter((res) => res.chainIndex === chain.index);
    const polymer = residues.filter((res) => res.kind === Kind.PROTEIN || res.kind === Kind.NUCLEIC);
    const kinds = {};
    for (const res of residues) {
      const name = KIND_NAMES[res.kind] || String(res.kind);
      kinds[name] = (kinds[name] || 0) + 1;
    }
    const helix = polymer.filter((res) => res.ss === SS.HELIX).length;
    const sheet = polymer.filter((res) => res.ss === SS.SHEET).length;
    return {
      chain: chain.id,
      residues: residues.length,
      polymer_residues: polymer.length,
      kinds,
      first_residue: polymer.length ? polymer[0].seq : null,
      last_residue: polymer.length ? polymer[polymer.length - 1].seq : null,
      helix_fraction: polymer.length ? round(helix / polymer.length, 2) : 0,
      sheet_fraction: polymer.length ? round(sheet / polymer.length, 2) : 0,
      sequence: polymer.length <= 2000 ? sequenceOf(polymer) : undefined,
    };
  });

  const ligands = {};
  for (const res of structure.residues) {
    if (res.kind !== Kind.LIGAND && res.kind !== Kind.ION) continue;
    ligands[res.name] = (ligands[res.name] || 0) + 1;
  }

  return {
    name: structure.name,
    title: structure.title || '',
    atoms: structure.atomCount,
    residues: structure.residues.length,
    chain_count: structure.chains.length,
    chains,
    ligands,
    entities: (structure.entities || []).length,
  };
};

ACTIONS.select = (request) => {
  const structure = parse(request);
  const residues = siteResidues(structure, request.site ?? request.expression);
  const mask = new Uint8Array(structure.atomCount);
  let atoms = 0;
  for (const index of residues) {
    const res = structure.residues[index];
    for (let i = res.start; i <= res.end; i++) { mask[i] = 1; atoms++; }
  }
  const labels = labelsFor(structure, residues);
  // `firstResidue` is the whole residue record, down to atom offsets. Useful to
  // a panel that is about to draw it, noise in a model's context -- which is
  // why app.session() drops it too.
  const { firstResidue, ...description } = describeSelection(structure, mask);
  return {
    residues: residues.length,
    atoms,
    labels: labels.slice(0, 400),
    truncated: labels.length > 400,
    description,
    // The atoms, by name, while there are few enough to be a site. This is what
    // an atom-level condition is written in -- a hotspot, a buried carbonyl, a
    // hydrogen bond to N7 -- and the names are not guessable: a ligand's are
    // whatever whoever deposited it called them.
    ...(residues.length && residues.length <= 24 ? {
      atom_names: Object.fromEntries(residues.map((index) => {
        const res = structure.residues[index];
        const names = [];
        for (let i = res.start; i <= res.end; i++) {
          if (structure.element[i] !== ELEMENT_H) names.push(structure.atomName[i]);
        }
        return [`${structure.chains[res.chainIndex].id}${res.seq}`,
                { residue: res.name, atoms: names }];
      })),
    } : {}),
  };
};

/**
 * Build a job spec, through the same functions the Design panel uses.
 *
 * This is the point of the whole file. The agent says what it wants in the
 * terms the panel offers -- a protocol, a site, a length range -- and what
 * comes back is byte-for-byte the spec a person clicking Run would have sent,
 * crop and contig included. The server then puts it through `validate_spec`
 * like any other, so the agent has no privileged path to the GPU.
 */
/**
 * What each engine's protocols need from the scene, and which protocol is meant
 * when none is named.
 *
 * A table because it was a pair of ternaries, and a pair of ternaries over four
 * engines is how `proteina` came to be checked against RFdiffusion's needs --
 * which happened to give the right answer, since every Proteina protocol wants
 * a target and so does `binder`. The all-atom engine is where that stops being
 * lucky: its `ligand` protocol needs a file and does not need a pick, and no
 * other table in the app can say that.
 */
const ENGINE_NEEDS = {
  rfdiffusion: { table: MODE_NEEDS, fallback: 'binder' },
  esm3: { table: ESM3_MODE_NEEDS, fallback: 'generate' },
  proteina: { table: PROTEINA_MODE_NEEDS, fallback: 'binder' },
  rfdiffusion_aa: { table: RFAA_MODE_NEEDS, fallback: 'ligand' },
  rfdiffusion3: { table: RFD3_MODE_NEEDS, fallback: 'binder' },
  prodit: { table: PRODIT_MODE_NEEDS, fallback: 'codesign' },
};

ACTIONS.spec = (request) => {
  const settings = request.settings || {};
  const engine = String(request.engine || 'rfdiffusion');
  const shape = ENGINE_NEEDS[engine] || ENGINE_NEEDS.rfdiffusion;
  const mode = request.mode || shape.fallback;

  // Some protocols design from nothing. An unconditional monomer and a
  // symmetric assembly take no target at all -- a C8 ring sampled from scratch
  // is the de novo way to make a rotor -- and demanding a structure for them
  // would mean opening an unrelated one and passing it as a dummy, which
  // `buildJobSpec` would then correctly ignore.
  const needs = shape.table[mode] || shape.table[shape.fallback];
  const given = Boolean(request.structure && String(request.structure.text || '').trim());

  if (!given && needs.target === 'required') {
    throw new Fault(`${mode} designs against a structure, so it needs one: open a `
      + 'structure and pass it as `file`. The protocols that design from nothing are '
      + `${fromNothing(engine).join(' and ')}.`);
  }
  const structure = given ? parse(request) : null;
  const residues = structure ? siteResidues(structure, request.site) : [];

  const common = {
    // Never read when the protocol takes no target: buildJobSpec skips the
    // crop, the chain ids and the hotspot labels entirely in that case. The
    // stub is here so the shape is still an object rather than a null that
    // some future branch dereferences.
    structure: structure || { name: 'none', residues: [], chains: [], entities: [],
                              atomCount: 0 },
    label: request.label || (structure ? structure.name : 'de novo'),
    chainMatrices: null,     // no scene transforms here: the file's own frame
    hotspots: residues,
    mode,
    cropRadius: number(settings.cropRadius, 12),
    lengthMin: number(settings.lengthMin, 60),
    lengthMax: number(settings.lengthMax, 100),
    numDesigns: number(settings.numDesigns, 4),
    seed: number(settings.seed, 0),
    model: String(settings.model || 'mock'),
    includeLigands: Boolean(settings.includeLigands),
    options: settings.options || {},
  };

  let spec;
  try {
    // Named, not a ternary falling through to RFdiffusion. The fall-through was
    // silently wrong rather than broken: buildJobSpec does not set `engine` at
    // all, so the server read the default -- and a request for Proteina came
    // back as an RFdiffusion job with contigs, scored and reported under the
    // wrong model's name. An engine this build cannot shape a spec for has to
    // say so.
    if (engine === 'esm3') spec = buildEsm3Spec(common);
    else if (engine === 'proteina') spec = buildProteinaSpec(common);
    else if (engine === 'rfdiffusion_aa') {
      spec = buildRfaaSpec({
        ...common,
        contigs: String(settings.contigs || ''),
        // The one argument no other engine takes. Empty is legitimate: the
        // builder resolves it from what is in the file when there is only one
        // candidate, and refuses with the candidates named when there is not.
        ligand: String(settings.ligand || ''),
      });
    }
    else if (engine === 'rfdiffusion3') {
      spec = buildRfd3Spec({
        ...common,
        structure,
        contigs: String(settings.contigs || ''),
        ligand: String(settings.ligand || ''),
        numDesigns: number(settings.numDesigns, 1),
      });
    }
    else if (engine === 'prodit') {
      // Nothing from the scene reaches this one, so the structure is not even
      // passed: every ProDiT protocol conditions on a length and, for `function`,
      // a GO term. A pick is not refused -- the server says it was ignored.
      spec = buildProditSpec({
        ...common,
        numDesigns: number(settings.numDesigns, 4),
      });
    }
    else if (engine === 'rfdiffusion' || !engine) {
      spec = buildJobSpec({ ...common, contigs: String(settings.contigs || '') });
    } else {
      throw new Error(`no engine called '${engine}'; this build has ${Object.keys(ENGINE_NEEDS)
        .join(', ')}. design_catalogue lists what each one can do`);
    }
  } catch (error) {
    // buildJobSpec throws with messages written for the panel's error line,
    // which are already the right words for an agent to read.
    throw new Fault(error.message);
  }
  const reply = {
    spec,
    summary: summariseSpec(spec),
    site: structure ? labelsFor(structure, residues) : [],
    from_nothing: !given,
  };
  // What is in the file besides protein, when the engine is the one that cares.
  // Returned on a dry run so that "which ligand did it pick, and what else was
  // there" is answerable without opening the structure again -- and because the
  // builder drops the other copies of the chosen name, which is a thing the
  // caller has to be able to read back.
  if (engine === 'rfdiffusion3' && structure) {
    reply.ligands = ligandsIn(structure)
      .map((row) => ({ id: `${row.name} ${row.chain}${row.seq}`, name: row.name,
                       atoms: row.atoms, ion: row.ion }));
    if (spec.target.ligands.length) {
      reply.chose = spec.target.ligands.map((row) => `${row.name} ${row.chain}${row.seq}`);
    }
    if (spec.target.ligandDropped.length) {
      reply.dropped = spec.target.ligandDropped;
      reply.dropped_why = 'only the copy nearest the site you picked was sent; write the name '
        + 'with a * for every copy, or name one by chain and number';
    }
    if (spec.target.axis) reply.axis = spec.target.axis;
  }
  if (engine === 'rfdiffusion_aa' && structure) {
    reply.ligands = ligandsIn(structure)
      .map((row) => ({ id: `${row.name} ${row.chain}${row.seq}`, name: row.name,
                       atoms: row.atoms, ion: row.ion }));
    reply.chose = spec.target.ligand;
    if (spec.target.ligandDropped && spec.target.ligandDropped.length) {
      reply.dropped = spec.target.ligandDropped;
      reply.dropped_why = 'upstream take every residue of a name as ONE molecule, so '
        + 'only the copy nearest the site you picked was sent';
    }
  }
  return reply;
};

/** The protocols of an engine that take no target at all. */
function fromNothing(engine) {
  const shape = ENGINE_NEEDS[engine] || ENGINE_NEEDS.rfdiffusion;
  return Object.keys(shape.table).filter((id) => shape.table[id].target === 'none');
}

/**
 * A trimmed copy of a structure around a site, as its own file.
 *
 * The same crop a design spec carries, available on its own: an agent working
 * on a 335,000-atom motor wants to cut it down once and then measure, scan and
 * design against the cut-down version, rather than re-cropping inside every
 * call that takes a structure.
 */
ACTIONS.crop = (request) => {
  const structure = parse(request);
  const residues = siteResidues(structure, request.site);
  if (!residues.length) throw new Fault('the site selected no residues');
  const radius = number(request.radius, 12);
  const spans = cropSpans(structure, residues, radius);
  if (!spans.length) throw new Fault('no polymer found near that site');

  const mask = cropMask(structure, spans, {
    includeLigands: Boolean(request.includeLigands),
  });
  const entry = { structure, mask, chainMatrices: null };
  const chainIds = chainIdsFor([entry])[0];
  for (const span of spans) span.pdbChain = chainIds.get(span.chainIndex) || span.chain;

  let atoms = 0;
  for (let i = 0; i < mask.length; i++) atoms += mask[i];
  if (!atoms) throw new Fault('the crop is empty');

  return {
    pdb: writePDB([entry], { title: `proteinCAD crop: ${structure.name}` }),
    atoms,
    residues: spans.reduce((sum, span) => sum
      + (span.runs || [[span.from, span.to]])
        .reduce((n, [from, to]) => n + (to - from + 1), 0), 0),
    spans: spans.map((span) => ({
      chain: span.pdbChain || span.chain, from: span.from, to: span.to,
      residues: span.residues, runs: span.runs,
    })),
    site: labelsFor(structure, residues),
  };
};

/**
 * A copy of a structure with named ligands taken out, and nothing else touched.
 *
 * Not `crop` with the ligands switched off, which was tried first and is the
 * wrong tool: it rewrites the file from the parsed structure, and the parser
 * keeps one position of an alternate conformer. Cropping all of 1CLL that way
 * lost three polymer atoms (the B position of Asp118) -- so a "holo" and an
 * "apo" made by cropping would have differed by more than the ion, which is the
 * one thing a pair like that exists to guarantee.
 *
 * So this works on the lines of the file. A ligand's atoms go, and so does
 * whatever refers to exactly them (their ANISOU lines, a TER that closed them,
 * a LINK that named them, the CONECT entries that point at them). Every other
 * line is the byte string it was. Then the result is read back and the polymer
 * is compared with the polymer of the source, residue by residue and
 * coordinate by coordinate: a copy that fails that is not written, because the
 * whole value of the file is that it passed.
 *
 * What is left alone on purpose: the header's own bookkeeping (HET, HETNAM,
 * FORMUL, SITE, MASTER). They describe the deposited entry, and nothing here
 * reads them -- the residues are classified from the coordinates.
 */
const STRIP_RECORDS = new Set(['ATOM  ', 'HETATM', 'ANISOU', 'SIGATM', 'SIGUIJ', 'TER   ']);

/** `HEM`, `B-500` and `B-HEM-500` -- the spellings `score_site` takes for a ligand. */
function ligandSpelling(text) {
  const parts = String(text).trim().split('-');
  const number = (value) => {
    const found = /^(\d+)([A-Za-z]?)$/.exec(value);
    return found ? { seq: Number(found[1]), ins: found[2] || ' ' } : null;
  };
  if (parts.length === 1 && /^[A-Za-z0-9]{1,3}$/.test(parts[0])) {
    return { name: parts[0].toUpperCase() };
  }
  if (parts.length === 2 && /^[A-Za-z0-9]$/.test(parts[0]) && number(parts[1])) {
    return { chain: parts[0], ...number(parts[1]) };
  }
  if (parts.length === 3 && /^[A-Za-z0-9]$/.test(parts[0])
      && /^[A-Za-z0-9]{1,3}$/.test(parts[1]) && number(parts[2])) {
    return { chain: parts[0], name: parts[1].toUpperCase(), ...number(parts[2]) };
  }
  throw new Fault(`\`${text}\` is not a ligand I can find. Use the name -- \`CA\` -- or `
    + 'chain-number -- `A-149` -- or chain-name-number -- `A-CA-149`. Several residues '
    + 'share a name, and the name removes all of them; the longer spellings remove one.');
}

/** The residue a coordinate line belongs to, written the way the parser keys it. */
function lineKey(line) {
  const chain = line.slice(20, 22).trim() || 'A';
  const seq = (parseInt(line.slice(22, 26), 10) || 0) | 0;
  const ins = line[26] || ' ';
  const name = (line.slice(17, 20) || 'UNK').trim().toUpperCase();
  return `${chain}|${seq}|${ins}|${name}`;
}

const residueKey = (structure, res) => {
  const chain = structure.chains[res.chainIndex];
  return `${chain ? chain.id : 'A'}|${res.seq}|${res.insCode}|${res.name}`;
};

const residueLabel = (structure, res) => {
  const chain = structure.chains[res.chainIndex];
  return `${chain ? chain.id : '?'}-${res.name}-${res.seq}${res.insCode.trim()}`;
};

ACTIONS.strip = (request) => {
  const given = request.structure || {};
  const text = String(given.text || '');
  if (!text.trim()) throw new Fault('no structure text was sent');
  const asked = [].concat(request.ligand === undefined || request.ligand === null
    ? [] : request.ligand).map((value) => String(value).trim()).filter(Boolean);
  if (!asked.length) {
    throw new Fault('say which ligand to remove, by name -- `CA` -- or `chain-number` -- '
      + '`A-149`. Nothing is removed that was not named.');
  }

  const structure = parseStructure(text, given.name || 'structure.pdb');
  if (structure.format !== 'pdb') {
    throw new Fault('this works on PDB files, and that one is not. Cropping it with '
      + '`crop_structure` writes a PDB, but it drops alternate conformers -- so take the '
      + 'PDB entry itself where there is one.');
  }

  const loose = structure.residues.filter((res) => res.kind === Kind.LIGAND
    || res.kind === Kind.ION || res.kind === Kind.WATER);
  const tally = () => {
    const counts = new Map();
    for (const res of loose) counts.set(res.name, (counts.get(res.name) || 0) + 1);
    return [...counts].map(([name, n]) => (n > 1 ? `${name} x${n}` : name)).join(', ')
      || 'nothing';
  };

  const doomed = new Map();
  for (const said of asked) {
    const wanted = ligandSpelling(said);
    const matches = structure.residues.filter((res) => {
      const chain = structure.chains[res.chainIndex];
      return (!wanted.name || res.name === wanted.name)
        && (!wanted.chain || (chain && chain.id === wanted.chain))
        && (wanted.seq === undefined || (res.seq === wanted.seq && res.insCode === wanted.ins));
    });
    const removable = matches.filter((res) => loose.includes(res));
    if (!removable.length) {
      if (matches.length) {
        throw new Fault(`\`${said}\` is part of the polymer here -- ${matches.length} `
          + `residue(s) of a chain -- and this removes ligands only, so a copy can differ `
          + 'from its source by what was named and by nothing else.');
      }
      throw new Fault(`this structure has no ligand \`${said}\`. What it has that is not `
        + `polymer: ${tally()}.`);
    }
    for (const res of removable) doomed.set(residueKey(structure, res), res);
  }

  // Walk the file once. Everything is kept unless it is a coordinate record of
  // a doomed residue, or something that exists only to point at one.
  const lines = text.split('\n');
  const gone = new Set();
  const serialOf = (line) => parseInt(line.slice(6, 11), 10);
  const removedSerials = new Set();
  const dropped = { atoms: 0, anisou: 0, ter: 0, link: 0, conect: 0 };
  const kept = [];
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const record = line.slice(0, 6);
    if (STRIP_RECORDS.has(record) && doomed.has(lineKey(line))) {
      gone.add(i);
      if (record === 'ATOM  ' || record === 'HETATM') {
        dropped.atoms++;
        removedSerials.add(serialOf(line));
      } else if (record === 'TER   ') dropped.ter++;
      else dropped.anisou++;
    }
  }
  const mentions = (chain, name, seq, ins) => doomed.has(
    `${chain.trim() || 'A'}|${(parseInt(seq, 10) || 0) | 0}|${ins || ' '}|${name.trim().toUpperCase()}`);
  for (let i = 0; i < lines.length; i++) {
    if (gone.has(i)) continue;
    const line = lines[i];
    const record = line.slice(0, 6);
    if (record === 'LINK  '
        && (mentions(line.slice(21, 22), line.slice(17, 20), line.slice(22, 26), line[26])
            || mentions(line.slice(51, 52), line.slice(47, 50), line.slice(52, 56), line[56]))) {
      dropped.link++;
      continue;
    }
    if (record === 'CONECT') {
      const first = parseInt(line.slice(6, 11), 10);
      const rest = [];
      for (let c = 11; c < 31; c += 5) {
        const field = line.slice(c, c + 5);
        if (field.trim()) rest.push(parseInt(field, 10));
      }
      if (removedSerials.has(first)) { dropped.conect++; continue; }
      if (rest.some((serial) => removedSerials.has(serial))) {
        const left = rest.filter((serial) => !removedSerials.has(serial));
        dropped.conect++;
        if (!left.length) continue;
        kept.push(`CONECT${String(first).padStart(5)}${left.map((s) => String(s).padStart(5)).join('')}`);
        continue;
      }
    }
    kept.push(line);
  }
  const out = kept.join('\n');

  // The assertion. Read it back, and hold the polymer to the source's, atom for
  // atom -- raw lines first, since that is the stronger claim, then the parsed
  // coordinates, which is the one that would catch a line this file mis-sliced.
  const linesOf = (body, prefix) => body.split('\n').filter((line) => line.startsWith(prefix));
  const sameLines = (a, b) => a.length === b.length && a.every((line, k) => line === b[k]);
  const polymerLines = linesOf(text, 'ATOM  ').filter((line) => !doomed.has(lineKey(line)));
  if (!sameLines(polymerLines, linesOf(out, 'ATOM  '))) {
    throw new Fault('the polymer changed while the ligand was taken out, so no file was written. '
      + 'That is a fault in this tool, not in the structure.');
  }
  const stillThere = linesOf(out, 'HETATM').filter((line) => doomed.has(lineKey(line)));
  if (stillThere.length) {
    throw new Fault(`${stillThere.length} atom(s) of what was named are still in the copy, so no `
      + 'file was written. That is a fault in this tool, not in the structure.');
  }
  const after = parseStructure(out, given.name || 'structure.pdb');
  const polymer = (s) => s.residues.filter((res) => res.kind === Kind.PROTEIN
    || res.kind === Kind.NUCLEIC);
  const before = polymer(structure);
  const afterPolymer = polymer(after);
  let polymerAtoms = 0;
  let same = before.length === afterPolymer.length;
  for (let r = 0; same && r < before.length; r++) {
    const one = before[r];
    const two = afterPolymer[r];
    same = one.name === two.name && one.seq === two.seq && one.insCode === two.insCode
      && one.end - one.start === two.end - two.start;
    for (let k = 0; same && k <= one.end - one.start; k++) {
      const i = one.start + k;
      const j = two.start + k;
      same = structure.x[i] === after.x[j] && structure.y[i] === after.y[j]
        && structure.z[i] === after.z[j] && structure.atomName[i] === after.atomName[j];
      polymerAtoms++;
    }
  }
  if (!same) {
    throw new Fault('the polymer did not read back the same as the source, so no file was '
      + 'written. That is a fault in this tool, not in the structure.');
  }

  const removed = [...doomed.values()].map((res) => {
    const n = res.end - res.start + 1;
    let sx = 0; let sy = 0; let sz = 0;
    for (let i = res.start; i <= res.end; i++) {
      sx += structure.x[i]; sy += structure.y[i]; sz += structure.z[i];
    }
    const chain = structure.chains[res.chainIndex];
    return {
      residue: residueLabel(structure, res),
      chain: chain ? chain.id : '?', name: res.name,
      number: res.seq, insertion: res.insCode.trim(),
      kind: KIND_NAMES[res.kind], atoms: n,
      at: [sx / n, sy / n, sz / n].map((v) => Math.round(v * 1000) / 1000),
    };
  });
  const remaining = new Map();
  for (const res of after.residues) {
    if (res.kind === Kind.LIGAND || res.kind === Kind.ION || res.kind === Kind.WATER) {
      remaining.set(res.name, (remaining.get(res.name) || 0) + 1);
    }
  }

  return {
    pdb: out,
    removed,
    atoms_removed: removed.reduce((sum, item) => sum + item.atoms, 0),
    lines_dropped: dropped,
    // `atoms` is what the parser keeps (one position of an alternate conformer);
    // `atom_records` is every ATOM line in the file, which is what was compared.
    polymer: {
      residues: before.length, atoms: polymerAtoms, atom_records: polymerLines.length,
      unchanged: true,
    },
    still_in_it: Object.fromEntries(remaining),
  };
};

/**
 * Matched-position identity between two structures' sequences.
 *
 * "Matched-position" is the whole definition: residues are paired by the number
 * the file gives them -- chain A's 44 with chain A's 44 -- and the share that is
 * the same amino acid is the answer. Nothing is aligned. A design made from a
 * parent by sequence design or partial diffusion keeps its numbering, and for
 * that case pairing by number is exact; a general alignment would be a second
 * opinion about which residue is which, offered on exactly the case where there
 * is none to give. Where the numbering does not overlap and the lengths agree it
 * pairs by index and says so; where neither holds it refuses.
 */
ACTIONS.identity = (request) => {
  const read = (given, label) => {
    const text = String((given || {}).text || '');
    if (!text.trim()) throw new Fault(`no structure text was sent for ${label}`);
    return parseStructure(text, (given || {}).name || `${label}.pdb`);
  };
  const one = read(request.a, 'a');
  const two = read(request.b, 'b');

  const chainsOf = (structure) => {
    const out = new Map();
    for (const res of structure.residues) {
      if (res.kind !== Kind.PROTEIN && res.kind !== Kind.NUCLEIC) continue;
      const chain = structure.chains[res.chainIndex];
      const id = chain ? chain.id : '?';
      if (!out.has(id)) out.set(id, []);
      out.get(id).push({
        key: `${res.seq}${res.insCode.trim()}`, name: res.name,
        letter: residueLetter(res.name), label: `${id}${res.seq}${res.insCode.trim()}`,
      });
    }
    return out;
  };
  const left = chainsOf(one);
  const right = chainsOf(two);
  if (!left.size || !right.size) {
    throw new Fault(`${left.size ? request.b.name : request.a.name} has no polymer chain in it, `
      + 'so there is no sequence to compare.');
  }

  const chainA = request.chain_a ? String(request.chain_a).trim() : '';
  const chainB = request.chain_b ? String(request.chain_b).trim() : '';
  let pairs;
  if (chainA || chainB) {
    const a = chainA || chainB;
    const b = chainB || chainA;
    for (const [id, side, found] of [[a, 'first', left], [b, 'second', right]]) {
      if (!found.has(id)) {
        throw new Fault(`the ${side} structure has no polymer chain ${id}; it has `
          + `${[...found.keys()].join(', ')}.`);
      }
    }
    pairs = [[a, b]];
  } else {
    pairs = [...left.keys()].filter((id) => right.has(id)).map((id) => [id, id]);
    if (!pairs.length) {
      throw new Fault(`the two share no chain id (${[...left.keys()].join(', ')} against `
        + `${[...right.keys()].join(', ')}). Say which chain is which with chain_a and chain_b.`);
    }
  }

  const chains = [];
  let aligned = 0;
  let identical = 0;
  for (const [idA, idB] of pairs) {
    const a = left.get(idA);
    const b = right.get(idB);
    const byKey = new Map(b.map((res) => [res.key, res]));
    const shared = a.filter((res) => byKey.has(res.key));
    let how = 'residue number';
    let matched;
    if (shared.length >= Math.min(a.length, b.length) / 2) {
      matched = shared.map((res) => [res, byKey.get(res.key)]);
    } else if (a.length === b.length) {
      how = 'index';
      matched = a.map((res, k) => [res, b[k]]);
    } else {
      throw new Fault(`chain ${idA} (${a.length} residues) and chain ${idB} (${b.length}) are `
        + 'neither numbered alike nor the same length, and this pairs position with position '
        + 'rather than aligning. Crop one to the other\'s residues first, or compare the '
        + 'sequences by hand.');
    }
    const differences = [];
    let same = 0;
    for (const [x, y] of matched) {
      const hit = x.letter === 'X' || y.letter === 'X' ? x.name === y.name : x.letter === y.letter;
      if (hit) same++;
      else differences.push({ at: x.label, was: x.letter, now: y.letter });
    }
    aligned += matched.length;
    identical += same;
    chains.push({
      chain_a: idA, chain_b: idB, paired_by: how,
      length_a: a.length, length_b: b.length,
      aligned: matched.length, identical: same,
      identity: matched.length ? Math.round((same / matched.length) * 10000) / 10000 : null,
      only_in_a: a.length - matched.length, only_in_b: b.length - matched.length,
      differences: differences.slice(0, 40),
      differences_not_shown: Math.max(0, differences.length - 40),
    });
  }
  const unpaired = !chainA && !chainB
    ? { only_in_a: [...left.keys()].filter((id) => !right.has(id)),
      only_in_b: [...right.keys()].filter((id) => !left.has(id)) }
    : {};

  return {
    identity: aligned ? Math.round((identical / aligned) * 10000) / 10000 : null,
    identical, aligned, chains, ...unpaired,
    how_to_read: 'identity is identical positions over positions paired, from the residue '
      + 'numbers the files carry (or by index where those do not overlap and the lengths '
      + 'agree: the `paired_by` of each chain says which). Residues present in only one '
      + 'are counted in only_in_a and only_in_b and are not in the denominator. Nothing '
      + 'was aligned, so this is a number about a design and its own parent, and about '
      + 'nothing else.',
  };
};

/**
 * Is this thing a rotor on an axle, and about which axis does it turn?
 *
 * The same measurement the Motion tab makes when it opens: which chains move
 * together, what symmetry each part has, and the period that implies. An agent
 * designing a motor needs this before it can ask for a scan, and guessing the
 * split by hand is exactly the tedium the viewer exists to remove.
 */
ACTIONS.assembly = (request) => {
  const structure = parse(request);
  // `guessSplit` answers with named molecules -- {rotor: {name, chains}} --
  // rather than bare chain lists, and the chains the caller asked for win over
  // its guess either way.
  const guess = guessSplit(structure);
  const rotorChains = asked(request.rotor) || (guess && guess.rotor.chains);
  let axleChains = asked(request.axle) || (guess && guess.axle.chains);
  // Naming the whole thing as the rotor is how you ask about a ring that has
  // nothing through it yet, and the guess then fills the axle in out of the
  // same chains -- which used to come back as "chain B is in both the rotor and
  // the axle", a refusal about an argument the caller never passed. There is
  // one part here, so answer the question that has an answer.
  if (rotorChains && axleChains && !asked(request.axle)
      && axleChains.every((id) => rotorChains.includes(id))) {
    axleChains = null;
  }
  if (!rotorChains || !axleChains) {
    const alone = rotorChains || structure.chains.map((chain) => chain.id);
    const measured = ACTIONS.symmetry({ ...request, chains: alone });
    return {
      splittable: false,
      why: rotorChains
        ? 'these chains are one part, so there is nothing here for them to turn against. '
          + 'Measured on their own instead -- this is what `symmetry_axis` returns.'
        : 'there is only one molecule here, so there is nothing for it to turn against',
      chains: structure.chains.map((chain) => chain.id),
      ...measured,
    };
  }

  let parts;
  try {
    parts = splitComponents(structure, rotorChains, axleChains, null);
  } catch (error) {
    throw new Fault(error.message);
  }
  const axis = detectAxis(parts.rotor, parts.axle, request.axis || null);
  // Which landscape this structure actually has. The same verdict the Motion
  // tab opens on, in the same words, so the agent and the panel cannot
  // disagree about whether a thing is a rotor.
  const verdict = rotationalCase(structure, null);

  return {
    splittable: true,
    how: (guess && guess.how) || 'the chains you named',
    rotor: rotorChains,
    axle: axleChains,
    rotor_name: guess ? guess.rotor.name : '',
    axle_name: guess ? guess.axle.name : '',
    rotor_atoms: parts.rotor.count,
    axle_atoms: parts.axle.count,
    rotor_fold: axis.rotorFold,
    axle_fold: axis.axleFold,
    // Whether the axis came out of the structure's own symmetry or was the
    // best line available. Everything is measured about it, so the two deserve
    // different confidence and this says which it was.
    axis_measured: axis.measured,
    expected_period: round(expectedPeriod(axis.rotorFold, axis.axleFold), 3),
    landscape: verdict.kind,
    verdict: verdict.why,
    axis: {
      direction: axis.direction.map((v) => round(v, 6)),
      point: axis.point.map((v) => round(v, 3)),
      source: axis.source || '',
    },
  };
};

/**
 * Copy a subunit around an axis: the step that turns a binder into a rotor.
 *
 * This is the one thing the agent could not do and most needed. A rotary motor
 * is a C-symmetric ring turning on an axle, and a design pipeline gives you
 * *one* subunit docked against that axle. Replicating it about the axle's own
 * axis is what makes the ring -- and because the subunit is already at the
 * right radius and the right orientation, the rotation alone places every copy
 * correctly. No docking, no radius to choose.
 *
 *     keep    chains written once: the axle
 *     repeat  chains written `copies` times, each turned 360/copies further
 *
 * The copies are entries into the viewer's own PDB writer, which already
 * applies a per-entry matrix and already hands out non-colliding chain ids --
 * so this is arrangement, not a second coordinate pipeline.
 */
ACTIONS.ring = (request) => {
  const structure = parse(request);
  const repeat = asked(request.repeat) || [];
  const keep = asked(request.keep) || [];
  const copies = Math.round(number(request.copies, 0));

  if (!repeat.length) throw new Fault('say which chains to repeat (`repeat`)');
  if (!(copies >= 2 && copies <= 60)) {
    throw new Fault('`copies` has to be between 2 and 60: it is the symmetry of the ring');
  }
  const overlap = repeat.filter((id) => keep.includes(id));
  if (overlap.length) {
    throw new Fault(`chain ${overlap.join(', ')} cannot be both repeated and kept`);
  }

  const present = new Set(structure.chains.map((chain) => chain.id));
  const missing = [...repeat, ...keep].filter((id) => !present.has(id));
  if (missing.length) {
    throw new Fault(`this structure has no chain ${missing.join(', ')}. `
      + `It has ${[...present].join(', ')}.`);
  }

  const axis = ringAxis(structure, repeat, keep, request.axis);
  const rise = number(request.rise, 0);
  const repeatMask = maskOfChains(structure, repeat);
  const entries = [];
  if (keep.length) {
    entries.push({ structure, mask: maskOfChains(structure, keep), matrix: null });
  }
  for (let k = 0; k < copies; k++) {
    entries.push({
      structure,
      mask: repeatMask,
      matrix: turnAbout(axis.direction, axis.point, (360 * k) / copies, rise * k),
    });
  }

  const maps = chainIdsFor(entries);
  const fit = ringFit(structure, repeatMask, keep.length ? maskOfChains(structure, keep) : null,
                      axis, copies, rise);
  return {
    pdb: writePDB(entries, {
      title: `proteinCAD C${copies} ring: ${repeat.join('')} about `
        + (keep.length ? keep.join('') : 'its own axis'),
    }),
    copies,
    fit,
    // Which chains came out as what, because every later call -- the scan, the
    // axis measurement -- is asked in terms of these names.
    axle_chains: keep.length ? [...maps[0].values()] : [],
    rotor_chains: maps.slice(keep.length ? 1 : 0).flatMap((map) => [...map.values()]),
    axis: {
      direction: axis.direction.map((v) => round(v, 6)),
      point: axis.point.map((v) => round(v, 3)),
      source: axis.source,
    },
    note: `one subunit turned into a C${copies} ring. Measure it with assembly_axis `
      + 'before scanning: the fold it reports is what the scan means.',
  };
};

/**
 * Move whole chains: the arrangement step no design run can do for you.
 *
 * Every protocol here either builds a chain against something (binder) or
 * samples a symmetric set of them (symmetry). Neither can answer "put the
 * stator twenty-eight angstroms out from the axle, at forty degrees, eight
 * angstroms up" -- and for a rotary motor that sentence *is* the design. It
 * was the one gap that forced a guess: the agent could assemble what a model
 * handed it and replicate a subunit, but not place a part.
 *
 * Said in the frame a motor is actually described in -- an axis, a radius, an
 * angle and a rise -- rather than as a matrix nobody can check by eye. The
 * axis defaults to the long axis of whatever is *not* moving, because the part
 * that stays is the axle.
 *
 *     radius  push the moved chains to this distance from the axis
 *     turn    then rotate them about it, in degrees
 *     rise    then slide them along it
 *     shift   then translate by an explicit vector, in the file's own frame
 *
 * The clash count against the chains that did not move is returned with the
 * result rather than left to be asked for, because a placement that
 * interpenetrates is not a placement and the number is what says so.
 */
ACTIONS.place = (request) => {
  const structure = parse(request);
  const move = asked(request.move) || [];
  if (!move.length) throw new Fault('say which chains to move (`move`)');

  const present = new Set(structure.chains.map((chain) => chain.id));
  const missing = move.filter((id) => !present.has(id));
  if (missing.length) {
    throw new Fault(`this structure has no chain ${missing.join(', ')}. `
      + `It has ${[...present].join(', ')}.`);
  }
  const stay = [...present].filter((id) => !move.includes(id));

  const hasRadius = request.radius !== undefined && request.radius !== null;
  const turn = number(request.turn, 0);
  const rise = number(request.rise, 0);
  const vector = Array.isArray(request.shift) && request.shift.length === 3
    ? request.shift.map((v) => number(v, 0))
    : null;
  if (request.shift !== undefined && request.shift !== null && !vector) {
    throw new Fault('`shift` is a translation in angstroms: [x, y, z]');
  }
  if (!hasRadius && !turn && !rise && !vector) {
    throw new Fault('nothing to do: give at least one of `radius`, `turn`, `rise` or `shift`');
  }

  const axis = placeAxis(structure, move, stay, request.axis);
  const moveMask = maskOfChains(structure, move);
  const stayMask = stay.length ? maskOfChains(structure, stay) : null;

  const before = centroidOf(structure, moveMask);
  const radial = radiusFrom(axis, before);
  let matrix = identity();
  if (hasRadius) {
    const wanted = number(request.radius, radial.distance);
    matrix = mul(translateBy(scaled(radial.direction, wanted - radial.distance)), matrix);
  }
  if (turn || rise) {
    matrix = mul(turnAbout(axis.direction, axis.point, turn, rise), matrix);
  }
  if (vector) matrix = mul(translateBy(vector), matrix);

  const entries = [];
  if (stayMask) entries.push({ structure, mask: stayMask, matrix: null });
  entries.push({ structure, mask: moveMask, matrix });

  const after = applyTo(matrix, before);
  const settled = radiusFrom(axis, after);
  const clashes = stayMask
    ? overlaps(movedAtoms(structure, moveMask, matrix), movedAtoms(structure, stayMask, null))
    : 0;
  const atoms = movedAtoms(structure, moveMask, matrix).length / 3;
  const perAtom = atoms ? clashes / atoms : 0;
  const bad = perAtom > 0.1;

  const maps = chainIdsFor(entries);
  return {
    pdb: writePDB(entries, {
      title: `proteinCAD place: ${move.join('')} about ${stay.length ? stay.join('') : 'its own axis'}`,
    }),
    moved: [...maps[stayMask ? 1 : 0].values()],
    stayed: stayMask ? [...maps[0].values()] : [],
    applied: {
      radius: hasRadius ? round(number(request.radius, radial.distance), 3) : null,
      turn: turn || null,
      rise: rise || null,
      shift: vector ? vector.map((v) => round(v, 3)) : null,
    },
    centroid: { before: before.map((v) => round(v, 3)), after: after.map((v) => round(v, 3)) },
    radius_from_axis: { before: round(radial.distance, 3), after: round(settled.distance, 3) },
    axis: {
      direction: axis.direction.map((v) => round(v, 6)),
      point: axis.point.map((v) => round(v, 3)),
      source: axis.source,
    },
    fit: {
      clashes,
      moved_atoms: atoms,
      clashes_per_atom: round(perAtom, 3),
      fits: !bad,
      verdict: bad
        ? `this placement overlaps what stayed put at ${clashes} atom pairs across `
          + `${atoms} atoms. Move it further out, or turn it to a gap.`
        : `placed clear: ${clashes} overlapping atom pairs across ${atoms} atoms.`,
    },
    note: 'arrangement only -- no model chose this, and nothing about the interface '
      + 'has been designed. Sequence the result with fold_design if you want it to be real.',
  };
};

/**
 * A part of a structure, named either by its chains or by a selection.
 *
 * Every interface and motion tool here used to key on chain ids, which quietly
 * decided what could be asked: a latch caged against the core of a
 * single-chain bundle is residues 100-130 of chain A, and there was no way to
 * put that to any of them. So a side may now be chain ids, a selection
 * expression in the viewer's own language, or a list of residue labels -- and
 * which it was read as comes back in the reply, because "chain A" and
 * "chain A and resi 1-95" differing by one clause should not differ silently.
 */
function partOf(structure, value, what) {
  const present = new Set(structure.chains.map((chain) => chain.id));
  const ids = asked(value);
  if (ids && ids.length && ids.every((id) => present.has(id))) {
    const residues = [];
    const keep = new Set(ids);
    structure.residues.forEach((res, index) => {
      const chain = structure.chains[res.chainIndex];
      if (chain && keep.has(chain.id)) residues.push(index);
    });
    return {
      how: 'chains',
      whole: true,
      chains: ids,
      residues,
      label: `chain${ids.length > 1 ? 's' : ''} ${ids.join(', ')}`,
    };
  }

  let residues;
  try {
    residues = siteResidues(structure, value);
  } catch (error) {
    if (error instanceof Fault) {
      // The commonest way to get here is a run of chain ids written as one
      // word, so say that first when it is what happened -- "unknown selection
      // keyword ABCD" is true and useless.
      const run = ids && ids.length === 1 && ids[0].length > 1
        && [...ids[0]].every((id) => present.has(id));
      throw new Fault(`\`${what}\` is neither chains of this structure nor a selection it `
        + `understands. ${run
          ? `If "${ids[0]}" is meant to be ${ids[0].length} chains, write `
            + `"${[...ids[0]].join(', ')}": ids are separated by commas or spaces.`
          : `This structure has ${[...present].join(', ')}, and as a selection: `
            + `${error.message}`}`);
    }
    throw error;
  }
  const chains = [...new Set(residues.map((index) => {
    const chain = structure.chains[structure.residues[index].chainIndex];
    return chain ? chain.id : '?';
  }))];
  // Whole chains after all, written the long way. Worth knowing, because a part
  // that is whole chains has an axis that can be measured and a part that is a
  // stretch of one does not.
  const whole = chains.every((id) => {
    let total = 0;
    for (const res of structure.residues) {
      const chain = structure.chains[res.chainIndex];
      if (chain && chain.id === id) total++;
    }
    return total === residues.filter((index) =>
      (structure.chains[structure.residues[index].chainIndex] || {}).id === id).length;
  });
  return {
    how: 'selection',
    whole,
    chains,
    residues,
    label: Array.isArray(value) ? `${residues.length} named residues` : String(value),
  };
}

/**
 * What the costs say about the degree of freedom a part has.
 *
 * A sentence rather than a label, because the interesting answers are the
 * negative ones: a part that resists everything equally is not a joint, and
 * calling it revolute because the turn happened to be cheapest is the overclaim
 * this exists to avoid.
 */
function readJoint(costs, ratio) {
  const { open, slide, turn } = costs;
  if (slide === undefined) {
    return `measured along the opening direction only, at ${round(open, 4)}. That is a cost `
      + 'with nothing to be a cost against on its own -- compare it with the same number '
      + 'for a variant of this design, or for one you know comes apart.';
  }
  if (!(turn > 0) && !(slide > 0)) return 'neither -- nothing resists either motion';
  // A latch is a part that comes off more easily than it does anything else.
  if (open < 0.5 * Math.min(slide, turn)) {
    return 'it comes away from the rest more cheaply than it slides or turns, which is a '
      + 'part that uncages rather than a joint that runs';
  }
  if (ratio !== null && ratio < 0.5) return 'prismatic: it slides more easily than it turns';
  if (ratio !== null && ratio > 2) return 'revolute: it turns more easily than it slides';
  return 'neither clearly -- the motions cost within a factor of two of each other, so this '
    + 'is a loose contact rather than a joint with one degree of freedom';
}

/** The nodes an elastic network gave a part, by residue. */
function nodesOfPart(network, part, what) {
  const nodes = [];
  for (const residue of part.residues) {
    const node = network.nodeOfResidue.get(residue);
    if (node !== undefined) nodes.push(node);
  }
  if (!nodes.length) {
    throw new Fault(`none of \`${what}\` is in the network -- those residues have no `
      + 'backbone atom, or they were left out of it');
  }
  return nodes;
}

/**
 * The elastic-network modes of a structure: its cheapest motions, and what a
 * motion you name costs.
 *
 * Two questions in one action, because they are asked together and because the
 * expensive half -- building the network -- is shared. The modes say where a
 * thing hinges. The costs say whether the joint you think you have built is the
 * joint you built: a `slide` cost well under a `turn` cost is a prismatic joint,
 * the other way round is revolute, and two similar numbers mean it is neither
 * and the part is simply loose.
 *
 * The mode vectors are not returned. Each is three numbers per residue, so six
 * modes of a rotor is tens of thousands of floats through a tool reply, and
 * nothing downstream of here can use them -- what is readable is the shape:
 * collectivity, which chains move, where it pivots, and about what axis.
 *
 * That axis is the one number a mode vector was needed for. A guiding potential
 * that turns one domain against another wants an origin and an axis, and the
 * origin was obtainable (the hinges' centroid) while the axis was not -- so each
 * mode carries `pivot_centroid` and `hinge_axis`, the rotation that best fits
 * its displacement field about that point. Fitted, and said to be.
 *
 * `parts` is `per_chain` for a part that is not a chain: a stretch of one chain,
 * or a selection, read the way `moving` is. Two lobes of one monomer are the
 * case it exists for, and `per_chain` cannot see them.
 */
ACTIONS.modes = (request) => {
  const structure = parse(request);
  const count = Math.max(1, Math.min(Number(request.modes) || 6, 24));

  // `chains` may be chain ids, a selection expression or residue labels. It is
  // not only chains any more because the parts worth analysing are not only
  // chains -- see `partOf`.
  const over = request.chains === undefined || request.chains === null || request.chains === ''
    ? null : partOf(structure, request.chains, 'chains');

  let network;
  try {
    network = elasticNetwork(structure, {
      residues: over ? over.residues : null,
      cutoff: request.cutoff === undefined || request.cutoff === null
        ? undefined : Number(request.cutoff),
    });
  } catch (error) {
    if (error instanceof ModesError) throw new Fault(error.message);
    throw error;
  }

  let solved;
  try {
    solved = lowestModes(network, count, {
      iterations: request.iterations ? Number(request.iterations) : 0,
    });
  } catch (error) {
    if (error instanceof ModesError) throw new Fault(error.message);
    throw error;
  }

  // Named parts, to be reported on the way per_chain is. Read the way `moving`
  // is -- chains, a selection, or residue labels -- and said back as what each
  // was read as, because "chain A" and "chain A and resi 1-95" differ by a
  // clause and should not differ silently.
  const askedParts = request.parts === undefined || request.parts === null || request.parts === ''
    ? [] : (Array.isArray(request.parts) ? request.parts : [request.parts]);
  if (askedParts.length > 12) {
    throw new Fault(`\`parts\` takes at most 12 selections, and this has ${askedParts.length}`);
  }
  const named = askedParts.map((value, index) => {
    const part = partOf(structure, value, `parts[${index}]`);
    return { part, nodes: nodesOfPart(network, part, `parts[${index}]`) };
  });
  const seen = new Set();
  for (const { part } of named) {
    if (seen.has(part.label)) {
      throw new Fault(`\`parts\` names \`${part.label}\` twice, and each part is reported under `
        + 'its own name. Say them differently, or once.');
    }
    seen.add(part.label);
  }

  // The joint half, only when asked: it needs to know which part moves.
  let joint = null;
  if (request.moving !== undefined && request.moving !== null && request.moving !== '') {
    const part = partOf(structure, request.moving, 'moving');
    const nodes = new Set(nodesOfPart(network, part, 'moving'));
    if (nodes.size >= network.count) {
      throw new Fault('everything in the network is in `moving`, and a rigid motion of '
        + 'everything costs nothing by definition. Name the part that moves, or widen the '
        + 'network with `chains`.');
    }

    // `open` is always available: it is measured between two centroids and
    // needs no axis. `slide` and `turn` need one, and an axis can only be
    // measured for a part that is whole chains -- a stretch of one chain has no
    // symmetry of its own to measure an axis from, so for those two the caller
    // has to say what the axis is or do without them.
    const opened = motionOfNodes(network, nodes, null, 'open');
    const costs = { open: motionCost(network, opened.field) };
    const overlaps = { open: overlapWith(solved.modes, opened.field).cumulative };
    let axis = null;
    let axisNote = '';
    const given = request.axis && request.axis.direction;
    const stay = [...new Set(network.chainOf)].filter((id) => !part.chains.includes(id));
    // A stretch of one chain has no symmetry to measure an axis from, but the
    // modes have already said where this structure turns: take the hinge axis
    // of the mode in which THIS part turns most like a rigid body about it.
    const fitted = !given && !(part.whole && stay.length) ? fittedAxis(network, solved.modes, nodes) : null;
    if (given || (part.whole && stay.length)) {
      axis = placeAxis(structure, part.chains, stay, given ? request.axis : null);
    } else if (fitted && fitted.axis) {
      axis = fitted.axis;
      axisNote = `The axis is fitted, not measured: ${fitted.axis.source}. It is the hinge `
        + 'axis of one mode, which is as good as that mode is a rotation -- `hinge_axis.'
        + 'explained` says how good. Pass `axis` to measure about another.';
    } else {
      axisNote = 'No slide or turn: those are measured about an axis, and this part is a '
        + 'stretch of a chain rather than whole chains, so there is no symmetry to measure '
        + (fitted
          ? `one from, and no hinge axis the modes gave describes its motion: the best was `
            + `mode ${fitted.mode}'s, at a cosine of ${round(fitted.overlap, 3)} with that mode `
            + `against the ${FITTED_AXIS_FLOOR} it takes to be above chance. `
          : 'one from, and none of the modes found a hinge to fit one about. ')
        + 'Pass `axis` explicitly to get them (any mode\'s `hinge_axis` is one). `open` '
        + 'needs no axis.';
    }
    if (axis) {
      for (const kind of ['slide', 'turn']) {
        const motion = motionOfNodes(network, nodes, axis, kind);
        costs[kind] = motionCost(network, motion.field);
        overlaps[kind] = overlapWith(solved.modes, motion.field).cumulative;
      }
    }

    const ratio = costs.turn > 0 ? costs.slide / costs.turn : null;
    joint = {
      moving: part.label,
      read_as: part.how,
      moving_residues: part.residues.length,
      moving_nodes: nodes.size,
      against_nodes: network.count - nodes.size,
      axis: axis ? {
        direction: axis.direction.map((v) => round(v, 6)),
        point: axis.point.map((v) => round(v, 3)),
        source: axis.source,
      } : null,
      open_cost: round(costs.open, 6),
      open_overlap: overlaps.open,
      open_direction: opened.direction.map((v) => round(v, 6)),
      slide_cost: costs.slide === undefined ? null : round(costs.slide, 6),
      turn_cost: costs.turn === undefined ? null : round(costs.turn, 6),
      slide_over_turn: ratio === null || ratio === undefined ? null : round(ratio, 4),
      slide_overlap: overlaps.slide === undefined ? null : overlaps.slide,
      turn_overlap: overlaps.turn === undefined ? null : overlaps.turn,
      reads_as: readJoint(costs, ratio),
      note: 'costs are in γ·Å² with γ = 1, so ratios are what to read and the absolute '
        + 'values are only comparable with each other. The overlaps say how much of each '
        + "motion the modes above account for: near 1 means the structure's own cheapest "
        + 'motion is the one you asked about, near 0 means it is not.'
        + (axis
          ? ' They divide by the whole one-sided field, which includes the structure drifting '
            + 'as the part moves -- that part costs nothing and is in no mode -- so they read '
            + 'low even for a joint that is exactly what the modes do, and the costs, which '
            + 'cannot see it, can look cheap beside them. For two lobes of one chain, `hinge` '
            + 'asks the same turn with that taken out.'
          : '')
        + (axisNote ? ` ${axisNote}` : ''),
    };
  }
  // The hinge half, only when asked: two lobes of the chain and the pivot
  // between them, none of them cut out of it.
  let hinge = null;
  if (request.hinge !== undefined && request.hinge !== null && request.hinge !== '') {
    try {
      hinge = hingeOf(structure, network, solved, request.hinge);
    } catch (error) {
      if (error instanceof ModesError) throw new Fault(error.message);
      throw error;
    }
  }
  return {
    nodes: solved.nodes,
    springs: solved.springs,
    cutoff: solved.cutoff,
    chains: [...new Set(network.chainOf)],
    internal_dof: solved.internal_dof,
    rigid_modes: solved.rigid_modes,
    lanczos_steps: solved.iterations,
    unconverged: solved.modes.filter((mode) => !mode.converged).map((mode) => mode.index),
    modes: solved.modes.map((mode) => ({
      index: mode.index,
      eigenvalue: round(mode.eigenvalue, 6),
      frequency: round(mode.frequency, 5),
      stiffness_vs_softest: round(mode.eigenvalue / Math.max(1e-12, solved.modes[0].eigenvalue), 3),
      collectivity: mode.collectivity,
      hinges: mode.hinges,
      hinge_count: mode.hinge_count,
      moves_most: mode.moves_most,
      per_chain: mode.per_chain,
      ...(named.length ? {
        per_part: Object.fromEntries(named.map(({ part }, k) => [
          part.label, displacementOf(network, mode.vector, [named[k].nodes])[0]])),
      } : {}),
      pivot_centroid: mode.pivot ? mode.pivot.centroid.map((v) => round(v, 3)) : null,
      hinge_axis: mode.pivot && mode.pivot.axis ? {
        direction: mode.pivot.axis.direction.map((v) => round(v, 5)),
        point: mode.pivot.centroid.map((v) => round(v, 3)),
        explained: round(mode.pivot.axis.explained, 4),
        fitted_over: mode.pivot.axis.nodes,
      } : null,
      converged: mode.converged,
      // Unrounded. A converged residual is 1e-12 and rounding it to nine
      // places prints 0, which reads as exact rather than as converged.
      residual: mode.residual,
    })),
    ...(named.length ? {
      parts: named.map(({ part, nodes: inPart }) => ({
        part: part.label,
        read_as: part.how,
        chains: part.chains,
        residues: part.residues.length,
        nodes: inPart.length,
      })),
    } : {}),
    joint,
    ...(hinge ? { hinge } : {}),
    unit: solved.unit,
    note: 'an anisotropic network model: one node per residue at its Cα, equal springs '
      + 'within the cutoff, nothing else. The lowest modes are the large collective '
      + 'motions and that is what it is good for. It is not a force field, the '
      + 'eigenvalues are ratios rather than energies, and a mode with a collectivity '
      + 'near zero is one loop or a terminus flapping rather than a mechanism. '
      + '`pivot_centroid` is the centre of a mode\'s hinges and `hinge_axis` is the rotation '
      + 'that best fits its displacement field about that point: FITTED, not measured from '
      + 'any symmetry, and only as good as `explained` says (near 1 is a clean hinge, low is '
      + 'a mode that is not a rotation there). Its sign is arbitrary. `per_part` is '
      + '`per_chain` for the selections in `parts`.',
  };
};

/**
 * A hinge inside one chain: a fixed lobe, a moving lobe and a pivot, all three
 * selections on the chain as it is. Nothing is cut out or relabelled, because a
 * chain cut in two is a different network -- the springs across the cut are the
 * hinge, and they are what is being asked about.
 *
 * Three questions, answered per mode so the one that matters can be read:
 *
 *   how much each lobe moves   `moves`, the number `per_chain` gives a chain
 *   how much each deforms      `deforms`, the share of the lobe's motion that is
 *                              not a rigid motion of the lobe (0 = a rigid body)
 *   whether the mode IS the    `overlap` with the requested motion, and the
 *   hinge                      screw axis of the two lobes' own relative motion,
 *                              with how far it passes from the pivot named
 *
 * The requested motion is the two lobes turning against each other about the
 * pivot's centroid -- counter-rotating by default, `share` 0.5 -- and it is
 * compared with the modes with its rigid-body part taken out. A turn of one
 * lobe about a point moves that lobe's own centre of mass, and a real mode has
 * no centre-of-mass motion at all, so most of that field's size is drift that
 * costs nothing and no mode can hold: the cost, blind to it, says "cheap", and a
 * cosine, which is not, says "the modes do not do this". Both were describing
 * the same motion; they disagreed about how big it was. Counter-rotating takes
 * some of the drift out (it cancels the net turn) and projecting takes out the
 * rest, so cost and overlap are of the same vector.
 *
 * When no axis is given it is the mode's own: the screw axis of the lobes'
 * relative motion in the mode they turn against each other most like rigid
 * bodies. That is fitted FROM the modes, and the overlap about it is therefore a
 * ceiling on what the modes could say -- `axis.source` says so. An axis the
 * design intends, passed in, is the test the modes did not write.
 */
const HINGE_KEYS = ['fixed', 'moving', 'pivot', 'axis', 'share'];
const HINGE_MIN_NODES = 4;
// Rules of thumb, not calibrated: a turn within about 37 degrees of the line
// between the lobes is a twist of the chain on itself, and one more than 60
// degrees off it is a bend at the pivot.
const HINGE_TWIST = 0.8;
const HINGE_BEND = 0.5;
// Directions tried through the same pivot to say what an axis scores when it is
// not special. Fixed, so the same question gets the same answer twice.
const HINGE_SWEEP = 64;

function hingeOf(structure, network, solved, ask) {
  if (typeof ask !== 'object' || ask === null || Array.isArray(ask)) {
    throw new Fault('`hinge` is an object: {fixed, moving, pivot}, each a selection on the chain '
      + '(`resi 1-75`, chain ids, or residue labels), and optionally `axis` and `share`.');
  }
  const stray = Object.keys(ask).filter((key) => !HINGE_KEYS.includes(key));
  if (stray.length) {
    throw new Fault(`\`hinge\` has no ${stray.map((key) => `\`${key}\``).join(', ')}. It takes `
      + `${HINGE_KEYS.map((key) => `\`${key}\``).join(', ')}.`);
  }

  const named = {};
  for (const key of ['fixed', 'moving', 'pivot']) {
    if (ask[key] === undefined || ask[key] === null || ask[key] === '') {
      throw new Fault(`\`hinge.${key}\` is missing. A hinge is three selections: the lobe that `
        + 'holds still (`fixed`), the lobe that swings (`moving`) and the residues it swings '
        + 'about (`pivot`).');
    }
    const part = partOf(structure, ask[key], `hinge.${key}`);
    named[key] = { part, nodes: nodesOfPart(network, part, `hinge.${key}`) };
  }
  const { fixed, moving, pivot } = named;

  const inFixed = new Set(fixed.nodes);
  const both = moving.nodes.filter((node) => inFixed.has(node));
  if (both.length) {
    throw new Fault(`\`hinge.fixed\` and \`hinge.moving\` share ${both.length} residue`
      + `${both.length > 1 ? 's' : ''}, and a residue cannot both hold still and swing. Say them `
      + 'so they do not overlap: the residues of the joint itself belong to neither, and go in '
      + '`pivot`.');
  }
  for (const key of ['fixed', 'moving']) {
    if (named[key].nodes.length < HINGE_MIN_NODES) {
      throw new Fault(`\`hinge.${key}\` has ${named[key].nodes.length} residue`
        + `${named[key].nodes.length === 1 ? '' : 's'} in the network, and a lobe needs at least `
        + `${HINGE_MIN_NODES} for its own motion to be told from a point's.`);
    }
  }

  const share = ask.share === undefined || ask.share === null ? 0.5 : Number(ask.share);
  if (!Number.isFinite(share) || share < 0 || share > 1) {
    throw new Fault(`\`hinge.share\` is how the turn is divided, from 0 to 1: 0.5 has the lobes `
      + 'counter-rotate equally, 1 turns the moving lobe and holds the fixed one still. Got '
      + `${JSON.stringify(ask.share)}.`);
  }

  let given = null;
  let givenNote = '';
  if (ask.axis !== undefined && ask.axis !== null) {
    const direction = Array.isArray(ask.axis) ? ask.axis : ask.axis.direction;
    const numbers = Array.isArray(direction) && direction.length === 3 ? direction.map(Number) : null;
    if (!numbers || !numbers.every(Number.isFinite) || Math.hypot(...numbers) < 1e-9) {
      throw new Fault('`hinge.axis` is a direction [x, y, z] that is not zero, or an object with '
        + 'that as its `direction`. The turn is about the pivot\'s centroid, so it needs no point.');
    }
    const size = Math.hypot(...numbers);
    given = numbers.map((v) => v / size);
    if (!Array.isArray(ask.axis) && ask.axis.point) {
      givenNote = ' Its `point` was not used: the turn is about the pivot\'s centroid.';
    }
  }

  const centroidOf = (nodes) => {
    const c = [0, 0, 0];
    for (const i of nodes) { c[0] += network.x[i]; c[1] += network.y[i]; c[2] += network.z[i]; }
    return c.map((v) => v / nodes.length);
  };
  const distance = (a, b) => Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2]);
  const pivotPoint = centroidOf(pivot.nodes);
  const fixedCentre = centroidOf(fixed.nodes);
  const movingCentre = centroidOf(moving.nodes);
  // Which way the chain runs between the lobes. A turn about it is a twist of
  // the chain on itself; a turn across it is a bend at the pivot. A mode can be
  // either and both are rigid-lobe rotations, so the axis alone does not say
  // which was found.
  const apart = distance(fixedCentre, movingCentre);
  const line = apart > 1e-9
    ? movingCentre.map((v, a) => (v - fixedCentre[a]) / apart) : null;
  const lineCosine = (direction) => (line && direction
    ? Math.abs(direction[0] * line[0] + direction[1] * line[1] + direction[2] * line[2]) : null);
  const kindOf = (cosine) => (cosine === null ? null
    : cosine >= HINGE_TWIST ? 'twist' : cosine <= HINGE_BEND ? 'bend' : 'oblique turn');

  const basis = rigidBasis(network);
  const requestedAbout = (direction) => withoutRigid(
    network,
    counterRotation(network, fixed.nodes, moving.nodes, { direction, point: pivotPoint }, share),
    basis);

  // What every mode does to the two lobes, measured.
  const fits = solved.modes.map((mode) => {
    const fixedFit = rigidFit(network, fixed.nodes, mode.vector);
    const movingFit = rigidFit(network, moving.nodes, mode.vector);
    return { mode, fixedFit, movingFit, screw: relativeMotion(fixedFit, movingFit, pivotPoint) };
  });

  // The axis: given, or the one a mode turns the lobes about most like a hinge.
  let chosen = null;
  let closest = null;
  if (given) {
    chosen = { direction: given, source: `given: direction ${given.map((v) => round(v, 4)).join(', ')} `
      + `through the pivot's centroid.${givenNote}` };
  } else {
    for (const fit of fits) {
      if (!fit.screw.direction) continue;
      const cosine = overlapWith([fit.mode], requestedAbout(fit.screw.direction).field).cumulative;
      if (!closest || cosine > closest.cosine) closest = { fit, cosine };
    }
    if (closest && closest.cosine >= FITTED_AXIS_FLOOR) {
      chosen = {
        direction: closest.fit.screw.direction,
        source: `fitted, not given: mode ${closest.fit.mode.index}'s own axis, the one these lobes `
          + `turn about most like rigid bodies (cosine ${round(closest.cosine, 3)} with that mode, `
          + `pitch ${round(closest.fit.screw.pitch, 3)} A/rad). Taken from the modes, so the overlap `
          + 'about it is the most the modes could say about their own hinge; pass `hinge.axis` for '
          + 'a test they did not write.',
      };
    }
  }

  let requested = null;
  let overlaps = null;
  if (chosen) {
    const { field, rigidShare } = requestedAbout(chosen.direction);
    overlaps = overlapWith(solved.modes, field);
    const best = overlaps.overlaps.reduce((x, y) => (y.overlap > x.overlap ? y : x));

    // What an axis scores when it is nothing special. Two lobes that are rigid
    // turn against each other about ANY axis through the pivot at little cost,
    // so the first few modes together can account for a turn about almost any
    // axis -- a made-up one scored 0.99 on calmodulin. Said alongside, so that
    // a high total is not read as the axis having been confirmed.
    const totals = [];
    const singles = [];
    for (let k = 0; k < HINGE_SWEEP; k++) {
      // A Fibonacci spiral: evenly spread over the sphere, and the same every time.
      const z = 1 - (2 * k + 1) / HINGE_SWEEP;
      const ring = Math.sqrt(1 - z * z);
      const angle = k * Math.PI * (3 - Math.sqrt(5));
      const tried = overlapWith(solved.modes,
        requestedAbout([ring * Math.cos(angle), ring * Math.sin(angle), z]).field);
      totals.push(tried.cumulative);
      singles.push(Math.max(...tried.overlaps.map((row) => row.overlap)));
    }
    const median = (list) => [...list].sort((x, y) => x - y)[Math.floor(list.length / 2)];
    requested = {
      overlap: overlaps.cumulative,
      best_mode: best.mode,
      best_mode_overlap: best.overlap,
      typical_axis: {
        overlap: round(median(totals), 4),
        best_mode_overlap: round(median(singles), 4),
        tried: HINGE_SWEEP,
      },
      rigid_share: rigidShare === null ? null : round(rigidShare, 4),
    };
  }

  const rows = fits.map((fit) => {
    const [fixedMoves, movingMoves] = displacementOf(network, fit.mode.vector,
      [fixed.nodes, moving.nodes]);
    const screw = fit.screw;
    const cosine = chosen && screw.direction
      ? Math.abs(screw.direction[0] * chosen.direction[0] + screw.direction[1] * chosen.direction[1]
        + screw.direction[2] * chosen.direction[2])
      : null;
    return {
      mode: fit.mode.index,
      overlap: overlaps ? overlaps.overlaps.find((row) => row.mode === fit.mode.index).overlap : null,
      fixed: { moves: fixedMoves, deforms: fit.fixedFit.deforms === null ? null : round(fit.fixedFit.deforms, 4) },
      moving: { moves: movingMoves, deforms: fit.movingFit.deforms === null ? null : round(fit.movingFit.deforms, 4) },
      turn: screw.direction ? {
        direction: screw.direction.map((v) => round(v, 5)),
        point: screw.point.map((v) => round(v, 3)),
        pivot_offset: round(screw.offset, 3),
        pitch: round(screw.pitch, 3),
        axis_cosine: cosine === null ? null : round(cosine, 4),
        line_cosine: round(lineCosine(screw.direction), 4),
        kind: kindOf(lineCosine(screw.direction)),
      } : null,
      converged: fit.mode.converged,
    };
  });

  const unconverged = solved.modes.filter((mode) => !mode.converged).map((mode) => mode.index);
  const deformsOf = (row) => [row.fixed.deforms, row.moving.deforms]
    .map((v) => (v === null ? 'n/a' : v.toFixed(2))).join(' and ');
  let reads;
  if (!chosen) {
    reads = closest
      ? `no hinge between these lobes: the closest any mode comes to turning them against each `
        + `other about an axis through the pivot is mode ${closest.fit.mode.index}, at a cosine of `
        + `${round(closest.cosine, 3)}, under the ${FITTED_AXIS_FLOOR} that is chance. Name the `
        + 'axis you intend with `hinge.axis` to ask about that one.'
      : 'no hinge between these lobes: in none of the modes do they turn against each other at '
        + 'all, they only move together.';
  } else {
    const top = rows.find((row) => row.mode === requested.best_mode);
    const kind = kindOf(lineCosine(chosen.direction));
    const typical = requested.typical_axis;
    // Two rigid lobes turn against each other about every axis through the pivot
    // at little cost, so a strong overlap is not yet evidence about THIS axis:
    // it is, when it beats what an arbitrary axis gets from its best mode.
    const strong = requested.best_mode_overlap >= 0.7;
    const singled = requested.best_mode_overlap - typical.best_mode_overlap >= 0.1;
    const softness = round(solved.modes[top.mode - 1].eigenvalue
      / Math.max(1e-12, solved.modes[0].eigenvalue), 2);
    const phrase = kind === 'oblique turn' ? 'an oblique turn' : `a ${kind}`;
    const how = softness === 1 ? 'the softest mode' : `${softness} times the softest mode's stiffness`;
    reads = (strong
      ? `mode ${top.mode} ${singled ? 'turns' : 'comes closest to turning'} the lobes against each `
        + `other about this axis (${phrase}, overlap ${requested.best_mode_overlap}, ${how})`
        + (singled
          ? `, and that singles this axis out: a typical axis through this pivot gets ${typical.best_mode_overlap} `
            + 'from its best mode'
          : `, but that does not single this axis out: a typical axis through this pivot gets ${typical.best_mode_overlap} `
            + 'from its best mode, because two rigid lobes turn against each other about almost any axis')
      : `no single mode is this turn: the best is mode ${top.mode} at ${requested.best_mode_overlap}, `
        + `against ${typical.best_mode_overlap} for a typical axis through this pivot`)
      + `. In mode ${top.mode} the fixed and moving lobes deform ${deformsOf(top)} (0 is a rigid body) `
      + `and its own screw axis passes ${top.turn ? top.turn.pivot_offset : 'n/a'} A from the pivot. `
      + `All ${solved.modes.length} modes together account for ${requested.overlap}, against `
      + `${typical.overlap} for a typical axis: that total says whether the lobes can turn against `
      + 'each other, not which axis they turn about.';
  }
  if (unconverged.length) {
    reads = `NOT READ YET: mode${unconverged.length > 1 ? 's' : ''} ${unconverged.join(', ')} did `
      + 'not converge, so the lowest modes may be missing or mixed and every number here is '
      + 'provisional -- rerun with `iterations` 140. Provisionally, ' + reads;
  }

  const describe = ({ part, nodes }) => ({
    read_as: part.how, selection: part.label, residues: part.residues.length, nodes: nodes.length,
  });
  return {
    fixed: describe(fixed),
    moving: describe(moving),
    pivot: { ...describe(pivot), point: pivotPoint.map((v) => round(v, 3)) },
    geometry: {
      lobe_centroids_apart: round(apart, 2),
      pivot_to_fixed: round(distance(pivotPoint, fixedCentre), 2),
      pivot_to_moving: round(distance(pivotPoint, movingCentre), 2),
    },
    axis: chosen ? {
      direction: chosen.direction.map((v) => round(v, 5)),
      point: pivotPoint.map((v) => round(v, 3)),
      line_cosine: round(lineCosine(chosen.direction), 4),
      kind: kindOf(lineCosine(chosen.direction)),
      source: chosen.source,
    } : null,
    requested_motion: {
      moving: round(share, 4),
      fixed: round(-(1 - share), 4),
      read_as: share === 0.5 ? 'counter-rotating equally about the pivot'
        : share === 1 ? 'the moving lobe turns and the fixed lobe holds still'
          : `the moving lobe turns ${round(share, 3)} and the fixed lobe ${round(-(1 - share), 3)}`,
    },
    requested,
    modes: rows,
    converged: unconverged.length === 0,
    reads_as: reads,
    note: 'The requested motion is the two lobes turning against each other about the pivot\'s '
      + 'centroid, with nothing in between moved. Its rigid-body part (drift of the whole '
      + 'structure, which costs nothing and which no mode can contain) is removed before the '
      + 'overlaps and the cost are taken, so they are all of the same vector: `rigid_share` is '
      + 'how much of the raw field that was. `overlap` is cumulative over the modes returned, '
      + 'and `typical_axis` is what the same motion about other axes through this pivot scores, '
      + 'the median of a fixed sweep: when the two are close the total says nothing about this '
      + 'axis, and `best_mode_overlap` is the number to read. `moves` is the number `per_chain` '
      + "gives; `deforms` is the share of that lobe's own motion that is not a rigid motion of "
      + 'the lobe, so read it only where `moves` is not small. `turn` is MEASURED from the '
      + "lobes' own motion in that mode: the screw axis of the moving lobe against the fixed "
      + 'one, `pivot_offset` angstroms from the pivot you named, `pitch` the angstroms the '
      + 'lobes also slide along it per radian they turn (0 is a pure hinge), and `kind` a '
      + 'twist of the chain on itself, a bend across it, or between (by `line_cosine`, its '
      + 'angle to the line joining the lobes). Its sign is arbitrary. The thresholds behind '
      + '`kind` and the sentence in `reads_as` are rules of thumb, not calibrated.',
  };
}

/**
 * The axis a stretch of one chain turns about, taken from the modes.
 *
 * For each mode with a fitted hinge axis, ask how much of that mode the moving
 * part turning rigidly about it accounts for -- the cosine between the mode and
 * that turn -- and take the mode where it is most. Chosen that way rather than
 * as "the softest" because the softest mode of a structure is often a loop, and
 * the part the caller named is what decides which hinge is the one in question.
 *
 * Null when no mode has a hinge to fit an axis about. `{axis: null, ...}` when
 * some does and none of them describes this part's motion above chance.
 */
const FITTED_AXIS_FLOOR = 0.1;

function fittedAxis(network, modes, nodes) {
  let best = null;
  for (const mode of modes) {
    const pivot = mode.pivot;
    if (!pivot || !pivot.axis) continue;
    const axis = { direction: pivot.axis.direction, point: pivot.centroid };
    let field;
    try { field = motionOfNodes(network, nodes, axis, 'turn').field; } catch { continue; }
    const overlap = Math.abs(overlapWith([mode], field).cumulative);
    if (!best || overlap > best.overlap) best = { mode, axis, overlap };
  }
  if (!best) return null;
  // A hinge axis that describes none of the part's motion is not an axis for it.
  // Random directions in a network this size agree with a mode at about
  // 1/sqrt(3N) -- 0.06 for ninety residues -- so a cosine under 0.1 is noise,
  // and a slide-versus-turn verdict about it would be a confident wrong answer.
  if (best.overlap < FITTED_AXIS_FLOOR) return { axis: null, mode: best.mode.index, overlap: best.overlap };
  return {
    axis: {
      direction: best.axis.direction,
      point: best.axis.point,
      source: `mode ${best.mode.index}'s hinge axis, the one this part turns about most like `
        + `a rigid body (cosine ${round(best.overlap, 3)} with that mode, `
        + `${round(best.mode.pivot.axis.explained, 3)} of its motion explained by the rotation)`,
    },
    mode: best.mode.index,
    overlap: best.overlap,
  };
}

/**
 * Where a part can sit: sweep the arrangement and score every one of them.
 *
 * `place` puts a part at one (radius, turn, rise) and counts the clashes there.
 * Its own documentation then tells the caller to "sweep the radius and keep the
 * smallest that clears", which is a loop a person or an agent was expected to
 * run by hand, one call at a time, with no score to rank the survivors by -- so
 * the usual outcome was the first arrangement that did not clash rather than
 * the best one. This runs the loop, and ranks by the same packing score the
 * rotational landscape uses: buried area against overlap.
 *
 * It is not docking. The search is three parameters in the cylindrical frame of
 * a measured axis -- out, round, along -- not six rigid-body degrees of
 * freedom, and the score is geometry rather than an energy. For a part that
 * belongs on an axis those three are the arrangement, which is why this is
 * worth having; for a part that does not, this is the wrong question and
 * `rotational_case` will have said so already.
 *
 * `require` is the half this was missing. The packing score says which
 * arrangements fit. It says nothing about whether the two carboxylates that
 * have to share a calcium come out four angstroms apart or forty, and for a
 * mechanism that is usually the whole criterion. Without it the only way to
 * apply one was to read the `keep` shortlist, measure each row with
 * `measure_interface`, find none of the five any good and sweep again -- which
 * is hand-checking a shortlist rather than searching a space, and on a sweep of
 * two thousand arrangements it means the answer is whatever happened to survive
 * into the first five. So each requirement is measured on EVERY arrangement and
 * the ranking is over the ones that meet all of them: the winner is the
 * best-packing arrangement that does what was asked, rather than the
 * best-packing arrangement with the criterion applied to its shortlist
 * afterwards by hand.
 *
 * The diagnostics are as much the point as the filter. When nothing meets a
 * requirement the reply says which one, and the closest the whole sweep came to
 * it -- because "0 of 2085" with no reason attached is another round of
 * guessing, which is the thing being fixed.
 *
 * The winner is applied by handing it back to `place`, not by a second
 * implementation of the same transform: the file this returns is the file
 * `place` would return for the numbers it reports, and tools/check_agent.mjs
 * asserts that the arrangement it scored is the arrangement it wrote.
 */
ACTIONS.fit = (request) => {
  const structure = parse(request);
  const move = asked(request.move) || [];
  if (!move.length) throw new Fault('say which chains to place (`move`)');

  const present = new Set(structure.chains.map((chain) => chain.id));
  const missing = move.filter((id) => !present.has(id));
  if (missing.length) {
    throw new Fault(`this structure has no chain ${missing.join(', ')}. `
      + `It has ${[...present].join(', ')}.`);
  }
  const stay = [...present].filter((id) => !move.includes(id));
  if (!stay.length) {
    throw new Fault('every chain is in `move`, so there is nothing to place it against. '
      + 'Name the part that moves.');
  }

  const axis = placeAxis(structure, move, stay, request.axis);
  const { rotor, axle } = splitComponents(structure, move, stay, null);
  const radial = radiusFrom(axis, rotor.centre());

  // Defaults chosen to be the sweep somebody would have run by hand: a little
  // inside the current radius out to well past it, a whole turn at the step the
  // Motion tab defaults to, and no slide unless asked. Each is overridable and
  // the reply says what was swept.
  //
  // Except for a part already centred on the axis. Radius here means the same
  // thing it means in `place` -- the distance of the moving part's centroid
  // from the axis -- so for a ring, whose centroid is *on* the axis, sweeping
  // it would shift the whole ring sideways off its own axle. That is never the
  // arrangement anybody wanted, so the default for a centred part is to leave
  // the radius alone and sweep the turn, and the reply says which it did. A
  // radius given explicitly is still honoured: shifting a ring off-axis is a
  // real thing to ask, just not a thing to ask for by accident.
  const centred = radial.distance < 2;
  const radii = sweepOf(request.radius,
    centred ? radial.distance : Math.max(0, radial.distance - 6),
    centred ? radial.distance : radial.distance + 24, 2, 'radius');
  const turns = sweepOf(request.turn, 0, 345, 15, 'turn');
  const rises = sweepOf(request.rise, 0, 0, 1, 'rise');
  const total = radii.length * turns.length * rises.length;
  if (total > 4000) {
    throw new Fault(`that is ${total} arrangements to score, which is more than the 4000 `
      + 'this will do in one call. Coarsen a step, or narrow a range -- a coarse sweep '
      + 'followed by a fine one around the winner is both faster and easier to read.');
  }

  // What the caller is looking for, as opposed to what packs best. Read before
  // the sweep runs, so a requirement naming a residue this structure does not
  // have is refused in milliseconds rather than after two thousand
  // arrangements have been scored against it.
  const wanted = requirementsOf(structure, request.require, move);
  const pairs = wanted.reduce((sum, need) => sum
    + (need.constant ? 0 : (need.moving.length / 3) * (need.fixed.length / 3)), 0);
  if (pairs * total > REQUIREMENT_PAIRS) {
    throw new Fault(`measuring those requirements on all ${total} arrangements is `
      + `${Math.round((pairs * total) / 1e6)} million atom pairs, more than the `
      + `${Math.round(REQUIREMENT_PAIRS / 1e6)} million this will do in one call. Name a `
      + 'site rather than a whole chain on one side of each requirement -- '
      + '"chain B and resi 40-60", or the residue labels themselves -- or coarsen the '
      + 'sweep.');
  }

  const rows = [];
  for (const radius of radii) {
    // Rotation about the axis preserves distance from it, so translating
    // radially first and turning afterwards is the same composition `place`
    // applies -- which is what lets the winner be handed back to it.
    const shifted = offsetComponent(rotor, radial.direction, radius - radial.distance);
    const scorer = new GeometricScorer();
    scorer.prepare(shifted, axle, axis);
    const outward = translateBy(scaled(radial.direction, radius - radial.distance));
    for (const turn of turns) {
      for (const rise of rises) {
        const point = scorer.score(turn, rise);
        const row = {
          radius: round(radius, 3),
          turn: round(turn, 3),
          rise: round(rise, 3),
          score: point.score,
          bsa: point.bsa,
          contacts: point.contacts,
          clashes: point.clashes,
        };
        if (wanted.length) {
          // The same matrix `place` composes for these three numbers, so what a
          // requirement is measured on is the arrangement that gets written --
          // the same guarantee the packing score already has.
          const matrix = mul(turnAbout(axis.direction, axis.point, turn, rise), outward);
          measureRequirements(wanted, matrix, row, point.clashes);
        }
        rows.push(row);
      }
    }
  }

  const byScore = [...rows].sort((a, b) => a.score - b.score);
  const clear = byScore.filter((row) => !row.clashes);
  const meeting = wanted.length ? byScore.filter((row) => row.meets) : byScore;
  const clearAndMeeting = wanted.length ? clear.filter((row) => row.meets) : clear;
  const keep = Math.max(1, Math.min(Number(request.keep) || 5, 40));
  const chosen = clearAndMeeting.length ? clearAndMeeting[0] : null;

  // What `top` is a ranking of, in order of how much of what was asked for its
  // rows satisfy. Named in the reply rather than left to be inferred, because a
  // shortlist of arrangements that fail the requirement reads exactly like one
  // of arrangements that pass.
  let ranked;
  if (clearAndMeeting.length) {
    ranked = { rows: clearAndMeeting,
               of: wanted.length ? 'clash-free, and meets every requirement' : 'clash-free' };
  } else if (wanted.length && meeting.length) {
    ranked = { rows: meeting, of: 'meets every requirement -- but every one of these clashes' };
  } else if (clear.length) {
    ranked = { rows: clear,
               of: wanted.length ? 'clash-free -- NONE of these meets the requirements'
                 : 'clash-free' };
  } else {
    ranked = { rows: byScore,
               of: wanted.length
                 ? 'every arrangement -- none is clash-free and none meets the requirements'
                 : 'every arrangement -- none of them is clash-free' };
  }

  const reply = {
    swept: {
      radius: edgesOf(radii), turn: edgesOf(turns), rise: edgesOf(rises), arrangements: total,
    },
    axis: {
      direction: axis.direction.map((v) => round(v, 6)),
      point: axis.point.map((v) => round(v, 3)),
      source: axis.source,
    },
    moved: move,
    against: stay,
    radius_as_loaded: round(radial.distance, 3),
    radius_swept: radii.length > 1 ? 'yes' : (centred
      ? `no: the moving part's centroid is ${round(radial.distance, 2)} Å from the axis, so `
        + 'it is centred on it -- a ring rather than a part standing off it. Sweeping the '
        + 'radius would shift the whole thing sideways off its own axis. Pass a `radius` '
        + 'range explicitly if that is what you meant.'
      : 'no: one radius was given'),
    clash_free: clear.length,
    best: byScore[0],
    best_clear: chosen,
    top: ranked.rows.slice(0, keep),
    top_is: ranked.of,
    note: 'ranked by the same packing score the rotational landscape uses -- buried area '
      + 'against overlap, in arbitrary units, lower is better packed. It is geometry, not '
      + 'an energy: it says which arrangements pack, and nothing about whether an interface '
      + 'designed there would bind. Nothing has been designed yet either way.',
  };

  if (wanted.length) {
    reply.required = wanted.map((need) => reportRequirement(need, total));
    reply.meets_requirements = meeting.length;
    reply.clash_free_and_meets = clearAndMeeting.length;
    reply.best_clear_means = 'the best-packing arrangement that is clash-free AND meets '
      + 'every requirement';
    // What the sweep would have returned had nothing been required, so the cost
    // of the criteria in packing is visible rather than a thing to take on trust.
    reply.best_ignoring_requirements = clear.length ? clear[0] : null;
  }

  // The winner applied by `place` itself, so the file and the numbers cannot
  // disagree about what was chosen. Written even when nothing is clash-free --
  // the same thing `place` does with an arrangement that overlaps -- because a
  // reply shaped one way when it succeeds and another when it does not is a
  // branch every caller has to get right, and the clash count travels with the
  // file either way.
  const applied = chosen || ranked.rows[0];
  const placed = ACTIONS.place({
    structure: request.structure,
    move,
    radius: applied.radius,
    turn: applied.turn,
    rise: applied.rise,
    axis: { direction: axis.direction, point: axis.point },
  });
  reply.pdb = placed.pdb;
  reply.fit = placed.fit;
  reply.chose = applied;
  reply.verdict = verdictOf({ chosen, wanted, total, clear, meeting, clearAndMeeting, byScore });
  return reply;
};

/** What the sweep came to, in one paragraph, with the reason when it is bad news. */
function verdictOf({ chosen, wanted, total, clear, meeting, clearAndMeeting, byScore }) {
  if (chosen) {
    return `${clear.length} of ${total} arrangements are clash-free`
      + (wanted.length ? ` and ${clearAndMeeting.length} of those meet every requirement` : '')
      + `; the best packs at ${chosen.score} with ${chosen.bsa} square Angstroms buried, at `
      + `radius ${chosen.radius}, turned ${chosen.turn}°`
      + `${chosen.rise ? `, risen ${chosen.rise} Å` : ''}.`;
  }
  if (wanted.length && !meeting.length) {
    return `nothing in the ${total} arrangements swept meets what was asked. `
      + `${unmetRequirements(wanted, total)} The best arrangement the sweep did find has `
      + 'been written anyway, with what it measures, so you can see how far off it is -- '
      + 'but it does NOT meet the requirement, and running the same sweep again will give '
      + 'the same answer.';
  }
  if (wanted.length) {
    return `${meeting.length} of ${total} arrangements meet every requirement and not one `
      + `of them is clash-free; the best still has ${meeting[0].clashes} overlapping atom `
      + 'pairs, and that is what has been written. Widen the radius range outwards, or add '
      + 'a rise sweep -- a part can be clear only at the right height.';
  }
  return `none of the ${total} arrangements swept is free of clashes; the best still has `
    + `${byScore[0].clashes} overlapping atom pairs, and that is what has been written. `
    + 'Widen the radius range outwards, or add a rise sweep -- a part can be clear only '
    + 'at the right height.';
}

// Measuring a requirement is a double loop over two sets of heavy atoms, once
// per arrangement, so the cost is pairs times arrangements. Named residues are
// a few hundred pairs an arrangement and free; two whole chains of a motor over
// a fine sweep is hundreds of millions, and is refused with the spelling that
// is not.
const REQUIREMENT_PAIRS = 6e8;

/**
 * The criteria an arrangement has to meet, read once, measured on all of them.
 *
 * Each side is named the way `measure_interface` names one -- chain ids, a
 * selection expression, or a list of residue labels -- so a requirement is
 * written in the same vocabulary used to measure the thing afterwards, and the
 * reply says which way each side was read.
 *
 * Two rules, and both are about what the question means rather than about the
 * implementation. A side has to be wholly on the part that moves or wholly on
 * the part that stays: a group straddling the two is half carried by the
 * arrangement and half not, so its distance to anything has no single value.
 * And the two sides may not overlap, for the reason `measure_interface` gives --
 * the distance from a thing to itself is zero in every arrangement.
 */
function requirementsOf(structure, given, move) {
  if (given === undefined || given === null) return [];
  const list = Array.isArray(given) ? given : [given];
  if (!list.length) return [];
  const moving = new Set(move);
  const labels = new Set();
  return list.map((raw, index) => {
    const what = list.length > 1 ? `require[${index}]` : 'require';
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
      throw new Fault(`\`${what}\` is an object naming two sides and what has to be true `
        + 'of them: {"between": ["A45"], "and": ["B12"], "max_distance": 6}');
    }
    if (raw.between === undefined || raw.between === null || raw.between === ''
      || raw.and === undefined || raw.and === null || raw.and === '') {
      throw new Fault(`\`${what}\` needs both sides: \`between\` and \`and\``);
    }
    const left = sideOf(structure, raw.between, `${what}.between`);
    const right = sideOf(structure, raw.and, `${what}.and`);
    const shared = left.residues.filter((i) => right.residues.includes(i));
    if (shared.length) {
      throw new Fault(`\`${what}\` has ${shared.length} residue`
        + `${shared.length > 1 ? 's' : ''} on both sides `
        + `(${labelsFor(structure, shared.slice(0, 4)).join(', ')}`
        + `${shared.length > 4 ? ', …' : ''}). A distance is between two parts that do `
        + 'not overlap.');
    }

    const minDistance = number(raw.min_distance, null);
    const maxDistance = number(raw.max_distance, null);
    const minContacts = number(raw.min_contacts, null);
    const cutoff = number(raw.cutoff, 4.5);
    if (minDistance === null && maxDistance === null && minContacts === null) {
      throw new Fault(`\`${what}\` does not say what has to be true. Give at least one of `
        + '`max_distance` (they come at least this close), `min_distance` (they stay at '
        + 'least this far apart) or `min_contacts` (this many heavy-atom pairs within '
        + '`cutoff`).');
    }
    if (minDistance !== null && !(minDistance >= 0)) {
      throw new Fault(`\`${what}.min_distance\` is a distance in angstroms`);
    }
    if (maxDistance !== null && !(maxDistance > 0)) {
      throw new Fault(`\`${what}.max_distance\` is a distance in angstroms, above zero`);
    }
    if (minDistance !== null && maxDistance !== null && minDistance > maxDistance) {
      throw new Fault(`\`${what}\` asks for a distance of at least ${minDistance} Å and at `
        + `most ${maxDistance} Å, which nothing can be`);
    }
    if (minContacts !== null && !(minContacts > 0 && Number.isInteger(minContacts))) {
      throw new Fault(`\`${what}.min_contacts\` is a whole number of atom pairs, one or more`);
    }
    if (!(cutoff > 0 && cutoff <= 20)) {
      throw new Fault(`\`${what}.cutoff\` is in angstroms, up to 20`);
    }

    // Which side the arrangement carries. One of each is the useful case, and
    // the only one where the measurement changes across the sweep at all; both
    // sides on one part is a constant, which is computed once and reported
    // plainly rather than filtered on as though it had discriminated.
    const leftMoves = sideMoves(structure, left, moving, `${what}.between`);
    const rightMoves = sideMoves(structure, right, moving, `${what}.and`);
    const atomsOf = (part) => {
      const xyz = [];
      for (const residue of part.residues) {
        const res = structure.residues[residue];
        if (res.kind === Kind.WATER) continue;
        for (let i = res.start; i <= res.end; i++) {
          if (structure.element[i] === 1) continue;    // heavy atoms only
          xyz.push(structure.x[i], structure.y[i], structure.z[i]);
        }
      }
      if (!xyz.length) throw new Fault(`\`${what}\`: ${part.label} has no heavy atoms`);
      return Float64Array.from(xyz);
    };
    const leftAtoms = atomsOf(left);
    const rightAtoms = atomsOf(right);

    // `partOf` labels a list of residues by how many there are, which is the
    // right thing in a reply about one interface and useless as the name of a
    // requirement: "1 named residues to 1 named residues" identifies nothing,
    // and two requirements written that way are indistinguishable. A side given
    // as labels is named by its labels.
    const nameOf = (part, value) => {
      if (!Array.isArray(value)) return part.label;
      const names = labelsFor(structure, part.residues);
      return names.length > 6 ? `${names.slice(0, 6).join('+')}+…` : names.join('+');
    };
    const leftName = nameOf(left, raw.between);
    const rightName = nameOf(right, raw.and);
    let label = `${leftName} to ${rightName}`;
    if (labels.has(label)) label = `${label} #${index + 1}`;
    labels.add(label);

    const need = {
      label,
      between: leftName,
      and: rightName,
      read_as: { between: left.how, and: right.how },
      carried_by_the_arrangement: leftMoves && rightMoves ? 'both sides'
        : leftMoves ? 'between' : rightMoves ? 'and' : 'neither side',
      asked: {
        min_distance: minDistance,
        max_distance: maxDistance,
        min_contacts: minContacts,
        cutoff,
      },
      min_distance: minDistance,
      max_distance: maxDistance,
      min_contacts: minContacts,
      cutoff,
      // The moving side is the one the matrix is applied to. Which of the two
      // it was does not matter past here, because a distance is symmetric.
      moving: leftMoves || !rightMoves ? leftAtoms : rightAtoms,
      fixed: leftMoves || !rightMoves ? rightAtoms : leftAtoms,
      constant: null,
      met: 0,
      met_and_clear: 0,
      closest: Infinity,
      furthest: 0,
      most_contacts: 0,
    };
    // Both sides on the same part: the arrangement moves them together, or
    // moves neither, so there is one value and it holds everywhere.
    if (leftMoves === rightMoves) {
      need.constant = approachOf(need.moving, null, need.fixed, cutoff);
    }
    return need;
  });
}

/** One side of a requirement, with the hint `partOf` cannot give on its own. */
function sideOf(structure, value, what) {
  try {
    return partOf(structure, value, what);
  } catch (error) {
    if (error instanceof Fault && typeof value === 'string'
      && /^[A-Za-z]\w*\d+(\s*[, ]\s*[A-Za-z]\w*\d+)*$/.test(value.trim())) {
      const list = value.trim().split(/\s*[, ]\s*/).filter(Boolean);
      throw new Fault(`${error.message} If "${value}" is meant to be residue `
        + `label${list.length > 1 ? 's' : ''}, pass ${JSON.stringify(list)} -- a list, `
        + 'not a string -- or write it as a selection, "chain A and resi 45".');
    }
    throw error;
  }
}

/** Does the arrangement carry this side? All of it, or none of it. */
function sideMoves(structure, part, moving, what) {
  let moves = 0;
  let stays = 0;
  for (const residue of part.residues) {
    const chain = structure.chains[structure.residues[residue].chainIndex];
    if (chain && moving.has(chain.id)) moves++; else stays++;
  }
  if (moves && stays) {
    throw new Fault(`\`${what}\` has ${moves} residue${moves > 1 ? 's' : ''} on the part `
      + `that moves and ${stays} on the part that stays. Half of it would be carried by `
      + 'the arrangement and half would not, so its distance to anything has no single '
      + 'value. Name a side that is all on one part.');
  }
  return moves > 0;
}

/**
 * The closest the two sides come, and how many pairs touch, with the moving
 * side transformed.
 *
 * Every pair, rather than a cell list: the closest approach has to be exact at
 * any separation -- `max_distance: 12` on two parts forty angstroms apart is a
 * question with an answer, and a cell list only finds what is inside one cell.
 * The cost is bounded by refusing the sweep up front instead.
 */
function approachOf(moving, matrix, fixed, cutoff) {
  let nearest = Infinity;
  let contacts = 0;
  const limit = cutoff * cutoff;
  for (let i = 0; i < moving.length; i += 3) {
    let x = moving[i];
    let y = moving[i + 1];
    let z = moving[i + 2];
    if (matrix) {
      const px = x;
      const py = y;
      const pz = z;
      x = matrix[0] * px + matrix[4] * py + matrix[8] * pz + matrix[12];
      y = matrix[1] * px + matrix[5] * py + matrix[9] * pz + matrix[13];
      z = matrix[2] * px + matrix[6] * py + matrix[10] * pz + matrix[14];
    }
    for (let j = 0; j < fixed.length; j += 3) {
      const dx = x - fixed[j];
      const dy = y - fixed[j + 1];
      const dz = z - fixed[j + 2];
      const d = dx * dx + dy * dy + dz * dz;
      if (d < nearest) nearest = d;
      if (d <= limit) contacts++;
    }
  }
  return { distance: Math.sqrt(nearest), contacts };
}

/** Does one arrangement meet one requirement? */
function metBy(need, got) {
  if (need.max_distance !== null && !(got.distance <= need.max_distance)) return false;
  if (need.min_distance !== null && !(got.distance >= need.min_distance)) return false;
  if (need.min_contacts !== null && !(got.contacts >= need.min_contacts)) return false;
  return true;
}

/** Every requirement, measured on one arrangement and recorded on its row. */
function measureRequirements(wanted, matrix, row, clashes) {
  row.measured = {};
  row.meets = true;
  for (const need of wanted) {
    const got = need.constant || approachOf(need.moving, matrix, need.fixed, need.cutoff);
    if (metBy(need, got)) {
      need.met++;
      if (!clashes) need.met_and_clear++;
    } else {
      row.meets = false;
    }
    if (got.distance < need.closest) need.closest = got.distance;
    if (got.distance > need.furthest) need.furthest = got.distance;
    if (got.contacts > need.most_contacts) need.most_contacts = got.contacts;
    row.measured[need.label] = { distance: round(got.distance, 3), contacts: got.contacts };
  }
}

/** One requirement, and what the whole sweep had to say about it. */
function reportRequirement(need, total) {
  const conditions = [];
  if (need.max_distance !== null) conditions.push(`within ${need.max_distance} Å`);
  if (need.min_distance !== null) conditions.push(`at least ${need.min_distance} Å apart`);
  if (need.min_contacts !== null) {
    conditions.push(`${need.min_contacts} or more heavy-atom pairs within ${need.cutoff} Å`);
  }
  let verdict;
  if (need.constant) {
    verdict = 'both sides of this are on the same part, so the arrangement moves them '
      + `together and it reads the same in every one of the ${total}: `
      + `${round(need.constant.distance, 2)} Å apart, ${need.constant.contacts} pair`
      + `${need.constant.contacts === 1 ? '' : 's'} within ${need.cutoff} Å. It is met `
      + `${need.met ? 'everywhere' : 'nowhere'}, and it cannot tell arrangements apart.`;
  } else if (!need.met) {
    verdict = `NOT MET by any of the ${total} arrangements. The closest they come is `
      + `${round(need.closest, 2)} Å, the furthest ${round(need.furthest, 2)} Å, with at `
      + `most ${need.most_contacts} pair${need.most_contacts === 1 ? '' : 's'} within `
      + `${need.cutoff} Å. Relax this, or sweep somewhere it could be true -- the same `
      + 'sweep will give the same answer.';
  } else if (!need.met_and_clear) {
    verdict = `met by ${need.met} of ${total} arrangements, every one of which clashes. `
      + 'This requirement and a clear fit are not both available in this sweep.';
  } else {
    verdict = `met by ${need.met} of ${total} arrangements, ${need.met_and_clear} of them `
      + 'clash-free.';
  }
  return {
    requirement: `${need.between} and ${need.and}: ${conditions.join(', and ')}`,
    label: need.label,
    read_as: need.read_as,
    carried_by_the_arrangement: need.carried_by_the_arrangement,
    asked: need.asked,
    met: need.met,
    met_and_clear: need.met_and_clear,
    across_the_sweep: {
      closest: Number.isFinite(need.closest) ? round(need.closest, 3) : null,
      furthest: round(need.furthest, 3),
      most_contacts: need.most_contacts,
    },
    verdict,
  };
}

/** Which requirement excluded everything, and by how far, in one sentence each. */
function unmetRequirements(wanted, total) {
  const unmet = wanted.filter((need) => !need.met);
  if (!unmet.length) {
    return `Every requirement is met by some arrangement, but no single one of the ${total} `
      + 'meets them all at once: they are in conflict rather than merely tight.';
  }
  return unmet.map((need) => {
    const bits = [];
    if (need.max_distance !== null && !(need.closest <= need.max_distance)) {
      bits.push(`${need.between} never comes within ${need.max_distance} Å of ${need.and} `
        + `(closest ${round(need.closest, 2)} Å)`);
    }
    if (need.min_distance !== null && !(need.furthest >= need.min_distance)) {
      bits.push(`${need.between} is never ${need.min_distance} Å clear of ${need.and} `
        + `(furthest ${round(need.furthest, 2)} Å)`);
    }
    if (need.min_contacts !== null && !(need.most_contacts >= need.min_contacts)) {
      bits.push(`${need.between} never makes ${need.min_contacts} contacts with `
        + `${need.and} (most ${need.most_contacts})`);
    }
    if (!bits.length) {
      bits.push(`no arrangement satisfies all of "${need.label}" at once (closest `
        + `${round(need.closest, 2)} Å, at most ${need.most_contacts} contacts)`);
    }
    return `${bits.join('; ')}.`;
  }).join(' ');
}

/** One axis of the sweep, from {min, max, step} or a sensible default. */
function sweepOf(given, low, high, step, what) {
  if (given === undefined || given === null) return ladder(low, high, step, what);
  if (typeof given === 'number') return [Number(given)];
  if (Array.isArray(given)) {
    const list = given.map(Number).filter((v) => Number.isFinite(v));
    if (!list.length) throw new Fault(`\`${what}\` is an empty list`);
    return list;
  }
  const from = number(given.min, low);
  const to = number(given.max, high);
  const by = number(given.step, step);
  return ladder(Math.min(from, to), Math.max(from, to), by, what);
}

function ladder(low, high, step, what) {
  if (!(step > 0)) throw new Fault(`the \`${what}\` step has to be positive`);
  if (high <= low) return [round(low, 4)];
  const count = Math.floor((high - low) / step + 1e-9) + 1;
  if (count > 400) throw new Fault(`${count} ${what} steps is too many; widen the step`);
  return Array.from({ length: count }, (_, i) => round(low + i * step, 4));
}

function edgesOf(list) {
  if (list.length < 2) return { at: list[0], steps: 1 };
  return { from: list[0], to: list[list.length - 1], step: round(list[1] - list[0], 4),
    steps: list.length };
}

/** The same rigid part, moved along a direction. Coordinates only: that is all the scorer reads. */
function offsetComponent(component, direction, distance) {
  const moved = new Component(component.name, component.chains);
  const count = component.count;
  moved.x = new Float64Array(count);
  moved.y = new Float64Array(count);
  moved.z = new Float64Array(count);
  moved.radii = component.radii;
  for (let i = 0; i < count; i++) {
    moved.x[i] = component.x[i] + direction[0] * distance;
    moved.y[i] = component.y[i] + direction[1] * distance;
    moved.z[i] = component.z[i] + direction[2] * distance;
  }
  return moved;
}

/**
 * Two things competing for one site: does the second displace the first?
 *
 * Written for the LOCKR shape -- a latch caged against the core of a helical
 * bundle, and a key peptide that is supposed to throw it off -- but the
 * question is general: one site, two binders, which wins.
 *
 * What this can settle, and what it cannot, is the whole point of it being one
 * tool rather than three calls the caller assembles into a conclusion.
 *
 * **Settled geometrically.** Whether the key even targets the groove the latch
 * occupies. If the two bind different faces of the core there is no
 * competition and the switch cannot work by this mechanism, however good the
 * two interfaces are on their own -- and that is a decisive finding available
 * before anything is expressed. `groove_overlap` is it.
 *
 * **Suggestive only.** Which of them buries more. Buried area tracks affinity
 * across interfaces of similar chemistry and does not decide it, so the
 * comparison is reported and is not called an affinity ordering.
 *
 * **Not computed at all, and said so in the reply.** The ΔΔG that the design
 * actually turns on. Two reasons, and neither is shyness. There is no energy
 * function in this build unless PyRosetta is installed, and even with one the
 * comparison is not between two ΔΔGs: the latch is *tethered* to the core by a
 * loop and the key is free in solution, so the latch competes at an effective
 * concentration the key has to beat. That term is a property of the linker, it
 * is not in the coordinates, and a tool that quietly compared two interface
 * energies would be wrong in the direction that flatters the design.
 */
ACTIONS.compete = (request) => {
  const closedGiven = request.closed || request.structure;
  if (!closedGiven) throw new Fault('`closed` is the state with the latch on: a structure');
  const closed = parse({ structure: closedGiven });
  if (!request.core) throw new Fault('`core` says which residues the latch is caged against');
  if (!request.latch) throw new Fault('`latch` says which residues come off');

  const core = partOf(closed, request.core, 'core');
  const latch = partOf(closed, request.latch, 'latch');
  const shared = core.residues.filter((index) => latch.residues.includes(index));
  if (shared.length) {
    throw new Fault(`${shared.length} residues are in both \`core\` and \`latch\`. They are `
      + 'the two sides of an interface, so they cannot overlap.');
  }

  const latchSide = ACTIONS.interface({
    structure: closedGiven,
    between: request.latch,
    and: request.core,
    cutoff: request.cutoff,
    skip_adjacent: request.skip_adjacent,
  });

  // How much the latch costs to lift off, and whether the structure's own
  // cheapest motions are that motion. A latch the model cannot move is not a
  // latch, whatever the interface says.
  let motion = null;
  try {
    const modes = ACTIONS.modes({
      structure: closedGiven,
      modes: Number(request.modes) || 4,
      moving: request.latch,
    });
    motion = {
      open_cost: modes.joint.open_cost,
      open_overlap: modes.joint.open_overlap,
      softest_collectivity: modes.modes[0].collectivity,
      hinges: modes.modes[0].hinges.slice(0, 4),
      reads_as: modes.joint.reads_as,
      note: 'the cost of lifting the latch straight off, in the elastic network, and how '
        + 'much of that motion the softest modes account for. A high overlap means the '
        + "structure's own easiest motion is the latch opening, which is what a switch "
        + 'should look like before anything binds it.',
    };
  } catch (error) {
    if (!(error instanceof Fault)) throw error;
    motion = { unavailable: error.message };
  }

  const reply = {
    cutoff: latchSide.cutoff,
    core: core.label,
    latch: latch.label,
    latch_interface: {
      residues: latchSide.residues_each_side,
      contacts: latchSide.contacts,
      closest_approach: latchSide.closest_approach,
      core_residues_touched: latchSide.contacting_residues.and,
      skipped_adjacent: latchSide.skipped_adjacent,
      verdict: latchSide.verdict,
    },
    motion,
  };

  // The key half is optional, because half the question -- is the latch
  // actually caged, and can it move -- is worth answering on its own while the
  // key is still being designed.
  const keyGiven = request.open;
  if (!keyGiven || !request.key) {
    reply.verdict = 'the latch side only. Give `open` (the key-bound state) and `key` to '
      + 'get the competition, which is the half that decides whether it switches.';
    reply.not_computed = NOT_COMPUTED;
    return reply;
  }

  const openState = parse({ structure: keyGiven });
  const openCore = partOf(openState, request.core, 'core');
  const key = partOf(openState, request.key, 'key');
  const keySide = ACTIONS.interface({
    structure: keyGiven,
    between: request.key,
    and: request.core,
    cutoff: request.cutoff,
    skip_adjacent: request.skip_adjacent,
  });

  // The two states have to be talking about the same core, or the comparison is
  // between a groove and a different groove. Checked by residue label, which is
  // what survives being written to a file and read back.
  const labelOf = (structure, index) => {
    const res = structure.residues[index];
    const chain = structure.chains[res.chainIndex];
    return `${chain ? chain.id : '?'}${res.seq}`;
  };
  const closedCore = new Set(core.residues.map((index) => labelOf(closed, index)));
  const openCoreLabels = new Set(openCore.residues.map((index) => labelOf(openState, index)));
  const sameCore = closedCore.size === openCoreLabels.size
    && [...closedCore].every((label) => openCoreLabels.has(label));

  const latchTouches = new Set(latchSide.contacting_residues.and);
  const keyTouches = new Set(keySide.contacting_residues.and);
  const both = [...latchTouches].filter((label) => keyTouches.has(label));
  const overlap = latchTouches.size ? both.length / latchTouches.size : 0;

  // Keyed by the cutoff that was used, which is not always the default -- a
  // bare backbone needs a wider one and the caller is told to pass it.
  const band = `within_${latchSide.cutoff}`;
  const latchContacts = latchSide.contacts[band] || 0;
  const keyContacts = keySide.contacts[band] || 0;

  reply.key = key.label;
  reply.same_core_in_both_states = sameCore;
  reply.key_interface = {
    residues: keySide.residues_each_side,
    contacts_within_4_5: keyContacts,
    closest_approach: keySide.closest_approach,
    core_residues_touched: keySide.contacting_residues.and,
    verdict: keySide.verdict,
  };
  reply.groove_overlap = {
    share_of_latch_site_the_key_also_touches: round(overlap, 3),
    both_touch: both.slice(0, 20),
    latch_only: [...latchTouches].filter((label) => !keyTouches.has(label)).slice(0, 20),
    key_only: [...keyTouches].filter((label) => !latchTouches.has(label)).slice(0, 20),
  };
  reply.contact_ratio = latchContacts ? round(keyContacts / latchContacts, 3) : null;

  const verdicts = [];
  if (!sameCore) {
    verdicts.push('the two states do not name the same core residues, so the comparison '
      + 'below is between a groove and a different groove. Fix the numbering first.');
  }
  if (!latchTouches.size) {
    verdicts.push('The latch makes no contact with the core at this cutoff, so it is not '
      + 'caged by anything measurable and there is no site for the key to compete for.');
  } else if (overlap < 0.3) {
    verdicts.push(`The key touches only ${Math.round(overlap * 100)}% of the core surface `
      + 'the latch sits on, so these two are not competing for one site and no amount of '
      + 'affinity tuning will make this switch. Redesign the key against the latch groove.');
  } else if (overlap < 0.6) {
    verdicts.push(`The key and the latch share ${Math.round(overlap * 100)}% of the site -- `
      + 'overlapping but not the same groove, so displacement would be partial at best.');
  } else {
    verdicts.push(`The key covers ${Math.round(overlap * 100)}% of the latch's site, so they `
      + 'are competing for one groove, which is the arrangement this mechanism needs.');
  }
  if (reply.contact_ratio === null) {
    // Neither side made a contact at this cutoff. On a bare backbone that is
    // the usual outcome rather than a finding: two helices pack with their
    // axes about 10 angstroms apart, so with no side chains on them the
    // closest Cα pair is 5 to 6 angstroms and a 4.5 cutoff sees nothing.
    verdicts.push(`Neither side makes a contact within ${latchSide.cutoff} angstroms, so `
      + 'there is nothing to compare. If these are bare backbones, that is expected -- the '
      + 'side chains that would fill the gap are not there yet. Re-run with `cutoff: 8`, or '
      + 'sequence them first.');
  } else {
    verdicts.push(reply.contact_ratio >= 1.2
      ? `And it makes ${reply.contact_ratio}x the contacts the latch does, which is the `
        + 'right direction -- but see what is not computed below before reading it as affinity.'
      : (reply.contact_ratio <= 0.8
        ? `But it makes only ${reply.contact_ratio}x the contacts the latch does, which is `
          + 'the wrong direction for displacing it.'
        : 'And the two make a similar number of contacts, which decides nothing either way.'));
  }
  reply.verdict = verdicts.join(' ');
  reply.not_computed = NOT_COMPUTED;
  return reply;
};

// Said in full every time, because the thing this tool is most likely to be
// misread as having done is the thing it has not done.
const NOT_COMPUTED = [
  'No binding free energy. This build has no energy function unless PyRosetta is '
    + 'installed locally, and nothing here is one -- contacts and buried area are '
    + 'geometry. Which of two interfaces is tighter is not settled by either number.',
  'No tether term. The latch is held against the core by a loop and the key is free in '
    + 'solution, so the latch competes at a high effective concentration the key has to '
    + 'beat on top of any affinity difference. That term lives in the linker length and '
    + 'is not in these coordinates. A comparison that ignores it flatters the design.',
  'No ensemble. One conformation of each state, scored rigid. A latch that is half open '
    + 'in solution looks fully caged here.',
];

/**
 * What changed between two states, as numbers.
 *
 * The panel can draw this -- load both states, name the part that holds still,
 * drag the slider -- and an agent cannot see a picture, so this is the same
 * comparison written down: which residues moved, how far, and whether the part
 * that was supposed to stay put did.
 *
 * The argument that matters is `hold_still`. Superposed on everything, two
 * states of a switch report the motion smeared over the whole molecule; a
 * designed open state comes back in the model's own frame, and that offset is
 * normally much larger than the conformational change it is hiding.
 */
ACTIONS.compare_states = (request) => {
  const closedGiven = request.closed || request.structure;
  const openGiven = request.open;
  if (!closedGiven || !openGiven) {
    throw new Fault('`closed` and `open` are the two states, as structures');
  }
  const closed = parse({ structure: closedGiven });
  const opened = parse({ structure: openGiven });

  let on = null;
  let held = 'everything that paired';
  if (request.hold_still) {
    const part = partOf(closed, request.hold_still, 'hold_still');
    on = part.residues;
    held = part.label;
  }

  let pairing;
  try {
    pairing = pairStructures(closed, opened, { on });
  } catch (error) {
    if (error instanceof MorphError) throw new Fault(error.message);
    throw error;
  }

  const moved = pairing.residues
    .map((entry) => ({ residue: entry.label, moves: entry.displacement }))
    .sort((a, b) => b.moves - a.moves);
  const still = moved.filter((entry) => entry.moves < 1).length;

  // Only meaningful against a named core: without `hold_still` there is no
  // "the part that moved" to fit on its own, and no two parts to call lobes.
  const carried = on ? rigidPart(closed, opened, pairing, on) : null;
  const shape = on ? lobes(closed, pairing, on) : null;
  const fold = tmScore(closed, opened, pairing);

  const reply = {
    held_still: held,
    paired_residues: pairing.paired_residues,
    paired_atoms: pairing.paired_atoms,
    unpaired: pairing.unpaired,
    different_residue_names: pairing.renamed,
    rmsd_over_held: pairing.rmsd,
    rmsd_over_all: pairing.rmsd_all,
    tm_score: fold ? fold.tm : null,
    moves_most: moved.slice(0, 12),
    residues_under_1A: still,
    strain_at_midpoint: strain(closed, opened, pairing, 0.5),
    note: 'displacements are after superposing on what was held still, so they are motion '
      + 'rather than a difference of frames. The viewer draws the same comparison as a '
      + 'slider -- Motion tab, "Two states" -- which is the form a person should be given.',
  };
  if (carried) {
    reply.moving_part = {
      ...carried,
      rigid: carried.fit_rmsd < RIGID_FIT,
      note: 'the part that was not held still, superposed on ITSELF. `fit_rmsd` is what '
        + 'survives that superposition, so near zero means it did not change shape -- it '
        + 'was carried. `rotation` is then the angle it was carried through.',
    };
  }
  if (shape) reply.architecture = shape;
  // Said whether or not `hold_still` was given, because the question "is this
  // second state a sampled conformation or the first one with a part turned"
  // does not depend on anybody having named the core -- and `fold_design` has
  // to be able to ask it with nothing but two files.
  const split = rigidSplit(closed, opened);
  if (split) {
    reply.rigid_body = {
      ...split,
      note: '`held_residues` and `moving_residues` were worked out, not named: every '
        + 'split point along the chain was tried, and this is the one where each side '
        + 'best lands on itself. `split_after` is that point. `rigid_body_only` means both parts land on '
        + 'themselves, so the whole difference is a turn -- true of a hinge and equally '
        + 'of a state built by turning half of one structure. `same_coordinates` is what '
        + 'separates them: sampling does not reproduce coordinates to within '
        + `${SAME_COORDINATES} Å, so if it is true the second state was BUILT from the `
        + 'first rather than sampled. No angle is reported here: the angle of a turn is '
        + 'only defined against a frame, and this split chose its own. Name `hold_still` '
        + 'and read `moving_part.rotation` for an angle that means something.',
    };
  }
  reply.verdict = verdictForStates(pairing, moved, still, carried, shape);
  return reply;
};

/** How close a part's own superposition has to land before it moved rigidly. */
const RIGID_FIT = 1.0;

/** Below this the two states share the core's coordinates rather than resembling them. */
const SAME_COORDINATES = 0.25;

/**
 * Fewest residues either side of a split may have for the fit to mean anything.
 * Three atoms superpose perfectly onto any other three, so a small enough
 * "domain" reports a rigid body whatever the structures are.
 */
const RIGID_MIN_PART = 12;

/** How many split points to try. Bounded so a large assembly costs the same as a small one. */
const RIGID_SPLIT_TRIES = 120;

/**
 * The shared part and the moved part of two states, worked out instead of named.
 *
 * `compare_states` can only call a pair rigid when it is handed `hold_still`,
 * because the question "did the moving part change shape" needs to know which
 * part moved. `fold_design` has no such argument -- its `states` are two files
 * and nothing else -- so the split is derived here: superpose on everything,
 * drop whatever still moves more than RIGID_FIT, superpose on what is left, and
 * repeat until the set stops changing. What survives is the part the two states
 * share; the rest is the part that was carried.
 *
 * This is the same criterion `compare_states` applies, with the selection found
 * rather than given, so the two cannot disagree about what "rigid" means.
 *
 * Returns null when the two structures cannot be paired at all, or when fewer
 * than three residues hold still -- in which case the states differ everywhere
 * and there is no rigid body to speak of.
 */
function rigidSplit(closed, opened) {
  // Split along the chain, not by how well each residue happens to fit. A pair
  // superposed on all of itself spreads its error across both halves, so the
  // residues that fit best are a blend of the two and no cut on that ranking
  // separates them -- the first version of this check scored a 40 degree turn
  // of half a protein as not rigid at all, which is the failure it exists to
  // catch.
  //
  // Contiguity is the right prior and it is also exactly the failure's shape: a
  // second state built with `place` or `merge_structures` is made by cropping
  // the first into two pieces along the chain and turning one. So each split
  // point is tried in turn: superpose on everything before it, and ask whether
  // what comes after lands on itself.
  let base;
  try {
    base = pairStructures(closed, opened);
  } catch (error) {
    if (error instanceof MorphError) return null;
    throw error;
  }
  const order = base.residues.map((entry) => entry.index);
  const total = order.length;
  // Below this a "domain" is a handful of residues and any fit is meaningless.
  if (total < 2 * RIGID_MIN_PART) return null;

  const fitOn = (indices) => {
    try {
      return pairStructures(closed, opened, { on: indices });
    } catch (error) {
      if (error instanceof MorphError) return null;
      throw error;
    }
  };

  // Bounded work: one superposition per candidate split, strided so a large
  // assembly costs the same as a small one rather than its square.
  const span = total - 2 * RIGID_MIN_PART;
  const stride = Math.max(1, Math.ceil(span / RIGID_SPLIT_TRIES));
  let best = null;
  for (let cut = RIGID_MIN_PART; cut <= total - RIGID_MIN_PART; cut += stride) {
    const head = order.slice(0, cut);
    const pairing = fitOn(head);
    if (!pairing || pairing.rmsd >= RIGID_FIT) continue;
    const carried = rigidPart(closed, opened, pairing, head);
    if (!carried || carried.fit_rmsd >= RIGID_FIT) continue;
    const worst = Math.max(pairing.rmsd, carried.fit_rmsd);
    if (!best || worst < best.worst) {
      best = { worst, cut, pairing, carried, held: head.length };
    }
  }
  if (!best) return null;

  // The strided scan can miss the exact cut by a residue or two, and that
  // matters: a couple of residues on the wrong side of the split are a couple
  // of residues being fitted against a part they did not move with, which
  // inflates both fits and can lose `same_coordinates` -- the one fact that
  // says the state was built rather than sampled. So the neighbourhood of the
  // best strided cut is walked at stride 1.
  if (stride > 1) {
    const from = Math.max(RIGID_MIN_PART, best.cut - stride);
    const to = Math.min(total - RIGID_MIN_PART, best.cut + stride);
    for (let cut = from; cut <= to; cut++) {
      if (cut === best.cut) continue;
      const head = order.slice(0, cut);
      const pairing = fitOn(head);
      if (!pairing || pairing.rmsd >= RIGID_FIT) continue;
      const carried = rigidPart(closed, opened, pairing, head);
      if (!carried || carried.fit_rmsd >= RIGID_FIT) continue;
      const worst = Math.max(pairing.rmsd, carried.fit_rmsd);
      if (worst < best.worst) {
        best = { worst, cut, pairing, carried, held: head.length };
      }
    }
  }
  return {
    held_residues: best.held,
    moving_residues: best.carried.residues,
    paired_residues: total,
    split_after: best.held,
    held_fit: best.pairing.rmsd,
    moving_fit: best.carried.fit_rmsd,
    // Both parts land on themselves, so the whole difference between the states
    // is a turn of one against the other. True of a hinge AND of a state made
    // by turning half of one structure; `same_coordinates` separates those.
    rigid_body_only: true,
    // The pair is one conformation twice over, not two states. Said apart from
    // `same_coordinates` because the refusal that reads "these differ only by a
    // rigid-body turn" is actively wrong about a pair that does not differ at
    // all, and the thing to do about it is different too.
    identical: base.rmsd_all < SAME_COORDINATES,
    // Not merely similar: the shared part is the SAME atoms, to within a
    // quarter of an angstrom. Sampling does not reproduce coordinates to that
    // precision, so this says the second state was built out of the first.
    same_coordinates: best.pairing.rmsd < SAME_COORDINATES
      && best.carried.fit_rmsd < SAME_COORDINATES,
  };
}

/**
 * Bond-valence parameters, R0 in angstroms, for the ions a protein site holds.
 *
 * The bond-valence sum of a site is the sum of exp((R0 - Ri) / B) over its
 * donors, and it lands near the ion's formal charge when the site is built
 * right: too low and the shell is too far off or too sparse, too high and it is
 * crowded. It is the one number that says whether a coordination shell is a
 * coordination shell rather than some atoms that happen to be nearby.
 *
 *   B = 0.37 A, the universal value of Brown & Altermatt (1985), Acta Cryst.
 *   B41, 244-247, used throughout Brese & O'Keeffe (1991), Acta Cryst. B47,
 *   192-197.
 *
 * Every R0 below is read from Brese & O'Keeffe (1991), which supplements and
 * largely retains Brown & Altermatt's values:
 *
 *   oxygen    Table 2, p. 195, "Recommended bond-valence parameters for
 *             oxides, fluorides and chlorides". Oxidation-state specific.
 *   nitrogen  Table 3, p. 195, "Bond-valence parameters for anions other than
 *   sulfur    O, F, Cl" -- the N and S columns.
 *
 * Table 3 does not separate oxidation states. The paper takes the lowest
 * common one and says why on p. 193: "Little is lost in this process as R is
 * not very different for different oxidation states in sulfides (e.g. for the
 * important case of Fe(II) and Fe(III) in sulfides)." So one N and one S value
 * per element, used at whatever charge, on the authors' statement rather than
 * on ours. The O values are not shared that way and are not shared here.
 *
 * Brese & O'Keeffe put the error at about 0.01 A in R0, which is 2.7% in the
 * derived valence, and 0.05 A at 14% (p. 196). That is why the verdict reads
 * the sum against a band and never as a precise number.
 *
 * Keyed by the residue name a PDB file gives the ion. An ion that is not here
 * is refused BY NAME: the nearest parameter is not substituted, because a sum
 * computed with the wrong R0 is a plausible-looking number that is wrong.
 */
const BOND_VALENCE = {
  NA: { label: 'Na(I)', charge: 1, R0: { O: 1.803, N: 1.93, S: 2.28 } },
  K: { label: 'K(I)', charge: 1, R0: { O: 2.13, N: 2.26, S: 2.59 } },
  MG: { label: 'Mg(II)', charge: 2, R0: { O: 1.693, N: 1.85, S: 2.18 } },
  CA: { label: 'Ca(II)', charge: 2, R0: { O: 1.967, N: 2.14, S: 2.45 } },
  MN: { label: 'Mn(II)', charge: 2, R0: { O: 1.790, N: 1.87, S: 2.22 } },
  FE2: { label: 'Fe(II)', charge: 2, R0: { O: 1.734, N: 1.86, S: 2.16 } },
  FE3: { label: 'Fe(III)', charge: 3, R0: { O: 1.759, N: 1.86, S: 2.16 } },
  CO: { label: 'Co(II)', charge: 2, R0: { O: 1.692, N: 1.84, S: 2.06 } },
  NI: { label: 'Ni(II)', charge: 2, R0: { O: 1.654, N: 1.75, S: 2.04 } },
  CU: { label: 'Cu(II)', charge: 2, R0: { O: 1.679, N: 1.61, S: 1.86 } },
  CU1: { label: 'Cu(I)', charge: 1, R0: { O: 1.593, N: 1.61, S: 1.86 } },
  ZN: { label: 'Zn(II)', charge: 2, R0: { O: 1.704, N: 1.77, S: 2.09 } },
  CD: { label: 'Cd(II)', charge: 2, R0: { O: 1.904, N: 2.10, S: 2.35 } },
};

/** Brown & Altermatt's universal B, in angstroms. */
const BOND_VALENCE_B = 0.37;

/**
 * PDB's `FE` does not say which iron it is, and the two differ by 0.025 A in
 * R0 to oxygen -- about 7% in the sum, which is half the width of the band the
 * verdict reads it against. Refused by name rather than guessed.
 */
const AMBIGUOUS_IONS = { FE: ['FE2', 'FE3'] };

/**
 * What a well-built site's bond-valence sum is allowed to be, from
 * CheckMyMetal -- Zheng, Chordia, Cooper, Chruszcz, Muller, Sheldrick & Minor
 * (2014), Nature Protocols 9, 156-170.
 *
 * CALCIUM ONLY, and deliberately. CheckMyMetal's bands are set per ion and are
 * NOT a fixed fraction of the formal charge: its acceptable windows run about
 * +/-30% for Na and K, +/-15% for Mg and Ca, +/-20% for Mn and Fe(II), and
 * +/-10% for Fe(III). Turning calcium's band into a percentage and applying it
 * to zinc would invent a threshold and give it a citation it does not have, so
 * the sum is reported for every parameterised ion and read against a band only
 * where the band is in hand. Anything else is a number without a threshold,
 * and the reply says so rather than inventing one.
 */
const BVS_BANDS = {
  CA: { acceptable: [1.7, 2.3], borderline: [1.4, 2.6] },
};

/** Which elements count as donors to a metal in a protein. */
const METAL_DONORS = new Set(['O', 'N', 'S']);

/** Backbone atoms. A carbonyl oxygen here is a donor no mutation removes. */
const MAIN_CHAIN_ATOMS = new Set(['N', 'CA', 'C', 'O', 'OXT']);

/* --------------------------------------------- putting an ion in a file

   Everything above that wants an ion wants it to be in the coordinates
   already. `metal_site` refuses a file with no ion in it and says so in those
   words; PLACER's `ligand` protocol re-places a ligand that is already there
   and cannot dock a new one; an RFdiffusion3 or RFdiffusionAA spec names a
   residue that the file has to contain. And nothing in this build could put
   one there. A backbone comes back from a model that cannot see ligands, so
   the site it was asked to hold has no metal in it, and the only way to get a
   coordinated ion was to find a deposited structure that happened to have one
   -- which is why the record holds a measurement of E-cadherin's calcium and
   none of a design's.

   So: one atom, at a point you name, written as a HETATM record the readers
   downstream recognise. Nothing here designs, docks or scores anything. What
   it does do is refuse a placement that cannot be right, which needs an ion's
   own idea of too close -- a donor at 2.4 A is the point of the exercise and
   is well inside the 2.5 A this file calls an overlap everywhere else.      */

/**
 * The ions this can place: the element symbol its record carries, and the
 * formal charge for columns 79-80.
 *
 * One atom each. SO4, PO4 and IO3 are ions to the structure reader and are not
 * one atom, so they are refused by name through MOLECULAR_IONS; a name in
 * neither table has no element symbol here, and that is the thing that must
 * not be guessed. `CA` is calcium in a HETATM record and an alpha carbon in an
 * ATOM record, told apart by the element column and by nothing else, and every
 * reader downstream of this file believes that column.
 *
 * Every name here is one that `IONS` in web/src/core/structure.js classifies
 * as an ion, so what is written reads back as an ion rather than as an unknown
 * single-atom ligand. `tools/check_agent.mjs` holds the table against the
 * reader's own list, against the elements this build knows, and against the
 * bond-valence parameters above, which carry the same formal charges.
 */
const PLACEABLE_IONS = {
  LI: { element: 'LI', charge: 1 },
  NA: { element: 'NA', charge: 1 },
  K: { element: 'K', charge: 1 },
  RB: { element: 'RB', charge: 1 },
  CS: { element: 'CS', charge: 1 },
  MG: { element: 'MG', charge: 2 },
  CA: { element: 'CA', charge: 2 },
  SR: { element: 'SR', charge: 2 },
  BA: { element: 'BA', charge: 2 },
  MN: { element: 'MN', charge: 2 },
  FE2: { element: 'FE', charge: 2 },
  FE3: { element: 'FE', charge: 3 },
  CO: { element: 'CO', charge: 2 },
  NI: { element: 'NI', charge: 2 },
  CU1: { element: 'CU', charge: 1 },
  CU: { element: 'CU', charge: 2 },
  ZN: { element: 'ZN', charge: 2 },
  CD: { element: 'CD', charge: 2 },
  HG: { element: 'HG', charge: 2 },
  AL: { element: 'AL', charge: 3 },
  AG: { element: 'AG', charge: 1 },
  F: { element: 'F', charge: -1 },
  CL: { element: 'CL', charge: -1 },
  BR: { element: 'BR', charge: -1 },
  IOD: { element: 'I', charge: -1 },
};

/** Ions the reader calls ions and this will not place, because they are molecules. */
const MOLECULAR_IONS = {
  SO4: 'sulfate, five atoms', PO4: 'phosphate, five atoms', IO3: 'iodate, four atoms',
};

/** Where `metal_site` looks for donors by default, and so where this counts them. */
const DONOR_CUTOFF = 3.0;

/** How far out the nearest-atom list in the reply reaches. */
const ION_NEIGHBOURHOOD = 6.0;

/**
 * Put one ion in a structure, at the centroid of something you name or at
 * coordinates you give.
 *
 * The position is the whole argument, and there are two ways to say it because
 * there are two things people mean. `at` is a selection and the ion goes to
 * its centroid -- which is how a site gets built, by naming the groups that
 * are meant to hold it. `position` is three numbers, for a point measured
 * somewhere else: the middle of a pore, a point on an axis, a spot read off a
 * density map.
 *
 * `at` is the one place in this file where a selection is NOT expanded to
 * whole residues. The centroid of residue 45 is a point in the middle of
 * residue 45, backbone included, and that is not where its carboxylate holds a
 * calcium -- so "resi 45 and name OD1,OD2" has to mean those two oxygens. The
 * reply says how many atoms were averaged, for exactly that reason.
 *
 * A placement that clashes is refused rather than written, and the refusal
 * names the atoms. Two floors, because an ion is not a protein atom: a donor
 * is MEANT to come close, so O, N and S are refused only below the distance at
 * which one bond would carry the ion's entire formal charge, and everything
 * else is refused below the overlap distance the rest of this file uses. That
 * is a test of whether the placement is possible, not of whether the site is
 * any good; what reads the geometry is `metal_site`, on the file this writes.
 */
ACTIONS.place_ion = (request) => {
  const structure = parse(request);
  const given = String(request.ion || '').trim().toUpperCase();
  if (!given) {
    throw new Fault('`ion` is which ion to place, by the residue name it will carry in the '
      + 'coordinates: `CA` for a calcium, `ZN` for a zinc, `MG`. That is the same name '
      + '`metal_site`, `score_site` and a design spec take afterwards.');
  }
  const ambiguous = AMBIGUOUS_IONS[given];
  if (ambiguous) {
    throw new Fault(`${given} does not say which oxidation state this is, and the record `
      + `this writes carries a formal charge: write ${ambiguous.join(' or ')}. Refused `
      + 'rather than guessed, for the same reason `metal_site` refuses to score one: the '
      + 'two differ in R0, so a shell built around the wrong one is read against the wrong '
      + 'parameters and nothing in the answer would say so.');
  }
  const ion = PLACEABLE_IONS[given];
  if (!ion) {
    const molecule = MOLECULAR_IONS[given];
    throw new Fault(molecule
      ? `${given} is ${molecule}, and this writes ONE atom. A molecule has a conformation `
        + 'as well as a position, which is a docking problem and not a placement: bring it '
        + 'in from a structure that already holds it with `merge_structures`.'
      : `this cannot place ${given}. It places the single-atom ions it has an element `
        + `symbol for: ${Object.keys(PLACEABLE_IONS).join(', ')}. The element column is not `
        + 'guessed from a residue name, because `CA` is calcium in a HETATM record and an '
        + 'alpha carbon in an ATOM record and that column is what tells them apart.');
  }

  const at = ionTarget(structure, request);
  const floors = ionFloors(given);
  const near = ionNeighbours(structure, at.point, floors);

  if (near.clashes.length) {
    const named = near.clashes.slice(0, 6)
      .map((hit) => `${hit.residue} ${hit.residue_name} ${hit.atom} at ${hit.distance} A `
        + `(floor ${hit.floor})`)
      .join(', ');
    throw new Fault(`${given} at ${at.label} is too close to ${near.clashes.length} atom`
      + `${near.clashes.length === 1 ? '' : 's'}: ${named}`
      + `${near.clashes.length > 6 ? `, and ${near.clashes.length - 6} more` : ''}. `
      + 'Nothing is written. '
      + (floors
        ? `A donor is allowed in to ${floors.floor_note}, which is where one bond would `
          + `carry all ${floors.charge} of ${floors.label}'s formal charge; everything `
          + `else is allowed in to ${CLASH} A.`
        : `Every atom is held off to ${CLASH} A: this build has no bond-valence `
          + `parameters for ${given}, so it has no donor distance for it either.`)
      + ionNudge(at, structure, floors)
      + ionHint(at));
  }

  const chain = ionChain(structure, at, near);
  const seq = ionSeq(structure);
  const label = `${chain.id}-${given}-${seq}`;
  const record = hetatmLine({
    serial: ionSerial(structure), atom: ion.element, element: ion.element,
    residue: given, chain: chain.id, seq, point: at.point, charge: ion.charge,
  });

  // The original file with one record added, rather than a rewritten copy:
  // HELIX, SHEET, CONECT and every serial number survive, because the only
  // thing wrong with the file was that it had no ion in it. An mmCIF source --
  // which is what the RCSB hands back, so it is the common case and not an
  // edge one -- has no HETATM record to splice, so it is written out as PDB
  // first and the reply says so.
  const text = String((request.structure || {}).text || '');
  const asPdb = structure.format === 'pdb'
    ? text
    : writePDB([{ structure, mask: null, matrix: null }],
               { title: `proteinCAD place_ion: ${structure.name}` });
  const pdb = withAtomLine(asPdb, record, chain.id);
  if (!pdb) {
    throw new Fault(`this file has no atom record in chain ${chain.id} to write after, `
      + 'so there is nowhere to put the ion that keeps it in one chain');
  }

  const already = structure.residues.filter((res) =>
    (res.kind === Kind.ION || res.kind === Kind.LIGAND) && res.name.toUpperCase() === given);
  const reply = {
    pdb,
    ion: { label, name: given, element: ion.element, formal_charge: ion.charge,
           chain: chain.id, seq, chain_from: chain.why },
    position: at.point.map((v) => round(v, 3)),
    where: { how: at.how, asked: at.label, read_as: at.read_as,
             atoms_averaged: at.atoms || null, residues: at.residues },
    nearest: near.nearest,
    donors_within: {
      cutoff: DONOR_CUTOFF,
      count: near.donors.length,
      residues: [...new Set(near.donors.map((hit) => hit.residue))],
      elements: near.donors.map((hit) => hit.element),
    },
    clashes: 0,
    clash_rule: {
      donor: floors ? floors.per_donor : null,
      everything_else: CLASH,
      why: 'A donor is meant to be close. A metal-oxygen bond runs about 2.0 to 2.5 A, '
        + `inside the ${CLASH} A this build calls an overlap everywhere else, so O, N and S `
        + 'are refused only below the distance at which ONE '
        + "bond would carry the ion's whole formal charge -- R0 - 0.37 ln(z), from the "
        + 'Brese & O\'Keeffe parameters `metal_site` sums -- and every other element is '
        + `refused below ${CLASH} A. Clear here means the placement is possible. Whether `
        + 'the shell is any good is a different question, and `metal_site` is what answers '
        + 'it.',
    },
    note: 'an ion put where you said, and nothing more: no model chose this point, nothing '
      + 'was docked, no side chain moved to meet it. Read the site with `metal_site` on '
      + 'this file -- it is the tool that says whether the shell coordinates and whether it '
      + 'spans both sides of a hinge.',
  };
  if (structure.format !== 'pdb') {
    reply.rewritten_as_pdb = true;
    reply.rewritten_why = `${structure.name} is ${structure.format.toUpperCase()}, which `
      + 'has no HETATM record to add one to, so the file this writes is the structure in '
      + 'PDB form with the ion in it. Secondary structure is computed on load either way; '
      + 'what is lost is anything else the original carried.';
  }
  if (already.length) {
    reply.already_held = already.map((res) =>
      `${(structure.chains[res.chainIndex] || {}).id || '?'}-${res.name}-${res.seq}`);
    reply.name_it_in_full = `this file now holds ${already.length + 1} of ${given}, so `
      + `\`metal_site\` will refuse the bare name and ask which: give it ${label}.`;
  }
  reply.verdict = ionVerdict(given, label, at, near, floors);
  return reply;
};

/** Where the ion goes: a centroid of something named, or coordinates given. */
function ionTarget(structure, request) {
  const position = request.position;
  const at = request.at;
  const hasPosition = position !== undefined && position !== null && position !== '';
  const hasAt = at !== undefined && at !== null && at !== '';
  if (hasPosition && hasAt) {
    throw new Fault('`at` and `position` are two answers to one question. Give the '
      + 'selection whose centroid the ion goes to, or the coordinates, not both.');
  }
  if (!hasPosition && !hasAt) {
    throw new Fault('say where the ion goes: `at`, a selection whose centroid is used -- '
      + '"resi 45,69,100 and sidechain", or the residue labels as a LIST, '
      + '["A45", "A69"] -- or `position`, three numbers in angstroms.');
  }

  if (hasPosition) {
    const xyz = Array.isArray(position) ? position.map(Number) : [];
    if (xyz.length !== 3 || xyz.some((v) => !Number.isFinite(v))) {
      throw new Fault('`position` is three numbers in angstroms, [x, y, z], not '
        + `${JSON.stringify(position)}`);
    }
    return { how: 'position', point: xyz, atoms: 0, residues: [],
             label: `[${xyz.map((v) => round(v, 3)).join(', ')}]`,
             read_as: 'the coordinates as given' };
  }

  const found = ionAtoms(structure, at);
  const sum = [0, 0, 0];
  let atoms = 0;
  const residues = new Set();
  for (let i = 0; i < structure.atomCount; i++) {
    if (!found.mask[i] || structure.element[i] === ELEMENT_H) continue;
    sum[0] += structure.x[i];
    sum[1] += structure.y[i];
    sum[2] += structure.z[i];
    atoms++;
    residues.add(structure.residueIndex[i]);
  }
  if (!atoms) {
    throw new Fault(`\`at\` (${found.label}) has no heavy atoms in it, so it has no `
      + 'centroid to put an ion at');
  }
  return {
    how: 'centroid',
    point: sum.map((v) => v / atoms),
    atoms,
    residues: labelsFor(structure, [...residues]),
    label: found.label,
    read_as: found.read_as,
  };
}

/**
 * Which atoms `at` names -- atoms, not residues.
 *
 * Chain ids and a list of residue labels mean whole residues, as they do
 * everywhere else here. A selection expression does not: it means the atoms it
 * selects, so that `name OD1,OD2` can put the ion where the carboxylate is
 * rather than in the middle of the residue that carries it.
 */
function ionAtoms(structure, value) {
  const present = new Set(structure.chains.map((chain) => chain.id));
  const ids = asked(value);
  if (ids && ids.length && ids.every((id) => present.has(id))) {
    return {
      mask: maskOfChains(structure, ids),
      read_as: 'chains, whole',
      label: `chain${ids.length > 1 ? 's' : ''} ${ids.join(', ')}`,
    };
  }
  if (Array.isArray(value)) {
    const residues = labelResidues(structure, value);
    return {
      mask: maskOfResidues(structure, residues),
      read_as: 'residue labels, whole residues',
      label: labelsFor(structure, residues).join('+'),
    };
  }
  let mask;
  try {
    mask = select(structure, String(value));
  } catch (error) {
    if (error instanceof SelectionError) {
      throw new Fault('`at` is neither chains of this structure nor a selection it '
        + `understands. It has ${[...present].join(', ')}, and as a selection: `
        + `${error.message}. One residue is a LIST -- ["A45"] -- because the selection `
        + 'language has no bare-label form.');
    }
    throw error;
  }
  let any = 0;
  for (let i = 0; i < mask.length; i++) any += mask[i];
  if (!any) throw new Fault(`nothing in this structure matches \`at\`: "${value}"`);
  return {
    mask,
    read_as: 'selection, at atom level: the centroid is over the atoms it names, not over '
      + 'their whole residues',
    label: String(value),
  };
}

/** An atom mask over whole residues, by residue index. */
function maskOfResidues(structure, residues) {
  const mask = new Uint8Array(structure.atomCount);
  for (const index of residues) {
    const res = structure.residues[index];
    if (!res) continue;
    for (let i = res.start; i <= res.end; i++) mask[i] = 1;
  }
  return mask;
}

/**
 * How close an atom may come to this ion before the placement is impossible.
 *
 * For a donor, the distance at which a single bond would carry the ion's whole
 * formal charge: R0 - B ln(z), inverting the bond valence `metal_site` sums.
 * Deliberately permissive -- Ca-O comes out at 1.71 A against a real bond of
 * about 2.4 A -- because this is the line below which no chemistry exists, not
 * the band a good site sits in. Judging the geometry is `metal_site`'s job and
 * doing it twice, differently, is how two tools come to disagree about one
 * file.
 */
function ionFloors(name) {
  const parameters = BOND_VALENCE[name];
  if (!parameters || !(parameters.charge > 0)) return null;
  const per = {};
  for (const [element, R0] of Object.entries(parameters.R0)) {
    per[element] = round(R0 - BOND_VALENCE_B * Math.log(parameters.charge), 2);
  }
  return {
    per_donor: per,
    charge: parameters.charge,
    label: parameters.label,
    floor_note: Object.entries(per).map(([element, d]) => `${d} A for ${element}`).join(', '),
  };
}

/**
 * How close this element may come to the ion: its donor floor if it is a donor
 * and the ion has one, the general overlap distance for everything else.
 * One place, because `ionNeighbours` judges a placement with it and
 * `ionNearestClear` searches for one with it, and two copies of a floor are how
 * a suggested point comes to be refused by the very call it was suggested for.
 */
function ionFloorOf(element, floors) {
  return METAL_DONORS.has(element) && floors && floors.per_donor[element] !== undefined
    ? floors.per_donor[element] : CLASH;
}

/** How far `ionNearestClear` looks from the point it was given, and in what steps. */
const NUDGE_REACH = 2.0;
const NUDGE_STEP = 0.05;
/** Directions tried at each radius: about 11 degrees apart, which is 0.4 A at the reach. */
const NUDGE_DIRECTIONS = 252;
/** Past this a suggestion says that the point was not near where it was meant. */
const NUDGE_FAR = 1.0;

/** Evenly spread unit vectors (a Fibonacci spiral), the same on every run. */
const NUDGE_RAYS = (() => {
  const golden = Math.PI * (3 - Math.sqrt(5));
  const rays = [];
  for (let k = 0; k < NUDGE_DIRECTIONS; k++) {
    const z = 1 - (2 * (k + 0.5)) / NUDGE_DIRECTIONS;
    const r = Math.sqrt(1 - z * z);
    rays.push([r * Math.cos(golden * k), r * Math.sin(golden * k), z]);
  }
  return rays;
})();

/**
 * The nearest point to `point` that nothing is too close to, or null.
 *
 * What a refusal can say that it could not before. A coordinate typed by hand
 * misses a real site by a fraction of an angstrom and the floors are about an
 * angstrom wide on the donor side and 2.5 A on everything else, so the refusal
 * said "no" with nothing about which way "yes" lay -- and the next call was a
 * guess. Measured on 1CLL with its calciums taken out (240 points a row): a
 * calcium put 0.25 A from a real site was never refused, 0.5 A 18% of the time,
 * 0.75 A 52%, 1 A 73%. Of the points up to 1 A from a site that were refused,
 * the nearest clear point was within 1 A of that site 18 times in 19, after a
 * median move of 0.2 A, because a site is a cavity and the nearest room to a
 * point beside it is that cavity. Farther out it stops meaning that: of the
 * refused points up to 3 A away, 18 of 87 came back within 1 A of the site,
 * and 63 of 87 had four or more donors anyway, because calmodulin has four
 * acid-lined pockets and a lot of acid surface. So the donor count it reports
 * does not say the site is the right one, and the reply does not say it does.
 *
 * It is the nearest point that is POSSIBLE, searched outward in steps of
 * `NUDGE_STEP` along fixed directions and taken at the first radius where any
 * is clear. Among the clear ones at that radius it takes the one with the most
 * room to its tightest floor, which is a statement about overlap and nothing
 * about coordination: it does not look at donors, because a search that picks
 * the spot with the most donors and is then scored by a bond-valence sum is a
 * measurement that chose its own input. The donors it has are counted after,
 * and said.
 *
 * Rounded to two decimals before it is tested, because that is what the caller
 * will send back, and a point that is clear at 3.14159 and refused at 3.14 is
 * a suggestion that fails the call it was made for.
 */
function ionNearestClear(structure, point, floors) {
  const near = [];
  const horizon = NUDGE_REACH + CLASH;
  for (let i = 0; i < structure.atomCount; i++) {
    if (structure.element[i] === ELEMENT_H) continue;
    const dx = structure.x[i] - point[0];
    const dy = structure.y[i] - point[1];
    const dz = structure.z[i] - point[2];
    if (dx * dx + dy * dy + dz * dz > horizon * horizon) continue;
    near.push([structure.x[i], structure.y[i], structure.z[i],
               ionFloorOf(elementSymbol(structure.element[i]), floors)]);
  }
  const room = (q) => {
    let least = Infinity;
    for (const [x, y, z, floor] of near) {
      const margin = Math.hypot(x - q[0], y - q[1], z - q[2]) - floor;
      if (margin < least) least = margin;
    }
    return least;
  };
  const cut = (v) => Math.round(v * 100) / 100;
  for (let step = 1; step * NUDGE_STEP <= NUDGE_REACH + 1e-9; step++) {
    const radius = step * NUDGE_STEP;
    let best = null;
    for (const ray of NUDGE_RAYS) {
      const q = [cut(point[0] + ray[0] * radius), cut(point[1] + ray[1] * radius),
                 cut(point[2] + ray[2] * radius)];
      const margin = room(q);
      if (margin >= 0 && (!best || margin > best.margin)) best = { q, margin };
    }
    if (best) {
      const moved = Math.hypot(best.q[0] - point[0], best.q[1] - point[1], best.q[2] - point[2]);
      return {
        point: best.q,
        moved: round(moved, 2),
        donors: ionNeighbours(structure, best.q, floors).donors.length,
      };
    }
  }
  return null;
}

/** What is around a point: the nearest atoms, the donors, and anything too close. */
function ionNeighbours(structure, point, floors) {
  const nearest = [];
  const clashes = [];
  const donors = [];
  for (let i = 0; i < structure.atomCount; i++) {
    if (structure.element[i] === ELEMENT_H) continue;
    const dx = structure.x[i] - point[0];
    const dy = structure.y[i] - point[1];
    const dz = structure.z[i] - point[2];
    const distance = Math.sqrt(dx * dx + dy * dy + dz * dz);
    if (distance > ION_NEIGHBOURHOOD) continue;
    const res = structure.residueOfAtom(i);
    const chain = structure.chains[res.chainIndex];
    const element = elementSymbol(structure.element[i]);
    const donor = METAL_DONORS.has(element);
    const floor = ionFloorOf(element, floors);
    const hit = {
      residue: `${chain ? chain.id : '?'}${res.seq}`,
      residue_name: res.name,
      atom: structure.atomName[i],
      element,
      distance: round(distance, 2),
      donor,
      polymer: res.kind === Kind.PROTEIN || res.kind === Kind.NUCLEIC,
      floor,
    };
    nearest.push(hit);
    if (distance < floor) clashes.push(hit);
    else if (donor && distance <= DONOR_CUTOFF) donors.push(hit);
  }
  nearest.sort((a, b) => a.distance - b.distance);
  clashes.sort((a, b) => a.distance - b.distance);
  donors.sort((a, b) => a.distance - b.distance);
  return { nearest: nearest.slice(0, 8), clashes, donors, within: nearest.length };
}

/**
 * Which chain the ion joins.
 *
 * An existing one, always, and never a new one: the reader starts a new chain
 * at every change of chain id in file order, so an ion appended at the end of
 * a multi-chain file under a fresh id is a second chain -- and under chain A's
 * id, a second chain also called A. Contigs, symmetry and every tool that
 * names chains then read a file with two of them. So the ion goes in beside
 * the site, and the record is written where that chain's atoms already are.
 */
function ionChain(structure, at, near) {
  const chains = [...new Set(at.residues.map((label) => label.slice(0, 1)))];
  if (at.how === 'centroid' && chains.length === 1) {
    return { id: chains[0], why: 'the chain `at` named' };
  }
  const closest = near.nearest[0];
  if (closest) {
    return {
      id: closest.residue.slice(0, 1),
      why: at.how === 'centroid'
        ? `the chain of the nearest atom: \`at\` spans ${chains.join(', ')}, so there was `
          + 'no one chain to take'
        : `the chain of the nearest atom, ${closest.residue} ${closest.atom}`,
    };
  }
  const first = (structure.chains[0] || {}).id || 'A';
  return { id: first, why: `the first chain in the file: nothing is within `
    + `${ION_NEIGHBOURHOOD} A of that point` };
}

/** A residue number no other residue in the file has. */
function ionSeq(structure) {
  let highest = 0;
  for (const res of structure.residues) if (res.seq > highest) highest = res.seq;
  // 301 unless the polymer already reaches it, which is where a deposited
  // structure puts its metals and what the record's own labels look like.
  return Math.max(301, highest + 1);
}

/** A serial number no other atom has, within the five columns the format gives. */
function ionSerial(structure) {
  let highest = 0;
  for (let i = 0; i < structure.atomCount; i++) {
    if (structure.serial[i] > highest) highest = structure.serial[i];
  }
  return Math.max(1, (highest + 1) % 100000);
}

/**
 * One HETATM record, in the columns the format specifies.
 *
 * The atom-name field is the subtle one and it is the same rule
 * `web/src/io/write.js` follows: a two-letter element starts in column 13 and
 * a one-letter element in column 14. That is how calcium's `CA` is told from
 * an alpha carbon's by anything that does not read the element column, and
 * writing it the other way makes a file that reads correctly here and wrongly
 * elsewhere.
 */
function hetatmLine({ serial, atom, element, residue, chain, seq, point, charge }) {
  const left = (value, width) => String(value).padEnd(width);
  const right = (value, width) => String(value).padStart(width);
  const coordinate = (value) => right(value.toFixed(3), 8);
  const name = element.length >= 2 ? left(atom, 4) : ` ${left(atom, 3)}`;
  const signed = charge > 0 ? `${charge}+` : (charge < 0 ? `${-charge}-` : '  ');
  return 'HETATM'
    + right(serial, 5) + ' '
    + name
    + ' '                                        // altLoc
    + right(residue.slice(0, 3), 3) + ' '
    + left(chain.slice(0, 1), 1)
    + right(seq, 4)
    + ' '                                        // insertion code
    + '   '
    + coordinate(point[0]) + coordinate(point[1]) + coordinate(point[2])
    + right((1).toFixed(2), 6) + right((0).toFixed(2), 6)
    + '          '
    + right(element.toUpperCase(), 2)
    + signed;
}

/**
 * A PDB text with one more atom record in it, after the named chain's own.
 *
 * After that chain's last atom and after a TER that immediately follows it,
 * which is where the format puts a chain's heteroatoms and, more to the point,
 * is what keeps the file one chain when it is read back. Appending at the end
 * instead would be a second block of chain A after chain B, and the reader
 * would hand back two chains with one id.
 */
function withAtomLine(text, line, chain) {
  const lines = text.split('\n');
  let after = -1;
  for (let i = 0; i < lines.length; i++) {
    const row = lines[i];
    const record = row.slice(0, 6);
    if (record === 'ENDMDL') break;              // the first model is the one that is read
    if (record === 'ATOM  ' || record === 'HETATM' || record === 'ANISOU') {
      if ((row.slice(20, 22).trim() || 'A') === chain) after = i;
    } else if (row.startsWith('TER') && after === i - 1) {
      after = i;
    }
  }
  if (after < 0) return null;
  lines.splice(after + 1, 0, line);
  return lines.join('\n');
}

/**
 * Where a refused `position` could go, as a sentence for the refusal.
 *
 * Only for coordinates somebody typed. A centroid is not a point anyone chose:
 * it is what a selection averages to, and the fix for a bad one is a better
 * selection, which `ionHint` says. Moving it would hand back an ion that is
 * not at the centroid of the thing that was named, under a name that says it is.
 */
function ionNudge(at, structure, floors) {
  if (at.how !== 'position') return '';
  const found = ionNearestClear(structure, at.point, floors);
  if (!found) {
    return ` No point within ${NUDGE_REACH} A of it is clear of every atom, so this one is inside `
      + 'the protein and not beside a site: take the coordinates from somewhere else.';
  }
  const where = `[${found.point.join(', ')}]`;
  const donors = found.donors
    ? `${found.donors} donor atom${found.donors === 1 ? '' : 's'} within ${DONOR_CUTOFF} A of it`
    : `NO donor atom within ${DONOR_CUTOFF} A of it, so an ion there would sit in empty space `
      + 'beside the protein and not in a site';
  return ` The nearest clear point is ${where}, ${found.moved} A from the one you gave, with `
    + `${donors}. That is the nearest point that nothing overlaps and not a better site: `
    + 'pass it as `position` only if the ion belongs about there'
    + (found.moved > NUDGE_FAR
      ? `, and ${found.moved} A is far enough that the point you gave was probably not where `
        + 'you meant -- take it again from the atoms that coordinate, with `at`.'
      : '.');
}

/**
 * What to try instead, which depends on what `at` was read as.
 *
 * The centroid of whole residues is not the centroid of the atoms that
 * coordinate: it includes every backbone atom, which pulls the point into the
 * chain. On calmodulin's first EF hand the five donor residues average to a
 * point 1.7 A from one of their own oxygens -- impossible, and refused -- while
 * the six coordinating oxygens themselves average to 0.38 A from where the
 * crystal puts the calcium. So that is the fix worth naming, and it is only
 * the fix when the atoms were not named already.
 */
function ionHint(at) {
  if (at.how === 'position') {
    return ' Move the point, or name the donor atoms with `at` and let their centroid '
      + 'choose it.';
  }
  if (at.read_as.startsWith('selection')) {
    return ' If `at` named atoms of one group -- the two oxygens of one carboxylate, say -- '
      + 'their centroid is about 1 A from each of them and nothing fits there. Name donors '
      + 'from different residues.';
  }
  return ' That centroid is over WHOLE residues, backbone included, which pulls it into the '
    + 'chain rather than into the shell. Name the coordinating atoms instead -- '
    + '`at: "(resi 20,22,24 and name OD1) or (resi 26 and name O)"`, a selection, which is '
    + 'read atom by atom here -- or give `position`.';
}

/** What was placed, and what the donor count does and does not mean. */
function ionVerdict(given, label, at, near, floors) {
  const where = at.how === 'centroid'
    ? `at the centroid of ${at.label} (${at.atoms} atoms)`
    : `at ${at.label}`;
  const clear = `${given} placed ${where} as ${label}, clear of every atom in the file`
    + (floors ? '' : ' -- by the general overlap distance, there being no bond-valence '
      + `parameters for ${given} here`);
  if (!near.donors.length) {
    const closest = near.nearest[0];
    const anything = closest
      ? `${closest.residue} ${closest.atom} at ${closest.distance} A`
      : `further off than ${ION_NEIGHBOURHOOD} A`;
    return `${clear}. NOTHING coordinates it: no O, N or S within ${DONOR_CUTOFF} A, and the `
      + `nearest atom of any kind is ${anything}. This is an ion sitting in space beside the `
      + 'protein, not a site.';
  }
  const sides = [...new Set(near.donors.map((hit) => hit.residue.slice(0, 1)))];
  return `${clear}. ${near.donors.length} donor atom`
    + `${near.donors.length === 1 ? '' : 's'} within ${DONOR_CUTOFF} A, from `
    + `${[...new Set(near.donors.map((hit) => hit.residue))].join(', ')}`
    + `${sides.length > 1 ? ` -- across chains ${sides.join(' and ')}` : ''}. That is a `
    + 'shell to measure, not a shell that is right: the count says nothing about the '
    + 'distances, the bond-valence sum, or whether the donors come from both sides of '
    + 'anything. Run `metal_site` on this file for all three.';
}

/**
 * Every ion or ligand residue this file calls by that name.
 *
 * A residue name (`CA`), or one particular one as chain-name-number
 * (`A-CA-301`). Lifted out of `donorShell` so that `coupling_plan` can ask
 * WHICH of two states holds the ion using the same rule; deciding that with a
 * second, looser match is how an apo state with a stray ion in it would come
 * back as the holo one. Refusing an empty list, or a list of more than one, is
 * the caller's to do and the wording differs between them.
 */
function ionsCalled(structure, asked) {
  const wanted = String(asked || '').trim().toUpperCase();
  const parts = wanted.split('-').filter(Boolean);
  const found = [];
  for (let i = 0; i < structure.residues.length; i++) {
    const res = structure.residues[i];
    if (res.kind !== Kind.ION && res.kind !== Kind.LIGAND) continue;
    const chain = structure.chains[res.chainIndex];
    const id = chain ? chain.id : '?';
    const label = `${id}-${res.name}-${res.seq}`;
    if (res.name.toUpperCase() === wanted || label.toUpperCase() === wanted
      || (parts.length === 3 && parts[0] === id.toUpperCase()
        && parts[1] === res.name.toUpperCase() && parts[2] === String(res.seq))) {
      found.push({ index: i, label, name: res.name.toUpperCase(), res });
    }
  }
  return found;
}

/**
 * The shell itself: which atoms donate to one named ion, and from which side.
 *
 * Lifted out of `ACTIONS.metal_site` unchanged so that `coupling_plan` can ask
 * the same question -- which residues hold the ion, and which of those a
 * mutation could take away -- without a second donor search. A second one
 * would be a second answer to "who coordinates this", and the two would drift
 * the first time either was fixed; that is the same argument headless.py makes
 * for running the browser's core in node rather than porting it.
 *
 * Every refusal here is `metal_site`'s, in its order: no `ion`, then a `cutoff`
 * that is not a distance, then an ion this file does not hold, then one whose
 * oxidation state the name does not say, then one with no parameters in this
 * build, then a donor element with no R0 for that ion. The reply `metal_site`
 * builds out of this is unchanged, which `tools/check.mjs` asserts against a
 * snapshot taken before the extraction.
 */
function donorShell(structure, options) {
  const asked = String(options.ion || '').trim();
  if (!asked) {
    throw new Fault('`ion` names the metal: its residue name (`CA`), or a particular one '
      + 'as chain-name-number (`A-CA-301`) when the file holds several');
  }
  const cutoff = options.cutoff === undefined || options.cutoff === null || options.cutoff === ''
    ? DONOR_CUTOFF : Number(options.cutoff);
  if (!Number.isFinite(cutoff) || cutoff <= 0) {
    throw new Fault(`\`cutoff\` is a distance in angstroms, not ${JSON.stringify(options.cutoff)}`);
  }

  // Which ion. A file with two calciums and no way to say which is a file this
  // cannot answer about, so it lists them rather than picking the first.
  const wanted = asked.toUpperCase();
  const found = ionsCalled(structure, asked);
  if (!found.length) {
    const present = [...new Set(structure.residues
      .filter((r) => r.kind === Kind.ION)
      .map((r) => r.name.toUpperCase()))];
    throw new Fault(`this structure has no ion called ${JSON.stringify(asked)}. `
      + (present.length ? `It holds ${present.join(', ')}.`
        : 'It holds no ions at all -- a design built around one has to have the ion in the '
          + 'file before its site can be measured, and a backbone from a model that cannot '
          + 'see ligands will not have one.'));
  }
  if (found.length > 1) {
    throw new Fault(`this structure holds ${found.length} of ${wanted}: `
      + `${found.map((f) => f.label).join(', ')}. Name one of them, as chain-name-number, `
      + 'because a shell measured over the wrong one is a shell measured over the wrong one '
      + 'and nothing in the answer would say so.');
  }

  const ion = found[0];
  const parameters = BOND_VALENCE[ion.name];
  if (!parameters) {
    const alternatives = AMBIGUOUS_IONS[ion.name];
    if (alternatives) {
      throw new Fault(`${ion.name} does not say which oxidation state this is, and the `
        + `bond-valence parameters differ between ${alternatives.join(' and ')}. A sum `
        + 'computed with the wrong one is a plausible number that is wrong, so this is '
        + `refused rather than guessed. Name the ion as ${alternatives.join(' or ')} in `
        + 'the file.');
    }
    throw new Fault(`no bond-valence parameters here for ${ion.name}. This build ships `
      + `${Object.keys(BOND_VALENCE).join(', ')}, read from Brese & O'Keeffe (1991). The `
      + 'nearest value is NOT substituted, because a bond-valence sum computed with the '
      + 'wrong R0 looks exactly like one computed with the right one. Measure the '
      + 'distances with `measure` and read them yourself, or add the parameters.');
  }

  // The ion's own atom. An ion residue is one atom; if a file gives it more,
  // the first is the metal and the rest are not donors to it.
  const at = ion.res.start;
  const ix = structure.x[at];
  const iy = structure.y[at];
  const iz = structure.z[at];

  const side = options.across === undefined || options.across === null || options.across === ''
    ? null : partOf(structure, options.across, 'across');

  const donors = [];
  let waters = 0;
  for (let i = 0; i < structure.residues.length; i++) {
    if (i === ion.index) continue;
    const res = structure.residues[i];
    const chain = structure.chains[res.chainIndex];
    for (let a = res.start; a <= res.end; a++) {
      if (structure.element[a] === ELEMENT_H) continue;
      const element = elementSymbol(structure.element[a]);
      if (!METAL_DONORS.has(element)) continue;
      const dx = structure.x[a] - ix;
      const dy = structure.y[a] - iy;
      const dz = structure.z[a] - iz;
      const distance = Math.sqrt(dx * dx + dy * dy + dz * dz);
      if (distance > cutoff) continue;
      const R0 = parameters.R0[element];
      if (R0 === undefined) {
        throw new Fault(`${parameters.label} has no bond-valence parameter here for a `
          + `${element} donor, and ${chain ? chain.id : '?'}${res.seq} ${res.name} offers `
          + `one at ${round(distance, 2)} A. Refused rather than left out of the sum, `
          + 'because a donor silently dropped lowers the total and reads as a site that is '
          + 'merely too loose.');
      }
      if (res.kind === Kind.WATER) waters++;
      donors.push({
        atom: structure.atomName[a],
        residue: `${chain ? chain.id : '?'}${res.seq}`,
        residue_name: res.name,
        element,
        distance: round(distance, 2),
        valence: Math.exp((R0 - distance) / BOND_VALENCE_B),
        water: res.kind === Kind.WATER,
        side: side ? (side.residues.includes(i) ? 'in' : 'out') : null,
        // Read by `coupling_plan`, which asks whether a donor can be mutated
        // away, and never by `metal_site`, whose reply names its fields one by
        // one. A backbone carbonyl is a donor no substitution removes.
        main_chain: res.kind === Kind.PROTEIN
          && MAIN_CHAIN_ATOMS.has(structure.atomName[a]),
        residue_index: i,
      });
    }
  }
  donors.sort((a, b) => a.distance - b.distance);

  const sum = donors.reduce((total, donor) => total + donor.valence, 0);

  return { ion, parameters, cutoff, side, donors, waters, sum, at: { x: ix, y: iy, z: iz } };
}

/**
 * An ion's coordination shell: who donates to it, how well, and from which side.
 *
 * The brief has told the agent for a while that calcium wants six to eight
 * oxygens at about 2.4 A and that CheckMyMetal reads a site by bond-valence
 * sum, and nothing in this build computed a bond-valence sum, a coordination
 * number, or which side of a hinge the donors came from. So the agent reported
 * the distances that `fixedAtoms` had pinned and called the result intact
 * coordination geometry. That is the one documented failure this prevents.
 *
 * `across` is the argument that matters. An ion meant to staple a hinge shut
 * has to be held by BOTH sides of it: a shell with every donor on one side is
 * a perfectly good calcium site that cannot close anything, and it scores just
 * as well on every other number here. So the split is reported first and the
 * verdict leads with it.
 */
ACTIONS.metal_site = (request) => {
  const structure = parse(request);
  const { ion, parameters, cutoff, side, donors, waters, sum } = donorShell(structure, {
    ion: request.ion, cutoff: request.cutoff, across: request.across,
  });
  const reply = {
    ion: { label: ion.label, name: ion.name, read_as: parameters.label,
           formal_charge: parameters.charge },
    cutoff,
    donors: donors.map((d) => ({
      residue: d.residue, residue_name: d.residue_name, atom: d.atom,
      element: d.element, distance: d.distance,
      bond_valence: round(d.valence, 3),
      ...(side ? { side: d.side } : {}),
      ...(d.water ? { water: true } : {}),
    })),
    coordination_number: donors.length,
    bond_valence_sum: round(sum, 2),
    bond_valence: {
      B: BOND_VALENCE_B,
      R0: parameters.R0,
      source: "R0 from Brese & O'Keeffe (1991), Acta Cryst. B47, 192-197 -- Table 2 for "
        + 'oxygen, Table 3 for nitrogen and sulfur; B = 0.37 A from Brown & Altermatt '
        + '(1985), Acta Cryst. B41, 244-247. Sum of exp((R0 - Ri) / B) over the donors '
        + `within ${cutoff} A.`,
    },
  };
  if (waters) {
    reply.waters_among_donors = waters;
    reply.waters_note = `${waters} of these donors are water. They count in the sum, and `
      + 'they should -- a real site is often completed by water. But a designed backbone '
      + 'has no water in it, so a design whose shell is made up by water here is a design '
      + 'whose shell is short by that many protein donors.';
  }

  const band = BVS_BANDS[ion.name];
  if (band) {
    reply.bond_valence_band = {
      ...band,
      verdict: sum >= band.acceptable[0] && sum <= band.acceptable[1] ? 'acceptable'
        : (sum >= band.borderline[0] && sum <= band.borderline[1] ? 'borderline' : 'outside'),
      source: 'CheckMyMetal -- Zheng, Chordia, Cooper, Chruszcz, Muller, Sheldrick & Minor '
        + '(2014), Nature Protocols 9, 156-170.',
    };
  } else {
    reply.bond_valence_band = null;
    reply.bond_valence_band_note = `the published CheckMyMetal band for ${parameters.label} `
      + 'is not in this build -- its bands are set per ion and are NOT a fixed fraction of '
      + "the formal charge, so calcium's cannot be scaled to this ion without inventing a "
      + `threshold. Read ${round(sum, 2)} against the formal charge of `
      + `${parameters.charge} yourself, and against CheckMyMetal if you have it.`;
  }

  if (side) {
    // Counted over PROTEIN donors only. A water on the far side of the boundary
    // is not the far side holding the ion -- it is a water -- and counting it
    // turns a shell buried in one domain into one that reads as spanning both.
    // That is the exact mistake this field exists to stop, so it is not made
    // here: the waters are reported beside the split and never inside it.
    const protein = donors.filter((d) => !d.water);
    const inside = protein.filter((d) => d.side === 'in').length;
    const outside = protein.length - inside;
    reply.across = side.label;
    reply.across_split = {
      [`${side.label}`]: inside,
      elsewhere: outside,
      water: donors.length - protein.length,
      spans: inside > 0 && outside > 0,
    };
  }

  reply.verdict = metalVerdict(reply, parameters, side, sum, donors);
  reply.not_computed = [
    'No binding affinity. A bond-valence sum says the geometry of this shell is or is not '
      + 'what that ion makes; it is not a dissociation constant and does not become one. '
      + 'There is no affinity number anywhere in this build.',
    'A geometrically ideal shell is NOT evidence that the ion binds. Whether the site is '
      + 'formed in the first place, what it costs to desolvate the ion, and what the '
      + 'protein pays to hold the donors in place are all free energies, and none of them '
      + 'is in these coordinates.',
    'Whether this geometry is an input. If the ion and its donors were held by '
      + '`fixedAtoms` or `motifAtoms` in the run that made this file, these distances are '
      + 'the ones that were pinned and this tool is measuring its own input. That cannot '
      + 'be read off a structure -- those are run settings, and they live in the job spec '
      + 'rather than in the file -- so check the job before reading any of this as a '
      + 'property of the design.',
  ];
  return reply;
};

/** The reading, in the order that stops a one-sided shell passing for a staple. */
function metalVerdict(reply, parameters, side, sum, donors) {
  const lines = [];
  if (!donors.length) {
    return [`Nothing donates to ${reply.ion.label} within ${reply.cutoff} A: no oxygen, `
      + 'nitrogen or sulfur is close enough to coordinate it. There is no site here.'];
  }
  // First, because it is what decides whether this ion can do the job it is in
  // the design to do. A shell can be perfect and still hold nothing together.
  if (side) {
    const split = reply.across_split;
    const inside = split[side.label];
    if (!split.spans) {
      lines.push(`EVERY protein donor is on ${inside ? 'one side' : 'the far side'} of `
        + `${side.label}: ${inside} in, ${split.elsewhere} out`
        + (split.water ? `, and ${split.water} water` : '')
        + '. An ion coordinated from one side only cannot staple a hinge shut however well '
        + 'it is coordinated -- it is bound to one part and the other is not holding it. '
        + 'Whatever the sum below says, this site does not couple the two parts.'
        + (split.water
          ? ' The water does not change that: a water is not the other side of a hinge, '
            + 'and it is not in a designed backbone at all.'
          : ''));
    } else {
      lines.push(`The shell spans ${side.label}: ${inside} protein donors from it and `
        + `${split.elsewhere} from elsewhere`
        + (split.water ? `, besides ${split.water} water` : '')
        + '. That is the arrangement an ion needs to hold '
        + 'two parts together -- a necessary condition and not a sufficient one, since '
        + 'nothing here says the two parts would be apart without the ion.');
    }
  } else {
    lines.push('No `across` was given, so nothing here says whether this shell spans '
      + 'anything. For an ion meant to hold two parts together that is the question, and '
      + 'it is the one measurement this reply does not contain: pass `across` naming one '
      + 'side of the boundary.');
  }

  const band = reply.bond_valence_band;
  if (band) {
    if (band.verdict === 'acceptable') {
      lines.push(`Bond-valence sum ${reply.bond_valence_sum}, inside CheckMyMetal's `
        + `acceptable ${band.acceptable[0]} to ${band.acceptable[1]} for `
        + `${parameters.label}. The shell is the right size at the right distances.`);
    } else if (band.verdict === 'borderline') {
      lines.push(`Bond-valence sum ${reply.bond_valence_sum}, outside CheckMyMetal's `
        + `acceptable ${band.acceptable[0]} to ${band.acceptable[1]} but inside its `
        + `borderline ${band.borderline[0]} to ${band.borderline[1]}. `
        + (sum < band.acceptable[0]
          ? 'Low means too few donors or donors too far out.'
          : 'High means the donors are crowded in closer than that ion holds them.'));
    } else {
      lines.push(`Bond-valence sum ${reply.bond_valence_sum}, outside CheckMyMetal's `
        + `borderline ${band.borderline[0]} to ${band.borderline[1]} for `
        + `${parameters.label}. `
        + (sum < band.borderline[0]
          ? 'This is not a coordination shell: the donors are too few or too far to hold '
            + 'that ion.'
          : 'The donors are packed closer than that ion holds them, which is usually a '
            + 'structure that was pulled onto an ion rather than built around one.'));
    }
  } else {
    lines.push(`Bond-valence sum ${reply.bond_valence_sum} against a formal charge of `
      + `${parameters.charge}. ${reply.bond_valence_band_note}`);
  }

  lines.push(`Coordination number ${reply.coordination_number} within ${reply.cutoff} A`
    + (reply.waters_among_donors ? `, ${reply.waters_among_donors} of them water` : '')
    + '. Read it after the two above: the count alone does not say the donors are at the '
    + 'right distances, and the sum does.');
  return lines;
}

/** What a two-state comparison amounts to, said once rather than left to be inferred. */
function verdictForStates(pairing, moved, still, carried = null, shape = null) {
  const lines = [];
  // First, because it decides what the rest of the numbers are about. When both
  // parts land on themselves, the whole difference between the two states is a
  // rigid-body turn -- which is what a hinge is, and equally what you get by
  // turning half of one state. The comparison cannot tell those apart and must
  // not be read as though it had; what tells them apart is whether the sequence
  // reaches each state, which is a different tool.
  if (carried && pairing.rmsd < RIGID_FIT && carried.fit_rmsd < RIGID_FIT) {
    const same = pairing.rmsd < SAME_COORDINATES;
    lines.push(`Neither part changes shape: the part held still fits to ${pairing.rmsd} Å `
      + `and the part that moved fits ITSELF to ${carried.fit_rmsd} Å, so the entire `
      + `difference between these two states is a rigid-body turn of ${carried.rotation}° `
      + 'about one axis.'
      + (same
        ? ' And the held part is not merely similar, it is the same coordinates to within '
          + `${SAME_COORDINATES} Å -- so this second state was built out of the first by `
          + 'moving a part of it.'
        : '')
      + ' A hinge looks like this, and so does a state made by turning part of one '
      + 'structure, and nothing in this comparison distinguishes them. The angle reported '
      + 'here is a property of the two files, never evidence of a stroke: if the turn was '
      + 'typed into `merge_structures` or `place`, this is that number coming back. What '
      + 'settles it is whether one sequence reaches BOTH states under the conditions that '
      + 'are supposed to select them -- `switch_evidence`, after the sequences exist.');
  }
  if (pairing.unpaired.from_count > pairing.paired_residues / 4
    || pairing.unpaired.to_count > pairing.paired_residues / 4) {
    lines.push('More than a quarter of one state did not pair, so check the chain ids and '
      + 'residue numbering before reading any of this: two states numbered differently '
      + 'pair almost nothing and report a small motion, which reads as "it barely moves".');
  }
  if (pairing.rmsd > 2) {
    lines.push(`The part held still has an rmsd of ${pairing.rmsd} Å between the two `
      + 'states, so it is not actually held still and everything else is measured against '
      + 'a frame that does not fit. Hold a smaller, more rigid part.');
  }
  const most = moved.length ? moved[0].moves : 0;
  const share = pairing.paired_residues ? still / pairing.paired_residues : 0;
  if (most < 1) {
    lines.push('Nothing moves as much as an angstrom. These are two models of one '
      + 'conformation rather than two states.');
  } else if (share > 0.6) {
    lines.push(`${moved[0].residue} moves ${most} Å while ${Math.round(share * 100)}% of `
      + 'the molecule stays under 1 Å. That is a localised change -- one part moving '
      + 'against a core that holds, which is what a mechanism looks like.');
  } else {
    lines.push(`${moved[0].residue} moves ${most} Å, but only `
      + `${Math.round(share * 100)}% of the molecule stays under 1 Å, so the change is `
      + 'spread rather than localised. Either the two states differ everywhere, or what '
      + 'was held still was the wrong part.');
  }
  // A hinge is two bodies. If the two sides of the selection are inside each
  // other, the structure is one bundle with a line drawn through it -- and every
  // tool here will still answer questions about "the two domains", because each
  // of them takes the selection it is handed.
  if (shape && !shape.separate) {
    lines.push(`The two sides of that selection are not separate bodies: their centres are `
      + `${shape.separation} Å apart while their own radii are ${shape.held_radius} and `
      + `${shape.moving_radius}, so they are packed through each other rather than meeting `
      + 'at a face. This is one domain cut in two by a selection, not a two-domain hinge, '
      + 'whatever the architecture was meant to be.');
  }
  return lines.join(' ');
}

/* ----------------------------------------------- whether a switch switched

   Everything above compares two files. This compares two files against the
   predictions of one sequence under the two conditions that are supposed to
   select them, which is a different question and the only one that is about a
   design rather than about geometry.

   The shape of it is taken from the published two-state screens, because the
   mistakes it is built to stop are the ones they were built to stop:

     - Score the WORSE state, not the better one. A sequence that folds
       confidently with the ligand and poorly without it has not been shown to
       switch; it has been shown to fold one way. Diff-Switch (Omidi et al.,
       2026) runs the predictor against each endpoint and takes "the worse of
       the two values (the higher scRMSD and the lower scTM)" as the sequence's
       score. One number, and it is the bad one.

     - Require each condition to land on ITS OWN state. Two predictions that
       differ is not a switch: they have to differ in the direction designed.

     - Compare against a decoy. Diff-Switch folds the same sequence against a
       swapped template, so "a sequence with no genuine preference for its
       target backbone would score no better than its decoy"; DynamicMPNN
       (Abrudan et al., 2026) normalises every number against decoys at TM
       below 0.4; SwitchCraft co-folded a thousand random miniproteins with
       random ligands and reports that none passed. Without a control, a screen
       with no discriminating power returns the same numbers as one that works,
       and there is no way to tell from the numbers.                          */

/** Diff-Switch's success line, and the stricter mark on their decoy figure. */
const SWITCH_RMSD = 5;
const SWITCH_RMSD_STRICT = 3;
const SWITCH_TM = 0.8;

/** Above this the two states handed in are the same structure twice. */
const SAME_STATE_TM = 0.95;

/**
 * Does one sequence reach both states, each under the condition meant to select it?
 *
 * `states` are the two designed endpoints. `predictions` are structures
 * predicted from the designed sequence, each tagged with the `condition` it was
 * predicted under and the state it is expected to reach. `decoys` are the same
 * thing for a control sequence, and their absence is reported rather than
 * passed over.
 */
ACTIONS.switch_evidence = (request) => {
  const given = Array.isArray(request.states) ? request.states : [];
  if (given.length !== 2) {
    throw new Fault('`states` is the two designed endpoints, as a list of two '
      + '{name, structure}. A switch has two states; one is a fold check and three is '
      + 'not what this measures.');
  }
  const states = given.map((entry, index) => ({
    name: String((entry && entry.name) || `state ${index + 1}`),
    structure: parse({ structure: entry && entry.structure }),
  }));
  if (states[0].name === states[1].name) {
    throw new Fault('the two states have the same name, so no prediction could say which '
      + 'one it was expected to reach');
  }
  const names = states.map((state) => state.name);

  const read = (list, what) => {
    const rows = Array.isArray(list) ? list : [];
    return rows.map((entry, index) => {
      const condition = String((entry && entry.condition) || '');
      if (!condition) {
        throw new Fault(`every ${what} needs a \`condition\` -- the thing that is supposed `
          + 'to select a state, such as `holo` and `apo`. Which condition a structure was '
          + 'predicted under is the whole comparison.');
      }
      const expect = String((entry && entry.expect) || '');
      if (!expect || !names.includes(expect)) {
        throw new Fault(`\`expect\` on the ${what} under ${JSON.stringify(condition)} is `
          + `${JSON.stringify(expect)}, which is not one of the states `
          + `(${names.join(', ')}). Say which state this condition is meant to produce `
          + 'BEFORE reading the numbers, or the answer is whichever one it landed near.');
      }
      // Which state this prediction was given as a template, if any. Named
      // rather than inferred: a prediction that was told what to aim at and one
      // that was not are different evidence, and only the caller knows which
      // this is. An unknown name is refused rather than ignored -- a typo that
      // silently became "untemplated" would read as the stronger result.
      const templated = String((entry && entry.templated_on) || '');
      if (templated && !names.includes(templated)) {
        throw new Fault(`\`templated_on\` on the ${what} under ${JSON.stringify(condition)} is `
          + `${JSON.stringify(templated)}, which is not one of the states `
          + `(${names.join(', ')}). A template is one of the two endpoints; if it was `
          + 'something else, this screen cannot say what the drift from it means.');
      }
      return {
        condition,
        expect,
        templated,
        label: String((entry && entry.name) || `${condition}-${index + 1}`),
        structure: parse({ structure: entry && entry.structure }),
      };
    });
  };
  const predictions = read(request.predictions, 'prediction');
  if (!predictions.length) {
    throw new Fault('`predictions` are the structures predicted FROM THE DESIGNED SEQUENCE '
      + 'under each condition. Without them this is a comparison of two backbones, which '
      + 'is `compare_states`.');
  }
  const decoys = read(request.decoys, 'decoy');

  // A control is only a control if it was run the same way. A templated design
  // against an untemplated decoy compares a prediction that was told where to go
  // with one that was not, and the design wins that on the method alone.
  const templatedDesigns = predictions.filter((row) => row.templated).length;
  if (decoys.length && templatedDesigns
    && decoys.filter((row) => row.templated).length !== decoys.length) {
    throw new Fault('these predictions were templated on a state and the decoys were not. '
      + 'That is not a control: a prediction handed its target scores better than one that was '
      + 'not, whatever the sequence is. Predict the decoys the same way, with the same '
      + '`templated_on`, or send neither templated.');
  }
  if (templatedDesigns && templatedDesigns !== predictions.length) {
    throw new Fault('some of these predictions were templated and some were not, so the '
      + 'worse-of-two number would be the worse METHOD rather than the worse state. Send one '
      + 'set or the other.');
  }

  // Are the two endpoints even two things? Asked first, because every number
  // below is a distance to one of them.
  const between = measureAgainst(states[1].structure, states[0].structure);
  const reply = {
    states: names,
    states_differ: {
      rmsd: between.rmsd,
      tm: between.tm,
      paired_residues: between.paired,
      unpaired: between.unpaired,
    },
    thresholds: {
      rmsd_reached: SWITCH_RMSD,
      rmsd_strict: SWITCH_RMSD_STRICT,
      tm_reached: SWITCH_TM,
      from: 'Diff-Switch (Omidi et al., 2026): 5 Å is their success line and 3 Å / 0.80 '
        + 'the marks on their decoy comparison',
    },
  };
  if (request.hold_still) {
    const part = partOf(states[0].structure, request.hold_still, 'hold_still');
    const pairing = pairStructures(states[0].structure, states[1].structure,
      { on: part.residues });
    const carried = rigidPart(states[0].structure, states[1].structure, pairing,
      part.residues);
    if (carried) {
      reply.states_differ.rigid_body_only = pairing.rmsd < RIGID_FIT
        && carried.fit_rmsd < RIGID_FIT;
      reply.states_differ.rotation = carried.rotation;
      reply.states_differ.held_fit = pairing.rmsd;
      reply.states_differ.moving_fit = carried.fit_rmsd;
    }
  }

  const score = (rows) => {
    const cross = {};
    const conditions = new Map();
    for (const row of rows) {
      const per = {};
      for (const state of states) {
        per[state.name] = measureAgainst(row.structure, state.structure);
      }
      const ranked = names.slice().sort((a, b) => per[a].rmsd - per[b].rmsd);
      cross[row.label] = {
        condition: row.condition,
        expect: row.expect,
        to: per,
        nearest: ranked[0],
        margin: round(per[ranked[1]].rmsd - per[ranked[0]].rmsd, 2),
        // With a template, the distance to the state it was templated on is the
        // DRIFT FROM THE TEMPLATE, not an independent hit on it. Named as what
        // it is, so the number cannot be read as the sequence having found that
        // state on its own.
        ...(row.templated ? {
          templated_on: row.templated,
          drift_from_template: per[row.templated].rmsd,
          // The one that is evidence: how far it got from the endpoint it was
          // NOT shown. Templated on its own state this is the separation it
          // keeps; templated on the other state it is how far the sequence
          // pulled away from what it was handed.
          to_untemplated_state: per[names.find((n) => n !== row.templated)].rmsd,
          template_was_the_expected_state: row.templated === row.expect,
        } : {}),
      };
      if (!conditions.has(row.condition)) conditions.set(row.condition, []);
      conditions.get(row.condition).push({ row, per, nearest: ranked[0] });
    }

    const perCondition = {};
    for (const [condition, group] of conditions) {
      const expect = group[0].row.expect;
      const best = group.reduce((a, b) => (a.per[expect].rmsd <= b.per[expect].rmsd ? a : b));
      // How far apart the samples of one condition are: a predictor that
      // disagrees with itself has not told you which state it thinks this is.
      let spread = 0;
      for (let i = 0; i < group.length; i++) {
        for (let j = i + 1; j < group.length; j++) {
          spread = Math.max(spread,
            measureAgainst(group[i].row.structure, group[j].row.structure).rmsd);
        }
      }
      perCondition[condition] = {
        expect,
        samples: group.length,
        spread_between_samples: group.length > 1 ? round(spread, 2) : null,
        best_sample: best.row.label,
        to_expected: best.per[expect],
        to_other: best.per[names.find((n) => n !== expect)],
        nearest: best.nearest,
        reaches_expected: best.per[expect].rmsd <= SWITCH_RMSD,
        selects_expected: group.every((entry) => entry.nearest === expect),
      };
    }

    // One number, and it is the worse state's.
    const covered = names.filter((name) => Object.values(perCondition)
      .some((entry) => entry.expect === name));
    const worstRmsd = covered.length
      ? Math.max(...covered.map((name) => Object.values(perCondition)
        .filter((entry) => entry.expect === name)
        .reduce((a, b) => Math.min(a, b.to_expected.rmsd), Infinity)))
      : null;
    const worstTm = covered.length
      ? Math.min(...covered.map((name) => Object.values(perCondition)
        .filter((entry) => entry.expect === name)
        .reduce((a, b) => Math.max(a, b.to_expected.tm === null ? 0 : b.to_expected.tm), 0)))
      : null;
    return {
      cross,
      per_condition: perCondition,
      states_covered: covered,
      sc_rmsd_switch: worstRmsd === null || !Number.isFinite(worstRmsd)
        ? null : round(worstRmsd, 2),
      sc_tm_switch: worstTm === null ? null : round(worstTm, 3),
    };
  };

  const design = score(predictions);
  Object.assign(reply, design);
  if (decoys.length) {
    const control = score(decoys);
    reply.decoy = {
      sc_rmsd_switch: control.sc_rmsd_switch,
      sc_tm_switch: control.sc_tm_switch,
      per_condition: control.per_condition,
      beaten: (design.sc_rmsd_switch !== null && control.sc_rmsd_switch !== null)
        ? design.sc_rmsd_switch < control.sc_rmsd_switch : null,
      margin: (design.sc_rmsd_switch !== null && control.sc_rmsd_switch !== null)
        ? round(control.sc_rmsd_switch - design.sc_rmsd_switch, 2) : null,
    };
  }
  // How the predictions were produced, said in the reply rather than left for
  // whoever reads it to remember. `both_templates` is the screen the published
  // form describes: each condition predicted against EACH endpoint, so the two
  // can be compared. One template per condition is a weaker thing and says so.
  const templates = [...new Set(predictions.map((row) => row.templated).filter(Boolean))];
  reply.conditioning = {
    templated: templatedDesigns > 0,
    templates,
    both_templates: templates.length === 2,
    decoys_templated_the_same_way: decoys.length
      ? decoys.every((row) => Boolean(row.templated) === (templatedDesigns > 0))
      : null,
    note: templatedDesigns === 0
      ? 'untemplated: nothing told the predictor which state to aim at'
      : (templates.length === 2
        ? 'each endpoint was used as a template; read `drift_from_template` on each sample '
          + 'and compare the two, which is the published form of this screen'
        : `only ${JSON.stringify(templates[0])} was used as a template, so there is nothing `
          + 'to compare its drift with. Predict the same sequence against the other endpoint '
          + 'too before reading this as a template screen.'),
  };
  reply.verdict = verdictForSwitch(reply, names, decoys.length > 0);
  reply.not_computed = [
    'No free energy, and therefore no populations. Reaching both states says the '
      + 'sequence is compatible with both; which one it sits in, and how much of the '
      + 'population is in the other, is not here and is what a switch is sold on.',
    'No evidence that the condition CAUSES the change. Both predictions are of the same '
      + 'sequence, so a difference between them is the predictor responding to the ligand '
      + 'it was given. That is the designed coupling only if the site is real.',
    templatedDesigns
      // The excuse is gone, and a different caution takes its place. Said this
      // way round because the old sentence was true of an untemplated run and
      // would be a lie about this one -- and because "it hit the state it was
      // handed" is the easiest wrong conclusion here.
      ? 'These predictions WERE conditioned: each was given a state as a template '
        + `(\`templated_on\`), so the distance to that state is \`drift_from_template\` and `
        + 'not an independent hit on it. A sequence sitting on the structure it was handed '
        + 'is the predictor holding its input. What this does rule out is the opposite '
        + 'excuse -- a prediction on neither state can no longer be explained by nothing '
        + 'having told the predictor what to aim at. The comparison that carries weight is '
        + 'between the two templates, and against decoys predicted the same way.'
      : 'Prediction here is not conditioned on either state: nothing was given as a '
        + 'template (no `templated_on` on any prediction), and Boltz-1, the folder this '
        + 'build defaults to, takes no template input at all. The published form of this '
        + 'screen runs the predictor against each endpoint as a template, so a prediction '
        + 'that lands on neither state may mean the sequence is wrong OR only that nothing '
        + 'told the predictor what to aim at. Boltz-2 in this build takes templates '
        + '(`predict_structure` with `predictor` `boltz2`) and has not been run on '
        + 'hardware here; AlphaFold3 takes them and is not here.',
  ];
  return reply;
};

/** One structure against one state: rmsd and TM over whatever pairs. */
function measureAgainst(from, to) {
  let pairing;
  try {
    pairing = pairStructures(from, to);
  } catch (error) {
    if (error instanceof MorphError) throw new Fault(error.message);
    throw error;
  }
  const fold = tmScore(from, to, pairing);
  return {
    rmsd: pairing.rmsd_all,
    tm: fold ? fold.tm : null,
    paired: pairing.paired_residues,
    unpaired: pairing.unpaired.from_count + pairing.unpaired.to_count,
  };
}

/** The reading, in the order that stops the good half being reported alone. */
function verdictForSwitch(reply, names, hasDecoy) {
  const lines = [];
  const differ = reply.states_differ;
  if (differ.tm !== null && differ.tm > SAME_STATE_TM) {
    lines.push(`The two states handed in are the same structure: TM ${differ.tm} and rmsd `
      + `${differ.rmsd} Å between them. There is nothing for a sequence to choose.`);
    return lines.join(' ');
  }
  if (differ.rigid_body_only) {
    lines.push(`The two states differ only by a rigid-body turn of ${differ.rotation}°, `
      + 'with neither part changing shape. If that turn was imposed rather than sampled, '
      + 'the second state carries no information the first did not, and the numbers below '
      + 'are about a pose.');
  }

  const conditions = Object.entries(reply.per_condition);
  const missing = names.filter((name) => !reply.states_covered.includes(name));
  if (missing.length) {
    lines.push(`No condition was given for ${missing.join(' or ')}, so this is a one-state `
      + 'fold check and cannot say anything about switching. Predict the sequence under '
      + 'the condition meant to produce that state too.');
  }
  const disobeyed = conditions.filter(([, entry]) => !entry.selects_expected);
  if (disobeyed.length) {
    lines.push(`${disobeyed.map(([condition, entry]) => `under ${condition} the sequence `
      + `lands nearer ${entry.nearest} than ${entry.expect}`).join(', and ')}. `
      + 'The conditions do not select the states they were designed to select, so a '
      + 'difference between the predictions is not the designed switch.');
  }
  const worst = reply.sc_rmsd_switch;
  if (worst === null) {
    lines.push('No worse-of-two score: not every state had a condition.');
  } else if (worst > SWITCH_RMSD) {
    const bad = conditions
      .reduce((a, b) => (a[1].to_expected.rmsd >= b[1].to_expected.rmsd ? a : b));
    lines.push(`The worse of the two states is ${bad[1].expect}, reached to `
      + `${bad[1].to_expected.rmsd} Å under ${bad[0]} -- past the ${SWITCH_RMSD} Å line, so `
      + 'this sequence has NOT been shown to support both states. Report that number, not '
      + 'the better state\'s: a sequence that reaches one endpoint and misses the other is '
      + 'a design for one endpoint.');
  } else {
    lines.push(`Both states are reached: the worse of the two is ${worst} Å`
      + (reply.sc_tm_switch !== null ? ` at TM ${reply.sc_tm_switch}` : '')
      + `, inside the ${SWITCH_RMSD} Å line`
      + (worst <= SWITCH_RMSD_STRICT ? ` and inside the strict ${SWITCH_RMSD_STRICT} Å.` : '.')
      + ' That is the strongest thing this build can say, and it is compatibility with '
      + 'both states rather than a switch: the free energy that decides which state is '
      + 'occupied is not computed anywhere here.');
  }

  const wobbly = conditions.filter(([, entry]) => entry.spread_between_samples !== null
    && entry.spread_between_samples > SWITCH_RMSD);
  if (wobbly.length) {
    lines.push(`The samples under ${wobbly.map(([c]) => c).join(' and ')} disagree with `
      + 'each other by more than they would have to agree to mean anything, so the '
      + 'predictor has not settled on a state under that condition.');
  }
  const single = conditions.filter(([, entry]) => entry.samples < 2);
  if (single.length) {
    lines.push(`Only one prediction under ${single.map(([c]) => c).join(' and ')}: with a `
      + 'single sample there is no way to tell a confident answer from a lucky one. Ask '
      + 'for several and read the spread.');
  }

  if (!hasDecoy) {
    lines.push('NO DECOY WAS GIVEN, so nothing here separates a switch from a screen with '
      + 'no discriminating power. Run the same comparison on a control that should fail -- '
      + 'the designed sequence with the site mutated out, a scrambled sequence, or the '
      + 'same sequence against the states swapped -- and report the margin. A design that '
      + 'does not beat its own decoy has not been screened.');
  } else if (reply.decoy.beaten === false) {
    lines.push(`The decoy scores as well as the design (${reply.decoy.sc_rmsd_switch} Å `
      + `against ${reply.sc_rmsd_switch} Å), so whatever these numbers are measuring, it `
      + 'is not a preference this sequence has for these states.');
  } else if (reply.decoy.beaten) {
    lines.push(`The design beats its decoy by ${reply.decoy.margin} Å on the worse state, `
      + 'which is the part of this that is evidence rather than arithmetic.');
  }
  return lines.join(' ');
}

/* ------------------------------------- strain, clashes and buried unsats

   Bob asked for this one by name: there is no MolProbity and no Phenix here,
   so a design could not be checked for the things a reviewer checks first --
   whether the backbone is strained, whether atoms sit on top of each other,
   whether a buried polar has anything to bond to.

   What this is NOT is the whole point. A clashscore is defined over explicit
   hydrogens placed by `reduce` and the radii that come with `probe`; a
   Ramachandran or rotamer outlier is defined against reference distributions
   built from thousands of deposited structures. None of that is in this build,
   so none of those numbers is computed and none of those words is used. The
   geometry underneath them is computed, measured against thresholds the reply
   echoes, and labelled as the different quantity it is.

   Two kinds of answer again, as in `coupling_plan`:

     computed here    torsions, van der Waals overlaps, buried unsatisfied
                      nitrogens and oxygens -- from the coordinates, with every
                      convention stated
     a backend        the canonical numbers, from software that has to be
                      installed: `probe` for a clashscore, PyRosetta for
                      interface dG and its own buried unsats. Each is reported
                      absent with the one command that would get it, and
                      NOTHING is substituted while it is absent.

   The trap this is written around: a backbone with no side chains cannot fail
   a side-chain test. Every diffusion model here returns poly-glycine, so a
   design before threading has no chi angles, no side-chain polars and almost
   nothing to overlap -- and a reply full of zeros reads as a pass. It says
   "nothing to check" instead, and the verdict leads with it.                 */

/** What the page can say about backends it cannot reach from a tab. */
function backendsNotAsked() {
  return [
    { id: 'probe', label: 'MolProbity clashscore (reduce + probe)', available: false,
      why: 'not asked here: this reply was computed in the browser, which cannot run a '
        + 'binary. The server agent asks the backends; in the page the overlaps above are '
        + 'all there is.',
      how_to_install: 'the Richardson lab\'s `reduce` and `probe`, on PATH, and then the '
        + 'server agent rather than the page' },
    { id: 'cctbx', label: 'MolProbity geometry (cctbx: Ramachandran, rotamer, C-beta, bond/angle RMSZ)',
      available: false,
      why: 'not asked here, for the same reason: cctbx is a Python library in its own venv '
        + 'and the page has no Python.',
      how_to_install: 'sh tools/cctbx_validate/install.sh, and then the server agent rather '
        + 'than the page' },
    { id: 'rosetta', label: 'Rosetta interface energy and buried unsats (PyRosetta)',
      available: false,
      why: 'not asked here, for the same reason. PyRosetta is a Python library and the page '
        + 'has no Python.',
      how_to_install: 'python3 -m proteincad.landscape setup-rosetta' },
  ];
}

/**
 * How strained this structure is, how much overlaps, and what is buried with
 * nothing to bond to.
 *
 * `interface` is the question a hinge poses rather than a chain: give it two
 * selections and the buried polars are split into the ones buried wherever
 * they are and the ones buried BY THE CLOSURE -- exposed when the other lobe is
 * taken away. Those are the ones a closed state pays for.
 */
ACTIONS.stereochemistry = (request) => {
  const structure = parse(request);
  const options = {};
  for (const key of ['cis_limit', 'twist_limit', 'eclipsed_limit', 'min_overlap',
    'bond_separation', 'buried_atom_sasa', 'hbond_distance', 'limit']) {
    if (request[key] === undefined || request[key] === null || request[key] === '') continue;
    const value = Number(request[key]);
    if (!Number.isFinite(value) || value < 0) {
      throw new Fault(`\`${key}\` is a number, and not ${JSON.stringify(request[key])}. `
        + 'Every threshold here is a convention this build states rather than a measured '
        + 'value, which is why they are all settable and all echoed.');
    }
    options[key] = value;
  }

  let sides = null;
  let facing = null;
  if (request.interface !== undefined && request.interface !== null
    && request.interface !== '') {
    const given = request.interface;
    if (typeof given !== 'object' || Array.isArray(given)
      || given.between === undefined || given.and === undefined) {
      throw new Fault('`interface` is the two halves, as `{between, and}` with a selection '
        + 'on each side -- the same pair of arguments `measure_interface` takes. It is how '
        + 'you ask which polars are buried by the CLOSURE rather than buried anywhere.');
    }
    const between = partOf(structure, given.between, 'interface.between');
    const and = partOf(structure, given.and, 'interface.and');
    const overlap = between.residues.filter((index) => and.residues.includes(index));
    if (overlap.length) {
      throw new Fault(`the two halves of \`interface\` share ${overlap.length} residues, so `
        + 'they are not two halves. A residue cannot be buried by a closure it is on both '
        + 'sides of.');
    }
    sides = { between: between.residues, and: and.residues };
    facing = { between: between.label, and: and.label,
               residues: [between.residues.length, and.residues.length] };
  }

  const torsionsOf = backboneTorsions(structure, options);
  const overlapsOf = vanDerWaalsOverlaps(structure, options);
  const polars = unsatisfiedPolars(structure, sides ? { ...options, sides } : options);

  // Is there anything side-chain-shaped here at all? Asked before any count is
  // reported, because the answer decides whether a zero means "clean" or
  // "nothing was looked at".
  const protein = structure.residues.filter((res) => res.kind === Kind.PROTEIN);
  const names = new Set(protein.map((res) => res.name.toUpperCase()));
  const threaded = torsionsOf.side_chain_atoms > 0;
  const oneResidueType = names.size === 1 ? [...names][0] : '';

  const reply = {
    structure: {
      protein_residues: protein.length,
      heavy_atoms: overlapsOf.heavy_atoms,
      hydrogens_in_file: overlapsOf.hydrogens_in_file,
      waters: polars.waters_in_file,
      ions_excluded_from_overlaps: overlapsOf.ions_excluded,
      residue_types: names.size,
    },
    side_chains: {
      present: threaded,
      atoms_beyond_cb: torsionsOf.side_chain_atoms,
      chi_angles_measured: torsionsOf.chi_measured,
      note: threaded
        ? 'There are side chains here, so the chi angles and the side-chain polars below '
          + 'were measured on something.'
        : 'NOTHING TO CHECK on the side chains: this structure has no atoms past C-beta, '
          + `which is what every design engine here returns before it is threaded${
            oneResidueType ? ` (every residue is ${oneResidueType})` : ''}. The chi count, `
          + 'the side-chain polars and most of the overlaps are therefore empty BECAUSE '
          + 'THERE IS NOTHING IN THEM, not because the structure is clean. Run this again '
          + 'after `fold_design`.',
    },
    torsions: {
      residues_measured: torsionsOf.residues_measured,
      chi_measured: torsionsOf.chi_measured,
      counts: torsionsOf.counts,
      flagged: torsionsOf.flagged,
      flagged_total: torsionsOf.flagged_total,
      note: 'phi, psi, omega and chi are MEASURED here and not scored. The flags are the '
        + 'ones that need no reference distribution: a cis or twisted peptide bond, a '
        + 'positive phi at a non-glycine, a chi1 away from every staggered position. There '
        + 'is no Ramachandran or rotamer verdict in this build, because those are defined '
        + 'against distributions over thousands of deposited structures and this build has '
        + 'read none of them.',
    },
    overlaps: {
      count: overlapsOf.count,
      per_1000_heavy_atoms: overlapsOf.per_1000_heavy_atoms,
      worst: overlapsOf.worst,
      polar_contacts: overlapsOf.polar_contacts,
      note: 'Heavy-atom van der Waals overlaps, over this build\'s radii, with no hydrogens '
        + 'placed. THIS IS NOT A CLASHSCORE: MolProbity\'s is defined over explicit '
        + 'hydrogens that `reduce` adds and the radii that come with `probe`, and both are '
        + 'absent here. It is a lower bound of a different quantity -- most real clashes '
        + 'involve a hydrogen -- so a count of zero here does not mean a clashscore of zero. '
        + 'Ions are excluded: a metal sits closer than any van der Waals sum to the atoms '
        + 'that coordinate it, and `metal_site` is what reads that.',
    },
    buried_unsatisfied_polars: {
      counts: polars.counts,
      unsatisfied: polars.unsatisfied,
      unsatisfied_total: polars.unsatisfied_total,
      backbone_bonds_read: polars.backbone_bonds_read,
      note: 'A buried nitrogen or oxygen with no partner of the opposite kind within '
        + `${polars.thresholds.hbond_distance} A, in another residue. The backbone half `
        + 'reads the Kabsch & Sander hydrogen bonds the secondary-structure assignment '
        + 'already computes -- the same criterion, not a second one. No angle criterion is '
        + 'applied, because without hydrogens there is no donor direction to measure, so '
        + 'this UNDER-counts: a polar atom with a partner at the right distance and the '
        + 'wrong geometry reads as satisfied here.',
    },
    interface: facing,
    thresholds: {
      ...STEREO_DEFAULTS,
      ...options,
      given: Object.keys(options),
      note: 'Every threshold is here, defaults included, and every one of them is a '
        + 'CONVENTION: nothing in this build measured them, no paper here supports them, '
        + 'and each is a line somebody has to agree with before a count above means '
        + 'anything. They are all settable for that reason.',
    },
    backends: Array.isArray(request.backends) && request.backends.length
      ? request.backends : backendsNotAsked(),
  };

  if (sides) {
    reply.buried_unsatisfied_polars.at_the_interface = {
      buried_by_the_closure: polars.counts.buried_by_the_closure,
      unsatisfied_there: polars.counts.unsatisfied_at_the_interface,
      note: 'Polars that are exposed when the other half is taken away and covered when it '
        + 'is there. These are the ones the closed state pays for, and an unsatisfied one '
        + 'among them is the thing a reviewer asks about first.',
    };
  }

  reply.verdict = verdictForStereochemistry(reply, threaded, oneResidueType);
  // Only the server can run `reduce` and `probe`; the page never has this row answered.
  const probeAnswered = reply.backends.some((row) => row.id === 'probe'
    && typeof row.clashscore === 'number');
  const cctbxAnswered = reply.backends.some((row) => row.id === 'cctbx' && row.ran === true
    && row.ramachandran);
  reply.not_computed = [
    probeAnswered && cctbxAnswered
      ? 'The clashscore (`probe`) and the Ramachandran, rotamer and C-beta outlier percentages '
        + 'and bond/angle RMSZ (`cctbx`) are the ones in `backends`, not anything above; the '
        + 'overall MolProbity score is there too, as mmtbx\'s formula over those three. All of '
        + 'it was checked against wwPDB on deposited X-ray structures only. STILL none: ligand '
        + 'geometry, a density fit, and any verdict on a designed or predicted structure, where '
        + 'nothing was compared. What is above is the geometry they are computed FROM.'
      : cctbxAnswered
        ? 'The Ramachandran, rotamer and C-beta outlier percentages and bond/angle RMSZ are the '
          + 'ones in `backends` (`cctbx`), not anything above. STILL no clashscore (`probe` is '
          + 'not installed) and so no MolProbity score. What is above is the geometry they are '
          + 'computed FROM.'
        : probeAnswered
          ? 'The clashscore is the one in `backends` (`probe`, after `reduce` placed hydrogens), '
            + 'not anything above. STILL no Ramachandran outlier percentage, no rotamer outlier '
            + 'percentage and no MolProbity score: those need the `cctbx` row, which did not '
            + 'answer (`backends` says why). What is above is the geometry they are computed '
            + 'FROM.'
          : 'NO CLASHSCORE, no Ramachandran outlier percentage, no rotamer outlier percentage, '
            + 'and no MolProbity score. Those are definitions that come with reference data and '
            + 'with hydrogens, and nothing here answered. What is above is the geometry they are '
            + 'computed FROM, which is a different thing and is labelled as one.',
    probeAnswered
      ? 'No hydrogens in anything above: every overlap listed here is a heavy-atom overlap and '
        + 'every hydrogen bond a heavy-atom distance. The hydrogens `reduce` placed live '
        + 'inside the `probe` row\'s clashscore and are not in these lists.'
      : 'No hydrogens. Nothing here places them, so every overlap is a heavy-atom overlap and '
        + 'every hydrogen bond is a heavy-atom distance. The clashes a real clashscore is '
        + 'mostly made of -- hydrogen against hydrogen -- cannot appear in this reply at all.',
    'No energy, and so no strain in kcal/mol. A twisted peptide and an eclipsed chi1 are '
      + 'geometry; what they cost is a force field, and there is none here unless PyRosetta '
      + 'is installed, which `backends` reports.',
    'No verdict on whether this structure is good enough to build. Every count above is '
      + 'read against a threshold this build chose, the thresholds are conventions rather '
      + 'than measurements, and a design that passes all of them has passed this tool and '
      + 'nothing else.',
  ];
  return reply;
};

/** The reading, leading with the thing that makes the counts meaningless. */
function verdictForStereochemistry(reply, threaded, oneResidueType) {
  const lines = [];
  if (!threaded) {
    lines.push('NOTHING TO CHECK on the side chains: no atom here is past C-beta'
      + `${oneResidueType ? `, and every residue is ${oneResidueType}` : ''}, so this is a `
      + 'backbone before threading. The zeros below are empty buckets, not clean ones. The '
      + 'backbone torsions and the backbone overlaps are real; everything side-chain is not '
      + 'a result yet.');
  }
  const t = reply.torsions.counts;
  const strained = t.cis_peptides + t.twisted_peptides + t.positive_phi;
  if (strained) {
    const parts = [];
    if (t.cis_peptides) parts.push(`${t.cis_peptides} cis peptide bond(s) at a non-proline`);
    if (t.twisted_peptides) parts.push(`${t.twisted_peptides} twisted peptide bond(s)`);
    if (t.positive_phi) parts.push(`${t.positive_phi} non-glycine residue(s) at positive phi`);
    lines.push(`Strained backbone geometry: ${parts.join(', ')}. Each is listed with its `
      + 'angle in `flagged`. These are the strain flags that need no reference data; they '
      + 'are not a Ramachandran analysis and a structure with none of them can still be '
      + 'full of outliers a real one would find.');
  } else if (reply.torsions.residues_measured) {
    lines.push(`None of the ${reply.torsions.residues_measured} measured residues trips the `
      + 'strain flags this build can make without reference data. That is weaker than "the '
      + 'backbone is fine": there is no Ramachandran verdict here.');
  }
  if (t.cis_prolines) {
    lines.push(`${t.cis_prolines} cis-proline(s), listed separately because cis-proline is `
      + 'ordinary in deposited structures -- but a design that did not intend one has one.');
  }
  if (reply.overlaps.count) {
    const worst = reply.overlaps.worst[0];
    lines.push(`${reply.overlaps.count} heavy-atom overlap(s), the worst `
      + `${worst.atoms.join(' against ')} overlapping by ${worst.overlap} A at `
      + `${worst.distance} A. Not a clashscore, and with no hydrogens it is a lower bound.`);
  } else {
    lines.push('No heavy-atom overlap past the threshold. With no hydrogens placed, that is '
      + 'consistent with a clashscore of anything: most clashes are hydrogen clashes.');
  }
  const unsat = reply.buried_unsatisfied_polars;
  if (unsat.unsatisfied_total) {
    lines.push(`${unsat.unsatisfied_total} buried polar atom(s) with no partner, of `
      + `${unsat.counts.buried} buried. Check the distances in the list: a nearest partner `
      + 'just outside the cutoff is a threshold question, not a finding.'
      + (unsat.at_the_interface && unsat.at_the_interface.unsatisfied_there
        ? ` ${unsat.at_the_interface.unsatisfied_there} of them are buried by the closure `
          + 'itself, which is the half of this a reviewer asks about.'
        : ''));
  }
  const cctbx = reply.backends.find((row) => row.id === 'cctbx' && row.ran === true
    && row.ramachandran);
  if (cctbx) {
    const rama = cctbx.ramachandran;
    const rota = cctbx.rotamer;
    const cb = cctbx.cbeta;
    const part = [];
    if (typeof rama.n_outliers === 'number') {
      part.push(`${rama.n_outliers} Ramachandran outlier(s) (${rama.percent_outliers}%)`);
    }
    if (rota && rota.status === 'ok') part.push(`${rota.percent_outliers}% rotamer outliers`);
    if (cb && cb.status === 'ok') part.push(`${cb.n_outliers} C-beta deviation(s) over 0.25 A`);
    if (cctbx.bonds && typeof cctbx.bonds.rmsz === 'number') {
      part.push(`bond RMSZ ${cctbx.bonds.rmsz}, angle RMSZ ${cctbx.angles.rmsz}`);
    }
    lines.push(`From \`cctbx\`: ${part.join(', ')}. wwPDB reports the same percentages on its `
      + 'deposited entries; here the structure is a design or a prediction, which nothing was '
      + 'compared on.' + (cctbx.warning ? ` ${cctbx.warning}` : ''));
  }
  const asked = reply.backends.filter((row) => row.available).map((row) => row.id);
  lines.push(asked.length
    ? `Canonical numbers came from ${asked.join(', ')}; read those rather than the `
      + 'approximations above where the two disagree.'
    : 'No canonical backend answered: there is no clashscore and no Rosetta number in this '
      + 'reply. `backends` says what each one needs, and nothing has been substituted for '
      + 'them.');
  return lines.join(' ');
}

/* ------------------------------------ how a coupled hinge would be tested

   `metal_site` says whether the shell is the shape that ion makes.
   `switch_evidence` says whether one sequence reaches both states. Neither
   says that the binding and the motion are the SAME event -- a protein that
   binds zinc and a protein that hinges are two findings, and an ion-gated
   hinge is sold on their being one. Every gate in this build is in silico and
   two of them passing separately is exactly the result that reads as coupling
   and is not.

   So this is the experiment, written down before there is anything to test.
   Two kinds of thing in one reply, and the reply never lets them be read as
   one kind:

     computed       which residue pairs across the hinge would report the
                    motion as a distance change, measured in the predictions
                    that already exist, and which pairs would not; a control
                    pair inside the lobe that must not move; and which donors
                    a mutant could take away
     NOT computed   the controls a bench scientist has to run. Every row of
                    `controls` carries `status: "required_not_run"`, and the
                    decision rule says coupling may be claimed only when all of
                    them hold together.

   Nothing in here is evidence of coupling. It is the protocol that could
   produce some, with the arithmetic done on the part that is in the
   coordinates -- and the arithmetic is deliberately pessimistic in the same
   way `switch_evidence` is: the sample ranges are widened by the dye's own
   reach before anything is called separable, and the overlap is reported when
   it is not.

   What is not here, and is not a detail: populations. A distance distribution
   over a population under each condition is what the real measurement
   produces, and what this has instead is a handful of predicted structures.
   A spread over three or six samples is not a population width, every reply
   says so, and `separable` means only that these samples' ranges, widened,
   do not touch.                                                             */

/** Clearance around the ion, in angstroms, outside which a label may sit. */
const LABEL_SHELL_CLEARANCE = 8;

/** Side-chain surface, square angstroms, below which a residue is buried. */
const LABEL_MIN_SASA = 20;

/** Samples per condition below which no range is read as a range. */
const MIN_LABEL_SAMPLES = 3;

/** Reporter pairs listed. The ranking is over every candidate either way. */
const PAIR_LIMIT = 12;

/**
 * Where E can be read at all, as a CONVENTION read off the function itself.
 *
 * E = 1/(1 + (r/r0)^6) is flat at both ends: it crosses 0.9 at 0.69 r0 and 0.1
 * at 1.44 r0, and outside that band a large change in distance is a change in
 * the third decimal place of an efficiency. A pair whose two conditions both
 * sit outside it is flagged -- two distances 30 A apart, both at twice r0,
 * come back "separable" on a gap of 0.002 and would read as a result. Nothing
 * measured these ends; they are the shape of the curve, and the band is echoed
 * in `thresholds` so it can be argued with.
 */
const SENSITIVE_RANGE = [0.1, 0.9];

/**
 * What each donor residue is mutated to, as a CONVENTION and not a finding.
 *
 * One substitution per donor type, each keeping the fold's worth of side chain
 * while removing the donor: the amide pair for the carboxylates, serine for
 * cysteine, alanine for histidine because there is no isostere of an imidazole
 * that does not coordinate. A donor type not in this table is listed with its
 * name and no substitution rather than given a plausible one.
 */
const DONOR_SUBSTITUTION = { ASP: 'ASN', GLU: 'GLN', CYS: 'SER', HIS: 'ALA' };

/** Förster's: E = 1 / (1 + (r/R0)^6). Monotone decreasing in r. */
function transferEfficiency(r, r0) {
  return 1 / (1 + (r / r0) ** 6);
}

/** The atom a dye is modelled at: C-beta, or C-alpha for a glycine. */
function labelAtomOf(structure, index) {
  const res = structure.residues[index];
  if (!res || res.kind !== Kind.PROTEIN) return null;
  if (res.cb >= 0) return { index: res.cb, atom: 'CB' };
  if (res.name.toUpperCase() === 'GLY' && res.ca >= 0) return { index: res.ca, atom: 'CA' };
  return null;
}

/** Distance between two atoms of one structure. */
function atomDistance(structure, a, b) {
  const dx = structure.x[a] - structure.x[b];
  const dy = structure.y[a] - structure.y[b];
  const dz = structure.z[a] - structure.z[b];
  return Math.sqrt(dx * dx + dy * dy + dz * dz);
}

/**
 * Side-chain solvent-accessible area per residue, square angstroms.
 *
 * Absolute area, not a relative exposure: a relative one needs a maximum area
 * per residue type, those tables are published per paper, and none has been
 * read into this build. So the threshold is in square angstroms and the reply
 * says it is an assumption. Glycine has no side chain and is measured at its
 * C-alpha, which is also the atom a label would be modelled at there.
 */
function sideChainExposure(structure) {
  const sasa = new SasaCalculator(structure.x, structure.y, structure.z, structure.element);
  const perAtom = new Float64Array(structure.x.length);
  sasa.area(sasa.allAtoms(), perAtom);
  const area = new Float64Array(structure.residues.length);
  for (let i = 0; i < structure.residues.length; i++) {
    const res = structure.residues[i];
    if (res.kind !== Kind.PROTEIN) continue;
    let total = 0;
    let counted = 0;
    for (let a = res.start; a <= res.end; a++) {
      if (structure.element[a] === ELEMENT_H) continue;
      if (MAIN_CHAIN_ATOMS.has(structure.atomName[a])) continue;
      total += perAtom[a];
      counted++;
    }
    if (!counted && res.ca >= 0) total = perAtom[res.ca];
    area[i] = total;
  }
  return area;
}

/**
 * The bench test of a coupled hinge: which pair reports it, and what else must hold.
 *
 * `states` are the two designed endpoints, as `switch_evidence` takes them, and
 * `predictions` are structures predicted FROM THE DESIGNED SEQUENCE under each
 * condition. The two designed backbones are reference geometry only: every
 * range in the reply is over the predictions, because a second state somebody
 * typed in carries no information the first did not, and this campaign has
 * already scored one of those.
 */
ACTIONS.coupling_plan = (request) => {
  const given = Array.isArray(request.states) ? request.states : [];
  if (given.length !== 2) {
    throw new Fault('`states` is the two designed endpoints, as a list of two '
      + '{name, structure} -- the same shape `switch_evidence` takes. One of them has to '
      + 'hold the ion and the other must not: that is the pair of conditions the whole '
      + 'experiment compares.');
  }
  const states = given.map((entry, index) => ({
    name: String((entry && entry.name) || `state ${index + 1}`),
    structure: parse({ structure: entry && entry.structure }),
  }));
  if (states[0].name === states[1].name) {
    throw new Fault('the two states have the same name, so no prediction could say which '
      + 'one it was expected to reach');
  }
  const names = states.map((state) => state.name);

  /* ---- the numbers the answer turns on, none of them defaulted ---- */

  const required = (key, what) => {
    const raw = request[key];
    if (raw === undefined || raw === null || raw === '') throw new Fault(what);
    const value = Number(raw);
    if (!Number.isFinite(value)) {
      throw new Fault(`\`${key}\` is a number, not ${JSON.stringify(raw)}. ${what}`);
    }
    return value;
  };
  const r0 = required('r0', '`r0` is the Förster distance of the dye pair you mean to use, '
    + 'in angstroms, and it has NO DEFAULT here. Every efficiency in this reply is '
    + '1/(1 + (r/r0)^6), so an r0 taken from the wrong pair moves every number in it and '
    + 'nothing in the answer would look wrong. A dye pair BY NAME is refused rather than '
    + 'looked up: this build ships no dye table, a table would have to come out of a paper, '
    + 'and nothing has read one into it. That is the same refusal `metal_site` makes for an '
    + 'ion it has no bond-valence parameters for, for the same reason -- a number '
    + 'substituted from somewhere unread looks exactly like one that was measured. Give '
    + 'the number from your own calibration or the supplier\'s data sheet, and say in the '
    + 'report where you got it.');
  if (r0 <= 0) throw new Fault(`\`r0\` is a distance in angstroms, so it is positive, not ${r0}`);
  const reach = required('reach', '`reach` is how far the dye can sit from the residue it is '
    + 'attached to, in angstroms: the linker plus the dye\'s own accessible volume, neither '
    + 'of which is in these coordinates. It has NO DEFAULT because it is the entire '
    + 'allowance for the C-beta proxy -- each condition\'s sample range is widened by it '
    + 'before anything is called separable, so `reach: 0` is the claim that the dye sits on '
    + 'the C-beta. Pick it from the linker you will actually use.');
  if (reach < 0) throw new Fault('`reach` is a distance, so it is not negative');
  const kdTolerance = required('kd_tolerance_fold', '`kd_tolerance_fold` is how far the '
    + 'apparent constant from the FRET titration may sit from the independently measured '
    + 'binding constant and still be the same event, as a fold difference -- 3 means within '
    + 'threefold either way. It has NO DEFAULT: it is the threshold the coupling claim turns '
    + 'on, and choosing it for you would be choosing the acceptance criterion of your own '
    + 'result. Set it before the titration, not after it.');
  if (kdTolerance < 1) {
    throw new Fault('`kd_tolerance_fold` is a fold difference, so it is at least 1. A '
      + 'tolerance of 1 demands the two constants agree exactly, which no titration does.');
  }
  const asked = String(request.ion || '').trim();
  if (!asked) {
    throw new Fault('`ion` names the metal, as `metal_site` takes it: a residue name (`ZN`) '
      + 'or one particular ion as chain-name-number (`A-ZN-301`). It is what tells this '
      + 'which of the two states is the bound one.');
  }
  if (request.across === undefined || request.across === null || request.across === '') {
    throw new Fault('`across` names ONE SIDE of the hinge, in the selection language '
      + '(`resi 1-75`, `chain A`), exactly as `metal_site` takes it. Without it there is no '
      + 'boundary, and a reporter pair is a pair that spans the boundary: two residues on '
      + 'the same lobe move together however far apart they are, and their distance would '
      + 'be reported as a readout of nothing. This is not defaulted for the same reason '
      + '`metal_site` does not default it.');
  }
  if (request.hold_still === undefined || request.hold_still === null
    || request.hold_still === '') {
    throw new Fault('`hold_still` names the lobe that does not move, as a selection. It is '
      + 'required because the control pair comes out of it: a readout that moves for '
      + 'non-hinge reasons -- a dye reporting on the metal, the protein unfolding, '
      + 'anything -- moves a pair inside the rigid lobe too, and that is the one control '
      + 'this tool can actually place for you.');
  }

  const clearance = request.shell_clearance === undefined || request.shell_clearance === null
    || request.shell_clearance === '' ? LABEL_SHELL_CLEARANCE : Number(request.shell_clearance);
  const buriedUnder = request.buried_sasa === undefined || request.buried_sasa === null
    || request.buried_sasa === '' ? LABEL_MIN_SASA : Number(request.buried_sasa);
  const minSamples = request.min_samples === undefined || request.min_samples === null
    || request.min_samples === '' ? MIN_LABEL_SAMPLES : Number(request.min_samples);
  const limit = request.limit === undefined || request.limit === null || request.limit === ''
    ? PAIR_LIMIT : Number(request.limit);
  for (const [key, value] of [['shell_clearance', clearance], ['buried_sasa', buriedUnder],
    ['min_samples', minSamples], ['limit', limit]]) {
    if (!Number.isFinite(value) || value < 0) {
      throw new Fault(`\`${key}\` is a number and not ${JSON.stringify(request[key])}`);
    }
  }

  /* ---- the predictions, and which condition each was made under ---- */

  const rows = Array.isArray(request.predictions) ? request.predictions : [];
  const predictions = rows.map((entry, index) => {
    const condition = String((entry && entry.condition) || '');
    if (!condition) {
      throw new Fault('every prediction needs a `condition` -- the thing that is supposed '
        + 'to select a state, such as `holo` and `apo`. Which condition a structure was '
        + 'predicted under is the whole comparison, here as in `switch_evidence`.');
    }
    const expect = String((entry && entry.expect) || '');
    if (!expect || !names.includes(expect)) {
      throw new Fault(`\`expect\` on the prediction under ${JSON.stringify(condition)} is `
        + `${JSON.stringify(expect)}, which is not one of the states (${names.join(', ')}). `
        + 'Say which state this condition is meant to produce BEFORE reading the numbers.');
    }
    return {
      condition,
      expect,
      label: String((entry && entry.name) || `${condition}-${index + 1}`),
      structure: parse({ structure: entry && entry.structure }),
    };
  });
  if (!predictions.length) {
    throw new Fault('`predictions` are the structures predicted FROM THE DESIGNED SEQUENCE '
      + 'under each condition, and they are what every distance here is measured in. The '
      + 'two designed backbones are reference geometry: ranges taken over them would be a '
      + 'range of one, and if the second state was built by turning the first they would '
      + 'be a range over an angle somebody typed.');
  }
  const byCondition = new Map();
  for (let i = 0; i < predictions.length; i++) {
    const row = predictions[i];
    if (!byCondition.has(row.condition)) {
      byCondition.set(row.condition, { expect: row.expect, members: [] });
    }
    const group = byCondition.get(row.condition);
    if (group.expect !== row.expect) {
      throw new Fault(`the samples under ${JSON.stringify(row.condition)} do not agree on `
        + `which state that condition produces: ${JSON.stringify(group.expect)} and `
        + `${JSON.stringify(row.expect)}. One condition selects one state.`);
    }
    group.members.push(i);
  }
  if (byCondition.size !== 2) {
    throw new Fault(`this compares exactly two conditions -- the same protein with the ion `
      + `and without it -- and ${byCondition.size === 1 ? 'one was given' : `${byCondition.size} were given`}`
      + ` (${[...byCondition.keys()].map((c) => JSON.stringify(c)).join(', ')}). A readout `
      + 'that was only ever recorded under one condition reports nothing about the ion, and '
      + 'three conditions is a titration, which this does not read.');
  }
  const conditionNames = [...byCondition.keys()];
  const expected = conditionNames.map((c) => byCondition.get(c).expect);
  if (expected[0] === expected[1]) {
    throw new Fault(`both conditions are expected to produce ${JSON.stringify(expected[0])}, `
      + 'so nothing in this comparison is about the ion: a reporter pair would be asked to '
      + 'separate two conditions that were designed to give the same state.');
  }

  /* ---- which state holds the ion, and therefore which condition is holo ---- */

  const holding = states.map((state) => ionsCalled(state.structure, asked));
  if (holding[0].length && holding[1].length) {
    throw new Fault(`both states hold ${asked}, so neither of them is the apo state. The `
      + 'comparison here is the same protein with the metal and without it, and an apo '
      + 'state with the ion still in the file is the commonest way that comparison comes '
      + 'back positive for nothing: `strip_ligand` makes the apo state from the holo one.');
  }
  if (!holding[0].length && !holding[1].length) {
    const present = [...new Set(states.flatMap((state) => state.structure.residues
      .filter((r) => r.kind === Kind.ION).map((r) => r.name.toUpperCase())))];
    throw new Fault(`neither state holds an ion called ${JSON.stringify(asked)}. `
      + (present.length ? `Between them they hold ${present.join(', ')}.`
        : 'Neither holds any ion at all -- the bound state has to have the ion in the file '
          + 'before anything here can read the site, and `place_ion` is what puts it there.'));
  }
  const holoIndex = holding[0].length ? 0 : 1;
  const holo = states[holoIndex];
  const apo = states[1 - holoIndex];
  const holoCondition = conditionNames[expected.indexOf(holo.name)];
  const apoCondition = conditionNames[expected.indexOf(apo.name)];
  if (!holoCondition || !apoCondition) {
    throw new Fault(`the ion is in ${JSON.stringify(holo.name)}, so one condition has to `
      + `expect that state and the other ${JSON.stringify(apo.name)}; what was given `
      + `expects ${expected.map((e) => JSON.stringify(e)).join(' and ')}.`);
  }

  /* ---- the shell, from the same donor search `metal_site` reads ---- */

  const shell = donorShell(holo.structure, {
    ion: asked, cutoff: request.cutoff, across: request.across,
  });
  const side = shell.side;
  const protein = shell.donors.filter((d) => !d.water);
  const inside = protein.filter((d) => d.side === 'in').length;
  const donorResidues = new Set(protein.map((d) => d.residue_index));
  const holdStill = partOf(holo.structure, request.hold_still, 'hold_still');
  const holdStillSet = new Set(holdStill.residues);
  const inSide = new Set(side.residues);

  /* ---- every prediction, paired to the state that holds the ion ----

     The reference is one structure for every sample, so a pair means the same
     two residues in all of them. Paired rather than looked up by number:
     `pairStructures` matches chain and residue number and reports what did not
     match, and a prediction numbered differently from the reference would
     otherwise have the right-looking distance measured between the wrong two
     residues.                                                               */

  const mapped = predictions.map((row) => {
    let pairing;
    try {
      pairing = pairStructures(holo.structure, row.structure);
    } catch (error) {
      if (error instanceof MorphError) {
        throw new Fault(`${row.label} cannot be paired to ${holo.name}: ${error.message}`);
      }
      throw error;
    }
    const to = new Map();
    for (const entry of pairing.residues) to.set(entry.index, entry.partner);
    return { to, unpaired: pairing.unpaired.from_count };
  });

  /* ---- candidate residues, and why each one was turned down ---- */

  const exposure = sideChainExposure(holo.structure);
  const rejected = {};
  // Counted by reason for the reply, and remembered per residue for
  // `label_sites`: a pair the caller chose themselves is refused by name, and
  // "it is rejected for one of these reasons" is not an answer to which.
  const whyRejected = new Map();
  const turnDown = (reason, label, why) => {
    rejected[reason] = (rejected[reason] || 0) + 1;
    whyRejected.set(label, why);
  };
  const candidates = [];
  const nativeCys = [];
  for (let i = 0; i < holo.structure.residues.length; i++) {
    const res = holo.structure.residues[i];
    if (res.kind !== Kind.PROTEIN) continue;
    const chain = holo.structure.chains[res.chainIndex];
    const label = `${chain ? chain.id : '?'}${res.seq}`;
    if (res.name.toUpperCase() === 'CYS') nativeCys.push(label);
    const here = labelAtomOf(holo.structure, i);
    if (!here) {
      turnDown('no_label_atom', label, 'has no C-beta in the state that holds the ion, and '
        + 'is not a glycine with a C-alpha, so there is no atom here to model a dye at');
      continue;
    }
    if (donorResidues.has(i)) {
      turnDown('donates_to_the_ion', label, `donates to ${shell.ion.label}: a dye there `
        + 'reports on the site rather than on the hinge, and the label itself is a change '
        + 'to the shell you are trying to measure. It is also the residue the donor mutant '
        + 'would remove, so the mutant control and the readout would be the same mutation');
      continue;
    }
    let nearest = Infinity;
    for (let a = res.start; a <= res.end; a++) {
      if (holo.structure.element[a] === ELEMENT_H) continue;
      const dx = holo.structure.x[a] - shell.at.x;
      const dy = holo.structure.y[a] - shell.at.y;
      const dz = holo.structure.z[a] - shell.at.z;
      nearest = Math.min(nearest, Math.sqrt(dx * dx + dy * dy + dz * dz));
    }
    if (nearest <= clearance) {
      turnDown('inside_the_shell_clearance', label, `has an atom ${round(nearest, 1)} A from `
        + `${shell.ion.label}, inside the \`shell_clearance\` of ${clearance} A. A dye is a `
        + 'large molecule: that close, it sits on the site it is supposed to be reporting '
        + 'at a distance from');
      continue;
    }
    if (exposure[i] < buriedUnder) {
      turnDown('buried', label, `has ${round(exposure[i], 1)} square angstroms of `
        + `side-chain surface, under \`buried_sasa\` of ${buriedUnder}. There is no room `
        + 'for a dye where there is no surface, and a label forced in reports on the core');
      continue;
    }
    const at = [];
    let dropped = '';
    for (let p = 0; p < predictions.length; p++) {
      const partner = mapped[p].to.get(i);
      if (partner === undefined) { dropped = 'unpaired_in_a_prediction'; break; }
      const atom = labelAtomOf(predictions[p].structure, partner);
      if (!atom) { dropped = 'no_label_atom_in_a_prediction'; break; }
      at.push(atom.index);
    }
    if (dropped) {
      turnDown(dropped, label, dropped === 'unpaired_in_a_prediction'
        ? 'is not paired into every prediction -- it is missing from at least one of them, '
          + 'or numbered differently there -- so it cannot be measured in every sample'
        : 'has no C-beta in at least one prediction, so the proxy cannot be applied to '
          + 'every sample. A backbone-only model has none anywhere');
      continue;
    }
    candidates.push({
      index: i,
      label,
      residue_name: res.name,
      letter: residueLetter(res.name),
      proxy_atom: here.atom,
      side: inSide.has(i) ? 'in' : 'out',
      held_still: holdStillSet.has(i),
      at,
      nearest_ion_atom: round(nearest, 1),
      side_chain_sasa: round(exposure[i], 1),
    });
  }

  /* ---- what a pair would read, per condition ---- */

  const rangeFor = (a, b, members) => {
    let low = Infinity;
    let high = -Infinity;
    let total = 0;
    for (const p of members) {
      const d = atomDistance(predictions[p].structure, a.at[p], b.at[p]);
      low = Math.min(low, d);
      high = Math.max(high, d);
      total += d;
    }
    const widened = [Math.max(0, low - reach), high + reach];
    return {
      samples: members.length,
      r: { min: round(low, 2), max: round(high, 2), mean: round(total / members.length, 2) },
      r_widened: [round(widened[0], 2), round(widened[1], 2)],
      // E falls as r rises, so the widened range's ends swap over.
      efficiency: [round(transferEfficiency(widened[1], r0), 3),
                   round(transferEfficiency(widened[0], r0), 3)],
      raw: widened,
    };
  };

  /**
   * The arithmetic of one pair, and only the arithmetic.
   *
   * Separate from the description below because the ranking runs over every
   * candidate pair -- one residue each side of the boundary, so thousands of
   * them on a real assembly -- and a reply object for each would be thousands
   * of nested objects built to throw all but `limit` away. This returns
   * numbers, the ranking sorts those, and the description is built for the few
   * that are reported. One implementation of the gap either way: `judge` calls
   * this rather than repeating it.
   */
  const gapsOf = (a, b) => {
    const perCondition = {};
    for (const condition of conditionNames) {
      perCondition[condition] = rangeFor(a, b, byCondition.get(condition).members);
    }
    const first = perCondition[holoCondition];
    const second = perCondition[apoCondition];
    const thin = conditionNames.filter((c) => perCondition[c].samples < minSamples);
    const lowerFirst = first.efficiency[1] <= second.efficiency[0];
    const low = lowerFirst ? first : second;
    const high = lowerFirst ? second : first;
    const eGap = round(high.efficiency[0] - low.efficiency[1], 3);
    const rGap = round(Math.max(low.raw[0], high.raw[0]) - Math.min(low.raw[1], high.raw[1]), 2);
    const band = (entry) => entry.efficiency[1] >= SENSITIVE_RANGE[0]
      && entry.efficiency[0] <= SENSITIVE_RANGE[1];
    return {
      perCondition,
      first,
      second,
      thin,
      eGap,
      rGap,
      in_sensitive_range: band(first) || band(second),
      separable: thin.length ? null : eGap > 0,
      overlap: eGap < 0 ? round(-eGap, 3) : 0,
    };
  };

  const judge = (a, b) => {
    const { perCondition, first, second, thin, eGap, rGap } = gapsOf(a, b);
    const pair = {
      pair: [a.label, b.label],
      residues: [
        { residue: a.label, residue_name: a.residue_name, side: a.side,
          proxy_atom: a.proxy_atom, side_chain_sasa: a.side_chain_sasa,
          nearest_ion_atom: a.nearest_ion_atom },
        { residue: b.label, residue_name: b.residue_name, side: b.side,
          proxy_atom: b.proxy_atom, side_chain_sasa: b.side_chain_sasa,
          nearest_ion_atom: b.nearest_ion_atom },
      ],
      per_condition: Object.fromEntries(conditionNames.map((c) => {
        const { raw, ...rest } = perCondition[c];
        return [c, { expect: byCondition.get(c).expect, ...rest }];
      })),
      efficiency_gap: eGap > 0 ? eGap : 0,
      efficiency_overlap: eGap < 0 ? round(-eGap, 3) : 0,
      distance_gap: rGap > 0 ? rGap : 0,
      distance_overlap: rGap < 0 ? round(-rGap, 2) : 0,
    };
    const flags = [];
    pair.in_sensitive_range = gapsOf(a, b).in_sensitive_range;
    if (!pair.in_sensitive_range) {
      flags.push(`both conditions sit outside the range where E can be read: `
        + `${JSON.stringify(first.efficiency)} and ${JSON.stringify(second.efficiency)}, `
        + `against a band of ${SENSITIVE_RANGE[0]} to ${SENSITIVE_RANGE[1]}. The distances `
        + `here (${first.r.mean} and ${second.r.mean} A) are too far from r0 = ${r0} A for `
        + 'this dye pair: the efficiency barely moves, and a gap in the third decimal place '
        + 'is arithmetic rather than a readout. A dye pair whose r0 is nearer those '
        + 'distances is the fix, and that is a different pair of dyes and a different r0, '
        + 'not a different number in this call.');
    }
    for (const end of [a, b]) {
      if (end.residue_name.toUpperCase() === 'CYS') {
        flags.push(`${end.label} is a cysteine: thiol-reactive labelling cannot tell it `
          + 'from the one you introduce, so either label by another chemistry or mutate it '
          + 'out -- and mutating a cysteine out is a change to the design, not to the '
          + 'readout');
      }
      if (end.proxy_atom === 'CA') {
        flags.push(`${end.label} is a glycine, measured at its C-alpha: labelling it means `
          + 'mutating it, and a glycine in a hinge is often a glycine for a reason');
      }
    }
    if (flags.length) pair.flags = flags;
    if (thin.length) {
      pair.separable = null;
      pair.separable_withheld = `${thin.map((c) => `${JSON.stringify(c)} has `
        + `${perCondition[c].samples}`).join(', ')}: under \`min_samples\` of ${minSamples}, `
        + 'so these ranges are not read as ranges. A range over one or two predictions is '
        + 'the two predictions, not a spread.';
    } else {
      pair.separable = eGap > 0;
    }
    return pair;
  };

  /* ---- do the predictions even select the states they were labelled with? ----

     Asked before any pair is called separable. If the samples under the apo
     condition sit nearer the holo state, then "apo" and "holo" are labels on
     structures that did not come out that way, and a distance that differs
     between the two groups is a distance that differs between two groups.    */

  const selects = {};
  let allSelect = true;
  for (const condition of conditionNames) {
    const group = byCondition.get(condition);
    const rowsHere = group.members.map((p) => {
      const row = predictions[p];
      const per = {};
      for (const state of states) per[state.name] = measureAgainst(row.structure, state.structure);
      const nearest = names.slice().sort((x, y) => per[x].rmsd - per[y].rmsd)[0];
      return { label: row.label, nearest, to: per };
    });
    const ok = rowsHere.every((row) => row.nearest === group.expect);
    if (!ok) allSelect = false;
    selects[condition] = {
      expect: group.expect,
      samples: rowsHere.length,
      selects_expected: ok,
      nearest_state: rowsHere.map((row) => ({ sample: row.label, nearest: row.nearest,
        rmsd_to_expected: row.to[group.expect].rmsd })),
    };
  }

  /* ---- the ranking, and the pair the caller asked for ---- */

  const ins = candidates.filter((c) => c.side === 'in');
  const outs = candidates.filter((c) => c.side === 'out');
  const scored = [];
  for (const a of ins) {
    for (const b of outs) {
      const gaps = gapsOf(a, b);
      scored.push({ a, b, separable: gaps.separable, gap: gaps.eGap,
                    overlap: gaps.overlap, in_sensitive_range: gaps.in_sensitive_range });
    }
  }
  const score = (p) => {
    if (p.separable === null) return -1e6;
    if (!p.separable) return -p.overlap;
    // Separable and readable first, separable but flat second: a pair ranked on
    // its gap alone puts a 0.002 difference between two unreadable
    // efficiencies above a 0.4 difference in the middle of the band.
    return (p.in_sensitive_range ? 2e6 : 1e6) + p.gap;
  };
  scored.sort((x, y) => score(y) - score(x));
  const separableCandidates = scored.filter((p) => p.separable === true).length;
  // Described only down to the row that is reported, plus a little slack for a
  // `label_sites` pair that is already among them.
  const ranked = scored.slice(0, Math.max(0, limit) + 2).map((p) => judge(p.a, p.b));

  let chosen = null;
  if (request.label_sites !== undefined && request.label_sites !== null
    && request.label_sites !== '') {
    const wantedPair = (Array.isArray(request.label_sites)
      ? request.label_sites : [request.label_sites]).map((v) => String(v).trim());
    if (wantedPair.length !== 2) {
      throw new Fault('`label_sites` is the pair you have already chosen, as two residue '
        + 'labels the way this reply writes them -- ["A42", "A118"] -- and it was given '
        + `${wantedPair.length}. A reporter is two ends.`);
    }
    const ends = wantedPair.map((want) => {
      const found = candidates.find((c) => c.label === want);
      if (found) return found;
      // Why it is not a candidate, rather than "not found": the reason is the
      // point of asking.
      const why = whyRejected.get(want);
      if (why) {
        throw new Fault(`${want} ${why}. Ask without \`label_sites\` and read the ranking, `
          + 'which lists what is left.');
      }
      throw new Fault(`${want} is not a residue of ${holo.name}. Labels are written as this `
        + 'reply writes them: chain id then residue number, `A42`.');
    });
    if (ends[0].side === ends[1].side) {
      throw new Fault(`${wantedPair.join(' and ')} are both on the same side of \`across\`, `
        + 'so their distance does not span the hinge: two residues on one lobe move '
        + 'together, and a readout between them reports the lobe\'s own breathing.');
    }
    chosen = judge(ends[0].side === 'in' ? ends[0] : ends[1],
                   ends[0].side === 'in' ? ends[1] : ends[0]);
    chosen.given = true;
  }

  /* ---- the pair that must NOT move ---- */

  const held = candidates.filter((c) => c.held_still);
  let control = null;
  if (held.length >= 2) {
    // Nearest to r0 of the pairs inside the lobe: that is where E changes
    // fastest with r, so it is the pair most likely to show a change that has
    // nothing to do with the hinge. A control picked where the readout is flat
    // is a control that cannot fail.
    let best = null;
    for (let i = 0; i < held.length; i++) {
      for (let j = i + 1; j < held.length; j++) {
        let total = 0;
        for (let p = 0; p < predictions.length; p++) {
          total += atomDistance(predictions[p].structure, held[i].at[p], held[j].at[p]);
        }
        const mean = total / predictions.length;
        const off = Math.abs(mean - r0);
        if (!best || off < best.off) best = { off, a: held[i], b: held[j] };
      }
    }
    control = judge(best.a, best.b);
    control.chosen_by = `of the pairs inside \`hold_still\`, the one whose mean distance `
      + `over every prediction is nearest r0 (${r0} A), where E changes fastest with r. A `
      + 'control chosen where the readout is flat cannot fail.';
    control.must_not_separate = true;
    control.reads = control.separable === null
      ? 'not read: too few samples, as above'
      : (control.separable
        ? 'THIS PAIR SEPARATES, and it is inside the lobe that is supposed to hold still. '
          + 'Either `hold_still` is not rigid across these predictions or the readout moves '
          + 'for a reason that is not the hinge. Either way the reporter pairs above cannot '
          + 'be read as a hinge readout until this is understood.'
        : 'does not separate in these predictions, which is what it has to do. That is the '
          + 'in-silico half only: the bench version is the same pair, labelled, through the '
          + 'whole titration.');
  }

  /* ---- nothing is separable while the labels are only labels ----

     Applied to every pair before any of them is counted, so that
     `separable_pairs` cannot report a pair the same reply then refuses to call
     separable.                                                               */

  if (!allSelect) {
    for (const pair of [...ranked, ...(chosen ? [chosen] : []), ...(control ? [control] : [])]) {
      if (pair.separable !== false) {
        pair.separable = null;
        pair.separable_withheld = 'the predictions do not select their own states -- see '
          + '`predictions_select_states`. Until they do, a difference between the two '
          + 'groups of samples is not a difference between the two conditions.';
        if (pair.reads) {
          pair.reads = 'not read: the predictions do not select their own states, so '
            + 'whether this pair holds still cannot be read either.';
        }
      }
    }
  }

  /* ---- the mutant that should lose the site ---- */

  const byResidue = new Map();
  for (const donor of protein) {
    if (!byResidue.has(donor.residue_index)) byResidue.set(donor.residue_index, []);
    byResidue.get(donor.residue_index).push(donor);
  }
  const donorEntries = [];
  for (const [index, atoms] of byResidue) {
    const res = holo.structure.residues[index];
    const name = res.name.toUpperCase();
    const sideChain = atoms.filter((d) => !d.main_chain);
    const row = {
      residue: atoms[0].residue,
      residue_name: name,
      atoms: atoms.map((d) => d.atom),
      side: atoms[0].side,
      main_chain_only: sideChain.length === 0,
    };
    if (sideChain.length === 0) {
      row.not_removable = true;
      row.why = 'every atom it donates is main chain, so no substitution takes this donor '
        + 'away: the mutant keeps it. A site held partly by backbone carbonyls cannot be '
        + 'disabled residue by residue, and a mutant that still binds is then not evidence '
        + 'against the site.';
    } else if (DONOR_SUBSTITUTION[name]) {
      row.substitution = DONOR_SUBSTITUTION[name];
      row.mutation = `${residueLetter(name)}${res.seq}${residueLetter(DONOR_SUBSTITUTION[name])}`;
      const backbone = atoms.filter((d) => d.main_chain).map((d) => d.atom);
      if (backbone.length) {
        // Both kinds at once: the substitution takes the side chain away and
        // the backbone donor stays exactly where it was. A mutant that still
        // binds through its backbone is not a mutant that lost the site.
        row.keeps_main_chain_donor = backbone;
        row.why = `${backbone.join(' and ')} still donates after the substitution: it is `
          + 'main chain, and the mutation only removes the side-chain atoms. Expect this '
          + 'mutant to bind more weakly rather than not at all.';
      }
    } else {
      row.substitution = null;
      row.why = `no substitution rule here for a ${name} donor. The four this build names `
        + `are ${Object.entries(DONOR_SUBSTITUTION).map(([k, v]) => `${k}->${v}`).join(', ')}; `
        + 'anything else would be a convention invented on the spot, and the point of the '
        + 'mutant is that it removes the donor and changes as little else as it can. Choose '
        + 'it yourself and say why.';
    }
    donorEntries.push({ index, row });
  }
  const donorRows = donorEntries.map((entry) => entry.row);

  const chainsOfHolo = new Map();
  for (let i = 0; i < holo.structure.residues.length; i++) {
    const res = holo.structure.residues[i];
    if (res.kind !== Kind.PROTEIN) continue;
    const chain = holo.structure.chains[res.chainIndex];
    const id = chain ? chain.id : '?';
    if (!chainsOfHolo.has(id)) chainsOfHolo.set(id, []);
    chainsOfHolo.get(id).push(i);
  }
  const sequenceWith = (substitutions) => [...chainsOfHolo.entries()].map(([id, indices]) => ({
    chain: id,
    sequence: indices.map((i) => residueLetter(
      substitutions.has(i) ? substitutions.get(i) : holo.structure.residues[i].name)).join(''),
  }));
  const substitutable = donorEntries.filter((entry) => entry.row.substitution);
  const mutants = [];
  if (substitutable.length) {
    mutants.push({
      name: 'all_side_chain_donors',
      changes: substitutable.map((s) =>
        `${s.row.residue} ${s.row.residue_name}->${s.row.substitution}`),
      chains: sequenceWith(new Map(substitutable.map((s) => [s.index, s.row.substitution]))),
    });
    for (const s of substitutable.slice(0, limit)) {
      mutants.push({
        name: s.row.residue,
        changes: [`${s.row.residue} ${s.row.residue_name}->${s.row.substitution}`],
        chains: sequenceWith(new Map([[s.index, s.row.substitution]])),
      });
    }
  }

  /* ---- the reply ---- */

  const reply = {
    states: { holo: holo.name, apo: apo.name, ion: shell.ion.label },
    conditions: { holo: holoCondition, apo: apoCondition },
    thresholds: {
      r0,
      reach,
      kd_tolerance_fold: kdTolerance,
      shell_clearance: clearance,
      buried_sasa: buriedUnder,
      min_samples: minSamples,
      limit,
      donor_cutoff: shell.cutoff,
      sensitive_range: SENSITIVE_RANGE,
      required_of_you: ['r0', 'reach', 'kd_tolerance_fold'],
      defaults_used: [
        ...(request.shell_clearance ? [] : [`shell_clearance ${LABEL_SHELL_CLEARANCE} A`]),
        ...(request.buried_sasa ? [] : [`buried_sasa ${LABEL_MIN_SASA} square A`]),
        ...(request.min_samples ? [] : [`min_samples ${MIN_LABEL_SAMPLES}`]),
        ...(request.limit ? [] : [`limit ${PAIR_LIMIT}`]),
      ],
      note: 'Every threshold this tool can be given is in this block, defaults included. '
        + 'The defaults are ASSUMPTIONS, not findings: nothing measured them, no paper here '
        + 'supports them, and each is a line somebody has to agree with before the pairs '
        + 'below mean anything. `r0`, `reach` and `kd_tolerance_fold` have no defaults at '
        + 'all, because each of them moves every number that depends on it.',
    },
    shell: {
      coordination_number: shell.donors.length,
      bond_valence_sum: round(shell.sum, 2),
      across: side.label,
      donors_inside: inside,
      donors_elsewhere: protein.length - inside,
      spans: inside > 0 && protein.length - inside > 0,
      note: 'Read in passing, from the same donor search `metal_site` runs; `metal_site` is '
        + 'what reads it properly, with the bond-valence band and the verdict. If `spans` is '
        + 'false the ion is held by one lobe and there is no conditional crosslink to '
        + 'report on, whatever a dye pair would show.',
    },
    predictions_select_states: {
      per_condition: selects,
      all: allSelect,
      note: allSelect
        ? 'Each condition\'s samples land nearer the state it was labelled with. That is the '
          + 'precondition for reading any distance below as a readout of the designed motion.'
        : 'AT LEAST ONE CONDITION DOES NOT LAND ON ITS OWN STATE, so no pair below is '
          + 'reported as separable whatever its distances say. "Apo" and "holo" are then '
          + 'labels on predictions that did not come out that way, and a distance that '
          + 'differs between the two groups is a distance that differs between two groups.',
    },
    candidates: {
      considered: holo.structure.residues.filter((r) => r.kind === Kind.PROTEIN).length,
      usable: candidates.length,
      across_the_boundary: ins.length,
      elsewhere: outs.length,
      inside_hold_still: held.length,
      pairs_ranked: scored.length,
      separable_pairs: allSelect ? separableCandidates : 0,
    },
    rejected,
    rejected_note: 'Counts, by the first reason each residue failed, in this order: no '
      + 'C-beta; donates to the ion; inside the shell clearance; buried; unpaired in a '
      + 'prediction; no C-beta in a prediction. A backbone-only prediction -- which is what '
      + 'a diffusion model returns before it is threaded -- has no C-beta anywhere, so '
      + 'everything lands in that last bucket and the ranking is empty. That is the proxy '
      + 'failing to apply, not a design failing.',
    pairs: (chosen ? [chosen, ...ranked.filter((p) => p.pair.join() !== chosen.pair.join())]
      : ranked).slice(0, limit),
    control_pair: control,
    native_cysteines: { count: nativeCys.length, residues: nativeCys.slice(0, 40) },
    mutant: {
      donors: donorRows,
      not_removable: donorRows.filter((row) => row.main_chain_only).map((row) => row.residue),
      substitution_rule: { ...DONOR_SUBSTITUTION },
      substitution_rule_note: 'A CONVENTION, not a finding: one substitution per donor type, '
        + 'chosen to remove the donor and change as little else as possible. Nothing here '
        + 'measured that it works, and HIS->ALA in particular removes a whole imidazole.',
      sequences: mutants,
      predictions_needed: [
        { condition: holoCondition, expect: holo.name,
          what: 'the mutant sequence predicted WITH the ion', as: 'decoy' },
        { condition: apoCondition, expect: apo.name,
          what: 'the mutant sequence predicted without it', as: 'decoy' },
      ],
      how_to_use_them: 'Hand those two to `switch_evidence` as `decoys`, with the same '
        + '`states`. That is what makes the mutant a control on the screen rather than '
        + 'another design: a screen that cannot reject the mutant has not been shown to be '
        + 'able to reject anything.',
      claims_nothing: 'NOTHING HERE SAYS THE MUTANT LOSES THE SITE. That it binds less, and '
        + 'that its FRET shift goes away with its binding, is the PRE-REGISTERED PREDICTION '
        + 'of the experiment -- the thing the bench measurement is for. A mutant that still '
        + 'binds is a result about the design, and this tool cannot tell you which you have.',
    },
    controls: [
      { control: 'binding, by a method that is not this readout',
        question: 'does the metal bind the protein at all, and with what constant',
        method: 'ITC, a competitive chelator titration, or another binding measurement that '
          + 'does not go through the donor-acceptor pair. It has to be independent: an '
          + 'apparent constant fitted from the FRET titration alone is the readout agreeing '
          + 'with itself.',
        status: 'required_not_run' },
      { control: 'the same protein, apo and with metal',
        question: 'is the distance change the metal, or two preparations',
        method: 'one preparation, split: the same labelled protein measured without metal '
          + 'and with it, in the same buffer on the same day. A separate apo protein is a '
          + 'second variable.',
        status: 'required_not_run' },
      { control: 'the donor-disrupting mutant',
        question: 'does the readout follow the site, or something else about the protein',
        method: `the mutant above, labelled at the same pair, through the same titration. `
          + 'The prediction is that it loses the binding AND the shift together.',
        status: 'required_not_run' },
      { control: 'chelator reversal, and re-addition',
        question: 'is the change the metal binding, reversibly, or the protein changing once',
        method: 'EDTA or EGTA to strip the metal, then metal back. A shift that does not '
          + 'reverse is aggregation, oxidation or a one-way rearrangement, not a gate.',
        status: 'required_not_run' },
      { control: 'is it still folded',
        question: 'does the metal fold or unfold the protein rather than move it',
        method: 'circular dichroism, or a thermal melt, apo and holo. A distance that '
          + 'closes because the chain collapsed is not a hinge.',
        status: 'required_not_run' },
      { control: 'is it still a monomer',
        question: 'does the metal bridge two molecules instead of two lobes',
        method: 'size-exclusion chromatography with light scattering, or analytical '
          + 'ultracentrifugation, apo and holo at the concentration used for the readout. '
          + 'A metal-bridged dimer reports a distance change with no hinge in it.',
        status: 'required_not_run' },
      { control: 'is the metal acting on the dyes',
        question: 'is the signal the reporter rather than the protein',
        method: 'free dye plus metal, donor-only labelled protein, acceptor-only labelled '
          + 'protein, and the control pair above inside the rigid lobe. Metals quench; a '
          + 'quench read as a distance is the whole experiment lost.',
        status: 'required_not_run' },
    ],
    decision_rule: {
      claim: 'binding and motion are coupled',
      all_of: [
        'an independent binding constant exists, from a method that is not this readout',
        `the apparent constant from the FRET titration agrees with it within `
          + `${kdTolerance}-fold`,
        'the donor-disrupting mutant loses BOTH the binding and the FRET shift',
        'the chelator reverses the shift, and re-adding the metal restores it',
        'no unfolding and no aggregation between the two conditions',
        'the control pair inside the rigid lobe does not separate',
      ],
      otherwise: 'any one of these failing leaves you with binding and motion observed '
        + 'separately, which is the result this tool exists to keep apart from coupling. '
        + 'Report it as that.',
      evaluated: false,
      evaluated_note: 'Not evaluated, and cannot be: every clause above is a bench '
        + 'measurement and none of them is in this build.',
    },
    proxy: {
      distance: 'C-beta to C-beta, C-alpha at a glycine. A dye sits at the end of a linker '
        + 'whose length and orientation are not in these coordinates, so the real '
        + 'donor-acceptor distance differs from this one by something this build does not '
        + 'know and does not estimate. `reach` is YOUR allowance for it and it is required '
        + 'for exactly that reason. An accessible-volume dye model would replace this and '
        + 'is not here.',
      efficiency: 'E = 1 / (1 + (r/r0)^6), per sample, reported as the range over the '
        + 'samples of a condition after widening by `reach`. Never a single value: a single '
        + 'value is what a population measurement is not.',
      sensitive_range: `E is reported and compared to three decimal places, and a pair `
        + `whose two conditions both sit outside ${SENSITIVE_RANGE[0]} to `
        + `${SENSITIVE_RANGE[1]} is flagged: outside that band the curve is flat, a wide `
        + 'change in distance moves E in the third decimal place, and "separable" there is '
        + 'arithmetic rather than a readout. The band is read off the function -- E is 0.9 '
        + 'at 0.69 r0 and 0.1 at 1.44 r0 -- and not out of a paper.',
      separability: 'the two conditions are called separable only when their widened E '
        + 'intervals do not touch. Judged on E rather than on r because the readout is E: '
        + 'two distances 15 A apart that both sit far above r0 give the same efficiency to '
        + 'three places, and a pair ranked on distance alone would put that one first.',
      exposure: 'side-chain solvent-accessible area in square angstroms, Shrake & Rupley, '
        + 'read on the state that holds the ion. Absolute rather than relative: a relative '
        + 'exposure needs a maximum area per residue type, and this build has no such table '
        + 'it has read.',
    },
  };

  reply.verdict = verdictForCoupling(reply, holo, apo, control, allSelect);
  reply.not_computed = [
    'NO POPULATIONS. The measurement this plans reports a distance distribution over many '
      + 'molecules under each condition; what is in here is a handful of predicted '
      + 'structures, and the spread between them is the predictor disagreeing with itself. '
      + '`separable` means these widened ranges do not touch, and nothing more.',
    'No free energies, and so no occupancy: not what fraction sits in either state, and not '
      + 'how much the metal shifts that fraction. That shift is what an ion-gated hinge is '
      + 'sold on and there is no energy function in this build to compute it.',
    'No affinity. Whether the metal binds, how tightly, and whether it binds this site '
      + 'rather than somewhere else is not here -- `metal_site` reads the geometry of a '
      + 'shell and a bond-valence sum is not a dissociation constant. The first control '
      + 'listed exists because nothing in this build can answer it.',
    'No label perturbation. A dye is a large hydrophobic molecule on a flexible linker: it '
      + 'can shift the equilibrium it is reporting on, and whether these two sites tolerate '
      + 'one is not computable here. The usual check is a second pair that should read the '
      + 'same motion, which this ranking can suggest and cannot validate.',
    'None of the controls has been run. Every row of `controls` says `required_not_run`, '
      + 'and that is the literal state of each of them: this tool has never been run beside '
      + 'a bench measurement of anything.',
    'This is a CHECKLIST FOR A BENCH SCIENTIST TO REVIEW, not a validated protocol. Nobody '
      + 'has run this experiment on a design from this build, no number in it has been '
      + 'compared with a measurement, and the labelling chemistry, the buffer, the '
      + 'concentrations and the instrument are not in it at all. Hand it over as a proposal '
      + 'and let somebody who runs these for a living tell you what is wrong with it.',
  ];
  return reply;
};

/** The reading, in the order that stops a separable pair being reported alone. */
function verdictForCoupling(reply, holo, apo, control, allSelect) {
  const lines = [];
  if (!reply.shell.spans) {
    lines.push(`The ion is held entirely by one side of ${reply.shell.across}: `
      + `${reply.shell.donors_inside} protein donors inside it and `
      + `${reply.shell.donors_elsewhere} outside. `
      + 'There is no conditional crosslink here to report on, so a dye pair that separated '
      + 'would be reporting a motion the ion does not gate. Fix the site before planning '
      + 'the readout; `metal_site` with `across` is where that is read.');
  }
  if (!allSelect) {
    lines.push('The predictions do not land on the states they were labelled with, so '
      + 'nothing below is reported as separable. That is the first thing to fix, and '
      + '`switch_evidence` is the tool that scores it properly -- the worse state\'s number, '
      + 'against a decoy.');
  }
  const best = reply.pairs.find((pair) => pair.separable === true);
  if (best) {
    lines.push(`${best.pair.join(' and ')} is the best reporter pair here: efficiency `
      + `${JSON.stringify(best.per_condition[reply.conditions.holo].efficiency)} with the `
      + `ion against ${JSON.stringify(best.per_condition[reply.conditions.apo].efficiency)} `
      + `without it, a gap of ${best.efficiency_gap} in E and ${best.distance_gap} A in `
      + 'distance after both ranges were widened by the dye\'s reach. That is a prediction '
      + 'about what a labelled protein would read, not a measurement of one.');
    if (!best.in_sensitive_range) {
      lines.push('It is also outside the range where that efficiency can be read, so the '
        + 'gap is arithmetic rather than a readout -- see its flag. Every pair here may be: '
        + 'read `in_sensitive_range` before carrying any of this into a report.');
    }
  } else if (reply.pairs.length) {
    const closest = reply.pairs[0];
    lines.push(`No pair separates. The closest is ${closest.pair.join(' and ')}, whose two `
      + `conditions still overlap by ${closest.efficiency_overlap} in E `
      + `(${closest.distance_overlap} A). Either the motion is too small for this r0, the `
      + 'dye reach swallows it, or the two conditions are not predicted far enough apart; '
      + 'an r0 nearer the distances these pairs actually sit at is the first thing to try, '
      + 'and it is a different dye pair, not a different number in the same call.');
  } else {
    lines.push('No pair could be measured at all -- read `rejected`. If every residue '
      + 'landed in `no_label_atom_in_a_prediction`, these predictions have no C-beta atoms '
      + 'and the C-beta proxy cannot be applied to them: that is a property of the files, '
      + 'not of the design.');
  }
  if (control && control.separable === true) {
    lines.push(`The control pair ${control.pair.join(' and ')} is inside \`hold_still\` and `
      + 'SEPARATES. A readout that moves inside the lobe that is supposed to be rigid is a '
      + 'readout of something other than the hinge, and until that is understood the pairs '
      + 'above cannot be read as a hinge readout.');
  } else if (!control) {
    lines.push('No control pair could be placed inside `hold_still`: fewer than two usable '
      + 'residues there. The direct-effect-on-the-reporter control is then entirely a bench '
      + 'control, with nothing from this tool behind it.');
  }
  lines.push(`Everything in \`controls\` is \`required_not_run\`, and the decision rule is `
    + `not evaluated. Coupling may be claimed only when all six clauses hold together; what `
    + `exists today is ${reply.states.ion} geometry and a predicted motion, which is binding `
    + `and motion observed separately.`);
  return lines.join(' ');
}

// Kyte-Doolittle hydropathy, the scale a membrane belt is conventionally found
// with. Used here only to locate the bilayer, not to score a design.
const HYDROPATHY = {
  ALA: 1.8, ARG: -4.5, ASN: -3.5, ASP: -3.5, CYS: 2.5, GLN: -3.5, GLU: -3.5,
  GLY: -0.4, HIS: -3.2, ILE: 4.5, LEU: 3.8, LYS: -3.9, MET: 1.9, PHE: 2.8,
  PRO: -1.6, SER: -0.8, THR: -0.7, TRP: -0.9, TYR: -1.3, VAL: 4.2,
};

// A bilayer's hydrophobic core is about 30 angstroms thick and the headgroup
// bands sit either side of it. Searched over a range because a de novo bundle
// is not obliged to match a real one.
const SLAB_RANGE = [24, 40];
const HEADGROUP = 5;

/**
 * Where the lipid bilayer sits, and which residues are in it.
 *
 * Nothing in RFdiffusion or ProteinMPNN knows what a membrane is. For a motor
 * driven by an ion gradient that is not a detail -- the gradient only exists
 * because a bilayer separates two compartments, and a rotor designed as a
 * soluble bundle has no reason to be in one. This does not teach the models
 * about lipid; it does the one thing that makes the rest possible, which is to
 * say in coordinates where the bilayer is, so sequence design can be told
 * which residues are facing lipid and which are facing water.
 *
 * The normal defaults to the assembly's measured symmetry axis, because that
 * is the axis a transmembrane rotor turns on and therefore the direction the
 * bilayer is crossed in.
 *
 * Two ways to land on a slab, and the answer says which was used:
 *   measured  the structure already has side chains, so the hydrophobic belt
 *             is found by sliding a slab along the normal and taking the
 *             position and thickness with the greatest mean hydropathy inside
 *   assumed   the backbone carries no usable sequence -- a de novo design is
 *             poly-glycine until it is threaded -- so the slab is centred on
 *             the structure's own span along the normal. This is a statement
 *             of intent to be designed into, not a measurement
 */
ACTIONS.membrane = (request) => {
  const structure = parse(request);
  // A bilayer is crossed by the whole structure, so when there is no symmetry
  // to measure the normal is the structure's own principal axis -- which also
  // has to work for one chain, the plainest transmembrane case there is.
  const normal = membraneNormal(structure, request.normal || request.axis);
  const residues = [];
  for (const res of structure.residues) {
    if (res.kind === Kind.WATER) continue;
    const ca = alphaCarbon(structure, res);
    if (!ca) continue;
    const chain = structure.chains[res.chainIndex];
    residues.push({
      label: `${chain ? chain.id : '?'}${res.seq}`,
      chain: chain ? chain.id : '?',
      seq: res.seq,
      name: res.name,
      along: along(normal, ca),
      kd: HYDROPATHY[res.name],
    });
  }
  if (residues.length < 8) throw new Fault('too few residues here to find a bilayer in');

  const span = [Math.min(...residues.map((r) => r.along)),
                Math.max(...residues.map((r) => r.along))];
  const informative = residues.filter((r) => r.kd !== undefined);
  // Is there a sequence here to read a belt from? The thing being excluded is
  // an un-threaded backbone, which every protocol here returns as one residue
  // type repeated -- so the test is whether any single name accounts for
  // nearly all of it, not whether the alphabet is wide. A deliberate design
  // can be three residue types and still be a sequence.
  const tally = new Map();
  for (const r of informative) tally.set(r.name, (tally.get(r.name) || 0) + 1);
  const commonest = Math.max(0, ...tally.values());
  const varied = informative.length >= 8
    && tally.size > 1
    && commonest / informative.length < 0.9;

  let slab;
  if (varied) {
    slab = bestBelt(informative, span);
    slab.how = 'measured';
  } else {
    // A bilayer is about thirty angstroms thick whatever the protein's length,
    // so the assumed slab is a bilayer -- capped by the span only when the
    // structure is too short to cross one, which the verdict then says.
    const crossed = span[1] - span[0];
    slab = { centre: (span[0] + span[1]) / 2, inside: null, how: 'assumed',
             thickness: Math.min(30, crossed) };
  }

  const half = slab.thickness / 2;
  const zone = (r) => {
    const d = Math.abs(r.along - slab.centre);
    if (d <= half) return 'core';
    return d <= half + HEADGROUP ? 'headgroup' : 'water';
  };
  const bands = { core: [], headgroup: [], water: [] };
  for (const r of residues) bands[zone(r)].push(r.label);

  const meanOf = (names) => {
    const set = new Set(names);
    const vals = informative.filter((r) => set.has(r.label)).map((r) => r.kd);
    return vals.length ? vals.reduce((a, b) => a + b, 0) / vals.length : null;
  };
  const inside = meanOf(bands.core);
  const outside = meanOf(bands.water);

  return {
    how: slab.how,
    normal: {
      direction: normal.direction.map((v) => round(v, 6)),
      point: normal.point.map((v) => round(v, 3)),
      source: normal.source,
    },
    // Offsets along the normal from `normal.point`, which is what makes the
    // slab a thing another tool can be handed rather than a picture.
    slab: {
      centre: round(slab.centre, 3),
      thickness: round(slab.thickness, 3),
      from: round(slab.centre - half, 3),
      to: round(slab.centre + half, 3),
      headgroup_band: HEADGROUP,
    },
    span: { from: round(span[0], 3), to: round(span[1], 3),
            crossed: round(span[1] - span[0], 3) },
    residues: {
      core: bands.core.length,
      headgroup: bands.headgroup.length,
      water: bands.water.length,
    },
    labels: bands,
    hydropathy: inside === null ? null : {
      inside: round(inside, 2),
      outside: outside === null ? null : round(outside, 2),
    },
    verdict: verdictFor(slab, span, inside, outside),
    note: slab.how === 'assumed'
      ? 'this backbone has no sequence to read a belt from, so the slab is where a '
        + 'bilayer would have to be for this to span one. Pass it to fold_design as '
        + '`membrane` to design a sequence that fits it.'
      : 'measured from the side chains already present. Pass it to fold_design as '
        + '`membrane` to keep a redesign inside the same bilayer.',
  };
};

/**
 * The slab position and thickness with the most hydrophobic interior.
 *
 * Maximising the mean on its own picks the best four residues in the structure
 * and calls that a bilayer -- on a ring whose axle is the only thing with side
 * chains it slid right off the end of the assembly and reported a 21-residue
 * slab. A bilayer is something the protein *crosses*, so a candidate has to
 * hold a real share of it before its mean is worth comparing.
 */
function bestBelt(informative, span) {
  const floor = Math.max(8, Math.round(informative.length * 0.15));
  let best = null;
  for (let thickness = SLAB_RANGE[0]; thickness <= SLAB_RANGE[1]; thickness += 1) {
    const half = thickness / 2;
    for (let centre = span[0]; centre <= span[1]; centre += 0.5) {
      const inside = informative.filter((r) => Math.abs(r.along - centre) <= half);
      if (inside.length < floor) continue;
      const mean = inside.reduce((a, r) => a + r.kd, 0) / inside.length;
      if (!best || mean > best.score) {
        best = { centre, thickness, score: mean, inside: inside.length };
      }
    }
  }
  if (!best) {
    const thickness = Math.min(SLAB_RANGE[1], Math.max(SLAB_RANGE[0], span[1] - span[0]));
    return { centre: (span[0] + span[1]) / 2, thickness, inside: null };
  }
  return best;
}

function verdictFor(slab, span, inside, outside) {
  const crossed = span[1] - span[0];
  if (slab.how === 'assumed') {
    if (crossed < 24) {
      return `this is only ${round(crossed, 1)} angstroms along the normal, which is too `
        + `short to cross a bilayer: a hydrophobic core is about 30. Lengthen it, or `
        + `design it as a soluble assembly.`;
    }
    return `no sequence to measure: a ${round(slab.thickness, 1)} angstrom slab centred on `
      + `this structure's ${round(crossed, 1)} angstrom span along the normal, which is `
      + `where a bilayer would have to sit for this to span one`;
  }
  if (inside === null) return 'no usable side chains';
  if (inside > 1.0 && (outside === null || inside > outside + 1.0)) {
    return `looks transmembrane: mean hydropathy ${round(inside, 2)} inside the slab `
      + `against ${outside === null ? 'nothing' : round(outside, 2)} outside it`;
  }
  return `does not look transmembrane: mean hydropathy inside the slab is only `
    + `${round(inside, 2)}, so there is no hydrophobic belt here. Designing into this `
    + `slab would mean changing the surface, not keeping it.`;
}

/**
 * The direction the bilayer is crossed in.
 *
 * A symmetric assembly is crossed along its symmetry axis, so that wins when
 * it can be measured. Everything else -- a single designed chain most of all --
 * gets the principal axis of its own alpha carbons, computed here rather than
 * borrowed from `ringAxis`, whose no-axle branch needs at least two chains to
 * split and so cannot answer for a monomer at all.
 */
function membraneNormal(structure, given) {
  if (given && given.direction) {
    return {
      direction: unitOf(given.direction),
      point: (given.point || [0, 0, 0]).map(Number),
      source: 'the normal you gave',
    };
  }
  const guess = guessSplit(structure);
  if (guess) {
    try {
      const parts = splitComponents(structure, guess.rotor.chains, guess.axle.chains, null);
      const axis = detectAxis(parts.rotor, parts.axle, null);
      if (axis.measured) {
        return {
          direction: unitOf(axis.direction),
          point: axis.point.map(Number),
          source: "the assembly's measured symmetry axis",
        };
      }
    } catch {
      // Not two molecules: the principal axis below.
    }
  }
  return principalAxis(structure);
}

/** First principal component of the alpha carbons, by power iteration. */
function principalAxis(structure) {
  const points = [];
  for (const res of structure.residues) {
    if (res.kind === Kind.WATER) continue;
    const ca = alphaCarbon(structure, res);
    if (ca) points.push(ca);
  }
  if (points.length < 3) throw new Fault('too few alpha carbons here to find an axis');
  const centre = [0, 1, 2].map((k) => points.reduce((a, p) => a + p[k], 0) / points.length);

  const cov = [0, 0, 0, 0, 0, 0, 0, 0, 0];
  for (const p of points) {
    const d = [p[0] - centre[0], p[1] - centre[1], p[2] - centre[2]];
    for (let i = 0; i < 3; i++) for (let j = 0; j < 3; j++) cov[3 * i + j] += d[i] * d[j];
  }
  let v = [1, 1, 1];
  for (let step = 0; step < 64; step++) {
    const next = [0, 1, 2].map((i) => cov[3 * i] * v[0] + cov[3 * i + 1] * v[1]
      + cov[3 * i + 2] * v[2]);
    const length = Math.hypot(next[0], next[1], next[2]);
    if (length < 1e-12) break;
    v = next.map((c) => c / length);
  }
  return { direction: unitOf(v), point: centre, source: "the structure's own principal axis" };
}

function along(normal, point) {
  const d = unitOf(normal.direction);
  return (point[0] - normal.point[0]) * d[0]
    + (point[1] - normal.point[1]) * d[1]
    + (point[2] - normal.point[2]) * d[2];
}

function alphaCarbon(structure, res) {
  for (let i = res.start; i <= res.end; i++) {
    if (String(structure.atomName[i] || '').trim() === 'CA') {
      return [structure.x[i], structure.y[i], structure.z[i]];
    }
  }
  return null;
}

/**
 * Which line to place about.
 *
 * `ringAxis` is right for the ring it was written for, where the part that
 * stays is a single elongated axle and its long axis *is* the symmetry axis.
 * It is wrong here as a default: once the ring exists, the part that stays is
 * axle plus ten subunits -- a disc -- and the long axis of a disc lies in the
 * disc, ninety degrees from the axis the motor actually turns on. Placing a
 * stator about that line puts it through the rotor.
 *
 * So measure the assembly's own symmetry axis first, by the same `detectAxis`
 * the Motion tab and `assembly_axis` use, and only fall back to a long axis
 * when there is no symmetry to measure. That also means the axis the agent
 * reads out of `assembly_axis` is the axis `place` will use, which is the
 * whole point: those two numbers agreeing is what makes "at forty degrees"
 * mean anything.
 */
function placeAxis(structure, move, stay, given) {
  if (given && given.direction) {
    return {
      direction: unitOf(given.direction),
      point: (given.point || [0, 0, 0]).map(Number),
      source: 'the axis you gave',
    };
  }
  const guess = guessSplit(structure);
  if (guess) {
    try {
      const parts = splitComponents(structure, guess.rotor.chains, guess.axle.chains, null);
      const axis = detectAxis(parts.rotor, parts.axle, null);
      if (axis.measured) {
        return {
          direction: unitOf(axis.direction),
          point: axis.point.map(Number),
          source: "the assembly's measured symmetry axis",
        };
      }
    } catch {
      // Not splittable into two molecules: fall through to the long axis.
    }
  }
  return ringAxis(structure, move, stay, null);
}

function identity() {
  return [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1];
}

function translateBy([dx, dy, dz]) {
  return [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, dx, dy, dz, 1];
}

/** a after b, both column-major 4x4. */
function mul(a, b) {
  const out = new Array(16).fill(0);
  for (let j = 0; j < 4; j++) {
    for (let i = 0; i < 4; i++) {
      let sum = 0;
      for (let k = 0; k < 4; k++) sum += a[4 * k + i] * b[4 * j + k];
      out[4 * j + i] = sum;
    }
  }
  return out;
}

function applyTo(matrix, [x, y, z]) {
  return [
    matrix[0] * x + matrix[4] * y + matrix[8] * z + matrix[12],
    matrix[1] * x + matrix[5] * y + matrix[9] * z + matrix[13],
    matrix[2] * x + matrix[6] * y + matrix[10] * z + matrix[14],
  ];
}

function scaled([x, y, z], k) {
  return [x * k, y * k, z * k];
}

function centroidOf(structure, mask) {
  const atoms = movedAtoms(structure, mask, null);
  if (!atoms.length) throw new Fault('those chains have no heavy atoms');
  let x = 0;
  let y = 0;
  let z = 0;
  for (let i = 0; i < atoms.length; i += 3) { x += atoms[i]; y += atoms[i + 1]; z += atoms[i + 2]; }
  const n = atoms.length / 3;
  return [x / n, y / n, z / n];
}

/** How far a point sits from an axis line, and which way is outward. */
function radiusFrom(axis, point) {
  const d = unitOf(axis.direction);
  const v = [point[0] - axis.point[0], point[1] - axis.point[1], point[2] - axis.point[2]];
  const along = v[0] * d[0] + v[1] * d[1] + v[2] * d[2];
  const out = [v[0] - along * d[0], v[1] - along * d[1], v[2] - along * d[2]];
  const distance = Math.hypot(out[0], out[1], out[2]);
  if (distance < 1e-6) {
    // On the axis: no outward direction of its own, so pick one perpendicular
    // to it and say so by returning a unit vector anyway.
    const seed = Math.abs(d[0]) < 0.9 ? [1, 0, 0] : [0, 1, 0];
    const perp = [
      d[1] * seed[2] - d[2] * seed[1],
      d[2] * seed[0] - d[0] * seed[2],
      d[0] * seed[1] - d[1] * seed[0],
    ];
    return { distance: 0, direction: unitOf(perp) };
  }
  return { distance, direction: scaled(out, 1 / distance) };
}

/**
 * Does the ring actually fit at this symmetry?
 *
 * The number of copies is the design decision, and it is the one a model will
 * get wrong by guessing: too many and neighbouring subunits occupy the same
 * space, which looks like a ring in a picture and is nothing in a force field.
 * Counting the overlaps costs a few milliseconds and turns the choice into a
 * measurement -- so the answer carries the number rather than the caller
 * having to think to ask for it.
 *
 * Neighbours only: in a Cn ring, if copy 0 clears copy 1 it clears all of them.
 */
function ringFit(structure, repeatMask, keepMask, axis, copies, rise) {
  const first = movedAtoms(structure, repeatMask, null);
  const second = movedAtoms(structure, repeatMask,
                            turnAbout(axis.direction, axis.point, 360 / copies, rise));
  const adjacent = overlaps(first, second);
  const axleClashes = keepMask ? overlaps(first, movedAtoms(structure, keepMask, null)) : 0;

  // Judged per atom of the subunit, not as a flat count. A dozen close
  // contacts is an interface on a 400-atom subunit and total interpenetration
  // on a 14-atom one, and a threshold that cannot tell those apart is a
  // threshold that is wrong at one end or the other.
  const atoms = first.length / 3;
  const perAtom = atoms ? adjacent / atoms : 0;
  const bad = perAtom > 0.1;
  return {
    adjacent_clashes: adjacent,
    axle_clashes: axleClashes,
    subunit_atoms: atoms,
    clashes_per_atom: round(perAtom, 3),
    fits: !bad,
    verdict: bad
      ? `C${copies} does not fit: neighbouring copies overlap at ${adjacent} atom pairs `
        + `across ${atoms} atoms. Try fewer copies, or a smaller subunit.`
      : `C${copies} fits: ${adjacent} overlapping atom pairs across ${atoms} atoms.`,
  };
}

const CLASH = 2.5;

function movedAtoms(structure, mask, matrix) {
  const out = [];
  for (let i = 0; i < structure.atomCount; i++) {
    if (!mask[i] || structure.element[i] === 1) continue;   // heavy atoms only
    const x = structure.x[i];
    const y = structure.y[i];
    const z = structure.z[i];
    if (!matrix) { out.push(x, y, z); continue; }
    out.push(matrix[0] * x + matrix[4] * y + matrix[8] * z + matrix[12],
             matrix[1] * x + matrix[5] * y + matrix[9] * z + matrix[13],
             matrix[2] * x + matrix[6] * y + matrix[10] * z + matrix[14]);
  }
  return out;
}

/** Pairs closer than CLASH, over a cell list so a big axle stays cheap. */
function overlaps(a, b) {
  if (!a.length || !b.length) return 0;
  const cells = new Map();
  const key = (x, y, z) => `${Math.floor(x / CLASH)},${Math.floor(y / CLASH)},`
    + `${Math.floor(z / CLASH)}`;
  for (let i = 0; i < b.length; i += 3) {
    const k = key(b[i], b[i + 1], b[i + 2]);
    let bucket = cells.get(k);
    if (!bucket) { bucket = []; cells.set(k, bucket); }
    bucket.push(i);
  }
  let count = 0;
  const limit = CLASH * CLASH;
  for (let i = 0; i < a.length; i += 3) {
    const cx = Math.floor(a[i] / CLASH);
    const cy = Math.floor(a[i + 1] / CLASH);
    const cz = Math.floor(a[i + 2] / CLASH);
    for (let dx = -1; dx <= 1; dx++) {
      for (let dy = -1; dy <= 1; dy++) {
        for (let dz = -1; dz <= 1; dz++) {
          const bucket = cells.get(`${cx + dx},${cy + dy},${cz + dz}`);
          if (!bucket) continue;
          for (const j of bucket) {
            const d = (a[i] - b[j]) ** 2 + (a[i + 1] - b[j + 1]) ** 2
              + (a[i + 2] - b[j + 2]) ** 2;
            if (d < limit) count++;
          }
        }
      }
    }
  }
  return count;
}

/**
 * Which axis to turn the copies about.
 *
 * Given one, use it. Otherwise the axle's own long axis, because that is what
 * a ring goes around -- not the line between the two centres, which is what
 * `detectAxis` reasonably picks for a pair of blobs and which would array the
 * copies in a plane through the axle rather than around it.
 */
function ringAxis(structure, repeat, keep, given) {
  if (given && given.direction) {
    return {
      direction: unitOf(given.direction),
      point: (given.point || [0, 0, 0]).map(Number),
      source: 'the axis you gave',
    };
  }
  if (!keep.length) {
    // Nothing to go around: the subunit's own long axis, which makes a ring of
    // copies standing side by side. Measured on the subunit alone -- naming the
    // same chains as both halves of a pair is what used to refuse this with
    // "chain A is in both the rotor and the axle", which is the exact call a
    // lone subunit has to make.
    const part = singleComponent(structure, repeat, null, 'subunit');
    const found = inertiaAxis(part);
    return { ...found, source: "the subunit's own long axis" };
  }
  const parts = splitComponents(structure, keep, repeat, null);
  // `axisForMode('rotor', …)` is the long axis of whichever component is given
  // first, and here that is deliberately the axle.
  const found = axisForMode('rotor', parts.rotor, parts.axle);
  return { ...found, source: "the axle's long axis" };
}

function maskOfChains(structure, ids) {
  const wanted = new Set(ids);
  const mask = new Uint8Array(structure.atomCount);
  for (const res of structure.residues) {
    if (res.kind === Kind.WATER) continue;
    const chain = structure.chains[res.chainIndex];
    if (!chain || !wanted.has(chain.id)) continue;
    for (let i = res.start; i <= res.end; i++) mask[i] = 1;
  }
  return mask;
}

function unitOf(v) {
  const length = Math.hypot(v[0], v[1], v[2]) || 1;
  return [v[0] / length, v[1] / length, v[2] / length];
}

/**
 * Rotation by `degrees` about the line (point, direction), then `rise` along
 * it, as the column-major 4x4 the PDB writer applies.
 */
function turnAbout(direction, point, degrees, rise) {
  const [x, y, z] = unitOf(direction);
  const a = (degrees * Math.PI) / 180;
  const c = Math.cos(a);
  const s = Math.sin(a);
  const t = 1 - c;
  // Column-major, matching applyMatrix in io/write.js.
  const r = [
    t * x * x + c, t * x * y + s * z, t * x * z - s * y,
    t * x * y - s * z, t * y * y + c, t * y * z + s * x,
    t * x * z + s * y, t * y * z - s * x, t * z * z + c,
  ];
  const [px, py, pz] = point;
  // Turn about the point rather than the origin: move there, rotate, move back.
  const tx = px - (r[0] * px + r[3] * py + r[6] * pz) + x * rise;
  const ty = py - (r[1] * px + r[4] * py + r[7] * pz) + y * rise;
  const tz = pz - (r[2] * px + r[5] * py + r[8] * pz) + z * rise;
  return [r[0], r[1], r[2], 0, r[3], r[4], r[5], 0, r[6], r[7], r[8], 0, tx, ty, tz, 1];
}

/**
 * The rotor and the axle as one PDB file, ready for `POST /api/landscape`.
 *
 * A scan wants the two components and not the other two hundred chains of a
 * flagellar motor, and the trimming is a scene operation -- which is here.
 */
ACTIONS.components = (request) => {
  const structure = parse(request);
  const rotor = new Set(asked(request.rotor) || []);
  const axle = new Set(asked(request.axle) || []);
  if (!rotor.size || !axle.size) throw new Fault('name the rotor chains and the axle chains');
  const overlap = [...rotor].filter((id) => axle.has(id));
  if (overlap.length) throw new Fault(`chain ${overlap.join(', ')} is in both parts`);

  const mask = new Uint8Array(structure.atomCount);
  const counted = { rotor: 0, axle: 0 };
  for (const res of structure.residues) {
    if (res.kind === Kind.WATER) continue;
    const chain = structure.chains[res.chainIndex];
    if (!chain) continue;
    const which = rotor.has(chain.id) ? 'rotor' : axle.has(chain.id) ? 'axle' : null;
    if (!which) continue;
    for (let i = res.start; i <= res.end; i++) { mask[i] = 1; counted[which]++; }
  }

  // Counted per part, not in total. A scan with an empty axle is accepted by
  // every check that only asks "are there atoms", runs for minutes, and then
  // fails in the child process -- so the part that is missing is named here,
  // where it costs nothing.
  const present = new Set(structure.chains.map((chain) => chain.id));
  for (const which of ['rotor', 'axle']) {
    if (counted[which]) continue;
    const asked_ = [...(which === 'rotor' ? rotor : axle)];
    throw new Fault(`the ${which} has no atoms: this structure has no chain `
      + `${asked_.filter((id) => !present.has(id)).join(', ') || asked_.join(', ')}. `
      + `It has ${[...present].join(', ')}.`);
  }

  return {
    pdb: writePDB([{ structure, mask, chainMatrices: null }],
                  { title: `proteinCAD scan input: ${structure.name}` }),
    atoms: counted.rotor + counted.axle,
    rotor_atoms: counted.rotor,
    axle_atoms: counted.axle,
  };
};

/* --------------------------------------------------- measuring one component */

/**
 * The symmetry axis of one part, measured on its own.
 *
 * `assembly` answers "which half turns against which", and needs two halves to
 * do it. A ring on its own is a different and equally real question -- what is
 * the axis of this C4 oligomer, is it really C4, how far out does each subunit
 * sit -- and there was no way to ask it: naming the ring as the rotor left the
 * guess to fill in an axle out of the same chains, which refused with "chain B
 * is in both the rotor and the axle". That refusal is what a lone ring got
 * instead of a measurement.
 */
ACTIONS.symmetry = (request) => {
  const structure = parse(request);
  const present = structure.chains.map((chain) => chain.id);
  const chains = asked(request.chains) || present;
  const missing = chains.filter((id) => !present.includes(id));
  if (missing.length) {
    throw new Fault(`this structure has no chain ${missing.join(', ')}. `
      + `It has ${present.join(', ')}.`);
  }

  let part;
  try {
    part = singleComponent(structure, chains, null, 'part');
  } catch (error) {
    throw new Fault(error.message);
  }

  const measured = componentAxis(part);
  const axis = measured
    ? { direction: measured.direction, point: measured.point,
        source: `the ${chains.length} chains' own symmetry` }
    : { ...inertiaAxis(part), source: 'the long axis (no symmetry to measure)' };

  // Per chain, where it sits in the frame the ring is described in. The angles
  // are measured from the first chain, so "B is 90 degrees round from A" is
  // readable without anybody choosing a zero.
  const frame = cylinderFrame(axis, centroidOf(structure, maskOfChains(structure, [chains[0]])));
  const perChain = chains.map((id) => {
    const centre = centroidOf(structure, maskOfChains(structure, [id]));
    const where = cylindrical(frame, centre);
    return {
      chain: id,
      radius: round(where.radius, 3),
      angle: round(where.angle, 2),
      height: round(where.height, 3),
    };
  });

  const spread = measured ? round(measured.spread, 3) : null;
  const fold = measured ? measured.fold : (chains.length === 1 ? 1 : 0);
  const steps = perChain.map((c) => c.angle).sort((a, b) => a - b);
  const gaps = steps.slice(1).map((angle, i) => round(angle - steps[i], 2));

  return {
    chains,
    atoms: part.count,
    fold,
    measured: Boolean(measured),
    // What the fold would have to be for the chains to be evenly spaced, which
    // is a different statement from the superposition-derived one above and
    // disagrees with it exactly when the ring is not actually symmetric.
    even_spacing: chains.length > 1 ? round(360 / chains.length, 3) : null,
    angles_between_chains: gaps,
    axis_spread: spread,
    per_chain: perChain,
    radius: {
      min: round(Math.min(...perChain.map((c) => c.radius)), 3),
      max: round(Math.max(...perChain.map((c) => c.radius)), 3),
    },
    axis: {
      direction: axis.direction.map((v) => round(v, 6)),
      point: axis.point.map((v) => round(v, 3)),
      source: axis.source,
    },
    verdict: measured
      ? `C${fold} about a measured axis, the subunit axes agreeing to ${spread} degrees`
      : 'no rotational symmetry could be measured here, so the axis is the long '
        + 'axis of these chains and any angle about it is a choice, not a measurement',
    note: 'measured on these chains alone. For the pore down this axis use `pore_profile`, '
      + 'and for where each residue sits in this frame use `residue_geometry`.',
  };
};

/**
 * Is there a hole down the axis, and how wide is it?
 *
 * A rotary motor needs a shaft through a ring, so the first thing to know about
 * a candidate ring is whether it has a channel at all and whether the shaft
 * would fit. Measured in slabs along the axis: in each, the closest any atom
 * comes to the axis, less its van der Waals radius, is the clear radius there.
 * The narrowest slab is the constriction, and it is the number that decides
 * whether a part goes through.
 */
ACTIONS.pore = (request) => {
  const structure = parse(request);
  const present = structure.chains.map((chain) => chain.id);
  const chains = asked(request.chains) || present;
  const missing = chains.filter((id) => !present.includes(id));
  if (missing.length) {
    throw new Fault(`this structure has no chain ${missing.join(', ')}. `
      + `It has ${present.join(', ')}.`);
  }
  const slab = number(request.slab, 2);
  if (!(slab >= 0.5 && slab <= 20)) throw new Fault('`slab` is the slice thickness in angstroms, 0.5 to 20');

  let part;
  try {
    part = singleComponent(structure, chains, null, 'part');
  } catch (error) {
    throw new Fault(error.message);
  }
  const axis = request.axis && request.axis.direction
    ? { direction: unitOf(request.axis.direction),
        point: (request.axis.point || [0, 0, 0]).map(Number),
        source: 'the axis you gave' }
    : (() => {
        const measured = componentAxis(part);
        return measured
          ? { direction: measured.direction, point: measured.point, source: "the ring's own symmetry" }
          : { ...inertiaAxis(part), source: 'the long axis (no symmetry to measure)' };
      })();

  const d = unitOf(axis.direction);
  const slices = new Map();
  let lowest = Infinity;
  let highest = -Infinity;
  for (let i = 0; i < part.count; i++) {
    const v = [part.x[i] - axis.point[0], part.y[i] - axis.point[1], part.z[i] - axis.point[2]];
    const height = v[0] * d[0] + v[1] * d[1] + v[2] * d[2];
    const out = [v[0] - height * d[0], v[1] - height * d[1], v[2] - height * d[2]];
    const clear = Math.hypot(out[0], out[1], out[2]) - part.radii[i];
    const key = Math.floor(height / slab);
    const found = slices.get(key);
    if (found === undefined || clear < found) slices.set(key, clear);
    if (height < lowest) lowest = height;
    if (height > highest) highest = height;
  }

  const profile = [...slices.entries()]
    .sort((a, b) => a[0] - b[0])
    .map(([key, clear]) => ({
      height: round((key + 0.5) * slab, 2),
      clear_radius: round(Math.max(clear, 0), 3),
    }));
  if (!profile.length) throw new Fault('those chains have no atoms to measure');

  const narrowest = profile.reduce((a, b) => (b.clear_radius < a.clear_radius ? b : a));
  const widest = profile.reduce((a, b) => (b.clear_radius > a.clear_radius ? b : a));
  // A channel only counts if it runs the whole way through: a bowl is open at
  // one end and wide in the middle, and reporting its widest slab as a pore is
  // how a closed ring passes for an open one.
  const open = narrowest.clear_radius;

  return {
    chains,
    slab,
    span: { from: round(lowest, 2), to: round(highest, 2), height: round(highest - lowest, 2) },
    profile,
    narrowest,
    widest,
    open_radius: round(open, 3),
    open_diameter: round(open * 2, 3),
    // Enough for a shaft, in the only terms that matter: a de novo helical
    // bundle axle is about 10 angstroms across for a 4-helix one.
    fits_a_shaft_of_diameter: round(open * 2, 3),
    axis: {
      direction: d.map((v) => round(v, 6)),
      point: axis.point.map((v) => round(v, 3)),
      source: axis.source,
    },
    verdict: open <= 0
      ? 'there is no channel: at the narrowest slab the atoms reach the axis, so this '
        + 'is a closed barrel or a solid bundle, not a ring a shaft could pass through'
      : `a channel ${round(open * 2, 2)} angstroms across at its narrowest, `
        + `${round(narrowest.height, 1)} along the axis`,
    note: 'clear radius is the closest atom surface to the axis in each slab, so it is '
      + 'what a shaft would have to clear. Side chains are included when the file has '
      + 'them -- a bare backbone will read several angstroms wider than the threaded '
      + 'design ever will.',
  };
};

/**
 * Where every residue sits, in the frame a motor is described in.
 *
 * `measure_structure` gives one centre of mass and one radius of gyration for
 * the whole thing, and `inspect_site` gives labels. Neither answers "which
 * residues line the pore" or "how far out is this helix" -- which, for a part
 * that turns about an axis, is most of what there is to know. Cylindrical
 * coordinates about the axis, per residue, is that answer.
 */
ACTIONS.geometry = (request) => {
  const structure = parse(request);
  const present = structure.chains.map((chain) => chain.id);
  const chains = asked(request.chains) || present;
  const missing = chains.filter((id) => !present.includes(id));
  if (missing.length) {
    throw new Fault(`this structure has no chain ${missing.join(', ')}. `
      + `It has ${present.join(', ')}.`);
  }
  const wanted = request.site === undefined || request.site === null || request.site === ''
    ? null : new Set(labelsFor(structure, siteResidues(structure, request.site)));

  // The frame is measured on the whole assembly unless told otherwise, and
  // `chains` only picks which residues come back. Measuring it on the selection
  // instead would answer a different question than the one being asked: the
  // radius of a residue in a C4 ring means its distance from the ring's axis,
  // and narrowing to one subunit first would measure it against that subunit's
  // own long axis -- a number that looks the same and means nothing.
  const frameChains = asked(request.axis_chains) || present;
  const unknown = frameChains.filter((id) => !present.includes(id));
  if (unknown.length) {
    throw new Fault(`this structure has no chain ${unknown.join(', ')}. `
      + `It has ${present.join(', ')}.`);
  }
  let part;
  try {
    part = singleComponent(structure, frameChains, null, 'part');
  } catch (error) {
    throw new Fault(error.message);
  }
  const axis = request.axis && request.axis.direction
    ? { direction: unitOf(request.axis.direction),
        point: (request.axis.point || [0, 0, 0]).map(Number),
        source: 'the axis you gave' }
    : (() => {
        const measured = componentAxis(part);
        return measured
          ? { direction: measured.direction, point: measured.point,
              source: `the symmetry of ${frameChains.join('')}` }
          : { ...inertiaAxis(part),
              source: `the long axis of ${frameChains.join('')} (no symmetry to measure)` };
      })();
  const frame = cylinderFrame(axis,
    centroidOf(structure, maskOfChains(structure, [frameChains[0]])));

  const keep = new Set(chains);
  const rows = [];
  for (const res of structure.residues) {
    if (res.kind === Kind.WATER) continue;
    const chain = structure.chains[res.chainIndex];
    if (!chain || !keep.has(chain.id)) continue;
    const label = `${chain.id}${res.seq}`;
    if (wanted && !wanted.has(label)) continue;
    const point = alphaCarbon(structure, res);
    if (!point) continue;
    const where = cylindrical(frame, point);
    rows.push({
      residue: label,
      chain: chain.id,
      seq: res.seq,
      name: res.name,
      xyz: point.map((v) => round(v, 3)),
      radius: round(where.radius, 3),
      angle: round(where.angle, 2),
      height: round(where.height, 3),
    });
  }
  if (!rows.length) throw new Fault('nothing to measure: no alpha carbons in those chains');

  // A 300,000-atom assembly would otherwise return a megabyte of JSON into a
  // context window. The summary is always exact; the rows are what gets cut.
  const limit = Math.max(1, Math.min(Math.round(number(request.limit, 400)), 2000));
  const radii = rows.map((r) => r.radius);
  const heights = rows.map((r) => r.height);
  return {
    chains,
    residues: rows.length,
    truncated: rows.length > limit,
    per_residue: rows.slice(0, limit),
    radius: {
      min: round(Math.min(...radii), 3),
      max: round(Math.max(...radii), 3),
      mean: round(radii.reduce((a, b) => a + b, 0) / radii.length, 3),
    },
    height: {
      min: round(Math.min(...heights), 3),
      max: round(Math.max(...heights), 3),
    },
    axis: {
      direction: axis.direction.map((v) => round(v, 6)),
      point: axis.point.map((v) => round(v, 3)),
      source: axis.source,
    },
    axis_from: frameChains,
    note: 'radius is the distance of the alpha carbon from the axis, height is along it, '
      + `and angle is measured round it from chain ${frameChains[0]}'s centre of mass. `
      + 'Lowest radius is the pore lining; use `pore_profile` for the clearance itself.',
  };
};

/**
 * What two sets of chains actually do to each other, as numbers.
 *
 * The selection language can say "chain A and within 4.5 of chain B", and when
 * nothing is within 4.5 it says so -- which reads as a broken query rather than
 * as the finding it is. A backbone-only design has no side chains, so its
 * subunits genuinely do not touch at 4.5 angstroms, and the thing worth knowing
 * is the closest they come. That is a measurement, not a selection, and this is
 * it: the distance, counted contacts at several cutoffs, and which residues.
 */
ACTIONS.interface = (request) => {
  const structure = parse(request);
  if (request.between === undefined || request.between === null || request.between === ''
    || request.and === undefined || request.and === null || request.and === '') {
    throw new Fault('name both sides: `between` and `and`');
  }
  // Either side may be chains, a selection expression or residue labels. A
  // latch caged against the core of a single-chain bundle is an interface
  // inside one chain, and until a side could be written as a selection there
  // was no way to measure it at all.
  const leftPart = partOf(structure, request.between, 'between');
  const rightPart = partOf(structure, request.and, 'and');
  const left = leftPart.chains;
  const right = rightPart.chains;
  const shared = leftPart.residues.filter((index) => rightPart.residues.includes(index));
  if (shared.length) {
    throw new Fault(`${shared.length} residue${shared.length > 1 ? 's are' : ' is'} on both `
      + `sides (${shared.slice(0, 4).map((index) => {
        const res = structure.residues[index];
        const chain = structure.chains[res.chainIndex];
        return `${chain ? chain.id : '?'}${res.seq}`;
      }).join(', ')}${shared.length > 4 ? ', …' : ''}). An interface is between two parts `
      + 'that do not overlap.');
  }
  const cutoff = number(request.cutoff, 4.5);
  if (!(cutoff > 0 && cutoff <= 20)) throw new Fault('`cutoff` is in angstroms, up to 20');

  const sideAtoms = (part) => {
    const out = [];
    const keep = new Set(part.residues);
    part.residues.forEach(() => {});
    for (let index = 0; index < structure.residues.length; index++) {
      const res = structure.residues[index];
      if (res.kind === Kind.WATER || !keep.has(index)) continue;
      const chain = structure.chains[res.chainIndex];
      for (let i = res.start; i <= res.end; i++) {
        if (structure.element[i] === 1) continue;
        out.push({ x: structure.x[i], y: structure.y[i], z: structure.z[i],
                   residue: index,
                   chain: res.chainIndex,
                   label: `${chain ? chain.id : '?'}${res.seq}` });
      }
    }
    return out;
  };
  const a = sideAtoms(leftPart);
  const b = sideAtoms(rightPart);

  // Two sides cut out of one chain are joined by a peptide bond, and that bond
  // is 1.3 angstroms of "closest approach" that has nothing to do with how the
  // two parts pack. A latch measured against the core it is tethered to would
  // otherwise report its own backbone as the tightest contact it makes. So
  // residues within `skip_adjacent` of each other in the same chain are not
  // counted as an interface -- they are the same chain continuing.
  const skip = number(request.skip_adjacent, 1);
  if (!(skip >= 0 && skip <= 10)) {
    throw new Fault('`skip_adjacent` is how many residues either side of the cut to ignore, '
      + '0 to 10');
  }
  let skipped = 0;
  const joined = (one, other) => one.chain === other.chain
    && Math.abs(one.residue - other.residue) <= skip;
  if (!a.length || !b.length) throw new Fault('one of those sides has no heavy atoms');

  // A cell list over the smaller side, so a ring against a 200-chain motor is
  // still a few milliseconds.
  const cell = Math.max(cutoff, 4);
  const cells = new Map();
  for (const atom of b) {
    const k = `${Math.floor(atom.x / cell)},${Math.floor(atom.y / cell)},${Math.floor(atom.z / cell)}`;
    let bucket = cells.get(k);
    if (!bucket) { bucket = []; cells.set(k, bucket); }
    bucket.push(atom);
  }

  const bands = [4.0, cutoff, 6.0, 8.0].filter((v, i, all) => all.indexOf(v) === i)
    .sort((x, y) => x - y);
  const counts = new Map(bands.map((band) => [band, 0]));
  const touching = { left: new Set(), right: new Set() };
  let closest = Infinity;
  let closestPair = null;
  const reach = Math.max(...bands);

  for (const atom of a) {
    const cx = Math.floor(atom.x / cell);
    const cy = Math.floor(atom.y / cell);
    const cz = Math.floor(atom.z / cell);
    const span = Math.ceil(reach / cell);
    for (let dx = -span; dx <= span; dx++) {
      for (let dy = -span; dy <= span; dy++) {
        for (let dz = -span; dz <= span; dz++) {
          const bucket = cells.get(`${cx + dx},${cy + dy},${cz + dz}`);
          if (!bucket) continue;
          for (const other of bucket) {
            if (joined(atom, other)) { skipped++; continue; }
            const distance = Math.hypot(atom.x - other.x, atom.y - other.y, atom.z - other.z);
            if (distance < closest) {
              closest = distance;
              closestPair = [atom.label, other.label];
            }
            for (const band of bands) {
              if (distance <= band) counts.set(band, counts.get(band) + 1);
            }
            if (distance <= cutoff) {
              touching.left.add(atom.label);
              touching.right.add(other.label);
            }
          }
        }
      }
    }
  }

  const residues = { left: [...touching.left].sort(), right: [...touching.right].sort() };
  return {
    between: leftPart.label,
    and: rightPart.label,
    read_as: { between: leftPart.how, and: rightPart.how },
    residues_each_side: { between: leftPart.residues.length, and: rightPart.residues.length },
    // Only ever non-zero when the two sides come out of one chain, which is
    // exactly when it matters. Reported rather than silently applied.
    same_chain: leftPart.chains.some((id) => rightPart.chains.includes(id)),
    skipped_adjacent: skipped,
    skip_adjacent: skip,
    cutoff,
    // null when the two parts are further apart than the search went, which is
    // itself the answer: there is no interface here to put a number on.
    closest_approach: Number.isFinite(closest) ? round(closest, 3) : null,
    closest_pair: closestPair,
    searched_within: reach,
    contacts: Object.fromEntries(bands.map((band) => [`within_${band}`, counts.get(band)])),
    // Keyed `between` and `and`, not by chain name. It used to be the latter,
    // which read nicely for two chains and silently lost half the answer the
    // moment both sides came out of one: the two keys collided and the second
    // overwrote the first. A latch against its own core is exactly that case.
    contacting_residues: {
      count: residues.left.length + residues.right.length,
      between: residues.left.slice(0, 200),
      and: residues.right.slice(0, 200),
    },
    verdict: interfaceVerdict(closest, counts.get(cutoff), counts.get(reach), cutoff,
                              residues.left.length + residues.right.length, reach),
    note: 'heavy atoms only. A design that has not been sequenced is all glycine, so its '
      + 'interfaces read several angstroms looser than the threaded structure will.',
  };
};

/**
 * What the numbers mean, graded on contact area as well as distance.
 *
 * A bare backbone is a special case worth stating rather than hiding: its
 * subunits really are several angstroms apart because the side chains that
 * would fill the gap have not been chosen yet, so "no contact at 4.5" is a fact
 * about the stage, not a verdict on the design. But that excuse only stretches
 * so far -- two parts whose closest atoms are eight angstroms apart with a
 * single pair between them are not an interface waiting to be threaded, they
 * are two parts that miss each other, and calling both the same thing is how a
 * ring that touches nothing passes for one that does.
 */
function interfaceVerdict(closest, atCutoff, nearby, cutoff, residues, reach) {
  if (!Number.isFinite(closest)) {
    // Nothing at all inside the search radius, so there is no distance to
    // report -- saying how far apart they are would mean measuring the whole
    // cross product of two parts to answer a question already answered.
    return `these do not touch: nothing on one side comes within ${reach} angstroms of `
      + 'the other, which is further than any contact or side chain could bridge';
  }
  if (closest > 10 || !nearby) {
    return `these do not touch: the closest atoms are ${round(closest, 2)} angstroms apart, `
      + 'which is further than any contact or side chain could bridge';
  }
  if (atCutoff) {
    return `an interface: ${atCutoff} atom pairs within ${cutoff} angstroms, across `
      + `${residues} residues`;
  }
  if (closest <= 6 && nearby >= 20) {
    return `no contact at ${cutoff} angstroms, but the closest atoms are ${round(closest, 2)} `
      + `apart with ${nearby} pairs within ${reach} -- for a backbone with no side chains `
      + 'that is a packed interface, and threading it will close the gap';
  }
  return `barely in contact: the closest atoms are ${round(closest, 2)} angstroms apart and `
    + `only ${nearby} pair${nearby === 1 ? '' : 's'} fall within ${reach}. Side chains could `
    + 'reach across a gap this size in places, but there is not enough buried here to design '
    + 'an interface into';
}

/**
 * Several files into one, each placed where you say.
 *
 * Everything else here moves chains inside a file that already holds them:
 * `place` arranges what is there and `ring` repeats one subunit. Neither can
 * put an axle designed in one run through a ring designed in another, which for
 * a machine built component by component is the step that assembles it. Each
 * part keeps its own coordinates, its own sequence and its own atoms -- this
 * writes them into one frame, applying the transform given for each, and
 * renames chains only where two parts would collide.
 */
ACTIONS.merge = (request) => {
  const parts = Array.isArray(request.parts) ? request.parts : [];
  if (parts.length < 2) throw new Fault('`parts` needs at least two structures to merge');
  if (parts.length > 20) throw new Fault('`parts` takes at most 20 structures at once');

  const entries = [];
  const describe = [];
  for (const [index, given] of parts.entries()) {
    const where = `part ${index + 1}`;
    const structure = parse({ structure: given.structure });
    const present = structure.chains.map((chain) => chain.id);
    const chains = asked(given.chains) || present;
    const missing = chains.filter((id) => !present.includes(id));
    if (missing.length) {
      throw new Fault(`${where} (${structure.name}) has no chain ${missing.join(', ')}. `
        + `It has ${present.join(', ')}.`);
    }

    // The one chain this part is written as. Without it a part keeps its own
    // chains, renamed only where two would collide, and two lobes designed apart
    // come out as two chains -- which RFdiffusion cannot diffuse a linker between.
    const asChain = given.as_chain === undefined || given.as_chain === null
      || String(given.as_chain).trim() === '' ? '' : String(given.as_chain).trim();
    if (asChain && !/^[A-Za-z]$/.test(asChain)) {
      throw new Fault(`${where}: \`as_chain\` is a single letter, like A. It is the chain `
        + 'column of the file, and a contig names its chain with one letter.');
    }

    // Where the part's numbering starts. Not in the tool's schema: it is for the
    // callers that know what the room between two parts is for. `link_lobes` makes
    // it the linker, so the numbers a design comes back under are the numbers it
    // was sent under.
    const startAt = given.start_at === undefined || given.start_at === null
      ? null : Math.round(number(given.start_at, NaN));
    if (startAt !== null && (!asChain || !(startAt >= 1))) {
      throw new Fault(`${where}: \`start_at\` is a residue number of 1 or more, and only for a `
        + 'part written as one chain with `as_chain`');
    }

    const copies = Math.round(number(given.copies, 1));
    if (!(copies >= 1 && copies <= 60)) throw new Fault(`${where}: \`copies\` is 1 to 60`);
    const { turn, rise, copyRise, vector, axis } = placementOf(given, where);

    // Copy k is turned a further 360/copies round the axis and lifted a further
    // `copy_rise` along it, which is the same arrangement `ring` makes -- so one
    // part of a merge can be a ring without assembling it in a separate step.
    const mask = maskOfChains(structure, chains);
    const firstEntry = entries.length;
    for (let copy = 0; copy < copies; copy++) {
      let matrix = turnAbout(axis.direction, axis.point,
                             turn + (360 * copy) / copies, rise + copyRise * copy);
      if (vector) matrix = mul(translateBy(vector), matrix);
      entries.push({ structure, mask, matrix, chainId: asChain || undefined });
    }
    describe.push({
      name: structure.name,
      chains,
      copies,
      as_chain: asChain || undefined,
      start_at: startAt === null ? undefined : startAt,
      firstEntry,
      applied: { turn: turn || null, rise: rise || null, copy_rise: copyRise || null,
                 shift: vector ? vector.map((v) => round(v, 3)) : null },
    });
  }

  const joined = joinParts(entries, describe);
  const maps = chainIdsFor(entries);

  // Whether the parts actually fit where they were put. A merge that
  // interpenetrates is not an assembly, and the count is what says so -- the
  // same judgement `place` and `ring` already return rather than leave to be
  // asked for. Each entry against everything written before it, so the cost is
  // linear in parts rather than quadratic.
  let clashes = 0;
  let placedAtoms = 0;
  const laid = [];
  for (const entry of entries) {
    const atoms = movedAtoms(entry.structure, entry.mask, entry.matrix);
    if (laid.length) clashes += overlaps(atoms, laid);
    // Appended one at a time rather than spread: a 300,000-atom assembly is
    // 900,000 numbers, and `push(...atoms)` passes every one as an argument,
    // which overflows the call stack long before it runs out of memory.
    for (const value of atoms) laid.push(value);
    placedAtoms += atoms.length / 3;
  }
  const perAtom = placedAtoms ? clashes / placedAtoms : 0;
  const bad = perAtom > 0.1;

  return {
    pdb: writePDB(entries, {
      title: `proteinCAD merge: ${describe.map((d) => d.name).join(' + ')}`,
    }),
    // Which chain ids each part ended up with -- every later call names them,
    // and a part written in several copies owns the ids of all of them.
    parts: describe.map(({ firstEntry, ...part }) => ({
      ...part,
      became: [...new Set(maps.slice(firstEntry, firstEntry + part.copies)
        .flatMap((map) => [...map.values()]))],
    })),
    ...joined.reply,
    atoms: placedAtoms,
    fit: {
      clashes,
      placed_atoms: placedAtoms,
      clashes_per_atom: round(perAtom, 3),
      fits: !bad,
      verdict: bad
        ? `these parts overlap at ${clashes} atom pairs across ${placedAtoms} atoms. `
          + 'Move one further out, turn it, or raise it along the axis.'
        : `merged clear: ${clashes} overlapping atom pairs across ${placedAtoms} atoms.`,
    },
    note: 'merged as given -- nothing was docked and no interface was designed. '
      + 'Check it with `measure_interface` and `pore_profile`, and give it a sequence '
      + 'with fold_design, before believing it.' + joined.note,
  };
};

/**
 * How a part is put where it goes: a turn and a rise about an axis (z through
 * the origin unless one is given), and then an explicit shift. One reading of
 * those words for `merge` and `link_lobes`, so a lobe is placed the same way
 * whichever of them it is given to.
 */
function placementOf(given, where) {
  const vector = Array.isArray(given.shift) && given.shift.length === 3
    ? given.shift.map((v) => number(v, 0)) : null;
  if (given.shift !== undefined && given.shift !== null && !vector) {
    throw new Fault(`${where}: \`shift\` is a translation in angstroms: [x, y, z]`);
  }
  return {
    turn: number(given.turn, 0),
    rise: number(given.rise, 0),
    copyRise: number(given.copy_rise, 0),
    vector,
    axis: given.axis && given.axis.direction
      ? { direction: unitOf(given.axis.direction), point: (given.axis.point || [0, 0, 0]).map(Number) }
      : { direction: [0, 0, 1], point: [0, 0, 0] },
  };
}

/**
 * Parts that become one chain, numbered so the chain makes sense.
 *
 * Each stretch is shifted, not renumbered from nothing, so a stretch keeps the
 * gaps its own file had (an unmodelled loop stays a gap, and a contig written
 * across it still has to be split there). The first stretch starts at 1 and
 * each next one at the hundred after the room a linker needs, so `A1-74` is
 * followed by `A101-`: the numbers stay unique within the chain, and there is a
 * gap between the parts to build into.
 *
 * Parts that share a chain have to be next to each other in `parts`: a chain is
 * written in one stretch of the file, and writing one chain on both sides of
 * another would be a file most tools read as two.
 */
function joinParts(entries, describe) {
  const made = new Map();
  const taken = new Map();
  let before = '';
  for (const [index, part] of describe.entries()) {
    const id = part.as_chain || '';
    if (!id) { before = ''; continue; }
    let chain = made.get(id);
    if (chain && before !== id) {
      throw new Fault(`parts ${chain.parts[0]} and ${index + 1} both become chain ${id}, `
        + 'but another part is between them. Put them next to each other in `parts`: a '
        + 'chain is written in one stretch of the file.');
    }
    if (!chain) {
      chain = { next: 1, last: 0, ranges: [], residues: 0, parts: [] };
      made.set(id, chain);
    }
    if (part.start_at !== undefined && part.start_at <= chain.last) {
      throw new Fault(`part ${index + 1} is asked to start at residue ${part.start_at} of chain ${id}, `
        + `which an earlier part of that chain already reaches (${chain.last}). A chain's parts `
        + 'are numbered upwards, one after the other.');
    }
    before = id;
    // A start the caller named outright is a room it chose, and the one number a
    // contig across it can be written with: the linker has to be exactly that
    // long for the parts to come back under the numbers they went out under.
    if (part.start_at !== undefined && chain.last && chain.room === undefined) {
      chain.room = part.start_at - chain.last - 1;
    }
    chain.parts.push(index + 1);
    part.numbered = [];

    for (let at = part.firstEntry; at < part.firstEntry + part.copies; at++) {
      const entry = entries[at];
      entry.renumber = new Map();
      for (const source of entry.structure.chains) {
        if (!part.chains.includes(source.id)) continue;
        const here = entry.structure.residues
          .filter((res) => res.chainIndex === source.index && res.kind !== Kind.WATER);
        if (!here.length) continue;
        // What a contig names is the polymer; a ligand or an ion in the same chain
        // moves with it but neither starts the numbering nor sets the room.
        const polymer = here.filter((res) => res.kind === Kind.PROTEIN || res.kind === Kind.NUCLEIC);
        const basis = polymer.length ? polymer : here;
        let first = Infinity;
        for (const res of basis) if (res.seq < first) first = res.seq;
        const offset = (part.start_at !== undefined ? part.start_at : chain.next) - first;
        entry.renumber.set(source.index, offset);

        for (const res of here) {
          const number = res.seq + offset;
          const key = `${id}|${number}|${res.insCode}`;
          if (number > 9999) {
            throw new Fault(`part ${index + 1} would reach residue ${number} of chain ${id}, `
              + 'and a PDB file has four columns for it. Merge fewer or shorter parts into one chain.');
          }
          if (taken.has(key)) {
            const held = taken.get(key);
            throw new Fault(`part ${index + 1} would number ${res.name} ${number} on chain ${id}, `
              + `where part ${held.part} already has ${held.name} ${number}. A ligand or an ion `
              + 'numbered past the end of its chain does this: take the part without it, or '
              + 'remove it first with `strip_ligand`.');
          }
          taken.set(key, { part: index + 1, name: res.name });
        }

        const numbers = [...new Set(basis.map((res) => res.seq + offset))].sort((a, b) => a - b);
        const spelled = [];
        for (let k = 0; k < numbers.length;) {
          let end = k;
          while (end + 1 < numbers.length && numbers[end + 1] === numbers[end] + 1) end++;
          spelled.push(`${id}${numbers[k]}-${numbers[end]}`);
          k = end + 1;
        }
        part.numbered.push(...spelled);
        chain.ranges.push(...spelled);
        chain.residues += numbers.length;
        chain.last = Math.max(chain.last, numbers[numbers.length - 1]);
        chain.next = Math.ceil((numbers[numbers.length - 1] + 20) / 100) * 100 + 1;
      }
    }
  }
  if (!made.size) return { reply: {}, note: '' };

  const chains = Object.fromEntries([...made].map(([id, chain]) => [id, {
    parts: chain.parts, residues: chain.residues, ranges: chain.ranges,
  }]));
  const two = [...made.values()].find((chain) => chain.ranges.length >= 2);
  const built = two && two.room !== undefined && two.ranges.length === 2 ? two.room : 12;
  const example = two ? `${two.ranges[0]}/${built}-${built}/${two.ranges[1]}` : '';
  return {
    reply: {
      chains,
      ...(example ? { linker_contig_example: example } : {}),
    },
    note: ' Parts that share a chain are numbered with room between them, and `chains` '
      + 'says which numbers each has.' + (example
        ? ` A linker is diffused across that room with a contig like \`${example}\` (${built}-${built} is `
          + 'the length to build), as the `contigs` of a motif job.' : ''),
  };
}

/**
 * The longest two consecutive alpha carbons can be apart: a trans peptide's. It
 * is the one hard number a linker has, because it bounds how far n residues can
 * reach however they are folded -- n residues between two attachment points make
 * n + 1 steps of at most this, so the points are at most (n + 1) * 3.8 apart.
 */
const CA_CA = 3.8;
/** The share of that reach a suggested linker spans, so it has some slack to bend in. */
const LINK_COMFORT = 0.8;
/** Past this a linker has to be all but a straight line, which a built one almost never is. */
const LINK_TIGHT = 0.85;

/**
 * One of the two lobes `link_lobes` joins: which chain, which residues, whether
 * the chain is one a linker can be drawn from.
 *
 * Refused here, each in words that name the fix, because every one of them is
 * a job that would otherwise be accepted and then fail or quietly build the
 * wrong thing on a card: a lobe of several chains has no one end to join; a gap
 * in the numbering is read by RFdiffusion as a bond across the hole.
 *
 * `options.gapAt` is the one residue a gap is allowed after: the insertion point
 * of `insert_after`, where a loop has been cut out and a segment goes back in.
 * Every other hole is still refused, for the reason above.
 */
function readLobe(given, index, options = {}) {
  const where = index === 0 ? 'the first lobe' : 'the second lobe';
  const structure = parse({ structure: given.structure });
  const proteinChains = structure.chains.filter((chain) => structure.residues
    .some((res) => res.chainIndex === chain.index && res.kind === Kind.PROTEIN));
  const named = asked(given.chains);
  if (named && named.length !== 1) {
    throw new Fault(`${where} is one chain, and \`chains\` names ${named.length} `
      + `(${named.join(', ')}). A lobe that is several chains has no one end for a linker to join.`);
  }
  let chain;
  if (named) {
    chain = proteinChains.find((c) => c.id === named[0]);
    if (!chain) {
      throw new Fault(`${where} (${structure.name}) has no protein chain ${named[0]}. It has `
        + `${proteinChains.map((c) => c.id).join(', ') || 'none'}.`);
    }
  } else if (proteinChains.length === 1) {
    chain = proteinChains[0];
  } else if (proteinChains.length) {
    throw new Fault(`${where} (${structure.name}) has ${proteinChains.length} protein chains `
      + `(${proteinChains.map((c) => c.id).join(', ')}), and a lobe is one chain: say which `
      + 'with `chains`.');
  } else {
    throw new Fault(`${where} (${structure.name}) has no protein in it.`);
  }

  const residues = structure.residues
    .filter((res) => res.chainIndex === chain.index && res.kind === Kind.PROTEIN)
    .sort((a, b) => a.seq - b.seq);
  const inserted = residues.find((res) => String(res.insCode || '').trim());
  if (inserted) {
    throw new Fault(`${where} (${structure.name}) has residue ${inserted.seq}${inserted.insCode}, `
      + 'with an insertion code, and a contig has no way to write one. Renumber the chain first.');
  }
  for (let i = 1; i < residues.length; i++) {
    if (residues[i].seq === residues[i - 1].seq) {
      throw new Fault(`${where} (${structure.name}) numbers two residues ${residues[i].seq} in `
        + `chain ${chain.id}.`);
    }
    if (residues[i].seq !== residues[i - 1].seq + 1) {
      // The one hole an insertion is allowed: the loop that was cut out, which
      // the segment and its two linkers go back into.
      if (options.gapAt !== undefined && residues[i - 1].seq === options.gapAt) continue;
      throw new Fault(`${where} (${structure.name}) is missing residues ${residues[i - 1].seq + 1}-`
        + `${residues[i].seq - 1} of chain ${chain.id}. RFdiffusion reads a contig across a gap `
        + 'as though the two sides were bonded, so a lobe with a hole in it would be joined '
        + 'across the hole. Build the missing stretch first, or take the lobe without it.');
    }
  }
  const noCa = residues.find((res) => !alphaCarbon(structure, res));
  if (noCa) {
    throw new Fault(`${where} (${structure.name}) has no alpha carbon at ${chain.id}${noCa.seq}, `
      + 'so the distance a linker has to span cannot be measured.');
  }
  const others = structure.residues
    .filter((res) => res.chainIndex === chain.index
      && (res.kind === Kind.LIGAND || res.kind === Kind.ION))
    .map((res) => `${res.name} ${chain.id}${res.seq}`);
  return {
    where, structure, chain, residues, others,
    first: residues[0], last: residues[residues.length - 1],
  };
}

/** `attach` is the residue the linker joins, and it has to be the end the linker is at. */
function checkAttach(value, lobe, end) {
  if (value === undefined || value === null || String(value).trim() === '') return;
  const match = String(value).trim().match(/^([A-Za-z]?)(\d+)$/);
  if (!match) {
    throw new Fault(`${lobe.where}: \`attach\` is a residue number, like 74 or ${lobe.chain.id}74.`);
  }
  if (match[1] && match[1] !== lobe.chain.id) {
    throw new Fault(`${lobe.where}: \`attach\` names chain ${match[1]}, and the lobe is chain `
      + `${lobe.chain.id}.`);
  }
  const seq = Number(match[2]);
  const want = end === 'last' ? lobe.last : lobe.first;
  if (seq === want.seq) return;
  const label = `${lobe.chain.id}${want.seq}`;
  if (!lobe.residues.some((res) => res.seq === seq)) {
    throw new Fault(`${lobe.where} (${lobe.structure.name}) has no residue ${seq} in chain `
      + `${lobe.chain.id}; it runs ${lobe.first.seq}-${lobe.last.seq}.`);
  }
  const beyond = end === 'last'
    ? `${lobe.chain.id}${seq + 1}-${lobe.last.seq}` : `${lobe.chain.id}${lobe.first.seq}-${seq - 1}`;
  const count = end === 'last' ? lobe.last.seq - seq : seq - lobe.first.seq;
  throw new Fault(`${lobe.where}: a linker joins the ${end === 'last' ? 'end' : 'start'} of a `
    + `chain, which is ${label}, and ${lobe.chain.id}${seq} is not it -- ${beyond} (${count} `
    + `residue${count === 1 ? '' : 's'}) would have to go, and this does not cut a lobe. Attach at `
    + `${label}, or cut it first: \`crop_structure\` with \`site\` \`chain ${lobe.chain.id} and `
    + `resi ${end === 'last' ? `${lobe.first.seq}-${seq}` : `${seq}-${lobe.last.seq}`}\` and a `
    + '`radius` of 0.5 keeps just those.');
}

/**
 * Two lobes, joined by a linker to be built between them: the file to send, the
 * contig that says so, and whether the linker can reach.
 *
 * `merge` with `as_chain` already makes the two one chain, which is what lets
 * RFdiffusion diffuse between them at all. This is the rest of what has to be
 * right before a card is booked, and each part was a way to lose a job:
 *
 *   the reach.  The attachment points are a measurable distance apart, and
 *               consecutive alpha carbons are at most 3.8 A apart, so a linker
 *               of n residues cannot span more than (n + 1) * 3.8 A however it
 *               folds. A shorter one is refused with the numbers instead of
 *               being built and failing to close.
 *   the room.   The gap between the lobes is exactly the linker, so the chain
 *               comes back numbered as it was sent: lobe one keeps its numbers,
 *               the linker takes the ones between, lobe two follows. RFdiffusion
 *               numbers a chain it builds from 1, so a file with a gap of some
 *               other size would come back under different numbers than it went
 *               out under, and every later call that names a residue would be
 *               naming the wrong one.
 *   the order.  A chain has a direction. The first lobe's last residue is joined
 *               to the second's first; to join the other ends, swap them.
 *
 * Nothing is moved that was not asked for: each lobe is placed with the turn,
 * rise, shift and axis `merge` takes, and otherwise stays where its file has it.
 *
 * `insert_after` puts the second lobe INTO the first instead of after it --
 * `insertSegment` below, a separate path so this one is untouched.
 */
ACTIONS.link_lobes = (request) => {
  const given = Array.isArray(request.lobes) ? request.lobes : [];
  if (given.length !== 2) {
    throw new Fault('`lobes` takes exactly two: the lobe the chain starts with and the one it '
      + "ends with. The linker joins the first's last residue to the second's first; to join "
      + 'the other ends, put them the other way round.');
  }
  if (request.insert_after !== undefined && request.insert_after !== null
      && String(request.insert_after).trim() !== '') {
    return insertSegment(request, given);
  }
  const lobes = given.map((entry, index) => readLobe(entry, index));
  checkAttach(given[0].attach, lobes[0], 'last');
  checkAttach(given[1].attach, lobes[1], 'first');

  const moved = given.map((entry, index) => {
    const { turn, rise, vector, axis } = placementOf(entry, lobes[index].where);
    let matrix = turnAbout(axis.direction, axis.point, turn, rise);
    if (vector) matrix = mul(translateBy(vector), matrix);
    return matrix;
  });
  const end = applyTo(moved[0], alphaCarbon(lobes[0].structure, lobes[0].last));
  const start = applyTo(moved[1], alphaCarbon(lobes[1].structure, lobes[1].first));
  const distance = Math.hypot(end[0] - start[0], end[1] - start[1], end[2] - start[2]);

  const join = `${lobes[0].chain.id}${lobes[0].last.seq} to ${lobes[1].chain.id}${lobes[1].first.seq}`;
  const shortest = Math.max(1, Math.ceil(distance / CA_CA) - 1);
  const comfortable = Math.max(shortest, 3, Math.ceil(distance / (CA_CA * LINK_COMFORT)) - 1);
  const asked_ = request.length;
  const chosen = asked_ === undefined || asked_ === null || asked_ === '';
  const length = chosen ? comfortable : Math.round(number(asked_, NaN));
  if (!(length >= 1)) throw new Fault('`length` is the number of linker residues, 1 or more');
  const reach = (length + 1) * CA_CA;
  if (length < shortest) {
    throw new Fault(`the attachment points (${join}) are ${round(distance, 1)} A apart, alpha `
      + `carbon to alpha carbon, and consecutive alpha carbons are at most ${CA_CA} A apart, so a `
      + `linker of ${length} residue${length === 1 ? '' : 's'} reaches ${round(reach, 1)} A at `
      + `the very most. The shortest that can span them is ${shortest}; about ${comfortable} `
      + 'leaves it room to bend. Or bring the lobes closer: `shift`, `turn` and `rise` on a '
      + 'lobe move it, as they do in merge_structures.');
  }

  const first = lobes[0].residues.length;
  const second = lobes[1].residues.length;
  const secondStarts = first + length + 1;
  const merged = ACTIONS.merge({
    parts: given.map((entry, index) => ({
      structure: entry.structure,
      chains: [lobes[index].chain.id],
      as_chain: 'A',
      turn: entry.turn, rise: entry.rise, shift: entry.shift, axis: entry.axis,
      ...(index === 1 ? { start_at: secondStarts } : {}),
    })),
  });
  if (!merged.fit.fits) {
    throw new Fault(`the two lobes overlap (${merged.fit.verdict}) A linker cannot be built `
      + 'between lobes that are inside each other.');
  }

  const one = `A1-${first}`;
  const two = `A${secondStarts}-${secondStarts + second - 1}`;
  const linker = `A${first + 1}-${first + length}`;
  const numbered = merged.parts.map((part) => (part.numbered || []).join(','));
  if (numbered[0] !== one || numbered[1] !== two) {
    // Not a refusal about the question: the numbers it wrote are not the ones it
    // was asked to, which is a fault in this and not in anything sent.
    throw new Error(`link_lobes numbered the lobes ${numbered.join(' and ')} and meant ${one} and ${two}`);
  }
  const contigs = `${one}/${length}-${length}/${two}`;
  const problems = contigChainProblems(contigs);
  if (problems.length) throw new Error(`link_lobes wrote a contig it should not have: ${problems[0]}`);

  const used = distance / reach;
  const notCarried = lobes.flatMap((lobe) => lobe.others.map((name) => `${name} (${lobe.where})`));
  return {
    pdb: merged.pdb,
    contigs,
    length,
    length_was: chosen ? 'chosen from the gap' : 'as asked',
    residues: first + length + second,
    numbering: { lobe_1: one, linker, lobe_2: two },
    lobes: lobes.map((lobe, index) => ({
      file: lobe.structure.name,
      chain: lobe.chain.id,
      residues: lobe.residues.length,
      original: `${lobe.chain.id}${lobe.first.seq}-${lobe.last.seq}`,
      numbered: index === 0 ? one : two,
      // What to add to a number in the lobe's own file to get the one it has here.
      offset: (index === 0 ? 1 : secondStarts) - lobe.first.seq,
    })),
    gap: {
      from: `A${first}`,
      to: `A${secondStarts}`,
      distance: round(distance, 2),
      reach_per_residue: CA_CA,
      reach: round(reach, 1),
      shortest_length: shortest,
      comfortable_length: comfortable,
      share_of_reach: round(used, 2),
      ...(used > LINK_TIGHT ? {
        tight: `the linker would have to span ${Math.round(used * 100)}% of its longest possible `
          + 'reach, which takes a chain that is all but straight. Give it more residues.',
      } : {}),
    },
    fit: merged.fit,
    atoms: merged.atoms,
    ...(notCarried.length ? {
      not_carried: notCarried,
      not_carried_note: 'RFdiffusion holds protein and nothing else, so these are not in what '
        + 'comes back. They are in the file that was written, and `place_ion` or merge_structures '
        + 'puts one back once there is a design.',
    } : {}),
    note: `the first lobe is ${one}, the linker ${linker} and the second lobe ${two}: the room `
      + 'between the lobes is exactly the linker, so the design comes back under these numbers.',
  };
};

/** Every heavy and light atom of one chain's residues in a span of numbering. */
function maskOfSpan(structure, chain, from, to) {
  const mask = new Uint8Array(structure.atomCount);
  for (const res of structure.residues) {
    if (res.chainIndex !== chain.index || res.kind === Kind.WATER) continue;
    if (res.seq < from || res.seq > to) continue;
    for (let i = res.start; i <= res.end; i++) mask[i] = 1;
  }
  return mask;
}

/** The stretch of one secondary-structure element a residue is part of. */
function elementRun(residues, at) {
  const index = residues.findIndex((res) => res.seq === at);
  let start = index;
  let end = index;
  const kind = residues[index].ss;
  while (start > 0 && residues[start - 1].ss === kind
         && residues[start - 1].seq === residues[start].seq - 1) start--;
  while (end + 1 < residues.length && residues[end + 1].ss === kind
         && residues[end + 1].seq === residues[end].seq + 1) end++;
  return { first: residues[start].seq, last: residues[end].seq, length: end - start + 1 };
}

/** How close a ligand or an ion has to be to count as touching a residue. */
const LIGAND_CONTACT = 4.5;

/** The nearest heavy atom of any ligand or ion in a file to one residue, in angstroms. */
function nearestLigand(structure, res) {
  let best = null;
  for (const other of structure.residues) {
    if (other.kind !== Kind.LIGAND && other.kind !== Kind.ION) continue;
    for (let i = other.start; i <= other.end; i++) {
      if (structure.element[i] === ELEMENT_H) continue;
      for (let j = res.start; j <= res.end; j++) {
        if (structure.element[j] === ELEMENT_H) continue;
        const d = Math.hypot(structure.x[i] - structure.x[j], structure.y[i] - structure.y[j],
                             structure.z[i] - structure.z[j]);
        if (!best || d < best.distance) {
          best = {
            distance: d,
            ligand: `${other.name} ${structure.chains[other.chainIndex].id}${other.seq}`,
          };
        }
      }
    }
  }
  return best;
}

/**
 * A segment put INTO a chain rather than after it: the body is cut at
 * `insert_after`, the segment goes in, and a linker is built at each end.
 *
 * Chang & Polizzi (bioRxiv 10.64898/2026.08.03.742366) join a de novo lid to a
 * rigid binder with a flexible (GGS)n linker, n = 4-7; a lid that has to sit
 * over a pocket in the middle of the binder cannot be hung off a terminus, and
 * before this the tool refused anything that was not a chain end because the
 * contig it writes is linear. A three-segment contig is just as linear --
 * `A1-40/8-8/A50-79/9-9/A88-167` -- so what is new here is arithmetic, not a
 * new kind of job: the same `(n + 1) * 3.8 A` reach at BOTH junctions, the same
 * numbering discipline, the same clash measure, and four refusals that the
 * one-junction path has no use for:
 *
 *   the element.  A cut between two residues of one helix or one strand breaks
 *                 that element in two and nothing holds the halves in register.
 *                 Refused unless `allow_cut_in_structure` says to do it anyway.
 *   the reach.    At each junction separately, because the two gaps differ.
 *   the clash.    The segment against the held body, over `merge`'s own 2.5 A
 *                 pair count and its own 0.1-per-atom threshold, with the four
 *                 residues the linkers join left out -- those are meant to be
 *                 close.
 *   the site.     A junction residue that touches a ligand or an ion is a
 *                 residue whose neighbours are about to be built by a model
 *                 that holds no ligand, so the site is not preserved.
 *
 * The held body may have exactly one hole, and it has to be the insertion point:
 * that is a loop cut out to make room, which is what `crop_structure` leaves.
 */
function insertSegment(request, given) {
  const spelled = String(request.insert_after).trim();
  const match = spelled.match(/^([A-Za-z]?)(\d+)$/);
  if (!match) {
    throw new Fault('`insert_after` is one residue of the held body, like 121 or A121: the last '
      + 'residue before the segment goes in. The segment is joined at both its own ends, so it '
      + 'is the body that is cut, not the segment.');
  }
  const at = Number(match[2]);
  const body = readLobe(given[0], 0, { gapAt: at });
  const lid = readLobe(given[1], 1);
  if (match[1] && match[1] !== body.chain.id) {
    throw new Fault(`\`insert_after\` names chain ${match[1]}, and the held body is chain `
      + `${body.chain.id}.`);
  }
  for (const side of [0, 1]) {
    const value = given[side].attach;
    if (value !== undefined && value !== null && String(value).trim() !== '') {
      throw new Fault(`${side === 0 ? 'the first lobe' : 'the second lobe'}: \`attach\` is the `
        + 'chain end a linker joins, and with `insert_after` the segment goes into the middle of '
        + 'the held body instead. Say where with `insert_after` alone: the body is cut after that '
        + 'residue and the segment is joined at both of its own ends.');
    }
  }

  const index = body.residues.findIndex((res) => res.seq === at);
  if (index < 0) {
    throw new Fault(`the held body (${body.structure.name}) has no residue ${at} in chain `
      + `${body.chain.id}; it runs ${body.first.seq}-${body.last.seq}.`);
  }
  if (index === body.residues.length - 1) {
    throw new Fault(`\`insert_after\` is ${body.chain.id}${at}, which is the last residue of the `
      + 'held body, so this is not an insertion. Leave `insert_after` out and the linker joins '
      + 'the chain end, which is what this tool does without it.');
  }
  const before = body.residues[index];
  const after = body.residues[index + 1];

  // A cut between two residues of one element breaks the element. The deposited
  // HELIX and SHEET records are used where a file has them and a compact DSSP
  // where it does not; either way `parse` has already assigned it.
  if (before.ss === after.ss && (before.ss === SS.HELIX || before.ss === SS.SHEET)
      && after.seq === before.seq + 1 && !request.allow_cut_in_structure) {
    const run = elementRun(body.residues, at);
    const what = before.ss === SS.HELIX ? 'helix' : 'strand';
    throw new Fault(`${body.chain.id}${at} and ${body.chain.id}${after.seq} are both in the same `
      + `${what} (${body.chain.id}${run.first}-${run.last}, ${run.length} residues), so inserting `
      + `between them cuts that ${what} in two and nothing holds the halves in register. Insert at `
      + `${body.chain.id}${run.last} or ${body.chain.id}${run.first - 1} instead -- a loop end -- `
      + 'or pass `allow_cut_in_structure: true` to do it anyway.');
  }

  // A junction residue that touches a ligand is a junction whose neighbours a
  // model that holds no ligand is about to build.
  for (const res of [before, after]) {
    const near = nearestLigand(body.structure, res);
    if (near && near.distance <= LIGAND_CONTACT) {
      throw new Fault(`${body.chain.id}${res.seq}, which the ${res === before ? 'first' : 'second'}`
        + ` linker joins, is ${round(near.distance, 2)} A from ${near.ligand} -- inside `
        + `${LIGAND_CONTACT} A, so it is part of that site. A linker built there is built by a `
        + 'model that holds no ligand, so the site is not preserved. Insert at a residue further '
        + 'from it, or take the ligand out first with `strip_ligand` if it is not what the site '
        + 'is for.');
    }
  }

  // Each junction on its own: the two gaps are different distances.
  const moved = given.map((entry, k) => {
    const { turn, rise, vector, axis } = placementOf(entry, k === 0 ? 'the held body' : 'the segment');
    let matrix = turnAbout(axis.direction, axis.point, turn, rise);
    if (vector) matrix = mul(translateBy(vector), matrix);
    return matrix;
  });
  const askedFor = request.length;
  if (Array.isArray(askedFor) && askedFor.length !== 2) {
    throw new Fault('`length` for an insertion is one number for both linkers or two, one each: '
      + `\`[n, n]\`. ${askedFor.length} ${askedFor.length === 1 ? 'was' : 'were'} given.`);
  }
  const wanted = Array.isArray(askedFor) ? askedFor : [askedFor, askedFor];
  const ends = [
    { from: before, to: lid.first, fromSide: 0, label: 'the first linker' },
    { from: lid.last, to: after, fromSide: 1, label: 'the second linker' },
  ];
  const junctions = ends.map((end, k) => {
    const fromStructure = end.fromSide === 0 ? body : lid;
    const toStructure = end.fromSide === 0 ? lid : body;
    const a = applyTo(moved[end.fromSide], alphaCarbon(fromStructure.structure, end.from));
    const b = applyTo(moved[1 - end.fromSide], alphaCarbon(toStructure.structure, end.to));
    const distance = Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2]);
    const shortest = Math.max(1, Math.ceil(distance / CA_CA) - 1);
    const comfortable = Math.max(shortest, 3, Math.ceil(distance / (CA_CA * LINK_COMFORT)) - 1);
    const want = wanted[k];
    const chosen = want === undefined || want === null || want === '';
    const length = chosen ? comfortable : Math.round(number(want, NaN));
    if (!(length >= 1)) {
      throw new Fault(`\`length\` is the number of linker residues, 1 or more, and ${end.label} `
        + 'was given something else. For an insertion it is one number for both or two, one each.');
    }
    const join = `${fromStructure.chain.id}${end.from.seq} to ${toStructure.chain.id}${end.to.seq}`;
    if (length < shortest) {
      throw new Fault(`${end.label}'s attachment points (${join}) are ${round(distance, 1)} A `
        + `apart, alpha carbon to alpha carbon, and consecutive alpha carbons are at most ${CA_CA} `
        + `A apart, so a linker of ${length} residue${length === 1 ? '' : 's'} reaches `
        + `${round((length + 1) * CA_CA, 1)} A at the very most. The shortest that can span them `
        + `is ${shortest}; about ${comfortable} leaves it room to bend. Or bring the segment `
        + 'closer: `shift`, `turn` and `rise` on it move it, as they do in merge_structures.');
    }
    const reach = (length + 1) * CA_CA;
    const used = distance / reach;
    return {
      junction: k + 1,
      joins: join,
      length,
      length_was: chosen ? 'chosen from the gap' : 'as asked',
      distance: round(distance, 2),
      reach_per_residue: CA_CA,
      reach: round(reach, 1),
      shortest_length: shortest,
      comfortable_length: comfortable,
      share_of_reach: round(used, 2),
      ...(used > LINK_TIGHT ? {
        tight: `the linker would have to span ${Math.round(used * 100)}% of its longest possible `
          + 'reach, which takes a chain that is all but straight. Give it more residues.',
      } : {}),
    };
  });

  // The body as its two halves, written and read back through the viewer's own
  // writer and parser rather than by cutting text: the halves keep their own
  // numbering, and `merge` then does the renumbering, the clash count and the
  // one-chain file exactly as it does for two lobes.
  const halves = [
    { mask: maskOfSpan(body.structure, body.chain, -Infinity, at),
      name: `${body.structure.name}:${body.chain.id}${body.first.seq}-${at}` },
    { mask: maskOfSpan(body.structure, body.chain, after.seq, Infinity),
      name: `${body.structure.name}:${body.chain.id}${after.seq}-${body.last.seq}` },
  ].map((half) => ({
    ...half,
    text: writePDB([{ structure: body.structure, mask: half.mask }], { title: half.name }),
  }));
  const counts = [
    body.residues.slice(0, index + 1).length,
    lid.residues.length,
    body.residues.slice(index + 1).length,
  ];
  const starts = [
    1,
    counts[0] + junctions[0].length + 1,
    counts[0] + junctions[0].length + counts[1] + junctions[1].length + 1,
  ];
  const place = (k) => ({
    turn: given[k].turn, rise: given[k].rise, shift: given[k].shift, axis: given[k].axis,
  });

  // The segment against the body on its own, before anything is written: a small
  // segment buried in a big body is a fraction of the whole assembly's atoms and
  // can pass the count merge keeps while being inside it. The four residues the
  // two linkers join are left out, because a linker's ends are meant to be close
  // to what they join. Same 2.5 A pair count, same 0.1-per-atom threshold.
  const bodyAtoms = [
    ...movedAtoms(body.structure, maskOfSpan(body.structure, body.chain, -Infinity, at - 1),
                  moved[0]),
    ...movedAtoms(body.structure, maskOfSpan(body.structure, body.chain, after.seq + 1, Infinity),
                  moved[0]),
  ];
  const lidAtoms = movedAtoms(lid.structure,
                              maskOfSpan(lid.structure, lid.chain,
                                         lid.first.seq + 1, lid.last.seq - 1), moved[1]);
  const segmentAtoms = lidAtoms.length / 3;
  const segmentClashes = overlaps(lidAtoms, bodyAtoms);
  const perAtom = segmentAtoms ? segmentClashes / segmentAtoms : 0;
  if (perAtom > 0.1) {
    throw new Fault(`the segment is inside the held body: ${segmentClashes} atom pairs closer `
      + `than 2.5 A across its ${segmentAtoms} heavy atoms (${round(perAtom, 3)} pairs an atom, and `
      + 'more than 0.1 is an overlap, the same count merge_structures refuses on). The four residues '
      + 'the linkers join are not counted. Move the segment out: `shift`, `turn` and `rise` on it '
      + 'move it, as they do in merge_structures.');
  }

  const merged = ACTIONS.merge({
    parts: [
      { structure: { text: halves[0].text, name: halves[0].name },
        chains: [body.chain.id], as_chain: 'A', ...place(0) },
      { structure: given[1].structure, chains: [lid.chain.id], as_chain: 'A',
        start_at: starts[1], ...place(1) },
      { structure: { text: halves[1].text, name: halves[1].name },
        chains: [body.chain.id], as_chain: 'A', start_at: starts[2], ...place(0) },
    ],
  });
  if (!merged.fit.fits) {
    throw new Fault(`the segment and the held body overlap (${merged.fit.verdict}) A linker `
      + 'cannot be built between parts that are inside each other.');
  }

  const spans = [
    `A${starts[0]}-${starts[0] + counts[0] - 1}`,
    `A${starts[1]}-${starts[1] + counts[1] - 1}`,
    `A${starts[2]}-${starts[2] + counts[2] - 1}`,
  ];
  const numbered = merged.parts.map((part) => (part.numbered || []).join(','));
  if (numbered.join('|') !== spans.join('|')) {
    // Not a refusal about the question: the numbers it wrote are not the ones it
    // was asked to, which is a fault in this and not in anything sent.
    throw new Error(`link_lobes numbered the segments ${numbered.join(' and ')} and meant `
      + spans.join(' and '));
  }
  const linkers = [
    `A${starts[0] + counts[0]}-${starts[1] - 1}`,
    `A${starts[1] + counts[1]}-${starts[2] - 1}`,
  ];
  const contigs = `${spans[0]}/${junctions[0].length}-${junctions[0].length}/${spans[1]}`
    + `/${junctions[1].length}-${junctions[1].length}/${spans[2]}`;
  const problems = contigChainProblems(contigs);
  if (problems.length) throw new Error(`link_lobes wrote a contig it should not have: ${problems[0]}`);

  const notCarried = [...body.others.map((n) => `${n} (the held body)`),
                      ...lid.others.map((n) => `${n} (the segment)`)];
  const roles = ['the held body, before the segment', 'the segment', 'the held body, after it'];
  const originals = [`${body.chain.id}${body.first.seq}-${at}`,
                     `${lid.chain.id}${lid.first.seq}-${lid.last.seq}`,
                     `${body.chain.id}${after.seq}-${body.last.seq}`];
  const firsts = [body.first.seq, lid.first.seq, after.seq];
  const files = [body.structure.name, lid.structure.name, body.structure.name];
  return {
    pdb: merged.pdb,
    contigs,
    inserted_into: `${body.chain.id}${at}`,
    length: junctions[0].length + junctions[1].length,
    lengths: junctions.map((j) => j.length),
    length_was: junctions.every((j) => j.length_was === 'chosen from the gap')
      ? 'chosen from the gaps' : 'as asked',
    residues: counts[0] + junctions[0].length + counts[1] + junctions[1].length + counts[2],
    numbering: {
      body_1: spans[0], linker_1: linkers[0], segment: spans[1], linker_2: linkers[1],
      body_2: spans[2],
    },
    lobes: spans.map((span, k) => ({
      file: files[k],
      role: roles[k],
      chain: k === 1 ? lid.chain.id : body.chain.id,
      residues: counts[k],
      original: originals[k],
      numbered: span,
      // What to add to a number in the part's own file to get the one it has here.
      offset: starts[k] - firsts[k],
    })),
    junctions,
    cut: {
      after: `${body.chain.id}${at}`,
      before: `${body.chain.id}${after.seq}`,
      ...(after.seq === before.seq + 1
        ? { removed: 0, note: 'the body keeps every residue it had: the segment goes between two '
            + 'that were next to each other.' }
        : { removed: after.seq - before.seq - 1,
            note: `${body.chain.id}${before.seq + 1}-${after.seq - 1} was already missing from the `
              + 'body, and the segment goes into that hole.' }),
      element: { before: KIND_SS[before.ss] || 'loop', after: KIND_SS[after.ss] || 'loop' },
    },
    segment_fit: {
      clashes: segmentClashes,
      segment_atoms: segmentAtoms,
      clashes_per_atom: round(perAtom, 3),
      counted: 'the segment against the held body, 2.5 A heavy-atom pairs, without the four '
        + 'residues the two linkers join',
    },
    fit: merged.fit,
    atoms: merged.atoms,
    ...(notCarried.length ? {
      not_carried: notCarried,
      not_carried_note: 'RFdiffusion holds protein and nothing else, so these are not in what '
        + 'comes back. They are in the file that was written, and `place_ion` or merge_structures '
        + 'puts one back once there is a design.',
    } : {}),
    note: `the held body is ${spans[0]} and ${spans[2]}, the segment ${spans[1]}, and the two `
      + `linkers ${linkers[0]} and ${linkers[1]}: the room between the parts is exactly the `
      + 'linker, so the design comes back under these numbers. Nothing here says the segment '
      + 'folds where it was put, or that either linker closes.',
  };
}

/** What `cut.element` calls each side of the cut. */
const KIND_SS = { [SS.HELIX]: 'helix', [SS.SHEET]: 'strand', [SS.COIL]: 'loop', [SS.TURN]: 'turn' };

/**
 * An orthonormal frame about an axis, with a zero to measure angles from.
 *
 * The zero is the outward direction of a point you choose -- in practice the
 * first chain's centre of mass -- so that an angle reads as "this far round
 * from chain A" rather than being measured from a direction nobody picked.
 */
function cylinderFrame(axis, reference) {
  const d = unitOf(axis.direction);
  const radial = radiusFrom({ direction: d, point: axis.point }, reference);
  const u = radial.direction;
  const v = [d[1] * u[2] - d[2] * u[1], d[2] * u[0] - d[0] * u[2], d[0] * u[1] - d[1] * u[0]];
  return { direction: d, point: axis.point, u, v: unitOf(v) };
}

/** Where a point sits in that frame: out, round and along. */
function cylindrical(frame, point) {
  const w = [point[0] - frame.point[0], point[1] - frame.point[1], point[2] - frame.point[2]];
  const height = w[0] * frame.direction[0] + w[1] * frame.direction[1] + w[2] * frame.direction[2];
  const out = [
    w[0] - height * frame.direction[0],
    w[1] - height * frame.direction[1],
    w[2] - height * frame.direction[2],
  ];
  const x = out[0] * frame.u[0] + out[1] * frame.u[1] + out[2] * frame.u[2];
  const y = out[0] * frame.v[0] + out[1] * frame.v[1] + out[2] * frame.v[2];
  let angle = (Math.atan2(y, x) * 180) / Math.PI;
  if (angle < 0) angle += 360;
  return { radius: Math.hypot(x, y), angle, height };
}

/* ------------------------------------------------------------------- helpers */

function asked(value) {
  if (value === undefined || value === null) return null;
  const list = (Array.isArray(value) ? value : String(value).replace(/,/g, ' ').split(/\s+/))
    .map((id) => String(id).trim()).filter(Boolean);
  return list.length ? list : null;
}

function number(value, fallback) {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : fallback;
}

function round(value, places) {
  const scale = 10 ** places;
  return Math.round(value * scale) / scale;
}

/* ----------------------------------------------------------------- density */

/** Protein is about 0.81 Da per cubic angstrom, and about 110 Da per residue. */
const DA_PER_CUBIC_A = 0.81;
const DA_PER_RESIDUE = 110;

/**
 * Read a CCP4/MRC map off disk, gunzipping it if it arrived that way.
 *
 * By path rather than by text, which every other action takes: a map is
 * binary and 32 MB where a structure is text and 300 KB, and the reader is a
 * stream reducer precisely so the whole thing never exists at once. Putting it
 * through JSON would undo the one property that makes it affordable.
 */
/**
 * The map this request is about, already read by whoever called us.
 *
 * Reading it is the one part that cannot be shared: node streams a file off
 * disk with `node:fs` and the browser streams a fetch through
 * `DecompressionStream`, and neither API exists in the other. So the host does
 * that bit and hands the grid over -- `tools/agent_core.mjs` from a path, the
 * panel from the EBI or from IndexedDB -- and everything downstream of here,
 * which is all of the analysis, keeps one implementation.
 */
function readMap(request) {
  const given = request.map;
  if (!given) {
    throw new Fault('no map was given to this action. The caller reads the file and '
      + 'passes the grid; see readMap in web/src/agent/core.js.');
  }
  const map = given instanceof DensityMap
    ? given
    : new DensityMap(given, String(request.name || 'map'));
  if (Number.isFinite(request.recommended)) map.recommended = Number(request.recommended);
  return map;
}

/** The sub-box the density actually occupies, which is never the whole box. */
function envelopeOf(map, level) {
  const lo = [Infinity, Infinity, Infinity];
  const hi = [-Infinity, -Infinity, -Infinity];
  const weighted = [0, 0, 0];
  let above = 0;
  let mass = 0;
  for (let k = 0; k < map.nz; k++) {
    for (let j = 0; j < map.ny; j++) {
      for (let i = 0; i < map.nx; i++) {
        const value = map.field[(k * map.ny + j) * map.nx + i];
        if (value < level) continue;
        const point = map.position(i, j, k);
        for (let a = 0; a < 3; a++) {
          if (point[a] < lo[a]) lo[a] = point[a];
          if (point[a] > hi[a]) hi[a] = point[a];
          weighted[a] += point[a] * value;
        }
        above++;
        mass += value;
      }
    }
  }
  if (!above) return null;
  const voxelVolume = map.voxel[0] * map.voxel[1] * map.voxel[2];
  return {
    voxels: above,
    volume: round(above * voxelVolume, 0),
    bounds: { min: lo.map((v) => round(v, 1)), max: hi.map((v) => round(v, 1)) },
    extent: [0, 1, 2].map((a) => round(hi[a] - lo[a], 1)),
    centre: weighted.map((v) => round(v / mass, 1)),
  };
}

/**
 * What is in a density map, in the terms a design decision needs.
 *
 * Not a picture: a size. The question somebody designing against a deposited
 * map actually has is "how big is the thing in here" -- because that is what
 * sets the length of the chain they are about to diffuse, and guessing it is
 * how a campaign ends up asking for 720 residues because 720 sounded big.
 * Volume at the contour answers it, via the one constant that makes density
 * comparable to sequence: protein is about 0.81 Da per cubic angstrom.
 */
ACTIONS.density = async (request) => {
  const map = await readMap(request);
  const level = Number.isFinite(request.level) ? Number(request.level) : map.defaultLevel();
  const envelope = envelopeOf(map, level);
  const box = map.bounds();

  const reply = {
    name: map.name,
    describe: map.describe(),
    grid: map.sourceSize,
    voxel: round(map.sourceVoxel[0], 2),
    reduced: map.stride > 1 ? `read at every ${map.stride} voxels to stay in memory` : '',
    box: {
      min: box.min.map((v) => round(v, 1)),
      max: box.max.map((v) => round(v, 1)),
      extent: [0, 1, 2].map((a) => round(box.max[a] - box.min[a], 1)),
    },
    level: round(level, 4),
    sigma: round(map.sigmaForLevel(level), 2),
    recommended: map.recommended,
    statistics: { min: round(map.min, 3), max: round(map.max, 3), rms: round(map.rms, 4) },
  };

  if (!envelope) {
    reply.note = `nothing is above ${round(level, 3)}; the map's maximum is `
      + `${round(map.max, 3)}. Try a lower level, or sigma 3.`;
    return reply;
  }

  const mass = envelope.volume * DA_PER_CUBIC_A;
  reply.envelope = envelope;
  reply.holds = {
    daltons: Math.round(mass),
    residues: Math.round(mass / DA_PER_RESIDUE),
    how: 'from the volume inside the contour at about 0.81 Da per cubic angstrom '
      + 'and 110 Da per residue -- an estimate good to a few tens of percent, '
      + 'and the right way to size a design against a deposited map',
  };
  reply.fraction_of_box = round(envelope.voxels / map.voxelCount, 5);

  // A structure to compare, if one was sent: does it fill this envelope?
  if (request.structure && String(request.structure.text || '').trim()) {
    const structure = parse(request);
    reply.fit = fitToDensity(map, level, structure);
  }
  return reply;
};

/**
 * How much of a structure sits inside the contour, and how much of the
 * contour it accounts for. Two numbers rather than one, because they fail
 * differently: a small domain inside a big envelope scores perfectly on the
 * first and badly on the second, and that is the interesting case.
 */
function fitToDensity(map, level, structure) {
  let inside = 0;
  let outside = 0;
  const counted = structure.atomCount;
  for (let n = 0; n < counted; n++) {
    const i = Math.round((structure.x[n] - map.origin[0]) / map.voxel[0]);
    const j = Math.round((structure.y[n] - map.origin[1]) / map.voxel[1]);
    const k = Math.round((structure.z[n] - map.origin[2]) / map.voxel[2]);
    if (i < 0 || j < 0 || k < 0 || i >= map.nx || j >= map.ny || k >= map.nz) {
      outside++;
      continue;
    }
    if (map.field[(k * map.ny + j) * map.nx + i] >= level) inside++;
  }
  const covered = counted ? inside / counted : 0;
  return {
    atoms: counted,
    inside,
    outside_the_box: outside,
    atoms_in_density: round(covered, 3),
    note: covered < 0.1
      ? 'almost nothing lands inside -- the two are not in the same frame. A '
        + 'deposited map and a PDB entry share one only when the model was '
        + 'fitted to that map; a design built elsewhere has to be placed first.'
      : 'the fraction of atoms sitting on density above the contour',
  };
}

const ONE_LETTER = {
  ALA: 'A', ARG: 'R', ASN: 'N', ASP: 'D', CYS: 'C', GLN: 'Q', GLU: 'E', GLY: 'G',
  HIS: 'H', ILE: 'I', LEU: 'L', LYS: 'K', MET: 'M', PHE: 'F', PRO: 'P', SER: 'S',
  THR: 'T', TRP: 'W', TYR: 'Y', VAL: 'V', MSE: 'M', SEC: 'U', PYL: 'O',
  DA: 'a', DC: 'c', DG: 'g', DT: 't', A: 'a', C: 'c', G: 'g', U: 'u',
};

function sequenceOf(residues) {
  return residues.map((res) => ONE_LETTER[res.name.toUpperCase()] || 'X').join('');
}


/* ------------------------------------------------- measuring, and the record

   `measure` is the geometry half of the server's `analyse_structure`, moved
   here for the same reason everything else is: the page has no Python to ask.
   The numbers are computed the way `proteincad/analysis.py` computes them --
   same mass table, same rounding, same keys -- so a campaign that measured a
   ring on a laptop and one that measured it on the website get the same
   answer, and `tools/check_agent.mjs` asserts that against the Python.        */

/** Atomic masses, from proteincad/structure.py. Carbon for anything unlisted. */
const MASSES = {
  H: 1.008, C: 12.011, N: 14.007, O: 15.999, P: 30.974, S: 32.06,
  SE: 78.97, FE: 55.845, ZN: 65.38, MG: 24.305, CA: 40.078,
  NA: 22.990, K: 39.098, CL: 35.45, MN: 54.938, CU: 63.546,
};

/** Centre of mass, radius of gyration, extent and composition. */
export function geometryOf(structure) {
  const count = structure.atomCount;
  if (!count) return { count: 0 };

  const symbols = new Array(count);
  const masses = new Float64Array(count);
  let total = 0;
  for (let i = 0; i < count; i += 1) {
    const symbol = (elementSymbol(structure.element[i]) || 'C').toUpperCase();
    symbols[i] = symbol;
    const mass = MASSES[symbol] === undefined ? 12.0 : MASSES[symbol];
    masses[i] = mass;
    total += mass;
  }

  let cx = 0; let cy = 0; let cz = 0;
  for (let i = 0; i < count; i += 1) {
    cx += masses[i] * structure.x[i];
    cy += masses[i] * structure.y[i];
    cz += masses[i] * structure.z[i];
  }
  cx /= total; cy /= total; cz /= total;

  let inertia = 0;
  for (let i = 0; i < count; i += 1) {
    const dx = structure.x[i] - cx;
    const dy = structure.y[i] - cy;
    const dz = structure.z[i] - cz;
    inertia += masses[i] * (dx * dx + dy * dy + dz * dz);
  }

  const composition = {};
  for (const symbol of symbols) composition[symbol] = (composition[symbol] || 0) + 1;
  const ordered = {};
  for (const [key, value] of Object.entries(composition).sort((a, b) => b[1] - a[1])) {
    ordered[key] = value;
  }

  const span = (array) => {
    let lo = Infinity; let hi = -Infinity;
    for (let i = 0; i < count; i += 1) {
      if (array[i] < lo) lo = array[i];
      if (array[i] > hi) hi = array[i];
    }
    return [lo, hi];
  };
  const [xlo, xhi] = span(structure.x);
  const [ylo, yhi] = span(structure.y);
  const [zlo, zhi] = span(structure.z);

  return {
    count,
    centre_of_mass: [round(cx, 3), round(cy, 3), round(cz, 3)],
    radius_of_gyration: round(Math.sqrt(inertia / total), 3),
    molecular_weight: round(total, 1),
    extent: [round(xhi - xlo, 2), round(yhi - ylo, 2), round(zhi - zlo, 2)],
    bounds: {
      min: [round(xlo, 2), round(ylo, 2), round(zlo, 2)],
      max: [round(xhi, 2), round(yhi, 2), round(zhi, 2)],
    },
    composition: ordered,
  };
}

ACTIONS.measure = (request) => {
  const structure = parse(request);
  if (!structure.atomCount) throw new Fault(`${request.structure.name} has no atoms in it`);
  const reply = { ...ACTIONS.summary(request), geometry: geometryOf(structure) };
  const named = (value) => value !== undefined && value !== null && value !== '';
  if (named(request.against) && !named(request.split)) {
    throw new Fault('`against` is the other lobe of a split, so it needs `split`, the first one');
  }
  if (named(request.split)) {
    reply.architecture = architectureOf(structure, request.split, named(request.against)
      ? request.against : null);
  }
  return reply;
};

/**
 * Are these two parts of one structure separate lobes, or one interdigitated body?
 *
 * `lobes` is the test, and until now it was reachable only through
 * `compare_states` with `hold_still`, which needs two states -- so a design had
 * to be built, and then a second state had to be made, before anyone could ask
 * whether the architecture asked for was ever built. It is a question about ONE
 * backbone. A latch, an interface and a soft mode are all computed from whatever
 * selection they are given, and a single bundle with a line drawn through the
 * middle of it will report every one of them; this is what says the line was
 * drawn through one body.
 *
 * `split` is one lobe; the other is everything else that is polymer, or
 * `against` when it is named -- which is what a design with a linker wants,
 * since a stretch of linker belongs to neither lobe and drags the centre of
 * whichever one it is counted in. Polymer only, so a ligand does not move a
 * centre. The fields are the ones `compare_states` calls `architecture`.
 */
function architectureOf(structure, split, against) {
  const polymer = (index) => {
    const kind = structure.residues[index].kind;
    return kind === Kind.PROTEIN || kind === Kind.NUCLEIC;
  };
  const first = partOf(structure, split, 'split');
  const held = first.residues.filter(polymer);
  if (!held.length) {
    throw new Fault(`\`split\` (${first.label}) has no protein or nucleic acid in it, and a lobe `
      + 'is a part of the polymer');
  }
  const inFirst = new Set(held);

  let other;
  let otherLabel = 'everything else that is polymer';
  if (against) {
    const second = partOf(structure, against, 'against');
    other = second.residues.filter(polymer);
    if (!other.length) {
      throw new Fault(`\`against\` (${second.label}) has no protein or nucleic acid in it`);
    }
    const shared = other.filter((index) => inFirst.has(index));
    if (shared.length) {
      throw new Fault(`\`split\` and \`against\` share ${shared.length} residue`
        + `${shared.length > 1 ? 's' : ''}, and a residue is in one lobe or the other. `
        + 'Name two parts that do not overlap.');
    }
    otherLabel = second.label;
  } else {
    other = [];
    structure.residues.forEach((_, index) => {
      if (polymer(index) && !inFirst.has(index)) other.push(index);
    });
    if (!other.length) {
      throw new Fault(`\`split\` (${first.label}) is all of the polymer, so there is nothing `
        + 'left for it to be separate from. Name the part that is one lobe.');
    }
  }

  let pairing;
  try {
    pairing = pairStructures(structure, structure);
  } catch (error) {
    if (error instanceof MorphError) throw new Fault(error.message);
    throw error;
  }
  const keep = new Set([...held, ...other]);
  const shape = lobes(structure, { residues: pairing.residues.filter((e) => keep.has(e.index)),
    atoms: pairing.atoms }, held);
  if (!shape) {
    throw new Fault('a lobe needs at least three atoms, and one of these has fewer');
  }
  const reach = round(0.9 * (shape.held_radius + shape.moving_radius), 2);
  return {
    split: first.label,
    against: otherLabel,
    read_as: first.how,
    held_residues: held.length,
    other_residues: other.length,
    separation: shape.separation,
    held_radius: shape.held_radius,
    moving_radius: shape.moving_radius,
    separate: shape.separate,
    must_exceed: reach,
    reads_as: shape.separate
      ? `two lobes: the centres are ${shape.separation} A apart, which is more than the `
        + `${reach} A (0.9 of the two radii of gyration added) that two bodies touching at one `
        + 'face would have, so these are separate bodies and a hinge between them is a hinge '
        + 'between two things'
      : `one body: the centres are only ${shape.separation} A apart, under the ${reach} A `
        + '(0.9 of the two radii of gyration added) that two bodies touching at one face would '
        + 'have. The two parts are inside each other, so a latch, an interface or a soft mode '
        + 'between them is a line drawn through a single body -- the two-lobe architecture '
        + 'was not built, whatever it was meant to be',
    note: '`held_radius` is the radius of gyration of `split` and `moving_radius` that of the '
      + 'other part -- the names `compare_states` gives `architecture`, kept so the two '
      + 'read the same. Polymer atoms only, from this one structure.',
  };
}

/* ===================================================== a known conformational
   shift: the other deposited state, and what moved between the two

   `compare_states` is the tool for two files of a DESIGN whose core the caller
   can name. These three are for two deposits of a REAL protein, where none of
   that holds: two entries of one enzyme rarely agree on numbering, nobody
   reading 4AKE knows the core is 1-29+68-117+161-214, and a straight line
   between two crystal structures takes every atom through a chord instead of an
   arc. So the residues are paired by sequence, the rigid parts are found rather
   than given, and each one is carried along its own screw axis.

   docs/conformational-shift.md is the long form, including the part that every
   reply has to carry: this is an interpolation between two measured endpoints.
   Not a trajectory, no timescale, no barrier, no order of events. The picture
   is persuasive and the number alone never carries the caveat, so the caveat is
   in the reply and not only in the prose.

   Nothing here fetches. The curated table and the sequence search arrive in the
   request already answered -- the page has `fetch`, the server has `urllib`,
   and this module has neither -- exactly as `stereochemistry` takes the state
   of backends it cannot run itself.                                          */

/** Said in every reply of all three tools, because the picture persuades. */
export const SHIFT_IS_NOT_A_TRAJECTORY =
  'this is an interpolation between two measured endpoints, with the rigid parts kept rigid. '
  + 'Every frame between 0 and 1 is a geometric construction. It is NOT a trajectory, a free '
  + 'energy, a mechanism or a statement that the protein passes through these conformations: '
  + 'there is no barrier here, no order of events and no timescale. A real transition may go '
  + 'round another way, pass through an intermediate neither endpoint shows, or need a partial '
  + 'unfolding, and nothing here would know. Report the angle between the two deposits; do not '
  + 'report how it opens.';

/** What a curated row says about one state, trimmed to what a model needs. */
function stateRow(state) {
  return {
    pdb_id: normalizeId(state.pdb_id),
    chain: state.chain || null,
    label: state.label || '',
    ligand: state.ligand || null,
    note: state.note || '',
  };
}

/**
 * What else this protein has been caught in.
 *
 * Two answers, in this order: the curated table, which carries the mechanism in
 * one sentence, the chain to compare and a published number where one is
 * verified; then every deposited entry of the same sequence, which says only
 * that it is the same protein. Which of those is a different CONFORMATION is not
 * known from the sequence -- it takes a pairing and a superposition, which is
 * `conformational_shift`.
 *
 * "There is no other state deposited" is an ANSWER and is said in `answer`,
 * because a hopeful caller handed an empty list reports nothing at all.
 */
ACTIONS.other_states = (request) => {
  const id = normalizeId(request.id || '');
  const table = request.known === undefined || request.known === null
    ? undefined : request.known;
  const searched = Array.isArray(request.searched) ? request.searched : null;
  const search = String(request.search || (searched ? 'done' : 'not asked'));
  if (!id && !searched) {
    throw new Fault('`other_states` needs the PDB id of the state you have, or the sequence of '
      + 'a structure to search with. It was given neither.');
  }

  const curated = knownPartners(id, table).map((row) => ({
    entry: row.entry.id,
    protein: row.entry.protein,
    organism: row.entry.organism || '',
    mechanism: row.entry.mechanism || '',
    this_state: stateRow(row.state),
    partners: row.partners.map(stateRow),
    hold_still: row.entry.hold_still || null,
    published: row.entry.published || null,
    source: row.entry.source || '',
    summary: describeKnown(row.entry),
  }));

  const others = (searched || []).filter((hit) => !hit.is_query);
  const sameSequence = (searched || []).map((hit) => ({
    ...hit,
    state: hit.is_query
      ? 'this is the entry the sequence came from'
      : 'same sequence, state unknown until paired',
  }));

  const offered = [];
  for (const row of curated) {
    for (const partner of row.partners) offered.push(partner.pdb_id);
  }
  for (const hit of others) if (!offered.includes(hit.pdb_id)) offered.push(hit.pdb_id);

  const sentences = [];
  if (curated.length) {
    for (const row of curated) {
      sentences.push(`${row.this_state.pdb_id} is in the curated table as the `
        + `${row.this_state.label || 'first'} state of ${row.protein}`
        + `${row.organism ? ` (${row.organism})` : ''}. `
        + (row.partners.length
          ? `The other deposited state${row.partners.length > 1 ? 's' : ''}: `
            + `${row.partners.map((p) => `${p.pdb_id} ${p.label}`
              + `${p.chain ? ` (chain ${p.chain})` : ''}`).join(', ')}.`
          : 'The table names no second state for it.')
        + ` ${row.mechanism}`
        + (row.published && row.published.value
          ? ` Published: ${row.published.what} is ${row.published.value}.`
          : ' No published number is recorded for this pair here.'));
    }
  } else if (id) {
    const counted = listKnown(table).length;
    sentences.push(`${id} is not one of the ${counted || 'curated'} `
      + 'proteins in the curated table, which is not a statement about the protein -- the table '
      + 'is a short list of textbook pairs, not a survey of the PDB.');
  }
  if (search === 'not asked') {
    sentences.push('The RCSB was not searched for other entries of this sequence; ask again with '
      + '`search: true` to look.');
  } else if (search !== 'done') {
    sentences.push(`The RCSB sequence search did not run: ${search}. The curated answer above, `
      + 'if any, stands on its own.');
  } else {
    sentences.push(describePartners(searched, { of: id }));
  }
  if (!curated.length && search === 'done' && !others.length) {
    sentences.push('So: there is no other state deposited that this build can find. That is the '
      + 'answer, not a failure -- say it rather than reporting nothing.');
  }

  return {
    id: id || null,
    curated,
    same_sequence: sameSequence,
    searched: search,
    offered,
    answer: sentences.join(' '),
    next: offered.length
      ? `\`conformational_shift\` with \`from: "${id || 'the state you have'}"\` and `
        + `\`to: "${offered[0]}"\` pairs the two and measures what moved. A curated row's `
        + '`chain` is the chain to compare: pass it as `chains`, because two states are '
        + 'sometimes two chains of ONE deposit.'
      : 'Nothing to compare: there is no second state to pass to `conformational_shift`.',
    not_a_trajectory: SHIFT_IS_NOT_A_TRAJECTORY,
  };
};

/**
 * Pair two states, find the rigid parts, and get a path between them.
 *
 * The decisions here are app.js's `setMorph` decisions, in the same order and
 * for the same reasons, so the agent and the panel cannot report two different
 * answers for one pair:
 *
 *   1. Residues are paired by sequence alignment, with the crystallographic
 *      copies collapsed (4AKE against 1ANK is 7.2 Å of hinge over one copy and
 *      22.3 Å of crystal packing over both), unless `chains` names which to
 *      compare or `pair_by: 'number'` asks for the old path.
 *   2. What holds still is `hold_still` if it was named, else the largest rigid
 *      part that was FOUND. The pairing is then superposed again on it, because
 *      every displacement below is measured in that frame.
 *   3. Both paths are built -- the screw and the straight line -- so the claim
 *      that one is better is a difference of two numbers.
 *
 * The decomposition is not recomputed after the second superposition: it reads
 * internal distances and does its own fit on the reference, so no superposition
 * changes it. Checked, not assumed.
 */
function shiftFrom(request) {
  if (!request.from || !request.to) {
    throw new Fault('`from` and `to` are the two states, each as a structure');
  }
  const from = parse({ structure: request.from });
  const to = parse({ structure: request.to });

  const want = String(request.pair_by || 'auto');
  if (want !== 'auto' && want !== 'sequence' && want !== 'number') {
    throw new Fault(`\`pair_by\` is 'auto' (default), 'sequence' or 'number', not `
      + `${JSON.stringify(request.pair_by)}`);
  }

  let only = null;
  if (request.chains !== undefined && request.chains !== null && request.chains !== '') {
    if (typeof request.chains !== 'object' || Array.isArray(request.chains)) {
      throw new Fault('`chains` is `{from: "A", to: "A"}` -- which chain of each state to '
        + 'compare, not a list');
    }
    const a = request.chains.from === undefined || request.chains.from === null
      ? null : String(request.chains.from).trim();
    const b = request.chains.to === undefined || request.chains.to === null
      ? null : String(request.chains.to).trim();
    if (a || b) only = { from: a || null, to: b || null };
  }

  let matched = null;
  let pairs = null;
  let pairingProblem = '';
  if (want !== 'number') {
    try {
      const all = matchChains(from, to, only ? { only } : {});
      // Collapsing copies is for two deposits of one molecule. A request that
      // names the chains has already said which copy it means.
      const kept = only ? all : representativeChains(from, all);
      if (kept && kept.pairs && kept.pairs.length) {
        matched = kept;
        pairs = kept.pairs;
      } else {
        pairingProblem = (kept && kept.note) || 'no chain pair could be aligned';
      }
    } catch (error) {
      if (!(error instanceof AlignError)) throw error;
      pairingProblem = error.message;
    }
    // Asked for by name, so a failure is the answer rather than something to
    // work around quietly: pairing two states by number when the sequence
    // alignment was refused is how "it barely moves" gets reported.
    //
    // `chains` counts as asking by name. A chain that is not in the file --
    // `{from: 'Z'}` on a structure with A and B -- otherwise fell through to
    // the number path, paired all 428 residues of both copies, and left the
    // reason in a warning under an answer that looked like an answer. A
    // selection that matches nothing is a mistake to show, not to route round.
    if (!pairs && (want === 'sequence' || only)) {
      throw new Fault(only && pairingProblem
        ? `${pairingProblem} \`chains\` named which chains to compare, so this is refused `
          + 'rather than paired some other way.'
        : pairingProblem);
    }
  }

  let pairing;
  try {
    pairing = pairStructures(from, to, { pairs });
  } catch (error) {
    if (!(error instanceof MorphError)) throw error;
    throw new Fault(pairingProblem
      ? `${error.message} The sequence alignment was refused first: ${pairingProblem}`
      : error.message);
  }

  let decomposition = null;
  let domainProblem = '';
  try {
    decomposition = findDomains(from, to, pairing, request.domains || {});
  } catch (error) {
    if (!(error instanceof DomainError)) throw error;
    domainProblem = error.message;
  }

  let held = null;
  let heldLabel = 'every paired atom';
  let heldAutomatically = false;
  if (request.hold_still) {
    const part = partOf(from, request.hold_still, 'hold_still');
    held = part.residues;
    heldLabel = part.label;
  } else if (decomposition && decomposition.domains.length) {
    const reference = decomposition.domains.find((d) => d.id === decomposition.reference)
      || decomposition.domains[0];
    if (reference && reference.residues.length >= 3) {
      held = reference.residues;
      heldLabel = `${reference.name}, found rather than named (${reference.ranges})`;
      heldAutomatically = true;
    }
  }
  if (held) pairing = pairStructures(from, to, { pairs, on: held });

  return {
    from,
    to,
    matched,
    pairing,
    decomposition,
    held,
    heldLabel,
    heldAutomatically,
    problems: [pairingProblem, domainProblem].filter(Boolean),
  };
}

/**
 * What a copy that rode along does to the path's clash count.
 *
 * `transitionQuality` scans the whole frame, and the whole frame includes the
 * crystallographic copies that were deliberately NOT compared: they ride
 * rigidly with the reference part, so a lid that swings in the compared copy
 * swings into a copy that did not move. On 4AKE against 1ANK the worst
 * overlaps in the midpoint frame are exactly those A-to-B pairs. The number is
 * still reported -- dropping it would be worse -- but it is an upper bound and
 * says so, because a few hundred new clashes read as the hinge's own cost is a
 * claim about the protein that nothing here supports.
 */
const CLASHES_INCLUDE_COPIES =
  'the clash counts reported here are an upper bound: the quality scan covers every atom of the '
  + 'frame, including the crystallographic copies that were set aside and therefore ride along '
  + 'rigidly, so a part that swings in the compared copy swings into a copy that did not move. '
  + 'Those contacts are a property of carrying an uncompared copy, not of the shift. The Calpha '
  + 'and peptide numbers are unaffected: they are bonds within one chain.';

/** The chain ids a structure has, each once, in file order. */
function chainIdsIn(structure) {
  return [...new Set(structure.chains.map((chain) => chain.id))];
}

/** How the two were paired, as a block both tools return. */
function pairedBlock(built) {
  const { matched, pairing } = built;
  return {
    residues: pairing.paired_residues,
    atoms: pairing.paired_atoms,
    by: pairing.paired_by,
    identity: matched ? round(matched.identity, 4) : null,
    chain_pairs: matched
      ? matched.chains.map((entry) => ({
        from: entry.from_id,
        to: entry.to_id,
        identity: round(entry.identity, 4),
        aligned: entry.aligned,
      }))
      : null,
    copies_set_aside: matched && matched.copies
      ? matched.copies.map((entry) => `${entry.from_id}->${entry.to_id}`)
      : [],
    unmatched_chains: matched
      ? { from: matched.unmatched_from || [], to: matched.unmatched_to || [] }
      : null,
    // Counts, and a handful of names. The whole list is forty labels of a
    // crystallographic copy that was deliberately set aside -- noise in a
    // model's context, and it reads as a failure to pair rather than as a
    // choice that was made and reported one line above.
    unpaired_residues: {
      from_count: pairing.unpaired.from_count,
      to_count: pairing.unpaired.to_count,
      from: pairing.unpaired.from.slice(0, 6),
      to: pairing.unpaired.to.slice(0, 6),
      why: matched && matched.copies && matched.copies.length
        ? 'mostly the copy set aside above; the rest are residues one state is missing'
        : 'residues one state has and the other does not: a disordered loop, a tag, a ligand',
    },
    different_residue_names: pairing.renamed,
    note: matched
      ? matched.note || 'every chain of the first state was aligned against every chain of the '
        + 'second and the best-scoring pairs taken.'
      : 'paired by chain and residue number, which is the old path: two entries of one protein '
        + 'rarely agree on numbering, so check `residues` above before reading any number below.',
  };
}

ACTIONS.conformational_shift = (request) => {
  const built = shiftFrom(request);
  const { from, to, pairing, decomposition } = built;

  let path = null;
  let pathProblem = '';
  if (decomposition) {
    try {
      path = compareMethods(from, to, pairing, decomposition);
    } catch (error) {
      if (!(error instanceof TransitionError)) throw error;
      pathProblem = error.message;
    }
  }

  const biggest = decomposition && decomposition.motions.length
    ? decomposition.motions.reduce((a, b) => (b.displacement > a.displacement ? b : a))
    : null;
  const nameOfDomain = (id) => {
    const found = decomposition.domains.find((d) => d.id === id);
    return found ? found.name : `domain ${id}`;
  };

  const verdict = [];
  if (!decomposition) {
    verdict.push('No rigid parts could be found, so there is no domain motion to report: '
      + `${built.problems.join(' ') || 'findDomains refused this pair.'}`);
  } else if (!decomposition.motions.length) {
    verdict.push(`One rigid part only (${decomposition.domains.length} domain`
      + `${decomposition.domains.length === 1 ? '' : 's'}), so these two states differ by a `
      + 'rigid-body placement or by nothing at all. That is a legitimate answer and not a '
      + 'failure to find a hinge.');
  } else {
    verdict.push(`${nameOfDomain(biggest.domain)} moves most: it is carried through `
      + `${biggest.rotation}\u00b0 about its own screw axis, with ${biggest.screw} \u00c5 of `
      + `slide along that axis, and its centre moves ${Math.abs(biggest.closure)} \u00c5 `
      + `${biggest.closure < 0 ? 'closer to' : 'further from'} ${nameOfDomain(decomposition.reference)}`
      + `. Its own fit between the two states is ${biggest.fit_rmsd} \u00c5, so it was `
      + `${biggest.fit_rmsd < 1 ? 'carried rather than reshaped' : 'reshaped as well as carried, '
        + 'and the single angle is that much of an approximation'}.`);
    verdict.push(`${decomposition.hinges.length
      ? `The residues between the parts -- ${decomposition.hinges.map((h) => h.label).join('; ')} -- `
        + 'are where the chain bends.'
      : 'No hinge residues: these domains abut directly along the chain, which is a legitimate '
        + 'answer and not a missing result.'}`);
  }
  if (path) verdict.push(path.verdict);
  if (pathProblem) verdict.push(`No path could be built: ${pathProblem}`);
  verdict.push('An angle between two deposits is a fact about those two deposits. It is not a '
    + 'stroke, a step or a rate.');

  return {
    // Distinct chain ids, not chain entries: a polymer split by its waters is
    // three entries of chain A and one chain, and a count of entries reads as a
    // structure with more in it than it has.
    from: { name: from.name, chains: chainIdsIn(from), residues: from.residues.length },
    to: { name: to.name, chains: chainIdsIn(to), residues: to.residues.length },
    paired: pairedBlock(built),
    held_still: {
      what: built.heldLabel,
      residues: built.held ? built.held.length : pairing.paired_residues,
      found_rather_than_named: built.heldAutomatically,
      note: built.heldAutomatically
        ? 'nobody named the part that holds still; the largest rigid part was found and every '
          + 'displacement below is measured after superposing on it. Name `hold_still` to '
          + 'measure in some other frame.'
        : 'displacements below are measured after superposing on this, so they are motion '
          + 'rather than a difference of frames.',
    },
    rmsd_over_held: pairing.rmsd,
    rmsd_over_all: pairing.rmsd_all,
    moves_most: pairing.max_displacement,
    domains: decomposition
      ? decomposition.domains.map((domain) => ({
        id: domain.id,
        name: domain.name,
        size: domain.size,
        ranges: domain.ranges,
        fit_rmsd: domain.fit_rmsd,
        gyration: domain.gyration,
        is_reference: domain.id === decomposition.reference,
      }))
      : [],
    reference: decomposition ? decomposition.reference : null,
    motions: decomposition
      ? decomposition.motions.map((motion) => ({ ...motion, domain_name: nameOfDomain(motion.domain) }))
      : [],
    hinges: decomposition ? decomposition.hinges : [],
    linker_residues: decomposition ? decomposition.linker.length : 0,
    unassigned: decomposition ? decomposition.unassigned : null,
    domain_method: decomposition ? decomposition.method : null,
    thresholds: decomposition ? decomposition.thresholds : null,
    warnings: [
      ...(decomposition ? decomposition.warnings : []),
      ...built.problems,
      ...(path && built.matched && built.matched.copies && built.matched.copies.length
        ? [CLASHES_INCLUDE_COPIES] : []),
    ],
    path: path
      ? { screw: path.screw, linear: path.linear, verdict: path.verdict }
      : null,
    verdict: verdict.join(' '),
    how_to_see_it: 'the viewer draws this pair as a slider with a Play button -- Motion tab, '
      + '"Conformational shift" -- which is the form a person should be given. `shift_frame` '
      + 'writes one intermediate frame as a file, for a tool that takes a structure.',
    not_a_trajectory: SHIFT_IS_NOT_A_TRAJECTORY,
  };
};

ACTIONS.shift_frame = (request) => {
  const fraction = Number(request.fraction);
  if (!(fraction >= 0 && fraction <= 1)) {
    throw new Fault('`fraction` is where along the path to write a frame: 0 is the `from` state '
      + 'as deposited, 1 is the `to` state, 0.5 is the midpoint. It is not a time and not a '
      + 'reaction coordinate.');
  }
  const method = request.method === undefined || request.method === null || request.method === ''
    ? 'screw' : String(request.method);
  if (method !== 'screw' && method !== 'linear') {
    throw new Fault(`\`method\` is 'screw' (default: each rigid part along its own axis) or `
      + `'linear' (the straight line, for comparison), not ${JSON.stringify(request.method)}`);
  }

  const built = shiftFrom(request);
  const { from, to, pairing, decomposition } = built;
  if (!decomposition) {
    throw new Fault('no rigid parts could be found in this pair, so there is no path to take a '
      + `frame from${built.problems.length ? `: ${built.problems.join(' ')}` : ''}. `
      + '`conformational_shift` reports what it could and could not work out.');
  }

  let transition;
  try {
    transition = buildTransition(from, to, pairing, decomposition, { method });
  } catch (error) {
    if (!(error instanceof TransitionError)) throw error;
    throw new Fault(error.message);
  }
  const frame = frameAt(transition, fraction);
  const quality = transitionQuality(transition, [fraction]);

  // The frame's coordinates, in the structure this request parsed: `parse`
  // builds a fresh one per call, so nothing the caller holds is written over.
  from.x.set(frame.x);
  from.y.set(frame.y);
  from.z.set(frame.z);

  const title = `proteinCAD conformational shift ${from.name} -> ${to.name} at `
    + `fraction ${frame.fraction} (${method})`;
  const pdb = `${remarkLines(`${SHIFT_IS_NOT_A_TRAJECTORY} Endpoints: ${from.name} and `
    + `${to.name}; fraction ${frame.fraction}; path ${method}.`)}\n`
    + writePDB([{ structure: from, mask: null, matrix: null }], { title });

  return {
    pdb,
    fraction: frame.fraction,
    method,
    atoms: transition.atom_count,
    from: from.name,
    to: to.name,
    paired: pairedBlock(built),
    held_still: built.heldLabel,
    domains: decomposition.domains.length,
    quality_at_this_frame: quality,
    // Every atom of the FROM state is in the file, including anything that was
    // not compared: a crystallographic copy set aside, a ligand, the waters.
    // Those ride rigidly with the reference part, which is the only defensible
    // place to put something there is no information about -- and is counted
    // here rather than left for somebody to discover by scoring it.
    chains_in_file: chainIdsIn(from),
    rode_along_rigidly: transition.carried_residues,
    blended_linker_residues: transition.linker_residues,
    interpolated_atom_by_atom: transition.remainder_rmsd,
    warnings: [
      ...decomposition.warnings,
      ...built.problems,
      ...(transition.warnings || []),
      ...(built.matched && built.matched.copies && built.matched.copies.length
        ? [CLASHES_INCLUDE_COPIES] : []),
    ],
    how_to_read: 'measuring this file tells you about the construction, not about the protein. '
      + 'A clash or a strained bond at fraction 0.5 is a property of the interpolation between '
      + 'two crystal structures; it is not an energy barrier, and no protein is claimed to have '
      + 'this shape. At fraction 0 and 1 the file IS a measured structure (carried into the '
      + 'other state\'s frame), and those two are the ones worth scoring. Anything in the file '
      + 'that was not compared -- a crystallographic copy set aside, a ligand, the waters -- '
      + 'rides rigidly with the part that holds still: it is in the file, and it is not a '
      + 'result, and a clash between it and the part that moved is an artefact of carrying it. '
      + '`crop_structure` on this file keeps only the chains that were compared.',
    not_a_trajectory: SHIFT_IS_NOT_A_TRAJECTORY,
  };
};

/** One long sentence as PDB REMARK records, so the file carries its own caveat. */
function remarkLines(text) {
  const words = String(text).split(/\s+/).filter(Boolean);
  const lines = [];
  let current = '';
  for (const word of words) {
    if (current && `${current} ${word}`.length > 68) {
      lines.push(`REMARK 400 ${current}`);
      current = word;
    } else {
      current = current ? `${current} ${word}` : word;
    }
  }
  if (current) lines.push(`REMARK 400 ${current}`);
  return lines.join('\n');
}

/**
 * Read a sampled ensemble: the spread, the clusters, the distance to the
 * designed state, and the control.
 *
 * `samples` is either a list of `{name, structure}` or ONE `{name, structure}`
 * holding a multi-model PDB, which is what a BioEmu run comes back as. The
 * same two spellings for `control`.
 *
 * The arithmetic is `web/src/core/ensemble.js` and nothing here duplicates it;
 * this is the part that turns files into structures and refusals into
 * sentences. What the numbers are NOT is in the reply rather than here, in
 * `not_md` and in `control.verdict`, because the picture is persuasive and the
 * number alone never carries the caveat.
 */
ACTIONS.ensemble_summary = (request) => {
  const readSet = (given, what) => {
    if (!given) return [];
    const list = Array.isArray(given) ? given : [given];
    const out = [];
    for (let index = 0; index < list.length; index++) {
      const entry = list[index] || {};
      const name = String(entry.name || `${what}-${index + 1}`);
      const text = String((entry.structure && entry.structure.text) || '');
      if (!text.trim()) throw new Fault(`${what} ${name} has no structure text.`);
      // One file with MODEL records in it is the ensemble; one without is one
      // sample of it. Both spellings arrive, so both are read.
      if (/^MODEL /m.test(text)) {
        for (const piece of splitModels(text)) {
          out.push({
            name: list.length > 1 ? `${name}#${piece.model}` : `model ${piece.model}`,
            structure: parseStructure(piece.text, `${name}-${piece.model}.pdb`),
          });
        }
      } else {
        out.push({ name, structure: parseStructure(text, `${name}.pdb`) });
      }
    }
    return out;
  };

  const reference = request.reference && request.reference.structure
    ? {
      name: String(request.reference.name || 'reference'),
      what: request.reference.what ? String(request.reference.what) : undefined,
      structure: parse({ structure: request.reference.structure }),
    }
    : null;
  const options = {
    reference,
    cluster_rmsd: Number.isFinite(request.cluster_rmsd) ? request.cluster_rmsd : undefined,
    near_rmsd: Number.isFinite(request.near_rmsd) ? request.near_rmsd : undefined,
  };
  for (const key of ['cluster_rmsd', 'near_rmsd']) {
    if (options[key] === undefined) delete options[key];
    else if (options[key] <= 0 || options[key] > 25) {
      throw new Fault(`\`${key}\` is ${options[key]} \u00c5. It is an RMSD cutoff between `
        + 'samples of one protein; outside 0 to 25 it is either every sample in one group or '
        + 'each in its own.');
    }
  }

  try {
    const samples = readSet(request.samples, 'sample');
    const design = summariseEnsemble(samples, options);
    const controlSamples = readSet(request.control, 'control');
    const controlSummary = controlSamples.length
      ? summariseEnsemble(controlSamples, {
        ...options,
        reference: request.control_reference && request.control_reference.structure
          ? {
            name: String(request.control_reference.name || 'control reference'),
            structure: parse({ structure: request.control_reference.structure }),
          }
          : reference,
      })
      : null;
    return {
      ...design,
      control: compareEnsembles(design, controlSummary, { control_is: request.control_is }),
      control_summary: controlSummary || undefined,
    };
  } catch (error) {
    if (error instanceof EnsembleError || error instanceof MorphError) {
      throw new Fault(error.message);
    }
    throw error;
  }
};

/* ------------------------------------------------- softening a lid interface

   A dial for how hard a mobile segment is stuck to the part it sits on, read
   off ONE structure, as a series rather than as a single number.

   Where it comes from. Chang & Polizzi (bioRxiv preprint, 2026,
   10.64898/2026.08.03.742366) built de novo binders for exatecan in which a
   marginally stable "lid" orders only when it bridges the bound drug, and they
   weakened the lid-base interface two ways. A hydrophobic-to-polar
   substitution: "a single polar mutation in the interface can sufficiently
   shift the lid's conformational equilibrium and quicken the on-rate"
   (Met93->Glu). And truncation: "A series of truncations, which remove 0, 8, 11
   or 14 residues from the C-terminus of circularly-permuted d6.4,
   systematically tunes interface strength", the permutation chosen so the
   truncated end sits far from the ligand.

   WHAT THIS IS NOT. Their evidence is bench kinetics -- on-rates, Kd. Nothing
   here predicts a rate, a Kd, a ddG, or whether anything switches. What is
   measured is geometry on the file as it stands: how much surface the two parts
   bury against each other, how many atoms touch, and where the buried grease
   is. It is a PROXY for interface strength, and the only claim it can carry is
   an ordering between variants of one design measured the same way.

   Two choices worth stating, because they change the number:

     - The ligand, the ions and the waters are left out of the surface
       altogether, so the area reported is the APO lid-base interface. That is
       the interaction the paper weakened; with the drug in, a lid that touches
       the base only through the ligand would read as stuck to it.
     - A truncation is modelled by DELETING atoms, not by rebuilding anything.
       Nothing relaxes, no side chain is re-placed, and the residues that remain
       keep the coordinates the file gave them. That is exactly what sasa.js is
       built for -- coordinates fixed, membership varying -- and it is why the
       series costs two surface evaluations per rung instead of a prediction.   */

/** Side chains this dial will offer to make polar. Glycine has none; proline is backbone. */
const APOLAR_SIDE_CHAINS = new Set(['ALA', 'VAL', 'LEU', 'ILE', 'MET', 'PHE', 'TRP', 'TYR', 'CYS']);

/** The paper's own rungs. A default, not a law: pass `truncate` to choose others. */
const TRUNCATION_SERIES = [0, 8, 11, 14];

/**
 * The atoms of two parts, renumbered into one surface, with the chain's own
 * continuation left out.
 *
 * `skip_adjacent` matters more here than it does for a contact count. Two parts
 * cut out of one chain are joined by a peptide bond, and the residue on the far
 * side of that bond buries a large part of the first residue of the segment --
 * which is the chain continuing, not the lid resting on the base. Those
 * residues are dropped from the surface entirely rather than merely uncounted:
 * absent, they occlude nothing in either term and cancel out of the difference
 * exactly. Present but uncounted, they would not.
 */
function softeningParts(structure, segment, base, skip) {
  const segSet = new Set(segment);
  const dropped = [];
  const keptBase = [];
  for (const b of base) {
    const close = segment.some((s) => structure.residues[b].chainIndex
      === structure.residues[s].chainIndex && Math.abs(b - s) <= skip);
    if (close) dropped.push(b);
    else keptBase.push(b);
  }
  if (!keptBase.length) {
    throw new Fault(`every residue of \`base\` is within ${skip} of \`segment\` in the same `
      + 'chain, so there is nothing left of the base that is not just the chain continuing. '
      + 'Name a base further from the cut, or lower `skip_adjacent`.');
  }

  const index = [];
  const owner = [];
  for (const residue of [...segment, ...keptBase]) {
    const res = structure.residues[residue];
    for (let i = res.start; i <= res.end; i++) {
      if (structure.element[i] === ELEMENT_H) continue;
      index.push(i);
      owner.push(residue);
    }
  }
  const n = index.length;
  if (!n) throw new Fault('those two parts have no heavy atoms between them');
  const part = {
    count: n,
    x: new Float64Array(n),
    y: new Float64Array(n),
    z: new Float64Array(n),
    element: new Uint8Array(n),
    residue: new Int32Array(n),
    sideChain: new Uint8Array(n),
    inSegment: new Uint8Array(n),
    dropped,
  };
  for (let k = 0; k < n; k++) {
    const i = index[k];
    part.x[k] = structure.x[i];
    part.y[k] = structure.y[i];
    part.z[k] = structure.z[i];
    part.element[k] = structure.element[i];
    part.residue[k] = owner[k];
    part.sideChain[k] = MAIN_CHAIN_ATOMS.has(structure.atomName[i]) ? 0 : 1;
    part.inSegment[k] = segSet.has(owner[k]) ? 1 : 0;
  }
  return part;
}

/** Heavy atoms of whatever the ligand is, so a truncation can be kept away from it. */
function softeningLigand(structure, given) {
  const points = [];
  const names = new Set();
  let how = 'named';
  let residues = [];
  if (given === undefined || given === null || given === '') {
    how = 'found in the file';
    structure.residues.forEach((res, i) => {
      if (res.kind === Kind.LIGAND || res.kind === Kind.ION) residues.push(i);
    });
  } else {
    residues = siteResidues(structure, given);
  }
  for (const i of residues) {
    const res = structure.residues[i];
    names.add(res.name);
    for (let a = res.start; a <= res.end; a++) {
      if (structure.element[a] === ELEMENT_H) continue;
      points.push([structure.x[a], structure.y[a], structure.z[a]]);
    }
  }
  return { how, points, residues, names: [...names].sort() };
}

/**
 * One rung of the dial: what the base buries of this segment, and what touches.
 *
 * The surface is evaluated twice -- the segment alone and the two together --
 * against a base term computed once, because the base never changes along the
 * series. Buried area is the usual difference convention, A(segment) +
 * A(base) - A(both), which counts the area lost on BOTH sides; the per-side
 * figure is half of it and both are reported, because papers quote either.
 */
function softeningRung(part, sasa, baseMask, baseArea, keep) {
  const { count } = part;
  const segMask = new Uint8Array(count);
  const bothMask = new Uint8Array(count);
  for (let k = 0; k < count; k++) {
    if (part.inSegment[k] && keep.has(part.residue[k])) segMask[k] = 1;
    bothMask[k] = segMask[k] || baseMask[k];
  }
  let segAtoms = 0;
  for (let k = 0; k < count; k++) segAtoms += segMask[k];
  if (!segAtoms) return null;

  const alone = new Float64Array(count);
  const together = new Float64Array(count);
  const segArea = sasa.area(segMask, alone);
  const bothArea = sasa.area(bothMask, together);

  // Clamped at zero: the two terms are each a sum of a few thousand sampled
  // spheres, so two parts that genuinely do not touch come out at -1e-13 rather
  // than 0, and a negative buried area is not a thing anybody should be shown.
  const buried = {
    total: Math.max(0, segArea.total + baseArea.total - bothArea.total),
    apolar: Math.max(0, segArea.apolar + baseArea.apolar - bothArea.apolar),
    polar: Math.max(0, segArea.polar + baseArea.polar - bothArea.polar),
  };

  // Per residue of the segment, how much of its SIDE CHAIN the base buries.
  // This is what names the softening positions: it is where the interface's
  // grease actually is, residue by residue.
  const perResidue = new Map();
  for (let k = 0; k < count; k++) {
    if (!segMask[k] || !part.sideChain[k]) continue;
    const residue = part.residue[k];
    let row = perResidue.get(residue);
    if (!row) { row = { alone: 0, complex: 0 }; perResidue.set(residue, row); }
    row.alone += alone[k];
    row.complex += together[k];
  }
  return { buried, perResidue, segment_area_alone: segArea.total, together: bothArea.total };
}

/**
 * How hard a mobile segment is stuck to its base, and what would loosen it.
 *
 * `segment` is the lid, `base` is what it sits on; either may be chains, a
 * selection expression or residue labels, as every other two-part measure here
 * takes them.
 */
ACTIONS.soften_interface = (request) => {
  const structure = parse(request);
  for (const key of ['segment', 'base']) {
    if (request[key] === undefined || request[key] === null || request[key] === '') {
      throw new Fault('name both parts: `segment` is the mobile lid and `base` is what it '
        + 'rests on. Either may be chains, a selection expression or residue labels.');
    }
  }
  const segmentPart = partOf(structure, request.segment, 'segment');
  const basePart = partOf(structure, request.base, 'base');
  const shared = segmentPart.residues.filter((i) => basePart.residues.includes(i));
  if (shared.length) {
    throw new Fault(`${shared.length} residue${shared.length > 1 ? 's are' : ' is'} in both `
      + `\`segment\` and \`base\` (${labelsFor(structure, shared.slice(0, 4)).join(', ')}`
      + `${shared.length > 4 ? ', \u2026' : ''}). The lid and the base it rests on have to be `
      + 'two different pieces of the structure.');
  }
  const segment = [...segmentPart.residues].sort((a, b) => a - b);
  if (segment.length < 2) {
    throw new Fault('`segment` is one residue. A lid that can be truncated is a stretch of '
      + 'chain, not a position.');
  }

  const cutoff = number(request.cutoff, 4.5);
  if (!(cutoff > 0 && cutoff <= 20)) throw new Fault('`cutoff` is in angstroms, up to 20');
  const skip = number(request.skip_adjacent, 1);
  if (!(skip >= 0 && skip <= 10)) {
    throw new Fault('`skip_adjacent` is how many residues either side of the cut to leave out '
      + 'of the base, 0 to 10');
  }
  const shell = number(request.ligand_shell, 4.5);
  if (!(shell > 0 && shell <= 20)) throw new Fault('`ligand_shell` is in angstroms, up to 20');
  const minBuried = number(request.min_buried_side_chain, 20);
  if (!(minBuried >= 0 && minBuried <= 200)) {
    throw new Fault('`min_buried_side_chain` is square angstroms of side chain the base has to '
      + 'bury before a position counts as being at the interface, 0 to 200');
  }
  const limit = Math.max(1, Math.min(200, Math.round(number(request.limit, 20))));

  const given = request.truncate === undefined || request.truncate === null
    ? TRUNCATION_SERIES
    : (Array.isArray(request.truncate) ? request.truncate : [request.truncate]);
  const rungs = [...new Set(given.map((value) => {
    const k = Number(value);
    if (!Number.isInteger(k) || k < 0 || k > 200) {
      throw new Fault(`\`truncate\` is how many residues to take off the end of the segment -- `
        + `whole numbers from 0 -- and ${JSON.stringify(value)} is not one of those.`);
    }
    return k;
  })).add(0)].sort((a, b) => a - b);
  const end = String(request.truncate_from || 'C').toUpperCase();
  if (end !== 'C' && end !== 'N') {
    throw new Fault('`truncate_from` is "C" or "N": which end of the segment the residues come '
      + 'off. The paper truncated the C-terminus of a circular permutant chosen so that end '
      + 'sat far from the ligand.');
  }
  const chains = [...new Set(segment.map((i) => structure.residues[i].chainIndex))];
  if (chains.length > 1 && rungs.some((k) => k > 0)) {
    throw new Fault(`\`segment\` spans ${chains.length} chains, so it has no one end to `
      + 'truncate from. Name a segment inside one chain, or pass `truncate: [0]` to measure '
      + 'the interface as it stands.');
  }

  const part = softeningParts(structure, segment, basePart.residues, skip);
  const ligand = softeningLigand(structure, request.ligand);

  // Which residues of the segment are in the ligand's own shell. A truncation
  // that eats into these is not a softer interface -- it is a different binding
  // site -- which is why the paper permuted the chain to move the cut away.
  const inShell = new Set();
  if (ligand.points.length) {
    for (const i of segment) {
      const res = structure.residues[i];
      let near = false;
      for (let a = res.start; a <= res.end && !near; a++) {
        if (structure.element[a] === ELEMENT_H) continue;
        for (const [lx, ly, lz] of ligand.points) {
          const dx = structure.x[a] - lx;
          const dy = structure.y[a] - ly;
          const dz = structure.z[a] - lz;
          if (dx * dx + dy * dy + dz * dz <= shell * shell) { near = true; break; }
        }
      }
      if (near) inShell.add(i);
    }
  }

  const sasa = new SasaCalculator(part.x, part.y, part.z, part.element);
  const baseMask = new Uint8Array(part.count);
  for (let k = 0; k < part.count; k++) baseMask[k] = part.inSegment[k] ? 0 : 1;
  const baseArea = sasa.area(baseMask);

  // Contacts: one grid over the base, queried per rung. Heavy atoms only, and
  // the chain's own continuation is already out of the base.
  const baseIndices = [];
  for (let k = 0; k < part.count; k++) if (baseMask[k]) baseIndices.push(k);
  const grid = new SpatialGrid(part.x, part.y, part.z, Int32Array.from(baseIndices),
                               Math.max(cutoff, 4));

  const apolarIn = (keep) => {
    const found = [];
    for (const i of keep) {
      if (APOLAR_SIDE_CHAINS.has(structure.residues[i].name)) found.push(i);
    }
    return found;
  };

  // The untruncated rung is measured once and kept: `softening_positions` is
  // read off the same evaluation the k=0 row is, so the two cannot disagree.
  let baseline = null;
  const rowFor = (k) => {
    const removed = k === 0 ? []
      : (end === 'C' ? segment.slice(segment.length - k) : segment.slice(0, k));
    const kept = k === 0 ? segment
      : (end === 'C' ? segment.slice(0, segment.length - k) : segment.slice(k));
    const row = {
      removed: k,
      from: k === 0 ? null : `${end}-terminus`,
      residues_left: kept.length,
      residues_removed: labelsFor(structure, removed),
    };
    if (k >= segment.length) {
      row.refused = `taking ${k} residues off the ${end}-terminus would remove the whole `
        + `segment, which is ${segment.length} residues long.`;
      return row;
    }
    const hit = removed.filter((i) => inShell.has(i));
    if (hit.length) {
      row.cuts_into_the_ligand_shell = labelsFor(structure, hit);
      if (!request.allow_cut_into_ligand_shell) {
        row.refused = `taking ${k} residues off the ${end}-terminus cuts into `
          + `${labelsFor(structure, hit).join(', ')}, which `
          + `${hit.length > 1 ? 'are' : 'is'} within ${shell} angstroms of `
          + `${ligand.names.join(', ') || 'the ligand'}. Truncating there changes the binding `
          + 'site rather than the interface: the paper this dial comes from circularly '
          + 'permuted the chain so that the truncated end sat far from the ligand. Pass '
          + '`allow_cut_into_ligand_shell: true` to measure it anyway.';
        return row;
      }
    }
    const measured = softeningRung(part, sasa, baseMask, baseArea, new Set(kept));
    if (!measured) {
      row.refused = `nothing of the segment is left to measure after taking ${k} residues off `
        + `the ${end}-terminus.`;
      return row;
    }
    if (k === 0) baseline = measured;
    let contacts = 0;
    const touching = new Set();
    const keptSet = new Set(kept);
    for (let a = 0; a < part.count; a++) {
      if (!part.inSegment[a] || !keptSet.has(part.residue[a])) continue;
      grid.near(part.x[a], part.y[a], part.z[a], cutoff, (b) => {
        const dx = part.x[a] - part.x[b];
        const dy = part.y[a] - part.y[b];
        const dz = part.z[a] - part.z[b];
        if (dx * dx + dy * dy + dz * dz > cutoff * cutoff) return;
        contacts++;
        touching.add(part.residue[a]);
        touching.add(part.residue[b]);
      });
    }
    const greasy = apolarIn(kept).filter((i) => {
      const found = measured.perResidue.get(i);
      return found && found.alone - found.complex >= minBuried;
    });
    row.buried_area = round(measured.buried.total, 1);
    row.buried_area_per_side = round(measured.buried.total / 2, 1);
    row.buried_area_apolar = round(measured.buried.apolar, 1);
    row.buried_area_polar = round(measured.buried.polar, 1);
    row.contacts_within_cutoff = contacts;
    row.contacting_residues = touching.size;
    row.buried_hydrophobics = greasy.length;
    row.buried_hydrophobic_residues = labelsFor(structure, greasy);
    return row;
  };

  const series = rungs.map(rowFor);
  const reference = series.find((row) => row.removed === 0);
  if (!reference || reference.refused) {
    throw new Fault(`the interface could not be measured as it stands: ${reference
      ? reference.refused : 'no rung for 0 residues removed'}`);
  }
  for (const row of series) {
    if (row.refused || row.removed === 0) continue;
    row.fraction_of_untruncated = reference.buried_area > 0
      ? round(row.buried_area / reference.buried_area, 3) : null;
  }

  // Every position the base buries side chain at, off the untruncated rung, and
  // then the subset a hydrophobic-to-polar substitution could be made at.
  // Ranked by how much of each the base buries, which is where the grease is --
  // NOT by any estimate of what a substitution would cost.
  const positions = [];
  for (const i of segment) {
    const res = structure.residues[i];
    if (res.kind !== Kind.PROTEIN) continue;
    const found = baseline.perResidue.get(i);
    if (!found) continue;
    const buriedHere = found.alone - found.complex;
    if (buriedHere < minBuried) continue;
    positions.push({
      residue: labelsFor(structure, [i])[0],
      name: res.name,
      hydrophobic: APOLAR_SIDE_CHAINS.has(res.name),
      side_chain_buried_by_the_base: round(buriedHere, 1),
      side_chain_still_exposed: round(found.complex, 1),
      // The paper's substitution went into a "buried or semi-buried" position.
      // The line between the two is the area still showing to water, and 10
      // square angstroms is a convention of this tool, not a measurement.
      burial: found.complex < 10 ? 'buried' : 'semi-buried',
      in_the_ligand_shell: inShell.has(i),
    });
  }
  positions.sort((a, b) => b.side_chain_buried_by_the_base - a.side_chain_buried_by_the_base);
  const greasy = positions.filter((row) => row.hydrophobic && !row.in_the_ligand_shell);

  const measuredRungs = series.filter((row) => !row.refused && row.removed > 0);
  const useful = measuredRungs.filter((row) => row.buried_area < reference.buried_area);
  return {
    file: structure.name,
    segment: {
      label: segmentPart.label,
      read_as: segmentPart.how,
      residues: segment.length,
      first: labelsFor(structure, [segment[0]])[0],
      last: labelsFor(structure, [segment[segment.length - 1]])[0],
    },
    base: {
      label: basePart.label,
      read_as: basePart.how,
      residues: basePart.residues.length,
      left_out_as_the_chain_continuing: labelsFor(structure, part.dropped),
    },
    ligand: ligand.points.length
      ? { how: ligand.how, residues: ligand.names, atoms: ligand.points.length,
          segment_residues_in_its_shell: labelsFor(structure, [...inShell].sort((a, b) => a - b)) }
      : { how: 'none', residues: [], atoms: 0, segment_residues_in_its_shell: [],
          unchecked: 'this file has no ligand, ion or other heteroatom, so no truncation could '
            + 'be checked for cutting into a binding site. If the lid closes on something, '
            + 'measure the structure that holds it.' },
    convention: {
      cutoff,
      skip_adjacent: skip,
      ligand_shell: shell,
      min_buried_side_chain: minBuried,
      truncate_from: end,
      buried_area_is: 'A(segment alone) + A(base alone) - A(both), Shrake-Rupley with a 1.4 '
        + 'angstrom probe and 92 points per atom, heavy atoms only. It counts the area lost '
        + 'on both sides; `buried_area_per_side` is half of it.',
      ligand_left_out: 'the ligand, the ions and the waters take no part in the surface, so '
        + 'this is the APO segment-base interface -- the one a bound ligand would bridge.',
      truncation_is: 'atoms deleted, nothing rebuilt: the residues that remain keep the '
        + 'coordinates this file gave them, no side chain is re-placed and nothing relaxes.',
    },
    series,
    interface_positions: positions.slice(0, limit),
    interface_positions_found: positions.length,
    // The one-per-position shortlist the paper's substitution came out of: an
    // apolar side chain the base buries, away from the ligand. The target is
    // not chosen here -- `mutate_residue` with `scan` ranks the alternatives.
    softening_candidates: greasy.slice(0, limit).map((row) => ({
      residue: row.residue,
      name: row.name,
      burial: row.burial,
      side_chain_buried_by_the_base: row.side_chain_buried_by_the_base,
      scan_it_with: `mutate_residue, scan: "${row.residue.slice(0, 1)}-${row.residue.slice(1)}"`,
    })),
    softening_candidates_found: greasy.length,
    proxy: 'A PROXY FOR INTERFACE STRENGTH, ranked, and nothing else. Buried area, contacts and '
      + 'buried hydrophobics are geometry on one file. They are not a kinetics prediction, not '
      + 'a Kd, not a ddG, and not evidence that anything opens, closes or switches. The only '
      + 'claim they carry is an ORDER between variants of one design measured the same way.',
    limits: [
      'One structure, one conformation. A lid that is mobile has other conformations this '
        + 'says nothing about, and the open state is not measured here at all.',
      'A truncation is modelled by deleting atoms. The real one would let the rest of the '
        + 'segment relax, and a short helix may simply unfold instead.',
      'A substitution is NOT modelled. `softening_candidates` ranks positions by how much '
        + 'apolar side-chain area the base buries at each, which is where the grease is; it '
        + 'does not place a new side chain and cannot say what one would cost.',
      'Hydrogens are ignored, as everywhere else in this surface code. A design that has not '
        + 'been sequenced is all glycine and will read far looser than the threaded structure.',
    ],
    verdict: softeningVerdict(reference, useful, measuredRungs, greasy, ligand),
    next: greasy.length
      ? `\`mutate_residue\` with \`scan\` at ${greasy[0].residue} ranks the 19 alternatives `
        + 'there by rigid-model fit, free, before any prediction is paid for. That is a fit '
        + 'check, not a stability one.'
      : 'no apolar side chain outside the ligand shell is buried enough to be worth '
        + 'substituting at this threshold; lower `min_buried_side_chain` to see the rest.',
  };
};

/**
 * What the series says, in a sentence that does not overclaim.
 *
 * The negative answers are the ones worth spelling out: a segment that buries
 * nothing is not a lid resting on a base, and a truncation series in which
 * nothing changes has found the end of the interface rather than a dial.
 */
function softeningVerdict(reference, useful, measured, greasy, ligand) {
  if (reference.buried_area <= 0) {
    return 'the segment and the base bury nothing of each other, so there is no interface here '
      + 'to soften. Either the two parts do not touch in this conformation, or everything '
      + 'between them was left out as the chain continuing.';
  }
  const head = `the segment buries ${reference.buried_area} square angstroms against the base `
    + `(${reference.buried_area_apolar} of it apolar) across `
    + `${reference.contacts_within_cutoff} atom pairs, with `
    + `${reference.buried_hydrophobics} apolar side chain`
    + `${reference.buried_hydrophobics === 1 ? '' : 's'} buried by it`;
  // A plateau is worth saying out loud: it means the cut has run past the end of
  // the interface, so the next rung down is not a softer variant, it is the same
  // one with more chain missing.
  const areas = new Set(useful.map((row) => row.buried_area));
  const plateau = useful.length > 1 && areas.size < useful.length;
  const dial = !measured.length
    ? 'no truncation was measured, so there is no series to read'
    : (useful.length
      ? `truncation dials it down to ${Math.min(...useful.map((r) => r.fraction_of_untruncated))
        .toFixed(2)} of that at the deepest rung measured`
        + (plateau ? ', and some rungs bury exactly the same area as each other -- the cut has '
          + 'gone past the end of the interface, so those are not different variants of it' : '')
      : 'every truncation asked for left the buried area unchanged, which means the end being '
        + 'cut is not part of the interface: cut from the other end, or further in');
  const pick = greasy.length
    ? `the most buried apolar side chain outside the ligand shell is ${greasy[0].name} `
      + `${greasy[0].residue} at ${greasy[0].side_chain_buried_by_the_base} square angstroms`
    : 'no apolar side chain is buried past the threshold';
  const unchecked = ligand.points.length ? ''
    : ' No ligand was found, so no truncation was checked against a binding site.';
  return `${head}; ${dial}; ${pick}. These are geometry, not kinetics: an ordering between `
    + `variants, never a rate, a Kd or a ddG.${unchecked}`;
}

/* ------------------------------------------- local unfolding: which bit gives way

   `web/src/core/opening.js` holds a COREX-style partial-unfolding ensemble and
   a contact model, both producing dG_open in kcal/mol per residue, both
   calibrated by `tools/calibrate_opening.mjs`, both running here with no
   dependencies -- and until this action neither agent could reach either of
   them. The Motion panel was the only caller.

   What this action adds to the models is the reading, and most of the reading
   is refusals. Three things were measured on a probe over ubiquitin, 4AKE and
   1AKE before it was written, and each is a rule here:

     * `soft_segments` over a whole chain finds adenylate kinase's LID with
       nothing told to it, and the LID's folding units are the cheapest in the
       molecule to open on their own (12.2 and 16.1 kcal/mol against 30-49 for
       the core helices). The ranking is the answer.
     * running the same ensemble over the LID's residues ALONE -- which is the
       obvious way to ask "how stable is the lid by itself" -- comes back with a
       negative global_dG and native_fraction 0.000: the model does not hold the
       piece folded at all, and in some of those runs the residual came back
       near 1 as well. Either way it is the model failing its own check. So this
       action never runs that, and `not_computed` says so instead of reporting
       a number from a model that failed it.
     * it misses the NMP domain of adenylate kinase, which is also mobile. One
       known lid of two, so a segment that does NOT come out soft here has not
       been shown to be rigid.                                                */

/** Above this many residues in one run the ensemble stops being seconds. */
const STABILITY_MAX_RESIDUES = 1500;
/** How much of the ensemble may sit in the outermost shell enumerated. */
const STABILITY_RESIDUAL_LIMIT = 0.05;
/**
 * How little of the ensemble may sit in the fully folded state before the run
 * is refused rather than reported. The model is calibrated against ubiquitin
 * being 95% native at room temperature, so a half is already far outside what
 * it was fitted on; what it catches in practice is a segment analysed alone or
 * a backbone with no side chains, both of which come back at 0.000.
 */
const NATIVE_FRACTION_FLOOR = 0.5;

/**
 * dG_open for a chain, and for a segment of it named as a lid.
 *
 * The segment is reported ATTACHED -- averaged over its residues with the rest
 * of the chain present -- and through the folding units it covers. There is
 * deliberately no isolated run: see the note above.
 */
ACTIONS.segment_stability = (request) => {
  const structure = parse(request);

  const present = structure.chains.map((chain) => chain.id);
  const askedChains = asked(request.chain);
  if (askedChains && askedChains.length) {
    const missing = askedChains.filter((id) => !present.includes(id));
    if (missing.length) {
      throw new Fault(`this structure has no chain ${missing.join(', ')}; it has `
        + `${present.join(', ')}. Name one of those, or leave \`chain\` out and the largest `
        + 'protein chain is analysed.');
    }
  }
  const domain = chooseDomain(structure, askedChains && askedChains.length ? askedChains : null);
  if (!domain.residues.length) {
    throw new Fault(askedChains && askedChains.length
      ? `chain ${askedChains.join(', ')} holds no protein residues, and this model is a `
        + 'protein one: it counts buried apolar and polar surface, which a nucleic acid or a '
        + 'ligand does not have in the same sense'
      : 'this structure holds no protein chain, and dG_open is a protein measurement');
  }
  if (domain.residues.length < 4) {
    throw new Fault('a domain needs at least four residues to have an unfolding landscape, '
      + `and this one has ${domain.residues.length}`);
  }
  if (domain.residues.length > STABILITY_MAX_RESIDUES) {
    throw new Fault(`${domain.residues.length} residues is more than this runs on at once `
      + `(${STABILITY_MAX_RESIDUES}): every state in the ensemble gets its own surface-area `
      + 'calculation, and it is seconds for a 200-residue chain and tens of seconds for a '
      + 'thousand. Name one chain with `chain`, or crop to the part you are asking about '
      + 'with `crop_structure` first.');
  }

  const setting = (key, fallback, low, high) => {
    const given = request[key];
    if (given === undefined || given === null || given === '') return fallback;
    const value = Number(given);
    if (!Number.isFinite(value) || value < low || value > high) {
      throw new Fault(`\`${key}\` is ${JSON.stringify(given)}; it runs from ${low} to ${high}, `
        + `and leaving it out gives ${fallback}. Every one of these settings is echoed back in `
        + '`settings`, so a reply says what it was run with.');
    }
    return value;
  };
  const maxOpen = Math.round(setting('max_open', 3, 1, 5));
  const maxUnits = Math.round(setting('max_units', 14, 6, 16));
  const partitions = Math.round(setting('partitions', 1, 1, 7));
  const residualLimit = setting('residual_limit', STABILITY_RESIDUAL_LIMIT, 0, 1);

  // The segment, if one was named. Resolved before the ensemble runs, so a
  // selection that matches nothing costs nobody ten seconds first.
  const inDomain = new Set(domain.residues);
  let segmentResidues = null;
  if (request.segment !== undefined && request.segment !== null && request.segment !== '') {
    const all = siteResidues(structure, request.segment);
    segmentResidues = all.filter((index) => inDomain.has(index));
    if (!segmentResidues.length) {
      throw new Fault('`segment` matches no residue of the chain being analysed '
        + `(${domain.chains.join(', ')}): it selected ${all.length} residue`
        + `${all.length === 1 ? '' : 's'}, none of them there. Pass \`chain\` to analyse the `
        + 'chain the segment is on.');
    }
    if (segmentResidues.length < 3) {
      throw new Fault(`\`segment\` covers ${segmentResidues.length} residue`
        + `${segmentResidues.length === 1 ? '' : 's'} of that chain. A dG_open of one or two `
        + 'residues is noise: this model reports runs, because a run of eight is a structural '
        + 'element and a single low residue is not. Name at least three.');
    }
  }

  const ensemble = new EnsembleModel({ maxOpen, maxUnits, partitions })
    .run(structure, domain.residues);

  // The model's own two self-checks, and the two refusals that stop the reply.
  // Both agents raise these from here, so each is one sentence rather than two.
  if (ensemble.residual > residualLimit) {
    // Spelled in full when it is small, because a limit of 0 against a residual
    // that rounds to 0 is a sentence nobody can act on.
    const shown = ensemble.residual >= 1e-4
      ? round(ensemble.residual, 4) : ensemble.residual.toExponential(1);
    throw new Fault(`this run did not converge: residual is ${shown}, `
      + `and that is the fraction of the ensemble's weight sitting in the outermost shell of `
      + `states that was enumerated, against a limit of ${residualLimit}. The truncation IS `
      + 'the result, so no number from this run is reported -- not the segment, not the units, '
      + 'not the soft segments. Raise `max_open` (at most 5, and each step costs about three '
      + 'times the time), or lower `max_units` so that fewer, larger units carry the weight. '
      + 'If it stays high, this is a shape the model cannot describe: a segment pulled out of '
      + 'its molecule reads this way, which is why `segment` is reported attached to the chain '
      + 'and never on its own.');
  }
  // And the check that catches the isolated segment, which the residual does
  // not: run over a lid's residues alone this model returns a NEGATIVE
  // global_dG with native_fraction 0.000 -- it does not hold the thing folded,
  // and every dG_open in the reply is a difference from a state that is not its
  // own minimum. Measured on 4AKE's LID 118-167 cropped out: global_dG -14.7,
  // native_fraction 0.000, native_is_minimum false, residual 0. Refusing here
  // is what keeps that -14.7 out of a reply.
  if (ensemble.native_is_minimum === false
      || (ensemble.native_fraction !== null && ensemble.native_fraction < NATIVE_FRACTION_FLOOR)) {
    throw new Fault('this model does not hold this structure folded, so nothing from the run '
      + `is reported: ${ensemble.native_is_minimum === false
        ? 'some partly open state is lower in energy than the native one'
        : `only ${round(ensemble.native_fraction, 3)} of the ensemble's weight is in the `
          + `fully folded state, against a floor of ${NATIVE_FRACTION_FLOOR}`}`
      + ', and every dG_open is a difference from the native state. Three things read this '
      + 'way, and all three are real answers rather than failures: a segment cropped out of '
      + 'its molecule (a lid is not a protein -- analyse it inside its chain with `segment` '
      + 'instead), a bare backbone with no side chains to bury (every design engine here '
      + 'returns poly-glycine; predict or design a sequence first), and a chain short or '
      + 'loose enough that this surface-area model gives it no stability. No global_dG, no '
      + 'lid stability and no unit order from such a run can be read, which is why none is '
      + 'given.');
  }

  // The contact model, as a second opinion from somebody else's coefficients.
  // It is O(N) and costs milliseconds beside the ensemble, and it differs in a
  // way worth having: it counts contacts from every heavy atom in the FILE, so
  // it sees the chains packed against this one, which the ensemble does not.
  const contact = new ContactModel().run(structure, domain.residues);

  const pointLabel = (point) => `${point.name}${point.seq}`;
  const measured = (points) => points
    .filter((point) => point.score !== null && Number.isFinite(point.score));
  const mean = (values) => (values.length
    ? values.reduce((a, b) => a + b, 0) / values.length : null);
  const meanOver = (points, keep) => {
    const values = measured(points).filter((point) => keep.has(point.residue))
      .map((point) => point.score);
    return values.length ? round(mean(values), 2) : null;
  };

  const units = ensemble.units.map((unit, index) => ({
    rank: index + 1,
    label: unit.label,
    chain: unit.chain,
    from: unit.from,
    to: unit.to,
    residues: unit.residues,
    open_alone: round(unit.open_alone, 2),
    kappa: round(unit.kappa, 2),
  }));
  const soft = (ensemble.soft_segments || []).map((run) => ({
    chain: run.chain,
    from: run.from,
    to: run.to,
    residues: run.residues,
    mean: round(run.mean, 2),
  }));

  const plateau = ensemble.global_dG;
  let segment = null;
  if (segmentResidues) {
    const keep = new Set(segmentResidues);
    const seqs = segmentResidues.map((index) => structure.residues[index].seq);
    const covered = units.filter((unit) => segmentResidues.some((index) => {
      const res = structure.residues[index];
      const chain = structure.chains[res.chainIndex];
      return (chain ? chain.id : '?') === unit.chain && res.seq >= unit.from && res.seq <= unit.to;
    }));
    const attached = meanOver(ensemble.points, keep);
    const below = attached === null || plateau === null ? null : round(plateau - attached, 2);
    const softest = covered.length
      ? covered.reduce((best, unit) => (unit.open_alone < best.open_alone ? unit : best))
      : null;
    const inSoft = soft.filter((run) => seqs.some((seq) => seq >= run.from && seq <= run.to));
    segment = {
      asked: typeof request.segment === 'string'
        ? request.segment : labelsFor(structure, segmentResidues),
      residues: segmentResidues.length,
      // The residues it came out as, as spans rather than a list of labels:
      // a lid is fifty residues and fifty labels is not something to read.
      spans: residueSpans(structure, segmentResidues),
      attached,
      attached_contact_model: meanOver(contact.points, keep),
      plateau: plateau === null ? null : round(plateau, 2),
      below_plateau_by: below,
      covers_units: covered,
      softest_unit: softest,
      softest_unit_rank: softest ? softest.rank : null,
      in_soft_segments: inSoft,
      // The one sentence somebody will quote, so it says what was measured
      // rather than what it would be nice to have measured.
      reads_as: attached === null
        ? 'no residue of this segment got a number: every one of them is a proline or has no '
          + 'backbone amide, and dG_open is a measurement at the amide.'
        : (below !== null && below < 0.5
          ? 'this segment sits ON the global-unfolding plateau: the model has it opening only '
            + 'when the whole chain does, which is what a core element looks like, not a lid. '
            + 'A lid you want to open is one that comes apart more cheaply than the molecule '
            + 'unfolds.'
          : `this segment opens ${below} kcal/mol below the plateau the rest of the chain sits `
            + 'on, which is the model saying it opens locally rather than through global '
            + 'unfolding -- what a marginally stable lid looks like. It is a ranking against '
            + 'this one molecule and not a lid stability; there is no number here for "folded '
            + 'but swung open".')
        + (softest
          ? ` Its cheapest folding unit to open on its own is ${softest.label} at `
            + `${softest.open_alone} kcal/mol, ranked ${softest.rank} of ${units.length} in `
            + 'the chain (1 is the cheapest).'
          : ''),
    };
  }

  // Warnings, not refusals: the two conditions that stop the reply are above.
  const flags = [];
  if (ensemble.native_fraction !== null && ensemble.native_fraction < 0.9) {
    flags.push(`native_fraction is ${round(ensemble.native_fraction, 3)}: the model was `
      + 'calibrated against a protein that is 95% native at room temperature, and this is '
      + 'below that, so read the ranking and not the values.');
  }
  if (ensemble.residual > residualLimit / 2) {
    flags.push(`residual is ${round(ensemble.residual, 4)}, under the ${residualLimit} limit `
      + 'but not far under: raise `max_open` and see whether the unit order moves.');
  }

  return {
    model: ensemble.model,
    model_label: ensemble.model_label,
    label: ensemble.label,
    unit: ensemble.unit,
    read_as: 'dG_open is the free energy cost of the local structure around a residue opening '
      + 'up while the rest of the molecule stays folded -- what hydrogen-deuterium exchange '
      + 'reports as RT ln(protection factor). Higher is more protected.',
    chains: domain.chains,
    chain_choice: askedChains && askedChains.length ? 'as asked'
      : `the largest protein chain, because \`chain\` was not given (${present.join(', ')} are here)`,
    residues: domain.residues.length,
    temperature: ensemble.temperature,
    settings: {
      max_open: maxOpen,
      max_units: maxUnits,
      partitions,
      residual_limit: residualLimit,
      states: ensemble.states,
    },
    // Soft first, because it is the answer: which runs of residues are both
    // below the lower quartile and a kcal/mol below the most protected part.
    soft_segments: soft,
    units,
    units_read_as: '`open_alone` is what it costs to open that unit and nothing else, which is '
      + 'the number to rank by and the quantity an HDX experiment reports for a segment. '
      + '`rank` 1 is the cheapest in the chain. `kappa` is the ensemble ratio RT ln(folded / '
      + 'open) and is a diagnostic rather than a headline: it is dominated by the globally '
      + "unfolded state for anything well protected, so it flattens onto this model's weakest "
      + 'number. Read `open_alone`.',
    opens_first: units.length ? units[0] : null,
    segment,
    whole_chain: {
      median: round(ensemble.median, 2),
      lowest: ensemble.lowest === null ? null : round(ensemble.lowest, 2),
      highest: ensemble.highest === null ? null : round(ensemble.highest, 2),
      spread: round(ensemble.spread, 2),
      cooperativity: round(ensemble.cooperativity, 3),
      quartiles: ensemble.quartiles.map((value) => round(value, 2)),
      prolines: ensemble.prolines,
      global_dG: plateau === null ? null : round(plateau, 2),
      global_dG_is: 'the energy of the state with every unit open, and the plateau dG_open '
        + "saturates at. It is this model's weakest number -- the file that computes it puts "
        + 'it at about 9.5 kcal/mol RMS against proteins it was not fitted to -- so it is here '
        + 'to say where the plateau is, not as a stability of this protein.',
    },
    contact_model: {
      model: contact.model,
      model_label: contact.model_label,
      least_protected: measured(contact.points).sort((a, b) => a.score - b.score)
        .slice(0, 8).map(pointLabel),
      median: round(contact.median, 2),
      lowest: contact.lowest === null ? null : round(contact.lowest, 2),
      highest: contact.highest === null ? null : round(contact.highest, 2),
      is: 'a second model with somebody else\'s two coefficients, scoring each amide on its '
        + 'own packing with no cooperativity in it. It counts contacts from every heavy atom '
        + 'in the file, so unlike the ensemble it sees the chains packed against this one. '
        + 'Agreement between the two is worth more than either alone -- but the two are NOT on '
        + 'one scale: this one ranks amides by their own packing and the ensemble ranks '
        + 'segments by what it costs to open them, so compare the orders and never the '
        + 'values.',
    },
    self_checks: {
      residual: round(ensemble.residual, 4),
      residual_limit: residualLimit,
      residual_is: 'the fraction of the ensemble in the outermost shell of states enumerated. '
        + 'Small means the states left out cannot matter.',
      native_fraction: ensemble.native_fraction === null ? null
        : round(ensemble.native_fraction, 3),
      native_fraction_is: 'the share of THIS ensemble sitting in the fully folded state. Not a '
        + 'measured population, not an open/closed population, not a folded fraction anybody '
        + 'observed.',
      native_is_minimum: ensemble.native_is_minimum,
      flags,
    },
    caveat: RANKING_CAVEAT,
    not_computed: [
      'No lid stability. There is no free energy here for the segment folded on its own: '
        + 'running this ensemble over a segment\'s residues alone returns a negative global_dG '
        + 'with native_fraction 0.000 -- the model does not hold the piece folded, which is its '
        + 'own check failing -- so no such number is reported, and the run is refused rather '
        + 'than reported. `segment.attached` is the segment inside its chain, which is a '
        + 'different quantity.',
      'No open/closed population and no equilibrium constant. That needs a free energy with '
        + 'the ligand coupling in it, and nothing in this build computes one. The honest '
        + 'surrogates are `normal_modes` `open_cost` and `open_overlap` (gamma*A^2 with gamma '
        + 'unset, so ratios within one structure only) and `native_fraction` above, which is '
        + 'this ensemble\'s folded share and not a population.',
      'No kinetics: no barrier, no opening or closing rate, no residence time, no on or off '
        + 'rate. The ensemble has states and no path between them.',
      'No ligand term. Protein heavy atoms only, so a lid closing onto a ligand gets no credit '
        + 'for burying it, and two states of one protein with different ligands are not '
        + 'comparable on these numbers.',
      'No comparison with measurement. dG_open is what HDX reports and nothing here has been '
        + 'compared with an HDX experiment on this structure.',
      'The open microstate is "this unit has come apart and is solvated as a peptide", not '
        + '"this lid has swung away while staying folded". For a rigid lid on a hinge that is '
        + 'the wrong microstate, and no amount of this number fixes that.',
    ],
  };
};
