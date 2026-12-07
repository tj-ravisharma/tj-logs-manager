LOG SORTER + BULK DOWNLOADER + DOWNLOADS WATCHER  (macOS)
==========================================================

What it does
  1. tjlogs dl  - bulk-downloads probe logs ("Download All") for a list of keys
                  from tripjack.com or qa.technogramsolutions.com, and formats
                  each zip into "<key> - Formatted Logs" as soon as it arrives.
  2. Watcher    - when a log .zip finishes downloading in the browser into
                  ~/Downloads from one of these URLs:
                    - tripjack.com/jsp/probe/downloadAll
                    - qa.technogramsolutions.com/jsp/probe/downloadAll
                  (or, for incognito downloads where no URL is saved, when the
                  file name holds a TJ/TJS ticket id) it creates
                  "<zip_name> - Formatted Logs" next to the zip and shows a
                  notification. Copying or renaming a zip does not trigger it.

Install
  1. Unzip this folder anywhere.
  2. Open Terminal and run:
       bash ~/Downloads/LogSorter-Installer/install.sh
     (change the path to where you unzipped it)
  Needs Python 3.10 or newer (python.org installer or "brew install python").

Bulk download
  tjlogs dl TJS11120000135982 TJ1101198030147      tripjack.com (default)
  tjlogs dl --qa TJS11120000135982                   qa.technogramsolutions.com
  tjlogs dl -f keys.txt                              keys from a file
  tjlogs dl -f sheet.csv --column "booking key"      keys from one CSV column
      Column name is matched ignoring case and extra spaces. Comma, semicolon,
      tab and pipe separated files work. Empty cells and duplicates are skipped.
      A .csv with a header row and no --column is refused, so header names
      are never sent as keys.
  tjlogs dl -c KEY...                                token from clipboard
  Output goes to ./logs (current folder); change with -o DIR.
  Already downloaded / formatted keys are skipped (use --overwrite to redo).
  Results are kept in <output>/_summary.csv (one row per key, with site and
  time; later runs in the same folder update it).

Retry failed keys
  tjlogs dl --retry-failed                 failed keys from ./logs/_summary.csv
  tjlogs dl --retry-failed -o DIR          ... from DIR/_summary.csv
  tjlogs dl --retry-failed path/to.csv     ... from that file (output = its folder)
  Retries keys whose download failed or did not run, and keys whose
  formatting failed (those are downloaded again too). The site is taken
  from the summary; if failures span both sites, add --qa or --site tripjack.
  Add -c if the run failed because the token expired.
  Run "tjlogs dl -h" for all options.

Auth token (first match wins)
  1. -c            the token you last copied. Saved once the site accepts it,
                   so later runs work without -c.
  2. environment   TJ_TOKEN_TRIPJACK / TJ_TOKEN_QA, else TJ_AUTH_TOKEN
                   (or TJ_COOKIE: full Cookie header from the browser)
  3. stored token  macOS Keychain (default): service "tjlogs", account = site.
                   View or delete in Keychain Access (search "tjlogs").
                   With "token_store": "file" in the config, tokens go in
                   ~/.log_bucket_sorter/config.json instead (mode 600).
                   Tokens found in the config file are moved to the Keychain
                   automatically while the Keychain is in use.
  4. hidden prompt
  tjlogs token qa          save the copied token for QA without downloading
  tjlogs token clear qa    delete the stored QA token
  tjlogs config            show the config and where each token is (masked)
  macOS may ask once whether "security" can use the Keychain: Always Allow.

Token expiry
  If the token is a JWT, its expiry time is checked before any download:
    expired       -> stops without sending a request (--ignore-expiry to try anyway)
    expires soon  -> warning, then continues ("expiry_warn_minutes" in the
                     config, default 15)
  Each run prints "expires in ..." next to the token; "tjlogs config" shows
  it for every stored token. Non-JWT tokens show "expiry unknown".
  If a site wants the token as a cookie, set its "auth" to "cookie:<NAME>".

Other commands (any folder)
  tjlogs fmt FILE.zip            format one zip or folder
  tjlogs watch on|off|status|log Downloads watcher (stays as set after reboot)
  logwatch ...                   same as "tjlogs watch ..."

Change watcher URL list
  Edit URL_PATTERNS at the top of ~/.log_bucket_sorter/watch_downloads.py.
  Empty list = process every log zip, from any URL.

If nothing happens after a browser download
  Run "tjlogs watch log". If you see "Operation not permitted", open
  System Settings > Privacy & Security > Full Disk Access, add the python3
  shown at install time, then run "tjlogs watch off" and "tjlogs watch on".

Uninstall
  tjlogs watch off
  rm ~/Library/LaunchAgents/com.user.logbucketsorter.plist
  rm -rf ~/.log_bucket_sorter
  rm "$(command -v tjlogs)" "$(command -v logwatch)"
