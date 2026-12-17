"""Save and switch the account Claude.app is signed in to (what its Code tab runs on).

A saved account is a snapshot of the app's login files (Cookies, Local/Session Storage, IndexedDB, ...
plus the four login keys of config.json). Everything in a snapshot is already encrypted by the app
with its own Keychain key, so nothing here handles a plain-text token. Switching = quit Claude.app,
store the outgoing account's newest files, put the target's files in place, relaunch.

Safety rules: nothing is force-killed; the outgoing login is stored (profile + a safety backup) BEFORE
the app folder is touched; the swap is journalled so a crash at any point can be rolled back by `heal`;
nothing is deleted unless an identical copy exists elsewhere.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from . import appdata, config as cfgmod
from .core import NAME_RE, Base
from .errors import RotatorError

AUTH_FILES = ("Cookies", "Cookies-journal")
AUTH_DIRS = ("Network", "Local Storage", "Session Storage", "IndexedDB", "WebStorage", "Partitions")
AUTH_ITEMS = AUTH_FILES + AUTH_DIRS
CONFIG_KEYS = ("oauth:tokenCache", "oauth:tokenCacheV2", "lastKnownAccountUuid", "lastActiveOrgUuid")
KEEP_BACKUPS = 5
QUIT_TIMEOUT = 45
JOURNAL = ".rotator-pending.json"
STAGE = ".rotator-stage"
OLD = ".rotator-old"
FAILED = ".rotator-failed"
BACKUP_NAME = re.compile(r"\d{8}-\d{6}(-\d+)?")


def _all_gone() -> bool:
    mains, helpers = appdata.claude_processes()
    return not mains and not helpers


def default_quit(timeout: float = QUIT_TIMEOUT) -> bool:
    """Ask Claude.app to quit like a user would; True once it AND its helpers are gone (they hold the
    login files open for a moment after the main process exits). Never force-kills."""
    if appdata.claude_running():
        subprocess.run(["/usr/bin/osascript", "-e", 'tell application "Claude" to quit'],
                       capture_output=True, timeout=20)
    deadline = time.time() + timeout + 15
    while time.time() < deadline:
        if _all_gone():
            time.sleep(1)
            return _all_gone()
        time.sleep(1.0)
    return False


def default_launch() -> None:
    subprocess.run(["/usr/bin/open", "-a", "Claude"], capture_output=True)


# ---- low-level helpers -------------------------------------------------------------------------

def _copy_item(src: Path, dst: Path) -> None:
    if src.is_dir() and not src.is_symlink():
        shutil.copytree(src, dst, symlinks=True)
    else:
        shutil.copy2(src, dst, follow_symlinks=False)


def _private_tree(root: Path) -> None:
    os.chmod(root, 0o700)
    for dp, dns, fns in os.walk(root):
        for d in dns:
            p = os.path.join(dp, d)
            if not os.path.islink(p):
                os.chmod(p, 0o700)
        for f in fns:
            p = os.path.join(dp, f)
            if not os.path.islink(p):
                os.chmod(p, 0o600)


def _unique(path: Path) -> Path:
    if not path.exists():
        return path
    n = 1
    while Path(f"{path}-{n}").exists():
        n += 1
    return Path(f"{path}-{n}")


def pending(app: Path) -> bool:
    return (Path(app) / JOURNAL).exists()


def _write_durable(path: Path, data: dict) -> None:
    """Write a small file so that it survives a power cut: write, fsync, rename, fsync the folder."""
    path = Path(path)
    tmp = path.with_name(cfgmod.TMP_PREFIX + path.name)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)
    dfd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _sweep(app: Path, backups: Path | None = None) -> None:
    """Remove our own stale temp files and partial copies (they hold tokens at rest)."""
    now = time.time()
    for pattern in (cfgmod.TMP_PREFIX + "*", ".rotator-pending.json.*"):
        for t in Path(app).glob(pattern):
            try:
                if now - t.stat().st_mtime > 3600:
                    t.unlink()
            except OSError:
                pass
    for t in Path(app).glob(".rotator-*-leftover-*"):          # set aside after an interrupted attempt
        try:
            if now - t.stat().st_mtime > 30 * 86400:
                shutil.rmtree(t, ignore_errors=True)
        except OSError:
            pass
    if backups and backups.is_dir():
        for t in backups.glob("*.new"):
            try:
                if now - t.stat().st_mtime > 3600:
                    shutil.rmtree(t, ignore_errors=True)
            except OSError:
                pass


# ---- snapshots ---------------------------------------------------------------------------------

def read_meta(profile: Path) -> dict:
    try:
        m = json.loads((profile / "meta.json").read_text())
        json.loads((profile / "config-keys.json").read_text())
        assert isinstance(m, dict) and (profile / "auth").is_dir()
        return m
    except (OSError, ValueError, AssertionError):
        raise RotatorError(f"saved login at {profile} is missing or damaged. Sign in and add it again") from None


def is_valid(profile: Path) -> bool:
    try:
        read_meta(profile)
        return True
    except RotatorError:
        return False


def repair_profile(dest: Path) -> None:
    """If a snapshot swap was interrupted, bring back the last good generation."""
    dest = Path(dest)
    prev = dest.with_name(dest.name + ".prev")
    if not is_valid(dest) and is_valid(prev):
        if dest.exists():
            os.rename(dest, _unique(dest.with_name(dest.name + ".broken")))
        os.rename(prev, dest)


def snapshot(app: Path, dest: Path, expect_uuid: str | None = None, require_login: bool = True,
             keep_prev: bool = True) -> dict:
    """Copy the app's login files into `dest` (an older snapshot there is kept once as .prev).
    The app must be quit. With require_login it refuses to store a signed-out or unexpected state."""
    app, dest = Path(app), Path(dest)
    if pending(app):
        raise RotatorError("an earlier switch was interrupted; run 'claude-rotator recover' first")
    acct = appdata.identity(app)[0]
    if require_login:
        if not acct or not appdata.has_login(app):
            raise RotatorError("Claude.app is not signed in, so there is nothing to save")
        if expect_uuid and acct != expect_uuid:
            raise RotatorError("Claude.app is signed in to a different account than expected; nothing was saved")
    try:
        cfg = appdata.read_config(app)
    except RotatorError:
        if require_login:
            raise
        cfg = {}
    cfgmod.mkdirs(dest.parent)
    new = dest.with_name(dest.name + ".new")
    if new.exists():
        shutil.rmtree(new)          # only ever our own half-written copy
    (new / "auth").mkdir(parents=True, mode=0o700)
    for item in AUTH_ITEMS:
        if os.path.lexists(app / item):
            _copy_item(app / item, new / "auth" / item)
    keys = {k: cfg[k] for k in CONFIG_KEYS if k in cfg}
    meta = {"uuid": acct, "saved_at": int(time.time())}
    (new / "config-keys.json").write_text(json.dumps(keys))
    (new / "meta.json").write_text(json.dumps(meta))
    _private_tree(new)
    if dest.exists():
        prev = dest.with_name(dest.name + ".prev")
        if keep_prev:
            if prev.exists():
                shutil.rmtree(prev)
            os.rename(dest, prev)
        else:
            os.rename(dest, _unique(dest.with_name(dest.name + ".replaced")))
    if dest.exists():          # something repaired it from .prev while we worked: keep that aside, install ours
        os.rename(dest, _unique(dest.with_name(dest.name + ".replaced")))
    os.rename(new, dest)
    return meta


def heal(app: Path) -> bool:
    """Roll back an interrupted or failed swap using the journal. True if something was rolled back."""
    app = Path(app)
    jpath = app / JOURNAL
    if not jpath.exists():
        return False
    old = app / OLD
    try:
        orig = set(json.loads(jpath.read_text()).get("orig_items", []))
    except (OSError, ValueError, AttributeError):
        # unreadable (e.g. cut short by a power loss): whatever was moved into .rotator-old are the originals
        orig = {i for i in AUTH_ITEMS if os.path.lexists(old / i)}
    failed = app / FAILED
    if failed.exists():
        shutil.rmtree(failed)      # only holds copies of a saved login, never originals
    failed.mkdir(mode=0o700)
    for item in AUTH_ITEMS:
        here, there = app / item, old / item
        if item in orig:
            if os.path.lexists(there):                  # it had been moved out: put the original back
                if os.path.lexists(here):
                    os.rename(here, failed / item)
                os.rename(there, here)
        elif os.path.lexists(here):                     # it did not exist before: it came from the swap
            os.rename(here, failed / item)
    saved_cfg = old / "config.json"
    if saved_cfg.exists():
        tmp = app / "config.json.rotator-restore"
        shutil.copyfile(saved_cfg, tmp)
        os.replace(tmp, Path(os.path.realpath(app / "config.json")))
    jpath.unlink()
    shutil.rmtree(app / STAGE, ignore_errors=True)
    shutil.rmtree(old, ignore_errors=True)    # everything it held has been put back
    shutil.rmtree(failed, ignore_errors=True)
    return True


def restore(app: Path, profile: Path, expect_uuid: str | None = None) -> None:
    """Put a snapshot's login files in place. The app must be quit. Journalled; rolls itself back on failure."""
    app = Path(app)
    meta = read_meta(profile)
    if pending(app):
        raise RotatorError("an earlier switch was interrupted; run 'claude-rotator recover' first")
    if expect_uuid and meta.get("uuid") != expect_uuid:
        raise RotatorError("saved login belongs to a different account than expected")
    keys = json.loads((profile / "config-keys.json").read_text())
    stamp = int(time.time())
    for name in (STAGE, OLD):                       # leftovers are set aside, never deleted
        if os.path.lexists(app / name):
            os.rename(app / name, _unique(app / f"{name}-leftover-{stamp}"))
    stage, old = app / STAGE, app / OLD
    cfg_path = app / "config.json"
    cfg_real = Path(os.path.realpath(cfg_path))
    try:                                            # staging only copies: a failure here changes nothing
        stage.mkdir(mode=0o700)
        old.mkdir(mode=0o700)
        for item in AUTH_ITEMS:
            if (profile / "auth" / item).exists():
                _copy_item(profile / "auth" / item, stage / item)
        if cfg_path.exists():
            shutil.copyfile(cfg_path, old / "config.json")
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)    # copies of a saved login, and an empty/partial config copy
        shutil.rmtree(old, ignore_errors=True)
        raise
    orig = [i for i in AUTH_ITEMS if os.path.lexists(app / i)]
    _write_durable(app / JOURNAL, {"orig_items": orig, "to": meta.get("uuid"), "ts": stamp})
    try:
        for item in AUTH_ITEMS:
            if os.path.lexists(app / item):
                os.rename(app / item, old / item)
            if (stage / item).exists():
                os.rename(stage / item, app / item)
        cfg = appdata.read_config(app) if cfg_path.exists() else {}
        for k in CONFIG_KEYS:
            if k in keys:
                cfg[k] = keys[k]
            else:
                cfg.pop(k, None)
        mode = cfg_real.stat().st_mode & 0o777 if cfg_real.exists() else 0o600
        cfgmod.atomic_write_json(cfg_real, cfg, mode)
    except BaseException:
        heal(app)
        raise
    (app / JOURNAL).unlink()
    shutil.rmtree(stage, ignore_errors=True)
    shutil.rmtree(old, ignore_errors=True)   # the outgoing files exist in its snapshot and the safety backup


# ---- safety backups ----------------------------------------------------------------------------

def valid_backups(folder: Path) -> list:
    """Complete safety backups, oldest first (by the time recorded inside them)."""
    out = []
    if folder.is_dir():
        for p in folder.iterdir():
            if BACKUP_NAME.fullmatch(p.name) and is_valid(p):
                out.append((read_meta(p).get("saved_at", 0), p.name, p))
    return [p for _, _, p in sorted(out)]


def make_backup(app: Path, folder: Path, prune_old: bool = True) -> Path:
    _sweep(app, folder)
    dest = _unique(folder / time.strftime("%Y%m%d-%H%M%S"))
    snapshot(app, dest, require_login=False, keep_prev=False)
    if prune_old:
        good = valid_backups(folder)
        for p in good[:-KEEP_BACKUPS]:               # never the newest valid one
            shutil.rmtree(p, ignore_errors=True)
    return dest


# ---- the rotator for Claude.app accounts -------------------------------------------------------

def make_blank(folder: Path) -> Path:
    """A snapshot of 'nobody is signed in': restoring it clears the login without signing out."""
    (folder / "auth").mkdir(parents=True, mode=0o700)
    (folder / "config-keys.json").write_text("{}")
    (folder / "meta.json").write_text(json.dumps({"uuid": None, "saved_at": int(time.time())}))
    return folder


class AppRotator(Base):
    """Accounts are Claude.app logins, stored as snapshots of the app's login files."""

    def __init__(self, home=None, app=None, quit_fn=None, launch_fn=None, running_fn=None):
        super().__init__(home)
        self.app = Path(app) if app else appdata.app_dir()
        self.running_fn = running_fn or appdata.claude_running
        self.quit_fn = quit_fn or default_quit
        self.launch_fn = launch_fn or default_launch

    @property
    def profiles(self) -> Path:
        return self.home / "app-profiles"

    def profile(self, name: str) -> Path:
        p = self.profiles / name
        repair_profile(p)
        return p

    def usable(self, name: str) -> bool:
        """True if this account has a complete saved login that matches it."""
        meta = self.cfg()["accounts"].get(name)
        try:
            return bool(meta) and read_meta(self.profile(name)).get("uuid") == meta.get("uuid")
        except RotatorError:
            return False

    # identity ---------------------------------------------------------
    def live_uuid(self):
        return appdata.identity(self.app)[0]

    def identify(self):
        """Name of the saved account Claude.app is signed in to right now, or None (also when it is signed out)."""
        uuid = self.live_uuid()
        if not uuid or not appdata.has_login(self.app):
            return None
        for name, meta in self.cfg()["accounts"].items():
            if meta.get("uuid") == uuid:
                return name
        return None

    def _relaunch_if(self, was_running: bool) -> None:
        if pending(self.app):      # never reopen the app on a half-finished swap
            return
        if was_running and not self.running_fn():
            self.launch_fn()

    def has_state(self) -> bool:
        """Is a login (even a half-written one) signed in? A signed-out app holds nothing worth a backup."""
        return appdata.has_login(self.app) or bool(self.live_uuid())

    def _quit(self) -> None:
        if not self.quit_fn():
            raise RotatorError("Claude.app did not quit within a minute. A dialog may be waiting, or macOS may "
                               "have asked to let claude-rotator control Claude (choose Allow). Nothing was changed")
        if pending(self.app):
            heal(self.app)   # finish rolling back an interrupted earlier attempt before anything else
        _sweep(self.app)

    # saving ------------------------------------------------------------
    def check_add(self, name: str):
        """Validate without changing anything. Returns (accountUuid, orgUuid).
        Saving under a name that already holds this same account refreshes its saved login."""
        if not NAME_RE.fullmatch(name or ""):
            raise RotatorError("name must be 1-32 chars: a-z, 0-9, '-' or '_', starting with a letter/digit")
        if pending(self.app):
            raise RotatorError("an earlier switch was interrupted; run 'claude-rotator recover' first")
        cfg = self.cfg()
        acct, org = appdata.identity(self.app)
        if not acct or not appdata.has_login(self.app):
            raise RotatorError("Claude.app is not fully signed in yet. Finish signing in, then try again")
        existing = cfg["accounts"].get(name)
        if existing and existing.get("uuid") not in (None, acct):
            raise RotatorError(f"'{name}' is a different account. Pick another name, "
                               f"or remove '{name}' first")
        for other, meta in cfg["accounts"].items():
            if meta.get("uuid") == acct and other != name:
                raise RotatorError(f"this account is already saved as '{other}'")
        return acct, org

    def add(self, name: str) -> dict:
        acct, org = self.check_add(name)
        was_running = self.running_fn()
        try:
            self._quit()
            snapshot(self.app, self.profile(name), expect_uuid=acct)
        finally:
            self._relaunch_if(was_running)
        cfg = self.cfg()
        cfg["accounts"][name] = {"uuid": acct, "org": org}
        self.save_cfg(cfg)
        self.sync_sessions()
        return cfg["accounts"][name]

    def remove(self, name: str) -> None:
        cfg = self.cfg()
        if name not in cfg["accounts"]:
            raise RotatorError(f"unknown account '{name}'")
        gone = self.home / "app-profiles-removed"
        for suffix in ("", ".prev", ".new", ".broken"):   # kept, not deleted: every generation is moved aside
            p = self.profiles / (name + suffix)
            if p.exists():
                cfgmod.mkdirs(gone)
                os.rename(p, _unique(gone / f"{name}{suffix}.{int(time.time())}"))
        del cfg["accounts"][name]
        self.save_cfg(cfg)

    # switching ---------------------------------------------------------
    def check_switch(self, name: str) -> str:
        """Validate without changing anything. Returns "already" or "ok"."""
        cfg = self.cfg()
        meta = cfg["accounts"].get(name)
        if not meta:
            raise RotatorError(f"unknown account '{name}'")
        if pending(self.app):
            raise RotatorError("an earlier switch was interrupted; run 'claude-rotator recover' first")
        tmeta = read_meta(self.profile(name))
        if tmeta.get("uuid") != meta.get("uuid"):
            raise RotatorError(f"saved login for '{name}' does not match its account. Sign in and save it again")
        if self.live_uuid() == meta["uuid"] and appdata.has_login(self.app):
            return "already"
        self._require_saved_current()
        return "ok"

    def _require_saved_current(self) -> None:
        if appdata.has_login(self.app) and self.identify() is None:
            if self.live_uuid():
                raise RotatorError("the account Claude.app is signed in to is not saved, so switching would "
                                   "lose its login. Save it first (pick 'Save the account signed in now')")
            raise RotatorError("Claude.app is still finishing a sign-in. Wait a moment, then try again")

    def check_new(self) -> None:
        if pending(self.app):
            raise RotatorError("an earlier switch was interrupted; run 'claude-rotator recover' first")
        self._require_saved_current()

    def switch(self, name: str) -> str:
        if self.check_switch(name) == "already":
            return "already"
        meta = self.cfg()["accounts"][name]
        return self._swap(self.profile(name), meta["uuid"], name)

    def new_login(self) -> str:
        """Clear Claude.app's login (without signing out, so saved accounts stay valid) to sign in to another."""
        self.check_new()
        with tempfile.TemporaryDirectory(prefix="rotator-blank-") as d:
            blank = make_blank(Path(d) / "blank")
            return self._swap(blank, None, "a new account")

    def _swap(self, target: Path, target_uuid, label: str) -> str:
        try:
            self._quit()
            self.sync_sessions()                      # the app is idle now, so its session files are not being written
            out_uuid = self.live_uuid()
            signed_in = bool(out_uuid) and appdata.has_login(self.app)
            outgoing = self.identify() if signed_in else None
            backup = None
            if outgoing:
                # the outgoing login is stored twice BEFORE the app folder is touched
                backup = make_backup(self.app, self.home / "app-backups")
                snapshot(self.app, self.profile(outgoing), expect_uuid=out_uuid)
            elif self.has_state():       # a login that is not saved (even half-written): kept for good, never pruned
                backup = make_backup(self.app, self.home / "app-unsaved-logins", prune_old=False)
            if self.running_fn():
                raise RotatorError("Claude.app was started again during the switch. Nothing was changed; "
                                   "quit it and try again")
            swapped = False
            try:
                restore(self.app, target, expect_uuid=target_uuid)
                swapped = True
                now_uuid, has = appdata.identity(self.app)[0], appdata.has_login(self.app)
                if target_uuid is None:
                    if now_uuid or has:
                        raise RotatorError("the login was not cleared")
                elif now_uuid != target_uuid or not has:
                    raise RotatorError("verification after the switch failed")
            except BaseException as e:
                rollback_ok = True
                if backup is not None or pending(self.app):
                    try:
                        if pending(self.app):
                            heal(self.app)         # restore() normally did this itself already
                        elif swapped and backup is not None:
                            restore(self.app, backup)
                    except Exception:
                        rollback_ok = False
                if not isinstance(e, Exception):    # a stop request: roll back (done above), then keep stopping
                    raise
                if not rollback_ok:
                    raise RotatorError(f"switch to {label} failed ({e}) and the rollback also failed. "
                                       "Run: claude-rotator recover") from e
                raise RotatorError(f"switch to {label} failed and was rolled back: {e}") from e
        finally:
            self._relaunch_if(True)        # the user picked an account: open Claude.app on it

        return "switched"

    def check_recover(self) -> None:
        if not pending(self.app):
            raise RotatorError("no interrupted switch to recover (use 'claude-rotator restore' to put back a safety backup)")

    def recover(self) -> str:
        """Roll back an interrupted swap. Does nothing (and does not quit the app) if none is pending, so a
        'recover' that waited behind a switch which has since finished cannot undo it."""
        self.check_recover()
        was_running = self.running_fn()
        try:
            if not self.quit_fn():
                raise RotatorError("Claude.app did not quit. Nothing was changed")
            if pending(self.app):
                heal(self.app)
            return "rolled back the interrupted switch"
        finally:
            self._relaunch_if(was_running)

    def restore_backup(self) -> str:
        """Put back the newest valid safety backup of the login files (the current ones are kept first)."""
        was_running = self.running_fn()
        try:
            if not self.quit_fn():
                raise RotatorError("Claude.app did not quit. Nothing was changed")
            if pending(self.app):
                heal(self.app)
            good = valid_backups(self.home / "app-backups") + valid_backups(self.home / "app-unsaved-logins")
            good.sort(key=lambda p: read_meta(p).get("saved_at", 0))
            if not good:
                raise RotatorError("no safety backup exists yet")
            if self.has_state():
                make_backup(self.app, self.home / "app-unsaved-logins", prune_old=False)
            restore(self.app, good[-1])
            return f"restored the safety backup {good[-1].name}"
        finally:
            self._relaunch_if(was_running)
