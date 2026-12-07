import asyncio
import json
import logging
import math
import os
import time
from dataclasses import dataclass
from pathlib import Path

from config import Settings
from services.download import MediaError, MediaTooLarge
from services.process import ProcessError, run

logger = logging.getLogger(__name__)
HEIGHTS = (1080, 720, 480, 360)
MIN_VIDEO_KBPS = 350
MIN_AUDIO_KBPS = 64


@dataclass(frozen=True)
class Plan:
    height: int
    video_kbps: int
    audio_kbps: int


@dataclass(frozen=True)
class Video:
    duration: float | None
    codec: str | None
    has_audio: bool
    pixel_format: str | None = None
    audio_codec: str | None = None


def calculate_plan(
    duration: float, limit_bytes: int = 45 * 1024**2, *, has_audio: bool = True,
    previous: Plan | None = None,
) -> Plan | None:
    """Budget 95% of the byte cap in decimal kbps and reserve AAC before allocating video.

    All rungs share a 350 kbps floor, so the first pass starts at 1080p
    when feasible. The scale filter caps this at the input height.
    An oversize retry moves down one rung and lowers the video budget.
    """
    if not math.isfinite(duration) or duration <= 0 or limit_bytes <= 0:
        raise ValueError("Duration and byte limit must be finite and positive")

    total_kbps = math.floor(limit_bytes * 0.95 * 8 / duration / 1000)
    if previous:
        available = total_kbps - previous.audio_kbps
        video_kbps = max(MIN_VIDEO_KBPS, min(available, previous.video_kbps * 9 // 10))
        height = HEIGHTS[min(HEIGHTS.index(previous.height) + 1, len(HEIGHTS) - 1)]
        return Plan(height, video_kbps, previous.audio_kbps) if video_kbps <= available else None

    audio_options = (128, 96, 64) if total_kbps >= 1000 else (96, 64)
    for audio_kbps in audio_options if has_audio else (0,):
        video_kbps = total_kbps - audio_kbps
        if video_kbps >= MIN_VIDEO_KBPS:
            return Plan(HEIGHTS[0], video_kbps, audio_kbps)
    return None


def progress_percent(line: str, duration: float) -> float | None:
    """Parse FFmpeg out_time_us or legacy out_time_ms, both in microseconds."""
    name, _, value = line.partition("=")
    if name not in {"out_time_us", "out_time_ms"} or duration <= 0:
        return None
    try:
        fraction = int(value) / 1_000_000 / duration
    except ValueError:
        return None
    return 100 * min(1.0, max(0.0, fraction))


def ffmpeg_command(
    source: Path, output: Path, log_prefix: Path, plan: Plan, preset: str, pass_number: int,
) -> list[str]:
    # Using FFmpeg's input height also handles auto-rotated portrait video.
    scale = f"scale=-2:max(2\\,trunc(min(ih\\,{plan.height})/2)*2)"
    command = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-progress", "pipe:1", "-nostats", "-protocol_whitelist", "file,pipe",
        "-i", str(source), "-map", "0:V:0", "-map_metadata", "-1", "-map_chapters", "-1",
        "-c:v", "libx264", "-b:v", f"{plan.video_kbps}k", "-preset", preset,
        "-profile:v", "high", "-pix_fmt", "yuv420p", "-vf", scale,
        "-pass", str(pass_number), "-passlogfile", str(log_prefix),
    ]
    if pass_number == 1:
        return command + ["-an", "-f", "mp4", os.devnull]
    if plan.audio_kbps:
        command += ["-map", "0:a:0?", "-c:a", "aac", "-b:a", f"{plan.audio_kbps}k", "-ac", "2"]
    return command + ["-movflags", "+faststart", str(output)]


def estimated_bytes(seconds: float, kbps: int) -> float:
    return seconds * kbps * 1000 / 8


class Compressor:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.slots = asyncio.Semaphore(settings.max_concurrent_encodes)

    async def probe(self, path: Path) -> Video:
        try:
            raw = await run([
                "ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe",
                "-show_entries", "format=duration:stream=codec_type,codec_name,pix_fmt:stream_disposition=attached_pic",
                "-of", "json", str(path),
            ], cwd=path.parent, timeout=30)
            data = json.loads(raw)
            streams = data.get("streams", [])
            video_stream = next((
                item for item in streams if item.get("codec_type") == "video"
                and not item.get("disposition", {}).get("attached_pic")
            ), {})
            audio_stream = next((item for item in streams if item.get("codec_type") == "audio"), None)
            raw_duration = data.get("format", {}).get("duration")
            duration = float(raw_duration) if raw_duration not in (None, "N/A") else None
            if duration is not None and (not math.isfinite(duration) or duration <= 0):
                duration = None
            return Video(
                duration, video_stream.get("codec_name"), audio_stream is not None,
                video_stream.get("pix_fmt"), audio_stream.get("codec_name") if audio_stream is not None else None,
            )
        except (ProcessError, TimeoutError, ValueError) as error:
            logger.info("ffprobe could not inspect media error=%s", type(error).__name__)
            return Video(None, None, False)

    async def prepare_video(self, source: Path, video: Video, workspace: Path) -> tuple[Path, bool]:
        if video.codec is None:
            raise MediaError("Не удалось прочитать видеодорожку для плеера Telegram.")
        if source.stat().st_size > self.settings.target_bytes:
            return await self.compress(source, video, workspace), True

        copy_video = video.codec == "h264" and video.pixel_format == "yuv420p"
        copy_audio = not video.has_audio or video.audio_codec == "aac"
        output = workspace / "prepared.mp4"
        command = [
            "ffmpeg", "-v", "error", "-nostdin", "-y", "-protocol_whitelist", "file,pipe",
            "-i", str(source), "-map", "0:V:0", "-map", "0:a:0?", "-map_chapters", "-1",
        ]
        if copy_video:
            command += ["-c:v", "copy", "-tag:v", "avc1"]
        else:
            command += [
                "-c:v", "libx264", "-preset", self.settings.x264_preset, "-crf", "21",
                "-pix_fmt", "yuv420p", "-vf", r"scale=-2:max(2\,trunc(min(ih\,1080)/2)*2)",
            ]
        command += ["-c:a", "copy"] if copy_audio else ["-c:a", "aac", "-b:a", "128k", "-ac", "2"]
        command += ["-movflags", "+faststart", str(output)]
        async with self.slots:
            try:
                await run(command, cwd=workspace, timeout=self.settings.encode_timeout_sec)
            except TimeoutError as error:
                raise MediaError("Не удалось подготовить видео для Telegram за отведённое время.") from error
            except ProcessError as error:
                logger.warning("FFmpeg could not prepare a playable MP4")
                raise MediaError("Не удалось преобразовать видео в формат для плеера Telegram.") from error

        final_size = output.stat().st_size
        if not final_size:
            raise MediaError("FFmpeg вернул пустой файл.")
        if final_size <= self.settings.target_bytes:
            return output, not (copy_video and copy_audio)
        output.unlink()
        return await self.compress(source, video, workspace), True

    async def compress(self, source: Path, video: Video, workspace: Path) -> Path:
        if video.codec is None or video.duration is None:
            raise MediaTooLarge("Файл превышает лимит. Не удалось определить видеопоток или длительность.")
        original_size = source.stat().st_size
        duration = video.duration
        limit = self.settings.target_bytes
        plan = calculate_plan(duration, limit, has_audio=video.has_audio)
        if plan is None:
            raise self.too_long(
                duration, estimated_bytes(duration, MIN_VIDEO_KBPS + (MIN_AUDIO_KBPS if video.has_audio else 0)),
            )
        output = workspace / "compressed.mp4"
        async with self.slots:
            try:
                async with asyncio.timeout(self.settings.encode_timeout_sec):
                    for attempt in (1, 2):
                        started = time.monotonic()
                        await self.encode(source, output, plan, duration)
                        final_size = output.stat().st_size
                        logger.info(
                            "encode attempt=%d original_size=%d target_video_kbps=%d "
                            "target_audio_kbps=%d target_height=%d final_size=%d seconds=%.2f",
                            attempt, original_size, plan.video_kbps, plan.audio_kbps,
                            plan.height, final_size, time.monotonic() - started,
                        )
                        if not final_size:
                            raise MediaError("FFmpeg вернул пустой файл.")
                        if final_size <= limit:
                            source.unlink()
                            return output
                        output.unlink()
                        if attempt == 1:
                            retry = calculate_plan(duration, limit, previous=plan)
                            if retry is not None:
                                plan = retry
                                continue
                        raise self.too_long(duration, final_size)
            except TimeoutError as error:
                raise MediaError("Сжатие заняло слишком много времени. Попробуйте более короткое видео.") from error
            except ProcessError as error:
                logger.warning("ffmpeg failed")
                raise MediaError("FFmpeg не смог сжать это видео.") from error
        raise RuntimeError("Encoding finished without an output")

    async def compress_image(self, source: Path, workspace: Path) -> Path:
        if source.suffix.lower() == ".gif":
            raise MediaTooLarge("Анимированное изображение превышает лимит Telegram.")
        output = workspace / "compressed.jpg"
        async with self.slots:
            try:
                async with asyncio.timeout(self.settings.encode_timeout_sec):
                    for edge, quality in ((4096, 3), (2048, 6)):
                        scale = (
                            f"scale=w='min(iw,{edge})':h='min(ih,{edge})'"
                            ":force_original_aspect_ratio=decrease"
                        )
                        await run([
                            "ffmpeg", "-v", "error", "-nostdin", "-y",
                            "-protocol_whitelist", "file,pipe", "-i", str(source),
                            "-frames:v", "1", "-vf", scale, "-q:v", str(quality), str(output),
                        ], cwd=workspace, timeout=self.settings.encode_timeout_sec)
                        if 0 < output.stat().st_size <= self.settings.target_bytes:
                            source.unlink()
                            return output
                        output.unlink()
            except (ProcessError, TimeoutError) as error:
                raise MediaError("FFmpeg не смог сжать изображение.") from error
        raise MediaTooLarge("Изображение превышает заданный лимит после сжатия.")

    async def encode(self, source: Path, output: Path, plan: Plan, duration: float) -> None:
        for pass_number in (1, 2):
            last_bucket = -1

            def on_line(line: str) -> None:
                nonlocal last_bucket
                percent = progress_percent(line, duration)
                if percent is not None and int(percent // 25) > last_bucket:
                    last_bucket = int(percent // 25)
                    logger.info("encode pass=%d progress=%.0f%%", pass_number, percent)

            command = ffmpeg_command(
                source, output, output.parent / "x264", plan, self.settings.x264_preset, pass_number,
            )
            await run(command, cwd=source.parent, timeout=self.settings.encode_timeout_sec, on_line=on_line)

    @staticmethod
    def too_long(duration: float, expected_bytes: float) -> MediaTooLarge:
        return MediaTooLarge(
            f"Видео слишком длинное для лимита Telegram 50 MB. Длительность: {duration / 60:.1f} мин, "
            f"после сжатия ожидается ~{expected_bytes / 1024**2:.1f} MB. Попробуйте более короткий фрагмент."
        )
