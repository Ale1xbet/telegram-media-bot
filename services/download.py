import asyncio
import logging
import os
import shutil
import stat
import sys
from pathlib import Path

from config import Settings
from services.platforms import Source
from services.process import ProcessError, run

logger = logging.getLogger(__name__)
VIDEO_ONLY_PLATFORMS = {"youtube", "tiktok"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".avif", ".heic", ".gif", ".bmp", ".tiff"}
VIDEO_EXTENSIONS = {
    ".mp4", ".m4v", ".webm", ".mkv", ".mov", ".avi", ".ts", ".flv", ".mpeg",
    ".mpg", ".wmv", ".3gp", ".ogv",
}


class MediaError(Exception):
    """A failure while retrieving or preparing media."""


class MediaTooLarge(MediaError):
    """The media exceeds the download or delivery limit."""


class DownloadLimitExceeded(MediaTooLarge):
    """The downloader reached its byte budget."""


def download_error(error: Exception) -> MediaError:
    message = str(error).lower()
    if any(word in message for word in ("age-restricted", "age restricted", "confirm your age", "age verification")):
        return MediaError("Видео с возрастным ограничением. Проверьте cookies аккаунта с доступом.")
    if any(word in message for word in ("private", "protected tweet")):
        return MediaError("Контент приватный. Нужны cookies аккаунта с доступом.")
    if any(word in message for word in ("deleted", "removed", "not found", "404", "does not exist")):
        return MediaError("Публикация удалена или недоступна по этой ссылке.")
    if any(word in message for word in ("cookie", "login", "sign in", "log in", "authentication")):
        return MediaError("Платформа требует вход. Проверьте файл COOKIES_FILE и срок действия cookies.")
    if "429" in message or "rate limit" in message:
        return MediaError("Платформа временно ограничила число запросов. Попробуйте позже.")
    return MediaError("Не удалось скачать медиа. Проверьте ссылку и доступность публикации.")


class Downloader:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.slots = asyncio.Semaphore(settings.max_concurrent_downloads)
        self.child_env = {key: value for key, value in os.environ.items() if key.upper() != "BOT_TOKEN"}
        self.child_env["PYTHONUTF8"] = "1"

    def cookies(self, source: Source, folder: Path) -> list[str]:
        if not self.settings.cookies_file or source.platform not in {"instagram", *VIDEO_ONLY_PLATFORMS}:
            return []
        target = folder / "session.cookies"
        if not target.exists():
            try:
                shutil.copyfile(self.settings.cookies_file, target)
            except OSError as error:
                raise MediaError("Не удалось прочитать файл COOKIES_FILE.") from error
        return ["--cookies", str(target)]

    def ytdlp(self, source: Source, folder: Path) -> list[str]:
        command = [
            sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-cache-dir",
            "--use-extractors", r"tiktok,vm\.tiktok" if source.platform == "tiktok" else "default,-generic",
            "--socket-timeout", "25", "--no-progress", "--no-quiet",
            "--max-filesize", str(self.settings.max_download_bytes),
            *self.cookies(source, folder),
        ]
        if source.platform == "youtube":
            command += ["--no-playlist", "-f", "bv*+ba/best", "--merge-output-format", "mp4"]
        if source.platform == "tiktok":
            command += ["--no-playlist"]
        return command

    async def download(self, source: Source, folder: Path) -> list[Path]:
        media = folder / "input"
        media.mkdir()
        async with self.slots:
            try:
                async with asyncio.timeout(self.settings.download_timeout_sec):
                    if source.platform in VIDEO_ONLY_PLATFORMS:
                        return await self.download_video(source, folder, media)
                    try:
                        return await self.download_gallery(source, folder, media)
                    except ProcessError as gallery_error:
                        if any(path.is_file() for path in media.iterdir()):
                            raise MediaError(
                                "Платформа прервала загрузку элементов публикации. Попробуйте позже."
                            ) from None
                        logger.info("gallery-dl failed platform=%s; trying yt-dlp", source.platform)
                        try:
                            return await self.download_video(source, folder, media)
                        except ProcessError as video_error:
                            detail = f"{gallery_error}\n{video_error}"
                            raise download_error(ProcessError(detail)) from None
            except ProcessError as error:
                raise download_error(error) from error
            except TimeoutError as error:
                raise MediaError("Скачивание заняло слишком много времени.") from error

    async def download_video(self, source: Source, folder: Path, media: Path) -> list[Path]:
        command = self.ytdlp(source, folder) + [
            "--restrict-filenames", "-o", "video-%(autonumber)06d-%(id)s.%(ext)s",
            "--print", "after_move:BOT_FILE:%(filepath)s",
        ]
        command += ["--", source.url]
        return await self.collect(command, media)

    async def download_gallery(self, source: Source, folder: Path, media: Path) -> list[Path]:
        command = [
            sys.executable, "-m", "gallery_dl", "--config-ignore", "--no-input",
            "--no-colors", "--http-timeout", "25", "-D", str(media),
            "-o", "output.mode=pipe", "-o", "output.shorten=false",
            *self.cookies(source, folder), "--", source.url,
        ]
        return await self.collect(command, media)

    async def collect(self, command: list[str], folder: Path) -> list[Path]:
        result = []

        def on_line(line: str) -> None:
            if line.startswith("[download]") and "larger than max-filesize" in line:
                raise DownloadLimitExceeded("Remote file exceeds the download limit")
            name = Path(line.removeprefix("BOT_FILE:"))
            if not line.startswith("BOT_FILE:") and not name.is_absolute():
                return
            path = (folder / name).resolve()
            if (
                path.parent == folder and path.is_file() and path.stat().st_size
                and path.suffix.lower() in IMAGE_EXTENSIONS | VIDEO_EXTENSIONS
            ):
                result.append(path)

        task = asyncio.create_task(run(
            command, cwd=folder, timeout=self.settings.download_timeout_sec,
            env=self.child_env, on_line=on_line,
        ))
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=0.2)
                self.check_download_size(folder)
            task.result()
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if not result:
            raise ProcessError("No media files")
        return list(dict.fromkeys(result))

    def check_download_size(self, folder: Path) -> None:
        total = 0
        for path in folder.iterdir():
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
                if total > self.settings.max_download_bytes:
                    raise DownloadLimitExceeded(
                        f"Download workspace exceeded {self.settings.max_download_bytes} bytes",
                    )
