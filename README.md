# DynaForge — Dark Factory Hackathon submission

**Team:** DynaForge
**Track:** exposure (Starfield Labs × BAND Dark Factory Hackathon, December 2026)
**Factory:** a band of three coding-agent seats in Band Desktop, each on Claude Code:
Planner, Implementer (the Engineer seat), and Reviewer.

A single human message starts the factory. The three seats plan, build, check,
review and commit four stages of the exposure service without further human
input. One room holds the whole run.

## How to read this repository

| Path | What it holds |
| --- | --- |
| `README.md` | This file: team, track, and what is in the repository. |
| `FACTORY.md` | How the factory works: seats, setup, design choices, costs, failures and recovery. |
| `mandates/` | One mandate per seat (`planner.md`, `implementer.md`, `reviewer.md`). Generic role text, not tied to this problem. |
| `room.json` | The room log of the submitted run (run 5, room "DynaForge run 5"), downloaded from Band, unedited. |
| `usage.json` | Token use per model and time, made with `python -m harness usage`. |
| `stage-1/` | Stage 1 service: exposure API, journal, idempotency, plans. |
| `stage-2/` | Stage 2 service: ecosystems, version orders, slots, yanks, freezes, dashboard, stage-1 import. |
| `stage-3/` | Stage 3 service: `requires`, exposure `via`, rule 3/4 plans, `as_of`, stage-2 import. |
| `stage-4/` | Stage 4 service: amendments and withdrawals, `since`, late scans, `known`, acceptances, stage-3 import. |

Each `stage-N/` folder is a complete service for that stage. It carries the
solutions up to stage N and not later ones. The folders were built in order,
one from the one before it.

## Run a stage

Each stage folder has a `Dockerfile` and a `RUN.md`:

```sh
cd stage-1
docker build -t exposure-stage-1 .
docker run --rm -e PORT=8080 -p 8080:8080 exposure-stage-1
curl http://localhost:8080/health
```

The service uses only the Python 3.12 standard library and needs no
configuration. It listens on `$PORT` and keeps its journal in `/data`.

## Check the submission

From the kickoff folder (the folder with the `harness` module):

```sh
python -m harness check ../band-work/result --track exposure
python -m harness run --track exposure --repo ../band-work/result --stage 4 --mode isolated
```

The submitted run finished stage 4. The isolated check `s4-02` reported
stage 1: 8 passed, stage 2: 12 passed, stage 3: 6 passed, stage 4: 6 passed,
highest contiguous stage 4. `harness check` on the repository reports
`ok — gates 1, 2 and the mandate part of gate 4 pass` (gate 3 is the run
command; run it to check stage-1).

## What the run cost

The three seats finished all four stages in 32 min 24 s. For run 5, the seat
sessions used about $9.30 at list price on `claude-opus-5-5`. Run 4, before we
tightened the prompt rules in the dispatch, used about $16.34 and stopped at
stage 3 on the Claude limit. `FACTORY.md` explains the rules and the numbers.

## Git history

The commits in this repository are the band's commits from the run, unchanged:

```
944a588 stage 4: amendments, late scans, known, acceptances
9bcfa23 stage 3: requirements, via, as_of
ca024d9 stage 2: ecosystems, yanks, freezes, dashboard
4e804ce stage 1: exposure service
```

A later commit adds only this README, `FACTORY.md`, `room.json`, `usage.json`
and the `Model:` line in the three mandates. No file under `stage-N/` changed.
`room.json` is the unedited Band export of room "DynaForge run 5" (425
messages, `scope: full`).
