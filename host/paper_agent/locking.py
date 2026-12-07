"""Cross-platform process lock for ordered display writes."""

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import time

from .paths import data_dir


@contextmanager
def named_lock(name: str):
    """Acquire a cross-platform process lock in the application data folder."""
    folder = data_dir()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt

            if path.stat().st_size == 0:
                stream.write(b"\0")
                stream.flush()
            while True:
                stream.seek(0)
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.1)
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


@contextmanager
def display_lock(device_id: str | None = None):
    """Serialize uploads to one display without blocking other displays."""
    if device_id is None:
        lock_name = "display.lock"
    else:
        identity = hashlib.sha256(str(device_id).encode("utf-8")).hexdigest()[:24]
        lock_name = f"display-{identity}.lock"
    with named_lock(lock_name):
        yield
