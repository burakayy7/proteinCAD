// Where the visitor's API key rests, and what it is never allowed to touch.
//
// On a laptop the key is a file the owner of the machine put there and the
// server reads. On the website there is no such file and no such owner: the
// page belongs to whoever opened it, and the key is theirs. So it is typed in,
// and it is kept where they choose.
//
// THE ONE RULE
//
// The key is used in exactly one place: the Authorization header of a request
// to the provider the model name names. It is never put in a URL or a query
// string, never written into a campaign record, never included in an event,
// and never printed. `tools/check_agent.mjs` asserts the last few of those
// against a real campaign record rather than trusting this comment.
//
// THE ONE EXCEPTION, ADDED 19 DECEMBER 2026
//
// It used to be added that the key never went to proteinCAD's own API either,
// and that there was no route that took one. That is no longer true, on
// purpose: a key typed on one laptop was gone on the next, and gone from this
// one when the tab closed. If you are signed in, you may ask for it to be kept
// with your account, which means three routes under /account, named in
// hosted.js and nowhere else, and nothing more. The
// server seals it with KMS, for that one account, and only the one function
// that serves those routes can open it (see `deploy/aws/cdk` and
// `tools/check_stack.py`). Model calls are unchanged: the browser still sends
// the key to the provider itself, and no proteinCAD server sits between the
// page and the provider. What this route holds is the key, encrypted, and
// nothing derived from use. (Campaigns, which do hold what was asked and
// answered, are kept by sync.js, by a different route and a different table.)
//
// WHERE IT RESTS
//
// Three choices, and the cautious one is the default whenever there is no
// account to keep it with:
//
//   this tab only   sessionStorage. Gone when the tab closes, which is the
//                   right default for a key on a machine that may be shared.
//   this browser    localStorage, if the person asks for it. Survives a
//                   reload and a reboot; still never leaves the origin.
//   my account      the server, sealed. Survives everything, and follows the
//                   person to any laptop they sign in on. Offered only while
//                   signed in to a deployment that has the routes.
//
// The first two are per-origin, so a key stored by adumbra.burakayy.com is
// not readable by any other site. Neither is encryption, and the panel says
// so rather than implying a safety it does not have: anyone who can run
// scripts on this origin, or who has the machine unlocked, can read it. The
// account copy is encrypted at rest, but the page needs the plain key to make
// a call, so a copy of it is in memory here once it has been fetched. The
// honest mitigation is the one the provider offers -- a key scoped and
// budgeted for this, which can be revoked in a click -- and the panel links to
// that page.
//
// The account is reached through a client that is handed in (`attach`), not
// imported, so this file stays free of the network and runs in plain node.

const KEY_PREFIX = 'proteincad.agent.key.';
const WHERE = 'proteincad.agent.key.where';

const SESSION = 'session';
const DEVICE = 'device';
const ACCOUNT = 'account';

// The account's copy, in memory only. `client` is what talks to the server,
// `keys` is what it last said, and `problem` is why it could not, if it could
// not. Null when nobody is signed in, or the deployment has nowhere to keep
// keys: every function below then behaves exactly as it did before.
let account = null;

function store(where) {
  try {
    return where === DEVICE ? window.localStorage : window.sessionStorage;
  } catch {
    // Private windows and blocked site data both throw on access, not on use.
    return null;
  }
}

function read(where, provider) {
  const box = store(where);
  if (!box) return '';
  try {
    return box.getItem(KEY_PREFIX + provider) || '';
  } catch {
    return '';
  }
}

/** Where the person last chose to keep a key. Session unless they said so. */
export function keptWhere() {
  try {
    const chosen = window.localStorage.getItem(WHERE);
    return chosen === DEVICE || chosen === ACCOUNT ? chosen : SESSION;
  } catch {
    return SESSION;
  }
}

/**
 * Where the key in use actually came from, which is not always where the person
 * last chose: a key kept with the account on another laptop is in use here
 * without having been chosen here. Empty when there is no key.
 */
export function whereIs(provider) {
  if (read(SESSION, provider)) return SESSION;
  if (account && account.keys[provider]) return ACCOUNT;
  if (read(DEVICE, provider)) return DEVICE;
  return '';
}

/**
 * The key for one provider. Empty if there is none.
 *
 * This tab first, because it is the one thing the person typed here and now.
 * Then the account, which is the source of truth for everything signed-in; and
 * only then this browser, because a copy left on a device is the one most
 * likely to be a key that has since been replaced elsewhere.
 */
export function keyFor(provider) {
  return read(SESSION, provider)
    || (account && account.keys[provider] && account.keys[provider].key)
    || read(DEVICE, provider);
}

/** Is there a key for this provider at all? For the panel, without reading it. */
export function hasKey(provider) {
  return Boolean(keyFor(provider));
}

/**
 * Keep a key, in one place and not the other.
 *
 * Written to the chosen store and removed from the other, so "this tab only"
 * after "this browser" actually forgets the device copy rather than leaving
 * one behind that outlives the choice.
 */
export function setKey(provider, key, where = SESSION) {
  const value = String(key || '').trim();
  const chosen = where === DEVICE ? DEVICE : SESSION;
  const other = chosen === DEVICE ? SESSION : DEVICE;
  for (const [place, keep] of [[chosen, true], [other, false]]) {
    const box = store(place);
    if (!box) continue;
    try {
      if (keep && value) box.setItem(KEY_PREFIX + provider, value);
      else box.removeItem(KEY_PREFIX + provider);
    } catch {
      // Quota or a blocked store. The key still works for this session,
      // because the model holds it; it just will not be remembered.
    }
  }
  try {
    window.localStorage.setItem(WHERE, chosen);
  } catch {
    // Same again: a preference that cannot be written is not worth failing on.
  }
  return value;
}

/** Forget a key on this device. `forgetKey` is the one that also reaches the account. */
export function forget(provider) {
  for (const place of [SESSION, DEVICE]) {
    const box = store(place);
    if (!box) continue;
    try {
      box.removeItem(KEY_PREFIX + provider);
    } catch {
      // Nothing to do; it is already unreachable.
    }
  }
}

/* ------------------------------------------------------------ the account */

/**
 * Start keeping keys with the signed-in account, through `client`.
 *
 * `client` has three async methods, all of which throw an Error whose message
 * is fit to show: `load()` -> `{ keys: { provider: { key, saved } } }`,
 * `save(provider, key)` and `remove(provider)`. Nothing is fetched here; call
 * `sync` for that, so a caller can decide when a network wait is acceptable.
 */
export function attach(client) {
  account = { client, keys: {}, loaded: false, problem: '' };
}

/** Stop, and drop every key that came from the account. What sign-out does. */
export function detach() {
  account = null;
}

/**
 * Ask the account what it holds.
 *
 * Never throws: an account that cannot be reached must leave the page working
 * on whatever keys this device has, and say why in `problem` instead. A
 * deployment that predates the routes lands here too, which is the reason it
 * has to be survivable.
 */
export async function sync() {
  if (!account) return accountState();
  try {
    const found = await account.client.load();
    account.keys = {};
    for (const [provider, entry] of Object.entries((found && found.keys) || {})) {
      if (entry && entry.key) account.keys[provider] = { key: entry.key, saved: entry.saved || 0 };
    }
    account.loaded = true;
    account.problem = '';
    const unreadable = Object.keys((found && found.problems) || {});
    if (unreadable.length) {
      account.problem = `your account holds a key for ${unreadable.join(' and ')} that could not `
        + 'be opened. Paste it again to replace it.';
    }
  } catch (error) {
    account.loaded = false;
    account.problem = String((error && error.message) || error);
  }
  return accountState();
}

/** What the panel needs to know about the account, and never a key. */
export function accountState() {
  if (!account) return { attached: false, loaded: false, problem: '', saved: {} };
  const saved = {};
  for (const [provider, entry] of Object.entries(account.keys)) saved[provider] = entry.saved;
  return { attached: true, loaded: account.loaded, problem: account.problem, saved };
}

function clearLocal(provider) {
  for (const place of [SESSION, DEVICE]) {
    const box = store(place);
    if (!box) continue;
    try { box.removeItem(KEY_PREFIX + provider); } catch { /* already unreachable */ }
  }
}

/**
 * Keep a key where the person chose, and say where it ended up.
 *
 * Returns `{ where, problem }`. Asking for the account when there is no
 * account to ask, or when the server refuses, is not an exception: the key is
 * still good for this tab, so it is kept there and `problem` says in words
 * that it is not where they wanted it. A key that was typed, accepted by the
 * provider and then dropped because a save failed would be worse than either.
 */
export async function saveKey(provider, key, where = SESSION) {
  const value = String(key || '').trim();
  if (where !== ACCOUNT) {
    setKey(provider, value, where);
    return { where: where === DEVICE ? DEVICE : SESSION, problem: '' };
  }
  if (!account) {
    setKey(provider, value, SESSION);
    return {
      where: SESSION,
      problem: 'there is no account to keep it with here, so it is held for this tab only',
    };
  }
  try {
    await account.client.save(provider, value);
  } catch (error) {
    setKey(provider, value, SESSION);
    return {
      where: SESSION,
      problem: `it could not be kept with your account (${(error && error.message) || error}). `
        + 'It is held for this tab only: it works now and is gone when the tab closes.',
    };
  }
  account.keys[provider] = { key: value, saved: Date.now() / 1000 };
  // Nothing on this device may shadow it, or outlive a later change to it.
  clearLocal(provider);
  try { window.localStorage.setItem(WHERE, ACCOUNT); } catch { /* a preference */ }
  return { where: ACCOUNT, problem: '' };
}

/** Is there a key on this device that the account does not have yet? */
export function movable(provider) {
  return Boolean(account && account.loaded && !account.keys[provider]
    && (read(SESSION, provider) || read(DEVICE, provider)));
}

/** Move the key on this device to the account, on request and never otherwise. */
export async function promote(provider) {
  const value = read(SESSION, provider) || read(DEVICE, provider);
  if (!value) return { where: whereIs(provider), problem: 'there is no key on this device to move' };
  return saveKey(provider, value, ACCOUNT);
}

/**
 * Forget a key on this device and, if signed in, on the account.
 *
 * The device copy goes first and regardless: asking to forget a key must not
 * leave it usable here because the server was slow. If the account's copy
 * cannot be removed, `problem` says so, because "forgotten" would be untrue.
 */
export async function forgetKey(provider) {
  forget(provider);
  if (!account) return { problem: '' };
  try {
    await account.client.remove(provider);
    delete account.keys[provider];
  } catch (error) {
    return {
      problem: `it is forgotten on this device, but could not be removed from your account `
        + `(${(error && error.message) || error}). Try again, or it will come back on the next sign-in.`,
    };
  }
  return { problem: '' };
}

/**
 * Enough of a key to recognise it by, and not enough to use.
 *
 * Shown so a person can tell which key is loaded without the whole thing
 * being on screen over their shoulder or in a screenshot.
 */
export function fingerprint(key) {
  const value = String(key || '');
  if (!value) return '';
  if (value.length <= 12) return `${value.slice(0, 2)}…`;
  return `${value.slice(0, 6)}…${value.slice(-4)}`;
}

/** Does this look like a key for that provider? A typo check, not a check. */
export function looksRight(provider, key) {
  const value = String(key || '').trim();
  if (!value) return 'paste a key first';
  if (/\s/.test(value)) return 'that has a space in it — keys do not';
  if (provider === 'anthropic' && !value.startsWith('sk-ant-')) {
    return 'an Anthropic key starts with sk-ant-. This looks like a key for something else.';
  }
  // Both providers' keys start `sk-`, so the other one has to be ruled out by
  // name: without this an Anthropic key pasted into the OpenAI box was kept as
  // an OpenAI key and sent to OpenAI.
  if (provider === 'openai' && value.startsWith('sk-ant-')) {
    return 'that is an Anthropic key. Choose Claude under Provider, then paste it there.';
  }
  if (provider === 'openai' && !value.startsWith('sk-')) {
    return 'an OpenAI key starts with sk-. This looks like a key for something else.';
  }
  return '';
}

export { ACCOUNT, DEVICE, SESSION };
