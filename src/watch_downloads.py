#!/usr/bin/env python3
"""
Downloads watcher for log_bucket_sorter.py.

Started by launchd (com.user.logbucketsorter) whenever ~/Downloads changes.
For every new, fully downloaded .zip that contains .txt files, it runs
log_bucket_sorter.py and writes "<zip_name> - Formatted Logs" next to the zip.

Settings come from ~/.log_bucket_sorter/config.json (shared with tjlogs dl):
  sites.<name>.base_url        each site's "<host>/jsp/probe/downloadAll" URL
                               is accepted automatically
  watcher.extra_url_patterns   more URL substrings to accept
  watcher.match_any_url        true = accept zips from any URL
  watcher.name_fallback        true = when the browser saved no URL
                               (incognito), accept zips whose name holds a
                               TJ/TJS ticket id
  watcher.max_failures         sorter tries per zip before giving up
The watcher reads only these settings, never the tokens. If the file is
missing or broken, built-in defaults are used.

Files:
  ~/.log_bucket_sorter/processed.json  - zips already handled
  ~/.log_bucket_sorter/watcher.log     - run log, one line per zip
                                         (rotated at 1 MB, 2 old copies kept)

  --init         mark every zip already in Downloads as processed
  --show-config  print the settings in use
"""

from __future__ import annotations

import os
import sys
import re
import json
import time
import zipfile
import plistlib
import subprocess
from datetime import datetime
from urllib.parse import urlsplit

# ── Config ───────────────────────────────────────────────────────────────────
HOME          = os.path.expanduser("~")
DOWNLOADS     = os.path.join(HOME, "Downloads")
SORTER        = os.path.join(os.path.dirname(os.path.abspath(__file__)), "log_bucket_sorter.py")
STATE_DIR     = os.path.join(HOME, ".log_bucket_sorter")
STATE_FILE    = os.path.join(STATE_DIR, "processed.json")
LOG_FILE      = os.path.join(STATE_DIR, "watcher.log")
CONFIG_PATH   = os.environ.get("TJLOGS_CONFIG", os.path.join(STATE_DIR, "config.json"))
PROBE_PATH    = "/jsp/probe/downloadAll"
# Used when config.json is missing or broken.
DEFAULT_URL_PATTERNS = [
    "tripjack.com" + PROBE_PATH,
    "qa.technogramsolutions.com" + PROBE_PATH,
]
# Fallback when the browser records no download URL (Chrome incognito,
# some private windows): process the zip if its name holds a ticket id
# like TJS11120000135982 or TJ1101198030147.
NAME_FALLBACK_RE = re.compile(r"\bTJS?\d{10,}\b")
FRESH_DOWNLOAD_SECS = 120            # copy if created this long after download time
STABLE_SECS   = 2                    # file size must not change for this long
MAX_WAIT_SECS = 120                   # give up waiting for a growing file
MAX_LOG_BYTES = 1_000_000             # rotate a log file past this size
LOG_GENERATIONS = 2                   # keep watcher.log.1 and watcher.log.2
FORGET_GONE_DAYS = 90                 # keep download IDs of deleted zips this long


def log(msg: str) -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    print(line)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def notify(title: str, msg: str) -> None:
    script = f'display notification {json.dumps(msg)} with title {json.dumps(title)}'
    subprocess.run(["osascript", "-e", script], capture_output=True)


def load_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state: dict) -> None:
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, STATE_FILE)


def file_key(path: str) -> str:
    st = os.stat(path)
    return f"{st.st_size}:{int(st.st_mtime)}"


def where_froms(path: str) -> list[str]:
    """Return the download URLs macOS recorded for this file."""
    r = subprocess.run(
        ["xattr", "-px", "com.apple.metadata:kMDItemWhereFroms", path],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        return []
    try:
        data = bytes.fromhex("".join(r.stdout.split()))
        urls = plistlib.loads(data)
        return [u for u in urls if isinstance(u, str)]
    except Exception:
        return []


def wait_until_stable(path: str) -> bool:
    deadline = time.time() + MAX_WAIT_SECS
    last = -1
    while time.time() < deadline:
        try:
            size = os.path.getsize(path)
        except OSError:
            return False
        if size == last and size > 0:
            return True
        last = size
        time.sleep(STABLE_SECS)
    return False


def has_txt_logs(path: str) -> bool:
    try:
        with zipfile.ZipFile(path) as zf:
            return any(n.lower().endswith(".txt") and "__MACOSX" not in n
                       for n in zf.namelist())
    except zipfile.BadZipFile:
        return False


def load_watch_config(state: dict | None = None) -> dict:
    """Watcher settings from config.json. Falls back to defaults (and says so
    once per broken file version) when the file is missing or invalid."""
    conf = {"url_patterns": list(DEFAULT_URL_PATTERNS), "match_any_url": False,
            "name_fallback": True, "max_failures": 3, "source": "built-in defaults"}
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
        if not isinstance(cfg, dict):
            raise ValueError("top level is not an object")
    except FileNotFoundError:
        return conf
    except (OSError, ValueError) as e:
        stamp = f"{CONFIG_PATH}:{_mtime(CONFIG_PATH)}"
        if state is None or state.get("config_warned") != stamp:
            log(f"⚠  Can't read {CONFIG_PATH} ({e}); using built-in defaults")
            notify("Log Sorter", "config.json is broken; using defaults (see watcher.log)")
            if state is not None:
                state["config_warned"] = stamp
        return conf

    patterns = []
    for site in (cfg.get("sites") or {}).values():
        host = urlsplit(str((site or {}).get("base_url", ""))).netloc
        if host:
            patterns.append(host + PROBE_PATH)
    w = cfg.get("watcher") or {}
    patterns += [p.strip() for p in w.get("extra_url_patterns", []) if isinstance(p, str) and p.strip()]
    conf.update(
        url_patterns=list(dict.fromkeys(patterns)) or conf["url_patterns"],
        match_any_url=bool(w.get("match_any_url", False)),
        name_fallback=bool(w.get("name_fallback", True)),
        max_failures=max(1, int(w.get("max_failures", 3))),
        source=CONFIG_PATH,
    )
    return conf


def _mtime(path: str) -> int:
    try:
        return int(os.stat(path).st_mtime)
    except OSError:
        return 0


def source_matches(name: str, urls: list[str], conf: dict) -> bool:
    if conf["match_any_url"]:
        return True
    if urls:
        return any(p in u for u in urls for p in conf["url_patterns"])
    # No URL recorded (incognito / private download): match by file name.
    return conf["name_fallback"] and bool(NAME_FALLBACK_RE.search(name))


def list_zips() -> list[str]:
    return sorted(
        os.path.join(DOWNLOADS, n) for n in os.listdir(DOWNLOADS)
        if n.lower().endswith(".zip") and not n.startswith(".")
        and not n.lower().endswith(" - formatted logs.zip")
    )


def sorter_summary(output: str) -> str:
    """'63 logs (Java Backend 37, JS Node 10, LH 16)' from the sorter's output."""
    m = re.search(r"Scanned (\d+) \.txt files", output)
    buckets = re.findall(r"📁 (.+?)\s+→ (\d+) files", output)
    parts = ", ".join(f"{n.strip().removesuffix(' Logs')} {c}" for n, c in buckets)
    total = f"{m.group(1)} logs" if m else "done"
    return f"{total} ({parts})" if parts else total


def safe_names() -> bool:
    """config.json "safe_names": no : * ? " < > | in output names (Windows)."""
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            return bool(json.load(f).get("safe_names", False))
    except (OSError, ValueError, AttributeError):
        return False


def process(path: str) -> tuple[bool, str]:
    """Run the sorter on one zip. Return (ok, reason). Logs one line on
    success; the sorter's last lines only when it fails."""
    name = os.path.basename(path)
    base = name[:-4]
    out_dir = os.path.join(DOWNLOADS, f"{base} - Formatted Logs")
    cmd = [sys.executable, SORTER, path, "--output-dir", out_dir]
    if safe_names():
        cmd.append("--safe-names")
    r = subprocess.run(cmd, cwd=DOWNLOADS, capture_output=True, text=True)
    output = r.stdout + r.stderr
    if r.returncode == 0:
        log(f"✅ {name} → '{os.path.basename(out_dir)}': {sorter_summary(output)}")
        notify("Log Sorter", f"Formatted: {base}")
        return True, ""
    lines = [ln.rstrip() for ln in output.splitlines() if ln.strip()]
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(f"    --- sorter output for {name} (last 20 lines) ---\n")
        f.writelines(f"    {ln}\n" for ln in lines[-20:])
    stripped = [ln.strip() for ln in lines]
    reason = next((ln for ln in reversed(stripped) if ln.startswith("❌")), stripped[-1] if stripped else "")
    return False, reason


# ── Housekeeping: log rotation and state cleanup ─────────────────────────────

def rotate_logs() -> None:
    """Rotate watcher.log and the launchd logs once they pass MAX_LOG_BYTES.
    launchd reopens its log files on every run, so renaming them is safe."""
    for name in ("watcher.log", "launchd.out.log", "launchd.err.log"):
        path = os.path.join(STATE_DIR, name) if name != "watcher.log" else LOG_FILE
        try:
            if os.path.getsize(path) <= MAX_LOG_BYTES:
                continue
        except OSError:
            continue
        for i in range(LOG_GENERATIONS, 1, -1):
            if os.path.exists(f"{path}.{i - 1}"):
                os.replace(f"{path}.{i - 1}", f"{path}.{i}")
        os.replace(path, f"{path}.1")


def q_path(value) -> str:
    """Path stored for a download ID (older state stored the path directly)."""
    return value.get("path", "") if isinstance(value, dict) else str(value)


def prune_state(state: dict, now: float | None = None) -> int:
    """Forget zips that no longer exist. Download IDs are kept for
    FORGET_GONE_DAYS after their zip is gone, so a copy of a deleted zip is
    still recognised. Returns how many entries were removed."""
    now = now or time.time()
    removed = 0
    for k in list(state):
        if k not in state:          # already removed together with its zip
            continue
        v = state[k]
        if k.startswith("/") and not os.path.exists(k):
            del state[k]
            removed += 1 + (state.pop("fail:" + k, None) is not None)
        elif k.startswith("fail:") and not os.path.exists(k[5:]):
            del state[k]
            removed += 1
        elif k.startswith("q:"):
            p = q_path(v)
            if p and os.path.exists(p):
                if isinstance(v, dict):
                    state[k] = p          # back to the plain form
            elif not isinstance(v, dict):
                state[k] = {"path": p, "gone": now}
            elif now - v.get("gone", now) > FORGET_GONE_DAYS * 86400:
                del state[k]
                removed += 1
    return removed


def quarantine_info(path: str) -> tuple[int, str] | None:
    """
    Return (download_time, download_id) from the com.apple.quarantine tag
    a browser puts on every download, or None when the tag is missing.
    Copying or renaming a file keeps the tag, ID included, so the ID tells
    a fresh download apart from a copy or rename of one already seen.
    """
    r = subprocess.run(["xattr", "-p", "com.apple.quarantine", path],
                       capture_output=True, text=True)
    if r.returncode != 0:
        return None
    parts = r.stdout.strip().split(";")
    if len(parts) < 4 or not parts[3]:
        return None
    try:
        return int(parts[1], 16), parts[3]
    except ValueError:
        return None


def is_fresh_download(path: str, q_time: int) -> bool:
    """A real download is created at (or just before) its quarantine time.
    A copy of an older download is created long after it."""
    try:
        born = int(os.stat(path).st_birthtime)
    except (OSError, AttributeError):
        return True
    return born - q_time <= FRESH_DOWNLOAD_SECS


def main() -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    state = load_state()

    if "--show-config" in sys.argv:
        conf = load_watch_config()
        print(f"Settings from: {conf['source']}")
        print("Accepted download URLs:" if not conf["match_any_url"] else "Accepted download URLs: any")
        if not conf["match_any_url"]:
            for p in conf["url_patterns"]:
                print(f"  - {p}")
        print(f"Incognito name fallback: {'on' if conf['name_fallback'] else 'off'}")
        print(f"Max sorter tries per zip: {conf['max_failures']}")
        return

    if "--init" in sys.argv:
        for p in list_zips():
            state[p] = file_key(p)
            q = quarantine_info(p)
            if q:
                state["q:" + q[1]] = p
        save_state(state)
        log(f"Init: marked {len(list_zips())} existing zips as processed")
        return

    rotate_logs()
    if prune_state(state):
        save_state(state)

    # launchd does not re-trigger for changes made while this job runs,
    # so rescan until Downloads stops changing (max 5 passes).
    for _ in range(5):
        before = os.stat(DOWNLOADS).st_mtime
        scan(state, load_watch_config(state))
        if os.stat(DOWNLOADS).st_mtime == before:
            break
    save_state(state)  # keeps the config-warning flag


def scan(state: dict, conf: dict | None = None) -> None:
    conf = conf or load_watch_config(state)
    max_failures = conf["max_failures"]
    for path in list_zips():
        try:
            key = file_key(path)
        except OSError:
            continue
        if state.get(path) == key:
            continue
        if not wait_until_stable(path):
            log(f"… still changing, will retry later: {os.path.basename(path)}")
            continue
        key = file_key(path)
        name = os.path.basename(path)

        q = quarantine_info(path)
        q_key = "q:" + q[1] if q else None
        if q is None:
            log(f"skip (not a browser download): {name}")
            state[path] = key
            save_state(state)
            continue
        if q_key in state:
            log(f"skip (copy or rename of {os.path.basename(q_path(state[q_key]))}): {name}")
            state[path] = key
            save_state(state)
            continue
        if not is_fresh_download(path, q[0]):
            log(f"skip (copy of an older download): {name}")
            state[path] = key
            state[q_key] = path
            save_state(state)
            continue

        urls = where_froms(path)
        if not source_matches(name, urls, conf):
            log(f"skip (URL not in list): {name}  {urls}")
        elif not has_txt_logs(path):
            log(f"skip (no .txt logs): {os.path.basename(path)}")
        else:
            ok, reason = process(path)
            if not ok:
                # Count failures per file version; give up after max_failures
                # so a broken zip doesn't notify on every Downloads change.
                fkey = "fail:" + path
                prev = state.get(fkey)
                count = prev[1] + 1 if isinstance(prev, list) and prev[0] == key else 1
                state[fkey] = [key, count]
                if count < max_failures:
                    log(f"❌ Sorter failed ({count}/{max_failures}) for {name}: {reason}")
                    if count == 1:
                        notify("Log Sorter", f"Failed: {name[:-4]} (will retry)")
                    save_state(state)
                    continue  # retry on next Downloads change
                log(f"⛔ Giving up on {name} after {count} failures: {reason}")
                notify("Log Sorter", f"Gave up: {name[:-4]} (see watcher.log)")
        state.pop("fail:" + path, None)
        state[path] = key
        state[q_key] = path
        save_state(state)


if __name__ == "__main__":
    main()
