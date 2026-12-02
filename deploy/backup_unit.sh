#!/usr/bin/env bash
# Save everything about a TrueVAR unit that is NOT in git, so a freshly
# installed unit can get it back with:  bash deploy/setup_new_unit.sh <backup.tar.gz>
#
#   bash deploy/backup_unit.sh                 # writes ~/truevar-unit-backup-<host>-<date>.tar.gz
#   bash deploy/backup_unit.sh /run/media/...  # writes into that folder (e.g. a USB stick)
#
# ⚠ The archive contains config/google_creds.json (Firebase service-account key)
#   and the OBS WebSocket password. Keep it on a USB stick, never in git.
set -euo pipefail

DEST_DIR="${1:-$HOME}"
CORE="$HOME/Documents/TrueVAR-Core"
IVR="$HOME/Documents/TrueVAR-IVR"
OUT="$DEST_DIR/truevar-unit-backup-$(cat /etc/hostname 2>/dev/null || echo unit)-$(date +%Y%m%d-%H%M%S).tar.gz"

items=()
add() { [ -e "$HOME/$1" ] && items+=("$1") || echo "  (skip, not found: ~/$1)"; }

echo "Collecting:"
add "Documents/TrueVAR-Core/config"            # plugin settings + google_creds.json
add "Documents/TrueVAR-Core/data"              # scoreboard history
add "Documents/TrueVAR-IVR/settings"           # IVR settings (git-ignored)
add ".config/obs-studio/basic"                 # OBS scene collections + profile
add ".config/obs-studio/plugin_config"         # obs-websocket config (password!)
add ".config/obs-studio/global.ini"
add ".config/obs-studio/user.ini"
printf '  %s\n' "${items[@]}"

tar -C "$HOME" -czf "$OUT" "${items[@]}"
chmod 600 "$OUT"
echo
echo "Backup written: $OUT ($(du -h "$OUT" | cut -f1))"
echo "It contains secrets. Copy it to a USB stick, not to git."
