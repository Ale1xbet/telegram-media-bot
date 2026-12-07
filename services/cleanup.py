import asyncio
import logging
import shutil
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID, uuid4

logger = logging.getLogger(__name__)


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
                logger.warning("Temporary directory removal failed; daily cleanup will retry")
            finally:
                self.active.discard(path)

    def sweep(self) -> None:
        cutoff = time.time() - 6 * 3600
        for path in self.root.iterdir():
            try:
                if str(UUID(path.name)) != path.name:
                    continue
            except ValueError:
                continue
            try:
                if path not in self.active and not path.is_symlink() and path.is_dir() and path.stat().st_mtime < cutoff:
                    shutil.rmtree(path)
                    logger.info("Removed orphaned temporary directory")
            except OSError:
                logger.warning("Orphan cleanup failed for a temporary directory")

    async def run(self) -> None:
        while True:
            try:
                self.sweep()
            except OSError:
                logger.warning("Could not scan temporary directory")
            await asyncio.sleep(24 * 3600)
