from __future__ import annotations

import base64
import contextlib
import csv
import io
import json
import os
import stat
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

from tests.helpers import FakeProbeServer, make_log_zip

import tj_download as t

GOOD = "GOODtoken_abcdefghijklmnop1234"
ON_MAC = t.keychain_available()


def jwt(exp_offset):
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    payload = {"sub": "u"} if exp_offset is None else {"sub": "u", "exp": int(time.time()) + exp_offset}
    return f"{enc({'alg': 'HS256'})}.{enc(payload)}.c2lnbmF0dXJlX3h4eHg"


class DownloaderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        zip_body = Path(make_log_zip(str(self.d / "sample.zip"))).read_bytes()
        self.server = FakeProbeServer(zip_body, GOOD)
        self.out = self.d / "out"
        # Isolate config, Keychain entries and environment from the real ones.
        self.patches = {"CONFIG_PATH": self.d / "config.json",
                        "KEYCHAIN_SERVICE": f"tjlogs-test-{uuid.uuid4().hex[:8]}"}
        self.saved = {k: getattr(t, k) for k in self.patches}
        for k, v in self.patches.items():
            setattr(t, k, v)
        self.env = {k: os.environ.pop(k) for k in
                    ("TJ_TOKEN_TRIPJACK", "TJ_TOKEN_QA", "TJ_AUTH_TOKEN", "TJ_COOKIE",
                     "TJ_PASSWORD_QA", "TJ_PASSWORD_TRIPJACK") if k in os.environ}
        self.clip = ""
        self.saved_clip = t.clipboard_text
        t.clipboard_text = lambda: self.clip
        self.write_config()

    def tearDown(self):
        if ON_MAC:
            for site in ("tripjack", "qa"):
                t.kc_delete(site)
        t.clipboard_text = self.saved_clip
        for k, v in self.saved.items():
            setattr(t, k, v)
        os.environ.update(self.env)
        self.server.close()
        self.tmp.cleanup()

    def write_config(self, **extra):
        cfg = {**t.DEFAULT_CONFIG, "out_dir": str(self.out), **extra}
        cfg["sites"] = {s: {"base_url": self.server.url, "auth": "bearer", "token": ""}
                        for s in ("tripjack", "qa")}
        cfg["sites"]["qa"]["login"] = {"path": "/xms/v1/backend"}
        user, password = cfg.pop("qa_user", ""), cfg.pop("qa_password", "")
        t.write_private_json(t.credentials_path(), {"qa": {"username": user, "password": password}})
        t.write_private_json(t.CONFIG_PATH, cfg)

    def run_main(self, *argv, clip=""):
        self.clip = clip
        t.stop.clear()
        self.server.hits.clear()
        sys.argv = ["tj_download.py", *argv]
        buf = io.StringIO()
        code = 0
        with contextlib.redirect_stdout(buf):
            try:
                t.main()
            except SystemExit as e:
                code = e.code
        return code, buf.getvalue()

    def summary(self):
        with open(self.out / "_summary.csv", newline="") as fh:
            return {r["key"]: r for r in csv.DictReader(fh)}

    def summary_rows(self):
        with open(self.out / "_summary.csv", newline="") as fh:
            return list(csv.DictReader(fh))

    def stored(self, site="tripjack"):
        return t.stored_token(t.load_config(), site)

    # ── auth and token storage ────────────────────────────────────────────────

    def test_good_clipboard_token_downloads_formats_and_is_saved(self):
        code, out = self.run_main("-c", "K1", "K2", clip="Bearer " + GOOD)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.stored(), GOOD)
        rows = self.summary()
        self.assertEqual({rows[k]["format"] for k in ("K1", "K2")}, {"ok"})
        self.assertTrue((self.out / "K1 - Formatted Logs" / "Java Backend Logs").is_dir())

    def test_rejected_token_stops_after_one_request_and_is_not_saved(self):
        code, out = self.run_main("-c", "K1", "K2", clip="BADtoken_abcdefghijklmnop1234")
        self.assertEqual(code, 1)
        self.assertEqual(self.server.hits, ["K1"])
        self.assertEqual(self.stored(), "")

    def test_saved_token_is_reused_and_env_wins(self):
        self.run_main("-c", "K1", clip=GOOD)
        code, out = self.run_main("K2")
        self.assertEqual(code, 0, out)
        os.environ["TJ_TOKEN_TRIPJACK"] = "ENVtoken_wrong_abcdefghijk"
        try:
            code, out = self.run_main("K3")
        finally:
            del os.environ["TJ_TOKEN_TRIPJACK"]
        self.assertEqual(code, 1)
        self.assertIn("env TJ_TOKEN_TRIPJACK", out)

    def test_sites_keep_separate_tokens(self):
        self.run_main("--qa", "-c", "K1", clip=GOOD)
        self.assertEqual(self.stored("qa"), GOOD)
        self.assertEqual(self.stored("tripjack"), "")

    def test_clipboard_without_token_is_refused(self):
        code, _ = self.run_main("-c", "K1", clip="hello world")
        self.assertIn("doesn't hold a token", str(code))
        self.assertEqual(self.server.hits, [])

    # ── --delete-zip ──────────────────────────────────────────────────────────

    def test_delete_zip_removes_zip_after_format_and_skips_on_rerun(self):
        code, out = self.run_main("-c", "K1", "K2", "--delete-zip", clip=GOOD)
        self.assertEqual(code, 0, out)
        for k in ("K1", "K2"):
            self.assertFalse((self.out / f"{k}.zip").exists())
            self.assertTrue((self.out / f"{k} - Formatted Logs" / "Java Backend Logs").is_dir())
        self.assertIn("K1.zip deleted", self.summary()["K1"]["format_detail"])
        code, out = self.run_main("K1", "--delete-zip")
        self.assertEqual((code, self.server.hits), (0, []), out)
        self.assertEqual(self.summary()["K1"]["download"], "skipped")

    def test_delete_zip_keeps_zip_when_format_fails(self):
        failing = self.d / "failing_sorter.py"
        failing.write_text("import sys; print('boom'); sys.exit(1)\n")
        saved, t.SORTER = t.SORTER, failing
        self.addCleanup(setattr, t, "SORTER", saved)
        code, out = self.run_main("-c", "K1", "--delete-zip", clip=GOOD)
        self.assertEqual(self.summary()["K1"]["format"], "failed", out)
        self.assertTrue((self.out / "K1.zip").exists())

    def test_without_delete_zip_zips_are_kept(self):
        code, out = self.run_main("-c", "K1", clip=GOOD)
        self.assertTrue((self.out / "K1.zip").exists())

    def test_delete_zip_needs_formatting(self):
        code, _ = self.run_main("-c", "K1", "--delete-zip", "--no-format", clip=GOOD)
        self.assertIn("needs formatting on", str(code))
        self.assertEqual(self.server.hits, [])

    # ── qa login (username + password) ─────────────────────────────────────────

    def use_login(self, password=None):
        self.write_config(qa_user=self.server.login_user,
                          qa_password=password or self.server.login_password)

    def test_qa_logs_in_when_no_token_is_stored(self):
        self.use_login()
        code, out = self.run_main("--qa", "K1")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.server.logins), 1)
        login = self.server.logins[0]
        self.assertEqual(login["path"], "/xms/v1/backend")
        self.assertEqual(login["body"], {"username": self.server.login_user,
                                         "password": self.server.login_password, "apiName": "login"})
        self.assertEqual(login["channelType"], "DESKTOP")
        self.assertIn("from login", out)
        self.assertNotIn(self.server.login_password, out)
        self.assertEqual(self.stored("qa"), GOOD)
        self.assertEqual(self.stored("tripjack"), "")

    def test_qa_reuses_a_fresh_token_and_logs_in_again_when_it_expires(self):
        self.use_login()
        fresh, old = jwt(3600), jwt(-60)
        self.server.good_token = self.server.login_token = fresh
        t.save_token("qa", fresh)
        code, out = self.run_main("--qa", "K1")
        self.assertEqual((code, self.server.logins), (0, []), out)
        t.save_token("qa", old)
        code, out = self.run_main("--qa", "K2")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.server.logins), 1)
        self.assertEqual(self.stored("qa"), fresh)

    def test_force_login_and_clipboard_skip_or_force_the_login(self):
        self.use_login()
        t.save_token("qa", GOOD)
        code, out = self.run_main("--qa", "--login", "K1")
        self.assertEqual((code, len(self.server.logins)), (0, 1), out)
        code, out = self.run_main("--qa", "-c", "K2", clip=GOOD)
        self.assertEqual((code, len(self.server.logins)), (0, 1), out)

    def test_wrong_password_stops_before_any_download(self):
        self.use_login(password="wrong")
        code, out = self.run_main("--qa", "K1")
        self.assertIn("Login to qa as user@example.com failed", str(code))
        self.assertIn("Invalid username or password", str(code))
        self.assertNotIn("wrong", str(code) + out)
        self.assertEqual(self.server.hits, [])

    def test_tripjack_never_logs_in_even_with_a_login_entry(self):
        self.use_login()
        cfg = t.load_config()
        cfg["sites"]["tripjack"]["login"] = dict(cfg["sites"]["qa"]["login"])
        t.write_private_json(t.CONFIG_PATH, cfg)
        creds = t.load_credentials()
        creds["tripjack"] = dict(creds["qa"])
        t.write_private_json(t.credentials_path(), creds)
        code, out = self.run_main("-c", "K1", clip=GOOD)
        self.assertEqual((code, self.server.logins), (0, []), out)
        self.assertIsNone(t.login_credentials(t.load_config(), "tripjack"))
        code, _ = self.run_main("--setup-login")
        self.assertIn("only for: qa", str(code))

    def test_env_password_overrides_config_and_show_config_hides_it(self):
        self.use_login(password="wrong-in-file")
        os.environ["TJ_PASSWORD_QA"] = self.server.login_password
        self.addCleanup(os.environ.pop, "TJ_PASSWORD_QA", None)
        code, out = self.run_main("--qa", "K1")
        self.assertEqual(code, 0, out)
        code, out = self.run_main("--show-config")
        self.assertIn("password set (hidden)", out)
        self.assertNotIn("wrong-in-file", out)

    def test_credentials_in_old_config_move_to_credentials_file(self):
        t.credentials_path().unlink()
        raw = json.loads(t.CONFIG_PATH.read_text())
        raw["sites"]["qa"]["login"].update(username=self.server.login_user,
                                           password=self.server.login_password)
        t.write_private_json(t.CONFIG_PATH, raw)
        with contextlib.redirect_stdout(io.StringIO()):
            cfg = t.load_config()
        self.assertNotIn("password", t.CONFIG_PATH.read_text())
        self.assertNotIn("username", json.loads(t.CONFIG_PATH.read_text())["sites"]["qa"]["login"])
        self.assertEqual(t.login_credentials(cfg, "qa"),
                         (self.server.login_user, self.server.login_password))
        code, out = self.run_main("--qa", "K1")
        self.assertEqual((code, len(self.server.logins)), (0, 1), out)

    def test_credentials_file_is_ignored_by_git(self):
        root = Path(__file__).resolve().parent.parent
        self.assertIn("credentials.json", (root / ".gitignore").read_text().split())

    def test_old_config_gets_qa_login_settings(self):
        raw = json.loads(t.CONFIG_PATH.read_text())
        raw["sites"]["qa"].pop("login")
        t.write_private_json(t.CONFIG_PATH, raw)
        self.assertEqual(t.load_config()["sites"]["qa"]["login"]["path"], "/xms/v1/backend")
        self.assertNotIn("login", t.load_config()["sites"]["tripjack"])

    def test_setup_login_saves_to_credentials_file_only_after_it_works(self):
        import builtins, getpass
        answers = {"input": self.server.login_user, "pw": "wrong"}
        saved_input, saved_getpass = builtins.input, getpass.getpass
        builtins.input = lambda *_: answers["input"]
        getpass.getpass = lambda *_: answers["pw"]
        self.addCleanup(setattr, builtins, "input", saved_input)
        self.addCleanup(setattr, getpass, "getpass", saved_getpass)
        code, _ = self.run_main("--qa", "--setup-login")
        self.assertIn("nothing saved", str(code))
        self.assertIsNone(t.login_credentials(t.load_config(), "qa"))
        answers["pw"] = self.server.login_password
        code, out = self.run_main("--qa", "--setup-login")
        self.assertEqual(code, 0, out)
        self.assertEqual(t.login_credentials(t.load_config(), "qa"),
                         (self.server.login_user, self.server.login_password))
        self.assertEqual(stat.S_IMODE(t.credentials_path().stat().st_mode), 0o600)
        self.assertNotIn(self.server.login_password, t.CONFIG_PATH.read_text())
        self.assertEqual(self.stored("qa"), GOOD)
        code, out = self.run_main("--qa", "--clear-login")
        self.assertIn("removed", out)
        self.assertIsNone(t.login_credentials(t.load_config(), "qa"))
        self.assertEqual(t.login_username("qa"), self.server.login_user)

    @unittest.skipUnless(ON_MAC, "macOS Keychain")
    def test_keychain_store_and_migration_from_file(self):
        cfg = t.load_config()
        cfg["sites"]["tripjack"]["token"] = GOOD
        t.write_private_json(t.CONFIG_PATH, cfg)
        code, out = self.run_main("K1")
        self.assertEqual(code, 0, out)
        self.assertIn("Moved token", out)
        self.assertEqual(t.kc_get("tripjack"), GOOD)
        self.assertEqual(json.loads(t.CONFIG_PATH.read_text())["sites"]["tripjack"]["token"], "")

    def test_file_store_is_owner_only(self):
        self.write_config(token_store="file")
        self.run_main("-c", "K1", clip=GOOD)
        self.assertEqual(json.loads(t.CONFIG_PATH.read_text())["sites"]["tripjack"]["token"], GOOD)
        self.assertEqual(stat.S_IMODE(t.CONFIG_PATH.stat().st_mode), 0o600)

    def test_init_config_adds_missing_settings_and_keeps_existing(self):
        t.write_private_json(t.CONFIG_PATH, {"default_site": "qa", "sites": {
            "tripjack": {"base_url": self.server.url, "token": ""}}})
        code, _ = self.run_main("--init-config")
        self.assertEqual(code, 0)
        cfg = json.loads(t.CONFIG_PATH.read_text())
        self.assertEqual(cfg["default_site"], "qa")
        self.assertIn("watcher", cfg)
        self.assertIn("qa", cfg["sites"])

    # ── responses ─────────────────────────────────────────────────────────────

    def test_json_error_with_http_200_is_a_failure_and_token_not_saved(self):
        self.server.routes["ERR"] = (200, "application/json", b'{"status":"error","message":"No logs"}')
        code, out = self.run_main("-c", "ERR", clip=GOOD)
        self.assertEqual(code, 1)
        self.assertEqual(self.summary()["ERR"]["download"], "failed")
        self.assertIn("not a zip", self.summary()["ERR"]["detail"])
        self.assertEqual(self.stored(), "")

    def test_existing_zip_is_skipped_but_stale_json_is_not(self):
        self.run_main("-c", "K1", clip=GOOD)
        self.out.joinpath("K2.json").write_text("{}")
        code, out = self.run_main("K1", "K2")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.server.hits, ["K2"])

    # ── expiry ────────────────────────────────────────────────────────────────

    def test_expired_jwt_stops_before_any_request(self):
        self.server.good_token = jwt(-3600)
        code, _ = self.run_main("-c", "K1", clip=self.server.good_token)
        self.assertIn("expired", str(code))
        self.assertEqual(self.server.hits, [])

    def test_expired_jwt_with_ignore_expiry_is_tried(self):
        self.server.good_token = jwt(-3600)
        code, _ = self.run_main("-c", "K1", "--ignore-expiry", clip=self.server.good_token)
        self.assertEqual(self.server.hits, ["K1"])

    def test_soon_expiring_jwt_warns_and_continues(self):
        self.server.good_token = jwt(300)
        code, out = self.run_main("-c", "K1", clip=self.server.good_token)
        self.assertEqual(code, 0, out)
        self.assertIn("expires in", out)
        self.assertIn("⚠", out)

    def test_non_jwt_token_has_unknown_expiry(self):
        code, out = self.run_main("-c", "K1", clip=GOOD)
        self.assertIn("expiry unknown", out)

    # ── retry-failed ──────────────────────────────────────────────────────────

    def test_retry_failed_redoes_only_failed_keys(self):
        self.server.routes["MISS"] = (404, "text/plain", b"")
        self.run_main("-c", "OK1", "MISS", clip=GOOD)
        del self.server.routes["MISS"]
        code, out = self.run_main("--retry-failed")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.server.hits, ["MISS"])
        self.assertEqual({r["download"] for r in self.summary().values()}, {"ok"})
        code, out = self.run_main("--retry-failed")
        self.assertIn("Nothing to retry", out)

    def test_retry_failed_with_mixed_sites_retries_each_site(self):
        # A run where every key 404s proves nothing about the token, so it is
        # not saved; use the environment for the token here. Each site is
        # retried in a child process, so it gets the test config through env.
        extra = {"TJ_AUTH_TOKEN": GOOD, "TJLOGS_CONFIG": str(t.CONFIG_PATH),
                 "TJLOGS_KEYCHAIN_SERVICE": t.KEYCHAIN_SERVICE}
        os.environ.update(extra)
        try:
            self.server.routes["MISS1"] = self.server.routes["MISS2"] = (404, "text/plain", b"")
            self.run_main("MISS1")
            self.run_main("--qa", "MISS2")
            code, _ = self.run_main("-c", "--retry-failed", clip=GOOD)
            self.assertIn("one site at a time", str(code))
            self.server.routes.clear()
            code, out = self.run_main("--retry-failed")
            self.assertEqual(code, 0, out)
            self.assertIn("retrying each in turn: qa, tripjack", out)
            self.assertEqual(sorted(self.server.hits), ["MISS1", "MISS2"])
            self.assertEqual({r["download"] for r in self.summary_rows()}, {"ok"})
        finally:
            for k in extra:
                del os.environ[k]

    # ── same key on both sites (#14) ──────────────────────────────────────────

    def test_same_key_on_both_sites_keeps_both(self):
        self.run_main("-c", "K1", clip=GOOD)
        t.save_token("qa", GOOD)
        code, out = self.run_main("--qa", "K1")
        self.assertEqual(code, 0, out)
        self.assertIn("saving as 'KEY (qa)'", out)
        self.assertTrue((self.out / "K1.zip").exists())
        self.assertTrue((self.out / "K1 (qa).zip").exists())
        self.assertTrue((self.out / "K1 (qa) - Formatted Logs").is_dir())
        rows = {(r["key"], r["site"]): r for r in self.summary_rows()}
        self.assertEqual(set(rows), {("K1", "tripjack"), ("K1", "qa")})
        self.assertEqual(rows[("K1", "qa")]["file"], "K1 (qa)")
        # Running qa again finds its own files, not tripjack's.
        code, out = self.run_main("--qa", "K1")
        self.assertIn("already have K1 (qa).zip", out)
        self.assertEqual(self.server.hits, [])

    # ── rate limits (#16) and progress counter (#15) ─────────────────────────

    def test_retry_after_header_values(self):
        from datetime import datetime, timezone
        from email.utils import format_datetime
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        later = format_datetime(datetime(2026, 1, 1, 0, 0, 30, tzinfo=timezone.utc), usegmt=True)
        self.assertEqual(t.retry_after({"Retry-After": "7"}), 7)
        self.assertEqual(t.retry_after({"Retry-After": later}, now=now), 30)
        self.assertEqual(t.retry_after({"Retry-After": "99999"}), t.MAX_RETRY_AFTER)
        self.assertIsNone(t.retry_after({"Retry-After": "soon"}))
        self.assertIsNone(t.retry_after({}))

    def test_429_waits_as_long_as_the_server_asks(self):
        self.server.queue["SLOW"] = [(429, "text/plain", b"", {"Retry-After": "1"})]
        slept = []
        saved = t.time.sleep
        t.time.sleep = slept.append
        try:
            code, out = self.run_main("-c", "SLOW", clip=GOOD)
        finally:
            t.time.sleep = saved
        self.assertEqual(code, 0, out)
        self.assertIn("rate limited (HTTP 429), waiting 1s", out)
        self.assertEqual(slept, [1.0])
        self.assertEqual(self.server.hits, ["SLOW", "SLOW"])

    def test_progress_counter_never_repeats(self):
        keys = [f"P{i}" for i in range(20)]
        code, out = self.run_main("-c", "-w", "8", "--no-format", *keys, clip=GOOD)
        self.assertEqual(code, 0, out)
        import re
        nums = [int(n) for n in re.findall(r"\[(\d+)/20\]", out)]
        self.assertEqual(sorted(nums), list(range(1, 21)))

    def test_https_uses_certificates_even_without_pythons_own(self):
        import ssl
        ctx = t.tls_context()
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)
        if t.ca_source() != "none":
            self.assertGreater(ctx.cert_store_stats()["x509_ca"], 0)

    def test_relative_output_folder_downloads_and_formats(self):
        # The default out_dir is "./logs": relative to where tjlogs is run.
        self.write_config(out_dir="./logs")
        cwd = os.getcwd()
        os.chdir(self.d)
        try:
            code, out = self.run_main("-c", "REL1", clip=GOOD)
        finally:
            os.chdir(cwd)
        self.assertEqual(code, 0, out)
        self.assertIn("format ok", out)
        self.assertTrue((self.d / "logs" / "REL1.zip").is_file())
        self.assertTrue((self.d / "logs" / "REL1 - Formatted Logs" / "Java Backend Logs").is_dir())
        self.assertFalse((self.d / "logs" / "logs").exists())

    # ── parallel runs (#7) ───────────────────────────────────────────────────

    def test_parallel_record_run_loses_nothing(self):
        import threading
        saved = t.MAX_RUNS
        t.MAX_RUNS = 1000
        try:
            def worker(n):
                for i in range(50):
                    t.record_run({"out": f"/x/{n}/{i}", "time": "", "site": "tripjack"})
            threads = [threading.Thread(target=worker, args=(n,)) for n in range(2)]
            for th in threads:
                th.start()
            for th in threads:
                th.join()
            self.assertEqual(len(t.load_runs()), 100)
        finally:
            t.MAX_RUNS = saved

    def test_two_runs_into_one_folder_keep_all_summary_rows(self):
        import subprocess
        env = {**os.environ, "TJ_AUTH_TOKEN": GOOD, "TJLOGS_CONFIG": str(t.CONFIG_PATH),
               "TJLOGS_KEYCHAIN_SERVICE": t.KEYCHAIN_SERVICE}
        script = str(Path(t.__file__).resolve())
        procs = [subprocess.Popen([sys.executable, script, "--no-format",
                                   *[f"{p}{i}" for i in range(10)]],
                                  env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                 for p in ("A", "B")]
        for proc in procs:
            self.assertEqual(proc.wait(timeout=60), 0)
        self.assertEqual(len(self.summary_rows()), 20)
        self.assertFalse(list(self.out.glob("*.tmp")))

    # ── run history (#8) ──────────────────────────────────────────────────────

    def test_runs_are_recorded_newest_first_one_per_folder(self):
        a, b = self.d / "a", self.d / "b"
        self.run_main("-c", "K1", "-o", str(a), clip=GOOD)
        self.run_main("K2", "-o", str(b))
        self.run_main("K3", "-o", str(a))
        runs = t.load_runs()
        self.assertEqual([r["out"] for r in runs], [str(a.resolve()), str(b.resolve())])
        self.assertEqual(runs[0]["ok"], 2)  # K1 and K3 in folder a
        code, out = self.run_main("--list-runs")
        self.assertIn(" 1  ", out)
        self.assertIn("tripjack", out)

    def test_retry_failed_from_another_folder_uses_latest_run_with_failures(self):
        work = self.d / "ticket"
        self.server.routes["MISS"] = (404, "text/plain", b"")
        self.run_main("-c", "OK1", "MISS", "-o", str(work), clip=GOOD)
        del self.server.routes["MISS"]
        elsewhere = self.d / "elsewhere"
        elsewhere.mkdir()
        self.write_config()  # out_dir points at an empty folder
        cfg = json.loads(t.CONFIG_PATH.read_text())
        cfg["out_dir"] = str(elsewhere / "logs")
        t.write_private_json(t.CONFIG_PATH, cfg)
        code, out = self.run_main("--retry-failed")
        self.assertEqual(code, 0, out)
        self.assertIn("latest run with failures", out)
        self.assertEqual(self.server.hits, ["MISS"])
        self.assertTrue((work / "MISS.zip").exists())
        self.assertEqual(t.load_runs()[0]["failed"], 0)

    def test_run_n_picks_folder_and_site(self):
        a, b = self.d / "a", self.d / "b"
        self.server.routes["MISS"] = (404, "text/plain", b"")
        os.environ["TJ_AUTH_TOKEN"] = GOOD
        try:
            self.run_main("--qa", "MISS", "-o", str(a))
            self.run_main("OK1", "-o", str(b))
            del self.server.routes["MISS"]
            # Run 2 is folder a (qa); the current folder's summary has no failures.
            code, out = self.run_main("--retry-failed", "--run", "2")
        finally:
            del os.environ["TJ_AUTH_TOKEN"]
        self.assertEqual(code, 0, out)
        self.assertIn("Using run 2", out)
        self.assertIn("Site: qa", out)
        self.assertEqual(self.server.hits, ["MISS"])

    def test_nothing_to_retry_points_to_run_with_failures(self):
        a, b = self.d / "a", self.d / "b"
        self.server.routes["MISS"] = (404, "text/plain", b"")
        os.environ["TJ_AUTH_TOKEN"] = GOOD
        try:
            self.run_main("MISS", "-o", str(a))
            self.run_main("OK1", "-o", str(b))
            code, out = self.run_main("--retry-failed", "-o", str(b))
        finally:
            del os.environ["TJ_AUTH_TOKEN"]
        self.assertIn("Nothing to retry", out)
        self.assertIn("--retry-failed --run 2", out)

    def test_bad_run_number(self):
        code, _ = self.run_main("--retry-failed", "--run", "5")
        self.assertIn("No run 5", str(code))

    # ── keys from files ───────────────────────────────────────────────────────

    def test_keys_from_csv_column_any_case(self):
        p = self.d / "s.csv"
        p.write_text("﻿Booking ID;Booking Key\nB1; TJS1 \nB2;\nB3;TJS2\nB4;TJS1\n", encoding="utf-8")
        code, out = self.run_main("-c", "-f", str(p), "--column", "booking  KEY", clip=GOOD)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.server.hits, ["TJS1", "TJS2"])

    def test_csv_with_header_and_no_column_is_refused(self):
        p = self.d / "s.csv"
        p.write_text("Key,Status\nTJS1,ok\n")
        code, _ = self.run_main("-c", "-f", str(p), clip=GOOD)
        self.assertIn("--column", str(code))
        self.assertEqual(self.server.hits, [])

    def test_unknown_column_lists_columns(self):
        p = self.d / "s.csv"
        p.write_text("Key,Status\nTJS1,ok\n")
        code, _ = self.run_main("-f", str(p), "--column", "ticket")
        self.assertIn("'Key', 'Status'", str(code))


if __name__ == "__main__":
    unittest.main()
