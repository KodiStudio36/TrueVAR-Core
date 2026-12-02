#!/usr/bin/env bash
# TrueVAR unit fixes: stuck Shift (ShuttleXpress) + unwanted sleep/blanking.
# See deploy/README.md for the why. Safe to run more than once.
#
#   bash deploy/apply_fixes.sh               # user part, then system part (asks for sudo)
#   bash deploy/apply_fixes.sh --user-only   # no sudo needed
#   bash deploy/apply_fixes.sh --system-only # only the sudo part
#
# Run it as the kiosk user (truevar), NOT with sudo in front.
set -euo pipefail

DEPLOY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SHUTTLE_GO_DIR="${SHUTTLE_GO_DIR:-$HOME/Documents/shuttle-go}"
I3_CONFIG="${I3_CONFIG:-$HOME/.config/i3/config}"
STAMP="$(date +%Y%m%d-%H%M%S)"

do_user=1; do_system=1
case "${1:-}" in
  --user-only)   do_system=0 ;;
  --system-only) do_user=0 ;;
  "") ;;
  *) echo "unknown option: $1" >&2; exit 2 ;;
esac

if [ "$(id -u)" = 0 ]; then
  echo "Run this as the normal user (it calls sudo itself)." >&2; exit 1
fi

say() { printf '\n== %s\n' "$*"; }

user_part() {
  say "1. Stop the duplicate shuttle-go systemd user service"
  systemctl --user disable --now shuttle-go.service 2>/dev/null || true
  unit="$HOME/.config/systemd/user/shuttle-go.service"
  if [ -f "$unit" ]; then
    mv "$unit" "$unit.disabled-$STAMP"
    echo "moved $unit -> $unit.disabled-$STAMP"
  fi
  systemctl --user daemon-reload
  echo "TrueVAR's Shuttle Xpress plugin is now the only thing that starts shuttle-go."

  say "2. Patch shuttle-go (drop xdotool --clearmodifiers) and rebuild"
  if [ ! -d "$SHUTTLE_GO_DIR" ]; then
    echo "!! $SHUTTLE_GO_DIR not found — set SHUTTLE_GO_DIR=... and re-run" >&2; exit 1
  fi
  if grep -q -- '--clearmodifiers' "$SHUTTLE_GO_DIR/mapper.go"; then
    git -C "$SHUTTLE_GO_DIR" apply "$DEPLOY_DIR/shuttle-go/no-clearmodifiers.patch"
    echo "patch applied"
  else
    echo "already patched"
  fi
  [ -f "$SHUTTLE_GO_DIR/shuttle-go" ] && cp "$SHUTTLE_GO_DIR/shuttle-go" "$SHUTTLE_GO_DIR/shuttle-go.bak-$STAMP"
  (cd "$SHUTTLE_GO_DIR" && go build -o shuttle-go .)
  echo "built $SHUTTLE_GO_DIR/shuttle-go"

  say "3. Install the IVR shuttle key map to ~/.shuttle-go.json"
  if [ -f "$HOME/.shuttle-go.json" ] && ! cmp -s "$HOME/.shuttle-go.json" "$DEPLOY_DIR/shuttle-go/shuttle-go.json"; then
    cp "$HOME/.shuttle-go.json" "$HOME/.shuttle-go.json.bak-$STAMP"
    echo "old config backed up to ~/.shuttle-go.json.bak-$STAMP"
  fi
  cp "$DEPLOY_DIR/shuttle-go/shuttle-go.json" "$HOME/.shuttle-go.json"

  say "4. i3: one xset call + emergency 'unstick modifiers' key"
  if [ -f "$I3_CONFIG" ]; then
    cp "$I3_CONFIG" "$I3_CONFIG.bak-$STAMP"
    # The three separate xset execs run in parallel and overwrite each other.
    sed -i -E '/^exec --no-startup-id xset (s off|-dpms|s noblank)$/d' "$I3_CONFIG"
    if ! grep -q 'TrueVAR: screen never blanks' "$I3_CONFIG"; then
      cat >> "$I3_CONFIG" <<'EOF'

# TrueVAR: screen never blanks (also enforced by /etc/X11/xorg.conf.d/10-truevar-no-blanking.conf)
exec --no-startup-id xset s off s noblank -dpms
EOF
    fi
    if ! grep -q 'TrueVAR: unstick modifiers' "$I3_CONFIG"; then
      cat >> "$I3_CONFIG" <<'EOF'

# TrueVAR: unstick modifiers — Super+Esc releases a "stuck" Shift/Ctrl/Alt.
# Bound with and without Shift, because a stuck Shift turns Super+Esc into Super+Shift+Esc.
bindsym $mod+Escape exec --no-startup-id xdotool keyup Shift_L Shift_R Control_L Control_R Alt_L ISO_Level3_Shift
bindsym $mod+Shift+Escape exec --no-startup-id xdotool keyup Shift_L Shift_R Control_L Control_R Alt_L ISO_Level3_Shift
EOF
    fi
    echo "i3 config updated (backup: $I3_CONFIG.bak-$STAMP). Reload i3 with Super+Shift+c."
  else
    echo "!! $I3_CONFIG not found, skipped"
  fi
}

system_part() {
  say "4b. CPU H.264 decoder for the AI cameraman (gst-libav / avdec_h264)"
  # Without it the AI camera silently falls back to GPU decode + VA read-back, whose
  # 3-frame queue overflows on every keyframe burst: ~5 frames lost every 2 s (a skip).
  if gst-inspect-1.0 avdec_h264 >/dev/null 2>&1; then
    echo "already installed"
  else
    sudo pacman -S --needed --noconfirm gst-libav
  fi

  say "5. Remove the udev rule that auto-starts shuttle-go.service"
  if [ -f /etc/udev/rules.d/99-shuttle-go.rules ]; then
    sudo mv /etc/udev/rules.d/99-shuttle-go.rules "/root/99-shuttle-go.rules.disabled-$STAMP"
    echo "moved to /root/99-shuttle-go.rules.disabled-$STAMP"
  else
    echo "not present"
  fi

  say "6. Keep the USB hubs from autosuspending"
  sudo install -m 644 "$DEPLOY_DIR/system/usb-hub-no-autosuspend.rules" \
    /etc/udev/rules.d/90-truevar-usb-hub-no-autosuspend.rules
  sudo udevadm control --reload
  sudo udevadm trigger --subsystem-match=usb --action=change || true

  say "7. Never suspend/hibernate (logind + masked sleep targets)"
  sudo install -d /etc/systemd/logind.conf.d
  sudo install -m 644 "$DEPLOY_DIR/system/logind-no-sleep.conf" \
    /etc/systemd/logind.conf.d/10-truevar-no-sleep.conf
  sudo systemctl mask sleep.target suspend.target hibernate.target \
    hybrid-sleep.target suspend-then-hibernate.target

  say "8. Never blank the screen (Xorg)"
  sudo install -d /etc/X11/xorg.conf.d
  sudo install -m 644 "$DEPLOY_DIR/system/xorg-no-blanking.conf" \
    /etc/X11/xorg.conf.d/10-truevar-no-blanking.conf

  echo
  echo "logind and Xorg settings take effect after a REBOOT (restarting logind live can kill the session)."
}

[ "$do_user" = 1 ] && user_part
[ "$do_system" = 1 ] && system_part

say "Done. Check with: bash $DEPLOY_DIR/check_fixes.sh"
