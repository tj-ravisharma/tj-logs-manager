# tj-log-tools

Tools for probe logs on macOS:

- **`tjlogs dl`** bulk-downloads "Download All" logs for a list of keys from
  tripjack.com or qa.technogramsolutions.com, and formats each zip into
  `<key> - Formatted Logs` as soon as it arrives.
- **Downloads watcher**: when a log zip finishes downloading in the browser
  into `~/Downloads` (or another folder you add), it is formatted
  automatically next to the zip.
- **`log_bucket_sorter.py`** (`tjlogs fmt`): the formatter. It reads the zip
  directly (nothing is extracted to disk) and sorts logs into Java Backend,
  JS Node and per-supplier folders, ordered by time, with pretty-printed JSON
  and XML. `--keep-extracted` also saves an extracted copy. Logs with the same
  timestamp keep their order from the zip.

## Install

Needs Python 3.9 or newer. The newest Python found on the Mac is used, and a
different one is picked automatically if it is upgraded or removed.

From the repo:

```bash
make install
```

From the installer zip: unzip it, then run `bash LogSorter-Installer/install.sh`.

### Where things are

The **install folder** holds the installed scripts and everything they write:
`config.json`, `processed.json`, `runs.json` and the logs.

- From the repo it is `app/` inside the repo (ignored by git), so the code
  and its data stay in one folder.
- From the installer zip it is `~/.log_bucket_sorter`.
- `TJLOGS_APP=DIR bash install.sh` picks another folder. Settings, state and
  logs are moved across, and the old folder goes to the Trash.

Only these live outside it, because macOS needs them elsewhere:
- `tjlogs` and `logwatch` on PATH (in `/opt/homebrew/bin`, or `/usr/local/bin`
  or `~/.local/bin`). `tjlogs` is a link into the install folder.
- `~/Library/LaunchAgents/com.user.logbucketsorter.plist`, the watcher's agent.
- Tokens in the Keychain (service `tjlogs`).

Running the installer again is safe. It keeps `config.json`, your tokens and
the watcher's state, and leaves the watcher OFF if you turned it off.

## Commands

| Command | What it does |
|---|---|
| `tjlogs dl KEY...` | Download and format (tripjack.com by default) |
| `tjlogs dl --qa KEY...` | Same, from qa.technogramsolutions.com |
| `tjlogs dl -c KEY...` | Use the token you copied; it is saved once the site accepts it |
| `tjlogs dl -f keys.txt` | Keys from a file |
| `tjlogs dl -f sheet.csv --column "booking key"` | Keys from one CSV column (any case) |
| `tjlogs dl --delete-zip KEY...` | Delete each zip once it is formatted (kept if formatting fails) |
| `tjlogs dl --retry-failed` | Redo the keys that failed, from any folder (see below) |
| `tjlogs runs` | Recent runs: folder, site, ok/failed counts |
| `tjlogs fmt FILE.zip` | Format one zip or folder |
| `tjlogs token qa` / `tjlogs token clear qa` | Save the copied token / delete it |
| `tjlogs login` / `tjlogs login clear` | qa: check and save your username and password in `credentials.json`, so new tokens are fetched by themselves / remove the password |
| `tjlogs dl --qa --login KEY...` | Get a new qa token first, even if the stored one is still valid |
| `tjlogs config` | Show settings, where each token is and when it expires |
| `tjlogs watch on\|off\|status\|log\|urls` | Control and inspect the watcher |
| `tjlogs watch folders` / `add DIR` / `remove DIR` | Folders the watcher watches |
| `tjlogs watch notify` | Show a test notification |
| `tjlogs doctor` | Check the whole setup and print a fix for each problem |
| `tjlogs update` | Reinstall from this repo |
| `tjlogs --version` | Installed version |

Run `tjlogs dl -h` for every download option. Downloads go to `./logs` unless
you pass `-o DIR`. Keys already downloaded or formatted are skipped
(`--overwrite` redoes them).
With `--delete-zip` only the `KEY - Formatted Logs` folders stay; a key whose
folder exists is not downloaded again.

- **Same key on both sites:** if a folder already has a key from one site, the
  other site's files are saved as `KEY (qa).zip` / `KEY (qa) - Formatted Logs`.
  `_summary.csv` keeps one row per key and site.
- **Rate limits:** on HTTP 429 the tool waits as long as the server's
  `Retry-After` header asks (at most 2 minutes), then tries again.

### Finding runs and retrying failures

Each run updates `_summary.csv` in its output folder and is recorded in
`runs.json` in the install folder. The last 20 output folders are kept,
newest first.

```
$ tjlogs runs
 1  2026-12-07 14:02  tripjack  18 ok, 2 failed      ~/work/ticket-42/logs
 2  2026-12-07 11:10  qa        5 ok                 ~/Downloads/logs
```

- `tjlogs dl --retry-failed` uses `./logs/_summary.csv`. If there is none, it
  uses the latest run that still has failures, and says which.
- `tjlogs dl --retry-failed --run N` retries run N from the list, with its site.
- If the failed keys come from both sites, each site is retried in turn with
  its own token. With `-c` you retry one site at a time (`--site NAME`).
- `-o DIR` or a CSV path still picks a folder directly.

To keep everything in one place, set `"out_dir": "~/Downloads/TJ Logs"` in
the config.

Two `tjlogs dl` runs can work at the same time, even into the same folder:
`_summary.csv` and the run list are locked while they are updated, so no
run's results are lost.

## Tokens

The first match wins:

1. `-c`: the token you copied.
2. An environment variable: `TJ_TOKEN_TRIPJACK` / `TJ_TOKEN_QA`, else
   `TJ_AUTH_TOKEN`, or `TJ_COOKIE` for a full Cookie header.
3. qa only, when `credentials.json` has a qa username and password: a new token from the login API, when the stored one is missing
   or expires within `expiry_warn_minutes`.
4. The stored token: macOS Keychain, service `tjlogs`, account = site name.
   With `"token_store": "file"` it is kept in `config.json` instead (mode 600).
5. A hidden prompt.

### qa: log in with username and password

The qa username and password live in their own file, `credentials.json`, next
to `config.json` in the install folder. It is created empty (owner-only, mode
600) and is listed in `.gitignore`, so git never tracks it. Fill it in by hand:

```json
{
  "qa": {"username": "you@example.com", "password": "..."}
}
```

or run `tjlogs login`, which asks for both (the password hidden), logs in once
to check them, and saves them only if that works.

After that `tjlogs dl --qa KEY` fetches a new token by itself whenever the
stored one has expired, the same way the web app's login page does
(`POST /xms/v1/backend`, `"apiName": "login"`; the path is
`sites.qa.login.path` in `config.json`).

- Only qa logs in this way. Entries for other sites are ignored; tripjack
  keeps using copied tokens.
- Wrong or changed password: the run stops before any download. Fix
  `credentials.json` or run `tjlogs login` again.
- `-c` still wins: a copied token is used and no login is made.
- `TJ_PASSWORD_QA` overrides the password in the file;
  `TJLOGS_CREDENTIALS=FILE` points to another credentials file.
- `tjlogs config` shows the file, the username and whether a password is set,
  never the password. `tjlogs login clear` removes the password.
- A username/password left in `config.json` by v1.7.1 is moved to
  `credentials.json` the next time any `tjlogs` command reads the config.
- The password is plain text in that file: anyone who can read your files as
  you can read it. Don't share it. The installer zip never includes it.

### About stored tokens

A token is stored only after the site returns a real log zip for it. If the
token is a JWT, its expiry is checked before any request: an expired token
stops the run (`--ignore-expiry` overrides), and one about to expire gives a
warning. macOS may ask once whether `security` can use the Keychain; choose
Always Allow.

The Keychain keeps the token out of files, but any program running as you can
still read it with `security find-generic-password -s tjlogs -w`. Treat the
token like a password and clear it (`tjlogs token clear`) when you are done.

## Settings: `config.json` in the install folder

```json
{
  "default_site": "tripjack",
  "token_store": "keychain",
  "out_dir": "./logs",
  "workers": 3,
  "format": true,
  "expiry_warn_minutes": 15,
  "safe_names": false,
  "watcher": {
    "extra_url_patterns": [],
    "match_any_url": false,
    "name_fallback": true,
    "max_failures": 3,
    "folders": ["~/Downloads"]
  },
  "sites": {
    "tripjack": {"base_url": "https://tripjack.com", "auth": "bearer"},
    "qa": {"base_url": "https://qa.technogramsolutions.com", "auth": "bearer"}
  }
}
```

- **Sites:** if a site wants the token as a cookie, set its `"auth"` to
  `"cookie:<NAME>"`.
- **Windows-safe names:** `"safe_names": true` (or `--safe-names` on
  `tjlogs dl` / `tjlogs fmt`) replaces `: * ? " < > |` in output file and
  folder names with `-`, so the output can be opened on Windows. It is off by
  default, so names on the Mac stay as they are. The watcher follows this
  setting too.
- **Watcher URLs:** each site's `<host>/jsp/probe/downloadAll` is accepted
  automatically. Add other URL parts to `extra_url_patterns`. Check the list
  with `tjlogs watch urls`.
- **Watched folders:** `~/Downloads` by default. `tjlogs watch add DIR` adds
  a folder (for example one Chrome saves to when it asks where to save), and
  `tjlogs watch remove DIR` removes it; both restart the watcher. Only the
  folder itself is watched, not its subfolders. Zips already in a folder when
  you add it are left alone. A folder inside another watched folder, or a
  formatted output folder, is refused. Desktop, Documents and iCloud Drive
  may need Full Disk Access for the watcher's Python (see Troubleshooting).
- **Incognito:** when the browser saves no source URL, `name_fallback` accepts
  a zip whose name holds a TJ/TJS ticket id.
- **Ignored zips:** copies and renames of zips already seen, and zips that did
  not come from a browser, are skipped.
- **Failures:** a zip that keeps failing is given up after `max_failures`
  tries, with one notification.
- **Watcher log:** `watcher.log` gets one line per zip, for example
  `✅ TJS….zip → '… - Formatted Logs': 63 logs (Java Backend 37, JS Node 10, AFKL 16)`.
  The sorter's last 20 lines are added only when it fails. The watcher log
  and the launchd logs are rotated at 1 MB, keeping 2 old copies.
- **State cleanup:** `processed.json` forgets zips that were deleted. Their
  download IDs are kept for 90 days, so a copy of a deleted zip is still
  recognised.

## Notifications

The watcher's notifications come from **Log Sorter.app** in the install folder,
so they show the Log Sorter logo (`assets/logo.png`). The installer builds it
from `src/notifier.applescript` with `src/build-notifier.sh`: a background
app with no Dock icon, signed ad hoc on this Mac.

- "Log Sorter" gets its own entry in System Settings > Notifications, where
  you can pick banners or alerts, or turn them off.
- macOS may ask once whether Log Sorter may send notifications.
- To change the logo, replace `assets/logo.png` (square, 1024 px) and run
  `make install`. `assets/logo.svg` is the editable source; other designs are
  in `assets/logo-variants/`.
- If the app is missing, notifications fall back to the plain style.

## Safety

- The formatter only clears folders it created. They hold a hidden marker
  file, or are recognised as output of an older version. It refuses any other
  folder that has files.
- With `--keep-extracted`, zip entries that would land outside the extract
  folder are skipped.

## Troubleshooting

Start with `tjlogs doctor`. It checks the install, Python, the `tjlogs`
command, `config.json`, each site's token (where it comes from and when it
expires; the token is never shown), whether each site answers (no token is
sent; `--offline` skips this), the watcher agent and its folders, macOS
permission errors and failed zips in the last 7 days, and the watcher's state
file. It changes nothing, and prints the command that fixes each problem. It
exits with 1 if anything is broken.


- **Nothing happens after a browser download:** check that the zip was saved
  directly in a watched folder (`tjlogs watch folders`). Then run
  `tjlogs watch log`. If it
  shows "Operation not permitted", add the Python shown by
  `tjlogs watch status` under System Settings > Privacy & Security > Full Disk
  Access, then run `tjlogs watch off` and `tjlogs watch on`.
- **`CERTIFICATE_VERIFY_FAILED`:** Python from python.org has no HTTPS
  certificates until you run `Install Certificates.command` in
  `/Applications/Python 3.x/`. The tools fall back to macOS's own
  certificates (`/etc/ssl/cert.pem`), so this only matters if that file is
  missing; `tjlogs doctor` shows which certificates are used.
- **No notifications:** run `tjlogs watch notify`. If nothing shows, open
  System Settings > Notifications > Log Sorter and turn on Allow
  Notifications (answering "Don't Allow" to the first prompt turns them off).
  Also check that no Focus mode is on.
- **Python not found:** install it from python.org or with
  `brew install python`. Nothing needs reinstalling afterwards.

## Other systems

The watcher and `tjlogs` need macOS (launchd, Keychain, `xattr`). The
formatter and the downloader are plain Python and run anywhere with Python
3.9+:

```bash
python3 src/log_bucket_sorter.py TICKET.zip --safe-names
TJ_AUTH_TOKEN=... python3 src/tj_download.py KEY1 KEY2
```

Outside macOS the token comes from `-c`, an environment variable or
`"token_store": "file"`.

## Development

```bash
make test       # all tests, newest Python
make test39     # all tests on Apple's Python 3.9 (oldest supported)
make install    # install / update this Mac
make bundle     # dist/LogSorter-Installer.zip, built from the last commit
```

Tests use generated sample logs, a fake local server and a throwaway Keychain
service, so they never touch real tokens or sites. Never commit real logs:
they can hold customer data. `.gitignore` keeps out `config.json`, logs and
state files.

## Uninstall

```bash
tjlogs watch off
rm ~/Library/LaunchAgents/com.user.logbucketsorter.plist
rm -rf ~/code/tj-log-tools/app     # or ~/.log_bucket_sorter for a zip install
rm "$(command -v tjlogs)" "$(command -v logwatch)"
security delete-generic-password -s tjlogs -a tripjack
security delete-generic-password -s tjlogs -a qa
```
