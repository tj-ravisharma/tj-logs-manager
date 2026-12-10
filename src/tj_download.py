#!/usr/bin/env python3
"""Bulk-download probe logs ("Download All") and format them with log_bucket_sorter.py.

  tjlogs dl TJS11120000135982 TJ1101198030147     (tripjack.com, the default site)
  tjlogs dl --qa TJS11120000135982                  (qa.technogramsolutions.com)
  tjlogs dl -f keys.txt -c                          (keys from a file, token from clipboard)

Sites: tripjack, qa  (base URLs and auth type are set in the config file)

Token, first match wins:
  1. -c / --clipboard     the token you last copied. It is saved to the config file
                          once the site accepts it (Keychain or config file),
                          so later runs need no -c.
  2. environment          TJ_TOKEN_TRIPJACK / TJ_TOKEN_QA, else TJ_AUTH_TOKEN
                          (or TJ_COOKIE: a full Cookie header copied from the browser)
  3. auto-login          qa only, when credentials.json (next to config.json) has
                          a qa username and password: a new token is fetched when the
                          stored one is missing or expires within
                          "expiry_warn_minutes" (--login forces a new one)
  4. stored token         macOS Keychain (service "tjlogs", account = site) when
                          "token_store" is "keychain" (the default on macOS),
                          else sites.<site>.token in config.json (install folder)
  5. hidden prompt

Each zip is formatted right after it downloads, into "<key> - Formatted Logs".
Python 3.10+, no packages needed.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import csv
import email.utils
import getpass
import http.client
import json
import os
import re
import shutil
import ssl
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

APP_DIR = Path(__file__).resolve().parent
SORTER = APP_DIR / "log_bucket_sorter.py"
# Settings live next to the installed scripts (same folder as the watcher's).
CONFIG_PATH = Path(os.environ.get("TJLOGS_CONFIG",
                                  Path(os.environ.get("TJLOGS_HOME", APP_DIR)) / "config.json"))

KEYCHAIN_SERVICE = os.environ.get("TJLOGS_KEYCHAIN_SERVICE", "tjlogs")
SAFE_NAME_RE = re.compile(r"[A-Za-z0-9_-]+")

DEFAULT_CONFIG = {
    "default_site": "tripjack",
    "token_store": "keychain",          # "keychain" (macOS) or "file"
    "out_dir": "./logs",
    "workers": 3,
    "format": True,
    "expiry_warn_minutes": 15,          # warn when a JWT token expires sooner than this
    "safe_names": False,                # true: no : * ? " < > | in output names (Windows)
    # Downloads watcher: each site's "<host>/jsp/probe/downloadAll" is accepted
    # automatically; add other URL substrings to extra_url_patterns.
    "watcher": {
        "extra_url_patterns": [],
        "match_any_url": False,
        "name_fallback": True,
        "max_failures": 3,
        "folders": ["~/Downloads"],     # change with: tjlogs watch add|remove DIR
    },
    "sites": {
        "tripjack": {"base_url": "https://tripjack.com", "auth": "bearer", "token": ""},
        "qa": {"base_url": "https://qa.technogramsolutions.com", "auth": "bearer", "token": "",
               # Username/password login, qa only. The username and password go in
               # credentials.json (fill it in, or run: tjlogs login).
               "login": {"path": "/xms/v1/backend"}},
    },
}
# Headers the web app sends with its login call.
LOGIN_HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/plain, */*",
                 "channelType": "DESKTOP", "currEnv": "prod", "allowexternal": "true",
                 "whitelabel": ""}

KEY_RE = re.compile(r"[A-Za-z0-9_-]+")
TOKEN_RE = re.compile(r"[A-Za-z0-9._~+/=-]{20,}")
# Only these sites may log in with a username and password.
LOGIN_SITES = ("qa",)
CREDENTIALS_TEMPLATE = {"qa": {"username": "", "password": ""}}
stop = threading.Event()
print_lock = threading.Lock()


class AuthError(Exception):
    pass


class LoginError(Exception):
    pass


class SafeRedirect(urllib.request.HTTPRedirectHandler):
    """Re-send credentials only when a redirect stays on the same scheme and host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urlsplit(req.full_url)[:2] == urlsplit(newurl)[:2]:
            for name, value in req.unredirected_hdrs.items():
                if name in ("Cookie", "Authorization"):
                    new.add_unredirected_header(name, value)
        return new


SYSTEM_CA_FILE = "/etc/ssl/cert.pem"   # certificates that ship with macOS


def ca_source() -> str:
    """Where HTTPS certificates come from: 'python' or SYSTEM_CA_FILE.
    Python from python.org has none until its "Install Certificates.command"
    is run; macOS's own bundle is used then. Checks always stay on."""
    paths = ssl.get_default_verify_paths()
    if paths.cafile or paths.capath:
        return "python"
    return SYSTEM_CA_FILE if os.path.isfile(SYSTEM_CA_FILE) else "none"


def tls_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if ca_source() == SYSTEM_CA_FILE:
        ctx.load_verify_locations(cafile=SYSTEM_CA_FILE)
    return ctx


opener = urllib.request.build_opener(SafeRedirect, urllib.request.HTTPSHandler(context=tls_context()))


def say(msg):
    with print_lock:
        print(msg, flush=True)


# ── Config ───────────────────────────────────────────────────────────────────

try:
    import fcntl
except ImportError:  # Windows: no lock, same as before
    fcntl = None


@contextlib.contextmanager
def locked(path: Path):
    """Hold an exclusive lock on the hidden ".<name>.lock" while a file is read, changed
    and written back, so two runs at once don't lose each other's changes."""
    if fcntl is None:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name("." + path.name + ".lock"), "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def tmp_name(path: Path) -> Path:
    """A temporary file next to path, unique per process and thread."""
    return path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")


def write_private_json(path: Path, data: dict) -> None:
    """Write JSON readable only by the current user (mode 600), atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tmp_name(path)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        write_private_json(CONFIG_PATH, DEFAULT_CONFIG)
        print(f"Created config file: {CONFIG_PATH}")
    mode = stat.S_IMODE(CONFIG_PATH.stat().st_mode)
    if mode & 0o077:
        os.chmod(CONFIG_PATH, 0o600)
        print(f"⚠  {CONFIG_PATH} was readable by others; changed it to owner-only (600).")
    try:
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        sys.exit(f"Config file is not valid JSON ({CONFIG_PATH}): {e}")
    # Fill in anything missing from the defaults.
    merged = {**DEFAULT_CONFIG, **cfg}
    # Per site too, so new settings (like qa's "login") reach existing configs.
    sites = {**DEFAULT_CONFIG["sites"], **(cfg.get("sites") or {})}
    merged["sites"] = {s: {**DEFAULT_CONFIG["sites"].get(s, {}), **(v or {})}
                       for s, v in sites.items()}
    for s, scfg in merged["sites"].items():
        default_login = DEFAULT_CONFIG["sites"].get(s, {}).get("login")
        if default_login and isinstance(scfg.get("login"), dict):
            scfg["login"] = {**default_login, **scfg["login"]}
    merged["watcher"] = {**DEFAULT_CONFIG["watcher"], **(cfg.get("watcher") or {})}
    move_credentials_out_of_config(cfg, merged)
    return merged


# ── Credentials file (qa username + password) ────────────────────────────────

def credentials_path() -> Path:
    """credentials.json next to config.json (TJLOGS_CREDENTIALS overrides).
    Kept apart from the config so it can be left out of git and shared setups."""
    env = os.environ.get("TJLOGS_CREDENTIALS", "")
    return Path(env).expanduser() if env else CONFIG_PATH.parent / "credentials.json"


def load_credentials() -> dict:
    path = credentials_path()
    if not path.exists():
        write_private_json(path, CREDENTIALS_TEMPLATE)
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        os.chmod(path, 0o600)
        print(f"⚠  {path} was readable by others; changed it to owner-only (600).")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        sys.exit(f"Credentials file is not valid JSON ({path}): {e}")
    return data if isinstance(data, dict) else {}


def set_credentials(site: str, **values) -> None:
    """Update one site's entry in credentials.json, keeping the rest."""
    data = load_credentials()
    data[site] = {**CREDENTIALS_TEMPLATE.get(site, {}), **(data.get(site) or {}), **values}
    write_private_json(credentials_path(), data)


def move_credentials_out_of_config(raw: dict, merged: dict) -> None:
    """Older versions kept the qa username/password in config.json: move them."""
    moved = False
    for site in LOGIN_SITES:
        lc = ((raw.get("sites") or {}).get(site) or {}).get("login")
        if not isinstance(lc, dict) or not ({"username", "password"} & lc.keys()):
            continue
        values = {k: lc[k] for k in ("username", "password") if lc.get(k)}
        if values:
            have = load_credentials().get(site) or {}
            set_credentials(site, **{k: v for k, v in values.items() if not have.get(k)})
        for k in ("username", "password"):
            lc.pop(k, None)
            merged["sites"][site].get("login", {}).pop(k, None)
        moved = bool(values) or moved
        write_private_json(CONFIG_PATH, raw)
    if moved:
        print(f"🔐 Moved the qa username/password from config.json to {credentials_path()}.")


def mask(token: str) -> str:
    return f"{token[:4]}…{token[-4:]}" if len(token) > 12 else "…"


# ── Token expiry (JWT "exp" claim) ───────────────────────────────────────────

def token_expiry(token: str) -> datetime | None:
    """Expiry time of a JWT token, or None if the token is not a JWT with "exp".
    Only reads the payload; the signature is not checked (the site does that)."""
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
        exp = payload.get("exp") if isinstance(payload, dict) else None
        if isinstance(exp, (int, float)) and not isinstance(exp, bool):
            return datetime.fromtimestamp(exp, tz=timezone.utc)
    except (ValueError, OverflowError, OSError):
        pass
    return None


def human_span(seconds: float) -> str:
    seconds = int(abs(seconds))
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m}m"
    return f"{m}m" if m else f"{seconds}s"


def expiry_text(token: str) -> str:
    """Short text for display: 'expires in 3h 5m (07 Dec 18:40)' etc."""
    exp = token_expiry(token)
    if exp is None:
        return "expiry unknown (not a JWT)"
    left = (exp - datetime.now(timezone.utc)).total_seconds()
    when = exp.astimezone().strftime("%d %b %H:%M")
    return f"EXPIRED {human_span(left)} ago ({when})" if left <= 0 \
        else f"expires in {human_span(left)} ({when})"


def check_expiry(token: str, source: str, site: str, warn_minutes: float, ignore: bool) -> None:
    """Stop before any request if the token has expired; warn if it expires soon."""
    exp = token_expiry(token)
    if exp is None:
        return
    left = (exp - datetime.now(timezone.utc)).total_seconds()
    when = exp.astimezone().strftime("%d %b %H:%M")
    if left <= 0:
        msg = f"⛔ The {site} token from {source} expired {human_span(left)} ago ({when})."
        if ignore:
            print(msg + " Continuing because of --ignore-expiry.")
            return
        sys.exit(msg + "\n   Copy a fresh token and run again with -c "
                       "(or add --ignore-expiry to try anyway).")
    if left < warn_minutes * 60:
        print(f"⚠  The {site} token expires in {human_span(left)} ({when}). "
              f"A long run may fail partway; if it does, copy a fresh token and rerun with -c.")


# ── Token store: macOS Keychain or config file ───────────────────────────────

def keychain_available() -> bool:
    return sys.platform == "darwin" and shutil.which("security") is not None


def use_keychain(cfg: dict) -> bool:
    return cfg.get("token_store", "keychain") == "keychain" and keychain_available()


def kc_get(account: str) -> str:
    r = subprocess.run(["security", "find-generic-password",
                        "-s", KEYCHAIN_SERVICE, "-a", account, "-w"],
                       capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def kc_set(account: str, value: str, pattern: re.Pattern = TOKEN_RE) -> None:
    # Validated so the command line below can't be broken by odd characters.
    if not (SAFE_NAME_RE.fullmatch(account) and SAFE_NAME_RE.fullmatch(KEYCHAIN_SERVICE)
            and pattern.fullmatch(value)):
        sys.exit("Can't store this value in the Keychain (unexpected characters).")
    # Sent through "security -i" on stdin, so the value never shows in a
    # process listing (ps) the way a command-line argument would.
    r = subprocess.run(["security", "-i"],
                       input=f"add-generic-password -U -s {KEYCHAIN_SERVICE} -a {account} "
                             f"-l {KEYCHAIN_SERVICE}-{account} -w {value}\n",
                       capture_output=True, text=True)
    if kc_get(account) != value:
        sys.exit("Couldn't save to the Keychain. "
                 "Is the login keychain locked? " + r.stderr.strip())


def kc_delete(site: str) -> bool:
    r = subprocess.run(["security", "delete-generic-password",
                        "-s", KEYCHAIN_SERVICE, "-a", site], capture_output=True)
    return r.returncode == 0


def store_name(cfg: dict) -> str:
    return f"Keychain (service '{KEYCHAIN_SERVICE}')" if use_keychain(cfg) else str(CONFIG_PATH)


def stored_token(cfg: dict, site: str) -> str:
    if use_keychain(cfg):
        return kc_get(site)
    return cfg["sites"].get(site, {}).get("token", "").strip()


def save_token(site: str, token: str) -> None:
    """Store the token for this site, re-reading the config so other edits are kept."""
    cfg = load_config()
    if use_keychain(cfg):
        kc_set(site, token)
    else:
        cfg["sites"].setdefault(site, {}).update(token=token)
        write_private_json(CONFIG_PATH, cfg)


def clear_token(site: str) -> bool:
    cfg = load_config()
    removed = False
    if keychain_available():
        removed = kc_delete(site)
    if cfg["sites"].get(site, {}).get("token"):
        cfg["sites"][site]["token"] = ""
        write_private_json(CONFIG_PATH, cfg)
        removed = True
    return removed


def migrate_file_tokens(cfg: dict) -> None:
    """With the Keychain on, move any token still in the config file into it."""
    if not use_keychain(cfg):
        return
    moved = []
    for site, scfg in cfg["sites"].items():
        tok = scfg.get("token", "").strip()
        if tok:
            kc_set(site, tok)
            scfg["token"] = ""
            moved.append(site)
    if moved:
        write_private_json(CONFIG_PATH, cfg)
        print(f"🔐 Moved token(s) for {', '.join(moved)} from the config file to the Keychain.")


def show_config(cfg: dict) -> None:
    shown = json.loads(json.dumps(cfg))
    for site, scfg in shown["sites"].items():
        scfg.pop("token", None)
        if login_settings(cfg, site):
            entry = load_credentials().get(site) or {}
            scfg["login"]["credentials"] = (
                f"{credentials_path()}: username "
                + (str(entry.get("username")) if entry.get("username") else "not set")
                + ", password " + ("set (hidden)" if entry.get("password") else "not set"))
        tok = stored_token(cfg, site)
        scfg["token"] = (f"{mask(tok)} in {'Keychain' if use_keychain(cfg) else 'config file'}, "
                         f"{expiry_text(tok)}") if tok else "not set"
    print(CONFIG_PATH)
    print(json.dumps(shown, indent=2, ensure_ascii=False))


# ── Login (username + password, for sites with a "login" entry) ──────────────

def login_settings(cfg: dict, site: str) -> dict:
    if site not in LOGIN_SITES:
        return {}
    return cfg["sites"].get(site, {}).get("login") or {}


def login_credentials(cfg: dict, site: str):
    """(username, password) if this site can log in by itself, else None.
    Read from credentials.json; env TJ_PASSWORD_<SITE> overrides the password."""
    if not login_settings(cfg, site):
        return None
    entry = load_credentials().get(site) or {}
    user = str(entry.get("username", "")).strip()
    pw = os.environ.get(f"TJ_PASSWORD_{site.upper()}", "") or str(entry.get("password", ""))
    return (user, pw) if user and pw else None


def login_username(site: str) -> str:
    return str((load_credentials().get(site) or {}).get("username", "")).strip()


def login(base_url: str, path: str, username: str, password: str, timeout: int = 30) -> str:
    """Log in like the web app does and return the access token."""
    url = base_url.rstrip("/") + "/" + path.lstrip("/")
    body = json.dumps({"username": username, "password": password, "apiName": "login"}).encode()
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={**LOGIN_HEADERS, "User-Agent": "bulk-log-download/1.0"})
    try:
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        detail = ""
        with contextlib.suppress(Exception):
            detail = ": " + login_error_text(json.loads(e.read().decode("utf-8", "replace")))
        raise LoginError(f"HTTP {e.code}{detail}") from None
    except json.JSONDecodeError:
        raise LoginError("the site's answer was not JSON") from None
    except (OSError, http.client.HTTPException) as e:
        raise LoginError(str(e) or type(e).__name__) from None
    token = (data.get("payload") or {}).get("accessToken", "") if isinstance(data, dict) else ""
    if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
        raise LoginError("no token in the answer" + (f": {login_error_text(data)}"
                                                     if login_error_text(data) else ""))
    return token


def login_error_text(data) -> str:
    """The site's own error message, short, if it sent one."""
    if not isinstance(data, dict):
        return ""
    payload = data.get("payload") if isinstance(data.get("payload"), dict) else {}
    errors = data.get("errors") or payload.get("errors")
    text = data.get("message") or ""
    if isinstance(errors, list) and errors:
        first = errors[0]
        text = (first.get("message") or first.get("details") or "") if isinstance(first, dict) else first
    return " ".join(str(text).split())[:150]


def auto_login(cfg: dict, site: str, username: str, password: str) -> str:
    """Log in, store the new token, and return it."""
    lc = login_settings(cfg, site)
    try:
        token = login(cfg["sites"][site]["base_url"], lc.get("path", ""), username, password)
    except LoginError as e:
        sys.exit(f"⛔ Login to {site} as {username} failed: {e}\n"
                 f"   If the password changed, fix {credentials_path()}\n"
                 f"   or run: tjlogs login")
    save_token(site, token)
    return token


def expires_soon(token: str, warn_minutes: float) -> bool:
    exp = token_expiry(token)
    return exp is not None and (exp - datetime.now(timezone.utc)).total_seconds() < warn_minutes * 60


def setup_login(cfg: dict, site: str) -> None:
    """Ask for username and password, check them by logging in, then store them."""
    lc = login_settings(cfg, site)
    if site not in LOGIN_SITES:
        sys.exit(f"Username/password login is only for: {', '.join(LOGIN_SITES)}.")
    known = login_username(site)
    user = input(f"Username for {site}" + (f" [{known}]" if known else "") + ": ").strip() or known
    if not user:
        sys.exit("No username given.")
    password = getpass.getpass(f"Password for {user} (hidden): ")
    if not password:
        sys.exit("No password given.")
    try:
        token = login(cfg["sites"][site]["base_url"], lc.get("path", ""), user, password)
    except LoginError as e:
        sys.exit(f"⛔ Login failed, nothing saved: {e}")
    set_credentials(site, username=user, password=password)
    save_token(site, token)
    print(f"🔑 Logged in to {site} as {user}. Username and password saved in "
          f"{credentials_path()} (owner-only); new tokens are fetched by themselves. "
          f"Token {expiry_text(token)}.")


def clear_login(site: str) -> bool:
    had = bool((load_credentials().get(site) or {}).get("password"))
    if had:
        set_credentials(site, password="")
    return had


# ── Auth ─────────────────────────────────────────────────────────────────────

def clipboard_text():
    commands = (["pbpaste"],
                ["powershell.exe", "-NoProfile", "-Command", "Get-Clipboard -Raw"],
                ["wl-paste", "--no-newline"],
                ["xclip", "-selection", "clipboard", "-o"],
                ["xsel", "--clipboard", "--output"])
    for cmd in commands:
        if not shutil.which(cmd[0]):
            continue
        try:
            out = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if out.returncode == 0:
            return out.stdout.decode("utf-8", "replace").strip()
    sys.exit("Couldn't read the clipboard.")


def clipboard_token():
    text = clipboard_text()
    token = re.sub(r"(?i)^(authorization:\s*)?(bearer\s+)?", "", text).strip("\"'")
    # Don't send unrelated copied text to the site.
    if not TOKEN_RE.fullmatch(token):
        sys.exit("The clipboard doesn't hold a token. Copy the token and run this again.")
    return token


def get_auth(site: str, cfg: dict, use_clipboard: bool, force_login: bool = False):
    """Return (header, value, source, raw_token)."""
    auth_mode = cfg["sites"][site].get("auth", "bearer")
    cookie, token, source = "", "", ""
    warn_minutes = float(cfg.get("expiry_warn_minutes", 15))
    creds = None if use_clipboard else login_credentials(cfg, site)
    if force_login and not creds:
        sys.exit(f"No saved login for '{site}'. Run: tjlogs login {site}")

    if use_clipboard:
        token, source = clipboard_token(), "clipboard"
    elif os.environ.get(f"TJ_TOKEN_{site.upper()}", "").strip():
        token, source = os.environ[f"TJ_TOKEN_{site.upper()}"].strip(), f"env TJ_TOKEN_{site.upper()}"
    elif os.environ.get("TJ_AUTH_TOKEN", "").strip():
        token, source = os.environ["TJ_AUTH_TOKEN"].strip(), "env TJ_AUTH_TOKEN"
    elif os.environ.get("TJ_COOKIE", "").strip():
        cookie, source = os.environ["TJ_COOKIE"].strip(), "env TJ_COOKIE"
    elif creds and (force_login or not (saved := stored_token(cfg, site))
                    or expires_soon(saved, warn_minutes)):
        print(f"🔐 Logging in to {site} as {creds[0]} for a new token…")
        token, source = auto_login(cfg, site, *creds), "login"
    elif saved := stored_token(cfg, site):
        token, source = saved, "Keychain" if use_keychain(cfg) else "config file"
    else:
        token, source = getpass.getpass(f"Auth token for {site} (hidden): ").strip(), "prompt"

    token = re.sub(r"(?i)^bearer\s+", "", token)
    if cookie:
        auth = ("Cookie", re.sub(r"(?i)^cookie:\s*", "", cookie))
    elif not token:
        sys.exit("No credentials given.")
    elif auth_mode.startswith("cookie:"):
        auth = ("Cookie", f"{auth_mode.split(':', 1)[1]}={token}")
    else:
        auth = ("Authorization", "Bearer " + token)
    if not auth[1].isascii() or not auth[1].isprintable():
        sys.exit("The credential has line breaks or unusual characters. Copy it again.")
    return auth[0], auth[1], source, token


class TokenSaver:
    """Saves a clipboard token to the config the first time the site accepts it."""

    def __init__(self, site, token, enabled):
        self.site, self.token, self.enabled = site, token, enabled
        self.done = False
        self.lock = threading.Lock()

    def accepted(self):
        if not self.enabled:
            return
        with self.lock:
            if self.done:
                return
            self.done = True
        save_token(self.site, self.token)
        say(f"🔑 Token {mask(self.token)} saved for '{self.site}' in {store_name(load_config())} "
            f"(later runs can skip -c)")


# ── Keys ─────────────────────────────────────────────────────────────────────

def read_csv_column(path: Path, column: str) -> str:
    """Values of one CSV column, matched by header name ignoring case and spaces.
    The delimiter (comma, semicolon, tab or pipe) is detected from the file."""
    text = path.read_text(encoding="utf-8-sig")
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    rows = csv.reader(text.splitlines(), dialect)
    header = next(rows, None)
    if not header:
        sys.exit(f"{path} is empty.")
    norm = lambda s: re.sub(r"\s+", " ", s).strip().lower()
    matches = [i for i, h in enumerate(header) if norm(h) == norm(column)]
    if not matches:
        sys.exit(f"No column '{column}' in {path}. Columns: "
                 + ", ".join(repr(h.strip()) for h in header if h.strip()))
    i = matches[0]
    return "\n".join(r[i] for r in rows if len(r) > i and r[i].strip())


def read_keys(args, extra=()):
    text = " ".join([*args.keys, *extra])
    if args.file:
        path = Path(args.file).expanduser()
        if not path.exists():
            sys.exit(f"Keys file not found: {path}")
        if args.column:
            text += "\n" + read_csv_column(path, args.column)
        else:
            content = path.read_text(encoding="utf-8-sig")
            first = content.splitlines()[0] if content.strip() else ""
            # A CSV whose first row has a cell with no digits (keys always have
            # digits) has a header: ask for the column instead of sending it as keys.
            cells = [c.strip() for c in re.split(r"[,;\t|]", first) if c.strip()]
            if path.suffix.lower() in (".csv", ".tsv") and cells \
                    and any(not re.search(r"\d", c) for c in cells):
                sys.exit(f"{path.name} has a header row ({first.strip()[:80]}). "
                         f"Pick the keys column with --column NAME.")
            text += "\n" + content
    elif args.column:
        sys.exit("--column needs a CSV file: -f file.csv --column NAME")
    keys = list(dict.fromkeys(k for k in re.split(r"[\s,;]+", text) if k))
    bad = [k for k in keys if not KEY_RE.fullmatch(k)]
    if bad:
        sys.exit("These don't look like keys: " + ", ".join(bad[:10]))
    if not keys:
        sys.exit("No keys given. Pass them as arguments, with -f keys.txt, or use --retry-failed")
    return keys


# ── Summary CSV (kept across runs in the same output folder) ─────────────────

SUMMARY_NAME = "_summary.csv"
SUMMARY_FIELDS = ["key", "site", "download", "detail", "format", "format_detail", "time", "file"]


def read_summary(path: Path, default_site: str = "") -> dict:
    """Rows by (key, site), so one key can have a row per site. Older
    summaries without a site column load as default_site."""
    if not path.exists():
        return {}
    rows = {}
    with open(path, newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            if r.get("key"):
                r["site"] = r.get("site") or default_site
                rows[(r["key"], r["site"])] = r
    return rows


def stem(args, key: str) -> str:
    """File name (without .zip) used for a key in the output folder."""
    return getattr(args, "stems", {}).get(key, key)


def pick_stems(keys, site: str, summary: dict) -> dict:
    """Keep each key's earlier file name for this site. A key that already has
    files from another site in this folder gets "KEY (site)", so the two sites
    never overwrite each other."""
    stems = {}
    for key in keys:
        row = summary.get((key, site))
        if row:
            stems[key] = row.get("file") or key
        elif any(k == key and s != site for k, s in summary):
            stems[key] = f"{key} ({site})"
        else:
            stems[key] = key
    return stems


def write_summary(path: Path, rows: dict) -> None:
    tmp = tmp_name(path)
    with open(tmp, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=SUMMARY_FIELDS, extrasaction="ignore", restval="")
        w.writeheader()
        w.writerows(rows.values())
    os.replace(tmp, path)


# ── Run history: lets --retry-failed and "tjlogs runs" work from any folder ──

MAX_RUNS = 20


def runs_path() -> Path:
    return CONFIG_PATH.parent / "runs.json"


def load_runs() -> list:
    """Recent runs, newest first."""
    try:
        runs = json.loads(runs_path().read_text(encoding="utf-8"))
        return [r for r in runs if isinstance(r, dict) and r.get("out")]
    except (OSError, ValueError):
        return []


def record_run(entry: dict) -> None:
    """Add a run, newest first; one entry per output folder; keep MAX_RUNS."""
    path = runs_path()
    with locked(path):
        runs = [r for r in load_runs() if r.get("out") != entry["out"]]
        runs.insert(0, entry)
        tmp = tmp_name(path)
        tmp.write_text(json.dumps(runs[:MAX_RUNS], indent=2), encoding="utf-8")
        os.replace(tmp, path)


def short_path(p: str) -> str:
    home = str(Path.home())
    return "~" + p[len(home):] if p == home or p.startswith(home + os.sep) else p


def list_runs() -> None:
    runs = load_runs()
    if not runs:
        print("No runs recorded yet.")
        return
    for i, r in enumerate(runs, 1):
        folder = r["out"] if Path(r["out"]).is_dir() else r["out"] + "  (folder gone)"
        status = f"{r.get('ok', 0)} ok" + (f", {r['failed']} failed" if r.get("failed") else "")
        print(f"{i:>2}  {r.get('time', '?'):<16}  {r.get('site', '?'):<8}  {status:<18}  {short_path(folder)}")
    print("\nRetry a run's failures:  tjlogs dl --retry-failed --run N")


def is_failed(row: dict) -> bool:
    return row.get("download") in ("failed", "not run") or row.get("format") == "failed"


# ── Download ─────────────────────────────────────────────────────────────────

MAX_RETRY_AFTER = 120  # seconds; caps a bad or huge Retry-After header


def retry_after(headers, now=None) -> float | None:
    """Seconds to wait from a Retry-After header (seconds or an HTTP date),
    capped at MAX_RETRY_AFTER. None when missing or unreadable."""
    value = (headers.get("Retry-After") if headers else None) or ""
    value = value.strip()
    if not value:
        return None
    if value.isdigit():
        secs = float(value)
    else:
        try:
            when = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if when is None:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        secs = (when - (now or datetime.now(timezone.utc))).total_seconds()
    return max(0.0, min(secs, MAX_RETRY_AFTER))


def body_preview(path: Path, limit: int = 120) -> str:
    """First characters of a response body, on one line, for error messages."""
    with open(path, "rb") as fh:
        text = fh.read(limit * 2).decode("utf-8", "replace")
    text = " ".join(text.split())
    return repr(text[:limit] + ("…" if len(text) > limit else ""))


def fetch(key, args, auth, saver):
    url = f"{args.base_url.rstrip('/')}/jsp/probe/downloadAll/{key}/false"
    req = urllib.request.Request(url, headers={"User-Agent": "bulk-log-download/1.0"})
    req.add_unredirected_header(*auth)
    part = args.out / f"{stem(args, key)}.part"
    try:
        with opener.open(req, timeout=args.timeout) as resp:
            disposition = resp.headers.get("Content-Disposition", "")
            ctype = resp.headers.get_content_type()
            if ctype == "text/html" and not disposition:
                raise AuthError("got a web page, not a file (probably the login page)")
            size = 0
            with open(part, "wb") as fh:
                while True:
                    chunk = resp.read(1 << 16)
                    if not chunk:
                        break
                    fh.write(chunk)
                    size += len(chunk)
            expected = resp.headers.get("Content-Length")
            if expected and size != int(expected):
                raise OSError("download was cut off")
            if not size:
                raise ValueError("empty response (no logs for this key?)")
            # "Download All" always returns a zip. Anything else (a JSON or
            # text error sent with HTTP 200) is a failure, so it shows up in
            # the summary and in --retry-failed instead of passing as "ok".
            if not zipfile.is_zipfile(part):
                raise ValueError(f"server sent {ctype}, not a zip: {body_preview(part)}")
            saver.accepted()  # only a real zip proves the token works
        target = args.out / f"{stem(args, key)}.zip"
        os.replace(part, target)
        return target, size
    finally:
        part.unlink(missing_ok=True)


def run_key(key, args, auth, saver):
    """Return (key, status, detail, path_or_None)."""
    if stop.is_set():
        return key, "not run", "stopped after an auth failure", None
    # Keys retried after a failed format are downloaded again: the zip may be bad.
    if not args.overwrite and key not in args.reformat:
        done = args.out / f"{stem(args, key)}.zip"
        if zipfile.is_zipfile(done):
            return key, "skipped", f"already have {done.name}", done
        # With --delete-zip the zip is gone once formatted: the folder is the proof.
        formatted = args.out / f"{stem(args, key)} - Formatted Logs"
        if getattr(args, "delete_zip", False) and formatted.is_dir():
            return key, "skipped", f"already have '{formatted.name}'", None
    error = ""
    for attempt in range(args.retries + 1):
        wait = 2 ** attempt
        if stop.is_set():
            return key, "not run", "stopped after an auth failure", None
        try:
            path, size = fetch(key, args, auth, saver)
            return key, "ok", f"{path.name} ({size:,} bytes)", path
        except AuthError as e:
            stop.set()
            return key, "failed", str(e), None
        except urllib.error.HTTPError as e:
            error = f"HTTP {e.code}"
            if e.code in (401, 403):
                stop.set()
                return key, "failed", error + " (token rejected or expired)", None
            if e.code != 429 and e.code < 500:
                return key, "failed", error, None
            if e.code == 429:
                asked = retry_after(e.headers)
                if asked is not None:
                    wait = asked
                if attempt < args.retries:
                    say(f"⏳ {key}: rate limited (HTTP 429), waiting {wait:g}s")
        except ValueError as e:
            return key, "failed", str(e), None
        except (OSError, http.client.HTTPException) as e:
            error = str(e) or type(e).__name__
        if attempt < args.retries:
            time.sleep(wait)
    return key, "failed", error, None


# ── Format ───────────────────────────────────────────────────────────────────

def format_zip(key, path: Path, args):
    """Format one zip; with --delete-zip, delete it once formatted. Return (status, detail)."""
    status, detail = format_one(key, path, args)
    if getattr(args, "delete_zip", False) and status in ("ok", "skipped") \
            and (args.out / f"{stem(args, key)} - Formatted Logs").is_dir():
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
            detail += f", {path.name} deleted"
    return status, detail


def format_one(key, path: Path, args):
    """Run log_bucket_sorter.py on one zip. Return (status, detail)."""
    out_dir = args.out / f"{stem(args, key)} - Formatted Logs"
    if out_dir.exists() and not args.overwrite and key not in args.reformat:
        return "skipped", f"already have '{out_dir.name}'"
    if path.suffix.lower() != ".zip":
        return "skipped", f"{path.name} is not a zip"
    cmd = [sys.executable, str(SORTER), str(path.resolve()), "--output-dir", str(out_dir.resolve())]
    if getattr(args, "safe_names", False):
        cmd.append("--safe-names")
    r = subprocess.run(cmd, cwd=args.out, capture_output=True, text=True)
    if r.returncode != 0:
        tail = (r.stdout + r.stderr).strip().splitlines()[-1:] or ["unknown error"]
        return "failed", tail[0].strip()
    m = re.search(r"Scanned (\d+) \.txt files", r.stdout)
    return "ok", f"'{out_dir.name}' ({m.group(1) if m else '?'} logs)"


# ── Main ─────────────────────────────────────────────────────────────────────

def retry_each_site(sites, csv_path: Path, args) -> None:
    """Failed keys from several sites: retry each site in turn, as its own run
    with its own token. Exits with the worst exit code."""
    if args.clipboard:
        sys.exit(f"Failed keys come from {len(sites)} sites ({', '.join(sites)}), and one "
                 f"copied token can't be for both. Retry one site at a time:\n"
                 + "\n".join(f"  tjlogs dl --retry-failed '{csv_path}' --site {s} -c" for s in sites))
    print(f"Failed keys come from {len(sites)} sites; retrying each in turn: {', '.join(sites)}")
    code = 0
    for s in sites:
        print(f"\n── {s} " + "─" * 40, flush=True)
        r = subprocess.run([sys.executable, str(Path(__file__).resolve()), *sys.argv[1:],
                            "--retry-failed", str(csv_path), "--site", s])
        code = max(code, r.returncode)
    sys.exit(code)


def main():
    ap = argparse.ArgumentParser(prog="tjlogs dl", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("keys", nargs="*")
    ap.add_argument("-f", "--file", help="file with keys: plain list, or a CSV with --column")
    ap.add_argument("--column", metavar="NAME",
                    help="with -f: read keys from this CSV column (header name, any case)")
    ap.add_argument("--site", help="site name from the config (default: config default_site)")
    ap.add_argument("--qa", action="store_const", const="qa", dest="site",
                    help="shortcut for --site qa")
    ap.add_argument("-c", "--clipboard", action="store_true",
                    help="use the token you last copied, and save it to the config file")
    ap.add_argument("--no-save-token", action="store_true",
                    help="with -c: don't save the token to the config file")
    ap.add_argument("-o", "--out", type=Path, help="output folder (default: config out_dir)")
    ap.add_argument("-w", "--workers", type=int, help="parallel downloads (default: config workers)")
    ap.add_argument("--retries", type=int, default=2)
    ap.add_argument("--timeout", type=int, default=120)
    ap.add_argument("--overwrite", action="store_true",
                    help="download and format again even if already saved")
    ap.add_argument("--no-format", action="store_true", help="download only, don't format")
    ap.add_argument("--delete-zip", action="store_true",
                    help="delete each downloaded zip once it is formatted (kept if formatting "
                         "fails); keys whose formatted folder exists are not downloaded again")
    ap.add_argument("--safe-names", action="store_true",
                    help='replace : * ? " < > | in formatted file names with "-" so they work '
                         "on Windows (default: config safe_names)")
    ap.add_argument("--retry-failed", nargs="?", const="", metavar="CSV",
                    help="retry the keys that failed (download or format) in a summary CSV "
                         f"(default: <output>/{SUMMARY_NAME}; if there is none, the "
                         "latest run with failures)")
    ap.add_argument("--run", type=int, metavar="N",
                    help="use the output folder (and site) of run N from 'tjlogs runs'")
    ap.add_argument("--list-runs", action="store_true", help="list recent runs and exit")
    ap.add_argument("--set-token", action="store_true",
                    help="save the copied token for the site (Keychain or config file) and exit")
    ap.add_argument("--clear-token", action="store_true",
                    help="delete the stored token for the site and exit")
    ap.add_argument("--login", action="store_true", dest="force_login",
                    help="get a new token with the saved username and password first")
    ap.add_argument("--setup-login", action="store_true",
                    help="qa: ask for username and password, check them, save them in "
                         "credentials.json, and exit")
    ap.add_argument("--clear-login", action="store_true",
                    help="remove the site's password from credentials.json and exit")
    ap.add_argument("--ignore-expiry", action="store_true",
                    help="try the download even if the token looks expired")
    ap.add_argument("--init-config", action="store_true",
                    help="add any missing settings to the config file (keeps yours) and exit")
    ap.add_argument("--show-config", action="store_true",
                    help="print the config with tokens masked and exit")
    args = ap.parse_args()

    cfg = load_config()
    migrate_file_tokens(cfg)
    if args.show_config:
        show_config(cfg)
        return
    if args.init_config:
        write_private_json(CONFIG_PATH, cfg)
        print(f"✔ Config up to date: {CONFIG_PATH}")
        return

    if args.list_runs:
        list_runs()
        return

    default_out = Path(cfg.get("out_dir", "./logs")).expanduser()
    args.reformat = set()
    retry_keys = []

    if args.run is not None:
        runs = load_runs()
        if not 1 <= args.run <= len(runs):
            sys.exit(f"No run {args.run}. See 'tjlogs runs' ({len(runs)} recorded).")
        picked = runs[args.run - 1]
        args.out = args.out or Path(picked["out"])
        args.site = args.site or picked.get("site")
        print(f"Using run {args.run}: {short_path(picked['out'])} ({picked.get('site')}, {picked.get('time')})")

    if args.retry_failed is not None:
        csv_path = Path(args.retry_failed).expanduser() if args.retry_failed else None
        if csv_path and args.out is None:
            args.out = csv_path.parent
        if csv_path is None and args.out is None and not (default_out / SUMMARY_NAME).exists():
            # Nothing here: fall back to the latest run that still has failures.
            latest = next((r for r in load_runs() if r.get("failed")
                           and (Path(r["out"]) / SUMMARY_NAME).exists()), None)
            if latest:
                args.out = Path(latest["out"])
                print(f"No summary in {default_out}; using the latest run with failures: "
                      f"{short_path(latest['out'])} ({latest.get('time')})")
        csv_path = csv_path or (args.out or default_out).expanduser() / SUMMARY_NAME
        if not csv_path.exists():
            sys.exit(f"No summary found at {csv_path}. Pass the CSV path, -o FOLDER, "
                     f"or --run N (see 'tjlogs runs').")
        default_site = cfg.get("default_site", "tripjack")
        failed = [r for r in read_summary(csv_path, default_site).values() if is_failed(r)]
        if args.site is None:
            sites = sorted({r["site"] for r in failed})
            if len(sites) > 1:
                retry_each_site(sites, csv_path, args)  # exits
            if sites:
                args.site = sites[0]
        want = args.site or default_site
        failed = [r for r in failed if r["site"] == want]
        if not failed:
            print(f"Nothing to retry: no failed keys for '{want}' in {csv_path}")
            other = next((r for r in load_runs() if r.get("failed")
                          and Path(r["out"]).resolve() != csv_path.parent.resolve()), None)
            if other:
                n = load_runs().index(other) + 1
                print(f"Run {n} ({short_path(other['out'])}) has {other['failed']} failed: "
                      f"tjlogs dl --retry-failed --run {n}")
            return
        retry_keys = [r["key"] for r in failed]
        args.reformat = {r["key"] for r in failed if r.get("format") == "failed"}
        print(f"🔁 Retrying {len(retry_keys)} failed key(s) from {csv_path}: "
              + ", ".join(retry_keys[:10]) + (" …" if len(retry_keys) > 10 else ""))

    site = args.site or cfg.get("default_site", "tripjack")
    if site not in cfg["sites"]:
        sys.exit(f"Unknown site '{site}'. Known: {', '.join(cfg['sites'])}")
    site_cfg = cfg["sites"][site]

    warn_minutes = float(cfg.get("expiry_warn_minutes", 15))

    if args.set_token:
        token = clipboard_token()
        check_expiry(token, "clipboard", site, warn_minutes, args.ignore_expiry)
        save_token(site, token)
        print(f"🔑 Token {mask(token)} saved for '{site}' in {store_name(cfg)}, {expiry_text(token)}")
        return
    if args.setup_login:
        setup_login(cfg, site)
        return
    if args.clear_login:
        print(f"🗑  Password for '{site}' removed from {credentials_path()}." if clear_login(site)
              else f"No saved password for '{site}'.")
        return
    if args.clear_token:
        print(f"🗑  Token for '{site}' deleted." if clear_token(site)
              else f"No stored token for '{site}'.")
        return

    args.base_url = site_cfg["base_url"]
    # Absolute, so paths stay right for the sorter, which runs inside args.out.
    args.out = (args.out or default_out).expanduser().resolve()
    args.workers = args.workers or int(cfg.get("workers", 3))
    do_format = cfg.get("format", True) and not args.no_format
    if args.delete_zip and not do_format:
        sys.exit("--delete-zip needs formatting on: the zip is deleted only after it is formatted.")
    args.safe_names = args.safe_names or bool(cfg.get("safe_names", False))

    keys = read_keys(args, retry_keys)
    header, value, source, token = get_auth(site, cfg, args.clipboard, args.force_login)
    if token:
        check_expiry(token, source, site, warn_minutes, args.ignore_expiry)
    saver = TokenSaver(site, token,
                       enabled=source == "clipboard" and not args.no_save_token
                       and token != stored_token(cfg, site))
    args.out.mkdir(parents=True, exist_ok=True)
    print(f"Site: {site} ({args.base_url})   token: {mask(token) if token else 'cookie'} "
          f"from {source}" + (f", {expiry_text(token)}" if token else "") +
          f"\nOutput: {args.out.resolve()}\n")

    summary_path = args.out / SUMMARY_NAME
    summary = read_summary(summary_path, cfg.get("default_site", "tripjack"))
    args.stems = pick_stems(keys, site, summary)
    renamed = [k for k in keys if args.stems[k] != k]
    if renamed:
        print(f"ℹ  {len(renamed)} key(s) already have files from another site here; "
              f"saving as 'KEY ({site})': " + ", ".join(renamed[:5]) + (" …" if len(renamed) > 5 else ""))

    results = {}
    fmt_futures = {}
    count_lock = threading.Lock()

    with ThreadPoolExecutor(max_workers=2) as fmt_pool:

        def handle(key):
            key, status, detail, path = run_key(key, args, (header, value), saver)
            # Count and print under one lock, so two downloads finishing
            # together never show the same [n/N].
            with count_lock:
                results[key] = [key, status, detail, "", ""]
                say(f"⬇  [{len(results)}/{len(keys)}] {key}: {status} - {detail}")
            if do_format and path is not None:
                fmt_futures[key] = fmt_pool.submit(format_zip, key, path, args)

        # The first key goes alone, so a bad token costs one request instead of several.
        handle(keys[0])
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            list(pool.map(handle, keys[1:]))

        for key, fut in fmt_futures.items():
            fstatus, fdetail = fut.result()
            results[key][3:] = [fstatus, fdetail]
            say(f"🗂  {key}: format {fstatus} - {fdetail}")

    rows = [results[k] for k in keys]

    # Merge into the folder's summary: this run's keys are updated, older keys
    # (and the same keys from other sites) kept. Read again under the lock, so
    # rows written meanwhile by another run into this folder are kept too.
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with locked(summary_path):
        summary = read_summary(summary_path, cfg.get("default_site", "tripjack"))
        for key, status, detail, fstatus, fdetail in rows:
            summary.pop((key, site), None)  # move to the end, in this run's order
            summary[(key, site)] = {"key": key, "site": site, "download": status,
                                    "detail": detail, "format": fstatus,
                                    "format_detail": fdetail, "time": now,
                                    "file": args.stems[key]}
        write_summary(summary_path, summary)

    missing = [r[0] for r in rows if r[1] in ("failed", "not run")]
    fmt_failed = [r[0] for r in rows if r[3] == "failed"]
    folder_failed = sum(1 for r in summary.values() if is_failed(r))
    record_run({"time": datetime.now().strftime("%Y-%m-%d %H:%M"), "site": site,
                "out": str(args.out.resolve()), "keys": len(summary),
                "ok": len(summary) - folder_failed, "failed": folder_failed})
    print(f"\n{len(keys) - len(missing)} of {len(keys)} keys saved in {args.out.resolve()}")
    if fmt_failed:
        print("Format failed: " + ", ".join(fmt_failed))
    if missing:
        print("Missing: " + ", ".join(missing))
    if missing or fmt_failed:
        hint = "" if args.out.resolve() == default_out.resolve() else " --run 1"
        print(f"Retry only these:  tjlogs dl --retry-failed{hint}   (works from any folder)")
        sys.exit(1)


if __name__ == "__main__":
    main()
