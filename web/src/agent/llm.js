// Talking to the model, from the page, with the visitor's own key.
//
// The port of `proteincad/llm.py`, and deliberately a close one: the same two
// providers, the same request shapes, the same reply shape, so `loop.js` and
// `agent.py` are reading the same thing and a fix to one is a readable patch
// to the other. Where they differ it is because the browser differs --
// `fetch` and `AbortController` instead of urllib, and no environment to read.
//
// WHOSE KEY, AND WHERE IT LIVES
//
// The key belongs to whoever is sitting in front of the page. It is typed in,
// held in memory, and used in exactly one place: the Authorization header of a
// request to the provider the model name names. It is never put in a URL,
// never logged, never written into a campaign. `key.js` owns where it rests
// between page loads -- which, since 19 December 2026 and only if the person
// asks, can be the server, sealed, so that it follows them to another laptop.
// What the server holds is the key, and never a prompt or a reply: those still
// go from this page to the provider and nowhere else.
//
// This works at all because both providers serve CORS for browser callers:
//
//     api.openai.com      access-control-allow-origin: *
//                         access-control-allow-headers: authorization, ...
//     api.anthropic.com   the same, plus the opt-in header below
//
// Anthropic requires `anthropic-dangerous-direct-browser-access` to be set
// before it will answer a page. The name is a warning about key exposure in
// an app that ships a shared key; here the key is the visitor's own and never
// leaves their machine except to Anthropic, which is the case the warning is
// not about.

export const DEFAULT_BASE_URL = 'https://api.openai.com/v1';
export const DEFAULT_MODEL = 'gpt-5.1';
// 'high', not 'medium': measured 30 Nov over twelve campaigns, a model asked for
// 'medium' spent 15 to 180 reasoning tokens a turn -- about 30 on the long ones,
// 1,372 across a 45-turn campaign -- and wrote about 200 tokens a turn in all.
// That is a model carrying out instructions rather than working a problem.
export const DEFAULT_EFFORT = 'high';
// OpenAI's dial, and Claude's. Different ends: Claude has no way to say "do not
// reason" that current models accept, and goes further up than OpenAI does.
export const EFFORTS = ['none', 'minimal', 'low', 'medium', 'high'];
export const ANTHROPIC_EFFORTS = ['low', 'medium', 'high', 'xhigh', 'max'];
export const ALL_EFFORTS = ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'];

export function effortsFor(provider) {
  return provider === 'anthropic' ? ANTHROPIC_EFFORTS : EFFORTS;
}

/**
 * The nearest setting this provider has. A choice made for one model survives
 * switching to the other and back, so it is narrowed where it is used rather
 * than where it is kept.
 */
export function clampEffort(effort, provider) {
  const allowed = effortsFor(provider);
  if (allowed.includes(effort)) return effort;
  if (!ALL_EFFORTS.includes(effort)) return DEFAULT_EFFORT;
  const below = ALL_EFFORTS.indexOf(effort) < ALL_EFFORTS.indexOf(allowed[0]);
  return below ? allowed[0] : allowed[allowed.length - 1];
}

/** The higher of two efforts: a turn that must think can be made to, without
 * lowering what the person chose for the rest. */
export function atLeast(effort, floor) {
  const rank = (name) => ALL_EFFORTS.indexOf(name);
  if (rank(floor) < 0) return effort;
  return rank(effort) < rank(floor) ? floor : effort;
}

export const ANTHROPIC_BASE_URL = 'https://api.anthropic.com/v1';
export const ANTHROPIC_VERSION = '2023-06-01';
export const ANTHROPIC_DEFAULT_MODEL = 'claude-opus-5-5';

// Which models take what, by prefix. Anything else is simply not asked, and a
// model that says no anyway is handled by the degradation path.
const FALLBACK_MODELS = ['claude-fable-5', 'claude-opus-5', 'claude-sonnet-5-5'];
const UPDATE_MODELS = ['claude-fable-5', 'claude-mythos-5', 'claude-opus-5-5',
  'claude-sonnet-5-5'];
// The web tools; see proteincad/llm.py. The dated variants filter what they fetch
// before it reaches the conversation and need a 4.6 or later model; the basic one is
// what every model takes. A refusal moves a model to the older type, and `web_fetch`
// alone is dropped without losing search.
export const WEB_SEARCH = 'web_search_20260318';
export const WEB_SEARCH_BASIC = 'web_search_20250305';
export const WEB_FETCH = 'web_fetch_20260318';
// A fetched page enters the conversation whole and is read again on every later
// turn, so fetching is off unless asked for (`?web_fetch=1` on the page) and, when
// on, capped: this many fetches in one request, this many tokens of any one page.
export const WEB_FETCH_MAX_USES = 3;
export const WEB_FETCH_MAX_TOKENS = 6000;
function pageFlag(name) {
  const where = typeof globalThis.location === 'object' && globalThis.location
    ? String(globalThis.location.search || '') : '';
  return new RegExp(`[?&]${name}=1(?:&|$)`).test(where);
}
export const FALLBACK_BETA = 'server-side-fallback-2026-07-01';
export const UPDATES_BETA = 'thinking-display-updates-2026-08-18';
// A paused turn is resumed this many times before it is called stuck.
const MAX_CONTINUATIONS = 5;
// A conversation past this many input tokens is not carried into the next turn.
const THREAD_TOKENS = 500000;
const CUT_SHORT = {
  max_tokens: 'the reply hit max_tokens',
  model_context_window_exceeded: "the conversation filled the model's context window",
  pause_turn: 'a web search was still running after several continuations',
};
// A 400 that is about the conversation sent, not about a parameter.
const THREAD_REFUSED = new RegExp('bound to a different|cannot be modified|'
  + 'without a corresponding|tool_result.{0,40}after|ids were found without|'
  + 'invalid .{0,12}signature|prompt is too long', 'i');

const startsWithAny = (name, prefixes) => prefixes.some((prefix) => name.startsWith(prefix));

export const PROVIDERS = {
  openai: {
    id: 'openai',
    label: 'OpenAI',
    choice: 'OpenAI',
    base_url: DEFAULT_BASE_URL,
    default_model: DEFAULT_MODEL,
    keys: 'platform.openai.com/api-keys',
    note: 'GPT over the Responses API, with a hosted web search. OpenAI holds the '
      + 'conversation between turns. Billed to your OpenAI API account.',
  },
  anthropic: {
    id: 'anthropic',
    label: 'Anthropic',
    choice: 'Claude (Anthropic)',
    base_url: ANTHROPIC_BASE_URL,
    default_model: ANTHROPIC_DEFAULT_MODEL,
    keys: 'platform.claude.com/settings/keys',
    note: 'Claude over the Messages API, with a hosted web search. proteinCAD holds '
      + 'the conversation and prompt caching makes resending it cheap. Billed to '
      + 'your Anthropic API credits.',
  },
};

// The menu before anybody has asked a provider what it has. Kept identical to
// SUGGESTED in llm.py, and `tools/check_agent.py` fails if the two drift: a
// browser offering a different set of models from the server is two products.
export const SUGGESTED = {
  openai: ['gpt-5.1', 'gpt-5', 'gpt-4.1'],
  anthropic: ['claude-opus-5-5', 'claude-sonnet-5-5', 'claude-fable-5-2',
              'claude-haiku-5-5'],
};

/** Whose model this is, from its name. Same rule as llm.py. */
export function providerOf(model) {
  return String(model || '').trim().toLowerCase().startsWith('claude')
    ? 'anthropic' : 'openai';
}

// What a model has to not be, to be worth offering *first* as the thing that
// drives an agent. A key's model list is everything the account can call; none
// of these can hold a tool loop. Named by what they are rather than by an
// allow-list, because an allow-list is how next year's model ends up invisible
// -- and no longer used to hide anything, because a deny-list has the same
// failure mode, only rarer and so harder to notice. Mirrors llm.py.
const NOT_AGENTS = [
  'tts', 'whisper', 'transcribe', 'audio', 'realtime', 'live',
  'embedding', 'moderation', 'image', 'sora', 'instruct',
  'babbage', 'davinci',
];

export function agentCapable(name) {
  const low = String(name || '').trim().toLowerCase();
  if (!low) return false;
  // Whole words, not substrings: `aurora-olive` is not an audio model because
  // "live" happens to be inside "olive".
  const words = new Set(low.split(/[-_.\s]+/));
  return !NOT_AGENTS.some((word) => words.has(word));
}

/**
 * Every model a key has, split into the likely agents and the rest.
 *
 * Both lists come back ordered and neither is discarded. That is the point: a
 * model the rule above guessed wrong about is shown under its own heading
 * rather than being invisible, so a wrong guess costs an ordering and not a
 * model. Mirrors `sorted_models` in llm.py.
 */
export function sortedModels(names) {
  const every = [...new Set((names || []).map((n) => String(n)).filter(Boolean))]
    .sort(compareModels);
  return {
    agents: every.filter((name) => agentCapable(name)),
    others: every.filter((name) => !agentCapable(name)),
  };
}

const VERSION = /^(?:gpt|o)-?(\d+(?:\.\d+)?)/;
const DATED = /-\d{4}-\d{2}-\d{2}$/;

// Where a name no version can be read out of goes: above everything. A shape
// nobody has seen before is far likelier to be a family that shipped last week
// than one that shipped in 2023, and the two mistakes do not cost the same --
// ranked too low, a new flagship sits at the bottom of a hundred-item menu
// under the models it replaced. Mirrors UNVERSIONED in llm.py.
export const UNVERSIONED = 1e6;

/** Newest first, aliases before their dated snapshots, then by name. */
export function modelRank(name) {
  const low = String(name || '').toLowerCase();
  const found = VERSION.exec(low);
  let version = UNVERSIONED;
  if (found) {
    version = Number.parseFloat(found[1]);
    // The o-series numbers restart from 1, so they would otherwise sort above
    // gpt-5. They are older; keep them below the gpt line.
    if (low.startsWith('o')) version -= 100;
  }
  return [-version, DATED.test(low) ? 1 : 0, low];
}

export function compareModels(a, b) {
  const ra = modelRank(a);
  const rb = modelRank(b);
  for (let i = 0; i < ra.length; i += 1) {
    if (ra[i] < rb[i]) return -1;
    if (ra[i] > rb[i]) return 1;
  }
  return 0;
}

// Transient by nature: a rate limit, a gateway, a provider hiccup. Anything
// else is an answer, even when the answer is "no".
const RETRY_STATUS = new Set([408, 409, 429, 500, 502, 503, 504, 529]);
const RETRIES = 4;

export class LlmError extends Error {
  constructor(message, status = 0, retryable = false, retryAfter = null) {
    super(message);
    this.name = 'LlmError';
    this.status = status;
    this.retryable = retryable;
    this.retryAfter = retryAfter;
  }
}

/**
 * The provider's stored thread is gone.
 *
 * Not an error the person needs to see: the campaign log is the record, so the
 * loop replays it and carries on. See `agent.py` for the same path.
 */
export class LlmThreadGone extends LlmError {
  constructor(message, status = 404) {
    super(message, status, false);
    this.name = 'LlmThreadGone';
  }
}

/** How to reach the model. Everything here is the person's choice, not ours. */
export class Settings {
  constructor(options = {}) {
    this.model = String(options.model || DEFAULT_MODEL).trim() || DEFAULT_MODEL;
    const provider = providerOf(this.model);
    this.baseUrl = String(options.baseUrl || PROVIDERS[provider].base_url).replace(/\/+$/, '');
    const effort = String(options.effort || DEFAULT_EFFORT).trim().toLowerCase();
    this.effort = ALL_EFFORTS.includes(effort) ? effort : DEFAULT_EFFORT;
    this.webSearch = options.webSearch === undefined ? true : Boolean(options.webSearch);
    this.webFetch = options.webFetch === undefined ? pageFlag('web_fetch') : Boolean(options.webFetch);
    this.store = options.store === undefined ? true : Boolean(options.store);
    this.timeout = Number(options.timeout) > 0 ? Number(options.timeout) : 300;
    this.maxTokens = Number(options.maxTokens) > 0 ? Number(options.maxTokens) : 32000;
    // Capabilities the endpoint has told us it does not have, remembered for
    // the session. Reported rather than hidden, so the panel can say the model
    // is working without web search instead of silently doing so.
    this.dropped = Array.isArray(options.dropped) ? [...options.dropped] : [];
  }

  get provider() {
    return providerOf(this.model);
  }

  /** What the panel may show. The key is not in here and never is. */
  public() {
    const house = PROVIDERS[this.provider].base_url;
    return {
      model: this.model,
      provider: this.provider,
      provider_label: PROVIDERS[this.provider].label,
      effort: clampEffort(this.effort, this.provider),
      web_search: this.webSearch && !this.dropped.includes('web_search'),
      web_fetch: this.webFetch && this.provider === 'anthropic' && !this.dropped.includes('web_fetch'),
      stored_thread: this.store && this.provider === 'openai',
      endpoint: this.baseUrl === house ? '' : this.baseUrl,
      dropped: [...this.dropped],
    };
  }
}

/* ------------------------------------------------------------ the providers */

/** One configured model, and the turns taken with it. Responses API. */
export class Model {
  constructor(settings, key = '') {
    this.settings = settings instanceof Settings ? settings : new Settings(settings);
    this._key = String(key || '');
  }

  get configured() {
    return Boolean(this._key);
  }

  /** Whether the caller keeps the conversation. OpenAI keeps its own. */
  get clientThread() {
    return false;
  }

  whyNot() {
    if (this._key) return '';
    return 'no API key has been given. Paste one into the box above — it stays in '
      + 'this tab and goes only to the provider. Signed in, you can keep it with '
      + 'your account instead.';
  }

  /** Ask the endpoint what it is and whether it has the configured model. */
  async check() {
    if (!this.configured) {
      return { ok: false, why: this.whyNot(), models: [] };
    }
    let listed;
    try {
      listed = await this._get('/models');
    } catch (error) {
      return { ok: false, why: error.message, status: error.status || 0, models: [] };
    }
    const { agents: names, others } = sortedModels(
      (listed.data || []).map((row) => String(row.id || '')));
    const has = names.includes(this.settings.model) || others.includes(this.settings.model);
    return {
      ok: has,
      models: names,
      other_models: others,
      why: has ? '' : `this key has no model called ${this.settings.model}. `
        + `It can use: ${names.slice(0, 8).join(', ')}${names.length > 8 ? ', …' : ''}`,
      ...this.settings.public(),
    };
  }

  /**
   * One model turn.
   *
   * `items` is what is new since the last turn when `previousId` is given, and
   * the whole transcript when it is not. Returns
   *
   *     {id, text, calls: [{call_id, name, arguments}], searches, usage, stored}
   *
   * `calls` empty with `text` set is the agent finishing its turn; `calls`
   * non-empty is work to do and come back with.
   */
  async respond({ instructions, items, tools, previousId = '', signal = null, effort = '' }) {
    if (!this.configured) throw new LlmError(this.whyNot());

    const body = {
      model: this.settings.model,
      input: items,
      instructions,
      store: Boolean(this.settings.store),
    };
    if (tools && tools.length) {
      body.tools = [...tools];
      if (this.settings.webSearch && !this.settings.dropped.includes('web_search')) {
        body.tools.push({ type: 'web_search' });
      }
      // Several tools can be useful at once -- fetch three structures, read two
      // jobs -- and the loop runs them in order, so let the model ask for them
      // together rather than spending a turn on each.
      body.parallel_tool_calls = true;
    }
    const use = clampEffort(atLeast(this.settings.effort, effort), 'openai');
    if (use !== 'none' && !this.settings.dropped.includes('reasoning')) {
      body.reasoning = { effort: use };
    }
    if (previousId && this.settings.store) body.previous_response_id = previousId;

    let reply;
    try {
      reply = await this._postWithDegradation('/responses', body, signal);
    } catch (error) {
      // A 404 on a turn that named a previous response is that response being
      // gone, whatever words the provider chose for it. Decided here, where it
      // is known that one was sent, rather than by reading the message.
      if (error.status === 404 && body.previous_response_id
          && !(error instanceof LlmThreadGone)) {
        throw new LlmThreadGone(error.message, 404);
      }
      throw error;
    }
    return this._read(reply);
  }

  /** Send, and drop a capability the endpoint says it does not have. */
  async _postWithDegradation(path, body, signal) {
    for (let attempt = 0; attempt < 8; attempt += 1) {
      try {
        return await this._post(path, body, signal);
      } catch (error) {
        if (!(error instanceof LlmError)) throw error;
        const dropped = this._dropUnsupported(error.message, body);
        if (!dropped) throw error;
        this.settings.dropped.push(dropped);
      }
    }
    throw new LlmError('the endpoint refused every form of this request');
  }

  /** Which capability a 400 is complaining about, removed from `body`. */
  _dropUnsupported(message, body) {
    const lowered = String(message || '').toLowerCase();
    if (lowered.includes('web_search') && body.tools) {
      const kept = body.tools.filter((tool) => tool.type !== 'web_search');
      if (kept.length !== body.tools.length) {
        body.tools = kept;
        return 'web_search';
      }
    }
    if (lowered.includes('reasoning') && body.reasoning) {
      delete body.reasoning;
      return 'reasoning';
    }
    if (lowered.includes('parallel_tool_calls') && body.parallel_tool_calls !== undefined) {
      delete body.parallel_tool_calls;
      return 'parallel_tool_calls';
    }
    if (lowered.includes('store') && body.store) {
      // Zero-retention accounts. The record is in IndexedDB anyway, so this
      // costs upload and nothing else.
      body.store = false;
      delete body.previous_response_id;
      this.settings.store = false;
      return 'store';
    }
    return '';
  }

  /** Pull the parts the loop acts on out of a response. */
  _read(reply) {
    const text = [];
    const calls = [];
    let searches = 0;
    for (const item of reply.output || []) {
      const kind = item.type;
      if (kind === 'function_call') {
        calls.push({
          call_id: item.call_id || item.id || '',
          name: item.name || '',
          arguments: item.arguments || '{}',
        });
      } else if (kind === 'message') {
        for (const part of item.content || []) {
          if ((part.type === 'output_text' || part.type === 'text') && part.text) {
            text.push(part.text);
          }
        }
      } else if (kind && kind.endsWith('_search_call')) {
        searches += 1;
      }
    }

    // `output_text` is the convenience field; prefer the parts we walked and
    // fall back to it, because a provider that omits one or the other should
    // not cost us the answer.
    const joined = text.join('\n').trim() || String(reply.output_text || '').trim();
    const status = String(reply.status || '');
    const incomplete = reply.incomplete_details || null;
    return {
      id: String(reply.id || ''),
      text: joined,
      calls,
      searches,
      usage: readUsage(reply.usage || {}),
      stored: Boolean(this.settings.store),
      status,
      // A turn that ran out of output tokens mid-thought is not a finished
      // turn, and the loop needs to know rather than treating a truncated
      // sentence as the agent's conclusion.
      truncated: status === 'incomplete' || Boolean(incomplete),
      why_incomplete: incomplete ? String(incomplete.reason || '') : '',
    };
  }

  /* -------------------------------------------------------------- http */

  headers() {
    return { Authorization: `Bearer ${this._key}` };
  }

  _get(path, signal) {
    return this._send(`${this.settings.baseUrl}${path}`, { method: 'GET' }, signal);
  }

  _post(path, body, signal) {
    return this._send(`${this.settings.baseUrl}${path}`, {
      method: 'POST',
      body: JSON.stringify(body),
    }, signal);
  }

  _receive(response) {
    return response.json();
  }

  async _send(url, options, signal) {
    let last = null;
    for (let attempt = 0; attempt < RETRIES; attempt += 1) {
      // The clock and the stop button stay attached until the body has been
      // read: a streamed reply is mostly body, and restarts the clock as it
      // goes.
      const clock = new AbortController();
      let timer = null;
      const touch = () => {
        clearTimeout(timer);
        timer = setTimeout(() => clock.abort(), this.settings.timeout * 1000);
      };
      const stop = () => clock.abort();
      if (signal) signal.addEventListener('abort', stop);
      touch();
      let response = null;
      try {
        response = await fetch(url, {
          ...options,
          headers: {
            ...this.headers(), 'Content-Type': 'application/json', ...(options.headers || {}),
          },
          signal: clock.signal,
        });
        if (response.ok) return await this._receive(response, touch);
        last = await this.explain(response);
      } catch (error) {
        if (signal && signal.aborted) throw new LlmError('the campaign was stopped');
        if (error instanceof LlmError) {
          last = error;
        } else {
          // An abort we raised ourselves is a timeout; anything else is the
          // network. A reply that had started is not asked for again after a
          // timeout: it may well have been served, and would be paid for twice.
          last = new LlmError(
            clock.signal.aborted
              ? `the model did not answer within ${this.settings.timeout}s`
              : `could not reach ${hostOf(url)}: ${error.message}. If this is a browser `
                + 'extension blocking the request, allow this page to reach the provider.',
            0, !(response && clock.signal.aborted),
          );
        }
      } finally {
        clearTimeout(timer);
        if (signal) signal.removeEventListener('abort', stop);
      }
      if (!last.retryable || attempt === RETRIES - 1) throw last;
      await pause(attempt, last.retryAfter);
    }
    throw last || new LlmError('the endpoint could not be reached');
  }

  /** The provider's own message, which is usually the useful one. */
  async explain(response) {
    let detail = '';
    let code = '';
    try {
      const payload = await response.json();
      const problem = payload.error || {};
      detail = String(problem.message || '');
      code = String(problem.code || problem.type || '');
    } catch {
      // A body that is not JSON tells us nothing the status does not.
    }

    const status = response.status;
    const retry = RETRY_STATUS.has(status);
    const after = response.headers ? response.headers.get('retry-after') : null;
    if (code === 'billing_error' || /credit balance is too low/i.test(detail)) {
      return new LlmError('Anthropic says this account has no API credit left. Add credit '
        + "or claim your plan's credits, then check Billing at "
        + 'platform.claude.com/settings/billing. A claude.ai subscription on its own '
        + 'does not pay for API calls.', status);
    }
    if (status === 401) {
      return new LlmError('the API key was rejected. Check it, and that it is for this '
        + `provider.${detail ? ` ${detail}` : ''}`, status);
    }
    if (status === 404 && /previous[ _]response/i.test(detail)) {
      return new LlmThreadGone(detail || 'that conversation has expired', status);
    }
    if (status === 404) {
      return new LlmError(detail || `${this.settings.baseUrl} has no such endpoint`, status);
    }
    if (code === 'insufficient_quota') {
      return new LlmError('this OpenAI account has no credit left for the API. Top it up at '
        + 'platform.openai.com/settings/organization/billing.', status);
    }
    if (status === 429) {
      return new LlmError(`rate limited by the provider${detail ? `: ${detail}` : ''}`,
                          status, true, after);
    }
    return new LlmError(detail || `the endpoint returned ${status}`, status, retry, after);
  }
}

/**
 * The same agent, driven over Anthropic's Messages API. The port of
 * `AnthropicModel` in llm.py, where the reasons are written out.
 *
 * The one that matters most: the API keeps no conversation, so this does. The
 * exact `messages` array comes back as `reply.thread`, the loop stores it and
 * passes it in with the next turn, and nothing in it is ever edited -- a
 * thinking block is tied to everything before it, and a tool result rebuilt
 * from the log's summary is a structure the model never saw.
 */
export class AnthropicModel extends Model {
  /** The caller keeps the conversation and hands it back. */
  get clientThread() {
    return true;
  }

  whyNot() {
    if (this._key) return '';
    return 'no Anthropic API key has been given. Paste one into the box above — it '
      + 'stays in this tab and goes only to Anthropic. Signed in, you can keep it '
      + 'with your account instead.';
  }

  headers() {
    return {
      'x-api-key': this._key,
      'anthropic-version': ANTHROPIC_VERSION,
      // Without this Anthropic refuses a request that came from a page. The
      // danger it names is a shared key shipped inside an app; this key was
      // typed in by the person whose key it is.
      'anthropic-dangerous-direct-browser-access': 'true',
    };
  }

  async check() {
    if (!this.configured) return { ok: false, why: this.whyNot(), models: [] };
    const failed = (error) => ({
      ok: false, why: error.message, status: error.status || 0, models: [],
    });
    let listed;
    try {
      // The default page is twenty models. Ask for all of them.
      listed = await this._get('/models?limit=1000');
    } catch (error) {
      return failed(error);
    }
    // Newest first, as the API lists them. Claude names put the family before
    // the version, so there is nothing here to sort them by.
    const every = (listed.data || []).map((row) => String(row.id || '')).filter(Boolean);
    const names = every.filter((name) => agentCapable(name));
    const others = every.filter((name) => !agentCapable(name));
    const wanted = this.settings.model;
    let has = every.includes(wanted);
    if (!has) {
      // An alias is not in the list and still resolves on its own.
      try {
        const found = await this._get(`/models/${encodeURIComponent(wanted)}`);
        has = Boolean(found && found.id);
      } catch (error) {
        if (error.status !== 400 && error.status !== 404) return failed(error);
      }
    }
    return {
      ok: has,
      models: names,
      other_models: others,
      why: has ? '' : `this key has no model called ${wanted}. `
        + `It can use: ${names.slice(0, 8).join(', ')}`,
      ...this.settings.public(),
    };
  }

  /**
   * One model turn, in the shape `Model.respond` returns, plus `thread` (to
   * store and pass back; null when this turn cannot be continued) and `updates`
   * and `notices`, sentences for the person watching.
   */
  async respond({ instructions, items, tools, previousId = '', signal = null, effort = '',
                  thread = null }) {
    if (!this.configured) throw new LlmError(this.whyNot());

    let messages = this._conversation(items, previousId, thread);
    const body = this._request(instructions, messages, tools, effort);
    const replies = [];
    for (;;) {
      let reply;
      try {
        reply = await this._postWithDegradation('/messages', body, signal);
      } catch (error) {
        if (previousId && error.status === 400 && THREAD_REFUSED.test(error.message)) {
          throw new LlmThreadGone(error.message, 400);
        }
        throw error;
      }
      replies.push(reply);
      const turn = assistantTurn(reply);
      if (turn) messages = [...messages, turn];
      if (reply.stop_reason !== 'pause_turn' || replies.length > MAX_CONTINUATIONS) break;
      // A long server-side search pauses the turn. Handing the paused content
      // straight back is how it resumes.
      body.messages = messages;
    }
    const askedUpdates = (body.thinking || {}).display === 'updates';
    return this._readTurn(replies, messages, askedUpdates);
  }

  _conversation(items, previousId, thread) {
    const fresh = toMessages(items);
    if (!previousId) return fresh;
    if (!thread || thread.id !== previousId || !(thread.messages || []).length) {
      throw new LlmThreadGone('that conversation is no longer held here');
    }
    const before = thread.messages;
    // A turn that stopped with a search still running may be answered with tool
    // results and nothing else.
    if (searchPending(before[before.length - 1])
        && fresh.some((turn) => turn.content.some((block) => block.type !== 'tool_result'))) {
      throw new LlmThreadGone('a search was still running in that conversation', 400);
    }
    return [...before, ...fresh];
  }

  _request(instructions, messages, tools, effort) {
    const name = this.settings.model;
    const { dropped } = this.settings;
    // An hour for the instructions and the tools: they are most of a turn, and
    // a GPU job or an approval easily outlasts the five-minute default.
    const lasting = { type: 'ephemeral', ttl: '1h' };
    const caching = !dropped.includes('prompt_caching');

    const body = {
      model: name,
      max_tokens: Math.max(1024, Number(this.settings.maxTokens)),
      system: [{ type: 'text', text: instructions }],
      messages,
      stream: true,
    };
    if (caching) {
      body.system[0].cache_control = { ...lasting };
      // Moves itself to the end of the conversation, so each turn reads
      // everything before it from the cache.
      body.cache_control = { type: 'ephemeral' };
    }
    if (tools && tools.length) {
      const converted = tools.map(toAnthropicTool).filter(Boolean);
      if (converted.length) {
        if (caching) {
          converted[converted.length - 1] = {
            ...converted[converted.length - 1], cache_control: { ...lasting },
          };
        }
        body.tools = converted;
      }
      if (this.settings.webSearch && !dropped.includes('web_search')) {
        body.tools = body.tools || [];
        body.tools.push({
          type: dropped.includes('web_search_dynamic') ? WEB_SEARCH_BASIC : WEB_SEARCH,
          name: 'web_search',
        });
      }
      if (this.settings.webFetch && !dropped.includes('web_fetch')) {
        body.tools = body.tools || [];
        body.tools.push({ type: WEB_FETCH, name: 'web_fetch', max_uses: WEB_FETCH_MAX_USES,
                         max_content_tokens: WEB_FETCH_MAX_TOKENS });
      }
    }

    if (!dropped.includes('thinking')) {
      body.thinking = { type: 'adaptive' };
      if (startsWithAny(name, UPDATE_MODELS) && !dropped.includes('progress_updates')) {
        body.thinking.display = 'updates';
      }
    }
    if (!dropped.includes('effort')) {
      let use = clampEffort(atLeast(this.settings.effort, effort), 'anthropic');
      if (use === 'xhigh' || use === 'max') {
        if (dropped.includes('effort_above_high')) use = 'high';
        // Room to think in, or the deeper settings only truncate.
        else body.max_tokens = Math.max(body.max_tokens, 64000);
      }
      body.output_config = { effort: use };
    }
    if (startsWithAny(name, FALLBACK_MODELS) && !dropped.includes('fallbacks')) {
      body.fallbacks = 'default';
    }
    return body;
  }

  _post(path, body, signal) {
    const betas = [];
    if (body.fallbacks) betas.push(FALLBACK_BETA);
    if ((body.thinking || {}).display === 'updates') betas.push(UPDATES_BETA);
    return this._send(`${this.settings.baseUrl}${path}`, {
      method: 'POST',
      headers: betas.length ? { 'anthropic-beta': betas.join(',') } : {},
      body: JSON.stringify(body),
    }, signal);
  }

  _receive(response, touch) {
    const type = (response.headers && response.headers.get('content-type')) || '';
    return type.includes('text/event-stream')
      ? readStream(response, touch) : super._receive(response);
  }

  _dropUnsupported(message, body) {
    const lowered = String(message || '').toLowerCase();
    // About the history that was sent, not about a capability.
    if (THREAD_REFUSED.test(lowered)) return '';
    const thinking = body.thinking || {};
    if (lowered.includes('fallback') && body.fallbacks) {
      delete body.fallbacks;
      return 'fallbacks';
    }
    if (lowered.includes('display') && thinking.display) {
      delete thinking.display;
      return 'progress_updates';
    }
    if (lowered.includes('effort') && body.output_config && !lowered.includes('thinking.type')) {
      if (['xhigh', 'max'].includes(body.output_config.effort)) {
        body.output_config = { effort: 'high' };
        return 'effort_above_high';
      }
      delete body.output_config;
      return 'effort';
    }
    if ((lowered.includes('thinking') || lowered.includes('adaptive')) && body.thinking) {
      delete body.thinking;
      return 'thinking';
    }
    if (lowered.includes('web_fetch') && body.tools) {
      const kept = body.tools.filter((tool) => !String(tool.type || '').startsWith('web_fetch'));
      if (kept.length !== body.tools.length) {
        body.tools = kept;
        return 'web_fetch';
      }
    }
    if (lowered.includes('web_search') && body.tools) {
      const newer = body.tools.find((tool) => tool.type === WEB_SEARCH);
      if (newer) {            // the older type before none
        newer.type = WEB_SEARCH_BASIC;
        return 'web_search_dynamic';
      }
      const kept = body.tools.filter((tool) => !String(tool.type || '').startsWith('web_search'));
      if (kept.length !== body.tools.length) {
        body.tools = kept;
        return 'web_search';
      }
    }
    if (lowered.includes('cache_control')
        && (body.cache_control || body.system[0].cache_control)) {
      delete body.cache_control;
      body.system = [{ type: 'text', text: body.system[0].text }];
      for (const tool of body.tools || []) delete tool.cache_control;
      return 'prompt_caching';
    }
    return '';
  }

  /** One turn -- however many replies it took -- as the loop reads it. */
  _readTurn(replies, messages, askedUpdates) {
    const final = replies[replies.length - 1];
    const stop = String(final.stop_reason || '');
    if (stop === 'refusal') throw new LlmError(refusal(final));

    const text = [];
    const calls = [];
    const updates = [];
    const notices = [];
    let searches = 0;
    const usage = { input: 0, output: 0, total: 0, cached: 0, reasoning: 0 };
    for (const reply of replies) {
      const content = reply.content || [];
      const served = servedFrom(content);
      const broken = reply._broken || {};
      let previous = '';
      content.forEach((block, index) => {
        const kind = block.type;
        if (kind === 'text' && block.text) {
          // A cited answer arrives as many adjoining blocks which are one
          // paragraph, not one line each.
          if (previous === 'text' && text.length) text[text.length - 1] += block.text;
          else text.push(block.text);
        } else if (kind === 'thinking' && askedUpdates && block.thinking) {
          updates.push(String(block.thinking).trim());
        } else if (kind === 'tool_use' && index >= served) {
          const callId = String(block.id || '');
          calls.push({
            call_id: callId,
            name: String(block.name || ''),
            // The loop wants the arguments as a JSON string, because that is
            // what the other provider hands it.
            arguments: broken[callId] || JSON.stringify(block.input || {}),
          });
        } else if (kind === 'server_tool_use'
                   && (block.name === 'web_search' || block.name === 'web_fetch')) {
          searches += 1;
        } else if (kind === 'fallback') {
          notices.push(`${(block.from || {}).model || 'the model'} declined this turn; `
            + `${(block.to || {}).model || 'another model'} answered it instead`);
        }
        previous = kind;
      });
      for (const [key, value] of Object.entries(anthropicUsage(reply.usage || {}))) {
        usage[key] += value;
      }
    }

    const truncated = Object.hasOwn(CUT_SHORT, stop);
    const id = String(final.id || '');
    const keep = Boolean(this.settings.store) && !truncated && Boolean(id)
      && messages[messages.length - 1].role === 'assistant'
      // Past this, starting again from the log's summaries is worth more than
      // the detail: every turn re-reads all of it.
      && anthropicUsage(final.usage || {}).input < THREAD_TOKENS;
    return {
      id,
      text: text.join('\n').trim(),
      calls: truncated ? [] : calls,      // a call cut off half way is not a call
      searches,
      usage,
      stored: keep,
      thread: keep ? { id, messages } : null,
      updates,
      notices,
      status: stop,
      truncated,
      why_incomplete: truncated ? CUT_SHORT[stop] : '',
    };
  }
}

/** Where the model that finished the turn began: after the last fallback. */
function servedFrom(content) {
  for (let index = content.length - 1; index >= 0; index -= 1) {
    if (content[index].type === 'fallback') return index + 1;
  }
  return 0;
}

/**
 * A reply as the next request has to show it: every block, unchanged, except
 * what the API itself will not take back -- an empty text block, and the
 * thinking and half-made calls of a model that was replaced part way through.
 */
function assistantTurn(reply) {
  const content = reply.content || [];
  const served = servedFrom(content);
  const kept = content.filter((block, index) =>
    !(block.type === 'text' && !block.text)
    && !(index < served && ['thinking', 'redacted_thinking', 'tool_use'].includes(block.type)));
  return kept.length ? { role: 'assistant', content: kept } : null;
}

function searchPending(turn) {
  const content = (turn && turn.content) || [];
  const answered = new Set(content.map((block) => block.tool_use_id));
  return content.some((block) => block.type === 'server_tool_use' && !answered.has(block.id));
}

function refusal(reply) {
  const details = reply.stop_details || {};
  return [
    `Claude declined this request${details.category ? ` (${details.category} safety check)` : ''}.`,
    String(details.explanation || '').trim(),
    'Reword it, or pick another model under Provider, and continue.',
  ].filter(Boolean).join(' ');
}

/** A streamed reply, put back together as the one object it describes. */
async function readStream(response, touch = () => {}) {
  let message = {};
  const blocks = [];
  const pieces = {};
  const broken = {};
  let data = [];
  let finished = false;

  const handle = (event) => {
    if (event.type === 'message_start') {
      message = { ...(event.message || {}) };
    } else if (event.type === 'content_block_start') {
      blocks[event.index] = { ...(event.content_block || {}) };
    } else if (event.type === 'content_block_delta') {
      const block = blocks[event.index];
      const delta = event.delta || {};
      if (!block) return;
      if (delta.type === 'text_delta') {
        block.text = (block.text || '') + (delta.text || '');
      } else if (delta.type === 'thinking_delta') {
        block.thinking = (block.thinking || '') + (delta.thinking || '');
      } else if (delta.type === 'signature_delta') {
        block.signature = (block.signature || '') + (delta.signature || '');
      } else if (delta.type === 'input_json_delta') {
        pieces[event.index] = (pieces[event.index] || '') + (delta.partial_json || '');
      } else if (delta.type === 'citations_delta') {
        block.citations = [...(block.citations || []), delta.citation];
      }
    } else if (event.type === 'content_block_stop') {
      const written = pieces[event.index] || '';
      delete pieces[event.index];
      if (written.trim()) {
        try {
          blocks[event.index].input = JSON.parse(written);
        } catch {
          // Kept as written, so the model is told its call did not parse
          // rather than having it run with nothing.
          broken[String(blocks[event.index].id || '')] = written;
        }
      }
    } else if (event.type === 'message_delta') {
      Object.assign(message, event.delta || {});
      const usage = Object.entries(event.usage || {}).filter(([, value]) => value !== null);
      message.usage = { ...(message.usage || {}), ...Object.fromEntries(usage) };
    } else if (event.type === 'message_stop') {
      finished = true;
    } else if (event.type === 'error') {
      const problem = event.error || {};
      throw new LlmError(problem.message || 'the stream reported an error', 0,
        ['overloaded_error', 'api_error', 'rate_limit_error'].includes(problem.type));
    }
  };

  const feed = (line) => {
    if (line.startsWith('data:')) {
      data.push(line.slice(5).trimStart());
    } else if (!line && data.length) {
      const event = JSON.parse(data.join('\n'));
      data = [];
      handle(event);
    }
  };

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  while (!finished) {
    const { value, done } = await reader.read();
    if (done) break;
    touch();                             // still talking: the clock starts again
    buffer += decoder.decode(value, { stream: true });
    let end;
    while ((end = buffer.indexOf('\n')) >= 0) {
      feed(buffer.slice(0, end).replace(/\r$/, ''));
      buffer = buffer.slice(end + 1);
    }
  }
  if (!finished) throw new LlmError('the reply was cut off before it finished', 0, true);
  // Holes would be blocks that never started; `filter` drops them in order.
  message.content = blocks.filter(Boolean);
  message._broken = broken;
  return message;
}

/** One function tool, in Messages form. Hosted tools are not ours to send. */
export function toAnthropicTool(tool) {
  if (String(tool.type || 'function') !== 'function') return null;
  return {
    name: String(tool.name || ''),
    description: String(tool.description || ''),
    input_schema: tool.parameters || { type: 'object', properties: {} },
  };
}

/**
 * Responses items as Messages turns.
 *
 * Three things the Messages API insists on that the Responses API does not,
 * and getting any of them wrong is a 400 rather than a worse answer:
 *
 *   * tool results are a *user* turn, not a role of their own
 *   * consecutive blocks of one role are one turn, so a text answer and the
 *     tool calls that followed it merge, and a batch of results merges
 *   * the conversation starts with the user
 *
 * So this is a fold rather than a map.
 */
export function toMessages(items) {
  let out = [];

  const put = (role, block) => {
    if (out.length && out[out.length - 1].role === role) {
      out[out.length - 1].content.push(block);
    } else {
      out.push({ role, content: [block] });
    }
  };

  for (const item of items || []) {
    if (item.type === 'message') {
      const role = item.role === 'assistant' ? 'assistant' : 'user';
      for (const part of item.content || []) {
        if (part.text) put(role, { type: 'text', text: part.text });
      }
    } else if (item.type === 'function_call') {
      let args = {};
      try {
        const parsed = JSON.parse(item.arguments || '{}');
        if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) args = parsed;
      } catch {
        args = {};
      }
      put('assistant', {
        type: 'tool_use', id: item.call_id || '', name: item.name || '', input: args,
      });
    } else if (item.type === 'function_call_output') {
      put('user', {
        type: 'tool_result',
        tool_use_id: item.call_id || '',
        content: String(item.output || ''),
      });
    }
  }

  // An assistant turn cannot be first and an empty turn cannot be sent at all.
  // Both happen to a replayed log -- a campaign whose first event is a handover
  // note, say -- and both are a 400 rather than a bad answer.
  out = out.filter((turn) => turn.content.length);
  while (out.length && out[0].role === 'assistant') out.shift();
  // Results lead their turn, or the request is refused -- and a person who said
  // something while a tool was running put their words first. The sort is
  // stable, so the rest keeps its order.
  const late = (block) => (block.type === 'tool_result' ? 0 : 1);
  for (const turn of out) {
    if (turn.role === 'user') turn.content.sort((a, b) => late(a) - late(b));
  }
  return out;
}

function readUsage(usage) {
  return {
    input: Number(usage.input_tokens || 0),
    output: Number(usage.output_tokens || 0),
    total: Number(usage.total_tokens || 0),
    cached: Number((usage.input_tokens_details || {}).cached_tokens || 0),
    reasoning: Number((usage.output_tokens_details || {}).reasoning_tokens || 0),
  };
}

function anthropicUsage(usage) {
  const read = Number(usage.cache_read_input_tokens || 0);
  const written = Number(usage.cache_creation_input_tokens || 0);
  const sent = Number(usage.input_tokens || 0) + read + written;
  const out = Number(usage.output_tokens || 0);
  const thought = Number((usage.output_tokens_details || {}).thinking_tokens || 0);
  return { input: sent, output: out, total: sent + out, cached: read, reasoning: thought };
}

function hostOf(url) {
  try {
    return new URL(url).host;
  } catch {
    return url;
  }
}

/** Back off, respecting the provider's own Retry-After when it sends one. */
function pause(attempt, retryAfter = null) {
  const asked = Number(retryAfter);
  const seconds = Number.isFinite(asked) && asked > 0
    ? Math.min(asked, 30)
    : Math.min(2 ** attempt, 8) * (0.7 + Math.random() * 0.6);
  return new Promise((resolve) => { setTimeout(resolve, seconds * 1000); });
}

/**
 * The provider the chosen model belongs to.
 *
 * One door, so nothing above has to know there are two: the model name decides,
 * and both classes answer to the same handful of methods.
 */
export function buildModel(settings, key = '') {
  const built = settings instanceof Settings ? settings : new Settings(settings);
  return built.provider === 'anthropic'
    ? new AnthropicModel(built, key)
    : new Model(built, key);
}

/* ----------------------------------------------------------------- transcript */

export function userMessage(text) {
  return { type: 'message', role: 'user', content: [{ type: 'input_text', text: String(text) }] };
}

export function assistantMessage(text) {
  return {
    type: 'message', role: 'assistant', content: [{ type: 'output_text', text: String(text) }],
  };
}

export function functionCall(callId, name, args) {
  return { type: 'function_call', call_id: callId, name, arguments: args };
}

export function functionOutput(callId, output) {
  return { type: 'function_call_output', call_id: callId, output: String(output) };
}
