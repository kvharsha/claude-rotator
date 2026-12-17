import json
import os
import tempfile
import unittest
from pathlib import Path

from claude_rotator.appswitch import AppRotator
from tests import LEAKS

UA, OA = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa", "oooooooa-1111-4111-8111-aaaaaaaaaaaa"
UB, OB = "bbbbbbbb-2222-4222-8222-bbbbbbbbbbbb", "oooooooa-2222-4222-8222-bbbbbbbbbbbb"
UC, OC = "cccccccc-3333-4333-8333-cccccccccccc", "oooooooa-3333-4333-8333-cccccccccccc"


class AppCase(unittest.TestCase):
    """A fake Claude.app folder plus an AppRotator wired to injected quit/launch/running functions."""
    running = True

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.app = self.dir / "Claude"
        self.app.mkdir()
        self.events = []
        self.quit_ok = True
        self._old = os.environ.get("CLAUDE_ROTATOR_SESSIONS_DIR")
        os.environ["CLAUDE_ROTATOR_SESSIONS_DIR"] = str(self.dir / "sessions")   # never the real app folder
        self.addCleanup(self._restore_env)
        self.addCleanup(self._no_real_dialogs)
        self.rot = AppRotator(home=self.dir / "home", app=self.app, quit_fn=self._quit,
                              launch_fn=self._launch, running_fn=lambda: self.running)

    def _no_real_dialogs(self):
        leaked, LEAKS[:] = list(LEAKS), []
        self.assertEqual(leaked, [], "a test reached the real osascript (would show a real notification)")

    def _restore_env(self):
        if self._old is None:
            os.environ.pop("CLAUDE_ROTATOR_SESSIONS_DIR", None)
        else:
            os.environ["CLAUDE_ROTATOR_SESSIONS_DIR"] = self._old

    def _quit(self):
        self.events.append("quit")
        if self.quit_ok:
            self.running = False
        return self.quit_ok

    def _launch(self):
        self.events.append("launch")
        self.running = True

    def sign_in(self, uuid, org, tag, extra_cfg=None):
        """Make the fake Claude.app folder look like `tag` is signed in."""
        cfg = {}
        if (self.app / "config.json").exists():
            cfg = json.loads((self.app / "config.json").read_text())
        cfg.update({"lastKnownAccountUuid": uuid, "lastActiveOrgUuid": org,
                    "oauth:tokenCache": f"tc-{tag}", "oauth:tokenCacheV2": f"tc2-{tag}", "userThemeMode": "dark"})
        cfg.update(extra_cfg or {})
        (self.app / "config.json").write_text(json.dumps(cfg))
        (self.app / "Cookies").write_text(f"cookies-{tag}")
        (self.app / "Cookies-journal").write_text(f"journal-{tag}")
        for d in ("Local Storage", "Session Storage", "IndexedDB", "WebStorage"):
            (self.app / d).mkdir(exist_ok=True)
            (self.app / d / "data").write_text(f"{d}-{tag}")

    def sign_out_keep_ids(self):
        cfg = json.loads((self.app / "config.json").read_text())
        cfg["oauth:tokenCache"] = cfg["oauth:tokenCacheV2"] = ""
        (self.app / "config.json").write_text(json.dumps(cfg))

    def app_state(self):
        cfg = json.loads((self.app / "config.json").read_text()) if (self.app / "config.json").exists() else {}
        out = {"cfg": cfg}
        for f in ("Cookies", "Cookies-journal"):
            out[f] = (self.app / f).read_text() if (self.app / f).exists() else None
        for d in ("Local Storage", "IndexedDB", "Partitions"):
            p = self.app / d / "data"
            out[d] = p.read_text() if p.exists() else None
        return out

    def two_saved(self):
        self.sign_in(UA, OA, "A")
        self.rot.add("alpha")
        self.sign_in(UB, OB, "B")
        self.rot.add("beta")
        self.events.clear()
