from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import tempfile
import time
import unittest
import uuid
from datetime import datetime
from pathlib import Path

import tests.helpers  # noqa: F401  (puts src on sys.path)
import doctor as d
import tj_download as t
import watch_downloads as w


def jwt(exp_offset):
    enc = lambda x: base64.urlsafe_b64encode(json.dumps(x).encode()).rstrip(b"=").decode()
    return f"{enc({'alg': 'HS256'})}.{enc({'exp': int(time.time()) + exp_offset})}.c2lnbmF0dXJl"


class DoctorTest(unittest.TestCase):
    """A healthy fake install, then one thing broken per test."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = os.path.realpath(self.tmp.name)
        self.app = os.path.join(root, "app")
        self.dl = os.path.join(root, "dl")
        os.makedirs(self.app)
        os.makedirs(self.dl)
        for s in d.SCRIPTS:
            Path(self.app, s).write_text("x")
        Path(self.app, "VERSION").write_text("v9.9.9\n")
        self.saved_w = {k: getattr(w, k) for k in
                        ("APP_DIR", "STATE_DIR", "STATE_FILE", "LOG_FILE", "CONFIG_PATH",
                         "PLIST_PATH", "DOWNLOADS")}
        self.saved_t = {k: getattr(t, k) for k in ("CONFIG_PATH", "KEYCHAIN_SERVICE")}
        self.saved_d = {k: getattr(d, k) for k in ("launchd_info", "which_tjlogs", "site_reachable")}
        w.APP_DIR = w.STATE_DIR = self.app
        w.STATE_FILE = os.path.join(self.app, "processed.json")
        w.LOG_FILE = os.path.join(self.app, "watcher.log")
        w.CONFIG_PATH = os.path.join(self.app, "config.json")
        w.PLIST_PATH = os.path.join(self.app, "agent.plist")
        w.DOWNLOADS = self.dl
        t.CONFIG_PATH = Path(w.CONFIG_PATH)
        t.KEYCHAIN_SERVICE = f"tjlogs-test-{uuid.uuid4().hex[:8]}"
        self.env = {k: os.environ.pop(k) for k in
                    ("TJ_TOKEN_TRIPJACK", "TJ_TOKEN_QA", "TJ_AUTH_TOKEN", "TJ_COOKIE",
                     "TJ_PASSWORD_QA") if k in os.environ}
        self.loaded = (True, 0)
        d.launchd_info = lambda: self.loaded
        d.which_tjlogs = lambda: os.path.join(self.app, "tjlogs")
        self.unreachable = ""
        d.site_reachable = lambda url: self.unreachable
        cfg = {**t.DEFAULT_CONFIG, "watcher": {**t.DEFAULT_CONFIG["watcher"], "folders": [self.dl]}}
        t.write_private_json(t.CONFIG_PATH, cfg)
        w.write_plist()
        Path(w.STATE_FILE).write_text("{}")
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        Path(w.LOG_FILE).write_text(f"{now}  ✅ TJS1.zip → 'TJS1 - Formatted Logs': 4 logs\n")

    def tearDown(self):
        for k, v in self.saved_w.items():
            setattr(w, k, v)
        for k, v in self.saved_t.items():
            setattr(t, k, v)
        for k, v in self.saved_d.items():
            setattr(d, k, v)
        os.environ.update(self.env)
        self.tmp.cleanup()

    def check(self, online=False):
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            r = d.run_checks(online)
            r.print()
        return r, buf.getvalue()

    def levels(self, r, level):
        return [text for _, lv, text, _ in r.items if lv == level]

    def test_healthy_setup_has_no_problems(self):
        r, out = self.check(online=True)
        self.assertEqual(self.levels(r, d.FAIL), [], out)
        self.assertEqual(self.levels(r, d.WARN), [], out)
        self.assertIn("Watcher is ON", out)
        self.assertIn("1 zip(s) formatted", out)

    def test_missing_watched_folder_is_a_problem(self):
        os.rmdir(self.dl)
        r, out = self.check()
        self.assertTrue(any("is missing" in x for x in self.levels(r, d.FAIL)), out)
        self.assertIn("tjlogs watch remove", out)

    def test_agent_watching_other_folders_is_flagged(self):
        other = os.path.join(os.path.dirname(self.dl), "other")
        os.makedirs(other)
        cfg = json.loads(t.CONFIG_PATH.read_text())
        cfg["watcher"]["folders"] = [self.dl, other]
        t.write_private_json(t.CONFIG_PATH, cfg)
        r, out = self.check()
        self.assertTrue(any("different folders" in x for x in self.levels(r, d.WARN)), out)

    def test_permission_error_in_log_points_to_full_disk_access(self):
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(w.LOG_FILE, "a") as f:
            f.write(f"{now}  ❌ Sorter failed (1/3) for TJS2.zip: [Errno 1] Operation not permitted\n")
        r, out = self.check()
        self.assertTrue(any("blocked" in x for x in self.levels(r, d.FAIL)), out)
        self.assertIn("Full Disk Access", out)
        self.assertTrue(any("TJS2.zip" in x for x in self.levels(r, d.WARN)), out)

    def test_old_log_lines_are_ignored(self):
        Path(w.LOG_FILE).write_text("2020-01-01 10:00:00  ❌ Sorter failed (1/3) for OLD.zip: boom\n")
        r, out = self.check()
        self.assertNotIn("OLD.zip", out)

    def test_broken_config_is_a_problem_but_watcher_still_checked(self):
        t.CONFIG_PATH.write_text("{not json")
        r, out = self.check()
        self.assertTrue(any("can't be read" in x for x in self.levels(r, d.FAIL)), out)
        self.assertIn("Watched folders", out)

    def test_config_readable_by_others_is_flagged(self):
        os.chmod(t.CONFIG_PATH, 0o644)
        r, out = self.check()
        self.assertTrue(any("other users" in x for x in self.levels(r, d.WARN)), out)

    def test_expired_token_warns_and_is_never_printed(self):
        token = jwt(-3600)
        os.environ["TJ_AUTH_TOKEN"] = token
        try:
            r, out = self.check()
        finally:
            del os.environ["TJ_AUTH_TOKEN"]
        self.assertTrue(any("EXPIRED" in x for x in self.levels(r, d.WARN)), out)
        self.assertNotIn(token, out)
        self.assertNotIn(token.split(".")[1], out)

    def test_qa_login_is_reported_and_password_never_printed(self):
        t.write_private_json(t.credentials_path(), {"qa": {"username": "user@example.com",
                                                           "password": ""}})
        r, out = self.check()
        self.assertTrue(any("no password" in x for x in self.levels(r, d.WARN)), out)
        os.environ["TJ_PASSWORD_QA"] = "s3cret-pass"
        self.addCleanup(os.environ.pop, "TJ_PASSWORD_QA", None)
        r, out = self.check()
        self.assertTrue(any("saved login for user@example.com" in x
                            for x in self.levels(r, d.OK)), out)
        self.assertNotIn("s3cret-pass", out)

    def test_watcher_off_and_failed_last_run(self):
        self.loaded = (False, None)
        r, out = self.check()
        self.assertTrue(any("OFF" in x for x in self.levels(r, d.WARN)), out)
        self.loaded = (True, 1)
        r, out = self.check()
        self.assertTrue(any("exited with code 1" in x for x in self.levels(r, d.WARN)), out)

    def test_missing_scripts_and_unreachable_site(self):
        os.remove(os.path.join(self.app, "doctor.py"))
        self.unreachable = "timed out"
        r, out = self.check(online=True)
        self.assertTrue(any("doctor.py" in x for x in self.levels(r, d.FAIL)), out)
        self.assertTrue(any("not reachable" in x for x in self.levels(r, d.WARN)), out)
        r, out = self.check(online=False)
        self.assertNotIn("not reachable", out)

    def test_broken_state_file(self):
        Path(w.STATE_FILE).write_text("[")
        r, out = self.check()
        self.assertTrue(any("is broken" in x for x in self.levels(r, d.FAIL)), out)

    def test_leftover_extract_folders_are_info(self):
        os.makedirs(os.path.join(self.dl, "TJS1 - Extracted"))
        r, out = self.check()
        self.assertTrue(any("Extracted" in x for x in self.levels(r, d.INFO)), out)
        self.assertEqual(self.levels(r, d.FAIL), [])


if __name__ == "__main__":
    unittest.main()
