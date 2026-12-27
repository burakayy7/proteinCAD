---
name: ship-proteincad
description: Use whenever a change touches web/, proteincad/*.py, deploy/ or the worker, and at the end of any such change. Says which of the five kinds of change it is, which commands put it live, and what to tell the owner. They asked for these commands unprompted, every time.
---

# Ship a proteinCAD change

The owner's standing rule (asked again and again since October): **end every change with the commands that put it live, unasked, and say plainly whether it is live now.** "Suites pass, nothing pushed" leaves them to go and find the commands. About 18 of their 238 typed turns were "what do I run / is it live".

## 1. Classify every changed file

| Kind | Files | What puts it live |
| --- | --- | --- |
| web only | `web/**` | `tools/push-adumbra.sh`, then commit and push the sibling `../adumbra` repo |
| API (Lambda) | `proteincad/cloud_api.py` and what it imports | `cdk deploy` (below) |
| worker code | `proteincad/colab_worker.py`, `model_runner.py`, `deploy/aws/worker/**` | `cdk deploy` uploads the build context, then `build.sh core` (split machines) or `build.sh image` (classic), then a NEW machine |
| weights | engine checkpoints | `deploy/aws/worker/build.sh weights <engine>` |
| local only | `proteincad/*.py` the server runs, `tools/`, `docs/` | nothing reaches the site; commit only |

A split machine pulls the image named by `/proteincad/image-core`, rebuilt only by `build.sh core` (~10 min); `build.sh image` (~35 min) re-pins `/proteincad/image`, which a split machine never reads. Say which one applies. `deploy/aws/boot-mode.sh` shows the mode and flips it back.

## 2. The blocks, in order, copy-pasteable

```sh
# web only
cd ~/Documents/gitclones/proteinCAD && tools/push-adumbra.sh
cd ../adumbra && git add -A public/proteincad && git commit -m "..." && git push
```
```sh
# API or worker (the owner runs the login; it opens a browser)
aws sso login --profile proteincad
export AWS_PROFILE=proteincad            # build.sh shells out to plain `aws`
cd deploy/aws/cdk && . .venv/bin/activate && npx aws-cdk@2 deploy
../worker/build.sh core                  # or image / weights <engine>
```
The default AWS profile has a key with no secret: any command without the profile fails with "Partial credentials", which reads like a broken command. `cdk` is not installed globally.

## 3. Before you say "push"

- `diff -rq web ../adumbra/public/proteincad` and name what else is in it. The push script copies the WORKING TREE's `web/`, and the owner runs the commands the moment they are given: on 19 Dec an unfinished `sync.js` went live that way. **Keep `web/` degradable at every save**: a route or file the deployment lacks must make the page go quiet (404/501 = "not set up"), never error. `index.html` and `docs.html` always differ by two injected adumbra lines; that is not a change.
- `tools/push-adumbra.sh --check` changes nothing and runs the contract, the generated-file checks (`agent-tools.json`, `skills/index.json`) and `check.mjs`, `check_agent.mjs`.
- `web/config.json` makes the page call the deployed Lambda; open with `?local=1` to test local routes.
- To learn what the deployed API has, an unauthenticated GET is enough: 401 = the route exists, 404 = it does not. `curl` is not installed on this Mac; use python `urllib`.

## 4. Never

- Run the push, `cdk deploy` or `build.sh` yourself unless asked: they publish, or spend money.
- `git add -A` or `git commit -a`: `deploy/aws/cdk/cdk.json` is committed with `proteincad:owners` blank and the real address on disk; it shows as modified permanently. Check `git diff deploy/aws/cdk/cdk.json` before any commit and stage by file or hunk.
- Say "fixed" for the worker until a job on a fresh machine reports the new worker hash. A CodeBuild "SUCCEEDED" has meant "uploaded nothing"; check S3.

## 5. Say, in the first lines

Live now / needs you (which block) / not deployable from here. Then what was verified, where (local, hosted, live) and what was not.
