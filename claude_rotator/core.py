"""The lock and the base class (config access, session sharing) that AppRotator builds on."""

from __future__ import annotations

import fcntl
import os
import re
import time
from pathlib import Path

from . import config as cfgmod
from .errors import RotatorError

NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")


class Lock:
    """An flock on ~/.claude-rotator/.lock, so two switches never write the same files at once."""

    def __init__(self, home, timeout=30.0):
        self.home, self.timeout, self.fd = Path(home), timeout, None

    def __enter__(self):
        self.home.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.home, 0o700)
        fd = os.open(self.home / ".lock", os.O_CREAT | os.O_RDWR, 0o600)
        deadline = time.time() + self.timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.time() > deadline:
                    os.close(fd)
                    raise RotatorError("another claude-rotator run is in progress") from None
                time.sleep(0.2)
        self.fd = fd
        return self

    def __exit__(self, *exc):
        os.close(self.fd)


class Base:
    def __init__(self, home=None):
        self.home = Path(home) if home else cfgmod.home()

    def lock(self, timeout: float = 30.0) -> Lock:
        return Lock(self.home, timeout)

    def cfg(self) -> dict:
        return cfgmod.load_config(self.home)

    def save_cfg(self, cfg: dict) -> None:
        cfgmod.save_config(self.home, cfg)

    def sync_sessions(self):
        """Copy the Code tab's session list between accounts. Best effort: never raises."""
        try:
            from . import sessions
            return sessions.share(self)
        except Exception:
            return None
