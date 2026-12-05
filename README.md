# StickFix

Native Linux controller diagnostics and live stick-drift correction.

- Detects Linux evdev game-controller devices, including USB DualSense controllers.
- Live left/right stick visualisation and raw axis readings.
- Ten-second resting drift measurement and centre-offset percentage.
- **Live correction mode:** calibrates the resting stick centre, creates a virtual controller through Linux uinput, and applies a configurable radial deadzone to the left and right sticks.
- Forwards buttons, triggers, hats, and supported controller input events to the virtual controller.
- Exports JSON diagnostic reports and software deadzone profiles.
- No telemetry, accounts, background services, or network access.\n- Experimental guided persistent hardware calibration for standard DualSense over USB.

## Live correction

1. Connect the controller and open StickFix.
2. Leave both sticks untouched and choose **Calibrate centre**.
3. Set the deadzone slider. Start low (for example 5–8%) and increase only until unwanted movement stops.
4. Choose **Start live correction**.
5. In Steam or the game, select the **StickFix Virtual** controller if it is not selected automatically.
6. Keep StickFix open while playing. Choose **Stop correction** or close StickFix to release the physical controller.

StickFix grabs the physical evdev device while correction is active so games do not receive duplicate physical and virtual input. Closing the app releases the grab and destroys the virtual device. If the app crashes, Linux also releases the device handles.

### uinput permissions

Live correction requires access to `/dev/uinput`. If the app reports permission denied, create a dedicated group and udev rule:

```bash
sudo groupadd -f uinput
echo 'KERNEL=="uinput", GROUP="uinput", MODE="0660", OPTIONS+="static_node=uinput"' | sudo tee /etc/udev/rules.d/70-stickfix-uinput.rules
sudo modprobe uinput
sudo usermod -aG uinput "$USER"
sudo udevadm control --reload-rules
sudo udevadm trigger --name-match=uinput
```

Then **log out and back in** (or reboot), reconnect the controller, and retry. This grants access to the virtual-input device only; do not run StickFix as root.

### Limitations

- This is software compensation, not a physical repair. Worn potentiometers or damaged hardware remain worn.
- The app must stay open while correction is active.
- The first correction release forwards ordinary input events; force-feedback/rumble passthrough is not yet implemented.
- Some games or launchers may need you to select the virtual controller explicitly.
- The Flatpak needs host device access for evdev and uinput; its manifest requests `--device=all`.

## Experimental DualSense hardware calibration

A first, **not-yet-user-facing** protocol layer is being developed for persistent DualSense calibration. It currently supports only protocol-level steps for a standard wired DualSense (USB `054c:0ce6`), validates controller echoes, requires explicit confirmation before NVS unlock, and checks the reported NVS lock state.

**Important:** this is an engineering prototype, not a working repair button yet. It is not connected to the GTK interface and has not been validated on physical controllers. Do not use it to write controller memory. The upstream reverse-engineered DualSense commands were tested on limited hardware and carry a real bricking risk. See [the engineering status and safety notes](docs/dualSense-hardware-calibration.md).

The protocol research is credited in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Debian / Ubuntu / Linux Mint

Download the `.deb` from [GitHub Releases](https://github.com/yoshi507/StickFix/releases), then run `sudo apt install ./stickfix_0.3.0_all.deb`.

## Flatpak

Download `stickfix.flatpak` from Releases, then run `flatpak install --user stickfix.flatpak` and `flatpak run io.github.yoshi507.StickFix`.

## Run from source

`sudo apt install python3 python3-gi gir1.2-gtk-3.0` then `python3 app/stickfix.py`.

## Tests

`python3 -m unittest discover -s tests -v`.

Reads standard Linux axes ABS_X/ABS_Y and ABS_RX/ABS_RY, with ABS_Z/ABS_RZ as a fallback for the right stick. Unusual mappings may need future support. On desktop Linux, logind normally grants the active user access to input devices; do not run StickFix as root.

MIT licensed. See LICENSE.
