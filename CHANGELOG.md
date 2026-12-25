# Changelog

## v0.4.1 — 2026-12-25

- Linux ARM64 support (Raspberry Pi / arm64 Debian/Ubuntu).
  StickFix is pure Python/GTK, so the `.deb` was already
  `Architecture: all` and installs unchanged on arm64; this release
  proves it: unit tests + deb build now run in CI on a native arm64
  runner as well as x86_64, and the deb architecture is asserted.
- Flatpak bundles are now published per architecture:
  `stickfix-x86_64.flatpak` and `stickfix-aarch64.flatpak`
  (previously a single x86_64 `stickfix.flatpak`).
- Release workflow no longer hardcodes the v0.4.0 tag/name.
- No functional changes. Not yet hardware-tested with a controller
  on a physical Raspberry Pi.
