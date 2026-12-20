// The agent's half of the hosted API.
//
// `tools.js` never calls `fetch` against proteinCAD itself; it calls these.
// Two reasons. The tools can then be driven in node against a stand-in, which
// is what `tools/check_agent.mjs` does and the only way to test a loop whose
// real version costs money per turn. And the routes stay in one place, so
// what the hosted agent can reach is a list somebody can read rather than
// something to grep for.
//
// Every call goes through `api.request`, which attaches the Cognito bearer
// token. So the agent is the signed-in person: the same quotas, the same
// daily caps, the same ownership checks the Design panel gets. An agent that
// could spend more than its user could would be a hole, and this is why there
// is not one -- not a policy written here, but the absence of any other path.

import * as api from '../api.js';

async function body(response, what) {
  let detail = {};
  try {
    detail = await response.json();
  } catch {
    detail = {};
  }
  if (!response.ok) {
    const said = detail.error || `the API returned ${response.status}`;
    // 429 is the quota, and the quota message is the useful one: it says what
    // ran out and when it resets. Passed through unchanged.
    throw new Error(`${what}: ${said}`);
  }
  return detail;
}

/**
 * One job, and a refusal that says what a job id looks like when it was not one.
 *
 * The tools used to declare `job` an integer, which is true of a copy running on
 * somebody's computer and false of the hosted site, where ids are 32 characters
 * long -- so a model that had just been handed two of them wrote `job: 1`, and
 * the answer was "no job 1", which names nothing to do next. The API's own words
 * are kept; what is added is the one fact that was missing.
 */
async function readJob(jobId) {
  try {
    return await body(await api.get(`jobs/${jobId}`), `reading job ${jobId}`);
  } catch (error) {
    const said = String((error && error.message) || '');
    if (/no job/i.test(said) && !/^[0-9a-f]{32}$/i.test(String(jobId))) {
      throw new Error(`${said}. \`${jobId}\` is not shaped like a job id here: they are 32 `
        + 'characters, like 305b87db358b46c186e58417452b512d, and are returned by '
        + '`submit_design` and shown by `list_jobs`. Copy one exactly; a small number is a '
        + 'job on a copy running on somebody\'s computer, not on this site.');
    }
    throw error;
  }
}

/**
 * Keys kept with the signed-in account: the client `key.js` is handed.
 *
 * Kept out of `hostedApi` because it is not the agent's to call. Nothing in
 * `tools.js` can reach it, so no tool, and so no prompt, can read or change a
 * key; only the panel and the loop's own startup do, through `key.js`.
 *
 * A deployment older than these routes answers with an unknown-path rejection
 * that API Gateway sends without a CORS header, which the browser reports as a
 * network failure and nothing more. `load` therefore throws for any failure and
 * leaves it to `key.js` to turn that into "keep using this device's keys, and
 * say so", which is the only thing that is safe to do either way.
 */
async function said(response, what) {
  let detail = {};
  try { detail = await response.json(); } catch { detail = {}; }
  if (!response.ok) {
    const failure = new Error(detail.error || `${what}: the API returned ${response.status}`);
    failure.status = response.status;
    throw failure;
  }
  return detail;
}

export function accountKeys() {
  return {
    async load() {
      return said(await api.get('account/keys'), 'reading the keys kept for your account');
    },
    async save(provider, key) {
      return said(await api.post(`account/keys/${provider}`, { key }),
                  'keeping the key with your account');
    },
    async remove(provider) {
      return said(await api.post(`account/keys/${provider}/delete`, {}),
                  'removing the key from your account');
    },
  };
}

/**
 * Campaigns and settings kept with the account: the client `sync.js` is handed.
 *
 * The bytes of a campaign do not come through here. `tickets` returns a signed
 * form for each object and `sync.js` posts to S3 with it; this is only the
 * small JSON that says what is there. Like `accountKeys`, nothing in the
 * agent's tools can reach it.
 */
export function accountCampaigns() {
  const at = (id) => `account/campaigns/${id}`;
  return {
    async index() {
      return said(await api.get('account/campaigns'), 'listing the campaigns kept for your account');
    },
    async tickets(id, objects) {
      return said(await api.post(`${at(id)}/tickets`, { objects }), 'asking to save a campaign');
    },
    async commit(id, row) {
      return said(await api.post(`${at(id)}/commit`, row), 'finishing saving a campaign');
    },
    async manifest(id) {
      return said(await api.get(at(id)), 'reading a campaign kept for your account');
    },
    async remove(id) {
      return said(await api.post(`${at(id)}/delete`, {}), 'removing a campaign from your account');
    },
    async prefs() {
      return said(await api.get('account/prefs'), 'reading the settings kept for your account');
    },
    async savePrefs(values) {
      return said(await api.post('account/prefs/save', { values }),
                  'keeping your settings with your account');
    },
  };
}

/** Is there an account at all: a deployment with a sign-in, and somebody on it? */
export function accountReachable() {
  return api.guarded() && api.auth.signedIn();
}

/** Whose account, or '' when there is none. Keys are fetched once per person, not per token. */
export function accountSubject() {
  return accountReachable() ? api.auth.subject() : '';
}

/** Called when somebody signs in or out, so a signed-out page drops the account's keys. */
export function onAccountChange(handler) {
  return api.auth.onChange(handler);
}

export function hostedApi() {
  return {
    hosted: true,

    async designOptions() {
      return body(await api.get('design/options'), 'reading the design catalogue');
    },

    async validate(spec) {
      return body(await api.post('design/validate', spec), 'checking the spec');
    },

    async submit(spec) {
      return body(await api.post('design', spec), 'submitting the design');
    },

    async fold(payload) {
      return body(await api.post('fold', payload), 'submitting the sequence design');
    },

    async foldJob(jobId, index, settings) {
      return body(await api.post(`jobs/${jobId}/designs/${index}/fold`, settings),
                  'submitting the fold');
    },

    async complex(jobId, index) {
      return body(await api.get(`jobs/${jobId}/designs/${index}/complex`),
                  'assembling the complex');
    },

    async placer(payload) {
      return body(await api.post('placer', payload), 'submitting the site score');
    },

    async placerJob(jobId, index, settings) {
      return body(await api.post(`jobs/${jobId}/designs/${index}/placer`, settings),
                  'submitting the site score');
    },

    async predict(payload) {
      return body(await api.post('predict', payload), 'submitting the prediction');
    },

    async predictJob(jobId, index, settings) {
      return body(await api.post(`jobs/${jobId}/designs/${index}/predict`, settings),
                  'submitting the prediction');
    },

    async predictOptions() {
      return body(await api.get('predict/options'), 'reading what a prediction can be asked');
    },

    async dock(payload) {
      return body(await api.post('dock', payload), 'submitting the dock');
    },

    async dockValidate(payload) {
      return body(await api.post('dock/validate', payload), 'checking the dock');
    },

    async dockOptions() {
      return body(await api.get('dock/options'), 'reading what can be docked');
    },

    async placerOptions() {
      return body(await api.get('placer/options'), 'reading the PLACER catalogue');
    },

    async job(jobId) {
      return readJob(jobId);
    },

    async jobs(limit) {
      const found = await body(await api.get(`jobs?limit=${limit}`), 'listing jobs');
      return found.jobs || [];
    },

    /**
     * How much GPU this account may still spend today.
     *
     * Read before a campaign starts, because the agent's own budget and the
     * server's quota are different numbers enforced in different places, and
     * the campaign default (12 GPU jobs) is larger than a guest's whole day.
     * Without this the agent plans twelve runs, gets a 429 on the third, and
     * the person watching sees a campaign fail for a reason that was knowable
     * before it began.
     */
    async quota() {
      const found = await body(await api.get('jobs?limit=1'), 'reading your allowance');
      return found.quota || null;
    },

    async cancel(jobId) {
      return body(await api.post(`jobs/${jobId}/cancel`, {}), `cancelling job ${jobId}`);
    },

    /**
     * A design's coordinates.
     *
     * Two hops, because the API hands out a signed link rather than the file:
     * a large design would cross the Lambda response limit and cost a second
     * copy of every byte. The link is short-lived and fetched immediately.
     */
    async designText(jobId, index) {
      const link = await body(await api.get(`jobs/${jobId}/designs/${index}`),
                              `reading design ${index} of job ${jobId}`);
      if (!link.url) throw new Error(`design ${index} of job ${jobId} was never stored`);
      const response = await fetch(link.url);
      if (!response.ok) {
        throw new Error(`the download link for design ${index} returned ${response.status}`);
      }
      return response.text();
    },

    async gpu() {
      return body(await api.get('machine'), 'reading the GPU state');
    },

    /**
     * Start a machine. The instance type is the whole of the choice: naming a
     * cardless one asks for the cardless fleet, which is why there is no
     * second route and nothing for the agent to keep in step.
     *
     * Used only for the CPU machine. Starting the shared card is still not
     * something a signed-in agent may do by hand -- see NO_CONTROLS -- and
     * this route refuses nothing, so that rule lives in tools.js where the
     * reason can be given.
     */
    async startMachine(type) {
      return body(await api.post('machine/start', type ? { type } : undefined),
                  'starting the machine');
    },
  };
}

/**
 * The same surface, against a local `python3 -m proteincad`.
 *
 * Here so the browser agent can be used on a laptop too -- against your own
 * GPU, with no Cognito and no quotas. The local server has the fold-from-file
 * and validate paths already, inside POST /api/design, so two of these are
 * shaped differently; the rest are the same routes under `api/`.
 */
export function localApi() {
  return {
    hosted: false,

    async designOptions() {
      return body(await api.get('design/options'), 'reading the design catalogue');
    },

    async validate(spec) {
      const response = await api.post('design/validate', spec);
      if (response.status === 404) {
        // An older local server. Saying so beats a dry run that silently
        // checks nothing.
        return { accepted: false,
                 error: 'this local server has no POST /api/design/validate, so a spec '
                   + 'cannot be checked without running it. Restart proteinCAD.' };
      }
      return body(response, 'checking the spec');
    },

    async submit(spec) {
      return body(await api.post('design', spec), 'submitting the design');
    },

    async fold(payload) {
      return body(await api.post('fold', payload), 'submitting the sequence design');
    },

    async foldJob(jobId, index, settings) {
      return body(await api.post(`jobs/${jobId}/designs/${index}/fold`, settings),
                  'submitting the fold');
    },

    async complex(jobId, index) {
      return body(await api.get(`jobs/${jobId}/designs/${index}/complex`),
                  'assembling the complex');
    },

    async placer(payload) {
      return body(await api.post('placer', payload), 'submitting the site score');
    },

    async placerJob(jobId, index, settings) {
      return body(await api.post(`jobs/${jobId}/designs/${index}/placer`, settings),
                  'submitting the site score');
    },

    async predict(payload) {
      return body(await api.post('predict', payload), 'submitting the prediction');
    },

    async predictJob(jobId, index, settings) {
      return body(await api.post(`jobs/${jobId}/designs/${index}/predict`, settings),
                  'submitting the prediction');
    },

    async predictOptions() {
      return body(await api.get('predict/options'), 'reading what a prediction can be asked');
    },

    async dock(payload) {
      return body(await api.post('dock', payload), 'submitting the dock');
    },

    async dockValidate(payload) {
      return body(await api.post('dock/validate', payload), 'checking the dock');
    },

    async dockOptions() {
      return body(await api.get('dock/options'), 'reading what can be docked');
    },

    async placerOptions() {
      return body(await api.get('placer/options'), 'reading the PLACER catalogue');
    },

    async job(jobId) {
      return readJob(jobId);
    },

    async jobs(limit) {
      const found = await body(await api.get(`jobs?limit=${limit}`), 'listing jobs');
      return found.jobs || [];
    },

    /** Your own machine has no daily allowance to read. */
    async quota() { return null; },

    async cancel(jobId) {
      return body(await api.post(`jobs/${jobId}/cancel`, {}), `cancelling job ${jobId}`);
    },

    async designText(jobId, index) {
      const response = await api.get(`jobs/${jobId}/designs/${index}`);
      if (!response.ok) throw new Error(`reading design ${index}: ${response.status}`);
      const type = response.headers.get('Content-Type') || '';
      if (type.includes('json')) {
        const link = await response.json();
        const file = await fetch(link.url);
        return file.text();
      }
      return response.text();
    },

    async gpu() {
      return body(await api.get('gpu'), 'reading the GPU state');
    },

    /** A local copy has one machine and no fleets; `cpu_start` says so. */
    async startMachine() {
      throw new Error('a local proteinCAD has no machine fleets to start from');
    },
  };
}
