"""Share the Code tab's session list between saved accounts.

Claude.app keeps its sidebar index per account:
    ~/Library/Application Support/Claude/claude-code-sessions/<accountUuid>/<orgUuid>/local_<id>.json
The conversations themselves (~/.claude/projects) are shared already. This module copies the
index records between the saved accounts' folders. It never deletes a record and never replaces a
record with an older one (a replaced record is backed up first).
"""

from __future__ import annotations

import filecmp
import json
import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from .config import ID_RE, mkdirs

BACKUPS_KEPT = 5       # per record and account
SKEW_MARGIN_MS = 5 * 60 * 1000   # a timestamp further in the future than this is clamped
STALE_TMP_SECONDS = 3600
SETTLE_SECONDS = 2   # a record modified this recently may still be mid-write: leave it for the next pass


def sessions_root() -> Path:
    env = os.environ.get("CLAUDE_ROTATOR_SESSIONS_DIR")
    return Path(env) if env else Path.home() / "Library" / "Application Support" / "Claude" / "claude-code-sessions"


class Rec:
    def __init__(self, path: Path):
        self.path = path
        st = path.stat()
        self.size, self.mtime = st.st_size, st.st_mtime
        self._own = "unset"

    def _own_stamp(self):
        """The record's own newest timestamp (ms), None if it has none, -1 if unreadable."""
        if self._own == "unset":
            try:
                d = json.loads(self.path.read_text())
                vals = [d.get(k) for k in ("lastActivityAt", "lastFocusedAt")]
                vals = [int(v) for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool)]
                self._own = max(vals) if vals else None
            except (OSError, ValueError, AttributeError, OverflowError):
                self._own = -1
        return self._own

    def stamp(self, now: float | None = None) -> int:
        """Freshness in ms. The record's own timestamps decide; file time only if it has none or
        its own value lies in the future (so one bad clock cannot win forever)."""
        own = self._own_stamp()
        if own == -1:
            return -1
        now_ms = int((time.time() if now is None else now) * 1000)
        if own is not None and own > now_ms + SKEW_MARGIN_MS:
            own = None      # a timestamp from the future is not believable: trust the file time instead
        return min(own if own is not None else int(self.mtime * 1000), now_ms + SKEW_MARGIN_MS)

    def settled(self, now: float) -> bool:
        return abs(now - self.mtime) >= SETTLE_SECONDS   # a just-written file may still be mid-write

    def same_file_as(self, other: "Rec") -> bool:
        return self.size == other.size and abs(self.mtime - other.mtime) < 1.0


@dataclass
class Action:
    kind: str          # "create" or "update"
    sid: str
    src: Path
    dst: Path
    account: str


def scan(d: Path) -> dict:
    out = {}
    if not d.is_dir():
        return out
    for p in sorted(d.glob("local_*.json")):
        if p.is_symlink() or not p.is_file():
            continue
        try:
            out[p.stem] = Rec(p)
        except OSError:
            pass
    return out


def tombstones(d: Path) -> set:
    """Ids of sessions the user deleted in this folder (deleted_<uuid>, with or without an extension)."""
    out = set()
    if d.is_dir():
        for p in d.glob("deleted_*"):
            x = re.sub(r"\.[A-Za-z0-9]{1,8}$", "", p.name[len("deleted_"):])
            out.add(x if x.startswith("local_") else "local_" + x)
    return out


def account_dir(rot, name: str, root: Path | None = None):
    """The folder Claude.app uses for this saved account, or None if its ids are unknown."""
    root = root or sessions_root()
    meta = rot.cfg()["accounts"].get(name, {})
    acct_uuid, org = meta.get("uuid"), meta.get("org")
    if not (acct_uuid and org and ID_RE.fullmatch(str(acct_uuid)) and ID_RE.fullmatch(str(org))):
        return None
    return root / acct_uuid / org


def account_dirs(rot, root: Path | None = None) -> dict:
    dirs = {}
    for name in rot.cfg()["accounts"]:
        d = account_dir(rot, name, root)
        if d is not None:
            dirs[name] = d
    return dirs


def _same_bytes(a: Path, b: Path) -> bool:
    try:
        return filecmp.cmp(a, b, shallow=False)
    except OSError:
        return False


def plan(dirs: dict, now: float | None = None) -> list:
    now = time.time() if now is None else now
    recs = {n: scan(d) for n, d in dirs.items()}
    deleted_anywhere = set().union(*(tombstones(d) for d in dirs.values())) if dirs else set()
    actions = []
    for sid in sorted({s for r in recs.values() for s in r} - deleted_anywhere):
        holders = {n: r[sid] for n, r in recs.items() if sid in r}
        if len(holders) == len(dirs) and len({(h.size, round(h.mtime)) for h in holders.values()}) == 1:
            continue   # everywhere and identical: nothing to read or parse
        usable = {n: h for n, h in holders.items() if h.settled(now) and h.stamp(now) >= 0}
        if not usable:
            continue
        src_name, src = max(usable.items(), key=lambda kv: (kv[1].stamp(now), kv[1].mtime, kv[0]))
        for name, d in dirs.items():
            if name == src_name:
                continue
            cur = holders.get(name)
            if cur is None:
                actions.append(Action("create", sid, src.path, d / (sid + ".json"), name))
            elif (cur.settled(now) and not cur.same_file_as(src) and src.stamp(now) > cur.stamp(now)
                  and not _same_bytes(src.path, cur.path)):
                actions.append(Action("update", sid, src.path, cur.path, name))
    return actions


# ---- applying a plan ---------------------------------------------------------------------------

def _read_stable(path: Path, now: float):
    """Bytes of a record that is settled, unchanged while we read it and valid JSON; else None."""
    try:
        if path.is_symlink() or not path.is_file():
            return None
        st1 = path.stat()
        if abs(now - st1.st_mtime) < SETTLE_SECONDS:
            return None
        data = path.read_bytes()
        st2 = path.stat()
        if (st1.st_size, st1.st_mtime_ns) != (st2.st_size, st2.st_mtime_ns) or len(data) != st1.st_size:
            return None
        if not isinstance(json.loads(data), dict):
            return None
        return data, st2
    except (OSError, ValueError):
        return None


def _write_atomic(dst: Path, data: bytes, st) -> None:
    mkdirs(dst.parent)
    tmp = dst.parent / f".rotator-{os.getpid()}-{dst.name}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)   # private from the first byte
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))   # keep the record's own time so copies compare equal
        os.replace(tmp, dst)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)


def _sweep_stale_tmp(d: Path, now: float) -> None:
    for t in d.glob(".rotator-*.tmp"):
        try:
            if now - t.stat().st_mtime > STALE_TMP_SECONDS:
                t.unlink()
        except OSError:
            pass


def _backup(rot_home: Path, account: str, dst: Path, now: float) -> None:
    folder = Path(rot_home) / "session-backups" / account
    mkdirs(folder)
    target = folder / f"{dst.stem}.{int(now)}.json"
    shutil.copyfile(dst, target)
    os.chmod(target, 0o600)
    old = sorted(folder.glob(f"{dst.stem}.*.json"))
    for extra in old[:-BACKUPS_KEPT]:
        extra.unlink()


def apply(rot_home: Path, actions: list, now: float | None = None) -> dict:
    """Perform the planned copies. Re-checks each one right before writing; never deletes."""
    now = time.time() if now is None else now
    rot_home = Path(rot_home)
    done = {"created": 0, "updated": 0, "skipped": 0, "errors": []}
    for d in {a.dst.parent for a in actions}:
        if d.is_dir():
            _sweep_stale_tmp(d, now)
    for a in actions:
        try:
            if a.kind == "create":
                if os.path.lexists(a.dst) or (a.sid in tombstones(a.dst.parent)):
                    done["skipped"] += 1   # appeared or was deleted since the plan was made
                    continue
            elif a.dst.is_symlink() or not a.dst.is_file() or abs(now - a.dst.stat().st_mtime) < SETTLE_SECONDS:
                done["skipped"] += 1       # the app may be writing it right now
                continue
            got = _read_stable(a.src, now)
            if got is None:
                done["skipped"] += 1
                continue
            data, st = got
            if a.kind == "create":
                _write_atomic(a.dst, data, st)
                done["created"] += 1
            else:
                cur = Rec(a.dst)
                if a.dst.read_bytes() == data or Rec(a.src).stamp(now) <= cur.stamp(now):
                    done["skipped"] += 1   # same content, or the destination became newer meanwhile
                    continue
                _backup(rot_home, a.account, a.dst, now)
                _write_atomic(a.dst, data, st)
                done["updated"] += 1
        except OSError as e:
            done["errors"].append(f"{a.dst.name}: {e.strerror or e}")
    return done


def share(rot, root: Path | None = None, now: float | None = None) -> dict:
    dirs = account_dirs(rot, root or sessions_root())
    if len(dirs) < 2:
        return {"created": 0, "updated": 0, "skipped": 0, "errors": []}
    return apply(rot.home, plan(dirs, now), now)
