#!/usr/bin/env python3
"""
tjlogs doctor - check that the log tools are set up and working.

Checks the install, Python, commands, config, tokens, sites, the watcher
(agent, folders, permissions, recent errors) and the watcher's state.
Read-only: it changes nothing, and prints a fix for each problem.

  tjlogs doctor             all checks
  tjlogs doctor --offline   skip the site reachability check

Exit code: 0 when nothing is broken (warnings allowed), 1 otherwise.
Tokens are never printed or sent anywhere; the site check sends no token.
"""

from __future__ import annotations

import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tj_download as t        # noqa: E402
import watch_downloads as w    # noqa: E402

OK, INFO, WARN, FAIL = "ok", "info", "warn", "fail"
ICON = {OK: "✔", INFO: "•", WARN: "⚠", FAIL: "❌"}
SCRIPTS = ("log_bucket_sorter.py", "watch_downloads.py", "tj_download.py",
           "doctor.py", "run-python", "tjlogs")
RECENT_DAYS = 7
SITE_TIMEOUT = 5


class Report:
    def __init__(self):
        self.items = []          # (section, level, text, fix)
        self.section = ""

    def start(self, section):
        self.section = section

    def add(self, level, text, fix=""):
        self.items.append((self.section, level, text, fix))

    def count(self, level):
        return sum(1 for i in self.items if i[1] == level)

    def print(self):
        current = None
        for section, level, text, fix in self.items:
            if section != current:
                print(f"\n{section}")
                current = section
            print(f"  {ICON[level]} {text}")
            if fix:
                for line in fix.splitlines():
                    print(f"      → {line}")
        print(f"\n{self.count(OK)} ok, {self.count(WARN)} warning(s), "
              f"{self.count(FAIL)} problem(s)")


# ── Small helpers (stubbed in tests) ──────────────────────────────────────────

def short(path) -> str:
    return w.short(str(path))


def app_dir() -> str:
    return w.APP_DIR


def reinstall_hint() -> str:
    src = read_text(os.path.join(app_dir(), "SOURCE"))
    if src and os.path.isfile(os.path.join(src, "install.sh")):
        return "tjlogs update"
    return "run install.sh from the latest LogSorter-Installer.zip"


def read_text(path) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def repo_version(src: str) -> str:
    r = subprocess.run(["git", "-C", src, "describe", "--tags", "--always", "--dirty"],
                       capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def which_tjlogs() -> str:
    return shutil.which("tjlogs") or ""


def launchd_info() -> tuple[bool, int | None]:
    """(loaded, last exit code) of the watcher agent."""
    r = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{w.LABEL}"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        return False, None
    m = re.search(r"last exit code = (-?\d+)", r.stdout)
    return True, int(m.group(1)) if m else None


def site_reachable(url: str) -> str:
    """'' when the site answers (any HTTP status), else the error. No token is sent."""
    req = urllib.request.Request(url, headers={"User-Agent": "tjlogs-doctor"}, method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=SITE_TIMEOUT, context=t.tls_context()):
            return ""
    except urllib.error.HTTPError:
        return ""          # it answered; auth or method errors are fine here
    except (urllib.error.URLError, OSError) as e:
        return str(getattr(e, "reason", e))


def recent_log_lines(path: str, days: int = RECENT_DAYS) -> list[str]:
    """Lines of watcher.log from the last `days` days (timestamped lines only)."""
    cutoff = datetime.now() - timedelta(days=days)
    out = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()[-2000:]
    except OSError:
        return []
    for ln in lines:
        m = re.match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", ln)
        if m and datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S") >= cutoff:
            out.append(ln.rstrip())
    return out


# ── Checks ───────────────────────────────────────────────────────────────────

def check_install(r: Report):
    r.start("Install")
    app = app_dir()
    missing = [s for s in SCRIPTS if not os.path.isfile(os.path.join(app, s))]
    version = read_text(os.path.join(app, "VERSION")) or "unknown"
    if missing:
        r.add(FAIL, f"Missing in {short(app)}: {', '.join(missing)}", reinstall_hint())
    else:
        r.add(OK, f"Scripts in {short(app)} (version {version})")
    src = read_text(os.path.join(app, "SOURCE"))
    if src:
        if not os.path.isdir(src):
            r.add(WARN, f"Source repo {short(src)} is gone; 'tjlogs update' won't work",
                  "reinstall from the repo's new location with: make install")
        else:
            repo = repo_version(src)
            if repo and repo != version:
                r.add(WARN, f"Repo {short(src)} is at {repo}, installed is {version}",
                      "tjlogs update")
    r.add(OK, f"Python {sys.version.split()[0]}: {sys.executable}")
    ca = t.ca_source()
    if ca == "python":
        r.add(OK, "HTTPS certificates: Python's own")
    elif ca == "none":
        r.add(FAIL, "No HTTPS certificates: downloads will fail with CERTIFICATE_VERIFY_FAILED",
              "run 'Install Certificates.command' in /Applications/Python 3.x/")
    else:
        r.add(OK, f"HTTPS certificates: macOS ({ca}); this Python has none of its own")
    found = which_tjlogs()
    want = os.path.realpath(os.path.join(app, "tjlogs"))
    if not found:
        r.add(WARN, "'tjlogs' is not on PATH in this shell", reinstall_hint())
    elif os.path.realpath(found) != want:
        r.add(WARN, f"'tjlogs' on PATH is {found}, not the installed one ({short(want)})",
              f"remove {found}, then {reinstall_hint()}")
    else:
        r.add(OK, f"Command: {found}")


def check_config(r: Report) -> dict | None:
    r.start("Config")
    path = t.CONFIG_PATH
    if not path.exists():
        r.add(WARN, f"No config file at {short(path)}; built-in defaults are used",
              reinstall_hint())
        return t.load_config()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("top level is not an object")
    except (OSError, ValueError) as e:
        r.add(FAIL, f"{short(path)} can't be read: {e}",
              f"fix the JSON in {short(path)}, or move it away and {reinstall_hint()}")
        return None
    r.add(OK, f"{short(path)} is valid")
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        r.add(WARN, f"{short(path)} can be read by other users (mode {mode:o})",
              f"chmod 600 {short(path)}")
    missing = [k for k in t.DEFAULT_CONFIG if k not in raw]
    missing += [f"watcher.{k}" for k in t.DEFAULT_CONFIG["watcher"]
                if k not in (raw.get("watcher") or {})]
    if missing:
        r.add(INFO, f"Settings not in the file (defaults used): {', '.join(missing)}",
              f"{reinstall_hint()} adds them, keeping yours")
    return t.load_config()


def check_tokens(r: Report, cfg: dict):
    r.start("Tokens")
    store = "Keychain" if t.use_keychain(cfg) else "config file"
    warn_minutes = float(cfg.get("expiry_warn_minutes", 15))
    for site in cfg["sites"]:
        env = next((n for n in (f"TJ_TOKEN_{site.upper()}", "TJ_AUTH_TOKEN", "TJ_COOKIE")
                    if os.environ.get(n, "").strip()), "")
        if env == "TJ_COOKIE":
            r.add(INFO, f"{site}: cookie from env TJ_COOKIE (expiry not checked)")
            continue
        token = os.environ[env].strip() if env else t.stored_token(cfg, site)
        source = f"env {env}" if env else store
        creds = None if env else t.login_credentials(cfg, site)
        if creds:
            r.add(OK, f"{site}: saved login for {creds[0]}; a new token is fetched when needed"
                  + (f" (stored token {t.expiry_text(token)})" if token else ""))
            continue
        if t.login_settings(cfg, site) and t.login_username(site) and not env:
            r.add(WARN, f"{site}: login username set but no password",
                  f"add the password in {t.credentials_path()}, or run: tjlogs login")
        if not token:
            r.add(INFO, f"{site}: no stored token; you'll be asked for one (or use -c)",
                  f"copy a token, then: tjlogs token {site}")
            continue
        token = re.sub(r"(?i)^bearer\s+", "", token)
        exp = t.token_expiry(token)
        text = f"{site}: token from {source}, {t.expiry_text(token)}"
        if exp is None:
            r.add(INFO, text)
            continue
        left = (exp - datetime.now(timezone.utc)).total_seconds()
        fix = ("tjlogs login (then new tokens come by themselves), or copy a fresh token: "
               f"tjlogs token {site}") if t.login_settings(cfg, site) else \
            f"copy a fresh token, then: tjlogs token {site}"
        if left <= 0:
            r.add(WARN, text, fix)
        elif left < warn_minutes * 60:
            r.add(WARN, text, "a long run may fail partway; copy a fresh token soon")
        else:
            r.add(OK, text)


def check_sites(r: Report, cfg: dict):
    r.start("Sites (no token sent)")
    for site, scfg in cfg["sites"].items():
        url = str(scfg.get("base_url", "")).rstrip("/")
        if not url.startswith(("https://", "http://")):
            r.add(FAIL, f"{site}: base_url {url!r} is not a web address",
                  f"fix sites.{site}.base_url in {short(t.CONFIG_PATH)}")
            continue
        err = site_reachable(url + "/")
        if err:
            r.add(WARN, f"{site}: {url} not reachable ({err})",
                  "check the network or VPN; downloads from this site will fail")
        else:
            r.add(OK, f"{site}: {url} reachable")


def check_watcher(r: Report):
    r.start("Watcher")
    conf = w.load_watch_config()
    folders = conf["folders"]
    loaded, last_exit = launchd_info()
    plist = None
    if not os.path.isfile(w.PLIST_PATH):
        r.add(FAIL, f"No agent at {short(w.PLIST_PATH)}", reinstall_hint())
    else:
        try:
            with open(w.PLIST_PATH, "rb") as f:
                plist = plistlib.load(f)
        except Exception as e:
            r.add(FAIL, f"Agent {short(w.PLIST_PATH)} is broken: {e}", reinstall_hint())
    if plist is not None:
        args = plist.get("ProgramArguments") or []
        gone = [a for a in args[1:] if a.startswith("/") and not os.path.exists(a)]
        if gone:
            r.add(FAIL, f"Agent runs files that don't exist: {', '.join(map(short, gone))}",
                  reinstall_hint())
        watched = [os.path.realpath(p) for p in plist.get("WatchPaths") or []]
        if sorted(watched) != sorted(folders):
            r.add(WARN, "Agent watches different folders than the config "
                        f"({', '.join(map(short, watched)) or 'none'})",
                  "tjlogs update (or run 'tjlogs watch add DIR' again)")
        else:
            r.add(OK, f"Agent set up for {len(folders)} folder(s)")
    if loaded:
        r.add(OK, "Watcher is ON")
        if last_exit not in (None, 0):
            err = read_text(os.path.join(w.STATE_DIR, "launchd.err.log")).splitlines()[-1:]
            r.add(WARN, f"Last watcher run exited with code {last_exit}"
                        + (f": {err[0][:120]}" if err else ""),
                  "see: tjlogs watch log")
    else:
        r.add(WARN, "Watcher is OFF: browser downloads are not formatted", "tjlogs watch on")

    if os.path.isdir(w.notifier_app()):
        r.add(OK, "Notifications: Log Sorter.app (icon); test with: tjlogs watch notify")
    else:
        r.add(INFO, "Notifications: plain style, without the Log Sorter icon",
              f"{reinstall_hint()} builds Log Sorter.app")
    r.start("Watched folders")
    for folder in folders:
        if not os.path.isdir(folder):
            r.add(FAIL, f"{short(folder)} is missing",
                  f"tjlogs watch remove '{short(folder)}'  (or create it again)")
            continue
        try:
            names = os.listdir(folder)
        except OSError as e:
            r.add(FAIL, f"{short(folder)} can't be read: {e.strerror}",
                  "give Python Full Disk Access (see the Permissions check)")
            continue
        leftovers = [n for n in names if n.endswith(" - Extracted")]
        r.add(OK, f"{short(folder)}")
        if leftovers:
            r.add(INFO, f"{len(leftovers)} old '… - Extracted' folder(s) in {short(folder)}; "
                        f"no longer needed",
                  "delete them in Finder if you don't use them")


def check_activity(r: Report):
    r.start("Recent watcher activity (last 7 days)")
    lines = recent_log_lines(w.LOG_FILE)
    denied = [ln for ln in lines if "Operation not permitted" in ln]
    err_tail = read_text(os.path.join(w.STATE_DIR, "launchd.err.log")).splitlines()
    denied += [ln for ln in err_tail[-50:] if "Operation not permitted" in ln]
    if denied:
        r.add(FAIL, "macOS blocked the watcher from reading a folder (Operation not permitted)",
              "System Settings > Privacy & Security > Full Disk Access: add the Python\n"
              "shown in the Install section, then: tjlogs watch off && tjlogs watch on")
    done = [ln for ln in lines if "✅" in ln]
    failed = [ln for ln in lines if "❌" in ln or "⛔" in ln]
    if done:
        r.add(OK, f"{len(done)} zip(s) formatted; last: {done[-1][:19]}")
    elif not denied:
        r.add(INFO, "No zips formatted by the watcher in this period")
    if failed:
        names = sorted({m.group(1) for ln in failed
                        if (m := re.search(r"for (.+?\.zip)", ln))})
        r.add(WARN, f"{len(failed)} failure(s)" + (f": {', '.join(names[:5])}" if names else ""),
              "details: tjlogs watch log")

    r.start("Watcher state")
    path = w.STATE_FILE
    if not os.path.exists(path):
        r.add(INFO, f"No {short(path)} yet (created on the first run)")
        return
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
        if not isinstance(state, dict):
            raise ValueError("top level is not an object")
    except (OSError, ValueError) as e:
        r.add(FAIL, f"{short(path)} is broken: {e}",
              f"move it away; the watcher then formats only new downloads after: "
              f"{app_dir()}/run-python {app_dir()}/watch_downloads.py --init")
        return
    tracked = sum(1 for k in state if k.startswith("/"))
    r.add(OK, f"{short(path)}: {tracked} zip(s) tracked")


def run_checks(online: bool = True) -> Report:
    r = Report()
    check_install(r)
    cfg = check_config(r)
    if cfg is not None:
        check_tokens(r, cfg)
        if online:
            check_sites(r, cfg)
    check_watcher(r)
    check_activity(r)
    return r


def main() -> int:
    online = "--offline" not in sys.argv
    print(f"tjlogs doctor ({read_text(os.path.join(app_dir(), 'VERSION')) or 'unknown version'})")
    r = run_checks(online)
    r.print()
    return 1 if r.count(FAIL) else 0


if __name__ == "__main__":
    sys.exit(main())
