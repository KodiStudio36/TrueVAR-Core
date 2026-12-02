#!/usr/bin/env bash
# Read-only health check for the fixes in deploy/README.md. No sudo needed.
DEPLOY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SHUTTLE_GO_DIR="${SHUTTLE_GO_DIR:-$HOME/Documents/shuttle-go}"
export DISPLAY="${DISPLAY:-:0}"
ok()  { printf '  [OK]   %s\n' "$*"; }
bad() { printf '  [FIX]  %s\n' "$*"; }

echo "Stuck Shift"
n=$(pgrep -cx shuttle-go || true)
case "$n" in
  1) ok "exactly one shuttle-go running" ;;
  0) bad "shuttle-go not running (is TrueVAR running and the ShuttleXpress plugged in?)" ;;
  *) bad "$n shuttle-go processes running — must be 1: $(pgrep -ax shuttle-go | tr '\n' ';')" ;;
esac
if pgrep -ax shuttle-go >/dev/null; then
  for pid in $(pgrep -x shuttle-go); do
    parent=$(ps -o comm= -p "$(ps -o ppid= -p "$pid" | tr -d ' ')")
    [ "$parent" = python ] && ok "pid $pid started by TrueVAR" || bad "pid $pid started by '$parent', not TrueVAR"
  done
fi
[ -f /etc/udev/rules.d/99-shuttle-go.rules ] && bad "udev rule 99-shuttle-go.rules still present" || ok "no shuttle-go udev rule"
[ -f "$HOME/.config/systemd/user/shuttle-go.service" ] && bad "user unit shuttle-go.service still present" || ok "no shuttle-go user unit"
grep -q -- '--clearmodifiers' "$SHUTTLE_GO_DIR/mapper.go" 2>/dev/null && bad "shuttle-go source still uses --clearmodifiers" || ok "shuttle-go source patched"
[ "$SHUTTLE_GO_DIR/shuttle-go" -nt "$SHUTTLE_GO_DIR/mapper.go" ] && ok "shuttle-go binary newer than source" || bad "shuttle-go binary older than source — rebuild"
cmp -s "$HOME/.shuttle-go.json" "$DEPLOY_DIR/shuttle-go/shuttle-go.json" && ok "~/.shuttle-go.json matches deploy copy" || bad "~/.shuttle-go.json differs from deploy/shuttle-go/shuttle-go.json"

echo "Sleep / blanking"
for t in sleep suspend hibernate hybrid-sleep suspend-then-hibernate; do
  [ "$(systemctl is-enabled $t.target 2>/dev/null)" = masked ] && ok "$t.target masked" || bad "$t.target not masked"
done
[ -f /etc/systemd/logind.conf.d/10-truevar-no-sleep.conf ] && ok "logind no-sleep drop-in" || bad "logind no-sleep drop-in missing"
[ -f /etc/X11/xorg.conf.d/10-truevar-no-blanking.conf ] && ok "Xorg no-blanking conf" || bad "Xorg no-blanking conf missing"
if command -v xset >/dev/null && xset q >/dev/null 2>&1; then
  xset q | grep -q 'DPMS is Disabled' && ok "DPMS disabled" || bad "DPMS enabled"
  xset q | grep -qE 'timeout:  0 ' && ok "screensaver timeout 0" || bad "screensaver timeout not 0"
fi

echo "AI cameraman"
gst-inspect-1.0 avdec_h264 >/dev/null 2>&1 && ok "avdec_h264 (gst-libav) installed — AI camera decodes on CPU" \
  || bad "avdec_h264 missing: sudo pacman -S gst-libav (else ~5 frames lost every keyframe = skip every 2 s)"
st=$(curl -s -m 2 localhost:8000/api/diagnostics/status 2>/dev/null)
[ -n "$st" ] && echo "  (live per-stage numbers: logs/diagnostics/session-*.jsonl, 'stats' lines)"

echo "USB hub (hardware)"
resets=$(journalctl -k -b --no-pager 2>/dev/null | grep -cE 'usb [0-9-]+\.[0-9]+: (reset|USB disconnect)')
[ "${resets:-0}" -lt 5 ] && ok "$resets USB resets/disconnects behind hubs this boot" \
  || bad "$resets USB resets/disconnects behind hubs this boot — check cables / use a powered hub / plug keyboard into the PC directly"
