import asyncio

import pytest

from config import Settings
from services.download import Downloader
from services.platforms import Source, detect


@pytest.mark.parametrize(("url", "expected"), [
    ("https://www.tiktok.com/@creator/video/123", "https://www.tiktok.com/@creator/video/123"),
    ("https://m.tiktok.com/@creator/video/123#fragment", "https://www.tiktok.com/@creator/video/123"),
    ("https://www.tiktok.com/t/ZExample/", "https://www.tiktok.com/t/ZExample"),
    ("https://vm.tiktok.com/ZExample/", "https://vm.tiktok.com/ZExample"),
    ("https://vt.tiktok.com/ZExample/", "https://vt.tiktok.com/ZExample"),
])
def test_tiktok_video_links(url, expected):
    assert detect(url) == Source(expected, "tiktok")


@pytest.mark.parametrize("url", [
    "https://www.tiktok.com/@creator",
    "https://www.tiktok.com/@creator/photo/123",
    "https://www.tiktok.com/@creator/live",
    "https://vm.tiktok.com.example.org/ZExample",
    "https://vm.tiktok.com/ZExample/extra",
])
def test_tiktok_links_outside_scope_are_rejected(url):
    assert detect(url) is None


def test_tiktok_uses_yt_dlp_for_metadata_and_download(tmp_path, monkeypatch):
    source = detect("https://vt.tiktok.com/ZExample/")
    cookie_file = tmp_path / "cookies.txt"
    cookie_file.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    downloader = Downloader(Settings(bot_token="123:test", cookies_file=cookie_file))
    commands = []

    async def fake_run(command, *, cwd, timeout, env):
        commands.append(command)
        if "--simulate" in command:
            return '{"duration": 12}'
        path = cwd / "video-000001-tiktok.mp4"
        path.write_bytes(b"fixture")
        return str(path)

    monkeypatch.setattr("services.download.run", fake_run)

    async def exercise():
        assert await downloader.preflight(source, tmp_path) == 12
        assert await downloader.download(source, tmp_path) == [
            tmp_path / "input" / "video-000001-tiktok.mp4",
        ]

    asyncio.run(exercise())
    assert len(commands) == 2
    for command in commands:
        assert command[1:3] == ["-m", "yt_dlp"]
        assert command[-2:] == ["--", source.url]
        assert "--no-playlist" in command
        assert command[command.index("--use-extractors") + 1] == r"tiktok,vm\.tiktok"
        assert command[command.index("--cookies") + 1] == str(tmp_path / "session.cookies")
