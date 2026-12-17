"""Stream paired Telegram payloads independently without retaining private bytes."""

import hashlib
from dataclasses import dataclass
from time import monotonic

from telethon import errors
from telethon.tl import types

from tgcli import pace
from tgcli.clone import fast_media
from tgcli.media_extract import best_photo_size, photo_best_byte_size
from tgcli.output import note
from tgcli.rich_message import extract_attachments
from tgcli.tg_errors import NOT_REFUSALS


@dataclass
class _Transfer:
    size: int
    received: int = 0
    digest: bytes | None = None


class _Sink:
    def __init__(self, transfer, progress):
        self.transfer = transfer
        self.progress = progress
        self.size = 0
        self.hash = hashlib.sha256()

    def write(self, data):
        self.hash.update(data)
        self.size += len(data)
        self.progress.stats["bytes_read"] += len(data)
        end = min(self.size, self.transfer.size)
        if end > self.transfer.received:
            self.progress.received += end - self.transfer.received
            self.transfer.received = end
        if self.size < self.transfer.size:
            self.progress.show()
        return len(data)


def _files(media, path="", blocked=False):
    if media is None:
        return
    blocked = blocked or bool(
        getattr(media, "ttl_seconds", None) or getattr(media, "noforwards", False)
    )
    if isinstance(media, types.MessageMediaPoll):
        yield from _files(media.attached_media, path + "attached.", blocked)
        for i, answer in enumerate(media.poll.answers or ()):
            yield from _files(answer.media, f"{path}answer.{i}.", blocked)
        yield from _files(media.results.solution_media, path + "solution.", blocked)
        return
    if isinstance(media, types.MessageMediaStory):
        story = media.story
        if isinstance(story, types.StoryItem):
            restricted = blocked or bool(
                story.noforwards
                or story.close_friends
                or story.selected_contacts
                or story.contacts
            )
            yield from _files(story.media, path + "story.", restricted)
            if story.music:
                yield path + "music", None if restricted else story.music
        else:
            yield path + "story", None
        return
    if isinstance(media, (types.MessageMediaPaidMedia, types.MessageMediaInvoice)):
        items = media.extended_media
        for i, entry in enumerate(items if isinstance(items, list) else [items]):
            if entry is not None:
                yield f"{path}paid.{i}", None
    if isinstance(media, types.MessageMediaGame):
        media = media.game
    if isinstance(media, types.MessageMediaWebPage):
        media = media.webpage
    for name in ("photo", "document", "video_cover"):
        file = getattr(media, name, None)
        if file is not None:
            yield path + name, None if blocked else file
    if isinstance(media, types.MessageMediaPhoto) and (media.video or media.live_photo):
        yield path + "motion", None if blocked else media.video


def attachments(item):
    header = getattr(item, "reply_to", None)
    yield from _files(getattr(header, "reply_media", None), "reply.", blocked=True)
    yield from _files(getattr(item, "media", None))
    for index, part in enumerate(
        extract_attachments(getattr(item, "rich_message", None))
    ):
        yield f"rich.{index}.{part.kind}", part.media


def _plan(kind, file, cache):
    options = {}
    if isinstance(file, types.Photo):
        size = photo_best_byte_size(file)
        best = best_photo_size(file)
        if best is None:
            return None
        options["thumb"] = best.type
    elif isinstance(file, types.Document):
        size = file.size
    else:
        return None
    if not size or size < 0:
        return None
    identity = (
        kind,
        type(file),
        file.id,
        file.access_hash,
        file.dc_id,
        size,
        options.get("thumb"),
    )
    return kind, file, options, cache.setdefault(identity, _Transfer(size))


async def _digest(tg, entry, progress, spacing):
    if entry is None or pace.exhausted():
        return None
    kind, file, options, transfer = entry
    if transfer.digest is not None:
        return kind, transfer.digest
    sink = _Sink(transfer, progress)
    try:
        await spacing.wait()
        if pace.exhausted():
            return None
        await tg.download_media(file, file=sink, **options)
    except NOT_REFUSALS:
        raise
    except (errors.RPCError, ValueError):
        return None
    if sink.size != transfer.size:
        return None
    transfer.digest = sink.hash.digest()
    return kind, transfer.digest


def _restricted(item):
    return bool(
        getattr(item, "noforwards", False)
        or getattr(getattr(item, "media", None), "ttl_seconds", None)
    )


def _pairs(source, destination, mapping, blocked, left, right):
    by_id = {m.id: m for m in destination}
    for item in source:
        dest_id = mapping.get(item.id)
        if not dest_id:
            continue
        target = by_id.get(dest_id)
        original = dict(attachments(item))
        copied = dict(attachments(target))
        allowed = not blocked and not _restricted(item) and not _restricted(target)
        for index, key in enumerate(original | copied):
            a = b = None
            if (
                allowed
                and original.get(key) is not None
                and copied.get(key) is not None
            ):
                a = _plan(key, original[key], left)
                b = _plan(key, copied[key], right)
            yield item.id, dest_id, index, key, a, b


def _percent(n, total):
    if not total:
        return "n/a"
    return "100.0%" if n == total else f"{min(99.9, 100 * n / total):.1f}%"


class _Progress:
    def __init__(self, stats, total, source, destination):
        self.stats = stats
        self.total = total
        self.source = source
        self.destination = destination
        self.received = 0
        self.start = monotonic()
        self.last = None

    def show(self):
        now = monotonic()
        stats = self.stats
        verified = stats["matched"] + stats["different"]
        done = verified + stats["unchecked"]
        if self.last is not None and done < self.total and now - self.last < 10:
            return
        self.last = now
        elapsed = now - self.start
        rate = stats["bytes_read"] / 2**20 / elapsed if elapsed else 0
        size = self.source + self.destination
        eta = "pending"
        if done == self.total:
            eta = "finished"
        elif "same_object" in stats and done:
            eta = f"~{round(elapsed * (self.total - done) / done)}s"
        elif self.received and elapsed and self.received < size:
            eta = f"~{round(elapsed * (size - self.received) / self.received)}s"
        if "same_object" in stats:
            note(
                f"[fast-media] processed {done}/{self.total} "
                f"({_percent(done, self.total)}) same_object={stats['same_object']} "
                f"server_hashes={stats['server_hashes']} "
                f"downloaded={stats['downloaded']} "
                f"unchecked={stats['unchecked']} different={stats['different']} "
                f"bytes_read={stats['bytes_read']} ETA {eta}"
            )
            return
        note(
            f"[hash-media] processed {done}/{self.total} "
            f"({_percent(done, self.total)}) "
            f"verified={verified} unchecked={stats['unchecked']} "
            f"different={stats['different']} "
            f"bytes={self.received}/{size} ({_percent(self.received, size)}) "
            f"source={self.source} destination={self.destination} "
            f"{rate:.2f} MiB/s ETA {eta}"
        )


async def compare(tg, legs, mismatches, *, blocked_legs=(), fast=False):
    stats = {"matched": 0, "different": 0, "unchecked": 0, "bytes_read": 0}
    if fast:
        stats.update(same_object=0, server_hashes=0, downloaded=0)
    interval = max(1, pace.MEDIA_INTERVAL_S) if fast else pace.MEDIA_INTERVAL_S
    spacing = pace.Pace(interval, free=0)
    batches = []
    source = destination = 0
    for name, src, dst, mapping in legs:
        left, right = {}, {}
        pairs = list(_pairs(src, dst, mapping, name in blocked_legs, left, right))
        batches.append((name, pairs))
        source += sum(t.size for t in left.values())
        destination += sum(t.size for t in right.values())
    total = sum(len(pairs) for _, pairs in batches)
    if not total:
        return stats
    progress = _Progress(stats, total, source, destination)
    progress.show()
    for name, pairs in batches:
        for source_id, dest_id, index, key, original, copied in pairs:
            decision = None
            if fast and original and copied:
                decision = await fast_media.compare_files(
                    tg, original[1], copied[1], spacing
                )
            if decision:
                method, equal = decision
                stats[method] += 1
            else:
                a = await _digest(tg, original, progress, spacing)
                b = await _digest(tg, copied, progress, spacing)
                equal = None if a is None or b is None else a == b
                if fast and equal is not None:
                    stats["downloaded"] += 1
            if equal:
                stats["matched"] += 1
            else:
                reason = "unchecked" if equal is None else "different"
                stats[reason] += 1
                mismatches.append(
                    {
                        "leg": name,
                        "source_id": source_id,
                        "dest_id": dest_id,
                        "field": "media_sha256",
                        "attachment": index,
                        "path": key,
                        "reason": reason,
                    }
                )
            progress.show()
    return stats
