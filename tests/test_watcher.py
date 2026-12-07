from __future__ import annotations

import contextlib
import io
import json
import os
import plistlib
import stat
import subprocess
import sys
import shutil
import tempfile
import unittest

from tests.helpers import make_log_zip

import watch_downloads as w

TJ_URL = "https://tripjack.com/jsp/probe/downloadAll/TJS1/false"


class WatcherConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = (w.CONFIG_PATH, w.LOG_FILE, w.notify)
        w.CONFIG_PATH = os.path.join(self.tmp.name, "config.json")
        w.LOG_FILE = os.path.join(self.tmp.name, "w.log")
        self.notes = []
        w.notify = lambda title, msg: self.notes.append(msg)

    def tearDown(self):
        w.CONFIG_PATH, w.LOG_FILE, w.notify = self.saved
        self.tmp.cleanup()

    def write(self, cfg):
        with open(w.CONFIG_PATH, "w") as f:
            f.write(cfg if isinstance(cfg, str) else json.dumps(cfg))

    def test_missing_config_uses_defaults_quietly(self):
        conf = w.load_watch_config({})
        self.assertEqual(conf["url_patterns"], w.DEFAULT_URL_PATTERNS)
        self.assertEqual(self.notes, [])

    def test_patterns_come_from_sites_plus_extras(self):
        self.write({"sites": {"a": {"base_url": "https://tripjack.com"},
                              "b": {"base_url": "https://qa.example.com/"}},
                    "watcher": {"extra_url_patterns": ["files.example.org/logs"], "max_failures": 5}})
        conf = w.load_watch_config({})
        self.assertEqual(conf["url_patterns"], ["tripjack.com/jsp/probe/downloadAll",
                                                "qa.example.com/jsp/probe/downloadAll",
                                                "files.example.org/logs"])
        self.assertEqual(conf["max_failures"], 5)
        self.assertTrue(w.source_matches("x.zip", [TJ_URL], conf))
        self.assertFalse(w.source_matches("x.zip", ["https://other.com/a.zip"], conf))

    def test_broken_config_falls_back_and_warns_once(self):
        self.write("{not json")
        state = {}
        for _ in range(3):
            conf = w.load_watch_config(state)
        self.assertEqual(conf["url_patterns"], w.DEFAULT_URL_PATTERNS)
        self.assertEqual(len(self.notes), 1)

    def test_name_fallback_and_match_any(self):
        self.write({"sites": {}, "watcher": {"name_fallback": False}})
        conf = w.load_watch_config({})
        self.assertFalse(w.source_matches("TJS11120000135982.zip", [], conf))
        self.write({"sites": {}, "watcher": {"name_fallback": True}})
        self.assertTrue(w.source_matches("TJS11120000135982.zip", [], w.load_watch_config({})))
        self.write({"sites": {}, "watcher": {"match_any_url": True}})
        self.assertTrue(w.source_matches("x.zip", ["https://any.where/x"], w.load_watch_config({})))


class WatcherScanTest(unittest.TestCase):
    """scan() with fake download tags, URLs and sorter."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.dl = os.path.join(d, "dl")
        os.makedirs(self.dl)
        self.saved = {k: getattr(w, k) for k in
                      ("DOWNLOADS", "STATE_FILE", "LOG_FILE", "STABLE_SECS", "notify",
                       "quarantine_info", "where_froms", "process")}
        w.DOWNLOADS, w.STATE_FILE, w.LOG_FILE = self.dl, os.path.join(d, "p.json"), os.path.join(d, "w.log")
        w.STABLE_SECS = 0.05
        self.notes, self.runs, self.ids = [], [], {}
        w.notify = lambda title, msg: self.notes.append(msg)
        # Download ID per file name; copies/renames reuse the original's ID.
        w.quarantine_info = lambda p: (int(os.stat(p).st_birthtime), self.ids[os.path.basename(p)])
        w.where_froms = lambda p: [TJ_URL]
        self.ok = True
        w.process = lambda p: (self.runs.append(os.path.basename(p)) or (self.ok, "" if self.ok else "boom"))
        self.conf = {"url_patterns": w.DEFAULT_URL_PATTERNS, "match_any_url": False,
                     "name_fallback": True, "max_failures": 3, "source": "test"}

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(w, k, v)
        self.tmp.cleanup()

    def add(self, name, download_id):
        make_log_zip(os.path.join(self.dl, name))
        self.ids[name] = download_id

    def test_new_download_processed_once(self):
        self.add("TJS1.zip", "ID-1")
        state = {}
        w.scan(state, self.conf)
        w.scan(state, self.conf)
        self.assertEqual(self.runs, ["TJS1.zip"])

    def test_copy_and_rename_are_skipped(self):
        self.add("TJS1.zip", "ID-1")
        state = {}
        w.scan(state, self.conf)
        shutil.copy(os.path.join(self.dl, "TJS1.zip"), os.path.join(self.dl, "copy TJS1.zip"))
        self.ids["copy TJS1.zip"] = "ID-1"
        os.rename(os.path.join(self.dl, "TJS1.zip"), os.path.join(self.dl, "renamed TJS1.zip"))
        self.ids["renamed TJS1.zip"] = "ID-1"
        w.scan(state, self.conf)
        self.assertEqual(self.runs, ["TJS1.zip"])

    def test_failing_zip_gives_up_after_max_failures(self):
        self.ok = False
        self.add("TJS1.zip", "ID-1")
        state = {}
        for _ in range(6):
            w.scan(state, {**self.conf, "max_failures": 3})
        self.assertEqual(len(self.runs), 3)
        self.assertEqual(len(self.notes), 2)  # first failure + gave up
        self.assertIn("Gave up", self.notes[-1])


class WatcherHousekeepingTest(unittest.TestCase):
    """Short log lines, log rotation and state cleanup (#7)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.saved = {k: getattr(w, k) for k in
                      ("DOWNLOADS", "STATE_DIR", "LOG_FILE", "MAX_LOG_BYTES", "notify")}
        w.DOWNLOADS = os.path.join(d, "dl")
        w.STATE_DIR = d
        w.LOG_FILE = os.path.join(d, "watcher.log")
        os.makedirs(w.DOWNLOADS)
        w.notify = lambda title, msg: None

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(w, k, v)
        self.tmp.cleanup()

    def read_log(self):
        with open(w.LOG_FILE, encoding="utf-8") as f:
            return f.read()

    def test_success_logs_one_line_with_counts(self):
        z = make_log_zip(os.path.join(w.DOWNLOADS, "TJS1.zip"))
        ok, _ = w.process(z)
        self.assertTrue(ok)
        text = self.read_log()
        self.assertEqual(len(text.strip().splitlines()), 1, text)
        self.assertIn("4 logs (Java Backend 2, JS Node 1, LH 1)", text)
        self.assertNotIn("LOG BUCKETING", text)

    def test_failure_logs_last_sorter_lines(self):
        bad = os.path.join(w.DOWNLOADS, "TJS2.zip")
        with open(bad, "w") as f:
            f.write("not a zip")
        ok, reason = w.process(bad)
        self.assertFalse(ok)
        self.assertIn("sorter output for TJS2.zip", self.read_log())
        self.assertTrue(reason)

    def test_rotation_keeps_two_old_copies(self):
        w.MAX_LOG_BYTES = 10
        for i in range(4):
            with open(w.LOG_FILE, "w") as f:
                f.write(f"generation {i} " * 5)
            w.rotate_logs()
        self.assertFalse(os.path.exists(w.LOG_FILE))
        self.assertIn("generation 3", open(w.LOG_FILE + ".1").read())
        self.assertIn("generation 2", open(w.LOG_FILE + ".2").read())
        self.assertFalse(os.path.exists(w.LOG_FILE + ".3"))

    def test_small_logs_are_not_rotated(self):
        with open(w.LOG_FILE, "w") as f:
            f.write("short")
        w.rotate_logs()
        self.assertTrue(os.path.exists(w.LOG_FILE))
        self.assertFalse(os.path.exists(w.LOG_FILE + ".1"))

    def test_prune_forgets_deleted_zips_but_keeps_ids_for_90_days(self):
        kept = make_log_zip(os.path.join(w.DOWNLOADS, "kept.zip"))
        gone = os.path.join(w.DOWNLOADS, "gone.zip")
        state = {kept: "1:1", gone: "1:1", "fail:" + gone: ["1:1", 1],
                 "q:KEPT": kept, "q:GONE": gone, "config_warned": "x"}
        t0 = 1_000_000.0
        self.assertEqual(w.prune_state(state, now=t0), 2)
        self.assertNotIn(gone, state)
        self.assertNotIn("fail:" + gone, state)
        self.assertEqual(state["q:KEPT"], kept)
        self.assertEqual(state["q:GONE"], {"path": gone, "gone": t0})
        self.assertIn("config_warned", state)
        # Still remembered after 89 days, so a copy is recognised...
        w.prune_state(state, now=t0 + 89 * 86400)
        self.assertIn("q:GONE", state)
        self.assertEqual(w.q_path(state["q:GONE"]), gone)
        # ...and forgotten after 91.
        w.prune_state(state, now=t0 + 91 * 86400)
        self.assertNotIn("q:GONE", state)


class WatchedFoldersTest(unittest.TestCase):
    """Several watched folders, adding/removing them, and the plist (#6)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = os.path.realpath(self.tmp.name)
        self.saved = {k: getattr(w, k) for k in
                      ("DOWNLOADS", "STATE_DIR", "STATE_FILE", "LOG_FILE", "CONFIG_PATH",
                       "PLIST_PATH", "STABLE_SECS", "notify", "quarantine_info",
                       "where_froms", "process")}
        self.a, self.b = os.path.join(d, "dl"), os.path.join(d, "tickets")
        os.makedirs(self.a)
        os.makedirs(self.b)
        w.DOWNLOADS, w.STATE_DIR = self.a, d
        w.STATE_FILE, w.LOG_FILE = os.path.join(d, "p.json"), os.path.join(d, "w.log")
        w.CONFIG_PATH, w.PLIST_PATH = os.path.join(d, "config.json"), os.path.join(d, "agent.plist")
        w.STABLE_SECS = 0.05
        w.notify = lambda *a: None
        self.ids = {}
        w.quarantine_info = lambda p: (int(os.stat(p).st_birthtime), self.ids.setdefault(p, p))
        w.where_froms = lambda p: [TJ_URL]
        self.runs = []
        w.process = lambda p: (self.runs.append(p) or (True, ""))
        self.out = io.StringIO()

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(w, k, v)
        self.tmp.cleanup()

    def quiet(self, fn, *args):
        with contextlib.redirect_stdout(self.out):
            return fn(*args)

    def test_default_is_downloads(self):
        self.assertEqual(w.load_watch_config()["folders"], [self.a])

    def test_added_folder_is_watched_and_its_old_zips_left_alone(self):
        old = make_log_zip(os.path.join(self.b, "TJS0.zip"))
        self.assertEqual(self.quiet(w.add_folder, self.b), 0)
        conf = w.load_watch_config()
        self.assertEqual(conf["folders"], [self.a, self.b])
        state = w.load_state()
        self.assertIn(old, state)
        new_a = make_log_zip(os.path.join(self.a, "TJS1.zip"))
        new_b = make_log_zip(os.path.join(self.b, "TJS2.zip"))
        w.scan(state, conf)
        w.scan(state, conf)
        self.assertEqual(sorted(self.runs), sorted([new_a, new_b]))
        # Config keeps ~ paths readable and stays private.
        self.assertEqual(stat.S_IMODE(os.stat(w.CONFIG_PATH).st_mode), 0o600)

    def test_nested_and_output_folders_are_refused(self):
        inner = os.path.join(self.a, "sub")
        out = os.path.join(self.b, "TJS1 - Formatted Logs")
        os.makedirs(inner)
        os.makedirs(out)
        self.assertEqual(self.quiet(w.add_folder, inner), 1)
        self.assertEqual(self.quiet(w.add_folder, out), 1)
        self.assertEqual(self.quiet(w.add_folder, os.path.join(self.b, "nope")), 1)
        self.assertIn("inside one another", self.out.getvalue())
        self.assertEqual(w.load_watch_config()["folders"], [self.a])

    def test_remove_folder_but_never_the_last(self):
        self.quiet(w.add_folder, self.b)
        self.assertEqual(self.quiet(w.remove_folder, self.a), 0)
        self.assertEqual(w.load_watch_config()["folders"], [self.b])
        self.assertEqual(self.quiet(w.remove_folder, self.b), 1)
        self.assertEqual(w.load_watch_config()["folders"], [self.b])

    def test_plist_watches_every_folder(self):
        self.quiet(w.add_folder, self.b)
        w.write_plist()
        with open(w.PLIST_PATH, "rb") as f:
            plist = plistlib.load(f)
        self.assertEqual(plist["WatchPaths"], [self.a, self.b])
        self.assertEqual(plist["Label"], w.LABEL)
        self.assertTrue(plist["ProgramArguments"][-1].endswith("watch_downloads.py"))

    def test_output_goes_next_to_the_zip(self):
        w.process = self.saved["process"]
        z = make_log_zip(os.path.join(self.b, "TJS3.zip"))
        ok, _ = w.process(z)
        self.assertTrue(ok)
        self.assertTrue(os.path.isdir(os.path.join(self.b, "TJS3 - Formatted Logs")))
        self.assertFalse(os.path.exists(os.path.join(self.a, "TJS3 - Formatted Logs")))


class NotifyTest(unittest.TestCase):
    """Notifications go through Log Sorter.app when it is installed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = (w.APP_DIR, w.STATE_DIR, w.subprocess.run)
        w.APP_DIR = w.STATE_DIR = self.tmp.name
        self.calls, self.open_code = [], 0

        class R:
            def __init__(self, code):
                self.returncode = code

        def fake_run(cmd, **kw):
            self.calls.append(cmd)
            return R(self.open_code if cmd[0] == "open" else 0)
        w.subprocess.run = fake_run

    def tearDown(self):
        w.APP_DIR, w.STATE_DIR, w.subprocess.run = self.saved
        self.tmp.cleanup()

    def queued(self):
        q = os.path.join(self.tmp.name, "notify-queue")
        return [open(os.path.join(q, n)).read() for n in sorted(os.listdir(q))]

    def test_without_app_uses_osascript(self):
        w.notify("Log Sorter", "Formatted: TJS1")
        self.assertEqual(self.calls[0][0], "osascript")

    def test_with_app_queues_message_and_opens_app(self):
        os.makedirs(w.notifier_app())
        w.notify("Log Sorter", "Formatted:\nTJS1")
        self.assertEqual(self.calls, [["open", "-g", "-j", w.notifier_app()]])
        self.assertEqual(self.queued(), ["Log Sorter\nFormatted: TJS1\n"])

    def test_falls_back_when_app_wont_open(self):
        os.makedirs(w.notifier_app())
        self.open_code = 1
        w.notify("Log Sorter", "x")
        self.assertEqual([c[0] for c in self.calls], ["open", "osascript"])


@unittest.skipUnless(sys.platform == "darwin", "builds a macOS app")
class NotifierBuildTest(unittest.TestCase):
    def test_build_has_icon_id_and_valid_signature(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with tempfile.TemporaryDirectory() as out:
            r = subprocess.run(["bash", os.path.join(root, "src", "build-notifier.sh"),
                                os.path.join(root, "assets", "logo.png"), out],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            app = os.path.join(out, "Log Sorter.app")
            with open(os.path.join(app, "Contents", "Info.plist"), "rb") as f:
                info = plistlib.load(f)
            self.assertEqual(info["CFBundleIdentifier"], "com.user.logbucketsorter.notifier")
            self.assertTrue(info["LSUIElement"])
            self.assertTrue(os.path.getsize(os.path.join(app, "Contents", "Resources", "applet.icns")) > 10000)
            self.assertEqual(subprocess.run(["codesign", "-v", app]).returncode, 0)


if __name__ == "__main__":
    unittest.main()
