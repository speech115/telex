# Connect the user's Telegram to you

This is a page of a Telex server for an AI agent whose user gave it this link. Telex gives you tools to search, read and answer in
the user's own Telegram. Do the steps yourself, and speak to the user in their language.

First tell the user: the Telegram login and messages are kept on {{host}}, and the owner of that server is technically able
to open them. Go on if they agree.

{{invited}}- Add the MCP server `telex` with the address `{{address}}`, for all projects, and start its login:
  - Claude Code: `claude mcp add --transport http --scope user telex {{address}}`, then the login, which wants a terminal:
    on macOS `script -q /dev/null claude mcp login telex`, on Linux `script -qec "claude mcp login telex" /dev/null`. On Windows, or
    if that fails, ask the user to start a new session, type `/mcp`, choose `telex` and `Authenticate`
  - Codex: `codex mcp add telex --url {{address}}`, and if no login page opens, `codex mcp login telex`
  - Another program: a remote MCP server (Streamable HTTP) with sign-in by OAuth, added the way that program does it
- The login command waits for the user: let it run for up to 15 minutes. A page opens in their browser. If they logged in
  there before, it only asks to press Allow. Otherwise it shows a QR code, and they scan it with the phone: Telegram > Settings >
  Devices > Link Desktop Device. If Telegram asks for their cloud password, they type it on that
  page. Never ask for a password or a login code in this chat.
- The tools may appear only in a new session: say so if you do not see them. The first thing to try: `chats` with `unanswered=true`.

To disconnect, the user ends the session Telex in Telegram, Settings > Devices.
