// Keeping the job list true.
//
// The list used to be polled only after the Design panel had sent a job itself.
// Anything sent another way -- by Bob, by the server's agent, from another tab,
// or from this tab before a reload -- never appeared, so a twenty-minute run
// looked like nothing happening. The server is the one place that knows about
// all of those, so the page asks it for as long as it is open.

export const isBusy = (job) => job.status === 'queued' || job.status === 'running';

// A laptop answers for nothing; a hosted poll is a Lambda call. The clock on
// screen ticks by itself, so neither has to ask more often than this.
export const WATCH_MS = { busyLocal: 1500, busyHosted: 4000, idle: 10000 };

/**
 * `refresh` fetches the list and answers with the HTTP status, 0 if there was
 * none. Everything else is asked each time, because all of it changes.
 */
export function createJobWatch({
  refresh, jobs, hosted, worthAsking, hidden,
  setTimer = (fn, ms) => setTimeout(fn, ms), clearTimer = (id) => clearTimeout(id),
}) {
  let timer = null;
  let over = false;

  // One pending timer at most, however many callers ask. Two chains would
  // double every request for the rest of the session.
  const schedule = (ms) => {
    clearTimer(timer);
    if (!over) timer = setTimer(tick, ms);
  };

  const tick = async () => {
    const busy = jobs().some(isBusy);
    // A tab nobody is looking at, with nothing running, has no reason to ask.
    if (worthAsking() && (busy || !hidden())) {
      // A static page with no API behind it. Nothing here will change.
      if (await refresh() === 404) { over = true; return; }
    }
    schedule(jobs().some(isBusy)
      ? (hosted() ? WATCH_MS.busyHosted : WATCH_MS.busyLocal)
      : WATCH_MS.idle);
  };

  return {
    /** Ask after `ms`, at once by default. Also restarts a watch that gave up. */
    soon(ms = 0) { over = false; schedule(ms); },
    stop() { over = true; clearTimer(timer); },
  };
}
