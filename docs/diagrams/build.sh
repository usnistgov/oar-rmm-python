#!/bin/bash
# Renders every docs/diagrams/src/*.html page to a 2x PNG in docs/diagrams/.
# Needs Google Chrome (override the path with CHROME=/path/to/chrome).
set -euo pipefail
cd "$(dirname "$0")"

CHROME="${CHROME:-/Applications/Google Chrome.app/Contents/MacOS/Google Chrome}"
[ -x "$CHROME" ] || { echo "Chrome not found at: $CHROME" >&2; exit 1; }

for page in src/*.html; do
  name="$(basename "$page" .html)"
  url="file://$PWD/$page"
  # Each page records its own size in <html data-w data-h> so the shot fits exactly.
  dom="$("$CHROME" --headless=new --disable-gpu --hide-scrollbars --dump-dom "$url" 2>/dev/null)"
  w="$(echo "$dom" | grep -o 'data-w="[0-9]*"' | head -1 | grep -o '[0-9]*')"
  h="$(echo "$dom" | grep -o 'data-h="[0-9]*"' | head -1 | grep -o '[0-9]*')"
  "$CHROME" --headless=new --disable-gpu --hide-scrollbars --force-device-scale-factor=2 \
    --window-size="${w},${h}" --screenshot="$PWD/$name.png" "$url" >/dev/null 2>&1
  echo "$name.png  (${w}x${h} @2x)"
done
