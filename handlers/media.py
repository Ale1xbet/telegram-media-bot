import asyncio
import logging
import time
from html import escape
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4
from weakref import WeakValueDictionary

from aiogram import BaseMiddleware, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import CommandStart
from aiogram.methods import SendAnimation, SendDocument, SendVideo
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message

from config import Settings
from services.cleanup import TempJobs
from services.compress import Compressor, PREFLIGHT_KBPS, estimated_bytes
from services.download import IMAGE_EXTENSIONS, Downloader, MediaError
from services.platforms import Source, detect
from services.storage import Item, Storage

logger = logging.getLogger(__name__)
CONFIRM_TTL = 15 * 60


class AccessMiddleware(BaseMiddleware):
    def __init__(self, settings: Settings):
        self.settings = settings
        self.requests: dict[int, deque[float]] = {}
        self.next_prune = 0.0
        self.tasks: set[asyncio.Task] = set()
        self.stopping = False

    async def __call__(self, handler, event, data):
        if self.stopping:
            return
        user = event.from_user
        if not user or (self.settings.allowed_user_ids and user.id not in self.settings.allowed_user_ids):
            if isinstance(event, CallbackQuery):
                await event.answer("Доступ закрыт.", show_alert=True)
            return
        if isinstance(event, Message):
            now = time.monotonic()
            cutoff = now - self.settings.antiflood_window_sec
            if now >= self.next_prune:
                self.requests = {key: queue for key, queue in self.requests.items() if queue[-1] > cutoff}
                self.next_prune = now + self.settings.antiflood_window_sec
            queue = self.requests.setdefault(user.id, deque())
            while queue and queue[0] <= cutoff:
                queue.popleft()
            if len(queue) >= self.settings.antiflood_requests:
                await event.answer("Слишком много запросов. Попробуйте через минуту.")
                return
            queue.append(now)

        task = asyncio.current_task()
        self.tasks.add(task)
        try:
            return await handler(event, data)
        finally:
            self.tasks.discard(task)

    async def stop(self):
        self.stopping = True
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@dataclass(frozen=True)
class Confirmation:
    source: Source
    chat_id: int
    message_id: int
    user_id: int
    expires: float


def size_text(size: int) -> str:
    return f"{size / 1024**2:.1f} MB"


async def send_item(
    message: Message, item: Item, media: FSInputFile | str, *, show_bot_link: bool,
) -> Item:
    caption = f"Размер: {size_text(item.original_size)} → {size_text(item.final_size)}"
    parse_mode = None
    if show_bot_link and (item.kind in {"video", "animation"} or item.is_video or item.duration is not None):
        username = (await message.bot.me()).username
        if username:
            caption += (
                f'\n\nСкачано с помощью <a href="https://t.me/{escape(username)}">'
                'Топового Бота Для Скачивания Видео</a>'
            )
            parse_mode = "HTML"
    arguments = {
        "chat_id": message.chat.id,
        "message_thread_id": message.message_thread_id if message.is_topic_message else None,
        "caption": caption,
        "parse_mode": parse_mode,
    }
    if item.kind == "video":
        method = SendVideo(video=media, supports_streaming=item.was_compressed, **arguments)
    elif item.kind == "animation":
        method = SendAnimation(animation=media, **arguments)
    else:
        method = SendDocument(document=media, **arguments)
    sent = await message.bot(method, request_timeout=60)
    # Telegram can populate document alongside animation for compatibility.
    for kind in ("video", "animation", "document"):
        attachment = getattr(sent, kind)
        if attachment:
            return item.with_delivery(attachment.file_id, kind)
    logger.warning("Telegram sent message %s without a cacheable attachment", sent.message_id)
    return item.with_delivery("", item.kind)


def invalid_file_id(error: TelegramBadRequest) -> bool:
    return any(fragment in str(error).lower() for fragment in (
        "wrong file identifier", "file_id not found", "file reference expired", "wrong remote file",
    ))


class MediaHandler:
    def __init__(
        self, settings: Settings, jobs: TempJobs, downloader: Downloader,
        compressor: Compressor, storage: Storage,
    ):
        self.settings = settings
        self.jobs = jobs
        self.downloader = downloader
        self.compressor = compressor
        self.storage = storage
        self.pending: dict[str, Confirmation] = {}
        self.locks: WeakValueDictionary[tuple[int, str], asyncio.Lock] = WeakValueDictionary()
        self.router = Router()
        self.router.message.register(self.start, CommandStart())
        self.router.message.register(self.receive, F.text)
        self.router.callback_query.register(self.confirm, F.data.regexp(r"^media:(yes|no):[0-9a-f]{32}$"))

    async def start(self, message: Message) -> None:
        await message.answer("Пришлите HTTPS-ссылку на публикацию в Instagram, X, Pinterest, YouTube или TikTok.")

    async def receive(self, message: Message) -> None:
        source = detect(message.text)
        if source is None:
            await self.start(message)
            return
        await self.handle(message, source, message.from_user.id)

    async def confirm(self, callback: CallbackQuery) -> None:
        _, action, token = callback.data.split(":", 2)
        pending = self.pending.get(token)
        message = callback.message
        if (
            not pending or pending.expires <= time.monotonic() or not isinstance(message, Message)
            or (pending.chat_id, pending.message_id) != (message.chat.id, message.message_id)
        ):
            await callback.answer("Запрос истёк. Пришлите ссылку ещё раз.")
            return
        if pending.user_id != callback.from_user.id:
            await callback.answer("Подтвердить может только автор запроса.", show_alert=True)
            return
        del self.pending[token]
        await callback.answer()
        with suppress(TelegramAPIError):
            await message.edit_reply_markup(reply_markup=None)
        if action == "yes":
            await self.handle(message, pending.source, pending.user_id, confirmed=True)
        else:
            await message.answer("Скачивание отменено.")

    async def warn(self, message: Message, source: Source, user_id: int, duration: float) -> None:
        warning = f"Видео длиной {duration / 60:.1f} мин, скорее всего не влезет даже после сжатия."
        if self.settings.auto_proceed:
            await message.answer(f"{warning} Попробую скачать.")
            return
        now = time.monotonic()
        self.pending = {token: item for token, item in self.pending.items() if item.expires > now}
        token = uuid4().hex
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Попробовать", callback_data=f"media:yes:{token}"),
            InlineKeyboardButton(text="Отмена", callback_data=f"media:no:{token}"),
        ]])
        prompt = await message.answer(f"{warning} Всё равно скачать?", reply_markup=keyboard)
        self.pending[token] = Confirmation(source, prompt.chat.id, prompt.message_id, user_id, now + CONFIRM_TTL)

    async def handle(self, message: Message, source: Source, user_id: int, *, confirmed=False) -> None:
        key = (message.chat.id, source.url)
        lock = self.locks.setdefault(key, asyncio.Lock())
        show_bot_link = user_id != self.settings.admin_user_id and user_id not in self.settings.caption_exempt_user_ids
        try:
            async with lock:
                previously_sent = await self.resend(message, source, show_bot_link=show_bot_link)
                if previously_sent is None:
                    return
                with self.jobs.directory() as folder:
                    if not confirmed and not previously_sent:
                        duration = await self.downloader.preflight(source, folder)
                        if duration and estimated_bytes(duration, PREFLIGHT_KBPS) > self.settings.target_bytes:
                            await self.warn(message, source, user_id, duration)
                            if not self.settings.auto_proceed:
                                return
                    await message.answer("Скачиваю…")
                    paths = await self.downloader.download(source, folder)
                    await self.upload(message, source, paths, folder, previously_sent, show_bot_link=show_bot_link)
        except MediaError as error:
            await message.answer(str(error))
        except TelegramAPIError as error:
            logger.warning("Telegram request failed method=%s error=%s", type(error.method).__name__, type(error).__name__)
            with suppress(TelegramAPIError):
                await message.answer("Telegram не принял сообщение или файл. Попробуйте позже.")
        except Exception:
            logger.exception("Media job failed platform=%s", source.platform)
            await message.answer("Ошибка обработки медиа. Проверьте журнал бота.")

    async def resend(self, message: Message, source: Source, *, show_bot_link: bool) -> list[Item] | None:
        items = await self.storage.cached(message.chat.id, source.url)
        sent = []
        for item in items:
            try:
                updated = await send_item(message, item, item.file_id, show_bot_link=show_bot_link)
            except TelegramBadRequest as error:
                if not invalid_file_id(error):
                    raise
                await self.storage.invalidate(message.chat.id, source.url)
                # Re-download the post to refresh all file IDs while skipping already sent items.
                return sent
            if updated.file_id:
                await self.storage.record(message.chat.id, source, updated)
            sent.append(updated if updated.file_id else item)
        if sent and sent != items:
            await self.storage.cache(message.chat.id, source.url, sent)
        return None if items else []

    async def upload(
        self, message: Message, source: Source, paths: list[Path], folder: Path,
        previously_sent: list[Item],
        *, show_bot_link: bool,
    ) -> None:
        items = []
        complete = True
        for index, path in enumerate(paths):
            if index < len(previously_sent):
                items.append(previously_sent[index])
                continue
            try:
                item = await self.upload_one(message, path, folder, show_bot_link=show_bot_link)
            except MediaError as error:
                complete = False
                await message.answer(f"Элемент {index + 1}/{len(paths)}. {error}" if len(paths) > 1 else str(error))
                continue
            if item.file_id:
                await self.storage.record(message.chat.id, source, item)
                items.append(item)
            else:
                complete = False
        if complete and items:
            await self.storage.cache(message.chat.id, source.url, items)

    async def upload_one(self, message: Message, path: Path, folder: Path, *, show_bot_link: bool) -> Item:
        original_size = path.stat().st_size
        is_image = path.suffix.lower() in IMAGE_EXTENSIONS
        video = None if is_image else await self.compressor.probe(path)
        was_compressed = original_size > self.settings.target_bytes
        if was_compressed:
            label = "Изображение" if is_image else "Видео"
            await message.answer(
                f"{label} {size_text(original_size)}, сжимаю до ~{self.settings.target_size_mb} MB. "
                "Это может занять несколько минут."
            )
            if video is None:
                path = await self.compressor.compress_image(path, folder)
            else:
                path = await self.compressor.compress(path, video, folder)
        video_compatible = video and path.suffix.lower() == ".mp4" and (was_compressed or video.codec == "h264")
        kind = "video" if video_compatible else "document"
        item = Item(
            "", kind, original_size, path.stat().st_size, was_compressed,
            video.duration if video else None, is_video=video is not None,
        )
        try:
            try:
                return await send_item(message, item, FSInputFile(path), show_bot_link=show_bot_link)
            except TelegramBadRequest as error:
                if kind != "video" or "video" not in str(error).lower():
                    raise
                item = item.as_document()
                return await send_item(message, item, FSInputFile(path), show_bot_link=show_bot_link)
        finally:
            if was_compressed:
                path.unlink(missing_ok=True)
