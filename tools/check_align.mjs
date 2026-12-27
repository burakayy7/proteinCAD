// Checks for pairing two structures of one protein by sequence.
//
//   node tools/check_align.mjs
//
// Two kinds of check, and the first kind is what makes the second readable.
//
// **Answers that can be stated exactly.** A synthetic sequence aligned to itself
// pairs 1:1 with no gaps and a score that is the sum of the BLOSUM62 diagonal --
// written out here, so a typo in the inlined matrix fails the test rather than
// shifting every number by a little. Ten residues cut out of the middle must
// give one gap and an offset of exactly ten after it; eight residues of tag on
// the front must offset everything by exactly eight. A sequence reversed is a
// sequence that still aligns, and must be refused.
//
// **Real pairs, where there is no known answer**, only a measurement: the point
// of the module is that pairing by sequence pairs residues that pairing by
// residue number loses, so both counts are printed side by side for every pair.
// On the deposits in data/cache that difference turns out to be *zero* -- these
// entries agree on their numbering -- and that is printed too, because the
// justification has to be a number whichever way it comes out. The case where it
// is not zero is made here, by renumbering one of them the way a different
// construct would: by number nothing pairs at all, by sequence all of it does,
// at an rmsd of zero, which is also the proof that the pairs are the *right*
// residues and not merely many of them.
//
// Files under data/cache are optional; download them with
//   curl -o data/cache/4ake.cif https://files.rcsb.org/download/4AKE.cif

import { readFileSync, existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

import { parseStructure } from '../web/src/io/load.js';
import { writePDB } from '../web/src/io/write.js';
import { Kind } from '../web/src/core/structure.js';
import {
  AlignError, ALIGN_DEFAULTS, alignSequences, blosum62, matchChains, representativeChains,
} from '../web/src/core/align.js';
import { MorphError, pairStructures } from '../web/src/core/morph.js';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');

let passed = 0;
let failed = 0;
const skipped = [];

function check(label, condition, detail = '') {
  if (condition) { passed++; console.log(`  ok   ${label}${detail ? `  (${detail})` : ''}`); }
  else { failed++; console.log(`  FAIL ${label}${detail ? `  (${detail})` : ''}`); }
}
function section(name) { console.log(`\n${name}`); }
function note(line) { console.log(`       ${line}`); }

function throwsAlign(fn) {
  try { fn(); } catch (error) {
    if (error instanceof AlignError) return error;
    throw error;
  }
  return null;
}
function throwsMorph(fn) {
  try { fn(); } catch (error) {
    if (error instanceof MorphError) return error;
    throw error;
  }
  return null;
}

function load(relative) {
  const path = join(root, relative);
  if (!existsSync(path)) { skipped.push(relative); return null; }
  return parseStructure(readFileSync(path, 'utf8'), relative);
}

/* ------------------------------------------------------------- the matrix */

section('BLOSUM62, as inlined');

const ORDER = 'ARNDCQEGHILKMFPSTWYV';
// The diagonal, from the NCBI file. A typo anywhere in the table is most likely
// to land here, and every alignment score depends on it.
const DIAGONAL = { A: 4, R: 5, N: 6, D: 6, C: 9, Q: 5, E: 5, G: 6, H: 8, I: 4,
  L: 4, K: 5, M: 5, F: 6, P: 7, S: 4, T: 5, W: 11, Y: 7, V: 4 };

check('the diagonal is the published one',
  [...ORDER].every((letter) => blosum62(letter, letter) === DIAGONAL[letter]),
  [...ORDER].map((l) => `${l}${blosum62(l, l)}`).join(' '));

check('the table is symmetric', [...ORDER].every((a) => [...ORDER]
  .every((b) => blosum62(a, b) === blosum62(b, a))));

// Off-diagonal entries, spread over the table, each from the published matrix.
const SPOTS = [['W', 'Y', 2], ['I', 'V', 3], ['F', 'Y', 3], ['K', 'R', 2], ['D', 'E', 2],
  ['S', 'A', 1], ['L', 'M', 2], ['H', 'Y', 2], ['D', 'N', 1], ['Q', 'E', 2],
  ['G', 'P', -2], ['C', 'W', -2], ['A', 'V', 0], ['T', 'S', 1], ['F', 'L', 0],
  ['R', 'D', -2], ['N', 'W', -4], ['M', 'C', -1], ['P', 'Y', -3], ['E', 'I', -3]];
check('twenty off-diagonal entries are the published ones',
  SPOTS.every(([a, b, value]) => blosum62(a, b) === value),
  SPOTS.filter(([a, b, v]) => blosum62(a, b) !== v).map(([a, b, v]) => `${a}${b} ${blosum62(a, b)} not ${v}`).join(', ') || 'all 20');

check('an unknown letter scores -1 against anything, including itself',
  blosum62('X', 'A') === -1 && blosum62('A', 'X') === -1 && blosum62('X', 'X') === -1
  && blosum62('?', 'W') === -1);
check('selenocysteine and pyrrolysine score as the residue they stand for',
  blosum62('U', 'C') === 9 && blosum62('O', 'K') === 5);

check('the defaults are the ones the contract names',
  ALIGN_DEFAULTS.gapOpen === -11 && ALIGN_DEFAULTS.gapExtend === -1
  && ALIGN_DEFAULTS.minIdentity === 0.6
  && ALIGN_DEFAULTS.kinds.length === 1 && ALIGN_DEFAULTS.kinds[0] === Kind.PROTEIN);

/* ------------------------------------------------- answers stated exactly */

section('synthetic alignments');

// Deterministic, and not a real protein: a real one has repeats, and a repeat
// lets a gap slide along without changing the score, which would make "the gap
// is at residue 25" a statement about the sequence rather than about the method.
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
function randomSequence(length, seed) {
  const rand = prng(seed);
  let out = '';
  for (let i = 0; i < length; i++) out += ORDER[Math.floor(rand() * ORDER.length)];
  return out;
}

const SEQ = randomSequence(60, 20251224);
note(`sequence: ${SEQ}`);

{
  const result = alignSequences(SEQ, SEQ);
  let expected = 0;
  for (const letter of SEQ) expected += blosum62(letter, letter);
  check('every key the contract names is returned', ['pairs', 'identity', 'aligned', 'gaps', 'score']
    .every((key) => result[key] !== undefined));
  check('identical sequences align 1:1', result.aligned === 60 && result.gaps === 0
    && result.identity === 1 && result.pairs.every(([i, j], k) => i === k && j === k),
    `${result.aligned} aligned, ${result.gaps} gaps, identity ${result.identity}`);
  check('and score the sum of the diagonal', result.score === expected,
    `${result.score} = ${expected}`);
}

{
  // Ten residues cut out of the middle: positions 25..34 of 60.
  const shortened = SEQ.slice(0, 25) + SEQ.slice(35);
  const result = alignSequences(SEQ, shortened);
  check('a 10-residue deletion aligns with exactly one gap',
    result.gaps === 1 && result.aligned === 50 && result.identity === 1,
    `${result.aligned} aligned, ${result.gaps} gap, identity ${result.identity}`);
  const before = result.pairs.filter(([i]) => i < 25);
  const after = result.pairs.filter(([i]) => i >= 35);
  check('with no offset before it and an offset of ten after it',
    before.length === 25 && before.every(([i, j]) => j === i)
    && after.length === 25 && after.every(([i, j]) => j === i - 10)
    && result.pairs.length === 50,
    `${before.length} + ${after.length} pairs, none in 25..34`);
  // The control: pairing those two by position -- which is what pairing by
  // residue number amounts to -- rather than by alignment. Everything before the
  // deletion still lines up; everything after it is paired to the wrong residue.
  let byPosition = 0;
  let afterTheGap = 0;
  for (let i = 0; i < shortened.length; i++) {
    if (SEQ[i] !== shortened[i]) continue;
    byPosition++;
    if (i >= 25) afterTheGap++;
  }
  note(`by position the same two sequences match ${byPosition} of 50, and only ${afterTheGap} `
    + `of the 25 after the deletion; by alignment, 50 of 50`);
  check('which is a different answer from pairing by position',
    afterTheGap < 6 && byPosition < 35, `${afterTheGap} of 25 after the gap`);
}

{
  // An expression tag on the front, the commonest reason two deposits of one
  // protein do not share numbering.
  const tagged = `HHHHHHGS${SEQ}`;
  const result = alignSequences(tagged, SEQ);
  check('an 8-residue N-terminal tag offsets everything by 8',
    result.aligned === 60 && result.gaps === 1 && result.identity === 1
    && result.pairs.every(([i, j], k) => i === k + 8 && j === k),
    `${result.aligned} aligned, ${result.gaps} gap, identity ${result.identity}, `
    + `first pair [${result.pairs[0]}]`);
  check('and the tag itself is paired to nothing',
    result.pairs.every(([i]) => i >= 8));
}

{
  const reversed = [...SEQ].reverse().join('');
  const result = alignSequences(SEQ, reversed);
  check('a reversed sequence still produces an alignment -- that is the problem',
    result.aligned > 10, `${result.aligned} aligned at identity ${result.identity}`);
  check('at an identity far below the floor', result.identity < ALIGN_DEFAULTS.minIdentity,
    `${result.identity} < ${ALIGN_DEFAULTS.minIdentity}`);
}

{
  const empty = alignSequences('', SEQ);
  check('an empty sequence pairs nothing rather than throwing',
    empty.aligned === 0 && empty.pairs.length === 0 && empty.identity === 0);
}

section('refusals');

check('a misspelt option is refused rather than ignored',
  /unknown option `gapOpenning`/.test(throwsAlign(() => alignSequences(SEQ, SEQ, { gapOpenning: -11 }))?.message || ''));
check('a positive gap penalty is refused, with what it would do',
  /is a penalty and so is negative/.test(throwsAlign(() => alignSequences(SEQ, SEQ, { gapOpen: 11 }))?.message || ''));
check('a minIdentity outside 0..1 is refused',
  /fraction between 0 and 1/.test(throwsAlign(() => matchChains(null, null, { minIdentity: 60 }))?.message || ''));
check('something that is not a sequence is refused',
  /is not a sequence/.test(throwsAlign(() => alignSequences(42, SEQ))?.message || ''));
check('something that is not a structure is refused',
  /is not a structure/.test(throwsAlign(() => matchChains({}, {}))?.message || ''));

/* ----------------------------------------------- synthetic whole structures */

section('matchChains on synthetic structures');

const THREE_OF = { A: 'ALA', R: 'ARG', N: 'ASN', D: 'ASP', C: 'CYS', Q: 'GLN', E: 'GLU',
  G: 'GLY', H: 'HIS', I: 'ILE', L: 'LEU', K: 'LYS', M: 'MET', F: 'PHE', P: 'PRO',
  S: 'SER', T: 'THR', W: 'TRP', Y: 'TYR', V: 'VAL' };

/** A Cα-only chain on a straight line: enough to parse as protein and to pair. */
function caChain(sequence, { chain = 'A', first = 1, offset = [0, 0, 0] } = {}) {
  const lines = [];
  let serial = 1;
  for (let i = 0; i < sequence.length; i++) {
    const x = (offset[0] + i * 3.8).toFixed(3).padStart(8);
    const y = offset[1].toFixed(3).padStart(8);
    const z = offset[2].toFixed(3).padStart(8);
    lines.push(`ATOM  ${String(serial++).padStart(5)}  CA  ${THREE_OF[sequence[i]]} ${chain}`
      + `${String(first + i).padStart(4)}    ${x}${y}${z}  1.00  0.00           C  `);
  }
  lines.push('TER');
  return lines;
}
function caStructure(name, chains) {
  const lines = [];
  for (const spec of chains) lines.push(...caChain(spec.sequence, spec));
  lines.push('END');
  return parseStructure(lines.join('\n') + '\n', name);
}

{
  const one = caStructure('state-one.pdb', [{ sequence: SEQ }]);
  const two = caStructure('state-two.pdb', [{ sequence: SEQ, chain: 'C', first: 501 }]);
  const matched = matchChains(one, two);
  check('every key the contract names is returned',
    ['chains', 'pairs', 'identity', 'unmatched_from', 'unmatched_to', 'note']
      .every((key) => matched[key] !== undefined));
  check('a renamed, renumbered copy of one chain still matches it',
    matched.chains.length === 1 && matched.identity === 1 && matched.pairs.length === 60
    && matched.chains[0].from_id === 'A' && matched.chains[0].to_id === 'C'
    && !matched.unmatched_from.length && !matched.unmatched_to.length,
    `${matched.chains[0].from_id}-${matched.chains[0].to_id}, ${matched.pairs.length} pairs`);
  check('pairs are residue indices into structure.residues, ascending',
    matched.pairs.every(([i, j], k) => i === k && j === k));
}

{
  // Two copies in the first state, one in the second: the spare must be named.
  const dimer = caStructure('dimer.pdb', [
    { sequence: SEQ, chain: 'A' },
    { sequence: SEQ, chain: 'B', offset: [0, 20, 0] },
  ]);
  const monomer = caStructure('monomer.pdb', [{ sequence: SEQ, chain: 'A' }]);
  const matched = matchChains(dimer, monomer);
  check('a spare chain is reported as unmatched, not dropped quietly',
    matched.chains.length === 1 && matched.chains[0].from_id === 'A'
    && matched.unmatched_from.length === 1 && matched.unmatched_from[0] === 'B'
    && !matched.unmatched_to.length && /No partner for chain B/.test(matched.note),
    `unmatched_from ${JSON.stringify(matched.unmatched_from)}`);
}

{
  const forward = caStructure('forward.pdb', [{ sequence: SEQ }]);
  const backward = caStructure('backward.pdb', [{ sequence: [...SEQ].reverse().join(''), chain: 'B' }]);
  const error = throwsAlign(() => matchChains(forward, backward));
  check('a reversed sequence is refused, naming both chains and the identity',
    error !== null && /chain A of forward/.test(error.message)
    && /chain B of backward/.test(error.message) && /% identical over \d+/.test(error.message)
    && /60% is the least/.test(error.message),
    error ? (error.message.match(/chain A of .*aligned positions/) || ['no match'])[0] : 'no refusal');
  check('and the refusal says two different proteins always align',
    /always produce an alignment/.test(error?.message || ''));
  const scrambled = caStructure('scrambled.pdb', [{ sequence: randomSequence(60, 77) }]);
  check('an unrelated sequence of the same length is refused too',
    throwsAlign(() => matchChains(forward, scrambled)) !== null);
  check('and is paired when minIdentity is lowered, which is the escape hatch the refusal names',
    matchChains(forward, scrambled, { minIdentity: 0 }).chains.length === 1);
}

/* ---------------------------------------------------- morph.js, `pairs` option */

section('pairStructures with and without `pairs`');

{
  const one = caStructure('state-one.pdb', [{ sequence: SEQ }]);
  const same = caStructure('state-one-again.pdb', [{ sequence: SEQ }]);
  const byNumber = pairStructures(one, same);
  const identity = one.residues.map((res, i) => [i, i]);
  const bySequence = pairStructures(one, same, { pairs: identity });
  check('without `pairs` the old path runs and says so', byNumber.paired_by === 'number');
  check('with `pairs` it says sequence', bySequence.paired_by === 'sequence');
  check('the same pairing by either route gives the same numbers',
    byNumber.paired_residues === bySequence.paired_residues
    && byNumber.paired_atoms === bySequence.paired_atoms
    && byNumber.rmsd === bySequence.rmsd
    && JSON.stringify(byNumber.residues) === JSON.stringify(bySequence.residues),
    `${byNumber.paired_residues} residues either way`);

  const half = identity.slice(0, 30);
  const partial = pairStructures(one, same, { pairs: half });
  check('a `from` residue absent from `pairs` is counted as unpaired, as the contract requires',
    partial.paired_residues === 30 && partial.unpaired.from_count === 30
    && partial.unpaired.to_count === 30,
    `${partial.paired_residues} paired, ${partial.unpaired.from_count} unpaired`);
  check('too few pairs to superpose is refused in words that fit a sequence pairing',
    /came from a sequence alignment/.test(throwsMorph(() => pairStructures(one, same,
      { pairs: identity.slice(0, 1) }))?.message || ''));
  check('an out-of-range pair is ignored rather than crashing',
    pairStructures(one, same, { pairs: [...identity, [999, 999], [0, 4000]] })
      .paired_residues === 60);
}

/* -------------------------------------------------------------- real pairs */

section('real pairs out of data/cache');

/** Both counts for one pair, which is the whole argument for the module. */
function compare(label, fromFile, toFile, expectations = {}) {
  const from = load(`data/cache/${fromFile}`);
  const to = load(`data/cache/${toFile}`);
  if (!from || !to) { note(`SKIP ${label}: ${fromFile} or ${toFile} is not in data/cache`); return null; }

  const matched = matchChains(from, to);
  const bySequence = pairStructures(from, to, { pairs: matched.pairs });
  let byNumber = null;
  try { byNumber = pairStructures(from, to); } catch (error) {
    if (!(error instanceof MorphError)) throw error;
  }
  const numbered = byNumber ? byNumber.paired_residues : 0;

  console.log(`  ${label}  (${fromFile} -> ${toFile})`);
  note(`chains matched: ${matched.chains.map((c) => `${c.from_id}-${c.to_id}`).join(', ')}`
    + `${matched.unmatched_from.length ? `; unmatched in ${fromFile}: ${matched.unmatched_from.join(', ')}` : ''}`
    + `${matched.unmatched_to.length ? `; unmatched in ${toFile}: ${matched.unmatched_to.join(', ')}` : ''}`);
  note(`identity ${matched.identity} over ${matched.aligned} aligned positions`);
  note(`residues paired BY SEQUENCE ${bySequence.paired_residues}`
    + `   BY NUMBER ${byNumber ? numbered : 'refused'}`
    + `   (difference ${bySequence.paired_residues - numbered})`);
  note(`rmsd ${bySequence.rmsd} Å over every paired atom, ${bySequence.renamed} pairs differ in name`);

  check(`${label}: identity over ${expectations.minIdentity ?? 0.95}`,
    matched.identity > (expectations.minIdentity ?? 0.95), `${matched.identity}`);
  check(`${label}: pairing by sequence never pairs fewer than pairing by number`,
    bySequence.paired_residues >= numbered, `${bySequence.paired_residues} vs ${numbered}`);
  // Where the two deposits DO agree on their numbering, number pairing is
  // trustworthy and is the only reference available: the sequence pairing has to
  // reproduce it residue for residue, not merely pair as many.
  if (byNumber && byNumber.paired_residues === bySequence.paired_residues) {
    const key = (p) => JSON.stringify(p.residues.map((r) => [r.label, r.partner]));
    check(`${label}: reproduces the number pairing residue for residue`,
      key(byNumber) === key(bySequence), `${bySequence.paired_residues} pairs`);
  }
  check(`${label}: every pair is a residue of the same name`,
    bySequence.renamed <= (expectations.renamed ?? 0),
    `${bySequence.renamed} renamed, ${expectations.renamed ?? 0} allowed`);
  if (expectations.chains !== undefined) {
    check(`${label}: ${expectations.chains} chain pair(s) matched`,
      matched.chains.length === expectations.chains,
      matched.chains.map((c) => `${c.from_id}-${c.to_id}`).join(', '));
  }
  if (expectations.pairs !== undefined) {
    check(`${label}: ${expectations.pairs} residues paired by sequence`,
      bySequence.paired_residues === expectations.pairs, `${bySequence.paired_residues}`);
  }
  if (expectations.unmatchedFrom !== undefined) {
    check(`${label}: the chains with no partner are named, not dropped`,
      JSON.stringify(matched.unmatched_from) === JSON.stringify(expectations.unmatchedFrom)
      && expectations.unmatchedFrom.every((id) => matched.note.includes(id)),
      `unmatched_from ${JSON.stringify(matched.unmatched_from)}`);
  }
  return { matched, bySequence, numbered };
}

// Adenylate kinase, open against closed. Both deposits are dimers of 214
// residues in the asymmetric unit, so both chains must match.
compare('4AKE open -> 1ANK closed', '4ake.cif', '1ank.cif',
  { chains: 2, pairs: 428, unmatchedFrom: [] });
compare('4AKE open -> 1AKE closed', '4ake.cif', '1ake.cif', { chains: 2 });

// Calmodulin: an NMR apo structure (148 residues, 1-148) against the X-ray
// calcium form (144 observed, 4-147).
compare('1CFD apo -> 1CLL calcium', '1cfd.cif', '1cll.cif', { chains: 1 });

// Maltose binding protein, open against closed on maltose.
compare('1OMP open -> 1ANF closed', '1omp.cif', '1anf.cif', { chains: 1, pairs: 370 });

// Glutamine binding protein: two chains in the apo deposit, one in the closed.
compare('1GGG open -> 1WDN closed', '1ggg.cif', '1wdn.cif',
  { chains: 1, unmatchedFrom: ['B'] });

// Ribose binding protein: four chains in the asymmetric unit against one.
compare('1URP open -> 2DRI closed', '1urp.cif', '2dri.cif',
  { chains: 1, unmatchedFrom: ['B', 'C', 'D'] });

// Lysine/arginine/ornithine binding protein, open against closed.
compare('2LAO open -> 1LST closed', '2lao.cif', '1lst.cif', { chains: 1 });

/* ------------------------------------- the case where the numbering disagrees */

section('a construct offset: what pairing by number loses');

// Every pair above agrees on its numbering, so sequence pairing and number
// pairing pair the same residues and the difference is zero. This is the same
// protein with the numbering a different construct would give it -- 500 added,
// the chain renamed -- which is the case the module exists for. The coordinates
// are untouched, so the rmsd says whether the pairs are the right residues.
{
  const omp = load('data/cache/1omp.cif');
  if (!omp) {
    note('SKIP: 1omp.cif is not in data/cache');
  } else {
    const renumbered = parseStructure(writePDB([{
      structure: omp, chainId: 'Z', renumber: new Map([[0, 500]]),
    }], { title: 'the same protein, numbered as another construct' }), 'renumbered.pdb');

    const matched = matchChains(omp, renumbered);
    const bySequence = pairStructures(omp, renumbered, { pairs: matched.pairs });
    const refusal = throwsMorph(() => pairStructures(omp, renumbered));
    const numbered = refusal ? 0 : pairStructures(omp, renumbered).paired_residues;

    note(`chains matched: ${matched.chains.map((c) => `${c.from_id}-${c.to_id}`).join(', ')}`
      + ` at identity ${matched.identity}`);
    note(`residues paired BY SEQUENCE ${bySequence.paired_residues}   BY NUMBER ${numbered}`
      + `   (difference ${bySequence.paired_residues - numbered})`);
    note(`rmsd ${bySequence.rmsd} Å: zero means the pairs are the right residues, not just many`);

    check('pairing by number pairs nothing at all once the numbering differs',
      numbered === 0 && refusal !== null,
      refusal ? 'refused: fewer than three shared atoms' : `${numbered} paired`);
    check('pairing by sequence pairs all 370 residues of it',
      bySequence.paired_residues === 370 && matched.identity === 1,
      `${bySequence.paired_residues} residues, identity ${matched.identity}`);
    check('and pairs the right ones: the rmsd between the two is zero',
      bySequence.rmsd < 0.001, `${bySequence.rmsd} Å`);
    check('paired_by names the route taken', bySequence.paired_by === 'sequence');
  }
}

/* ------------------------------------------------------- the negative control */

section('negative control');

{
  const cll = load('data/cache/1cll.cif');
  const ake = load('data/cache/4ake.cif');
  if (!cll || !ake) {
    note('SKIP: 1cll.cif or 4ake.cif is not in data/cache');
  } else {
    const error = throwsAlign(() => matchChains(cll, ake));
    note(error ? error.message.split('. ')[1] : 'no refusal');
    check('calmodulin against adenylate kinase is refused',
      error !== null && /not two states of one protein/.test(error.message));
    check('and the refusal names the chains and the identity it measured',
      /chain A of 1CLL/.test(error?.message || '')
      && /chain A of 4AKE/.test(error?.message || '')
      && /% identical over \d+ aligned positions/.test(error?.message || ''));
    const forced = matchChains(cll, ake, { minIdentity: 0 });
    note(`forced through at minIdentity 0 it pairs ${forced.pairs.length} residues at identity `
      + `${forced.identity} -- an alignment, and nothing else`);
    check('forcing it through gives an alignment with an identity that says what it is',
      forced.identity < 0.3, `${forced.identity}`);
  }
}

/* ------------------------------------- one copy of each molecule, not every copy

   A crystallographic copy is not a conformation, and the number that says so is
   the one this check prints: all four chains of the two adenylate kinase dimers
   superposed together report 22.3 A, which is how two copies sit in two crystals
   and not the hinge. One copy of each molecule reports 7.2, and the residue that
   travels furthest moves from a chain-B residue to A149 -- inside the LID, which
   is where the literature puts the motion (LID 118-167; JBC 2011, PLOS Comp Biol
   2012).                                                                      */

section('one copy of each molecule');
{
  const ake = load('data/cache/4ake.cif');
  const ank = load('data/cache/1ank.cif');
  if (!ake || !ank) {
    note('SKIP: 4ake.cif or 1ank.cif is not in data/cache');
  } else {
    const all = matchChains(ake, ank);
    const one = representativeChains(ake, all);
    const pairedAll = pairStructures(ake, ank, { pairs: all.pairs });
    const pairedOne = pairStructures(ake, ank, { pairs: one.pairs });
    note(`every chain: ${all.chains.length} pairs, ${pairedAll.paired_residues} residues, `
      + `rmsd ${pairedAll.rmsd_all} A, moves most ${pairedAll.max_displacement.label} `
      + `${pairedAll.max_displacement.distance} A`);
    note(`one copy:    ${one.chains.length} pair, ${pairedOne.paired_residues} residues, `
      + `rmsd ${pairedOne.rmsd_all} A, moves most ${pairedOne.max_displacement.label} `
      + `${pairedOne.max_displacement.distance} A`);
    check('both dimers matched four chains into two pairs', all.chains.length === 2);
    check('one copy of the one molecule is kept', one.chains.length === 1
      && one.chains[0].from_id === 'A' && one.chains[0].to_id === 'A');
    check('and the copy set aside is named, not dropped quietly',
      Array.isArray(one.copies) && one.copies.length === 1
      && one.copies[0].from_id === 'B' && one.copies[0].copy_of === 'A');
    check('the note says one copy of each molecule was compared',
      /one copy of each molecule/.test(one.note) && /asymmetric/.test(one.note));
    check('214 residues pair, not 428', pairedOne.paired_residues === 214,
      `${pairedOne.paired_residues}`);
    check('the rmsd drops from the packing difference to the conformational one',
      pairedAll.rmsd_all > 15 && pairedOne.rmsd_all < 10,
      `${pairedAll.rmsd_all} -> ${pairedOne.rmsd_all}`);
    check('and what moves most is in the LID, 118-167',
      /^A1[2-6][0-9]$/.test(pairedOne.max_displacement.label),
      pairedOne.max_displacement.label);
  }
}

{
  // A hetero-complex must keep one copy of EACH component rather than one chain.
  // 1urp has four copies of one molecule, so there is nothing hetero in the
  // cache to try; the check is that four copies collapse to one and that a
  // structure with nothing to collapse is handed back unchanged.
  const urp = load('data/cache/1urp.cif');
  const dri = load('data/cache/2dri.cif');
  if (!urp || !dri) {
    note('SKIP: 1urp.cif or 2dri.cif is not in data/cache');
  } else {
    const all = matchChains(urp, dri);
    const one = representativeChains(urp, all);
    note(`1urp has ${all.chains.length} chain pair(s) with 2dri; one copy keeps `
      + `${one.chains.length}`);
    check('four copies against one chain still matches once', all.chains.length === 1);
    check('and a pairing with nothing to collapse comes back as it was', one === all);
  }
}

{
  const omp = load('data/cache/1omp.cif');
  const anf = load('data/cache/1anf.cif');
  if (!omp || !anf) {
    note('SKIP: 1omp.cif or 1anf.cif is not in data/cache');
  } else {
    const all = matchChains(omp, anf);
    const one = representativeChains(omp, all);
    check('a monomer pair is untouched', one === all && all.chains.length === 1);
  }
}

console.log(`\n${passed} passed, ${failed} failed${skipped.length ? `, skipped: ${skipped.join(', ')}` : ''}`);
process.exit(failed ? 1 : 0);
