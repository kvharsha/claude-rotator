import io
import json
import os
import stat
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from claude_rotator import appdata, appswitch, cli, config as cfgmod, ui
from claude_rotator.appswitch import AppRotator, snapshot
from claude_rotator.errors import RotatorError
from tests.fixtures import OA, OB, OC, UA, UB, UC, AppCase


class IdentityTests(AppCase):
    def test_reads_account_org_and_login(self):
        self.sign_in(UA, OA, "A")
        self.assertEqual(appdata.identity(self.app), (UA, OA))
        self.assertTrue(appdata.has_login(self.app))

    def test_missing_corrupt_or_odd_config(self):
        self.assertEqual(appdata.identity(self.app), (None, None))
        (self.app / "config.json").write_text("{half")
        self.assertEqual(appdata.identity(self.app), (None, None))
        with self.assertRaises(RotatorError):
            appdata.read_config(self.app)
        (self.app / "config.json").write_text("[1]")
        self.assertEqual(appdata.identity(self.app), (None, None))
        (self.app / "config.json").unlink()
        self.sign_in(UA, OA, "A")
        self.sign_out_keep_ids()
        self.assertFalse(appdata.has_login(self.app))

    def test_bad_ids_are_rejected(self):
        for bad in ("../../etc", "x\n", "", 5, None, "a b c d e f g"):
            self.sign_in(UA, OA, "A", {"lastKnownAccountUuid": bad})
            self.assertIsNone(appdata.identity(self.app)[0], bad)

    def test_app_is_found_wherever_installed_and_helpers_are_listed(self):
        ps = ("  1 /Users/x/Applications/Claude.app/Contents/MacOS/Claude\n"
              "  2 /Applications/Claude.app/Contents/Frameworks/Claude Helper.app/Contents/MacOS/Claude Helper --type=gpu\n"
              "  3 /Volumes/Apps/Claude.app/Contents/MacOS/Claude --x\n  4 /usr/bin/other\n"
              "  5 /Applications/Claude.app/Contents/MacOS/ClaudeOther\n")
        with mock.patch("subprocess.run", return_value=SimpleNamespace(stdout=ps)) as run:
            self.assertEqual(appdata.claude_processes(), ([1, 3], [2]))
        self.assertEqual(run.call_count, 1)                           # one ps call answers both questions


class AddTests(AppCase):
    def test_add_saves_snapshot_and_relaunches(self):
        self.sign_in(UA, OA, "A")
        meta = self.rot.add("alpha")
        self.assertEqual((meta["uuid"], meta["org"]), (UA, OA))
        self.assertEqual(self.events, ["quit", "launch"])
        p = self.rot.profile("alpha")
        self.assertEqual((p / "auth" / "Cookies").read_text(), "cookies-A")
        keys = json.loads((p / "config-keys.json").read_text())
        self.assertEqual(keys["oauth:tokenCacheV2"], "tc2-A")
        self.assertNotIn("userThemeMode", keys)                       # only the login keys
        self.assertEqual(list(self.rot.cfg()["accounts"]), ["alpha"])

    def test_snapshot_files_are_private(self):
        self.sign_in(UA, OA, "A")
        self.rot.add("alpha")
        p = self.rot.profile("alpha")
        for f in [p, *p.rglob("*")]:
            self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o700 if f.is_dir() else 0o600, f)

    def test_not_relaunched_if_claude_was_not_running(self):
        self.running = False
        self.sign_in(UA, OA, "A")
        self.rot.add("alpha")
        self.assertNotIn("launch", self.events)

    def test_refusals(self):
        with self.assertRaisesRegex(RotatorError, "not fully signed in"):
            self.rot.add("alpha")
        self.sign_in(UA, OA, "A")
        for bad in ("", "Bad Name", "-x", "a\n", "x" * 40, "../x"):
            with self.assertRaises(RotatorError, msg=bad):
                self.rot.add(bad)
        self.rot.add("alpha")
        with self.assertRaisesRegex(RotatorError, "already saved as 'alpha'"):
            self.rot.add("again")
        self.sign_in(UB, OB, "B")
        with self.assertRaisesRegex(RotatorError, "different account"):
            self.rot.add("alpha")

    def test_adding_again_under_the_same_name_refreshes_the_saved_login(self):
        self.sign_in(UA, OA, "A")
        first = self.rot.add("alpha")
        (self.app / "Cookies").write_text("cookies-A-after-a-fresh-sign-in")
        again = self.rot.add("alpha")
        self.assertEqual(again, first)
        self.assertEqual((self.rot.profile("alpha") / "auth" / "Cookies").read_text(), "cookies-A-after-a-fresh-sign-in")
        self.assertEqual(list(self.rot.cfg()["accounts"]), ["alpha"])

    def test_quit_failure_saves_nothing_and_never_relaunches_or_kills(self):
        self.sign_in(UA, OA, "A")
        self.quit_ok = False
        with self.assertRaisesRegex(RotatorError, "did not quit"):
            self.rot.add("alpha")
        self.assertEqual(self.events, ["quit"])
        self.assertEqual(self.rot.cfg()["accounts"], {})

    def test_signed_out_state_is_never_stored(self):
        self.sign_in(UA, OA, "A")
        self.sign_out_keep_ids()
        with self.assertRaises(RotatorError):
            snapshot(self.app, self.dir / "snap")
        self.assertFalse((self.dir / "snap").exists())

    def test_remove_moves_snapshot_aside_instead_of_deleting(self):
        self.two_saved()
        self.rot.remove("alpha")
        self.assertFalse((self.rot.profiles / "alpha").exists())
        self.assertEqual(len(list((self.rot.home / "app-profiles-removed").glob("alpha.*"))), 1)
        self.assertEqual(list(self.rot.cfg()["accounts"]), ["beta"])
        with self.assertRaisesRegex(RotatorError, "unknown account"):
            self.rot.remove("alpha")


class SwitchTests(AppCase):
    def test_round_trip_restores_each_accounts_files_and_keeps_other_settings(self):
        self.two_saved()
        cfg = json.loads((self.app / "config.json").read_text())
        cfg["somethingElse"] = {"keep": True}
        (self.app / "config.json").write_text(json.dumps(cfg))
        self.assertEqual(self.rot.identify(), "beta")
        self.assertEqual(self.rot.switch("alpha"), "switched")
        st = self.app_state()
        self.assertEqual((st["cfg"]["lastKnownAccountUuid"], st["cfg"]["oauth:tokenCacheV2"]), (UA, "tc2-A"))
        self.assertEqual((st["Cookies"], st["Local Storage"], st["IndexedDB"]), ("cookies-A", "Local Storage-A", "IndexedDB-A"))
        self.assertEqual((st["cfg"]["userThemeMode"], st["cfg"]["somethingElse"]), ("dark", {"keep": True}))
        self.assertEqual(self.events, ["quit", "launch"])
        self.rot.switch("beta")
        self.assertEqual(self.app_state()["Cookies"], "cookies-B")
        self.assertEqual([p.name for p in self.app.iterdir() if p.name.startswith(".rotator")], [])

    def test_app_is_opened_on_the_chosen_account_even_if_it_was_closed(self):
        self.two_saved()
        self.running = False
        self.rot.switch("alpha")
        self.assertEqual(self.events[-1], "launch")

    def test_refreshed_login_of_the_outgoing_account_is_saved_before_leaving(self):
        self.two_saved()
        (self.app / "Cookies").write_text("cookies-B-REFRESHED")
        self.rot.switch("alpha")
        self.rot.switch("beta")
        self.assertEqual(self.app_state()["Cookies"], "cookies-B-REFRESHED")

    def test_outgoing_login_is_stored_before_the_app_folder_is_touched(self):
        self.two_saved()
        seen = []
        real = appswitch.restore

        def spy(app, profile, expect_uuid=None):
            seen.append(((self.rot.profile("beta") / "auth" / "Cookies").read_text(),
                         len(appswitch.valid_backups(self.rot.home / "app-backups"))))
            return real(app, profile, expect_uuid)

        (self.app / "Cookies").write_text("cookies-B-newest")
        with mock.patch.object(appswitch, "restore", spy):
            self.rot.switch("alpha")
        self.assertEqual(seen[0], ("cookies-B-newest", 1))

    def test_item_missing_from_the_snapshot_is_removed_from_the_app(self):
        self.two_saved()
        (self.app / "Partitions").mkdir()
        (self.app / "Partitions" / "data").write_text("b-only")
        snapshot(self.app, self.rot.profile("beta"))
        self.rot.switch("alpha")
        self.assertIsNone(self.app_state()["Partitions"])
        self.rot.switch("beta")
        self.assertEqual(self.app_state()["Partitions"], "b-only")

    def test_network_folder_is_swapped_with_the_login_when_it_exists(self):
        self.sign_in(UA, OA, "A")
        (self.app / "Network").mkdir()
        (self.app / "Network" / "Cookies").write_text("net-A")
        self.rot.add("alpha")
        self.sign_in(UB, OB, "B")
        (self.app / "Network" / "Cookies").write_text("net-B")
        self.rot.add("beta")
        self.rot.switch("alpha")
        self.assertEqual((self.app / "Network" / "Cookies").read_text(), "net-A")

    def test_unsaved_login_is_protected(self):
        self.two_saved()
        self.sign_in(UC, OC, "C")
        for call in (lambda: self.rot.switch("alpha"), self.rot.new_login):
            with self.assertRaisesRegex(RotatorError, "not saved"):
                call()
        self.assertEqual(self.app_state()["Cookies"], "cookies-C")
        self.assertEqual(self.events, [])

    def test_already_on_account_does_nothing(self):
        self.two_saved()
        self.assertEqual(self.rot.switch("beta"), "already")
        self.assertEqual(self.events, [])

    def test_unknown_account_damaged_and_mismatched_snapshots(self):
        self.two_saved()
        with self.assertRaisesRegex(RotatorError, "unknown account"):
            self.rot.switch("nope")
        keys = self.rot.profile("alpha") / "meta.json"
        good = keys.read_text()
        keys.write_text("garbage")
        with self.assertRaisesRegex(RotatorError, "missing or damaged"):
            self.rot.switch("alpha")
        meta = json.loads(good)
        meta["uuid"] = UB
        keys.write_text(json.dumps(meta))
        with self.assertRaisesRegex(RotatorError, "does not match"):
            self.rot.switch("alpha")
        self.assertEqual(self.app_state()["Cookies"], "cookies-B")

    def test_quit_failure_changes_nothing(self):
        self.two_saved()
        self.quit_ok = False
        before = self.app_state()
        with self.assertRaisesRegex(RotatorError, "did not quit"):
            self.rot.switch("alpha")
        self.assertEqual(self.app_state(), before)
        self.assertNotIn("launch", self.events)

    def test_failed_verification_rolls_back_and_still_relaunches(self):
        self.two_saved()
        keys = self.rot.profile("alpha") / "config-keys.json"
        k = json.loads(keys.read_text())
        k["lastKnownAccountUuid"] = UB            # the snapshot lies about who it is
        keys.write_text(json.dumps(k))
        before = self.app_state()
        with self.assertRaisesRegex(RotatorError, "rolled back"):
            self.rot.switch("alpha")
        self.assertEqual(self.app_state(), before)
        self.assertEqual(self.events[-1], "launch")

    def test_failed_rollback_is_reported_honestly(self):
        self.two_saved()
        keys = self.rot.profile("alpha") / "config-keys.json"
        k = json.loads(keys.read_text())
        k["lastKnownAccountUuid"] = UB
        keys.write_text(json.dumps(k))
        real, calls = appswitch.restore, {"n": 0}

        def second_fails(app, profile, expect_uuid=None):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("disk exploded")
            return real(app, profile, expect_uuid)

        with mock.patch.object(appswitch, "restore", second_fails):
            with self.assertRaisesRegex(RotatorError, "rollback also failed.*recover"):
                self.rot.switch("alpha")

    def test_copy_failure_midway_leaves_the_app_exactly_as_it_was(self):
        self.two_saved()
        before = self.app_state()
        real, calls = appswitch._copy_item, {"n": 0}

        def flaky(src, dst):
            calls["n"] += 1
            if "app-profiles" in str(src) and calls["n"] >= 3:
                raise OSError(28, "No space left on device")
            real(src, dst)

        with mock.patch.object(appswitch, "_copy_item", flaky):
            with self.assertRaisesRegex(RotatorError, "rolled back"):
                self.rot.switch("alpha")
        self.assertEqual(self.app_state(), before)
        self.assertEqual([p.name for p in self.app.iterdir() if p.name.startswith(".rotator")], [])

    def test_switching_from_a_signed_out_state_restores_the_login_and_keeps_profiles(self):
        self.two_saved()
        before = (self.rot.profile("beta") / "auth" / "Cookies").read_text()
        self.sign_out_keep_ids()                          # ids still say beta, tokens are gone
        self.assertEqual(self.rot.check_switch("beta"), "ok")
        self.rot.switch("beta")
        self.assertEqual(self.app_state()["Cookies"], "cookies-B")
        self.assertTrue(appdata.has_login(self.app))
        self.assertEqual((self.rot.profile("beta") / "auth" / "Cookies").read_text(), before)

    def test_a_symlinked_config_json_stays_a_symlink(self):
        self.two_saved()
        real = self.dir / "real-config.json"
        real.write_text((self.app / "config.json").read_text())
        (self.app / "config.json").unlink()
        (self.app / "config.json").symlink_to(real)
        self.rot.switch("alpha")
        self.assertTrue((self.app / "config.json").is_symlink())
        self.assertEqual(json.loads(real.read_text())["lastKnownAccountUuid"], UA)

    def test_everything_created_is_private(self):
        self.two_saved()
        self.rot.switch("alpha")
        for p in (self.rot.home, self.rot.profiles, self.rot.home / "app-backups"):
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o700, p)


class NewLoginTests(AppCase):
    def test_clears_the_login_without_touching_saved_accounts_and_saves_the_outgoing_one(self):
        self.two_saved()
        (self.app / "Cookies").write_text("cookies-B-latest")
        profile_alpha = (self.rot.profile("alpha") / "auth" / "Cookies").read_text()
        self.assertEqual(self.rot.new_login(), "switched")
        self.assertEqual(appdata.identity(self.app), (None, None))
        self.assertFalse(appdata.has_login(self.app))
        self.assertIsNone(self.app_state()["Cookies"])
        self.assertEqual((self.rot.profile("beta") / "auth" / "Cookies").read_text(), "cookies-B-latest")
        self.assertEqual((self.rot.profile("alpha") / "auth" / "Cookies").read_text(), profile_alpha)
        self.assertEqual(self.events[-1], "launch")

    def test_after_signing_in_to_a_new_account_it_can_be_saved_and_switched_to(self):
        self.two_saved()
        self.rot.new_login()
        self.sign_in(UC, OC, "C")
        self.rot.add("gamma")
        self.rot.switch("alpha")
        self.assertEqual(self.app_state()["Cookies"], "cookies-A")
        self.rot.switch("gamma")
        self.assertEqual(self.app_state()["Cookies"], "cookies-C")

    def test_works_when_nobody_is_signed_in_and_stays_clean_on_repeat(self):
        self.rot.new_login()
        self.rot.new_login()
        self.assertEqual(appdata.identity(self.app), (None, None))

    def test_clearing_is_undone_if_it_fails(self):
        self.two_saved()
        before = self.app_state()
        with mock.patch.object(appdata, "has_login", side_effect=[True, True, True, True, True]):
            pass
        real = cfgmod.atomic_write_json

        def boom(path, data, mode=0o600):
            if os.path.basename(str(path)) == "config.json":
                raise OSError("disk full")
            return real(path, data, mode)

        with mock.patch.object(appswitch.cfgmod, "atomic_write_json", boom):
            with self.assertRaisesRegex(RotatorError, "rolled back"):
                self.rot.new_login()
        self.assertEqual(self.app_state(), before)


class CrashSafetyTests(AppCase):
    def crash_after_swap(self, name="alpha"):
        """A process that dies after the files were swapped but before config.json was written."""
        real = cfgmod.atomic_write_json

        def dying(path, data, mode=0o600):
            if os.path.basename(str(path)) == "config.json":
                raise SystemExit("killed")
            return real(path, data, mode)

        with mock.patch.object(appswitch.cfgmod, "atomic_write_json", dying), \
                mock.patch.object(appswitch, "heal", lambda app: False):      # a SIGKILL cannot roll back
            with self.assertRaises(SystemExit):
                self.rot.switch(name)

    def test_after_a_kill_every_command_refuses_and_nothing_is_overwritten(self):
        self.two_saved()
        before = (self.rot.profile("beta") / "auth" / "Cookies").read_text()
        self.crash_after_swap()
        self.assertTrue(appswitch.pending(self.app))
        self.assertEqual(self.app_state()["Cookies"], "cookies-A")                  # mixed: config still beta's
        for call in (lambda: self.rot.check_switch("alpha"), lambda: self.rot.check_add("gamma"),
                     self.rot.check_new, lambda: snapshot(self.app, self.dir / "x")):
            with self.assertRaisesRegex(RotatorError, "interrupted"):
                call()
        self.assertEqual((self.rot.profile("beta") / "auth" / "Cookies").read_text(), before)

    def test_heal_puts_every_original_file_back_exactly(self):
        self.two_saved()
        original = self.app_state()
        self.crash_after_swap()
        self.assertTrue(appswitch.heal(self.app))
        self.assertEqual(self.app_state(), original)
        self.assertEqual([p.name for p in self.app.iterdir() if p.name.startswith(".rotator")], [])
        self.assertFalse(appswitch.heal(self.app))

    def test_recover_rolls_back_then_the_switch_works(self):
        self.two_saved()
        original = self.app_state()
        self.crash_after_swap()
        self.running = False
        self.assertIn("rolled back", self.rot.recover())
        self.assertEqual(self.app_state(), original)
        self.assertEqual(self.rot.switch("alpha"), "switched")
        self.assertEqual(self.app_state()["Cookies"], "cookies-A")

    def test_a_stop_request_rolls_the_swap_back(self):
        self.two_saved()
        original = self.app_state()
        real = cfgmod.atomic_write_json

        def interrupted(path, data, mode=0o600):
            if os.path.basename(str(path)) == "config.json":
                raise KeyboardInterrupt()
            return real(path, data, mode)

        with mock.patch.object(appswitch.cfgmod, "atomic_write_json", interrupted):
            with self.assertRaises(KeyboardInterrupt):
                self.rot.switch("alpha")
        self.assertEqual(self.app_state(), original)
        self.assertFalse(appswitch.pending(self.app))

    def test_leftover_staging_folders_are_set_aside_never_deleted(self):
        self.two_saved()
        (self.app / ".rotator-old").mkdir()
        (self.app / ".rotator-old" / "precious").write_text("original cookies of someone")
        self.rot.switch("alpha")
        kept = [p for p in self.app.iterdir() if "leftover" in p.name]
        self.assertEqual((kept[0] / "precious").read_text(), "original cookies of someone")

    def test_interrupted_snapshot_swap_is_repaired_from_the_previous_generation(self):
        self.two_saved()
        p = self.rot.profile("beta")
        os.rename(p, p.with_name("beta.prev"))             # killed between the two renames
        p.with_name("beta.new").mkdir()
        self.assertEqual(self.rot.profile("beta"), p)
        self.assertTrue(self.rot.usable("beta"))
        self.assertEqual(self.rot.switch("beta"), "already")


class BackupTests(AppCase):
    def test_junk_and_partial_entries_are_ignored_and_the_newest_valid_one_is_never_pruned(self):
        self.two_saved()
        base = self.rot.home / "app-backups"
        good = appswitch.make_backup(self.app, base)
        for junk in ("99991231-235959.new", "99991231-235959.prev", "notes", "20200101-000000"):
            (base / junk).mkdir()
        self.assertEqual(appswitch.valid_backups(base), [good])
        for _ in range(7):
            appswitch.make_backup(self.app, base)
        self.assertTrue(1 <= len(appswitch.valid_backups(base)) <= appswitch.KEEP_BACKUPS)
        self.running = False
        self.assertIn("restored", self.rot.restore_backup())

    def test_two_backups_in_the_same_second_both_survive(self):
        self.two_saved()
        base = self.rot.home / "app-backups"
        with mock.patch("time.strftime", return_value="20260101-000000"):
            a, b = appswitch.make_backup(self.app, base), appswitch.make_backup(self.app, base)
        self.assertNotEqual(a, b)
        self.assertEqual(len(appswitch.valid_backups(base)), 2)

    def test_recover_keeps_the_current_login_before_replacing_it(self):
        self.two_saved()
        self.rot.switch("alpha")
        self.sign_in(UB, OB, "B-now-different")
        self.rot.restore_backup()
        kept = list((self.rot.home / "app-unsaved-logins").iterdir())
        self.assertEqual((kept[0] / "auth" / "Cookies").read_text(), "cookies-B-now-different")

    def test_restore_without_any_backup(self):
        with self.assertRaisesRegex(RotatorError, "no safety backup"):
            self.rot.restore_backup()

    def test_snapshot_keeps_one_previous_generation(self):
        self.sign_in(UA, OA, "A")
        dest = self.dir / "s"
        snapshot(self.app, dest)
        (self.app / "Cookies").write_text("newer")
        snapshot(self.app, dest)
        self.assertEqual((dest / "auth" / "Cookies").read_text(), "newer")
        self.assertEqual((self.dir / "s.prev" / "auth" / "Cookies").read_text(), "cookies-A")


class CliTests(AppCase):
    def setUp(self):
        super().setUp()
        self.notes = []
        self._n = ui.notify
        ui.notify = lambda t, m, **k: self.notes.append((t, m))
        self.addCleanup(setattr, ui, "notify", self._n)
        import signal
        for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):     # the helper changes these: put them back
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))

    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(list(argv), rot=self.rot)
        return rc, out.getvalue(), err.getvalue()

    def test_the_exact_argv_handed_to_the_detached_helper_runs_through_main(self):
        self.two_saved()
        for op, name, check in (("use", "alpha", lambda: self.rot.identify() == "alpha"),
                                ("new", "", lambda: appdata.identity(self.app) == (None, None)),
                                ("restore", "", lambda: appdata.has_login(self.app))):
            self.running = True
            spawned = []
            with redirect_stdout(io.StringIO()):
                cli.run_op(self.rot, op, name, True, spawn=lambda argv, log: spawned.append(argv))
            self.assertEqual(len(spawned), 1)
            rc = cli.main(spawned[0][2:], rot=self.rot)                      # what the helper process does
            self.assertEqual(rc, 0, op)
            self.assertTrue(check(), op)

    def test_add_is_handed_off_and_executes(self):
        self.sign_in(UA, OA, "A")
        spawned = []
        with redirect_stdout(io.StringIO()):
            cli.run_op(self.rot, "add", "alpha", True, spawn=lambda argv, log: spawned.append(argv))
        self.assertEqual(spawned[0][-3:], ["_run", "add", "alpha"])
        self.assertEqual(self.rot.cfg()["accounts"], {})                   # nothing done by this process
        self.assertEqual(cli.main(spawned[0][2:], rot=self.rot), 0)
        self.assertEqual(list(self.rot.cfg()["accounts"]), ["alpha"])

    def test_when_claude_is_not_running_it_runs_inline(self):
        self.running = False
        self.sign_in(UA, OA, "A")
        with redirect_stdout(io.StringIO()):
            cli.run_op(self.rot, "add", "alpha", True, spawn=lambda *a: self.fail("should not spawn"))
        self.assertIn("alpha", self.rot.cfg()["accounts"])

    def test_declined_confirmation_and_no_terminal(self):
        self.two_saved()
        self.running = True
        out = io.StringIO()
        with redirect_stdout(out):
            cli.run_op(self.rot, "use", "alpha", False, spawn=lambda *a: self.fail("spawned"), confirm=lambda y, w: False)
        self.assertIn("Cancelled", out.getvalue())
        with self.assertRaisesRegex(RotatorError, "--yes"):
            cli.confirm_restart(False, "x", tty=False)
        for ans, want in (("y", True), ("YES", True), ("n", False), ("", False)):
            self.assertEqual(cli.confirm_restart(False, "x", prompt=lambda p: ans, tty=True), want)

    def test_validation_errors_show_immediately_without_spawning(self):
        with self.assertRaisesRegex(RotatorError, "not fully signed in"):
            cli.run_op(self.rot, "add", "alpha", True, spawn=lambda *a: self.fail("spawned"))
        self.two_saved()
        with self.assertRaisesRegex(RotatorError, "unknown account"):
            cli.run_op(self.rot, "use", "nope", True, spawn=lambda *a: self.fail("spawned"))
        with redirect_stdout(io.StringIO()) as out:
            cli.run_op(self.rot, "use", "beta", True, spawn=lambda *a: self.fail("spawned"))
        self.assertIn("Already on", out.getvalue())

    def test_helper_notifies_success_and_failure(self):
        self.sign_in(UA, OA, "A")
        self.assertEqual(cli.cmd_helper(self.rot, "add", "alpha"), 0)
        self.assertEqual(self.notes[-1], ("Claude account", "Saved 'alpha'."))
        with redirect_stderr(io.StringIO()):
            self.assertEqual(cli.cmd_helper(self.rot, "use", "ghost"), 1)
        self.assertEqual(self.notes[-1][0], "Claude account switch failed")
        self.assertIn("unknown account", self.notes[-1][1])

    def test_unexpected_exceptions_reach_the_user_with_their_type(self):
        self.two_saved()
        self.rot.quit_fn = lambda: (_ for _ in ()).throw(subprocess.TimeoutExpired("osascript", 20))
        with redirect_stderr(io.StringIO()):
            self.assertEqual(cli.cmd_helper(self.rot, "use", "alpha"), 1)
        self.assertIn("TimeoutExpired", self.notes[-1][1])

    def test_helper_log_file_is_private(self):
        log = self.dir / "logs" / "x.log"
        with mock.patch("subprocess.Popen"):
            cli.spawn_detached(["true"], log)
        self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(log.parent.stat().st_mode), 0o700)

    def test_remove_waits_for_the_lock(self):
        self.two_saved()
        import claude_rotator.core as core
        orig = core.Base.lock
        core.Base.lock = lambda self, timeout=30.0: orig(self, timeout=0.3)
        self.addCleanup(setattr, core.Base, "lock", orig)
        with orig(self.rot):
            rc, _, err = self.run_main("remove", "alpha")
        self.assertEqual(rc, 1)
        self.assertIn("in progress", err)

    def test_list_and_status_output(self):
        self.two_saved()
        _, out, _ = self.run_main("list")
        self.assertIn("* beta", out)
        self.assertIn("  alpha", out)
        _, out, _ = self.run_main("status")
        self.assertIn("saved as 'beta'", out)
        self.assertIn("running", out)
        self.sign_in(UC, OC, "C")
        _, out, _ = self.run_main("list")
        self.assertIn("not saved", out)
        _, out, _ = self.run_main("status")
        self.assertIn("not saved yet", out)

    def test_list_flags_an_account_whose_saved_login_is_missing_and_status_warns_when_interrupted(self):
        self.two_saved()
        (self.rot.profile("alpha") / "meta.json").write_text("junk")
        self.assertIn("needs saving again", self.run_main("list")[1])
        (self.app / appswitch.JOURNAL).write_text("{}")
        self.assertIn("recover", self.run_main("status")[1])

    def test_empty_list_and_signed_out_status(self):
        self.assertIn("No accounts saved", self.run_main("list")[1])
        self.assertIn("not signed in", self.run_main("status")[1])

    def test_only_the_documented_commands_exist_and_bad_arguments_are_refused(self):
        for argv in (["bogus"], ["add", "x"], ["use", "x"], ["new"], ["sessions", "status"], ["remove"],
                     ["remove", "a", "b"], ["list", "x"], ["recover", "--bad"], ["_run", "evil", "x"],
                     ["_run", "use", "a", "b", "c"], ["_run"]):
            rc, out, err = self.run_main(*argv)
            self.assertEqual(rc, 2, argv)
            self.assertIn("usage", err)
        self.assertEqual(self.run_main("--help")[0], 0)
        self.assertEqual(self.events, [])


class PickerTests(AppCase):
    def setUp(self):
        super().setUp()
        self.spawned = []
        self.notes = []
        self._n = ui.notify
        ui.notify = lambda t, m, **k: self.notes.append(m)
        self.addCleanup(setattr, ui, "notify", self._n)

    def pick(self, label_part, **kw):
        def chooser(labels, default):
            self.labels, self.default = labels, default
            return next((i for i, l in enumerate(labels) if label_part in l), None)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return cli.cmd_pick(self.rot, chooser=chooser, spawn=lambda argv, log: self.spawned.append(argv), **kw)

    def test_menu_lists_saved_accounts_marks_the_current_one_and_offers_a_new_login(self):
        self.two_saved()
        self.running = True
        self.pick("zzz-nothing")
        self.assertEqual(self.default, 1)                                  # beta is current
        self.assertTrue(self.labels[1].startswith("●"))
        self.assertEqual(sum("Sign in to a new account" in l for l in self.labels), 1)
        self.assertFalse(any("Save the account" in l for l in self.labels))

    def test_choosing_an_account_hands_off_a_switch_without_asking_again(self):
        self.two_saved()
        self.running = True
        self.assertEqual(self.pick("alpha"), 0)
        self.assertEqual(self.spawned[0][-2:], ["use", "alpha"])

    def test_new_login_entry(self):
        self.two_saved()
        self.running = True
        self.pick("new account")
        self.assertEqual(self.spawned[0][-1], "new")

    def test_unsaved_account_gets_a_save_entry_and_a_name_prompt(self):
        self.two_saved()
        self.sign_in(UC, OC, "C")
        self.running = True
        self.pick("Save the account", namer=lambda: "  Gamma ")
        self.assertEqual(self.spawned[0][-2:], ["add", "gamma"])
        self.assertFalse(any(l.startswith("●") for l in self.labels))      # nothing saved is current

    def test_cancelling_the_name_prompt_or_the_window_does_nothing(self):
        self.two_saved()
        self.sign_in(UC, OC, "C")
        self.running = True
        self.assertEqual(self.pick("Save the account", namer=lambda: None), 0)
        self.assertEqual(self.pick("zzz-nothing"), 0)
        self.assertEqual(self.spawned, [])

    def test_problems_are_shown_as_a_notification_not_a_crash(self):
        self.two_saved()
        self.running = True
        (self.rot.profile("alpha") / "meta.json").write_text("junk")
        self.assertEqual(self.pick("alpha"), 0)          # a damaged account is not offered at all
        self.sign_in(UC, OC, "C")
        self.assertEqual(self.pick("Save the account", namer=lambda: "alpha"), 1)
        self.assertTrue(self.notes)

    def test_the_active_account_with_a_damaged_saved_copy_can_be_saved_again_without_a_name_prompt(self):
        self.two_saved()
        self.running = True
        (self.rot.profile("beta") / "meta.json").write_text("junk")
        self.assertTrue(any("Save the account" in l for l, _, _ in cli.build_menu(self.rot)))
        self.pick("Save the account", namer=lambda: self.fail("must not ask for a name"))
        self.assertEqual(self.spawned[0][-2:], ["add", "beta"])
        self.assertEqual(cli.main(self.spawned[0][2:], rot=self.rot), 0)
        self.assertTrue(self.rot.usable("beta"))

    def test_current_account_choice_says_already_on_and_opens_the_app_if_closed(self):
        self.two_saved()
        self.running = False
        cli.cmd_pick(self.rot, chooser=lambda labels, d: d, spawn=lambda *a: self.fail("spawned"))
        self.assertIn("Already on 'beta'", self.notes[-1])
        self.assertEqual(self.events[-1], "launch")


class NoRealNotificationTests(AppCase):
    def test_the_guard_catches_a_test_that_reaches_the_real_osascript(self):
        from tests import LEAKS
        ui.notify("Claude account switch failed", "unknown account 'ghost'")       # no runner given: would be real
        self.assertEqual(len(LEAKS), 1)
        LEAKS.clear()                                                              # this test expected it

    def test_an_AppRotator_without_injected_hooks_can_never_quit_or_launch_the_real_app(self):
        from tests import LEAKS
        rot = AppRotator(home=self.dir / "h", app=self.dir / "a")
        self.assertFalse(rot.quit_fn())
        rot.launch_fn()
        self.assertEqual(len(LEAKS), 2)
        LEAKS.clear()

    def test_explicit_runners_never_leak(self):
        from tests import LEAKS
        ui.notify("t", "m", runner=lambda s: None)
        ui.pick_dialog(["a"], 0, runner=lambda s: SimpleNamespace(stdout="", returncode=1))
        self.assertEqual(LEAKS, [])


class DialogTests(unittest.TestCase):
    def test_pick_dialog_parses_the_answer(self):
        labels = ["●  a", '    b "q"', "＋  new"]
        run = lambda out, rc=0: ui.pick_dialog(labels, 0, runner=lambda s: SimpleNamespace(stdout=out, returncode=rc))
        self.assertEqual(run('    b "q"\n'), 1)
        for out, rc in (("false\n", 0), ("", 0), ("x", 1), ("unknown", 0)):
            self.assertIsNone(run(out, rc))
        self.assertIsNone(ui.pick_dialog(labels, 0, runner=lambda s: (_ for _ in ()).throw(OSError())))

    def test_scripts_compile(self):
        scripts = []
        ui.pick_dialog(['a "x" \\ y', "b"], 0, runner=lambda s: (scripts.append(s), SimpleNamespace(stdout="", returncode=1))[1])
        ui.ask_name(runner=lambda s: (scripts.append(s), SimpleNamespace(stdout="", returncode=1))[1])
        ui.notify('He said "hi"\\ now', "line1\nline2", runner=scripts.append)
        import tempfile
        for s in scripts:
            out = tempfile.mktemp(suffix=".scpt")
            r = subprocess.run(["/usr/bin/osacompile", "-o", out, "-e", s], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_ask_name_parsing(self):
        ok = lambda out, rc=0: ui.ask_name(runner=lambda s: SimpleNamespace(stdout=out, returncode=rc))
        self.assertEqual(ok("button returned:Save, text returned:work\n"), "work")
        self.assertIsNone(ok("button returned:Save, text returned:\n"))
        self.assertIsNone(ok("", 1))
        self.assertIsNone(ui.ask_name(runner=lambda s: (_ for _ in ()).throw(OSError())))


class InstallScriptTests(unittest.TestCase):
    ROOT = Path(__file__).resolve().parent.parent

    def test_shell_scripts_have_valid_syntax_and_no_background_agent(self):
        for name in ("install.sh", "uninstall.sh"):
            self.assertEqual(subprocess.run(["/bin/bash", "-n", str(self.ROOT / name)]).returncode, 0)
        text = (self.ROOT / "install.sh").read_text()
        self.assertNotIn("bootstrap", text)       # nothing is registered with launchd any more

    def test_installer_prefers_the_lightest_python_and_pins_it_in_the_installed_command(self):
        text = (self.ROOT / "install.sh").read_text()
        self.assertLess(text.index("/usr/bin/python3 /Library/Developer/CommandLineTools/usr/bin/python3"), text.index("rsync -a"))
        self.assertIn("/Volumes/*) continue", text)                    # never a Python that lives on an external drive
        self.assertIn('*[!A-Za-z0-9_./-]*)', text)                      # nothing odd can reach the sed / the applet script
        self.assertIn('sed -i \'\' "1s|.*|#!$PY|"', text)

    def test_entry_point_and_bad_arguments(self):
        exe = str(self.ROOT / "bin" / "claude-rotator")
        ok = subprocess.run([sys.executable, exe, "--help"], capture_output=True, text=True)
        self.assertEqual(ok.returncode, 0)
        self.assertIn("claude-rotator", ok.stdout)
        self.assertNotEqual(subprocess.run([sys.executable, exe, "bogus"], capture_output=True).returncode, 0)

    def test_nothing_resident_remains_in_the_source(self):
        for f in (self.ROOT / "claude_rotator").glob("*.py"):
            text = f.read_text()
            for word in ("launchd", "StartInterval", "KeepAlive", "LaunchAgents", "threshold"):
                self.assertNotIn(word, text, f"{word} in {f.name}")

    def test_no_secrets_or_hardcoded_ids_in_source(self):
        import re
        pattern = re.compile(r"sk-ant|eyJ[A-Za-z0-9]{20}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
        hits = [(f.name, m.group(0)) for f in (self.ROOT / "claude_rotator").glob("*.py") for m in pattern.finditer(f.read_text())]
        self.assertEqual(hits, [])


if __name__ == "__main__":
    unittest.main()
