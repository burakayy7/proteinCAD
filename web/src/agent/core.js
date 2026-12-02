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
import { Kind, KIND_NAMES, SS } from '../core/structure.js';
import {
  SelectionError, describeSelection, expandToResidues, select,
} from '../core/selection.js';
import {
  buildEsm3Spec, buildJobSpec, buildProteinaSpec, buildRfaaSpec, buildRfd3Spec, contigChainProblems,
  cropMask, cropSpans, ligandsIn, summariseSpec,
  ESM3_MODE_NEEDS, MODE_NEEDS, PROTEINA_MODE_NEEDS, RFAA_MODE_NEEDS, RFD3_MODE_NEEDS,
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
import { chainIdsFor, writePDB } from '../io/write.js';
import { ELEMENT_H, elementSymbol } from '../core/elements.js';
import { DensityMap } from '../core/density.js';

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
      throw new Fault(`that site expression does not parse: ${error.message}`);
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
    const floor = donor && floors && floors.per_donor[element] !== undefined
      ? floors.per_donor[element] : CLASH;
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
  const asked = String(request.ion || '').trim();
  if (!asked) {
    throw new Fault('`ion` names the metal: its residue name (`CA`), or a particular one '
      + 'as chain-name-number (`A-CA-301`) when the file holds several');
  }
  const cutoff = request.cutoff === undefined || request.cutoff === null || request.cutoff === ''
    ? DONOR_CUTOFF : Number(request.cutoff);
  if (!Number.isFinite(cutoff) || cutoff <= 0) {
    throw new Fault(`\`cutoff\` is a distance in angstroms, not ${JSON.stringify(request.cutoff)}`);
  }

  // Which ion. A file with two calciums and no way to say which is a file this
  // cannot answer about, so it lists them rather than picking the first.
  const wanted = asked.toUpperCase();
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

  const side = request.across === undefined || request.across === null || request.across === ''
    ? null : partOf(structure, request.across, 'across');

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
      });
    }
  }
  donors.sort((a, b) => a.distance - b.distance);

  const sum = donors.reduce((total, donor) => total + donor.valence, 0);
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
      return {
        condition,
        expect,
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
  reply.verdict = verdictForSwitch(reply, names, decoys.length > 0);
  reply.not_computed = [
    'No free energy, and therefore no populations. Reaching both states says the '
      + 'sequence is compatible with both; which one it sits in, and how much of the '
      + 'population is in the other, is not here and is what a switch is sold on.',
    'No evidence that the condition CAUSES the change. Both predictions are of the same '
      + 'sequence, so a difference between them is the predictor responding to the ligand '
      + 'it was given. That is the designed coupling only if the site is real.',
    'Prediction here is not conditioned on either state: the folder in this build is '
      + 'Boltz-1, which has no template input. The published form of this screen runs the '
      + 'predictor against each endpoint as a template, so a prediction that lands on '
      + 'neither state may mean the sequence is wrong OR only that nothing told the '
      + 'predictor what to aim at. Boltz-2 and AlphaFold3 take templates; this does not.',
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
 */
function readLobe(given, index) {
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
 */
ACTIONS.link_lobes = (request) => {
  const given = Array.isArray(request.lobes) ? request.lobes : [];
  if (given.length !== 2) {
    throw new Fault('`lobes` takes exactly two: the lobe the chain starts with and the one it '
      + "ends with. The linker joins the first's last residue to the second's first; to join "
      + 'the other ends, put them the other way round.');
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
