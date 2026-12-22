"""Opt-in phone push over ntfy (one HTTP POST to a topic URL), teed after the
install's own notifier.

`[notify.ntfy] enabled = false` (the default) or an empty `topic_url` leaves
every notifier exactly as it was: `wrap()` hands back the very object it was
given. When enabled, `NtfyTee` runs the configured notifier first, unchanged,
then pushes the same message if its kind is listed in `send`:

- `urgent`  - the caller passed urgent=True
- `blocked` - the message names a Blocked row or carries `needs-robert:`
- `digest`  - only from `orchestrator-digest --ntfy` / `beat-digest --ntfy`

Guards: every title and body goes through `scrub.scrub_text` before it leaves;
outside `state.notify_ok` hours only urgent pushes go out (`quiet_hours`);
past `max_per_hour` in a rolling hour a push is held and counted, and the next
push that goes out carries one "N more in the digest" line. A push never fails
its caller: every error comes back as a short string with no URL, topic or
token in it. Standard library only (urllib), like the Slack notifier.

`replay()` runs a digest file through the same filter with no network, for
`agentflow notify-replay`.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from agentflow_loop import messages, scrub
from agentflow_loop import state as st

KINDS = ("urgent", "blocked", "digest")
DEFAULT_SEND = ("urgent", "blocked")
BODY_CAP = 4000                       # bytes; ntfy treats larger bodies as attachments
TITLE_CAP = 120
STATE_NAME = "ntfy-state.json"
_BLOCKED_RE = re.compile(r"\bBlocked\b|needs-robert:")
_TAGS = {"urgent": "rotating_light", "blocked": "warning", "digest": "memo"}


@dataclass(frozen=True)
class NtfyConfig:
    enabled: bool = False
    topic_url: str = ""
    token_secret: str = ""
    send: tuple = DEFAULT_SEND
    quiet_hours: bool = True
    max_per_hour: int = 6
    timeout_s: float = 10.0
    secrets_file: object = None       # the install's [install] secrets_file (a path)

    @property
    def active(self) -> bool:
        return bool(self.enabled) and bool(str(self.topic_url).strip())


def load_cfg(settings) -> NtfyConfig:
    """`[notify.ntfy]` off `settings.notify` (absent on older Settings: off)."""
    raw = (getattr(settings, "notify", None) or {}).get("ntfy") or {}
    if not isinstance(raw, dict):
        raw = {}
    send = raw.get("send", DEFAULT_SEND)
    if isinstance(send, str):
        send = (send,)
    elif not isinstance(send, (list, tuple)):
        send = DEFAULT_SEND          # a misshapen `send` falls back, never raises
    try:
        max_per_hour = int(raw.get("max_per_hour", 6))
    except (TypeError, ValueError):
        max_per_hour = 6
    try:
        timeout_s = float(raw.get("timeout_s", 10))
    except (TypeError, ValueError):
        timeout_s = 10.0
    return NtfyConfig(
        enabled=raw.get("enabled", False) is True,   # only a real true turns it on
        topic_url=str(raw.get("topic_url", "") or ""),
        token_secret=str(raw.get("token_secret", "") or ""),
        send=tuple(str(k).strip().lower() for k in send if str(k).strip()),
        quiet_hours=raw.get("quiet_hours", True) is not False,
        max_per_hour=max(0, max_per_hour),
        timeout_s=timeout_s if timeout_s > 0 else 10.0,
        secrets_file=getattr(settings, "secrets_file", None))


# --- transport ----------------------------------------------------------------


def _token(cfg: NtfyConfig) -> str | None:
    if not cfg.token_secret or not cfg.secrets_file:
        return None
    from agentflow_loop.secrets_cmd import read_secret_ex
    value, _ = read_secret_ex(cfg.secrets_file, cfg.token_secret)
    return value or None


def _cap_bytes(text: str, cap: int) -> bytes:
    raw = text.encode("utf-8")
    if len(raw) <= cap:
        return raw
    return raw[:cap].decode("utf-8", errors="ignore").encode("utf-8")


def _header_safe(text: str, cap: int) -> str:
    """One line, latin-1 encodable (http.client encodes headers latin-1)."""
    one = " ".join(str(text).split())[:cap]
    return one.encode("latin-1", errors="replace").decode("latin-1")


def post(cfg: NtfyConfig, title: str, body: str, *, priority: int = 3,
         tags=(), opener=None) -> str:
    """POST `body` to `cfg.topic_url`. "sent" on a 2xx, otherwise a short
    reason. Never raises and never puts the URL, topic or token in what it
    returns. `opener` is `urllib.request.urlopen`-shaped (request, timeout=)."""
    if not cfg.active:
        return "ntfy: off"
    body = scrub.scrub_text(body, secrets_file=cfg.secrets_file)
    title = scrub.scrub_text(title, secrets_file=cfg.secrets_file)
    headers = {"Title": _header_safe(title, TITLE_CAP),
               "Priority": str(int(priority)),
               "Content-Type": "text/plain; charset=utf-8"}
    tag_list = [t for t in tags if t]
    if tag_list:
        headers["Tags"] = _header_safe(",".join(tag_list), 200)
    try:
        token = _token(cfg)
    except Exception:                                           # noqa: BLE001
        token = None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        request = urllib.request.Request(str(cfg.topic_url).strip(),
                                         data=_cap_bytes(body, BODY_CAP),
                                         method="POST", headers=headers)
        with (opener or urllib.request.urlopen)(request, timeout=cfg.timeout_s) as resp:
            code = int(getattr(resp, "status", None) or resp.getcode() or 0)
    except urllib.error.HTTPError as exc:
        return f"ntfy failed: HTTP {exc.code}"
    except Exception as exc:                                    # noqa: BLE001
        return f"ntfy failed: {type(exc).__name__}"
    return "sent" if 200 <= code < 300 else f"ntfy failed: HTTP {code}"


# --- filter -------------------------------------------------------------------


def kind_of(text: str, *, urgent: bool = False) -> str | None:
    """The push kind a notifier message is: urgent, blocked, or None."""
    if urgent:
        return "urgent"
    if _BLOCKED_RE.search(text or ""):
        return "blocked"
    return None


@dataclass
class Gate:
    """The quiet-hours and hourly-rate guard over a small state dict
    (`sent`: ISO times in the last hour, `folded`: held since the last push).
    Pure apart from the dict it is handed, so replay and the live path share it."""
    cfg: NtfyConfig
    state: dict = field(default_factory=dict)

    def admit(self, now: datetime, *, urgent: bool) -> tuple[str, int]:
        """("send", n_folded_to_mention) | ("quiet", 0) | ("rate", 0)."""
        if self.cfg.quiet_hours and not urgent and not st.notify_ok(now):
            self.state["folded"] = int(self.state.get("folded", 0)) + 1
            return "quiet", 0
        horizon = now - timedelta(hours=1)
        sent = []
        for stamp in self.state.get("sent", []):
            try:
                at = datetime.fromisoformat(stamp)
            except (TypeError, ValueError):
                continue
            if at > horizon:
                sent.append(stamp)
        if len(sent) >= self.cfg.max_per_hour:
            self.state["sent"] = sent
            self.state["folded"] = int(self.state.get("folded", 0)) + 1
            return "rate", 0
        folded = int(self.state.get("folded", 0))
        self.state["sent"] = sent + [now.isoformat(timespec="seconds")]
        self.state["folded"] = 0
        return "send", folded


def _fold_line(n: int) -> str:
    return f"(+{n} more in the digest)" if n else ""


def _state_path(settings) -> Path | None:
    sd = getattr(settings, "state_dir", None)
    return Path(sd) / STATE_NAME if sd else None


def _load_state(path: Path | None) -> dict:
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(path: Path | None, data: dict) -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.replace(tmp, path)
    except OSError:
        pass


def push(settings, cfg: NtfyConfig, kind: str, title: str, body: str, *,
         urgent: bool = False, now: datetime | None = None, opener=None) -> str:
    """Filter + guard + post one message of `kind`. Never raises."""
    try:
        if not cfg.active:
            return "ntfy: off"
        if kind not in cfg.send:
            return f"ntfy: {kind} not in send"
        now = now or datetime.now()
        path = _state_path(settings)
        state = _load_state(path)
        verdict, folded = Gate(cfg, state).admit(now, urgent=urgent)
        if verdict != "send":
            state["last"] = f"held: {verdict}"
            _save_state(path, state)
            return f"ntfy: held ({verdict})"
        extra = _fold_line(folded)
        result = post(cfg, title, body + (f"\n{extra}" if extra else ""),
                      priority=5 if urgent else 3, tags=(_TAGS.get(kind, ""),),
                      opener=opener)
        state["last"] = result             # a status word only - never the URL
        _save_state(path, state)
        return result
    except Exception as exc:                                    # noqa: BLE001
        return f"ntfy failed: {type(exc).__name__}"


# --- the tee ------------------------------------------------------------------


class NtfyTee:
    """The configured notifier, then a push. What the caller gets back is the
    inner notifier's own return value; a push result never replaces it."""

    def __init__(self, inner, settings, cfg: NtfyConfig, opener=None):
        self.inner = inner
        self.settings = settings
        self.cfg = cfg
        self.opener = opener
        self.last_push = ""

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def notify(self, text: str, *, urgent: bool = False, message=None, **kw) -> str:
        if message is not None:
            if kw:
                result = self.inner.notify(text, urgent=urgent, message=message, **kw)
            else:
                result = messages.deliver(self.inner.notify, message, urgent=urgent)
        else:
            result = self.inner.notify(text, urgent=urgent, **kw)
        self._push(text, urgent=urgent, message=message, now=kw.get("now"))
        return result

    def _push(self, text: str, *, urgent: bool, message, now=None) -> None:
        try:
            rendered = messages.render(message) if message is not None else str(text or "")
            kind = kind_of(rendered, urgent=urgent)
            if kind is None:
                return
            if message is not None:
                title = f"{message.sender}: {message.what}"
            else:
                title = (rendered.strip().splitlines() or ["agentflow"])[0]
            self.last_push = push(self.settings, self.cfg, kind, title, rendered,
                                  urgent=urgent, now=now, opener=self.opener)
        except Exception as exc:                                # noqa: BLE001
            self.last_push = f"ntfy failed: {type(exc).__name__}"


def wrap(notifier, settings, *, opener=None):
    """The notifier build's last step: the same object when ntfy is off."""
    try:
        cfg = load_cfg(settings)
    except Exception:                                           # noqa: BLE001
        return notifier
    if not cfg.active:
        return notifier
    return NtfyTee(notifier, settings, cfg, opener=opener)


# --- digest push --------------------------------------------------------------


def push_digest(settings, source: str, lines, *, opener=None,
                now: datetime | None = None) -> str:
    """One `digest` push of `lines` (the Attention section or the changed
    lines). Nothing on an empty list or a NOTHING NEW beat."""
    lines = [str(x) for x in (lines or []) if str(x).strip()]
    if not lines or lines == ["NOTHING NEW"]:
        return "ntfy: nothing new"
    cfg = load_cfg(settings)
    name = messages.sender_of(settings)
    return push(settings, cfg, "digest", f"{name}: {source} ({len(lines)})",
                "\n".join(lines), urgent=False, now=now, opener=opener)


def report_digest(settings, source: str, lines, opener=None) -> str:
    """`--ntfy` on a digest verb: push, then one status line on stderr so the
    verb's stdout stays exactly the digest."""
    result = push_digest(settings, source, lines, opener=opener)
    print(result if str(result).startswith("ntfy:") else f"ntfy: {result}", file=sys.stderr)
    return result


# --- replay (trial measurement, no network) -------------------------------------


_ENTRY_RE = re.compile(r"^- (\d{4}-\d{2}-\d{2} \d{2}:\d{2}) (URGENT )?(.*)$")


def parse_digest(text: str) -> list[tuple[datetime, bool, str]]:
    """(when, urgent, text) per `- YYYY-MM-DD HH:MM [URGENT ]...` line, oldest first."""
    out = []
    for line in text.splitlines():
        m = _ENTRY_RE.match(line)
        if not m:
            continue
        try:
            when = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M")
        except ValueError:
            continue
        out.append((when, bool(m.group(2)), m.group(3)))
    out.sort(key=lambda e: e[0])
    return out


def replay(text: str, cfg: NtfyConfig, *, days: int = 7) -> dict:
    """Run digest entries through kind -> send -> Gate, ignoring `enabled`.
    The window is the `days` calendar days ending on the newest entry's day."""
    entries = parse_digest(text)
    per_day: dict[str, dict[str, int]] = {}
    totals = {"entries": 0, "pushes": 0, "quiet": 0, "rate": 0, "skipped": 0}
    if not entries:
        return {"days": per_day, "totals": totals, "window": []}
    last_day = entries[-1][0].date()
    first_day = last_day - timedelta(days=max(1, days) - 1)
    gate = Gate(cfg, {})
    for when, urgent, body in entries:
        if when.date() < first_day:
            continue
        day = when.strftime("%Y-%m-%d")
        row = per_day.setdefault(day, {"urgent": 0, "blocked": 0, "quiet": 0,
                                       "rate": 0, "pushes": 0})
        totals["entries"] += 1
        kind = kind_of(body, urgent=urgent)
        if kind is None or kind not in cfg.send:
            totals["skipped"] += 1
            continue
        verdict, _ = gate.admit(when, urgent=urgent)
        if verdict == "send":
            row[kind] += 1
            row["pushes"] += 1
            totals["pushes"] += 1
        else:
            row[verdict] += 1
            totals[verdict] += 1
    return {"days": dict(sorted(per_day.items())), "totals": totals,
            "window": [first_day.isoformat(), last_day.isoformat()]}


def format_replay(result: dict, cfg: NtfyConfig) -> str:
    head = (f"notify-replay: send={','.join(cfg.send) or '-'} "
            f"quiet_hours={'on' if cfg.quiet_hours else 'off'} "
            f"max_per_hour={cfg.max_per_hour}")
    lines = [head]
    window = result.get("window") or []
    if not window:
        return "\n".join(lines + ["no digest entries"])
    lines.append(f"window {window[0]} .. {window[1]}")
    lines.append(f"{'day':<10}  {'pushes':>6}  {'urgent':>6}  {'blocked':>7}  "
                 f"{'quiet':>5}  {'rate':>4}")
    for day, row in result["days"].items():
        lines.append(f"{day:<10}  {row['pushes']:>6}  {row['urgent']:>6}  "
                     f"{row['blocked']:>7}  {row['quiet']:>5}  {row['rate']:>4}")
    t = result["totals"]
    ndays = max(1, len(result["days"]))
    lines.append(f"total: {t['pushes']} pushes from {t['entries']} entries "
                 f"({t['pushes'] / ndays:.1f}/day); folded {t['quiet']} quiet, "
                 f"{t['rate']} rate; {t['skipped']} not pushed")
    return "\n".join(lines)
