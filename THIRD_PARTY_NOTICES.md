# Third-party notices

## Runtime dependencies

- **PyYAML** (`PyYAML==6.0.2`, MIT License) — used only for parsing optional YAML configuration (`BRIDGE_CONFIG`).
- Local Dahua DVRIP framing and challenge-response authentication (`dvrip.py`) are implemented directly using the Python standard library with no external `DahuaConsole` or `pwntools` runtime dependencies.

## Historical note

Earlier revisions bundled `mcw0/DahuaConsole` (MIT) and its `pwntools` dependency stack; those dependencies have been removed in favor of a minimal standard-library DVRIP client.
