"""Regression tests for the independent audit of the lean picker."""

import io
import json
import os
import stat
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from claude_rotator import appdata, appswitch, cli, config as cfgmod, ui
from claude_rotator.errors import RotatorError
from tests import REAL_QUIT
from tests.fixtures import OA, OB, OC, UA, UB, UC, AppCase

ROOT = Path(__file__).resolve().parent.parent


class Bug1UnidentifiedLoginIsNeverLost(AppCase):
    def test_tokens_without_an_account_id_block_every_switch_and_show_a_wait_row(self):
        self.two_saved()
        self.sign_in("", "", "half")                     # tokens and cookies, but the id is not written yet
        for call in (lambda: self.rot.switch("alpha"), self.rot.new_login):
            with self.assertRaisesRegex(RotatorError, "finishing a sign-in"):
                call()
        self.assertEqual(self.app_state()["Cookies"], "cookies-half")
        self.assertTrue(any(a == "wait" for _, a, _ in cli.build_menu(self.rot)))

    def test_even_if_the_guard_were_bypassed_the_files_are_backed_up_first(self):
        self.two_saved()
        self.sign_in("", "", "half")
        with tempfile.TemporaryDirectory() as d:
            self.rot._swap(appswitch.make_blank(Path(d) / "b"), None, "x")
        kept = list((self.rot.home / "app-unsaved-logins").iterdir())
        self.assertEqual((kept[0] / "auth" / "Cookies").read_text(), "cookies-half")

    def test_a_signed_out_app_is_not_backed_up_over_and_over(self):
        self.two_saved()
        self.rot.new_login()
        for _ in range(4):
            (self.app / "Cookies").write_text("recreated-by-the-app-while-signed-out")
            self.rot.new_login()
        self.assertFalse((self.rot.home / "app-unsaved-logins").exists())

    def test_recover_also_keeps_whatever_is_there_now(self):
        self.two_saved()
        self.rot.switch("alpha")
        (self.app / "config.json").write_text(json.dumps({"oauth:tokenCacheV2": "x" * 9}))
        self.rot.restore_backup()
        self.assertTrue(list((self.rot.home / "app-unsaved-logins").iterdir()))


class Bug2QuitWaitsForHelpers(unittest.TestCase):
    def fake_clock(self):
        t = {"now": 1000.0}
        return t, (lambda: t["now"]), (lambda s: t.__setitem__("now", t["now"] + s))

    def test_main_process_gone_but_helpers_still_running_is_not_quit_yet(self):
        t, clock, sleep = self.fake_clock()
        seen = iter([([], [4242]), ([], [4242]), ([], [4242])] + [([], [])] * 10)
        with mock.patch.object(appdata, "claude_processes", side_effect=lambda: next(seen)), \
                mock.patch("subprocess.run") as run, mock.patch("time.time", clock), mock.patch("time.sleep", sleep):
            self.assertTrue(REAL_QUIT(timeout=45))
        run.assert_not_called()                                       # nothing to ask: it had already quit

    def test_helpers_that_never_exit_mean_it_did_not_quit(self):
        t, clock, sleep = self.fake_clock()
        with mock.patch.object(appdata, "claude_processes", return_value=([], [1])), \
                mock.patch("time.time", clock), mock.patch("time.sleep", sleep):
            self.assertFalse(REAL_QUIT(timeout=5))

    def test_quit_is_asked_once_when_the_app_is_running(self):
        t, clock, sleep = self.fake_clock()
        state = {"running": True}

        def run(args, **kw):
            state["running"] = False
            return SimpleNamespace(returncode=0)

        with mock.patch.object(appdata, "claude_processes", side_effect=lambda: ([5] if state["running"] else [], [])), \
                mock.patch("subprocess.run", side_effect=run) as r, mock.patch("time.time", clock), mock.patch("time.sleep", sleep):
            self.assertTrue(REAL_QUIT())
        self.assertEqual(r.call_count, 1)


class Bug3UnreadableJournal(AppCase):
    def crash(self):
        real = cfgmod.atomic_write_json

        def dying(path, data, mode=0o600):
            if os.path.basename(str(path)) == "config.json":
                raise SystemExit("killed")
            return real(path, data, mode)

        with mock.patch.object(appswitch.cfgmod, "atomic_write_json", dying), mock.patch.object(appswitch, "heal", lambda a: False):
            with self.assertRaises(SystemExit):
                self.rot.switch("alpha")

    def test_an_empty_or_garbled_journal_can_still_be_healed(self):
        for junk in ("", "{cut off", "[1]"):
            self.setUp()
            self.two_saved()
            original = self.app_state()
            self.crash()
            (self.app / appswitch.JOURNAL).write_text(junk)
            self.assertTrue(appswitch.heal(self.app), junk)
            self.assertEqual(self.app_state(), original, junk)

    def test_the_picker_offers_recover_while_a_swap_is_pending_and_no_message_names_a_missing_command(self):
        self.two_saved()
        self.crash()
        rows = cli.build_menu(self.rot)
        self.assertEqual([a for _, a, _ in rows], ["recover"])
        for f in (ROOT / "claude_rotator").glob("*.py"):
            self.assertNotIn("app recover", f.read_text())
        spawned = []
        self.running = True
        cli.cmd_pick(self.rot, chooser=lambda labels, d: 0, spawn=lambda argv, log: spawned.append(argv))
        self.assertEqual(spawned[0][-1], "recover")

    def test_the_journal_is_written_durably(self):
        calls = []
        real = os.fsync
        with mock.patch("os.fsync", lambda fd: (calls.append(fd), real(fd))[1]):
            appswitch._write_durable(self.dir / "j.json", {"a": 1})
        self.assertGreaterEqual(len(calls), 2)                        # the file and its folder
        self.assertEqual(json.loads((self.dir / "j.json").read_text()), {"a": 1})
        self.assertEqual([p.name for p in self.dir.iterdir() if p.name.startswith(".rotator-tmp")], [])


class Bug4NoRelaunchWhilePending(AppCase):
    def test_failed_swap_with_failed_rollback_leaves_the_app_closed(self):
        self.two_saved()
        real = cfgmod.atomic_write_json

        def boom(path, data, mode=0o600):
            if os.path.basename(str(path)) == "config.json":
                raise OSError("disk full")
            return real(path, data, mode)

        with mock.patch.object(appswitch.cfgmod, "atomic_write_json", boom), \
                mock.patch.object(appswitch, "heal", side_effect=OSError("cannot roll back")):
            with self.assertRaisesRegex(RotatorError, "rollback also failed"):
                self.rot.switch("alpha")
        self.assertTrue(appswitch.pending(self.app))
        self.assertNotIn("launch", self.events)


class Bug5PickerNeverFailsSilently(AppCase):
    def setUp(self):
        super().setUp()
        self.notes = []
        self._n = ui.notify
        ui.notify = lambda t, m, **k: self.notes.append(m)
        self.addCleanup(setattr, ui, "notify", self._n)

    def test_corrupt_config_is_reported_in_a_notification(self):
        (self.rot.home).mkdir(parents=True, exist_ok=True)
        (self.rot.home / "config.json").write_text("{corrupt")
        with redirect_stderr(io.StringIO()):
            self.assertEqual(cli.cmd_pick(self.rot, chooser=lambda l, d: 0), 1)
        self.assertIn("corrupt", self.notes[0])

    def test_a_good_backup_copy_of_the_config_is_used_automatically(self):
        self.two_saved()
        self.rot.switch("alpha")                                       # writes the config at least twice
        cfg = self.rot.cfg()
        cfg["share_sessions"] = False
        self.rot.save_cfg(cfg)                                         # .bak now holds the previous good one
        (self.rot.home / "config.json").write_text("{corrupt")
        self.assertEqual(sorted(self.rot.cfg()["accounts"]), ["alpha", "beta"])
        self.assertTrue(list(self.rot.home.glob("config.json.corrupt-*")))   # the broken one is kept

    def test_failure_to_start_the_helper_is_reported(self):
        self.two_saved()
        self.running = True

        def boom(argv, log):
            raise OSError(24, "Too many open files")

        with redirect_stderr(io.StringIO()):
            self.assertEqual(cli.cmd_pick(self.rot, chooser=lambda l, d: 0, spawn=boom), 1)
        self.assertIn("Too many open files", self.notes[0])

    def test_unexpected_errors_in_the_picker_are_shown_with_their_type(self):
        self.two_saved()
        with mock.patch.object(cli, "build_menu", side_effect=KeyError("x")), redirect_stderr(io.StringIO()):
            self.assertEqual(cli.cmd_pick(self.rot), 1)
        self.assertIn("KeyError", self.notes[0])


class Bug7Remove(AppCase):
    def test_every_generation_is_moved_aside_and_a_second_remove_in_the_same_second_is_fine(self):
        self.two_saved()
        self.rot.switch("alpha")
        self.rot.switch("beta")                                          # alpha now has a .prev
        self.assertTrue((self.rot.profiles / "alpha.prev").exists())
        with mock.patch("time.time", return_value=1_800_000_000.0):
            self.rot.remove("alpha")
            self.sign_in(UA, OA, "A2")
            self.rot.new_login  # (not needed) keep the flow explicit
            cfg = self.rot.cfg()
            cfg["accounts"]["alpha"] = {"uuid": UA, "org": OA}
            self.rot.save_cfg(cfg)
            (self.rot.profiles / "alpha").mkdir()
            (self.rot.profiles / "alpha" / "x").write_text("again")
            self.rot.remove("alpha")                                     # same second: must not crash
        self.assertFalse(any(p.name.startswith("alpha") for p in self.rot.profiles.iterdir()))
        self.assertGreaterEqual(len(list((self.rot.home / "app-profiles-removed").iterdir())), 3)

    def test_os_errors_reach_the_user_as_a_message_not_a_traceback(self):
        self.two_saved()
        err = io.StringIO()
        with mock.patch.object(appswitch.AppRotator, "remove", side_effect=OSError(13, "Permission denied")), redirect_stderr(err):
            self.assertEqual(cli.main(["remove", "alpha"], rot=self.rot), 1)
        self.assertNotIn("Traceback", err.getvalue())


class Bug8SnapshotRace(AppCase):
    def test_a_repair_between_the_two_renames_does_not_abort_the_snapshot(self):
        self.sign_in(UA, OA, "A")
        dest = self.dir / "prof"
        appswitch.snapshot(self.app, dest)
        (self.app / "Cookies").write_text("cookies-A-newer")
        real = os.rename
        state = {"done": False}

        def racing(src, dst):
            real(src, dst)
            if not state["done"] and str(dst).endswith("prof.prev"):
                state["done"] = True
                appswitch.repair_profile(dest)                           # a reader repairs from .prev right now

        with mock.patch("os.rename", racing):
            appswitch.snapshot(self.app, dest)
        self.assertEqual((dest / "auth" / "Cookies").read_text(), "cookies-A-newer")
        self.assertTrue(appswitch.is_valid(dest))


class Bug9AppStartedDuringSwap(AppCase):
    def test_swap_is_abandoned_if_the_app_comes_back_before_the_files_are_touched(self):
        self.two_saved()
        before = self.app_state()
        calls = {"n": 0}

        def running():
            calls["n"] += 1
            return calls["n"] >= 2            # first call (was it running?) fine; later checks: someone started it

        self.rot.running_fn = lambda: True        # it comes back right after the quit
        with self.assertRaisesRegex(RotatorError, "started again"):
            self.rot.switch("alpha")
        self.assertEqual(self.app_state(), before)
        self.assertFalse(appswitch.pending(self.app))


class Bug10Debris(AppCase):
    def test_old_temp_files_and_partial_backups_are_swept_fresh_ones_kept(self):
        self.two_saved()
        old, fresh = time.time() - 7200, time.time() - 30
        files = {self.app / ".rotator-tmp-config.json.abc": old, self.app / ".rotator-tmp-fresh": fresh,
                 self.app / ".rotator-pending.json.xyz": old}
        for f, t in files.items():
            f.write_text("x")
            os.utime(f, (t, t))
        part_old, part_new = self.rot.home / "app-backups" / "20200101-000000.new", self.rot.home / "app-backups" / "20200101-000001.new"
        for d, t in ((part_old, old), (part_new, fresh)):
            d.mkdir(parents=True)
            os.utime(d, (t, t))
        self.rot.switch("alpha")
        self.assertFalse((self.app / ".rotator-tmp-config.json.abc").exists())
        self.assertFalse((self.app / ".rotator-pending.json.xyz").exists())
        self.assertTrue((self.app / ".rotator-tmp-fresh").exists())
        self.assertFalse(part_old.exists())
        self.assertTrue(part_new.exists())

    def test_our_temp_files_carry_a_recognisable_name(self):
        cfgmod.atomic_write_json(self.dir / "x.json", {"a": 1})
        with mock.patch("tempfile.mkstemp", wraps=tempfile.mkstemp) as m:
            cfgmod.atomic_write_json(self.dir / "y.json", {"a": 1})
        self.assertTrue(m.call_args.kwargs["prefix"].startswith(cfgmod.TMP_PREFIX))


class Bug11and12Scripts(unittest.TestCase):
    def run_uninstall(self, home_dir, tty=False):
        home = tempfile.mkdtemp()
        env = {**os.environ, "HOME": home, "CLAUDE_ROTATOR_HOME": home_dir.replace("@HOME@", home)}
        os.makedirs(env["CLAUDE_ROTATOR_HOME"], exist_ok=True)
        marker = Path(env["CLAUDE_ROTATOR_HOME"]) / "marker"
        marker.write_text("x")
        r = subprocess.run(["/bin/bash", str(ROOT / "uninstall.sh"), "--purge"], capture_output=True, text=True,
                           env=env, stdin=subprocess.DEVNULL)
        return r, marker

    def test_purge_without_a_terminal_deletes_nothing(self):
        r, marker = self.run_uninstall("@HOME@/.claude-rotator")
        self.assertIn("nothing deleted", r.stdout.lower())
        self.assertTrue(marker.exists())

    def test_purge_refuses_the_home_folder_itself(self):
        r, _ = self.run_uninstall("@HOME@")
        self.assertIn("Refusing", r.stdout)

    def test_install_builds_the_launcher_before_replacing_the_old_one(self):
        text = (ROOT / "install.sh").read_text()
        self.assertLess(text.index("osacompile"), text.index('rm -rf "$LAUNCHER"'))
        self.assertIn('mv "$NEW" "$LAUNCHER"', text)
        for name in ("install.sh", "uninstall.sh"):
            self.assertEqual(subprocess.run(["/bin/bash", "-n", str(ROOT / name)]).returncode, 0)

    def test_the_launcher_script_compiles_with_and_without_a_custom_home(self):
        for env in ("", '"CLAUDE_ROTATOR_HOME=" & quoted form of "/tmp/some dir\'s" & " " & '):
            script = ('do shell script ' + env + 'quoted form of "/usr/bin/python3" & " " & quoted form of '
                      '"/Users/x y/app/bin/claude-rotator" & " pick > /dev/null 2>&1"')
            out = tempfile.mktemp(suffix=".scpt")
            r = subprocess.run(["/usr/bin/osacompile", "-o", out, "-e", script], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)


class SmallFixes(AppCase):
    def test_the_log_handle_is_closed_and_the_log_stays_small(self):
        log = self.dir / "logs" / "x.log"
        log.parent.mkdir()
        log.write_bytes(b"x" * (300 * 1024))
        with mock.patch("subprocess.Popen"):
            cli.spawn_detached(["true"], log)
        self.assertLess(log.stat().st_size, 64 * 1024)
        self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)

    def test_new_login_when_nothing_is_signed_in_and_app_closed_still_opens_the_app(self):
        self.running = False
        self.rot.new_login()
        self.assertEqual(self.events[-1], "launch")


class QuietAppCase(AppCase):
    """An AppCase whose notifications are recorded and whose signal handlers are restored afterwards."""

    def setUp(self):
        super().setUp()
        self.notes = []
        self._n = ui.notify
        ui.notify = lambda t, m, **k: self.notes.append((t, m))
        self.addCleanup(setattr, ui, "notify", self._n)
        import signal
        for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))


class SignedOutWithStaleIds(QuietAppCase):
    def test_a_signed_out_app_is_never_reported_as_signed_in_and_choosing_the_account_switches(self):
        self.two_saved()
        self.sign_out_keep_ids()                                    # the ids are still there, the tokens are gone
        self.assertIsNone(self.rot.identify())
        self.assertFalse(any(label.startswith("●") for label, _, _ in cli.build_menu(self.rot)))
        out = io.StringIO()
        with redirect_stdout(out):
            cli.main(["status"], rot=self.rot)
            cli.main(["list"], rot=self.rot)
        self.assertIn("not signed in", out.getvalue())
        self.assertNotIn("*", out.getvalue())
        spawned = []
        self.running = True
        cli.cmd_pick(self.rot, chooser=lambda labels, d: next(i for i, l in enumerate(labels) if "beta" in l),
                     spawn=lambda argv, log: spawned.append(argv))
        self.assertEqual(spawned[0][-2:], ["use", "beta"])            # not "Already on 'beta'"
        self.assertEqual(cli.main(spawned[0][2:], rot=self.rot), 0)
        self.assertTrue(appdata.has_login(self.app))
        self.assertEqual(self.rot.identify(), "beta")


class RecoverOnlyUndoesAnInterruptedSwitch(QuietAppCase):
    def test_with_nothing_pending_it_refuses_and_does_not_even_quit_the_app(self):
        self.two_saved()
        with self.assertRaisesRegex(RotatorError, "no interrupted switch"):
            self.rot.recover()
        with self.assertRaisesRegex(RotatorError, "no interrupted switch"):
            cli.run_op(self.rot, "recover", "", True, spawn=lambda *a: self.fail("spawned"))
        self.assertEqual(self.events, [])

    def test_a_recover_that_waited_behind_a_switch_which_has_since_finished_cannot_undo_it(self):
        self.two_saved()
        self.rot.switch("alpha")
        self.events.clear()
        with self.assertRaisesRegex(RotatorError, "no interrupted switch"):
            cli.do_op(self.rot, "recover")                           # what the picker's helper runs
        self.assertEqual(self.rot.identify(), "alpha")
        self.assertEqual(self.events, [])

    def test_restoring_a_backup_is_a_separate_explicit_command(self):
        self.two_saved()
        self.rot.switch("alpha")
        self.running = False
        self.assertEqual(cli.main(["restore", "--yes"], rot=self.rot), 0)
        self.assertEqual(self.rot.identify(), "beta")


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.path = self.base / "config.json"

    def write(self, data, name="config.json"):
        (self.base / name).write_text(data if isinstance(data, str) else json.dumps(data))

    def test_old_files_are_read_and_only_the_needed_fields_are_kept_on_save(self):
        self.write({"enabled": True, "threshold": 97, "order": ["a"], "share_sessions": True,
                    "accounts": {"a": {"uuid": UA, "org": OA, "email": "x@y.com", "plan": "pro", "kind": "app", "added_at": 5}}})
        cfg = cfgmod.load_config(self.base)
        self.assertEqual(cfg, {"accounts": {"a": {"uuid": UA, "org": OA}}})
        cfgmod.save_config(self.base, cfg)
        self.assertEqual(json.loads(self.path.read_text()), {"accounts": {"a": {"uuid": UA, "org": OA}}})

    def test_ids_that_are_not_valid_ids_are_dropped_but_the_account_stays_listed(self):
        self.write({"accounts": {"a": {"uuid": 12345678, "org": "../../x"}, "b": "junk", "c": {"uuid": UA}}})
        self.assertEqual(cfgmod.load_config(self.base)["accounts"],
                         {"a": {"uuid": None, "org": None}, "c": {"uuid": UA, "org": None}})

    def test_a_corrupt_config_is_restored_from_the_backup_without_a_moment_of_having_no_config(self):
        self.write({"accounts": {"a": {"uuid": UA, "org": OA}}}, "config.json.bak")
        self.write("{corrupt")
        seen = []
        real = os.replace
        with mock.patch("os.replace", lambda a, b: (seen.append(Path(b).exists()), real(a, b))[1]):
            cfg = cfgmod.load_config(self.base)
        self.assertEqual(list(cfg["accounts"]), ["a"])
        self.assertEqual(seen, [True])                                  # config.json existed right up to the swap
        self.assertTrue(list(self.base.glob("config.json.corrupt-*")))
        self.assertEqual(list(json.loads(self.path.read_text())["accounts"]), ["a"])

    def test_a_missing_config_is_restored_from_the_backup_but_a_fresh_start_stays_empty(self):
        self.write({"accounts": {"a": {"uuid": UA, "org": OA}}}, "config.json.bak")
        self.assertEqual(list(cfgmod.load_config(self.base)["accounts"]), ["a"])
        fresh = Path(self.tmp.name) / "fresh"
        fresh.mkdir()
        self.assertEqual(cfgmod.load_config(fresh), {"accounts": {}})
        self.assertFalse((fresh / "config.json").exists())

    def test_a_corrupt_config_without_a_backup_is_an_error_and_is_left_alone(self):
        self.write("{corrupt")
        with self.assertRaisesRegex(RotatorError, "corrupt"):
            cfgmod.load_config(self.base)
        self.assertEqual(self.path.read_text(), "{corrupt")


class AccountWithUnusableIds(QuietAppCase):
    def test_it_can_be_saved_again_under_its_own_name(self):
        cfg = self.rot.cfg()
        cfg["accounts"]["x"] = {"uuid": None, "org": None}
        self.rot.save_cfg(cfg)
        self.sign_in(UA, OA, "A")
        self.assertEqual(self.rot.add("x"), {"uuid": UA, "org": OA})

    def test_session_sharing_skips_it_instead_of_failing_for_everyone(self):
        from claude_rotator import sessions
        cfg = self.rot.cfg()
        cfg["accounts"] = {"x": {"uuid": 12345678, "org": 98765432}, "y": {"uuid": UB, "org": OB}}
        self.rot.save_cfg(cfg)
        self.assertEqual(list(sessions.account_dirs(self.rot, self.dir / "s")), ["y"])


class OneKindOfHelperArgument(QuietAppCase):
    def test_extra_arguments_are_refused(self):
        out = io.StringIO()
        for argv in (["_run", "use", "a", "b"], ["_run", "recover", "x", "y"], ["restore", "--bad"], ["_run", "new", "a", "b"]):
            with redirect_stderr(out):
                self.assertEqual(cli.main(argv, rot=self.rot), 2, argv)


class OneProcessListPerPoll(unittest.TestCase):
    def test_each_poll_of_the_quit_loop_runs_ps_once(self):
        calls = []
        ps = "  1 /Applications/Claude.app/Contents/MacOS/Claude\n"
        with mock.patch("subprocess.run", side_effect=lambda *a, **k: (calls.append(1), SimpleNamespace(stdout=ps))[1]):
            appswitch._all_gone()
        self.assertEqual(len(calls), 1)


class UninstallSafety(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        h = Path(self.home)
        (h / ".claude-rotator" / "app" / "bin").mkdir(parents=True)
        (h / ".claude-rotator" / "app-profiles" / "work").mkdir(parents=True)
        (h / ".claude-rotator" / "app" / "bin" / "claude-rotator").write_text("x")
        (h / "Applications" / "claude-rotator.app").mkdir(parents=True)
        (h / ".local" / "bin").mkdir(parents=True)
        self.env = {**os.environ, "HOME": self.home}
        self.env.pop("CLAUDE_ROTATOR_HOME", None)

    def run_script(self, *args):
        return subprocess.run(["/bin/bash", str(ROOT / "uninstall.sh"), *args], capture_output=True, text=True,
                              env=self.env, stdin=subprocess.DEVNULL)

    def test_declining_the_purge_leaves_everything_installed(self):
        r = self.run_script("--purge")
        self.assertIn("nothing deleted", r.stdout.lower())
        h = Path(self.home)
        self.assertTrue((h / ".claude-rotator" / "app" / "bin" / "claude-rotator").exists())
        self.assertTrue((h / "Applications" / "claude-rotator.app").exists())
        self.assertTrue((h / ".claude-rotator" / "app-profiles" / "work").exists())

    def test_only_our_own_command_link_is_removed_and_saved_accounts_are_kept(self):
        h = Path(self.home)
        (h / ".local" / "bin" / "claude-rotator").write_text("someone else's file")
        self.run_script()
        self.assertTrue((h / ".local" / "bin" / "claude-rotator").exists())
        self.assertFalse((h / "Applications" / "claude-rotator.app").exists())
        self.assertTrue((h / ".claude-rotator" / "app-profiles" / "work").exists())
        (h / ".local" / "bin" / "claude-rotator").unlink()
        (h / ".local" / "bin" / "claude-rotator").symlink_to(h / ".claude-rotator" / "app" / "bin" / "claude-rotator")
        self.run_script()
        self.assertFalse((h / ".local" / "bin" / "claude-rotator").is_symlink())


if __name__ == "__main__":
    unittest.main()
