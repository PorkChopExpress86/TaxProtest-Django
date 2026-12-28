"""The download and extract folders of the HCAD files, and the lock on changing them."""

import fcntl
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from django.conf import settings


def ensure_download_dir() -> str:
    download_dir = Path(settings.HCAD_DOWNLOAD_DIR)
    download_dir.mkdir(parents=True, exist_ok=True)
    return os.fspath(download_dir)


def ensure_extract_dir() -> str:
    extract_dir = Path(settings.HCAD_EXTRACT_DIR)
    extract_dir.mkdir(parents=True, exist_ok=True)
    return os.fspath(extract_dir)


class DownloadInProgress(RuntimeError):
    """Another command or task is changing the HCAD files."""


@contextmanager
def sole_download(folder: Path) -> Iterator[None]:
    """Hold the lock on the HCAD files for the block, or raise ``DownloadInProgress``.

    ``folder`` is the download folder, also for a change to the extracted files only.

    A block that Ctrl-C ends while threads it started still run keeps the lock until they have
    ended. The system releases the lock when its process ends, however it ends, so a killed holder
    never blocks the next one. The folder itself is locked, because a lock file in it would become
    one of the sources that imports copy.
    """
    descriptor = os.open(folder, os.O_RDONLY)
    threads_before = set(threading.enumerate())
    left_running: set[threading.Thread] = set()
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise DownloadInProgress(
                f"Another command is changing the HCAD files in {folder}. "
                "Wait for it to end, then try again."
            ) from exc
        yield
    except KeyboardInterrupt:
        # A second Ctrl-C ends the wait for the download threads, but they go on writing.
        left_running = set(threading.enumerate()) - threads_before
        raise
    finally:
        if left_running:
            threading.Thread(
                target=_close_after, args=(left_running, descriptor), daemon=True
            ).start()
        else:
            os.close(descriptor)


def _close_after(threads: set[threading.Thread], descriptor: int) -> None:
    for thread in threads:
        thread.join()
    os.close(descriptor)
