# StickFix

Native Linux controller diagnostics and live stick-drift correction.

- Detects Linux evdev game-controller devices, including USB DualSense controllers.
- Live left/right stick visualisation and raw axis readings.
- Ten-second resting drift measurement and centre-offset percentage.
- **Live correction mode:** calibrates the resting stick centre, creates a virtual controller through Linux uinput, and applies a configurable radial deadzone to the left and right sticks.
- Forwards buttons, triggers, hats, and supported controller input events to the virtual controller.
- Exports JSON diagnostic reports and software deadzone profiles.
- **Drift history:** every drift test and centre calibration is recorded locally (in the XDG data directory) and graphed over time, so worsening drift is visible across weeks.
- **Rumble test (DualSense USB):** strong/weak motor sliders with a test button that stops automatically after 2 seconds, sent as a hidraw output report.
- **Rumble passthrough:** while live correction is running, the StickFix Virtual controller advertises force feedback (`FF_RUMBLE`) and game rumble is forwarded to the physical DualSense motors.
- No telemetry, accounts, background services, or network access.
- Experimental guided persistent hardware calibration for standard DualSense over USB.

## Live correction

1. Connect the controller and open StickFix.
2. Leave both sticks untouched and choose **Calibrate centre**.
3. Set the deadzone slider. Start low (for example 5–8%) and increase only until unwanted movement stops.
4. Choose **Start live correction**.
5. In Steam or the game, select the **StickFix Virtual** controller if it is not selected automatically.
6. Keep StickFix open while playing. Choose **Stop correction** or close StickFix to release the physical controller.

StickFix grabs the physical evdev device while correction is active so games do not receive duplicate physical and virtual input. Closing the app releases the grab and destroys the virtual device. If the app crashes, Linux also releases the device handles.

### uinput permissions

Live correction creates a virtual controller through Linux `/dev/uinput`.

- **Debian / Ubuntu / Mint (.deb):** StickFix installs a narrowly scoped udev `uaccess` rule and enables the `uinput` kernel module automatically. Log out and back in after installing, then reopen StickFix. It does not add you to the broad `input` group and does not require running the app as root.
- **Flatpak or running from source:** install the host rule and load the module:

```bash
sudo install -Dm644 packaging/71-stickfix-uinput.rules /etc/udev/rules.d/71-stickfix-uinput.rules
sudo modprobe uinput
sudo udevadm control --reload-rules
sudo udevadm trigger --action=add --subsystem-match=misc --sysname-match=uinput
```

For persistence when running Flatpak/from source, also install the module-load configuration:

```bash
sudo install -Dm644 packaging/stickfix-uinput.conf /etc/modules-load.d/stickfix-uinput.conf
```

Then **log out and back in** (or reboot). Flatpak additionally needs host device access; the manifest requests `--device=all`. Do not run StickFix as root.

### Limitations

- This is software compensation, not a physical repair. Worn potentiometers or damaged hardware remain worn.
- The app must stay open while correction is active.
- Force-feedback passthrough covers `FF_RUMBLE` effects to a standard wired DualSense only; periodic/constant effects, adaptive triggers, gyro/touchpad forwarding and Bluetooth rumble are not implemented. Rumble passthrough and the rumble test are verified with mock-hidraw tests; they still need validation on a real controller.
- Some games or launchers may need you to select the virtual controller explicitly.
- The Flatpak needs host device access for evdev and uinput; its manifest requests `--device=all`.

## Persistent DualSense hardware calibration

StickFix 0.4.1 uses Linux hidraw feature-report ioctls for hardware calibration and correctly validates the controller's begin, sample and finish replies. It leaves the kernel PlayStation HID driver attached and reads full descriptor-sized feature reports. The guided hardware-calibration wizard supports the **standard wired DualSense** (USB `054c:0ce6`). DualSense Edge, DualShock 4, Bluetooth and third-party controllers are not supported.

1. Run the ordinary drift test first.
2. Optionally select **Export calibration backup** to save the controller's current calibration values (with firmware identity and serial) as JSON.
3. Select **Recalibrate controller hardware (PS5)**. The wizard reads the firmware identity (feature report `0x20`: board model, firmware version/build), serial number and actual battery level first, refuses/warns on low or error battery states, and offers a pre-calibration backup export.
4. Follow the centre-capture instructions with both sticks untouched.
5. Rotate both sticks slowly around their full travel during the range phase. StickFix monitors the controller's USB input reports and only enables Finish after all four axes reach both ends of their travel.
6. Explicitly confirm the NVS save step.

The wizard checks that controller NVS reports locked before starting, validates calibration responses, then performs the documented NVS unlock → lock sequence, checks that NVS reports locked again, and reads the 12 stick-module calibration values back to compare with the pre-calibration values. It never retries an unlock. If the controller stops responding or the memory state is uncertain, the wizard stops rather than sending more commands.

**Important:** this is experimental reverse-engineered hardware functionality. The upstream protocol was tested on limited controller firmware and may brick a controller. Calibration values can be backed up/exported and restored (**Restore calibration backup**: serial-match check, CRC-checked file, write → read-back verify → NVS save → read-back again), but restore uses the same experimental protocol and is not a guarantee of recovery. A locked NVS status confirms the memory protection state; the read-back confirms the live calibration values the controller reports. Keep the controller charged and connected throughout. After the save sequence, power-cycle it and test it on the PS5.

Calibration cannot repair worn potentiometers, damaged springs, dirt or other mechanical faults. Recalibrating worn hardware may make the result worse. See [the engineering status and safety notes](docs/dualSense-hardware-calibration.md).

The protocol research and reference implementations are credited in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Debian / Ubuntu / Linux Mint

Download the `.deb` from [GitHub Releases](https://github.com/yoshi507/StickFix/releases), then run `sudo apt install ./stickfix_0.4.1_all.deb`.

The `.deb` is `Architecture: all` (pure Python/GTK — no compiled
code), so the **same file installs on x86_64 and ARM64** (Raspberry
Pi with a 64-bit OS / arm64 Debian/Ubuntu); its dependencies
(`python3`, `python3-gi`, `gir1.2-gtk-3.0`) are available for arm64.
Tests now run in CI on both architectures. On a Pi the uinput/udev
rules work the same way; log out and back in after installing.

## Flatpak

Download the bundle for your architecture from Releases —
`stickfix-x86_64.flatpak` or `stickfix-aarch64.flatpak` (Raspberry
Pi / ARM64) — then run e.g.
`flatpak install --user stickfix-aarch64.flatpak` and
`flatpak run io.github.yoshi507.StickFix`.

## Rumble and drift history

The rumble test and passthrough use the same DualSense hidraw access as hardware calibration (the udev rule below, included in the .deb). Only the two motor fields of the output report are set; lightbar, LEDs and adaptive triggers are untouched. Test rumble always auto-stops after 2 seconds, passthrough effects stop at their replay length, and no burst can run longer than 10 seconds even if a game never sends a stop.

Drift history is stored locally at `$XDG_DATA_HOME/stickfix/drift-history.json` (usually `~/.local/share/stickfix/drift-history.json`), capped at the most recent 500 measurements. Nothing is uploaded. Use **Clear history** in the app to delete it.

## USB permissions

The Debian package installs a udev rule granting the active desktop user access to the standard DualSense hidraw device. Unplug and reconnect the controller after installation. For Flatpak or running from source, install the rule manually:

```bash
sudo install -Dm644 packaging/70-stickfix-dualsense.rules /etc/udev/rules.d/70-stickfix-dualsense.rules
sudo udevadm control --reload-rules
```

Then unplug and reconnect the controller. The rule uses `uaccess`; it does not make the USB device world-writable.

## Run from source

`sudo apt install python3 python3-gi gir1.2-gtk-3.0` then `python3 app/stickfix.py`.

## Tests

`python3 -m unittest discover -s tests -v`.

Reads standard Linux axes ABS_X/ABS_Y and ABS_RX/ABS_RY, with ABS_Z/ABS_RZ as a fallback for the right stick. Unusual mappings may need future support. On desktop Linux, logind normally grants the active user access to input devices; do not run StickFix as root.

MIT licensed. See LICENSE.
