#!/bin/bash
# Copies the project plist to ~/Library/LaunchAgents/ then reloads the job.
# Run this any time you update com.sfpark.booker.plist.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLIST_SRC="$SCRIPT_DIR/com.sfpark.booker.plist"
PLIST_DST=~/Library/LaunchAgents/com.sfpark.booker.plist

cp "$PLIST_SRC" "$PLIST_DST"
echo "Copied plist: $PLIST_SRC → $PLIST_DST"

launchctl bootout gui/$(id -u) "$PLIST_DST" 2>/dev/null || true
launchctl bootstrap gui/$(id -u) "$PLIST_DST"
launchctl list | grep -i sfpark
echo "Done. Launchd job reloaded."
