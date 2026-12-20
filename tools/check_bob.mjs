// Bob, drawn in node:
//
//   node tools/check_bob.mjs
//
// The question this answers is the one that made it exist: when a campaign
// runs out of turns, is there something to press where the person is looking,
// or do they have to leave the conversation, open the Agent tab and scroll?
//
// `fake_dom.mjs` is just enough DOM to build him and press the button. The
// modules are imported after it is installed, because `el()` reaches for
// `document` the first time it is called.
import { install } from './fake_dom.mjs';

const root = install();
const { budgetStop, historySection } = await import('../web/src/ui/agent.js');
const { createBob } = await import('../web/src/ui/bob.js');

let bad = 0;
const check = (why, ok, got = '') => {
  console.log(`${ok ? '  ok  ' : ' FAIL '} ${why}${ok ? '' : `  -- got ${JSON.stringify(got)}`}`);
  if (!ok) bad += 1;
};

/* ---------------------------------------------------- the check on its own */

const outOfTurns = {
  id: 'abc123', status: 'blocked', goal: 'design a rotor',
  spent: { turns: 40, tool_calls: 12, gpu_jobs: 1 },
  budget: { turns: 40, tool_calls: 240, gpu_jobs: 4 },
  // The sentence both agents clear the moment anybody speaks to the campaign.
  error: 'this campaign has used its 40 model turns. Raise the budget to let it carry on.',
};

let found = budgetStop(outOfTurns);
check('out of turns is seen', found && found.key === 'turns' && found.limit === 40, found);
check('and it offers 20 more turns only',
      found && found.say === '+20 turns' && JSON.stringify(found.by) === '{"turns":20}', found);

found = budgetStop({ ...outOfTurns, error: '' });
check('still seen after the error line was cleared by a message', Boolean(found), found);

found = budgetStop({ ...outOfTurns, spent: { turns: 40, gpu_jobs: 4 },
                     budget: { turns: 99, gpu_jobs: 4 } });
check('out of GPU jobs offers GPU jobs, not turns',
      found && found.key === 'gpu_jobs' && JSON.stringify(found.by) === '{"gpu_jobs":2}', found);

check('a gate is not a budget stop',
      budgetStop({ ...outOfTurns, pending: { tool: 'run_design' } }) === null);
check('a running campaign is not a budget stop',
      budgetStop({ ...outOfTurns, status: 'running' }) === null);
check('a campaign still inside its budget is not a stop',
      budgetStop({ ...outOfTurns, spent: { turns: 12 } }) === null);

/* --------------------------------------------------------- Bob, as drawn */

const raised = [];
const cancelled = [];
const app = {
  agent: { status: { configured: true, campaigns: [] }, campaign: null, log: [], error: '' },
  views: [], maps: [],
  handlers: {},
  on(name, fn) { (this.handlers[name] = this.handlers[name] || []).push(fn); },
  emit(name) { for (const fn of this.handlers[name] || []) fn(); },
  async raiseAgentBudget(extra) { raised.push(extra); },
  async cancelCampaign() { cancelled.push(true); },
  detachCampaign() {},
};

const container = document.createElement('div');
root.appendChild(container);
const bob = createBob(app, container, { showTab: () => {} });

const bubble = () => container.querySelector('.bob-outof');
const button = () => bubble().querySelector('.bob-ok');

check('nothing on offer while there is no campaign', !bubble().onScreen);

/* ------------------------------------------ deleting one of the earlier chats */

// Before anything is open, because the list is drawn in the empty conversation.
const deleted = [];
app.deleteCampaign = async (id) => {
  if (id === 'cccc3333') throw new Error('that campaign is still working. Stop it first, then delete it.');
  deleted.push(id);
  app.agent.status.campaigns = app.agent.status.campaigns.filter((c) => c.id !== id);
  app.agent.error = '';
  app.emit('agent');
};
app.agent.status.campaigns = [
  { id: 'aaaa1111', title: 'Tidy the ring', status: 'idle' },
  { id: 'bbbb2222', title: 'Compare hinge states', status: 'idle' },
  { id: 'cccc3333', title: 'Still going', status: 'thinking' },
];
app.emit('agent');
const rows = () => container.querySelectorAll('.bob-resume');
const mark = (row) => row.querySelector('.bob-delete');
const words = (row) => row.textContent;
const link = (row, text) => row.querySelectorAll('.bob-link').find((n) => n.textContent === text);

check('earlier chats are listed', rows().length === 3, rows().map(words));
check('a finished one has a delete mark', Boolean(mark(rows()[0])) && Boolean(mark(rows()[1])));
check('one that is still working has none', !mark(rows()[2]), words(rows()[2]));

mark(rows()[0]).fire('click');
check('pressing it asks first and deletes nothing',
      deleted.length === 0 && /Delete for good: Tidy the ring/.test(words(rows()[0])),
      words(rows()[0]));
app.emit('agent');
check('the question is still there when Bob is drawn again (a poll)',
      /Delete for good/.test(words(rows()[0])), words(rows()[0]));
check('and the other rows are not asking',
      !/Delete for good/.test(words(rows()[1])) && !!mark(rows()[1]));

link(rows()[0], 'Keep').fire('click');
check('Keep puts the row back and deletes nothing',
      deleted.length === 0 && /Resume/.test(words(rows()[0])) && !!mark(rows()[0]),
      words(rows()[0]));

mark(rows()[0]).fire('click');
link(rows()[0], 'Delete').fire('click');
await new Promise((r) => setImmediate(r));
check('Delete asks the app to delete that campaign, and only that one',
      deleted.join() === 'aaaa1111', deleted);
check('and the list no longer has it',
      rows().length === 2 && !rows().some((r) => /Tidy the ring/.test(words(r))), rows().map(words));

app.agent.status.campaigns = [];
app.emit('agent');

// Mid-campaign: working, plenty of turns left.
app.agent.campaign = { ...outOfTurns, status: 'running', spent: { turns: 12 }, error: '' };
bob.draw();
check('nothing on offer while it is still working', !bubble().onScreen);
check('and the strip counts turns against the limit',
      container.querySelector('.bob-mood').textContent === 'working · 12/40 turns',
      container.querySelector('.bob-mood').textContent);

// It runs out.
app.agent.campaign = outOfTurns;
app.agent.log = [{ type: 'blocked', text: outOfTurns.error }];
bob.draw();

check('the offer appears in the conversation, unprompted', bubble().onScreen);
check('Bob opened himself to show it', container.has('on'));
check('the button says what it adds', button().textContent === '+20 turns',
      button().textContent);
check('and he says what ran out',
      bubble().querySelector('.bob-gate-why').textContent
        === "I've used all 40 turns on this one. I can carry on from here if you give me more.",
      bubble().querySelector('.bob-gate-why').textContent);
check('the avatar is not pretending to be ready', container.dataset.mood === 'waiting',
      container.dataset.mood);
// Two bubbles share the slot above the box you type in, and showing both at
// once would read as two separate things to answer.
const showing = () => container.querySelectorAll('.bob-gate').filter((n) => n.onScreen);
check('and only this bubble is showing, not the approval gate too',
      showing().length === 1 && showing()[0].has('bob-outof'),
      showing().map((n) => n.className));

// Press it.
button().fire('click');
await new Promise((r) => setImmediate(r));
check('pressing it asks for 20 more turns and nothing else',
      raised.length === 1 && JSON.stringify(raised[0]) === '{"turns":20}', raised);
check('and it did not cancel anything', cancelled.length === 0);

// Out of GPU jobs instead: the same button, a different offer.
app.agent.campaign = { ...outOfTurns, spent: { turns: 10, gpu_jobs: 4 },
                       budget: { turns: 40, gpu_jobs: 4 } };
bob.draw();
check('out of GPU jobs offers GPU jobs here too', button().textContent === '+2 GPU jobs',
      button().textContent);
button().fire('click');
await new Promise((r) => setImmediate(r));
check('and asks for GPU jobs', JSON.stringify(raised[1]) === '{"gpu_jobs":2}', raised[1]);

// Budget raised: it goes away again.
app.agent.campaign = { ...outOfTurns, status: 'running', budget: { turns: 60 } };
bob.draw();
check('the offer goes away once the budget is raised', !bubble().onScreen);

/* ----------------------------------- the Agent tab's list of earlier campaigns */

{
  const gone = [];
  const campaigns = Array.from({ length: 15 }, (_, i) => ({
    id: `c${String(i).padStart(7, '0')}`, title: `Chat ${i}`, status: 'idle',
    spent: { turns: i }, artifacts: i % 2 ? [{ name: 'r.pdb' }] : 0 }));
  campaigns[1].status = 'thinking';
  const list = {
    agent: { status: { campaigns }, campaign: null, where: 'browser', error: '' },
    handlers: {},
    on(name, fn) { (this.handlers[name] = this.handlers[name] || []).push(fn); },
    emit(name) { for (const fn of this.handlers[name] || []) fn(); },
    async openCampaign() {},
    async deleteCampaign(id) {
      if (id === campaigns[3].id) throw new Error('that campaign is still working. Stop it first, then delete it.');
      gone.push(id);
      list.agent.status.campaigns = list.agent.status.campaigns.filter((c) => c.id !== id);
      list.emit('agent');
    },
  };
  const holder = document.createElement('div');
  root.appendChild(holder);
  const node = historySection(list);
  holder.appendChild(node);
  const jobs = () => node.querySelectorAll('.job');
  const text = (n) => n.textContent;
  // The fake DOM answers class selectors only, so buttons are found by walking.
  const buttons = (n) => [...n.walk()].filter((x) => x.tagName === 'BUTTON');
  const button = (row, label) => buttons(row).find((b) => b.textContent === label);

  check('twelve rows to begin with, and a way to see the rest',
        jobs().length === 12
        && buttons(node).some((b) => /Show 3 older/.test(b.textContent)),
        jobs().length);
  check('a campaign that is working has a Delete that cannot be pressed',
        button(jobs()[1], 'Delete').disabled === true);
  check('a count of results prints as a number, not as an object',
        /1 result\b/.test(text(jobs()[1])) && !/object/i.test(text(node)), text(jobs()[1]));

  button(jobs()[0], 'Delete').fire('click');
  check('Delete asks first, and says where it will go',
        gone.length === 0 && /Delete “Chat 0”\?/.test(text(jobs()[0]))
        && /this browser/.test(text(jobs()[0])) && /can.t be undone/.test(text(jobs()[0])),
        text(jobs()[0]));
  list.emit('agent');
  check('the question outlives a redraw', /Delete “Chat 0”\?/.test(text(jobs()[0])));
  button(jobs()[0], 'Keep it').fire('click');
  check('Keep it backs out', gone.length === 0 && !!button(jobs()[0], 'Delete'));

  button(jobs()[0], 'Delete').fire('click');
  button(jobs()[0], 'Delete it').fire('click');
  await new Promise((r) => setImmediate(r));
  check('Delete it deletes that one campaign', gone.join() === campaigns[0].id, gone);
  check('and the list moves up to fill the row',
        !jobs().some((n) => /Chat 0(?!\d)/.test(text(n))) && jobs().length === 12);

  // A refusal is shown, and does not lose the row.
  const refused = jobs().find((n) => /Chat 3(?!\d)/.test(text(n)));
  button(refused, 'Delete').fire('click');
  button(jobs().find((n) => /Delete “Chat 3”/.test(text(n))), 'Delete it').fire('click');
  await new Promise((r) => setImmediate(r));
  check('a refusal is said out loud, and the campaign is still listed',
        /still working/.test(text(node)) && jobs().some((n) => /Chat 3(?!\d)/.test(text(n))),
        text(node).slice(-120));

  buttons(node).find((b) => /older/.test(b.textContent)).fire('click');
  check('Show older reveals the rest', jobs().length === 14 && !buttons(node)
        .some((b) => /older/.test(b.textContent)), jobs().length);
}

/* ------------------------------------- the budget the box starts a campaign on */

// A prompt that approves eight GPU jobs and a record capped at four is a budget
// the person cannot see: the 20 Dec hinge campaign planned four stages against
// the four it was given. The box starts on the shared default, and the daily
// quota clamps it later (`browser.js`), not here.
{
  const { BUDGET } = await import('../web/src/agent/store.js');
  const started = [];
  const box = document.createElement('div');
  root.appendChild(box);
  const chatty = {
    ...app,
    agent: { status: { configured: true, campaigns: [] }, campaign: null, log: [], error: '' },
    handlers: {},
    async startCampaign(text, options) { started.push({ text, options }); },
  };
  createBob(chatty, box, { showTab: () => {} });
  const input = box.querySelector('.bob-input');
  input.value = 'build a de novo hinge';
  box.querySelector('.bob-send').fire('click');
  await new Promise((r) => setImmediate(r));
  check('the chat box starts a campaign', started.length === 1, started.length);
  check('on the shared GPU-job budget, not a lower one of its own',
        started[0].options.budget.gpu_jobs === BUDGET.gpu_jobs,
        JSON.stringify(started[0].options.budget));
  check('and never signs away the approval gate',
        started[0].options.autoApprove === false, started[0].options.autoApprove);
}


console.log(bad ? `\n${bad} failed` : '\nall good');
process.exit(bad ? 1 : 0);
