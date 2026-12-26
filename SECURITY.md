# Security

Telex signs in as a real Telegram user. A hole here can expose messages or the login itself, so please report it privately
first: the **Security** tab of this repository, **Report a vulnerability**. If that is not open to you, file an issue that
says only that you have a report and asks for a private way.

Name the version (`telex --version`), your system, what happens and what should happen. Never send session files, keys,
codes, phone numbers or real messages.

Only the latest release is supported.

**In scope:** reading the login, the settings or the messages without being the owner of the computer account; getting into
the local socket, the Windows port or the public address; reaching Telegram's login-code chat or the closed methods;
making a change that `audit.jsonl` does not show.

**Out of scope:** programs that already run as the same user, since they can read the same files; an agent that sends
something against its instructions; Telegram itself and [Telethon](https://github.com/LonamiWebs/Telethon).
