# Start a clone in the background

Run `tg clone init SOURCE --start --json` to create or reopen a destination and return its private link immediately after initialization. The channel may still be empty when the command returns. Plain `init` only prepares the destination.

The worker runs on the clone host with the same account and session role. It runs `sync --posts-first --resume-on-flood`, including link repairs and skipping pin synchronization, then a direct `verify` once the history is exhausted. It does not request media downloads for verification. Flood waits release the session. Repeated waits without progress stop the job.

Use `tg clone status` for the job state, last stage update and progress log path. The host keeps private `sync.json` and `verify.json` reports beside the log. An active job holds a per-clone lock. After an interruption, repeat the same start command to resume from durable mappings. A completed job can still have expected losses and unchecked properties. Inspect the reports before claiming parity.

## Repeated checks

Use `tg clone verify SOURCE --incremental` to reuse clean pairs across checks. Both histories are still read to detect edits and deletions. The cache is most useful with `--hash-media` or `--fast-media` when repeated downloads are expensive. It adds local fingerprinting work, so plain verification is faster for simple text. See `metadata.incremental` for reused and checked counts.

Progress is reported separately for posts, discussion and pins. A resumed scan without a reliable total shows throughput and counts only. Estimates exclude future Telegram rate limits.

# Prioritize channel posts

Run `tg clone sync SOURCE --posts-first` on an initialized clone. The flag applies to this invocation, including each source selected by `--all`. The first unlimited sync of an empty clone also prioritizes posts, without enabling the flag's additional presentation changes. Unlimited retries keep this priority until the discussion cursor advances. Limited and subsequent ordinary syncs use alternating windows. Leave the discussion linked so Telegram creates anchors for the copied posts.

A post that replies to a pending comment waits for the necessary discussion history. Once that dependency is resolved, copying resumes with the post. Deleted targets and inaccessible discussions can still prevent exact replies. The existing `--limit` counts copied batches across both histories. An album counts as one batch. A run that reaches its limit before the last post may need another flagged run to finish presentation.

For broadcast channels the flagged pass checks the profile and repairs internal links. Link edits use the destination ID map, including for references to later posts. They can produce an edited marker. Supported links include t.me/username/id and t.me/c/channel/id in the description and URL entities in mapped posts. External links and unresolved targets stay unchanged. If a linked comment is copied later in the same run, the final pass retries the link. Links to comments still outside the copied range can be retried on a later flagged run. Edits that would drop formatting are skipped. Telegram can reject edits or omit messages from URL search. Verification expects resolved internal links to point to the clone, even for older clones. Run with `--posts-first` to repair supported links.

Use `tg clone sync SOURCE --pins` to add missing pins in posts, groups, discussions and forums and restore the relative order of pinned topics. Manual pins stay in place. Each missing pin can require a separate write and a long FloodWait. Run this later or combine it with `--posts-first`. The flag applies to one run. Without it, sync skips pin writes even during background copying. Telegram can still pin automatic forwards itself. The `--posts-first` flag controls closed and hidden topic states independently. Topic placement and pin differences are checked independently by verification.

### Initial settings

A newly created destination retains its creation marker until profile and settings requests complete. On creation, copy the available reaction selection and per-message limit, plus forum tabs, sidebar and message view for forums. Appearance settings are attempted only where the account has access, without purchases. Welcome templates require management rights on both peers. Creation reads existing destination templates before adding missing entries. Restrictions, slow mode, participant rights and community membership are compared only. Paid reactions are never enabled explicitly. Telegram refusals are reported. Re-running init on a completed clone leaves these settings alone.

### Source poll activity

Clone sync reads the visible poll options and results. It never votes or retracts a vote. Hidden breakdowns remain unavailable. A poll snapshot cannot be used for voting and must be treated as a degradation.

### Resumption

Use `tg clone sync SOURCE --resume-on-flood` for a single clone without `--limit`. Each retry opens a new session after the server wait plus one second. All attempts share the runtime cap. When there is too little time left the rate limit error is returned. The final sync report combines copy counts and recorded degradations across attempts in the same invocation. A further flood without progress after waiting returns the rate limit error. Committed mappings persist across attempts.

### File checks

Use `tg clone verify SOURCE --fast-media --json` for an alternative to full downloads. In `metadata.media_hashes`, `same_object` counts shared Telegram references by type, ID, data center, byte size and photo variant. This does not certify independent byte reads. `server_hashes` counts pairs compared using contiguous, aligned SHA-256 blocks covering both files. Missing or incompatible ranges fall back to local hashing. `downloaded` counts successful local comparisons, including cache hits. The three method counts include differences. Blocked and incomplete pairs remain unchecked. Fast ETA uses completed pairs. Progress is written to stderr.

Use `tg clone verify SOURCE --hash-media --json` to download both sides of each mapped pair in the sample. Allow for the combined transfer volume. Progress on stderr counts processed attachment pairs, including unchecked pairs. Verified pairs include both matches and differences. Throughput uses combined bytes read. Before any download, stderr shows planned bytes for source and destination separately. Totals use known downloadable sizes and count repeated cache keys once per side and leg. They exclude blocked pairs and unknown sizes. Byte progress counts each prefix once across retries. ETA extrapolates from that progress and includes elapsed waits. Partial reads can leave byte progress below 100% even after all pairs have been processed. Updates occur on incoming chunks or pair boundaries at least ten seconds apart, and at completion. SHA-256 is computed in memory in chunks. The report includes `metadata.media_hashes` with matched, different, unchecked and bytes_read counters. Empty or truncated payloads fail verification. The scope includes documents, photos at the largest available still size, covers, web page documents and photos, and extracted RichMessage attachments. Foreign reply previews are compared as metadata. Their attachment bytes remain unchecked because the reply alone cannot establish permission to download the quoted file. Other variants and unmapped messages have no byte certification.

## Check the result

Run `tg clone verify SOURCE --json`. Inspect `metadata.pending_posts` and `metadata.pending_comments` even when `ok` is true. A consistent copied prefix can still have a backlog. With `--limit`, these counts cover only the sample. The verifier checks text, formatting, grouping, order, mapped replies and media presentation. Review `expected_degradations` separately. Verification does not certify byte equality, every pin or original timestamps and view counts. See the [field inventory](clone-fidelity.md).

## Performance and safety

- The forward quota is shared by account alias and bucket in one state directory. It counts messages in a rolling hour, including reserved attempts that fail. Existing older builds and other hosts do not participate. Respect Telegram's reported cooldown even when local quota remains.
- Link edits use their own adaptive pacing with a four-second minimum between requests. A live run on 2026-12-17 hit a 113-second wait on edit attempt 45 after roughly 22 seconds. The interval includes headroom over the observed time per attempt across that run and its cooldown. Telegram can still impose a wait.
- A long destination tail is read with page spacing. A stale file reference gets one refresh attempt after media identity checks. Re-upload remains available if reuse fails. Flood and authorization errors stop the fallback.
- Set `TGCLI_TRACE_FILE` to a private path to inspect `clone_ms`. Stages include nested work and waiting. Adding them double counts time.
- Reproduce the scheduling experiment with `uv run --frozen python scripts/bench-clone.py --priority --repeat 6`. On 2026-12-17, six paired offline trials with 216 post messages and 96 comments reached the last post on send 97 with priority and 153 by default. Both completed in 193 sends. The fixture checks that every item was copied once. Network latency and Telegram limits are absent, so this measures scheduling only.
- Run `uv run --frozen python scripts/bench-clone.py --repeat 5` to check the default scenarios against their committed request and persistence counts. Run `./scripts/gate.sh` for the project checks.

## Visual acceptance

A copied message can occupy the correct position while losing its entire slideshow. Start with the two independent Telegram histories and the ID mapping. Treat the original as the reference. A transport receipt establishes delivery only.

For standalone RichMessage posts, sync forwards the original and reads the result before advancing the cursor. An ordered block fingerprint covers nested formatting, slide order, captions, flags and the attachment IDs. The attachment inventory is sorted because the blocks carry the visible order. Access hashes and temporary file references do not control appearance. An interrupted send carries the fingerprint in its intent so resuming cannot silently accept a damaged copy. Forum placement uses the mapped topic. Mapped text replies, discussion anchors and accessible unprotected foreign replies use InputRichMessage. Readback checks the parent peer, thread, quote and attachment metadata. A refused rich reply stops before any text fallback. Protected rich posts, unsupported album combinations and unresolved parents stop the run. Recovery of an earlier layout-only fingerprint also requires a fresh source read and a match against the current attachment and reply checks. An absent original, ambiguous thread or changed target leaves the intent pending for inspection.

For eligible RichMessage albums, sync forwards the entire group in one request. It checks every item in order, including rich content on a nonleading item, and confirms a single destination group. A new group ID is valid. A split group or lost attachment blocks progress, including on recovery after a crash. Albums requiring a remapped reply cannot use this path. [InputSingleMedia](https://core.telegram.org/constructor/inputSingleMedia) has no RichMessage field.

When a discussion reply points to the mapped post's automatic forward, a missing embedded photo still produces `reply_media_dropped`. If the actual parent carries the same Telegram photo object and matching size variant, the warning includes `parent_photo: {"match": "same_object", "dest_id": 100}` (example parent ID). This observation does not certify the preview's rendering or the file bytes.

Independent verification checks embedded previews on every album member. For equal-size photos, it compares the relative order of unique file IDs retained by both albums, even when another item was reuploaded. For wholly new file IDs, use `--hash-media` to compare accessible file content. Unavailable bytes remain unchecked.

In a live experiment on 2026-12-17, a native forward without attribution preserved all three videos and every block in Saved Messages. In-place edits required unwrapping TextAutoUrl to its text and enabling automatic URL recognition. Telegram then reconstructed the original tree on read-back. Seven repaired posts retained 55 photos and six videos. A manually selected preview also required the original display address without a scheme. The test suite uses synthetic content with these shapes. The live edits were one-off operations.

### Screenshot pairs

Use the same Telegram client build, OS, display scale, theme, font, chat width and language for each pair. Let media load, pause video at the same frame, and match spoiler state and slide number. Capture the entire post body and the same padding. Exclude timestamps and view counts consistently. Capture each slide separately. Never crop out the attachment region or resize one side to force a match.

Place lossless PNGs in private local directories outside the checkout, for example `source/case-01-slide-02.png` and `clone/case-01-slide-02.png` under a single root. The optional test needs ImageMagick 7. Put one expected PNG filename per line in `expected.txt` in the root before capture. The manifest catches slides missing from both sides. Without it the result covers only the files supplied.

```sh
TGCLI_READONLY=1 TGCLI_NO_SEND=1 TGCLI_VISUAL_PAIRS=/private/path/to/pairs \
  uv run --frozen pytest -q tests/test_clone_screenshots.py
```

An empty directory, missing counterpart, size change or single different pixel fails the comparison. The failure prints the path to a temporary difference image. Keep captures and diffs private. Without the environment variable, the real-pair test is skipped. Its synthetic control runs when ImageMagick is available. A passing control says nothing about a real client's rendering.

### Acceptance vocabulary

| Method | Application |
| --- | --- |
| [Visual comparison](https://playwright.dev/docs/test-snapshots) | Compare the rendered post at fixed settings. Pixel differences can expose layout defects that survive structural checks. |
| [Golden file](https://playwright.dev/docs/test-snapshots) | Use the original capture as the trusted reference. Never refresh it from the clone. |
| [Screenshot assertion](https://playwright.dev/docs/api/class-pageassertions) | Fail the test when the rendered body differs. A real Telegram capture is required to claim visual equivalence. |
| [Masking](https://playwright.dev/docs/api/class-pageassertions) | Keep changing interface chrome outside the comparison. The current test accepts pre-cropped pairs only. |
| [Threshold](https://playwright.dev/docs/api/class-pageassertions) | Use zero color tolerance for identical environments. Investigate font and scaling differences before relaxing it. |
| [Maximum differing pixels](https://playwright.dev/docs/api/class-pageassertions) | Require zero changed pixels within each captured region. A small missing spoiler can affect very few pixels. |
| [Parametrization](https://docs.pytest.org/en/stable/how-to/parametrize.html) | Exercise one deliberate loss at a time, including swapped slides and removed inline styles. |
| [Strategies](https://hypothesis.readthedocs.io/en/latest/reference/strategies.html) | Generate histories and interruption points for recovery tests. Generated scenarios cannot establish a client's current rendering. |

The acceptance task is to compare each mapped post against its original, classify every lost visible component, and verify recovery after interrupted delivery. Prototype transport choices against identical source objects. Recommend the option that preserves the observed block tree and attachments. Ask the owner before changing publication order, replacing existing posts or accepting a visible fallback.


## Audit scope

See [the baseline follow-up](clone-fidelity-outcomes.md) for all 62 original items. Native interactive forwards are read back before accepting the mapping. An explicit refusal can produce a marked text snapshot. A snapshot loses interactivity. Poll counts and viewer state can change between reads and are reported separately from changes to the options, correctness or explanation. Verification expects mapped internal links in broadcasts even if the last sync omitted `--posts-first`. Use the reported mismatches to distinguish an outstanding rewrite from damaged text.

### Story replies and detached quotes

[Telegram requires the story author to be the destination of a story reply](https://core.telegram.org/api/stories#replying-to-stories). A separate clone cannot meet that condition. Sync warns about the lost link and counts it in `reply_flattened`. Verification records the original peer and story ID. Neither operation contacts the story author or requests a story view.

For eligible standalone stories in broadcast channels, a rejected copy without attribution can be retried once with the original channel and post visible. Only explicit media or author-copy errors trigger this retry. Both attempts share the same random ID and each reserves its own rate budget. Delivery and crash recovery check the retained origin, story peer, story ID and mention flag. If Telegram supplies full story content on both sides, the checks also cover the attached media, caption, formatting and music. If only a reference is available, verification reports `story_details_unchecked`. A matching reference does not certify the story contents.

For an embedded photo or document quote, sync checks the specific foreign parent even when its chat is reachable. If the parent is unavailable or Telegram explicitly rejects the reply target, sync tries to forward an eligible standalone message without downloading its attachments again. A missing message does not mark the whole chat unavailable. Readback checks the quote, media and mapped forum placement before committing. Changed or missing previews leave an unresolved intent. A refusal to forward a protected message stops this attempt. A rejected message ID can use a labelled excerpt with a reported loss. Telegram's [native reply input](https://core.telegram.org/constructor/inputReplyToMessage) has no field for uploading the original reply preview. When a discussion thread needs a new parent, sync keeps the thread and reports any preview loss. Embedded preview bytes remain unchecked.
