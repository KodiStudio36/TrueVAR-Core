#!/usr/bin/env bash
# Turn a fresh archinstall (i3 profile, user `truevar`) into a full TrueVAR unit,
# set up like the reference unit `TrueVAR`.
#
# On the new machine, logged in as truevar (TTY or terminal, NOT with sudo):
#
#   sudo pacman -S --needed git
#   git clone https://github.com/KodiStudio36/TrueVAR-Core.git ~/Documents/TrueVAR-Core
#   bash ~/Documents/TrueVAR-Core/deploy/setup_new_unit.sh [/path/to/truevar-unit-backup-*.tar.gz]
#   sudo reboot
#
# The optional backup (made with deploy/backup_unit.sh on a working unit) brings
# back what git does not have: config/ with google_creds.json, OBS scenes/profile,
# OBS WebSocket settings, IVR settings and scoreboard history.
#
# Safe to run again: every step checks before it changes anything.
set -euo pipefail

BACKUP="${1:-}"
DOCS="$HOME/Documents"
CORE="$DOCS/TrueVAR-Core"
IVR="$DOCS/TrueVAR-IVR"
SHUTTLE="$DOCS/shuttle-go"
DEPLOY="$CORE/deploy"
STAMP="$(date +%Y%m%d-%H%M%S)"

GH="https://github.com/KodiStudio36"

# ---- packages -------------------------------------------------------------
PACMAN_PKGS=(
  # base / tools
  base-devel git go cmake pkgconf gcc wget nano vim neovim htop smartmontools
  btrfs-progs efibootmgr zram-generator sudo
  # desktop: X11 + i3 + GDM
  xorg-server xorg-xinit xorg-xrandr xorg-xset xorg-setxkbmap xterm
  i3-wm i3status i3blocks i3lock dmenu xss-lock xdotool xdg-utils xdg-user-dirs
  gdm kitty fish firefox
  # network
  networkmanager network-manager-applet wpa_supplicant wireless_tools iwd
  # audio
  pipewire pipewire-alsa pipewire-jack pipewire-pulse wireplumber libpulse sof-firmware
  # graphics / video decode (Intel iGPU + generic open drivers, as on the reference unit)
  mesa intel-ucode intel-media-driver libva-intel-driver libva-utils
  vulkan-intel vulkan-radeon vulkan-nouveau
  xf86-video-amdgpu xf86-video-ati xf86-video-nouveau
  # GStreamer (shmsink/rtspsrc/v4l2src/va*/avdec_h264 are all used by TrueVAR)
  gstreamer gst-plugins-base-libs gst-plugins-good gst-plugins-bad-libs
  gst-plugin-va gst-libav gst-plugin-pipewire
  # OBS + Python (venv build deps for PyGObject / pycairo)
  obs-studio python gobject-introspection cairo
  # build deps of the AUR OBS plugins: libobs headers include <simde/...>, but
  # obs-studio only lists simde as a makedepend, so it is not pulled in
  simde meson
)
AUR_PKGS=(obs-gstreamer obs-move-transition)

# ---- helpers --------------------------------------------------------------
say()  { printf '\n\033[1;34m== %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m!! %s\033[0m\n' "$*" >&2; }
die()  { printf '\033[1;31mXX %s\033[0m\n' "$*" >&2; exit 1; }

backup_file() { [ -e "$1" ] && cp -a "$1" "$1.bak-$STAMP" && echo "  backed up $1 -> $1.bak-$STAMP" || true; }

# ---- 0. sanity checks ----------------------------------------------------
[ "$(id -u)" != 0 ] || die "Run as the normal user (truevar), not root/sudo. The script calls sudo itself."
[ -f /etc/arch-release ] || die "This is not Arch Linux."
[ "$(whoami)" = truevar ] || warn "User is '$(whoami)', not 'truevar'. Paths in the i3 config and plugins assume /home/truevar."
[ -z "$BACKUP" ] || [ -f "$BACKUP" ] || die "Backup file not found: $BACKUP"
ping -c1 -W3 archlinux.org >/dev/null 2>&1 || die "No internet. Connect first (nmtui)."

say "Asking for sudo once (kept alive while the script runs)"
sudo -v
while true; do sudo -n true; sleep 50; kill -0 "$$" 2>/dev/null || exit; done 2>/dev/null &
SUDO_KEEPALIVE=$!
trap 'kill $SUDO_KEEPALIVE 2>/dev/null || true' EXIT

# ---- 1. pacman -----------------------------------------------------------
say "1. pacman: enable [multilib], install packages"
if ! grep -q '^\[multilib\]' /etc/pacman.conf; then
  sudo cp -a /etc/pacman.conf "/etc/pacman.conf.bak-$STAMP"
  sudo sed -i '/^#\[multilib\]/{s/^#//;n;s/^#//}' /etc/pacman.conf
  echo "  multilib enabled"
fi
sudo sed -i 's/^#ParallelDownloads.*/ParallelDownloads = 5/' /etc/pacman.conf
sudo pacman -Syu --needed --noconfirm "${PACMAN_PKGS[@]}"

# ---- 2. AUR --------------------------------------------------------------
say "2. yay + AUR packages (${AUR_PKGS[*]})"
if ! command -v yay >/dev/null; then
  tmp="$(mktemp -d)"
  git clone --depth 1 https://aur.archlinux.org/yay.git "$tmp/yay"
  (cd "$tmp/yay" && makepkg -si --noconfirm)
  rm -rf "$tmp"
fi
# obs-move-transition builds with -Werror, and OBS 31+ marks APIs it uses
# (obs_properties_add_button) as deprecated, so the C build fails. Its PKGBUILD
# only relaxes this for C++, so relax it for C too via a makepkg.conf overlay.
# --answerclean All: drop stale CMake caches from earlier failed builds.
aur_conf="$(mktemp)"
cat > "$aur_conf" <<'EOF'
source /etc/makepkg.conf
CFLAGS+=" -Wno-error=deprecated-declarations"
CXXFLAGS+=" -Wno-error=deprecated-declarations"
EOF
yay -S --needed --noconfirm --answerdiff None --answerclean All \
  --makepkgconf "$aur_conf" "${AUR_PKGS[@]}"
rm -f "$aur_conf"

# ---- 3. system settings ----------------------------------------------------
say "3. User groups, services, autologin, zram, time"
sudo usermod -aG wheel,input "$USER"        # input: shuttle-go reads /dev/input/*

# Network: NetworkManager only. systemd-networkd/iwd next to it fight over the
# interfaces and make boot wait for "network online".
sudo systemctl enable NetworkManager.service
for unit in systemd-networkd.service systemd-networkd.socket systemd-networkd-wait-online.service iwd.service; do
  if systemctl is-enabled --quiet "$unit" 2>/dev/null; then
    sudo systemctl disable "$unit" && echo "  disabled $unit"
  fi
done

# Login: GDM, auto-login straight into i3 (kiosk unit).
systemctl is-enabled --quiet lightdm.service 2>/dev/null && sudo systemctl disable lightdm.service
sudo systemctl enable gdm.service
sudo install -d /etc/gdm
if ! sudo grep -q '^AutomaticLogin=' /etc/gdm/custom.conf 2>/dev/null; then
  [ -f /etc/gdm/custom.conf ] && sudo cp -a /etc/gdm/custom.conf "/etc/gdm/custom.conf.bak-$STAMP"
  sudo tee /etc/gdm/custom.conf >/dev/null <<EOF
# GDM configuration storage (TrueVAR: auto-login into i3)
[daemon]
AutomaticLoginEnable=True
AutomaticLogin=$USER

[security]

[xdmcp]

[chooser]

[debug]
EOF
fi
sudo install -d /var/lib/AccountsService/users
sudo tee "/var/lib/AccountsService/users/$USER" >/dev/null <<'EOF'
[User]
Session=i3
XSession=i3
SystemAccount=false
EOF

# zram swap = size of RAM, zstd (same as reference unit)
sudo tee /etc/systemd/zram-generator.conf >/dev/null <<'EOF'
[zram0]
zram-size = ram
compression-algorithm = zstd
EOF

# Slovak QWERTZ as the X11 default. `setxkbmap sk` in the i3 config only reaches
# keyboards present at login; one behind the USB hub appears seconds later (or
# reconnects after a hub reset) and would otherwise fall back to `us`.
sudo localectl set-x11-keymap sk pc105+inet "" terminate:ctrl_alt_bksp

sudo timedatectl set-timezone Europe/Bratislava
sudo timedatectl set-ntp true
sudo systemctl enable systemd-timesyncd.service

xdg-user-dirs-update
git config --global http.version HTTP/1.1

# ---- 4. repositories -------------------------------------------------------
say "4. Repositories in ~/Documents"
mkdir -p "$DOCS"
clone_or_pull() {  # url dir
  if [ -d "$2/.git" ]; then
    git -C "$2" pull --ff-only || warn "could not fast-forward $2 (local changes?), left as is"
  else
    git clone "$1" "$2"
  fi
}
clone_or_pull "$GH/TrueVAR-Core.git" "$CORE"
clone_or_pull "$GH/TrueVAR-IVR.git"  "$IVR"
clone_or_pull "https://github.com/abourget/shuttle-go.git" "$SHUTTLE"   # patched + built in step 7

# ---- 5. dotfiles ---------------------------------------------------------------
say "5. Dotfiles (i3, fish, bash)"
install_dot() {  # src dest
  if [ -f "$2" ] && cmp -s "$1" "$2"; then echo "  $2 up to date"; return; fi
  mkdir -p "$(dirname "$2")"
  backup_file "$2"
  cp "$1" "$2"
  echo "  installed $2"
}
install_dot "$DEPLOY/dotfiles/i3/config"        "$HOME/.config/i3/config"
install_dot "$DEPLOY/dotfiles/fish/config.fish" "$HOME/.config/fish/config.fish"
install_dot "$DEPLOY/dotfiles/bashrc"           "$HOME/.bashrc"

# ---- 6. Python venv ------------------------------------------------------------
say "6. Python venv for TrueVAR-Core (large: torch, openvino, ultralytics; takes a while)"
# The IVR app is started by Core with plain `python`, i.e. inside this same venv.
[ -x "$CORE/.venv/bin/python" ] || python -m venv "$CORE/.venv"
"$CORE/.venv/bin/pip" install --upgrade pip
"$CORE/.venv/bin/pip" install -r "$CORE/requirements.txt"
chmod +x "$CORE/scripts/autostart_main.sh"

# ---- 7. unit fixes (shuttle-go patch+build, key map, no sleep/blanking, USB hubs) ----
say "7. deploy/apply_fixes.sh"
bash "$DEPLOY/apply_fixes.sh" || warn "apply_fixes.sh reported an error. Re-run it after reboot: bash $DEPLOY/apply_fixes.sh"

# ---- 8. restore the per-unit backup ---------------------------------------------
say "8. Restore unit backup (secrets, OBS, settings)"
if [ -n "$BACKUP" ]; then
  tar -C "$HOME" -xf "$BACKUP"   # -xf: works for gzipped and plain tar
  echo "  restored from $BACKUP"
else
  warn "No backup given. Before TrueVAR works you still need:"
  warn "  - $CORE/config/  (incl. google_creds.json)"
  warn "  - ~/.config/obs-studio/basic + plugin_config (scenes, profile, WebSocket)"
  warn "  - $IVR/settings/"
  warn "Make one on a working unit:  bash deploy/backup_unit.sh /path/to/usb"
  warn "then run:                    tar -C ~ -xf /path/to/truevar-unit-backup-*.tar.gz"
fi

# ---- done -------------------------------------------------------------------------
say "Done"
cat <<EOF
Next:
  1. sudo reboot          -> GDM logs in automatically into i3, TrueVAR starts by itself
  2. bash $DEPLOY/check_fixes.sh   (every line should say [OK]; shuttle-go needs the device plugged in)

Hardware reminder (deploy/README.md): keyboard straight into the PC, ShuttleXpress + USB audio on a powered hub.
i3 sends workspaces 1-5 to DP-1 and 6-10 to HDMI-2. Other port names: check 'xrandr' and edit ~/.config/i3/config.
EOF
