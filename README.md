# StickFix

Native Linux controller diagnostics and safe software input profiles.

- Detects Linux evdev game-controller devices, including USB DualSense controllers.
- Live left/right stick readings and visual stick plots.
- Ten-second resting drift measurement and centre-offset percentage.
- Exports JSON diagnostic reports and software deadzone profiles.
- No telemetry, accounts, background services, firmware writes, or network access.

## Important limitation
StickFix v0.1 is read-only. It does **not** write calibration values to controller firmware, modify the DualSense, or change every Linux game automatically. Exported profiles are data for compatible applications. A deadzone may mask minor drift; it cannot repair worn hardware.

## Debian / Ubuntu / Linux Mint
Download the `.deb` from [GitHub Releases](https://github.com/yoshi507/StickFix/releases), then run `sudo apt install ./stickfix_0.1.0_all.deb`.

## Flatpak
Download `stickfix.flatpak` from Releases, then run `flatpak install --user stickfix.flatpak` and `flatpak run io.github.yoshi507.StickFix`.

## Run from source
`sudo apt install python3 python3-gi gir1.2-gtk-3.0` then `python3 app/stickfix.py`.

## Tests
`python3 -m unittest discover -s tests -v`.

Reads standard Linux axes ABS_X/ABS_Y and ABS_RX/ABS_RY, with ABS_Z/ABS_RZ as a fallback for the right stick. Unusual mappings may need future support. On desktop Linux, logind normally grants the active user access to input devices; do not run StickFix as root.

MIT licensed. See LICENSE.
