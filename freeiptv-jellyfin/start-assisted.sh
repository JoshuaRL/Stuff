#!/usr/bin/env bash
set -euo pipefail
export DISPLAY=:99
Xvfb :99 -screen 0 1280x900x24 &
fluxbox >/tmp/fluxbox.log 2>&1 &
x11vnc -display :99 -forever -shared -nopw -rfbport 5900 >/tmp/x11vnc.log 2>&1 &
websockify --web=/usr/share/novnc/ 6080 localhost:5900 >/tmp/novnc.log 2>&1 &
sleep 2
CHROME=/ms-playwright/chromium-1169/chrome-linux/chrome
if [ ! -x "$CHROME" ]; then
  CHROME=$(find /ms-playwright -path '*/chrome-linux/chrome' -type f | head -1)
fi
"$CHROME" --no-sandbox --disable-dev-shm-usage --remote-debugging-port=9222 --user-data-dir=/tmp/chrome-profile --no-first-run --no-default-browser-check --start-maximized --lang=en-US "https://freeiptv2023-d.ottc.xyz/" >/tmp/chrome.log 2>&1 &
sleep 4
echo "noVNC ready on :6080 - browser launched for user (CDP watcher attached)"
exec python3 /home/joshua/stack/freeiptv/worker/refresh.py --mode human --cdp http://127.0.0.1:9222
