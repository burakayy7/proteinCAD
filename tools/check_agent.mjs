// Checks for the agent that runs in the browser.
//
//   node tools/check_agent.mjs
//
// No key, no network, no credit. The provider is a scripted stand-in and the
// hosted API is a stand-in too, which is the only honest way to test a loop
// whose real version costs money per turn and answers differently every time
// -- the same approach `tools/check_agent.py` takes for the Python one.
//
// IndexedDB does not exist in node, so there is a small in-memory stand-in
// for it below. It implements only what `store.js` actually uses, and the
// point of it is that `store.js` is exercised rather than stubbed out: the
// keying by owner, the append-only sequence and the budget arithmetic are the
// parts most likely to be wrong, and all three run for real here.

import { existsSync, readFileSync, readdirSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');

let passed = 0;
let failed = 0;

function check(label, condition, detail = '') {
  if (condition) { passed++; console.log(`  ok   ${label}${detail ? `  (${detail})` : ''}`); }
  else { failed++; console.log(`  FAIL ${label}${detail ? `  (${detail})` : ''}`); }
}

function section(name) { console.log(`\n${name}`); }

/* ------------------------------------------------- a browser, more or less */

await import('./fake_indexeddb.mjs');

if (!globalThis.crypto) {
  Object.defineProperty(globalThis, 'crypto',
                        { value: (await import('node:crypto')).webcrypto });
}
const memory = new Map();
const storage = {
  getItem: (k) => (memory.has(k) ? memory.get(k) : null),
  setItem: (k, v) => memory.set(k, String(v)),
  removeItem: (k) => memory.delete(k),
};
globalThis.window = { localStorage: storage, sessionStorage: { ...storage } };

const store = await import('../web/src/agent/store.js');
const tools = await import('../web/src/agent/tools.js');
const loop = await import('../web/src/agent/loop.js');
const llm = await import('../web/src/agent/llm.js');
const placeholder = await import('../web/src/agent/placeholder.js');
const core = await import('../web/src/agent/core.js');
const { Scans } = await import('../web/src/agent/scans.js');

const TABLE = JSON.parse(readFileSync(join(root, 'web/agent-tools.json'), 'utf8'));
const INSTRUCTIONS = readFileSync(join(root, 'web/agent-instructions.md'), 'utf8');

// What the agent can reach: the prompt, every playbook and every reference. The long
// manuals moved out of the prompt (19 Dec 2026) so a goal pays for them only when it
// needs them; a fact that lives there is still told to the agent, and a test that asks
// "is the agent told X" asks of all of it. `MANUAL(entry)` is a tool's own description
// plus the former long description kept in its `tool-manuals-*` reference.
const SKILL_TEXT = Object.fromEntries(readdirSync(join(root, 'web/skills'), { withFileTypes: true })
  .filter((d) => d.isDirectory())
  .map((d) => [d.name, readFileSync(join(root, 'web/skills', d.name, 'SKILL.md'), 'utf8')]));
const REACH = `${INSTRUCTIONS}\n${Object.values(SKILL_TEXT).join('\n')}`;
function MANUAL(entry) {
  const sections = Object.entries(SKILL_TEXT)
    .filter(([name]) => name.startsWith('tool-manuals-'))
    .map(([, text]) => text)
    .join('\n');
  const at = sections.indexOf(`TOOL: ${entry.name}\n`);
  if (at < 0) return entry.description || '';
  const rest = sections.slice(at + 6 + entry.name.length);
  const next = rest.search(/\nTOOL: [a-z_]+\n/);
  return `${entry.description || ''}\n${next < 0 ? rest : rest.slice(0, next)}`;
}
await tools.loadTools(async () => TABLE);
await tools.loadGuide(async (path) => readFileSync(join(root, 'web', path), 'utf8'));

// `BrowserAgent` fetches its two shipped files with page-relative URLs, which
// node cannot resolve. Served off disk here so the class can be constructed and
// its real `_prepare` runs; anything else is refused rather than reaching the
// network, because a check that quietly needs a key is not a check.
globalThis.fetch = async (path) => {
  const name = String(path).replace(/^\.?\//, '');
  const body = name === 'agent-tools.json' ? JSON.stringify(TABLE)
    : name === 'agent-instructions.md' ? INSTRUCTIONS
    // The playbooks ship in web/skills; served off disk like the two above.
    : /^skills\/[A-Za-z0-9\-/]+(\.json|\.md)$/.test(name)
      && existsSync(join(root, 'web', name)) ? readFileSync(join(root, 'web', name), 'utf8')
    // The curated two-state table ships in web/data, and `other_states` fetches
    // it the same way the viewer does. Off disk here: it is data in this
    // repository, not the network.
    : name === 'data/known-states.json' ? readFileSync(join(root, 'web/data/known-states.json'), 'utf8')
    : null;
  if (body === null) throw new Error(`these checks do not use the network (asked for ${path})`);
  return { ok: true, status: 200, async json() { return JSON.parse(body); },
           async text() { return body; } };
};

const RING = readFileSync(
  join(root, 'data/agents/345cad555c8642f3/files/c4_rotor_repacked_backbone.pdb'), 'utf8');

/* -------------------------------------------------------------- stand-ins */

/** The hosted API, scripted. Records what it was asked for. */
function fakeApi(script = {}) {
  const sent = [];
  return {
    sent,
    hosted: true,
    async designOptions() { return { engines: [], default_engine: 'rfdiffusion' }; },
    async validate(spec) {
      sent.push(['validate', spec]);
      return script.validate || { accepted: true, spec: { ...spec, model: 'ec2' } };
    },
    async submit(spec) { sent.push(['submit', spec]); return { id: '7', status: 'queued', total: 1 }; },
    async fold(payload) { sent.push(['fold', payload]); return { id: '8', status: 'queued', designing: ['A'] }; },
    async foldJob(j, i, s) { sent.push(['foldJob', j, i, s]); return { id: '9', status: 'queued' }; },
    async placer(payload) {
      sent.push(['placer', payload]);
      return { id: '10', status: 'queued', site: payload.site, samples: 50 };
    },
    async placerJob(j, i, s) {
      sent.push(['placerJob', j, i, s]); return { id: '11', status: 'queued' };
    },
    async predict(payload) {
      sent.push(['predict', payload]);
      return { id: '12', status: 'queued', total: 1, binder: [],
               chains: [{ id: 'A', type: 'protein', length: 76, msa: false }] };
    },
    async predictJob(j, i, s) {
      sent.push(['predictJob', j, i, s]);
      return { id: '13', status: 'queued', total: 2, chains: [], binder: ['B'] };
    },
    async dock(payload) {
      sent.push(['dock', payload]);
      return { id: '14', status: 'queued', architecture: 'T32', mode: 'cage', model: 'ec2',
               components: [{ name: 'a', fold: 3, unit: ['A'] }], notes: ['a note'] };
    },
    async dockValidate(payload) {
      sent.push(['dockValidate', payload]);
      return { ok: true, architecture: 'T32', mode: 'cage', runner: 'ec2', notes: [],
               components: [{ name: 'a', fold: 3, unit: ['A'] }], run: { keep: 10 } };
    },
    async placerOptions() { return { modes: [], thresholds: { good_prmsd: 2.0 } }; },
    async complex(j, i) { sent.push(['complex', j, i]); return { pdb: RING, binderChains: ['A'] }; },
    async job(id) { sent.push(['job', id]); return script.job || { id, status: 'done', designs: [] }; },
    async jobs() { return []; },
    async cancel(id) { return { id, status: 'cancelled' }; },
    async designText() { return RING; },
    async gpu() { return { state: 'stopped', controls: false }; },
  };
}

/** A provider that says exactly what the test tells it to, turn by turn. */
function fakeModel(turns) {
  let at = 0;
  return {
    settings: new llm.Settings({}),
    configured: true,
    whyNot: () => '',
    asked: [],
    async respond(request) {
      this.asked.push(request);
      const turn = turns[Math.min(at, turns.length - 1)];
      at += 1;
      return {
        id: `resp-${at}`,
        text: turn.text || '',
        calls: turn.calls || [],
        searches: 0,
        usage: { input: turn.input || 10, output: 5, total: (turn.input || 10) + 5,
                 cached: 0, reasoning: 0 },
        stored: true,
        status: 'completed',
        truncated: Boolean(turn.truncated),
        why_incomplete: turn.why || '',
      };
    },
  };
}

async function freshCampaign(goal = 'design a real C4 rotor', options = {}) {
  const campaign = await store.Campaign.create('user-1', goal, options);
  await campaign.append({ type: 'goal', text: goal });
  return campaign;
}

function contextFor(campaign, api = fakeApi()) {
  return {
    campaign,
    api,
    scans: new Scans(),
    approved: new Set(campaign.state.approved || []),
    note: () => {},
    library: async () => [],
    borrow: async () => null,
  };
}

/* ==================================================================== checks */

console.log('proteinCAD browser-agent checks');

section('the tool table is the Python one');
{
  check('every schema the generator exported has a body here',
        tools.TOOLS.size === TABLE.tools.length,
        `${tools.TOOLS.size} of ${TABLE.tools.length}`);
  const names = new Set(TABLE.tools.map((t) => t.name));
  check('and no body exists for a tool that is not in the table',
        [...tools.TOOLS.keys()].every((name) => names.has(name)));
  const gpu = [...tools.TOOLS.values()].filter((t) => t.cost === 'gpu').map((t) => t.name);
  // `cpu_start` among them, and it is the one that does not reach a GPU: it
  // starts a machine that bills by the second like any other, which is what
  // the gate is about. The approval sentence says what it is and is not --
  // cheaper an hour than a card, dearer per site scored.
  check('the tools that cost money are the ones that start or feed a machine',
        gpu.join(',') === 'submit_design,fold_design,score_site,predict_structure,dock_structures,gpu_start,cpu_start,link_lobes',
        gpu.join(', '));
  check('and starting a cardless machine is honest about the trade',
        tools.whyApproval('cpu_start', {}).includes('less per hour than a card')
        && tools.whyApproval('cpu_start', {}).includes('more per site scored'),
        tools.whyApproval('cpu_start', {}));
  check('the descriptions came across whole, not truncated',
        tools.TOOLS.get('fold_design').description.includes('tie_groups'));
  // Stage three. Out here it always costs: the hosted deployment has one
  // machine and it is the GPU one, so the `free_when` that makes a local
  // PLACER run free has no counterpart here -- see costOf.
  check('and scoring a site says so in models rather than designs',
        tools.whyApproval('score_site', { samples: 80 }).includes('80 models of the site'),
        tools.whyApproval('score_site', { samples: 80 }));
}

section('the key never reaches anything but the provider');
{
  const campaign = await freshCampaign();
  const context = contextFor(campaign);
  await tools.runTool(context, 'record_note', { text: 'sk-secret-key-value', kind: 'note' });
  const events = await campaign.events(0, 100);
  const dump = JSON.stringify({ state: campaign.state, events });
  // Not that the key is absent -- the note above deliberately contains
  // something shaped like one -- but that nothing in the agent ever puts the
  // configured key into a record. The model holds it and nothing else does.
  check('a campaign record holds no field that could carry a key',
        !/"(api_?key|authorization|secret|token)"/i.test(dump));
  const source = readFileSync(join(root, 'web/src/agent/llm.js'), 'utf8');
  check('and llm.js sends it only as a header',
        !/[?&](key|api_key)=/.test(source) && source.includes('Authorization'));
  const toolSource = readFileSync(join(root, 'web/src/agent/tools.js'), 'utf8');
  check('and no tool reads the key at all', !toolSource.includes('keyFor'));
}

section('the budget bounds attempts, not successes');
{
  const campaign = await freshCampaign('design a real rotor', { budget: { tool_calls: 3 } });
  const model = fakeModel([
    { calls: [{ call_id: 'a', name: 'record_note', arguments: '{"text":"one"}' }] },
    { calls: [{ call_id: 'b', name: 'nonexistent_tool', arguments: '{}' }] },
    { calls: [{ call_id: 'c', name: 'nonexistent_tool', arguments: '{}' }] },
    { calls: [{ call_id: 'd', name: 'nonexistent_tool', arguments: '{}' }] },
    { text: 'done' },
  ]);
  const agent = new loop.Agent(campaign, contextFor(campaign), model, INSTRUCTIONS);
  await agent.run();
  check('a tool that failed still cost a tool call',
        campaign.state.spent.tool_calls >= 3, `${campaign.state.spent.tool_calls}`);
  check('and the campaign blocked on the budget rather than looping',
        campaign.state.status === 'blocked', campaign.state.error.slice(0, 48));
}

section('a working campaign does not end on its first paragraph');
{
  const note = (n) => ({ calls: [{ call_id: `n${n}`, name: 'record_note',
                                   arguments: '{"text":"working"}' }] });
  const seven = Array.from({ length: 7 }, (_, n) => note(n));

  // The shape of the 30 Nov stop: real work, then a report that asks leave.
  const campaign = await freshCampaign('work a hard problem');
  const model = fakeModel([
    ...seven,
    { text: 'The route is blocked. May I use the other protocol instead?' },
    { text: 'Still blocked. If you agree I will go on. May I?' },
    { text: 'Understood. Should I proceed?' },
    { text: '(the script ran out)' },
  ]);
  await new loop.Agent(campaign, contextFor(campaign), model, INSTRUCTIONS).run();
  const nudges = (await campaign.events(0, 1000)).filter((e) => e.type === 'nudge');
  check('asking leave after real work is pushed back, twice and no more',
        nudges.length === 2 && campaign.state.status === 'idle',
        `${nudges.length} nudges, ${campaign.state.status}`);
  check('the first is the stop check and the second says the gate is the veto',
        nudges[0].prompt === loop.STOP_CHECK && nudges[1].prompt === loop.ASKED_AGAIN);
  check('each is in the record, where the panel can draw it',
        nudges.every((e) => /^stop check/.test(e.text)), nudges[0] && nudges[0].text);
  check('and the panel does draw it', /case 'nudge'/.test(
    readFileSync(join(root, 'web/src/ui/agent.js'), 'utf8')));
  check('the turn after a push thinks at full depth, and the others do not',
        JSON.stringify(model.asked.map((r) => r.effort))
          === JSON.stringify([...Array(8).fill(''), 'high', 'high']),
        JSON.stringify(model.asked.map((r) => r.effort)));
  const replay = await new loop.Agent(campaign, contextFor(campaign), model, INSTRUCTIONS)
    .transcript();
  check('a replay of the record carries the nudges',
        replay.filter((i) => i.role === 'user'
          && JSON.stringify(i.content).includes('not the person')).length === 2);

  // A short exchange is a conversation, not a campaign.
  const chat = await freshCampaign('what is in the library?');
  await new loop.Agent(chat, contextFor(chat),
    fakeModel([note(90), note(91), { text: 'That is the answer. Want me to look further?' }]),
    INSTRUCTIONS).run();
  check('two calls and a question is left alone',
        !(await chat.events(0, 1000)).some((e) => e.type === 'nudge'));

  // Done is allowed to be done: one check, a one-line answer, finished.
  const done = await freshCampaign('finish the thing');
  await new loop.Agent(done, contextFor(done), fakeModel([
    ...Array.from({ length: 6 }, (_, n) => note(100 + n)),
    { text: 'Every gate passed; the files are saved.' }, { text: 'Stands.' },
  ]), INSTRUCTIONS).run();
  check('a finished campaign costs one extra turn and is then finished',
        (await done.events(0, 1000)).filter((e) => e.type === 'nudge').length === 1
          && done.state.spent.turns === 8 && done.state.status === 'idle',
        `${done.state.spent.turns} turns`);

  // A person speaking starts the count again.
  const { BrowserAgent } = await import('../web/src/agent/browser.js');
  const agent = new BrowserAgent({ owner: 'nudge-1', hosted: true });
  agent.wake = () => {};
  campaign.state.exchange = { calls: 9, pushes: 2 };
  await agent.message(campaign, 'go on');
  check("a person's message starts the count again",
        campaign.state.exchange.calls === 0 && campaign.state.exchange.pushes === 0);

  check('the default reasoning effort is high, and a floor only ever raises',
        llm.DEFAULT_EFFORT === 'high' && llm.atLeast('low', 'high') === 'high'
          && llm.atLeast('high', 'low') === 'high' && llm.atLeast('none', '') === 'none');
}


section('the stop check says the same thing in both backends');
{
  // Two copies of a prompt are two agents. The long reasoning lives once, in
  // the shared instructions; what is repeated here is the short note that
  // points at it, and it is compared with the Python one by running Python.
  const { execFileSync } = await import('node:child_process');
  const py = JSON.parse(execFileSync('python3', ['-c',
    'import json,sys; sys.path.insert(0,"."); from proteincad import agent as a; '
    + 'print(json.dumps([a.STOP_CHECK, a.ASKED_AGAIN, a.STOP_CHECK_AFTER_CALLS, '
    + 'a.MAX_PUSHES, a.ASKS_LEAVE.pattern]))'], { cwd: root, encoding: 'utf8' }));
  check('the stop check is the same words', py[0] === loop.STOP_CHECK);
  check('and so is the second push', py[1] === loop.ASKED_AGAIN);
  check('with the same thresholds',
        py[2] === loop.STOP_CHECK_AFTER_CALLS && py[3] === loop.MAX_PUSHES);
  check('and the same idea of asking leave', loop.ASKS_LEAVE.source === py[4],
        `${loop.ASKS_LEAVE.source.slice(0, 40)} / ${py[4].slice(0, 40)}`);
  check('what both point at is in the instructions they share',
        /STOP CHECK/.test(INSTRUCTIONS) && /WORKING A PROBLEM, NOT A RECIPE/.test(INSTRUCTIONS));
}

section('the record keeps what the model was sent, for studying chats later');
{
  const campaign = await freshCampaign('call something that answers at length');
  const model = fakeModel([{ calls: [{ call_id: 'r1', name: 'x'.repeat(2000),
                                       arguments: '{}' }] }, { text: 'Read it.' }]);
  await new loop.Agent(campaign, contextFor(campaign), model, INSTRUCTIONS).run();
  const row = (await campaign.events(0, 1000)).find((e) => e.type === 'result');
  check('a result the timeline shortens is also kept in full',
        /characters>$/.test(row.result.error) && String(row.full).includes('x'.repeat(2000)),
        JSON.stringify(row).slice(0, 200));
  check('and the record says what produced it and what was used',
        /^[0-9a-f]{8}$/.test(campaign.state.prompt_id)
          && campaign.state.tools_used['x'.repeat(2000)] === 1
          && campaign.state.last_reply === 'Read it.');
}

section('the same refused call is not sent forever, here either');
{
  const missing = (n) => ({ calls: [{ call_id: `m${n}`, name: 'open_structure',
                                      arguments: '{"file":"no-such-file.pdb"}' }] });
  const campaign = await freshCampaign('open a file that is not there');
  const model = fakeModel([missing(1), missing(2), missing(3), missing(4), missing(5),
                           { text: 'Opened 1ubq instead.' }]);
  await new loop.Agent(campaign, contextFor(campaign), model, INSTRUCTIONS).run();
  const results = (await campaign.events(0, 1000)).filter((e) => e.type === 'result')
    .map((e) => e.result);
  check('the fourth identical refusal stops the campaign for the person',
        campaign.state.status === 'blocked' && /open_structure.*4 times/.test(campaign.state.error),
        `${campaign.state.status}: ${campaign.state.error}`);
  check('four turns, and the loop stopped there',
        campaign.state.spent.turns === 4 && model.asked.length === 4,
        `${campaign.state.spent.turns} turns`);
  check('the first is plain, the second noted, the third and fourth not run',
        results.length === 4 && !results[0].repeated
          && results[1].repeated === loop.repeatNote(2)
          && results[2].repeated === loop.repeatSkipped(3)
          && results[3].repeated === loop.repeatSkipped(4)
          && results[2].error === results[0].error,
        JSON.stringify(results.map((r) => r.repeated || null)));
  check('every call has an answer, so the thread stays legal, and each is charged',
        !(campaign.state.batch || []).length && campaign.state.spent.tool_calls === 4);

  const { BrowserAgent } = await import('../web/src/agent/browser.js');
  const agent = new BrowserAgent({ owner: 'refusals-1', hosted: true });
  agent.wake = () => {};
  await agent.message(campaign, 'use 1ubq instead');
  check("a person's message clears the count", Object.keys(campaign.state.refusals).length === 0);

  // Counted per call, not per run of calls.
  const open = (id, file) => ({ calls: [{ call_id: id, name: 'open_structure',
                                          arguments: JSON.stringify({ file }) }] });
  const mixed = await freshCampaign('try three files, two of them twice');
  await new loop.Agent(mixed, contextFor(mixed), fakeModel([
    open('x1', 'a.pdb'), open('x2', 'b.pdb'), open('x3', 'a.pdb'),
    open('x4', 'b.pdb'), open('x5', 'c.pdb'), { text: 'None of them opens.' },
  ]), INSTRUCTIONS).run();
  const mixedResults = (await mixed.events(0, 1000)).filter((e) => e.type === 'result')
    .map((e) => e.result);
  check('a different file is a different call, and a second time is noted whatever came between',
        mixed.state.status === 'idle' && mixedResults.length === 5
          && [0, 1, 4].every((i) => !mixedResults[i].repeated)
          && mixedResults[2].repeated === loop.repeatNote(2)
          && mixedResults[3].repeated === loop.repeatNote(2),
        JSON.stringify(mixedResults.map((r) => r.repeated && r.repeated.slice(0, 40))));

  check('a key does not care what order the arguments were written in',
        loop.refusalKey('t', { a: 1, b: [2, { d: 4, c: 3 }] })
          === loop.refusalKey('t', { b: [2, { c: 3, d: 4 }], a: 1 })
          && loop.refusalKey('t', { a: 1 }) !== loop.refusalKey('t', { a: 2 })
          && loop.refusalKey('t', {}) !== loop.refusalKey('u', {}));

  // The words, and the thresholds, are the Python ones.
  const { execFileSync } = await import('node:child_process');
  const py = JSON.parse(execFileSync('python3', ['-c',
    'import json,sys; sys.path.insert(0,"."); from proteincad import agent as a; '
    + 'print(json.dumps([a.repeat_note(2), a.repeat_note(3), a.repeat_skipped(3), '
    + 'a.repeat_skipped(4), a.repeat_stopped("submit_design", 4), a.REPEAT_NOTE_AT, '
    + 'a.REPEAT_SKIP_AT, a.REPEAT_STOP_AT]))'], { cwd: root, encoding: 'utf8' }));
  check('the notes are the same words as the server agent\'s',
        py[0] === loop.repeatNote(2) && py[1] === loop.repeatNote(3)
          && py[2] === loop.repeatSkipped(3) && py[3] === loop.repeatSkipped(4)
          && py[4] === loop.repeatStopped('submit_design', 4));
  check('and so are the thresholds',
        py[5] === loop.REPEAT_NOTE_AT && py[6] === loop.REPEAT_SKIP_AT
          && py[7] === loop.REPEAT_STOP_AT);
}

section('a long conversation is folded, in the page, the same way as on the server');
{
  const compaction = await import('../web/src/agent/compaction.js');
  const { execFileSync } = await import('node:child_process');
  const { isDeepStrictEqual } = await import('node:util');
  const { writeFileSync, mkdtempSync } = await import('node:fs');
  const { tmpdir } = await import('node:os');

  // The log a long campaign leaves, as tools/check_agent.py builds it.
  const longLog = (calls) => {
    const events = [];
    const add = (event) => events.push({ seq: events.length + 1, at: 0, ...event });
    add({ type: 'goal', text: 'design a real C4 rotor on an axle' });
    for (let i = 0; i < calls; i += 1) {
      if (i === 5) add({ type: 'message', role: 'user', text: 'use RFdiffusion3 for the ring, please' });
      const refused = i % 7 === 3;
      add({ type: 'call', call_id: `c${i}`, name: 'measure_structure',
            arguments: { split: 'resi 1-74', file: `ring${i}.pdb` }, cost: 'none' });
      const rows = Array.from({ length: 24 }, (_, j) => (
        { index: j, x: 1.5 * j, label: 'residue', state: 'held' }));
      const details = Object.fromEntries(Array.from({ length: 12 }, (_, j) => (
        [`detail${j}`, 'a long-ish value for it'])));
      add({ type: 'result', call_id: `c${i}`, name: 'measure_structure', ok: !refused,
            result: refused
              ? { error: `ring${i}.pdb has no chain B to split against; name chains that exist in the file` }
              : { separation: 12.5 + i, verdict: 'two bodies', chains: ['A', 'B'], rows,
                  pdb: `<${900 + i} characters>`, ...details } });
      if (i === 10) {
        add({ type: 'call', call_id: 'n10', name: 'record_note',
              arguments: { kind: 'finding', text: 'the rotor needs an axle of 14 A or less; C4 fits at radius 21 A and not at 18' },
              cost: 'none' });
        add({ type: 'result', call_id: 'n10', name: 'record_note', ok: true, result: { recorded: true } });
      }
      if (i === 12) {
        add({ type: 'call', call_id: 'd12', name: 'submit_design', arguments: { runner: 'cloud' }, cost: 'gpu' });
        add({ type: 'declined', call_id: 'd12', tool: 'submit_design', text: 'not today' });
      }
      if (i === 20) {
        add({ type: 'skills', names: ['rotary-motor-axle-ring'], text: 'playbooks loaded',
              prompt: `[proteinCAD, not the person] A playbook: ${'x'.repeat(400)}` });
      }
      if (i === 25) add({ type: 'handover', files: ['a.pdb', 'b.pdb'] });
    }
    return events;
  };

  const events = longLog(40);
  const lineAt = compaction.plan(events);
  const folded = compaction.render(events, lineAt);
  const text = JSON.stringify(folded);
  const said = folded.filter((i) => i.role === 'user').map((i) => i.content[0].text).join('\n');
  check('the line sits before the ten newest calls, and every call shown is answered',
        lineAt > 0 && folded.filter((i) => i.type === 'function_call').length === 10
          && folded.filter((i) => i.type === 'function_call').map((c) => c.call_id).sort().join()
            === folded.filter((i) => i.type === 'function_call_output').map((c) => c.call_id).sort().join());
  check('the goal is first and whole, and what the person said comes before the work after it',
        folded[0].content[0].text === 'design a real C4 rotor on an axle'
          && said.indexOf('use RFdiffusion3') < said.indexOf('Earlier work, compacted'));
  check('an older refusal keeps its words, an older answer its headline numbers',
        said.includes('REFUSED: ring3.pdb has no chain B to split against')
          && said.includes('separation=12.5') && said.includes('verdict="two bodies"'));
  check('a note is kept whole, a decline is kept, and a playbook is a pointer',
        said.includes('NOTE (finding): the rotor needs an axle of 14 A or less; C4 fits at radius 21 A and not at 18')
          && !said.includes('record_note {') && said.includes('declined by the person: not today')
          && (!text.includes('x'.repeat(400)) || text.indexOf('x'.repeat(400)) > 0));
  check('the folded conversation is much smaller',
        compaction.size(folded) < 0.6 * compaction.size(compaction.render(events, 0)),
        `${compaction.size(compaction.render(events, 0))} -> ${compaction.size(folded)}`);
  check('answers not yet sent go in whole',
        JSON.stringify(compaction.render(events, lineAt, { c39: 'THE WHOLE ANSWER' }))
          .includes('THE WHOLE ANSWER'));

  // One log, folded by Python and by the page: the same text, item for item.
  const dir = mkdtempSync(join(tmpdir(), 'compaction-'));
  const big = longLog(160);
  const file = join(dir, 'log.json');
  writeFileSync(file, JSON.stringify({ short: events, long: big }));
  const py = JSON.parse(execFileSync('python3', ['-c', `
import json, sys
sys.path.insert(0, ".")
from proteincad import compaction as c
log = json.load(open(sys.argv[1]))
out = {}
for name, events in log.items():
    line = c.plan(events)
    out[name] = {"line": line, "plain": c.render(events, 0), "folded": c.render(events, line),
                 "whole": c.render(events, line, {"c39": "WHOLE", "c159": "WHOLE"})}
print(json.dumps(out, ensure_ascii=False))`, file], { cwd: root, encoding: 'utf8',
                                                      maxBuffer: 64 * 1024 * 1024 }));
  // The two languages space their JSON differently (`{"a": 1}` and `{"a":1}`); the
  // model reads either. What is compared is what the text says, so a call's
  // arguments and a verbatim answer are read as JSON first. Everything else --
  // every line of the fold -- is compared as written.
  const said_ = (items) => items.map((item) => {
    if (item.type === 'function_call') return { ...item, arguments: JSON.parse(item.arguments) };
    if (item.type === 'function_call_output') {
      try { return { ...item, output: JSON.parse(item.output) }; } catch { return item; }
    }
    return item;
  });
  for (const [name, log] of Object.entries({ short: events, long: big })) {
    const where = compaction.plan(log);
    check(`${name} log: the line goes where Python puts it`, py[name].line === where,
          `${py[name].line} / ${where}`);
    check(`${name} log: the plain replay is the same, item for item`,
          isDeepStrictEqual(said_(py[name].plain), said_(compaction.render(log, 0))));
    check(`${name} log: the folded one is the same, item for item`,
          isDeepStrictEqual(said_(py[name].folded), said_(compaction.render(log, where))),
          (() => {
            const mine = said_(compaction.render(log, where));
            const theirs = said_(py[name].folded);
            const at = mine.findIndex((item, n) => !isDeepStrictEqual(item, theirs[n]));
            return at < 0 ? `lengths ${theirs.length} / ${mine.length}`
              : `item ${at}: ${JSON.stringify(theirs[at]).slice(0, 200)} / `
                + `${JSON.stringify(mine[at]).slice(0, 200)}`;
          })());
    check(`${name} log: and so is the one with unsent answers whole`,
          isDeepStrictEqual(said_(py[name].whole),
                            said_(compaction.render(log, where, { c39: 'WHOLE', c159: 'WHOLE' }))));
  }
  check('the words and the thresholds are Python\'s', (() => {
    const out = JSON.parse(execFileSync('python3', ['-c',
      'import json,sys; sys.path.insert(0,"."); from proteincad import compaction as c; '
      + 'print(json.dumps([c.HEADER, c.CONTINUED, c.HARD_TOKENS, c.SOFT_SHARE, c.COLD_SECONDS, '
      + 'c.KEEP_CALLS, c.MIN_OLD_CALLS, c.MIN_SAVING, c.FULL_LINES, c.LINE_CHARS, c.TERSE_CHARS, '
      + 'c.ARGUMENT_CHARS, c.NOTE_CHARS, c.SAID_CHARS, c.KEPT_PLAYBOOKS, c.MAX_RESULT_CHARS]))'],
      { cwd: root, encoding: 'utf8' }));
    return isDeepStrictEqual(out, [compaction.HEADER, compaction.CONTINUED, compaction.HARD_TOKENS,
      compaction.SOFT_SHARE, compaction.COLD_SECONDS, compaction.KEEP_CALLS,
      compaction.MIN_OLD_CALLS, compaction.MIN_SAVING, compaction.FULL_LINES, compaction.LINE_CHARS,
      compaction.TERSE_CHARS, compaction.ARGUMENT_CHARS, compaction.NOTE_CHARS,
      compaction.SAID_CHARS, compaction.KEPT_PLAYBOOKS, compaction.MAX_RESULT_CHARS]);
  })());

  // When.
  const hard = compaction.HARD_TOKENS;
  const soft = compaction.softLimit(hard);
  check('a short conversation is never compacted, a middling one only on a cold cache, a long one always',
        !compaction.due(soft - 1, 9999, hard)
          && compaction.due(soft + 1, compaction.COLD_SECONDS, hard)
          && !compaction.due(soft + 1, compaction.COLD_SECONDS - 1, hard)
          && compaction.due(hard, 0, hard));
  const here = globalThis.location;
  globalThis.location = { search: '?compact=0' };
  const off = compaction.hardLimit();
  globalThis.location = { search: '?compact_at=60000' };
  const other = compaction.hardLimit();
  globalThis.location = here;
  check('the page can switch it off, or set the limit', off === 0 && other === 60000
        && compaction.hardLimit() === hard);

  // The loop: a conversation that has outgrown the limit is folded before the
  // turn that would have read it, and the turn after is a new thread.
  const look = (n) => ({ calls: [{ call_id: `l${n}`, name: 'list_library', arguments: '{}' }] });
  const campaign = await freshCampaign('a long piece of work');
  const model = fakeModel([
    ...Array.from({ length: 16 }, (_, n) => ({ ...look(n), input: 200000 })),
    { ...look(16), input: 30000 }, { text: 'Done.', input: 30000 },
  ]);
  await new loop.Agent(campaign, contextFor(campaign), model, INSTRUCTIONS).run();
  const log = await campaign.events(0, 1000);
  const compacted = log.filter((e) => e.type === 'compacted');
  check('a conversation that outgrew the limit is compacted once, and the record says so',
        compacted.length === 1 && campaign.state.compaction.through === compacted[0].through
          && /compacted the conversation/.test(compacted[0].text),
        `${compacted.length} compactions, ${campaign.state.status}`);
  check('the turn after it is a new thread, with the fold and the newest answers whole',
        model.asked[16].previousId === '' && model.asked[15].previousId !== ''
          && JSON.stringify(model.asked[16].items).includes(compaction.HEADER.slice(0, 60))
          && model.asked[16].items.filter((i) => i.type === 'function_call').length === 10,
        `previous ${model.asked[16].previousId}`);
  check('the figures it recorded are the model\'s, less the fixed part',
        compacted[0].before > 100000 && compacted[0].after < 0.5 * compacted[0].before,
        `${compacted[0].before} -> ${compacted[0].after}`);
  check('and the panel draws it', /case 'compacted'/.test(
    readFileSync(join(root, 'web/src/ui/agent.js'), 'utf8')));

  // Off: nothing is folded however long it gets.
  globalThis.location = { search: '?compact=0' };
  const stay = await freshCampaign('a long piece of work, with compaction off');
  const stayModel = fakeModel([
    ...Array.from({ length: 20 }, (_, n) => ({ ...look(100 + n), input: 200000 })),
    { text: 'Done.' },
  ]);
  await new loop.Agent(stay, contextFor(stay), stayModel, INSTRUCTIONS).run();
  globalThis.location = here;
  check('switched off, a long campaign is never compacted',
        !(await stay.events(0, 1000)).some((e) => e.type === 'compacted')
          && stayModel.asked.slice(1).every((r) => r.previousId));
}

section('the playbooks, in the page, the same as on the server');
{
  const skills = await import('../web/src/agent/skills.js');
  const { execFileSync } = await import('node:child_process');
  const found = await skills.loadSkills(
    async (path) => JSON.parse(readFileSync(join(root, 'web', path), 'utf8')),
    async (path) => readFileSync(join(root, 'web', path), 'utf8'));
  check('the page reads the playbooks off the index', found.length >= 8, found.join(', '));

  const goals = [
    'design a calcium-gated hinge that opens when the ion leaves',
    'open 1UBQ and measure the first strand',
    'continue from the previous run, last time\'s ring',
    'the GPU is stuck booting and i think i hit my quota',
    'build a C4 rotor around an axle and scan its landscape',
    'a de novo zinc switch from scratch, no mock, with a positive control first',
    'keep working while i am away overnight and resume the campaign',
    'fold the best three designs and report the rmsd',
    'try RFdiffusionAA again; the last job died before sampling with a read-only file system error',
    'write a gap report: find_placement is missing a way to filter',
    'mutate residue 45 to tryptophan',
    'what happens if I change Leu 18 to Ala',
    'turn lysine 48 into arginine and compare the structures',
    'score residue 149 with PLACER and report the prmsd',
  ];
  const py = JSON.parse(execFileSync('python3', ['-c',
    'import json,sys; sys.path.insert(0,"."); from proteincad import skills as s; '
    + 'goals=json.loads(sys.argv[1]); pool=s.load_all(); '
    + 'names=[n for n in sorted(pool)]; '
    + 'print(json.dumps({"match":[s.match(g) for g in goals],'
    + '"index":s.index_text(pool),"names":names,'
    + '"preload":s.preload_prompt(s.match(goals[0]),pool)}))',
    JSON.stringify(goals)], { cwd: root, encoding: 'utf8' }));
  check('the same goal picks the same playbooks in both agents, for every goal tried',
        goals.every((g, i) => JSON.stringify(skills.match(g)) === JSON.stringify(py.match[i])),
        goals.map((g, i) => `${JSON.stringify(skills.match(g))}/${JSON.stringify(py.match[i])}`)
          .join(' '));
  check('the same playbooks exist', JSON.stringify(skills.names()) === JSON.stringify(py.names));
  const empty = [];
  for (const name of skills.names()) {
    const one = await skills.loaded(name);
    if (!one || !one.playbook || one.playbook.length < 200) empty.push(name);
  }
  check('every playbook body loads through the page', empty.length === 0, empty.join(', '));
  check('the list in the prompt is word for word the same',
        skills.indexText() === py.index, `${skills.indexText().length} / ${py.index.length}`);
  check('and so is the message that puts a playbook in front of the model',
        (await skills.preloadPrompt(skills.match(goals[0]))) === py.preload);
  check('at least one goal loaded something, and one loaded nothing',
        goals.some((g) => skills.match(g).length) && goals.some((g) => !skills.match(g).length));

  const campaign = await freshCampaign('design a calcium-gated hinge that opens when the ion leaves');
  const { BrowserAgent } = await import('../web/src/agent/browser.js');
  const agent = new BrowserAgent({ owner: 'skills-1', hosted: true });
  agent.wake = () => {};
  const first = await agent.preloadSkills(campaign, goals[0], false);
  const logged = (await campaign.events(0, 100)).filter((e) => e.type === 'skills');
  check('a goal brings its playbook in as an event in the record',
        first.includes('ion-gated-hinge-two-state') && logged.length === 1
          && logged[0].prompt.startsWith('[proteinCAD, not the person]'), JSON.stringify(first));
  check('and the panel draws it, in words, with the playbook text one hover away',
        /case 'skills'/.test(readFileSync(join(root, 'web/src/ui/agent.js'), 'utf8'))
          && /^playbooks loaded for this: /.test(logged[0].text), logged[0].text);
  const looped = new loop.Agent(campaign, contextFor(campaign), null, INSTRUCTIONS);
  const replay = await looped.transcript();
  check('and a replay carries it right after the goal',
        replay.length >= 2 && JSON.stringify(replay[1]).includes('playbook: ion-gated-hinge-two-state'));
  check('saying it again loads nothing more',
        (await agent.preloadSkills(campaign, 'and the calcium hinge again', true)).length === 0);
  const next = await agent.preloadSkills(campaign, 'now continue from the previous run', true);
  check('a message that turns the work into another kind loads that one, queued',
        next.join() === 'campaign-memory-and-reuse'
          && JSON.stringify(campaign.state.unsent).includes('campaign-memory-and-reuse'),
        `${JSON.stringify(next)}; unsent ${JSON.stringify(campaign.state.unsent || null).slice(0, 120)}`);

  const context = contextFor(campaign);
  const listed = await tools.runTool(context, 'list_skills', {});
  check('`list_skills` and `load_skill` work in the page',
        listed.skills.length === found.length
          && (await tools.runTool(context, 'load_skill', { name: 'capacity-and-cost' })).playbook,
        `${listed.skills.length} listed, ${found.length} loaded`);
  let refused = '';
  try { await tools.runTool(context, 'load_skill', { name: 'nope' }); } catch (e) { refused = e.message; }
  check('an unknown name is refused with the names there are', /capacity-and-cost/.test(refused));

  // The way back: `?skills=0` on the page turns them off for that visit.
  globalThis.location = { search: '?x=1&skills=0' };
  check('with ?skills=0 the page has no playbooks: none listed, none matched',
        !skills.enabled() && (await skills.loadSkills(
          async (path) => JSON.parse(readFileSync(join(root, 'web', path), 'utf8')),
          async (path) => readFileSync(join(root, 'web', path), 'utf8'))).length === 0
          && skills.names().length === 0 && skills.match('a calcium gated hinge').length === 0
          && skills.instructionsWithSkills('X') === 'X');
  const legacy = skills.legacyText();
  const pyLegacy = execFileSync('python3', ['-c',
    'import sys; sys.path.insert(0,"."); from proteincad import skills as s; '
    + 'sys.stdout.write(s.reference_text())'], { cwd: root, encoding: 'utf8' });
  check('and in its place the references are in the prompt, whole, word for word as on the server',
        legacy.startsWith('REFERENCE') && legacy === pyLegacy && legacy.length > 100000,
        `${legacy.length} / ${pyLegacy.length}`);
  check('so a run without playbooks has the same information, and not less of it',
        /=== rotary-motor-axle-ring-reference ===/.test(legacy)
          && /=== tool-manuals-design-reference ===/.test(legacy)
          && skills.instructionsWithSkills('X', legacy).startsWith('X\n\nREFERENCE'));
  const flagged = new llm.Settings({ model: 'claude-opus-5-5' }).webFetch;
  globalThis.location = { search: '?web_fetch=1' };
  const asked = new llm.Settings({ model: 'claude-opus-5-5' }).webFetch;
  delete globalThis.location;
  check('fetching a page is off, and ?web_fetch=1 on the page is how it is asked for',
        flagged === false && asked === true);
  await skills.loadSkills(
    async (path) => JSON.parse(readFileSync(join(root, 'web', path), 'utf8')),
    async (path) => readFileSync(join(root, 'web', path), 'utf8'));
  check('and the playbooks are back once the switch is gone', skills.names().length >= 8);
  // The ceiling is a budget, not a measurement: every playbook's description is
  // a line every turn pays for. Re-baselined 5,300 -> 6,000 characters on 27 Dec
  // 2026, once, with the same number in tools/check_agent.py (see the note there):
  // three agents had each raised it for their own playbook, and merged the list
  // measured 5,599 with 40 playbooks. The ceiling is that plus the two playbooks
  // already queued (`fastdesign`, `metastable-lid`) and no more; a playbook after
  // those should take its room out of the descriptions rather than move it again.
  check('the list in the prompt stays small (about 4 characters a token)',
        skills.indexText().length <= 6000, `${skills.indexText().length} characters`);
  check('and lists no reference: a playbook names the long form it came from',
        !/-reference`/.test(skills.indexText().replace(/A playbook that is not enough[^\n]*/, ''))
          && skills.names().some((n) => n.endsWith('-reference')));
  check('a reference is never matched from a goal, however many of its words are in it',
        skills.match(skills.names().join(' ')).every((n) => !n.endsWith('-reference')));

  // `web/` is copied over in pieces: a page with this code and no skills/ is a
  // page without playbooks, and must still start.
  const none = await skills.loadSkills(async () => { throw new Error('404'); }, async () => '');
  check('a deployment with no playbooks is a page with none, not an error', none.length === 0
        || skills.names().length > 0);
  skills.setLibrary([]);
  check('and with none, nothing is added to the prompt', skills.indexText() === ''
        && skills.instructionsWithSkills('X') === 'X');
  await skills.loadSkills(
    async (path) => JSON.parse(readFileSync(join(root, 'web', path), 'utf8')),
    async (path) => readFileSync(join(root, 'web', path), 'utf8'));
}

section('the approval gate');
{
  const campaign = await freshCampaign('design a real C4 rotor');
  await campaign.writeFile('ring.pdb', RING);
  const api = fakeApi();
  const context = contextFor(campaign, api);
  let raised = null;
  try {
    await tools.runTool(context, 'fold_design', { file: 'ring.pdb', tie: true });
  } catch (error) { raised = error; }
  check('a fold on a real runner stops for approval',
        raised instanceof tools.NeedsApproval, raised && raised.name);
  check('and nothing was submitted before the person said yes',
        api.sent.length === 0);

  context.approved.add(tools.approvalKey('fold_design', { file: 'ring.pdb', tie: true }));
  const out = await tools.runTool(context, 'fold_design', { file: 'ring.pdb', tie: true });
  check('and it goes through once approved', out.job === '8', `job ${out.job}`);
  const [, payload] = api.sent.find(([what]) => what === 'fold');
  check('the whole structure is sent, not a job reference',
        payload.pdb.includes('ATOM'), `${payload.pdb.length} characters`);
  check('and `tie` reaches the server as `tied`', payload.settings.tied === true);
  check('an approval is for one request, not the tool forever',
        tools.approvalKey('fold_design', { file: 'ring.pdb', tie: true })
        !== tools.approvalKey('fold_design', { file: 'ring.pdb', tie: false }));
}

section('one job for stage two and stage three');
{
  // The two backends hand-write their own translation of these arguments, and
  // a key spelled differently on one side is a setting that silently does
  // nothing there. So this checks the wire, not the intention.
  const campaign = await freshCampaign('design a real binder with a pocket');
  await campaign.writeFile('ring.pdb', RING);
  const api = fakeApi();
  const context = contextFor(campaign, api);
  const args = { file: 'ring.pdb', score_residue: 'A-10', score_samples: 12 };
  context.approved.add(tools.approvalKey('fold_design', args));
  const out = await tools.runTool(context, 'fold_design', args);
  const [, payload] = api.sent.find(([what]) => what === 'fold');
  check('naming a residue asks for the score, without a flag as well',
        payload.settings.scoreSite === true, JSON.stringify(payload.settings));
  check('and the site travels in the keys the server reads',
        payload.settings.siteResidue === 'A-10' && payload.settings.siteSamples === 12,
        JSON.stringify(payload.settings));
  check('the protocol is inferred from what was named, as in the Python',
        payload.settings.siteMode === undefined || payload.settings.siteMode === 'pocket');
  check('a ligand instead picks the other protocol',
        await (async () => {
          const second = fakeApi();
          const other = contextFor(campaign, second);
          const ask = { file: 'ring.pdb', score_ligand: 'HEM' };
          other.approved.add(tools.approvalKey('fold_design', ask));
          await tools.runTool(other, 'fold_design', ask);
          const [, body] = second.sent.find(([what]) => what === 'fold');
          return body.settings.siteLigand === 'HEM' && body.settings.scoreSite === true;
        })());
  check('an ordinary fold sends no scoring keys at all',
        await (async () => {
          const third = fakeApi();
          const plain = contextFor(campaign, third);
          plain.approved.add(tools.approvalKey('fold_design', { file: 'ring.pdb' }));
          await tools.runTool(plain, 'fold_design', { file: 'ring.pdb' });
          const [, body] = third.sent.find(([what]) => what === 'fold');
          return !('scoreSite' in body.settings) && !('siteResidue' in body.settings);
        })());
  check('the reply reports nothing about scoring when the server said nothing',
        out.scoring === undefined, JSON.stringify(out.scoring));

  let refused = null;
  try {
    await tools.runTool(context, 'fold_design', {
      states: [{ file: 'ring.pdb' }, { file: 'ring.pdb' }], score_site: true });
  } catch (error) { refused = error; }
  check('a multi-state design refuses to score a site, in the same words as the Python',
        refused instanceof tools.ToolError
        && refused.message.includes('several conformations at once'),
        refused && refused.message.slice(0, 90));
  check('and the refusal comes before the approval, since it cannot run either way',
        !(refused instanceof tools.NeedsApproval));
}

section('a standalone oligomer can be sequenced');
{
  // The exact call that failed on the live site: an all-designed ring with no
  // target. It must reach the fold route with every chain named and tied.
  const campaign = await freshCampaign('design a real C4 rotor');
  await campaign.writeFile('c4.pdb', RING);
  const api = fakeApi();
  const context = contextFor(campaign, api);
  context.approved.add(tools.approvalKey(
    'fold_design', { file: 'c4.pdb', chains: ['A', 'B', 'C', 'D'], tie: true, num_designs: 8 }));
  await tools.runTool(context, 'fold_design',
                      { file: 'c4.pdb', chains: ['A', 'B', 'C', 'D'], tie: true, num_designs: 8 });
  const [, payload] = api.sent.find(([what]) => what === 'fold');
  check('all four chains are sent as the ones to design',
        JSON.stringify(payload.chains) === '["A","B","C","D"]');
  check('tied, so the ring comes back as one gene',
        payload.settings.tied === true && payload.settings.numDesigns === 8);
  check('and no target is required of it', payload.states === undefined && !payload.target);
}

section('placeholder geometry cannot be laundered');
{
  const campaign = await freshCampaign('design a real C4 rotor');
  const context = contextFor(campaign);
  const made = await tools.runTool(context, 'make_backbone', { length: 90 });
  check('make_backbone says what it made', made.note.includes('placeholder'));
  check('and marks the file itself',
        placeholder.isPlaceholder(await campaign.readFile(made.file)));

  // Through a geometry tool, which writes its own header.
  const ringed = await tools.runTool(context, 'make_ring',
                                     { file: made.file, repeat: 'A', copies: 3 });
  check('a ring built from it is still marked',
        placeholder.isPlaceholder(await campaign.readFile(ringed.file)));

  let refused = null;
  try {
    context.approved.add(tools.approvalKey('fold_design', { file: ringed.file, tie: true }));
    await tools.runTool(context, 'fold_design', { file: ringed.file, tie: true });
  } catch (error) { refused = error; }
  check('and a real sequence design onto it is refused',
        refused instanceof tools.ToolError && refused.message.includes('placeholder'));

  let unpublished = null;
  try {
    await tools.runTool(context, 'save_result', { file: ringed.file });
  } catch (error) { unpublished = error; }
  check('and it cannot be published as a result',
        unpublished instanceof tools.ToolError);

  check('the marker is byte-identical to the Python one',
        placeholder.PLACEHOLDER_REMARK
        === 'REMARK   1 Backbone generated by proteinCAD mock runner (not a design)');
}

section('and a dry run is still allowed to use it');
{
  const campaign = await freshCampaign('mock run to test the pipeline');
  const context = contextFor(campaign);
  const made = await tools.runTool(context, 'make_backbone', { length: 60 });
  const saved = await tools.runTool(context, 'save_result', { file: made.file });
  check('a campaign that asked for a dry run can publish scaffolding',
        saved.artifact.endsWith('.pdb'), saved.artifact);
}

section('the geometry is the same geometry the Python agent uses');
{
  const campaign = await freshCampaign();
  await campaign.writeFile('ring.pdb', RING);
  const context = contextFor(campaign);
  const sym = await tools.runTool(context, 'symmetry_axis', { file: 'ring.pdb' });
  check('symmetry_axis measures C4 off the coordinates',
        sym.fold === 4 && sym.measured === true, `C${sym.fold}, spread ${sym.axis_spread}`);
  const pore = await tools.runTool(context, 'pore_profile', { file: 'ring.pdb' });
  check('pore_profile finds the channel', Number.isFinite(pore.narrowest.clear_radius),
        `narrowest ${pore.narrowest.clear_radius} A at height ${pore.narrowest.height}`);
  const measured = await tools.runTool(context, 'measure_structure', { file: 'ring.pdb' });
  // Float32 coordinates in the browser against float64 in Python: the two
  // agree to a hundredth of an angstrom, which is the only honest assertion.
  check('measure_structure agrees with proteincad/analysis.py',
        Math.abs(measured.geometry.radius_of_gyration - 23.323) < 0.02
        && measured.geometry.molecular_weight === 25933.4,
        `Rg ${measured.geometry.radius_of_gyration}`);
}

section('arrangement is searched rather than guessed');
{
  const campaign = await freshCampaign();
  await campaign.writeFile('ring.pdb', RING);
  const context = contextFor(campaign);

  // One subunit of the C4 ring placed against the other three. Its centroid is
  // off the axis, so the radius is a real degree of freedom here and the sweep
  // uses it.
  const found = await tools.runTool(context, 'find_placement', {
    file: 'ring.pdb', move: 'A', turn: { min: 0, max: 330, step: 30 }, keep: 4,
  });
  check('find_placement sweeps the radius for a part standing off the axis',
        found.radius_swept === 'yes' && found.swept.arrangements > 1,
        `${found.swept.arrangements} arrangements, radius ${JSON.stringify(found.swept.radius)}`);
  check('and ranks them, best first',
        found.top.length > 1
        && found.top.every((row, i) => i === 0 || row.score >= found.top[i - 1].score),
        found.top.map((row) => row.score).join(' <= '));

  // The one that has to hold: the arrangement it scored is the arrangement it
  // wrote. `fit` comes from re-applying the winner through `place`, which
  // counts clashes its own way on the moved coordinates -- so if the search
  // and the transform disagreed about what "radius 12, turned 150" means, these
  // two numbers would differ.
  check('and what it wrote is the arrangement it scored',
        found.fit.clashes === found.chose.clashes,
        `place says ${found.fit.clashes}, the sweep said ${found.chose.clashes}`);
  check('and the file is in the campaign, ready to be sequenced',
        typeof found.file === 'string' && found.file.endsWith('.pdb'), found.file);

  // A ring is centred on its own axis, so sweeping its radius would shift the
  // whole thing sideways off the axle rather than fitting it to anything. Left
  // alone by default, and said so. Needs a ring that has an axle to be placed
  // on, which the lone C4 rotor above does not -- the cross-check fixture is a
  // C4 rotor on a D8 axle and does.
  await campaign.writeFile('d8c4.pdb',
    readFileSync(join(root, 'tools/fixtures/landscape-d8c4.pdb'), 'utf8'));
  const centred = await tools.runTool(context, 'find_placement', {
    file: 'd8c4.pdb', move: 'Q, R, S, T', turn: { min: 0, max: 180, step: 90 },
  });
  check('a part centred on the axis has its radius left alone, with the reason',
        /centred on it/.test(centred.radius_swept), centred.radius_swept.slice(0, 48));
  check('and sweeping it anyway is still allowed, since it is a real thing to ask',
        (await tools.runTool(context, 'find_placement', {
          file: 'd8c4.pdb', move: 'Q, R, S, T', radius: { min: 0, max: 4, step: 2 },
          turn: { min: 0, max: 180, step: 180 },
        })).radius_swept === 'yes');

  let everything = null;
  try {
    await tools.runTool(context, 'find_placement', { file: 'ring.pdb', move: 'A, B, C, D' });
  } catch (error) { everything = error; }
  check('placing every chain is refused: there is nothing to place it against',
        everything instanceof tools.ToolError && /nothing to place it against/.test(everything.message),
        everything && everything.message.slice(0, 44));

  let huge = null;
  try {
    await tools.runTool(context, 'find_placement', {
      file: 'ring.pdb', move: 'A',
      radius: { min: 0, max: 100, step: 1 }, turn: { min: 0, max: 359, step: 1 },
    });
  } catch (error) { huge = error; }
  check('and so is a sweep too big to be worth running in one call',
        huge instanceof tools.ToolError && /more than the 4000/.test(huge.message),
        huge && huge.message.slice(0, 40));

  // Criteria applied to the whole sweep, which is the difference between the
  // agent searching a space and a person hand-checking its shortlist. Before
  // `require` the only way to ask "and the two residues that share the calcium
  // must end up within 6 angstroms" was to read the five rows `keep` returned,
  // measure each one, and sweep again -- so the answer was whatever happened to
  // rank into the first five.
  const held = await tools.runTool(context, 'find_placement', {
    file: 'ring.pdb', move: 'A', turn: { min: 0, max: 330, step: 30 }, keep: 6,
    require: [{ between: ['A10'], and: ['C10'], min_distance: 25 }],
  });
  // Read defensively all through this: a path that dropped `require` comes
  // back shaped like the old reply, with no `required` and no `measured`, and
  // that has to read as a failed check rather than as a crash halfway through
  // the suite.
  const far = (row) => (((row || {}).measured || {})['A10 to C10'] || {}).distance;
  check('a requirement is measured on every arrangement, not on the shortlist',
        (held.required || [{}])[0].met > 6
        && (held.required || [{}])[0].met < held.swept.arrangements,
        `met by ${(held.required || [{}])[0].met} of ${held.swept.arrangements}`);
  check('and only arrangements that meet it are ranked',
        held.top.length > 1 && held.top.every((row) => row.meets && far(row) >= 25),
        held.top.map(far).join(', '));
  check('each row carries what was measured on it, so the filter can be read back',
        typeof far(held.top[0]) === 'number'
        && typeof (held.top[0].measured || {})['A10 to C10'].contacts === 'number',
        JSON.stringify(held.top[0].measured));
  // The whole point: the arrangement that wins is not the arrangement that
  // would have won, and the one that would have fails the requirement.
  const won = held.best_clear || {};
  const anyway = held.best_ignoring_requirements || {};
  check('the winner is the best that meets it, not the best packing',
        won.clashes === 0 && won.meets === true && anyway.meets === false
        && anyway.score < won.score,
        `${won.score} meeting it against ${anyway.score} ignoring it`);
  check('and it is still the arrangement that got written',
        held.fit.clashes === held.chose.clashes && held.chose.meets === true,
        `place says ${held.fit.clashes}, the sweep said ${held.chose.clashes}`);

  // A whole chain on one side, counted as contacts rather than as a distance.
  const touching = await tools.runTool(context, 'find_placement', {
    file: 'ring.pdb', move: 'A', turn: { min: 0, max: 330, step: 30 },
    require: [{ between: ['A45', 'A48'], and: 'B', min_contacts: 4 }],
  });
  const met = (touching.required || [{}])[0];
  const pairs = (row) => (((row || {}).measured || {})['A45+A48 to chain B'] || {}).contacts;
  check('contacts between named groups are a requirement too',
        met.met > 0 && touching.top.every((row) => pairs(row) >= 4),
        String(met.verdict).slice(0, 48));
  check('and each side says how it was read',
        (met.read_as || {}).between === 'selection' && (met.read_as || {}).and === 'chains',
        JSON.stringify(met.read_as));

  // Nothing passes. The reply has to say which requirement excluded everything
  // and how far off the sweep got, because "0 of 192" on its own is another
  // round of guessing -- which is the thing this exists to stop.
  const impossible = await tools.runTool(context, 'find_placement', {
    file: 'ring.pdb', move: 'A', turn: { min: 0, max: 330, step: 30 },
    require: [{ between: ['A45'], and: ['B45'], max_distance: 1 }],
  });
  const nothing = (impossible.required || [{}])[0];
  check('a requirement nothing meets claims no winner',
        impossible.best_clear === null && impossible.meets_requirements === 0
        && /NONE of these/.test(impossible.top_is), impossible.top_is);
  check('and says which requirement it was, and how close the sweep came',
        /^NOT MET/.test(String(nothing.verdict))
        && (nothing.across_the_sweep || {}).closest > 1
        && /never comes within 1 Å/.test(impossible.verdict),
        impossible.verdict.slice(0, 72));
  check('and does not tell you to sweep the same space again',
        /same sweep will give the same answer/.test(String(nothing.verdict)),
        String(nothing.verdict).slice(-60));

  // Both sides on the part that stays put: constant across the sweep, so it
  // filters nothing. Said plainly rather than quietly passing everything.
  const constant = await tools.runTool(context, 'find_placement', {
    file: 'ring.pdb', move: 'A', turn: { min: 0, max: 330, step: 30 },
    require: [{ between: ['B45'], and: ['C45'], max_distance: 60 }],
  });
  const fixed = (constant.required || [{}])[0];
  check('a requirement both of whose sides hold still says so',
        fixed.carried_by_the_arrangement === 'neither side'
        && /cannot tell arrangements apart/.test(String(fixed.verdict)),
        String(fixed.verdict).slice(0, 60));

  for (const [why, bad, expected] of [
    ['a side half on the part that moves is refused',
     { between: 'resi 45', and: ['B12'], max_distance: 6 },
     /on the part that moves and 3 on the part that stays/],
    ['a residue label written as a string gets the spelling that works',
     { between: 'A45', and: ['B45'], max_distance: 6 }, /pass \["A45"\]/],
    ['a requirement with no condition is refused',
     { between: ['A45'], and: ['B45'] }, /does not say what has to be true/],
    ['bounds nothing can satisfy are refused before the sweep runs',
     { between: ['A45'], and: ['B45'], min_distance: 9, max_distance: 4 },
     /which nothing can be/],
    ['and so is a side measured against itself',
     { between: ['A45'], and: ['A45'], max_distance: 6 }, /on both sides/],
  ]) {
    let refused = null;
    try {
      await tools.runTool(context, 'find_placement', {
        file: 'ring.pdb', move: 'A', turn: { min: 0, max: 330, step: 30 }, require: [bad],
      });
    } catch (error) { refused = error; }
    check(why, refused instanceof tools.ToolError && expected.test(refused.message),
          refused ? refused.message.slice(0, 64) : 'accepted');
  }

  // Measuring two whole chains on every arrangement of a fine sweep is
  // hundreds of millions of atom pairs. Refused with the spelling that is not,
  // rather than run for a minute.
  let costly = null;
  try {
    await tools.runTool(context, 'find_placement', {
      file: 'ring.pdb', move: 'A',
      radius: { min: 28, max: 44, step: 2 }, turn: { min: 0, max: 358, step: 1 },
      require: [{ between: 'A', and: 'B, C, D', min_contacts: 40 }],
    });
  } catch (error) { costly = error; }
  check('two whole chains over a fine sweep is refused, with what to write instead',
        costly instanceof tools.ToolError
        && /million atom pairs/.test(costly.message)
        && /Name a site rather than a whole chain/.test(costly.message),
        costly && costly.message.slice(0, 56));
}

section('the modes say where it bends, and whether it is a joint');
{
  const campaign = await freshCampaign();
  await campaign.writeFile('ring.pdb', RING);
  const context = contextFor(campaign);

  const modes = await tools.runTool(context, 'normal_modes', { file: 'ring.pdb', modes: 3 });
  check('normal_modes builds a network over the whole ring',
        modes.nodes > 100 && modes.springs > modes.nodes && modes.rigid_modes === 6,
        `${modes.nodes} nodes, ${modes.springs} springs`);
  check('and resolves every mode it was asked for',
        modes.unconverged.length === 0 && modes.modes.length === 3,
        `unconverged ${JSON.stringify(modes.unconverged)}`);
  check('reporting them softest first, as ratios rather than energies',
        modes.modes[0].stiffness_vs_softest === 1
        && modes.modes[2].stiffness_vs_softest >= 1
        && /not energies/.test(modes.unit),
        modes.modes.map((m) => m.stiffness_vs_softest).join(', '));
  check('with a collectivity on each, which is what separates a domain motion '
        + 'from a loop flapping',
        modes.modes.every((m) => m.collectivity > 0 && m.collectivity <= 1),
        modes.modes.map((m) => m.collectivity).join(', '));

  // The joint question. One subunit against the other three, about the ring's
  // own axis: a slide and a turn, costed, and the ratio between them read.
  const joint = await tools.runTool(context, 'normal_modes',
                                    { file: 'ring.pdb', modes: 2, moving: 'A' });
  check('naming the moving part costs a slide and a turn about the axis',
        joint.joint.slide_cost > 0 && joint.joint.turn_cost > 0
        && typeof joint.joint.slide_over_turn === 'number',
        `slide ${joint.joint.slide_cost}, turn ${joint.joint.turn_cost}, `
        + `ratio ${joint.joint.slide_over_turn}`);
  check('and reads the ratio out as prismatic, revolute or neither',
        /prismatic|revolute|neither/.test(joint.joint.reads_as),
        joint.joint.reads_as.slice(0, 40));
  check('with the overlaps that say whether the modes are that motion',
        joint.joint.slide_overlap >= 0 && joint.joint.slide_overlap <= 1
        && joint.joint.turn_overlap >= 0 && joint.joint.turn_overlap <= 1,
        `slide ${joint.joint.slide_overlap}, turn ${joint.joint.turn_overlap}`);

  // Chain ids are separated, not concatenated, and the refusal teaches that
  // rather than reporting an empty network.
  let wrong = null;
  try {
    await tools.runTool(context, 'normal_modes', { file: 'ring.pdb', chains: 'ABCD' });
  } catch (error) { wrong = error; }
  check('a concatenated chain list is refused with the format, not with "0 residues"',
        wrong instanceof tools.ToolError
        && /write "A, B, C, D"/.test(wrong.message),
        wrong && wrong.message.slice(-56));
}

section('a latch is a stretch of a chain, and can now be asked about');
{
  // A LOCKR shape, built rather than fetched: two parallel helices as the core
  // (chain A, 1-60), a third packed in the groove above them as the latch
  // (chain A, 61-90, so it is the same chain -- which is the whole difficulty),
  // and a key helix as chain B. One key sits in the latch's groove and one on
  // the far face, which is the difference between a switch and a design that
  // cannot work however its affinities are tuned.
  const helix = (n, ox, oy, chain, first) => {
    const out = [];
    for (let i = 0; i < n; i++) {
      const t = (i * 100 * Math.PI) / 180;
      out.push({ x: ox + 2.3 * Math.cos(t), y: oy + 2.3 * Math.sin(t), z: 1.5 * i,
        chain, seq: first + i });
    }
    return out;
  };
  const pdbOf = (atoms) => {
    const lines = [];
    let serial = 1;
    let last = null;
    for (const a of atoms) {
      if (last && a.chain !== last) lines.push(`TER   ${String(serial++).padStart(5)}`);
      lines.push(`ATOM  ${String(serial++).padStart(5)}  CA  ALA ${a.chain}`
        + `${String(a.seq).padStart(4)}    ${a.x.toFixed(3).padStart(8)}`
        + `${a.y.toFixed(3).padStart(8)}${a.z.toFixed(3).padStart(8)}`
        + '  1.00  0.00           C  ');
      last = a.chain;
    }
    return `${lines.join('\n')}\nTER\nEND\n`;
  };
  const core = [...helix(30, 0, 0, 'A', 1), ...helix(30, 10, 0, 'A', 31)];
  const closed = pdbOf([...core, ...helix(30, 5, 8, 'A', 61)]);
  const sameGroove = pdbOf([...core, ...helix(30, 5, 8, 'B', 1)]);
  const farFace = pdbOf([...core, ...helix(30, 5, -8, 'B', 1)]);

  const campaign = await freshCampaign();
  await campaign.writeFile('closed.pdb', closed);
  await campaign.writeFile('key-in-groove.pdb', sameGroove);
  await campaign.writeFile('key-far-side.pdb', farFace);
  const context = contextFor(campaign);

  // The interface inside one chain. Without excluding the residues either side
  // of the cut, the tightest "contact" is the peptide bond joining the latch to
  // the core -- 1.3 A of nothing to do with how the two parts pack.
  const inside = await tools.runTool(context, 'measure_interface', {
    file: 'closed.pdb', between: 'chain A and resi 61-90', and: 'chain A and resi 1-60',
    cutoff: 8,
  });
  check('measure_interface takes selections, so a latch against its own core is askable',
        inside.read_as.between === 'selection' && inside.same_chain === true,
        `${inside.between} against ${inside.and}`);
  // The peptide bond across the cut, checked on a real chain rather than on
  // the helices above -- those are built as separate pieces and are nowhere
  // near each other in sequence space, so there is no bond there to exclude.
  // Ubiquitin's 70 and 71 genuinely are bonded, and without excluding them the
  // tightest "contact" between a C-terminal latch and its core is 1.3 A of
  // backbone.
  await campaign.writeFile('1ubq.pdb',
    readFileSync(join(root, 'tools/fixtures/1ubq.pdb'), 'utf8'));
  const cut = await tools.runTool(context, 'measure_interface', {
    file: '1ubq.pdb', between: 'chain A and resi 71-76', and: 'chain A and resi 1-70',
  });
  const uncut = await tools.runTool(context, 'measure_interface', {
    file: '1ubq.pdb', between: 'chain A and resi 71-76', and: 'chain A and resi 1-70',
    skip_adjacent: 0,
  });
  check('and the peptide bond across the cut is excluded, not counted as packing',
        cut.skipped_adjacent > 0 && cut.closest_approach > 2 && uncut.closest_approach < 2,
        `${cut.skipped_adjacent} pairs skipped: closest ${cut.closest_approach} A, `
        + `and ${uncut.closest_approach} A if they are left in`);
  check('with both sides reported, which a chain-keyed answer could not do',
        Array.isArray(inside.contacting_residues.between)
        && Array.isArray(inside.contacting_residues.and)
        && inside.contacting_residues.between.length > 0,
        `${inside.contacting_residues.between.length} and `
        + `${inside.contacting_residues.and.length} residues`);

  // The motion of a part that is not a chain. `open` needs no axis, which is
  // what makes it the one that works here: a stretch of one chain has no
  // symmetry to measure an axis from.
  const modes = await tools.runTool(context, 'normal_modes', {
    file: 'closed.pdb', modes: 3, moving: 'chain A and resi 61-90',
  });
  check('normal_modes costs lifting a sub-chain part straight off',
        modes.joint.read_as === 'selection' && modes.joint.moving_nodes === 30
        && modes.joint.open_cost > 0,
        `${modes.joint.moving_nodes} nodes, open ${modes.joint.open_cost}`);
  // It had no axis here for want of symmetry to measure one from. The modes
  // can fit one when a mode has a hinge and describes this part's motion above
  // chance; for this latch none does (the best hinge axis agrees with its mode
  // at a cosine of 0.02, which is noise), so it still has no slide or turn --
  // and now says why, and where an axis to pass in comes from.
  check('and says why it has no slide or turn, rather than inventing an axis',
        modes.joint.slide_cost === null && modes.joint.axis === null
        && /no symmetry to measure/.test(modes.joint.note)
        && /no hinge axis the modes gave describes its motion/.test(modes.joint.note)
        && /above chance/.test(modes.joint.note),
        modes.joint.note.slice(-150));
  check('and every mode carries where it pivots and which way, as null when it has no hinge',
        modes.modes.every((m) => m.pivot_centroid === null || m.pivot_centroid.length === 3)
        && modes.modes.every((m) => m.hinge_axis === null || m.hinge_axis.direction.length === 3),
        modes.modes.map((m) => (m.hinge_axis ? m.hinge_axis.explained : 'none')).join(', '));
  const parted = await tools.runTool(context, 'normal_modes', {
    file: 'closed.pdb', modes: 2, parts: ['chain A and resi 1-60', 'chain A and resi 61-90'],
  });
  check('parts come through the browser tool, reported per mode the way per_chain is',
        parted.parts.length === 2
        && parted.modes.every((m) => Object.keys(m.per_part).length === 2),
        JSON.stringify(parted.modes[0].per_part));

  // A hinge inside one chain, through the browser tool: calmodulin's two lobes
  // and the helix between them, named as selections on the chain as it is.
  await campaign.writeFile('calmodulin.pdb',
    readFileSync(join(root, 'tools/fixtures/calmodulin-1cll.pdb'), 'utf8'));
  const swing = { fixed: 'resi 1-75', moving: 'resi 82-146', pivot: 'resi 76-81' };
  const hinged = await tools.runTool(context, 'normal_modes', {
    file: 'calmodulin.pdb', modes: 6, iterations: 140, hinge: swing,
  });
  check('a hinge comes through the browser tool: lobes and pivot read on the intact chain',
        hinged.hinge.fixed.nodes === 72 && hinged.hinge.moving.nodes === 65
        && hinged.chains.join() === 'A' && hinged.nodes === 144 && hinged.hinge.converged,
        JSON.stringify([hinged.hinge.fixed, hinged.hinge.moving]));
  check('with each mode\'s moves, deforms and own axis, and the requested motion counter-rotating',
        hinged.hinge.modes.length === 6
        && hinged.hinge.modes.slice(0, 3).every((m) => m.fixed.deforms < 0.01 && m.turn.direction.length === 3)
        && hinged.hinge.requested_motion.moving === 0.5 && hinged.hinge.requested_motion.fixed === -0.5,
        hinged.hinge.modes.slice(0, 3).map((m) => m.turn && m.turn.kind).join());
  check('and one mode is the bend: best overlap above 0.95, and that singles the axis out',
        hinged.hinge.requested.best_mode_overlap > 0.95 && /singles this axis out/.test(hinged.hinge.reads_as),
        hinged.hinge.reads_as.slice(0, 90));
  let wrongHinge = null;
  try {
    await tools.runTool(context, 'normal_modes', {
      file: 'calmodulin.pdb', hinge: { ...swing, moving: 'resi 70-146' },
    });
  } catch (error) { wrongHinge = error; }
  check('overlapping lobes are refused through the browser tool, as a tool error with the reason',
        wrongHinge instanceof tools.ToolError && /share \d+ residues/.test(wrongHinge.message),
        wrongHinge && wrongHinge.message.slice(0, 90));

  // The competition. Same groove is the arrangement the mechanism needs; the
  // far face is the finding that no affinity tuning can rescue.
  const good = await tools.runTool(context, 'site_competition', {
    file: 'closed.pdb', core: 'chain A and resi 1-60', latch: 'chain A and resi 61-90',
    open_file: 'key-in-groove.pdb', key: 'B', cutoff: 8,
  });
  check('site_competition sees a key in the latch groove as competing for it',
        good.groove_overlap.share_of_latch_site_the_key_also_touches > 0.9
        && /competing for one groove/.test(good.verdict),
        `overlap ${good.groove_overlap.share_of_latch_site_the_key_also_touches}`);
  check('and confirms both states describe the same core',
        good.same_core_in_both_states === true);

  const bad = await tools.runTool(context, 'site_competition', {
    file: 'closed.pdb', core: 'chain A and resi 1-60', latch: 'chain A and resi 61-90',
    open_file: 'key-far-side.pdb', key: 'B', cutoff: 8,
  });
  check('a key on the far face is not competing, whatever its affinity would be',
        bad.groove_overlap.share_of_latch_site_the_key_also_touches
        < good.groove_overlap.share_of_latch_site_the_key_also_touches
        && /not the same groove|not competing/.test(bad.verdict),
        `overlap ${bad.groove_overlap.share_of_latch_site_the_key_also_touches}`);

  // The refusals that keep it honest.
  check('and every answer carries what it did not compute',
        good.not_computed.length === 3
        && good.not_computed.some((line) => /free energy/.test(line))
        && good.not_computed.some((line) => /tether/.test(line)),
        `${good.not_computed.length} caveats`);
  const half = await tools.runTool(context, 'site_competition', {
    file: 'closed.pdb', core: 'chain A and resi 1-60', latch: 'chain A and resi 61-90',
    cutoff: 8,
  });
  check('the latch side alone is a legitimate question while the key is unbuilt',
        half.key === undefined && /the half that decides/.test(half.verdict),
        half.verdict.slice(0, 48));

  let overlapping = null;
  try {
    await tools.runTool(context, 'site_competition', {
      file: 'closed.pdb', core: 'chain A and resi 1-70', latch: 'chain A and resi 61-90',
    });
  } catch (error) { overlapping = error; }
  check('a core and a latch that share residues are refused',
        overlapping instanceof tools.ToolError && /cannot overlap/.test(overlapping.message),
        overlapping && overlapping.message.slice(0, 48));
}

// The same hinge the core suite uses: a 30-residue helix, and the same helix
// with its tail swung about a residue. Shared by the two sections below --
// `compare_states`, which reads two files, and `switch_evidence`, which reads
// predictions of one sequence against those two files.
const bent = (n, bendFrom, degrees) => {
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
};

section('two states, compared and drawn');
{
  const campaign = await freshCampaign();
  // Bent at 22 of 30, so two thirds of the chain holds still -- the shape a
  // latch has, as against the half-and-half hinge the core suite uses.
  await campaign.writeFile('closed.pdb', bent(30, 22, 0));
  await campaign.writeFile('open.pdb', bent(30, 22, 90));
  const context = contextFor(campaign);

  const held = await tools.runTool(context, 'compare_states', {
    file: 'closed.pdb', open_file: 'open.pdb', hold_still: 'resi 1-22',
  });
  check('compare_states superposes on the part named and measures the rest',
        held.rmsd_over_held < 0.01 && held.moves_most[0].moves > 10,
        `held rmsd ${held.rmsd_over_held}, ${held.moves_most[0].residue} moves `
        + `${held.moves_most[0].moves} A`);
  check('and calls a large motion against a still core a localised change',
        /what a mechanism looks like/.test(held.verdict), held.verdict.slice(0, 72));

  // The same two states without naming what holds still: the motion is smeared
  // over everything, and the verdict says so rather than reporting the same
  // displacement with no caveat.
  const smeared = await tools.runTool(context, 'compare_states', {
    file: 'closed.pdb', open_file: 'open.pdb',
  });
  check('and without that argument the motion is spread, which it says',
        smeared.rmsd_over_held > held.rmsd_over_held
        && /spread rather than localised/.test(smeared.verdict),
        `rmsd ${smeared.rmsd_over_held} against ${held.rmsd_over_held}`);

  // Two copies of one structure are two models of one conformation.
  const same = await tools.runTool(context, 'compare_states', {
    file: 'closed.pdb', open_file: 'closed.pdb',
  });
  check('two copies of one state are reported as no motion at all',
        /two models of one conformation/.test(same.verdict), same.verdict.slice(0, 48));

  check('and the straight-line path is costed rather than presented as physical',
        held.strain_at_midpoint.worst_departure > 1
        && /not conformations the protein passes through/.test(held.strain_at_midpoint.note),
        `${held.strain_at_midpoint.worst_departure} A off a 3.8 A bond`);

  let refused = null;
  try {
    await campaign.writeFile('other.pdb', bent(30, 15, 0).replace(/ ALA A/g, ' ALA Z'));
    await tools.runTool(context, 'compare_states',
                        { file: 'closed.pdb', open_file: 'other.pdb' });
  } catch (error) { refused = error; }
  check('two structures that share no numbering are refused, not compared',
        refused instanceof tools.ToolError && /nothing to morph between/.test(refused.message),
        refused && refused.message.slice(0, 48));

  // The check this section did not have, and the one the calcium-hinge campaign
  // needed: these two states ARE an imposed rotation -- the fixture above makes
  // the second by turning residues 22-30 of the first -- and until now the reply
  // read as a mechanism, because a mechanism is what it looks like.
  check('a part that moved without changing shape is reported as carried, with the angle',
        held.moving_part && held.moving_part.rigid
        && Math.abs(held.moving_part.rotation - 90) < 1,
        held.moving_part && `${held.moving_part.rotation} deg, fits itself to `
        + `${held.moving_part.fit_rmsd} A`);
  check('and the verdict refuses to read that angle as a stroke',
        /rigid-body turn of 90/.test(held.verdict)
        && /never evidence of a stroke/.test(held.verdict),
        held.verdict.slice(0, 96));
  check('and names the tool that would settle it instead',
        /switch_evidence/.test(held.verdict));
}

section('whether a switch switched');
{
  const campaign = await freshCampaign();
  await campaign.writeFile('closed.pdb', bent(40, 20, 0));
  await campaign.writeFile('open.pdb', bent(40, 20, 90));
  // Predictions: a few degrees off each endpoint is what a sequence reaching a
  // state looks like; the wrong endpoint entirely is what missing one looks like.
  await campaign.writeFile('pred-closed.pdb', bent(40, 20, 5));
  await campaign.writeFile('pred-open.pdb', bent(40, 20, 85));
  const context = contextFor(campaign);
  const states = [{ name: 'closed', file: 'closed.pdb' },
    { name: 'open', file: 'open.pdb' }];

  const both = await tools.runTool(context, 'switch_evidence', {
    states,
    predictions: [
      { condition: 'holo', expect: 'closed', file: 'pred-closed.pdb' },
      { condition: 'holo', expect: 'closed', file: 'closed.pdb' },
      { condition: 'apo', expect: 'open', file: 'pred-open.pdb' },
      { condition: 'apo', expect: 'open', file: 'open.pdb' },
    ],
  });
  check('a sequence that reaches both states scores the worse of the two',
        both.sc_rmsd_switch !== null && both.sc_rmsd_switch < 5
        && both.per_condition.holo.selects_expected
        && both.per_condition.apo.selects_expected,
        `worse state ${both.sc_rmsd_switch} A at TM ${both.sc_tm_switch}`);
  check('and even then it is called compatibility rather than a switch',
        /compatibility with both states rather than a switch/.test(both.verdict),
        both.verdict.slice(0, 80));
  check('and the free energy that decides which state is occupied is listed as not computed',
        both.not_computed.some((line) => /No free energy/.test(line)));
  check('and the predictor having no template input is said, not left to be assumed',
        both.not_computed.some((line) => /no template input/.test(line)));
  check('and a run with no control says the screen was never shown it can fail',
        /NO DECOY WAS GIVEN/.test(both.verdict));

  // The failure the calcium hinge actually had: confident in one state, nowhere
  // near the other. The campaign reported the good half.
  const lopsided = await tools.runTool(context, 'switch_evidence', {
    states,
    predictions: [
      { condition: 'holo', expect: 'closed', file: 'closed.pdb' },
      { condition: 'holo', expect: 'closed', file: 'pred-closed.pdb' },
      { condition: 'apo', expect: 'open', file: 'pred-closed.pdb' },
      { condition: 'apo', expect: 'open', file: 'closed.pdb' },
    ],
  });
  check('one state reached and the other missed scores the miss, not the hit',
        lopsided.sc_rmsd_switch > both.sc_rmsd_switch
        && lopsided.per_condition.holo.to_expected.rmsd < 1
        && !lopsided.per_condition.apo.reaches_expected,
        `worse state ${lopsided.sc_rmsd_switch} A while holo sits at `
        + `${lopsided.per_condition.holo.to_expected.rmsd} A`);
  check('and says it has NOT been shown to support both states',
        /has NOT been shown to support both states/.test(lopsided.verdict),
        lopsided.verdict.slice(0, 80));
  check('and that the condition selected the wrong state',
        !lopsided.per_condition.apo.selects_expected
        && /do not select the states they were designed to select/.test(lopsided.verdict));

  // A decoy that scores as well as the design: the screen cannot tell them apart.
  const controlled = await tools.runTool(context, 'switch_evidence', {
    states,
    predictions: [
      { condition: 'holo', expect: 'closed', file: 'closed.pdb' },
      { condition: 'apo', expect: 'open', file: 'open.pdb' },
    ],
    decoys: [
      { condition: 'holo', expect: 'closed', file: 'closed.pdb' },
      { condition: 'apo', expect: 'open', file: 'open.pdb' },
    ],
  });
  check('a decoy that scores as well as the design voids the result',
        controlled.decoy.beaten === false
        && /not a preference this sequence has/.test(controlled.verdict),
        `design ${controlled.sc_rmsd_switch} against decoy `
        + `${controlled.decoy.sc_rmsd_switch}`);

  const states_only = await tools.runTool(context, 'switch_evidence', {
    states,
    predictions: [{ condition: 'holo', expect: 'closed', file: 'closed.pdb' }],
    hold_still: 'resi 1-19',
  });
  check('a condition for only one state is a fold check and says so',
        /one-state fold check/.test(states_only.verdict), states_only.verdict.slice(0, 72));
  check('and with hold_still it reports that the two states are a rigid-body turn apart',
        states_only.states_differ.rigid_body_only === true
        && Math.abs(states_only.states_differ.rotation - 90) < 1,
        JSON.stringify(states_only.states_differ));

  for (const [why, args, pattern] of [
    ['one state is not a switch', { states: [states[0]], predictions: [] }, /two designed/],
    ['a prediction with no condition is refused',
      { states, predictions: [{ expect: 'closed', file: 'closed.pdb' }] }, /needs a `condition`/],
    ['a prediction expecting a state that does not exist is refused',
      { states, predictions: [{ condition: 'holo', expect: 'shut', file: 'closed.pdb' }] },
      /not one of the states/],
    ['and no predictions at all is refused rather than answered',
      { states, predictions: [] }, /predicted FROM THE DESIGNED SEQUENCE/],
  ]) {
    let error = null;
    try { await tools.runTool(context, 'switch_evidence', args); } catch (e) { error = e; }
    check(why, error instanceof tools.ToolError && pattern.test(error.message),
          error && error.message.slice(0, 64));
  }

  await campaign.writeFile('same.pdb', bent(40, 20, 0));
  const twice = await tools.runTool(context, 'switch_evidence', {
    states: [{ name: 'closed', file: 'closed.pdb' }, { name: 'open', file: 'same.pdb' }],
    predictions: [{ condition: 'holo', expect: 'closed', file: 'closed.pdb' }],
  });
  check('two names for one structure is not two states',
        /the same structure/.test(twice.verdict), twice.verdict.slice(0, 64));
}

section('the model menu cannot hide a new model');
{
  // The browser's copy of the sorting has to agree with llm.py's, because the
  // hosted agent builds its menu from this one and the server builds its from
  // that one. Two products otherwise.
  const every = [
    'gpt-4.1', 'gpt-5.1', 'gpt-5.6-sol', 'gpt-6-sol', 'o3',
    'whisper-1', 'tts-1-hd', 'sora-2', 'gpt-image-2', 'gpt-realtime',
    'text-embedding-3-large', 'gpt-3.5-turbo-instruct',
    'gpt-6-live-preview', 'aurora-olive', 'aurora-1',
  ];
  const { agents, others } = llm.sortedModels(every);

  check('a word inside another word is not a match',
        agents.includes('aurora-olive'), 'still matched as a substring');
  check('a family with no version in its name sorts first, not last',
        agents[0] === 'aurora-1', agents.slice(0, 3).join(', '));
  check('the newest versioned model comes before the one it replaced',
        agents.indexOf('gpt-6-sol') < agents.indexOf('gpt-5.6-sol'),
        agents.join(', '));
  check('the o-series stays below the gpt line',
        agents.indexOf('o3') > agents.indexOf('gpt-4.1'), `${agents.indexOf('o3')}`);

  // The one that matters: nothing is dropped. A model the name-matching calls
  // a non-agent is sorted out of the way, not hidden, so being wrong about a
  // name costs an ordering rather than a model.
  check('a flagship with a banned word in its id is still reachable',
        [...agents, ...others].includes('gpt-6-live-preview'), 'dropped entirely');
  check('and the real non-agents are sorted out of the way',
        ['whisper-1', 'tts-1-hd', 'sora-2', 'gpt-image-2', 'gpt-realtime']
          .every((name) => others.includes(name)), others.join(', '));
  check('with every model the key has in one list or the other',
        new Set([...agents, ...others]).size === new Set(every).size,
        `${agents.length} + ${others.length} of ${new Set(every).size}`);
}

section('a scan that would mean nothing is refused');
{
  const campaign = await freshCampaign();
  await campaign.writeFile('ring.pdb', RING);
  const context = contextFor(campaign);
  let refused = null;
  try {
    await tools.runTool(context, 'scan_landscape',
                        { file: 'ring.pdb', rotor: ['A'], axle: ['B'] });
  } catch (error) { refused = error; }
  check('a single subunit against another is not a motor',
        refused instanceof tools.ToolError
        && refused.message.includes('arbitrary line'), refused && refused.message.slice(0, 40));

  let noRosetta = null;
  try {
    await tools.runTool(context, 'scan_landscape',
                        { file: 'ring.pdb', rotor: ['A'], axle: ['B'],
                          backend: 'rosetta', force: true });
  } catch (error) { noRosetta = error; }
  check('and rosetta is refused as unreachable rather than uninstalled',
        noRosetta instanceof tools.ToolError && noRosetta.message.includes('browser'));

  const backends = await tools.runTool(context, 'landscape_backends', {});
  check('landscape_backends says energetic scoring needs the local build',
        backends.backends[1].available === false
        && backends.backends[1].why.includes('setup-rosetta'));
}

section('relax and energy cannot be run out here, and the page says so');
{
  const campaign = await freshCampaign();
  const context = contextFor(campaign);
  const long = [...tools.TOOLS.values()].filter((t) => t.cost === 'long').map((t) => t.name);
  // `fastdesign` joined them on 27 Dec 2026: the same kind of cost (minutes of somebody's
  // own computer, never money) with a different engine. Its own section is below.
  check('the three tools are in the table as the long kind',
        long.join(',') === 'relax_structure,structure_energy,fastdesign', long.join(', '));
  check('and the long kind is not the money kind: the gate that asks about spending is not theirs',
        !long.some((name) => [...tools.TOOLS.values()].find((t) => t.name === name).cost === 'gpu'));
  for (const [name, args] of [
    ['relax_structure', { file: 'ring.pdb' }],
    ['structure_energy', { file: 'ring.pdb' }],
    // The long form, with the approval already given: still not a thing a browser can run.
    ['relax_structure', { file: 'ring.pdb', max_minutes: 30 }],
  ]) {
    context.approved = new Set([tools.approvalKey(name, args)]);
    let refused = null;
    try { await tools.runTool(context, name, args); } catch (error) { refused = error; }
    check(`${name} is refused as unreachable from a browser, not asked about`,
          refused instanceof tools.ToolError && !(refused instanceof tools.NeedsApproval)
          && refused.message.includes('web browser'), refused && refused.message.slice(0, 50));
    check(`${name}: and the refusal says nothing was relaxed or measured`,
          refused && refused.message.includes('Nothing was relaxed and no energy was measured'));
    check(`${name}: names the repository and the way out`,
          refused && refused.message.includes('`simulations`')
          && refused.message.includes('python3 -m proteincad'));
    check(`${name}: and forbids standing a geometric number in its place`,
          refused && refused.message.includes('do not put a geometric'));
  }
  check('the page does not ask for approval of a long run it cannot make',
        tools.costOf(context, 'relax_structure', { file: 'ring.pdb', max_minutes: 30 }) === 'long');
}

/* ------------------------------------------- Rosetta FastDesign is the server's

   `fastdesign` is PyRosetta on a CPU: a 1.5 GB compiled extension, so a tab cannot
   reach it however it is installed. It is in this agent's table because the tool list
   is ONE list exported from the Python, and out here it refuses by name.

   The install command in that refusal is lifted out of proteincad/rosetta_design.py
   and compared, because the two agents must not tell somebody two different ways to
   install the same thing -- and because a refusal that names no way out is a tool the
   model retries. There is no browser stand-in for a design, which is the other half
   of what the refusal has to say: a sequence invented out here would read exactly
   like one Rosetta chose.                                                           */

section('fastdesign runs on the server, and the page says so');
{
  const campaign = await freshCampaign();
  const context = contextFor(campaign);
  const entry = TABLE.tools.find((t) => t.name === 'fastdesign');
  check('fastdesign is exported, as the long kind, and the page has a body',
        Boolean(entry) && entry.cost === 'long' && tools.TOOLS.has('fastdesign'),
        entry && entry.cost);
  check('a file and the positions to design are both required',
        entry.parameters.required.join(',') === 'file,designable');
  check('the four position sets and the three settings are what it takes, and no others',
        Object.keys(entry.parameters.properties).join(',')
          === 'file,designable,held,repack_only,coordinate_constrain,chain,cycles,accept_long',
        Object.keys(entry.parameters.properties).join(','));
  const manual = MANUAL(entry);
  check('the description says the score drop is the relax, with the numbers that show it',
        /-251 and -301 REU/.test(entry.description)
        && /no design at all/.test(entry.description));
  check('and that ref2015 is not a free energy, a Kd or a ddG',
        /not a free energy, not a Kd, not a ddG/.test(entry.description));
  check('and that nothing in it predicts switching, and the sequence is unvalidated',
        /predicts switching/.test(entry.description)
        && /unvalidated until a fold check/.test(entry.description));
  check('the long form is in the design manual, with the constraint measurement in it',
        /2\.494 A unconstrained, 0\.135 A constrained/.test(manual)
        && /fixed_max_chi_change` is 0\.0 degrees/.test(manual));
  check('and the manual says what holding POSITION needs, which `held` does not do',
        /builds coordinates along the fold tree/.test(manual));

  // The refusal, with the approval already given: still not a thing a browser can run.
  const args = { file: 'ring.pdb', designable: 'A:11' };
  context.approved = new Set([tools.approvalKey('fastdesign', args)]);
  let refused = null;
  try { await tools.runTool(context, 'fastdesign', args); } catch (error) { refused = error; }
  check('it is refused as unreachable from a browser, not asked about',
        refused instanceof tools.ToolError && !(refused instanceof tools.NeedsApproval)
        && refused.message.includes('web browser'), refused && refused.message.slice(0, 50));
  check('and as unreachable rather than uninstalled, which is a different problem',
        refused.message.includes('not a matter of it being uninstalled'));
  check('it names where this runs instead',
        refused.message.includes('python3 -m proteincad'));
  // Word for word: the command comes out of the Python module, not out of this file.
  // Adjacent string literals joined first: Python wraps a long sentence across lines,
  // so a phrase can be split between two quoted pieces of the same sentence.
  const designPy = readFileSync(join(root, 'proteincad/rosetta_design.py'), 'utf8')
    .replace(/"\s*\n\s*"/g, '');
  const command = (designPy.match(/is one command: (`[^`]+`)/) || [])[1];
  check('and the install command is word for word the one the Python module gives',
        Boolean(command) && refused.message.includes(command), command);
  check('both agents say no sequence comes back while it is absent',
        designPy.includes('no sequence is returned')
        && refused.message.includes('no sequence is returned'));
  check('and nothing is put in its place, geometric or otherwise',
        refused.message.includes('Nothing was designed')
        && refused.message.includes('do not put a geometric'));
  check('it says what this browser CAN do towards the same end',
        ['soften_interface', 'segment_stability', 'fold_design']
          .every((name) => refused.message.includes(name) && tools.TOOLS.has(name)));
  check('the page does not ask for approval of a long run it cannot make',
        tools.costOf(context, 'fastdesign', args) === 'long');
}

section('the GPU cannot be driven by hand out here');
{
  const campaign = await freshCampaign();
  const context = contextFor(campaign);
  for (const name of ['gpu_start', 'gpu_stop']) {
    let refused = null;
    try { await tools.runTool(context, name, {}); } catch (error) { refused = error; }
    check(`${name} explains itself rather than failing`,
          refused instanceof tools.ToolError && refused.message.includes('idle timer'));
  }
  const state = await tools.runTool(context, 'gpu_status', {});
  check('gpu_status still answers, so a plan can be made around it',
        state.controls === false);
  check('and says what `absent` can mean, since the model reading it was not there for the history',
        /either not published/.test(state.note) && /models\[\]\.availability/.test(state.note)
        && /ligandmpnn_status/.test(state.note), state.note.slice(60, 200));

  // What the machine says about LigandMPNN is passed through whole, not summarised.
  const said = { state: 'ready', controls: false, models: [{ id: 'ligandmpnn', state: 'absent',
    availability: 'not_published', note: 'run build.sh weights ligandmpnn' }],
  ligandmpnn_status: { state: 'not_published', why: 'run build.sh weights ligandmpnn' } };
  const passing = contextFor(campaign, { ...fakeApi(), async gpu() { return said; } });
  const through = await tools.runTool(passing, 'gpu_status', {});
  check('the per-model word and the LigandMPNN verdict reach the agent as the API sent them',
        through.models[0].availability === 'not_published'
        && through.ligandmpnn_status.state === 'not_published', JSON.stringify(through.ligandmpnn_status));

  // The deployment in `fakeApi` has one shape of machine, so the cardless
  // tool must say so rather than reporting a missing feature.
  let noFleet = null;
  context.approved.add(tools.approvalKey('cpu_start', {}));
  try { await tools.runTool(context, 'cpu_start', {}); } catch (error) { noFleet = error; }
  check('cpu_start on a deployment with no cardless fleet says what there is instead',
        noFleet instanceof tools.ToolError
        && noFleet.message.includes('no machine without a GPU'),
        noFleet && noFleet.message.slice(0, 60));
}

section('the machine with no card in it, which the agent may start');
{
  // Approved up front: `cpu_start` costs money like every other start, and
  // the gate is checked by its own section above.
  const campaign = await freshCampaign();
  const machine = {
    state: 'gone',
    controls: false,
    cpu: {
      state: 'gone',
      types: [{ id: 'c7i.2xlarge', vcpus: 8, usd_per_hour: 0.357, help: 'eight cores' },
              { id: 'c7i.4xlarge', vcpus: 16, usd_per_hour: 0.714, help: 'sixteen' }],
      default_type: 'c7i.2xlarge',
    },
  };
  const started = [];
  const api = {
    ...fakeApi(),
    async gpu() { return machine; },
    async startMachine(type) {
      started.push(type);
      return { ...machine, cpu: { ...machine.cpu, state: 'booting', type } };
    },
  };
  const context = contextFor(campaign, api);
  context.approved.add(tools.approvalKey('cpu_start', {}));
  context.approved.add(tools.approvalKey('cpu_start', { type: 'c7i.4xlarge' }));
  context.approved.add(tools.approvalKey('cpu_start', { type: 'g6.xlarge' }));

  const answer = await tools.runTool(context, 'cpu_start', {});
  check('starting one with no size named takes the cheapest offered',
        started.join(',') === 'c7i.2xlarge', started.join(','));
  check('and the answer is the machine that is coming up, not the card',
        answer.state === 'booting' && answer.type === 'c7i.2xlarge',
        `${answer.state} ${answer.type}`);
  check('with a note saying queued scores need no resubmitting',
        answer.note.includes('nothing has to be resubmitted'));

  await tools.runTool(context, 'cpu_start', { type: 'c7i.4xlarge' });
  check('a size that is offered is the one started', started[1] === 'c7i.4xlarge');

  let wrong = null;
  try {
    await tools.runTool(context, 'cpu_start', { type: 'g6.xlarge' });
  } catch (error) { wrong = error; }
  check('a card is not startable through this tool, and the refusal lists what is',
        wrong instanceof tools.ToolError && wrong.message.includes('c7i.2xlarge'),
        wrong && wrong.message.slice(0, 60));
  check('and nothing was started by the attempt', started.length === 2,
        started.join(','));

  machine.cpu.state = 'ready';
  const already = await tools.runTool(context, 'cpu_start', {});
  check('one that is already up is not joined by a second, and says so',
        started.length === 2 && already.note.includes('nothing was started'),
        already.note.slice(0, 50));

  const reported = await tools.runTool(context, 'gpu_status', {});
  check('gpu_status mentions the cardless machine and what it is for',
        reported.note.includes('no GPU in it') && reported.note.includes('stage three'),
        reported.note.slice(-90));
  check('and says a card is the faster, cheaper place for a site score',
        reported.note.includes('faster and cheaper'));
}

// An engine can be unavailable for two unrelated reasons and this note used to
// assert the remedy for one of them: "retire it and start a different card".
// That is right for a card too old for an engine and wrong for a model image
// that does not have the engine at all -- no card and no retire replaces an
// image. The first RFdiffusionAA job failed on exactly that, and nothing in
// the reply it got said which kind of problem it was.
section('an engine the machine cannot run, for whichever of the two reasons');
{
  const campaign = await freshCampaign();
  const context = contextFor(campaign, {
    ...fakeApi(),
    async gpu() {
      return {
        state: 'ready',
        gpu: 'g6.xlarge',
        image_build: '0123456789ab',
        stale_image: true,
        gpu_cannot_run: {
          rfdiffusion_aa: 'the model image on this machine cannot run RFdiffusionAA. '
            + 'Replace it with `deploy/aws/worker/build.sh image`.',
        },
      };
    },
  });
  const said = await tools.runTool(context, 'gpu_status', {});
  check('the blocked engine is named', said.note.includes('rfdiffusion_aa'),
        said.note.slice(0, 80));
  check('and the agent is sent to the reason rather than given a remedy',
        said.note.includes('gpu_cannot_run') && said.note.includes('do not have the same'),
        said.note.slice(0, 120));
  check('which says a rebuild is a rebuild, not another card',
        said.note.includes('rebuild') && said.note.includes('no retire will fix'),
        said.note.slice(0, 160));
  check('the sentence itself travels, so it can be quoted',
        said.gpu_cannot_run.rfdiffusion_aa.includes('build.sh image'));
  check('and the image it is running is there to quote beside it',
        said.image_build === '0123456789ab' && said.stale_image === true,
        String(said.image_build));
}

section('a campaign survives being closed mid-call');
{
  const campaign = await freshCampaign('design a real rotor');
  await campaign.append({ type: 'call', call_id: 'x', name: 'measure_structure',
                          arguments: { file: 'gone.pdb' } });
  const agent = new loop.Agent(campaign, contextFor(campaign), fakeModel([{ text: 'hi' }]),
                               INSTRUCTIONS);
  const items = await agent.transcript();
  const last = items[items.length - 1];
  check('a call with no result is answered rather than left dangling',
        last.type === 'function_call_output' && last.output.includes('tab was closed'));
  check('so the next request is valid',
        items.filter((i) => i.type === 'function_call').length
        === items.filter((i) => i.type === 'function_call_output').length);
}

section('the expired thread is replayed, not lost');
{
  const campaign = await freshCampaign('design a real rotor');
  campaign.state.response_id = 'resp-old';
  // Something to say, or the turn ends before the model is ever asked.
  campaign.state.unsent = [llm.userMessage('carry on')];
  await campaign.save();
  let first = true;
  const model = {
    settings: new llm.Settings({}),
    configured: true,
    whyNot: () => '',
    seen: [],
    async respond(request) {
      this.seen.push(request);
      if (first) { first = false; throw new llm.LlmThreadGone('that response has expired'); }
      return { id: 'resp-2', text: 'carrying on', calls: [], searches: 0,
               usage: { input: 1, output: 1, total: 2, cached: 0, reasoning: 0 },
               stored: true, status: 'completed', truncated: false, why_incomplete: '' };
    },
  };
  const agent = new loop.Agent(campaign, contextFor(campaign), model, INSTRUCTIONS);
  await agent.run();
  check('an expired thread is not an error', campaign.state.status === 'idle');
  check('and the second attempt sent the whole record',
        model.seen[1].items.length > 0 && model.seen[1].previousId === '');
}

section('Stop holds while the model is still answering');
{
  const until = async (done) => {
    for (let i = 0; i < 300 && !done(); i += 1) await new Promise((r) => setTimeout(r, 10));
    return done();
  };
  const usage = { input: 1, output: 1, total: 2, cached: 0, reasoning: 0 };

  // A request that is aborted, the way the real transport does it.
  {
    const campaign = await freshCampaign('a model that never answers');
    campaign.state.unsent = [llm.userMessage('go')];
    await campaign.save();
    const model = {
      settings: new llm.Settings({}), configured: true, whyNot: () => '',
      respond({ signal }) {
        return new Promise((resolve, reject) => {
          signal.addEventListener('abort', () => reject(new llm.LlmError('the campaign was stopped')));
        });
      },
    };
    const agent = new loop.Agent(campaign, contextFor(campaign), model, INSTRUCTIONS);
    const running = agent.run();
    check('the model call is in flight', await until(() => campaign.state.status === 'thinking'),
          campaign.state.status);
    agent.stop();
    await campaign.cancel();
    await running;
    const types = (await campaign.events()).map((event) => event.type);
    check('an aborted call leaves the campaign stopped, not failed',
          campaign.state.status === 'cancelled' && !campaign.state.error
          && !types.includes('failed'), `${campaign.state.status} ${types}`);
    check('and what the turn took off the queue is back on it',
          campaign.state.unsent.length === 1, JSON.stringify(campaign.state.unsent));
  }

  // A reply that arrives anyway, because the model did not look at the signal.
  {
    const campaign = await freshCampaign('a model that answers late');
    campaign.state.unsent = [llm.userMessage('go')];
    await campaign.save();
    let release;
    const late = new Promise((resolve) => { release = resolve; });
    let asked = 0;
    const model = {
      settings: new llm.Settings({}), configured: true, whyNot: () => '',
      async respond() {
        asked += 1;
        await late;
        return { id: 'resp-late', text: '', searches: 0, usage, stored: true,
                 status: 'completed', truncated: false, why_incomplete: '',
                 calls: [{ call_id: 'c1', name: 'list_library', arguments: '{}' }] };
      },
    };
    const agent = new loop.Agent(campaign, contextFor(campaign), model, INSTRUCTIONS);
    const running = agent.run();
    await until(() => asked === 1);
    agent.stop();
    await campaign.cancel();
    release();
    await running;
    const types = (await campaign.events()).map((event) => event.type);
    check('a late reply does not undo the stop',
          campaign.state.status === 'cancelled' && campaign.cancelled, campaign.state.status);
    check('its tool calls were not run, and it was not asked again',
          !types.includes('call') && asked === 1 && !(campaign.state.batch || []).length,
          `${types} asked ${asked}`);
    check('the turn it spent is not counted', campaign.state.spent.turns === 0,
          String(campaign.state.spent.turns));
  }
}

section('two accounts on one browser do not see each other');
{
  const mine = await store.Campaign.create('user-1', 'mine');
  const yours = await store.Campaign.create('user-2', 'yours');
  await mine.writeFile('secret.pdb', RING);
  const theirs = await store.Campaign.list('user-2');
  check('a campaign is keyed by who owns it',
        theirs.every((row) => row.id !== mine.id), `${theirs.length} for user-2`);
  check('and the workspace goes with it',
        (await yours.readFile('secret.pdb')) === null);
}

section('the transcript the Messages API gets is legal');
{
  const items = [
    llm.assistantMessage('I will start by opening it'),
    llm.userMessage('go ahead'),
    llm.functionCall('c1', 'measure_structure', '{"file":"a.pdb"}'),
    llm.functionOutput('c1', '{"atoms":10}'),
  ];
  const turns = llm.toMessages(items);
  check('it does not start with the assistant', turns[0].role === 'user');
  check('a tool result is a user turn',
        turns[turns.length - 1].content.some((b) => b.type === 'tool_result'));
  check('and consecutive blocks of one role merged',
        turns.every((turn, i) => i === 0 || turn.role !== turns[i - 1].role));
}

/* ------------------------------------------------------------------ claude */

// A Messages endpoint that streams what each check tells it to: a reply with
// `content`, or `{ refuse: [status, message] }`.
function fakeClaude(script) {
  const seen = [];
  const stream = (turn, number) => {
    let out = '';
    const send = (type, data) => {
      out += `event: ${type}\ndata: ${JSON.stringify({ type, ...data })}\n\n`;
    };
    send('message_start', { message: {
      id: `msg_${number}`, role: 'assistant', content: [],
      usage: { input_tokens: 10, cache_read_input_tokens: 900, output_tokens: 1 } } });
    turn.content.forEach((block, index) => {
      const start = { ...block };
      const deltas = [];
      if (block.type === 'text') {
        start.text = '';
        const half = Math.floor(block.text.length / 2);
        deltas.push({ type: 'text_delta', text: block.text.slice(0, half) },
                    { type: 'text_delta', text: block.text.slice(half) });
      } else if (block.type === 'thinking') {
        Object.assign(start, { thinking: '', signature: '' });
        deltas.push({ type: 'thinking_delta', thinking: block.thinking },
                    { type: 'signature_delta', signature: block.signature });
      } else if (block.type === 'tool_use' || block.type === 'server_tool_use') {
        start.input = {};
        const written = JSON.stringify(block.input);
        deltas.push({ type: 'input_json_delta', partial_json: written.slice(0, 5) },
                    { type: 'input_json_delta', partial_json: written.slice(5) });
      }
      send('content_block_start', { index, content_block: start });
      for (const delta of deltas) send('content_block_delta', { index, delta });
      send('content_block_stop', { index });
    });
    if (!turn.cut) {
      send('message_delta', { delta: { stop_reason: turn.stop_reason || 'end_turn',
                                       stop_details: turn.stop_details || null },
                              usage: { output_tokens: 40 } });
      send('message_stop', {});
    }
    return out;
  };
  // Cut into pieces that split lines and events, as a network does.
  const chunked = (text) => new ReadableStream({
    start(controller) {
      const bytes = new TextEncoder().encode(text);
      for (let at = 0; at < bytes.length; at += 37) controller.enqueue(bytes.slice(at, at + 37));
      controller.close();
    },
  });
  const fetch = async (url, options) => {
    seen.push({ url: String(url), headers: options.headers,
                body: options.body ? JSON.parse(options.body) : null });
    if (options.method === 'GET') {
      if (String(url).includes('/models/')) {
        return new Response('{"error":{"message":"not found"}}', { status: 404 });
      }
      return new Response(JSON.stringify({ data: [
        { id: 'claude-sonnet-5-5' }, { id: 'claude-opus-5-5' }] }),
        { headers: { 'content-type': 'application/json' } });
    }
    const turn = script.shift() || { content: [{ type: 'text', text: '(ran out)' }] };
    if (turn.refuse) {
      return new Response(JSON.stringify({ error: { message: turn.refuse[1] } }),
                          { status: turn.refuse[0] });
    }
    return new Response(chunked(stream(turn, seen.length)),
                        { headers: { 'content-type': 'text/event-stream' } });
  };
  return { fetch, seen };
}

async function withClaude(script, work, options = {}) {
  const fake = fakeClaude(script);
  const real = globalThis.fetch;
  globalThis.fetch = fake.fetch;
  try {
    await work(fake, llm.buildModel({ model: 'claude-opus-5-5', ...options }, 'sk-ant-test'));
  } finally {
    globalThis.fetch = real;
  }
}

const THOUGHT = { type: 'thinking', thinking: '', signature: 'sig-1' };
const SAID = { type: 'thinking', thinking: 'Looking first.', signature: 'sig-2' };

section('claude is asked the way its current models expect');
await withClaude([{ content: [THOUGHT, SAID, { type: 'text', text: 'Starting.' },
  { type: 'tool_use', id: 'tu_1', name: 'list_files', input: { a: 1 } }],
  stop_reason: 'tool_use' }], async (fake, model) => {
  const reply = await model.respond({ instructions: 'I', tools: tools.schemas(),
                                      items: [llm.userMessage('go')] });
  const [{ body, headers }] = fake.seen;
  check('adaptive thinking, and no token budget',
        body.thinking.type === 'adaptive' && body.thinking.budget_tokens === undefined);
  check('effort where the API reads it', body.output_config.effort === 'high');
  check('streamed, with a fallback for a declined turn',
        body.stream === true && body.fallbacks === 'default'
        && headers['anthropic-beta'].includes(llm.FALLBACK_BETA));
  check('cached at three points',
        body.cache_control && body.system[0].cache_control.ttl === '1h'
        && body.tools.some((t) => t.cache_control));
  check('a reply cut anywhere across the wire is put back together',
        reply.text === 'Starting.' && reply.calls[0].arguments === '{"a":1}'
        && reply.updates[0] === 'Looking first.', JSON.stringify([reply.text, reply.updates]));
  check('with the signatures kept for next time',
        reply.thread.messages[1].content.filter((b) => b.signature).length === 2);
});

section('the web tools, newer first, and what a refusal costs');
await withClaude([{ content: [{ type: 'text', text: 'ok' }] }], async (fake, model) => {
  await model.respond({ instructions: 'I', tools: tools.schemas(), items: [llm.userMessage('go')] });
  const kinds = fake.seen[0].body.tools.map((t) => t.type).filter((t) => /^web_/.test(t));
  check('search is asked for by its current type, and fetching is off unless asked for',
        kinds.join() === llm.WEB_SEARCH, kinds.join());
  check('a page costs its length in input tokens on every later turn, so the default is the cheap one',
        new llm.Settings({}).webFetch === false);
});
await withClaude([{ content: [{ type: 'text', text: 'ok' }] }], async (fake, model) => {
  await model.respond({ instructions: 'I', tools: tools.schemas(), items: [llm.userMessage('go')] });
  const wanted = fake.seen[0].body.tools.filter((t) => /^web_/.test(t.type));
  const fetch = wanted[wanted.length - 1];
  check('asked for, fetch uses its current type',
        wanted.map((t) => t.type).join() === [llm.WEB_SEARCH, llm.WEB_FETCH].join());
  check('and is capped: fetches per request, and tokens of any one page',
        fetch.max_uses === llm.WEB_FETCH_MAX_USES
          && fetch.max_content_tokens === llm.WEB_FETCH_MAX_TOKENS
          && fetch.max_content_tokens > 0 && fetch.max_content_tokens <= 8000, JSON.stringify(fetch));
}, { webFetch: true });
await withClaude([
  { refuse: [400, "tools.58: Input tag 'web_search_20260318' found using 'type' does not match "
                  + 'any of the expected tags'] },
  { refuse: [400, 'tools.59.web_fetch_20260318: this tool is not available for this model'] },
  { content: [{ type: 'text', text: 'ok' }] },
], async (fake, model) => {
  const reply = await model.respond({ instructions: 'I', tools: tools.schemas(),
                                      items: [llm.userMessage('go')] });
  const last = fake.seen[fake.seen.length - 1].body.tools
    .map((t) => t.type).filter((t) => /^web_/.test(t));
  check('a model that refuses the newer search is moved to the older, not left without',
        reply.text === 'ok' && last.join() === llm.WEB_SEARCH_BASIC, last.join());
  check('and one that refuses fetching loses only that',
        model.settings.dropped.join() === 'web_search_dynamic,web_fetch',
        model.settings.dropped.join());
}, { webFetch: true });

section('what goes wrong with claude');
await withClaude([{ refuse: [400, 'messages.1: thinking blocks cannot be modified'] }],
  async (fake, model) => {
    const held = { id: 'm', messages: llm.toMessages([llm.userMessage('x')]) };
    let gone = false;
    try {
      await model.respond({ instructions: 'I', tools: [], previousId: 'm', thread: held,
                            items: [llm.userMessage('y')] });
    } catch (error) { gone = error instanceof llm.LlmThreadGone; }
    check('a thread the API will not take is replayed, and nothing is switched off',
          gone && model.settings.dropped.length === 0 && fake.seen.length === 1);
  });
await withClaude([{ content: [], stop_reason: 'refusal', stop_details: { category: 'bio' } }],
  async (fake, model) => {
    let said = '';
    try {
      await model.respond({ instructions: 'I', tools: [], items: [llm.userMessage('x')] });
    } catch (error) { said = error.message; }
    check('a refusal says so', /declined this request \(bio/.test(said), said.slice(0, 60));
  });
await withClaude([
  { content: [{ type: 'server_tool_use', id: 's', name: 'web_search', input: {} }],
    stop_reason: 'pause_turn' },
  { content: [{ type: 'web_search_tool_result', tool_use_id: 's', content: [] },
              { type: 'text', text: 'Found.' }] },
], async (fake, model) => {
  const reply = await model.respond({ instructions: 'I', tools: tools.schemas(),
                                      items: [llm.userMessage('x')] });
  check('a paused search is resumed and read as one turn',
        fake.seen.length === 2 && reply.text === 'Found.' && reply.searches === 1);
});
await withClaude([{ content: [{ type: 'text', text: 'half' }], cut: true },
                  { content: [{ type: 'text', text: 'whole' }] }], async (fake, model) => {
  const reply = await model.respond({ instructions: 'I', tools: [],
                                      items: [llm.userMessage('x')] });
  check('a stream that stops early is asked for again',
        reply.text === 'whole' && fake.seen.length === 2);
});
await withClaude([], async (fake, model) => {
  const verdict = await model.check();
  check('the whole model list is asked for, in the order given',
        fake.seen[0].url.endsWith('/models?limit=1000') && verdict.ok
        && verdict.models[0] === 'claude-sonnet-5-5');
});

section('a whole campaign on claude, in the browser');
await withClaude([
  { content: [THOUGHT, SAID, { type: 'tool_use', id: 'tu_1', name: 'list_files', input: {} }],
    stop_reason: 'tool_use' },
  { content: [{ type: 'text', text: 'Nothing there yet.' }] },
  { content: [{ type: 'text', text: 'Still nothing.' }] },
], async (fake, model) => {
  const campaign = await freshCampaign('what is in the workspace');
  await campaign.writeFile('kept.pdb', RING);
  await new loop.Agent(campaign, contextFor(campaign), model, INSTRUCTIONS).run();
  check('it finishes', campaign.state.status === 'idle', campaign.state.error || '');
  const events = await campaign.events(0, 100);
  check('the progress update is in the record', events.some((e) => e.type === 'update'));
  const listed = (await campaign.listFiles()).map((f) => f.name);
  check('the conversation is stored, but is not a file in the workspace',
        Boolean(await campaign.loadThread()) && listed.join() === 'kept.pdb', listed.join());
  check('and is not in what the panel polls',
        !JSON.stringify(campaign.toDict()).includes('sig-1'));

  campaign.state.unsent = [llm.userMessage('and now?')];
  await new loop.Agent(campaign, contextFor(campaign), model, INSTRUCTIONS).run();
  const sent = fake.seen[2].body.messages;
  check('a follow-up continues the same conversation',
        sent.length === 5 && sent[1].content[0].signature === 'sig-1', `${sent.length} turns`);

  campaign.state.batch = [{ call_id: 'c', name: 'x', arguments: '{}', output: '{}' }];
  campaign.state.unsent = [llm.userMessage('also this')];
  await new loop.Agent(campaign, contextFor(campaign), model, INSTRUCTIONS).finishBatch();
  check('a message sent while a tool ran is not overwritten by its result',
        campaign.state.unsent.map((i) => i.type).join() === 'function_call_output,message');
});

/* ------------------------------------------------------- earlier campaigns */

// The browser agent's half of `test_earlier_campaigns` in check_agent.py: the
// same campaigns, the same questions, the same answers, against the real
// store and the real `BrowserAgent` methods that feed the tools.

section('earlier campaigns can be found, read and built on');
{
  const { BrowserAgent } = await import('../web/src/agent/browser.js');
  const owner = 'user-earlier';
  const agent = new BrowserAgent({ owner, hosted: true });
  await agent.ready;

  const axle = RING;
  const other = `REMARK a different structure under the same name\n${RING}`;
  const made = async (goal) => {
    const campaign = await store.Campaign.create(owner, goal);
    await campaign.append({ type: 'goal', text: goal });
    return campaign;
  };
  const first = await made('design a rotor -- mock dry run');
  await first.writeFile('ring_scratch.pdb', axle);
  await first.addArtifact('rotor_c4_UNSEQUENCED.pdb', axle, {
    job: 7, design: 2, atoms: 54, source: 'ring_scratch.pdb',
    note: 'Diagnostic backbone only: no sequence, not a motor.', metrics: { chains: 2 } });
  await first.addNote('dead-end', 'the pore closes up at 8 A, so the ring is too tight');
  first.state.jobs = [7];
  await first.save();
  await first.append({ type: 'message', role: 'assistant', text: 'It did not work: the pore is shut.' });
  await new Promise((resolve) => setTimeout(resolve, 5));

  const second = await made('a second try -- mock dry run');
  await second.writeFile('rotor_c4_UNSEQUENCED.pdb', other);
  await second.writeFile('only_here.pdb', other);
  await new Promise((resolve) => setTimeout(resolve, 5));

  const third = await made('build on the rotor from last time -- mock dry run');
  const context = {
    ...contextFor(third),
    earlier: () => agent.earlier(third),
    borrow: (id, file, kind) => agent.borrow(id, file, kind),
    lastWords: (id) => agent.lastWords(id),
  };
  const run = (tool, args = {}) => tools.runTool(context, tool, args);
  const refused = async (tool, args) => {
    try { await run(tool, args); } catch (error) { return String(error.message); }
    return '';
  };

  // -- finding one
  const overview = await run('list_campaigns');
  const ids = overview.campaigns.map((row) => row.campaign);
  check('the earlier campaigns are listed, and this one is not',
        ids.includes(first.state.id) && ids.includes(second.state.id)
        && !ids.includes(third.state.id) && overview.this_campaign === third.state.id, ids.join());
  const row = overview.campaigns.find((r) => r.campaign === first.state.id);
  check('each says what it was asked, what it left and which jobs it ran',
        /rotor/.test(row.goal) && row.results.join() === 'rotor_c4_UNSEQUENCED.pdb'
        && row.jobs.join() === '7' && row.notes === 1, JSON.stringify(row).slice(0, 160));
  check('a query finds one by what it was about',
        (await run('list_campaigns', { query: 'pore closes' })).campaigns
          .map((r) => r.campaign).join() === first.state.id);
  check('and by what it left behind',
        (await run('list_campaigns', { query: 'not a motor' })).campaigns
          .map((r) => r.campaign).join() === first.state.id);
  check('a query that matches nothing says so, not an empty list',
        /no earlier campaign/.test((await run('list_campaigns', { query: 'zebra' })).note || ''));

  // -- reading one
  const record = await run('read_record', { campaign: first.state.id.slice(0, 8) });
  check("an earlier campaign's record can be read by the start of its id",
        record.campaign === first.state.id && record.read_only === true);
  check('with what it was asked, what it wrote down and how it ended',
        /rotor/.test(record.goal) && /pore closes up/.test(record.notes)
        && /the pore is shut/.test(record.last_words), JSON.stringify(record).slice(0, 200));
  check('and each result with the note its author left on it, and its job',
        record.results[0].note.startsWith('Diagnostic') && record.results[0].job === 7
        && record.results[0].design === 2 && record.results[0].file === 'rotor_c4_UNSEQUENCED.pdb'
        && record.results[0].download === undefined, JSON.stringify(record.results));
  check('a few words of the title name it too',
        (await run('read_record', { campaign: 'design a rotor' })).campaign === first.state.id);
  const own = await run('read_record');
  check("without `campaign` it is this campaign's own record, as before",
        'notes' in own && !('read_only' in own));
  check('naming this campaign gives its own record, not an error',
        !('read_only' in await run('read_record', { campaign: third.state.id })));
  let said = await refused('read_record', { campaign: 'mock dry run' });
  check('words that fit several campaigns are refused, naming them',
        /matches 2 earlier campaigns/.test(said) && said.includes(first.state.id)
        && said.includes(second.state.id), said.slice(0, 160));
  said = await refused('read_record', { campaign: 'zebra' });
  check('one that fits none is refused, with what there is',
        /no earlier campaign/.test(said) && /list_campaigns/.test(said), said.slice(0, 120));
  check('a path is not a campaign',
        /no earlier campaign/.test(await refused('read_record', { campaign: '../../etc' })));

  // -- the library, with the story attached
  const shelf = await run('list_library');
  const published = shelf.library.find((r) => r.file === 'rotor_c4_UNSEQUENCED.pdb'
                                              && r.kind === 'result');
  check('a result is listed with its note and the job that made it',
        published && published.note.startsWith('Diagnostic') && published.job === 7
        && published.campaign === first.state.id, JSON.stringify(published));
  check('and results come before working files, whatever campaign they are in',
        shelf.library[0].kind === 'result', shelf.library.map((r) => r.kind).join());
  const only = await run('list_library', { campaign: second.state.id });
  check("`campaign` lists that one campaign's files and no others",
        only.library.map((r) => r.file).sort().join() === 'only_here.pdb,rotor_c4_UNSEQUENCED.pdb'
        && only.total === 2, JSON.stringify(only.library.map((r) => r.file)));
  check('`query` keeps the files whose name or note matches',
        (await run('list_library', { query: 'diagnostic' })).library
          .map((r) => r.file).join() === 'rotor_c4_UNSEQUENCED.pdb');
  const small = await run('list_library', { limit: 1 });
  check('a short list says how much it left out and how to narrow it',
        small.library.length === 1 && small.total >= 3 && Boolean(small.more), small.more);

  // -- opening one
  const opened = await run('open_structure', { file: 'rotor_c4_UNSEQUENCED' });
  check('a name two campaigns share opens the published one',
        opened.from.campaign === first.state.id && opened.from.kind === 'result',
        JSON.stringify(opened.from));
  check('and says the other is not the same file',
        opened.from.also_in && opened.from.also_in.join() === second.state.id);
  check('a borrowed file brings its note, its job and what it was made from',
        opened.from.note.startsWith('Diagnostic') && opened.from.job === 7
        && opened.from.made_from === 'ring_scratch.pdb');
  check("the file lands in this campaign's workspace, unchanged",
        (await third.readFile('rotor_c4_UNSEQUENCED.pdb')) === axle);

  const again = await run('open_structure', { file: 'rotor_c4_UNSEQUENCED',
                                              campaign: second.state.id });
  check('naming the campaign gets that campaign\'s file, even though one is here already',
        again.from.campaign === second.state.id, JSON.stringify(again.from));
  check('under a different name, so the first is not overwritten',
        again.file !== 'rotor_c4_UNSEQUENCED.pdb' && again.file.startsWith('rotor_c4_UNSEQUENCED-')
        && Boolean(again.from.renamed)
        && (await third.readFile('rotor_c4_UNSEQUENCED.pdb')) === axle, again.file);
  check('and that file is the other structure', (await third.readFile(again.file)) === other);
  said = await refused('open_structure', { file: 'only_here', campaign: first.state.id });
  check('a file the named campaign does not have is refused with what it does have',
        /ring_scratch\.pdb|rotor_c4_UNSEQUENCED\.pdb/.test(said), said.slice(0, 140));
  check('a file nobody has points at the other ways to ask',
        /list_campaigns/.test(await refused('open_structure', { file: 'zebra_file' })));
  const here = await run('open_structure', { file: 'rotor_c4_UNSEQUENCED.pdb',
                                             campaign: third.state.id });
  check('naming this campaign is its own workspace, not a loan',
        !here.from && here.file === 'rotor_c4_UNSEQUENCED.pdb');

  // Every tool that takes a `file`, not just open_structure -- the hosted agent
  // used to read the workspace only, so this worked on a laptop and not here.
  const measured = await run('measure_structure', { file: 'only_here' });
  check('any tool taking a file resolves an earlier campaign\'s name too',
        measured.atoms > 0 && (await third.readFile('only_here.pdb')) === other,
        String(measured.atoms));

  // What is in front of the person is theirs before anyone's earlier work is.
  const scene = await made('improve what is on screen');
  await scene.writeFile('shared_name.pdb', axle);
  await first.writeFile('shared_name.pdb', other);
  const sceneContext = { ...context, campaign: scene, earlier: () => agent.earlier(scene) };
  const viaScene = await tools.runTool(sceneContext, 'measure_structure', { file: 'shared_name' });
  check("a scene name with no extension is this campaign's own file, not an earlier one's",
        viaScene.atoms > 0 && (await scene.readFile('shared_name.pdb')) === axle,
        String(viaScene.atoms));
  const openedScene = await tools.runTool(sceneContext, 'open_structure', { file: 'shared_name' });
  check('and open_structure does not replace it either',
        !openedScene.from && (await scene.readFile('shared_name.pdb')) === axle);
}

section('the reason a key was refused reaches the panel');
{
  const { BrowserAgent } = await import('../web/src/agent/browser.js');
  const keys = await import('../web/src/agent/key.js');
  const agent = new BrowserAgent({ owner: 'user-claude', hosted: true });
  await agent.ready;
  // Written straight in: the two stores above share one map, so `setKey`
  // clearing the other one would clear this.
  storage.setItem('proteincad.agent.key.anthropic', 'sk-ant-test');
  const real = globalThis.fetch;
  globalThis.fetch = async () => new Response(
    JSON.stringify({ error: { message: 'Your credit balance is too low.' } }), { status: 400 });
  try {
    await agent.setModel('claude-opus-5-5');
    const verdict = await agent.check();
    check('a failed test says why, in words',
          verdict.ok === false && /no API credit/.test(verdict.why), verdict.why.slice(0, 60));
    check('and offers claude its own efforts', verdict.efforts.includes('max'));
  } finally {
    globalThis.fetch = real;
    keys.forget('anthropic');
    await agent.setModel(llm.DEFAULT_MODEL);
  }
}

section('two providers, two keys, and they are not mixed up');
{
  const keys = await import('../web/src/agent/key.js');
  check('an Anthropic key is refused by the OpenAI box',
        /Anthropic key/.test(keys.looksRight('openai', 'sk-ant-abc')));
  check('and accepted by its own', keys.looksRight('anthropic', 'sk-ant-abc') === '');
  check('each has its own effort dial',
        llm.clampEffort('max', 'openai') === 'high'
        && llm.clampEffort('none', 'anthropic') === 'low'
        && new llm.Settings({ model: 'claude-opus-5-5', effort: 'max' }).public().effort === 'max');
}

section('a key kept with the account follows the person');
{
  const keys = await import('../web/src/agent/key.js');
  const OPENAI = 'sk-proj-Zq8vLm3xT7rYw2nKd9bHc4fAeP6uJs1G';
  const CLAUDE = 'sk-ant-api03-Qw7eRt5yUi3oPl1kJh9gFd2sAz8xCv4b';
  // This harness gives `sessionStorage` and `localStorage` one shared map, so
  // `setKey` clearing "the other store" clears what it has just written. A
  // real browser has two, and this section is about telling them apart, so it
  // gets its own.
  const realSession = window.sessionStorage;
  const tabMemory = new Map();
  window.sessionStorage = {
    getItem: (k) => (tabMemory.has(k) ? tabMemory.get(k) : null),
    setItem: (k, v) => tabMemory.set(k, String(v)),
    removeItem: (k) => tabMemory.delete(k),
  };
  const wipe = () => {
    for (const name of ['openai', 'anthropic']) keys.forget(name);
    storage.removeItem('proteincad.agent.key.where');
    keys.detach();
  };
  // A server, in the three calls the page makes of it.
  const server = (held = {}, { failSave = false, failRemove = false, failLoad = '' } = {}) => ({
    held, saved: [], removed: [],
    async load() {
      if (failLoad) throw new Error(failLoad);
      const out = {};
      for (const [name, key] of Object.entries(this.held)) out[name] = { key, saved: 1_800_000_000 };
      return { keys: out };
    },
    async save(provider, key) {
      if (failSave) throw new Error('the API returned 500');
      this.saved.push([provider, key]);
      this.held[provider] = key;
    },
    async remove(provider) {
      if (failRemove) throw new Error('the API returned 500');
      this.removed.push(provider);
      delete this.held[provider];
    },
  });

  wipe();
  check('with no account, nothing is attached and nothing is promised',
        !keys.accountState().attached && keys.whereIs('openai') === '');
  const lonely = await keys.saveKey('openai', OPENAI, keys.ACCOUNT);
  check('asking for the account with none keeps it for this tab, and says so',
        lonely.where === keys.SESSION && /no account/.test(lonely.problem)
        && keys.keyFor('openai') === OPENAI, JSON.stringify(lonely));
  wipe();

  // A second laptop: the account has a key this device has never seen.
  const remote = server({ openai: OPENAI });
  keys.attach(remote);
  check('attaching fetches nothing by itself', remote.saved.length === 0
        && keys.keyFor('openai') === '');
  const synced = await keys.sync();
  check('syncing brings the account\'s key here', keys.keyFor('openai') === OPENAI
        && synced.loaded && keys.whereIs('openai') === keys.ACCOUNT);
  check('and says when it was saved, never what it is',
        synced.saved.openai === 1_800_000_000 && !JSON.stringify(synced).includes(OPENAI)
        && !JSON.stringify(keys.accountState()).includes('sk-'));
  check('a provider the account has nothing for stays empty', keys.keyFor('anthropic') === '');

  // Saving to it.
  const kept = await keys.saveKey('anthropic', CLAUDE, keys.ACCOUNT);
  check('a key can be kept with the account', kept.where === keys.ACCOUNT && kept.problem === ''
        && remote.saved.some(([p, k]) => p === 'anthropic' && k === CLAUDE));
  check('and is used from there', keys.keyFor('anthropic') === CLAUDE
        && keys.whereIs('anthropic') === keys.ACCOUNT);
  check('leaving no copy on this device, which could go stale',
        storage.getItem('proteincad.agent.key.anthropic') === null
        && window.sessionStorage.getItem('proteincad.agent.key.anthropic') === null);
  check('and remembers that was the choice', keys.keptWhere() === keys.ACCOUNT);

  // A save the server refuses must not lose a key the person just typed.
  const broken = server({}, { failSave: true });
  keys.attach(broken);
  await keys.sync();
  const lost = await keys.saveKey('openai', OPENAI, keys.ACCOUNT);
  check('a save that fails keeps the key for this tab rather than dropping it',
        lost.where === keys.SESSION && keys.keyFor('openai') === OPENAI, JSON.stringify(lost));
  check('and says what happened, without repeating the key',
        /could not be kept with your account/.test(lost.problem)
        && !lost.problem.includes(OPENAI));
  check('and the account is not claimed to hold it', !keys.accountState().saved.openai);
  keys.forget('openai');

  // Forgetting.
  keys.attach(server({ openai: OPENAI, anthropic: CLAUDE }));
  await keys.sync();
  const gone = await keys.forgetKey('openai');
  check('forgetting removes it from the account too', gone.problem === ''
        && keys.keyFor('openai') === '' && keys.keyFor('anthropic') === CLAUDE);
  const stubborn = server({ openai: OPENAI }, { failRemove: true });
  keys.attach(stubborn);
  await keys.sync();
  const stuck = await keys.forgetKey('openai');
  check('a forget the server refuses says so, and is not called done',
        /could not be removed from your account/.test(stuck.problem), stuck.problem.slice(0, 60));

  // An account that cannot be reached.
  keys.attach(server({}, { failLoad: 'could not reach the API' }));
  storage.setItem('proteincad.agent.key.openai', OPENAI);
  const down = await keys.sync();
  check('an account that will not answer leaves this device\'s keys working',
        keys.keyFor('openai') === OPENAI && !down.loaded);
  check('and says why, so the panel can', /could not reach/.test(down.problem));
  check('and offers no move to an account it could not read', !keys.movable('openai'));
  keys.forget('openai');

  // Moving a key that was typed before there was an account.
  const empty = server({});
  keys.attach(empty);
  await keys.sync();
  storage.setItem('proteincad.agent.key.openai', OPENAI);
  check('a key on this device that the account lacks can be moved', keys.movable('openai'));
  const moved = await keys.promote('openai');
  check('and moving it keeps it with the account and takes it off the device',
        moved.where === keys.ACCOUNT && empty.saved.length === 1
        && storage.getItem('proteincad.agent.key.openai') === null
        && window.sessionStorage.getItem('proteincad.agent.key.openai') === null
        && !keys.movable('openai'));

  // Signing out.
  keys.detach();
  check('signing out drops the account\'s keys from memory at once',
        keys.keyFor('openai') === '' && keys.keyFor('anthropic') === ''
        && !keys.accountState().attached);

  // The agent's own view of it.
  const { BrowserAgent } = await import('../web/src/agent/browser.js');
  const agent = new BrowserAgent({ owner: 'user-keys', hosted: true });
  await agent.ready;
  const shown = (await agent.status()).key;
  check('with nobody signed in the status says there is no account, and holds no key',
        shown.account && shown.account.attached === false && shown.account.movable === false
        && !JSON.stringify(shown).includes('sk-'));
  check('and a sign-in change with nothing to do does not redraw the panel',
        (await agent.syncKeys()) === false);
  wipe();
  window.sessionStorage = realSession;
}

section('campaigns follow the account to another laptop');
{
  const { Mirror } = await import('../web/src/agent/sync.js');
  const { Campaign } = store;

  // The account, in the calls the page makes of it. One of these is shared by
  // two "laptops" below, which differ only in the owner they key their local
  // copies by -- which is exactly what a second browser is.
  const account = (limit = 1e12) => {
    const objects = new Map();
    const index = new Map();
    const prefs = { values: {}, updated: 0 };
    const calls = [];
    const state = { now: 10_000, failPost: 0, failRemove: false, failIndex: false };
    const used = () => [...objects.values()].reduce((sum, body) => sum + body.length, 0);
    const under = (id) => [...objects.keys()].filter((key) => key.startsWith(`${id}/`));
    return {
      objects, index, prefs, calls, state,
      client: {
        async index() {
          if (state.failIndex) throw new Error('no answer');
          return { campaigns: [...index.values()], usage: { bytes: used(), limit }, now: state.now };
        },
        async tickets(id, wanted) {
          calls.push(['tickets', id, wanted.map((o) => o.name)]);
          const total = wanted.reduce((sum, o) => sum + o.bytes, 0);
          if (used() + total > limit) throw new Error('this would take the account over its limit');
          return {
            posts: wanted.map((o) => ({ name: o.name, url: `s3/${id}/${o.name}`,
                                       fields: { key: `${id}/${o.name}` }, limit: o.bytes })),
            usage: { bytes: used(), limit },
          };
        },
        async commit(id, row) {
          if (!objects.has(`${id}/state.json`)) throw new Error('state.json first');
          const bytes = under(id).reduce((sum, key) => sum + objects.get(key).length, 0);
          index.set(id, { id, ...row, bytes, committed: state.now });
          calls.push(['commit', id]);
          return { id, bytes, committed: state.now, usage: { bytes: used(), limit } };
        },
        async manifest(id) {
          const keys = under(id);
          if (!keys.length) throw new Error('this account has no such campaign');
          return { objects: keys.map((key) => ({ name: key.slice(id.length + 1),
                                                 bytes: objects.get(key).length,
                                                 url: `s3/${key}` })) };
        },
        async remove(id) {
          if (state.failRemove) throw new Error('the API returned 500');
          for (const key of under(id)) objects.delete(key);
          index.delete(id);
        },
        async prefs() { return { values: { ...prefs.values }, updated: prefs.updated }; },
        async savePrefs(values) {
          prefs.values = { ...values };
          prefs.updated = (prefs.updated || 0) + 1;
          return { updated: prefs.updated };
        },
      },
      transfer: {
        async post(post, body) {
          if (state.failPost > 0) { state.failPost -= 1; throw new Error('the upload was refused (403)'); }
          if (body.length > post.limit) throw new Error('too large for its ticket');
          objects.set(post.fields.key, body);
        },
        async get(url) { return objects.get(url.slice(3)); },
      },
    };
  };
  const memory = () => {
    const held = new Map();
    return { held, get: (k) => (held.has(k) ? held.get(k) : null), set: (k, v) => held.set(k, String(v)),
             remove: (k) => held.delete(k), keys: () => [...held.keys()] };
  };
  const laptop = (online, owner, writer) => {
    const mirror = new Mirror({ client: online.client, transfer: online.transfer, owner, writer,
                                memory: memory(), settle: 600_000, retries: [600_000] });
    return mirror;
  };
  const dec = (bytes) => new TextDecoder().decode(bytes);
  const stop = [];

  // --- a campaign made on laptop A reaches the account ---------------------
  const online = account();
  const A = laptop(online, 'laptop-a', 'tab-a');
  stop.push(A);
  await A.enable();
  const made = await Campaign.create('laptop-a', 'build a ring around an axle', { mirror: A });
  await made.append({ type: 'goal', text: 'build a ring around an axle' });
  await made.append({ type: 'message', role: 'assistant', text: 'on it' });
  await made.writeFile('axle.pdb', 'ATOM  axle');
  await made.writeBinary('ring.bin', new Uint8Array([0, 1, 2, 250, 251]));
  await made.addArtifact('ring.pdb', 'ATOM  ring', { kind: 'design' });
  await made.addNote('finding', 'the ring closes at 12 subunits');
  await made.saveThread({ messages: [{ role: 'user', content: 'hi' }] });
  made.state.status = 'idle';
  await made.save();
  await A.flush(made);

  const names = [...online.objects.keys()].map((k) => k.slice(made.id.length + 1)).sort();
  check('every part of a campaign is kept', JSON.stringify(names) === JSON.stringify([
    'artifacts/ring.pdb', 'events/000000001-000000003.json', 'files/axle.pdb',
    'files/ring.bin', 'state.json', 'thread.json']), names.join(' '));
  const row = online.index.get(made.id);
  check('and recorded, with who saved it and which revision', row && row.writer === 'tab-a'
        && row.rev === made.state.rev && row.title.startsWith('build a ring'), JSON.stringify(row).slice(0, 90));
  check('nothing the browser holds is in the object names beyond the campaign\'s own',
        [...online.objects.keys()].every((key) => key.startsWith(`${made.id}/`)));
  check('and no API key went with it', ![...online.objects.values()].some((body) => /sk-/.test(dec(body))));
  check('the watermark moved, so the same things are not sent again',
        A.mark(made.key).rev === made.state.rev && A.mark(made.key).seq === 3);

  // --- laptop B has nothing, signs in, and continues -----------------------
  const B = laptop(online, 'laptop-b', 'tab-b');
  stop.push(B);
  await B.enable();
  check('a laptop with no local copy is told what the account holds',
        B.stubs([]).length === 1 && B.stubs([])[0].id === made.id && B.stubs([])[0].remote === true);
  check('and nothing it already has is listed twice', B.stubs([made.id]).length === 0);
  const there = await B.ensure(made.id);
  check('opening it restores it', there && there.state.goal === 'build a ring around an axle');
  check('with every event, in order',
        JSON.stringify((await there.events(0)).map((e) => e.seq)) === '[1,2,3]');
  check('and a text file as text', (await there.readFile('axle.pdb')) === 'ATOM  axle');
  check('a binary file as the same bytes',
        JSON.stringify([...(await there.readBinary('ring.bin'))]) === '[0,1,2,250,251]');
  check('a result with what it was recorded as', (await there.readArtifact('ring.pdb')) === 'ATOM  ring'
        && (await there.listArtifacts())[0].kind === 'design');
  check('the notes the agent wrote', there.notes().includes('12 subunits'));
  check('and the saved conversation', JSON.stringify(await there.loadThread())
        === JSON.stringify({ messages: [{ role: 'user', content: 'hi' }] }));
  check('and the file index, so the panel lists the workspace',
        there.toDict().files.map((f) => f.name).sort().join() === 'axle.pdb,ring.bin');
  check('it is in step, so opening it uploaded nothing', online.calls.filter((c) => c[0] === 'tickets').length === 1);

  // --- carrying on from B sends only what is new ---------------------------
  online.calls.length = 0;
  online.state.now += 600;
  await there.append({ type: 'message', role: 'user', text: 'make it bigger' });
  await there.append({ type: 'message', role: 'assistant', text: 'done' });
  await there.writeFile('bigger.pdb', 'ATOM  bigger');
  await B.flush(there);
  const sent = online.calls.find((c) => c[0] === 'tickets');
  check('the index row says how the chat went',
        online.index.get(made.id).outcome.turns === 0
        && JSON.stringify(online.index.get(made.id).outcome).length < 1200);
  check('only what changed is sent: the record, the new events, the new file',
        sent && JSON.stringify(sent[2].slice().sort()) === JSON.stringify([
          'events/000000004-000000005.json', 'files/bigger.pdb', 'state.json']), String(sent && sent[2]));
  check('the events are a segment of their own, so the first is untouched',
        online.objects.has(`${made.id}/events/000000001-000000003.json`)
        && online.objects.has(`${made.id}/events/000000004-000000005.json`));

  // --- and A, which did not do that, finds out -----------------------------
  await A.refreshIndex({ force: true });
  check('the first laptop sees the second has moved on', A.newerRemote(made));
  const caught = await A.ensure(made.id);
  check('and opening it again gives it the second laptop\'s work',
        (await caught.events(0)).length === 5 && (await caught.readFile('bigger.pdb')) === 'ATOM  bigger');
  check('without a campaign that was unsaved here being overwritten',
        !A.newerRemote(caught));

  // --- unsaved work is never replaced by someone else's -------------------
  await caught.append({ type: 'message', role: 'user', text: 'offline thought' });   // not flushed
  await B.flush(there);                                                              // no change
  online.state.now += 10;
  await there.append({ type: 'message', role: 'user', text: 'B moves on' });
  await B.flush(there);
  await A.refreshIndex({ force: true });
  check('a laptop with unsaved work is not told to throw it away', !A.newerRemote(caught));
  const kept = await A.ensure(made.id);
  check('it keeps its own copy, and says that both changed',
        (await kept.events(0)).some((e) => e.text === 'offline thought')
        && /changed on another device while this one had changes not yet saved/.test(A.status().problem));
  await A.flush(kept);
  check('and the next save replaces the account\'s, which is what it said',
        !A.status().problem);

  // --- one device at a time ------------------------------------------------
  const live = await Campaign.create('laptop-a', 'a long one', { mirror: A });
  await live.append({ type: 'goal', text: 'a long one' });
  live.state.status = 'thinking';
  await live.save();
  await A.flush(live);
  online.state.now += 20;
  await B.refreshIndex({ force: true });
  let refused = '';
  try { await B.assertFree(live.id); } catch (error) { refused = error.message; }
  check('another laptop is stopped from driving a campaign that is running', /another device/.test(refused), refused.slice(0, 80));
  check('and told how long ago it last saved', /last saved \d+ s ago/.test(refused));
  let own = '';
  try { await A.assertFree(live.id); } catch (error) { own = error.message; }
  check('the laptop that is running it is not stopped', own === '');
  online.state.now += 400;
  await B.refreshIndex({ force: true });
  let later = '';
  try { await B.assertFree(live.id); } catch (error) { later = error.message; }
  check('once that laptop has gone quiet for minutes, it may be taken over', later === '');
  live.state.status = 'idle';
  await live.save();
  await A.flush(live);
  await B.refreshIndex({ force: true });
  let idle = '';
  try { await B.assertFree(live.id); } catch (error) { idle = error.message; }
  check('and a campaign that has stopped is free at once', idle === '');

  // --- when the account will not take it ----------------------------------
  const fragile = await Campaign.create('laptop-a', 'flaky network', { mirror: A });
  await fragile.append({ type: 'goal', text: 'flaky network' });
  await fragile.writeFile('keep.pdb', 'ATOM  keep');
  online.state.failPost = 1;
  await A.flush(fragile);
  check('a refused upload is reported in words', /could not be saved to your account/.test(A.status().problem)
        && /refused/.test(A.status().problem), A.status().problem.slice(0, 90));
  check('and the watermark did not move, so nothing is marked as sent that was not',
        A.mark(fragile.key).rev === undefined && !online.index.has(fragile.id));
  check('a retry is waiting, not forgotten', A.status().waiting >= 1);
  await A.flush(fragile);
  check('the retry sends all of it', online.index.has(fragile.id)
        && online.objects.has(`${fragile.id}/files/keep.pdb`) && online.objects.has(`${fragile.id}/state.json`));
  check('and the report clears', !A.status().problem);

  const bounded = account(300);
  const C = laptop(bounded, 'laptop-c', 'tab-c');
  stop.push(C);
  await C.enable();
  const heavy = await Campaign.create('laptop-c', 'too much', { mirror: C });
  await heavy.append({ type: 'goal', text: 'too much' });
  await heavy.writeFile('big.pdb', 'A'.repeat(2000));
  await C.flush(heavy);
  check('an account over its limit says so, and says it is the account', /over its limit/.test(C.status().problem),
        C.status().problem.slice(0, 90));
  check('and the campaign is still whole on this laptop', (await heavy.readFile('big.pdb')).length === 2000);

  // --- a file too large to keep -------------------------------------------
  const huge = await Campaign.create('laptop-a', 'one enormous file', { mirror: A });
  await huge.append({ type: 'goal', text: 'one enormous file' });
  await huge.writeFile('small.pdb', 'ATOM  small');
  await huge.writeBinary('enormous.bin', new Uint8Array(26 * 1024 * 1024));
  await A.flush(huge);
  check('a file over 25 MB stays on this laptop and the rest is kept',
        online.objects.has(`${huge.id}/files/small.pdb`) && !online.objects.has(`${huge.id}/files/enormous.bin`));
  check('and the panel is told which', /1 file\(s\) are over 25 MB/.test(A.status().problem), A.status().problem.slice(0, 80));
  const restored = await laptop(online, 'laptop-d', 'tab-d').pull(huge.id);
  check('a laptop restoring it does not list a file it was never sent',
        restored.toDict().files.map((f) => f.name).join() === 'small.pdb');

  // --- deleting -------------------------------------------------------------
  const doomed = await Campaign.create('laptop-a', 'delete me', { mirror: A });
  await doomed.append({ type: 'goal', text: 'delete me' });
  await A.flush(doomed);
  online.state.failRemove = true;
  let failed = '';
  try { await A.remove(doomed.id); } catch (error) { failed = error.message; }
  check('a delete the account refuses throws, so the caller can leave everything as it was',
        /500/.test(failed) && online.index.has(doomed.id));
  online.state.failRemove = false;
  await A.remove(doomed.id);
  check('a delete the account takes removes its objects and its mark',
        !online.index.has(doomed.id) && !online.objects.has(`${doomed.id}/state.json`)
        && A.mark(doomed.key).rev === undefined);

  // --- the agent: list, get, delete ---------------------------------------
  const { BrowserAgent } = await import('../web/src/agent/browser.js');
  const phone = laptop(online, 'laptop-e', 'tab-e');
  stop.push(phone);
  const agent = new BrowserAgent({ owner: 'laptop-e', hosted: true });
  await agent.ready;
  agent.mirror = phone;
  await phone.enable();
  const listed = await agent.list();
  check('a laptop that has never seen a campaign lists the account\'s, among its own',
        listed.some((c) => c.id === made.id && c.remote === true) && listed.length >= 3);
  check('newest first', listed.every((c, i) => i === 0 || (listed[i - 1].updated || 0) >= (c.updated || 0)));
  check('the status carries what is kept and whether it worked',
        (await agent.status()).sync.enabled === true && (await agent.status()).sync.campaigns >= 3);
  const opened = await agent.get(made.id);
  check('opening one downloads it', opened && (await opened.readFile('bigger.pdb')) === 'ATOM  bigger');
  check('and it is no longer a stub', (await agent.list()).find((c) => c.id === made.id).remote === undefined);
  const earlier = await agent.earlier({ id: 'none' });
  check('the agent reading earlier work sees campaigns that exist only on the account',
        earlier.some((state) => state.id === live.id));
  const kind = await agent.borrow(made.id, 'axle.pdb', 'file');
  check('and can borrow a file from one', kind && kind.text === 'ATOM  axle');

  online.state.failRemove = true;
  let nothing = '';
  try { await agent.delete(opened); } catch (error) { nothing = error.message; }
  check('deleting a campaign the account cannot remove deletes nothing here either',
        /500/.test(nothing) && (await Campaign.load('laptop-e', made.id)) !== null);
  online.state.failRemove = false;
  const gone = await agent.delete(opened);
  check('and when it can, deletes both', gone.deleted === made.id && !online.index.has(made.id)
        && (await Campaign.load('laptop-e', made.id)) === null);

  // --- signed out: nothing leaves ------------------------------------------
  const quiet = account();
  const Q = laptop(quiet, 'laptop-q', 'tab-q');          // never enabled
  const local = await Campaign.create('laptop-q', 'private', { mirror: Q });
  await local.append({ type: 'goal', text: 'private' });
  await Q.flush(local);
  check('with nobody signed in a campaign is not sent anywhere',
        quiet.objects.size === 0 && quiet.calls.length === 0);
  Q.enable();
  Q.disable();
  check('and signing out forgets what was learned about the account',
        Q.status().enabled === false && Q.status().campaigns === 0);

  // --- what was here before the account existed ----------------------------
  const early = account();
  const E1 = laptop(early, 'laptop-f', 'tab-f');
  const before = await Campaign.create('laptop-f', 'made before signing in', { mirror: E1 });
  await before.append({ type: 'goal', text: 'made before signing in' });
  await before.writeFile('old.pdb', 'ATOM  old');
  stop.push(E1);
  await E1.enable();
  await E1.reconcile();
  check('reconcile queues a campaign made before signing in, and does not send it unasked',
        E1.status().waiting === 1 && early.objects.size === 0);
  await E1.flush(before);
  check('campaigns already on this laptop are carried to the account when it first signs in',
        early.index.has(before.id) && early.objects.has(`${before.id}/files/old.pdb`));
  const E2 = laptop(early, 'laptop-f2', 'tab-f2');
  stop.push(E2);
  const mine = await Campaign.restore('laptop-f2', before.id, {
    state: JSON.parse(JSON.stringify(before.state)), events: await before.events(0),
    files: [], artifacts: [] });
  await E2.enable();
  await E2.reconcile();
  check('one the account already holds at least as new is adopted, not sent again',
        E2.mark(mine.key).rev === before.state.rev
        && early.calls.filter((c) => c[0] === 'tickets' && c[1] === before.id).length === 1);

  // --- settings, which are not keys ---------------------------------------
  const prefsAccount = account();
  const P1 = laptop(prefsAccount, 'p1', 'tab-p1');
  P1.memory.set('proteincad.agent.model', 'claude-opus-5-5');
  P1.memory.set('proteincad.theme', 'light');
  P1.memory.set('proteincad.agent.lastModel.openai', 'gpt-5.1');
  P1.memory.set('proteincad.agent.key.openai', 'sk-proj-should-never-leave-the-browser');
  P1.memory.set('proteincad.agent.key.where', 'device');
  P1.memory.set('proteincad.session', '{"id":"token"}');
  P1.memory.set('proteincad.sync.writer', 'x');
  stop.push(P1);
  await P1.enable();
  await P1.pushPrefs();
  check('settings are kept', prefsAccount.prefs.values['proteincad.theme'] === 'light'
        && prefsAccount.prefs.values['proteincad.agent.model'] === 'claude-opus-5-5'
        && prefsAccount.prefs.values['proteincad.agent.lastModel.openai'] === 'gpt-5.1');
  check('and an API key is not one of them, nor a sign-in, nor the sync\'s own bookkeeping',
        JSON.stringify(prefsAccount.prefs.values).indexOf('sk-') === -1
        && Object.keys(prefsAccount.prefs.values).every((name) => !/key|session|sync/.test(name)),
        Object.keys(prefsAccount.prefs.values).join());
  check('nothing is sent again when nothing changed', (await P1.pushPrefs()) === false);
  const P2 = laptop(prefsAccount, 'p2', 'tab-p2');
  stop.push(P2);
  await P2.enable();
  check('a new laptop takes them', (await P2.pullPrefs()) === true
        && P2.memory.get('proteincad.theme') === 'light'
        && P2.memory.get('proteincad.agent.model') === 'claude-opus-5-5');
  check('and gets no key from it', P2.memory.get('proteincad.agent.key.openai') === null);
  P2.memory.set('proteincad.theme', 'dark');
  check('a setting changed here is not overwritten by pulling the same version again',
        (await P2.pullPrefs()) === false && P2.memory.get('proteincad.theme') === 'dark');
  await P2.pushPrefs();
  check('and is kept, for the next laptop', prefsAccount.prefs.values['proteincad.theme'] === 'dark');

  // --- a page pushed before the backend: no routes, no noise ----------------
  const absent = account();
  const missing = (status) => async () => {
    const failure = new Error(`listing the campaigns: the API returned ${status}`);
    failure.status = status;
    throw failure;
  };
  for (const status of [404, 501]) {
    absent.client.index = missing(status);
    const M = laptop(absent, `laptop-m${status}`, 'tab-m');
    await M.enable();
    check(`a deployment that answers ${status} is treated as not set up, quietly`,
          M.status().enabled === false && M.status().unavailable === true && M.status().problem === ''
          && M.status().problems.length === 0, JSON.stringify(M.status()));
    const quiet = await Campaign.create(`laptop-m${status}`, 'works as before', { mirror: M });
    await quiet.append({ type: 'goal', text: 'works as before' });
    await M.flush(quiet);
    check('and a campaign saves locally and sends nothing, with nothing waiting to retry',
          absent.calls.length === 0 && M.status().waiting === 0 && M.status().problem === ''
          && (await Campaign.load(`laptop-m${status}`, quiet.id)) !== null);
    check('and the agent lists only its own', (await M.refreshIndex({ force: true })).size === 0);
  }
  absent.client.index = missing(500);
  const broken = laptop(absent, 'laptop-m500', 'tab-m');
  await broken.enable();
  check('but a 500 is a fault: it is reported, and the mirror stays on to retry',
        broken.status().enabled === true && /could not be reached/.test(broken.status().problem)
        && broken.status().unavailable === false);
  stop.push(broken);

  // The same, through the real client and a real Response, so what carries the
  // status is checked and not assumed: a missing route on API Gateway is a
  // 404 with a body that has no `error` in it.
  {
    const { accountCampaigns } = await import('../web/src/agent/hosted.js');
    const real = globalThis.fetch;
    const answer = (status, body) => async () => new Response(JSON.stringify(body), { status });
    try {
      for (const [status, body] of [[404, { message: 'Not Found' }], [501, { error: 'nowhere to keep it' }]]) {
        globalThis.fetch = answer(status, body);
        let failure = null;
        try { await accountCampaigns().index(); } catch (error) { failure = error; }
        check(`the real client carries a ${status} as a status, not only as words`,
              failure && failure.status === status, failure && failure.message);
      }
      globalThis.fetch = answer(200, { campaigns: [], usage: { bytes: 0, limit: 1 }, now: 5 });
      check('and an answer is passed through', (await accountCampaigns().index()).now === 5);
    } finally {
      globalThis.fetch = real;
    }
  }

  for (const mirror of stop) mirror.disable();
}

section('a campaign can be deleted, and only that one');
{
  const { BrowserAgent } = await import('../web/src/agent/browser.js');
  const { browserRoutes } = await import('../web/src/agent/route.js');
  const owner = 'user-delete';
  const agent = new BrowserAgent({ owner, hosted: true });
  await agent.ready;
  const routes = browserRoutes(agent);

  // What is filed under a campaign, counted in the store itself rather than
  // through the campaign: the point of deleting is that nothing is left behind.
  const rows = async (id) => {
    const db = await new Promise((resolve, reject) => {
      const open = indexedDB.open('proteincad-agent', 1);
      open.onsuccess = () => resolve(open.result);
      open.onerror = () => reject(open.error);
    });
    const count = {};
    for (const name of ['events', 'files', 'artifacts']) {
      count[name] = await new Promise((resolve, reject) => {
        const request = db.transaction([name], 'readonly').objectStore(name)
          .index('key').getAll(IDBKeyRange.only(`${owner}/${id}`));
        request.onsuccess = () => resolve(request.result.length);
        request.onerror = () => reject(request.error);
      });
    }
    return count;
  };

  const made = async (goal) => {
    const campaign = await store.Campaign.create(owner, goal);
    await campaign.append({ type: 'goal', text: goal });
    return campaign;
  };
  const stays = await made('a campaign that stays');
  await stays.writeFile('stays.pdb', RING);
  await stays.addArtifact('stays_result.pdb', RING, { note: 'kept' });
  const goes = await made('a campaign that goes');
  await goes.writeFile('ring.pdb', RING);
  await goes.writeFile('ring2.pdb', RING);
  await goes.addArtifact('ring_result.pdb', RING, { note: 'diagnostic' });
  await goes.addNote('lesson', 'the pore closes at 8 A');
  await goes.saveThread({ items: [{ role: 'user', content: 'hi' }] });
  // Others hold a reference to it the way the panel does, by going through `get`.
  await agent.get(goes.state.id);

  const before = await rows(goes.state.id);
  before.thread = (await goes.loadThread()) !== null;
  check('what is filed under it is there to begin with',
        before.events >= 2 && before.files >= 2 && before.artifacts === 1, JSON.stringify(before));

  // -- while it is working, it is stopped and then removed
  const busy = await made('a campaign that is working');
  await busy.writeFile('busy.pdb', RING);
  let told = 0;
  let loopEnds;
  const ended = new Promise((resolve) => { loopEnds = resolve; });
  agent.driver.running.set(busy.state.id,
    { agent: { stop() { told += 1; loopEnds(); } }, promise: ended });
  await agent.get(busy.state.id);
  const workingAnswer = await routes.post(`agent/${busy.state.id}/delete`, {});
  const workingBody = await workingAnswer.json();
  check('a campaign that is working is stopped and deleted, not refused',
        workingAnswer.ok && told === 1 && workingBody.deleted === busy.state.id,
        `${workingAnswer.status} ${JSON.stringify(workingBody)}`);
  const busyAfter = await rows(busy.state.id);
  check('and nothing of it is left',
        busyAfter.events === 0 && busyAfter.files === 0
        && (await store.Campaign.load(owner, busy.state.id)) === null, JSON.stringify(busyAfter));
  const untouched = await rows(goes.state.id);
  check('the campaign beside it is untouched',
        untouched.files === before.files && untouched.events === before.events
        && !!(await store.Campaign.load(owner, goes.state.id)));

  // -- one that is stalled: its loop never lets go
  agent.patience = 30;
  const stalled = await made('a campaign that is stalled');
  await stalled.writeFile('stalled.pdb', RING);
  agent.driver.running.set(stalled.state.id,
    { agent: { stop() {} }, promise: new Promise(() => {}) });
  // The loop holds the agent's own copy of the campaign, which is the one a
  // delete marks -- not whatever else happens to have read the same rows.
  const held = await agent.get(stalled.state.id);
  const started = Date.now();
  const stalledAnswer = await routes.post(`agent/${stalled.state.id}/delete`, {});
  check('a loop that never lets go does not stop the delete',
        stalledAnswer.ok && Date.now() - started < 2000, `${stalledAnswer.status}`);
  check('and it is forgotten', !agent.driver.busy(stalled.state.id));
  // The loop wakes up now, in the middle of the next step, and writes.
  await held.append({ type: 'message', role: 'assistant', text: 'I am back' });
  await held.save();
  await held.saveThread({ items: [] });
  let refused = false;
  try { await held.writeFile('late.pdb', RING); } catch { refused = true; }
  const stalledAfter = await rows(stalled.state.id);
  check('what it writes when it wakes puts nothing back',
        refused && stalledAfter.events === 0 && stalledAfter.files === 0
        && (await store.Campaign.load(owner, stalled.state.id)) === null
        && (await held.loadThread()) === null, JSON.stringify(stalledAfter));

  // -- when it is not
  const answer = await routes.post(`agent/${goes.state.id}/delete`, {});
  const gone = await answer.json();
  check('deleting says what went', answer.ok && gone.deleted === goes.state.id
        && gone.results === 1 && gone.files === 2 && gone.notes === 1, JSON.stringify(gone));
  const after = await rows(goes.state.id);
  check('its events, files and results are all gone',
        after.events === 0 && after.files === 0 && after.artifacts === 0, JSON.stringify(after));
  check('the campaign record is gone', (await store.Campaign.load(owner, goes.state.id)) === null);
  check('and so is the saved conversation, which is the largest thing in it',
        before.thread === true && (await goes.loadThread()) === null);
  check('it is no longer listed, and the other still is',
        !(await agent.list()).some((row) => row.id === goes.state.id)
        && (await agent.list()).some((row) => row.id === stays.state.id));
  const asked = await routes.get(`agent/${goes.state.id}`);
  check('asking for it is a 404, and so is deleting it twice',
        asked.status === 404 && (await routes.post(`agent/${goes.state.id}/delete`, {})).status === 404);
  const kept = await rows(stays.state.id);
  check('the other campaign is untouched',
        kept.events >= 1 && kept.files === 1 && kept.artifacts === 1
        && (await stays.readFile('stays.pdb')) === RING, JSON.stringify(kept));

  // -- somebody else's campaign with the same id is not reachable through this account
  const stranger = await store.Campaign.create('someone-else', 'theirs');
  await stranger.writeFile('theirs.pdb', RING);
  const aimed = await routes.post(`agent/${stranger.state.id}/delete`, {});
  check("one account cannot delete another's campaign", aimed.status === 404
        && !!(await store.Campaign.load('someone-else', stranger.state.id)));

  // -- the agent has no way to do it, and the earlier-campaign tools stop offering it
  const names = tools.schemas().map((tool) => tool.name);
  check('there is no agent tool that deletes a campaign',
        !names.some((name) => /delete|forget|remove_campaign/.test(name)), names.join());
  const watcher = await made('what did the others do');
  const context = {
    ...contextFor(watcher),
    earlier: () => agent.earlier(watcher),
    borrow: (id, file, kind) => agent.borrow(id, file, kind),
    lastWords: (id) => agent.lastWords(id),
  };
  const offered = (await tools.runTool(context, 'list_campaigns', {})).campaigns.map((r) => r.campaign);
  check('an earlier-campaign listing no longer offers the deleted one',
        !offered.includes(goes.state.id) && offered.includes(stays.state.id), offered.join());
  let refusedRead = '';
  try { await tools.runTool(context, 'read_record', { campaign: goes.state.id }); }
  catch (error) { refusedRead = error.message; }
  check('and reading it by id says there is no such campaign', /no earlier campaign/.test(refusedRead),
        refusedRead.slice(0, 90));
}

section('a decline is an answer');
{
  const campaign = await freshCampaign('design a real rotor');
  campaign.state.batch = [{ call_id: 'z', name: 'submit_design', arguments: '{}' }];
  campaign.state.pending = { call_id: 'z', tool: 'submit_design', arguments: {}, key: 'k' };
  await campaign.save();
  await campaign.append({ type: 'call', call_id: 'z', name: 'submit_design', arguments: {} });
  for (const call of campaign.state.batch) {
    if (call.call_id === 'z') call.output = JSON.stringify({ declined: 'too expensive' });
  }
  await campaign.append({ type: 'declined', call_id: 'z', tool: 'submit_design',
                          text: 'too expensive' });
  const agent = new loop.Agent(campaign, contextFor(campaign), fakeModel([{ text: 'ok' }]),
                               INSTRUCTIONS);
  const items = await agent.transcript();
  check('the model is told it was declined, not that the tool failed',
        items.some((i) => i.type === 'function_call_output'
                       && i.output.includes('too expensive')));
}

section('a campaign is not planned beyond what the day allows');
{
  // The deployment's daily cap and the campaign's own GPU budget are two
  // limits counted in two places. A guest with two jobs a day must not be
  // given a campaign that plans for twelve.
  const { BrowserAgent } = await import('../web/src/agent/browser.js');
  const agent = new BrowserAgent({ owner: 'guest-1', hosted: true });
  agent.api = { ...fakeApi(), async quota() { return { daily: 2, used: 0 }; } };
  const fitted = await agent.fitBudget(null);
  check('the budget is cut to the allowance that is left',
        fitted.gpu_jobs === 2, `gpu_jobs ${fitted.gpu_jobs}`);

  agent.api.quota = async () => ({ daily: 2, used: 1, pool: 10, pool_used: 10 });
  const drained = await agent.fitBudget(null);
  check('and to the shared pool when that is the tighter one',
        drained.gpu_jobs === 0, `gpu_jobs ${drained.gpu_jobs}`);

  agent.api.quota = async () => ({ daily: 20, used: 0 });
  const roomy = await agent.fitBudget(null);
  check('an owner keeps the full campaign budget',
        (roomy.gpu_jobs ?? store.BUDGET.gpu_jobs) === store.BUDGET.gpu_jobs,
        `gpu_jobs ${roomy.gpu_jobs ?? store.BUDGET.gpu_jobs}`);

  agent.api.quota = async () => ({ daily: 0, used: 0, closed: true, tier: 'guest',
                                    notice: 'Designing proteins on proteinCAD\'s own GPUs is not open to the public yet' });
  const shut = await agent.fitBudget(null);
  check('where the GPU is closed to the account the campaign plans for no GPU jobs at all',
        shut.gpu_jobs === 0, `gpu_jobs ${shut.gpu_jobs}`);
  check('and a person asking for five does not get five',
        (await agent.fitBudget({ gpu_jobs: 5 })).gpu_jobs === 0);

  // The owner has no daily limit: the server sends `daily: null`. `Number(null)`
  // is 0 and 0 is finite, so a reader that only asked "is it a number" planned a
  // campaign with no GPU jobs for the one account that is meant to have the most.
  agent.api.quota = async () => ({ daily: null, concurrent: null, starts: null, used: 31,
                                    unlimited: true, tier: 'owner', closed: false });
  const free = await agent.fitBudget(null);
  check('an account with no daily limit keeps the campaign budget, not zero',
        free === null || (free.gpu_jobs ?? store.BUDGET.gpu_jobs) === store.BUDGET.gpu_jobs,
        `gpu_jobs ${free && free.gpu_jobs}`);
  check('and asking for a bigger one is not cut either',
        (await agent.fitBudget({ gpu_jobs: 40 })).gpu_jobs === 40);
  agent.api.quota = async () => ({ daily: null, used: 0 });
  check('a null daily limit is no limit even when `unlimited` is missing',
        (await agent.fitBudget({ gpu_jobs: 7 })).gpu_jobs === 7);

  agent.api.quota = async () => { throw new Error('offline'); };
  check('and not knowing the allowance does not stop a campaign starting',
        (await agent.fitBudget({ gpu_jobs: 5 })).gpu_jobs === 5);
}

section('the panel can read the browser agent');
{
  // The live site shipped with a model dropdown that had nothing in it. The
  // panel builds that menu from `status.offered` and reads the current model
  // from `status.provider`, and this class returned neither -- it had `models`
  // and `model`. Nothing threw; the menu was just empty, which is the kind of
  // break a test has to catch because the code cannot.
  const { BrowserAgent } = await import('../web/src/agent/browser.js');
  const panel = readFileSync(join(root, 'web/src/ui/agent.js'), 'utf8');
  const agent = new BrowserAgent({ owner: 'reader-1', hosted: true });
  const status = await agent.status();

  // Read out of the panel rather than listed here, so a field the panel starts
  // reading tomorrow is covered by this check tonight.
  const wanted = [...new Set(panel.match(/\bstatus\.[a-z_]+/g) || [])]
    .map((hit) => hit.slice('status.'.length))
    .filter((name) => name !== 'offered');
  for (const name of wanted) {
    check(`status carries ${name}, which the panel reads`, name in status);
  }

  check('offered is populated before anything has been asked',
        Array.isArray(status.offered) && status.offered.length === 2,
        `${(status.offered || []).length} groups`);
  check('every group has models in it, or the dropdown is empty again',
        status.offered.every((group) => group.models.length > 0),
        status.offered.map((g) => `${g.provider}:${g.models.length}`).join(' '));
  check('the configured model is in the menu, so the picker has a selection',
        status.offered.some((group) => group.models.includes(status.provider.model)),
        status.provider.model);
  check('a provider with no key is offered anyway, with the reason',
        status.offered.every((group) => group.ready || group.why.includes('key')));
  check('providers is a list, like the server sends',
        Array.isArray(status.providers) && status.providers.every((e) => e.id));

  // Picking one is the other half: the dropdown's onchange calls this route.
  const { browserRoutes } = await import('../web/src/agent/route.js');
  const routes = browserRoutes(agent);
  const picked = await routes.post('agent/model', { model: 'claude-opus-5-5' });
  check('picking a model from the menu is accepted', picked.ok, `status ${picked.status}`);
  check('and the status that comes back says so',
        (await picked.json()).provider.model === 'claude-opus-5-5');
}

section('the approval reaches the thing that draws it');
{
  // The bug this is here for: the loop wrote `state.pending`, `summaryOf`
  // exported it under the name `gate`, and both the panel and Bob draw
  // `campaign.pending`. Nothing threw. The campaign went to `blocked`, said
  // "waiting for you", and offered no way to answer -- on the hosted site,
  // where the browser agent is the only agent, that is a campaign that can
  // never be approved and a GPU job that can never be run.
  //
  // The Python agent never had it, because `to_dict` returns the whole state
  // instead of a hand-written list of keys. So the guard below is not "is
  // `pending` there" -- it is "is everything the UI reads there", derived
  // from the UI rather than listed here, which is the only version of this
  // check that stays true as the panel grows.
  const campaign = await freshCampaign('design a real rotor');
  campaign.state.pending = {
    call_id: 'z', tool: 'submit_design', arguments: { engine: 'proteina' },
    why: 'this spends a GPU job', key: 'k',
  };
  campaign.state.status = 'blocked';
  await campaign.save();

  const dict = campaign.toDict();
  check('the gate survives being serialised for the panel',
        dict.pending && dict.pending.tool === 'submit_design',
        JSON.stringify(dict.pending));
  check('and the campaign list carries it too, so a reload can still answer it',
        (await store.Campaign.list('user-1'))
          .some((entry) => entry.id === campaign.id && entry.pending),
        'Campaign.list goes through the same summary');

  const readers = ['web/src/ui/agent.js', 'web/src/ui/bob.js', 'web/src/app.js'];
  const wanted = new Set();
  for (const file of readers) {
    for (const hit of readFileSync(join(root, file), 'utf8')
                        .match(/\bcampaign\.[a-z_]+/g) || []) {
      wanted.add(hit.slice('campaign.'.length));
    }
  }
  // `id` and the rest are all real keys; `state` is how the agent reaches its
  // own innards and is never on the wire.
  wanted.delete('state');
  for (const name of [...wanted].sort()) {
    check(`a serialised campaign carries ${name}, which the UI reads`, name in dict);
  }

  check('and nothing is exported under a name nobody reads',
        !('gate' in dict), 'gate was the old name for pending');
}

section('a saved result can actually be opened');
{
  // The bug: `addArtifact` built the record, stored it, and then bolted the
  // `download` path onto the copy it handed back to the tool -- so the record
  // the panel draws had no address on it. Both buttons called
  // `agentApi.get(undefined)`, every route missed, the 404 was swallowed by
  // `.catch(() => {})`, and pressing Open on a finished design did nothing at
  // all. The Python agent puts the field in the record, which is why only the
  // hosted site had it. So this checks the whole path a press takes: the
  // record, the route, and the text that comes back.
  const { browserRoutes } = await import('../web/src/agent/route.js');
  const campaign = await freshCampaign('design a switch');
  await campaign.writeFile('working.pdb', 'ATOM      1  CA  GLY A   1\nEND\n');
  const saved = await campaign.addArtifact('lockr.pdb', RING, { note: 'the design' });
  const dict = campaign.toDict();
  const routes = browserRoutes({ async get(id) { return id === campaign.id ? campaign : null; } });

  check('the stored record carries the address the buttons GET',
        Boolean(dict.artifacts[0] && dict.artifacts[0].download),
        String(dict.artifacts[0] && dict.artifacts[0].download));
  const got = await routes.get(dict.artifacts[0].download);
  check('and that address answers with the file', got.ok && (await got.text()) === RING,
        `status ${got.status}`);
  check('the workspace rows carry one too, so Open works there as well',
        dict.files.length === 1 && Boolean(dict.files[0].download),
        String(dict.files[0] && dict.files[0].download));
  const file = await routes.get(dict.files[0].download);
  check('and it answers', file.ok, `status ${file.status}`);
  check('a workspace entry is a record, not a bare name -- the panel draws both',
        typeof dict.files[0] === 'object' && dict.files[0].name === 'working.pdb'
        && dict.files[0].bytes > 0, JSON.stringify(dict.files[0]));
  check('saving a result is an event, so Bob mentions it',
        (await campaign.events(0)).some((e) => e.type === 'artifact'
                                          && e.artifact.name === 'lockr.pdb'
                                          && Boolean(e.artifact.download)));
  check('and the tool is told the same path the panel has',
        saved.download === dict.artifacts[0].download, saved.download);

  // A campaign that saved a result before this fix is still in somebody's
  // browser. It gets its buttons back on the next poll, without a migration.
  campaign.state.artifacts = [{ name: 'older.pdb', bytes: 10, at: 1 }];
  campaign.state.file_index = ['older_work.pdb'];
  await campaign.save();
  const old = campaign.toDict();
  check('a record written before the fix is given its address on the way out',
        old.artifacts[0].download === `agent/${campaign.id}/artifacts/older.pdb`,
        old.artifacts[0].download);
  check('and so is a workspace index that held bare names',
        old.files[0].name === 'older_work.pdb'
        && old.files[0].download === `agent/${campaign.id}/files/older_work.pdb`,
        JSON.stringify(old.files[0]));

  // The two fields the panel reads flat off every record. The rest -- job,
  // mode, runner, metrics -- are whatever the tool that saved it knew, and
  // the panel reads those guarded, so a result without them is not a bug.
  for (const field of ['name', 'download']) {
    check(`a result carries ${field}, which the UI reads unguarded`,
          field in dict.artifacts[0]);
  }
  const fromJob = await campaign.addArtifact('job7-design0.pdb', RING, {
    job: '7', design: 0, runner: 'cloud', mode: 'binder', metrics: { residues: 72 },
  });
  const line = campaign.toDict().artifacts.find((a) => a.name === fromJob.name);
  check('and what the tool knew about it is still there to draw',
        line.job === '7' && line.runner === 'cloud' && line.mode === 'binder'
        && line.metrics.residues === 72 && Boolean(line.download),
        JSON.stringify(line));
}

section('a search that finds nothing is an answer, not a breakdown');
{
  // RCSB answers a query that matches nothing with `204 No Content` and no
  // body. 204 is 2xx, so `response.ok` is true; `response.json()` on an empty
  // body throws a SyntaxError; and the catch-all reported that as "cannot
  // reach search.rcsb.org". So the single most ordinary outcome of a search
  // was indistinguishable, to the model, from the internet being down -- and
  // it would abandon a line of work that needed only different words.
  const real = globalThis.fetch;
  const serve = (make) => { globalThis.fetch = async () => make(); };
  const ctx = { campaign: null, approved: new Set(), note: () => {},
                library: async () => [], api: null, scans: null };
  const ask = async () => {
    try { return { ok: await tools.runTool(ctx, 'search_pdb', { query: 'nothing at all' }) }; }
    catch (error) { return { threw: error.message }; }
  };
  try {
    serve(() => new Response(null, { status: 204 }));
    let got = await ask();
    check('a 204 with no body is no results, not a failure',
          got.ok && got.ok.total === 0 && got.ok.entries.length === 0,
          got.threw || JSON.stringify(got.ok && got.ok.total));
    check('and it says so in words the model can act on',
          Boolean(got.ok && /nothing in the PDB matches/.test(got.ok.note || '')),
          (got.ok && got.ok.note || '').slice(0, 50));

    // A 200 with an empty body is the same situation wearing a different hat.
    serve(() => new Response('', { status: 200 }));
    got = await ask();
    check('an empty 200 body is treated the same way', got.ok && got.ok.total === 0,
          got.threw || '');

    // But a body that is there and is not JSON is the host misbehaving, and
    // must not be flattened into "no results".
    serve(() => new Response('<html>502 Bad Gateway</html>', { status: 200 }));
    got = await ask();
    check('a non-JSON body is an error, not an empty result list',
          Boolean(got.threw) && /not JSON/.test(got.threw), got.threw);
    check('and it does not blame the network for it',
          Boolean(got.threw) && !/cannot reach/.test(got.threw), got.threw);

    // Only a fetch that actually rejects is a reachability problem.
    serve(() => { throw new TypeError('Failed to fetch'); });
    got = await ask();
    check('a real network failure still says the host is unreachable',
          Boolean(got.threw) && /cannot reach search\.rcsb\.org/.test(got.threw), got.threw);

    serve(() => { const e = new Error('aborted'); e.name = 'AbortError'; throw e; });
    got = await ask();
    check('and a timeout says it timed out, rather than that the host is down',
          Boolean(got.threw) && /did not answer within/.test(got.threw), got.threw);
  } finally {
    globalThis.fetch = real;
  }
}

section('the scene the viewer hands over actually lands');
{
  // `app.sceneStructures()` returns {name, pdb}. This read only `text`, so
  // every entry was empty, every entry was skipped, and `takeStructures`
  // wrote nothing at all -- on the hosted site, where the browser agent is
  // the only agent, ticking "hand over what is loaded" did nothing. The agent
  // then answered questions about the structure on screen by saying it did
  // not have it, which was true and sounded broken.
  const campaign = await freshCampaign('make this ring turn further');
  const written = await campaign.takeStructures([
    { name: 'rotor_ring.pdb', pdb: RING },          // what the viewer sends
    { name: 'other.pdb', text: RING },              // what Python also accepts
  ]);
  check('a structure sent as `pdb` is written, which is the shape the viewer sends',
        written.includes('rotor_ring.pdb'), JSON.stringify(written));
  check('and `text` still works, so the two agents take the same handover',
        written.includes('other.pdb'));
  check('and the files are really in the workspace',
        (await campaign.listFiles()).length === 2);
}

section('a campaign with no gate is not waiting for one');
{
  // `pending` started life as `[]`, which is an empty array and therefore
  // truthy, so the moment the gate was wired up correctly every campaign that
  // had never asked for anything would have drawn an approval box with no
  // tool in it -- and Bob would have opened himself, amber, to show it.
  const campaign = await freshCampaign('nothing has been asked yet');
  check('a fresh campaign has no gate', campaign.toDict().pending === null,
        JSON.stringify(campaign.toDict().pending));

  // Records written before the fix still hold `[]`, and changing what
  // `create` stores does nothing for those.
  campaign.state.pending = [];
  await campaign.save();
  check('and an older record holding `[]` does not become one either',
        campaign.toDict().pending === null);
  campaign.state.pending = { tool: 'submit_design', call_id: 'z', key: 'k' };
  await campaign.save();
  check('while a real one still comes through',
        campaign.toDict().pending.tool === 'submit_design');
}

section('the agent can see what is on screen now');
{
  const campaign = await freshCampaign('what am I looking at?');
  const scene = {
    structures: [{ name: '7CGO', title: 'flagellar motor', atoms: 90210, residues: 11400,
                   representation: 'cartoon', visible: true,
                   chains: [{ id: 'A', kind: 'protein', residues: 300, sequence: 'MKV'.repeat(90) }] }],
    maps: [], selection: [],
  };

  // A campaign started without the scene does not get it later by another door.
  check('a campaign that was not given the scene is not watched',
        (await campaign.watchScene(scene, [])).watching === false);

  const watched = await store.Campaign.create('user-1', 'what am I looking at?', { scene });
  check('one that was given it is', watched.state.watch_scene === true);
  check('and it starts out knowing the scene', Boolean(watched.state.scene));

  const context = contextFor(watched);
  let seen = await tools.runTool(context, 'current_scene', {});
  check('current_scene names what is loaded in the viewer',
        seen.structures.length === 1 && seen.structures[0].name === '7CGO',
        JSON.stringify(seen.structures.map((s) => s.name)));
  check('and says it is not in the workspace yet, rather than pretending',
        seen.structures[0].file === null);
  check('and leaves the per-chain sequences out of it',
        !JSON.stringify(seen).includes('MKVMKV'), 'a scene carries whole sequences');

  // Now the viewer loads something else, mid-campaign -- the case that made
  // the agent say it did not have the structure the person was looking at.
  await watched.watchScene({
    structures: [{ name: '2YVB', title: 'lysozyme', atoms: 1001, residues: 129, chains: [] }],
    maps: [], selection: [],
  }, [{ name: '2YVB.pdb', pdb: RING }]);
  seen = await tools.runTool(contextFor(watched), 'current_scene', {});
  check('a structure loaded after the campaign started is visible too',
        seen.structures.length === 1 && seen.structures[0].name === '2YVB',
        JSON.stringify(seen.structures.map((s) => s.name)));
  check('and one that came with coordinates names its workspace file',
        seen.structures[0].file === '2YVB.pdb', String(seen.structures[0].file));
  check('and it says when the viewer last spoke', typeof seen.as_of === 'number');

  const router = (await import('../web/src/agent/route.js')).browserRoutes({
    get: async () => watched,
    watchScene: async (c, s, st) => { await c.watchScene(s, st); return c; },
  });
  const posted = await router.post(`agent/${watched.id}/scene`, { scene, structures: [] });
  check('and the viewer reaches it through a route, like every other update',
        posted.ok, `status ${posted.status}`);
}

section('the shared core really is shared');
{
  check('core.js imports no node built-in, so it runs in a page',
        !/^\s*import[^\n]*['"]node:/m.test(
          readFileSync(join(root, 'web/src/agent/core.js'), 'utf8')));
  check('and tools/agent_core.mjs is only a shim',
        readFileSync(join(root, 'tools/agent_core.mjs'), 'utf8').split('\n').length < 100);
  check('both get the same actions', typeof core.ACTIONS.summary === 'function'
        && Object.keys(core.ACTIONS).length >= 16, `${Object.keys(core.ACTIONS).length}`);

  // The engine an agent asks for is the engine it gets.
  //
  // This was silently wrong rather than broken. The dispatch was a ternary --
  // esm3, or else buildJobSpec -- and buildJobSpec does not set `engine` at
  // all, so a request for Proteina came back as an RFdiffusion job with
  // contigs. Nothing failed: the spec validated, ran, and was reported under
  // the wrong model's name.
  section('the engine an agent asks for is the engine it gets');
  const pdb = readFileSync(join(root, 'tools/fixtures/1ubq.pdb'), 'utf8');
  const ask = (engine, settings = {}) => core.ACTIONS.spec({
    structure: { text: pdb, name: '1ubq.pdb' },
    site: ['A11', 'A12', 'A13'], engine, label: '1ubq',
    settings: { lengthMin: 70, lengthMax: 110, ...settings },
  });
  for (const engine of ['rfdiffusion', 'esm3', 'proteina']) {
    const mode = engine === 'esm3' ? 'motif' : 'binder';
    const got = ask(engine, { mode }).spec;
    check(`asking for ${engine} builds a ${engine} spec`,
          (got.engine || 'rfdiffusion') === engine, String(got.engine));
  }
  check('a Proteina spec carries no contig, so it cannot be read as RFdiffusion',
        ask('proteina', { mode: 'binder' }).spec.binder.contigs === undefined);
  check('its settings reach run under the names the catalogue uses',
        ask('proteina', { mode: 'binder', options: { search: 'single-pass', batchSize: 4 } })
          .spec.run.batchSize === 4);
  check('an engine this build does not have is refused, not quietly substituted',
        (() => {
          try { ask('alphafold', { mode: 'binder' }); return false; }
          catch (error) { return /no engine called 'alphafold'/.test(error.message); }
        })());
  check('and the refusal lists the ones it does have', (() => {
    try { ask('alphafold', { mode: 'binder' }); return false; }
    catch (error) {
      return ['rfdiffusion', 'esm3', 'proteina'].every((n) => error.message.includes(n));
    }
  })());
}

// The engine that is told which molecule, through the browser agent.
//
// Its own block because it needs a structure with an ion in it, and because
// the thing worth pressing is the field no other engine has: a ligand that is
// in the file twice is one molecule to upstream, so the reply has to say which
// copy was sent and which were not.
section('a design around an ion goes through the browser agent');
{
  const ionPdb = (copies) => {
    const lines = [];
    let serial = 0;
    for (let residue = 1; residue <= 20; residue += 1) {
      for (const [atom, element] of [['N', 'N'], ['CA', 'C'], ['C', 'C'], ['O', 'O']]) {
        serial += 1;
        lines.push('ATOM  ' + String(serial).padStart(5) + ' ' + atom.padEnd(4)
          + ' GLY A' + String(residue).padStart(4) + '    '
          + (residue * 3.0).toFixed(3).padStart(8)
          + (atom === 'CA' ? 1 : 0).toFixed(3).padStart(8)
          + '   0.000  1.00  0.00          ' + element.padStart(2));
      }
    }
    for (const [x, seq] of [[6, 201], [57, 202]].slice(0, copies)) {
      serial += 1;
      lines.push('HETATM' + String(serial).padStart(5) + ' CA    CA A'
        + String(seq).padStart(4) + '    ' + x.toFixed(3).padStart(8)
        + '   4.000   0.000  1.00  0.00          CA');
    }
    return lines.join('\n') + '\nEND\n';
  };

  const askIon = (copies, extra = {}) => core.ACTIONS.spec({
    structure: { text: ionPdb(copies), name: 'ion.pdb' },
    engine: 'rfdiffusion_aa', mode: 'ligand', label: 'ion',
    settings: { lengthMin: 150, lengthMax: 150, numDesigns: 1 },
    ...extra,
  });

  const one = askIon(1);
  check('asking for rfdiffusion_aa builds an rfdiffusion_aa spec',
        one.spec.engine === 'rfdiffusion_aa', String(one.spec.engine));
  check('and it carries the ligand, which is the one field no click supplies',
        one.spec.target.ligand === 'CA', String(one.spec.target.ligand));
  check('the reply lists what the structure had to choose from',
        one.ligands.length === 1 && one.ligands[0].ion === true,
        JSON.stringify(one.ligands));
  check('its contig is the length to build, with no motif and no hotspots',
        one.spec.binder.contigs === '150-150' && one.spec.target.hotspots.length === 0);
  check('two copies with nothing picked is refused rather than resolved', (() => {
    try { askIon(2); return false; }
    catch (error) { return /more than one candidate/.test(error.message); }
  })());
  const narrowed = askIon(2, { site: 'chain A and resi 1-3' });
  check('a picked residue settles which copy, and the reply says which was dropped',
        narrowed.spec.target.ligandResidue.seq === 201
          && narrowed.dropped.join(',') === 'A202',
        JSON.stringify(narrowed.dropped));
  check('and says why, because upstream bonding both is not obvious',
        /ONE molecule/.test(narrowed.dropped_why || ''), narrowed.dropped_why);

  // RFdiffusion3, through the hosted agent's own tools.
  const campaign = await freshCampaign();
  const sent = [];
  const api = fakeApi();
  api.validate = async (spec) => {
    sent.push(spec);
    return { accepted: true, spec: { ...spec, preview: { document: { ligand: 'Z1' }, notes: [] } } };
  };
  const context = contextFor(campaign, api);
  await campaign.writeFile('ion.pdb', ionPdb(2));
  const dry = await tools.TOOLS.get('build_spec').run(context, {
    engine: 'rfdiffusion3', mode: 'ligand', file: 'ion.pdb', ligand: 'CA',
    site: 'chain A and resi 1-3', length_min: 90, length_max: 100,
    options: { buried: 'CA' },
  });
  check('the hosted agent can name the ligand, which it used to drop on the way',
        sent[0].target.ligands.length === 1 && sent[0].target.ligands[0].seq === 201,
        JSON.stringify(sent[0].target.ligands));
  check('its settings arrive as they were written', sent[0].run.buried === 'CA');
  check('a dry run shows the document the model would read',
        dry.spec.model_input.document.ligand === 'Z1');
  check('and which copy was chosen, and which were not',
        dry.spec.chose.length === 1 && dry.spec.dropped.join(',') === 'A202',
        JSON.stringify([dry.spec.chose, dry.spec.dropped]));
  const seen = await tools.TOOLS.get('inspect_site').run(context, {
    file: 'ion.pdb', site: 'chain A and resi 201',
  });
  check('a site lists the atoms it has, which is what a condition is written in',
        seen.atom_names.A201.atoms.join() === 'CA' && seen.atom_names.A201.residue === 'CA',
        JSON.stringify(seen.atom_names));
  // A site typed with spaces in a list, as a model types it, is the site it
  // meant; one that is still wrong comes back naming the word and the whole
  // expression, because the transcript is all anyone has afterwards.
  const spaced = await tools.TOOLS.get('inspect_site').run(context, {
    file: 'ion.pdb', site: '(chain A and resi 200, 201, 202)',
  });
  check('a list typed with spaces inside a bracket finds the same residue',
        spaced.atom_names && spaced.atom_names.A201 && spaced.atom_names.A201.residue === 'CA',
        JSON.stringify(spaced).slice(0, 200));
  const bad = await (async () => {
    try { await tools.TOOLS.get('inspect_site').run(context, { file: 'ion.pdb', site: '(resi 200 to 202)' }); return ''; }
    catch (error) { return error.message; }
  })();
  check('a site that does not parse names the stray word, the way out and the expression',
        /found "to"/.test(bad) && /resi 59-62/.test(bad) && /the expression was: \(resi 200 to 202\)/.test(bad),
        bad);
  const manual = await tools.TOOLS.get('rfd3_guide').run(context, { topic: 'rotor' });
  check('the manual reads the same here as on a laptop',
        /not part of the symmetry/.test(manual.text) && manual.topics.includes('errors'));
  check('and a section that is not there lists those that are', await (async () => {
    try { await tools.TOOLS.get('rfd3_guide').run(context, { topic: 'x' }); return false; }
    catch (error) { return /overview/.test(error.message); }
  })());
}

// Stage three, through the browser agent rather than through Python.
//
// This is the class of bug the two backends keep producing: the tool body here
// is hand-written against an API the Python half builds a spec for, so the two
// can mean different things by the same arguments and nothing fails. Checked by
// pressing the body and reading what reached the API.
section('scoring a site goes through the browser agent too');
{
  const campaign = await freshCampaign();
  const api = fakeApi();
  const context = contextFor(campaign, api);
  await campaign.writeFile('design.pdb',
                           readFileSync(join(root, 'tools/fixtures/1ubq.pdb'), 'utf8'));

  // One approval per set of arguments, like every other GPU tool out here.
  // `score` wraps that so each call below reads as the call rather than as
  // two lines of bookkeeping.
  const score = async (args) => {
    context.approved.add(tools.approvalKey('score_site', args));
    return tools.runTool(context, 'score_site', args);
  };

  check('scoring a site stops for an approval first', await (async () => {
    try {
      await tools.runTool(context, 'score_site', { file: 'design.pdb', residue: 'A-1' });
      return false;
    } catch (error) {
      return error instanceof tools.NeedsApproval
        && /models of the site/.test(error.why);
    }
  })());

  const byResidue = await score({ file: 'design.pdb', residue: 'A-45', samples: 30 });
  const [call, payload] = api.sent[api.sent.length - 1];
  check('a residue goes to the placer route', call === 'placer', call);
  check('and names the site the way PLACER reads it',
        payload.site.targetRes === 'A-45', JSON.stringify(payload.site));
  check('and the protocol is inferred from what was named',
        byResidue.protocol === 'pocket', byResidue.protocol);
  check('and the sample count is passed through',
        payload.settings.samples === 30, String(payload.settings.samples));
  check('and the reply carries the rule for reading a prmsd',
        byResidue.thresholds.good_prmsd === 2.0
        && /does not know/.test(byResidue.how_to_read));

  const byLigand = await score({ file: 'design.pdb', ligand: 'HEM' });
  const ligandPayload = api.sent[api.sent.length - 1][1];
  check('a ligand selects the other protocol on its own',
        byLigand.protocol === 'ligand', byLigand.protocol);
  check('and the ligand name is not truncated to one character',
        ligandPayload.site.predictLigand[0] === 'HEM',
        JSON.stringify(ligandPayload.site.predictLigand));
  check('two ligands tell PLACER that is deliberate', (await (async () => {
    await score({ file: 'design.pdb', ligand: ['HEM', 'B-NAP-501'] });
    return api.sent[api.sent.length - 1][1].site.predictMulti === true;
  })()));

  await score({ job: 4, design: 2, residue: 'A-10' });
  const [jobCall, jobId, index, settings] = api.sent[api.sent.length - 1];
  check('a job and a design go to the per-design route',
        jobCall === 'placerJob' && jobId === '4' && index === 2, `${jobCall} ${jobId} ${index}`);
  check('and the site travels with the settings, because the spec is built server-side',
        settings.site.targetRes === 'A-10', JSON.stringify(settings.site));

  check('and neither a file nor a job is an answer, not a crash', await (async () => {
    try { await score({ residue: 'A-1' }); return false; }
    catch (error) { return /a workspace .file., or a .job. and .design./.test(error.message); }
  })());
}

/* predicting a complex: the mirror of predict_structure in agent_tools.py */
{
  console.log('\npredicting a complex');
  const campaign = await freshCampaign();
  const api = fakeApi();
  const context = contextFor(campaign, api);
  await campaign.writeFile('design.pdb',
                           readFileSync(join(root, 'tools/fixtures/1ubq.pdb'), 'utf8'));
  await campaign.writeFile('target.a3m', '>a\nACD\n');
  const predict = async (args) => {
    context.approved.add(tools.approvalKey('predict_structure', args));
    return tools.runTool(context, 'predict_structure', args);
  };
  check('it stops for an approval that names what is being paid for', await (async () => {
    try { await tools.runTool(context, 'predict_structure', { file: 'design.pdb', samples: 3 }); }
    catch (error) {
      return error instanceof tools.NeedsApproval && /3 structures/.test(error.why);
    }
    return false;
  })());
  const said = await predict({ file: 'design.pdb', binder: 'B', msa: { A: 'target.a3m' },
                               pocket: 'A45,A48', recycles: 0, entities: [{ ccd: 'ATP' }] });
  const [route, payload] = api.sent[api.sent.length - 1];
  check('a file goes to the predict route with its coordinates',
        route === 'predict' && payload.pdb.includes('ATOM'), route);
  check('an alignment is sent as its text, not as a file name',
        payload.settings.msa.A === '>a\nACD\n');
  check('a pocket and an added ligand go with it',
        payload.settings.pocket.contacts === 'A45,A48'
        && payload.settings.add[0].ccd === 'ATP');
  check('nought recycles is sent, because it is a number', payload.settings.recycles === 0);
  check('the rule for reading the answer comes back with it',
        /no evidence either way/.test(said.how_to_read) && /not an affinity|none of it is an affinity/
          .test(said.how_to_read) && Boolean(said.no_alignment));
  await predict({ job: 4, design: 2, with_target: false });
  const [jobRoute, jobId, index, settings] = api.sent[api.sent.length - 1];
  check('a job and a design go to the per-design route',
        jobRoute === 'predictJob' && jobId === '4' && index === 2 && settings.withTarget === false);
  await predict({ entities: [{ type: 'protein', sequence: 'ACD' }] });
  const typed = api.sent[api.sent.length - 1][1];
  check('typed chains need no structure', typed.entities.length === 1 && !typed.pdb);
  check('and nothing at all is an answer, not a crash', await (async () => {
    try { await predict({ samples: 2 }); return false; }
    catch (error) { return /say what to predict/.test(error.message); }
  })());
  context.approved.add(tools.approvalKey('fold_design',
    { job: 4, folder: 'boltz1', fold_with: 'complex' }));
  await tools.runTool(context, 'fold_design', { job: 4, folder: 'boltz1', fold_with: 'complex' });
  const fold = api.sent[api.sent.length - 1];
  check('and a fold can say what checks it',
        fold[0] === 'foldJob' && fold[3].folder === 'boltz1' && fold[3].foldWith === 'complex');
}

/* docking: the mirror of dock_structures in agent_tools.py */
{
  console.log('\ndocking');
  const campaign = await freshCampaign();
  const api = fakeApi();
  const context = contextFor(campaign, api);
  await campaign.writeFile('ring.pdb',
                           readFileSync(join(root, 'tools/fixtures/1ubq.pdb'), 'utf8'));
  const two = [{ file: 'ring.pdb', site: 'A10-40', chains: 'AB' }, { job: 4, design: 1 }];
  const dry = await tools.runTool(context, 'dock_structures',
                                  { architecture: 'T32', components: two, dry_run: true });
  check('a dry run stops for nobody and queues nothing',
        dry.dry_run === true && api.sent.length === 1 && api.sent[0][0] === 'dockValidate');
  check('and comes back with what each component was taken for',
        dry.components[0].fold === 3 && dry.settings.keep === 10);
  let why = '';
  const args = { architecture: 'T32', components: two, num_docks: 4, lie_flat: 0.3,
                 termini_within: 12, keep_clashes: true, radius: '30-60' };
  try { await tools.runTool(context, 'dock_structures', args); }
  catch (error) { why = error instanceof tools.NeedsApproval ? error.why : `threw ${error.message}`; }
  check('the real one stops for an approval that names the job', /T32/.test(why), why);
  context.approved.add(tools.approvalKey('dock_structures', args));
  const said = await tools.runTool(context, 'dock_structures', args);
  const [route, payload] = api.sent[api.sent.length - 1];
  check('a file travels as coordinates and a design as its job',
        route === 'dock' && payload.bodies[0].pdb.includes('ATOM')
        && payload.bodies[1].job === 4 && payload.bodies[1].design === 1
        && !payload.bodies[1].pdb);
  check('a site is what the server calls `allowed`', payload.bodies[0].allowed === 'A10-40');
  check('every setting is sent under the name the runner reads',
        payload.settings.keep === 4 && payload.settings.flatness === 0.3
        && payload.settings.terminiDistance === 12 && payload.settings.keepClashes === true
        && payload.settings.radius === '30-60');
  check('the rule for reading a score comes back with the job',
        /not an energy/.test(said.how_to_read) && said.notes[0] === 'a note');
  for (const [given, expected] of [
    [{ architecture: 'C3' }, /`components` is a list/],
    [{ architecture: 'C3', components: ['ring.pdb'] }, /every component is an object/],
    [{ architecture: 'C3', components: [{}], dry_run: true }, /needs a `file`/],
  ]) {
    let message = '';
    try { await tools.runTool(context, 'dock_structures', given); }
    catch (error) { message = error.message; }
    check('a malformed component is a sentence, before anybody is asked to pay',
          expected.test(message), message);
  }
  await campaign.writeFile('mock-ring.pdb',
                           readFileSync(join(root, 'tools/fixtures/1ubq.pdb'), 'utf8'));
  let refused = '';
  try {
    await tools.runTool(context, 'dock_structures',
                        { architecture: 'C3', components: [{ file: 'mock-ring.pdb' }], dry_run: true });
  } catch (error) { refused = error.message; }
  check('placeholder geometry is not docked', /placeholder/.test(refused), refused);
  const page = await tools.TOOLS.get('dock_guide').run(context, {});
  check('the manual opens at its overview and lists the rest',
        page.topic === 'overview' && page.topics.includes('tables'));
  check('and the other manual is still the other manual',
        (await tools.TOOLS.get('rfd3_guide').run(context, { topic: 'rotor' })).text.length > 200
        && !(await tools.TOOLS.get('rfd3_guide').run(context, {})).topics.includes('tables'));
  // The two tables are written in two languages and have to say one thing.
  const python = readFileSync(join(root, 'proteincad/agent_tools.py'), 'utf8');
  const script = readFileSync(join(root, 'web/src/agent/tools.js'), 'utf8');
  const pairs = (text, pattern) => {
    const block = text.slice(text.indexOf('DOCK_SETTINGS = {'));
    return [...block.slice(0, block.indexOf('}')).matchAll(pattern)]
      .map(([, a, b]) => `${a}:${b}`).sort().join(',');
  };
  check('both agents call every docking setting the same thing',
        pairs(python, /"(\w+)": "(\w+)"/g) === pairs(script, /(\w+): '(\w+)'/g)
        && pairs(python, /"(\w+)": "(\w+)"/g).length > 100);
}

/* linking: the mirror of link_lobes in agent_tools.py */
{
  console.log('\nlinking two lobes');
  const campaign = await freshCampaign();
  const api = fakeApi();
  const context = contextFor(campaign, api);
  // Calmodulin is two lobes and a linker. The N-lobe (5-64) and the C-lobe
  // (93-147) are two independently placed domains whose true linker is known:
  // 28 residues in the crystal. Same fixture, same numbers, as the Python half.
  const cam = readFileSync(join(root, 'tools/fixtures/calmodulin-1cll.pdb'), 'utf8');
  const piece = (first, last) => `${cam.split('\n').filter((line) => line.startsWith('ATOM')
    && Number(line.slice(22, 26)) >= first && Number(line.slice(22, 26)) <= last).join('\n')}\nEND\n`;
  await campaign.writeFile('lobe-n.pdb', piece(5, 64));
  await campaign.writeFile('lobe-c.pdb', piece(93, 147));
  const two = [{ file: 'lobe-n.pdb' }, { file: 'lobe-c.pdb' }];
  const residuesOf = (text) => [...new Set(text.split('\n').filter((line) => line.startsWith('ATOM'))
    .map((line) => Number(line.slice(22, 26))))];

  const plan = await tools.runTool(context, 'link_lobes', { lobes: two, dry_run: true });
  check('a dry run stops for nobody, writes the lobes file and queues nothing',
        plan.dry_run === true && !plan.job && !api.sent.some(([route]) => route === 'submit')
        && (await campaign.readFile(plan.file)).includes('ATOM'), plan.file);
  check('and is free where a real run is not',
        tools.costOf(context, 'link_lobes', { lobes: two, dry_run: true }) === 'none'
        && tools.costOf(context, 'link_lobes', { lobes: two }) === 'gpu');
  check('the gap is the one the Python agent measures, to the same hundredth',
        plan.gap.distance === 43.02 && plan.gap.shortest_length === 11
        && plan.length === 14 && plan.gap.share_of_reach === 0.75
        && plan.gap.from === 'A60' && plan.gap.to === 'A75', JSON.stringify(plan.gap));
  check('the contig and the numbering are the same too',
        plan.contigs === 'A1-60/14-14/A75-129'
        && plan.numbering.lobe_2 === 'A75-129' && plan.numbering.linker === 'A61-74'
        && plan.lobes[0].offset === -4 && plan.lobes[1].offset === -18,
        plan.contigs);
  const written = residuesOf(await campaign.readFile(plan.file));
  check('the file has both lobes whole in one chain, and nothing in the linker\'s room',
        written.length === 115 && written[59] === 60 && written[60] === 75
        && !(await campaign.readFile(plan.file)).split('\n')
          .some((line) => line.startsWith('ATOM') && line[21] !== 'A'),
        `${written.length} residues`);
  check('the linker the crystal has is accepted, at under half its reach',
        (await tools.runTool(context, 'link_lobes', { lobes: two, dry_run: true, length: 28 }))
          .gap.share_of_reach < 0.5);

  for (const [label, given, expected] of [
    ['a linker too short to span the gap', { lobes: two, length: 8 },
     /A64 to A93[\s\S]*3\.8[\s\S]*shortest that can span them is 11/],
    ['an attachment point that is not the end',
     { lobes: [{ file: 'lobe-n.pdb', attach: 60 }, two[1]] }, /A61-64 \(4 residues\)[\s\S]*crop_structure/],
    ['the far end of the second lobe',
     { lobes: [two[0], { file: 'lobe-c.pdb', attach: 147 }] }, /start of a chain/],
    ['one lobe', { lobes: [two[0]] }, /exactly two/],
    ['a lobe laid over itself', { lobes: [two[0], two[0]] }, /overlap/],
  ]) {
    let said = '';
    try { await tools.runTool(context, 'link_lobes', { ...given, dry_run: true }); }
    catch (error) { said = error instanceof tools.ToolError ? error.message : `threw ${error.message}`; }
    check(`${label} is refused as a sentence`, expected.test(said), said.slice(0, 110));
  }

  const asked = { lobes: two, length: 20, num_designs: 3, seed: 5 };
  let why = '';
  try { await tools.runTool(context, 'link_lobes', asked); }
  catch (error) { why = error instanceof tools.NeedsApproval ? error.why : `threw ${error.message}`; }
  check('a real run stops for an approval, and nothing is queued before it',
        /hosted GPU/.test(why) && !api.sent.some(([route]) => route === 'submit'), why);
  context.approved.add(tools.approvalKey('link_lobes', asked));
  const sent = await tools.runTool(context, 'link_lobes', asked);
  const [route, spec] = api.sent[api.sent.length - 1];
  check('approved, it queues one motif job through the validator first',
        route === 'submit' && sent.job === '7' && spec.mode === 'motif'
        && api.sent.some(([step]) => step === 'validate'), String(spec.mode));
  check('with the plan\'s contig, on the one chain',
        spec.binder.contigs === 'A1-60/20-20/A81-135', spec.binder.contigs);
  check('and both lobes whole in what is sent -- no crop took a residue',
        residuesOf(spec.target.pdb).length === 115
        && residuesOf(spec.target.pdb)[60] === 81, `${residuesOf(spec.target.pdb).length} residues`);
  check('the options asked for are the ones that went',
        spec.run.numDesigns === 3 && spec.run.seed === 5);
  check('and the reply points at what comes next',
        /assemble_complex/.test(sent.note) && sent.numbering.lobe_2 === 'A81-135');

  // An ion in a lobe goes into the lobes file, because it is the person's, but it is
  // not a protein residue and RFdiffusion is not handed it: what is sent is the polymer.
  const ion = 'HETATM 9001 CA    CA A 200      12.000  13.000  14.000  1.00 20.00          CA\n';
  await campaign.writeFile('ion-lobe.pdb', piece(93, 147).replace('END\n', '') + ion + 'END\n');
  const withIon = await tools.runTool(context, 'link_lobes',
                                      { lobes: [two[0], { file: 'ion-lobe.pdb' }], dry_run: true });
  check('an ion in a lobe is named as not carried, and the plan is the one without it',
        withIon.not_carried.length === 1 && /CA/.test(withIon.not_carried[0])
        && withIon.contigs === plan.contigs, JSON.stringify(withIon.not_carried));
  const ionArgs = { lobes: [two[0], { file: 'ion-lobe.pdb' }], length: 20 };
  context.approved.add(tools.approvalKey('link_lobes', ionArgs));
  await tools.runTool(context, 'link_lobes', ionArgs);
  const ionSpec = api.sent[api.sent.length - 1][1];
  check('and what a real run sends is the polymer: the ion is not in it',
        !ionSpec.target.pdb.includes('HETATM') && residuesOf(ionSpec.target.pdb).length === 115,
        `${ionSpec.target.pdb.split('\n').filter((l) => l.startsWith('HETATM')).length} HETATM lines`);

  await campaign.writeFile('mock-lobe.pdb', piece(5, 64));
  const marked = await tools.runTool(context, 'link_lobes',
                                     { lobes: [{ file: 'mock-lobe.pdb' }, two[1]], dry_run: true });
  check('a dry run over placeholder geometry says so, and the file it writes carries the marker',
        marked.placeholder_input === true && placeholder.isPlaceholder(await campaign.readFile(marked.file)),
        marked.warning && marked.warning.slice(0, 50));
  const mockArgs = { lobes: [{ file: 'mock-lobe.pdb' }, two[1]] };
  context.approved.add(tools.approvalKey('link_lobes', mockArgs));
  const queuedBefore = api.sent.filter(([step]) => step === 'submit').length;
  let refused = '';
  try { await tools.runTool(context, 'link_lobes', mockArgs); }
  catch (error) { refused = error.message; }
  check('and a real run over it is refused, not queued', /placeholder/.test(refused)
        && api.sent.filter(([step]) => step === 'submit').length === queuedBefore, refused.slice(0, 80));

  /* ------------------------------- a segment inserted into the MIDDLE of a chain
   *
   * Calmodulin's own central linker, 65-92, put back between the two lobes it
   * joins. The body with a hole in it is made the only way it can be -- the two
   * lobes merged as one chain, because a crop keeps everything between the ends
   * of a span -- and what the junctions have to come back as is the crystal's own
   * CA-CA bond across each of them. Same numbers as the Python agent's
   * test_link_lobes, because it is the same arithmetic over the same fixture.
   */
  await campaign.writeFile('middle.pdb', piece(65, 92));
  const twoLobes = await tools.runTool(context, 'merge_structures', {
    parts: [{ file: 'lobe-n.pdb', as_chain: 'A' }, { file: 'lobe-c.pdb', as_chain: 'A' }],
    name: 'two-lobes.pdb',
  });
  check('the body with a hole in it is two lobes as one chain, A1-60 and A101-155',
        twoLobes.chains.A.ranges.join(',') === 'A1-60,A101-155' && twoLobes.fit.clashes === 0,
        JSON.stringify(twoLobes.chains));
  // The whole fixture, calciums and all, for the site refusal; and a body with a
  // second hole in it, which is still refused.
  await campaign.writeFile('cam.pdb', cam);
  await campaign.writeFile('holey-body.pdb', (await campaign.readFile('two-lobes.pdb'))
    .split('\n').filter((line) => !(line.startsWith('ATOM')
      && Number(line.slice(22, 26)) >= 30 && Number(line.slice(22, 26)) <= 33)).join('\n'));
  const put = await tools.runTool(context, 'link_lobes', {
    lobes: [{ file: 'two-lobes.pdb' }, { file: 'middle.pdb' }],
    insert_after: 60, dry_run: true,
  });
  check('the lid goes in mid-chain, and the contig is one linear chain with two builds',
        put.contigs === 'A1-60/3-3/A64-91/3-3/A95-149' && put.inserted_into === 'A60',
        put.contigs);
  check('both junctions are measured, and each is the crystal\'s own CA-CA bond',
        put.junctions.length === 2
        && put.junctions.map((j) => j.distance).join(',') === '3.84,3.8'
        && put.junctions.map((j) => j.joins).join(' | ') === 'A60 to A65 | A92 to A101'
        && put.junctions.every((j) => j.shortest_length === 1 && j.length === 3),
        JSON.stringify(put.junctions.map((j) => [j.joins, j.distance, j.shortest_length])));
  check('the numbering names all five pieces, and the room is exactly the two linkers',
        JSON.stringify(put.numbering) === JSON.stringify({
          body_1: 'A1-60', linker_1: 'A61-63', segment: 'A64-91',
          linker_2: 'A92-94', body_2: 'A95-149' })
        && put.lengths.join(',') === '3,3' && put.length === 6 && put.residues === 149,
        JSON.stringify(put.numbering));
  check('and each written part says where it came from and how to convert a number',
        put.lobes.map((l) => `${l.original}->${l.numbered}@${l.offset}`).join(' ')
        === 'A1-60->A1-60@0 A65-92->A64-91@-1 A101-155->A95-149@-6',
        put.lobes.map((l) => l.offset).join(','));
  check('the segment\'s clash with the body is counted without the junction residues',
        put.segment_fit.clashes === 1 && put.segment_fit.segment_atoms === 218
        && put.segment_fit.clashes_per_atom === 0.005, JSON.stringify(put.segment_fit));
  const back = residuesOf(await campaign.readFile(put.file));
  check('the file it wrote is one chain of all three parts, nothing in either linker\'s room',
        back.length === 143 && back[59] === 60 && back[60] === 64 && back[87] === 91
        && back[88] === 95 && back[back.length - 1] === 149,
        `${back.length} residues, ${back[59]}/${back[60]} and ${back[87]}/${back[88]}`);

  for (const [label, given, expected] of [
    ['`attach` alongside `insert_after`',
     { lobes: [{ file: 'two-lobes.pdb', attach: 60 }, { file: 'middle.pdb' }], insert_after: 60 },
     /`attach` is the chain end a linker joins[\s\S]*`insert_after` alone/],
    ['a cut between two residues of one helix',
     { lobes: [{ file: 'cam.pdb' }, { file: 'middle.pdb', shift: [60, 0, 0] }], insert_after: 10 },
     /A10 and A11 are both in the same helix \(A5-19, 15 residues\)[\s\S]*A19 or A4 instead[\s\S]*allow_cut_in_structure/],
    ['a junction too short to reach',
     { lobes: [{ file: 'two-lobes.pdb' }, { file: 'middle.pdb', shift: [30, 0, 0] }],
       insert_after: 60, length: 1 },
     /the first linker's attachment points \(A60 to A65\) are 29\.7 A apart[\s\S]*shortest that can span them is 7/],
    ['a segment that is inside the body',
     { lobes: [{ file: 'two-lobes.pdb' }, { file: 'lobe-n.pdb' }], insert_after: 60 },
     /the segment is inside the held body: \d+ atom pairs closer than 2\.5 A[\s\S]*more than 0\.1 is an overlap/],
    ['an insertion that cuts a calcium site',
     { lobes: [{ file: 'cam.pdb' }, { file: 'middle.pdb' }], insert_after: 22 },
     /A22, which the first linker joins, is 2\.5 A from CA A149 -- inside 4\.5 A[\s\S]*strip_ligand/],
    ['`insert_after` at the last residue of the body',
     { lobes: [{ file: 'cam.pdb' }, { file: 'middle.pdb' }], insert_after: 147 },
     /which is the last residue of the held body, so this is not an insertion/],
    ['`insert_after` naming a residue the body has not got',
     { lobes: [{ file: 'cam.pdb' }, { file: 'middle.pdb' }], insert_after: 900 },
     /has no residue 900 in chain A; it runs 4-147/],
    ['`insert_after` spelled as something else',
     { lobes: [{ file: 'cam.pdb' }, { file: 'middle.pdb' }], insert_after: 'the long loop' },
     /`insert_after` is one residue of the held body, like 121 or A121/],
    ['`insert_after` naming the wrong chain',
     { lobes: [{ file: 'cam.pdb' }, { file: 'middle.pdb' }], insert_after: 'B22' },
     /names chain B, and the held body is chain A/],
    ['a second hole in the held body',
     { lobes: [{ file: 'holey-body.pdb' }, { file: 'middle.pdb' }], insert_after: 60 },
     /is missing residues 30-33 of chain A[\s\S]*bonded/],
  ]) {
    let said = '';
    try { await tools.runTool(context, 'link_lobes', { ...given, dry_run: true }); }
    catch (error) { said = error instanceof tools.ToolError ? error.message : `threw ${error.message}`; }
    check(`${label} is refused as a sentence`, expected.test(said), said.slice(0, 140));
  }

  const forced = await tools.runTool(context, 'link_lobes', {
    lobes: [{ file: 'cam.pdb' }, { file: 'middle.pdb', shift: [60, 0, 0] }],
    insert_after: 10, allow_cut_in_structure: true, dry_run: true,
  });
  check('and `allow_cut_in_structure` cuts the helix anyway, saying where it did it',
        forced.cut.after === 'A10' && forced.cut.element.before === 'helix'
        && forced.cut.element.after === 'helix' && forced.cut.removed === 0,
        JSON.stringify(forced.cut));
  const pair = await tools.runTool(context, 'link_lobes', {
    lobes: [{ file: 'two-lobes.pdb' }, { file: 'middle.pdb' }],
    insert_after: 'A60', length: [4, 7], dry_run: true,
  });
  check('a length for each junction is taken, and A60 names the same residue as 60',
        pair.contigs === 'A1-60/4-4/A65-92/7-7/A100-154' && pair.lengths.join(',') === '4,7',
        pair.contigs);

  // The acceptance chain the playbook runs after a link: the written file read
  // back by the tools that judge it, and the spec a real run would send.
  const geometry = await tools.runTool(context, 'measure_structure',
                                       { file: put.file, split: 'chain A and resi 64-91' });
  check('the written file reads back as one chain, and the segment reads as a lobe of it',
        geometry.residues === 143 && geometry.architecture
        && /lobe|body/.test(JSON.stringify(geometry.architecture)),
        `${geometry.residues} residues; ${JSON.stringify(geometry.architecture).slice(0, 90)}`);
  const stereo = await tools.runTool(context, 'stereochemistry', { file: put.file });
  check('and through the repo\'s own van der Waals overlap check, not this tool\'s',
        typeof stereo.overlaps.count === 'number' && stereo.overlaps.count === 20,
        `${stereo.overlaps.count} overlaps, worst ${stereo.overlaps.worst[0].distance} A `
        + `at ${stereo.overlaps.worst[0].atoms.join('/')}`);
  const built = await tools.runTool(context, 'build_spec', {
    file: put.file, mode: 'motif', site: 'polymer', contigs: put.contigs,
    length_min: put.residues, length_max: put.residues,
  });
  check('and the five-field contig validates as a motif spec, unchanged',
        JSON.stringify(built).includes(put.contigs), put.contigs);

  // --------------------------------------------- the same thing, on 4AKE
  // A protein nobody here chose, with a lid whose boundaries are published:
  // adenylate kinase, LID 122-159 (Beckstein et al. 2009, web/data/known-states.json).
  // Cut it out, put it back, and the junctions have to be the crystal's own.
  const ake = join(root, 'data/cache/4ake.cif');
  if (!existsSync(ake)) {
    console.log('       4ake.cif is not in data/cache, so the lid round trip is not run.');
    console.log('       curl -o data/cache/4ake.cif https://files.rcsb.org/download/4AKE.cif');
  } else {
    await campaign.writeFile('4ake.cif', readFileSync(ake, 'utf8'));
    const lid = await tools.runTool(context, 'crop_structure', {
      file: '4ake.cif', site: 'chain A and resi 122-159', radius: 0.5, name: 'ak-lid.pdb' });
    const core = [];
    for (const [span, out] of [['1-121', 'ak-core-n.pdb'], ['160-214', 'ak-core-c.pdb']]) {
      core.push((await tools.runTool(context, 'crop_structure', {
        file: '4ake.cif', site: `chain A and resi ${span}`, radius: 0.5, name: out })).file);
    }
    const akBody = await tools.runTool(context, 'merge_structures', {
      parts: core.map((file) => ({ file, as_chain: 'A' })), name: 'ak-body.pdb' });
    check('4AKE: the lid is 38 residues and the body is the core in two pieces',
          lid.residues === 38 && akBody.chains.A.ranges.join(',') === 'A1-121,A201-255',
          `${lid.residues} / ${JSON.stringify(akBody.chains.A.ranges)}`);
    const relinked = await tools.runTool(context, 'link_lobes', {
      lobes: [{ file: 'ak-body.pdb' }, { file: 'ak-lid.pdb' }],
      insert_after: 'A121', dry_run: true });
    check('and putting it back reproduces the crystal\'s own junctions, to the hundredth',
          relinked.junctions.map((j) => j.distance).join(',') === '3.79,3.81'
          && relinked.junctions.every((j) => j.shortest_length === 1),
          JSON.stringify(relinked.junctions.map((j) => [j.joins, j.distance])));
    check('with the lid clear of the core everywhere but the two junctions',
          relinked.segment_fit.clashes === 0 && relinked.segment_fit.segment_atoms === 290
          && relinked.fit.clashes === 8, JSON.stringify(relinked.segment_fit));
    check('and the contig keeps the core whole and builds only the two linkers',
          relinked.contigs === 'A1-121/3-3/A125-162/3-3/A166-220'
          && relinked.residues === 220, relinked.contigs);
    // The strongest form of the round trip: every atom of the core and the lid
    // comes back, in order, with the same name and in the same place. A
    // renumbering is allowed; a moved atom is not.
    const atomsOf = (text) => text.split('\n').filter((line) => line.startsWith('ATOM'))
      .map((line) => [line.slice(12, 16).trim(), line.slice(17, 20).trim(),
                      Number(line.slice(30, 38)), Number(line.slice(38, 46)),
                      Number(line.slice(46, 54))]);
    const went = [...atomsOf(await campaign.readFile('ak-core-n.pdb')),
                  ...atomsOf(await campaign.readFile('ak-lid.pdb')),
                  ...atomsOf(await campaign.readFile('ak-core-c.pdb'))];
    const came = atomsOf(await campaign.readFile(relinked.file));
    const moved = went.length === came.length
      ? went.filter(([name, resn, x, y, z], k) => came[k][0] !== name || came[k][1] !== resn
          || Math.hypot(x - came[k][2], y - came[k][3], z - came[k][4]) > 0.0005).length
      : -1;
    check('and every atom of the core and the lid comes back where it was, unmoved',
          went.length === 1656 && came.length === 1656 && moved === 0,
          `${went.length} atoms in, ${came.length} out, ${moved} moved or renamed`);
    let cutInStrand = '';
    try {
      await tools.runTool(context, 'link_lobes', {
        lobes: [{ file: '4ake.cif', chains: 'A' }, { file: 'ak-lid.pdb', shift: [40, 0, 0] }],
        insert_after: 124, dry_run: true });
    } catch (error) { cutInStrand = error.message; }
    check('4AKE: a cut inside the 123-126 strand is refused, naming it and the loop ends',
          /A124 and A125 are both in the same strand \(A123-126, 4 residues\)/.test(cutInStrand)
          && /A126 or A122 instead/.test(cutInStrand), cutInStrand.slice(0, 120));
  }

  // One implementation, two agents, so both suites have to be held to the SAME
  // numbers off the same fixture. The browser half is the block above; this
  // reads the Python half and looks for each of them in it. A re-baseline on one
  // side alone is what this notices -- the kind of drift the two-agent contract
  // exists to stop.
  const pythonChecks = readFileSync(join(root, 'tools/check_agent.py'), 'utf8');
  const shared = ['A1-60/3-3/A64-91/3-3/A95-149', 'A1-60/4-4/A65-92/7-7/A100-154',
                  'A1-121/3-3/A125-162/3-3/A166-220', '[3.84, 3.8]', '[3.79, 3.81]',
                  'A5-19, 15 residues', 'A123-126, 4 residues', '2.5 A from CA A149',
                  '(A60 to A65) are 29.7 A apart', '2217 atom pairs closer than 2.5 A',
                  '"segment_atoms"] == 218', '"segment_atoms"] == 290',
                  'atoms in, {len(came)} out'];
  const missing = shared.filter((s) => !pythonChecks.includes(s));
  check('the Python agent is held to the same insertion numbers, off the same fixture',
        missing.length === 0, missing.join(' | '));
}

/**
 * Turn part of a structure about z, by an angle that may vary along the chain.
 *
 * Two uses, and the difference between them is the whole of what the
 * rigid-body refusal is for. A constant angle above some residue is a rigid
 * turn of one part against another -- what `place` and `merge_structures`
 * produce, and what is refused. An angle that grows along the chain twists it
 * progressively, so no contiguous part is rigid against any other, which is
 * what a sampled second conformation looks like and is allowed through.
 */
const bend = (text, angleOf) => text.split('\n').map((line) => {
  if (!line.startsWith('ATOM')) return line;
  const turn = angleOf(parseInt(line.slice(22, 26), 10)) * Math.PI / 180;
  if (!turn) return line;
  const c = Math.cos(turn);
  const s = Math.sin(turn);
  const x = parseFloat(line.slice(30, 38));
  const y = parseFloat(line.slice(38, 46));
  const z = parseFloat(line.slice(46, 54));
  return line.slice(0, 30) + (x * c - y * s).toFixed(3).padStart(8)
    + (x * s + y * c).toFixed(3).padStart(8) + z.toFixed(3).padStart(8) + line.slice(54);
}).join('\n');

/* what chooses the sequence: the mirror of `sequencer` in agent_tools.py */
section('choosing the sequence goes through the browser agent too');
{
  const campaign = await freshCampaign();
  const api = fakeApi();
  const context = contextFor(campaign, api);
  await campaign.writeFile('ring.pdb', readFileSync(join(root, 'tools/fixtures/1ubq.pdb'), 'utf8'));
  const fold = async (args) => {
    context.approved.add(tools.approvalKey('fold_design', args));
    return tools.runTool(context, 'fold_design', args);
  };
  const lastSettings = () => {
    const sent = api.sent[api.sent.length - 1];
    return sent[0] === 'foldJob' ? sent[3] : sent[1].settings;
  };

  await fold({ job: 4, design: 1 });
  const plain = lastSettings();
  check('a fold that says nothing about the sequence designer carries nothing about it',
        !('sequencer' in plain) && !('noise' in plain) && !('sideChains' in plain),
        JSON.stringify(plain));
  const named = await fold({ job: 4, design: 1, sequencer: 'ligandmpnn', noise: 0.2,
                             side_chain_context: true });
  const asked = lastSettings();
  check('LigandMPNN, its noise and its side-chain context are named as the builders name them',
        asked.sequencer === 'ligandmpnn' && asked.noise === 0.2 && asked.sideChains === true,
        JSON.stringify(asked));
  check('and the reply says which was asked for, so a reader need not go and look',
        named.sequencer === 'ligandmpnn' && named.noise === 0.2, JSON.stringify(named));
  check('left out, it says `auto`, which is what the server settles',
        (await fold({ job: 4, design: 1 })).sequencer === 'auto');
  await fold({ job: 4, design: 1, sequencer: 'AUTO', noise: '0.3' });
  check('a name is read in any case and a noise typed as text is a number',
        lastSettings().sequencer === 'auto' && lastSettings().noise === 0.3, JSON.stringify(lastSettings()));
  check('a noise that is not a number is a sentence and not a request', await (async () => {
    try { await fold({ job: 4, sequencer: 'ligandmpnn', noise: 'quiet' }); return false; }
    catch (error) { return error instanceof tools.ToolError && /angstroms/.test(error.message); }
  })());
  await fold({ file: 'ring.pdb', chains: 'A', sequencer: 'proteinmpnn' });
  const [route, payload] = api.sent[api.sent.length - 1];
  check('a workspace file carries it in the settings of the fold route',
        route === 'fold' && payload.settings.sequencer === 'proteinmpnn', route);
  await campaign.writeFile('ring-twisted.pdb',
                           bend(readFileSync(join(root, 'tools/fixtures/1ubq.pdb'), 'utf8'),
                                (n) => n * 0.9));
  await fold({ states: [{ file: 'ring.pdb', chains: 'A' },
                        { file: 'ring-twisted.pdb', chains: 'A' }],
               sequencer: 'ligandmpnn' });
  check('and so do several states',
        api.sent[api.sent.length - 1][1].settings.sequencer === 'ligandmpnn');

  // The tool's own schema, which is what the model is shown.
  const exported = JSON.parse(readFileSync(join(root, 'web/agent-tools.json'), 'utf8'));
  const list = Array.isArray(exported) ? exported : exported.tools;
  const entry = list.find((t) => t.name === 'fold_design');
  const props = (entry.parameters || entry.input_schema || {}).properties || {};
  check('the exported schema offers all three arguments',
        ['sequencer', 'noise', 'side_chain_context'].every((k) => k in props),
        Object.keys(props).filter((k) => /seq|noise|side/.test(k)).join(','));
  check('with the names and the numbers the worker has',
        JSON.stringify(props.sequencer.enum)
          === '["auto","proteinmpnn","ligandmpnn","dynamicmpnn"]'
        && JSON.stringify(props.noise.enum) === '[0.05,0.1,0.2,0.3]', JSON.stringify(props.noise));
  check('and the description says when to name it and what not to read into it',
        /LigandMPNN/.test(entry.description) && /not a fold check/.test(entry.description)
        && /ONE rule for ties|only some of the chains of a tie/.test(entry.description));

  // What is said on the way back: held to the Python agent's wording.
  const record = { name: 'seq_01', metrics: { sequencer: 'ligandmpnn', source: 'ligandmpnn',
                                              mpnn_confidence: 0.56, ligand_confidence: 0.6 } };
  const handed = await tools.runTool(contextFor(campaign, fakeApi({
    job: { id: '9', status: 'done', designs: [record] } })), 'save_result', { job: 9, design: 0 });
  check('a LigandMPNN design is handed over with how to read it', /not a fold check/.test(handed.how_to_read || ''));
  const python = readFileSync(join(root, 'proteincad/agent_tools.py'), 'utf8');
  const script = readFileSync(join(root, 'web/src/agent/tools.js'), 'utf8');
  const words = (text, start, quote) => {
    const block = text.slice(text.indexOf(start));
    const end = block.indexOf(quote === '"' ? '\n\n\n' : ';\n');
    return [...block.slice(0, end).matchAll(quote === '"' ? /"((?:[^"\\]|\\.)*)"/g : /'((?:[^'\\]|\\.)*)'|"((?:[^"\\]|\\.)*)"/g)]
      .map((m) => (m[1] ?? m[2]).replace(/\\'/g, "'")).join('');
  };
  const said = (text, start, quote) => words(text, start, quote).replace(/\s+/g, ' ').trim();
  check('and it is the Python agent’s sentence, word for word',
        said(python, 'LIGANDMPNN_READING = (', '"') === said(script, 'const LIGANDMPNN_READING =', "'")
        && said(python, 'LIGANDMPNN_READING = (', '"').length > 200,
        said(python, 'LIGANDMPNN_READING = (', '"').slice(0, 80));
}

/* 1 Dec 2026: Bob named `runner: "ligandmpnn"` on the hosted site, which has no such
   runner. The argument was dropped, the job queued on the GPU, the reply said
   `runner: 'cloud'`, and the failure read as that runner having failed. */
section('a runner that is not on the hosted site is refused, not dropped');
{
  const campaign = await freshCampaign();
  const api = fakeApi();
  const context = contextFor(campaign, api);
  await campaign.writeFile('closed.pdb', readFileSync(join(root, 'tools/fixtures/1ubq.pdb'), 'utf8'));
  const attempt = async (args, approve = false) => {
    if (approve) context.approved.add(tools.approvalKey('fold_design', args));
    try { return { out: await tools.runTool(context, 'fold_design', args) }; }
    catch (error) { return { error }; }
  };
  const before = api.sent.length;

  const named = await attempt({ file: 'closed.pdb', chains: ['A'], runner: 'ligandmpnn',
                                sequencer: 'ligandmpnn' });
  const said = (named.error && named.error.message) || '';
  check('naming the local `ligandmpnn` runner out here is a refusal, not a queued job',
        named.error instanceof tools.ToolError && api.sent.length === before, said.slice(0, 90));
  check('and it comes before the approval, which nothing the GPU says would change',
        !(named.error instanceof tools.NeedsApproval));
  check('and says LigandMPNN is a sequencer here, and what to leave out',
        /sequencer: "ligandmpnn"/.test(said) && /leave `runner` out/.test(said), said.slice(0, 160));

  const other = await attempt({ file: 'closed.pdb', chains: ['A'], runner: 'mock' });
  check('any other name is refused with the way out', other.error instanceof tools.ToolError
        && /Leave `runner` out/.test(other.error.message) && api.sent.length === before,
        other.error && other.error.message.slice(0, 90));

  for (const runner of [undefined, '', 'cloud', 'ec2']) {
    const args = { file: 'closed.pdb', chains: ['A'], ...(runner === undefined ? {} : { runner }) };
    const ran = await attempt(args, true);
    check(`${runner === undefined ? 'no runner' : `\`${runner || '(blank)'}\``} is the one runner there is, and queues`,
          ran.out && ran.out.job !== undefined, ran.error && ran.error.message.slice(0, 90));
  }

  const exported = JSON.parse(readFileSync(join(root, 'web/agent-tools.json'), 'utf8'));
  const listed = Array.isArray(exported) ? exported : exported.tools;
  const fold = listed.find((t) => t.name === 'fold_design');
  const runner = ((fold.parameters || fold.input_schema || {}).properties || {}).runner || {};
  check('and the schema Bob is shown says what `runner` is, and where LigandMPNN is chosen',
        /sequencer/.test(runner.description || '') && /hosted/.test(runner.description || ''),
        JSON.stringify(runner).slice(0, 120));
}

/* per-state weights: what turns multi-state compatibility into a preference */
section('a state can be weighted, and negatively');
{
  const campaign = await freshCampaign();
  const api = fakeApi();
  const context = contextFor(campaign, api);
  const pdb = readFileSync(join(root, 'tools/fixtures/1ubq.pdb'), 'utf8');
  await campaign.writeFile('closed.pdb', pdb);
  // Progressively twisted, so this is a second state the rigid-body refusal
  // has no business stopping -- these tests are about the weights.
  await campaign.writeFile('open.pdb', bend(pdb, (n) => n * 0.9));
  const fold = async (args) => {
    context.approved.add(tools.approvalKey('fold_design', args));
    return tools.runTool(context, 'fold_design', args);
  };
  const sentStates = () => api.sent[api.sent.length - 1][1].states;

  const two = [{ file: 'closed.pdb', chains: 'A' }, { file: 'open.pdb', chains: 'A' }];
  await fold({ states: two });
  check('a state that says nothing about its weight is sent at 1',
        sentStates().every((s) => s.weight === 1), JSON.stringify(sentStates().map((s) => s.weight)));

  const asked = await fold({ states: [{ file: 'closed.pdb', chains: 'A', weight: 1 },
                                      { file: 'open.pdb', chains: 'A', weight: -0.5 }] });
  check('a negative weight reaches the fold route as it was written',
        JSON.stringify(sentStates().map((s) => s.weight)) === '[1,-0.5]',
        JSON.stringify(sentStates().map((s) => s.weight)));
  check('and the reply names which conformation carries which weight',
        asked.weights_by_state['closed.pdb'] === 1 && asked.weights_by_state['open.pdb'] === -0.5,
        JSON.stringify(asked.weights_by_state));
  check('and says plainly what all-positive weights do not buy',
        /COMPATIBILITY/.test(asked.weights_note || '')
        && /not a switch/.test(asked.weights_note || ''), asked.weights_note);
  check('an unweighted job carries no weights note, so nothing reads as a decision',
        !('weights_by_state' in (await fold({ states: two }))));

  for (const bad of ['heavy', Infinity, NaN]) {
    check(`a weight of ${String(bad)} is a sentence and not a request`, await (async () => {
      try {
        await fold({ states: [{ file: 'closed.pdb', chains: 'A', weight: bad },
                              { file: 'open.pdb', chains: 'A' }] });
        return false;
      } catch (error) {
        return error instanceof tools.ToolError && /design against it/.test(error.message);
      }
    })());
  }

  check('a weighted job naming LigandMPNN is refused before it is queued', await (async () => {
    const before = api.sent.length;
    try {
      await fold({ sequencer: 'ligandmpnn',
                   states: [{ file: 'closed.pdb', chains: 'A', weight: 1 },
                            { file: 'open.pdb', chains: 'A', weight: -0.5 }] });
      return false;
    } catch (error) {
      return error instanceof tools.ToolError && /cannot weight a conformation/.test(error.message)
        && api.sent.length === before;
    }
  })());
  check('but an unweighted LigandMPNN multi-state job still runs',
        (await fold({ sequencer: 'ligandmpnn', states: two })).job !== undefined);

  // Three states, because the tie is not a two-state mechanism and the
  // schema should not pretend it is.
  await fold({ states: [{ file: 'closed.pdb', chains: 'A', weight: 1 },
                        { file: 'open.pdb', chains: 'A', weight: -0.5 },
                        { file: 'open.pdb', chains: 'A', weight: 0.25 }] });
  check('three states are tied and weighted like two',
        JSON.stringify(sentStates().map((s) => s.weight)) === '[1,-0.5,0.25]',
        JSON.stringify(sentStates().map((s) => s.weight)));

  // `tie_groups` takes the same weights, in the object form.
  await fold({ file: 'closed.pdb', chains: ['A'],
               tie_groups: [{ chains: ['A'], weights: [-1] }] });
  check('a tie group carries its weights through in the chains’ order',
        JSON.stringify(api.sent[api.sent.length - 1][1].settings.tiedGroups)
          === '[{"chains":["A"],"weights":[-1]}]',
        JSON.stringify(api.sent[api.sent.length - 1][1].settings.tiedGroups));
  check('a tie group whose weights do not match its chains is refused', await (async () => {
    try {
      await fold({ file: 'closed.pdb', chains: ['A'],
                   tie_groups: [{ chains: ['A', 'B'], weights: [1] }] });
      return false;
    } catch (error) {
      return error instanceof tools.ToolError && /one weight per chain/.test(error.message);
    }
  })());

  // The refusal lives in three files; it must be one sentence in all three.
  const python2 = readFileSync(join(root, 'proteincad/agent_tools.py'), 'utf8');
  const script2 = readFileSync(join(root, 'web/src/agent/tools.js'), 'utf8');
  const worker = readFileSync(join(root, 'proteincad/colab_worker.py'), 'utf8');
  const words2 = (text, start, quote) => {
    const block = text.slice(text.indexOf(start));
    const end = block.indexOf(quote === '"' ? '\n\n\n' : ';\n');
    return [...block.slice(0, end).matchAll(quote === '"' ? /"((?:[^"\\]|\\.)*)"/g : /'((?:[^'\\]|\\.)*)'|"((?:[^"\\]|\\.)*)"/g)]
      .map((m) => (m[1] ?? m[2]).replace(/\\'/g, "'")).join('');
  };
  const said2 = (text, start, quote) => words2(text, start, quote).replace(/\s+/g, ' ').trim();
  const fromPython = said2(python2, 'NO_LIGANDMPNN_WEIGHTS = (', '"');
  check('the weight refusal is one sentence in the agent, the browser and the worker',
        fromPython.length > 200
        && fromPython === said2(script2, 'const NO_LIGANDMPNN_WEIGHTS =', "'")
        && fromPython === said2(worker, 'NO_LIGANDMPNN_WEIGHTS = (', '"'),
        fromPython.slice(0, 80));

  // The schema is what the model is shown, so the field has to be described there.
  const exported2 = JSON.parse(readFileSync(join(root, 'web/agent-tools.json'), 'utf8'));
  const list2 = Array.isArray(exported2) ? exported2 : exported2.tools;
  const fd = list2.find((t) => t.name === 'fold_design');
  const schema = (fd.parameters || fd.input_schema || {}).properties || {};
  const weight = schema.states.items.properties.weight || {};
  check('the exported schema offers a state weight, as a number',
        weight.type === 'number', JSON.stringify(weight.type));
  check('and describes the sign, the magnitude and what all-positive does not buy',
        /NEGATIVE/.test(weight.description) && /magnitude/.test(weight.description)
        && /not a\s+switch|NOT a\s+switch/i.test(weight.description), weight.description);
  check('tie_groups accepts the weighted object form as well as a plain list',
        (schema.tie_groups.items.anyOf || []).length === 2,
        JSON.stringify(Object.keys(schema.tie_groups.items)));
  check('and the tool description tells the agent what a negative weight is for',
        /negative weight/i.test(fd.description) && /COMPATIBILITY/.test(fd.description));

  // The brief is the agent's only description of its own tool surface.
  const brief = readFileSync(join(root, 'web/agent-instructions.md'), 'utf8');
  const reach = `${brief}\n${SKILL_TEXT['two-state-sequence-design']}`;
  check('the playbook describes the weight and says what all-positive weights are',
        /weight/.test(reach) && /COMPATIBILITY/.test(reach)
        && /DISFAVOUR|disfavour/.test(reach));
}

/* the instrument for the thresholds the brief quotes: an ion's coordination shell */
section('an ion site is measured, and the side its donors come from is the verdict');
{
  const campaign = await freshCampaign();
  const context = contextFor(campaign, fakeApi());
  // Calmodulin, PDB 1CLL: four real EF-hand calcium sites, two per lobe.
  await campaign.writeFile('cam.pdb',
                           readFileSync(join(root, 'tools/fixtures/calmodulin-1cll.pdb'), 'utf8'));
  const site = (args) => tools.runTool(context, 'metal_site', { file: 'cam.pdb', ...args });
  const refusalOf = async (args) => {
    try { await site(args); return ''; }
    catch (error) {
      if (!(error instanceof tools.ToolError)) throw error;
      return error.message;
    }
  };

  check('a file with four calciums refuses to guess which one is meant',
        /holds 4 of CA/.test(await refusalOf({ ion: 'CA' }))
        && /A-CA-149/.test(await refusalOf({ ion: 'CA' })),
        await refusalOf({ ion: 'CA' }));

  const real = await site({ ion: 'A-CA-149' });
  check('a real EF-hand is found whole: seven donors, pentagonal bipyramidal',
        real.coordination_number === 7, String(real.coordination_number));
  check('and they are the residues the entry deposits',
        real.donors.map((d) => d.residue).join(' ') === 'A26 A31 A24 A20 A31 A22 A181',
        real.donors.map((d) => `${d.residue}:${d.atom}`).join(' '));
  // The published check: a well-built Ca site sums to its formal charge.
  check('its bond-valence sum is 2.00, the formal charge of Ca(II)',
        real.bond_valence_sum === 2, String(real.bond_valence_sum));
  check("and lands inside CheckMyMetal's acceptable band for calcium",
        real.bond_valence_band.verdict === 'acceptable'
        && real.bond_valence_band.acceptable[0] === 1.7
        && real.bond_valence_band.acceptable[1] === 2.3,
        JSON.stringify(real.bond_valence_band.acceptable));
  // All four EF-hands, as deposited. Three sit in the acceptable band; site II
  // comes out at 2.71 because 1CLL has Asp56 OD1 at 2.13 A, which is short for
  // a Ca-O bond and contributes 0.645 on its own. That is a property of the
  // deposited entry, not of this arithmetic, and it is the whole point of
  // reading a sum against a band: a tool that called every real site
  // acceptable would not be measuring anything.
  const four = await Promise.all(['A-CA-149', 'A-CA-150', 'A-CA-151', 'A-CA-152']
    .map((ion) => site({ ion })));
  check('all four EF-hands give the sums the deposited coordinates give',
        JSON.stringify(four.map((r) => r.bond_valence_sum)) === '[2,2.71,2.25,2.05]',
        JSON.stringify(four.map((r) => r.bond_valence_sum)));
  check('three of them read acceptable and the over-tight one does not',
        four.map((r) => r.bond_valence_band.verdict).join(' ')
          === 'acceptable outside acceptable acceptable',
        four.map((r) => r.bond_valence_band.verdict).join(' '));
  check('and the verdict on that one says the donors are packed too close',
        /packed closer than that ion holds them/.test(four[1].verdict.join(' ')),
        four[1].verdict[1]);
  check('the parameters it used are named, with where they came from',
        real.bond_valence.B === 0.37 && real.bond_valence.R0.O === 1.967
        && /Brese & O'Keeffe \(1991\)/.test(real.bond_valence.source)
        && /Brown & Altermatt \(1985\)/.test(real.bond_valence.source),
        JSON.stringify(real.bond_valence.R0));
  check('the water in the shell is counted and called out',
        real.waters_among_donors === 1 && /no water in it/.test(real.waters_note || ''));

  // The field that matters. Every calmodulin EF-hand sits inside ONE lobe, so
  // against the lobe boundary none of them spans anything -- which is the true
  // thing about calmodulin, and exactly the shape of shell that cannot staple.
  const oneSided = await site({ ion: 'A-CA-149', across: 'resi 76-148' });
  check('a shell with every donor in one lobe is reported as spanning nothing',
        oneSided.across_split.spans === false
        && oneSided.across_split.elsewhere === 6
        && oneSided.across_split['resi 76-148'] === 0,
        JSON.stringify(oneSided.across_split));
  check('and the same from the other side of the same boundary',
        (await site({ ion: 'A-CA-149', across: 'resi 1-75' })).across_split.spans === false);
  check('and a C-lobe site is one-sided too, the other way round',
        (await site({ ion: 'A-CA-151', across: 'resi 76-148' })).across_split.spans === false);
  check('the verdict LEADS with that, before any other number',
        /^EVERY protein donor is on/.test(oneSided.verdict[0])
        && /cannot staple a hinge shut/.test(oneSided.verdict[0]), oneSided.verdict[0]);
  check('even though the sum and the count are both perfect',
        oneSided.bond_valence_sum === 2 && oneSided.coordination_number === 7);

  // A boundary that really does divide the donors.
  const split = await site({ ion: 'A-CA-149', across: 'resi 19-23' });
  check('a boundary that divides the donors is reported as spanning',
        split.across_split.spans === true && split.across_split['resi 19-23'] === 2
        && split.across_split.elsewhere === 4, JSON.stringify(split.across_split));
  check('and the verdict says spanning is necessary and not sufficient',
        /necessary condition and not a sufficient one/.test(split.verdict[0]),
        split.verdict[0]);
  check('water is counted apart and never counts towards spanning',
        oneSided.across_split.water === 1
        && oneSided.across_split.elsewhere + oneSided.across_split['resi 76-148']
           === oneSided.coordination_number - 1,
        JSON.stringify(oneSided.across_split));
  check('and with no `across` the reply says that question was not asked',
        /No `across` was given/.test(real.verdict[0]), real.verdict[0]);

  // Refusals, each because the alternative is a plausible number that is wrong.
  check('an ion the file does not have is refused with what it does have',
        /has no ion called/.test(await refusalOf({ ion: 'ZN' }))
        && /It holds CA/.test(await refusalOf({ ion: 'ZN' })),
        await refusalOf({ ion: 'ZN' }));
  check('a cutoff that is not a distance is refused',
        /cutoff. is a distance in angstroms/.test(await refusalOf({ ion: 'A-CA-149', cutoff: 'close' })),
        await refusalOf({ ion: 'A-CA-149', cutoff: 'close' }));

  // An element whose oxidation state the file does not say, and one with no
  // parameters at all: both refused by name rather than given a neighbour's R0.
  const withIon = (resn) => ['HEADER    TEST',
    `ATOM      1  OD1 ASP A   1      10.000  10.000  12.300  1.00  0.00           O  `,
    `ATOM      2  OD2 ASP A   1      10.000  12.300  10.000  1.00  0.00           O  `,
    `HETATM    3 ${resn.padEnd(4)} ${resn.padEnd(3)} A 100      10.000  10.000  10.000  1.00  0.00          ${resn.slice(0, 2).padStart(2)}  `,
    'END'].join('\n');
  await campaign.writeFile('iron.pdb', withIon('FE'));
  await campaign.writeFile('mercury.pdb', withIon('HG'));
  const ironSaid = await (async () => {
    try { await tools.runTool(context, 'metal_site', { file: 'iron.pdb', ion: 'FE' }); return ''; }
    catch (e) { return e.message; }
  })();
  check('an element whose oxidation state the file does not say is refused, not guessed',
        /does not say which oxidation state/.test(ironSaid) && /FE2 and FE3/.test(ironSaid),
        ironSaid);
  const hgSaid = await (async () => {
    try { await tools.runTool(context, 'metal_site', { file: 'mercury.pdb', ion: 'HG' }); return ''; }
    catch (e) { return e.message; }
  })();
  check('an ion with no parameters here is refused by name, never given a neighbour\u2019s R0',
        /no bond-valence parameters here for HG/.test(hgSaid)
        && /NOT substituted/.test(hgSaid), hgSaid);

  // What it will not claim.
  check('it says there is no affinity number and an ideal shell is not binding',
        real.not_computed.some((n) => /No binding affinity/.test(n))
        && real.not_computed.some((n) => /NOT evidence that the ion binds/.test(n)),
        JSON.stringify(real.not_computed).slice(0, 110));
  check('and that it cannot tell from a file whether the geometry was pinned',
        real.not_computed.some((n) => /fixedAtoms/.test(n) && /motifAtoms/.test(n)
          && /live in the job spec rather than in the file/.test(n)),
        JSON.stringify(real.not_computed.slice(-1)).slice(0, 110));

  // The cutoff decides who is in the shell, which is the only thing it does.
  // Narrowed below the longest bond, that donor drops out and takes its
  // valence with it -- which is also why a sum is read with its cutoff beside
  // it and never on its own.
  const tight = await site({ ion: 'A-CA-149', cutoff: 2.45 });
  check('a narrower cutoff drops the donors beyond it and lowers the sum',
        tight.coordination_number === 5 && tight.bond_valence_sum < real.bond_valence_sum,
        `${tight.coordination_number} donors, sum ${tight.bond_valence_sum}`);
  check('and the cutoff it used comes back with the answer',
        tight.cutoff === 2.45 && real.cutoff === 3.0,
        `${tight.cutoff} / ${real.cutoff}`);

  // The schema and the brief, since a field nobody is told about is not used.
  const listed = JSON.parse(readFileSync(join(root, 'web/agent-tools.json'), 'utf8'));
  const all = Array.isArray(listed) ? listed : listed.tools;
  const entry = all.find((t) => t.name === 'metal_site');
  check('metal_site is exported as a free tool', entry && entry.cost === 'free',
        entry && String(entry.cost));
  check('and its description leads with the across question',
        /across_split/.test(entry.description) && /cannot close a hinge/.test(entry.description));
  check('and names its own sources rather than asserting the numbers',
        /Brese & O'Keeffe \(1991\)/.test(MANUAL(entry))
        && /CheckMyMetal/.test(MANUAL(entry)));
  check('and says plainly that only calcium has a band here',
        /WITHOUT a band/.test(MANUAL(entry))
        && /not a fixed fraction of the formal\s+charge/.test(MANUAL(entry)));
  const guide = `${INSTRUCTIONS}\n${SKILL_TEXT['ion-site-tools']}`;
  check('the playbook points at metal_site where it quotes CheckMyMetal',
        /metal_site/.test(guide) && /CheckMyMetal/.test(guide));
}

/* the step that had no tool: putting the ion into the file the readers read */
section('an ion is placed, and the readers read the file it writes');
{
  const { IONS } = await import('../web/src/core/structure.js');
  const { elementIndex } = await import('../web/src/core/elements.js');
  const campaign = await freshCampaign();
  const api = fakeApi();
  const context = contextFor(campaign, api);
  const full = readFileSync(join(root, 'tools/fixtures/calmodulin-1cll.pdb'), 'utf8');
  // Calmodulin with its four calciums, its ethanol and its waters taken out.
  // That is the shape a design comes back in -- a backbone from a model that
  // cannot see ligands -- and it is the file nothing here could put a metal
  // into. The crystal's own answer for the first EF hand is kept to check the
  // placement against.
  const apo = full.split('\n').filter((line) => !line.startsWith('HETATM')).join('\n');
  const CRYSTAL = [1.708, 47.776, 24.197];
  const DONORS = '(resi 20,22,24 and name OD1) or (resi 26 and name O) '
    + 'or (resi 31 and name OE1,OE2)';
  await campaign.writeFile('apo.pdb', apo);

  // Every call below goes through this. A refusal comes back as a value rather
  // than as a throw, so a host that drops an argument -- which is what this
  // file is for -- reads as failed checks and not as a stack trace halfway
  // through the suite.
  const tried = async (tool, args) => {
    try { return await tools.runTool(context, tool, args); }
    catch (error) {
      if (!(error instanceof tools.ToolError)) throw error;
      return { refused: error.message };
    }
  };
  const put = (args) => tried('place_ion', { file: 'apo.pdb', ...args });
  const refusalOf = async (args) => (await put(args)).refused || '';
  const away = (point) => {
    const got = Array.isArray(point) ? point : [99, 99, 99];
    return Math.hypot(got[0] - CRYSTAL[0], got[1] - CRYSTAL[1], got[2] - CRYSTAL[2]);
  };

  const placed = await put({ ion: 'CA', at: DONORS, name: 'holo.pdb' });
  const ion = placed.ion || {};
  const where = placed.where || {};
  const donors = placed.donors_within || {};
  check('the centroid of the coordinating atoms lands where the crystal puts the calcium',
        away(placed.position) < 0.5,
        placed.refused || `${away(placed.position).toFixed(2)} A from 1CLL's`);
  check('and the reply says how many atoms it averaged, since that is the whole question',
        where.atoms_averaged === 6 && /atom level/.test(where.read_as || ''),
        String(where.atoms_averaged));
  check('it is labelled the way every later call has to name it',
        ion.label === 'A-CA-301' && ion.element === 'CA' && ion.formal_charge === 2,
        JSON.stringify(ion));
  check('and it joined the chain the site is in rather than a chain of its own',
        ion.chain === 'A' && /the chain `at` named/.test(ion.chain_from || ''),
        String(ion.chain_from));
  check('the donors are counted at the distance metal_site uses, and no further',
        donors.cutoff === 3.0 && donors.count === 6, JSON.stringify(donors.residues));
  check('the verdict refuses to call a donor count a good site',
        /shell to measure, not a shell that is right/.test(placed.verdict || '')
        && /metal_site/.test(placed.verdict || ''), (placed.verdict || '').slice(-80));

  // The record itself, column by column. An element column written wrong is
  // the one mistake here that nothing downstream can see: `CA` is calcium in a
  // HETATM and an alpha carbon in an ATOM, and the column is what says which.
  const written = (await campaign.readFile('holo.pdb')) || '';
  const record = written.split('\n').find((line) => line.startsWith('HETATM')) || '';
  check('it wrote a HETATM record, not an ATOM record', record.length >= 78,
        record.slice(0, 30));
  check('with the element in columns 77-78 and the formal charge in 79-80',
        record.slice(76, 78) === 'CA' && record.slice(78, 80) === '2+',
        JSON.stringify(record.slice(76, 80)));
  check('and the atom name starting in column 13, as a two-letter element must',
        record.slice(12, 16) === 'CA  ' && record.slice(17, 20) === ' CA',
        JSON.stringify(record.slice(12, 20)));
  check('the chain and number are in their own columns',
        record.slice(20, 22) === ' A' && record.slice(22, 26) === ' 301',
        JSON.stringify(record.slice(20, 26)));
  check('the coordinates it reports are the coordinates it wrote',
        record.length >= 54 && [30, 38, 46].every((at, i) =>
          Math.abs(parseFloat(record.slice(at, at + 8))
                   - Number((placed.position || [])[i])) < 0.001),
        record.slice(30, 54));

  // Read back. The reader starts a new chain at every change of chain id in
  // file order, so an ion appended at the end of the file would be a second
  // chain -- and here, a second chain also called A.
  const read = (text, as = 'read.pdb') => (text
    ? core.ACTIONS.summary({ structure: { text, name: as } })
    : { chain_count: 0, chains: [], ligands: {}, atoms: 0 });
  const back = read(written);
  check('reading the file back gives one chain, not two called A',
        back.chain_count === 1, `${back.chain_count} chains`);
  check('and the new residue is classified as an ion',
        ((back.chains[0] || {}).kinds || {}).ion === 1 && back.ligands.CA === 1,
        JSON.stringify((back.chains[0] || {}).kinds));
  check('the polymer is untouched: same atoms, same sequence',
        back.atoms === read(apo).atoms + 1
        && String((back.chains[0] || {}).sequence)
          .startsWith('LTEEQIAEFKEAFSLFDKDGDGTITTKELGTVMRSL'),
        String(back.atoms));

  // Two chains, which the one-chain fixture above cannot test. The record has
  // to go in after chain A's own atoms: appended at the end of the file
  // instead, the reader -- which starts a new chain at every change of chain
  // id in file order -- would hand back THREE chains, A, B and a second A.
  const pair = (() => {
    const lines = ['HEADER    TWO CHAINS'];
    let serial = 0;
    for (const [chain, offset] of [['A', 0], ['B', 30]]) {
      for (let residue = 1; residue <= 6; residue += 1) {
        for (const [atom, element] of [['N', 'N'], ['CA', 'C'], ['C', 'C'], ['O', 'O']]) {
          serial += 1;
          lines.push('ATOM  ' + String(serial).padStart(5) + ' ' + atom.padEnd(4)
            + ` GLY ${chain}` + String(residue).padStart(4) + '    '
            + (residue * 3.8).toFixed(3).padStart(8)
            + (offset + (atom === 'O' ? 1.2 : 0)).toFixed(3).padStart(8)
            + '   0.000  1.00  0.00          ' + element.padStart(2));
        }
      }
      lines.push('TER   ' + String(serial + 1).padStart(5));
    }
    return lines.concat('END').join('\n');
  })();
  await campaign.writeFile('pair.pdb', pair);
  const between = await tried('place_ion', { file: 'pair.pdb', ion: 'CA',
                                             position: [11.4, -4, 0], name: 'pair-ca.pdb' });
  const pairBack = read((await campaign.readFile('pair-ca.pdb')) || '');
  check('in a two-chain file the ion joins a chain instead of making a third',
        pairBack.chain_count === 2
        && pairBack.chains.map((chain) => chain.chain).join('') === 'AB',
        between.refused || `${pairBack.chain_count} chains: `
          + pairBack.chains.map((chain) => chain.chain).join(''));
  check('and it is in the chain it was put next to, numbered past both of them',
        (between.ion || {}).label === 'A-CA-301'
        && ((pairBack.chains[0] || {}).kinds || {}).ion === 1,
        JSON.stringify((between.ion || {}).label));

  // An mmCIF source, which is the common case and not an edge one: the RCSB
  // hands back .cif, so the hinge template this campaign works from arrives
  // that way. There is no HETATM record to splice into one, so the structure
  // is written out as PDB with the ion in it, and the reply has to say so
  // rather than quietly changing the format of somebody's file.
  const asCif = (() => {
    const tags = ['group_PDB', 'id', 'type_symbol', 'label_atom_id', 'label_comp_id',
                  'label_asym_id', 'label_seq_id', 'Cartn_x', 'Cartn_y', 'Cartn_z'];
    const rows = apo.split('\n').filter((line) => line.startsWith('ATOM  '))
      .map((line, at) => ['ATOM', at + 1, line.slice(76, 78).trim() || 'C',
                          line.slice(12, 16).trim(), line.slice(17, 20).trim(),
                          line.slice(21, 22).trim() || 'A',
                          parseInt(line.slice(22, 26), 10),
                          line.slice(30, 38).trim(), line.slice(38, 46).trim(),
                          line.slice(46, 54).trim()].join(' '));
    return ['data_APO', 'loop_'].concat(tags.map((tag) => `_atom_site.${tag}`), rows, '#')
      .join('\n');
  })();
  await campaign.writeFile('apo.cif', asCif);
  const fromCif = await tried('place_ion', { file: 'apo.cif', ion: 'CA',
                                             position: CRYSTAL, name: 'from-cif.pdb' });
  const cifOut = (await campaign.readFile('from-cif.pdb')) || '';
  check('an mmCIF source works, and the reply says the file was rewritten as PDB',
        fromCif.rewritten_as_pdb === true && /CIF/.test(fromCif.rewritten_why || ''),
        fromCif.refused || String(fromCif.rewritten_as_pdb));
  // Atom for atom against the mmCIF it came from, not against the PDB: this
  // test's own conversion carries no alternate locations, which the PDB reader
  // drops and the CIF reader keeps, so the two sources differ by three atoms
  // before place_ion is involved at all.
  check('and what it wrote is a PDB holding the same atoms plus the ion',
        read(cifOut).atoms === read(asCif, 'read.cif').atoms + 1
        && cifOut.includes('CA A 301')
        && read(cifOut).chain_count === 1,
        `${read(cifOut).atoms} atoms in ${read(cifOut).chain_count} chain`);
  const cifShell = await tried('metal_site', { file: 'from-cif.pdb', ion: 'CA' });
  // The same point, from the PDB copy of the same structure: the two files
  // have to give one answer, or the format decided the measurement.
  await put({ ion: 'CA', position: CRYSTAL, name: 'same-point.pdb' });
  const pdbShell = await tried('metal_site', { file: 'same-point.pdb', ion: 'CA' });
  check('and metal_site reads the same site on it as on the PDB-sourced file',
        cifShell.coordination_number === pdbShell.coordination_number
        && cifShell.bond_valence_sum === pdbShell.bond_valence_sum
        && cifShell.coordination_number === 6,
        cifShell.refused || `CN ${cifShell.coordination_number}, `
          + `BVS ${cifShell.bond_valence_sum} against ${pdbShell.bond_valence_sum}`);

  // Reader one: metal_site, on the file place_ion wrote.
  const shell = await tried('metal_site', { file: 'holo.pdb', ion: 'CA' });
  check('metal_site reads the ion this put there',
        (shell.ion || {}).label === 'A-CA-301' && shell.coordination_number === 6,
        shell.refused || `CN ${shell.coordination_number}`);
  check('and the shell it finds is inside CheckMyMetal’s band for calcium',
        shell.bond_valence_sum === 2.2
        && (shell.bond_valence_band || {}).verdict === 'acceptable',
        `BVS ${shell.bond_valence_sum}`);
  // And now the question the campaign exists to ask can be asked of a design
  // rather than of a crystal: do the donors come from both sides of a line?
  const across = await tried('metal_site',
                             { file: 'holo.pdb', ion: 'CA', across: 'resi 1-25' });
  const split = across.across_split || {};
  check('and `across` works on it, which is the measurement the hinge needs',
        split.spans === true && split['resi 1-25'] === 3, JSON.stringify(split));

  // Reader two: PLACER's ligand protocol, which re-places a ligand that is
  // already in the file and cannot dock a new one. The spec is built and
  // refused on the server, so what is checked here is that the file and the
  // ligand name reached it; tools/check_agent.py validates the spec itself.
  context.approved.add(tools.approvalKey('score_site', { file: 'holo.pdb', ligand: 'CA' }));
  const scored = await tried('score_site', { file: 'holo.pdb', ligand: 'CA' });
  const sentToPlacer = (api.sent[api.sent.length - 1] || ['', {}])[1] || {};
  check('score_site runs on it with the ligand protocol',
        scored.protocol === 'ligand'
        && ((sentToPlacer.site || {}).predictLigand || [])[0] === 'CA',
        scored.refused || JSON.stringify(sentToPlacer.site));
  check('and the ion travels with the structure it was put in',
        String(sentToPlacer.pdb).includes('HETATM')
        && String(sentToPlacer.pdb).includes('CA A 301'),
        String(String(sentToPlacer.pdb).includes('HETATM')));

  // Reader three: an RFdiffusion3 redesign around the ion. `enzyme` with the
  // ion as the ligand is what the campaign brief says this is, and the ligand
  // has to resolve to the copy that was just placed.
  const redesign = await tried('build_spec', {
    engine: 'rfdiffusion3', mode: 'enzyme', file: 'holo.pdb', ligand: 'CA',
    site: 'resi 20,22,24,26,31', length_min: 148, length_max: 148,
  });
  const validated = (api.sent[api.sent.length - 1] || ['', {}])[1] || {};
  const ligands = (validated.target || {}).ligands || [];
  check('an RFdiffusion3 spec naming that ligand is accepted',
        ligands.length === 1 && ligands[0].seq === 301 && ligands[0].name === 'CA',
        redesign.refused || JSON.stringify(ligands));
  check('and the spec names it as the one copy in the file, with none dropped',
        ((redesign.spec || {}).chose || []).join(',') === 'CA A301'
        && ((redesign.spec || {}).dropped || []).length === 0,
        JSON.stringify([(redesign.spec || {}).chose, (redesign.spec || {}).dropped]));

  // `position`, for a point measured somewhere else.
  const typed = await put({ ion: 'CA', position: CRYSTAL, name: 'typed.pdb' });
  check('coordinates given directly are used exactly',
        away(typed.position) === 0 && (typed.where || {}).how === 'position',
        typed.refused || JSON.stringify(typed.position));
  check('and the chain is the one the nearest atom is in',
        (typed.ion || {}).chain === 'A' && /nearest atom/.test((typed.ion || {}).chain_from),
        String((typed.ion || {}).chain_from));

  // What it refuses. Each of these is a file that would read as a site.
  const wholeResidues = await refusalOf({ ion: 'CA', at: ['A20', 'A22', 'A24', 'A26', 'A31'] });
  check('the centroid of whole residues is refused, naming the atom it is inside',
        /too close to 1 atom/.test(wholeResidues) && /A20 ASP OD1 at 1.69 A/.test(wholeResidues)
        && /floor 1.71/.test(wholeResidues), wholeResidues.slice(0, 90));
  check('and the refusal says what to do instead: name the coordinating atoms',
        /over WHOLE residues, backbone included/.test(wholeResidues)
        && /name OD1/.test(wholeResidues), wholeResidues.slice(-110));
  check('nothing is written when it refuses',
        (await campaign.readFile('apo-ca.pdb')) === null);
  const oneCarboxylate = await refusalOf({ ion: 'CA', at: 'resi 20 and name OD1,OD2' });
  check('the midpoint of one carboxylate is refused, with its own hint',
        /A20 ASP CG at 0.54 A/.test(oneCarboxylate)
        && /two oxygens of one carboxylate/.test(oneCarboxylate),
        oneCarboxylate.slice(0, 80));
  const buried = await refusalOf({ ion: 'ZN', at: ['A70'] });
  check('an ion inside a residue is refused by the general floor, not the donor one',
        /A70 THR CA at 0.69 A \(floor 2.5\)/.test(buried)
        && /1.45 A for O/.test(buried), buried.slice(0, 80));
  check('and the floors quoted are the ones that ion has, not calcium’s',
        /Zn\(II\)/.test(buried) && !/Ca\(II\)/.test(buried));

  // A typed `position` that misses is told where the nearest room is. The first
  // point is the shape of a refusal seen from a live run: a zinc 2.42 A from a
  // lysine's CG, 0.08 A inside the 2.5 A that carbon is held off to.
  const NEAR = /nearest clear point is \[([-\d., ]+)\], ([\d.]+) A from the one you gave, with (NO|\d+) donor/;
  const suggestedBy = (text) => {
    const got = NEAR.exec(text);
    return got ? { point: got[1].split(',').map(Number), moved: Number(got[2]),
                   donors: got[3] === 'NO' ? 0 : Number(got[3]) } : null;
  };
  const LYSINE_CG = [-2.4, 37, 30.3];
  const lysine = await refusalOf({ ion: 'ZN', position: LYSINE_CG });
  check('a zinc typed 2.42 A from a lysine CG is refused by the carbon floor',
        /too close to 1 atom: A13 LYS CG at 2.42 A \(floor 2.5\)/.test(lysine)
        && /1.83 A for S/.test(lysine), lysine.slice(0, 100));
  const lysineWay = suggestedBy(lysine);
  check('and the refusal names the nearest clear point, how far it is, and its donors',
        lysineWay !== null && lysineWay.moved > 0 && lysineWay.moved < 0.5,
        lysine.slice(lysine.indexOf('The nearest') || 0, 260));
  check('the distance it gives is the real one between the two points',
        lysineWay !== null
        && Math.abs(Math.hypot(...lysineWay.point.map((v, i) => v - LYSINE_CG[i])) - lysineWay.moved) < 0.011,
        JSON.stringify(lysineWay));
  const lysineTaken = lysineWay && await put({ ion: 'ZN', position: lysineWay.point, name: 'moved.pdb' });
  check('sent back as `position`, that point is accepted: it is not refused by the floor it was made for',
        Boolean(lysineTaken) && !lysineTaken.refused && (lysineTaken.ion || {}).label === 'A-ZN-301',
        lysineTaken ? (lysineTaken.refused || '').slice(0, 120) : 'no suggestion');
  check('and the donor count it quoted is the one the placed ion reads',
        Boolean(lysineTaken) && lysineWay !== null
        && lysineWay.donors === ((lysineTaken.donors_within || {}).count),
        JSON.stringify([lysineWay && lysineWay.donors, lysineTaken && lysineTaken.donors_within]));
  check('with no donor near it, it says an ion there would be in empty space, not a site',
        lysineWay !== null && lysineWay.donors === 0 && /NO donor atom within 3 A of it, so an ion there would sit in empty space/.test(lysine),
        lysine.slice(lysine.indexOf('with NO') >= 0 ? lysine.indexOf('with NO') : 0, 300));
  check('and says plainly that it is only the nearest clear point, not a better site',
        /nearest point that nothing overlaps and not a better site/.test(lysine));

  // A longer move, near a real site. Nothing nearer may be clear: points drawn
  // at random closer than the move, by a different method than the search uses,
  // are all refused.
  const MISSED = [1.1, 46.4, 22.8];
  const missed = await refusalOf({ ion: 'CA', position: MISSED });
  const missedWay = suggestedBy(missed);
  check('a calcium 2 A from the first site is refused and given a point',
        missedWay !== null && missedWay.moved > 1.0, missed.slice(0, 120));
  check('a move over 1 A says the point was probably not where it was meant, and to use `at`',
        /was probably not where you meant -- take it again from the atoms that coordinate, with `at`/.test(missed)
        && !/far enough/.test(lysine), missed.slice(-260));
  // A grid, not random points: it is the same every run, and it leaves no gap
  // wider than 0.2 A, which a few hundred random points in a ball do not
  // promise. The suggestion is the nearest to within a few tenths of an angstrom
  // -- its steps are 0.05 A and its directions about 0.3 A apart at this
  // distance -- so the scan stops 0.15 A short of it rather than claiming more.
  const inner = missedWay ? missedWay.moved - 0.15 : 0;
  let scanned = 0;
  let clearCloser = null;
  const grid = 0.2;
  for (let i = -Math.floor(inner / grid); i <= Math.floor(inner / grid) && !clearCloser; i++) {
    for (let j = -Math.floor(inner / grid); j <= Math.floor(inner / grid) && !clearCloser; j++) {
      for (let k = -Math.floor(inner / grid); k <= Math.floor(inner / grid) && !clearCloser; k++) {
        if (Math.hypot(i, j, k) * grid > inner) continue;
        const spot = [MISSED[0] + i * grid, MISSED[1] + j * grid, MISSED[2] + k * grid]
          .map((v) => Math.round(v * 100) / 100);
        scanned++;
        if (!(await refusalOf({ ion: 'CA', position: spot }))) clearCloser = spot;
      }
    }
  }
  check('no point on a 0.2 A grid closer than the suggestion (less 0.15 A) is clear, so it is the nearest',
        inner > 0 && scanned > 500 && clearCloser === null,
        `${scanned} points scanned, ${clearCloser ? `clear: ${clearCloser}` : 'none clear'}`);
  const missedTaken = missedWay && await put({ ion: 'CA', position: missedWay.point, name: 'missed.pdb' });
  check('the longer suggestion is accepted when sent back too, with the donors it quoted',
        Boolean(missedTaken) && !missedTaken.refused
        && missedWay.donors === (missedTaken.donors_within || {}).count,
        missedTaken ? (missedTaken.refused || '').slice(0, 100) : 'no suggestion');

  // And the ways it must stay quiet.
  const inside = await refusalOf({ ion: 'ZN', position: [-6.7, 22, 26.4] });
  check('a point inside the protein gets no suggestion, and is told it is inside',
        !NEAR.test(inside) && /No point within 2 A of it is clear of every atom/.test(inside)
        && /inside the protein and not beside a site/.test(inside), inside.slice(-200));
  check('a centroid is never moved: `at` refusals carry no suggestion, only their hint',
        !NEAR.test(wholeResidues) && !NEAR.test(oneCarboxylate) && !NEAR.test(buried),
        wholeResidues.slice(-120));
  check('and nothing is written by a refusal that suggested a point',
        (await campaign.readFile('apo-zn.pdb')) === null && (await campaign.readFile('apo-ca.pdb')) === null);

  for (const [what, args, pattern] of [
    ['no ion at all', {}, /`ion` is which ion to place/],
    ['an iron that does not say which', { ion: 'FE', at: ['A20'] },
     /does not say which oxidation state/],
    ['an ion that is a molecule', { ion: 'SO4', at: ['A20'] }, /sulfate, five atoms/],
    ['a name with no element here', { ion: 'XX', at: ['A20'] }, /cannot place XX/],
    ['both ways of saying where', { ion: 'CA', at: ['A20'], position: CRYSTAL },
     /two answers to one question/],
    ['neither way', { ion: 'CA' }, /say where the ion goes/],
    ['a position that is not three numbers', { ion: 'CA', position: [1, 2] },
     /three numbers in angstroms/],
    ['a label written as a string', { ion: 'CA', at: 'A20' }, /is a LIST/],
    ['a residue that is not there', { ion: 'CA', at: ['A999'] }, /no residue A999/],
  ]) {
    const said = await refusalOf(args);
    check(`refused: ${what}`, pattern.test(said), said.slice(0, 70));
  }

  // Every ion the tool offers, through the round trip, against the reader's
  // own tables. The list comes out of the refusal, so this cannot drift from
  // the table it is testing.
  const offered = (await refusalOf({ ion: 'XX', at: ['A20'] }))
    .replace(/^[\s\S]*element \n?symbol for: /, '').replace(/\..*$/s, '')
    .split(', ').map((one) => one.trim()).filter((one) => /^[A-Z0-9]{1,3}$/.test(one));
  check('the list of placeable ions is in the refusal, and is not empty',
        offered.length >= 20 && offered.includes('CA') && offered.includes('ZN'),
        `${offered.length} ions`);
  const roundTrip = [];
  for (const one of offered) {
    const far = await put({ ion: one, position: [200, 200, 200], name: `far-${one}.pdb` });
    const text = (await campaign.readFile(`far-${one}.pdb`)) || '';
    const line = text.split('\n').find((row) => row.startsWith('HETATM')) || '';
    const kinds = read(text);
    roundTrip.push({
      one,
      ion: IONS.has(one),
      element: elementIndex(line.slice(76, 78).trim()) !== 0,
      classified: kinds.ligands[one] === 1
        && kinds.chains.some((chain) => (chain.kinds || {}).ion === 1),
      charged: /^[0-9][+-]$/.test(line.slice(78, 80)),
      said: (far.ion || {}).element === line.slice(76, 78).trim(),
    });
  }
  const broken = (key) => roundTrip.filter((row) => !row[key]).map((row) => row.one);
  check('every ion it places is one the reader classifies as an ion',
        roundTrip.length === offered.length && broken('ion').length === 0,
        broken('ion').join(', '));
  check('every element symbol it writes is one this build knows',
        broken('element').length === 0, broken('element').join(', '));
  check('and every one of them reads back as an ion of that name',
        broken('classified').length === 0, broken('classified').join(', '));
  check('each carries a formal charge, and the reply agrees with the record',
        broken('charged').length === 0 && broken('said').length === 0,
        `${broken('charged').join(', ')} ${broken('said').join(', ')}`);

  // The schema and the brief: a tool nobody is told about is not used.
  const listed = Array.isArray(TABLE) ? TABLE : TABLE.tools;
  const entry = listed.find((one) => one.name === 'place_ion') || { parameters: {} };
  check('place_ion is exported to the browser agent', Boolean(entry.name));
  check('its schema takes the four arguments and insists on two',
        ['file', 'ion', 'at', 'position']
          .every((key) => key in (entry.parameters.properties || {}))
        && (entry.parameters.required || []).join(',') === 'file,ion',
        JSON.stringify(Object.keys(entry.parameters.properties || {})));
  check('and its description says to name the atoms rather than the residues',
        /Name the coordinating ATOMS/.test(MANUAL(entry))
        && /0\.38 A/.test(MANUAL(entry)), '');
  check('the playbook tells the agent the ion has to be in the file first',
        /place_ion/.test(SKILL_TEXT['ion-site-tools'])
        && /PUT THE ION IN THE FILE FIRST/.test(SKILL_TEXT['ion-site-tools']));
}

/* the refusal that stops the documented failure: a second state that was typed */
section('a tied job on a pair that only turned is refused, unless a weight is negative');
{
  const campaign = await freshCampaign();
  const api = fakeApi();
  const context = contextFor(campaign, api);
  const ubq = readFileSync(join(root, 'tools/fixtures/1ubq.pdb'), 'utf8');

  await campaign.writeFile('closed.pdb', ubq);
  // Half of it turned 40 degrees: a rigid-body pair, and built rather than sampled.
  await campaign.writeFile('turned.pdb', bend(ubq, (n) => (n >= 40 ? 40 : 0)));
  // Twisted progressively along the chain, so no contiguous part is rigid
  // against any other: what a sampled second conformation looks like.
  await campaign.writeFile('sampled.pdb', bend(ubq, (n) => n * 0.9));
  await campaign.writeFile('same.pdb', ubq);

  const fold = async (args) => {
    context.approved.add(tools.approvalKey('fold_design', args));
    return tools.runTool(context, 'fold_design', args);
  };
  const refusalFor = async (args) => {
    const before = api.sent.length;
    try {
      await fold(args);
      return { refused: false, queued: api.sent.length > before };
    } catch (error) {
      if (!(error instanceof tools.ToolError)) throw error;
      return { refused: true, message: error.message, queued: api.sent.length > before };
    }
  };

  const turned = [{ file: 'closed.pdb', chains: 'A' }, { file: 'turned.pdb', chains: 'A' }];
  const said = await refusalFor({ states: turned });
  check('a pair built by turning part of one structure is refused', said.refused, said.message);
  check('and it is refused before anything is queued', !said.queued);
  check('the message says a sequence cannot prefer a placement',
        /cannot be designed to prefer a rigid-body placement/.test(said.message || ''),
        (said.message || '').slice(0, 120));
  check('and names the negative weight as the way forward',
        /NEGATIVE `weight`/.test(said.message || ''));
  check('and names sampling the second state as the other way forward',
        /`partial` diffusion/.test(said.message || ''));
  check('and says the second state was built rather than sampled, since it was',
        /built out of the first/.test(said.message || ''));
  check('and reports the two fits it decided on',
        /residues hold still and fit to/.test(said.message || '')
        && /fit THEMSELVES to/.test(said.message || ''));

  // Change 1 makes this case legitimate: penalising a placement is coherent.
  const weighted = await refusalFor({
    states: [{ file: 'closed.pdb', chains: 'A', weight: 1 },
             { file: 'turned.pdb', chains: 'A', weight: -0.5 }] });
  check('the same pair with a negative weight proceeds', !weighted.refused && weighted.queued,
        weighted.message);
  check('but all-positive explicit weights are still refused',
        (await refusalFor({ states: [{ file: 'closed.pdb', chains: 'A', weight: 1 },
                                     { file: 'turned.pdb', chains: 'A', weight: 2 }] })).refused);

  // A genuinely sampled pair is nobody's business to refuse.
  const sampled = [{ file: 'closed.pdb', chains: 'A' }, { file: 'sampled.pdb', chains: 'A' }];
  check('a genuinely sampled pair proceeds with all-positive weights',
        !(await refusalFor({ states: sampled })).refused);
  check('and proceeds with a negative weight too',
        !(await refusalFor({ states: [{ file: 'closed.pdb', chains: 'A', weight: 1 },
                                      { file: 'sampled.pdb', chains: 'A', weight: -0.5 }] })).refused);

  // Two copies of one conformation get their own sentence, because the
  // rigid-body one would be wrong about them.
  const twice = await refusalFor({ states: [{ file: 'closed.pdb', chains: 'A' },
                                            { file: 'same.pdb', chains: 'A' }] });
  check('two files of one conformation are refused as one conformation, not as a turn',
        twice.refused && /the same conformation/.test(twice.message || '')
        && !/rigid-body turn/.test(twice.message || ''), twice.message);

  // `compare_states` has to be able to answer this with no selection, because
  // that is where the refusal gets its answer.
  const compared = await tools.runTool(context, 'compare_states',
                                       { file: 'closed.pdb', open_file: 'turned.pdb' });
  check('compare_states reports the rigid-body split with no hold_still given',
        compared.rigid_body && compared.rigid_body.rigid_body_only === true,
        JSON.stringify(compared.rigid_body || null));
  check('and works out which part held still rather than being told',
        compared.rigid_body.held_residues + compared.rigid_body.moving_residues
          === compared.rigid_body.paired_residues,
        JSON.stringify(compared.rigid_body));
  check('and reports no angle, since this split chose its own frame',
        !('rotation' in compared.rigid_body)
        && /No angle is reported here/.test(compared.rigid_body.note || ''));
  const comparedSampled = await tools.runTool(context, 'compare_states',
                                              { file: 'closed.pdb', open_file: 'sampled.pdb' });
  check('and says nothing about a rigid body when there is not one',
        !comparedSampled.rigid_body, JSON.stringify(comparedSampled.rigid_body || null));

  // Three sentences in two files: they have to be the same sentences.
  const python3 = readFileSync(join(root, 'proteincad/agent_tools.py'), 'utf8');
  const script3 = readFileSync(join(root, 'web/src/agent/tools.js'), 'utf8');
  const lift = (text, start, quote) => {
    const block = text.slice(text.indexOf(start));
    // The Python constants here sit one after another, separated by a comment
    // rather than by blank lines, so the end of the block is its closing paren
    // -- a blank-line scan runs straight on into the next constant and reports
    // a mismatch that is really two constants concatenated.
    const end = quote === '"' ? block.indexOf('")\n') + 1 : block.indexOf(';\n');
    return [...block.slice(0, end).matchAll(quote === '"' ? /"((?:[^"\\]|\\.)*)"/g : /'((?:[^'\\]|\\.)*)'|"((?:[^"\\]|\\.)*)"/g)]
      .map((m) => (m[1] ?? m[2]).replace(/\\'/g, "'")).join('').replace(/\s+/g, ' ').trim();
  };
  for (const name of ['RIGID_STATES', 'RIGID_STATES_SAME', 'RIGID_STATES_BUILT']) {
    const fromPython = lift(python3, `${name} = (`, '"');
    check(`${name} is one sentence in the agent and the browser`,
          fromPython.length > 80 && fromPython === lift(script3, `const ${name} =`, "'"),
          fromPython.slice(0, 70));
  }
}


/* a ligand is taken out, and nothing else is */

section('a ligand can be taken out, and the polymer is not touched');
{
  const campaign = await freshCampaign();
  const context = contextFor(campaign, fakeApi());
  const cam = readFileSync(join(root, 'tools/fixtures/calmodulin-1cll.pdb'), 'utf8');
  await campaign.writeFile('cam.pdb', cam);
  const tried = async (tool, args) => {
    try { return await tools.runTool(context, tool, args); }
    catch (error) {
      if (!(error instanceof tools.ToolError)) throw error;
      return { refused: error.message };
    }
  };
  const lines = (text, prefix) => text.split('\n').filter((line) => line.startsWith(prefix));
  const sameAs = (a, b) => a.length === b.length && a.every((line, i) => line === b[i]);

  const altlocs = lines(cam, 'ATOM  ').filter((line) => line[16] === 'B');
  check('the fixture has alternate conformers, which is what makes the next checks mean anything',
        altlocs.length === 3, String(altlocs.length));

  // The reason this tool exists. If the parser ever starts keeping alternate
  // conformers this stops being true, and so does a sentence in the description:
  // better that this fails than that the description goes on saying it.
  const cropped = await tried('crop_structure', {
    file: 'cam.pdb', site: 'chain A', radius: 200, name: 'cam-crop.pdb' });
  const croppedAtoms = lines((await campaign.readFile('cam-crop.pdb')) || '', 'ATOM  ').length;
  check('cropping the whole protein with the ligands off loses the alternate conformers',
        croppedAtoms === lines(cam, 'ATOM  ').length - 3,
        `${croppedAtoms} of ${lines(cam, 'ATOM  ').length} atoms${cropped.refused ? ` ${cropped.refused}` : ''}`);

  const all = await tried('strip_ligand', { file: 'cam.pdb', ligand: 'CA' });
  const holo = (await campaign.readFile(all.file || 'nothing.pdb')) || '';
  check('stripping CA writes the copy under a name that says what is missing',
        all.file === 'cam-no-ca.pdb' && all.from === 'cam.pdb', all.file || all.refused);
  check('it removed four calciums and says where each one was',
        (all.removed || []).length === 4 && all.atoms_removed === 4
        && all.removed.every((one) => one.kind === 'ion' && one.at.length === 3
          && one.residue.startsWith('A-CA-')),
        JSON.stringify((all.removed || []).map((one) => one.residue)));
  check('every ATOM line, alternate conformers included, is the line it was',
        sameAs(lines(cam, 'ATOM  '), lines(holo, 'ATOM  ')),
        `${lines(holo, 'ATOM  ').length} of ${lines(cam, 'ATOM  ').length}`);
  check('and the reply says the polymer is unchanged, counting the records it compared',
        all.polymer && all.polymer.unchanged === true && all.polymer.atom_records === 1133,
        JSON.stringify(all.polymer));
  check('the ethanol and the waters it was not asked about are still there, line for line',
        sameAs(lines(cam, 'HETATM').filter((line) => line.slice(17, 20).trim() !== 'CA'),
               lines(holo, 'HETATM'))
        && all.still_in_it && all.still_in_it.EOH === 1 && all.still_in_it.HOH === 4,
        JSON.stringify(all.still_in_it));
  check('and no calcium is', !lines(holo, 'HETATM').some((line) => line.slice(17, 20).trim() === 'CA'));

  const one = await tried('strip_ligand', { file: 'cam.pdb', ligand: 'A-149', name: 'one.pdb' });
  const oneText = (await campaign.readFile('one.pdb')) || '';
  check('a residue spelled chain-number removes that one and leaves the other three',
        (one.removed || []).length === 1 && one.removed[0].number === 149
        && lines(oneText, 'HETATM').filter((line) => line.slice(17, 20).trim() === 'CA').length === 3,
        JSON.stringify(one.still_in_it));
  const long = await tried('strip_ligand', { file: 'cam.pdb', ligand: ['A-CA-150'], name: 'long.pdb' });
  check('and so does chain-name-number, which is what score_site calls it',
        (long.removed || []).length === 1 && long.removed[0].number === 150,
        long.refused || '');

  const two = await tried('strip_ligand', { file: 'cam.pdb', ligand: ['EOH', 'HOH'], name: 'two.pdb' });
  check('several names go in one call, and waters are ligands to be named like any other',
        two.atoms_removed === 7 && two.still_in_it && two.still_in_it.CA === 4,
        JSON.stringify(two.still_in_it));

  // What it will not do, each as a refusal that says what to do instead.
  const asp = await tried('strip_ligand', { file: 'cam.pdb', ligand: 'ASP', name: 'x.pdb' });
  check('a name that is part of the chain is refused, not stripped out of it',
        /part of the polymer/.test(asp.refused || ''), (asp.refused || '').slice(0, 80));
  const byNumber = await tried('strip_ligand', { file: 'cam.pdb', ligand: 'A-118', name: 'x.pdb' });
  check('and so is a residue number that lands on the chain',
        /part of the polymer/.test(byNumber.refused || ''), (byNumber.refused || '').slice(0, 80));
  const absent = await tried('strip_ligand', { file: 'cam.pdb', ligand: 'ZN', name: 'x.pdb' });
  check('a ligand that is not there is refused, naming what is',
        /no ligand `ZN`/.test(absent.refused || '') && /CA x4/.test(absent.refused || '')
        && /EOH/.test(absent.refused || ''), absent.refused);
  const spelled = await tried('strip_ligand', { file: 'cam.pdb', ligand: 'A149', name: 'x.pdb' });
  check('a spelling it cannot read is refused with the three it can',
        /A-149/.test(spelled.refused || '') && /A-CA-149/.test(spelled.refused || ''),
        (spelled.refused || '').slice(0, 80));
  const none = await tried('strip_ligand', { file: 'cam.pdb' });
  check('naming nothing removes nothing', /Nothing is removed that was not named/.test(none.refused || ''),
        none.refused);
  const clobber = await tried('strip_ligand', { file: 'cam.pdb', ligand: 'CA', name: 'cam.pdb' });
  check('a copy will not take its source\'s name',
        /file this copy is made from/.test(clobber.refused || ''), (clobber.refused || '').slice(0, 80));
  check('and the source is as it was', (await campaign.readFile('cam.pdb')) === cam);

  // The records that only exist to point at an atom. A real fixture with none
  // of them tests nothing about them, so this one is made.
  const rec = (serial, name, resn, seq, x, kind = 'ATOM  ', alt = ' ', element = '') => (
    `${kind}${String(serial).padStart(5)} ${name.padEnd(4)}${alt}${resn.padStart(3)} A${String(seq).padStart(4)}    `
    + `${x.toFixed(3).padStart(8)}${(0).toFixed(3).padStart(8)}${(0).toFixed(3).padStart(8)}`
    + `${(1).toFixed(2).padStart(6)}${(10).toFixed(2).padStart(6)}          ${element.padStart(2)}`);
  const synthetic = [
    'HEADER    SYNTHETIC',
    rec(1, ' N  ', 'ALA', 1, 0), rec(2, ' CA ', 'ALA', 1, 1.5), rec(3, ' C  ', 'ALA', 1, 2.5),
    rec(4, ' O  ', 'ALA', 1, 3.2),
    rec(5, ' N  ', 'HIS', 2, 3.8), rec(6, ' CA ', 'HIS', 2, 5.2), rec(7, ' C  ', 'HIS', 2, 6.3),
    rec(8, ' NE2', 'HIS', 2, 7),
    'TER       9      HIS A   2',
    rec(10, 'ZN  ', 'ZN', 101, 7.2, 'HETATM', ' ', 'ZN'),
    'ANISOU   10 ZN    ZN A 101      100    100    100      0      0      0      ZN',
    rec(11, ' C1 ', 'LIG', 102, 20, 'HETATM', ' ', 'C'), rec(12, ' C2 ', 'LIG', 102, 21.4, 'HETATM', ' ', 'C'),
    'TER      13      LIG A 102',
    // HIS 2 NE2 to the zinc, placed by column as the format has it: 13-16 name1,
    // 18-20 resName1, 22 chain1, 23-26 seq1, 43-46 name2, 48-50 resName2, 52 chain2,
    // 53-56 seq2. A line typed by eye was off by two and tested nothing.
    (() => {
      const row = Array(80).fill(' ');
      const put = (column, text) => [...text].forEach((c, i) => { row[column - 1 + i] = c; });
      put(1, 'LINK'); put(13, ' NE2'); put(18, 'HIS'); put(22, 'A'); put(23, '   2');
      put(43, 'ZN  '); put(48, ' ZN'); put(52, 'A'); put(53, ' 101');
      return row.join('').trimEnd();
    })(),
    'CONECT    8   10',
    'CONECT   10    8',
    'CONECT   11   12',
    'CONECT   12   11   10',
    'END',
  ].join('\n');
  await campaign.writeFile('syn.pdb', synthetic);
  const synthStrip = await tried('strip_ligand', { file: 'syn.pdb', ligand: 'ZN', name: 'syn-holo-less.pdb' });
  const synthText = (await campaign.readFile('syn-holo-less.pdb')) || '';
  const link = lines(synthText, 'LINK');
  check('a LINK to the zinc goes with it', link.length === 0 && synthStrip.lines_dropped
        && synthStrip.lines_dropped.link === 1, JSON.stringify(synthStrip.lines_dropped || synthStrip.refused));
  check('so does its ANISOU, and only that one',
        synthStrip.lines_dropped && synthStrip.lines_dropped.anisou === 1 && lines(synthText, 'ANISOU').length === 0);
  check('a CONECT that starts at the zinc is dropped, and one that mentions it loses the entry',
        lines(synthText, 'CONECT').includes('CONECT   12   11')
        && !lines(synthText, 'CONECT').some((line) => /\b10\b/.test(line)),
        lines(synthText, 'CONECT').join(' | '));
  check('a CONECT with nothing left to point at disappears, and the unrelated one is untouched',
        !lines(synthText, 'CONECT').some((line) => line.startsWith('CONECT    8'))
        && lines(synthText, 'CONECT').includes('CONECT   11   12')
        && lines(synthText, 'CONECT').length === 2,
        lines(synthText, 'CONECT').join(' | '));
  check('the TER that closes the other ligand, which was not named, stays',
        lines(synthText, 'TER').length === 2, String(lines(synthText, 'TER').length));
  check('and the polymer is exactly what it was',
        sameAs(lines(synthetic, 'ATOM  '), lines(synthText, 'ATOM  '))
        && lines(synthText, 'HETATM').length === 2, String(lines(synthText, 'HETATM').length));

  // The same two files, read the other way round, by the tool that exists for it.
  const same = await tried('sequence_identity', { file_a: 'cam.pdb', file_b: 'cam-no-ca.pdb' });
  check('a holo and the apo made from it have the identical sequence, by the tool that asks',
        same.identity === 1 && same.aligned === 144, JSON.stringify([same.identity, same.aligned]));
}

section('two lobes can be merged into one chain, through the browser agent');
{
  const campaign = await freshCampaign();
  const context = contextFor(campaign, fakeApi());
  const lobe = (first, last) => {
    const out = [];
    let serial = 1;
    for (let r = first; r <= last; r++) {
      for (const [name, dx, dy] of [['N', 0, 0], ['CA', 1, 0.3], ['C', 2, 0], ['O', 2.2, 1.1]]) {
        out.push(`ATOM  ${String(serial++).padStart(5)}  ${name.padEnd(3)} ALA A${String(r).padStart(4)}    `
          + `${((r - first) * 3.8 + dx).toFixed(3).padStart(8)}${dy.toFixed(3).padStart(8)}`
          + `${(0).toFixed(3).padStart(8)}  1.00  0.00           ${name[0]}  `);
      }
    }
    return `${out.join('\n')}\nEND\n`;
  };
  await campaign.writeFile('lobe1.pdb', lobe(1, 74));
  await campaign.writeFile('lobe2.pdb', lobe(1, 66));
  const merged = await tools.runTool(context, 'merge_structures', {
    parts: [{ file: 'lobe1.pdb', as_chain: 'A' },
            { file: 'lobe2.pdb', as_chain: 'A', shift: [0, 0, 40] }],
    name: 'one-chain.pdb',
  });
  check('as_chain writes the two as one chain and numbers them with room between',
        merged.chains.A.ranges.join() === 'A1-74,A101-166'
        && merged.parts.every((part) => part.became.join() === 'A'), JSON.stringify(merged.chains));
  check('and the reply gives the contig that builds a linker across it',
        merged.linker_contig_example === 'A1-74/12-12/A101-166', merged.linker_contig_example);
  const text = (await campaign.readFile('one-chain.pdb')) || '';
  const starting = (prefix) => text.split('\n').filter((line) => line.startsWith(prefix));
  check('the file holds one chain in one stretch',
        new Set(starting('ATOM  ').map((line) => line[21])).size === 1
        && starting('TER').length === 1);
  const refused = await tools.runTool(context, 'merge_structures', {
    parts: [{ file: 'lobe1.pdb', as_chain: 'A' }, { file: 'lobe2.pdb', as_chain: 'AB' }],
  }).then(() => '', (error) => error.message);
  check('a name that is not one letter is refused', /single letter/.test(refused), refused.slice(0, 80));
}

section('two lobes can be asked of one design, through the browser agent');
{
  const campaign = await freshCampaign();
  const context = contextFor(campaign, fakeApi());
  const blob = (z0) => {
    const out = [];
    for (let i = 0; i < 4; i++) for (let j = 0; j < 4; j++) for (let l = 0; l < 4; l++) {
      out.push([i * 4 - 6, j * 4 - 6, z0 + l * 4]);
    }
    return out;
  };
  const write = (points) => `${points.map((p, n) => `ATOM  ${String(n + 1).padStart(5)}  CA  ALA A${String(n + 1).padStart(4)}    `
    + `${p[0].toFixed(3).padStart(8)}${p[1].toFixed(3).padStart(8)}${p[2].toFixed(3).padStart(8)}`
    + '  1.00  0.00           C  ').join('\n')}\nEND\n`;
  const linker = Array.from({ length: 6 }, (_, i) => [0, 0, -34 + i * 5]);
  await campaign.writeFile('two.pdb', write([...blob(-50), ...linker, ...blob(0)]));
  await campaign.writeFile('bundle.pdb', write(blob(0)));

  const apart = await tools.runTool(context, 'measure_structure',
    { file: 'two.pdb', split: 'resi 1-64', against: 'resi 71-134' });
  check('measure_structure with a split says whether it is two lobes',
        apart.architecture.separate === true && apart.architecture.held_residues === 64
        && apart.architecture.other_residues === 64, JSON.stringify(apart.architecture).slice(0, 110));
  const cut = await tools.runTool(context, 'measure_structure', { file: 'bundle.pdb', split: 'resi 1-32' });
  check('and says so when the two sides are one bundle',
        cut.architecture.separate === false && /one body/.test(cut.architecture.reads_as),
        cut.architecture.reads_as.slice(0, 60));
  const plain = await tools.runTool(context, 'measure_structure', { file: 'two.pdb' });
  check('with no split the reply is what it was, and has no architecture',
        plain.architecture === undefined && plain.geometry.radius_of_gyration > 0);
  const wrong = await tools.runTool(context, 'measure_structure',
    { file: 'two.pdb', against: 'resi 1-5' }).then(() => '', (error) => error.message);
  check('against without split is refused', /needs `split`/.test(wrong), wrong.slice(0, 70));
}

section('identity is position for position, and says when it cannot be');
{
  const campaign = await freshCampaign();
  const context = contextFor(campaign, fakeApi());
  const cam = readFileSync(join(root, 'tools/fixtures/calmodulin-1cll.pdb'), 'utf8');
  await campaign.writeFile('parent.pdb', cam);
  const tried = async (args) => {
    try { return await tools.runTool(context, 'sequence_identity', args); }
    catch (error) {
      if (!(error instanceof tools.ToolError)) throw error;
      return { refused: error.message };
    }
  };
  // Every ATOM record of residue `seq` renamed -- a point mutation, with the
  // side chain left as it was, which is all the sequence reader looks at.
  const mutate = (text, seqs, to) => text.split('\n').map((line) => (
    line.startsWith('ATOM  ') && seqs.includes(parseInt(line.slice(22, 26), 10))
      ? `${line.slice(0, 17)}${to}${line.slice(20)}` : line)).join('\n');

  const self = await tried({ file_a: 'parent.pdb', file_b: 'parent.pdb' });
  check('a structure against itself is exactly 1, over every residue it has',
        self.identity === 1 && self.identical === 144 && self.aligned === 144
        && self.chains[0].paired_by === 'residue number', JSON.stringify([self.identity, self.aligned]));

  const query = cam.split('\n').find((line) => line.startsWith('ATOM  ') && line.slice(17, 20) === 'LEU');
  const at = parseInt(query.slice(22, 26), 10);
  await campaign.writeFile('mutant.pdb', mutate(cam, [at], 'ALA'));
  const point = await tried({ file_a: 'parent.pdb', file_b: 'mutant.pdb' });
  check('one residue changed is one position fewer in 144, and the reply names the position',
        point.identical === 143 && point.chains[0].differences.length === 1
        && point.chains[0].differences[0].at === `A${at}`
        && point.chains[0].differences[0].was === 'L' && point.chains[0].differences[0].now === 'A',
        JSON.stringify(point.chains && point.chains[0].differences));
  check('and the identity is the ratio, not a rounded guess at it',
        point.identity === Math.round((143 / 144) * 10000) / 10000, String(point.identity));
  check('the reading says nothing was aligned, so nobody quotes it as homology',
        /Nothing was aligned/.test(point.how_to_read || ''));

  // A design that is a piece of its parent, numbered as the parent is.
  const piece = cam.split('\n').filter((line) => !/^(ATOM  |HETATM|TER)/.test(line)
    || (line.startsWith('ATOM  ') && parseInt(line.slice(22, 26), 10) <= 80)).join('\n');
  await campaign.writeFile('piece.pdb', piece);
  const cut = await tried({ file_a: 'parent.pdb', file_b: 'piece.pdb' });
  check('a piece with the parent\'s numbering is compared where they overlap, and counts what it lacks',
        cut.identity === 1 && cut.aligned === cut.chains[0].length_b && cut.chains[0].only_in_a > 0
        && cut.chains[0].only_in_b === 0, JSON.stringify(cut.chains && cut.chains[0]).slice(0, 160));

  // The same residues under other numbers: a rebuilt model, a design renumbered from 1.
  const shifted = cam.split('\n').map((line) => {
    if (!/^(ATOM  |HETATM)/.test(line)) return line;
    const seq = parseInt(line.slice(22, 26), 10) + 1000;
    return `${line.slice(0, 22)}${String(seq).padStart(4)}${line.slice(26)}`;
  }).join('\n');
  await campaign.writeFile('shifted.pdb', shifted);
  const moved = await tried({ file_a: 'parent.pdb', file_b: 'shifted.pdb' });
  check('numbered apart but the same length, it pairs by index and says that is what it did',
        moved.identity === 1 && moved.chains[0].paired_by === 'index', JSON.stringify(moved.chains && moved.chains[0].paired_by));

  const shiftedShort = shifted.split('\n').filter((line) => !line.startsWith('ATOM  ')
    || parseInt(line.slice(22, 26), 10) <= 1080).join('\n');
  await campaign.writeFile('shifted-short.pdb', shiftedShort);
  const lost = await tried({ file_a: 'parent.pdb', file_b: 'shifted-short.pdb' });
  check('neither numbered alike nor the same length is a refusal, not an alignment',
        /neither numbered alike nor the same length/.test(lost.refused || ''), (lost.refused || '').slice(0, 100));

  // Chains.
  const renamed = cam.split('\n').map((line) => (/^(ATOM  |HETATM)/.test(line)
    ? `${line.slice(0, 21)}B${line.slice(22)}` : line)).join('\n');
  await campaign.writeFile('chain-b.pdb', renamed);
  const apart = await tried({ file_a: 'parent.pdb', file_b: 'chain-b.pdb' });
  check('chains with no id in common are refused, with the two arguments that fix it',
        /chain_a and chain_b/.test(apart.refused || ''), (apart.refused || '').slice(0, 100));
  const named = await tried({ file_a: 'parent.pdb', file_b: 'chain-b.pdb', chain_a: 'A', chain_b: 'B' });
  check('and naming them compares them', named.identity === 1 && named.chains[0].chain_b === 'B',
        named.refused || '');
  const missing = await tried({ file_a: 'parent.pdb', file_b: 'parent.pdb', chain_a: 'Z' });
  check('a chain that is not there is refused, naming the ones that are',
        /no polymer chain Z/.test(missing.refused || '') && /A/.test(missing.refused || ''), missing.refused);
}

/* ------------------------------- the bench test, through the tool surface

   The geometry of `coupling_plan` is checked in tools/check.mjs, against the
   action. What is checked here is the half that differs between the two
   agents: the schema the model is handed, the keys this file hand-writes on
   the way in, and whether the brief tells the model the tool exists. The last
   block sends ONE request through both agents and compares the replies key by
   key, because this file is where the browser agent's copy of the arguments
   lives and it is the copy that drifts.                                     */

section('coupling_plan: the tool both agents are handed');
{
  const entry = TABLE.tools.find((t) => t.name === 'coupling_plan');
  check('coupling_plan is exported, and costs cpu rather than a card',
        entry && entry.cost === 'cpu', entry && entry.cost);
  check('and the page has a body for it', tools.TOOLS.has('coupling_plan'));
  const schema = entry.parameters;
  check('the three numbers with no default are required of the model',
        ['r0', 'reach', 'kd_tolerance_fold'].every((key) => schema.required.includes(key)),
        schema.required.join(', '));
  check('and so are the two selections, and the ion',
        ['across', 'hold_still', 'ion'].every((key) => schema.required.includes(key)));
  check('the optional arguments are the ones the plan listed, and no others',
        Object.keys(schema.properties).filter((key) => !schema.required.includes(key))
          .join(',') === 'label_sites,cutoff,shell_clearance,buried_sasa,min_samples,limit',
        Object.keys(schema.properties).filter((key) => !schema.required.includes(key)).join(','));
  check('the description tells the model a dye pair by name is refused',
        /dye pair BY NAME is refused/.test(MANUAL(entry)));
  check('and that the reply is a checklist for a bench scientist, not a protocol',
        /checklist for a\s+bench scientist/.test(MANUAL(entry))
        && /not a validated\s+protocol/.test(MANUAL(entry)));
  check('and that nothing in it claims the mutant loses the site',
        /PRE-REGISTERED PREDICTION/.test(MANUAL(entry)));
  check('and that there are no populations in it',
        /no populations in it/.test(MANUAL(entry)));
  check('the playbook tells the model the tool exists and when to reach for it',
        /coupling_plan/.test(SKILL_TEXT['reading-switch-evidence'])
        && /COUPLING_PLAN/.test(SKILL_TEXT['reading-switch-evidence']));
  const sw = SKILL_TEXT['reading-switch-evidence-reference'];
  check('and that the long form puts its section after the switch gate, and the hinge '
        + 'build order names it before that',
        sw.indexOf('WHETHER IT SWITCHED')
          < sw.indexOf('COUPLED, NOT OBSERVED SEPARATELY')
        && /coupling_plan, before you write the report/.test(
          SKILL_TEXT['ion-gated-hinge-two-state-reference']));
}

section('coupling_plan: the same request through both agents');
{
  const campaign = await freshCampaign('design a real zinc-gated hinge');
  const context = contextFor(campaign, fakeApi());
  // The same synthetic hinge tools/check.mjs uses, built here so the two
  // agents are handed byte-identical files.
  const hinge = (angle, ion, jitter, seed) => {
    let state = (seed * 2654435761) % 2147483647;
    const noise = () => {
      state = (state * 48271) % 2147483647;
      return ((state / 2147483647) - 0.5) * 2 * jitter;
    };
    const lines = ['HEADER    SYNTHETIC HINGE'];
    const od = [];
    let serial = 0;
    const atom = (name, resName, seq, element, p) => {
      if (name === 'OD1') od.push(p);
      serial++;
      lines.push(`ATOM  ${String(serial).padStart(5)} ${name.padEnd(4)} ${resName.padEnd(3)} `
        + `A${String(seq).padStart(4)}    `
        + `${(p[0] + noise()).toFixed(3).padStart(8)}${(p[1] + noise()).toFixed(3).padStart(8)}`
        + `${(p[2] + noise()).toFixed(3).padStart(8)}  1.00  0.00          `
        + `${element.padStart(2)}  `);
    };
    const PIVOT = [4, 0, 0];
    const turn = (p) => {
      const t = (angle * Math.PI) / 180;
      const dx = p[0] - PIVOT[0];
      const dy = p[1] - PIVOT[1];
      return [PIVOT[0] + dx * Math.cos(t) - dy * Math.sin(t),
              PIVOT[1] + dx * Math.sin(t) + dy * Math.cos(t), p[2]];
    };
    const backbone = (seq, resName, ca, rotate) => {
      const place = (offset) => {
        const p = [ca[0] + offset[0], ca[1] + offset[1], ca[2] + offset[2]];
        return rotate ? turn(p) : p;
      };
      atom('N', resName, seq, 'N', place([-1.2, 0.5, 0]));
      atom('CA', resName, seq, 'C', place([0, 0, 0]));
      atom('C', resName, seq, 'C', place([1.2, 0.5, 0]));
      atom('O', resName, seq, 'O', place([1.4, 0.6, 1.1]));
      atom('CB', resName, seq, 'C', place([0, -1.5, 0.2]));
    };
    for (let i = 1; i <= 12; i++) {
      backbone(i, i === 12 ? 'ASP' : (i % 3 === 0 ? 'SER' : 'LEU'), [-(12 - i) * 3.8, 0, 0], false);
      if (i === 12) {
        atom('CG', 'ASP', i, 'C', [1.0, -2.6, 0.2]);
        atom('OD1', 'ASP', i, 'O', [2.4, -1.1, 0.2]);
        atom('OD2', 'ASP', i, 'O', [1.2, -3.8, 0.2]);
      }
    }
    for (let j = 51; j <= 62; j++) {
      backbone(j, j === 51 ? 'ASP' : (j % 4 === 0 ? 'THR' : 'ALA'),
               [PIVOT[0] + (j - 50) * 3.8, 0, 0], true);
      if (j === 51) {
        atom('CG', 'ASP', j, 'C', turn([PIVOT[0] + 3.8 + 1.0, -2.6, 0.2]));
        atom('OD1', 'ASP', j, 'O', turn([PIVOT[0] + 3.8 - 1.9, -1.1, 0.2]));
        atom('OD2', 'ASP', j, 'O', turn([PIVOT[0] + 3.8 + 1.2, -3.8, 0.2]));
      }
    }
    if (ion) {
      const at = [0, 1, 2].map((k) => (od[0][k] + od[1][k]) / 2);
      serial++;
      lines.push(`HETATM${String(serial).padStart(5)} ZN   ZN  A 301    `
        + `${at[0].toFixed(3).padStart(8)}${at[1].toFixed(3).padStart(8)}`
        + `${at[2].toFixed(3).padStart(8)}  1.00  0.00          ZN  `);
    }
    lines.push('END');
    return lines.join('\n');
  };

  const files = {
    'closed.pdb': hinge(15, true, 0, 1),
    'open.pdb': hinge(105, false, 0, 1),
    'zinc-1.pdb': hinge(15, true, 0.25, 1),
    'zinc-2.pdb': hinge(16, true, 0.25, 2),
    'zinc-3.pdb': hinge(14, true, 0.25, 3),
    'apo-1.pdb': hinge(105, false, 0.25, 4),
    'apo-2.pdb': hinge(103, false, 0.25, 5),
    'apo-3.pdb': hinge(107, false, 0.25, 6),
  };
  for (const [name, text] of Object.entries(files)) await campaign.writeFile(name, text);

  const args = {
    states: [{ name: 'closed', file: 'closed.pdb' }, { name: 'open', file: 'open.pdb' }],
    predictions: [
      { condition: 'zinc', expect: 'closed', file: 'zinc-1.pdb' },
      { condition: 'zinc', expect: 'closed', file: 'zinc-2.pdb' },
      { condition: 'zinc', expect: 'closed', file: 'zinc-3.pdb' },
      { condition: 'apo', expect: 'open', file: 'apo-1.pdb' },
      { condition: 'apo', expect: 'open', file: 'apo-2.pdb' },
      { condition: 'apo', expect: 'open', file: 'apo-3.pdb' },
    ],
    ion: 'ZN', across: 'resi 1-12', hold_still: 'resi 1-12',
    r0: 54, reach: 10, kd_tolerance_fold: 3,
  };
  const browser = await tools.runTool(context, 'coupling_plan', args);
  check('the browser agent runs it over its own workspace files',
        browser.pairs[0].separable === true && browser.states.holo === 'closed',
        browser.pairs[0].pair.join('/'));
  check('the samples are labelled from the file names when nothing else names them',
        Object.keys(browser.predictions_select_states.per_condition).join(',') === 'zinc,apo');

  // And now the same request, through the Python tool. The files are written
  // where that tool can read them; everything else about the request is the
  // same object, serialised once.
  const { execFileSync } = await import('node:child_process');
  // The files go down the pipe rather than into a temp directory: the Python
  // tool only ever asks its campaign for a name, so a workspace it can read is
  // two methods, and a check that writes outside the tree is a check that
  // needs somewhere to write.
  const driver = 'import json, sys\n'
    + 'sys.path.insert(0, ".")\n'
    + 'from proteincad import agent_tools\n'
    + 'class Named:\n'
    + '    def __init__(self, there): self.there = there\n'
    + '    def is_file(self): return self.there\n'
    + 'class Bag:\n'
    + '    def __init__(self, files): self.files = files\n'
    + '    def file_path(self, n): return Named(n in self.files)\n'
    + '    def read_file(self, n): return self.files[n]\n'
    + '    def write_file(self, n, t): self.files[n] = t; return n\n'
    + 'sent = json.load(sys.stdin)\n'
    + 'context = agent_tools.ToolContext(config=None, jobs=None, scans=None,\n'
    + '                                  campaign=Bag(sent["files"]))\n'
    + 'try:\n'
    + '    print(json.dumps(agent_tools.run_tool(context, "coupling_plan", sent["args"])))\n'
    + 'except agent_tools.ToolError as error:\n'
    + '    print(json.dumps({"refused": str(error)}))\n';
  const throughPython = (sent) => JSON.parse(execFileSync(
    'python3', ['-c', driver], { cwd: root, encoding: 'utf8',
      input: JSON.stringify({ files, args: sent }), maxBuffer: 64 * 1024 * 1024 }));
  const python = throughPython(args);
  const drift = [];
  const compare = (a, b, path) => {
    const left = a === undefined ? 'absent' : (a === null ? 'null' : typeof a);
    const right = b === undefined ? 'absent' : (b === null ? 'null' : typeof b);
    if (left !== right) { drift.push(`${path}: ${left} / ${right}`); return; }
    if (Array.isArray(a) !== Array.isArray(b)) { drift.push(`${path}: array / not`); return; }
    if (a && typeof a === 'object') {
      for (const key of new Set([...Object.keys(a), ...Object.keys(b)])) {
        compare(a[key], b[key], `${path}.${key}`);
      }
      return;
    }
    if (a !== b) drift.push(`${path}: ${JSON.stringify(a)} / ${JSON.stringify(b)}`);
  };
  compare(browser, python, 'reply');
  check('TWO AGENTS, ONE CONTRACT: the same request comes back identical from both',
        drift.length === 0, drift.slice(0, 4).join(' | '));

  // And the same for a request that must be refused, because a refusal that
  // differs between the two agents is a tool that behaves differently.
  for (const [what, missing] of [['r0', 'r0'], ['reach', 'reach'],
    ['kd_tolerance_fold', 'kd_tolerance_fold'], ['across', 'across'],
    ['hold_still', 'hold_still']]) {
    const sent = { ...args };
    delete sent[missing];
    let browserSaid = '';
    try { await tools.runTool(context, 'coupling_plan', sent); }
    catch (error) { browserSaid = error.message; }
    const pythonSaid = (throughPython(sent).refused || '').replace(/^`/, '`');
    check(`and so does the refusal when \`${what}\` is left out`,
          browserSaid.length > 40 && browserSaid === pythonSaid,
          `${browserSaid.slice(0, 40)} / ${pythonSaid.slice(0, 40)}`);
  }
}

/* --------------------------- the strain check, through the tool surface

   The geometry is checked in tools/check.mjs against the action. Here: the
   schema the model is handed, the keys this file hand-writes, whether the brief
   says the tool exists, and the one thing that genuinely differs between the
   two agents -- the page cannot run a binary or a Python library, so it reports
   the canonical backends as not asked rather than as absent.               */

section('stereochemistry: the tool both agents are handed');
{
  const entry = TABLE.tools.find((t) => t.name === 'stereochemistry');
  check('stereochemistry is exported, and costs cpu rather than a card',
        entry && entry.cost === 'cpu', entry && entry.cost);
  check('and the page has a body for it', tools.TOOLS.has('stereochemistry'));
  check('only the file is required: every threshold has a default and is echoed',
        entry.parameters.required.join(',') === 'file');
  check('the thresholds the plan listed are all settable',
        ['min_overlap', 'bond_separation', 'buried_atom_sasa', 'hbond_distance', 'cis_limit',
          'twist_limit', 'eclipsed_limit', 'limit', 'interface']
          .every((key) => key in entry.parameters.properties));
  check('the description refuses the three words before it says anything else',
        /NOT a clashscore and NOT an outlier\s+percentage/.test(MANUAL(entry))
        && /those words are not used for them/.test(MANUAL(entry)));
  check('and warns that a backbone with no side chains cannot fail a side-chain test',
        /NOTHING TO CHECK/.test(MANUAL(entry))
        && /a reply full of zeros reads as a\s+pass/.test(MANUAL(entry)));
  check('and says nothing is substituted while a backend is absent',
        /Nothing is\s+substituted/.test(MANUAL(entry))
        && /PyRosetta[^.]*has never run in this project/.test(MANUAL(entry)));
  check('the playbook tells the model the tool exists, and when it is worth running',
        /stereochemistry/.test(SKILL_TEXT['reading-switch-evidence'])
        && /STEREOCHEMISTRY/.test(SKILL_TEXT['reading-switch-evidence']));
}

section('stereochemistry: the same request through both agents');
{
  const campaign = await freshCampaign('check a design for strain');
  const context = contextFor(campaign, fakeApi());
  const cam = readFileSync(join(root, 'tools/fixtures/calmodulin-1cll.pdb'), 'utf8');
  await campaign.writeFile('cam.pdb', cam);

  const args = { file: 'cam.pdb', interface: { between: 'resi 1-75', and: 'resi 82-146' } };
  const browser = await tools.runTool(context, 'stereochemistry', args);
  check('the browser agent runs it over its own workspace file',
        browser.torsions.counts.eclipsed_chi1 === 21
        && browser.buried_unsatisfied_polars.at_the_interface.buried_by_the_closure > 0,
        JSON.stringify(browser.torsions.counts));

  const { execFileSync } = await import('node:child_process');
  const driver = 'import json, sys\n'
    + 'sys.path.insert(0, ".")\n'
    + 'from proteincad import agent_tools\n'
    + 'class Named:\n'
    + '    def __init__(self, there): self.there = there\n'
    + '    def is_file(self): return self.there\n'
    + 'class Bag:\n'
    + '    def __init__(self, files): self.files = files\n'
    + '    def file_path(self, n): return Named(n in self.files)\n'
    + '    def read_file(self, n): return self.files[n]\n'
    + '    def write_file(self, n, t): self.files[n] = t; return n\n'
    + 'sent = json.load(sys.stdin)\n'
    + 'context = agent_tools.ToolContext(config=None, jobs=None, scans=None,\n'
    + '                                  campaign=Bag(sent["files"]))\n'
    + 'try:\n'
    + '    print(json.dumps(agent_tools.run_tool(context, "stereochemistry", sent["args"])))\n'
    + 'except agent_tools.ToolError as error:\n'
    + '    print(json.dumps({"refused": str(error)}))\n';
  const throughPython = (sent) => JSON.parse(execFileSync(
    'python3', ['-c', driver], { cwd: root, encoding: 'utf8',
      // These checks are about a server that has NO clashscore backend. Whether this
      // machine has reduce and probe is not their business: name an empty directory,
      // and the lookup does not fall back to PATH. The installed case is in
      // check_agent.py and tools/check_molprobity.py.
      env: { ...process.env, PROTEINCAD_MOLPROBITY_DIR: '/nonexistent-molprobity-dir',
        PROTEINCAD_CCTBX: '/nonexistent-cctbx-dir' },
      input: JSON.stringify({ files: { 'cam.pdb': cam }, args: sent }),
      maxBuffer: 64 * 1024 * 1024 }));
  const python = throughPython(args);

  const drift = [];
  const compare = (a, b, path) => {
    const left = a === undefined ? 'absent' : (a === null ? 'null' : typeof a);
    const right = b === undefined ? 'absent' : (b === null ? 'null' : typeof b);
    if (left !== right) { drift.push(`${path}: ${left} / ${right}`); return; }
    if (a && typeof a === 'object') {
      for (const key of new Set([...Object.keys(a), ...Object.keys(b)])) {
        compare(a[key], b[key], `${path}.${key}`);
      }
      return;
    }
    if (a !== b) drift.push(`${path}: ${JSON.stringify(a)} / ${JSON.stringify(b)}`);
  };
  const { backends: fromPage, verdict: pageVerdict, ...pageRest } = browser;
  const { backends: fromServer, verdict: serverVerdict, ...serverRest } = python;
  compare(pageRest, serverRest, 'reply');
  check('TWO AGENTS, ONE CONTRACT: every measured number is identical in both',
        drift.length === 0, drift.slice(0, 4).join(' | '));
  check('and the backends block has the same rows, in the same order, both sides',
        fromPage.map((row) => row.id).join(',') === fromServer.map((row) => row.id).join(',')
        && fromPage.every((row, i) => row.available === fromServer[i].available),
        `${fromPage.map((r) => r.id)} / ${fromServer.map((r) => r.id)}`);
  check('the page says it cannot ask them; the server says what is missing from it',
        fromPage.every((row) => /not asked here/.test(row.why))
        && /neither is installed.*python3 -m proteincad\.stereo setup/
          .test(fromServer.find((row) => row.id === 'probe').why)
        && /cctbx validator is not installed.*install\.sh/
          .test(fromServer.find((row) => row.id === 'cctbx').why)
        && /PyRosetta is not installed/
          .test(fromServer.find((row) => row.id === 'rosetta').why),
        fromServer.map((row) => row.why.slice(0, 40)).join(' | '));
  check('neither side reports a clashscore, because neither can compute one',
        fromPage.concat(fromServer).every((row) => row.clashscore === undefined));
  check('and the server\u2019s rows carry the one command each backend needs',
        fromServer.find((row) => row.id === 'rosetta').how_to_install
          === 'python3 -m proteincad.landscape setup-rosetta'
        && /reduce/.test(fromServer.find((row) => row.id === 'probe').how_to_install));
  check('both verdicts end on no canonical backend having answered',
        /No canonical backend answered/.test(pageVerdict)
        && /No canonical backend answered/.test(serverVerdict));
}


/* ------------------------------------ segment stability, through the tool surface

   `segment_stability` is a wire onto `web/src/core/opening.js`, whose two models
   tools/check.mjs already holds to an answer nobody here chose -- ubiquitin's
   C-terminal tail is the least protected part of the molecule in every
   hydrogen-exchange study. What is checked here is the agents' half: the schema
   the model is handed, the keys the page hand-writes, the two refusals that stop
   a reply, and whether one request comes back identical from both agents.

   The lid validation -- the published or measured mobile region of every curated
   pair, and whether `soft_segments` lands on it -- is a script of its own,
   tools/check_segment_stability.mjs, because it needs data/cache and minutes. */

section('segment_stability: the tool both agents are handed');
{
  const entry = TABLE.tools.find((t) => t.name === 'segment_stability');
  check('segment_stability is exported, costs cpu rather than a card, and the page has a body',
        entry && entry.cost === 'cpu' && tools.TOOLS.has('segment_stability'),
        entry && entry.cost);
  check('only the file is required: every setting has a default and is echoed back',
        entry.parameters.required.join(',') === 'file');
  check('the settings are the ones the action range-checks, and no others',
        Object.keys(entry.parameters.properties).join(',')
          === 'file,chain,segment,max_open,max_units,partitions,residual_limit',
        Object.keys(entry.parameters.properties).join(','));
  const manual = MANUAL(entry);
  check('the description tells the model that running it on the segment ALONE is the wrong '
        + 'move, with the numbers that say so',
        /never runs it and never reports one/.test(manual)
        && /native_fraction 0\.000/.test(manual), manual.slice(0, 0));
  check('and that there is no population, no Kd and no rate in it',
        /No open\/closed population, no Kd, no rate, no barrier/.test(manual));
  check('and that a bare backbone from an engine is not something to run it on',
        /bare backbone/.test(manual) && /poly-glycine/.test(manual));
  check('and that a segment which does not come out soft has not been shown to be rigid',
        /misses the NMP domain/.test(manual));
  check('and that the ensemble only sees the residues it is given',
        /sees ONLY the residues it is given/.test(manual));
  check('the playbook tells the model the tool exists and when to reach for it',
        /`segment_stability`/.test(SKILL_TEXT['segment-stability'] || ''));

  // The caveat the tool reports is opening.js's own paragraph, exported from
  // there rather than retyped at this end. This is the drift check: edit the
  // comment without editing the constant and it fails.
  const opening = await import('../web/src/core/opening.js');
  const source = readFileSync(join(root, 'web/src/core/opening.js'), 'utf8');
  const prose = source.split('\n').filter((line) => line.startsWith('// '))
    .map((line) => line.slice(3)).join(' ').replace(/\s+/g, ' ');
  check('the caveat both agents report is still the comment it was copied from, word for word',
        prose.includes(opening.RANKING_CAVEAT),
        opening.RANKING_CAVEAT.slice(0, 48));
  check('and it is the sentence about trusting the ranking before the value',
        /trust "this helix is the floppiest thing in the domain" well before/
          .test(opening.RANKING_CAVEAT));
}

section('segment_stability: the same request through both agents');
{
  const campaign = await freshCampaign('find the floppiest part of a protein');
  const context = contextFor(campaign, fakeApi());
  const ubq = readFileSync(join(root, 'tools/fixtures/1ubq.pdb'), 'utf8');
  // A piece of the same protein, cropped out: the shape this model must refuse.
  const piece = core.ACTIONS.crop({ structure: { text: ubq, name: '1ubq.pdb' },
    site: 'chain A and resi 1-40', radius: 0 }).pdb;
  const files = { '1ubq.pdb': ubq, 'piece.pdb': piece };
  for (const [name, text] of Object.entries(files)) await campaign.writeFile(name, text);

  const args = { file: '1ubq.pdb', segment: 'chain A and resi 71-76' };
  const browser = await tools.runTool(context, 'segment_stability', args);
  // The known answer, and nothing in the request told it where to look.
  check('the softest run in ubiquitin is its C-terminal tail, found unaided',
        browser.soft_segments[0].from === 73 && browser.soft_segments[0].to === 76,
        browser.soft_segments.map((run) => `${run.chain}${run.from}-${run.to}@${run.mean}`)
          .join(', '));
  check('and the tail named as a segment comes back inside it, below the plateau',
        browser.segment.in_soft_segments.length === 1
        && browser.segment.attached < browser.segment.plateau,
        `${browser.segment.attached} of ${browser.segment.plateau}`);
  check('the segment block carries no stability of its own: that number does not exist',
        browser.segment.global_dG === undefined
        && /No lid stability/.test(browser.not_computed[0]),
        Object.keys(browser.segment).join(','));
  check('the reply carries the model\u2019s own caveat and what it did not compute',
        /trust "this helix is the floppiest/.test(browser.caveat)
        && browser.not_computed.length >= 5);

  const { execFileSync } = await import('node:child_process');
  const driver = 'import json, sys\n'
    + 'sys.path.insert(0, ".")\n'
    + 'from proteincad import agent_tools\n'
    + 'class Named:\n'
    + '    def __init__(self, there): self.there = there\n'
    + '    def is_file(self): return self.there\n'
    + 'class Bag:\n'
    + '    def __init__(self, files): self.files = files\n'
    + '    def file_path(self, n): return Named(n in self.files)\n'
    + '    def read_file(self, n): return self.files[n]\n'
    + '    def write_file(self, n, t): self.files[n] = t; return n\n'
    + 'sent = json.load(sys.stdin)\n'
    + 'context = agent_tools.ToolContext(config=None, jobs=None, scans=None,\n'
    + '                                  campaign=Bag(sent["files"]))\n'
    + 'try:\n'
    + '    print(json.dumps(agent_tools.run_tool(context, "segment_stability", sent["args"])))\n'
    + 'except agent_tools.ToolError as error:\n'
    + '    print(json.dumps({"refused": str(error)}))\n';
  const throughPython = (sent) => JSON.parse(execFileSync(
    'python3', ['-c', driver], { cwd: root, encoding: 'utf8',
      input: JSON.stringify({ files, args: sent }), maxBuffer: 64 * 1024 * 1024 }));

  const python = throughPython(args);
  const drift = [];
  const compare = (a, b, path) => {
    const left = a === undefined ? 'absent' : (a === null ? 'null' : typeof a);
    const right = b === undefined ? 'absent' : (b === null ? 'null' : typeof b);
    if (left !== right) { drift.push(`${path}: ${left} / ${right}`); return; }
    if (Array.isArray(a) !== Array.isArray(b)) { drift.push(`${path}: array / not`); return; }
    if (a && typeof a === 'object') {
      for (const key of new Set([...Object.keys(a), ...Object.keys(b)])) {
        compare(a[key], b[key], `${path}.${key}`);
      }
      return;
    }
    if (a !== b) drift.push(`${path}: ${JSON.stringify(a)} / ${JSON.stringify(b)}`);
  };
  compare(browser, python, 'reply');
  check('TWO AGENTS, ONE CONTRACT: every number comes back identical from both',
        drift.length === 0, drift.slice(0, 4).join(' | '));

  // And every refusal, because a refusal that differs between the two agents is
  // a tool that behaves differently. Both sides raise all of these from the
  // same action, which is the point: there is one copy of each sentence.
  const refusals = [
    ['the truncation did not hold', { file: '1ubq.pdb', residual_limit: 0 },
      /did not converge: residual is/],
    ['the model does not hold the structure folded', { file: 'piece.pdb' },
      /does not hold this structure folded/],
    ['the segment is two residues', { file: '1ubq.pdb', segment: 'chain A and resi 75-76' },
      /A dG_open of one or two residues is noise/],
    ['there is no such chain', { file: '1ubq.pdb', chain: 'Z' }, /has no chain Z/],
    ['max_open is out of range', { file: '1ubq.pdb', max_open: 9 }, /it runs from 1 to 5/],
  ];
  for (const [what, sent, expected] of refusals) {
    let browserSaid = '';
    try { await tools.runTool(context, 'segment_stability', sent); }
    catch (error) { browserSaid = error.message; }
    const pythonSaid = throughPython(sent).refused || '';
    check(`and the refusal is word for word the same when ${what}`,
          browserSaid.length > 40 && browserSaid === pythonSaid && expected.test(browserSaid),
          `${browserSaid.slice(0, 50)} / ${pythonSaid.slice(0, 50)}`);
  }
}


/* -------------------------------------------------------- the lid-softening dial

   `soften_interface`: buried area, contacts and buried hydrophobics between a mobile
   segment and the base it rests on, as a series over truncations of the segment. Both
   agents call ONE action, so the two cannot answer differently -- which is what the
   second section here holds them to, numbers and refusal text alike.

   Two of the numbers below are ground truth rather than regression values. Calmodulin
   1CLL is the extended dumbbell: its two lobes genuinely do not touch, and a dial that
   reported an interface between them would be measuring its own input. Ubiquitin's
   C-terminal tail genuinely is packed against the body, and shortening it genuinely
   takes area away.                                                                   */

section('soften_interface: the tool both agents are handed');
{
  const entry = TABLE.tools.find((t) => t.name === 'soften_interface');
  check('soften_interface is exported, and costs nothing',
        entry && entry.cost === 'none', entry && entry.cost);
  check('and the page has a body for it', tools.TOOLS.has('soften_interface'));
  check('the file and the two parts are required; everything else has a default',
        entry.parameters.required.join(',') === 'file,segment,base');
  check('both dials the paper used are settable, and so is the keep-away distance',
        ['truncate', 'truncate_from', 'ligand', 'ligand_shell', 'allow_cut_into_ligand_shell',
          'min_buried_side_chain', 'cutoff', 'skip_adjacent', 'limit']
          .every((key) => key in entry.parameters.properties));
  check('the description says it is a proxy before it says anything it measures',
        /PROXY FOR INTERFACE STRENGTH AND NOTHING ELSE/.test(MANUAL(entry)));
  // These four are in the long manual rather than the prompt -- the description
  // was condensed into `tool-manuals-motion-reference` to pay for the tool's
  // place in the prompt at all -- so `MANUAL` is what is searched, and the
  // spaces are `\s+` because the manual is wrapped text.
  check('and refuses kinetics, Kd and ddG by name',
        /does NOT predict an\s+on-rate, a Kd, a ddG/.test(MANUAL(entry))
        && /no method\s+here predicts kinetics/.test(MANUAL(entry)));
  check('and says the segment is not shown to be mobile and the open state is not read',
        /the open state is not measured and `segment` is not\s+shown to be mobile/
          .test(MANUAL(entry)));
  check('and says a truncation deletes atoms rather than rebuilding anything',
        /modelled by DELETING atoms/.test(MANUAL(entry))
        && /nothing relaxes and no side\s+chain is re-placed/.test(MANUAL(entry)));
  check('and says a substitution is located, not modelled, and names what to run next',
        /substitution is not modelled at all, only\s+located/.test(MANUAL(entry))
        && /mutate_residue` with `scan`/.test(MANUAL(entry)));
  check('and the prompt itself keeps the proxy sentence, not only the manual',
        /PROXY FOR INTERFACE STRENGTH AND NOTHING ELSE/.test(entry.description)
        && /never an on-rate, a Kd, a ddG/.test(entry.description)
        && /tool-manuals-motion-reference/.test(entry.description),
        `${entry.description.length} characters in the prompt`);
  check('the playbook tells the model the tool exists and what it may not conclude',
        /soften_interface/.test(SKILL_TEXT['soften-a-lid-interface'])
        && /NEVER/.test(SKILL_TEXT['soften-a-lid-interface']));
}

section('soften_interface: the same request through both agents, and two known answers');
{
  const campaign = await freshCampaign('soften a lid interface');
  const context = contextFor(campaign, fakeApi());
  const ubq = readFileSync(join(root, 'tools/fixtures/1ubq.pdb'), 'utf8');
  const cam = readFileSync(join(root, 'tools/fixtures/calmodulin-1cll.pdb'), 'utf8');
  await campaign.writeFile('1ubq.pdb', ubq);
  await campaign.writeFile('cam.pdb', cam);

  const { execFileSync } = await import('node:child_process');
  const driver = 'import json, sys\n'
    + 'sys.path.insert(0, ".")\n'
    + 'from proteincad import agent_tools\n'
    + 'class Named:\n'
    + '    def __init__(self, there): self.there = there\n'
    + '    def is_file(self): return self.there\n'
    + 'class Bag:\n'
    + '    def __init__(self, files): self.files = files\n'
    + '    def file_path(self, n): return Named(n in self.files)\n'
    + '    def read_file(self, n): return self.files[n]\n'
    + '    def write_file(self, n, t): self.files[n] = t; return n\n'
    + 'sent = json.load(sys.stdin)\n'
    + 'context = agent_tools.ToolContext(config=None, jobs=None, scans=None,\n'
    + '                                  campaign=Bag(sent["files"]))\n'
    + 'try:\n'
    + '    print(json.dumps(agent_tools.run_tool(context, "soften_interface", sent["args"])))\n'
    + 'except agent_tools.ToolError as error:\n'
    + '    print(json.dumps({"refused": str(error)}))\n';
  const throughPython = (files, sent) => JSON.parse(execFileSync(
    'python3', ['-c', driver], { cwd: root, encoding: 'utf8',
      input: JSON.stringify({ files, args: sent }),
      maxBuffer: 64 * 1024 * 1024 }));

  const drift = [];
  const compare = (a, b, path) => {
    const left = a === undefined ? 'absent' : (a === null ? 'null' : typeof a);
    const right = b === undefined ? 'absent' : (b === null ? 'null' : typeof b);
    if (left !== right) { drift.push(`${path}: ${left} / ${right}`); return; }
    if (a && typeof a === 'object') {
      for (const key of new Set([...Object.keys(a), ...Object.keys(b)])) {
        compare(a[key], b[key], `${path}.${key}`);
      }
      return;
    }
    if (a !== b) drift.push(`${path}: ${JSON.stringify(a)} / ${JSON.stringify(b)}`);
  };

  // Ubiquitin's C-terminal tail against its body. A real interface inside one
  // chain, which is the shape a lid on a base has, and the only one of these
  // fixtures with a tail long enough to take 14 residues off.
  const tail = { file: '1ubq.pdb', segment: 'chain A and resi 60-76',
                 base: 'chain A and resi 1-59' };
  const browser = await tools.runTool(context, 'soften_interface', tail);
  const python = throughPython({ '1ubq.pdb': ubq }, tail);
  compare(browser, python, 'reply');
  check('TWO AGENTS, ONE CONTRACT: every number and every word is identical in both',
        drift.length === 0, drift.slice(0, 4).join(' | '));

  const rung = (k) => browser.series.find((row) => row.removed === k);
  check('the untruncated rung is always measured, and the series is the paper\u2019s',
        browser.series.map((row) => row.removed).join(',') === '0,8,11,14'
        && rung(0).buried_area === 1961.2,
        String(rung(0).buried_area));
  check('GROUND TRUTH: the tail really is packed against the body, mostly with grease',
        rung(0).buried_area_apolar > rung(0).buried_area_polar
        && rung(0).contacts_within_cutoff === 294 && rung(0).buried_hydrophobics === 6,
        `${rung(0).buried_area_apolar} apolar, ${rung(0).contacts_within_cutoff} pairs, `
        + `${rung(0).buried_hydrophobics} buried hydrophobics`);
  check('GROUND TRUTH: taking the tail off takes the interface away, rung by rung',
        rung(8).buried_area === 1204.4 && rung(11).buried_area === 694.9
        && rung(14).buried_area === 442.8
        && rung(8).fraction_of_untruncated === 0.614
        && rung(14).fraction_of_untruncated === 0.226,
        browser.series.map((row) => `${row.removed}:${row.buried_area}`).join(' '));
  check('and the contacts and the buried hydrophobics fall with it',
        rung(8).contacts_within_cutoff < rung(0).contacts_within_cutoff
        && rung(14).contacts_within_cutoff < rung(11).contacts_within_cutoff
        && rung(14).buried_hydrophobics <= rung(8).buried_hydrophobics,
        browser.series.map((row) => `${row.removed}:${row.contacts_within_cutoff}`).join(' '));
  check('the softening candidates are apolar side chains the base buries, biggest first',
        browser.softening_candidates.length > 0
        && browser.softening_candidates[0].residue === 'A69'
        && browser.softening_candidates[0].name === 'LEU'
        && browser.softening_candidates.every((row, i, all) => i === 0
          || all[i - 1].side_chain_buried_by_the_base >= row.side_chain_buried_by_the_base),
        browser.softening_candidates.map((r) => `${r.name}${r.residue}`).join(','));
  // The measured rows must carry no energy, rate or affinity at all -- not a
  // unit of one, not a field named for one -- and the sentences around them
  // must say so in words. The second half is not decoration: a reply whose
  // numbers are honest and whose prose is not is how a proxy gets quoted as a
  // measurement.
  check('and nothing in the measured rows is a rate, an energy or an affinity',
        !/on-rate|kcal|\bKd\b|M-1|s-1|ddG|affinit|kinetic|energ/i
          .test(JSON.stringify({ series: browser.series,
                                 candidates: browser.softening_candidates })),
        JSON.stringify(browser.series[0]).slice(0, 70));
  check('and the prose refuses those four words by name',
        /never a rate, a Kd or a ddG/.test(browser.verdict)
        && /not a kinetics prediction/.test(browser.proxy)
        && /not a Kd, not a ddG/.test(browser.proxy)
        && /an ORDER between variants/.test(browser.proxy),
        browser.verdict.slice(-60));
  check('1UBQ has no ligand, so the keep-away check is reported as not made',
        browser.ligand.how === 'none'
        && /no truncation could be checked for cutting into a binding site/
          .test(browser.ligand.unchecked)
        && /No ligand was found/.test(browser.verdict));

  // Calmodulin 1CLL: two lobes on an extended central helix. They do not touch.
  const lobes = { file: 'cam.pdb', segment: 'chain A and resi 1-75',
                  base: 'chain A and resi 82-146' };
  const camPage = await tools.runTool(context, 'soften_interface', lobes);
  const camServer = throughPython({ 'cam.pdb': cam }, lobes);
  const camDrift = [];
  compare(camPage, camServer, 'reply');
  for (const line of drift.splice(0)) camDrift.push(line);
  check('and the same holds for a second structure, refusals included',
        camDrift.length === 0, camDrift.slice(0, 4).join(' | '));
  check('GROUND TRUTH: 1CLL\u2019s two lobes bury nothing of each other, and it says so',
        camPage.series[0].buried_area === 0 && camPage.series[0].contacts_within_cutoff === 0
        && /bury nothing of each other, so there is no interface here to soften/
          .test(camPage.verdict),
        `${camPage.series[0].buried_area} A^2, ${camPage.series[0].contacts_within_cutoff} pairs`);
  const cut = camPage.series.find((row) => row.removed === 11);
  check('a truncation that would cut into the calcium\u2019s own shell is refused by row',
        Boolean(cut.refused) && cut.buried_area === undefined
        && cut.cuts_into_the_ligand_shell.includes('A67'),
        JSON.stringify(cut.cuts_into_the_ligand_shell));
  check('REFUSED IN THE SAME WORDS: the page and the server send one string, not two',
        cut.refused === camServer.series.find((row) => row.removed === 11).refused
        && /changes the binding site rather than the interface/.test(cut.refused)
        && /allow_cut_into_ligand_shell/.test(cut.refused),
        cut.refused.slice(0, 70));
  const allowed = await tools.runTool(context, 'soften_interface',
                                      { ...lobes, allow_cut_into_ligand_shell: true });
  check('and measuring it anyway is possible, and still flagged as cutting into the site',
        allowed.series.find((row) => row.removed === 11).refused === undefined
        && allowed.series.find((row) => row.removed === 11)
          .cuts_into_the_ligand_shell.includes('A67'));

  for (const [label, args, wanted] of [
    ['two parts that overlap', { file: '1ubq.pdb', segment: 'resi 50-76', base: 'resi 1-59' },
     /in both `segment` and `base`/],
    ['a segment of one residue', { file: '1ubq.pdb', segment: 'resi 76', base: 'resi 1-59' },
     /A lid that can be truncated is a stretch of chain, not a position/],
    ['a truncation that is not a whole number',
     { file: '1ubq.pdb', segment: 'resi 60-76', base: 'resi 1-59', truncate: [2.5] },
     /whole numbers from 0 -- and 2.5 is not one of those/],
    ['an end that is neither terminus',
     { file: '1ubq.pdb', segment: 'resi 60-76', base: 'resi 1-59', truncate_from: 'middle' },
     /`truncate_from` is "C" or "N"/],
  ]) {
    let fromPage = '';
    try { await tools.runTool(context, 'soften_interface', args); } catch (error) {
      fromPage = error.message;
    }
    const fromServer = throughPython({ '1ubq.pdb': ubq }, args).refused || '';
    check(`${label} is refused, in the same words, by both`,
          wanted.test(fromPage) && fromPage === fromServer,
          `${fromPage.slice(0, 50)} / ${fromServer.slice(0, 50)}`);
  }
}


/* ----------------------------------------------------------------- point mutation

   `mutate_residue`, the pair `predict_structure` sends with `mutate`, and `compare_mutant`: the
   page's bodies, asked the same questions as the Python tool (tools/mutation_driver.py) and held
   to the same numbers and the same words. No model runs. A "prediction" here is a fixture with
   noise added -- what the comparison has to read -- so the numbers say what the code does with
   such input, and nothing about what Boltz-1 does, because it has never been run on this.   */

section('point mutation: the page and the server answer the same questions the same way');
{
  const { execFileSync } = await import('node:child_process');
  const ubq = readFileSync(join(root, 'tools/fixtures/rcsb/1ubq.pdb'), 'utf8');
  const entryOf = (name) => TABLE.tools.find((t) => t.name === name);

  check('both tools are in the table, free, and have bodies on the page',
        ['mutate_residue', 'compare_mutant'].every((n) => entryOf(n) && entryOf(n).cost === 'none'
          && tools.TOOLS.has(n)));
  check('and predict_structure gained `mutate`, `baseline` and `baseline_job`, nothing else new',
        ['mutate', 'baseline', 'baseline_job'].every((k) => k in entryOf('predict_structure').parameters.properties)
        && !['mutant', 'mutation', 'mutations', 'wild_type', 'group']
          .some((k) => k in entryOf('predict_structure').parameters.properties));

  // ------------------------------------------------------------ the stand-ins
  const mulberry = (seed) => () => {
    seed = (seed + 0x6D2B79F5) | 0;
    let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
  const jitter = (text, seed, sigma = 0.25) => {
    const next = mulberry(seed);
    const gauss = () => Math.sqrt(-2 * Math.log(next() || 1e-12)) * Math.cos(2 * Math.PI * next());
    return text.split('\n').map((line) => {
      if (!/^(ATOM  |HETATM)/.test(line)) return line;
      const [dx, dy, dz] = [gauss() * sigma, gauss() * sigma, gauss() * sigma];
      const f = (value, d) => (parseFloat(value) + d).toFixed(3).padStart(8);
      return line.slice(0, 30) + f(line.slice(30, 38), dx) + f(line.slice(38, 46), dy)
        + f(line.slice(46, 54), dz) + line.slice(54);
    }).join('\n');
  };
  const commandOf = (seed, recycles = 3, steps = 200, samples = 2) =>
    `python -m boltz.main predict /w/inputs --model boltz1 --recycling_steps ${recycles} `
    + `--sampling_steps ${steps} --diffusion_samples ${samples} --step_scale 1.638 --seed ${seed} `
    + '--num_workers 0';
  const finished = (id, texts, source, o = {}) => {
    const status = o.status || 'done';
    const seed = o.seed ?? 11;
    return {
      state: {
        id, status, model: o.model || 'ec2', kind: o.kind || 'predict', mode: 'structure',
        source, progress: texts.length, stage: '', total: texts.length,
        command: status === 'done' && o.command !== false
          ? commandOf(seed, o.recycles ?? 3, o.steps ?? 200, texts.length) : '',
        error: o.error || '',
        designs: status === 'done' ? texts.map((_, i) => ({
          name: `boltz_${String(i + 1).padStart(2, '0')}`, atoms: 1,
          metrics: { seed, rank: i + 1, ...(o.placeholder ? { placeholder: true } : {}) } })) : [],
      },
      texts: status === 'done' ? texts : [],
    };
  };

  // The mutated structure comes out of the page's own tool, so that a bug in it shows here.
  const maker = await freshCampaign('make the mutant');
  await maker.writeFile('1ubq.pdb', ubq);
  const makerContext = contextFor(maker, fakeApi());
  const made = await tools.runTool(makerContext, 'mutate_residue',
                                   { file: '1ubq.pdb', changes: { 'A-45': 'TRP' } });
  const mutantText = await maker.readFile(made.file);
  const provenance = [{ chain: 'A', number: 45, insertion: '', id: 'A', index: 44,
    from: 'PHE', to: 'TRP' }];
  const makePair = (o = {}) => {
    const n = o.samples ?? 2;
    const wild = Array.from({ length: n }, (_, k) => jitter(ubq, 100 + k));
    const mut = Array.from({ length: n }, (_, k) => jitter(mutantText, 200 + k,
      o.mutantSigma ?? 0.25));
    return {
      wild: finished('2', wild, { file: o.file || '1ubq.pdb', group: 'g1' }, o.wild || {}),
      mutant: finished('1', mut, { file: '1ubq.pdb', mutations: provenance, group: 'g1' },
        o.mutant || {}),
    };
  };

  /** The page's api over finished jobs, recording what it is asked to send. */
  const mutantApi = (held = [], o = {}) => {
    const by = new Map(held.map((j) => [String(j.state.id), j]));
    const api = fakeApi();
    api.cancelled = [];
    let count = 0;
    api.predict = async (payload) => {
      count += 1;
      api.sent.push(['predict', payload]);
      if (o.failOn === count) throw new Error('the queue is closed');
      const mutate = payload.settings.mutate;
      return {
        id: String(100 + count), status: 'queued', total: payload.settings.samples,
        chains: [{ id: 'A', type: 'protein', length: 76, msa: false }],
        source: o.oldServer ? { file: payload.name }
          : { file: payload.name, group: payload.settings.group,
            ...(mutate ? { mutations: provenance } : {}) },
      };
    };
    api.job = async (id) => {
      api.sent.push(['job', id]);
      const found = by.get(String(id));
      if (!found) throw new Error(`no job ${id}`);
      return found.state;
    };
    api.designText = async (id, index) => by.get(String(id)).texts[index];
    api.cancel = async (id) => { api.cancelled.push(String(id)); return { id, status: 'cancelled' }; };
    return api;
  };
  const stateOf = (spent = 0, budget = 12) => ({ budget: { gpu_jobs: budget }, spent: { gpu_jobs: spent } });
  const withCampaign = async (api, files = { '1ubq.pdb': ubq }, state = null) => {
    const campaign = await freshCampaign('point mutation');
    for (const [name, text] of Object.entries(files)) await campaign.writeFile(name, text);
    if (state) {
      campaign.state.budget = { ...campaign.state.budget, ...state.budget };
      campaign.state.spent = { ...campaign.state.spent, ...state.spent };
    }
    return { campaign, context: contextFor(campaign, api) };
  };
  /** What the page says: a reply, a refusal, or the approval sentence it asks with. */
  const inPage = async (context, tool, args, approve = false) => {
    if (approve) context.approved.add(tools.approvalKey(tool, args));
    try { return { reply: await tools.runTool(context, tool, args) }; }
    catch (error) {
      if (error instanceof tools.NeedsApproval) return { asks: error.why };
      if (error instanceof tools.ToolError) return { refused: error.message };
      throw error;
    }
  };
  /** What the Python tool says to the same request. */
  // The driver answers in about 0.2 s. On 22 Dec one call sat for five minutes with its stdin pipe
  // open and empty (node inside execFileSync, python inside json.load): seen once here, twice by the
  // agent that wrote it, never again in 330 calls. Not root-caused. An unbounded wait would freeze
  // tools/push-adumbra.sh, so each call is bounded and tried once more, and a second stall fails
  // the check by name instead of hanging it.
  const inPython = (request) => {
    const input = JSON.stringify(request);
    for (let attempt = 1; ; attempt++) {
      try {
        return JSON.parse(execFileSync(
          'python3', [join(root, 'tools/mutation_driver.py')],
          { cwd: root, encoding: 'utf8', input, maxBuffer: 64 * 1024 * 1024,
            timeout: 30000, killSignal: 'SIGKILL' }));
      } catch (error) {
        if (error.code !== 'ETIMEDOUT') throw error;
        if (attempt === 2) throw new Error(`mutation_driver.py stalled twice for 30 s on ${request.tool}`);
      }
    }
  };
  const drift = [];
  const compare = (a, b, path) => {
    const left = a === undefined ? 'absent' : (a === null ? 'null' : typeof a);
    const right = b === undefined ? 'absent' : (b === null ? 'null' : typeof b);
    if (left !== right) { drift.push(`${path}: ${left} / ${right}`); return; }
    if (Array.isArray(a) !== Array.isArray(b)) { drift.push(`${path}: array / not`); return; }
    if (a && typeof a === 'object') {
      for (const key of new Set([...Object.keys(a), ...Object.keys(b)])) {
        compare(a[key], b[key], `${path}.${key}`);
      }
      return;
    }
    if (a !== b) drift.push(`${path}: ${JSON.stringify(a)} / ${JSON.stringify(b)}`);
  };
  const same = (page, server, label, skip = []) => {
    drift.length = 0;
    const strip = (o) => Object.fromEntries(Object.entries(o).filter(([k]) => !skip.includes(k)));
    compare(strip(page), strip(server), 'reply');
    check(label, drift.length === 0, drift.slice(0, 4).join(' | '));
  };

  // -------------------------------------------------------------- mutate_residue
  {
    const { campaign, context } = await withCampaign(fakeApi());
    const page = await inPage(context, 'mutate_residue',
                              { file: '1ubq.pdb', changes: { 'A-45': 'TRP' } });
    const server = inPython({ tool: 'mutate_residue', files: { '1ubq.pdb': ubq },
      args: { file: '1ubq.pdb', changes: { 'A-45': 'TRP' } } });
    check('a swap is written beside its source, named for what changed',
          page.reply && page.reply.file === '1ubq-F45W.pdb'
          && (await campaign.readFile('1ubq.pdb')) === ubq, page.refused || page.reply.file);
    const seqOf = (text) => new Map(text.split('\n')
      .filter((l) => l.startsWith('ATOM  ') && l.slice(12, 16) === ' CA ')
      .map((l) => [`${l[21]}${l.slice(22, 26).trim()}`, l.slice(17, 20)]));
    const [was, now] = [seqOf(ubq), seqOf(await campaign.readFile('1ubq-F45W.pdb'))];
    const changed = [...was.keys()].filter((k) => was.get(k) !== now.get(k));
    check('its sequence differs from the source at the changed residue only',
          changed.join() === 'A45' && now.get('A45') === 'TRP' && now.size === was.size,
          changed.join());
    same(page.reply, server.reply, 'TWO AGENTS, ONE CONTRACT: a swap comes back identical from both');
    check('and the server wrote the file of the same name', server.written.join() === '1ubq-F45W.pdb',
          server.written.join());

    const scanned = await inPage(context, 'mutate_residue', { file: '1ubq.pdb', scan: 'A-45' });
    const serverScan = inPython({ tool: 'mutate_residue', files: { '1ubq.pdb': ubq },
      args: { file: '1ubq.pdb', scan: 'A-45' } });
    check('a scan ranks 19 alternatives and writes no file',
          scanned.reply.alternatives.length === 19 && scanned.reply.written === null
          && serverScan.written.length === 0
          && (await campaign.listFiles()).map((f) => f.name).sort().join() === '1ubq-F45W.pdb,1ubq.pdb',
          String(scanned.reply.alternatives.length));
    same(scanned.reply, serverScan.reply, 'and the scan is identical from both');

    // An mmCIF file, as the RCSB writes one, is read by both and comes out as PDB.
    const cif = execFileSync('python3', ['-c',
      'import sys; sys.path.insert(0,"tools"); from cif_text import pdb_to_cif; '
      + 'print(pdb_to_cif(sys.stdin.read(), entry="1UBQ"), end="")'],
    { cwd: root, encoding: 'utf8', input: ubq });
    await campaign.writeFile('1ubq.cif', cif);
    const fromCif = await inPage(context, 'mutate_residue', { file: '1ubq.cif', changes: 'A:F45W' });
    const fromCifServer = inPython({ tool: 'mutate_residue', files: { '1ubq.cif': cif },
      args: { file: '1ubq.cif', changes: 'A:F45W' } });
    const cifNow = seqOf((await campaign.readFile(fromCif.reply?.file || 'missing')) || '');
    check('an mmCIF file in the workspace works on the page: it comes out as PDB, one residue changed',
          fromCif.reply && fromCif.reply.file === '1ubq-F45W.pdb'
          && [...was.keys()].filter((k) => was.get(k) !== cifNow.get(k)).join() === 'A45',
          fromCif.refused || fromCif.reply.file);
    same(fromCif.reply, fromCifServer.reply, 'and the same answer comes from the server');

    const none = await inPage(context, 'mutate_residue', { file: '1ubq.pdb', scan: 'A-10' });
    const noneServer = inPython({ tool: 'mutate_residue', files: { '1ubq.pdb': ubq },
      args: { file: '1ubq.pdb', scan: 'A-10' } });
    check('a position where nothing fits (a glycine at positive phi) says so, from both',
          none.reply.fits.length === 0 && /do not spend a prediction/.test(none.reply.verdict)
          && none.reply.verdict === noneServer.reply.verdict, none.reply.verdict.slice(0, 70));

    for (const [label, args] of [
      ['a residue that is not one of the twenty', { changes: { 'A-45': 'HIE' } }],
      ['the residue it already is', { changes: { 'A-45': 'PHE' } }],
      ['a wrong wild type', { changes: 'A:L45W' }],
      ['a chain that is not there', { changes: { 'Z-1': 'ALA' } }],
      ['a residue that is not there', { changes: { 'A-999': 'ALA' } }],
      ['a scan of a residue that is not there', { scan: 'A-999' }],
      ['a scan it cannot read', { scan: 'forty-five' }],
      ['changes and a scan together', { changes: { 'A-45': 'TRP' }, scan: 'A-45' }],
      ['nothing to do', {}],
      ['its own source name', { changes: { 'A-45': 'TRP' }, name: '1ubq.pdb' }],
    ]) {
      const ask = { file: '1ubq.pdb', ...args };
      const p = await inPage(context, 'mutate_residue', ask);
      const s = inPython({ tool: 'mutate_residue', files: { '1ubq.pdb': ubq }, args: ask });
      check(`mutate_residue refuses ${label}, in the same words`,
            typeof p.refused === 'string' && p.refused.length > 30 && p.refused === s.refused,
            `${(p.refused || '').slice(0, 60)} / ${(s.refused || '').slice(0, 60)}`);
    }
    const open = await inPage(context, 'mutate_residue', { file: '1ubq.pdb', changes: { 'A-45': 'PRO' } });
    const openServer = inPython({ tool: 'mutate_residue', files: { '1ubq.pdb': ubq },
      args: { file: '1ubq.pdb', changes: { 'A-45': 'PRO' } } });
    same(open.reply, openServer.reply, 'a proline (its ring may not close) comes back identical too');
  }

  // ------------------------------------------------------------ the pair, in the page
  {
    const api = mutantApi();
    const { campaign, context } = await withCampaign(api, { '1ubq.pdb': ubq }, stateOf());
    const args = { file: '1ubq.pdb', mutate: 'A:F45W' };
    const asked = await inPage(context, 'predict_structure', args);
    check('a pair stops for approval and nothing is sent before the person says yes',
          asked.asks && !api.sent.some(([w]) => w === 'predict'), asked.refused || '');
    check('the sentence says wild type and mutant, and two jobs',
          /wild type and mutant/.test(asked.asks) && /2 jobs/.test(asked.asks), asked.asks);
    const serverAsks = inPython({ tool: 'predict_structure', files: { '1ubq.pdb': ubq },
      state: stateOf(), args: { ...args, runner: 'ec2' } });
    check('the server asks about the same pair, in the same words about what it is',
          /wild type and mutant \(A:F45W\)/.test(serverAsks.asks)
          && /wild type and mutant \(A:F45W\)/.test(asked.asks)
          && /2 jobs of 2 structures each, with the same seed/.test(asked.asks)
          && /2 jobs of 2 structures each, with the same seed/.test(serverAsks.asks),
          serverAsks.asks);
    const ran = await inPage(context, 'predict_structure', args, true);
    const sent = api.sent.filter(([w]) => w === 'predict').map(([, p]) => p);
    check('two predictions are sent: the mutant first, then the wild type',
          sent.length === 2 && sent[0].settings.mutate && !sent[1].settings.mutate,
          `${sent.length} sent`);
    check('with one non-zero seed, one group, and the same samples',
          sent[0].settings.seed > 0 && sent[0].settings.seed === sent[1].settings.seed
          && sent[0].settings.group === sent[1].settings.group
          && /^mut-[0-9a-f]{8}$/.test(sent[0].settings.group)
          && sent[0].settings.samples === 2 && sent[1].settings.samples === 2,
          JSON.stringify([sent[0].settings.seed, sent[1].settings.seed, sent[0].settings.group]));
    check('the mutation is sent as the wanted residues, and the wild type carries none',
          JSON.stringify(sent[0].settings.mutate) === '{"A-45":"TRP"}', JSON.stringify(sent[0].settings.mutate));
    check('the reply carries both job ids, the seed and the group, and says how to read the pair',
          ran.reply.jobs.length === 2 && ran.reply.mutant.job === '101' && ran.reply.baseline.job === '102'
          && ran.reply.baseline.reused === false && ran.reply.seed === sent[0].settings.seed
          && /compare_mutant/.test(ran.reply.how_to_read) && /not evidence of no effect/.test(ran.reply.how_to_read),
          JSON.stringify(ran.reply.jobs));
    const serverRan = inPython({ tool: 'predict_structure', files: { '1ubq.pdb': ubq },
      state: stateOf(), approved: true, args: { ...args, runner: 'ec2' } });
    check('the server sends the same shape: two jobs, same seed and group, the mutant carrying it',
          serverRan.sent.length === 2 && serverRan.sent[0].seed === serverRan.sent[1].seed
          && serverRan.sent[0].seed > 0 && serverRan.sent[0].group === serverRan.sent[1].group
          && serverRan.sent[0].mutated.join() === 'TRP' && serverRan.sent[1].mutated.length === 0
          && serverRan.sent[0].samples === 2, JSON.stringify(serverRan.sent));
    same(Object.fromEntries(Object.keys(ran.reply).map((k) => [k, typeof ran.reply[k]])),
         Object.fromEntries(Object.keys(serverRan.reply).map((k) => [k, typeof serverRan.reply[k]])),
         'and the reply has the same fields, of the same kinds, from both',
         ['no_alignment', 'runner', 'chains', 'notes', 'thresholds']);
    check('a pair is two GPU jobs, one call is one',
          tools.gpuJobsIn('predict_structure', args) === 2
          && tools.gpuJobsIn('predict_structure', { file: 'x' }) === 1
          && tools.gpuJobsIn('predict_structure', { ...args, baseline_job: 5 }) === 1
          && tools.gpuJobsIn('predict_structure', { ...args, baseline: false }) === 1
          && tools.gpuJobsIn('fold_design', args) === 1);

    // an ordinary call is untouched
    const plainApi = mutantApi();
    const plain = await withCampaign(plainApi);
    await inPage(plain.context, 'predict_structure', { file: '1ubq.pdb' }, true);
    const [, plainPayload] = plainApi.sent.find(([w]) => w === 'predict');
    check('a call with no `mutate` sends one job, with no mutation and no group',
          plainApi.sent.filter(([w]) => w === 'predict').length === 1
          && !('mutate' in plainPayload.settings) && !('group' in plainPayload.settings),
          Object.keys(plainPayload.settings).join());

    // the budget, above the gate, in the server's words
    for (const spent of [10, 11, 12]) {
      const p = await withCampaign(mutantApi(), { '1ubq.pdb': ubq }, stateOf(spent));
      const page = await inPage(p.context, 'predict_structure', args);
      const server = inPython({ tool: 'predict_structure', files: { '1ubq.pdb': ubq },
        state: stateOf(spent), args: { ...args, runner: 'ec2' } });
      check(`with ${12 - spent} GPU job(s) left the page and the server answer alike`,
            spent === 10 ? Boolean(page.asks && server.asks)
              : typeof page.refused === 'string' && page.refused === server.refused
                && /takes 2/.test(page.refused),
            (page.refused || page.asks || '').slice(0, 90));
    }

    // refused above the gate, with the server's words
    for (const [label, bad] of [
      ['a substitution that is not one', { mutate: 'A:F45HIE' }],
      ['a wrong wild type', { mutate: 'A:L45W' }],
      ['a job instead of a file', { file: undefined, job: 1, mutate: 'A:F45W' }],
      ['`baseline_job` with nothing to mutate', { mutate: undefined, baseline_job: 2 }],
      ['`baseline: false` with no seed', { baseline: false }],
    ]) {
      const ask = Object.fromEntries(Object.entries({ ...args, ...bad }).filter(([, v]) => v !== undefined));
      const p = await withCampaign(mutantApi(), { '1ubq.pdb': ubq }, stateOf());
      const page = await inPage(p.context, 'predict_structure', ask);
      const server = inPython({ tool: 'predict_structure', files: { '1ubq.pdb': ubq },
        state: stateOf(), args: { ...ask, runner: 'ec2' } });
      check(`${label} is refused before anyone is asked, in the same words`,
            typeof page.refused === 'string' && page.refused === server.refused,
            `${(page.refused || page.asks || '').slice(0, 50)} / ${(server.refused || server.asks || '').slice(0, 50)}`);
    }

    // a server that has not heard of mutations
    const old = mutantApi([], { oldServer: true });
    const oldRun = await withCampaign(old, { '1ubq.pdb': ubq }, stateOf());
    const oldSaid = await inPage(oldRun.context, 'predict_structure', args, true);
    check('a server that ignores `mutate` is caught: refused, cancelled, and no wild type sent',
          /carries no mutations in `source`/.test(oldSaid.refused || '')
          && old.cancelled.join() === '101'
          && old.sent.filter(([w]) => w === 'predict').length === 1, oldSaid.refused || 'it ran');

    // the wild type that could not be sent
    const failing = mutantApi([], { failOn: 2 });
    const failRun = await withCampaign(failing, { '1ubq.pdb': ubq }, stateOf());
    const failSaid = await inPage(failRun.context, 'predict_structure', args, true);
    const failServer = inPython({ tool: 'predict_structure', files: { '1ubq.pdb': ubq },
      state: stateOf(), approved: true, fail_on: 2, args: { ...args, runner: 'ec2' } });
    check('when the wild type cannot be sent the queued mutant is cancelled, and the words match',
          failing.cancelled.join() === '101' && failServer.cancelled.join() === '101'
          && failSaid.refused === failServer.refused && /was not sent/.test(failSaid.refused || ''),
          `${failSaid.refused} / ${failServer.refused}`);
  }

  // ----------------------------------------------------------------- baseline_job
  {
    const { wild, mutant } = makePair();
    const wildNamed = (o) => makePair(o).wild;
    const reuse = { file: '1ubq.pdb', mutate: 'A:L50A', baseline_job: 2 };
    const api = mutantApi([wild, mutant]);
    const { context } = await withCampaign(api, { '1ubq.pdb': ubq }, stateOf());
    const ran = await inPage(context, 'predict_structure', reuse, true);
    const sent = api.sent.filter(([w]) => w === 'predict').map(([, p]) => p);
    check('`baseline_job` sends one job: the mutant, with the wild type\'s seed, samples and group',
          sent.length === 1 && sent[0].settings.seed === 11 && sent[0].settings.samples === 2
          && sent[0].settings.group === 'g1' && sent[0].settings.mutate['A-50'] === 'ALA',
          JSON.stringify(sent.map((p) => p.settings)));
    check('and the reply says the wild type was reused and gives both ids',
          ran.reply.baseline.reused === true && ran.reply.baseline.job === '2'
          && ran.reply.jobs.join() === '2,101', JSON.stringify(ran.reply.baseline));
    const serverRan = inPython({ tool: 'predict_structure', files: { '1ubq.pdb': ubq },
      jobs: [wild, mutant], state: stateOf(), approved: true, args: { ...reuse, runner: 'ec2' } });
    check('the server reuses it the same way: one job, seed 11, group g1',
          serverRan.sent.length === 1 && serverRan.sent[0].seed === 11
          && serverRan.sent[0].group === 'g1' && serverRan.reply.baseline.reused === true,
          JSON.stringify(serverRan.sent));

    const cases = [
      ['other samples', [wild, mutant], { samples: 3 }],
      ['another seed', [wild, mutant], { seed: 99 }],
      ['other recycles', [wild, mutant], { recycles: 5 }],
      ['a baseline that is itself a mutant', [wild, mutant], { baseline_job: 1 }],
      ['a baseline still running',
        [finished('2', [], { file: '1ubq.pdb' }, { status: 'running' }), mutant], {}],
      ['a baseline made from another file', [wildNamed({ file: 'other.pdb' }), mutant], {}],
      ['a baseline whose settings were not recorded',
        [wildNamed({ wild: { command: false } }), mutant], {}],
    ];
    for (const [label, held, extra] of cases) {
      const ask = { ...reuse, ...extra };
      const p = await withCampaign(mutantApi(held), { '1ubq.pdb': ubq }, stateOf());
      const page = await inPage(p.context, 'predict_structure', ask);
      const server = inPython({ tool: 'predict_structure', files: { '1ubq.pdb': ubq },
        jobs: held, state: stateOf(), args: { ...ask, runner: 'ec2' } });
      check(`\`baseline_job\` is refused for ${label}, by name, in the server's words`,
            typeof page.refused === 'string' && page.refused.length > 40
            && page.refused === server.refused,
            `${(page.refused || page.asks || '').slice(0, 70)} / ${(server.refused || '').slice(0, 50)}`);
    }
  }

  // --------------------------------------------------------------- compare_mutant
  {
    const { wild, mutant } = makePair({ mutantSigma: 1.5 });
    const { context } = await withCampaign(mutantApi([wild, mutant]));
    const args = { baseline: 2, mutant: 1 };
    const page = await inPage(context, 'compare_mutant', args);
    const server = inPython({ tool: 'compare_mutant', jobs: [wild, mutant], args });
    check('the page reads the mutated residue from the mutant job and uses every sample',
          page.reply && page.reply.mutated[0].label === 'A45'
          && page.reply.samples.baseline === 2 && page.reply.samples.mutant === 2
          && page.reply.noise !== null, page.refused || '');
    same(page.reply, server.reply,
         'TWO AGENTS, ONE CONTRACT: the same jobs come back with the same numbers from both');
    check('the limits come with the answer, and the verdict carries them',
          page.reply.limits.length > 60 && page.reply.verdict.includes(page.reply.limits)
          && /NOT evidence of no effect/.test(page.reply.how_to_read));
    check('the moved residues are capped, and the rest are counted',
          page.reply.moved.distal.length === 8 && page.reply.moved.distal_total > 8
          && page.reply.moved.shown_each === 8, String(page.reply.moved.distal_total));
    check('and it is a summary, not a per-residue table',
          !('residues' in page.reply) && !('values' in page.reply)
          && JSON.stringify(page.reply).length < 9000, String(JSON.stringify(page.reply).length));

    const one = makePair({ samples: 1 });
    const single = await inPage((await withCampaign(mutantApi([one.wild, one.mutant]))).context,
                                'compare_mutant', args);
    const singleServer = inPython({ tool: 'compare_mutant', jobs: [one.wild, one.mutant], args });
    check('one wild-type sample has no noise floor, and the answer says so',
          single.reply.noise === null && /sampling/i.test(single.reply.verdict), single.reply.verdict.slice(0, 80));
    same(single.reply, singleServer.reply, 'and so it does from the server');

    const bare = makePair({ wild: { command: false }, mutant: { command: false } });
    const unlogged = await inPage((await withCampaign(mutantApi([bare.wild, bare.mutant]))).context,
                                  'compare_mutant', args);
    const unloggedServer = inPython({ tool: 'compare_mutant', jobs: [bare.wild, bare.mutant], args });
    check('settings a job does not record are listed as not compared, and the same from both',
          unlogged.reply.unchecked.slice().sort().join() === 'potentials,recycles,steps'
          && /not compared/.test(unlogged.reply.unchecked_note) && page.reply.unchecked.length === 0,
          unlogged.reply.unchecked.join());
    same(unlogged.reply, unloggedServer.reply, 'and the whole answer is identical');

    const base = makePair();
    const refusals = [
      ['a baseline still running', [finished('2', [], { file: '1ubq.pdb' }, { status: 'running' }), base.mutant], args],
      ['a mutant that failed', [base.wild, finished('1', [], base.mutant.state.source,
        { status: 'failed', error: 'out of memory' })], args],
      ['a mutant that was cancelled', [base.wild, finished('1', [], base.mutant.state.source,
        { status: 'cancelled' })], args],
      ['a mutant with no mutations in its source',
        [base.wild, finished('1', base.wild.texts, { file: '1ubq.pdb', group: 'g1' })], args],
      ['a baseline that carries mutations',
        [finished('2', base.wild.texts, base.mutant.state.source), base.mutant], args],
      ['different seeds', [base.wild, finished('1', base.mutant.texts, base.mutant.state.source, { seed: 12 })], args],
      ['different recycles', [base.wild, finished('1', base.mutant.texts, base.mutant.state.source, { recycles: 5 })], args],
      ['different numbers of samples', [base.wild, finished('1', base.mutant.texts.slice(0, 1), base.mutant.state.source)], args],
      ['different files', [base.wild, finished('1', base.mutant.texts, { ...base.mutant.state.source, file: 'other.pdb' })], args],
      ['different models', [base.wild, finished('1', base.mutant.texts, base.mutant.state.source, { model: 'mock' })], args],
      ['a job that is not a prediction', [base.wild, finished('1', base.mutant.texts, base.mutant.state.source, { kind: 'design' })], args],
      ['placeholder structures', [base.wild, finished('1', base.mutant.texts, base.mutant.state.source, { placeholder: true })], args],
      ['a job compared with itself', [base.wild, base.mutant], { baseline: 2, mutant: 2 }],
      ['a missing job', [base.wild, base.mutant], { baseline: 2 }],
      ['a site the structures do not have',
        [base.wild, finished('1', base.mutant.texts, { ...base.mutant.state.source,
          mutations: [{ chain: 'A', number: 999, insertion: '', from: 'PHE', to: 'TRP' }] })], args],
    ];
    for (const [label, held, ask] of refusals) {
      const p = await inPage((await withCampaign(mutantApi(held))).context, 'compare_mutant', ask);
      const s = inPython({ tool: 'compare_mutant', jobs: held, args: ask });
      check(`compare_mutant refuses ${label}, in the same words`,
            typeof p.refused === 'string' && p.refused.length > 30 && p.refused === s.refused,
            `${(p.refused || 'it ran').slice(0, 70)} / ${(s.refused || 'it ran').slice(0, 50)}`);
    }
  }

  // ------------------------------------------- counted as two, through the page's loop
  {
    const api = mutantApi();
    const campaign = await freshCampaign('predict a point mutation', { autoApprove: true });
    await campaign.writeFile('1ubq.pdb', ubq);
    const model = fakeModel([
      { calls: [{ call_id: 'p1', name: 'predict_structure',
        arguments: JSON.stringify({ file: '1ubq.pdb', mutate: 'A:F45W' }) }] },
      { text: 'both queued' },
    ]);
    await new loop.Agent(campaign, contextFor(campaign, api), model, INSTRUCTIONS).run();
    check('through the loop, a pair spends two GPU jobs of the budget',
          api.sent.filter(([w]) => w === 'predict').length === 2
          && campaign.state.spent.gpu_jobs === 2,
          `spent ${campaign.state.spent.gpu_jobs}`);
  }

  // The sentences that two files must say alike.
  const py = readFileSync(join(root, 'proteincad/agent_tools.py'), 'utf8');
  const js = readFileSync(join(root, 'web/src/agent/tools.js'), 'utf8');
  const lifted = (text, start, quote) => {
    const block = text.slice(text.indexOf(start));
    const end = quote === '"' ? block.indexOf('")\n') + 1 : block.indexOf(';\n');
    return [...block.slice(0, end).matchAll(quote === '"' ? /"((?:[^"\\]|\\.)*)"/g : /'((?:[^'\\]|\\.)*)'|"((?:[^"\\]|\\.)*)"/g)]
      .map((m) => (m[1] ?? m[2]).replace(/\\'/g, "'")).join('').replace(/\s+/g, ' ').trim();
  };
  for (const name of ['MUTATE_READING', 'MUTATE_NO_FIT', 'COMPARE_READING', 'MUTATE_NEEDS_FILE',
    'MUTATE_STRAY', 'MUTATION_NOT_APPLIED', 'COMPARE_NO_MUTATIONS']) {
    const fromPython = lifted(py, `${name} = (`, '"');
    check(`${name} is one sentence in the agent and the browser`,
          fromPython.length > 60 && fromPython === lifted(js, `const ${name} =`, "'"),
          fromPython.slice(0, 70));
  }
}

/* --------------------------------------------- known conformational shifts

   `other_states` -> `conformational_shift` -> `shift_frame` -> a tool that
   takes a structure, in the browser agent, on the pair the curated table
   offers. The acceptance test is the CHAIN: each of the three worked alone
   before the hand-off between them did.

   The geometry asserted here is only what `tools/check_known_shifts.mjs`
   already establishes for this pair (214 residues, three domains, a lid at
   54.53 degrees, and the 7 A of hinge that 22.3 A of crystal packing would
   otherwise be reported as). The path quality numbers are printed and not
   asserted: they belong to `transition.js`, which is being fixed, and a test
   that pins them would be a test of the defect.

   `data/cache` is not in the repository, so without the two structures the half
   of this that needs no coordinates still runs and the rest says what to
   download -- the arrangement check_known_shifts.mjs has.                    */

section('the other deposited state, and what moved');
{
  const campaign = await freshCampaign();
  const context = contextFor(campaign, fakeApi());
  await campaign.writeFile('1ubq.pdb', readFileSync(join(root, 'tools/fixtures/1ubq.pdb'), 'utf8'));

  const refusalFor = async (tool, args) => {
    try {
      await tools.runTool(context, tool, args);
      return '(it ran)';
    } catch (error) {
      return error instanceof tools.ToolError ? error.message : `(${error.name}: ${error.message})`;
    }
  };

  // The sentences the two agents must say alike, lifted out of the PYTHON file
  // and then required of the page. Comparing the two constants would only prove
  // they match each other; requiring the page's refusals to be the server's
  // text proves the thing that matters, which is that one request is refused in
  // one set of words whichever agent got it.
  const pyShift = readFileSync(join(root, 'proteincad/agent_tools.py'), 'utf8');
  const jsShift = readFileSync(join(root, 'web/src/agent/tools.js'), 'utf8');
  const lifted = (text, start, quote) => {
    const block = text.slice(text.indexOf(start));
    const end = quote === '"' ? block.indexOf('")\n') + 1 : block.indexOf(';\n');
    return [...block.slice(0, end).matchAll(quote === '"' ? /"((?:[^"\\]|\\.)*)"/g : /'((?:[^'\\]|\\.)*)'|"((?:[^"\\]|\\.)*)"/g)]
      .map((m) => (m[1] ?? m[2]).replace(/\\'/g, "'")).join('').replace(/\s+/g, ' ').trim();
  };
  const SHIFT_NEEDS_TWO_STATES = lifted(pyShift, 'SHIFT_NEEDS_TWO_STATES = (', '"');
  const SHIFT_STATE_UNKNOWN = lifted(pyShift, 'SHIFT_STATE_UNKNOWN = (', '"');
  const SHIFT_FRACTION_RANGE = lifted(pyShift, 'SHIFT_FRACTION_RANGE = (', '"');
  const OTHER_STATES_NEEDS_SUBJECT = lifted(pyShift, 'OTHER_STATES_NEEDS_SUBJECT = (', '"');

  // ------------------------------------------- the search, in two languages
  // `searchPartners` here and `_search_partners` in agent_tools.py are the ONE
  // piece of this feature written twice -- the page has `fetch` and the server
  // has urllib -- so they are the one piece that can drift. Both are fed the
  // same recorded RCSB answer (tools/check_agent.py holds the same payload) and
  // both have to make the same rows of it: one per ENTRY, best entity kept,
  // ranked by identity, with the entry you asked about labelled rather than
  // hidden, because "there is no other state" is an answer you cannot give if
  // the search quietly drops things.
  const RCSB_SEQUENCE_REPLY = {
    result_set: [
      { identifier: '1ANK_1', services: [{ nodes: [{ match_context: [
        { sequence_identity: 1.0, evalue: 0.0, alignment_length: 214, mismatches: 0, gaps_opened: 0 }] }] }] },
      { identifier: '4AKE_1', services: [{ nodes: [{ match_context: [
        { sequence_identity: 1.0, evalue: 0.0, alignment_length: 214, mismatches: 0, gaps_opened: 0 }] }] }] },
      // A second entity of an entry already seen: one row, both entity ids.
      { identifier: '1ANK_2', services: [{ nodes: [{ match_context: [
        { sequence_identity: 0.5, evalue: 0.001, alignment_length: 100, mismatches: 50 }] }] }] },
      { identifier: '1AKE_1', services: [{ nodes: [{ match_context: [
        { sequence_identity: 0.99, evalue: 0.0, alignment_length: 214, mismatches: 2 }] }] }] },
      // No match_context at all: not a hit, and not a crash either.
      { identifier: 'NOPE_1', services: [{ nodes: [{ match_context: [] }] }] },
    ],
  };
  const RCSB_ENTRIES = {
    '4AKE': { struct: { title: 'ADENYLATE KINASE' }, exptl: [{ method: 'X-RAY DIFFRACTION' }],
      rcsb_entry_info: { resolution_combined: [2.2], nonpolymer_bound_components: [],
        deposited_polymer_entity_instance_count: 2 },
      rcsb_accession_info: { initial_release_date: '1996-11-08T00:00:00Z' } },
    '1ANK': { struct: { title: 'THE CLOSED CONFORMATION' }, exptl: [{ method: 'X-RAY DIFFRACTION' }],
      rcsb_entry_info: { resolution_combined: [1.85], nonpolymer_bound_components: ['AMP', 'ANP'],
        deposited_polymer_entity_instance_count: 2 },
      rcsb_accession_info: { initial_release_date: '1996-05-08T00:00:00Z' } },
  };
  const { searchPartners, PartnerSearchError } = await import('../web/src/io/partners.js');
  const recorded = async (url, options = {}) => {
    const body = (options.method === 'POST')
      ? RCSB_SEQUENCE_REPLY
      : RCSB_ENTRIES[url.replace(/\/$/, '').split('/').pop().toUpperCase()];
    if (body === undefined) return { ok: false, status: 404, async text() { return ''; } };
    return { ok: true, status: 200, async text() { return JSON.stringify(body); } };
  };
  const hits = await searchPartners('A'.repeat(214), { of: '4AKE', fetch: recorded });
  check('the sequence search gives one row an entry, ranked by identity',
        hits.map((h) => h.pdb_id).join(', ') === '1ANK, 4AKE, 1AKE',
        hits.map((h) => `${h.pdb_id} ${h.identity}`).join(', '));
  check('and keeps both matching entities of one entry on its one row',
        JSON.stringify(hits[0].entity_ids) === '["1","2"]' && hits[0].identity === 1,
        JSON.stringify(hits[0].entity_ids));
  check('and labels the entry the sequence came from rather than dropping it',
        hits[1].is_query === true && /not another state/.test(hits[1].note)
        && hits[0].is_query === false, hits[1].note);
  check('and an entry whose document the RCSB would not serve keeps its row',
        hits[2].title === null && /would not serve/.test(hits[2].note),
        `${hits[2].pdb_id}: ${hits[2].note}`);
  check('and the rows it did serve carry the title, ligands and resolution',
        hits[0].title === 'THE CLOSED CONFORMATION'
        && JSON.stringify(hits[0].ligands) === '["AMP","ANP"]'
        && hits[0].resolution === 1.85 && hits[0].released === '1996-05-08',
        `${hits[0].title}, ${hits[0].ligands}, ${hits[0].resolution} A`);
  let tooShort = null;
  try {
    await searchPartners('ACDEF', { fetch: recorded });
  } catch (error) { tooShort = error; }
  check('a sequence too short to search is refused before anything is sent',
        tooShort instanceof PartnerSearchError && /too short/.test(tooShort.message),
        tooShort && tooShort.message);

  // And the whole answer composed out of it: the curated row and the search
  // together, which is what both agents hand the model.
  const both = core.ACTIONS.other_states({
    id: '4AKE', known: JSON.parse(readFileSync(join(root, 'web/data/known-states.json'), 'utf8')),
    searched: hits, search: 'done',
  });
  check('the curated row and the search are one answer, the table first',
        both.answer.indexOf('curated table') < both.answer.indexOf('other entries')
        && both.offered.includes('1AKE') && both.offered.includes('1ANK'),
        both.answer.slice(-120));
  check('and a same-sequence row is labelled as not yet known to be another state',
        both.same_sequence.filter((row) => !row.is_query)
          .every((row) => row.state === 'same sequence, state unknown until paired'),
        JSON.stringify(both.same_sequence.map((row) => row.state).slice(0, 2)));

  // --------------------------------------------------------- other_states
  const found = await tools.runTool(context, 'other_states',
                                    { pdb_id: '4AKE', search: false });
  check('other_states finds the other deposited states of 4AKE in the curated table',
        JSON.stringify(found.offered.slice(0, 2)) === '["1AKE","1ANK"]',
        JSON.stringify(found.offered));
  check('and says which state this is, which chain to compare, and what moves',
        found.curated[0].this_state.label === 'open'
        && found.curated[0].this_state.chain === 'A'
        && /lids/.test(found.curated[0].mechanism),
        `${found.curated[0].protein}: ${found.curated[0].this_state.label} -> `
        + `${found.curated[0].partners.map((p) => `${p.pdb_id} ${p.label}`).join(', ')}`);
  check('and carries the published number with the source it was read in',
        /7 A/.test(found.curated[0].published.value)
        && /Beckstein/.test(found.curated[0].published.source),
        found.curated[0].published.value);

  const none = await tools.runTool(context, 'other_states',
                                   { pdb_id: '1UBQ', search: false });
  check('a protein with no curated partner is told so in a sentence, not left empty',
        none.offered.length === 0 && /not one of the 20 proteins/.test(none.answer)
        && /Nothing to compare/.test(none.next), none.answer.slice(0, 72));
  check('and not being in the table is not reported as a fact about the protein',
        /not a statement about the protein/.test(none.answer));
  check('other_states refuses with neither an id nor a file, in the agent\u2019s words',
        await refusalFor('other_states', {}) === OTHER_STATES_NEEDS_SUBJECT);

  // ------------------------------------------------------------- refusals
  check('conformational_shift refuses one state without the other',
        await refusalFor('conformational_shift', { from: '1ubq.pdb' })
          === SHIFT_NEEDS_TWO_STATES);
  const stray = await refusalFor('conformational_shift',
                                 { from: '1ubq.pdb', to: 'not_a_structure' });
  check('and refuses a state that is neither a file here nor a PDB id, naming it',
        /'not_a_structure'/.test(stray) && stray.endsWith(SHIFT_STATE_UNKNOWN), stray.slice(0, 60));
  for (const bad of [1.5, -0.2, 'halfway']) {
    check(`shift_frame refuses fraction ${JSON.stringify(bad)}`,
          await refusalFor('shift_frame',
                           { from: '1ubq.pdb', to: '1ubq.pdb', fraction: bad })
            === SHIFT_FRACTION_RANGE);
  }

  const one = await tools.runTool(context, 'conformational_shift',
                                  { from: '1ubq.pdb', to: '1ubq.pdb' });
  check('two copies of one state come back as one rigid part, said plainly',
        one.motions.length === 0 && /rigid-body placement or by nothing/.test(one.verdict),
        `${one.domains.length} domain(s), ${one.motions.length} motion(s)`);

  // ---------------------------------------------- the round trip, one pair
  const cached = (id) => join(root, 'data/cache', `${id.toLowerCase()}.cif`);
  if (!existsSync(cached('4AKE')) || !existsSync(cached('1ANK'))) {
    console.log('       4ake.cif/1ank.cif are not in data/cache, so the round trip is not run.');
    console.log('       for id in 4AKE 1ANK; do curl -o data/cache/${id:l}.cif '
      + 'https://files.rcsb.org/download/$id.cif; done');
  } else {
    for (const id of ['4AKE', '1ANK']) {
      await campaign.writeFile(`${id.toLowerCase()}.cif`, readFileSync(cached(id), 'utf8'));
    }

    // Step two, on exactly what step one offered: the partner's id and the
    // chain its row named.
    const partner = found.curated[0].partners[1];
    const shift = await tools.runTool(context, 'conformational_shift', {
      from: '4ake.cif',
      to: partner.pdb_id.toLowerCase(),
      chains: { from: found.curated[0].this_state.chain, to: partner.chain },
    });
    check('the pair other_states offered pairs by sequence, at full identity',
          shift.paired.residues === 214 && shift.paired.by === 'sequence'
          && shift.paired.identity === 1,
          `${shift.paired.residues} residues at ${shift.paired.identity} identity, by `
          + `${shift.paired.by}`);
    check('three rigid parts are FOUND, and the largest is held without being named',
          shift.domains.length === 3 && shift.held_still.found_rather_than_named === true
          && shift.held_still.residues === 130,
          `${shift.domains.map((d) => d.size).join(', ')}; held `
          + `${shift.held_still.residues} (${shift.held_still.what})`);
    check('and the two lids come back at the angles check_known_shifts.mjs reports',
          JSON.stringify(shift.motions.map((m) => m.rotation).sort((a, b) => a - b))
            === '[49.68,54.53]',
          shift.motions.map((m) => `${m.domain_name} ${m.rotation} deg, screw ${m.screw} A, `
            + `closure ${m.closure} A`).join('; '));
    check('the hinge residues are named rather than left to be inferred',
          /^A117/.test(shift.hinges[0].label),
          shift.hinges.map((h) => h.label).join('; '));
    check('both paths are costed, so neither is merely claimed to be better',
          typeof shift.path.screw.worst_ca === 'number'
          && typeof shift.path.linear.worst_ca === 'number',
          `screw ${shift.path.screw.worst_ca} A off a 3.8 A bond against the straight line's `
          + `${shift.path.linear.worst_ca}; peptide ${shift.path.screw.worst_peptide} against `
          + `${shift.path.linear.worst_peptide}`);
    check('and the verdict refuses to read the angle as a mechanism',
          /not a stroke, a step or a rate/.test(shift.verdict)
          && /NOT a trajectory/.test(shift.not_a_trajectory),
          shift.verdict.slice(-72));

    // A chain that is not in the file used to fall through to the number path:
    // 428 residues of both copies paired, the reason left in a warning, and an
    // answer that looked like an answer. Naming a chain is asking by name.
    const strayChain = await refusalFor('conformational_shift',
      { from: '4ake.cif', to: '1ank.cif', chains: { from: 'Z', to: 'A' } });
    check('a chain that is not in the file is refused, not quietly paired by number',
          /has no chain Z to align/.test(strayChain)
          && /refused rather than paired some other way/.test(strayChain),
          strayChain.slice(0, 96));

    // Without naming the chains, the crystallographic copies are collapsed and
    // the answer is the same: both copies of both dimers superposed report
    // 22.3 A of crystal packing as though it were the 7 A hinge.
    const same = await tools.runTool(context, 'conformational_shift',
                                     { from: '4ake.cif', to: '1ank.cif' });
    check('with no chains named the copies are set aside, and the answer does not change',
          JSON.stringify(same.paired.copies_set_aside) === '["B->B"]'
          && same.paired.residues === shift.paired.residues
          && same.rmsd_over_all === shift.rmsd_over_all,
          `${same.paired.copies_set_aside.join(', ')} set aside; rmsd over everything paired `
          + `${same.rmsd_over_all} A, where both copies would read 22.3`);
    check('and the copy that rode along is named as what inflates the clash count',
          same.warnings.some((w) => /upper bound/.test(w))
          && !shift.warnings.some((w) => /upper bound/.test(w)),
          `${same.warnings.length} warnings when no chain is named, ${shift.warnings.length} `
          + 'when one is');

    // Step three: one frame, as a file in the workspace.
    const frame = await tools.runTool(context, 'shift_frame',
                                      { from: '4ake.cif', to: '1ank.cif', fraction: 0.5 });
    check('shift_frame writes the midpoint as a file named after the two endpoints',
          frame.file === 'shift-4ake-1ank-050.pdb'
          && (await campaign.readFile(frame.file)) !== null, String(frame.file));
    const written = await campaign.readFile(frame.file);
    check('the file is a structure with the caveat written into it as a REMARK',
          written.split('\nATOM  ').length > 3000 && /REMARK 400/.test(written)
          && /NOT a trajectory/.test(written) && /fraction 0\.5/.test(written),
          `${written.split('\nATOM  ').length - 1} atom records, `
          + `${written.split('REMARK 400').length - 1} REMARK lines`);
    check('and says which chains are in it and how much of it merely rode along',
          JSON.stringify(frame.chains_in_file) === '["A","B"]'
          && frame.rode_along_rigidly > 200,
          `chains ${frame.chains_in_file.join(', ')}; ${frame.rode_along_rigidly} residues `
          + `carried, ${frame.blended_linker_residues} blended, `
          + `${frame.interpolated_atom_by_atom} A interpolated atom by atom`);
    check('and the reply says that measuring it measures the construction',
          /not about the protein/.test(frame.how_to_read)
          && /not an energy barrier/.test(frame.how_to_read));
    const ends = await tools.runTool(context, 'shift_frame',
                                     { from: '4ake.cif', to: '1ank.cif', fraction: 0 });
    check('fraction 0 is the deposited geometry, so its strain is the crystal\u2019s own',
          ends.quality_at_this_frame.worst_ca < frame.quality_at_this_frame.worst_ca / 4,
          `${ends.quality_at_this_frame.worst_ca} A off 3.8 at fraction 0 against `
          + `${frame.quality_at_this_frame.worst_ca} at the midpoint`);

    // Step four: the frame goes into tools that were already here, by name.
    // This is the whole point of writing a file rather than returning a picture.
    const measured = await tools.runTool(context, 'measure_structure', { file: frame.file });
    check('the frame goes straight into measure_structure, which is the chain working',
          measured.atoms === frame.atoms && measured.chains.length >= 2,
          `${measured.atoms} atoms, ${measured.chains.length} chains, radius of gyration `
          + `${measured.geometry.radius_of_gyration} A`);
    const strained = await tools.runTool(context, 'stereochemistry', { file: frame.file });
    check('and into stereochemistry, the other tool its own reply names',
          strained.overlaps !== undefined,
          `${strained.overlaps.count} van der Waals overlaps, worst `
          + `${(strained.overlaps.worst || [{}])[0].overlap} A at `
          + `${((strained.overlaps.worst || [{}])[0].atoms || []).join(' / ')}`);
  }

  // And the constants themselves, so a page that stopped using one of them
  // cannot pass by refusing with a sentence of its own that happens to match.
  for (const label of ['SHIFT_NEEDS_TWO_STATES', 'SHIFT_STATE_UNKNOWN', 'SHIFT_FRACTION_RANGE',
    'OTHER_STATES_NEEDS_SUBJECT']) {
    const fromPython = lifted(pyShift, `${label} = (`, '"');
    check(`${label} is one sentence in the agent and the browser`,
          fromPython.length > 80 && fromPython === lifted(jsShift, `const ${label} =`, "'"),
          fromPython.slice(0, 68));
  }
}

console.log(`\n${passed} passed, ${failed} failed`);
process.exit(failed ? 1 : 0);
