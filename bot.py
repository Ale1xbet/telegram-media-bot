import asyncio
import logging
import sys
from contextlib import suppress
from logging.handlers import RotatingFileHandler

from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession

from config import Settings
from handlers.media import AccessMiddleware, MediaHandler
from services.cleanup import TempJobs
from services.compress import Compressor
from services.download import Downloader
from services.storage import Storage


async def main() -> None:
    settings = Settings()
    settings.log_file.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            RotatingFileHandler(settings.log_file, maxBytes=5_000_000, backupCount=3, encoding="utf-8"),
        ],
    )
    jobs = TempJobs(settings.temp_dir.resolve())
    jobs.root.mkdir(parents=True, exist_ok=True)
    async with Storage(settings.database_path) as storage:
        handler = MediaHandler(settings, jobs, Downloader(settings), Compressor(settings), storage)
        dispatcher = Dispatcher()
        middleware = AccessMiddleware(settings)
        handler.router.message.outer_middleware(middleware)
        handler.router.callback_query.outer_middleware(middleware)
        dispatcher.include_router(handler.router)
        bot = Bot(settings.bot_token.get_secret_value(), session=AiohttpSession(timeout=60))
        cleanup = asyncio.create_task(jobs.run())
        try:
            await dispatcher.start_polling(bot, close_bot_session=False)
        finally:
            await middleware.stop()
            cleanup.cancel()
            with suppress(asyncio.CancelledError):
                await cleanup
            await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
