import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon.errors import MessageNotModifiedError, PeerIdInvalidError
from telethon.tl.types import MessageEntityBold, MessageEntityHashtag, MessageEntityItalic, MessageEntityTextUrl

from tg_migrator.max_client import AmbiguousMaxSendError, MaxAttachment
from tg_migrator.publisher import (
    PostPublisher,
    PreDeliveryPublishError,
    _split_text,
    telegram_entities_to_max_html,
)
from tg_migrator.state import MigrationState
from tg_migrator.selection import ALLOWED_SOURCE_LINK_URL, sanitize_message_text


class FakeTelegramClient:
    def __init__(self, messages):
        self.messages = messages
        self.forwarded = []
        self.edited = []
        self.downloaded = []

    async def get_messages(self, source, ids):
        return [self.messages[value] for value in ids]

    async def forward_messages(self, destination, ids, **kwargs):
        self.forwarded.append((destination, tuple(ids), kwargs))
        return [SimpleNamespace(id=500 + value) for value in ids]

    async def edit_message(self, destination, sent, **kwargs):
        self.edited.append((destination, sent.id, kwargs))

    async def download_media(self, message, file):
        path = Path(file)
        path.write_bytes(b"video-data")
        self.downloaded.append((message.id, path))
        return str(path)


class FakeMaxClient:
    def __init__(self, send_error=None):
        self.uploads = []
        self.sends = []
        self.send_error = send_error

    async def upload(self, path, media_type):
        self.uploads.append((Path(path), media_type))
        return MaxAttachment(media_type, {"token": f"token-{len(self.uploads)}"})

    async def send(self, text_html, attachments):
        self.sends.append((text_html, attachments))
        if self.send_error:
            raise self.send_error
        return "max-mid-7"


def video_message(message_id=1):
    text = "Жирный пост\nРеклама: https://bad.example"
    return SimpleNamespace(
        id=message_id,
        date=datetime(2026, 8, 13, 18, 0, tzinfo=timezone.utc),
        raw_text=text,
        message=text,
        entities=[MessageEntityBold(offset=0, length=6)],
        media=object(),
        video=object(),
        photo=None,
        document=SimpleNamespace(mime_type="video/mp4"),
        file=SimpleNamespace(ext=".mp4", size=25 * 1024 * 1024),
    )


class PublisherFormattingTests(unittest.TestCase):
    def test_chunk_keeps_hashtag_intact_when_there_is_no_nearby_whitespace(self):
        chunks = _split_text("x" * 15 + "—#animeedit", [], limit=20)
        self.assertEqual([text for text, _ in chunks], ["x" * 15 + "—", "#animeedit"])

    def test_exact_existing_vpn_link_keeps_nested_bold_and_spaced_tags(self):
        source = "🙂 Заголовок\n#anime #amv\nЛучший VPN"
        offset = len(source[:-len("Лучший VPN")].encode("utf-16-le")) // 2
        link = MessageEntityTextUrl(offset, len("Лучший VPN"), ALLOWED_SOURCE_LINK_URL)
        bold = MessageEntityBold(offset, link.length)
        text, entities = sanitize_message_text(source, [bold, link])
        self.assertEqual(telegram_entities_to_max_html(text, entities),
                         f'🙂 Заголовок\n#anime #amv\n\n<a href="{ALLOWED_SOURCE_LINK_URL}"><b>Лучший VPN</b></a>')
        self.assertEqual(link.offset, offset)

    def test_anime_tags_and_plain_vpn_are_separated_and_keep_utf16_offsets(self):
        source = "❄️ Название\n\n#аниме #amv\nЛучший VPN\n\nАНИМЕ В ТГ"
        tag = MessageEntityHashtag(len("❄️ Название\n\n".encode("utf-16-le")) // 2, len("#аниме"))
        hidden = MessageEntityTextUrl(source.index("АНИМЕ В ТГ"), len("АНИМЕ В ТГ"), "https://t.me/other")
        text, entities = sanitize_message_text(source, [tag, hidden], source="anime_edit_videoo")
        self.assertEqual(text, "❄️ Название\n\n#аниме #amv\n\nЛучший VPN")
        self.assertEqual(entities[0].offset, tag.offset)
        self.assertEqual(entities[1].offset, len(text[:-len("Лучший VPN")].encode("utf-16-le")) // 2)
        self.assertEqual(telegram_entities_to_max_html(text, entities),
                         '❄️ Название\n\n#аниме #amv\n\n<a href="https://t.me/NosokVPNBot?start=partner_8235497168">Лучший VPN</a>')

    def test_vpn_wording_never_accepts_foreign_url(self):
        source = "🙂 Заголовок\n#anime Лучший VPN"
        start = len(source[:-len("Лучший VPN")].encode("utf-16-le")) // 2
        link = MessageEntityTextUrl(start, len("Лучший VPN"), "https://evil.example/")
        self.assertEqual(sanitize_message_text(source, [link], source="anime_edit_videoo"), ("🙂 Заголовок\n#anime", []))
        self.assertNotIn("<a ", telegram_entities_to_max_html(source, [link]))
        text, entities = sanitize_message_text("#anime\nЛучший VPN", [], source="other")
        self.assertEqual(entities, [])
        self.assertNotIn("<a ", telegram_entities_to_max_html(text, entities))

    def test_converts_utf16_telegram_formatting_to_safe_max_html(self):
        text = "🙂 Жирный & курсив"
        bold = MessageEntityBold(offset=3, length=6)
        italic = MessageEntityItalic(offset=12, length=6)

        html = telegram_entities_to_max_html(text, [bold, italic])

        self.assertEqual(html, "🙂 <b>Жирный</b> &amp; <i>курсив</i>")

    def test_keeps_formatting_when_entity_crosses_max_chunk_boundary(self):
        text = "А" * 3500
        chunks = _split_text(text, [MessageEntityBold(offset=0, length=3500)])

        rendered = [telegram_entities_to_max_html(value, entities) for value, entities in chunks]

        self.assertEqual(len(rendered), 2)
        self.assertTrue(all(value.startswith("<b>") and value.endswith("</b>") for value in rendered))
        self.assertEqual("".join(value[3:-4] for value in rendered), text)


class PublisherTests(unittest.IsolatedAsyncioTestCase):
    async def test_tags_follow_caption_on_both_platforms_and_keep_utf16_offsets(self):
        state = MigrationState(Path(":memory:"))
        self.addCleanup(state.close)
        item = state.enqueue("an1mehub", "post", (1,), "image", 1, datetime.now(timezone.utc))
        state.save_ai_caption(item.id, "Смешно 😄", "test")
        tag = MessageEntityHashtag(0, 6)
        msg = SimpleNamespace(id=1, raw_text="#аниме #мемы\n\n", entities=[tag])
        telegram, remote = FakeTelegramClient({1: msg}), FakeMaxClient()
        pub = PostPublisher(telegram, state, "dest", remote, default_signature=("TG", "https://t.me/test"))
        await pub.publish(state.claim_item(item.id))
        self.assertEqual(telegram.edited[0][2]["text"], "Смешно 😄\n\n#аниме #мемы")
        self.assertEqual(telegram.edited[0][2]["formatting_entities"][0].offset, 11)
        self.assertEqual(tag.offset, 0)
        self.assertTrue(remote.sends[0][0].startswith("Смешно 😄\n\n#аниме #мемы\n\n<a "))

    async def test_cached_ai_never_overrides_edit_channel_or_album_author(self):
        state = MigrationState(Path(":memory:"))
        self.addCleanup(state.close)
        for source, texts in (("anime_edit_videoo", [""]), ("an1mehub", ["#аниме", "Автор"])):
            messages = {i: SimpleNamespace(id=i, raw_text=t, entities=[]) for i, t in enumerate(texts, 1)}
            item = state.enqueue(source, "post", tuple(messages), "image", 1, datetime.now(timezone.utc))
            state.save_ai_caption(item.id, "UNWANTED", "test")
            telegram, remote = FakeTelegramClient(messages), FakeMaxClient()
            pub = PostPublisher(telegram, state, "dest", remote, default_signature=("TG", "https://t.me/test"))
            await pub.publish(state.claim_item(item.id))
            self.assertFalse(telegram.edited)
            self.assertNotIn("UNWANTED", remote.sends[0][0])

    async def test_known_anime_edit_outputs_real_link_even_if_only_entities_change(self):
        state = MigrationState(Path(":memory:"))
        self.addCleanup(state.close)
        state.enqueue("anime_edit_videoo", "message:1", (1,), "video", 1, datetime.now(timezone.utc))
        message = video_message()
        message.raw_text = message.message = "#anime #animeedit\n\nЛучший VPN"
        message.entities = []
        telegram = FakeTelegramClient({1: message})
        max_client = FakeMaxClient()
        publisher = PostPublisher(telegram, state, "channel", max_client,
                                  default_signature=("НАШ ТГК", "https://t.me/channel"))
        await publisher.publish(state.claim("video"))
        self.assertEqual(telegram.edited[0][2]["formatting_entities"][0].url, ALLOWED_SOURCE_LINK_URL)
        self.assertIn(f'#anime #animeedit\n\n<a href="{ALLOWED_SOURCE_LINK_URL}">Лучший VPN</a>', max_client.sends[0][0])

    async def test_ai_caption_is_added_only_when_source_caption_is_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            state = MigrationState(Path(directory) / "state.sqlite3")
            item = state.enqueue(
                "source", "message:1", (1,), "image", 1,
                datetime.now(timezone.utc),
            )
            state.save_ai_caption(item.id, "Когда сенсей снова всё понял 😄", "1:vision")
            item = state.claim("image")
            source = video_message()
            source.raw_text = source.message = ""
            source.entities = []
            source.video = None
            source.photo = object()
            source.document = None
            source.file = SimpleNamespace(ext=".jpg", size=100)
            telegram = FakeTelegramClient({1: source})
            max_client = FakeMaxClient()
            publisher = PostPublisher(
                telegram,
                state,
                "webnmy",
                max_client,
                default_signature=("НАШ ТГК", "https://t.me/webm4ik"),
            )

            await publisher.publish(item)

            self.assertEqual(
                telegram.edited[0][2]["text"],
                "Когда сенсей снова всё понял 😄",
            )
            self.assertEqual(
                max_client.sends[0][0],
                'Когда сенсей снова всё понял 😄\n\n<a href="https://t.me/webm4ik">НАШ ТГК</a>',
            )
            state.close()

    async def test_clean_copy_is_edited_to_drop_source_buttons_too(self):
        with tempfile.TemporaryDirectory() as directory:
            state = MigrationState(Path(directory) / "state.sqlite3")
            item = state.enqueue(
                "source", "message:1", (1,), "video", 1,
                datetime.now(timezone.utc),
            )
            item = state.claim("video")
            source = video_message()
            source.raw_text = source.message = "Обычный пост"
            source.entities = []
            source.reply_markup = object()
            telegram = FakeTelegramClient({1: source})
            publisher = PostPublisher(
                telegram,
                state,
                "webnmy",
                FakeMaxClient(),
                default_signature=("НАШ ТГК", "https://t.me/webm4ik"),
            )

            await publisher.publish(item)

            self.assertEqual(telegram.edited[0][2]["text"], "Обычный пост")
            self.assertIsNone(telegram.edited[0][2]["buttons"])
            state.close()

    async def test_clean_copy_without_buttons_is_not_needlessly_edited(self):
        with tempfile.TemporaryDirectory() as directory:
            state = MigrationState(Path(directory) / "state.sqlite3")
            item = state.enqueue(
                "source", "message:1", (1,), "video", 1,
                datetime.now(timezone.utc),
            )
            item = state.claim("video")
            source = video_message()
            source.raw_text = source.message = "Обычный пост"
            source.entities = []
            source.reply_markup = None
            telegram = FakeTelegramClient({1: source})
            publisher = PostPublisher(
                telegram,
                state,
                "webnmy",
                FakeMaxClient(),
                default_signature=("НАШ ТГК", "https://t.me/webm4ik"),
            )

            await publisher.publish(item)

            self.assertEqual(telegram.edited, [])
            state.close()

    async def test_publishes_clean_telegram_copy_then_large_video_to_max(self):
        with tempfile.TemporaryDirectory() as directory:
            state = MigrationState(Path(directory) / "state.sqlite3")
            item = state.enqueue(
                "animeworldmem",
                "message:1",
                (1,),
                "video",
                100,
                datetime.now(timezone.utc),
            )
            item = state.claim("video")
            telegram = FakeTelegramClient({1: video_message()})
            max_client = FakeMaxClient()
            publisher = PostPublisher(
                telegram,
                state,
                "webnmy",
                max_client,
                default_signature=("НАШ ТГК", "https://t.me/webm4ik"),
            )

            result = await publisher.publish(item)

            self.assertEqual(result.max_mid, "max-mid-7")
            self.assertEqual(telegram.forwarded[0][0], "webnmy")
            self.assertEqual(telegram.edited[0][2]["text"], "Жирный пост")
            self.assertEqual(len(telegram.edited[0][2]["formatting_entities"]), 1)
            self.assertIsNone(telegram.edited[0][2]["buttons"])
            self.assertEqual(telegram.downloaded[0][0], 1)
            self.assertEqual(max_client.uploads[0][1], "video")
            self.assertFalse(max_client.uploads[0][0].exists())
            self.assertEqual(
                max_client.sends[0][0],
                '<b>Жирный</b> пост\n\n<a href="https://t.me/webm4ik">НАШ ТГК</a>',
            )
            saved = state.queue_item(item.id)
            self.assertEqual(saved.status, "published")
            self.assertEqual(saved.telegram_message_ids, (501,))
            self.assertEqual(saved.max_mid, "max-mid-7")
            state.close()

    async def test_restart_skips_telegram_stage_when_delivery_was_saved(self):
        with tempfile.TemporaryDirectory() as directory:
            state = MigrationState(Path(directory) / "state.sqlite3")
            item = state.enqueue(
                "source", "message:1", (1,), "video", 1,
                datetime.now(timezone.utc),
            )
            state.claim("video")
            state.save_telegram_delivery(item.id, (777,))
            state.recover_interrupted()
            item = state.claim("video")
            telegram = FakeTelegramClient({1: video_message()})
            publisher = PostPublisher(
                telegram,
                state,
                "webnmy",
                FakeMaxClient(),
                default_signature=("НАШ ТГК", "https://t.me/webm4ik"),
            )

            await publisher.publish(item)

            self.assertEqual(telegram.forwarded, [])
            self.assertEqual(state.queue_item(item.id).status, "published")
            state.close()

    async def test_ambiguous_max_send_is_not_retried_automatically(self):
        with tempfile.TemporaryDirectory() as directory:
            state = MigrationState(Path(directory) / "state.sqlite3")
            item = state.enqueue(
                "source", "message:1", (1,), "video", 1,
                datetime.now(timezone.utc),
            )
            item = state.claim("video")
            publisher = PostPublisher(
                FakeTelegramClient({1: video_message()}),
                state,
                "webnmy",
                FakeMaxClient(AmbiguousMaxSendError("lost")),
                default_signature=("НАШ ТГК", "https://t.me/webm4ik"),
            )

            with self.assertRaises(AmbiguousMaxSendError):
                await publisher.publish(item)

            self.assertEqual(state.queue_item(item.id).status, "ambiguous")
            self.assertIsNone(state.claim("any"))
            state.close()

    async def test_long_text_is_split_without_losing_content(self):
        with tempfile.TemporaryDirectory() as directory:
            state = MigrationState(Path(directory) / "state.sqlite3")
            item = state.enqueue(
                "source", "message:1", (1,), "any", 1,
                datetime.now(timezone.utc),
            )
            item = state.claim("any")
            source = video_message()
            source.media = source.video = source.document = source.file = None
            source.raw_text = source.message = "А" * 3500
            source.entities = []
            max_client = FakeMaxClient()
            publisher = PostPublisher(
                FakeTelegramClient({1: source}),
                state,
                "webnmy",
                max_client,
                default_signature=("НАШ ТГК", "https://t.me/webm4ik"),
            )

            await publisher.publish(item)

            self.assertEqual(len(max_client.sends), 2)
            visible = max_client.sends[0][0] + max_client.sends[1][0].split("\n\n", 1)[0]
            self.assertEqual(visible, "А" * 3500)
            self.assertEqual(len(max_client.sends[0][1]), 0)
            self.assertIn("НАШ ТГК", max_client.sends[1][0])
            state.close()

    async def test_webpage_preview_is_not_uploaded_as_a_file(self):
        with tempfile.TemporaryDirectory() as directory:
            state = MigrationState(Path(directory) / "state.sqlite3")
            item = state.enqueue(
                "source", "message:1", (1,), "any", 1,
                datetime.now(timezone.utc),
            )
            item = state.claim("any")
            source = video_message()
            source.video = source.document = source.file = None
            source.media = SimpleNamespace(webpage=object())
            source.raw_text = source.message = "Обычный текст"
            source.entities = []
            telegram = FakeTelegramClient({1: source})
            max_client = FakeMaxClient()
            publisher = PostPublisher(
                telegram,
                state,
                "webnmy",
                max_client,
                default_signature=("НАШ ТГК", "https://t.me/webm4ik"),
            )

            await publisher.publish(item)

            self.assertEqual(telegram.downloaded, [])
            self.assertEqual(max_client.uploads, [])
            state.close()

    async def test_pre_delivery_telegram_rpc_errors_release_item_to_pending(self):
        class FailingTelegramClient(FakeTelegramClient):
            def __init__(self, messages, *, get_error=None, forward_error=None):
                super().__init__(messages)
                self.get_error = get_error
                self.forward_error = forward_error

            async def get_messages(self, source, ids):
                if self.get_error is not None:
                    raise self.get_error
                return await super().get_messages(source, ids)

            async def forward_messages(self, destination, ids, **kwargs):
                if self.forward_error is not None:
                    raise self.forward_error
                return await super().forward_messages(destination, ids, **kwargs)

        with tempfile.TemporaryDirectory() as directory:
            state = MigrationState(Path(directory) / "state.sqlite3")
            first = state.enqueue(
                "source", "message:1", (1,), "video", 10, datetime.now(timezone.utc)
            )
            second = state.enqueue(
                "source", "message:2", (2,), "video", 5, datetime.now(timezone.utc)
            )
            claimed_first = state.claim_item(first.id)
            pub_forward_fail = PostPublisher(
                FailingTelegramClient(
                    {1: video_message(1)},
                    forward_error=PeerIdInvalidError(request=None),
                ),
                state,
                "webnmy",
                FakeMaxClient(),
                default_signature=("НАШ ТГК", "https://t.me/webm4ik"),
            )
            with self.assertRaises(PreDeliveryPublishError):
                await pub_forward_fail.publish(claimed_first)
            self.assertEqual(state.queue_item(first.id).status, "pending")
            self.assertEqual(state.queue_item(first.id).telegram_message_ids, ())

            claimed_second = state.claim_item(second.id)
            pub_get_fail = PostPublisher(
                FailingTelegramClient(
                    {2: video_message(2)},
                    get_error=ConnectionError("Cannot send requests while disconnected"),
                ),
                state,
                "webnmy",
                FakeMaxClient(),
                default_signature=("НАШ ТГК", "https://t.me/webm4ik"),
            )
            with self.assertRaises(PreDeliveryPublishError), patch("asyncio.sleep", new_callable=AsyncMock) as wait:
                await pub_get_fail.publish(claimed_second)
            self.assertEqual(wait.await_count, 4)
            self.assertEqual(state.queue_item(second.id).status, "pending")
            state.close()

    async def test_telegram_delivery_saved_before_edit_and_not_modified_ignored(self):
        class EditNotModifiedClient(FakeTelegramClient):
            async def edit_message(self, destination, sent, **kwargs):
                raise MessageNotModifiedError(request=None)

        with tempfile.TemporaryDirectory() as directory:
            state = MigrationState(Path(directory) / "state.sqlite3")
            item = state.enqueue(
                "source", "message:1", (1,), "video", 1, datetime.now(timezone.utc)
            )
            claimed = state.claim("video")
            max_client = FakeMaxClient()
            publisher = PostPublisher(
                EditNotModifiedClient({1: video_message(1)}),
                state,
                "webnmy",
                max_client,
                default_signature=("НАШ ТГК", "https://t.me/webm4ik"),
            )

            result = await publisher.publish(claimed)

            self.assertEqual(result.telegram_message_ids, (501,))
            saved = state.queue_item(item.id)
            self.assertEqual(saved.status, "published")
            self.assertEqual(saved.telegram_message_ids, (501,))
            self.assertEqual(len(max_client.sends), 1)
            state.close()


if __name__ == "__main__":
    unittest.main()
