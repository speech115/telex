# ChatGPT and claude.ai

Agents on the same computer need nothing from this page. Apps that run elsewhere, such as ChatGPT and claude.ai, reach
Telex over MCP, and for that it needs a public `https` address. Everything behind that address is your whole Telegram, so
set this up only if you know how to run a server.

1. Install Telex on a machine that is always on, and connect your account there. On a machine without a screen
   `telex setup` works in the terminal.
2. Point an `https` address at `http://127.0.0.1:8766` on that machine, for example with a Cloudflare Tunnel or Caddy.
   `port = 8766` in the settings names another port.
3. Say which address it is:

   ```sh
   telex remote https://telex.example.com
   telex start
   ```

   It asks for a new password and shows a QR code for an authenticator app.
4. In the app add an MCP server (a connector) with the address `https://telex.example.com/mcp`. It opens a Telex page that
   asks for the password and the code.

In ChatGPT Telex also offers events: a new message can wake a chat by itself.

To close the door, remove `public_url` from the settings and run `telex start`. To forget every app that was let in, delete
`~/.local/state/telex/oauth.json` first.

To give other people a Telex of their own on your server, see [host.md](host.md).
