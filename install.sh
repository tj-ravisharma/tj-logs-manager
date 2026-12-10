#!/bin/bash
# Installs (or updates) the log tools for the current user:
#   install folder          scripts, config.json, watcher state and logs:
#                             <repo>/app            when run from the git repo
#                             ~/.log_bucket_sorter  when run from the installer zip
#                             (TJLOGS_APP=DIR picks another folder)
#   tjlogs, logwatch        commands on PATH (links into the install folder)
#   launchd agent           watcher for ~/Downloads (and any folders added with
#                           "tjlogs watch add DIR")
#
# Usage:  bash install.sh        (or "make install" from the repo)
# Safe to run again: config.json, tokens and watcher state are kept, and the
# watcher stays OFF if you had turned it off.
#
# Test hooks: SKIP_LAUNCHD=1 skips launchctl, INSTALL_BIN=DIR picks the command folder.
set -e

ROOT="$(cd "$(dirname "$0")" && pwd)"
SRC="$ROOT/src"
OLD_APP="$HOME/.log_bucket_sorter"
if [ -n "$TJLOGS_APP" ]; then APP="$TJLOGS_APP"
elif [ -d "$ROOT/.git" ]; then APP="$ROOT/app"
else APP="$OLD_APP"; fi
LABEL="com.user.logbucketsorter"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"
HAD_PLIST=0; [ -f "$PLIST" ] && HAD_PLIST=1
WAS_ON=0; launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1 && WAS_ON=1

# ── 0. Moving from the old install folder: bring settings, state and logs ───
if [ "$APP" != "$OLD_APP" ] && [ -d "$OLD_APP" ]; then
  [ -z "$SKIP_LAUNCHD" ] && launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
  mkdir -p "$APP"
  for f in config.json credentials.json processed.json runs.json watcher.log watcher.log.1 watcher.log.2 \
           launchd.out.log launchd.err.log; do
    if [ -f "$OLD_APP/$f" ] && [ ! -f "$APP/$f" ]; then cp -p "$OLD_APP/$f" "$APP/$f"; fi
  done
  # Keep the old folder in the Trash rather than deleting it outright.
  trash="$HOME/.Trash/log_bucket_sorter-old-$(date +%Y%m%d-%H%M%S)"
  mv "$OLD_APP" "$trash"
  echo "✔ Moved settings, state and logs from ~/.log_bucket_sorter to $APP"
  echo "  (old folder is in the Trash: $(basename "$trash"))"
fi

# ── 1. Copy scripts ──────────────────────────────────────────────────────────
mkdir -p "$APP" "$HOME/Library/LaunchAgents"
for f in log_bucket_sorter.py watch_downloads.py tj_download.py doctor.py run-python tjlogs; do
  cp "$SRC/$f" "$APP/$f"
done
chmod +x "$APP/run-python" "$APP/tjlogs"
rm -f "$APP/python_path"                       # find Python again on next run
if [ -f "$ROOT/VERSION" ]; then cp "$ROOT/VERSION" "$APP/VERSION"; else echo "unknown" > "$APP/VERSION"; fi
if [ -d "$ROOT/.git" ]; then echo "$ROOT" > "$APP/SOURCE"; else rm -f "$APP/SOURCE"; fi
echo "✔ Scripts installed in $APP  (version $(cat "$APP/VERSION"))"

# Notifier app: shows the watcher's notifications with the Log Sorter icon.
if [ -f "$ROOT/assets/logo.png" ] && bash "$SRC/build-notifier.sh" "$ROOT/assets/logo.png" "$APP" 2>/dev/null; then
  echo "✔ Notifications: $APP/Log Sorter.app (test with: tjlogs watch notify)"
else
  rm -rf "$APP/Log Sorter.app"
  echo "• Notifications: plain style (couldn't build Log Sorter.app)"
fi

# ── 2. Python ────────────────────────────────────────────────────────────────
if ! PY="$("$APP/run-python" --which)"; then
  echo "   Install Python, then run this again."
  exit 1
fi
echo "✔ Python: $PY ($("$PY" --version 2>&1)) - found again automatically if it changes"

# ── 3. Commands on PATH (links, so updates apply without reinstalling them) ──
BIN="${INSTALL_BIN:-}"
if [ -z "$BIN" ]; then
  for d in /opt/homebrew/bin /usr/local/bin; do
    if [ -d "$d" ] && [ -w "$d" ]; then BIN="$d"; break; fi
  done
fi
if [ -z "$BIN" ]; then
  BIN="$HOME/.local/bin"
  if ! grep -qs 'HOME/.local/bin' "$HOME/.zshrc"; then
    echo 'export PATH="$HOME/.local/bin:$PATH"' >> "$HOME/.zshrc"
    echo "✔ Added ~/.local/bin to PATH in ~/.zshrc (open a new terminal)"
  fi
fi
mkdir -p "$BIN"
ln -sfn "$APP/tjlogs" "$BIN/tjlogs"
printf '#!/bin/bash\n# logwatch - alias for "tjlogs watch"\nexec tjlogs watch "$@"\n' > "$BIN/logwatch"
chmod +x "$BIN/logwatch"
echo "✔ Commands: $BIN/tjlogs, $BIN/logwatch"

# ── 4. Config: add missing settings, keep everything already there ──────────
"$APP/run-python" "$APP/tj_download.py" --init-config >/dev/null
echo "✔ Config: $APP/config.json (your settings and tokens kept)"
echo "✔ qa login: $APP/credentials.json (kept; ignored by git)"

# ── 5. launchd agent: runs the watcher through run-python ────────────────────
# Built from the watched folders in config.json (tjlogs watch add|remove DIR).
"$APP/run-python" "$APP/watch_downloads.py" --write-plist
plutil -lint "$PLIST" >/dev/null
echo "✔ Agent: $PLIST"

# ── 6. First install only: ignore zips already in Downloads ─────────────────
if [ ! -f "$APP/processed.json" ]; then
  "$APP/run-python" "$APP/watch_downloads.py" --init
fi

# ── 7. Start, restart or leave off ──────────────────────────────────────────
if [ -z "$SKIP_LAUNCHD" ]; then
  if [ "$WAS_ON" = 1 ]; then
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    launchctl bootstrap "$DOMAIN" "$PLIST"
    echo "✔ Watcher restarted (ON)"
  elif [ "$HAD_PLIST" = 1 ]; then
    echo "• Watcher left OFF (as you had it). Turn on with: tjlogs watch on"
  else
    launchctl enable "$DOMAIN/$LABEL"
    launchctl bootstrap "$DOMAIN" "$PLIST"
    echo "✔ Watcher is ON"
  fi
fi

echo
echo "Done. Run 'tjlogs' for all commands, 'tjlogs doctor' to check the setup."
