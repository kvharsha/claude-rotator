"""Command line entry point. Everything runs on demand; nothing stays resident."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

from . import appdata, appswitch, ui
from .appswitch import AppRotator
from .errors import RotatorError

SCRIPT = str(Path(__file__).resolve().parent.parent / "bin" / "claude-rotator")
USAGE = """usage: claude-rotator [command]

  (none)         small window to choose an account
  list           saved accounts
  status         who is signed in, and whether Claude.app is running
  remove <name>  forget an account (its saved files are moved aside, not deleted)
  recover [--yes]  roll back an interrupted switch
  restore [--yes]  put back the newest safety backup of the login files
"""


def spawn_detached(argv, logfile: Path) -> None:
    """Start a helper that survives Claude.app quitting (it is not tied to the app's terminal)."""
    logfile.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    log = os.fdopen(os.open(logfile, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "ab")
    os.chmod(logfile, 0o600)
    try:
        if logfile.stat().st_size > 256 * 1024:      # keep the log small: it only ever holds error text
            logfile.write_bytes(logfile.read_bytes()[-32 * 1024:])
    except OSError:
        pass
    try:
        subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         start_new_session=True, close_fds=True)
    finally:
        log.close()


def confirm_restart(yes: bool, what: str, prompt=input, tty=None) -> bool:
    if yes:
        return True
    tty = sys.stdin.isatty() if tty is None else tty
    if not tty:
        raise RotatorError("this restarts Claude.app; run it in a terminal or add --yes")
    ans = prompt(f"This quits Claude.app and reopens it ({what}).\n"
                 "Running Code sessions end (this one too). Continue? [y/N] ")
    return ans.strip().lower() in ("y", "yes")


def do_op(rot, op: str, name: str = "") -> str:
    """Run one operation inline (this may quit and relaunch Claude.app). Also what the detached helper runs."""
    try:
        with rot.lock(timeout=300):
            if op == "recover":
                return f"Recovered: {rot.recover()}."
            if op == "restore":
                return f"Recovered: {rot.restore_backup()}."
            if op == "add":
                rot.add(name)
                return f"Saved '{name}'."
            if op == "new":
                rot.new_login()
                return ("Claude.app is signed out so you can sign in to another account. "
                        "Afterwards open the picker and choose 'Save the account signed in now'.")
            return "Already on '%s'." % name if rot.switch(name) == "already" else f"Switched to '{name}'."
    except RotatorError:
        raise
    except Exception as e:     # whatever went wrong must reach the user, not just the log
        raise RotatorError(f"{type(e).__name__}: {e}") from e


def run_op(rot, op: str, name: str, yes: bool, spawn=None, confirm=confirm_restart) -> int:
    """Validate now (so mistakes show immediately), then do it, detached if Claude.app must restart."""
    if op == "add":
        rot.check_add(name)
    elif op == "new":
        rot.check_new()
    elif op == "recover":
        rot.check_recover()
    elif op == "use" and rot.check_switch(name) == "already":
        if not rot.running_fn():
            rot.launch_fn()                          # it is the account you picked: just open the app
        print(f"Already on '{name}'.")
        return 0
    if not rot.running_fn():
        print(do_op(rot, op, name))
        return 0
    if not confirm(yes, {"use": f"signed in as '{name}'", "add": f"to save '{name}'",
                         "new": "signed out, ready for a new account", "recover": "undoing an interrupted switch",
                         "restore": "previous login from the newest backup"}[op]):
        print("Cancelled.")
        return 0
    argv = [sys.executable, SCRIPT, "_run", op] + ([name] if name else [])
    (spawn or spawn_detached)(argv, rot.home / "logs" / "app-switch.log")
    print("Claude.app will quit and reopen in a few seconds.")
    return 0


def cmd_helper(rot, op: str, name: str = "") -> int:
    """Hidden: the detached helper. Outlives the terminal and Claude.app; rolls back if asked to stop."""
    signal.signal(signal.SIGHUP, signal.SIG_IGN)

    def _stop(signum, frame):
        raise KeyboardInterrupt()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        ui.notify("Claude account", do_op(rot, op, name))
        return 0
    except (RotatorError, KeyboardInterrupt) as e:
        ui.notify("Claude account switch failed", str(e) or "interrupted")
        print(f"error: {e}", file=sys.stderr)
        return 1


def cmd_list(rot) -> int:
    accounts, active = rot.cfg()["accounts"], rot.identify()
    if not accounts:
        print("No accounts saved yet. Open the picker and choose 'Save the account signed in now'.")
        return 0
    for n in accounts:
        state = "ready" if rot.usable(n) else "needs saving again: sign in to it, then choose 'Save the account signed in now'"
        print(f"{'*' if n == active else ' '} {n:<16}{state}")
    if rot.live_uuid() and active is None:
        print("\nNote: the account signed in now is not saved. Open the picker and save it.")
    return 0


def cmd_status(rot) -> int:
    acct, _ = appdata.identity(rot.app)
    if not acct or not appdata.has_login(rot.app):
        print("Claude.app is not signed in (or its config is unreadable).")
    else:
        saved = rot.identify()
        print(f"Claude.app is signed in as account {acct[:8]}…  " + (f"(saved as '{saved}')" if saved else "(not saved yet)"))
    print("Claude.app is " + ("running" if rot.running_fn() else "not running"))
    if appswitch.pending(rot.app):
        print("WARNING: an earlier switch was interrupted. Run: claude-rotator recover")
    return 0


def build_menu(rot):
    """The picker lines: (label, action, argument)."""
    if appswitch.pending(rot.app):
        return [("⚠  Finish the interrupted switch (recover)…", "recover", None)]
    active = rot.identify()
    rows = [(("●  " if n == active else "    ") + n, "use", n) for n in rot.cfg()["accounts"] if rot.usable(n)]
    if appdata.has_login(rot.app) and (active is None or not rot.usable(active)):
        if rot.live_uuid():
            rows.append(("＋  Save the account signed in now…", "save", None))
        else:
            rows.append(("…  Claude.app is still finishing a sign-in", "wait", None))
    rows.append(("＋  Sign in to a new account…", "new", None))
    return rows


def cmd_pick(rot, chooser=None, namer=None, spawn=None) -> int:
    try:
        rows = build_menu(rot)
        active = rot.identify()
        default = next((i for i, (_, a, n) in enumerate(rows) if a == "use" and n == active), 0)
        idx = (chooser or ui.pick_dialog)([r[0] for r in rows], default)
        if idx is None:
            return 0
        _, action, name = rows[idx]
        if action == "wait":
            ui.notify("Claude account", "Claude.app is still finishing a sign-in. Try again in a moment.")
            return 0
        if action == "use" and name == active:
            if not rot.running_fn():
                rot.launch_fn()
            ui.notify("Claude account", f"Already on '{name}'.")
            return 0
        if action == "save":
            if active and not rot.usable(active):         # a saved account whose copy is damaged: refresh it
                name = active
            else:
                name = (namer or ui.ask_name)()
                if not name:
                    return 0
            action, name = "add", name.strip().lower()
        return run_op(rot, action, name or "", True, spawn)      # choosing in the window is the confirmation
    except Exception as e:          # the applet hides stderr: anything that goes wrong must be shown
        msg = str(e) if isinstance(e, RotatorError) else f"{type(e).__name__}: {e}"
        ui.notify("Claude account", msg)
        print(f"error: {msg}", file=sys.stderr)
        return 1


def main(argv=None, rot: AppRotator | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd, rest = (argv[0] if argv else "pick"), argv[1:]
    if cmd in ("-h", "--help", "help"):
        print(USAGE)
        return 0
    one_arg = cmd == "remove"
    ok = (cmd in ("pick", "list", "status") and not rest) or (one_arg and len(rest) == 1) \
        or (cmd in ("recover", "restore") and rest in ([], ["--yes"])) \
        or (cmd == "_run" and rest[:1] in (["use"], ["add"], ["new"], ["recover"], ["restore"]) and len(rest) <= 2)
    if not ok:
        print(USAGE, file=sys.stderr)
        return 2
    rot = rot or AppRotator()
    try:
        if cmd == "pick":
            return cmd_pick(rot)
        if cmd == "list":
            return cmd_list(rot)
        if cmd == "status":
            return cmd_status(rot)
        if cmd == "remove":
            with rot.lock():
                rot.remove(rest[0])
            print(f"Removed '{rest[0]}'.")
            return 0
        if cmd in ("recover", "restore"):
            return run_op(rot, cmd, "", "--yes" in rest)
        return cmd_helper(rot, rest[0], rest[1] if len(rest) > 1 else "")
    except RotatorError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"error: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
