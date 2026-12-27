// Pairing two crystal structures of one protein, residue by residue, by sequence.
//
// `morph.js` pairs by chain and residue number. That is right for two models of
// one design -- same construct, same numbering, written by the same code -- and
// wrong for two entries out of the PDB. Two deposits of one protein rarely agree
// on labels: a construct offset, an expression tag, a chain called A in one file
// and C in the other, selenomethionine in place of methionine, a disordered loop
// that is simply absent. Pairing those by number pairs the residues that happen
// to share a label and says nothing about the rest, and the failure is quiet: a
// small motion over a handful of residues reads as "it barely moves" rather than
// as "these two were never compared".
//
// So the pairing is made from the sequences instead, and the labels are only
// reported.
//
//   **Align.** Needleman-Wunsch -- global, both sequences end to end -- with
//   affine gaps (Gotoh: three matrices, so one 40-residue deletion costs about
//   what one 4-residue deletion does plus the length, not ten times as much) and
//   BLOSUM62, which is the substitution matrix every sequence database uses and
//   the reason a conservative difference between two deposits of one protein
//   does not break the alignment.
//
//   **Match the chains.** Greedily, best alignment score first. A two-chain open
//   state against a one-chain closed state must match the chain that *is* the
//   other state, not A to A because both are first in the file; and a protein
//   chain must never be matched to the waters that share its letter.
//
//   **Refuse.** Two different proteins always produce an alignment: glutamine
//   synthetase against calmodulin will align at about a fifth identity and the
//   morph that follows will be a picture of nothing. Below `minIdentity` the
//   chain pair is named, with its identity, and refused. That refusal is the
//   point of the module as much as the pairing is.
//
// What this does not do: it does not know that two chains with the same letter
// are the same molecule (`structure.chains` is split wherever the chain id in
// the file changes, so a protein chain and its waters are separate entries that
// share a letter -- everything here is keyed on the chain *index*), and it does
// not merge two entries that do share a letter. Chains are compared pairwise, so
// a 200-chain assembly costs 200 x 200 alignments; this is built for two states
// of one protein, not for an assembly against an assembly.
//
// Pure arithmetic, no three.js, no node built-ins: it runs in the browser, in
// node under tools/check_align.mjs, and in the server agent through
// web/src/agent/core.js.

import { Kind, residueLetter } from './structure.js';

export class AlignError extends Error {}

/** Every convention in one place. BLAST's gap costs, and an identity floor. */
export const ALIGN_DEFAULTS = Object.freeze({
  gapOpen: -11,                     // the surcharge for starting a gap
  gapExtend: -1,                    // per residue of it, the first one included
  minIdentity: 0.6,                 // below this a chain pair is refused by name
  kinds: [Kind.PROTEIN],            // which chains, and which residues in them
  // Which chains may be considered at all, as {from: ['F'], to: ['E']} or
  // {from: 'A', to: 'A'}. Null means every chain of the right kind. This is how
  // two states that are two chains of ONE deposit are compared -- the three
  // catalytic subunits of F1-ATPase are chains D, E and F of 1BMF, and greedy
  // matching would otherwise pair each with itself and find no motion at all.
  only: null,
});

/* ------------------------------------------------------------- the matrix */

// BLOSUM62, written out rather than fetched: this module has no I/O and the
// table has not changed since 1992. Rows and columns are in this order, which
// is the order the NCBI file uses.
const ORDER = 'ARNDCQEGHILKMFPSTWYV';

const BLOSUM62 = [
  //  A   R   N   D   C   Q   E   G   H   I   L   K   M   F   P   S   T   W   Y   V
  [   4, -1, -2, -2,  0, -1, -1,  0, -2, -1, -1, -1, -1, -2, -1,  1,  0, -3, -2,  0], // A
  [  -1,  5,  0, -2, -3,  1,  0, -2,  0, -3, -2,  2, -1, -3, -2, -1, -1, -3, -2, -3], // R
  [  -2,  0,  6,  1, -3,  0,  0,  0,  1, -3, -3,  0, -2, -3, -2,  1,  0, -4, -2, -3], // N
  [  -2, -2,  1,  6, -3,  0,  2, -1, -1, -3, -4, -1, -3, -3, -1,  0, -1, -4, -3, -3], // D
  [   0, -3, -3, -3,  9, -3, -4, -3, -3, -1, -1, -3, -1, -2, -3, -1, -1, -2, -2, -1], // C
  [  -1,  1,  0,  0, -3,  5,  2, -2,  0, -3, -2,  1,  0, -3, -1,  0, -1, -2, -1, -2], // Q
  [  -1,  0,  0,  2, -4,  2,  5, -2,  0, -3, -3,  1, -2, -3, -1,  0, -1, -3, -2, -2], // E
  [   0, -2,  0, -1, -3, -2, -2,  6, -2, -4, -4, -2, -3, -3, -2,  0, -2, -2, -3, -3], // G
  [  -2,  0,  1, -1, -3,  0,  0, -2,  8, -3, -3, -1, -2, -1, -2, -1, -2, -2,  2, -3], // H
  [  -1, -3, -3, -3, -1, -3, -3, -4, -3,  4,  2, -3,  1,  0, -3, -2, -1, -3, -1,  3], // I
  [  -1, -2, -3, -4, -1, -2, -3, -4, -3,  2,  4, -2,  2,  0, -3, -2, -1, -2, -1,  1], // L
  [  -1,  2,  0, -1, -3,  1,  1, -2, -1, -3, -2,  5, -1, -3, -1,  0, -1, -3, -2, -2], // K
  [  -1, -1, -2, -3, -1,  0, -2, -3, -2,  1,  2, -1,  5,  0, -2, -1, -1, -1, -1,  1], // M
  [  -2, -3, -3, -3, -2, -3, -3, -3, -1,  0,  0, -3,  0,  6, -4, -2, -2,  1,  3, -1], // F
  [  -1, -2, -2, -1, -3, -1, -1, -2, -2, -3, -3, -1, -2, -4,  7, -1, -1, -4, -3, -2], // P
  [   1, -1,  1,  0, -1,  0,  0,  0, -1, -2, -2,  0, -1, -2, -1,  4,  1, -3, -2, -2], // S
  [   0, -1,  0, -1, -1, -1, -1, -2, -2, -1, -1, -1, -1, -2, -1,  1,  5, -2, -2,  0], // T
  [  -3, -3, -4, -4, -2, -2, -3, -2, -2, -3, -2, -3, -1,  1, -4, -3, -2, 11,  2, -3], // W
  [  -2, -2, -2, -3, -2, -1, -2, -3,  2, -1, -1, -2, -1,  3, -3, -2, -2,  2,  7, -1], // Y
  [   0, -3, -3, -3, -1, -2, -2, -3, -3,  3,  1, -2,  1, -1, -2, -2,  0, -3, -1,  4], // V
];

// Letters `residueLetter` can return that are not one of the twenty. The first
// three are real residues the PDB deposits and BLOSUM62 has no row for; the last
// two are the ambiguity codes. Scored as the residue they stand for, never
// counted as an identity.
const STANDS_FOR = { U: 'C', O: 'K', J: 'L', B: 'D', Z: 'E' };

const ROW_OF = new Map();
for (let i = 0; i < ORDER.length; i++) ROW_OF.set(ORDER[i], i);
for (const [letter, like] of Object.entries(STANDS_FOR)) ROW_OF.set(letter, ROW_OF.get(like));

/** What an unknown letter (`X`, a nucleotide, anything else) scores against anything. */
const UNKNOWN_SCORE = -1;

/** BLOSUM62 score for two one-letter codes. */
export function blosum62(a, b) {
  const i = ROW_OF.get(a);
  const j = ROW_OF.get(b);
  if (i === undefined || j === undefined) return UNKNOWN_SCORE;
  return BLOSUM62[i][j];
}

/** Whether two aligned letters count as identical: not unknown, and the same. */
function identical(a, b) {
  return a === b && ROW_OF.has(a);
}

/* ------------------------------------------------------------- the options */

function settings(options, keys, what) {
  if (options === null || typeof options !== 'object' || Array.isArray(options)) {
    throw new AlignError(`${what} takes its options as an object`);
  }
  for (const key of Object.keys(options)) {
    if (!keys.includes(key)) {
      throw new AlignError(`unknown option \`${key}\` -- ${what} takes `
        + `${keys.map((k) => `\`${k}\``).join(', ')}. A misspelt option would otherwise be `
        + 'ignored silently and the defaults used instead.');
    }
  }
  const out = {};
  for (const key of keys) {
    out[key] = options[key] === undefined ? ALIGN_DEFAULTS[key] : options[key];
  }
  if (keys.includes('gapOpen') && (!Number.isFinite(out.gapOpen) || out.gapOpen > 0)) {
    throw new AlignError(`\`gapOpen\` is ${out.gapOpen}; it is a penalty and so is negative `
      + '(the default is -11). A positive one would pay the alignment to open gaps.');
  }
  if (keys.includes('gapExtend') && (!Number.isFinite(out.gapExtend) || out.gapExtend > 0)) {
    throw new AlignError(`\`gapExtend\` is ${out.gapExtend}; it is a penalty and so is negative `
      + '(the default is -1).');
  }
  if (keys.includes('minIdentity')
      && (!Number.isFinite(out.minIdentity) || out.minIdentity < 0 || out.minIdentity > 1)) {
    throw new AlignError(`\`minIdentity\` is ${out.minIdentity}; it is a fraction between 0 and 1 `
      + '(the default is 0.6, which is 60%).');
  }
  if (keys.includes('kinds') && (!Array.isArray(out.kinds) || !out.kinds.length)) {
    throw new AlignError('`kinds` is a non-empty array of residue kinds from `Kind`, '
      + 'for example `[Kind.PROTEIN]`.');
  }
  return out;
}

function lettersOf(sequence, role) {
  if (typeof sequence === 'string') return sequence.toUpperCase();
  if (Array.isArray(sequence)) return sequence.join('').toUpperCase();
  throw new AlignError(`${role} is not a sequence: pass a string of one-letter codes `
    + '(`structure.chainSequence(chain)` makes one).');
}

/* --------------------------------------------------------------- the align */

/**
 * Align two sequences end to end: Needleman-Wunsch, affine gaps, BLOSUM62.
 *
 * `pairs` are `[i, j]` indices into the two sequences, ascending, one per
 * aligned position; `identity` is the fraction of those positions that hold the
 * same residue; `gaps` counts gap *openings*, not gap residues.
 *
 * Global, both ends included, so a terminal tag costs a gap like any other
 * insertion -- which is what keeps the rest of the alignment in register rather
 * than sliding the whole sequence over to meet it.
 */
export function alignSequences(seqA, seqB, options = {}) {
  const { gapOpen, gapExtend } = settings(options, ['gapOpen', 'gapExtend'], '`alignSequences`');
  const a = lettersOf(seqA, 'the first sequence');
  const b = lettersOf(seqB, 'the second sequence');
  const n = a.length;
  const m = b.length;
  if (!n || !m) {
    const length = n + m;
    return {
      pairs: [], identity: 0, aligned: 0, gaps: length ? 1 : 0,
      score: length ? gapOpen + length * gapExtend : 0,
    };
  }

  // Three matrices (Gotoh). M: this position is a pair. X: a gap in B, so A is
  // consumed. Y: a gap in A. A gap of length L costs gapOpen + L * gapExtend,
  // so the first residue of a gap costs -12 with the defaults and each further
  // one -1. Flat arrays with a stride: a 700 x 700 alignment is half a million
  // cells per matrix and an array of arrays of that is a lot of objects.
  const stride = m + 1;
  const cells = stride * (n + 1);
  const NEG = -1e9;
  const M = new Float64Array(cells).fill(NEG);
  const X = new Float64Array(cells).fill(NEG);
  const Y = new Float64Array(cells).fill(NEG);
  // Where each cell came from. M: 0 from M, 1 from X, 2 from Y, at (i-1, j-1).
  // X and Y: 0 opened here (from M), 1 extended (from itself).
  const fromM = new Uint8Array(cells);
  const fromX = new Uint8Array(cells);
  const fromY = new Uint8Array(cells);

  M[0] = 0;
  for (let i = 1; i <= n; i++) {
    X[i * stride] = gapOpen + i * gapExtend;
    fromX[i * stride] = i > 1 ? 1 : 0;
  }
  for (let j = 1; j <= m; j++) {
    Y[j] = gapOpen + j * gapExtend;
    fromY[j] = j > 1 ? 1 : 0;
  }

  const open = gapOpen + gapExtend;
  for (let i = 1; i <= n; i++) {
    const row = i * stride;
    const prev = row - stride;
    const ai = a[i - 1];
    for (let j = 1; j <= m; j++) {
      const at = row + j;
      const diag = prev + j - 1;

      let best = M[diag];
      let which = 0;
      if (X[diag] > best) { best = X[diag]; which = 1; }
      if (Y[diag] > best) { best = Y[diag]; which = 2; }
      M[at] = best + blosum62(ai, b[j - 1]);
      fromM[at] = which;

      const openX = M[prev + j] + open;
      const extendX = X[prev + j] + gapExtend;
      if (extendX > openX) { X[at] = extendX; fromX[at] = 1; }
      else { X[at] = openX; fromX[at] = 0; }

      const openY = M[at - 1] + open;
      const extendY = Y[at - 1] + gapExtend;
      if (extendY > openY) { Y[at] = extendY; fromY[at] = 1; }
      else { Y[at] = openY; fromY[at] = 0; }
    }
  }

  // Trace back from the best of the three corners.
  const last = n * stride + m;
  let state = 0;
  let score = M[last];
  if (X[last] > score) { score = X[last]; state = 1; }
  if (Y[last] > score) { score = Y[last]; state = 2; }

  const pairs = [];
  let same = 0;
  let gaps = 0;
  let i = n;
  let j = m;
  while (i > 0 || j > 0) {
    const at = i * stride + j;
    if (state === 0) {
      pairs.push([i - 1, j - 1]);
      if (identical(a[i - 1], b[j - 1])) same++;
      state = fromM[at];
      i--; j--;
    } else if (state === 1) {
      if (fromX[at] === 0) { gaps++; state = 0; }
      i--;
    } else {
      if (fromY[at] === 0) { gaps++; state = 0; }
      j--;
    }
  }
  pairs.reverse();

  return {
    pairs,
    identity: pairs.length ? round(same / pairs.length, 4) : 0,
    aligned: pairs.length,
    gaps,
    score: round(score, 2),
  };
}

/* -------------------------------------------------------------- the chains */

/**
 * The chains of a structure that are candidates, with their sequence and the
 * residue index of every letter in it.
 *
 * Keyed on the chain index, never on the id: `structure.chains` is split
 * wherever the chain id in the file changes, so 1ANK gives six entries -- A and
 * B of protein, A and B of nucleotide, A and B of water -- and two of them are
 * called A. Matching on the letter would pair a protein chain with waters.
 */
function chainsOf(structure, wanted, role) {
  if (!structure || !Array.isArray(structure.chains) || !Array.isArray(structure.residues)) {
    throw new AlignError(`${role} is not a structure (parse the file first)`);
  }
  const out = [];
  for (let c = 0; c < structure.chains.length; c++) {
    const chain = structure.chains[c];
    if (!wanted.has(chain.kind)) continue;
    let sequence = '';
    const residues = [];
    for (let r = chain.residueStart; r <= chain.residueEnd; r++) {
      const res = structure.residues[r];
      if (!wanted.has(res.kind)) continue;        // the waters and ligands sharing the letter
      sequence += residueLetter(res.name);
      residues.push(r);
    }
    if (!residues.length) continue;
    out.push({ index: c, id: chain.id || '?', sequence, residues });
  }
  return out;
}

const nameOf = (structure) => structure.name || 'the structure';

/**
 * Keep only the chains named, if any were.
 *
 * Named by their letter, which is what somebody reading a paper has; where a
 * letter covers more than one chain entry (a polymer split by a ligand in the
 * middle of its numbering) every entry with that letter is kept, because all of
 * them are that chain.
 */
function restrict(candidates, letters, role, name) {
  if (letters === null || letters === undefined || letters === '') return candidates;
  const wanted = new Set(
    (Array.isArray(letters) ? letters : String(letters).split(/[+,\s]+/))
      .map((letter) => String(letter).trim())
      .filter(Boolean)
  );
  if (!wanted.size) return candidates;
  const kept = candidates.filter((chain) => wanted.has(chain.id));
  if (!kept.length) {
    const had = candidates.map((chain) => chain.id).join(', ') || 'none';
    throw new AlignError(`${role} (${name}) has no chain ${[...wanted].join(' or ')} to align. `
      + `Its chains are ${had}.`);
  }
  return kept;
}

/**
 * Match the chains of two structures by sequence and pair their residues.
 *
 * Every chain of `from` is aligned against every chain of `to` and the pairs are
 * taken greedily, best alignment score first, each chain used once. Ties break
 * on chain order, so the same two files always give the same pairing.
 *
 * `chains[].from` and `.to` are indices into `structure.chains`; `from_id` and
 * `to_id` are the letters, which may repeat. `pairs` are
 * `[fromResidueIndex, toResidueIndex]` -- indices into `structure.residues`,
 * which is what `pairStructures` wants for its `pairs` option -- over every
 * matched chain, ascending.
 *
 * Refuses when nothing reaches `minIdentity`, because two different proteins
 * align too.
 */
export function matchChains(from, to, options = {}) {
  const { gapOpen, gapExtend, minIdentity, kinds, only } = settings(options,
    ['gapOpen', 'gapExtend', 'minIdentity', 'kinds', 'only'], '`matchChains`');
  const wanted = new Set(kinds);
  const left = restrict(chainsOf(from, wanted, 'the first structure'), only && only.from,
    'the first structure', nameOf(from));
  const right = restrict(chainsOf(to, wanted, 'the second structure'), only && only.to,
    'the second structure', nameOf(to));
  const which = kinds.length === 1 && kinds[0] === Kind.PROTEIN ? 'protein ' : '';
  if (!left.length || !right.length) {
    const empty = !left.length ? nameOf(from) : nameOf(to);
    throw new AlignError(`${empty} has no ${which}chains to align, so there is nothing to pair. `
      + 'Check the file parsed, and that the molecule is the kind asked for.');
  }

  const scored = [];
  for (const p of left) {
    for (const q of right) {
      const alignment = alignSequences(p.sequence, q.sequence, { gapOpen, gapExtend });
      scored.push({ p, q, alignment });
    }
  }
  // Best score first; then chain order, so a tie between two identical copies of
  // one chain is settled the same way every run.
  scored.sort((u, v) => v.alignment.score - u.alignment.score
    || u.p.index - v.p.index || u.q.index - v.q.index);

  const usedLeft = new Set();
  const usedRight = new Set();
  const chains = [];
  const pairs = [];
  const refused = [];
  let same = 0;
  let aligned = 0;

  for (const entry of scored) {
    if (usedLeft.has(entry.p.index) || usedRight.has(entry.q.index)) continue;
    const { p, q, alignment } = entry;
    if (alignment.identity < minIdentity) {
      // Not accepted, and not consumed either: a lower-scoring pair may still be
      // the same protein, and only what is left over at the end is reported.
      refused.push(entry);
      continue;
    }
    usedLeft.add(p.index);
    usedRight.add(q.index);
    let chainSame = 0;
    for (const [i, j] of alignment.pairs) {
      if (identical(p.sequence[i], q.sequence[j])) chainSame++;
      pairs.push([p.residues[i], q.residues[j]]);
    }
    same += chainSame;
    aligned += alignment.pairs.length;
    chains.push({
      from: p.index,
      to: q.index,
      from_id: p.id,
      to_id: q.id,
      identity: round(chainSame / Math.max(1, alignment.pairs.length), 4),
      aligned: alignment.pairs.length,
      length_from: p.sequence.length,
      length_to: q.sequence.length,
    });
  }

  if (!chains.length) {
    const best = refused[0];
    throw new AlignError(`these two structures are not two states of one protein. The closest `
      + `their chains come is chain ${best.p.id} of ${nameOf(from)} against chain ${best.q.id} of `
      + `${nameOf(to)}, ${percent(best.alignment.identity)} identical over `
      + `${best.alignment.aligned} aligned positions, and ${percent(minIdentity)} is the least `
      + 'that counts as the same chain. Two different proteins always produce an alignment, and '
      + 'the morph that follows one would be a picture of nothing. Check both files are what you '
      + 'meant; if they really are homologues and you want them paired anyway, lower '
      + '`minIdentity` and read the identity in the result.');
  }

  pairs.sort((u, v) => u[0] - v[0]);

  const unmatchedFrom = left.filter((p) => !usedLeft.has(p.index)).map((p) => p.id);
  const unmatchedTo = right.filter((q) => !usedRight.has(q.index)).map((q) => q.id);

  // Only the refusals that actually cost a chain its partner are worth saying.
  const stranded = refused.filter((entry) => !usedLeft.has(entry.p.index)
    && !usedRight.has(entry.q.index));

  const sentences = [
    `${chains.length} chain ${chains.length === 1 ? 'pair' : 'pairs'} matched by sequence `
      + `(${chains.map((c) => `${c.from_id}-${c.to_id} at ${percent(c.identity)} over `
        + `${c.aligned} positions`).join('; ')}), ${pairs.length} residue pairs at `
      + `${percent(aligned ? same / aligned : 0)} identity.`,
  ];
  if (unmatchedFrom.length || unmatchedTo.length) {
    sentences.push(`No partner for ${describeUnmatched(unmatchedFrom, nameOf(from))}`
      + `${unmatchedFrom.length && unmatchedTo.length ? ', nor for ' : ''}`
      + `${describeUnmatched(unmatchedTo, nameOf(to))}; those residues are left unpaired `
      + 'rather than dropped quietly.');
  }
  if (stranded.length) {
    const worst = stranded[0];
    sentences.push(`Chain ${worst.p.id} of ${nameOf(from)} and chain ${worst.q.id} of `
      + `${nameOf(to)} align at only ${percent(worst.alignment.identity)}, under the `
      + `${percent(minIdentity)} needed, so they were not paired.`);
  }
  sentences.push('Paired by sequence, not by residue number, so a construct offset, a renamed '
    + 'chain or a missing loop costs only the residues it touches.');

  return {
    chains,
    pairs,
    identity: round(aligned ? same / aligned : 0, 4),
    aligned,
    unmatched_from: unmatchedFrom,
    unmatched_to: unmatchedTo,
    note: sentences.join(' '),
  };
}

function describeUnmatched(ids, name) {
  if (!ids.length) return '';
  const letters = ids.length > 1
    ? `${ids.slice(0, -1).join(', ')} and ${ids[ids.length - 1]}`
    : ids[0];
  return `chain ${letters} of ${name}`;
}

/* ------------------------------------------------------------------ maths */

function percent(fraction) {
  return `${Math.round(fraction * 1000) / 10}%`;
}

function round(value, digits) {
  const scale = 10 ** digits;
  return Math.round(value * scale) / scale;
}

/* --------------------------------------------- one copy, not every copy

   A crystallographic copy is not a conformation.

   4AKE and 1ANK are both dimers in the asymmetric unit, so `matchChains` pairs
   A with A and B with B, and `pairStructures` then superposes all 428 residues
   of one dimer onto all 428 of the other and reports an rmsd of 22.3 Å. None of
   that is the hinge: it is the two copies sitting differently in two crystals,
   and a reader shown 22.3 Å as "how much it moved" has been told something
   false about a protein whose lobes travel about seven.

   So by default one copy of each distinct molecule is compared. `entityIndex`
   is the parser's own answer to which chains are copies of which molecule -- it
   is what the "Protein / component" colouring is drawn from -- so a hetero-
   complex keeps one copy of each of its components and a homodimer keeps one
   chain. Every pair dropped is named, because "we compared chain A only" is a
   fact about the comparison and not a detail.                                */

/**
 * Keep one chain pair per distinct molecule, and say which were set aside.
 *
 * Takes what `matchChains` returned and the structure it was the `from` of;
 * gives back the same shape, so callers can use either without caring. Pairs
 * arrive best-score-first, so the copy kept is the best-aligned one.
 */
export function representativeChains(from, matched) {
  if (!matched || !matched.chains || matched.chains.length < 2) return matched;
  const entityOf = (chainIndex) => {
    const chain = from.chains[chainIndex];
    if (!chain) return `chain:${chainIndex}`;
    const res = from.residues[chain.residueStart];
    return res && res.entityIndex !== undefined ? `entity:${res.entityIndex}` : `chain:${chainIndex}`;
  };

  const kept = [];
  const copies = [];
  const seen = new Map();
  for (const entry of matched.chains) {
    const key = entityOf(entry.from);
    if (seen.has(key)) {
      copies.push({ ...entry, copy_of: seen.get(key) });
      continue;
    }
    seen.set(key, entry.from_id);
    kept.push(entry);
  }
  if (!copies.length) return matched;

  const keptFrom = new Set(kept.map((entry) => entry.from));
  const keptTo = new Set(kept.map((entry) => entry.to));
  const pairs = matched.pairs.filter(([i, j]) => {
    const a = from.residues[i];
    return a !== undefined && keptFrom.has(a.chainIndex) && keptTo.size > 0 && j !== undefined;
  });

  let aligned = 0;
  let same = 0;
  for (const entry of kept) {
    aligned += entry.aligned;
    same += entry.aligned * entry.identity;
  }

  const dropped = copies.map((entry) => `${entry.from_id}→${entry.to_id}`).join(', ');
  const note = `${matched.note ? `${matched.note} ` : ''}Comparing one copy of each molecule: `
    + `${kept.map((entry) => `${entry.from_id}→${entry.to_id}`).join(', ')}. `
    + `${copies.length} further chain pair${copies.length > 1 ? 's' : ''} (${dropped}) `
    + `${copies.length > 1 ? 'are' : 'is'} another copy of the same molecule in the asymmetric `
    + 'unit, and how two copies sit in two crystals is not a conformational change. Pair every '
    + 'chain instead when the motion really is between the chains.';

  return {
    ...matched,
    chains: kept,
    pairs,
    identity: round(aligned ? same / aligned : 0, 4),
    aligned,
    copies,
    note,
  };
}
