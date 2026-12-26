from types import SimpleNamespace

import pytest
from telethon import errors
from telethon.tl import functions as f
from telethon.tl import types as t
from test_clone import GROUP, HERE, NOW, THERE, Telegram, post

from telex import clone, clones

MADE = 900
PHOTO = t.Photo(5, 6, b"r", NOW, [t.PhotoSize("x", 9, 9, 9)], 2, video_sizes=[t.VideoSize("u", 9, 9, 9)])


class Dressed(Telegram):
    """Telegram with pictures, descriptions and groups; it repeats posts in a group once the two are linked."""

    def __init__(self, posts=2, talk=GROUP):
        super().__init__({i: post(i, f"p{i}") for i in range(2, 2 + posts)})
        self.looks = {c: SimpleNamespace(about="", chat_photo=t.PhotoEmpty(0), linked_chat_id=None) for c in (HERE, THERE, GROUP, MADE)}
        self.looks[HERE] = SimpleNamespace(about="о канале", chat_photo=PHOTO, linked_chat_id=talk)
        self.looks[GROUP] = SimpleNamespace(about="о чате", chat_photo=PHOTO, linked_chat_id=HERE)
        self.done, self.refuse, self.got = [], (), None
        self.chats[GROUP] = {}

    async def download_media(self, what, file):
        self.got = what
        return b"jpg"

    async def upload_file(self, data, file_name):
        return data

    async def __call__(self, r):
        if isinstance(r, f.channels.GetFullChannelRequest):
            chats = [SimpleNamespace(id=GROUP, title="чат")]
            return SimpleNamespace(full_chat=self.looks[r.channel], chats=chats)
        if isinstance(r, f.channels.GetSendAsRequest):
            return t.channels.SendAsPeers([t.SendAsPeer(t.PeerChannel(THERE))], [], [])
        if type(r) in self.refuse:
            raise errors.BadRequestError(r, "PHOTO_CROP_SIZE_SMALL", 400)
        if isinstance(r, f.messages.EditChatAboutRequest):
            self.looks[r.peer].about = r.about
        elif isinstance(r, f.channels.EditPhotoRequest):
            self.looks[r.channel].chat_photo = t.Photo(7, 0, b"", NOW, [], 2)
        elif isinstance(r, f.channels.CreateChannelRequest):
            assert r.megagroup and r.title == "[Clone] чат"
            self.chats[MADE] = {}
            self.done.append(r)
            return SimpleNamespace(chats=[SimpleNamespace(id=MADE)])
        elif isinstance(r, f.channels.TogglePreHistoryHiddenRequest):
            raise errors.ChatNotModifiedError(r)
        elif isinstance(r, f.channels.SetDiscussionGroupRequest):
            assert not self.sent, "linked after the first post"
            self.looks[r.broadcast].linked_chat_id = r.group
        else:
            return await super().__call__(r)
        self.done.append(r)


@pytest.fixture
def home(tmp_path):
    return tmp_path


async def test_a_new_copy_gets_the_picture_and_the_words_once(home):
    tg = Dressed(talk=None)
    assert (await clones.sync(tg, home, HERE, THERE))["posts"]["ok"]
    assert tg.looks[THERE].about == "о канале" and isinstance(tg.looks[THERE].chat_photo, t.Photo)
    assert tg.got.id == PHOTO.id and not tg.got.video_sizes and len(tg.done) == 2
    tg.looks[THERE].about = ""
    await clones.sync(tg, home, HERE, THERE)
    assert len(tg.done) == 2, "the owner took it away"


async def test_what_the_owner_chose_stays(home):
    tg = Dressed(talk=None)
    tg.looks[THERE].about, tg.looks[THERE].chat_photo = "моё", t.Photo(8, 0, b"", NOW, [], 2)
    await clones.sync(tg, home, HERE, THERE)
    assert not tg.done and tg.looks[THERE].about == "моё"


async def test_a_refused_picture_does_not_stop_the_copy(home):
    tg = Dressed(talk=None)
    tg.refuse = (f.channels.EditPhotoRequest,)
    posts = (await clones.sync(tg, home, HERE, THERE))["posts"]
    assert posts["ok"] and posts["look_refused"] == {"photo": "BadRequestError"}


async def test_a_group_is_made_only_when_asked_for(home):
    tg = Dressed()
    result = await clones.sync(tg, home, HERE, THERE)
    assert MADE not in tg.chats and "missing" in result["comments"]
    with pytest.raises(clone.Stop, match="before the first post"):
        await clones.sync(tg, home, HERE, THERE, comments=True)
    assert MADE not in tg.chats


async def test_the_group_is_linked_and_dressed_before_the_first_post(home):
    tg = Dressed()
    result = await clones.sync(tg, home, HERE, THERE, comments=True)
    assert tg.looks[THERE].linked_chat_id == MADE and tg.looks[MADE].about == "о чате"
    assert "missing" not in result["comments"] and tg.sent
