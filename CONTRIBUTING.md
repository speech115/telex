# Contributing

```sh
uv sync
uv run ruff check .
uvx pyright@1.1.414
uv run pytest -q -n auto
```

The tests never talk to Telegram. CI runs them on Linux, macOS and Windows, and installs Telex anew on each.

- One change in one pull request. A fix starts with a test that failed before it.
- Ask in an issue first about a new tool, a new dependency or a change of what people see.
- Never put real messages, names, numbers, keys or sessions into code, tests or issues.

| Where | What |
|---|---|
| `call.py`, `local.py` | The command, and the private line to the service |
| `cli.py`, `setup.py`, `setup_web.py`, `service.py`, `skill.py` | Setup, the page, the background service, the skills |
| `server.py`, `act.py`, `api.py` | The tools, everyday changes, any other Telegram method |
| `tg.py`, `memory.py`, `history.py`, `groups.py`, `news.py`, `words.py` | Connections, the file of messages, search |
| `clone.py`, `clones.py`, `proof.py`, `match.py`, `carry.py` | Copies of channels, checked message by message |
| `attachments.py`, `voice.py`, `pictures.py` | Files that came, and the words in them |
| `auth.py`, `events.py` | The public address, for ChatGPT and claude.ai |
| `host.py`, `limits.py`, `sealed.py` | `telex host`: one address for several people, a process for each; what each may send; encrypted logins |

To try your checkout by hand without touching your own Telex, set `TELEX_STATE` and `TELEX_CONFIG` to other places and run
`uv run telex serve`.
