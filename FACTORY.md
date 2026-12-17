# DynaForge factory

DynaForge is a dark factory: a band of three coding-agent seats in Band Desktop
that turns one human dispatch into checked, committed software. The submitted
run is room "DynaForge run 5" (see `room.json`). It built all four stages of the
exposure service in one pass, with one human message and no steering.

## Seats

| Seat | Mandate | Harness | Model | Owns |
| --- | --- | --- | --- | --- |
| Planner | `mandates/planner.md` | Claude Code | claude-opus-5-5 | `PLAN.md`, work items, acceptance criteria, commits |
| Implementer (Engineer) | `mandates/implementer.md` | Claude Code | claude-opus-5-5 | application code, `HANDOFF.md` |
| Reviewer | `mandates/reviewer.md` | Claude Code | claude-opus-5-5 | `REVIEW.md`, pass/fail verdict |

The mandates are generic. They say how a seat works, not what the problem is.
The problem enters only through the dispatch message in the room.

## Stand up the factory

1. Install Band Desktop and add three seats to one room: Planner, Implementer,
   Reviewer. In Band Desktop, give each seat the Claude Code runtime and the
   same model. Wait until each seat shows Connected.
2. Give the seats one shared folder outside the result repository, for
   `PLAN.md`, `HANDOFF.md` and `REVIEW.md`, and an empty Git repository for the
   result. Start the seats with empty memory: no practice-run history.
3. Put the three generic mandates in the result repository (`mandates/`). Each
   starts with its `Harness:` and `Model:` lines.
4. Start the screen recorder, then send the dispatch message once, with a real
   `@Planner` mention. The dispatch names the workspace, the shared folder, the
   result repository, the spec files, and the check command. It also carries
   the credit and prompt rules (below). The human sends nothing else.
5. Watch only. The Planner starts the Implementer through `@handle` mentions.
   The Reviewer starts when the Implementer hands off. The Planner commits each
   stage after its isolated check passes.

The dispatch message used for run 5 is kept in the working notes at
`band-work/run5-dispatch.txt` (4812 characters, under the 5000-character room
limit). It is not part of the result repository.

## How a stage moves

Per stage N, the same loop:

1. **Planner** reads the spec and writes work items into `PLAN.md`: item id,
   goal in one sentence, files to read and change, the exact check command and
   the expected result, and what is out of scope. It posts `PLAN ready` and
   mentions the Implementer.
2. **Implementer** copies `stage-(N-1)/` to `stage-N/`, implements only the new
   spec, runs the stage check, writes `HANDOFF.md` with the real output and exit
   code, and mentions the Reviewer.
3. **Reviewer** reads the spec, `HANDOFF.md` and the changed code. It records
   defects with file, line and failing input in `REVIEW.md`, as `PLAN` directs.
   It does not edit code. On `FAIL` it mentions the Implementer; on `PASS` it
   reports the verdict.
4. **Planner** runs the isolated check (fresh image built from the stage's
   `Dockerfile`), then commits `stage N: ...` and posts the commit id.
   `stage-(N-1)/` is frozen: no later item may change it.

## Design choices and reasons

- **One dispatch message for the whole task.** The judged run allows no human
  input after the dispatch. The Planner splits the work and starts the next
  stage itself. This keeps autonomy visible in the room log.
- **Mandates stay generic.** The Factory score asks whether another team could
  point the mandates at a different problem. Problem details live in the
  dispatch and in `PLAN.md`, never in the mandates.
- **Precision and credit rules live in the dispatch, copied into `PLAN.md`.**
  Every seat must give exact paths and commands, one task per message, and no
  optional work. Vague prompts make the next seat guess and burn tokens. The
  rules also tell every seat to remember the shared, finite budget, finish the
  current item, and commit the last verified stage before it stops.
- **A defect hint for the known hard part.** The stage 3 spec has an open-ended
  search rule. Earlier runs showed it could take 29 s on a small input. The
  dispatch tells the Planner to bound the plan search with a short per-request
  time budget from the start, memoise candidate versions, and prune impossible
  targets. The Planner copied this into the stage-3 work item. This is process
  guidance in the task, not a change to the mandate.
- **Reviewer reads, checks evidence, and probes; it does not re-run the full
  harness.** The harness check takes 1 to 2 minutes per stage in Docker.
  Letting the Reviewer re-run it would double the time and cost for little
  gain. Instead the Reviewer reads the code against the spec, reads the
  harness report the Implementer wrote, and runs one small in-process probe on
  the disputed behaviour. This keeps a second pair of eyes on the code while
  the cost stays low.
- **Commit per stage after the isolated check passes.** A fresh container
  build proves the stage folder is complete on its own. Each stage gets its
  own commit, so the history traceable to the room shows progress.
- **The factory runs on the 3 Claude Code seats only.** OpenCode was tried as
  an extra provider but with no paid credit it gives 50 requests a day, and a
  Band seat has one runtime. It stayed outside the room.

## Failure handling and recovery

The room shows the factory's own failures. The table below lists the failures
during development of the factory and how we recovered. Details are in the
working notes `band-work/RUN-LOG.md`.

| When | What failed | Recovery |
| --- | --- | --- |
| Setup | BAND's Integrations page shows Claude Code as "Not working / not installed". | Harmless: Band starts the seat runtime itself. Runs 1 and 2 worked like this. |
| Run 1 | The first mandates were too specific (they described this problem). | Rewrote the three mandates to be generic before run 2. |
| Run 2 | `POST /_test/reset` with a non-string `team_id` returned 500 instead of 422. | Reviewer found it, failed the item, Implementer fixed it, Reviewer rechecked with its own probe and passed it. This is the loop working: build, check, review, fail, fix, recheck. |
| Run 2 | Isolated check could not build the harness image: `archive/tar: unknown file mode ?rwxr-xr-x`. | Cause: OneDrive cloud-only placeholder files. Recovery: pinned the files to disk with `attrib +P` and rewrote the two harness files with the same bytes (same sha256). |
| Run 2 | Isolated mode passed a Windows path with backslashes into a Linux container: `file or directory not found: challenges\exposure\test\stage_1`. | Local one-line tool fix in `kickoff/harness/cli.py` (use the POSIX form of the path). This is a local harness fix, not part of the submission. |
| Run 2 | After the environment blocker the Planner stopped the run, as the mandate says. | The room recording shows the stop. We started run 3 in a fresh room and a fresh result repository. |
| Run 3 | All seats hit Claude's 5-hour limit after stages 1 to 3 were committed (1 h 41 min). | Kept run 3 as evidence and a fallback. Started fresh again. |
| Run 4 | All seats hit the 5-hour limit at 1 h 17 min. Reviewer failed stage 3 on defect D2: the plan search had no time bound (29 s on one deployment). | Kept the archive. Added the D2 hint and the credit rules to the run 5 dispatch and `PLAN.md`. Run 5 then finished all four stages in 32 min 24 s. See "Credit control" below. |
| Extra providers | Antigravity failed to start its conversation (Windows bug). Gemini CLI is blocked for free personal accounts. Copilot CLI is a broken shim. OpenCode works but needs paid credit for more than 50 requests a day. | No extra spending. The submitted factory uses only the 3 Claude Code seats. |
| Wrap-up | `harness usage` crashed on a too-long Windows path in `~/.claude`, and counted 0 seat sessions for the workspace root. | Ran it on a short-path copy of the logs, pointed at the seats' working folder (`factory-workspace`). See "Measured time and use" below. |
| Wrap-up | The `Download` item in the Band console (web) stayed disabled, and a Save As dialog opened while the room still said "Loading transcript...". The CLI has no export command. | Cancelled the dialog, waited until the load ended, and used Band Desktop: room `⋮` menu → Download → Full transcript. Saved the file unchanged as `room.json`. `harness check` then reported `ok`: gates 1 and 2 and the mandate part of gate 4 pass. |

## Credit control: prompt tightening and measured use

Three seats share one Claude 5-hour window. Runs 3 and 4 hit that limit before
the work was done: run 3 stopped after 1 h 41 min with stages 1 to 3
committed, and run 4 stopped after 1 h 17 min with stage 3 open. We did not buy
more credit. We changed how the seats write to each other, so that each step
costs fewer tokens.

What changed for run 5, in the dispatch message and copied by the Planner into
`PLAN.md` under "Credit rules for all seats":

- **One precise work item per step.** Each item and each room message gives,
  in order: item id and one goal; exact files to read and to change; exact test
  command and expected result; what is out of scope; the one seat handle to
  mention. A vague prompt makes the next seat guess, and guessing burns
  tokens.
- **Short messages, no repeats.** No background, no restating the spec, no
  pasted code, no open questions. Never send the same facts twice, and never
  resend an item without a plan change.
- **Read only what the item names.** No repo scans, no web browsing, no
  re-reading a checked file, no re-running a passed check. One check at a time.
- **Smallest change.** No extra docs, comments, formatting, refactors or
  optional features. No new dependency unless the spec requires it.
- **Shared budget awareness.** Every seat knows the credit is a hard, shared
  limit. It finishes the current item, commits the last verified stage and
  reports a blocker before the budget runs out.
- **A bound on the known slow part.** The dispatch carries the stage-3 D2
  hint (bound the plan search with a per-request time budget, memoise
  candidates, prune impossible targets). Run 4 spent time on a 29 s search.

What the rules bought, measured:

| | Run 4 | Run 5 (submitted) |
| --- | --- | --- |
| Wall clock | 1 h 17 min, stopped by the 5-hour limit | **32 min 24 s**, no limit hit |
| Stages committed | 2 (stage 3 open) | **4** |
| Tokens at list price | ≈ $16.34 | **≈ $9.30** |
| Seat sessions | 3 | 3 (Planner $1.32, Implementer $5.61, Reviewer $2.36) |

The run 4 figure comes from `usage.json` (runs 4 and 5 together: ≈ $25.64)
minus the run 5 figure. Both are list prices from the `PRICES` table in
`kickoff/harness/usage.py`, not a bill. Run 5 spent about 43% less and
finished the two stages that run 4 did not. The saving comes from less
guessing and less repeated reading, not from a smaller model: both runs used
`claude-opus-5-5`.

### How we measured use

`python -m harness usage <workspace> --out usage.json` reads the Claude Code
session logs and keeps only model ids, token counts and times. Two problems
came up and both are fixed in how we run it:

- A session log sat under a path longer than the Windows limit, and the
  command crashed. We copied the `*.jsonl` logs to a short temp folder and
  passed `--home`.
- With the workspace root, the command counted 0 seat sessions, because the
  seat logs store the root path with mixed slashes. With the seats' working
  folder (`factory-workspace`) it counted all 6 seat sessions (runs 4 and 5).

## Measured time and use

Measured in the submitted run (room "DynaForge run 5", 17 Dec 2026, UTC):

- Human dispatch: 04:24:05Z. First seat work message: 04:25:01Z.
- Reviewer verdict PASS (S4-1): 04:56:21Z. `FACTORY DONE`: 04:56:29Z.
- Wall-clock work from dispatch to `FACTORY DONE`: **32 min 24 s**.
- Room messages: 425 in `room.json` (`scope: full`). 4 from the human side
  (1 dispatch and 3 "added seat" events) and 421 from the three seats. By
  type: text 28 (27 seat + 1 dispatch), task 48 (Planner 21, Implementer 11,
  Reviewer 16), tool call 155 (35, 84, 36) with 155 tool results, thought 36.
- Tokens from the three seat session logs (Claude Code) for run 5:

| Seat | Input | Cache write | Cache read | Output | Cost at list price |
| --- | ---: | ---: | ---: | ---: | ---: |
| Planner | 80 | 99,747 | 2,262,508 | 18,568 | $1.32 |
| Implementer | 122 | 218,034 | 8,662,571 | 139,518 | $5.61 |
| Reviewer | 94 | 152,609 | 4,392,335 | 36,102 | $2.36 |
| **Run 5 total** | **296** | **470,390** | **15,317,414** | **194,188** | **≈ $9.30** |

Costs use the `PRICES` table in `kickoff/harness/usage.py` (Opus 5.5: $4 input,
$5 cache write, $0.20 cache read, $20 output per million tokens). They are list
prices, not a bill.

`usage.json` is the file made by `harness usage`. It covers all 6 Claude Code
seat sessions that worked in `factory-workspace` from 16 Dec 12:04Z to 17 Dec
04:56Z (runs 4 and 5): 454,998 output tokens, 53,944,929 cache-read tokens,
cost ≈ $25.64 at list price.

No OpenCode or other provider ran in the judged room. No paid credit was
bought. The one screen recording of the room is the source of the video.

## Open risks and limits

The Reviewer recorded these as risks, not confirmed defects:

- **P1′** On a legacy import (stage 1 or 2), `as_of` and late-scan floors also
  apply. The spec names these floors only for stage 2 and stage 3 imports, so
  such a request can get a 409 or 422 where the spec gives no refusal.
- **P2** The plan search stops after 0.5 s of wall-clock time. On a large fleet
  it can return fewer upgrades than a full search, which can break rule 4.
- **P3** The `as_of` and `known` reads replay the event log and the cache is
  cleared on each new event. The stage-4 sample suite took 58.84 s, much more
  than the other stages. The logs do not break this down per test. A larger
  graded fleet may push a single request near the 1 s timeout.
- **Review coverage:** after stages 1 to 3 passed their isolated checks and
  were committed, the Planner stopped the separate Reviewer verdicts for those
  stages. Reviewer notes exist for all three in `REVIEW.md`, but only stage 4
  has a full PASS verdict.

## Where the code comes from

`git log` in this repository shows four commits, one per stage, made by the
Planner seat in the room. The room log (`room.json`) shows the PLAN,
HANDOFF and verdict messages that led to each one. A later commit adds only the
submission documents, `room.json`, `usage.json` and the `Model:` line in the
mandates.

`room.json` is the unedited Band export of room "DynaForge run 5"
(exportedAt `2026-12-17T05:46:12Z`). `python -m harness check ../band-work/result
--track exposure` reports `ok — gates 1, 2 and the mandate part of gate 4 pass`.
