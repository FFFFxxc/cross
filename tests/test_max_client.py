import tempfile
import unittest
from pathlib import Path

import httpx

from tg_migrator.max_client import (
    AmbiguousMaxSendError,
    MaxAttachment,
    MaxApiError,
    MaxClient,
    MaxConfig,
)


class MaxClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_video_processing_key_retries_same_token_beyond_15_seconds(self):
        sent = []
        waits = []

        async def handler(request):
            sent.append(request.content)
            if len(sent) <= 5:
                return httpx.Response(400, json={
                    "message": "Key: errors.process.attachment.video.not.processed",
                })
            return httpx.Response(200, json={"message": {"body": {"mid": "ready"}}})

        async def wait(seconds):
            waits.append(seconds)

        client = MaxClient(MaxConfig("token", "-1"), transport=httpx.MockTransport(handler), sleep=wait)
        self.addAsyncCleanup(client.aclose)
        mid = await client.send("caption", [MaxAttachment("video", {"token": "v"})])
        self.assertEqual(mid, "ready")
        self.assertEqual(len(set(sent)), 1)
        self.assertEqual(sum(waits), 30)

    async def test_max_retries_only_explicit_processing_rejections_and_stops(self):
        for code, count in (("errors.process.attachment.video.not.processed", 9),
                            ("errors.process.attachment.video.invalid", 1)):
            sent = []

            async def handler(request):
                sent.append(request.content)
                return httpx.Response(200, json={"success": False, "code": code})

            async def wait(seconds):
                pass

            client = MaxClient(MaxConfig("token", "-1"), transport=httpx.MockTransport(handler), sleep=wait)
            self.addAsyncCleanup(client.aclose)
            with self.assertRaises(MaxApiError):
                await client.send("caption", [MaxAttachment("video", {"token": "v"})])
            self.assertEqual(len(sent), count)

    async def test_reports_bot_identity_without_exposing_token(self):
        async def handler(request):
            self.assertEqual(request.url.path, "/me")
            return httpx.Response(
                200,
                json={
                    "user_id": 12345,
                    "first_name": "Crossposter",
                    "username": "crossposter_bot",
                    "is_bot": True,
                },
            )

        client = MaxClient(
            MaxConfig("secret-token", "-77809668353385"),
            transport=httpx.MockTransport(handler),
        )
        try:
            info = await client.bot_info()
        finally:
            await client.aclose()

        self.assertEqual(
            info,
            {"user_id": 12345, "name": "Crossposter", "username": "crossposter_bot"},
        )

    async def test_discovers_configured_channel_when_bot_added_was_consumed(self):
        requested = []

        async def handler(request):
            requested.append(request.url.path)
            if request.url.path == "/updates":
                return httpx.Response(200, json={"updates": []})
            if request.url.path.endswith("/members/me"):
                return httpx.Response(
                    200,
                    json={"success": False, "message": "Chat not found"},
                )
            return httpx.Response(
                200,
                json={
                    "chat_id": -77809668353385,
                    "type": "channel",
                    "status": "active",
                    "title": "Аниме / 2D WEBM",
                },
            )

        client = MaxClient(
            MaxConfig("token", "-77809668353385"),
            transport=httpx.MockTransport(handler),
        )
        try:
            channels = await client.discover_channels()
        finally:
            await client.aclose()

        self.assertEqual(len(channels), 1)
        self.assertFalse(channels[0]["is_admin"])
        self.assertEqual(channels[0]["membership_error"], "Chat not found")
        self.assertIn("/chats/-77809668353385", requested)

    async def test_reports_configured_channel_when_chat_is_not_visible_to_bot(self):
        async def handler(request):
            if request.url.path == "/updates":
                return httpx.Response(
                    200,
                    json={"success": False, "message": "Chat not found"},
                )
            return httpx.Response(
                200,
                json={"success": False, "message": "Chat not found"},
            )

        client = MaxClient(
            MaxConfig("token", "-77809668353385"),
            transport=httpx.MockTransport(handler),
        )
        try:
            channels = await client.discover_channels()
        finally:
            await client.aclose()

        self.assertEqual(len(channels), 1)
        self.assertEqual(channels[0]["chat_id"], -77809668353385)
        self.assertEqual(channels[0]["title"], "настроенный канал")
        self.assertFalse(channels[0]["is_admin"])
        self.assertFalse(channels[0]["can_write"])
        self.assertIn("Chat not found", channels[0]["membership_error"])

    async def test_discovers_official_channel_id_from_bot_added_update(self):
        async def handler(request):
            if request.url.path == "/updates":
                self.assertEqual(request.url.params["timeout"], "0")
                return httpx.Response(
                    200,
                    json={
                        "updates": [
                            {
                                "update_type": "bot_added",
                                "chat_id": -77809668353385,
                                "is_channel": True,
                            }
                        ]
                    },
                )
            if request.url.path == "/chats/-77809668353385/members/me":
                return httpx.Response(
                    200,
                    json={
                        "is_admin": True,
                        "permissions": ["write", "edit", "delete"],
                    },
                )
            self.assertEqual(request.url.path, "/chats/-77809668353385")
            return httpx.Response(
                200,
                json={
                    "chat_id": -77809668353385,
                    "type": "channel",
                    "status": "active",
                    "title": "Аниме / 2D WEBM",
                    "link": "https://max.ru/channel_animenaruto",
                },
            )

        client = MaxClient(
            MaxConfig("token", "77809668353385"),
            transport=httpx.MockTransport(handler),
        )
        try:
            channels = await client.discover_channels()
        finally:
            await client.aclose()

        self.assertEqual(
            channels,
            [
                {
                    "chat_id": -77809668353385,
                    "title": "Аниме / 2D WEBM",
                    "link": "https://max.ru/channel_animenaruto",
                    "is_admin": True,
                    "can_write": True,
                    "permissions": ["write", "edit", "delete"],
                    "membership_error": "",
                }
            ],
        )

    async def test_resolves_public_channel_link_to_chat_id(self):
        async def handler(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.path, "/chats/channel_animenaruto")
            self.assertEqual(request.headers["authorization"], "token")
            return httpx.Response(200, json={"chat_id": -7123, "type": "channel"})

        client = MaxClient(
            MaxConfig("token", "channel_animenaruto"),
            transport=httpx.MockTransport(handler),
        )
        try:
            self.assertEqual(await client.resolve_channel(), -7123)
        finally:
            await client.aclose()

    async def test_uploads_video_from_file_without_caller_reading_it(self):
        requests = []

        async def handler(request):
            requests.append(request)
            if request.url.path == "/uploads":
                self.assertEqual(request.url.params["type"], "video")
                return httpx.Response(
                    200,
                    json={"url": "https://upload.test/video", "token": "video-token"},
                )
            self.assertEqual(str(request.url), "https://upload.test/video")
            self.assertNotIn("authorization", request.headers)
            body = await request.aread()
            self.assertIn(b"large-video-content", body)
            self.assertIn("multipart/form-data", request.headers["content-type"])
            return httpx.Response(200, json={"retval": {"ok": True}})

        client = MaxClient(
            MaxConfig("token", "channel_animenaruto"),
            transport=httpx.MockTransport(handler),
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "edit.mp4"
            path.write_bytes(b"large-video-content")
            try:
                attachment = await client.upload(path, "video")
            finally:
                await client.aclose()

        self.assertEqual(
            attachment,
            MaxAttachment("video", {"token": "video-token"}),
        )
        self.assertEqual(len(requests), 2)

    async def test_retries_attachment_processing_and_reads_body_mid(self):
        message_calls = 0
        waits = []

        async def handler(request):
            nonlocal message_calls
            message_calls += 1
            payload = __import__("json").loads((await request.aread()).decode())
            self.assertEqual(payload["text"], "<b>Пост</b>")
            self.assertEqual(payload["attachments"][0]["type"], "video")
            if message_calls == 1:
                return httpx.Response(
                    400,
                    json={
                        "code": "attachment.not.ready",
                        "message": "not processed",
                    },
                )
            return httpx.Response(
                200,
                json={"message": {"body": {"mid": "max-mid-42"}}},
            )

        async def no_wait(seconds):
            waits.append(seconds)

        client = MaxClient(
            MaxConfig("token", "-500"),
            transport=httpx.MockTransport(handler),
            sleep=no_wait,
        )
        try:
            mid = await client.send(
                "<b>Пост</b>",
                [MaxAttachment("video", {"token": "ready-later"})],
            )
        finally:
            await client.aclose()

        self.assertEqual(mid, "max-mid-42")
        self.assertEqual(message_calls, 2)
        self.assertEqual(waits, [1])

    async def test_transport_error_during_message_send_is_ambiguous(self):
        async def handler(request):
            raise httpx.ReadTimeout("connection lost", request=request)

        client = MaxClient(
            MaxConfig("token", "-500"),
            transport=httpx.MockTransport(handler),
        )
        try:
            with self.assertRaises(AmbiguousMaxSendError):
                await client.send("Пост", [])
        finally:
            await client.aclose()

    async def test_retries_positive_channel_id_after_definite_chat_not_found(self):
        chat_ids = []

        async def handler(request):
            chat_ids.append(request.url.params["chat_id"])
            if len(chat_ids) == 1:
                return httpx.Response(
                    200,
                    json={
                        "success": False,
                        "code": "chat.not.found",
                        "message": "Chat not found",
                    },
                )
            return httpx.Response(
                200,
                json={"message": {"body": {"mid": "max-mid-channel"}}},
            )

        client = MaxClient(
            MaxConfig("token", "-77809668353385"),
            transport=httpx.MockTransport(handler),
        )
        try:
            mid = await client.send("Пост", [])
        finally:
            await client.aclose()

        self.assertEqual(mid, "max-mid-channel")
        self.assertEqual(chat_ids, ["-77809668353385", "77809668353385"])


if __name__ == "__main__":
    unittest.main()
