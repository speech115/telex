# Telex: rules for agents that work on this code

1. The accounts on this machine are real. Do not run `send`, `act`, `do`, `draft_message` or `clone_run` unless the owner
   asked for it in this session, and never open or print `.session`, `.db`, `telex.toml` or `owner.json` files.
2. Checks: `uv run ruff check .`, `uvx pyright@1.1.414` and `uv run pytest -q -n auto`. The tests need no network. A fix
   starts with a failing test. Over a ceiling of the linter: split the function, do not raise the ceiling. A closed set of
   values is a `Literal` or a union, read with `match`, so that pyright finds the case nobody thought of.
3. Everything has to work on macOS, Linux and Windows: no `fcntl`, Unix sockets or signals outside `locks.py`, `local.py`,
   `call.py`, `service.py` and `host.py`.
4. The name is Telex: the package, the command, the paths and the texts.
5. Work on a branch, one change in one pull request to `main`. Release only when the owner asks. See CONTRIBUTING.md for
   the map of the code.
6. Design decisions, performance goals, and empirical notes live in PRINCIPLES.md, GOALS.md, and docs/research/.
