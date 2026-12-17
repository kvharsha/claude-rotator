"""Test package. No test may ever reach the real osascript, quit Claude.app or launch it."""

from types import SimpleNamespace

from claude_rotator import appswitch, ui

LEAKS = []
REAL_QUIT = appswitch.default_quit        # for the one test that exercises it with every process call faked


def _blocked_osascript(script, timeout=60):
    LEAKS.append(script)
    return SimpleNamespace(stdout="", returncode=1)


ui._osascript = _blocked_osascript


def _blocked(name):
    def blocked(*args, **kwargs):
        LEAKS.append(name)
        return False
    return blocked


appswitch.default_quit = _blocked("real quit of Claude.app")
appswitch.default_launch = _blocked("real launch of Claude.app")
