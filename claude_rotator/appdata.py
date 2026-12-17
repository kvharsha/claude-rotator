"""Read-only access to what Claude.app itself stores: which account is signed in.

Claude.app's Code tab runs on the app's own login (not the `Claude Code-credentials` Keychain item),
kept in ~/Library/Application Support/Claude/config.json: lastKnownAccountUuid / lastActiveOrgUuid plus
oauth:tokenCache* (encrypted by the app).
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from .config import ID_RE
from .errors import RotatorError


def app_dir() -> Path:
    env = os.environ.get("CLAUDE_ROTATOR_APP_DIR")
    return Path(env) if env else Path.home() / "Library" / "Application Support" / "Claude"


def read_config(app: Path) -> dict:
    p = app / "config.json"
    try:
        d = json.loads(p.read_text())
    except FileNotFoundError:
        raise RotatorError(f"Claude.app has no config yet ({p}). Open it and sign in first") from None
    except (ValueError, UnicodeDecodeError):
        raise RotatorError(f"{p} is unreadable right now; try again in a moment") from None
    if not isinstance(d, dict):
        raise RotatorError(f"{p} has an unexpected format")
    return d


def identity(app: Path):
    """(accountUuid, orgUuid) of the account Claude.app is signed in to, or (None, None)."""
    try:
        cfg = read_config(app)
    except RotatorError:
        return None, None
    acct, org = cfg.get("lastKnownAccountUuid"), cfg.get("lastActiveOrgUuid")
    ok = lambda v: isinstance(v, str) and ID_RE.fullmatch(v)
    return (acct if ok(acct) else None), (org if ok(org) else None)


def has_login(app: Path) -> bool:
    try:
        cfg = read_config(app)
    except RotatorError:
        return False
    return bool(cfg.get("oauth:tokenCacheV2") or cfg.get("oauth:tokenCache"))


MAIN_SUFFIX = "/Claude.app/Contents/MacOS/Claude"
HELPER_MARK = "/Claude.app/Contents/Frameworks/"


def _commands() -> list:
    r = subprocess.run(["/bin/ps", "-ax", "-o", "pid=,command="], capture_output=True, text=True)
    out = []
    for line in r.stdout.splitlines():
        pid, _, cmd = line.strip().partition(" ")
        if pid.isdigit():
            out.append((int(pid), cmd.strip()))
    return out


def claude_processes():
    """(main-process ids, helper-process ids) of Claude.app, wherever it is installed. One `ps` call.
    Helpers (GPU, network, renderer) can outlive the main process and keep the login files open."""
    cmds = _commands()
    mains = [pid for pid, cmd in cmds if cmd.endswith(MAIN_SUFFIX) or (MAIN_SUFFIX + " ") in cmd]
    helpers = [pid for pid, cmd in cmds if HELPER_MARK in cmd]
    return mains, helpers


def claude_running() -> bool:
    return bool(claude_processes()[0])
