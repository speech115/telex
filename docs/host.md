# Telex for other people

`telex host` gives several people one address. Each adds it to ChatGPT, Claude or Gemini, scans a QR code with their
phone, and has a Telex of their own there. The next app they connect from the same browser needs no QR code, only a press. They install nothing and need no keys of Telegram.

You keep other people's logins and messages. Everyone's Telex is a separate process with a separate folder, and apps reach
only the Telegram of the person who let them in. But whoever runs the server is able to open those folders, and the page says
so. Use a machine for this alone, with an encrypted disk: Telex encrypts the key of each login, but not the messages.

## Set it up

It needs Linux or macOS, about 150 MB of memory and 2 GB of disk for each person, and an `https` address.

1. Register an app for this server at <https://my.telegram.org>, with a phone number that is not used for anything else.
   Everybody here logs in through it: if Telegram closes it, everybody is out.
2. Install Telex, and put the keys of the app into `~/.config/telex.toml`:

   ```toml
   api_id = 1234567
   api_hash = "..."
   ```

3. Say the address, and invite people:

   ```sh
   telex host https://telex.example.com
   telex host invite Anna            # prints a personal link for her
   ```

   The first `telex host serve` makes the key that opens everybody's login, `~/.config/telex-host.key` (`key_file` in
   `telex.toml` puts it elsewhere). Keep a copy apart from the backups of `~/.local/state/telex`: together they open every account,
   and without the key everybody has to log in again.

4. Point the address at `http://127.0.0.1:8766`, with Caddy or a Cloudflare Tunnel, and keep the host running. For systemd,
   in `~/.config/systemd/user/telex-host.service`:

   ```ini
   [Unit]
   Description=Telex for other people
   After=network-online.target

   [Service]
   ExecStart=%h/.local/bin/telex host serve
   Restart=always
   RestartSec=5
   TimeoutStopSec=60
   NoNewPrivileges=yes

   [Install]
   WantedBy=default.target
   ```

   Then `systemctl --user enable --now telex-host` and `loginctl enable-linger`.

Send each person their own link. It has a button for each app and words to paste to an agent such as Claude Code or Codex, which
then connects itself. A program that opens the link gets these instructions as text. The link lets in the first Telegram account that comes
with it; nobody can begin a login without one.

## What each person may send

Everybody shares one app of Telegram, so one person who sends spam can end it for all. In 24 hours one person may send 100
messages, and approach 5 people or groups where nobody wrote before: a first message, an invitation, a call, joining, looking
up a phone number. Posts in channels, notes to oneself and clones of channels are not counted. Beyond that the assistant gets a
refusal before anything reaches Telegram. `most_messages` and `most_strangers` in `telex.toml` change this after a restart of the host.

## Afterwards

| | |
|---|---|
| `telex host people` | Who is invited, who is here and how much disk they take, and the links |
| `telex host remove Anna` | Takes the invitation back, logs her out of Telegram, deletes all her files |

A person leaves by ending the session `Telex` in Telegram, Settings > Devices. Within some minutes their folder is deleted.
Removing Telex from ChatGPT or Claude alone does not do that.

## A public host

With these lines in `telex.toml`, above any section, whoever comes may log in, without an invitation:

```toml
public = true
operator = "Name of the person or company"   # shown on /privacy and /terms
contact = "help@example.com"
```

It is made for the directories of Claude and ChatGPT ([directory.md](directory.md)), so it differs from a host for friends:

- Everybody gets eleven tools: reading, searching, drafts, sending, editing, reactions. There is no `act`, `do`, `get`, `schema` or clones.
- A stranger logs in by QR code alone: codes by SMS or in the app could be sent to other people's phones. Somebody with an invitation may still use a number.
- The past is not copied. Messages that come while Telex is connected, and those an app reads, are kept until the person leaves.
- `/help`, `/privacy` and `/terms` are served. Read them before you open the host: they have to be true of your server.
- One visitor has three login pages at a time and all strangers together a hundred. The proxy must pass `X-Forwarded-For`, as Caddy and Cloudflare Tunnel do.

`telex host people` shows such a person by their Telegram id, and `telex host remove ID` logs them out. They can come again while there is room (`most_people`).

More settings, all above any section of `telex.toml`:

```toml
most_people = 20
most_messages = 100     # that one person may send in 24 hours
most_strangers = 5      # new people and groups that one person may approach in 24 hours
most_mb = 1500          # the past of one person is read until their file is this big; new messages still come
apps = ["example.com"]  # more apps that may ask to be let in; ChatGPT, Claude, Gemini and programs on one's own computer may already
port = 8766
```
