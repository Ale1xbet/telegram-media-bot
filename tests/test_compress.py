import math
from pathlib import Path

import pytest

from services.compress import Plan, calculate_plan, estimated_bytes, ffmpeg_command, progress_percent


@pytest.mark.parametrize(("duration", "plan"), [
    (60, Plan(1080, 5848, 128)),
    (600, Plan(1080, 501, 96)),
    (840, Plan(1080, 362, 64)),
    (900, None),
])
def test_budget(duration, plan):
    assert calculate_plan(duration) == plan
    if plan:
        assert estimated_bytes(duration, plan.video_kbps + plan.audio_kbps) <= 45 * 1024**2 * 0.95


def test_silent_video_can_use_entire_budget():
    assert calculate_plan(900, has_audio=False) == Plan(1080, 398, 0)


def test_retry_moves_down_ladder_and_reduces_bitrate():
    first = calculate_plan(600)
    second = calculate_plan(600, previous=first)
    assert second == Plan(720, 450, 96)
    assert calculate_plan(600, previous=second) == Plan(480, 405, 96)
    assert calculate_plan(600, previous=Plan(480, 380, 96)) == Plan(360, 350, 96)


@pytest.mark.parametrize("duration", [0, -1, math.inf, math.nan])
def test_invalid_duration(duration):
    with pytest.raises(ValueError):
        calculate_plan(duration)


def test_progress_is_reported_in_microseconds():
    assert progress_percent("out_time_ms=2500000", 10) == 25
    assert progress_percent("out_time_us=12000000", 10) == 100
    assert progress_percent("out_time_us=-5", 10) == 0
    assert progress_percent("out_time_us=N/A", 10) is None
    assert progress_percent("progress=continue", 10) is None


def test_video_pass_commands_reuse_filter_and_stats():
    plan = Plan(720, 500, 96)
    args = (Path("input.mp4"), Path("compressed.mp4"), Path("x264"), plan, "medium")
    first = ffmpeg_command(*args, 1)
    second = ffmpeg_command(*args, 2)
    for option in ("-vf", "-passlogfile", "-b:v", "-preset", "-profile:v", "-pix_fmt"):
        assert first[first.index(option) + 1] == second[second.index(option) + 1]
    assert "-an" in first
    assert "-c:a" in second
    assert "+faststart" in second
