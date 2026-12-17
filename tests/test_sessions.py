import io
import json
import os
import stat
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from claude_rotator import cli, sessions
from claude_rotator.errors import RotatorError
from tests.fixtures import OA, OB, UA, UB, AppCase

NOW = 1_800_000_000.0
OLD = __import__("time").time() - 3600      # "an hour ago" on the real clock, for hooks that use real time


def write(path: Path, sid: str, activity: int, mtime: float = None, **extra):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"sessionId": sid, "lastActivityAt": activity, "title": "t", **extra}))
    t = mtime if mtime is not None else NOW - 1000
    os.utime(path, (t, t))
    return path


class SessionCase(AppCase):
    def setUp(self):
        super().setUp()
        self.root = self.dir / "sessions"
        cfg = self.rot.cfg()
        cfg["accounts"] = {"alpha": {"uuid": UA, "org": OA}, "beta": {"uuid": UB, "org": OB}}
        self.rot.save_cfg(cfg)
        self.da, self.db = self.root / UA / OA, self.root / UB / OB

    def plan(self):
        return sessions.plan(sessions.account_dirs(self.rot, self.root), NOW)

    def share(self, **kw):
        return sessions.share(self.rot, self.root, now=NOW, **kw)

    def rec(self, d, sid, activity, mtime=None, **extra):
        return write(d / f"local_{sid}-aaaaaaa.json", sid, activity, mtime, **extra)


class DiscoveryTests(SessionCase):
    def test_account_dirs_use_account_and_org_ids(self):
        self.assertEqual(sessions.account_dirs(self.rot, self.root), {"alpha": self.da, "beta": self.db})

    def test_account_without_a_usable_id_is_skipped(self):
        cfg = self.rot.cfg()
        for bad in (None, "../../etc", "org-bbbbbbbb\n"):
            cfg["accounts"]["beta"]["org"] = bad
            self.rot.save_cfg(cfg)
            self.assertEqual(list(sessions.account_dirs(self.rot, self.root)), ["alpha"], bad)

    def test_scan_ignores_junk_and_symlinks_and_tombstone_names_are_understood(self):
        self.rec(self.da, "one", 1)
        (self.da / "scheduled-tasks.json").write_text("{}")
        (self.da / "local_link-aaaaaaa.json").symlink_to(self.da / "local_one-aaaaaaa.json")
        self.assertEqual(list(sessions.scan(self.da)), ["local_one-aaaaaaa"])
        self.db.mkdir(parents=True)
        for n in ("deleted_aaa-1111111.json", "deleted_local_bbb-2222222", "deleted_ccc-3333333"):
            (self.db / n).write_text("1")
        self.assertEqual(sessions.tombstones(self.db), {"local_aaa-1111111", "local_bbb-2222222", "local_ccc-3333333"})


class PlanTests(SessionCase):
    def test_missing_session_is_created_in_the_other_account(self):
        self.rec(self.da, "s1", 100)
        acts = self.plan()
        self.assertEqual([(a.kind, a.account) for a in acts], [("create", "beta")])
        self.assertEqual(acts[0].dst, self.db / "local_s1-aaaaaaa.json")

    def test_identical_copies_need_nothing(self):
        for d in (self.da, self.db):
            self.rec(d, "s1", 100)
        self.assertEqual(self.plan(), [])

    def test_the_records_own_timestamp_beats_a_bumped_file_time_and_never_the_reverse(self):
        a = self.rec(self.da, "s1", 9_000_000, NOW - 5000, title="latest work, longer")
        self.rec(self.db, "s1", 1_000_000, NOW - 60, title="stale copy re-saved by the app")
        self.share()
        self.assertEqual(json.loads((self.db / "local_s1-aaaaaaa.json").read_text())["title"], "latest work, longer")
        self.assertEqual(json.loads(a.read_text())["title"], "latest work, longer")

    def test_touch_only_difference_causes_no_copy_and_no_backup(self):
        for i in range(4):
            self.rec(self.da, "s1", 100, NOW - 5000 + i * 100)
            self.rec(self.db, "s1", 100, NOW - 4000 - i * 100)
            self.share()
        self.assertFalse((self.rot.home / "session-backups").exists())

    def test_tombstone_anywhere_stops_the_session_everywhere(self):
        self.rec(self.da, "s1", 100)
        self.db.mkdir(parents=True)
        (self.db / "deleted_s1-aaaaaaa").write_text("1")
        self.assertEqual(self.plan(), [])
        self.assertTrue((self.da / "local_s1-aaaaaaa.json").exists())

    def test_recent_corrupt_and_stray_files_are_left_alone(self):
        self.rec(self.da, "recent", 100, NOW - 0.5)
        p = self.da / "local_bad-aaaaaaa.json"
        p.write_text("{broken")
        os.utime(p, (NOW - 1000, NOW - 1000))
        write(self.root / UA / "other-org-123" / "local_x-aaaaaaa.json", "x", 5)
        self.assertEqual(self.plan(), [])

    def test_future_dated_values_do_not_win_forever(self):
        self.rec(self.da, "s1", int((NOW + 30 * 86400) * 1000), NOW - 5000, title="old but future-stamped")
        self.rec(self.db, "s1", int((NOW - 60) * 1000), NOW - 100, title="genuinely newer edit, longer")
        self.share()
        self.assertNotIn("future", json.loads((self.db / "local_s1-aaaaaaa.json").read_text())["title"])

    def test_a_record_with_a_future_file_time_can_still_be_shared(self):
        self.rec(self.da, "s1", 100, NOW + 86400)
        self.assertEqual(self.share()["created"], 1)


class BadRecordTests(SessionCase):
    def test_a_record_with_an_infinite_timestamp_does_not_stop_the_others_being_shared(self):
        bad = self.da / "local_bad-aaaaaaa.json"
        bad.parent.mkdir(parents=True)
        bad.write_text('{"sessionId": "bad", "lastActivityAt": 1e999}')
        os.utime(bad, (NOW - 1000, NOW - 1000))
        self.rec(self.da, "good", 100)
        res = self.share()
        self.assertEqual(res["created"], 1)
        self.assertTrue((self.db / "local_good-aaaaaaa.json").exists())
        self.assertFalse((self.db / "local_bad-aaaaaaa.json").exists())          # unreadable timestamps are never a source


class ApplyTests(SessionCase):
    def test_copy_keeps_content_time_and_is_private(self):
        src = self.rec(self.da, "s1", 100, title="keep me")
        self.assertEqual(self.share()["created"], 1)
        dst = self.db / "local_s1-aaaaaaa.json"
        self.assertEqual(dst.read_text(), src.read_text())
        self.assertEqual(dst.stat().st_mtime, src.stat().st_mtime)
        self.assertEqual(stat.S_IMODE(dst.stat().st_mode), 0o600)
        for d in (self.db.parent, self.db):
            self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700)
        self.assertTrue(src.exists())

    def test_idempotent_and_no_temp_files(self):
        self.rec(self.da, "s1", 100)
        self.share()
        again = self.share()
        self.assertEqual((again["created"], again["updated"]), (0, 0))
        self.assertEqual([p.name for p in self.db.iterdir() if p.name.startswith(".")], [])

    def test_both_directions(self):
        self.rec(self.da, "s1", 100)
        self.rec(self.db, "s2", 100)
        self.share()
        self.assertTrue((self.db / "local_s1-aaaaaaa.json").exists() and (self.da / "local_s2-aaaaaaa.json").exists())

    def test_update_backs_up_the_replaced_record_privately_and_caps_the_backups(self):
        self.rec(self.da, "s1", 100, NOW - 500, title="old")
        self.rec(self.db, "s1", 900, NOW - 400, title="newer, longer")
        self.assertEqual(self.share()["updated"], 1)
        folder = self.rot.home / "session-backups" / "alpha"
        self.assertEqual(json.loads(next(folder.glob("*.json")).read_text())["title"], "old")
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        for i in range(1, 12):
            self.rec(self.db, "s1", 900 + i, NOW - 300 + i, title=f"edit {i} " * 4)
            sessions.share(self.rot, self.root, now=NOW + i * 10)
        self.assertLessEqual(len(list(folder.glob("*.json"))), sessions.BACKUPS_KEPT)

    def test_races_between_planning_and_applying_are_respected(self):
        self.rec(self.da, "s1", 900, NOW - 5000, title="newer, longer")
        dst = self.rec(self.db, "s1", 100, NOW - 4000, title="old")
        acts = self.plan()
        os.utime(dst, (NOW - 0.2, NOW - 0.2))                           # the app starts writing it
        self.assertEqual(sessions.apply(self.rot.home, acts, NOW)["updated"], 0)
        self.rec(self.da, "s2", 100, NOW - 5000)
        acts = self.plan()
        self.db.joinpath("deleted_s2-aaaaaaa").write_text("1")           # deleted after the plan
        self.assertEqual(sessions.apply(self.rot.home, acts, NOW)["created"], 0)
        self.rec(self.da, "s3", 100, NOW - 5000)
        acts = self.plan()
        (self.db / "local_s3-aaaaaaa.json").symlink_to(self.dir / "nowhere")   # dangling link appeared
        self.assertEqual(sessions.apply(self.rot.home, acts, NOW)["created"], 0)
        self.assertTrue((self.db / "local_s3-aaaaaaa.json").is_symlink())

    def test_a_source_that_changes_while_being_read_is_not_copied(self):
        src = self.rec(self.da, "s1", 100)
        real = type(src).read_bytes

        def truncating(p):
            data = real(p)
            if p == src:
                src.write_text("{trunc")
            return data

        with mock.patch.object(type(src), "read_bytes", truncating):
            self.assertEqual(self.share()["created"], 0)
        self.assertFalse((self.db / "local_s1-aaaaaaa.json").exists())

    def test_io_error_is_reported_and_other_records_still_copied(self):
        self.rec(self.da, "s1", 100)
        self.rec(self.da, "s2", 100)
        real, calls = sessions._write_atomic, {"n": 0}

        def flaky(dst, data, st):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError(28, "No space left on device")
            real(dst, data, st)

        with mock.patch.object(sessions, "_write_atomic", flaky):
            res = self.share()
        self.assertEqual((res["created"], len(res["errors"])), (1, 1))

    def test_stale_temp_files_are_swept_fresh_ones_kept_and_temp_is_private_from_the_start(self):
        self.rec(self.da, "s1", 100)
        self.db.mkdir(parents=True)
        stale, fresh = self.db / ".rotator-1-a.json.tmp", self.db / ".rotator-2-b.json.tmp"
        for f, age in ((stale, 7200), (fresh, 30)):
            f.write_text("x")
            os.utime(f, (NOW - age, NOW - age))
        modes = []
        real_open = os.open
        with mock.patch("os.open", lambda p, fl, m=0o777, **kw: (modes.append(m) if str(p).endswith(".tmp") else None,
                                                                 real_open(p, fl, m, **kw))[1]):
            self.share()
        self.assertFalse(stale.exists())
        self.assertTrue(fresh.exists())
        self.assertIn(0o600, modes)

    def test_a_single_saved_account_shares_nothing_and_creates_nothing(self):
        self.rec(self.da, "s1", 100)
        self.rot.remove("beta")
        self.assertEqual(self.share()["created"], 0)
        self.assertFalse(self.db.exists())


class HookTests(SessionCase):
    def seed(self, sid="s1"):
        return self.rec(self.da, sid, 100, OLD)

    def make_saved(self):
        """Two real saved accounts (with snapshots) whose session folders are the ones above."""
        self.rot.save_cfg({"share_sessions": True, "order": [], "accounts": {}})
        self.sign_in(UA, OA, "A")
        self.rot.add("alpha")
        self.sign_in(UB, OB, "B")
        self.rot.add("beta")

    def test_switch_and_add_share_sessions(self):
        self.make_saved()
        self.seed()
        self.rot.switch("alpha")
        self.assertTrue((self.db / "local_s1-aaaaaaa.json").exists())
        self.rec(self.db, "s2", 100, OLD)
        self.rot.switch("beta")
        self.assertTrue((self.da / "local_s2-aaaaaaa.json").exists())

    def test_sharing_failure_never_breaks_a_switch(self):
        self.make_saved()
        with mock.patch.object(sessions, "share", side_effect=RuntimeError("boom")):
            self.assertEqual(self.rot.switch("alpha"), "switched")

    def test_corrupt_config_inside_the_sync_is_swallowed(self):
        (self.rot.home / "config.json").write_text("{bad")
        self.assertIsNone(self.rot.sync_sessions())


class GuardTests(SessionCase):
    def test_tests_never_point_at_the_real_app_folder(self):
        self.assertNotIn("Application Support", os.environ["CLAUDE_ROTATOR_SESSIONS_DIR"])


if __name__ == "__main__":
    unittest.main()
