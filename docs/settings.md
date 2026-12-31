# Settings

Everything is in one file, `~/.config/telex.toml` (on Windows `%USERPROFILE%\.config\telex.toml`). `telex setup` writes the
first three lines. After a change run `telex start`.

```toml
api_id = 1234567
api_hash = "..."
accounts = ["main", "work"]     # the first one is used when none is named
```

## Which history is kept

Without any setting the whole past of private chats and groups is read, one page of 100 messages a second at most. Bots,
channels, and groups that are public or have more than 1000 members are left out.

```toml
[history]
keep = ["people", "groups", "folder Work", "@some_channel"]  # also: bots, crowds, channels, a name, an id
skip = ["Family chat"]
pace = 1.0            # seconds between two pages; it only ever gets slower
most_mb = 0           # stop when the file of messages is this big; 0: no limit

[history.work]        # one account; `work = false` under [history] switches it off there
keep = ["people"]
```

To switch it off, put `history = false` above all sections. What you read or receive is still kept.

`telex history` shows how far it is. A message takes about 840 bytes, so a million takes 0.84 GB. Telex stops reading the
past when less than 1 GB of the disk is free.

## Words of voice messages

Off until you name a speech service of your own. It gets each recording as `file` in a form, the way Whisper servers do,
and answers `{"text": "..."}`.

```toml
[voice]
url = "http://127.0.0.1:8000/v1/audio/transcriptions"
token = ""                    # if the service wants one
old_ones_between = [0, 9]     # hours for recordings older than a day; without this line, at any time
```

## Words in pictures

Off until you name a program that prints what it reads.

```toml
[pictures]
command = ["tesseract", "{file}", "-", "-l", "eng"]
history = false               # true: old pictures too
```

## Attachments that may be deleted

Telex keeps the words of a deleted message, but Telegram does not give its file any more. With this section every photo,
recording, video and document that a person sends you in a private chat is saved at once. `telex file` then finds it even
when the message is gone.

```toml
[attachments]
days = 14             # then the file goes, unless its message was deleted: those stay
largest_mb = 50
```

What may be seen only once is not saved. Nothing is saved when less than 1 GB of the disk is free.

## Where things are

| What | Where |
|---|---|
| Logins, messages, copies of channels, attachments | `~/.local/state/telex` |
| What was changed, by which command | `~/.local/state/telex/audit.jsonl` |
| Settings | `~/.config/telex.toml` |

`TELEX_STATE` and `TELEX_CONFIG` name other places.
