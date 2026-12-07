#!/bin/bash
# Installs (or updates) the log tools for the current user:
#   ~/.log_bucket_sorter/   scripts, config.json, watcher state and logs
#   tjlogs, logwatch        commands on PATH (links into ~/.log_bucket_sorter)
#   launchd agent           Downloads watcher
#
# Usage:  bash install.sh        (or "make install" from the repo)
# Safe to run again: config.json, tokens and watcher state are kept, and the
# watcher stays OFF if you had turned it off.
#
# Test hooks: SKIP_LAUNCHD=1 skips launchctl, INSTALL_BIN=DIR picks the command folder.
set -e

ROOT="$(cd "$(dirname "$0")" && pwd)"
SRC="$ROOT/src"
APP="$HOME/.log_bucket_sorter"
LABEL="com.user.logbucketsorter"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"

# ── 1. Copy scripts ──────────────────────────────────────────────────────────
mkdir -p "$APP" "$HOME/Library/LaunchAgents"
for f in log_bucket_sorter.py watch_downloads.py tj_download.py run-python tjlogs; do
  cp "$SRC/$f" "$APP/$f"
done
chmod +x "$APP/run-python" "$APP/tjlogs"
rm -f "$APP/python_path"                       # find Python again on next run
if [ -f "$ROOT/VERSION" ]; then cp "$ROOT/VERSION" "$APP/VERSION"; else echo "unknown" > "$APP/VERSION"; fi
if [ -d "$ROOT/.git" ]; then echo "$ROOT" > "$APP/SOURCE"; else rm -f "$APP/SOURCE"; fi
echo "✔ Scripts installed in $APP  (version $(cat "$APP/VERSION"))"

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

# ── 5. launchd agent: runs the watcher through run-python ────────────────────
HAD_PLIST=0; [ -f "$PLIST" ] && HAD_PLIST=1
WAS_ON=0; launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1 && WAS_ON=1
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>$APP/run-python</string>
        <string>$APP/watch_downloads.py</string>
    </array>
    <key>WatchPaths</key>
    <array>
        <string>$HOME/Downloads</string>
    </array>
    <key>ThrottleInterval</key>
    <integer>5</integer>
    <key>StandardOutPath</key>
    <string>$APP/launchd.out.log</string>
    <key>StandardErrorPath</key>
    <string>$APP/launchd.err.log</string>
</dict>
</plist>
EOF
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
echo "Done. Run 'tjlogs' for all commands. Watcher URLs: tjlogs watch urls"
