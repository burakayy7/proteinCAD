# proteinCAD

Standard library only: do not add a runtime dependency without asking.
`docs/status.md` records what has actually run. This repository is public.

## Campaign memory

What earlier sessions learned lives in `campaigns/<id>/`. Do all four steps.

1. **At session start,** run `./campaign brief -c <id>` (list `campaigns/` for
   ids). Read the brief, not `journal.jsonl`. For detail, use
   `./campaign query --goal <goal> --failed` (or `--tried`, `--best N`).

2. **Before submitting any design,** write the exact spec you are about to send,
   coordinates included, to a JSON file and run `./campaign dedupe spec.json`.
   - A row on stdout means this spec already ran. Use that result. If it ended
     in `error`, find out why before sending it again.
   - A stderr warning means it ran without a known code revision, so there is no
     result to rely on.
   - No output means no match.

3. **When a job finishes,** log it once, with the same spec. A cloud run logged
   without the worker's hash is recorded as `unrecorded` and never reaches the
   ledger, so wait for the result and include `outputs.worker`. For a local
   run, log it from the same checkout that ran it.

   ```sh
   echo '{"type":"run","tool":"submit_design","inputs":{"spec":{...}},"outputs":{"job_status":"done"},"verdict":"inconclusive"}' | ./campaign log -c <id>
   ```

   A finished job is not a passed design. Record a later judgement as a
   `verdict` record: `inputs.run` is the run's id, and numbers in `outputs` need
   a `scorer_version`. Never type in a `code_rev` you did not observe.

4. **At session end,** if you learned something, log a `lesson`: one imperative
   sentence in `outputs.text`, record ids or a path in `outputs.evidence`, and
   the sample size in `outputs.n`. Then rewrite the brief with
   `./campaign brief -c <id> --write < new-brief.md`. Rewrite it rather than
   appending: what we believe now, what failed and why, and open questions. It
   is capped at about 2000 tokens. If the write fails, cut it down.

## Website updates

Only when the owner asks you to log a change for the website, read `docs/site-updates.md`: it says
what belongs there and the format. Do not add entries on your own.
