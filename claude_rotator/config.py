"""The saved-accounts file (~/.claude-rotator/config.json). It never holds a token."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

from .errors import RotatorError

TMP_PREFIX = ".rotator-tmp-"      # our temp files carry this, so leftovers can be recognised and swept
ID_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z-]{6,63}")   # an account or organisation id (use with fullmatch)


def home() -> Path:
    return Path(os.environ.get("CLAUDE_ROTATOR_HOME") or Path.home() / ".claude-rotator")


def mkdirs(path: Path) -> None:
    """Create missing folders, each private (0700). Existing folders are left alone."""
    missing = []
    p = Path(path)
    while not p.exists() and p != p.parent:
        missing.append(p)
        p = p.parent
    for d in reversed(missing):
        d.mkdir(mode=0o700, exist_ok=True)
        os.chmod(d, 0o700)


def atomic_write_json(path: Path, data, mode: int = 0o600) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=TMP_PREFIX + path.name + ".")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _read(path: Path):
    """The JSON object in the file, or None if there is no file. ValueError if it is not a JSON object."""
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    if not isinstance(data, dict):
        raise ValueError("not an object")
    return data


def _id(value):
    return value if isinstance(value, str) and ID_RE.fullmatch(value) else None


def _clean(data: dict) -> dict:
    """Only what the tool uses: {"accounts": {name: {"uuid", "org"}}} (older files had more). An id that is
    not a valid id becomes None, so the account stays listed but is never used."""
    accounts = data.get("accounts")
    accounts = accounts if isinstance(accounts, dict) else {}
    return {"accounts": {n: {"uuid": _id(a.get("uuid")), "org": _id(a.get("org"))}
                         for n, a in accounts.items() if isinstance(a, dict)}}


def _good_backup(path: Path):
    try:
        return _read(path.with_name("config.json.bak"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def _restore_backup(path: Path, keep_broken: bool) -> None:
    """Put config.json.bak in place without ever leaving the folder without a config.json."""
    if keep_broken and path.exists():
        shutil.copyfile(path, path.with_name(f"config.json.corrupt-{int(time.time())}"))
    tmp = path.with_name(TMP_PREFIX + "config.json.restore")
    shutil.copyfile(path.with_name("config.json.bak"), tmp)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def load_config(base: Path) -> dict:
    path = Path(base) / "config.json"
    try:
        data = _read(path)
    except (ValueError, UnicodeDecodeError):
        if _good_backup(path) is None:
            raise RotatorError(f"{path} is corrupt. Fix or restore it; refusing to continue so "
                               "your saved accounts are not forgotten") from None
        _restore_backup(path, keep_broken=True)
        return _clean(_read(path))
    if data is None and _good_backup(path) is not None:     # config.json vanished (e.g. a kill mid-write)
        _restore_backup(path, keep_broken=False)
        return _clean(_read(path))
    return _clean(data or {})


def save_config(base: Path, cfg: dict) -> None:
    path = Path(base) / "config.json"
    if path.exists():
        try:
            _read(path)                           # only keep a copy of a file that is itself good
            shutil.copyfile(path, path.with_name("config.json.bak"))
            os.chmod(path.with_name("config.json.bak"), 0o600)
        except (OSError, ValueError):
            pass
    atomic_write_json(path, {"accounts": cfg["accounts"]})
