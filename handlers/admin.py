import asyncio

from aiogram.types import Message

from config import Settings
from services.cleanup import TempJobs
from services.storage import Storage


class AdminPanel:
    def __init__(self, settings: Settings, storage: Storage, jobs: TempJobs):
        self.admin_id = settings.admin_user_id
        self.storage = storage
        self.jobs = jobs
        self.lock = asyncio.Lock()

    async def show(self, message: Message) -> None:
        if not message.from_user or message.from_user.id != self.admin_id:
            await message.answer("Команда доступна администратору.")
            return
        if message.chat.type != "private":
            await message.answer("Откройте /admin в личном чате с ботом.")
            return
        if self.lock.locked():
            return
        async with self.lock:
            report, disk = await asyncio.gather(self.storage.usage_report(), self.jobs.usage())
            entries = [
                ("Запросы по ссылкам", "request"),
                ("Из кэша целиком", "cache_hit"),
                ("Остановлены кулдауном", "cooldown"),
                ("Видео загружено с платформ", "downloaded_video"),
                ("Загрузки с видео выше лимита", "oversize_job"),
                ("Предупреждения до скачивания", "preflight_large"),
                ("Ошибки получения медиа", "download_error"),
                ("Ошибки подготовки файлов", "prepare_error"),
                ("Ошибки отправки в Telegram", "send_error"),
                ("Из них отказы по размеру", "telegram_size_error"),
                ("Внутренние ошибки", "internal_error"),
            ]
            lines = [
                "Статистика бота",
                "Порядок чисел — 24 часа / 7 дней / всего",
                f"Пользователи — {periods(report.users)}",
                f"Видео доставлено, включая кэш — {periods(report.delivered_videos)}",
            ]
            lines.extend(
                f"{label} — {periods(report.events.get(event, (0, 0, 0)))}"
                for label, event in entries
            )
            if report.platforms:
                platforms = ", ".join(f"{name} {count}" for name, count in report.platforms)
                lines.extend(("", f"Платформы за 7 дней — {platforms}"))
            lines.extend((
                "",
                f"Временная папка — {disk.bytes_used / 1024**2:.1f} MiB",
                f"Каталоги задач — {disk.active_jobs} активных, {disk.inactive_jobs} неактивных",
                f"Свободно на диске — {disk.bytes_free / 1024**3:.1f} GiB",
                "",
                "Запросы и пользователи учитываются с установки статистики. "
                "Доставка видео включает сохранённую историю.",
            ))
            await message.answer("\n".join(lines))


def periods(values: tuple[int, int, int]) -> str:
    return " / ".join(str(value) for value in values)
