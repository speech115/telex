# tgcli — agent rules

Run `./scripts/gate.sh` to verify all checks (ruff, check-bans, check-comments, ty, pytest).

1. **The live account is real.** Keep `TGCLI_READONLY=1`. Run Telegram writes (`send`, `edit`, `delete`, `forward`, `clone` writes, `login`) only when the owner explicitly asked in this session, with `TGCLI_READONLY=0`. Never open `.session` files with bare `python3`.
2. **Test at the CLI seam** (`main(argv)` + `FakeClient`). Bug fixes start with a test that fails on `main`. Keep tests compact: reuse `tests/conftest.py` fixtures, extend the existing module, parametrize, and stay near 1.5x the source lines you add.
3. **Ask the owner first** before adding new user-facing behavior, a new dependency, or a new subsystem.
4. **Git & Language:** branch `claude/<topic>`, one change per PR to `main`, never push to `main`, enable squash auto-merge, `Breaking:` PR title if removing/renaming a JSON field or flag, release only when asked. Talk to the owner in Russian; code, docs, commits, and CLI output in English.

## Enforcement map

| Contract | Enforced by |
|---|---|
| `TGCLI_READONLY=1`, no bare `python3` on `.session` | `.claude/settings.json`, `guard_session_files.py`, `tests/test_agent_guardrails.py` |
| Every CLI command classified, gated, and deny-checked | `tests/test_command_classes.py`, `tests/test_prop_deny_security.py` |
| Floods, paging waits, atomic writes, `chatref`, RO SQLite, no silent `except Exception`, `telex_mcp` isolation | `scripts/check-bans.py`, `tests/test_check_bans.py` |
| Telethon TL schema coverage | `tests/test_telethon_schema_coverage.py` |
| Concurrency & socket/daemon invariants | `tests/test_concurrency_models.py`, `tests/models/concurrency_models.py` |
| JSON/exit-code contracts & no new comments | `tests/snapshots/`, `tests/test_prop_cli_contract.py`, `scripts/check-comments.py` |
