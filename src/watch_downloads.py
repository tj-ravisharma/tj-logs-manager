#!/usr/bin/env python3
"""
Downloads watcher for log_bucket_sorter.py.

Started by launchd (com.user.logbucketsorter) whenever ~/Downloads changes.
For every new, fully downloaded .zip that contains .txt files, it runs
log_bucket_sorter.py and writes "<zip_name> - Formatted Logs" next to the zip.

Config (edit below):
  URL_PATTERNS  - empty list  = process zips from any URL.
                  If the browser saved no URL (incognito), the zip is
                  processed when its name holds a TJ/TJS ticket id.
                  non-empty   = process only zips whose download URL
                                (macOS kMDItemWhereFroms) contains one
                                of these substrings.

Files:
  ~/.log_bucket_sorter/processed.json  - zips already handled
  ~/.log_bucket_sorter/watcher.log     - run log

Run with --init to mark every zip already in Downloads as processed.
"""

import os
import sys
import re
import json
import time
import zipfile
import plistlib
import subprocess
from datetime import datetime

# ── Config ───────────────────────────────────────────────────────────────────
HOME          = os.path.expanduser("~")
DOWNLOADS     = os.path.join(HOME, "Downloads")
SORTER        = os.path.join(os.path.dirname(os.path.abspath(__file__)), "log_bucket_sorter.py")
STATE_DIR     = os.path.join(HOME, ".log_bucket_sorter")
STATE_FILE    = os.path.join(STATE_DIR, "processed.json")
LOG_FILE      = os.path.join(STATE_DIR, "watcher.log")
URL_PATTERNS: list[str] = [
    "tripjack.com/jsp/probe/downloadAll",
    "qa.technogramsolutions.com/jsp/probe/downloadAll",
]
# Fallback when the browser records no download URL (Chrome incognito,
# some private windows): process the zip if its name holds a ticket id
# like TJS11120000135982 or TJ1101198030147.
NAME_FALLBACK_RE = re.compile(r"\bTJS?\d{10,}\b")
MAX_FAILURES  = 3                     # tries per zip before giving up
FRESH_DOWNLOAD_SECS = 120            # copy if created this long after download time
STABLE_SECS   = 2                    # file size must not change for this long
MAX_WAIT_SECS = 120                   # give up waiting for a growing file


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


def source_matches(name: str, urls: list[str]) -> bool:
    if not URL_PATTERNS:
        return True
    if urls:
        return any(p in u for u in urls for p in URL_PATTERNS)
    # No URL recorded (incognito / private download): match by file name.
    return bool(NAME_FALLBACK_RE.search(name))


def list_zips() -> list[str]:
    return sorted(
        os.path.join(DOWNLOADS, n) for n in os.listdir(DOWNLOADS)
        if n.lower().endswith(".zip") and not n.startswith(".")
        and not n.lower().endswith(" - formatted logs.zip")
    )


def process(path: str) -> tuple[bool, str]:
    """Run the sorter on one zip. Return (ok, last line of output)."""
    name = os.path.basename(path)
    base = name[:-4]
    out_dir = os.path.join(DOWNLOADS, f"{base} - Formatted Logs")
    log(f"▶ Running sorter on {name}")
    r = subprocess.run(
        [sys.executable, SORTER, path, "--output-dir", out_dir],
        cwd=DOWNLOADS, capture_output=True, text=True,
    )
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(r.stdout + r.stderr)
    if r.returncode == 0:
        log(f"✅ Done: {out_dir}")
        notify("Log Sorter", f"Formatted: {base}")
        return True, ""
    lines = [ln.strip() for ln in (r.stdout + r.stderr).splitlines() if ln.strip()]
    reason = next((ln for ln in reversed(lines) if ln.startswith("❌")), lines[-1] if lines else "")
    return False, reason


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

    if "--init" in sys.argv:
        for p in list_zips():
            state[p] = file_key(p)
            q = quarantine_info(p)
            if q:
                state["q:" + q[1]] = p
        save_state(state)
        log(f"Init: marked {len(list_zips())} existing zips as processed")
        return

    # launchd does not re-trigger for changes made while this job runs,
    # so rescan until Downloads stops changing (max 5 passes).
    for _ in range(5):
        before = os.stat(DOWNLOADS).st_mtime
        scan(state)
        if os.stat(DOWNLOADS).st_mtime == before:
            break


def scan(state: dict) -> None:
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
            log(f"skip (copy or rename of {os.path.basename(state[q_key])}): {name}")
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
        if not source_matches(name, urls):
            log(f"skip (URL not in list): {name}  {urls}")
        elif not has_txt_logs(path):
            log(f"skip (no .txt logs): {os.path.basename(path)}")
        else:
            ok, reason = process(path)
            if not ok:
                # Count failures per file version; give up after MAX_FAILURES
                # so a broken zip doesn't notify on every Downloads change.
                fkey = "fail:" + path
                prev = state.get(fkey)
                count = prev[1] + 1 if isinstance(prev, list) and prev[0] == key else 1
                state[fkey] = [key, count]
                if count < MAX_FAILURES:
                    log(f"❌ Sorter failed ({count}/{MAX_FAILURES}) for {name}: {reason}")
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
