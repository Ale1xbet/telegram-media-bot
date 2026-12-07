import asyncio
from unittest.mock import AsyncMock, Mock

from aiogram.exceptions import TelegramEntityTooLarge

from config import Settings
from handlers.admin import AdminPanel
from handlers.media import MediaHandler, TOO_LARGE_REPLY
from services.cleanup import TempJobs
from services.compress import Video
from services.platforms import detect
from services.storage import Item, Storage


def test_admin_panel_reports_usage_in_private_chat(tmp_path):
    settings = Settings(bot_token="123:test", admin_user_id=123)
    source = detect("https://www.youtube.com/watch?v=Example")
    jobs = TempJobs(tmp_path / "media")
    jobs.root.mkdir()

    def message(user, chat_type="private"):
        update = Mock()
        update.from_user.id = user
        update.chat.type = chat_type
        update.answer = AsyncMock()
        return update

    async def exercise():
        async with Storage(tmp_path / "test.sqlite3") as db:
            await db.track("request", "youtube", user_id=123)
            await db.track("request", "youtube", user_id=123)
            await db.track("request", "tiktok", user_id=456)
            await db.track("downloaded_video", "youtube", 2)
            await db.track("oversize_job", "youtube")
            await db.record(123, source, Item("video", "video", 8, 4, True, 12))
            async with db.db.execute(
                "INSERT INTO usage_events VALUES ('request', 'youtube', 1, 456, "
                "strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '-2 days'))",
            ):
                pass
            panel = AdminPanel(settings, db, jobs)
            stranger = message(456)
            await panel.show(stranger)
            stranger.answer.assert_awaited_once_with("Команда доступна администратору.")
            group = message(123, "supergroup")
            await panel.show(group)
            group.answer.assert_awaited_once_with("Откройте /admin в личном чате с ботом.")
            admin = message(123)
            with jobs.directory() as folder:
                (folder / "test.mp4").write_bytes(b"x" * 1024**2)
                await panel.show(admin)
            report = admin.answer.await_args.args[0]
            assert "Пользователи — 2 / 2 / 2" in report
            assert "Запросы по ссылкам — 3 / 4 / 4" in report
            assert "Видео загружено с платформ — 2 / 2 / 2" in report
            assert "Видео доставлено, включая кэш — 1 / 1 / 1" in report
            assert "Загрузки с видео выше лимита — 1 / 1 / 1" in report
            assert "Платформы за 7 дней — youtube 3, tiktok 1" in report
            assert "Временная папка — 1.0 MiB" in report

    asyncio.run(exercise())


def test_telegram_size_refusal_records_event_and_removes_all_job_files(tmp_path):
    settings = Settings(bot_token="123:test", target_size_mb=1)
    source = detect("https://www.youtube.com/watch?v=Example")
    jobs = TempJobs(tmp_path / "media")
    jobs.root.mkdir()
    message = Mock()
    message.chat.id = 123
    message.is_topic_message = False
    message.answer = AsyncMock()
    message.answer.return_value.delete = AsyncMock()

    async def download(_source, folder):
        source_file = folder / "input.mp4"
        source_file.write_bytes(b"x" * (1024**2 + 1))
        (folder / "ffmpeg.pass.log").write_text("stats")
        return [source_file]

    async def prepare(_path, _video, folder):
        output = folder / "prepared.mp4"
        output.write_bytes(b"fixture")
        return output, True

    async def fail_send(method, **_kwargs):
        raise TelegramEntityTooLarge(method=method, message="Request Entity Too Large")

    message.bot = AsyncMock(side_effect=fail_send)
    message.bot.me = AsyncMock(return_value=Mock(username="ExampleBot"))
    downloader = Mock(download=AsyncMock(side_effect=download))
    compressor = Mock(probe=AsyncMock(return_value=Video(12, "h264", True)), prepare_video=prepare)

    async def exercise():
        async with Storage(tmp_path / "test.sqlite3") as db:
            handler = MediaHandler(settings, jobs, downloader, compressor, db)
            await handler.handle(message, source, user_id=123)
            report = await db.usage_report()
            assert report.delivered_videos == (0, 0, 0)
            for event in ("downloaded_video", "oversize_job", "send_error", "telegram_size_error"):
                assert report.events[event] == (1, 1, 1)
        assert not list(jobs.root.iterdir())
        assert not jobs.active
        assert message.answer.await_args.args[0] == TOO_LARGE_REPLY
        message.answer.return_value.delete.assert_awaited_once()

    asyncio.run(exercise())
