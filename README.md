# StickFix

Native Linux controller diagnostics and live stick-drift correction.

- Detects Linux evdev game-controller devices, including USB DualSense controllers.
- Live left/right stick visualisation and raw axis readings.
- Ten-second resting drift measurement and centre-offset percentage.
- **Live correction mode:** calibrates the resting stick centre, creates a virtual controller through Linux uinput, and applies a configurable radial deadzone to the left and right sticks.
- Forwards buttons, triggers, hats, and supported controller input events to the virtual controller.
- Exports JSON diagnostic reports and software deadzone profiles.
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
- The first correction release forwards ordinary input events; force-feedback/rumble passthrough is not yet implemented.
- Some games or launchers may need you to select the virtual controller explicitly.
- The Flatpak needs host device access for evdev and uinput; its manifest requests `--device=all`.

## Persistent DualSense hardware calibration

StickFix 0.3.3 installs the uinput permissions needed for live correction. StickFix 0.3.2 also fixes USB interface setup for hardware calibration by reusing the controller's active USB configuration instead of resetting it while the Linux PlayStation HID driver is attached. The guided hardware-calibration wizard for the **standard wired DualSense** (USB `054c:0ce6`). DualSense Edge, DualShock 4, Bluetooth and third-party controllers are not supported.

1. Run the ordinary drift test first.
2. Select **Recalibrate controller hardware (PS5)**.
3. Follow the centre-capture instructions with both sticks untouched.
4. Rotate both sticks slowly around their full travel during the range phase. StickFix monitors the controller's USB input reports and only enables Finish after all four axes reach both ends of their travel.
5. Explicitly confirm the NVS save step.

The wizard checks that controller NVS reports locked before starting, validates calibration responses, then performs the documented NVS unlock → lock sequence and checks that NVS reports locked again. It never retries an unlock. If the controller stops responding or the memory state is uncertain, the wizard stops rather than sending more commands.

**Important:** this is experimental reverse-engineered hardware functionality. The upstream protocol was tested on limited controller firmware and may brick a controller. StickFix cannot currently back up or restore the previous calibration, nor read back the stored calibration bytes; a locked NVS status confirms the memory protection state, not the calibration contents. Keep the controller charged and connected throughout. After the save sequence, power-cycle it and test it on the PS5.

Calibration cannot repair worn potentiometers, damaged springs, dirt or other mechanical faults. Recalibrating worn hardware may make the result worse. See [the engineering status and safety notes](docs/dualSense-hardware-calibration.md).

The protocol research and PyUSB dependency are credited in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Debian / Ubuntu / Linux Mint

Download the `.deb` from [GitHub Releases](https://github.com/yoshi507/StickFix/releases), then run `sudo apt install ./stickfix_0.3.3_all.deb`.

## Flatpak

Download `stickfix.flatpak` from Releases, then run `flatpak install --user stickfix.flatpak` and `flatpak run io.github.yoshi507.StickFix`.

## USB permissions

The Debian package installs a udev rule granting the active desktop user access to a standard DualSense USB device. Unplug and reconnect the controller after installation. For Flatpak or running from source, install the rule manually:

```bash
sudo install -Dm644 packaging/70-stickfix-dualsense.rules /usr/lib/udev/rules.d/70-stickfix-dualsense.rules
sudo udevadm control --reload-rules
```

Then unplug and reconnect the controller. The rule uses `uaccess`; it does not make the USB device world-writable.

## Run from source

`sudo apt install python3 python3-gi gir1.2-gtk-3.0 python3-usb` then `python3 app/stickfix.py`.

## Tests

`python3 -m unittest discover -s tests -v`.

Reads standard Linux axes ABS_X/ABS_Y and ABS_RX/ABS_RY, with ABS_Z/ABS_RZ as a fallback for the right stick. Unusual mappings may need future support. On desktop Linux, logind normally grants the active user access to input devices; do not run StickFix as root.

MIT licensed. See LICENSE.
