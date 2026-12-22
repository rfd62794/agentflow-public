"""The doctor row for the OpenCode Go subscription usage adapter."""

from __future__ import annotations

import os
from datetime import timezone
from pathlib import Path

from agentflow_free.opencode_usage import KEY_VAR, WINDOW_NAMES, read_usage
from agentflow_loop import secrets_cmd

PREFIX = "opencode go usage:"


def _read_secret(path, names) -> str | None:
    """The secrets-command reader shaped like doctor.read_secret (first match)."""
    for name in names:
        value, _count = secrets_cmd.read_secret_ex(path, name)
        if value:
            return value
    return None


def _configured(settings) -> bool:
    if os.environ.get(KEY_VAR):
        return True
    path = getattr(settings, "secrets_file", None)
    return bool(path and _read_secret(Path(path), {KEY_VAR}))


def _known(window) -> bool:
    try:
        return (window.status == "ok" and window.percent is not None
                and 0.0 <= float(window.percent) <= 100.0
                and window.resets_at is not None)
    except (AttributeError, TypeError, ValueError):
        return False


def checks(settings, *, read=read_usage) -> list[tuple[bool, str]]:
    """Exactly one `opencode go usage:` row; unknown means no headroom."""
    if not _configured(settings):
        return [(True, f"{PREFIX} not configured (no {KEY_VAR})")]
    if read is read_usage:
        reading = read(settings, read_secret=_read_secret)
    else:
        reading = read(settings)
    windows = reading.windows
    if any(not _known(windows.get(name)) for name in WINDOW_NAMES):
        return [(False, f"{PREFIX} unknown (fetch failed or unrecognised status) - "
                        "treated as no headroom")]
    parts = []
    for name in WINDOW_NAMES:
        window = windows[name]
        part = f"{name} {float(window.percent):g}%"
        if name == "rolling":
            reset = window.resets_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
            part += f" (resets {reset})"
        parts.append(part)
    return [(True, f"{PREFIX} " + ", ".join(parts))]
