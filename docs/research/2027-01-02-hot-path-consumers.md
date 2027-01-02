# Hot path: every computation and who takes its result

- **Ask:** list the work on the hot path, delete what nobody uses, do once what a loop repeats, put off what nobody waits for, then speed up the rest.
- **Path:** `local.Server.call_tool` → the tool in `server.py` → `tg.Log` / `memory.Memory` → `lay` → `out`; and for each message that comes: `brief` → `put` → `index` → `notify`.
- **Measured on:** a synthetic log (20,000 messages, 200 chats, Cyrillic), Linux, 4 cores, no network. Medians of 3 alternating runs of the old and the new code. On a live account the time of Telegram comes on top.

## Deleted: nobody took the result

| Computation | Who took it | Now |
|---|---|---|
| JSON of the whole answer in `_fit`, to learn its length | nobody: `out` made the same JSON again | `shown` uses the one that was made |
| The finished answer parsed back from JSON in `told`, on the event loop | `ids_in`, which needs only ids | the ids are taken from the object that became the JSON |
| `tops()`: a copy of the newest message of every chat, on every call | `told`, only for a remote client and outside of a batch | made only then; `send` looks up its one chat |
| About 25 fields of `brief` for the last message of each listed chat | nobody: `chats` shows 6 | `view.glance` |
| `brief` of the last message of every private chat in `learn_names` | only those older than the log | the date is looked at first |
| The span rewritten, in a transaction of its own, when a known page is read again | nobody: the same numbers | left alone when it covers the page |
| `changed.notify()` after a write that changed nothing | wakes `keep`, `events`, `news`, which find nothing | only if a row changed |
| The second search of the log in one `search` | needed only if Telegram's answer changed the log | repeated only if something was written |
| `count(DISTINCT segid)`, a walk over the word index after each batch of news | `tidy`, which asks "more than one?" | the first and the last key are compared |
| The list of arguments of all tools, on every call | only those of the tool that is called | that one is looked up |

## Done once instead of in a loop

| Computation | Was | Now |
|---|---|---|
| Logs read for `chats messages=N` | a thread and a line to the file for each chat; the threads waited for one another | one trip for all (`fresh_reads`) |
| Whether the log can be trusted (`behind`, `skipped`, `unchecked`) | for each chat of an answer | once for all (`fresh`, `trusted`) |
| Tags of the word index | a regular expression for each message | remembered |
| Words that give away an order to the agent | looked for again for each of 9 signs | each word once |

## Could wait, and why it was left

- **The line in `calls.jsonl`** is written before the answer goes out. It takes 22 µs. Written later, it would be lost in the crash it should explain.
- **Messages just read are put into the log before the answer.** The next `search` and the check in `send` rely on them (P1).
- Joining the word index and carrying the journal to the file already run after the writes (`Log.keep`).

## Tried and taken back

- Remembering which words are in `vocabulary`, to skip their `INSERT OR IGNORE`: about 2% more on the backfill. After a failed transaction a remembered word that is not in the file would never be found, so it needed a guard that was not worth it.
- `str.translate` to drop joiners: 20 times slower than `re.sub` on Cyrillic. Two `replace` are faster than both.

## Result

| Call | Before, ms | After, ms | |
|---|---|---|---|
| `chats messages=10`, 25 chats | 39.5 | 9.9 | −75% |
| `chats` | 1.37 | 0.84 | −39% |
| `read` 30, log | 1.10 | 0.78 | −29% |
| `read` 30, asks Telegram | 1.84 | 1.41 | −23% |
| `read` 200, log | 5.30 | 4.61 | −13% |
| `read` 5,000, log | 95.0 | 79.9 | −16% |
| `search` 30, log | 2.26 | 1.94 | −14% |
| `search` 200, log | 6.96 | 6.51 | −6% |
| a page of 100 old messages written | 11.0 | 10.6 | −4% |
| one new message written | 0.26 | 0.25 | within noise |
| look for pieces of the word index, 200,000 messages | 0.099 | 0.002 | −98% |

The answers of all 21 calls and the tables of the log were the same before and after, compared by hash. What is left of a write is SQLite: the word index and the commit.
