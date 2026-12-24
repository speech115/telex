@AGENTS.md

## Telex rethink (long-running task)

The brief and its accounting live in `~/Projects/tools/telex-bench` (a separate local repository). Before each stage, after a context compaction and in every new session:

1. Read `TELEX-STATUS.md` in full, then the sections of `TELEX-BRIEF.md` that the stage covers. The brief is the owner's original text: never edit, shorten or paraphrase it in place.
2. Continue from "Next step" in the status file. Do not restart finished work.
3. After each stage, update every requirement it touched. "Done" needs evidence that someone else can rerun: a command, a commit or a results file, and the limits of what it proves.
4. Before calling the task finished, have an independent agent audit all 26 sections and the 16 acceptance criteria.
