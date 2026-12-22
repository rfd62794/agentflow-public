"""external heartbeat for the pulse: one POST per `levels.run`, opt-in.

The scheduled `agentflow pulse` task (and `pulse --serve`) is the install's
minute-loop machinery; when it stops firing, nothing else notices. This emits
the fact "a pulse ran" to an external heartbeat service so an external watcher can tell a dead
install from a quiet one.

Off unless the install opts in with `[watchdog_beat] enabled = true` in
agentflow.toml - tests and unconfigured installs emit nothing. The table is
its own, not `[watchdog]`: that one belongs to the independent watchdog
(agentflow_loop.independent_watchdog) and its known-key list.

The beat must never break or stall the pulse: the whole POST - DNS lookup
included, which urlopen's own timeout does not bound - runs under a
`hard_stop.run_level` cap of `timeout_s` (default 5 s, clamped to 0.5-30 s);
a timed-out worker is abandoned, every failure is swallowed and logged as the
exception class only. No secrets, no agent names,
operational facts only; `detail` and string `extra` values pass the shared
`scrub.scrub_text` before they leave the machine.

Token resolution: env `ALERT_FEED_TOKEN`, else the install's `secrets_file`
under `[watchdog_beat] token_key` (default `ALERT_FEED_TOKEN`, the same key
`[alert_triage]` reads), else `~/.heartbeat_token`. URL: `[watchdog_beat] url`, else env `WATCHDOG_URL`
(the sibling of `ALERT_FEED_TOKEN`), else the production service.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

log = logging.getLogger(__name__)

DEFAULT_URL = "https://heartbeat.example.invalid"
TOKEN_FILE = Path.home() / ".heartbeat_token"
TOKEN_ENV = "ALERT_FEED_TOKEN"
TOKEN_KEY_DEFAULT = "ALERT_FEED_TOKEN"
URL_ENV = "WATCHDOG_URL"
TIMEOUT_S = 5.0
TIMEOUT_MIN_S = 0.5
TIMEOUT_MAX_S = 30.0
SERVICE_PREFIX = "agentflow-"


def _cfg(settings) -> dict:
    cfg = getattr(settings, "watchdog_beat", None)
    return cfg if isinstance(cfg, dict) else {}


def _timeout_s(cfg: dict) -> float:
    try:
        value = float(cfg.get("timeout_s") or TIMEOUT_S)
    except (TypeError, ValueError):
        return TIMEOUT_S
    return min(max(value, TIMEOUT_MIN_S), TIMEOUT_MAX_S)


def _slug(settings) -> str:
    """`agentflow-<install.name>` sanitized to the contract's ASCII slug shape
    (a-z, 0-9 and single hyphens), with `[watchdog_beat] service` as an
    explicit override."""
    override = str(_cfg(settings).get("service") or "").strip()
    if override:
        return override
    raw = str(getattr(settings, "name", "") or "").lower()
    name = "".join(c if ("a" <= c <= "z" or "0" <= c <= "9") else "-" for c in raw)
    name = "-".join(p for p in name.split("-") if p)[:48].strip("-")
    return f"{SERVICE_PREFIX}{name}" if name else "agentflow"


def _token(settings, cfg: dict) -> str:
    """The bearer token. Never logged, never put in the payload."""
    tok = os.environ.get(TOKEN_ENV, "").strip()
    if tok:
        return tok
    path = getattr(settings, "secrets_file", None)
    if path:
        from agentflow_loop import secrets_cmd
        value, _ = secrets_cmd.read_secret_ex(
            path, str(cfg.get("token_key") or TOKEN_KEY_DEFAULT))
        if value:
            return value
    try:
        return TOKEN_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _scrub(text, settings) -> str:
    from agentflow_loop.scrub import scrub_text
    return scrub_text(str(text or ""), secrets_file=getattr(settings, "secrets_file", None))


def _post(url: str, body: dict, token: str, timeout_s: float) -> bool:
    req = urllib.request.Request(
        f"{url}/v1/heartbeat",
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/json"},
        method="POST")
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return 200 <= resp.status < 300


def _say(log_fn, msg: str) -> None:
    if log_fn is None:
        log.info(msg)
        return
    try:
        log_fn(msg)
    except Exception:                                                   # noqa: BLE001
        pass


def emit(settings, *, status: str = "ok", detail: str = "",
         metrics: dict | None = None, extra: dict | None = None,
         log_fn=None, spawn=None) -> bool:
    """POST one heartbeat; True when the watchdog accepted it. Never raises and
    never waits past the `timeout_s` cap. `spawn` is hard_stop.run_level's
    worker seam, for tests."""
    try:
        cfg = _cfg(settings)
        if not cfg.get("enabled"):
            return False
        token = _token(settings, cfg)
        if not token:
            _say(log_fn, f"watchdog beat skipped: no token (env {TOKEN_ENV}, "
                         f"secrets_file or ~/{TOKEN_FILE.name})")
            return False
        url = str(cfg.get("url") or os.environ.get(URL_ENV) or DEFAULT_URL).rstrip("/")
        timeout = _timeout_s(cfg)
        body = {
            "service": _slug(settings),
            "status": status,
            "at": datetime.now(UTC).isoformat(),
            "host": socket.gethostname(),
            "detail": _scrub(detail, settings)[:500],
        }
        if metrics:
            body["metrics"] = dict(list(metrics.items())[:40])
        install = str(getattr(settings, "name", "") or "")
        body["extra"] = {k: (_scrub(v, settings)[:200] if isinstance(v, str) else v)
                         for k, v in {"install": install, **(extra or {})}.items()}

        from agentflow_loop import hard_stop
        # reap_children=False: the POST spawns no process, and a timed-out
        # worker is abandoned at once - no grace wait on the pulse's time.
        outcome = hard_stop.run_level(
            lambda: _post(url, body, token, timeout), timeout_s=timeout,
            spawn=spawn, reap_children=False)
        if outcome.timed_out:
            _say(log_fn, f"watchdog beat skipped: over its {timeout:g}s cap - abandoned")
            return False
        if outcome.error is not None:
            _say(log_fn, f"watchdog beat skipped: {type(outcome.error).__name__}")
            return False
        return bool(outcome.value)
    except Exception as exc:                                            # noqa: BLE001
        # class only - the token and payload never reach the log
        _say(log_fn, f"watchdog beat skipped: {type(exc).__name__}")
        return False
