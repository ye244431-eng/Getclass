from __future__ import annotations

from pathlib import Path


def run_legacy_terminal(_: Path) -> int:
    raise RuntimeError(
        "The legacy terminal mode was retired because it stored credentials in plaintext, disabled TLS verification, and could issue uncontrolled concurrent requests. Use the supported Web UI or monitor commands instead."
    )
