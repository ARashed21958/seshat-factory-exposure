# FACTORY.md - Seshat Factory

A band of six Claude Code seats in one Band Desktop room, with a shared memory (ADLSCA Uno Nightingale) that the seats use from the shell. The seats built all four stages of the Exposure track. No human wrote or edited any code in `stage-1/` to `stage-4/`.

## Result

| Stage | Commit | Shipped checks (default mode), run by us outside the room |
|---|---|---|
| 1 | `c245994` | pass |
| 2 | `c5ef156` | pass |
| 3 | `2709789`, then `bf93050` (performance fix) | pass |
| 4 | `a2a8546`, then `f2c414a` (performance fix) | pass |

`python -m harness run --track exposure --repo <repo> --stage 4` on the final commit: stages 1, 2, 3 and 4 pass, "claimed stage: 4 on the shipped checks". The shipped checks are only part of the judges' tests, so this is not a claim about the full set.
Not done: `--mode isolated` (see "What failed"), and we did not build the starting policy to estimate the loss score.

## Seats

Each seat has a mandate in `mandates/`, named after the seat. Every mandate begins with its harness and model.

| Seat | Harness and model | Owns |
|---|---|---|
| Planner | Claude Code, claude-haiku-5-5 | reads the task, splits it, picks who is needed, declares done |
| Critic | Claude Code, claude-sonnet-5-5 | challenges the plan once, only when a task has several parts or a requirement reads two ways |
| Coder1, Coder2, Coder3 | Claude Code, claude-sonnet-5-5 | code in the files the Planner assigns; one file belongs to one coder |
| Reviewer | Claude Code, claude-sonnet-5-5 | independent checks on a clean clone, in a clean container, and the pass or refusal |

The mandates are generic: they say nothing about any track, endpoint or field, and are the same ones we practised with on small unrelated tasks on Dec 12, before the Exposure task was known. Rules shared by all of them: no human will steer, settle questions inside the team, never pass a check by weakening it, hand off with the full task, refuse to call work done without the Reviewer's evidence.

**Use only what is needed.** The Planner's mandate says each seat it calls costs tokens, so by default the team is Planner, Coder1 and Reviewer. In this run that is what happened: Planner, Coder1 and Reviewer did almost all the work (167, 171 and 231 messages in the room log); the Critic sent 7 messages; Coder2 and Coder3 sent 1 each and wrote no code. The work was therefore not spread over all six seats. We chose cost over spread, and we think a more even split would have been closer to the intent of "distributed", so we call it a weakness.

## How to stand it up

1. In Band Desktop create six seats named Planner, Critic, Coder1, Coder2, Coder3 and Reviewer, all Claude Code, with the working folder set to the result repository. (An agent cannot create agents, so a person does this once.)
2. Give each seat the matching file from `mandates/` as its standing instructions.
3. Start the memory server (below) and empty it for a submitted run (`memory.json` deleted before the server starts).
4. **Start every seat from its agent page before dispatching.** In our Band Desktop a stopped seat does not wake when mentioned (see "What failed").
5. Create one room with all six seats, mention the Planner, and send the task. The task is the only human input.

Per-stage message we sent (`@Planner`, then): you are the lead; build stage N of the specification in a named file; result repository path; copy the previous stage folder and extend the copy; how to work (literal `@handles`, paste the full task into every handoff, implementer posts the committed revision, the Reviewer independently runs the checks, one check at a time); the exact `harness run` command; the specification file path. It chose no design.

## The memory

Tool: `memory-tool/` (README of the tool: its code is the user's own memory bank "ADLSCA Uno Nightingale" `encoder.py`, `bank.py`, `tmean.pt`, written before the hackathon, plus a small server and client written with Claude Code before the hackathon). It is outside the built services and the services never touch it: the built service runs in a container with no network.

- Notes are one short sentence (at most 25 words). Search returns the 3 nearest notes, and up to 6 when the following ones are about as near.
- Seats use it from the shell: `python .../memory-tool/mem.py search "..."`, `add`, `replace`, `forget`. It is **not an MCP server**. Every call is a visible Bash tool call in `room.json` (search for `mem.py`). A server on 127.0.0.1 shows the notes at http://127.0.0.1:8765/ for the humans.
- Who may write: Planner, Critic and Reviewer. The three coders may only read and pass lessons to the Reviewer in their handoff. This keeps the notes few and trusted.
- It started **empty** in the submitted run (checked with `mem.py list`: "no notes yet"). Our practice notes from Dec 12 were archived beforehand.

What the seats saved during the run (7 notes, all written by the Reviewer):
1. harness must be run from the kickoff folder, with the venv python;
2. `--mode isolated` fails on this Windows machine before reaching the service;
3. keep request days non-decreasing in test scripts, or `stale_time` hides the behaviour under test;
4. a numeric pre-release identifier is newer than an alphanumeric one, the reverse of semver;
5. to load-test planning, build 20k or more open exposures and a small slot count;
6. after a performance fix compare upgrade counts before and after on the same seeded load;
7. load thousands of scans before testing known reads, because a cold read replayed the whole log.

**Did it help?** We can show that lessons moved between stages and seats, not that they changed the result: no with-and-without run was made, so we make no claim about the size of any effect. What the room log shows: the memory was empty at the first search (Coder1 at 23:56, "no notes yet"); Coder1's search at the start of stage 2 returned notes 1 and 2 (how to run the harness on this machine); its search at the start of stage 3 returned notes 3 and 4; and its search at the start of stage 4 returned note 5 first (load-test plans with 20k or more open exposures), a lesson the Reviewer had saved during the stage 3 review. In stage 4 the Reviewer caught a slow response under volume, a problem of the same kind, and recorded note 7 for it. Coder1 searched at the start of every stage, the Planner twice, the Reviewer once; the Reviewer added all 7 notes.

## Design choices and why

- **Independent review by a different seat on a clean clone.** The author never passes its own work. The Reviewer clones the committed revision, builds from scratch and runs the checks and its own scenarios, including a brute-force oracle for planning rules, a restart after `docker kill`, 50 concurrent requests and a browser run of the dashboard.
- **Specification over tests.** The task message says the shipped checks are part of the judges' set; the Reviewer writes scenarios the shipped checks do not ask for.
- **One writer per file.** Coders never share a file; the Planner assigns.
- **Small, plain code.** Each stage is one `app.py` plus `Dockerfile` and `RUN.md` (669, 997, 1267 and 1551 lines of source for stages 1 to 4).

## How it catches a bad result (examples from the room log)

- Stage 3: the Reviewer refused the first stage 3 commit because a plan with about 44,000 open exposures took over 3 s against a 1 s limit. Coder1 fixed it (`bf93050`); the Reviewer re-timed at 0.21 to 0.47 s and showed the upgrade counts on the same seeded load were identical to before.
- Stage 4: the Reviewer refused the first stage 4 commit because a cold read of "known" state replayed the whole request log (2.1 to 2.4 s). Coder1 changed it to sequence-tagged records (`f2c414a`); reads then took 0.05 to 0.17 s, and the Reviewer's oracle found 0 mismatches over 6,129 reads, with the stage-3 export still importing.

## What failed, and what we did

- **First dispatch lost.** We created the room and sent the stage 1 task at 23:37; no seat started because stopped seats do not wake on a mention in our Band Desktop. We sent the identical text again at 23:42 (it is in the room log twice), restarted Band Desktop, and started the seats by hand from their agent pages (Planner 23:47, the others about 23:56). After that the room ran without us touching it, except as listed below.
- **`--mode isolated` crashes on Windows** inside the harness (a path error) before it reaches the service. The Planner asked a human whether to patch the harness or waive the check; a human answered "Waive isolated check" (twice, because the first answer went to a stale copy of the question and the Planner had to be restarted). We did not patch the harness. All stages were checked in default mode only.
- **The Planner's `AskUserQuestion` blocked the room** for about 40 minutes (00:07 to 00:47) at the end of stage 1, so stage 2 started late. Its mandate says no human will steer; it asked anyway.
- Commit trailers name Sonnet 5.5 even for the Planner's work (Haiku 5.5); the Planner noticed and left the history unamended.

## Human input, in full

Five task messages (stage 1 twice, as above, and one each for stages 2, 3 and 4); the one-line answer "Waive isolated check", sent twice; starting the six seats from their agent pages and restarting Band Desktop and the Planner (infrastructure, not content). Humans wrote no code and gave no design advice. Outside the room we ran `harness run` after each stage to confirm the Reviewer's reports; these runs were not sent into the room. After the run, humans (and Claude) added only the files at the repository root: `README.md`, `FACTORY.md`, `mandates/`, `memory-tool/`, `room.json`, `usage.json` and `.gitignore`.

## Cost and time

Wall clock in the room log: first seat message 23:36 to last 02:42 (UTC+2), about 3 hours, of which about 10 minutes were lost before the seats were running and about 40 minutes while the Planner waited for its question.

Tokens (from `usage.json`, 4 seat sessions; Coder2 and Coder3 never ran a session):

| Model | Output tokens | Cache write | Cache read |
|---|---|---|---|
| claude-sonnet-5-5 | 286,786 | 613,625 | 28,941,501 |
| claude-haiku-5-5 | 69,555 | 216,647 | 5,661,136 |

All seats ran on one Claude Pro subscription (no API spend). Over the whole run the plan's weekly usage meter rose from 18% to 26%; that figure also includes the separate Claude session that set up and watched the run, so it is an upper bound for the seats.

The commits are authored by the git identity configured on the machine (`avictus`), which is the seats' commit identity for every seat.
