"""macOS dialogs (osascript). Nothing here keeps running: each call shows one dialog and returns."""

from __future__ import annotations

import subprocess


def _q(s: str) -> str:
    """Quote text for an AppleScript string literal."""
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ") + '"'


def _osascript(script: str, timeout: float = 600):
    return subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, text=True,
                          timeout=timeout)


def notify(title: str, message: str, runner=None) -> None:
    try:
        (runner or _osascript)(f"display notification {_q(message)} with title {_q(title)}")
    except Exception:
        pass  # a missing notification must never break a switch


def pick_dialog(labels: list, default_index: int = 0, runner=None):
    """Show the account chooser. Returns the index of the chosen line, or None if cancelled."""
    items = ", ".join(_q(label) for label in labels)
    default = labels[default_index]
    script = (f"choose from list {{{items}}} with title \"Claude account\" "
              f"with prompt \"Switch Claude to which account?\\n(Claude.app quits and reopens.)\" "
              f"default items {{{_q(default)}}} OK button name \"Switch\" cancel button name \"Cancel\"")
    try:
        r = (runner or _osascript)(script)
    except Exception:
        return None
    answer = (r.stdout or "").rstrip("\n")        # labels start with spaces: never strip the left side
    if r.returncode != 0 or not answer.strip() or answer == "false":
        return None
    return labels.index(answer) if answer in labels else None


def ask_name(runner=None):
    """Ask for a name for the account that is signed in now. Returns the text or None."""
    script = ("display dialog \"Name for this account (letters, numbers, - or _):\" default answer \"\" "
              "with title \"Claude account\" buttons {\"Cancel\", \"Save\"} default button \"Save\" "
              "cancel button \"Cancel\"")
    try:
        r = (runner or _osascript)(script)
    except Exception:
        return None
    out = r.stdout or ""
    if r.returncode != 0 or "text returned:" not in out:
        return None
    text = out.split("text returned:", 1)[1].strip()
    return text.split(", gave up:")[0].strip() or None
