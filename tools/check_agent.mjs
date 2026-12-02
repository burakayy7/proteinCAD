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

import { readFileSync } from 'node:fs';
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
        usage: { input: 10, output: 5, total: 15, cached: 0, reasoning: 0 },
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
        JSON.stringify(props.sequencer.enum) === '["auto","proteinmpnn","ligandmpnn"]'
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
  check('the brief describes the weight and says what all-positive weights are',
        /weight/.test(brief) && /COMPATIBILITY/.test(brief)
        && /DISFAVOUR|disfavour/.test(brief));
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
        /Brese & O'Keeffe \(1991\)/.test(entry.description)
        && /CheckMyMetal/.test(entry.description));
  check('and says plainly that only calcium has a band here',
        /WITHOUT a band/.test(entry.description)
        && /not a fixed fraction of the formal\s+charge/.test(entry.description));
  const guide = readFileSync(join(root, 'web/agent-instructions.md'), 'utf8');
  check('the brief points at metal_site where it quotes CheckMyMetal',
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
        /Name the coordinating ATOMS/.test(entry.description || '')
        && /0\.38 A/.test(entry.description || ''), '');
  check('the brief tells the agent the ion has to be in the file first',
        /place_ion/.test(INSTRUCTIONS)
        && /place_ion[\s\S]{0,900}metal_site/.test(INSTRUCTIONS));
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

console.log(`\n${passed} passed, ${failed} failed`);
process.exit(failed ? 1 : 0);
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

