# Security Policy

`telex` signs in as a real Telegram **user account**. A vulnerability here can
expose message history, contacts, or the session itself — please report
privately first.

## Supported versions

Only the [latest release](https://github.com/speech115/telex/releases/latest)
and `main` are supported. Fixes land on `main` and ship in the next release;
there are no backports.

## Reporting a vulnerability

Use GitHub's private vulnerability reporting: the **Security** tab of this
repository → **Report a vulnerability**. That opens a private advisory visible
only to the maintainer.

If private reporting is unavailable to you, open a public issue that says only
that you have a security report and asks for a private channel — **no details,
no reproduction, no logs** in the public thread.

Please include, in the private report: the version (`tg --version`), the exact
invocation, what happens versus what should happen, and the smallest
reproduction you have. Expect a first response within a few days; this is a
single-maintainer project, not a funded program.

## Never include in a report

Redact before sending, and never paste into a public issue or pull request:

- session files or their contents (`~/.local/state/telex/*.session`);
- `api_id` / `api_hash`, login codes, 2FA passwords, QR login links;
- phone numbers, and message content from real conversations;
- raw audit logs (`~/.local/state/telex/audit.jsonl`) — they name real peers.

A synthetic reproduction on a test account is always preferred over a real one.

## Scope

In scope — anything that lets a local process or a crafted server response:

- read or exfiltrate session material, config credentials, or the audit log;
- bypass the safety gates: `--readonly` / `TELEX_READONLY`, `TELEX_NO_SEND`,
  the hardcoded `777000` login-code block, `[safety].deny_chats` peer
  blacklisting, or webhook SSRF / redirect blocking;
- send, edit, delete, or forward a message without recording it in `audit.jsonl`;
- write outside `~/.config/telex/` and `~/.local/state/telex/`, or leave those
  paths more permissive than mode `0700`.

Out of scope:

- Telegram platform behavior and MTProto itself — report those to Telegram;
- vulnerabilities in [`telethon`](https://github.com/LonamiWebs/Telethon) —
  report upstream, and tell us so the pin can move;
- an attacker who already has read access to your home directory: a local
  session file is by design enough to act as that account;
- rate limits, FLOOD_WAIT behavior, and account restrictions imposed by
  Telegram for how you use your own account.

## Operational note

`telex` runs no standing daemon by default. Short reads share a keeper process
that exits after five idle minutes, and `tg-serve --listen` / `tg-serve --daemon`
are optional background listeners; revoking a session in Telegram (Settings → Devices)
immediately and completely cuts this tool off from the account.

With `[clone] remote = "HOST"` in `config.toml`, `clone` commands run on HOST
over ssh: HOST's `[safety].deny_chats` governs them, since peers resolve there.
`--readonly`, `TELEX_READONLY` and `TELEX_NO_SEND` still refuse clone writes
locally before ssh starts.

Named session roles (ADR-0062) are additional authorized Telegram devices:
each `accounts login --role` creates one more entry in Settings → Devices and
may trigger a login alert. Retiring a role means both `accounts remove ALIAS
--role NAME --confirm` (local file) **and** revoking that device in Telegram;
deleting only the local file leaves the remote authorization intact until it
is revoked or expires.
