"""Process locks shared by manual checks, scheduled checks and Telegram."""

import os
from contextlib import contextmanager

from . import state


class AlreadyRunning(RuntimeError):
    pass


@contextmanager
def process_lock(name):
    state.ensure_dir()
    # Keep the inode in place after releasing it; removing a lock file lets
    # another process lock a replacement while someone still holds the old one.
    with (state.DATA_DIR / f"{name}.lock").open("a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise AlreadyRunning(f"{name} is already running") from None
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)
