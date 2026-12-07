import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram.methods import SendAnimation, SendDocument, SendVideo
from aiogram.types import Message

from config import Settings
from handlers.media import MediaHandler
from services.cleanup import TempJobs
from services.compress import Video
from services.platforms import detect
from services.storage import Storage


@pytest.mark.parametrize(("attachment", "resend_method"), [
    ("animation", SendAnimation),
    ("document", SendDocument),
])
@pytest.mark.parametrize("premium", [False, True])
def test_tiktok_delivery_uses_actual_telegram_attachment(tmp_path, attachment, resend_method, premium):
    settings = Settings(bot_token="123:test", premium_user_ids={123} if premium else set())
    source = detect("https://www.tiktok.com/@creator/video/123")
    file = {"file_id": "returned-id", "file_unique_id": "unique-id"}
    response = {
        "message_id": 42, "date": 0, "chat": {"id": 123, "type": "private"},
        "document": file | {"file_id": "document-id"},
    }
    if attachment == "animation":
        response["animation"] = file | {"width": 320, "height": 240, "duration": 12}
    sent = Message.model_validate(response)
    message = Mock()
    message.chat.id = sent.chat.id
    message.is_topic_message = False
    message.bot = AsyncMock(return_value=sent)
    message.bot.me = AsyncMock(return_value=Mock(username="ExampleBot"))
    message.answer = AsyncMock()

    async def download(_source, folder):
        path = folder / "test.mp4"
        path.write_bytes(b"fixture")
        return [path]

    downloader = Mock(preflight=AsyncMock(return_value=12), download=AsyncMock(side_effect=download))
    compressor = Mock(probe=AsyncMock(return_value=Video(12, "h264", False)))

    async def exercise():
        async with Storage(tmp_path / "test.sqlite3") as storage:
            handler = MediaHandler(settings, TempJobs(tmp_path), downloader, compressor, storage)
            await handler.handle(message, source, user_id=123)
            await handler.handle(message, source, user_id=123)
            [cached] = await storage.cached(message.chat.id, source.url)
            assert cached.kind == attachment
            assert cached.file_id == getattr(sent, attachment).file_id
            assert cached.is_video
        downloader.download.assert_awaited_once()
        message.answer.assert_awaited_once_with("Скачиваю…")
        first, second = [call.args[0] for call in message.bot.await_args_list]
        assert isinstance(first, SendVideo)
        assert isinstance(second, resend_method)
        assert getattr(second, attachment) == cached.file_id
        if premium:
            assert first.caption is None and second.caption is None
            message.bot.me.assert_not_awaited()
        else:
            assert first.caption == second.caption
            assert "https://t.me/ExampleBot" in second.caption
            assert "Размер" not in second.caption

    asyncio.run(exercise())


def test_download_cooldown_applies_across_chats_and_to_premium(tmp_path, monkeypatch):
    clock = Mock(return_value=100.0)
    monkeypatch.setattr("handlers.media.monotonic", clock)
    settings = Settings(bot_token="123:test", premium_user_ids={1})
    handler = MediaHandler(settings, TempJobs(tmp_path), Mock(), Mock(), Mock())
    handler.handle = AsyncMock()

    def request(user, chat):
        message = Mock()
        message.text = "https://www.tiktok.com/@creator/video/123"
        message.from_user.id = user
        message.chat.id = chat
        message.answer = AsyncMock()
        return message

    async def exercise():
        await handler.receive(request(1, 21))
        premium_early = request(1, 22)
        await handler.receive(premium_early)
        premium_early.answer.assert_awaited_once_with("Следующее скачивание доступно через 60 сек.")
        await handler.receive(request(2, 21))
        clock.return_value = 159.5
        ordinary_early = request(2, 22)
        await handler.receive(ordinary_early)
        ordinary_early.answer.assert_awaited_once_with("Следующее скачивание доступно через 1 сек.")
        clock.return_value = 160.0
        await handler.receive(request(1, 22))
        await handler.receive(request(2, 22))
        assert handler.handle.await_count == 4

    asyncio.run(exercise())


def test_confirmation_reuses_its_request_but_respects_newer_downloads(tmp_path, monkeypatch):
    clock = Mock(return_value=100.0)
    monkeypatch.setattr("handlers.media.monotonic", clock)
    handler = MediaHandler(Settings(bot_token="123:test"), TempJobs(tmp_path), Mock(), Mock(), Mock())
    assert handler.claim_download(1) == 0
    initial_deadline = handler.cooldowns[1]
    clock.return_value = 160.0
    assert handler.claim_download(1) == 0
    assert handler.claim_download(1, confirmed_deadline=initial_deadline) == 60
    assert handler.claim_download(1, confirmed_deadline=handler.cooldowns[1]) == 0
