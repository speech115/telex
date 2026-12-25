@AGENTS.md

## Telex rethink (long-running task)

The brief and its accounting live in `~/Projects/tools/telex-bench` (a separate local repository). Before each stage, after a context compaction and in every new session:

1. Read `TELEX-STATUS.md` in full, then the sections of `TELEX-BRIEF.md` and `TELEX-ADDENDUM.md` that the stage covers, and what came later: `TELEX-SPEED.md`, `TELEX-CUTOVER.md`, `TELEX-DECISIONS.md` (wins where they differ), `TELEX-UX.md`, `TELEX-PSTACK.md`. All are the owner's original text: never edit, shorten or paraphrase them in place.
2. Continue from "Где мы и что дальше" in the status file. Do not restart finished work.
3. After each stage, update every requirement it touched in `registry/requirements.toml` and the hand-over in `registry/next.md`, then run `python -m bench.status` in the bench: it writes `TELEX-STATUS.md` and names what is missing or out of date. Never edit the status file by hand. "Done" needs evidence that someone else can rerun: a command, a commit or a results file, and the limits of what it proves.
4. Before calling the task finished, have an independent agent audit all 26 sections and the 16 acceptance criteria.
