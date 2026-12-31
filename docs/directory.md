# Telex in the directories of Claude and ChatGPT

What to paste into the forms, and what has to be true before that. Rules read on 28 December 2026; read them again on the
day you submit: [Claude](https://claude.com/docs/connectors/building/submission),
[its review criteria](https://claude.com/docs/connectors/building/review-criteria),
[ChatGPT](https://developers.openai.com/plugins/plugin-guidelines).

## Before

- [ ] A public host runs at its permanent address ([host.md](host.md), "A public host"); `/help`, `/privacy` and `/terms` open there
- [ ] `operator` and `contact` name a real person or company and a mailbox that somebody reads
- [ ] Somebody has read the privacy page against how the server is really run: where it stands, backups, who has access
- [ ] A custom connector in Claude at this address logs in, and every tool below was called from a conversation
- [ ] The same in ChatGPT
- [ ] A second Telegram account with invented chats, for reviewers. They ask for access by email; nothing goes into the form
- [ ] A paid plan of Claude; for ChatGPT, a verified identity in the OpenAI Platform

## The listing

| | |
|---|---|
| Name | Telex |
| One line | Search, read and answer your Telegram chats |
| Address | `https://ADDRESS/mcp`, OAuth, sign-in required |
| Categories | Communication, Productivity |
| Documentation, privacy, terms | `https://ADDRESS/help`, `/privacy`, `/terms` |
| Icon | [assets/logo.png](assets/logo.png) |
| Reads or writes | Both |
| What users need first | A Telegram account, a computer, and the phone with Telegram to scan a QR code |

Description:

> Telex connects your assistant to your own Telegram account. Ask who is still waiting for an answer, find the message where
> something was agreed, sum up a group chat, open an attachment, or prepare a reply.
>
> Connect by scanning a QR code in Telegram, Settings > Devices. Telex can read and search chats, save drafts, send and edit
> your messages, react, and mark chats as read. It cannot delete messages, manage groups or change your account. Messages from
> Telegram itself with login codes are never shown to the assistant.
>
> Telex is an independent open-source program and is not affiliated with Telegram. To disconnect, end the session Telex in
> Telegram, Settings > Devices: the server then deletes your data.

Examples:

1. Whom have I not answered in Telegram?
2. Find the message where we agreed on the delivery date, and quote it with its date.
3. Draft an answer to Anna in Telegram, but do not send it.

## The tools

| Tool | Reads only | Destructive | Why |
|---|---|---|---|
| `chats`, `read`, `search`, `about`, `file`, `read_draft` | yes | no | Change nothing in Telegram |
| `send` | no | yes | A sent message is seen by others and cannot be taken back here |
| `edit_message` | no | yes | The earlier text is overwritten |
| `draft_message` | no | yes | Can overwrite or clear a draft, only with the mark of that draft |
| `react`, `mark_read` | no | no | A reaction can be taken back; no content is lost |

All of them reach an outside service (`openWorldHint`).

## The questions to answer with care

- **Whose API is it?** Telegram's, a third party's that you do not control. Say exactly that. Telegram publishes this API for
  independent apps, each with an `api_id` of its own, under [these terms](https://core.telegram.org/api/terms).
  Claude also asks to confirm a rule about first-party APIs: read its wording, and ask `mcp-review@anthropic.com` if this does not fit it.
- **Personal data?** Yes: private messages, also of people who do not use Telex.
- **Payment?** On the website, before the login. Nothing is sold inside the assistant: ChatGPT does not allow digital subscriptions there.

## What may go wrong

- ChatGPT says that it does not approve unofficial connectors to services of others, and that a plugin must not collect
  passwords. The login page asks for the cloud password of Telegram, because Telegram requires it after the QR code. A similar
  plugin is listed there all the same, but do not count on it.
- [Telegram's rules on content](https://telegram.org/tos/content-licensing) restrict what may be done with its data and AI, and ask for the consent of the people concerned.
  Everybody on the host shares one `api_id`: if Telegram closes it, Telex stops for all of them.
- If a directory refuses, the front page of the host still connects each assistant by address.
