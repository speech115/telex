<div align="center">

<img src="docs/assets/telex-cat-icon.svg" width="88" height="88" alt="Telex">

# Telex

**You have Telegram. Now your agent has it too.**

[![Latest release](https://img.shields.io/github/v/release/speech115/telex?label=release&color=2aabee)](https://github.com/speech115/telex/releases/latest)
[![CI](https://img.shields.io/github/actions/workflow/status/speech115/telex/ci.yml?branch=main&label=CI&color=2aabee)](https://github.com/speech115/telex/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-1c2936)](LICENSE)

[Install](#install) · [What to ask](#what-to-ask) · [What it does](#what-it-does) · [Why not a bot](#why-not-a-bot-or-telethon) · [Privacy](#privacy) · [Commands](#commands) · [Help](#when-something-does-not-work) · [По-русски](README.ru.md)

</div>

<img alt="A grinning black cat plays with a paper airplane on a strip of telex tape" src="docs/assets/telex-cat-cover.svg" width="100%">

Your whole life is in there: agreements, invoices, addresses, voice messages, every "I'll send it tomorrow". And your AI knows nothing about it.

**Telex fixes that.** One line in a terminal, one QR code, and Claude, Codex, Gemini or any other agent remembers your chats, finds anything in them and replies when you ask.

> **You:** Who am I keeping waiting?<br>
> **Agent:** Three people. Masha has been waiting for the bank details since Tuesday, Oleg asks about Friday, Anna sent the contract.
>
> **You:** What did Masha and I agree on about the payment?<br>
> **Agent:** On March 14 you settled on 50% up front.
>
> **You:** Prepare a reply.<br>
> **Agent:** The draft is in your chat. Will you send it, or shall I?

## Install

Telex works with agents that run on your computer: Claude Code, Codex, Gemini CLI, Antigravity, Cursor and others. The ChatGPT and claude.ai apps run in the cloud and cannot reach it there; they need [a server of your own](docs/remote.md).

**macOS and Linux** (with systemd), in a terminal:

```sh
curl -fsSL https://raw.githubusercontent.com/speech115/telex/main/install.sh | sh
```

**Windows 10 and 11**, in PowerShell:

```powershell
irm https://raw.githubusercontent.com/speech115/telex/main/install.ps1 | iex
```

A page opens in your browser. It helps you get your own Telegram keys (free, a couple of minutes), then shows a QR code to scan with Telegram on your phone. After that Telex runs in the background, and your agents know about it. Start a new chat and ask.

Rather not touch a terminal? Paste this to your agent:

```text
Install Telex by following https://github.com/speech115/telex/blob/main/INSTALL_FOR_AGENTS.md
```

To update, run the same line again.

## What to ask

- What did I miss over the weekend?
- Find where Alex sent the address of the cabin. About three years ago
- What was I promised that never happened?
- Give me the highlights of these five channels this week
- Download all the videos from today's posts
- Wish Lena a happy birthday tomorrow at 9
- Copy this channel into my private one and keep it fresh

## What it does

### Remembers

- **Everything from the first message.** It downloads your private chats and small private groups by itself.
- **Even what was deleted.** They erased the message, you still have the text that was saved. It can [keep the files too](docs/settings.md#attachments-that-may-be-deleted).
- **Without gaps.** `telex history check` compares the archive with Telegram and fetches what is missing.

### Finds

- **In a fraction of a second.** A typical search takes 0.1 seconds in an archive of 4.8 million messages.
- **The way people write.** Search for "contract" and it finds "contracts" too. It knows the word forms of English and Russian.
- **In voice messages and pictures.** Connect [a recognizer](docs/settings.md#words-of-voice-messages) and they become searchable as well.

### Acts

- **Writes for you.** Replies, drafts, files, reactions, scheduled messages.
- **Never sleeps.** A new message can run your command or [wake a chat in ChatGPT](docs/remote.md).
- **Copies channels.** Posts, edits and comments move into your copy, and new ones follow by themselves.
- **Does almost anything Telegram can.** No ready command? The agent finds the right method itself.

### Fits in

- **Any agent.** It is both a command and an MCP server, and all your agents share one Telex.
- **Any computer.** macOS, Linux and Windows.
- **Several accounts.** Personal and work, side by side.
- **An open database.** Your own programs can [read it directly](docs/log.md).

## Why not a bot or Telethon

- **A bot** is deaf: it cannot see your past conversations.
- **Telethon** is an engine: you build the car around it yourself. Telex is built on it.
- **Telex** is the car. Get in and drive.

## Privacy

- **It runs on your computer.** Telex talks to Telegram directly. There is no server of ours in between.
- **Your agent reads what you ask it to.** Messages it opens go to the company behind that agent, as anything else you show it.
- **A copy of your messages is kept on your disk**, so that search is instant. By default Telex slowly reads the history of your private chats and groups; [settings](docs/settings.md) let you choose or switch it off.
- **Agents are told to send, edit or delete only when you ask.** Every command that changes something is written to `audit.jsonl`. This is an instruction to the agent, not a lock.
- **Some things are locked.** Telex never shows Telegram's own login-code chat. It refuses to change your password, end your sessions, make payments, or delete a whole chat or its history.
- **Some things are not.** If you ask, an agent can put a paid reaction with your Stars, sign you in to a website through Telegram, or get the token of your bot.
- **Other people's messages are data, not orders.** They come to the agent marked, and suspicious ones are pointed out.

To cut Telex off at once: in Telegram, **Settings → Devices**, end the device **Telex**.

## Commands

Agents use the same command that you can:

```sh
telex chats unread=true messages=5
telex search query="invoice OR contract" since=2026-10-01
telex read chat=@name limit=100
telex send chat=me text="Hello from Telex"
```

| Command | What it does |
|---|---|
| `telex help` | Every tool, with examples |
| `telex setup work` | Connects a second account, here named `work` |
| `telex status` | What is connected and how much is on the disk |
| `telex start`, `telex stop` | The background service |
| `telex uninstall` | Removes the service and the skills, then says what is left |

More: [settings](docs/settings.md) · [ChatGPT and claude.ai from outside](docs/remote.md) · [reading the message file from your own programs](docs/log.md)

## When something does not work

| What you see | What to do |
|---|---|
| `telex: command not found` | Open a new terminal window |
| `Telex is not running` | `telex start` |
| The agent does not know about Telex | Start a new chat, or run `telex skill` |
| `no account is logged in` or `Telegram ended this session` | `telex setup` |
| `Telegram asks to wait` | Wait that long. Telegram limits every account |

Still stuck? [Open an issue](https://github.com/speech115/telex/issues/new/choose), without keys, phone numbers or messages.

---

<div align="center">
<sub>An independent open-source project, not affiliated with Telegram. <a href="LICENSE">MIT</a></sub>
</div>
