// The browser agent, behind the same routes the server one serves.
//
// `app.js` already knows how to drive an agent: it GETs `agent`, POSTs
// `agent/{id}/decide`, polls `agent/{id}?since=N`. That code is good and the
// panel is built on it, so rather than teach the app a second way of talking
// to a second agent, the second agent answers the first one's routes.
//
// So this is a router with no network under it. It returns things shaped like
// a `Response` -- `ok`, `status`, `json()`, `text()` -- because that is what
// the callers read, and the swap in app.js is then one object:
//
//     this.agentApi = serverHasAgent ? api : browserRoutes(browserAgent)
//
// Everything downstream, including every error path and the polling, is
// unchanged. A campaign looks the same to the panel whichever agent made it,
// which is the property worth paying for: there is one Agent tab, not two.

const ROUTES = [
  ['GET', /^agent$/, 'status'],
  ['POST', /^agent$/, 'start'],
  ['POST', /^agent\/check$/, 'check'],
  ['POST', /^agent\/model$/, 'model'],
  ['POST', /^agent\/effort$/, 'effort'],
  ['GET', /^agent\/([0-9a-f]{8,32})$/, 'campaign'],
  ['POST', /^agent\/([0-9a-f]{8,32})\/message$/, 'message'],
  ['POST', /^agent\/([0-9a-f]{8,32})\/decide$/, 'decide'],
  ['POST', /^agent\/([0-9a-f]{8,32})\/scene$/, 'scene'],
  ['POST', /^agent\/([0-9a-f]{8,32})\/cancel$/, 'cancel'],
  ['POST', /^agent\/([0-9a-f]{8,32})\/delete$/, 'remove'],
  ['GET', /^agent\/([0-9a-f]{8,32})\/artifacts\/(.+)$/, 'artifact'],
  ['GET', /^agent\/([0-9a-f]{8,32})\/files\/(.+)$/, 'file'],
];

function reply(status, payload) {
  const text = typeof payload === 'string' ? payload : JSON.stringify(payload);
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: new Map([['Content-Type',
                       typeof payload === 'string' ? 'chemical/x-pdb' : 'application/json']]),
    async json() { return typeof payload === 'string' ? {} : payload; },
    async text() { return text; },
  };
}

export function browserRoutes(agent) {
  const handlers = {
    async status() { return reply(200, await agent.status()); },

    async check() { return reply(200, await agent.check()); },

    async model(_params, body) { return reply(200, await agent.setModel(body.model)); },

    async effort(_params, body) { return reply(200, await agent.setEffort(body.effort)); },

    async start(_params, body) {
      const campaign = await agent.start(body.goal, {
        budget: body.budget || null,
        autoApprove: Boolean(body.auto_approve),
        scene: body.scene || null,
        structures: body.structures || null,
      });
      return reply(200, campaign.toDict());
    },

    async campaign([id], _body, query) {
      const found = await agent.get(id);
      if (!found) return reply(404, { error: `no campaign ${id}` });
      const since = Number(query.get('since') || 0);
      return reply(200, { ...found.toDict(), log: await found.events(since) });
    },

    async message([id], body) {
      const found = await agent.get(id);
      if (!found) return reply(404, { error: `no campaign ${id}` });
      return reply(200, (await agent.message(found, body.text)).toDict());
    },

    async decide([id], body) {
      const found = await agent.get(id);
      if (!found) return reply(404, { error: `no campaign ${id}` });
      // One route, two decisions -- the server's does the same, because the
      // panel's two buttons both answer "this campaign has stopped".
      if (body.budget) {
        return reply(200, (await agent.raiseBudget(found, body.budget)).toDict());
      }
      return reply(200,
                   (await agent.decide(found, Boolean(body.approve), body.why || '')).toDict());
    },

    async scene([id], body) {
      const found = await agent.get(id);
      if (!found) return reply(404, { error: `no campaign ${id}` });
      return reply(200, (await agent.watchScene(found, body.scene, body.structures)).toDict());
    },

    async cancel([id]) {
      const found = await agent.get(id);
      if (!found) return reply(404, { error: `no campaign ${id}` });
      return reply(200, (await agent.cancel(found)).toDict());
    },

    async remove([id]) {
      const found = await agent.get(id);
      if (!found) return reply(404, { error: `no campaign ${id}` });
      return reply(200, await agent.delete(found));
    },

    async artifact([id, file]) {
      const found = await agent.get(id);
      const text = found && await found.readArtifact(decodeURIComponent(file));
      if (text === null || text === undefined) {
        return reply(404, { error: `no artifact ${file}` });
      }
      return reply(200, text);
    },

    async file([id, file]) {
      const found = await agent.get(id);
      const text = found && await found.readFile(decodeURIComponent(file));
      if (text === null || text === undefined) return reply(404, { error: `no file ${file}` });
      return reply(200, text);
    },
  };

  async function request(method, path, body = undefined) {
    const [clean, search = ''] = String(path).replace(/^\/+/, '').split('?');
    const query = new URLSearchParams(search);
    for (const [verb, pattern, handler] of ROUTES) {
      if (verb !== method) continue;
      const found = pattern.exec(clean);
      if (!found) continue;
      try {
        return await handlers[handler](found.slice(1), body || {}, query);
      } catch (error) {
        // Shaped like the server's refusals, so the panel's error handling is
        // the same code path. A bug in here reads as a 500, which is honest.
        return reply(400, { error: error.message });
      }
    }
    return reply(404, { error: `the browser agent has no route ${method} ${clean}` });
  }

  return {
    browser: true,
    get: (path) => request('GET', path),
    post: (path, body) => request('POST', path, body),
    request: (path, options = {}) => request(options.method || 'GET', path,
                                             options.body ? JSON.parse(options.body) : undefined),
  };
}
