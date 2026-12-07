import asyncio
import logging
import os
import shutil
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TempUsage:
    bytes_used: int
    active_jobs: int
    inactive_jobs: int
    bytes_free: int


def is_job_directory(path: Path) -> bool:
    try:
        return str(UUID(path.name)) == path.name and not path.is_symlink() and path.is_dir()
    except ValueError:
        return False


class TempJobs:
    def __init__(self, root: Path):
        self.root = root
        self.active: set[Path] = set()

    @contextmanager
    def directory(self):
        path = self.root / str(uuid4())
        path.mkdir(mode=0o700)
        self.active.add(path)
        try:
            yield path
        finally:
            try:
                shutil.rmtree(path)
            except OSError:
                if path.exists():
                    logger.exception("Temporary job cleanup failed job=%s; periodic cleanup will retry", path.name)
            finally:
                self.active.discard(path)

    def sweep(self) -> None:
        cutoff = time.time() - 6 * 3600
        for path in self.root.iterdir():
            try:
                if path not in self.active and is_job_directory(path) and path.stat().st_mtime < cutoff:
                    shutil.rmtree(path)
                    logger.info("Removed orphaned temporary directory")
            except OSError:
                logger.warning("Orphan cleanup failed for a temporary directory")

    async def usage(self) -> TempUsage:
        return await asyncio.to_thread(self._usage, frozenset(self.active))

    def _usage(self, active: frozenset[Path]) -> TempUsage:
        bytes_used = 0
        for folder, _, names in os.walk(self.root):
            for name in names:
                try:
                    info = (Path(folder) / name).lstat()
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    bytes_used += info.st_size
        inactive = sum(path not in active and is_job_directory(path) for path in self.root.iterdir())
        return TempUsage(bytes_used, len(active), inactive, shutil.disk_usage(self.root).free)

    async def run(self) -> None:
        while True:
            try:
                self.sweep()
            except OSError:
                logger.warning("Could not scan temporary directory")
            await asyncio.sleep(24 * 3600)
