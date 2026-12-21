# Seshat Factory - Dark Factory Hackathon entry

**Track:** Exposure (stages 1 to 4). **Team:** Ahmed H. Rashed (one person; the code was written by the band).

A band of six Claude Code seats (Planner, Critic, Coder1, Coder2, Coder3, Reviewer) worked in one Band Desktop room and built all four stages. A shared memory, Seshat Uno Nightingale, was available to the seats from the shell. A person gave each stage's task and nothing else, and wrote no code in the stage folders.

How the shipped checks went when we ran them ourselves after the room finished (default mode, Windows): stages 1, 2, 3 and 4 pass. We could not run the harness's `--mode isolated` on Windows (it stops on a path error before reaching the service), and the shipped checks are only part of the judges' set.

## Read this repository

| Path | What it is |
|---|---|
| `FACTORY.md` | the factory: seats, how to stand it up, memory, what failed, what it cost, human input in full |
| `mandates/` | one file per seat, named after the seat; each starts with its harness and model |
| `room.json` | the full room, downloaded from Band Desktop ("Full transcript"), unchanged |
| `usage.json` | tokens per model from `python -m harness usage` for the real run only |
| `stage-1/` ... `stage-4/` | one complete service per stage, each the previous one carried forward: `Dockerfile`, `RUN.md`, `app.py` |
| `memory-tool/` | the shared memory the seats used (its server, client and the memory bank code); outside every built service |

Each stage folder runs by itself: see its `RUN.md` (a Docker build and a `docker run -e PORT=... -p ...` command; no network is needed at run time).

## Notes on honesty

- The room was started by hand: the first dispatch of stage 1 did not reach the Planner because stopped seats do not wake on a mention in our Band Desktop. The identical task was sent again 5 minutes later and the seats were started from their agent pages; both messages are in `room.json`.
- The Planner asked a human whether to waive the harness's isolated mode; a person answered "Waive isolated check".
- The commits show the author name `avictus`; that is the git identity configured on the machine the seats ran on.
- In this run Planner, Coder1 and Reviewer did nearly all the work; Coder2 and Coder3 were never called. See `FACTORY.md`.
