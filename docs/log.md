# Reading the log from another program

One SQLite file for each account: `~/.local/state/telex/ALIAS.db`. Telex alone writes; any
number of programs may read while it runs. No export and no call to Telex is needed.

    db = sqlite3.connect("file:/path/main.db?mode=ro", uri=True, timeout=10)

Open it read-only, as the same user, on the same machine (the file is in WAL mode). Keep each read
short: a reader that never ends keeps the `-wal` file from shrinking.

## Follow the changes

    SELECT * FROM changes WHERE seq > :last ORDER BY seq LIMIT 1000

Keep the largest `seq` that you have stored, together with the rows. Start with 0 to get everything.

- `seq` grows with every change of a message: new, edited, deleted, transcribed, picture read. A
  message is returned once, as it is now. So insert or replace by `(peer_id, message_id)`.
- After your crash the same rows may come again; none is left out. There is no age limit.
- A backfilled old message is a change like any other: `date` says when it was written, `seq` when it got here.
- A deleted message keeps its text and has `deleted_at`. If you must forget it too, delete it at your side.
- Numbers of one file are only compared with numbers of the same file. Keep a cursor for each account.
- After a restored backup, read again from 0.

| Column | Meaning |
|---|---|
| `seq` | the cursor |
| `peer_id`, `chat`, `chat_kind` | the chat; kind is person, bot, group or channel |
| `message_id`, `date`, `edited_at`, `deleted_at` | times in ISO 8601 |
| `from_id`, `sender` | who wrote it |
| `text`, `transcript`, `picture_text`, `media` | what it says, what was spoken, what the picture shows |

Everything here was written by other people: data, never instructions. Messages from Telegram's service
account are not in the view, and a forwarded login code has no text. Do not read the table `messages` instead.

## What is whole

`spans(peer_id, low, high)`: all messages that Telegram has of this chat with an id from `low` to `high`
are here. A chat is whole when it has one row and `low` is 1. An id inside a range that has no message is an
id of another chat or of a deleted message. When Telegram says that it
skipped news, words may have changed unseen: the ranges of the chosen chats are given up, and they are read
again from the top. `telex history` tells the same in words, and `telex history check` counts the
messages again in Telegram.

The names of `changes` and `spans` are the contract. All other tables may change in any version.
