"""ffmpeg() against a shell script posing as ffmpeg, so none has to be installed."""

import asyncio
import os
from collections.abc import Callable
from pathlib import Path

import pytest

from nx.ffmpeg import FFmpegError, FFmpegProgress, ffmpeg
from nx.ffmpeg.ffmpeg import update_progress_object

type FakeFFmpeg = Callable[[str], None]


@pytest.fixture
def fake_ffmpeg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeFFmpeg:
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)

    def install(script: str) -> None:
        path = tmp_path / "ffmpeg"
        path.write_text(f"#!/bin/sh\n{script}\n")
        path.chmod(0o755)

    return install


# Reports its PID, then runs until killed
ENDLESS = "echo pid=$$ >&2; echo out_time_ms=1000000 >&2; exec sleep 30"


def is_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def test_cancelling_kills_the_process(fake_ffmpeg: FakeFFmpeg) -> None:
    fake_ffmpeg(ENDLESS)
    started: asyncio.Future[int] = asyncio.get_running_loop().create_future()

    async def read_pid(line: str) -> None:
        if line.startswith("pid="):
            started.set_result(int(line.removeprefix("pid=")))

    task = asyncio.create_task(ffmpeg([], custom_handlers=[read_pid]))
    pid = await asyncio.wait_for(started, 5)
    assert is_running(pid)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not is_running(pid)


async def test_failing_handler_kills_the_process(fake_ffmpeg: FakeFFmpeg) -> None:
    fake_ffmpeg(ENDLESS)
    pids: list[int] = []

    async def read_pid(line: str) -> None:
        if line.startswith("pid="):
            pids.append(int(line.removeprefix("pid=")))

    async def fail(_progress: FFmpegProgress) -> None:
        raise RuntimeError("handler failed")

    with pytest.raises(RuntimeError, match="handler failed"):
        await ffmpeg([], progress_handler=fail, custom_handlers=[read_pid])
    assert not is_running(pids[0])


async def test_output_to_stdout_does_not_block(fake_ffmpeg: FakeFFmpeg) -> None:
    fake_ffmpeg("exec head -c 5000000 /dev/zero")
    await asyncio.wait_for(ffmpeg(["-"]), 5)


async def test_failure_raises_with_the_log(fake_ffmpeg: FakeFFmpeg) -> None:
    fake_ffmpeg("echo 'No such filter' >&2; exit 1")
    with pytest.raises(FFmpegError, match="No such filter"):
        await ffmpeg([])


@pytest.mark.parametrize(
    ("line", "speed"),
    [
        ("speed=1.01x", 1.01),
        ("speed=  30x", 30.0),
        ("speed=3.76e+03x", 3760.0),
        ("speed=N/A", 0.0),
    ],
)
def test_speed_is_parsed(line: str, speed: float) -> None:
    progress = FFmpegProgress()
    update_progress_object(progress, line)
    assert progress.speed == speed
