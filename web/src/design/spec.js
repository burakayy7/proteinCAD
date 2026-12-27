// Turning what is on screen into a design job.
//
// The viewer's real contribution to a design run is the job spec: which
// residues to build against, how much target to send, how big the new chain
// should be. Getting that right by hand -- residue ranges, contig strings,
// trimming a 45,000-residue assembly down to something a GPU can hold -- is
// the tedious part, and it is exactly what a 3D editor can do well.
//
// No three.js here: this is pure geometry over the core model, so it runs in
// node and is covered by tools/check.mjs.

import { writePDB, chainIdsFor } from '../io/write.js';
import { Kind } from '../core/structure.js';
import { expandToResidues, withinDistance } from '../core/selection.js';
import { componentAxis, inertiaAxis, singleComponent } from '../core/landscape.js';

// Protein packs at about 1.35 g/cm3 and an average residue is ~110 Da, which
// works out at ~133 A^3 per residue. Useful for turning a drawn volume into a
// chain length, and for telling the user when a box is unrealistically small.
export const VOLUME_PER_RESIDUE = 133;

export function residuesForVolume(cubicAngstrom) {
  return Math.max(4, Math.round(cubicAngstrom / VOLUME_PER_RESIDUE));
}

/**
 * "A59" style labels, which is what RFdiffusion's hotspot argument wants.
 *
 * `chainIds` maps chain index to the name used in the PDB that accompanies these
 * labels. It matters because RFdiffusion reads a hotspot as one character of
 * chain followed by a number -- `[(i[0], int(i[1:])) for i in hotspot_res]` --
 * so a label like `BL203` is read as chain `B`, residue `L203`, and dies on the
 * int(). Passing the written names keeps the labels both parseable and true.
 */
export function hotspotLabels(structure, residueIndices, chainIds = null) {
  const labels = [];
  for (const index of residueIndices) {
    const res = structure.residues[index];
    if (!res) continue;
    const chain = (chainIds && chainIds.get(res.chainIndex))
      || structure.chains[res.chainIndex].id;
    labels.push(`${chain}${res.seq}`);
  }
  return labels;
}

/**
 * The stretch of target worth sending: every polymer residue with an atom
 * within `radius` of a hotspot residue, collapsed to one contiguous span per
 * chain. Spans rather than exact residue lists because that is what contig
 * strings express, and because a span keeps the fold intact instead of handing
 * the model a bag of disconnected fragments.
 */
export function cropSpans(structure, hotspotResidues, radius = 12, minResidues = 4) {
  const seed = new Uint8Array(structure.atomCount);
  for (const index of hotspotResidues) {
    const res = structure.residues[index];
    if (!res) continue;
    for (let i = res.start; i <= res.end; i++) seed[i] = 1;
  }
  const near = expandToResidues(structure, withinDistance(structure, seed, radius));

  const byChain = new Map();
  for (const res of structure.residues) {
    if (res.kind !== Kind.PROTEIN && res.kind !== Kind.NUCLEIC) continue;
    let hit = false;
    for (let i = res.start; i <= res.end; i++) if (near[i]) { hit = true; break; }
    if (!hit) continue;
    const chain = structure.chains[res.chainIndex];
    const span = byChain.get(chain.id);
    if (!span) {
      byChain.set(chain.id, {
        chain: chain.id, chainIndex: chain.index, from: res.seq, to: res.seq, residues: 1,
      });
    }
    else {
      span.from = Math.min(span.from, res.seq);
      span.to = Math.max(span.to, res.seq);
      span.residues++;
    }
  }
  // A neighbouring copy clipped by the radius contributes a residue or two,
  // which would become a dangling one-residue chain in the contig. Drop those.
  const kept = [...byChain.values()].filter((span) => span.residues >= minResidues);
  const spans = (kept.length ? kept : [...byChain.values()])
    .sort((a, b) => a.chain.localeCompare(b.chain));

  // The crop keeps everything between the ends, so work out what is actually
  // there. A span is a numbering range, and a numbering range is not a promise
  // that every residue in it exists: disordered loops are simply absent from an
  // experimental structure, and 7CGO's chains jump 145 -> 157 and 283 -> 316.
  const present = new Map(spans.map((s) => [s.chainIndex, []]));
  for (const res of structure.residues) {
    if (res.kind !== Kind.PROTEIN && res.kind !== Kind.NUCLEIC) continue;
    const seqs = present.get(res.chainIndex);
    if (!seqs) continue;
    const span = spans.find((s) => s.chainIndex === res.chainIndex);
    if (res.seq >= span.from && res.seq <= span.to) seqs.push(res.seq);
  }
  for (const span of spans) span.runs = consecutiveRuns(present.get(span.chainIndex));
  return spans;
}

/** [[20,145],[157,249]] from a list of residue numbers, gaps and all. */
export function consecutiveRuns(seqs) {
  const sorted = [...new Set(seqs)].sort((a, b) => a - b);
  const runs = [];
  for (const seq of sorted) {
    const last = runs[runs.length - 1];
    if (last && seq === last[1] + 1) last[1] = seq;
    else runs.push([seq, seq]);
  }
  return runs;
}

/** Atoms belonging to the cropped spans, for writing the trimmed target file. */
export function cropMask(structure, spans, options = {}) {
  const wanted = new Map(spans.map((s) => [s.chain, s]));
  const mask = new Uint8Array(structure.atomCount);
  for (const res of structure.residues) {
    const span = wanted.get(structure.chains[res.chainIndex].id);
    if (!span || res.seq < span.from || res.seq > span.to) continue;
    const polymer = res.kind === Kind.PROTEIN || res.kind === Kind.NUCLEIC;
    if (!polymer && !(options.includeLigands && (res.kind === Kind.LIGAND || res.kind === Kind.ION))) continue;
    for (let i = res.start; i <= res.end; i++) mask[i] = 1;
  }
  return mask;
}

/**
 * RFdiffusion contig: kept target spans, a chain break, then the length range
 * of the chain to generate. `A17-145/0 70-100` reads as "keep chain A residues
 * 17 to 145, start a new chain, build 70 to 100 residues".
 *
 * A span with gaps becomes several fragments in one block, `B20-145/B147-249/0`,
 * which is RFdiffusion's syntax for a fragmented receptor. It insists that every
 * residue number in a fragment exists in the PDB -- `assert val in
 * parsed_pdb["pdb_idx"]` -- so a range that spans an unmodelled loop is rejected
 * outright, naming only the first number it could not find.
 */
export function buildContigs(spans, lengthMin, lengthMax) {
  const kept = spans.map(keptBlock);
  const length = lengthMin === lengthMax ? `${lengthMin}-${lengthMin}` : `${lengthMin}-${lengthMax}`;
  return kept.length ? `${kept.join('/0 ')}/0 ${length}` : length;
}

/**
 * One chain's kept fragments, as a contig block.
 *
 * `pdbChain` where there is one: the contig has to name the chain as it appears
 * in the file being sent, not as the viewer knows it. RFdiffusion also reads the
 * chain as a single leading character -- `int(subcon[1:].split("-")[0])` -- so a
 * two-character name is not merely wrong, it is a crash.
 */
function keptBlock(span) {
  const chain = span.pdbChain || span.chain;
  return runsOf(span).map(([from, to]) => `${chain}${from}-${to}`).join('/');
}

function runsOf(span) {
  return span.runs && span.runs.length ? span.runs : [[span.from, span.to]];
}

function residuesIn(span) {
  return runsOf(span).reduce((n, [from, to]) => n + (to - from + 1), 0);
}

/**
 * Motif scaffolding: keep the picked residues exactly and build new protein
 * around them, `10-40/A163-181/10-40`.
 *
 * The flexible stretches are sized so the whole thing lands in the requested
 * length range: the motif is already spoken for, and what is left is shared out
 * between the gaps. One block per chain, because RFdiffusion asserts that the
 * fragments inside a block share a chain and ascend.
 */
export function motifContigs(spans, lengthMin, lengthMax) {
  if (!spans.length) return `${lengthMin}-${lengthMax}`;
  const motif = spans.reduce((n, s) => n + residuesIn(s), 0);
  const gaps = spans.reduce((n, s) => n + runsOf(s).length + 1, 0);
  const low = Math.max(0, Math.floor((lengthMin - motif) / gaps));
  const high = Math.max(low, Math.ceil((lengthMax - motif) / gaps));
  const pad = `${low}-${high}`;
  return spans.map((span) => {
    const chain = span.pdbChain || span.chain;
    const pieces = [pad];
    for (const [from, to] of runsOf(span)) pieces.push(`${chain}${from}-${to}`, pad);
    return pieces.join('/');
  }).join('/0 ');
}

/**
 * Partial diffusion: noise an existing structure partway and denoise it again.
 *
 * The contig has to come out exactly the length of the input -- RFdiffusion has
 * nowhere to diffuse an extra residue from, and says so -- so the chain being
 * diversified is written as a fixed length rather than a range, and everything
 * else is kept as it stands. `100-100/0 B1-150` is the README's own example of
 * diversifying a 100-residue binder against a 150-residue target.
 *
 * The chain that gets diversified is the one the picked residues are on. That is
 * the only thing the scene says about intent, and it is the right thing: you
 * load a design back in, click it, and it is the design that varies.
 */
export function partialContigs(spans, pickedChains) {
  const picked = new Set(pickedChains || []);
  const wanted = spans.some((s) => picked.has(s.pdbChain || s.chain))
    ? (s) => picked.has(s.pdbChain || s.chain)
    : () => true;           // nothing picked: diversify all of it
  return spans.map((span) => {
    const n = residuesIn(span);
    return wanted(span) ? `${n}-${n}` : keptBlock(span);
  }).join('/0 ');
}

/**
 * Every block of a contig whose one output chain draws from two input chains.
 *
 * RFdiffusion builds an output chain from the fixed fragments of one input
 * chain. Written across two, as `A1-74/12-12/B1-66` is, the contig parses, the
 * spec is accepted, a machine boots and loads the model, and then
 * `AssertionError: Error: Multiple chain IDs in chain` ends it. A block is a
 * whitespace-separated piece and a `0` fragment is a chain break inside it; the
 * builders above write one block per chain, so only a contig typed by hand can
 * be refused.
 *
 * Word for word the same as `contig_chain_problems` in proteincad/design.py,
 * which is what refuses it on the server. Checked against each other in
 * tools/check_agent.py.
 */
export function contigChainProblems(contigs) {
  const problems = [];
  for (const block of String(contigs || '').split(/\s+/).filter(Boolean)) {
    const runs = [[]];
    for (const fragment of block.split('/')) {
      if (fragment === '0') runs.push([]);
      else if (/^[A-Za-z]/.test(fragment) && !runs[runs.length - 1].includes(fragment[0])) {
        runs[runs.length - 1].push(fragment[0]);
      }
    }
    const mixed = runs.find((run) => run.length > 1);
    if (mixed) {
      const named = `${mixed.slice(0, -1).join(', ')} and ${mixed[mixed.length - 1]}`;
      problems.push(
        `contig '${block}' takes residues from chains ${named} into one output `
        + 'chain, and RFdiffusion stops on that once the machine has booted '
        + '(Multiple chain IDs in chain). One output chain has to come from one '
        + 'input chain. To diffuse a linker between parts of different chains, put '
        + 'the parts in one chain first -- merge_structures with as_chain -- and '
        + 'write the contig on that chain, like A1-74/12-12/A101-166. To keep '
        + 'them as two chains, break the chain between them: A1-74/0 B1-66');
    }
  }
  return problems;
}

/** The contig for a protocol, given what the scene has in it. */
export function contigsFor(mode, spans, lengthMin, lengthMax, pickedChains) {
  if (mode === 'monomer' || mode === 'symmetry') {
    return lengthMin === lengthMax ? `${lengthMin}-${lengthMin}` : `${lengthMin}-${lengthMax}`;
  }
  if (mode === 'motif') return motifContigs(spans, lengthMin, lengthMax);
  if (mode === 'partial') return partialContigs(spans, pickedChains);
  if (mode === 'scaffold') return '';   // the scaffold files describe the shape
  return buildContigs(spans, lengthMin, lengthMax);
}

/**
 * How each protocol treats the scene. Mirrors the mode table the server serves
 * from colab_worker.py; kept here as the little that has to be known before the
 * server answers, so building a spec never waits on a fetch.
 */
export const MODE_NEEDS = {
  binder: { target: 'required', hotspots: 'required' },
  motif: { target: 'required', hotspots: 'ignored' },
  monomer: { target: 'none', hotspots: 'ignored' },
  symmetry: { target: 'none', hotspots: 'ignored' },
  partial: { target: 'required', hotspots: 'ignored' },
  scaffold: { target: 'optional', hotspots: 'optional' },
};

/**
 * @param {{
 *   structure: Structure, label: string, chainMatrices?: number[][],
 *   hotspots: number[], cropRadius?: number, lengthMin: number, lengthMax: number,
 *   volume?: object|null, numDesigns?: number, seed?: number, model?: string,
 *   includeLigands?: boolean, mode?: string, contigs?: string, options?: object,
 * }} input
 */
export function buildJobSpec(input) {
  const {
    structure, label, chainMatrices = null, hotspots = [], cropRadius = 12,
    lengthMin = 60, lengthMax = 100, volume = null, numDesigns = 4, seed = 0,
    model = 'mock', includeLigands = false, mode = 'binder', contigs = '',
    options = {},
  } = input;

  const needs = MODE_NEEDS[mode] || MODE_NEEDS.binder;
  if (needs.hotspots === 'required' && !hotspots.length) {
    throw new Error('pick at least one target residue to build against');
  }
  if (needs.target === 'required' && !hotspots.length) {
    throw new Error(`${mode} needs some residues picked, to say which part of the structure to send`);
  }
  if (lengthMin < 4 || lengthMax < lengthMin) throw new Error('binder length range is not usable');

  // A protocol that designs from nothing sends nothing: an unconditional
  // monomer has no target, and hotspots would silently select RFdiffusion's
  // complex checkpoint -- a different model answering a different question.
  const wantsTarget = needs.target !== 'none' && hotspots.length > 0;

  let spans = [];
  let chainIds = new Map();
  let pdb = '';
  let atoms = 0;
  if (wantsTarget) {
    spans = cropSpans(structure, hotspots, cropRadius);
    if (!spans.length) throw new Error('no polymer found near the picked residues');

    const mask = cropMask(structure, spans, { includeLigands });
    // World coordinates, so whatever comes back is already positioned against
    // the target as the user has it arranged rather than in the file's own frame.
    const entry = { structure, mask, chainMatrices };
    // Ask for the names before writing, and use them everywhere the spec refers
    // to a chain. PDB has one column for the chain id, so a name like `BL` is
    // renamed on the way out; contigs and hotspots that still said `BL`
    // described a file that no longer existed.
    chainIds = chainIdsFor([entry])[0];
    for (const span of spans) span.pdbChain = chainIds.get(span.chainIndex) || span.chain;
    pdb = writePDB([entry], { title: `proteinCAD target crop: ${label}` });
    for (let i = 0; i < mask.length; i++) atoms += mask[i];
  }

  const labels = wantsTarget ? hotspotLabels(structure, hotspots, chainIds) : [];
  // Which chains were clicked on, which is a different question from whether
  // the hotspots get sent. Partial diffusion sends none and still has to know:
  // the chain you picked is the one that gets diversified.
  const picked = new Set(labels.map((text) => text[0]));
  // Typed by hand beats generated. The generated string is offered as the
  // starting point and is what most runs use, but every protocol past binder
  // design eventually needs a contig nothing can infer from a click.
  const auto = contigsFor(mode, spans, lengthMin, lengthMax, picked);
  // The generated one cannot fail this; a typed one can, and the server would
  // only say so after a machine had booted for it.
  const chains = contigChainProblems(contigs);
  if (chains.length) throw new Error(chains.join('; '));

  return {
    version: 1,
    kind: 'binder',
    mode,
    model,
    target: {
      name: label,
      // Hotspots are the binder protocol's instrument; the others are not about
      // an interface, and sending them would change which model runs.
      hotspots: needs.hotspots === 'ignored' ? [] : labels,
      // What each chain was called in the viewer, against what it is called in
      // the PDB above -- so a design can be traced back to what it was built on.
      chainMap: Object.fromEntries(spans.map((s) => [s.chain, s.pdbChain])),
      spans,
      // Counted over the runs, not end-to-end: the gaps are not residues.
      residues: spans.reduce(
        (sum, s) => sum + (s.runs || [[s.from, s.to]])
          .reduce((n, [from, to]) => n + (to - from + 1), 0), 0),
      atoms,
      pdb,
    },
    binder: {
      lengthMin,
      lengthMax,
      contigs: String(contigs || '').trim() || auto,
      autoContigs: auto,
    },
    volume,
    // Everything RFdiffusion can be told, flat, exactly as the option catalogue
    // names it. The worker turns these into Hydra overrides from that same
    // table, so a setting the panel offers is a setting that gets passed.
    run: { numDesigns, seed, ...options },
  };
}

/**
 * How each ESM3 protocol treats the scene. Mirrors ESM3_MODES on the server, for
 * the same reason MODE_NEEDS does: building a spec must not wait on a fetch.
 *
 * `subject` is the one that is not about the scene at all. It says the structure
 * being sent *is* the molecule being redesigned, rather than something the
 * design sits against -- which decides whether the whole picked chain goes or
 * just a crop around the picked residues, and whether stage two joins the two.
 */
export const ESM3_MODE_NEEDS = {
  generate: { target: 'none', hotspots: 'ignored', subject: false },
  motif: { target: 'required', hotspots: 'required', subject: false },
  inverse: { target: 'required', hotspots: 'optional', subject: true },
  predict: { target: 'optional', hotspots: 'ignored', subject: true },
  resample: { target: 'required', hotspots: 'optional', subject: true },
};

/**
 * The same, for Proteina-Complexa. Checked against PROTEINA_MODES in
 * tools/check_server.py, like the two above.
 *
 * Every protocol needs a target, because this is the one engine here that is
 * trained on interfaces: there is no unconditional mode to fall back to.
 */
export const PROTEINA_MODE_NEEDS = {
  binder: { target: 'required', hotspots: 'required', subject: false },
  ligand: { target: 'required', hotspots: 'optional', subject: false },
  motif: { target: 'required', hotspots: 'required', subject: true },
};

/** Every atom of every chain that has a picked residue in it. */
export function chainMask(structure, hotspotResidues, options = {}) {
  const chains = new Set();
  for (const index of hotspotResidues) {
    const res = structure.residues[index];
    if (res) chains.add(res.chainIndex);
  }
  const all = chains.size === 0;
  const mask = new Uint8Array(structure.atomCount);
  for (const res of structure.residues) {
    if (!all && !chains.has(res.chainIndex)) continue;
    const polymer = res.kind === Kind.PROTEIN || res.kind === Kind.NUCLEIC;
    if (!polymer && !(options.includeLigands
      && (res.kind === Kind.LIGAND || res.kind === Kind.ION))) continue;
    for (let i = res.start; i <= res.end; i++) mask[i] = 1;
  }
  return mask;
}

/**
 * The same job, for the other engine.
 *
 * Separate from buildJobSpec rather than a branch inside it, because almost
 * nothing is shared: there is no contig, the length can come from a typed prompt
 * instead of the range, and what gets sent is a crop around the picked residues
 * for one protocol and whole chains for another. A single function trying to be
 * both would be a list of conditionals with no reader.
 *
 * @param {{
 *   structure: Structure, label: string, chainMatrices?: number[][],
 *   hotspots: number[], cropRadius?: number, lengthMin: number, lengthMax: number,
 *   numDesigns?: number, seed?: number, model?: string, includeLigands?: boolean,
 *   mode?: string, options?: object, volume?: object|null,
 * }} input
 */
export function buildEsm3Spec(input) {
  const {
    structure, label, chainMatrices = null, hotspots = [], cropRadius = 12,
    lengthMin = 60, lengthMax = 100, numDesigns = 4, seed = 0, model = 'mock',
    includeLigands = false, mode = 'generate', options = {}, volume = null,
  } = input;

  const needs = ESM3_MODE_NEEDS[mode] || ESM3_MODE_NEEDS.generate;
  const typed = String(options.sequencePrompt || '').trim();

  if (needs.hotspots === 'required' && !hotspots.length) {
    throw new Error('pick the residues to keep (Pick site, then click)');
  }
  if (needs.target === 'required' && !hotspots.length) {
    throw new Error(`${mode} needs a structure: pick some residues to say which one, `
      + 'and which part of it');
  }
  if (mode === 'predict' && !hotspots.length && !typed) {
    throw new Error('structure prediction needs a sequence: type one into the sequence '
      + 'prompt, or pick a structure to take it from');
  }
  if (!typed && !needs.subject && (lengthMin < 4 || lengthMax < lengthMin)) {
    throw new Error('design length range is not usable');
  }

  const wantsTarget = needs.target !== 'none' && hotspots.length > 0;
  let spans = [];
  let chainIds = new Map();
  let pdb = '';
  let atoms = 0;

  if (wantsTarget) {
    // A crop around the site for the protocol that builds *onto* a motif; whole
    // chains for the ones that redesign what they are given. Cropping a chain
    // you are inverse folding would ask for a sequence for a fragment and then
    // compare it against the fold of the whole thing.
    const mask = needs.subject
      ? chainMask(structure, hotspots, { includeLigands })
      : cropMask(structure, (spans = cropSpans(structure, hotspots, cropRadius)),
        { includeLigands });
    if (!needs.subject && !spans.length) {
      throw new Error('no polymer found near the picked residues');
    }
    const entry = { structure, mask, chainMatrices };
    chainIds = chainIdsFor([entry])[0];
    for (const span of spans) span.pdbChain = chainIds.get(span.chainIndex) || span.chain;
    pdb = writePDB([entry], { title: `proteinCAD ESM3 input: ${label}` });
    for (let i = 0; i < mask.length; i++) atoms += mask[i];
    if (!atoms) throw new Error('nothing was selected to send');
  }

  return {
    version: 1,
    kind: 'binder',
    engine: 'esm3',
    mode,
    model,
    target: {
      name: label,
      // Here these are the residues to *keep*, not a surface to bind. Same
      // field because it is the same question of the scene -- which residues
      // did you point at -- and the mode says what is done with them.
      hotspots: needs.hotspots === 'ignored' ? [] : hotspotLabels(structure, hotspots, chainIds),
      chainMap: Object.fromEntries(spans.map((s) => [s.chain, s.pdbChain])),
      spans,
      residues: spans.reduce(
        (sum, s) => sum + (s.runs || [[s.from, s.to]])
          .reduce((n, [from, to]) => n + (to - from + 1), 0), 0),
      atoms,
      pdb,
    },
    // Only load-bearing when nothing else says how long the design is: a typed
    // prompt states it, and the protocols that redesign a structure read it off
    // the structure.
    binder: { lengthMin, lengthMax },
    volume,
    run: { numDesigns, seed, ...options },
  };
}

/**
 * The third engine: NVIDIA's Proteina-Complexa.
 *
 * Shaped like the ESM3 builder and not like RFdiffusion's, because there is no
 * contig here either -- the model is told which residues of the target to look
 * at and how long a binder to write, and it returns sequence and all atoms in
 * one pass. What it does need that neither of the others does is a *crop* in
 * every protocol: upstream takes `target_input` as residue ranges read off the
 * file it is given, so the file has to be the neighbourhood and nothing else.
 *
 * `search` and `batchSize` ride along in `run` and are validated on the server,
 * where the refusal can name what an AF2-backed search would need. Checking it
 * here as well would put the same rule in two places and let them disagree.
 *
 * @param {{
 *   structure: Structure, label: string, chainMatrices?: number[][],
 *   hotspots: number[], cropRadius?: number, lengthMin: number, lengthMax: number,
 *   numDesigns?: number, seed?: number, model?: string, includeLigands?: boolean,
 *   mode?: string, options?: object, volume?: object|null,
 * }} input
 */
export function buildProteinaSpec(input) {
  const {
    structure, label, chainMatrices = null, hotspots = [], cropRadius = 12,
    lengthMin = 60, lengthMax = 120, numDesigns = 4, seed = 0, model = 'mock',
    includeLigands = false, mode = 'binder', options = {}, volume = null,
  } = input;

  const needs = PROTEINA_MODE_NEEDS[mode] || PROTEINA_MODE_NEEDS.binder;

  if (!structure) {
    throw new Error('Proteina-Complexa designs against a target: load a structure '
      + 'and pick the residues to aim at. It has no protocol that designs from '
      + 'nothing -- use ESM3 `generate` or RFdiffusion `monomer` for that');
  }
  if (needs.hotspots === 'required' && !hotspots.length) {
    throw new Error(mode === 'motif'
      ? 'pick the residues to keep (Pick site, then click)'
      : 'pick the target residues to aim at (Pick site, then click)');
  }
  if (!hotspots.length) {
    // `optional` here means the hotspots may be empty, not that the target may
    // be: the ligand protocol still has to be told which pocket.
    throw new Error(`${mode} needs a target: pick some residues to say which `
      + 'structure, and which part of it');
  }
  if (lengthMin < 4 || lengthMax < lengthMin) {
    throw new Error('design length range is not usable');
  }

  // Whole chains for the protocol that redesigns around what it is given, a
  // crop for the ones that design against a surface -- the same distinction the
  // ESM3 builder draws, and for the same reason: cropping the thing you are
  // scaffolding would ask the model to rebuild a fragment.
  const spans = needs.subject ? [] : cropSpans(structure, hotspots, cropRadius);
  const mask = needs.subject
    ? chainMask(structure, hotspots, { includeLigands })
    : cropMask(structure, spans, { includeLigands });
  if (!needs.subject && !spans.length) {
    throw new Error('no polymer found near the picked residues');
  }

  const entry = { structure, mask, chainMatrices };
  const chainIds = chainIdsFor([entry])[0];
  for (const span of spans) span.pdbChain = chainIds.get(span.chainIndex) || span.chain;
  const pdb = writePDB([entry], { title: `proteinCAD Proteina input: ${label}` });
  let atoms = 0;
  for (let i = 0; i < mask.length; i++) atoms += mask[i];
  if (!atoms) throw new Error('nothing was selected to send');

  return {
    version: 1,
    kind: 'binder',
    engine: 'proteina',
    mode,
    model,
    target: {
      name: label,
      hotspots: hotspotLabels(structure, hotspots, chainIds),
      chainMap: Object.fromEntries(spans.map((s) => [s.chain, s.pdbChain])),
      spans,
      residues: spans.reduce(
        (sum, s) => sum + (s.runs || [[s.from, s.to]])
          .reduce((n, [from, to]) => n + (to - from + 1), 0), 0),
      atoms,
      pdb,
    },
    binder: { lengthMin, lengthMax },
    volume,
    run: { numDesigns, seed, ...options },
  };
}

/**
 * How each RFdiffusionAA protocol treats the scene.
 *
 * Two keys the other tables do not have, because this engine asks two
 * questions they do not.
 *
 * `ligand` says the job is about a molecule in the file and not about a
 * surface. Nothing else here conditions on a non-protein atom, so nothing else
 * has to be told which one.
 *
 * `site` is whether residues have to be picked, which is a different question
 * from whether a structure is needed -- and the existing `target` key cannot
 * express it. Both protocols need a file: the ligand is in it, and the model
 * needs protein in it whatever the contig keeps. Only the motif protocol needs
 * a pick, and for the ligand protocol a pick is still useful, because it is
 * what says which copy of the ion.
 */
export const RFAA_MODE_NEEDS = {
  ligand: { target: 'required', hotspots: 'ignored', ligand: 'required', site: 'optional' },
  ligand_motif: { target: 'required', hotspots: 'ignored', ligand: 'required', site: 'required' },
};

/**
 * Every ligand and ion in a structure, as records.
 *
 * Both kinds together, and that is the point: the viewer classifies a
 * single-atom residue whose name is an element as `Kind.ION` and everything
 * else hetero as `Kind.LIGAND`, and this engine designs around either. A
 * calcium is excluded from every other ligand menu in the app -- the server's
 * `NOT_A_LIGAND` set drops it so that a list of things to score is not ninety
 * waters -- and it is the first thing somebody will want here.
 *
 * Water is left out. Nothing is designed around a water, and a structure has
 * hundreds.
 */
export function ligandsIn(structure) {
  const found = [];
  for (let index = 0; index < structure.residues.length; index++) {
    const res = structure.residues[index];
    if (res.kind !== Kind.LIGAND && res.kind !== Kind.ION) continue;
    found.push({
      index,
      name: res.name,
      chain: structure.chains[res.chainIndex].id,
      chainIndex: res.chainIndex,
      seq: res.seq,
      atoms: res.end - res.start + 1,
      ion: res.kind === Kind.ION,
    });
  }
  return found;
}

/** Squared distance from a residue to the nearest atom of a set of residues. */
function nearestGap(structure, res, others) {
  let best = Infinity;
  for (const other of others) {
    const row = structure.residues[other];
    if (!row) continue;
    for (let i = row.start; i <= row.end; i++) {
      for (let j = res.start; j <= res.end; j++) {
        const dx = structure.x[i] - structure.x[j];
        const dy = structure.y[i] - structure.y[j];
        const dz = structure.z[i] - structure.z[j];
        const d = dx * dx + dy * dy + dz * dz;
        if (d < best) best = d;
      }
    }
  }
  return best;
}

/**
 * Which one molecule this design is around.
 *
 * The whole reason this is a function with a paragraph on it: upstream match a
 * ligand by residue NAME across every HETATM in the file and hand the lot to
 * openbabel as one molecule. Two calciums in a crop are therefore not "the
 * calcium" -- they are one two-atom ligand that does not exist, bonded by a
 * graph nobody drew, and the run finishes and reports success. So exactly one
 * copy is chosen here, deliberately, and which one is recorded in the spec.
 *
 * The rule, in order: the name if one was given, then the picked residues if
 * there are any -- the nearest copy to what was clicked, which is the one the
 * person meant -- and then uniqueness. Anything left ambiguous is an error
 * naming the candidates, not a guess.
 */
export function chooseLigand(structure, hotspots = [], asked = '') {
  const all = ligandsIn(structure);
  if (!all.length) {
    throw new Error('this structure has no ligand or ion in it, and every '
      + 'RFdiffusionAA protocol designs around one. Open a structure that has the '
      + 'cofactor or the ion in its coordinates — a crop made with `include ligands` '
      + 'off has already dropped it');
  }
  const wanted = String(asked || '').trim().toUpperCase();
  const named = wanted ? all.filter((row) => row.name.toUpperCase() === wanted) : all;
  if (wanted && !named.length) {
    const names = [...new Set(all.map((row) => row.name))].sort().join(', ');
    throw new Error(`there is no ${wanted} in this structure. It has: ${names}`);
  }
  if (named.length === 1) return { ...named[0], dropped: [] };

  // Several. The pick decides, if there was one.
  if (hotspots.length) {
    const sorted = [...named].sort((a, b) => nearestGap(structure, structure.residues[a.index], hotspots)
      - nearestGap(structure, structure.residues[b.index], hotspots));
    const chosen = sorted[0];
    return {
      ...chosen,
      // Recorded rather than silent: the others are dropped from the file that
      // gets sent, and that is a thing somebody has to be able to read back.
      dropped: sorted.slice(1).filter((row) => row.name === chosen.name)
        .map((row) => `${row.chain}${row.seq}`),
    };
  }
  const list = named.map((row) => `${row.name} ${row.chain}${row.seq}`).join(', ');
  throw new Error(`this structure has more than one candidate (${list}). Pick a `
    + 'residue beside the one you mean, or name it — upstream take every copy of a '
    + 'name as a single molecule, so the choice cannot be left open');
}

/**
 * The atoms to send: the cropped polymer spans, plus exactly one ligand.
 *
 * Deliberately not `cropMask` with `includeLigands`, which keeps every
 * non-polymer residue inside the cropped chains -- waters, buffer, and the
 * other three copies of the ion. What this model is shown has to be what was
 * chosen.
 */
export function rfaaMask(structure, spans, ligand) {
  const wanted = new Map(spans.map((s) => [s.chain, s]));
  const mask = new Uint8Array(structure.atomCount);
  for (const res of structure.residues) {
    const span = wanted.get(structure.chains[res.chainIndex].id);
    if (!span || res.seq < span.from || res.seq > span.to) continue;
    if (res.kind !== Kind.PROTEIN && res.kind !== Kind.NUCLEIC) continue;
    for (let i = res.start; i <= res.end; i++) mask[i] = 1;
  }
  const chosen = structure.residues[ligand.index];
  for (let i = chosen.start; i <= chosen.end; i++) mask[i] = 1;
  return mask;
}

/**
 * Motif scaffolding for the all-atom fork, which separates a block's fragments
 * with commas where RFdiffusion uses slashes (`con.split(",")` in its own
 * contigs.py). One character, and getting it wrong is silent: a slash-separated
 * contig arrives as one fragment that is neither a chain nor a length.
 *
 * One chain only, and refused rather than mangled if there are more.
 * `aa_model.make_indep` flattens every protein residue into one chain and bonds
 * it consecutively with `get_protein_bond_feats`, so a motif taken from two
 * chains comes out joined end to end -- a covalent bond between two things that
 * are not bonded, which the model then designs around.
 */
export function rfaaMotifContigs(spans, lengthMin, lengthMax) {
  if (!spans.length) return `${lengthMin}-${lengthMax}`;
  if (spans.length > 1) {
    const names = spans.map((s) => s.pdbChain || s.chain).join(', ');
    throw new Error(`the motif covers chains ${names}, and RFdiffusionAA models one `
      + 'protein chain and one ligand: it would bond the fragments of the two chains '
      + 'together. Crop to one chain, or use RFdiffusion motif scaffolding, which has '
      + 'no ligand');
  }
  const span = spans[0];
  const runs = span.runs && span.runs.length ? span.runs : [[span.from, span.to]];
  const motif = runs.reduce((n, [from, to]) => n + (to - from + 1), 0);
  const gaps = runs.length + 1;
  const low = Math.max(0, Math.floor((lengthMin - motif) / gaps));
  const high = Math.max(low, Math.ceil((lengthMax - motif) / gaps));
  const pad = `${low}-${high}`;
  const chain = span.pdbChain || span.chain;
  const pieces = [pad];
  for (const [from, to] of runs) pieces.push(`${chain}${from}-${to}`, pad);
  return pieces.join(',');
}

/** The contig for an RFdiffusionAA protocol. */
export function rfaaContigsFor(mode, spans, lengthMin, lengthMax) {
  if (mode === 'ligand_motif') return rfaaMotifContigs(spans, lengthMin, lengthMax);
  // Ligand only: the protein in the file is context the contig keeps none of,
  // so the whole contig is the length to build.
  return lengthMin === lengthMax ? `${lengthMin}-${lengthMin}` : `${lengthMin}-${lengthMax}`;
}

/**
 * The same job, for the engine that designs around a ligand.
 *
 * Separate from buildJobSpec for the reason buildEsm3Spec is: almost nothing is
 * shared. The contig has a different separator, the file that gets sent is
 * chosen rather than cropped wholesale, and the one thing the model must be
 * told -- which molecule -- has no equivalent in any other builder.
 *
 * @param {{
 *   structure: Structure, label: string, chainMatrices?: number[][],
 *   hotspots: number[], cropRadius?: number, lengthMin: number, lengthMax: number,
 *   numDesigns?: number, seed?: number, model?: string, mode?: string,
 *   ligand?: string, contigs?: string, options?: object, volume?: object|null,
 * }} input
 */
export function buildRfaaSpec(input) {
  const {
    structure, label, chainMatrices = null, hotspots = [], cropRadius = 12,
    lengthMin = 100, lengthMax = 150, numDesigns = 1, seed = 0, model = 'mock',
    mode = 'ligand', ligand = '', contigs = '', options = {}, volume = null,
  } = input;

  const needs = RFAA_MODE_NEEDS[mode] || RFAA_MODE_NEEDS.ligand;
  if (!structure || !structure.atomCount) {
    throw new Error('RFdiffusionAA designs around a ligand that is in a file, so it '
      + 'needs one: open the structure the cofactor or ion is in');
  }
  if (needs.site === 'required' && !hotspots.length) {
    throw new Error('pick the residues to keep (Pick site, then click). That is the '
      + 'motif this protocol rebuilds the protein around');
  }
  if (lengthMin < 4 || lengthMax < lengthMin) throw new Error('design length range is not usable');

  const chosen = chooseLigand(structure, hotspots, ligand);

  // The crop travels whether or not the contig keeps any of it, and that is not
  // tidiness. `aa_model.make_indep` numbers the ligand from the last protein
  // residue -- `arange(max(idx_prot), ...)` -- so a file with no protein in it
  // raises inside the sampler. With nothing picked the crop is taken around the
  // ligand itself, which is also the right answer: it is the pocket.
  const seed_residues = hotspots.length ? hotspots : [chosen.index];
  let spans = cropSpans(structure, seed_residues, cropRadius);
  if (!spans.length) {
    throw new Error(`there is no protein within ${cropRadius} A of `
      + `${chosen.name} ${chosen.chain}${chosen.seq}. RFdiffusionAA needs protein in the `
      + 'file even when the design keeps none of it, so widen the crop radius or open a '
      + 'structure where the ligand is bound to something');
  }
  // The motif protocol writes the picked chain's span into the contig, so it
  // has to be the chain that was picked -- not a neighbour the radius caught.
  if (needs.site === 'required') {
    const picked = new Set(hotspots.map((index) => structure.residues[index].chainIndex));
    const mine = spans.filter((span) => picked.has(span.chainIndex));
    if (mine.length) spans = mine;
  }

  const mask = rfaaMask(structure, spans, chosen);
  const entry = { structure, mask, chainMatrices };
  const chainIds = chainIdsFor([entry])[0];
  for (const span of spans) span.pdbChain = chainIds.get(span.chainIndex) || span.chain;
  const pdb = writePDB([entry], { title: `proteinCAD RFdiffusionAA input: ${label}` });
  let atoms = 0;
  for (let i = 0; i < mask.length; i++) atoms += mask[i];

  const auto = rfaaContigsFor(mode, spans, lengthMin, lengthMax);
  // Upstream pass `contigmap.length` alongside a motif contig so the flexible
  // stretches are sized to land on a total. Set here rather than left to the
  // user, and only when they have not said otherwise.
  const run = { numDesigns, seed, ...options };
  if (mode === 'ligand_motif' && !run.length) {
    run.length = `${lengthMin}-${lengthMax}`;
  }

  return {
    version: 1,
    kind: 'binder',
    engine: 'rfdiffusion_aa',
    mode,
    model,
    target: {
      name: label,
      // Never hotspots: this model has no interface conditioning, and the
      // picked residues are either the motif or the thing that said which copy
      // of the ligand.
      hotspots: [],
      // The one thing the model must be told, as the residue name it matches
      // on -- and the instance that name was resolved to, so a design can be
      // traced back to the atom it was built around.
      ligand: chosen.name,
      ligandResidue: {
        chain: chainIds.get(chosen.chainIndex) || chosen.chain,
        seq: chosen.seq,
        atoms: chosen.atoms,
        ion: chosen.ion,
      },
      ligandDropped: chosen.dropped,
      chainMap: Object.fromEntries(spans.map((s) => [s.chain, s.pdbChain])),
      spans,
      residues: spans.reduce(
        (sum, s) => sum + (s.runs || [[s.from, s.to]])
          .reduce((n, [from, to]) => n + (to - from + 1), 0), 0),
      atoms,
      pdb,
    },
    binder: {
      lengthMin,
      lengthMax,
      contigs: String(contigs || '').trim() || auto,
      autoContigs: auto,
    },
    volume,
    run,
  };
}

/**
 * How each RFdiffusion3 protocol treats the scene. Checked against RFD3_MODES in
 * tools/check_server.py, like the tables above.
 *
 * `site` is whether residues have to be picked, `ligand` whether a molecule has
 * to be named. Eleven protocols and one model, so the differences are all here:
 * which atoms are sent, and what the picked residues are *for* -- a patch to
 * aim at, a motif to keep, the chain that makes up an axle, the chain to vary.
 */
export const RFD3_MODE_NEEDS = {
  binder: { target: 'required', hotspots: 'required', ligand: 'optional', site: 'required' },
  ligand: { target: 'required', hotspots: 'ignored', ligand: 'required', site: 'optional' },
  enzyme: { target: 'required', hotspots: 'ignored', ligand: 'optional', site: 'required' },
  motif: { target: 'required', hotspots: 'ignored', ligand: 'optional', site: 'required' },
  monomer: { target: 'none', hotspots: 'ignored', ligand: 'none', site: 'none' },
  symmetric: { target: 'none', hotspots: 'ignored', ligand: 'none', site: 'none' },
  rotor: { target: 'required', hotspots: 'optional', ligand: 'none', site: 'optional' },
  nucleic: { target: 'required', hotspots: 'optional', ligand: 'none', site: 'optional' },
  macrocycle: { target: 'optional', hotspots: 'optional', ligand: 'none', site: 'optional' },
  partial: { target: 'required', hotspots: 'ignored', ligand: 'optional', site: 'optional' },
  redesign: { target: 'required', hotspots: 'ignored', ligand: 'optional', site: 'optional' },
};

/**
 * ProDiT's protocols, and every one of them needs nothing from the scene.
 *
 * That is the whole table and it is not an oversight: this engine conditions on
 * a length and, for one protocol, a Gene Ontology term. There is no target, no
 * patch to aim at and no ligand -- the published checkpoints have no ligand
 * head at all -- so a structure on screen is never read.
 */
export const PRODIT_MODE_NEEDS = {
  codesign: { target: 'none', hotspots: 'ignored', ligand: 'none', site: 'none' },
  function: { target: 'none', hotspots: 'ignored', ligand: 'none', site: 'none' },
  multistate: { target: 'none', hotspots: 'ignored', ligand: 'none', site: 'none' },
};

/**
 * The job spec for a ProDiT design.
 *
 * Much the shortest builder here, because there is nothing to resolve: no crop,
 * no contig, no ligand, no selection. The server works the whole job out from
 * the length and the settings (`prodit_plan`), so what this does is put them in
 * the envelope and refuse the two things that would otherwise be refused a
 * round trip later.
 *
 * `target` is still present and still empty, because every reader downstream --
 * the preview, the job list, `summariseSpec` -- expects the shape.
 */
export function buildProditSpec(input) {
  const {
    label = 'de novo', lengthMin = 100, lengthMax = 100, numDesigns = 4, seed = 0,
    model = 'mock', mode = 'codesign', options = {},
  } = input;

  const needs = PRODIT_MODE_NEEDS[mode];
  if (!needs) {
    throw new Error(`ProDiT has no protocol called ${mode}: `
      + Object.keys(PRODIT_MODE_NEEDS).join(', '));
  }
  if (mode === 'multistate') {
    // Refused here as well as on the server, in the same words, so the panel
    // does not spend a round trip on a protocol that is not wired up.
    throw new Error('the two-state protocol is not wired up: upstream take the starting '
      + 'protein as a .npz in their own packing plus a .npy mask, and ship two examples and '
      + 'no way to make either from a PDB. Two states of one protein is RFdiffusion3 plus '
      + 'switch_evidence');
  }
  const run = { numDesigns, seed, ...options };
  if (mode !== 'function' && run.goTerms && String(run.goTerms).length) {
    throw new Error(`GO terms are the function protocol's: ${mode} does not take them, and `
      + 'sending them to it would condition on nothing');
  }
  if (mode === 'function' && !(run.goTerms && String(run.goTerms).length)) {
    throw new Error('the GO protocol needs at least one term, as an id: GO:0004089');
  }
  // One exact number, not a range. The top of the range is what is used, and
  // the server says so in a note rather than this file choosing quietly.
  const length = Number(run.length) || Number(lengthMax) || Number(lengthMin) || 0;
  if (!(length >= 16)) throw new Error('ProDiT needs a length, and 16 residues is the floor');

  return {
    version: 1,
    kind: 'binder',
    engine: 'prodit',
    mode,
    model,
    target: {
      name: label,
      picked: [],
      hotspots: [],
      ligand: '',
      ligands: [],
      ligandDropped: [],
      ligandMap: {},
      chainMap: {},
      spans: [],
      residues: 0,
      atoms: 0,
      pdb: '',
    },
    binder: { lengthMin: length, lengthMax: length, contigs: '', autoContigs: '' },
    volume: null,
    run,
  };
}

/**
 * Which molecules an RFdiffusion3 job is about.
 *
 * More than one is ordinary here -- a substrate and a cofactor, a pair of zincs
 * -- so this returns a list, and each is a molecule of its own rather than, as
 * upstream's older engine would have it, part of one molecule that does not
 * exist. What has to be asked is which *copy*: a name with four copies is
 * narrowed to the one nearest the picked residues, `ZN*` means all of them, and
 * a chain and number (`B301`) means that one. Anything still open is an error
 * naming the candidates.
 */
export function rfd3Ligands(structure, hotspots = [], asked = '', required = false) {
  const all = ligandsIn(structure);
  const label = (row) => `${row.chain}${row.seq}`;
  const tokens = String(asked || '').split(/[,\s]+/).map((t) => t.trim()).filter(Boolean);
  const nearestOf = (rows) => [...rows].sort((a, b) =>
    nearestGap(structure, structure.residues[a.index], hotspots)
    - nearestGap(structure, structure.residues[b.index], hotspots))[0];
  const list = (rows) => rows.map((row) => `${row.name} ${label(row)}`).join(', ');
  const chosen = [];
  const dropped = [];
  const take = (row) => { if (!chosen.some((c) => c.index === row.index)) chosen.push(row); };

  if (!tokens.length) {
    if (!required) return { chosen, dropped };
    if (!all.length) {
      throw new Error('this structure has no ligand or ion in it, and this protocol designs '
        + 'around one. Open a structure that has it in its coordinates');
    }
    if (all.length === 1) take(all[0]);
    else if (hotspots.length) take(nearestOf(all));
    else {
      throw new Error(`which molecule? This structure has ${list(all)}. Name one, or pick a `
        + 'residue beside the one you mean');
    }
    return { chosen, dropped };
  }
  for (const token of tokens) {
    const every = token.endsWith('*');
    const name = (every ? token.slice(0, -1) : token).toUpperCase();
    const named = all.filter((row) => row.name.toUpperCase() === name);
    if (!named.length) {
      const exact = all.filter((row) => label(row).toUpperCase() === name);
      if (!exact.length) {
        throw new Error(`there is no ligand ${token} in this structure. It has: `
          + `${all.length ? list(all) : 'none'}`);
      }
      exact.forEach(take);
    } else if (every || named.length === 1) named.forEach(take);
    else if (hotspots.length) {
      const near = nearestOf(named);
      take(near);
      for (const row of named) if (row.index !== near.index) dropped.push(label(row));
    } else {
      throw new Error(`there are ${named.length} copies of ${name} (${named.map(label).join(', ')}). `
        + `Pick a residue beside the one you mean, name it by chain and number, or write ${name}* `
        + 'for all of them');
    }
  }
  return { chosen, dropped };
}

/** One residue or span, as this model's contigs write it. */
function rfd3Span(chain, from, to) {
  return from === to ? `${chain}${from}` : `${chain}${from}-${to}`;
}

/** A residue range the model can name: one letter of chain, no negative number. */
function rfd3Runs(span) {
  return runsOf(span)
    .map(([from, to]) => [Math.max(0, from), to])
    .filter(([from, to]) => to >= from);
}

/**
 * The contig for an RFdiffusion3 protocol.
 *
 * Everything is separated by commas, a chain break is a piece of its own
 * (`/0`), and the new chain comes first -- upstream's own order for a binder --
 * except against nucleic acid, where theirs comes last.
 *
 * A gap in a held chain becomes a chain break, which is the one choice here
 * worth arguing about. Upstream number a contig's pieces straight through, so
 * `A17-100,A105-131` tells the model residues 100 and 105 are bonded; across a
 * disordered loop they are not, and they may be fifteen angstroms apart.
 */
export function rfd3ContigsFor(mode, spans, pickedRuns, lengthMin, lengthMax) {
  const fresh = lengthMin === lengthMax ? `${lengthMin}` : `${lengthMin}-${lengthMax}`;
  const held = spans.flatMap((span) => rfd3Runs(span)
    .map(([from, to]) => rfd3Span(span.pdbChain || span.chain, from, to)));
  if (mode === 'binder' || mode === 'rotor') return [fresh, ...held].join(',/0,');
  if (mode === 'macrocycle') return held.length ? [fresh, ...held].join(',/0,') : '';
  if (mode === 'nucleic') return [...held, fresh].join(',/0,');
  if (mode === 'motif') {
    const count = pickedRuns.reduce((n, run) => n + (run.to - run.from + 1), 0);
    const gaps = pickedRuns.length + 1;
    const low = Math.max(0, Math.floor((lengthMin - count) / gaps));
    const high = Math.max(low, Math.ceil((lengthMax - count) / gaps));
    const pad = `${low}-${high}`;
    return [pad, ...pickedRuns.flatMap((run) => [rfd3Span(run.chain, run.from, run.to), pad])]
      .join(',');
  }
  if (mode === 'redesign') {
    return spans.map((span) => rfd3Runs(span)
      .map(([from, to]) => rfd3Span(span.pdbChain || span.chain, from, to)).join(','))
      .join(',/0,');
  }
  return '';
}

/** Whole chains as spans, for the protocols that send chains rather than a crop. */
function chainSpans(structure, wanted) {
  const spans = new Map();
  for (const res of structure.residues) {
    if (!wanted(res)) continue;
    const chain = structure.chains[res.chainIndex];
    const span = spans.get(chain.index) || {
      chain: chain.id, chainIndex: chain.index, from: res.seq, to: res.seq, seqs: [],
    };
    span.from = Math.min(span.from, res.seq);
    span.to = Math.max(span.to, res.seq);
    span.seqs.push(res.seq);
    spans.set(chain.index, span);
  }
  return [...spans.values()].map(({ seqs, ...span }) =>
    ({ ...span, residues: seqs.length, runs: consecutiveRuns(seqs) }));
}

/**
 * The same job, for RFdiffusion3.
 *
 * What this decides is which atoms travel and what the picked residues mean.
 * Everything after that -- which atoms are held, what the hotspots are, the
 * whole of the document the model reads -- is worked out on the other side by
 * `rfd3_plan`, from this file, in the one place that the server checks a job
 * with and the worker runs it from. So there is no second opinion here about
 * what a selection resolves to.
 *
 * @param {{
 *   structure?: Structure, label: string, chainMatrices?: number[][],
 *   hotspots: number[], cropRadius?: number, lengthMin: number, lengthMax: number,
 *   numDesigns?: number, seed?: number, model?: string, mode?: string,
 *   ligand?: string, contigs?: string, options?: object, volume?: object|null,
 * }} input
 */
export function buildRfd3Spec(input) {
  const {
    structure, label, chainMatrices = null, hotspots = [], cropRadius = 12,
    lengthMin = 60, lengthMax = 100, numDesigns = 1, seed = 0, model = 'mock',
    mode = 'binder', ligand = '', contigs = '', options = {}, volume = null,
  } = input;

  const needs = RFD3_MODE_NEEDS[mode];
  if (!needs) {
    throw new Error(`RFdiffusion3 has no protocol called ${mode}: `
      + Object.keys(RFD3_MODE_NEEDS).join(', '));
  }
  const loaded = Boolean(structure && structure.atomCount);
  if (needs.target === 'required' && !loaded) {
    throw new Error('this protocol works from a structure: open the one to build against');
  }
  if (needs.site === 'required' && !hotspots.length) {
    throw new Error(mode === 'binder'
      ? 'pick the residues to aim at: three to six, on one patch'
      : 'pick the residues of the site to keep (Pick site, then click)');
  }
  const sized = mode !== 'partial' && mode !== 'redesign';
  if (sized && (lengthMin < 2 || lengthMax < lengthMin)) {
    throw new Error('the length range is not usable');
  }
  if (Object.prototype.hasOwnProperty.call(options, 'extra') && options.extra) {
    throw new Error('RFdiffusion3 has no free-form overrides: everything that can be set is a '
      + 'setting in the panel');
  }

  const wantsTarget = loaded && needs.target !== 'none'
    && !(needs.target === 'optional' && !hotspots.length);
  const isPolymer = (res) => res.kind === Kind.PROTEIN || res.kind === Kind.NUCLEIC;
  const pickedChains = new Set(hotspots.map((index) => structure.residues[index].chainIndex));

  let spans = [];
  let ligands = { chosen: [], dropped: [] };
  let axis = null;
  if (wantsTarget) {
    if (needs.ligand !== 'none') {
      ligands = rfd3Ligands(structure, hotspots, ligand, needs.ligand === 'required');
    }
    if (mode === 'rotor') {
      const chosen = (res) => res.kind === Kind.PROTEIN
        && (!pickedChains.size || pickedChains.has(res.chainIndex));
      spans = chainSpans(structure, chosen);
      if (!spans.length) throw new Error('the axle has to be protein, and nothing picked is');
      const part = singleComponent(structure, [...new Set(spans.map((s) => s.chain))],
        chainMatrices, 'axle');
      // A symmetric axle has an axis to measure; anything else is taken to turn
      // about its length, which is said so rather than assumed quietly.
      const found = spans.length > 1 ? componentAxis(part) : null;
      const shape = found && found.fold >= 2 ? found : inertiaAxis(part);
      axis = {
        direction: shape.direction.map((v) => +v.toFixed(5)),
        point: shape.point.map((v) => +v.toFixed(3)),
        fold: found && found.fold >= 2 ? found.fold : 0,
        from: found && found.fold >= 2 ? `the axle's own C${found.fold} symmetry`
          : 'the long axis of the axle, which has no symmetry of its own to measure',
      };
    } else if (mode === 'nucleic') {
      const near = hotspots.length ? new Set(cropSpans(structure, hotspots, cropRadius, 1)
        .map((s) => s.chainIndex)) : null;
      spans = chainSpans(structure, (res) => res.kind === Kind.NUCLEIC
        && (!near || near.has(res.chainIndex)));
      if (!spans.length) {
        throw new Error(hotspots.length
          ? 'there is no DNA or RNA near the residues you picked'
          : 'there is no DNA or RNA in this structure');
      }
    } else if (mode === 'partial' || mode === 'redesign') {
      const whole = (res) => isPolymer(res)
        && (!pickedChains.size || pickedChains.has(res.chainIndex));
      spans = chainSpans(structure, whole);
      if (pickedChains.size) {
        // What the varying chain sits against goes too, as a crop: it is held,
        // and it is why a variation of a binder is still a binder.
        const seeds = structure.residues.map((res, index) => [res, index])
          .filter(([res]) => whole(res)).map(([, index]) => index);
        for (const span of cropSpans(structure, seeds, Math.min(cropRadius, 12))) {
          if (!pickedChains.has(span.chainIndex)) spans.push(span);
        }
      }
      if (!spans.length) throw new Error('there is no polymer here to vary');
    } else if (mode === 'ligand') {
      spans = [];
    } else if ((mode === 'enzyme' || mode === 'motif') && options.symmetry) {
      // A symmetric motif is read off every chain in the file.
      spans = chainSpans(structure, isPolymer);
    } else {
      spans = cropSpans(structure, hotspots, cropRadius, mode === 'binder' ? 4 : 1);
      if (!spans.length) throw new Error('no polymer found near the picked residues');
    }
  }

  let pdb = '';
  let atoms = 0;
  let chainIds = new Map();
  if (wantsTarget) {
    const mask = new Uint8Array(structure.atomCount);
    const inSpan = new Map(spans.map((s) => [s.chainIndex, s]));
    for (const res of structure.residues) {
      const span = inSpan.get(res.chainIndex);
      if (!span || !isPolymer(res) || res.seq < span.from || res.seq > span.to) continue;
      for (let i = res.start; i <= res.end; i++) mask[i] = 1;
    }
    for (const row of ligands.chosen) {
      const res = structure.residues[row.index];
      for (let i = res.start; i <= res.end; i++) mask[i] = 1;
    }
    const entry = { structure, mask, chainMatrices };
    chainIds = chainIdsFor([entry])[0];
    for (const span of spans) span.pdbChain = chainIds.get(span.chainIndex) || span.chain;
    pdb = writePDB([entry], { title: `proteinCAD RFdiffusion3 input: ${label}` });
    for (let i = 0; i < mask.length; i++) atoms += mask[i];
  }

  // Around a ligand the pick only says which copy, and the residues picked are
  // not in the file at all.
  const polymerPicks = wantsTarget && mode !== 'ligand'
    ? hotspots.filter((index) => isPolymer(structure.residues[index])) : [];
  const picked = wantsTarget ? hotspotLabels(structure, polymerPicks, chainIds) : [];
  const pickedByChain = new Map();
  for (const text of picked) {
    const seqs = pickedByChain.get(text[0]) || [];
    seqs.push(Number(text.slice(1)));
    pickedByChain.set(text[0], seqs);
  }
  const pickedRuns = [...pickedByChain].flatMap(([chain, seqs]) =>
    consecutiveRuns(seqs).map(([from, to]) => ({ chain, from, to })));

  const auto = rfd3ContigsFor(mode, spans, pickedRuns, lengthMin, lengthMax);
  const run = { numDesigns, seed, ...options };
  // Where the shape was drawn is where the protein should go, and this is the
  // one engine here with a setting that means exactly that. Only for something
  // built beside a target: around a ligand the origin is the ligand.
  const beside = mode === 'binder' || mode === 'nucleic' || (mode === 'macrocycle' && wantsTarget);
  let origin = '';
  if (beside && volume && volume.centre && !run.oriToken) {
    run.oriToken = volume.centre.join(',');
    origin = 'the drawn shape';
  }

  return {
    version: 1,
    kind: 'binder',
    engine: 'rfdiffusion3',
    mode,
    model,
    target: {
      name: label,
      // What was picked, always; and the same labels as hotspots only where a
      // pick is something to aim at.
      picked,
      hotspots: needs.hotspots === 'ignored' || mode === 'rotor' ? [] : picked,
      ligand: ligands.chosen
        .map((row) => `${chainIds.get(row.chainIndex) || row.chain}${row.seq}`).join(','),
      ligands: ligands.chosen.map((row) => ({
        name: row.name, chain: row.chain, seq: row.seq, atoms: row.atoms, ion: row.ion,
      })),
      ligandDropped: ligands.dropped,
      // What each was called on screen, against the file: a ligand can share a
      // chain with the protein it is bound to and be written under another, so
      // the chain map below cannot say this.
      ligandMap: Object.fromEntries(ligands.chosen.map((row) => [`${row.chain}${row.seq}`,
        `${chainIds.get(row.chainIndex) || row.chain}${row.seq}`])),
      ...(axis ? { axis } : {}),
      ...(origin ? { origin } : {}),
      chainMap: Object.fromEntries(spans.map((s) => [s.chain, s.pdbChain])),
      spans,
      residues: spans.reduce((sum, s) => sum + runsOf(s)
        .reduce((n, [from, to]) => n + (to - from + 1), 0), 0),
      atoms,
      pdb,
    },
    binder: {
      lengthMin,
      lengthMax,
      contigs: String(contigs || '').trim() || auto,
      autoContigs: auto,
    },
    volume,
    run,
  };
}

/** A short, readable version of the spec for the preview box (no PDB blob). */
export function summariseSpec(spec) {
  const copy = JSON.parse(JSON.stringify(spec));
  // A protocol that designs from nothing has no target to summarise, and
  // `<0 atoms>` reads as a failure rather than as the point.
  copy.target.pdb = spec.target.pdb
    ? `<${spec.target.atoms} atoms, ${Math.round(spec.target.pdb.length / 1024)} kB>`
    : '<none: this protocol designs from nothing>';
  return copy;
}

/* ------------------------------------------------------ chains that are typed */

/**
 * Chains for a prediction, from FASTA whose header says what each one is.
 *
 *     >protein copies=2
 *     MKV...
 *     >ligand ccd
 *     ATP
 *     >ligand smiles
 *     CCO
 *
 * A header with none of the four words is a protein, so a plain FASTA file
 * works. A ligand has to say which way it is named: `CCO` is ethanol as a
 * SMILES and a different molecule as a component code, and guessing would pick
 * one without saying so.
 *
 * Returns { entities, problems }; nothing here throws, because it runs as
 * somebody types.
 */
export function parseEntities(text) {
  const entities = [];
  const problems = [];
  let current = null;
  for (const raw of String(text || '').split(/\r?\n/)) {
    const line = raw.trim();
    if (!line) continue;
    if (line.startsWith('>')) {
      const words = line.slice(1).trim().split(/\s+/).filter(Boolean);
      const type = words.map((w) => w.toLowerCase())
        .find((w) => ['protein', 'dna', 'rna', 'ligand'].includes(w)) || 'protein';
      current = { type, value: '' };
      for (const word of words) {
        const [key, value] = word.split('=');
        if (key === 'copies') current.copies = Number(value);
        else if (key === 'id' && value) current.id = value;
        else if (key.toLowerCase() === 'cyclic') current.cyclic = true;
        else if (['ccd', 'smiles'].includes(key.toLowerCase())) current.by = key.toLowerCase();
      }
      entities.push(current);
      continue;
    }
    if (!current) { current = { type: 'protein', value: '' }; entities.push(current); }
    current.value += line;
  }
  const out = entities.map((entry, index) => {
    const label = `chain ${index + 1}`;
    if (!entry.value) problems.push(`${label} is empty`);
    if (entry.copies !== undefined && !(Number.isInteger(entry.copies) && entry.copies > 0)) {
      problems.push(`${label}: copies is a whole number`);
    }
    const shared = { ...(entry.copies > 1 ? { copies: entry.copies } : {}),
                     ...(entry.id ? { id: entry.id } : {}) };
    if (entry.type === 'ligand') {
      if (!entry.by) problems.push(`${label}: say \`ligand ccd\` or \`ligand smiles\``);
      return { type: 'ligand', [entry.by || 'ccd']: entry.value, ...shared };
    }
    return { type: entry.type, sequence: entry.value.toUpperCase(),
             ...(entry.cyclic ? { cyclic: true } : {}), ...shared };
  });
  return { entities: out, problems };
}

/**
 * What an architecture needs: its protocol, and the symmetry each component has
 * to arrive with. Null for one this build does not dock.
 *
 * The mirror of `dock_architecture` in colab_worker.py, which is the one that
 * decides. This is only how many rows to draw and what to write beside them, and
 * tools/check_dock.py holds the two to the same answers.
 */
export function dockArchitecture(text) {
  const name = String(text || '').trim().toUpperCase().replace(/\s+/g, '');
  const out = (mode, nfold) => ({ id: name, mode, nfold });
  let found = /^C(\d+)(STACK)?$/.exec(name);
  if (found) {
    const n = Number(found[1]);
    if (n < 2 || n > 60) return null;
    return out(found[2] ? 'stack' : 'cyclic', [1]);
  }
  if (name === 'ASYM') return out('pair', [1, 1]);
  if (name === 'SCORE') return out('score', [1, 1]);
  found = /^D(\d)_(\d)$/.exec(name);
  if (found) {
    const [n, fold] = [Number(found[1]), Number(found[2])];
    if (![2, 3, 4, 5, 6, 8].includes(n) || (fold !== 2 && fold !== n)) return null;
    return out('dihedral', [fold]);
  }
  found = /^D([2-8])2$/.exec(name);
  if (found) return out('dihedral', [Number(found[1]), 2]);
  if (['T2', 'T3', 'O2', 'O3', 'O4', 'I2', 'I3', 'I5', 'T32', 'T33', 'O32', 'O42', 'O43',
       'I32', 'I52', 'I53', 'O432', 'I532'].includes(name)) {
    return out('cage', [...name.slice(1)].map(Number));
  }
  if (['P6_32', 'P6_62', 'P6_63', 'P4_42', 'P4_44', 'P3_33', 'P6_632'].includes(name)) {
    return out('layer', [...name.split('_')[1]].map(Number));
  }
  found = /^AXLE_(\d+)(?:_(\d+)_(\d+))?$/.exec(name);
  if (found) {
    if (found[2] && found[1] !== '1') return null;
    const folds = found[2] ? [Number(found[2]), Number(found[3])]
      : [Number(found[1]), Number(found[1])];
    if (Math.min(...folds) < 1 || Math.max(...folds) > 60) return null;
    return out('axle', folds);
  }
  found = /^PLUG_C(\d+)$/.exec(name);
  if (found) {
    const n = Number(found[1]);
    return n < 2 || n > 60 ? null : out('plug', [1, n]);
  }
  return null;
}

/* ---------------------------------------------------------- stage two: the sequence

   What chooses the amino acids, and what that changes. Pure functions and kept
   here rather than in the panel, because the panel imports three.js and cannot be
   run to be checked, and because the numbers they decide -- which weights a job
   needs, which runner it goes to, which keys it carries -- are the ones that fail
   without saying so. */

/** LigandMPNN's checkpoints, by the coordinate noise they were trained with, in angstroms. */
export const LIGANDMPNN_NOISE = [0.05, 0.1, 0.2, 0.3];

/** The models the folding check needs, by which model folds. */
export const FOLDER_NEEDS = {
  boltz1: ['proteinmpnn', 'boltz1'],
  // The same program over a second checkpoint, so there is no image in this and
  // only weights. Never what `auto` settles on -- the server decides that, and
  // Boltz-2's numbers are not Boltz-1's.
  boltz2: ['proteinmpnn', 'boltz2'],
  esmfold: ['proteinmpnn', 'esmfold'],
};

/**
 * The weights stage two cannot run without.
 *
 * ProteinMPNN is replaced by LigandMPNN only when LigandMPNN is *named*. Left to
 * `auto` the server settles it from what the structure holds and what the machine
 * has, and a panel that guessed would grey out Run for weights nobody needs.
 */
export function foldNeeds(design, machine = null) {
  // Folding against the target asks for a model that can, which is either Boltz:
  // the one that was named if one was, and Boltz-1 otherwise.
  const folder = design.foldWith === 'complex'
    ? (design.folder === 'boltz2' ? 'boltz2' : 'boltz1')
    : design.folder;
  const wanted = FOLDER_NEEDS[folder] || (machine && machine.fold_needs) || [];
  // The same substitution for DynamicMPNN, which the panel cannot select but a
  // restored campaign's design settings can carry. ProteinMPNN stays in the list
  // beside it: a DynamicMPNN design has no score, so the only thing that can
  // judge one is ProteinMPNN scored against each state.
  if (design.sequencer === 'dynamicmpnn') {
    const swapped = wanted.map((id) => (id === 'proteinmpnn' ? 'dynamicmpnn' : id));
    return swapped.includes('proteinmpnn') ? swapped : swapped.concat('proteinmpnn');
  }
  return design.sequencer === 'ligandmpnn'
    ? wanted.map((id) => (id === 'proteinmpnn' ? 'ligandmpnn' : id))
    : wanted.slice();
}

/**
 * What the panel sends for the sequence step beyond what it always sends.
 *
 * Only what was set: a job that says nothing about any of this is byte for byte
 * the job it was before there was a choice, which is the whole of what lets an
 * older server and an older spec keep meaning what they meant. `noise` and
 * `sideChains` are LigandMPNN's and are drawn only when it is named, so they are
 * sent only then -- a number left in the panel from earlier must not reach a job
 * that no longer shows it, and the server refuses them beside ProteinMPNN.
 */
export function sequencerSettings(design) {
  const out = {};
  const asked = design.sequencer && design.sequencer !== 'auto' ? design.sequencer : '';
  if (asked) out.sequencer = asked;
  if (asked === 'ligandmpnn') {
    const noise = design.noise === '' || design.noise === null || design.noise === undefined
      ? NaN : Number(design.noise);
    if (Number.isFinite(noise)) out.noise = noise;
    if (design.sideChains) out.sideChains = true;
  }
  // DynamicMPNN's own, on the same terms: sent only when it is the one named, so
  // a checkpoint left over from a restored campaign cannot reach a job that no
  // longer shows the control. The server refuses it beside the other two.
  if (asked === 'dynamicmpnn' && design.checkpoint) {
    out.checkpoint = String(design.checkpoint).trim().toLowerCase();
  }
  return out;
}

/**
 * Which runner stage two goes to.
 *
 * The one the panel has selected, unless that cannot choose a sequence the way
 * this job asks and the server has one that can. `ligandmpnn` is LigandMPNN on the
 * server's own machine: it chooses a sequence and does not fold it, so it is the
 * answer to "RFdiffusion3 drew this on my laptop and nothing here folds", and not
 * a replacement for a runner that does both.
 *
 * `abilities` is what the server says each runner can do. A server too old to say
 * is asked by name, which is the list of the runners that are one model.
 */
export function sequenceModel(design, runners = [], abilities = null) {
  const model = design.model;
  if (!Array.isArray(runners) || !runners.includes('ligandmpnn')) return model;
  if (model === 'ligandmpnn' || design.sequencer === 'proteinmpnn') return model;
  const known = abilities && abilities[model];
  const folds = known ? known.fold !== false
    : !['rfd3', 'forge', 'placer', 'rpxdock'].includes(model);
  // `mock` can fold, with an invented sequence; asked for LigandMPNN by name, that
  // is the wrong answer to be given.
  if (!folds || (model === 'mock' && design.sequencer === 'ligandmpnn')) return 'ligandmpnn';
  return model;
}
