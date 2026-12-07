import asyncio
import os
import signal
from collections.abc import Callable, Sequence
from contextlib import suppress
from pathlib import Path


class ProcessError(Exception):
    pass


async def run(
    command: Sequence[str], *, cwd: Path, timeout: float,
    on_line: Callable[[str], None] | None = None,
    env: dict[str, str] | None = None,
) -> str:
    if env is None:
        env = {key: value for key, value in os.environ.items() if key.upper() != "BOT_TOKEN"}
    process = await asyncio.create_subprocess_exec(
        *command, cwd=cwd, env=env, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        limit=1024**2, **({"start_new_session": True} if os.name == "posix" else {}),
    )

    async def read_stdout() -> str:
        if on_line is None:
            return (await process.stdout.read()).decode(errors="replace")
        async for line in process.stdout:
            on_line(line.decode(errors="replace").strip())
        return ""

    async def read_stderr() -> bytes:
        tail = b""
        while chunk := await process.stderr.read(8192):
            tail = (tail + chunk)[-16384:]
        return tail

    tasks = [asyncio.create_task(read_stdout()), asyncio.create_task(read_stderr())]
    try:
        async with asyncio.timeout(timeout):
            stdout, stderr = await asyncio.gather(*tasks)
            code = await process.wait()
    except BaseException:
        with suppress(ProcessLookupError):
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            elif process.returncode is None:
                process.kill()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        # Drain the pipes so a killed child cannot leave wait() stuck on a full pipe.
        await asyncio.gather(process.stdout.read(), process.stderr.read(), process.wait())
        raise
    if code:
        raise ProcessError(stderr.decode(errors="replace"))
    return stdout
