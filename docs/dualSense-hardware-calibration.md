# DualSense hardware calibration

## Supported device

- Standard Sony DualSense over wired USB only.
- USB vendor/product ID: `054c:0ce6`.
- DualSense Edge, DualShock 4, Bluetooth and third-party controllers are rejected.

## Workflow

1. Connect the controller over a USB data cable and charge it to at least 50%.
2. The app reads firmware identity (feature report `0x20`: build date/time, board model from the hardware-info field, firmware/update versions), the serial number (test command 1,19) and the actual battery level/state (status byte at offset 53 of the USB input report; ~10% steps). Battery error states and low non-charging levels refuse; low-but-charging or unreadable levels warn and need explicit confirmation.
3. The app reads the 12 in-memory stick-module calibration values (test command 12,2 on the 0x80/0x81 channel) and offers a JSON backup export (values, labels, identity, serial, CRC32). NVS status must report locked.
4. Centre calibration begins, captures the neutral centre three times, and validates the controller response for each operation.
5. Range calibration begins; the user rotates both sticks around the full outer travel for at least 15 seconds.
6. The app asks separately before saving.
7. Saving sends the NVS unlock command once, then the lock command. If the lock response is uncertain, the app marks NVS state unknown and stops; unlock is never retried.
8. The app queries NVS again, reports completion only if it reports locked, then reads the calibration values back and shows before/after (unchanged values are reported honestly, not treated as failure).

The app discovers the standard DualSense through Linux hidraw raw-device information and opens its hidraw node. It uses HIDIOCGFEATURE/HIDIOCSFEATURE ioctls for complete descriptor-sized feature reports, while leaving the kernel usbhid/PlayStation driver attached. Stick input is read from the same hidraw node; no USB interface is detached or claimed. The range phase requires all four stick axes to reach both ends of their travel, with at least 100 samples over a minimum 15-second capture.

## Protocol references

The feature-report sequence is based on:
- [dualshock-tools/ds4-tools — ds5-calibration-tool.py](https://github.com/dualshock-tools/ds4-tools/blob/master/ds5-calibration-tool.py)
- [Sense Calibrator — js/ds5.js](https://github.com/martino-vigiani/sense-calibrator/blob/main/js/ds5.js)

These projects reverse-engineer undocumented Sony controller commands. The original dualshock-tools author explicitly warns that DualSense support was tested on a single older firmware and may brick a controller. Sense Calibrator also documents unresolved hardware checks around interrupted calibration and power-cycle behavior.

## Safety limits

- Backup/export/restore: **Export calibration backup** writes the 12 values plus identity/serial/CRC32 to JSON. **Restore calibration backup** validates schema/labels/bounds/CRC, refuses a serial mismatch, writes the values (test command 12,1), verifies by read-back, saves to NVS with the same unlock→lock sequence, and reads back again. Restore is the same experimental protocol — not a guaranteed recovery path, and it cannot undo mechanical wear or a bricked controller.
- Range coverage is measured from the USB input stream, but the wizard cannot prove the user completed two full rotations; it checks the extrema of all four axes.
- Read-back verification compares the controller-reported live calibration values before/after; it does not prove the NVS bytes on flash, so the PS5 power-cycle test remains the final confirmation.
- If a calibration phase is interrupted, the controller may retain an open session. The UI tells the user to power it off (hold PS for 10 seconds) before trying again.
- If the NVS state becomes unknown, do not retry unlock or begin another calibration.
- Calibration cannot repair worn potentiometers, damaged springs, contamination or other mechanical faults. Recalibrating worn hardware may make drift worse.
- Physical validation across firmware revisions is still required before calling this feature universally reliable.

## Tests

The mocked protocol tests verify packet construction, response matching, supported-device rejection, centre/range state transitions, NVS status gating, single unlock, lock sequence, hidraw cleanup, firmware-info (0x20) parsing, serial/battery parsing and gating, calibration read/write/read-back, restore, and backup CRC validation. They do not prove behavior on a physical controller.
