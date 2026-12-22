"""Reading the status documents the other installs publish (collective status, spec C4).

Each install commits its status document as `status.json`, the only file on branch
`status/<install>` (directive A). This module fetches those documents with `gh api`,
caches them in `state_dir/peers.json` so a page render or chat command never hits GitHub
more than every few minutes, renders the one line chat and the site share, and raises
one alert when a peer goes quiet and one when it is back.

`settings.collective` is the raw `[collective]` table: `peers` is a list of
`{install, repo, ref, gh_user}` and `stale_minutes` says when a document is too old.
`seams` is a dict of test doubles: `run` replaces subprocess.run inside `fetch`, and
`fetch` replaces the whole document read inside `cached`/`stale_check`.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
from datetime import datetime
from pathlib import Path

from agentflow_loop import messages, status_schema
from agentflow_loop.messages import Message

CACHE_NAME = "peers.json"
DEFAULT_MAX_AGE_S = 240          # pages and chat never hit GitHub more than every 4 minutes
DEFAULT_STALE_MINUTES = 30       # collective.stale_minutes default (directive A)
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def _conf(settings) -> dict:
    conf = getattr(settings, "collective", None)
    return conf if isinstance(conf, dict) else {}


def _specs(settings) -> list[dict]:
    return [s for s in _conf(settings).get("peers") or [] if isinstance(s, dict)]


def _install(spec: dict) -> str:
    return str(spec.get("install") or spec.get("repo") or "?")


def _load(state_dir) -> dict:
    try:
        data = json.loads((Path(state_dir) / CACHE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(state_dir, data: dict) -> None:
    path = Path(state_dir) / CACHE_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1), encoding="utf-8")


def _age_s(iso, now: datetime) -> float | None:
    """Seconds since an ISO timestamp; None when it cannot be read."""
    try:
        dt = datetime.fromisoformat(str(iso))
        if dt.tzinfo is None and now.tzinfo is not None:
            dt = dt.replace(tzinfo=now.tzinfo)
        return (now - dt).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return None


def _gh_json(spec: dict, run=subprocess.run) -> str | None:
    """`gh api repos/<repo>/contents/status.json?ref=<ref>` under the spec's own gh user.

    Same pattern as agentflow_board.summary._gh_fetch: the token comes from
    `gh auth token -u <gh_user>` into GH_TOKEN, never from the environment file.
    """
    env = dict(os.environ)
    try:
        token = run(["gh", "auth", "token", "-u", spec["gh_user"]], capture_output=True, text=True,
                    timeout=30, stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW).stdout.strip()
        if token:
            env["GH_TOKEN"] = token
        r = run(["gh", "api", f"repos/{spec['repo']}/contents/status.json?ref={spec['ref']}"],
                capture_output=True, text=True, timeout=60, env=env,
                stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired, KeyError, AttributeError):
        return None
    return r.stdout if r.returncode == 0 else None


def fetch(spec: dict, seams: dict | None = None) -> dict | None:
    """The status document on `spec["ref"]` of `spec["repo"]`; None on any failure."""
    return fetch_checked(spec, seams)[0]


def fetch_checked(spec: dict, seams: dict | None = None) -> tuple[dict | None, str]:
    """fetch() plus the reader's reason: (doc, "") or (None, "not reachable") or
    (None, "status invalid: ...")."""
    run = (seams or {}).get("run") or subprocess.run
    raw = _gh_json(spec, run)
    if not raw:
        return None, "not reachable"
    try:
        doc = json.loads(base64.b64decode(json.loads(raw)["content"]).decode("utf-8"))
    except (ValueError, KeyError, TypeError):
        return None, "not reachable"
    return status_schema.read_status(doc)


def cached(settings, now: datetime, seams: dict | None = None,
           max_age_s: float = DEFAULT_MAX_AGE_S) -> list[dict]:
    """One `{"install", "doc", "error", "fetched_at"}` entry per configured peer.

    Entries younger than `max_age_s` come from `state_dir/peers.json`; anything older or
    missing is refetched and the cache rewritten (keeping the "stale" key stale_check owns).
    """
    seams = seams or {}
    fetcher = seams.get("fetch") or (lambda spec: fetch(spec, seams))
    state = _load(settings.state_dir)
    entries = {e.get("install"): e for e in state.get("entries") or [] if isinstance(e, dict)}
    out, dirty = [], False
    for spec in _specs(settings):
        install = _install(spec)
        old = entries.get(install)
        age = _age_s(old.get("fetched_at"), now) if old else None
        if old is not None and age is not None and age < max_age_s:
            out.append(old)
            continue
        try:
            if "fetch" in seams:                      # tests and callers that inject a fetcher
                doc = fetcher(spec)
                doc, error = status_schema.read_status(doc) if isinstance(doc, dict) \
                    else (None, "not reachable")
            else:
                doc, error = fetch_checked(spec, seams)
        except Exception as exc:
            doc, error = None, f"not reachable ({exc})"
        entries[install] = {"install": install, "doc": doc if isinstance(doc, dict) else None,
                            "error": error, "fetched_at": now.isoformat()}
        out.append(entries[install])
        dirty = True
    if dirty:
        state["entries"] = [entries[_install(s)] for s in _specs(settings)]
        _save(settings.state_dir, state)
    return out


def _run_name(run: dict) -> str:
    name = str(run.get("file") or "?")
    for suffix in ("_Directive.md", ".md"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _queue_count(queue, status: str) -> int:
    if not isinstance(queue, dict):
        return 0
    af, other = queue.get("agentflow"), queue.get("other")
    n = len(af.get(status) or []) if isinstance(af, dict) else 0
    if isinstance(other, dict):
        try:
            n += int(other.get(status) or 0)
        except (TypeError, ValueError):
            pass
    return n


def line(doc: dict, now: datetime, stale_minutes: float = DEFAULT_STALE_MINUTES) -> str:
    """The one line chat and the site show for a peer, e.g.
    'Tower: 1 Devin run (Web_Runs_Page), 2 in Review, budget ok - pulse 3 min ago'.
    A doc older than `stale_minutes` says 'QUIET for N min' instead.
    """
    if not isinstance(doc, dict):
        return ""
    label = str(doc.get("label") or doc.get("install") or "peer")
    age = _age_s(doc.get("updated_at"), now)
    if age is not None and age > stale_minutes * 60:
        return f"{label}: QUIET for {int(age // 60)} min"
    parts = []
    power_doc = doc.get("power") if isinstance(doc.get("power"), dict) else {}
    mode = str(power_doc.get("mode") or "normal")
    if mode == "adaptive" and power_doc.get("effective"):
        mode = f"adaptive({power_doc['effective']})"
    if mode != "normal":
        parts.append(f"{mode} power")             # a dimmed peer says so first
    runs = doc.get("runs") if isinstance(doc.get("runs"), dict) else {}

    def _tagged(r: dict) -> str:
        # The run's agent and lane ride the record when the publishing install
        # knows them (Claude_Model_Lanes §3.5); a pre-lanes doc shows the name.
        tag = str(r.get("agent") or "") + (f" · {r.get('lane')}" if r.get("lane") else "")
        return f"{_run_name(r)} ({tag})" if tag else _run_name(r)

    names = [_tagged(r) for r in runs.get("agentflow") or [] if isinstance(r, dict)]
    try:
        total = len(names) + int(runs.get("other_count") or 0)
    except (TypeError, ValueError):
        total = len(names)
    if total:
        parts.append(f"{total} run{'s' if total != 1 else ''}"
                     + (f" ({', '.join(names)})" if names else ""))
    for status in ("Approved", "In progress", "Review", "Blocked"):
        n = _queue_count(doc.get("queue"), status)
        if n:
            parts.append(f"{n} in {'progress' if status == 'In progress' else status}")
    paused = next((str(b).strip() for b in doc.get("budget") or [] if "paus" in str(b).lower()), "")
    parts.append(paused or "budget ok")
    ago = f"pulse {max(0, int(age // 60))} min ago" if age is not None else "no pulse yet"
    return f"{label}: {', '.join(parts)} - {ago}"


def capacity_line(doc: dict, now: datetime) -> str:
    """The headroom line the board and `agentflow status` show per install, e.g.
    'Tower: 1/2 slots, 18.4 GB free, busy until 17:00' - read straight from the
    published capacity block, never a fresh probe. Empty when the document
    carries no capacity block (a peer that predates capacity sharing)."""
    if not isinstance(doc, dict):
        return ""
    cap = doc.get("capacity")
    if not isinstance(cap, dict):
        return ""
    label = str(doc.get("label") or doc.get("install") or "peer")
    parts = []
    running, slots = cap.get("agents_running"), cap.get("agents_max")
    if running is not None and slots is not None:
        parts.append(f"{running}/{slots} slots")
    elif slots is not None:
        parts.append(f"{slots} slots")
    free = cap.get("free_ram_mb")
    if free is not None:
        try:
            parts.append(f"{float(free) / 1024:.1f} GB free")
        except (TypeError, ValueError):
            pass
    try:
        busy = datetime.fromisoformat(str(cap.get("busy_until")))
        if busy.tzinfo is not None:
            busy = busy.astimezone().replace(tzinfo=None)
        naive_now = now.astimezone().replace(tzinfo=None) \
            if now.tzinfo is not None else now
        if busy > naive_now:
            parts.append(f"busy until {busy:%H:%M}")
    except (TypeError, ValueError):
        pass
    notes = str(cap.get("notes") or "").strip()
    if notes:
        parts.append(notes)
    if not parts:
        return ""
    return f"{label}: {', '.join(parts)}"


def stale_check(settings, now: datetime, seams: dict | None = None, notify=None) -> list[str]:
    """Notify once when a peer's `updated_at` becomes older than `stale_minutes` (or the
    document cannot be read), and once when it is fresh again. Which peers are already
    known-quiet lives in `state_dir/peers.json` under "stale". Returns the lines sent.
    """
    conf = _conf(settings)
    try:
        stale_minutes = float(conf.get("stale_minutes") or DEFAULT_STALE_MINUTES)
    except (TypeError, ValueError):
        stale_minutes = DEFAULT_STALE_MINUTES
    entries = cached(settings, now, seams)
    state = _load(settings.state_dir)
    stale = state.get("stale") if isinstance(state.get("stale"), dict) else {}
    sent = []
    for entry in entries:
        install = str(entry.get("install") or "?")
        doc = entry.get("doc")
        label = str(doc.get("label") or install) if isinstance(doc, dict) else install
        age = _age_s(doc.get("updated_at"), now) if isinstance(doc, dict) else None
        quiet = not isinstance(doc, dict) or age is None or age > stale_minutes * 60
        if quiet and not stale.get(install):
            if not isinstance(doc, dict):
                detail = "its status document cannot be read"
            elif age is None:
                detail = "its status has no readable updated_at"
            else:
                detail = f"its status is {int(age // 60)} min old"
            stale[install] = True
            msg = Message(sender=messages.sender_of(settings), category="alert",
                          what=f"{label} is quiet", affects=detail,
                          reply="its work is unwatched until it publishes again")
        elif not quiet and stale.get(install):
            stale.pop(install, None)
            msg = Message(sender=messages.sender_of(settings), category="fyi",
                          what=f"{label} is back",
                          affects=f"pulse {max(0, int(age // 60))} min ago")
        else:
            continue
        line = messages.render(msg)
        sent.append(line)
        if notify is not None:
            try:
                messages.deliver(notify, msg)
            except Exception:
                pass                    # the alert path must not take the pulse down
    state["stale"] = stale
    _save(settings.state_dir, state)
    return sent
