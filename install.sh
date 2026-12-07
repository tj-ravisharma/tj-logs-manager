#!/bin/bash
# Installs the log sorter + Downloads watcher + "logwatch" command for the current user.
# Usage:  bash install.sh
set -e

SRC="$(cd "$(dirname "$0")" && pwd)"
APP="$HOME/.log_bucket_sorter"
LABEL="com.user.logbucketsorter"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"

# ── 1. Find Python 3.10+ ─────────────────────────────────────────────────────
PY=""
for c in $(which -a python3 2>/dev/null) \
         /Library/Frameworks/Python.framework/Versions/*/bin/python3 \
         /opt/homebrew/bin/python3 /usr/local/bin/python3; do
  [ -x "$c" ] || continue
  if "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)' 2>/dev/null; then
    PY="$c"; break
  fi
done
if [ -z "$PY" ]; then
  echo "❌ Python 3.10 or newer not found. Install it from https://www.python.org/downloads/ or 'brew install python', then re-run."
  exit 1
fi
echo "✔ Python: $PY ($("$PY" --version))"

# ── 2. Copy scripts ──────────────────────────────────────────────────────────
mkdir -p "$APP" "$HOME/Library/LaunchAgents"
cp "$SRC/log_bucket_sorter.py" "$SRC/watch_downloads.py" "$SRC/tj_download.py" "$APP/"
sed "s|__PYTHON__|$PY|" "$SRC/tjlogs" > "$APP/tjlogs"
echo "✔ Scripts copied to $APP"

# ── 3. Install "logwatch" command into a folder on PATH ──────────────────────
BIN=""
for d in /opt/homebrew/bin /usr/local/bin; do
  if [ -d "$d" ] && [ -w "$d" ]; then BIN="$d"; break; fi
done
if [ -z "$BIN" ]; then
  BIN="$HOME/.local/bin"
  mkdir -p "$BIN"
  if ! grep -qs 'HOME/.local/bin' "$HOME/.zshrc"; then
    echo 'export PATH="$HOME/.local/bin:$PATH"' >> "$HOME/.zshrc"
    echo "✔ Added ~/.local/bin to PATH in ~/.zshrc (open a new terminal)"
  fi
fi
cp "$APP/tjlogs" "$BIN/tjlogs"
printf '#!/bin/bash\n# logwatch - alias for "tjlogs watch"\nexec tjlogs watch "$@"\n' > "$BIN/logwatch"
chmod +x "$BIN/tjlogs" "$BIN/logwatch"
echo "✔ Commands installed: $BIN/tjlogs  (and $BIN/logwatch alias)"

# ── 4. Write launchd agent ───────────────────────────────────────────────────
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>$PY</string>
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
echo "✔ Agent written: $PLIST"

# ── 5. Ignore zips already in Downloads, then start ─────────────────────────
"$PY" "$APP/watch_downloads.py" --init
if [ -z "$SKIP_LAUNCHD" ]; then
  launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
  launchctl enable "$DOMAIN/$LABEL"
  launchctl bootstrap "$DOMAIN" "$PLIST"
  echo "✔ Watcher is ON"
fi

echo
echo "Done. Run 'tjlogs' for all commands:"
echo "  tjlogs dl KEY... [--qa] [-c]     bulk download + format"
echo "  tjlogs watch on|off|status|log   Downloads watcher"
echo "URL list: edit URL_PATTERNS in $APP/watch_downloads.py"
