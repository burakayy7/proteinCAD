// The viewer's core, as a subprocess.
//
// The agent on the server is Python and the scene model is JavaScript, which is
// the gap docs/ai-agent.md calls the one that gets underestimated. This is the
// recommended way across: `web/src/core/`, `web/src/io/` and `web/src/design/`
// never import three.js and never import api.js, so they run in node unchanged
// -- which `node tools/check.mjs` has relied on all along.
//
//     echo '{"action":"summary","structure":{"text":"..."}}' \
//         | node tools/agent_core.mjs
//
// One JSON request on stdin, one JSON reply on stdout, one action per run.
// Process startup is tens of milliseconds against minutes of GPU, and a crash
// in here cannot take the server with it.
//
// The actions themselves are NOT here. They are in `web/src/agent/core.js`,
// because the agent in the browser needs the same ones and cannot spawn a
// process to get them. This file is the node half: stdin, stdout, exit codes,
// and the one thing a browser does differently -- reading a density map off
// local disk, which needs `node:fs` and has no browser equivalent.
//
// The reply is always an object. `{"error": "..."}` with a non-zero exit is a
// refusal the caller can show a person; anything on stderr is a bug.

import { createReadStream } from 'node:fs';
import { createGunzip } from 'node:zlib';
import { ACTIONS, Fault } from '../web/src/agent/core.js';
import { Ccp4Reader } from '../web/src/io/ccp4.js';
import { DensityMap } from '../web/src/core/density.js';

/**
 * Read a map off disk, which is the half of `density` that cannot be shared.
 *
 * Streamed rather than slurped: a deposited map is tens of megabytes once it
 * is decompressed, and `Ccp4Reader` is built to be fed in chunks. The browser
 * does the same thing through `readCCP4Stream`, over a fetch instead of a file.
 */
async function readMapFile(path) {
  const reader = new Ccp4Reader();
  let stream = createReadStream(path);
  if (/\.(gz|gzip)$/i.test(path)) stream = stream.pipe(createGunzip());
  try {
    for await (const chunk of stream) reader.push(chunk);
  } catch (error) {
    throw new Fault(`could not read ${path}: ${error.message}`);
  }
  return reader.finish();
}

async function readStdin() {
  const chunks = [];
  for await (const chunk of process.stdin) chunks.push(chunk);
  return Buffer.concat(chunks).toString('utf8');
}

async function main() {
  const raw = await readStdin();
  let request;
  try {
    request = JSON.parse(raw || '{}');
  } catch (error) {
    throw new Fault(`the request is not JSON: ${error.message}`);
  }
  const name = String(request.action || '');
  const action = ACTIONS[name];
  if (!action) {
    throw new Fault(`no action called ${JSON.stringify(request.action)}; `
      + `have ${Object.keys(ACTIONS).join(', ')}`);
  }
  // `density` is handed a grid rather than a path: see readMap in core.js.
  if (name === 'density') {
    const path = String(request.path || '');
    if (!path) throw new Fault('no map path was sent');
    request = { ...request, map: new DensityMap(await readMapFile(path),
                                                String(request.name || 'map')) };
  }
  // Awaited, because reading a map is a stream: every other action is
  // synchronous and awaiting a plain value is a no-op.
  process.stdout.write(JSON.stringify(await action(request)));
}

main().catch((error) => {
  // A Fault is the answer to a bad question and prints as JSON, because the
  // caller shows it to somebody. Anything else is this file's own bug, and the
  // stack belongs on stderr where a human will read it.
  if (error instanceof Fault) {
    process.stdout.write(JSON.stringify({ error: error.message }));
  } else {
    process.stdout.write(JSON.stringify({ error: `${error.name}: ${error.message}` }));
    process.stderr.write(`${error.stack}\n`);
  }
  process.exit(1);
});
