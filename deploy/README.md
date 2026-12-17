# Setting up a NEW unit from a clean Arch install

1. **archinstall**: UEFI, best-effort layout on the whole disk with **btrfs + subvolumes + compression**, swap (zram) **on**,
   bootloader **Limine**, profile **Desktop → i3-wm** (Intel graphics, greeter **gdm**), audio **pipewire**, kernel **linux**,
   network **NetworkManager**, user **truevar** with sudo, timezone **Europe/Bratislava**, extra packages `git`.
2. On a working unit, save what is not in git (secrets, OBS scenes/profile, settings) to a USB stick:
   `bash deploy/backup_unit.sh /run/media/truevar/<usb>`
3. On the new unit, logged in as **truevar** (not with sudo):

```bash
git clone https://github.com/KodiStudio36/TrueVAR-Core.git ~/Documents/TrueVAR-Core
bash ~/Documents/TrueVAR-Core/deploy/setup_new_unit.sh /run/media/truevar/<usb>/truevar-unit-backup-*.tar.gz
sudo reboot
bash ~/Documents/TrueVAR-Core/deploy/check_fixes.sh
```

**System check** — finds what is wrong on a unit (cables, cameras, capture card, audio devices / silence, OBS
settings, overlays, encoder, displays, USB, disk…) and says how to fix it. Dashboard: **System Check** button
(it also runs by itself ~45 s after every boot; reports in `logs/system_check/`). Before boot, from a terminal:

```bash
cd ~/Documents/TrueVAR-Core && .venv/bin/python -m core.system_check --problems
```

`setup_new_unit.sh` installs all packages (+ yay, `obs-gstreamer`, `obs-move-transition`), sets GDM auto-login into i3,
NetworkManager only, zram, clones TrueVAR-IVR and shuttle-go, installs the dotfiles from `deploy/dotfiles/`, builds the
Core venv from `requirements.txt`, runs `apply_fixes.sh`, and restores the backup. It is safe to run again.

---

# TrueVAR unit fixes: stuck Shift, "sleep mode", AI cameraman skips

These fixes were worked out on unit `TrueVAR` on 2026-12-02. Apply them to every unit.

**Quick version:**

```bash
cd ~/Documents/TrueVAR-Core && git pull
bash deploy/apply_fixes.sh        # run as truevar, NOT with sudo; it asks for the sudo password
sudo reboot
bash deploy/check_fixes.sh        # every line should say [OK]
```

---

## 1. Stuck Shift

### What happens
Sometimes the system behaves as if Shift is held down, even though no one is pressing it.

### Cause 1: two copies of the ShuttleXpress driver (main cause)
Two copies of `shuttle-go` ran at the same time, both reading the same ShuttleXpress:

| Who started it | How |
|---|---|
| TrueVAR's **Shuttle Xpress** plugin (`plugins/core/shuttle_xpress`) | intended |
| systemd user unit `~/.config/systemd/user/shuttle-go.service` | started automatically by `/etc/udev/rules.d/99-shuttle-go.rules` (`SYSTEMD_USER_WANTS`) whenever the device is plugged in |

Each jog or shuttle event was therefore sent **twice at the same moment** as `xdotool key --clearmodifiers …`. The ring bindings `S3` / `S-3` send **Shift+Right / Shift+Left** (IVR "jump 1 s"), so xdotool has to press Shift for them. This is how Shift gets stuck:

1. Copy A presses Shift.
2. Copy B checks the modifiers, sees A's Shift, releases it temporarily (`--clearmodifiers`), sends its key, and then **presses Shift again** to restore it.
3. A has already released Shift, so the X server is left with Shift held. No real key-up ever comes to clear it.

`--clearmodifiers` alone can cause the same thing with only one copy, if the operator holds Shift on the keyboard (IVR uses Shift+Left/Right) while using the shuttle.

### Cause 2: unstable USB hub (hardware, makes it worse)
The keyboard, ShuttleXpress and USB audio device share one cheap bus-powered hub (`1a40:0101`, "USB2.0 HUB"). The kernel log shows it resetting devices many times per session: on 2026-12-02 there were 26 ShuttleXpress resets and 4 keyboard resets within 20 minutes. If the keyboard is reset while a key is held, the key-up can be lost.

### Fixes
| Change | Where |
|---|---|
| Removed the udev rule and the `shuttle-go.service` user unit. Only TrueVAR starts shuttle-go now (it already restarts it on crash or replug) | `apply_fixes.sh` steps 1 + 5 |
| The Shuttle Xpress plugin now stops any shuttle-go it didn't start before launching its own, and logs a warning. A unit that misses step 5 still ends up with one copy | `plugins/core/shuttle_xpress/plugin.py` (`_stop_foreign_instances`) |
| Removed `--clearmodifiers` from shuttle-go's xdotool call, then rebuilt | `deploy/shuttle-go/no-clearmodifiers.patch` (applies to upstream `abourget/shuttle-go`) |
| Shuttle key map tracked in git (same bindings as before, readable key names) | `deploy/shuttle-go/shuttle-go.json` → `~/.shuttle-go.json` |
| USB hubs never autosuspend | `deploy/system/usb-hub-no-autosuspend.rules` |
| Emergency key: **Super+Esc** releases stuck Shift/Ctrl/Alt/AltGr | i3 config (step 4) |

**Hardware, do on every unit:** plug the **keyboard straight into a port on the PC**, not into the hub. Put the ShuttleXpress and USB audio on a **powered** hub, or also directly on the PC.

### ShuttleXpress → IVR key map
`~/.shuttle-go.json` only works while the focused window title is `Instant Video Replay`. Everywhere else, the shuttle sends nothing.

| Shuttle | Sends | IVR action (`key_binds` in `config/plugins/Instant Video Replay.json`) |
|---|---|---|
| Jog wheel left / right | `Left` / `Right` | frame back / forward |
| Shuttle ring position −3 / +3 | `Shift+Left` / `Shift+Right` | jump 1 s back / forward |
| Button F5 | `space` | play / pause |
| Button F6 | `e` | next camera |
| Button F7 | `w` | toggle external screen |
| Button F8 | `r` | open/close replay |
| Button F9 | `n` | record (double-tap) |

IVR compares the key **and its modifiers** exactly (`interface/main_window.py`, `QKeySequence(event.modifiers() | event.key())`). IVR's `"R"` means the plain `r` key, so the shuttle must send **lowercase** letters: an uppercase `R` arrives as Shift+R and is ignored. If you change `key_binds` in Core, change `deploy/shuttle-go/shuttle-go.json` to match and re-run step 3.

`~/Documents/shuttle-go/.shuttle-go.json` is the upstream Lightworks sample. **Nothing uses it.** The live file is `~/.shuttle-go.json`, because the plugin's `config_path` is `null`, so shuttle-go reads `$HOME/.shuttle-go.json`.

---

## 2. "Sleep mode"

### What we found
- **Nothing on the system blocked suspend.** The i3 lines `xset s off`, `xset -dpms` and `xset s noblank` only stop **screen blanking**. `logind.conf` and `sleep.conf` were unchanged, and no sleep targets were masked.
- The journal goes back to March 2026 and shows **no system suspend ever happened**. Every session ended in a normal power-off, several right after "Power key pressed". So what operators call "sleep" is most likely the **screen** going dark.
- The three `xset` lines ran **in parallel** and overwrote each other: `prefer blanking` stayed `yes`. They also only run once, when i3 starts.

### Fixes
| Change | File |
|---|---|
| One `xset s off s noblank -dpms` call instead of three parallel ones | i3 config (step 4) |
| Xorg blank/standby/suspend/off timeouts = 0 from X server start | `deploy/system/xorg-no-blanking.conf` → `/etc/X11/xorg.conf.d/10-truevar-no-blanking.conf` |
| logind ignores suspend/hibernate keys, lid switch and idle | `deploy/system/logind-no-sleep.conf` → `/etc/systemd/logind.conf.d/10-truevar-no-sleep.conf` |
| `sleep/suspend/hibernate/hybrid-sleep/suspend-then-hibernate.target` masked, so nothing can suspend the PC | `systemctl mask …` (step 7) |

The **power button still powers off** the PC on purpose. If a unit "goes to sleep" after these fixes, write down what the screen shows ("No signal"? black but the mouse wakes it? frozen?) and check `journalctl -b -1 | tail -50` after the reboot.

---

## 3. AI cameraman skips every ~2 s

### What happens
The AI camera (kyorugi or poomsae) visibly skips every 1–2 s. The raw cameras are smooth.

### Cause (measured with Pipeline Diagnostics on 2026-12-02)
- The cameras send a keyframe every **2.00 s** (GOP). After each keyframe the H.264 decoder produces nothing
  for **~300 ms**, then catches up with a burst of ~9 frames. This happens on every IP camera. The normal camera
  outputs absorb it with their 2 s shm queue.
- **`gst-libav` was not installed**, so `avdec_h264` was missing. The AI cameraman then **falls back to GPU
  decode + VA→CPU read-back** (`ai_cameraman_extension.py`), and that branch's first queue holds only 3 frames.
  Every keyframe burst overflowed it: **~5 frames dropped every 2 s** (≈27 fps reached the renderer instead of 30).
  That is the skip. The renderer itself had 0 late frames and 0 holes.
- The only sign of this was a warning line in the log: `CPU decoder (avdec_h264) not installed — using the GPU decoder`.

### Fix
`sudo pacman -S gst-libav`, then restart TrueVAR (`apply_fixes.sh` step 4b does the install). The AI camera then
decodes on the CPU with 16-frame queues, and the burst fits.

### Verify
With the **Pipeline Diagnostics** plugin enabled, the 10 s `stats` lines in `logs/diagnostics/session-*.jsonl` show
for the AI camera: `… | AI in <fps> (… q-drops <n>) → out <fps> (holes, late, dropped, resets)`.
Healthy: AI in ≈ 30 fps, q-drops not growing, holes/resets 0. The line also shows `decoded holes 5x (… after a keyframe)`.
That part is normal and expected.

---

## 4. Code fixes that arrive with `git pull` (restart TrueVAR afterwards)

These need no per-unit setup. They are listed so you know what changed.

**Startup before the network is up.** The dashboard ran the licence check ~2 s after power-on, while the
wired network was still getting its address. "No internet" was reported as **invalid licence (401)**,
so the dashboard **deleted the saved key** and the previous session was lost. The startup screen now
shows *Waiting for network connection…* (with cable/IP status) and checks the licence only once the
internet answers. No internet or no database now answers **503**, which keeps the key. Only a licence the
database really rejects (401) clears it. *Boot Offline Mode* and *Enter key manually* stay available
while it waits. Concurrent licence checks (double clicks) now run one at a time.
Files: `ui/core/templates/auth.html`, `core/infrastructure/routers/api_router.py` (`/api/system/connectivity`),
`core/use_cases/system_orchestrator.py`.

**Restarting a livestream extension did not restart OBS.** `stop()` sent OBS SIGTERM without waiting, and
`start()` launched a new `obs` in the same second. OBS is single-instance, so the extension reconnected
to the **old** OBS and only the session was new. Now (`core/adapters/obs_adapter.py`) a (re)start:
1. stops the OBS it started and **waits** until it exits (SIGKILL after 15 s),
2. also stops any other running OBS (e.g. left over from a previous run),
3. clears OBS's leftover "unclean shutdown" marker, so the start doesn't block on the Safe Mode dialog,
4. waits up to 45 s for the OBS WebSocket (and gives up early if OBS exited).
This applies to every livestream extension (TkStrike, Poomsae, BoutCntrl, Universal).

**AI cameraman / Pipeline Diagnostics.** Diagnostics now also measures the decoder and the AI cameraman branch,
the camera's keyframe interval, and the AI renderer's own counters (see section 3).

---

## Applying by hand (if the script can't be used)

```bash
# as truevar
systemctl --user disable --now shuttle-go.service
mv ~/.config/systemd/user/shuttle-go.service ~/shuttle-go.service.disabled
systemctl --user daemon-reload
cd ~/Documents/shuttle-go && git apply ~/Documents/TrueVAR-Core/deploy/shuttle-go/no-clearmodifiers.patch && go build -o shuttle-go .
cp ~/Documents/TrueVAR-Core/deploy/shuttle-go/shuttle-go.json ~/.shuttle-go.json
# i3 config: replace the three `exec --no-startup-id xset …` lines with
#   exec --no-startup-id xset s off s noblank -dpms
# and add the two `bindsym $mod+Escape` / `$mod+Shift+Escape` lines from apply_fixes.sh

# with sudo
sudo pacman -S --needed gst-libav            # AI cameraman CPU decoder (section 3)
sudo rm /etc/udev/rules.d/99-shuttle-go.rules
sudo cp deploy/system/usb-hub-no-autosuspend.rules /etc/udev/rules.d/90-truevar-usb-hub-no-autosuspend.rules
sudo udevadm control --reload
sudo mkdir -p /etc/systemd/logind.conf.d /etc/X11/xorg.conf.d
sudo cp deploy/system/logind-no-sleep.conf /etc/systemd/logind.conf.d/10-truevar-no-sleep.conf
sudo cp deploy/system/xorg-no-blanking.conf /etc/X11/xorg.conf.d/10-truevar-no-blanking.conf
sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target suspend-then-hibernate.target
sudo reboot
```

## Undo
- Old files are kept with a timestamp: `~/.shuttle-go.json.bak-*`, `~/.config/i3/config.bak-*`, `~/Documents/shuttle-go/shuttle-go.bak-*`, `~/.config/systemd/user/shuttle-go.service.disabled-*`, `/root/99-shuttle-go.rules.disabled-*`.
- `sudo systemctl unmask sleep.target suspend.target hibernate.target hybrid-sleep.target suspend-then-hibernate.target`
- Delete `/etc/systemd/logind.conf.d/10-truevar-no-sleep.conf`, `/etc/X11/xorg.conf.d/10-truevar-no-blanking.conf` and `/etc/udev/rules.d/90-truevar-usb-hub-no-autosuspend.rules`.
- Revert shuttle-go: `cd ~/Documents/shuttle-go && git checkout mapper.go && go build -o shuttle-go .`

## If Shift gets stuck anyway
1. Press **Super+Esc**. Or from a terminal: `xdotool keyup Shift_L Shift_R`.
2. Run `bash deploy/check_fixes.sh`. More than one shuttle-go means something is starting a second copy again.
3. Check the hub: `journalctl -k -b | grep -E 'usb .*(reset|disconnect)'`. Many lines means a cable or hub problem.
