# Third-party notices

## DualSense calibration protocol research

StickFix's experimental DualSense protocol module is based on publicly documented reverse-engineering research by Paolo "the_al", including the `ds5-calibration-tool.py` source in [dualshock-tools/ds4-tools](https://github.com/dualshock-tools/ds4-tools) and related [DualShock Calibration GUI](https://dualshock-tools.github.io/) research.

The upstream project is MIT licensed. The protocol was not developed or endorsed by Sony. The upstream experimental script warns that its DualSense support was tested on a single older-firmware controller and may brick hardware.

StickFix does not include copied source code from the upstream script; this notice credits the protocol research. See the upstream repository for its complete license and notices.

## PyUSB

StickFix uses PyUSB 1.3.1 for USB control transfers. PyUSB is distributed under the BSD 3-Clause License. Project: https://github.com/pyusb/pyusb. The Debian package depends on the distribution's `python3-usb`; the Flatpak build fetches the 1.3.1 source distribution from PyPI using its published SHA-256 checksum.
