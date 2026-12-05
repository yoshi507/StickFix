# DualSense hardware calibration — engineering status

## Scope

The first hardware target is the **standard Sony DualSense USB controller**:
- Vendor ID: `054c`
- Product ID: `0ce6`

DualSense Edge (`0df2`), DualShock 4, Bluetooth connections and third-party controllers are explicitly rejected.

## Protocol source and limits

The command sequence is based on the public reverse-engineering work by Paolo "the_al" in [dualshock-tools/ds4-tools](https://github.com/dualshock-tools/ds4-tools), specifically its experimental `ds5-calibration-tool.py`, and the published NVS status procedure in [DualSense Doctor](https://github.com/Sufxx/dualsense-doctor).

The original DualSense script explicitly says it was tested on one controller with old firmware and may brick a controller. Therefore:

- This commit adds a protocol module and mocked tests only.
- It is **not connected to the StickFix GTK interface** yet.
- It has **not been tested against a physical controller**.
- Do not use the module to write to a controller or treat it as production-ready.
- A successful USB transfer is not proof that calibration was saved correctly.
- The UI must add a clear, separate confirmation for persistent NVS writes, stable-stick checks, battery/USB checks, abort handling, post-write verification and recovery guidance before exposing this feature.

## Protocol steps represented in code

- Claim the USB HID interface for a standard DualSense.
- Send feature reports using the controller's HID class interface.
- Start centre or range calibration and validate the controller's ready-state echo.
- Sample the centre, finish a calibration phase, and track operation state.
- Require explicit caller confirmation before the NVS unlock request.
- Query the NVS mirror status and require the expected unlocked/locked status.
- Attempt to re-lock NVS and release/re-attach the kernel driver during cleanup.

## Tests

Run the mocked protocol tests from the repository root:

```bash
python3 -m unittest discover -s tests -v
```

These tests validate packet construction and safety gates only. They do not establish compatibility with any real controller or firmware revision.

## Physical limitation

Calibration can compensate for an electrical centre/range offset. It cannot repair a worn potentiometer, damaged spring or other mechanical fault. Recalibrating worn hardware can make the result worse.
