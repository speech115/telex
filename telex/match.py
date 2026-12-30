import difflib
import hashlib
import json
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass, field

from telethon.tl import types

from . import instead, proof

ENOUGH = 20
EVERYBODYS = (types.DocumentAttributeSticker, types.DocumentAttributeAnimated)
CELLS = 25_000_000
_DMASK_BITS_CAP = 32_000_000


@dataclass(slots=True)
class Post:
    id: int
    part: int
    message: object
    looks: list


@dataclass(slots=True)
class Found:
    pairs: dict[int, list] = field(default_factory=dict)
    guessed: set[int] = field(default_factory=set)
    lost: list[int] = field(default_factory=list)
    unsure: set[int] = field(default_factory=set)
    alike: int = 0
    placed: int = -1


def look(value) -> tuple:
    if isinstance(value, types.Photo):
        return "photo", *measure(value)
    names = [a.file_name for a in value.attributes if isinstance(a, types.DocumentAttributeFilename)]
    return value.mime_type, value.size, *names


def measure(photo) -> tuple:
    sizes = [(s.w, s.h) for s in photo.sizes or [] if hasattr(s, "w")]
    return max(sizes, key=lambda x: x[0] * x[1], default=())


def things(value) -> list:
    if isinstance(value, proof.FILES):
        return [value]
    if isinstance(value, list | tuple):
        return [found for v in value for found in things(v)]
    if isinstance(value, types.WebPage) or not (isinstance(value, types.TLObject) or hasattr(value, "to_dict")):
        return []
    return [found for k in proof.field_names(value) if k != "alt_documents" for found in things(getattr(value, k, None))]


def seen(message, by_look: bool = False, ids: dict[int, int] | None = None) -> tuple:
    media, files = message.media, things(message.media)
    if files:
        held = tuple(look(x) if by_look else (ids or {}).get(x.id, x.id) for x in files)
    elif isinstance(media, types.MessageMediaPoll):
        held = (media.poll.question.text,)
    else:
        bare = media is None or isinstance(media, types.MessageMediaWebPage)
        held = (None,) if bare else (type(media).__name__.removesuffix("Live"), *instead.facts(media))
    return (message.message or "").strip(), held


def likeness(message) -> str:
    held = [x.id for x in things(message.media)]
    return hashlib.sha256(json.dumps([(message.message or "").strip(), held]).encode()).hexdigest()


def posts(versions: list[tuple], ids: dict[int, int], sent: dict[int, str], text: int, caption: int) -> list[Post]:
    found = []
    for forms in versions:
        first, tail = forms[0], []
        looks = [("told", first.id), ("sent", sent.get(first.id))]
        for m in forms:
            whole = [seen(m), seen(m, ids=ids), seen(m, by_look=True)]
            looks += whole
            pieces = instead.cut(m.message or "", m.entities, caption if things(m.media) else text, text)
            if len(pieces) > 1:
                looks += [(pieces[0][0], held) for _, held in whole]
                tail = pieces[1:]
        found.append(Post(first.id, 0, first, looks))
        found += [Post(first.id, n, first, [(words, (None,))]) for n, (words, _) in enumerate(tail, 1)]
    unit, order = lambda post: post.message.grouped_id or f"alone {post.id}", {}
    for post in found:
        order.setdefault(unit(post), len(order))
    return sorted(found, key=lambda post: (order[unit(post)], post.part > 0))


def known(message, looks: set, link: str) -> tuple | None:
    told = instead.told_of(message.message, link)
    ways = [("told", told)] if told else [("sent", likeness(message)), seen(message), seen(message, by_look=True)]
    return next((way for way in ways if way in looks), None)


def align(waiting: list[Post], copy: list, link: str, recorded: bool) -> Found:
    looks = {way for post in waiting for way in post.looks}
    right = [known(m, looks, link) or ("note", m.id) for m in copy]
    there = set(right)
    left = [next((way for way in post.looks if way in there), ("lost", n)) for n, post in enumerate(waiting)]
    da = [post.message.date for post in waiting]
    db = [m.date for m in copy]

    def fits(i: int, j: int) -> bool:
        return left[i] == right[j] and db[j] >= da[i]

    row = trusted(longest(left, right, fits, da=da, db=db), waiting)
    posts, copies = Counter(left), Counter(right)
    once = {i for i, j in row if posts[left[i]] == copies[right[j]] == 1}
    sure, placed = proven(row, once, waiting, right, copy), in_order(row, once, right, copy)
    found, begins, still, i, j = Found(alike=len(row), placed=placed), {}, [], 0, 0
    row = [(x, y) for x, y in row if x in sure or waiting[x].part or under_way(waiting[x])
           or weight(copy[y], right[y]) and not (recorded and x > placed)]  # fmt: skip
    for post in waiting:
        begins.setdefault(post.id, post.part)
    for n, k in [*row, (len(waiting), len(copy))]:
        twins = {post.id: [twin] for post, twin in kin(waiting[i:n], copy[j:k])}
        gap = [post for post in waiting[i:n] if not post.part and post.id not in twins]
        found.pairs |= twins
        found.alike += len(twins)
        found.unsure |= {post.id for post in gap if any(changed(post, m) for m in copy[j:k] if [m] not in twins.values())}
        if n <= placed:
            found.lost += [post.id for post in gap]
        else:
            still += gap
        if n < len(waiting):
            post = waiting[n]
            if post.part == begins[post.id] + len(found.pairs.get(post.id, ())):
                found.pairs.setdefault(post.id, []).append(copy[k])
                found.guessed |= set() if n in sure else {post.id}
        i, j = n + 1, k + 1
    together = Counter(m.grouped_id for m in copy if m.grouped_id)
    albums = {post.message.grouped_id for post in waiting if post.id in found.pairs.keys() - found.guessed
              and together[found.pairs[post.id][0].grouped_id] > 1}  # fmt: skip
    found.lost += [post.id for post in still if post.message.grouped_id in albums]
    return found


def under_way(post: Post) -> bool:
    return not post.part and any(name == "sent" and what for name, what in post.looks[:2])


def in_order(row: list, once: set[int], right: list, copy: list) -> int:
    letters = 0
    for i, j in reversed(row):
        letters += weight(copy[j], right[j]) if i in once else 0
        if letters >= ENOUGH:
            return i
    return -1


def proven(row: list, once: set[int], waiting: list[Post], right: list, copy: list) -> set[int]:
    after, sure = None, set()
    for i, j in reversed(row):
        if weight(copy[j], right[j]) >= ENOUGH and (i in once or i + 1 in sure and after == (i + 1, j + 1)):
            sure.add(i)
        after = i, j
    if any(under_way(waiting[i]) for i in sure):  # Telegram takes a request whole or not at all
        sure |= {i for i in once if under_way(waiting[i])}
    albums = {copy[j].grouped_id for i, j in row if i in sure} - {None}
    return sure | {i for i, j in row if copy[j].grouped_id in albums}


def weight(message, way: tuple) -> int:
    if isinstance(way[1], int):
        return ENOUGH
    exact = way in (("sent", likeness(message)), seen(message))
    words, held = seen(message, by_look=not exact)
    return ENOUGH if own_file(message, held) else len(words) + sum(len(h) for h in held if isinstance(h, str))


def own_file(message, held: tuple) -> bool:
    marks = [a for x in things(message.media) for a in getattr(x, "attributes", None) or []]
    known = any(isinstance(h, int) or isinstance(h, tuple) and h[0] != "photo" for h in held)
    return known and not any(isinstance(a, EVERYBODYS) for a in marks)


def trusted(row: list, waiting: list[Post]) -> list:
    best = score = keep = place = 0
    for n, (i, _) in enumerate(row, 1):
        score += 1 - sum(1 for post in waiting[place:i] if not post.part)
        place = i + 1
        if score and score >= best:
            best, keep = score, n
    return row[:keep]


def changed(post: Post, twin) -> bool:
    when = post.message.edit_date
    return bool(when) and post.message.date <= twin.date <= when


def kin(posts: list[Post], copies: list) -> list[tuple[Post, object]]:
    found = [(post, twin) for post in posts for twin in copies if not post.part and changed(post, twin) and same_file(post, twin)]
    posts, copies = Counter(post.id for post, _ in found), Counter(twin.id for _, twin in found)
    return [(post, twin) for post, twin in found if posts[post.id] == copies[twin.id] == 1]


def same_file(post: Post, twin) -> bool:
    held = seen(twin)[1]
    return own_file(twin, held) and any(held == h for _, h in post.looks[2:])


def longest(a: list, b: list, fits, *, da: list | None = None, db: list | None = None) -> list[tuple[int, int]]:
    found, jobs = [], [(0, len(a), 0, len(b))]
    while jobs:
        i, n, j, m = jobs.pop()
        while i < n and j < m and fits(i, j):
            found.append((i, j))
            i, j = i + 1, j + 1
        if i == n or j == m:
            continue
        if (n - i) * (m - j) <= CELLS:
            found += exact(i, n, j, m, fits, a=a, b=b, da=da, db=db)
        elif marks := anchors(a, b, (i, n, j, m), fits):
            for x, y in [*marks, (n, m)]:
                jobs.append((i, x, j, y))
                i, j = x + 1, y + 1
            found += marks
        else:
            blocks = difflib.SequenceMatcher(None, a[i:n], b[j:m], autojunk=False).get_matching_blocks()
            found += [(i + x + k, j + y + k) for x, y, size in blocks for k in range(size) if fits(i + x + k, j + y + k)]
    return sorted(found)


def _exact_dp(i: int, n: int, j: int, m: int, fits) -> list[tuple[int, int]]:
    best = [[0] * (m - j + 1) for _ in range(n - i + 1)]
    for x in range(n - i - 1, -1, -1):
        for y in range(m - j - 1, -1, -1):
            best[x][y] = 1 + best[x + 1][y + 1] if fits(i + x, j + y) else max(best[x + 1][y], best[x][y + 1])
    found, x, y = [], 0, 0
    while x < n - i and y < m - j and best[x][y]:
        if fits(i + x, j + y):
            found.append((i + x, j + y))
            x, y = x + 1, y + 1
        elif best[x][y + 1] == best[x][y]:
            y += 1
        else:
            x += 1
    return found


def exact(i: int, n: int, j: int, m: int, fits, *, a=None, b=None, da=None, db=None) -> list[tuple[int, int]]:
    h, w = n - i, m - j
    if h <= 0 or w <= 0:
        return []
    if a is None or b is None:
        return _exact_dp(i, n, j, m, fits)
    # Build reversed bitmasks: bit (w - 1 - y) corresponds to b[j + y] so forward traceback matches DP tie-breaking.
    pos_mask: dict = {}
    for y in range(w):
        key = b[j + y]
        pos_mask[key] = pos_mask.get(key, 0) | (1 << (w - 1 - y))

    use_dates = da is not None and db is not None
    mono = True
    d_dates: list = []
    d_masks: list[int] = []
    if use_dates:
        mono = all(db[k] <= db[k + 1] for k in range(j, m - 1))
        if not mono:
            by_date: dict = {}
            for y in range(w):
                d = db[j + y]
                by_date[d] = by_date.get(d, 0) | (1 << (w - 1 - y))
            if len(by_date) * w > _DMASK_BITS_CAP:
                return _exact_dp(i, n, j, m, fits)
            d_dates = sorted(by_date)
            suffix = 0
            d_masks = [0] * len(d_dates)
            for idx in range(len(d_dates) - 1, -1, -1):
                suffix |= by_date[d_dates[idx]]
                d_masks[idx] = suffix

    full = (1 << w) - 1
    v = full
    rows = [0] * h
    for x in range(h - 1, -1, -1):
        mask = pos_mask.get(a[i + x], 0)
        if mask and use_dates:
            dx = da[i + x]
            if mono:
                cut = bisect_left(db, dx, j, m) - j
                mask &= (1 << (w - cut)) - 1 if cut < w else 0
            else:
                idx = bisect_left(d_dates, dx)
                mask &= d_masks[idx] if idx < len(d_dates) else 0
        if mask:
            u = v & mask
            v = ((v + u) | (v - u)) & full
        rows[x] = v

    found, x, y = [], 0, 0
    while x < h and y < w:
        if fits(i + x, j + y):
            found.append((i + x, j + y))
            x, y = x + 1, y + 1
        elif (rows[x] >> (w - 1 - y)) & 1:
            y += 1
        else:
            x += 1
    return found


def anchors(a: list, b: list, part: tuple, fits) -> list[tuple[int, int]]:
    i, n, j, m = part
    times, others = Counter(a[i:n]), Counter(b[j:m])
    where = {key: y for y, key in enumerate(b[j:m], j) if others[key] == 1}
    ends, marks, before = [], [], {}
    for x in range(i, n):
        y = where.get(a[x]) if times[a[x]] == 1 else None
        if y is not None and fits(x, y):
            place = bisect_left(ends, y)
            before[x, y] = marks[place - 1] if place else None
            ends[place : place + 1], marks[place : place + 1] = [y], [(x, y)]
    row, at = [], marks[-1] if marks else None
    while at:
        row.append(at)
        at = before[at]
    return row[::-1]
