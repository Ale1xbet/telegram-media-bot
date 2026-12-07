import asyncio
import logging
from contextlib import suppress
from dataclasses import dataclass
from html import escape
from math import ceil
from pathlib import Path
from time import monotonic
from uuid import uuid4
from weakref import WeakValueDictionary

from aiogram import BaseMiddleware, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramEntityTooLarge
from aiogram.filters import Command, CommandStart
from aiogram.methods import SendAnimation, SendDocument, SendVideo
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message

from config import Settings
from handlers.admin import AdminPanel
from services.cleanup import TempJobs
from services.compress import Compressor, PREFLIGHT_KBPS, estimated_bytes
from services.download import IMAGE_EXTENSIONS, VIDEO_EXTENSIONS, VIDEO_ONLY_PLATFORMS, Downloader, MediaError
from services.platforms import Source, detect
from services.storage import Item, Storage

logger = logging.getLogger(__name__)
CONFIRM_TTL = 15 * 60
DOWNLOAD_COOLDOWN = 60


class TaskMiddleware(BaseMiddleware):
    def __init__(self):
        self.tasks: set[asyncio.Task] = set()
        self.stopping = False

    async def __call__(self, handler, event, data):
        if self.stopping or not event.from_user:
            return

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
    request_deadline: float | None


async def send_item(
    message: Message, item: Item, media: FSInputFile | str, *, show_bot_link: bool,
) -> Item:
    caption = None
    parse_mode = None
    if show_bot_link and (item.kind in {"video", "animation"} or item.is_video or item.duration is not None):
        username = (await message.bot.me()).username
        if username:
            caption = (
                f'Скачано с помощью <a href="https://t.me/{escape(username)}">'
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
        method = SendVideo(video=media, supports_streaming=True, **arguments)
    elif item.kind == "animation":
        method = SendAnimation(animation=media, **arguments)
    else:
        method = SendDocument(document=media, **arguments)
    sent = await message.bot(method, request_timeout=60)
    # Telegram can populate document alongside animation for compatibility.
    for kind in ("video", "animation", "document"):
        attachment = getattr(sent, kind)
        if attachment:
            if kind == "document" and item.kind in {"video", "animation"}:
                logger.warning("Telegram classified video message %s as a document", sent.message_id)
                return item.with_delivery("", item.kind)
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
        self.cooldowns: dict[int, float] = {}
        self.next_cooldown_prune = 0.0
        self.locks: WeakValueDictionary[tuple[int, str], asyncio.Lock] = WeakValueDictionary()
        self.router = Router()
        self.router.message.register(self.start, CommandStart())
        self.router.message.register(AdminPanel(settings, storage, jobs).show, Command("admin"))
        self.router.message.register(self.receive, F.text)
        self.router.callback_query.register(self.confirm, F.data.regexp(r"^media:(yes|no):[0-9a-f]{32}$"))

    async def start(self, message: Message) -> None:
        await message.answer("Пришлите HTTPS-ссылку на публикацию в Instagram, X, Pinterest, YouTube или TikTok.")

    async def receive(self, message: Message) -> None:
        source = detect(message.text)
        if source is None:
            await self.start(message)
            return
        user_id = message.from_user.id
        wait = self.claim_download(user_id)
        await self.storage.track("request", source.platform, user_id=user_id)
        if wait:
            await self.storage.track("cooldown", source.platform)
            await message.answer(f"Следующее скачивание доступно через {wait} сек.")
            return
        await self.handle(message, source, user_id)

    def claim_download(self, user_id: int, *, confirmed_deadline: float | None = None) -> int:
        now = monotonic()
        if now >= self.next_cooldown_prune:
            self.cooldowns = {user: deadline for user, deadline in self.cooldowns.items() if deadline > now}
            self.next_cooldown_prune = now + DOWNLOAD_COOLDOWN
        deadline = self.cooldowns.get(user_id, 0)
        if deadline > now and deadline != confirmed_deadline:
            return ceil(deadline - now)
        self.cooldowns[user_id] = now + DOWNLOAD_COOLDOWN
        return 0

    async def confirm(self, callback: CallbackQuery) -> None:
        _, action, token = callback.data.split(":", 2)
        pending = self.pending.get(token)
        message = callback.message
        if (
            not pending or pending.expires <= monotonic() or not isinstance(message, Message)
            or (pending.chat_id, pending.message_id) != (message.chat.id, message.message_id)
        ):
            await callback.answer("Запрос истёк. Пришлите ссылку ещё раз.")
            return
        if pending.user_id != callback.from_user.id:
            await callback.answer("Подтвердить может только автор запроса.", show_alert=True)
            return
        if action == "yes":
            wait = self.claim_download(pending.user_id, confirmed_deadline=pending.request_deadline)
            if wait:
                await callback.answer(f"Следующее скачивание доступно через {wait} сек.", show_alert=True)
                return
        del self.pending[token]
        await callback.answer()
        with suppress(TelegramAPIError):
            await message.edit_reply_markup(reply_markup=None)
        if action == "yes":
            await self.handle(message, pending.source, pending.user_id, confirmed=True)
        else:
            await message.answer("Скачивание отменено.")

    async def warn(
        self, message: Message, source: Source, user_id: int, duration: float, request_deadline: float | None,
    ) -> None:
        warning = f"Видео длиной {duration / 60:.1f} мин, скорее всего не влезет даже после сжатия."
        if self.settings.auto_proceed:
            await message.answer(f"{warning} Попробую скачать.")
            return
        now = monotonic()
        self.pending = {token: item for token, item in self.pending.items() if item.expires > now}
        token = uuid4().hex
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Попробовать", callback_data=f"media:yes:{token}"),
            InlineKeyboardButton(text="Отмена", callback_data=f"media:no:{token}"),
        ]])
        prompt = await message.answer(f"{warning} Всё равно скачать?", reply_markup=keyboard)
        self.pending[token] = Confirmation(
            source, prompt.chat.id, prompt.message_id, user_id, now + CONFIRM_TTL, request_deadline,
        )

    async def handle(self, message: Message, source: Source, user_id: int, *, confirmed=False) -> None:
        key = (message.chat.id, source.url)
        lock = self.locks.setdefault(key, asyncio.Lock())
        show_bot_link = not self.settings.has_premium(user_id)
        request_deadline = self.cooldowns.get(user_id)
        try:
            async with lock:
                previously_sent = await self.resend(message, source, show_bot_link=show_bot_link)
                if previously_sent is None:
                    await self.storage.track("cache_hit", source.platform)
                    return
                with self.jobs.directory() as folder:
                    if not confirmed and not previously_sent:
                        duration = await self.downloader.preflight(source, folder)
                        if duration and estimated_bytes(duration, PREFLIGHT_KBPS) > self.settings.target_bytes:
                            await self.storage.track("preflight_large", source.platform)
                            await self.warn(message, source, user_id, duration, request_deadline)
                            if not self.settings.auto_proceed:
                                return
                    await message.answer("Скачиваю…")
                    paths = await self.downloader.download(source, folder)
                    videos = [path for path in paths if path.suffix.lower() in VIDEO_EXTENSIONS]
                    if videos:
                        await self.storage.track("downloaded_video", source.platform, len(videos))
                    if any(path.stat().st_size > self.settings.target_bytes for path in videos):
                        await self.storage.track("oversize_job", source.platform)
                    await self.upload(message, source, paths, folder, previously_sent, show_bot_link=show_bot_link)
        except MediaError as error:
            await self.storage.track("download_error", source.platform)
            await message.answer(str(error))
        except TelegramAPIError as error:
            logger.warning("Telegram request failed method=%s error=%s", type(error.method).__name__, type(error).__name__)
            is_media_send = isinstance(error.method, (SendVideo, SendAnimation, SendDocument))
            if is_media_send:
                await self.storage.track("send_error", source.platform)
            too_large = isinstance(error, TelegramEntityTooLarge) or any(
                marker in error.message.lower()
                for marker in ("file is too big", "file is too large", "request entity too large", "file_too_big")
            )
            if is_media_send and too_large:
                await self.storage.track("telegram_size_error", source.platform)
            with suppress(TelegramAPIError):
                await message.answer(
                    "Telegram отклонил файл из-за размера. Попробуйте более короткое видео."
                    if is_media_send and too_large else "Telegram не принял сообщение или файл. Попробуйте позже."
                )
        except Exception:
            logger.exception("Media job failed platform=%s", source.platform)
            await self.storage.track("internal_error", source.platform)
            await message.answer("Ошибка обработки медиа. Проверьте журнал бота.")

    async def resend(self, message: Message, source: Source, *, show_bot_link: bool) -> list[Item] | None:
        items = await self.storage.cached(message.chat.id, source.url)
        sent = []
        for item in items:
            if item.kind == "document" and (
                source.platform in VIDEO_ONLY_PLATFORMS or item.is_video or item.duration is not None
            ):
                await self.storage.invalidate(message.chat.id, source.url)
                return sent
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
                await self.storage.track("prepare_error", source.platform)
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
        original_path = path
        original_size = path.stat().st_size
        is_image = path.suffix.lower() in IMAGE_EXTENSIONS
        video = None if is_image else await self.compressor.probe(path)
        oversized = original_size > self.settings.target_bytes
        if oversized:
            label = "изображение" if is_image else "видео"
            await message.answer(f"Сжимаю {label}… Это может занять несколько минут.")
        was_compressed = False
        if video is not None:
            path, was_compressed = await self.compressor.prepare_video(path, video, folder)
        elif oversized:
            path = await self.compressor.compress_image(path, folder)
            was_compressed = True
        kind = "video" if video is not None else "document"
        try:
            final_size = path.stat().st_size
            if final_size > self.settings.target_bytes:
                raise MediaError("Подготовленный файл превышает лимит Telegram. Попробуйте более короткое видео.")
            item = Item(
                "", kind, original_size, final_size, was_compressed,
                video.duration if video else None, is_video=video is not None,
            )
            return await send_item(message, item, FSInputFile(path), show_bot_link=show_bot_link)
        except TelegramAPIError:
            logger.warning("Prepared file send failed final_size_bytes=%d kind=%s", final_size, kind)
            raise
        finally:
            if path != original_path:
                path.unlink(missing_ok=True)
