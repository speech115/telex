# Install Telex: a guide for AI agents

A person asked you to install Telex and connect their Telegram account. Run the commands yourself. Talk to the person in
their language, in plain words. Their own part is one page in the browser. Every step is safe to repeat.

If your commands run in a sandbox, run these outside it: they need the network and write to the home folder.

## 1. Make sure that it will work for them

Telex works for agents that run commands on the person's own computer: Claude Code, Codex, Gemini CLI, Antigravity, Cursor
and others. Before you install anything, ask in which app they want to use Telegram, unless they said so already.

- **You run in the cloud yourself** (ChatGPT or claude.ai in a browser or on a phone, a cloud task): stop. What you install
  here stays on a machine that is not theirs. Tell them to open one of the agents above on their computer and to paste
  the same request there.
- **They want the ChatGPT or claude.ai app:** say that this installation alone will not do it. Those apps run in the cloud
  and need Telex on a server that is always on, with a public address: [docs/remote.md](docs/remote.md). Offer an agent
  on their computer instead, and go on only when they choose one.

## 2. Say what will happen

> A Telex page will open in your browser. It helps you get your own keys at my.telegram.org and shows a QR code. Scan it
> in Telegram on your phone: Settings, Devices, Link Desktop Device.

## 3. Run the installer

It installs the program, opens the page, waits for the person, starts the background service and puts the skill where the
agents on this computer look for it. The page may take the person several minutes: run the command in the background, or
with the longest time limit that you have.

macOS and Linux:

```sh
curl -fsSL https://raw.githubusercontent.com/speech115/telex/main/install.sh | sh
```

Windows:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://raw.githubusercontent.com/speech115/telex/main/install.ps1 | iex"
```

- It prints the address of the page. If no browser opened, give the person that address.
- It was stopped before the person finished: run `telex setup` alone.
- `Cancelled`: the person pressed Cancel, or the page was closed for 15 minutes. Ask whether they want to try again; do not start it by yourself.
- `No browser here`: the computer has no screen. The person has to run `telex setup` in a terminal on it.

If `telex` is not found afterwards, it is `~/.local/bin/telex`, on Windows `%USERPROFILE%\.local\bin\telex.exe`.

## 4. Check

```sh
telex status
telex --plain chats limit=3
```

`status` names the account as `connected`, `chats` lists up to three chats. Tell the person which account is connected,
name those chats as proof, and say that they should start a new chat with their agent and ask, for example, who is
waiting for their reply.

## Update

Run the installer again. It keeps the login.

## Uninstall

Only when the person asks for it: `telex uninstall`, then the commands it prints. Before you delete the login and the
messages, ask.
