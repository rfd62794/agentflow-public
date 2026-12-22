"""Peer reachability for the collective status (the structured errors
swarm_status and doctor share), extracted from collective.py under the
600-line source cap. `collective` re-exports every public name here, so
callers keep using `collective.peer_statuses`/`peer_entry`/`PEER_*`.
"""

from __future__ import annotations

from datetime import datetime

from agentflow_loop import peer_health, peers

HEARTBEAT_DEFAULT_MIN = 60

#: One line per error word - the row's `detail` in swarm_status and doctor alike.
PEER_ERROR_HINTS = {
    "fastpath_timeout": "tailnet or the peer's collective-serve is down; mail may "
                        "still flow through a hub",
    "no_status_published": "peer has no Collective task or it is not running "
                           "(on the peer: `agentflow install-task collective`)",
    "status_stale": "published, but updated_at is older than 3 publish beats - "
                    "the peer's Collective task may have stopped",
}
PEER_ERRORS = tuple(PEER_ERROR_HINTS)


def _peer_stale_s(conf: dict) -> float:
    """status_stale's threshold: `updated_at` older than 3 publish beats, one beat
    being [collective] heartbeat_minutes (default HEARTBEAT_DEFAULT_MIN)."""
    try:
        beat = float(conf.get("heartbeat_minutes") or HEARTBEAT_DEFAULT_MIN)
    except (TypeError, ValueError):
        beat = HEARTBEAT_DEFAULT_MIN
    return 3 * beat * 60


def _latest_seen(*values) -> str | None:
    """The newest ISO timestamp among `values`, as the original string (None when
    none parse). Naive and aware stamps compare on their naive fields."""
    best_dt, best = None, None
    for v in values:
        try:
            dt = datetime.fromisoformat(str(v))
        except (TypeError, ValueError):
            continue
        key = dt.replace(tzinfo=None)
        if best_dt is None or key > best_dt:
            best_dt, best = key, str(v)
    return best


def peer_entry(spec: dict, conf: dict, now: datetime, *, request=None,
               git_fetch=None, peer_token=None, cached_doc=None,
               health=None, proxy: str = "") -> dict:
    """One peer's status document, the way swarm_status and doctor show it:
    {install, doc, error, detail, last_seen, tried, fetched_at, url}. `url` is
    the peer's fastpath endpoint (None for a git-plane-only peer) - the pulse's
    once-per-window backoff row keys its emit ledger on it.

    Transports are tried in order - the peer's fast path (GET <fastpath
    endpoint>/status, the live document) first, then its git status ref
    (status.json on refs/heads/<ref> via `gh api`, peers.fetch's path). `tried`
    records which ran; `last_seen` is the newest `updated_at` seen on any leg,
    the peers.json cache included. `error` names the failed leg instead of a
    bare "not reachable":

    - ``fastpath_timeout`` - the peer's :8788 did not answer. When a document
      came through anyway (the git ref or the cache), this is "the peer is up
      but its status fetch fails", not "the peer is dark".
    - ``no_status_published`` - the fast path answered but carried no status
      document, or the git status ref is missing: nothing is being published.
    - ``status_stale`` - a document exists but its `updated_at` is older than
      three publish beats (_peer_stale_s).
    - ``backoff`` - `health` (the pulse's peer_health ledger) says this peer's
      last probe is still inside its backoff window, so no remote leg ran at
      all: the row reports the standing "unreachable since" note from the last
      real failure instead of paying another timeout.

    A real probe records its outcome on `health` (reachability resets the
    backoff whatever the document said; a timeout doubles it). `proxy` is the
    resolved [mailbox] proxy the doctor passes down: the default request rides
    it for non-loopback peers; an injected `request` seam keeps its
    (url, token, timeout=...) signature and never sees it.
    """
    from directive_queue_mcp import relay as fastpath
    request = request or (lambda url, token, **kw:
                          fastpath.request(url, token, proxy=proxy, **kw))
    peer_token = peer_token or fastpath.peer_token
    git_fetch = git_fetch or (lambda sp: peers.fetch(sp))
    install = str(spec.get("install") or spec.get("repo") or "?")
    tried: list[str] = []
    fp_timeout = fp_no_doc = False
    docs: list[dict] = []
    url = fastpath.peer_url(spec)
    backed_off = bool(url) and health is not None and not health.should_probe(url, now)
    if backed_off:
        tried.append("backoff")
    elif url:
        token, _why = peer_token(spec, conf)
        if token:
            tried.append("fastpath")
            try:
                status, body = request(url.rstrip("/") + "/status", token,
                                       timeout=fastpath.PROBE_TIMEOUT_S)
            except Exception:                                            # noqa: BLE001
                fp_timeout = True                                        # no answer at all
            else:
                if status == 200 and isinstance(body, dict) and body:
                    docs.append(body)
                else:
                    fp_no_doc = True                                     # answered, no document
            if health is not None:
                # any HTTP answer - even a bare one - means the peer IS up
                health.record(url, not fp_timeout, now)
    if not docs and not backed_off and spec.get("repo") and spec.get("ref"):
        tried.append("git")
        try:
            got = git_fetch(spec)
        except Exception:                                                # noqa: BLE001
            got = None
        if isinstance(got, dict):
            docs.append(got)
    if isinstance(cached_doc, dict):
        docs.append(cached_doc)
    doc = docs[0] if docs else None
    last_seen = _latest_seen(*(d.get("updated_at") for d in docs))
    if backed_off:
        error = "backoff"
        detail = health.backoff_note(url)
    else:
        error = ""
        if doc is not None:
            age = peers._age_s(doc.get("updated_at"), now)
            if age is not None and age <= _peer_stale_s(conf):
                error = "fastpath_timeout" if fp_timeout else ""
            else:
                error = "status_stale"
        elif fp_no_doc or "git" in tried:
            error = "no_status_published"
        elif fp_timeout:
            error = "fastpath_timeout"
        else:
            error = "no_status_published"    # neither transport could even be tried
        detail = PEER_ERROR_HINTS.get(error, "")
    return {"install": install, "doc": doc, "error": error,
            "detail": detail, "url": url,
            "last_seen": last_seen, "tried": tried,
            "fetched_at": now.isoformat()}


def peer_statuses(settings, now: datetime | None = None, *, request=None,
                  git_fetch=None, peer_token=None, pulse=False,
                  proxy: str = "") -> list[dict]:
    """One peer_entry per configured peer - drop-in for oversight's peers_cached
    seam: peer_statuses(settings, now) instead of peers.cached's bare
    "not reachable". The last-known documents in state_dir/peers.json (which
    peers.cached owns) still contribute `last_seen` when both legs are down.

    pulse=True is the pulse's own pass: probes honor the peer_health backoff
    and record their outcomes. The default - a hand-run doctor, swarm_status,
    the doctor MCP tool - ignores the file and probes every peer for real.
    `proxy` is the resolved [mailbox] proxy the doctor passes for peers a
    userspace-tailscale install can only reach through tailscaled's proxy.
    """
    now = now or datetime.now()
    conf = getattr(settings, "collective", None) or {}
    state_dir = getattr(settings, "state_dir", None)
    state = peers._load(state_dir) if state_dir else {}
    cached = {e.get("install"): e.get("doc")
              for e in state.get("entries") or [] if isinstance(e, dict)}
    health = peer_health.PeerHealth(settings) if pulse else None
    return [peer_entry(spec, conf, now, request=request, git_fetch=git_fetch,
                       peer_token=peer_token,
                       cached_doc=cached.get(str(spec.get("install") or "")),
                       health=health, proxy=proxy)
            for spec in conf.get("peers") or [] if isinstance(spec, dict)]


# --- the beat's `peers:` line (Queue_Pickup_Janitor WP4) -------------------
#: How many repos one peer's pending tail names before "+N more".
PEERS_LINE_MAX_REPOS = 3
#: The order a peer's pending counts are named in - what needs a pickup first.
PENDING_ORDER = ("Approved", "Queued", "In progress", "Review", "Blocked")


def _hhmm(stamp: datetime, now: datetime) -> str:
    """05:28 the same day, "Dec 06 05:28" otherwise."""
    if stamp.date() == now.date():
        return stamp.strftime("%H:%M")
    return stamp.strftime("%b %d %H:%M")


def _ago(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 3600:
        return f"{int(seconds // 60)}m"
    if seconds < 48 * 3600:
        return f"{int(seconds // 3600)}h"
    return f"{int(seconds // 86400)}d"


def _naive(value) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    # Stamps are naive local as the pulse writes them; an aware one is made the same.
    return dt.astimezone().replace(tzinfo=None) if dt.tzinfo is not None else dt


def _clean(text) -> str:
    """A peer-written name as one plain token: no control characters or `|`,
    which would split the beat report or blur the line's separators."""
    out = "".join(ch if ch.isprintable() and ch != "|" else " " for ch in str(text))
    return " ".join(out.split())[:60] or "?"


def _pending_tail(doc: dict, age_s: float | None) -> str:
    """"pending there (as last published, 11h old): AgentFlow 2 Approved, ..." -
    `no data` when the peer never published the block, `none` when it published
    an empty one. Never a made-up zero."""
    block = doc.get("pending")
    age = f", {_ago(age_s)} old" if age_s is not None else ""
    head = f"pending there (as last published{age})"
    if not isinstance(block, dict):
        return f"{head}: no data"
    parts = []
    for repo in sorted(block, key=str):
        counts = block.get(repo)
        if not isinstance(counts, dict):
            continue
        items = []
        for status in PENDING_ORDER:
            try:
                n = int(counts.get(status) or 0)
            except (TypeError, ValueError):
                continue
            if n > 0:
                items.append(f"{n} {status}")
        if items:
            parts.append(f"{_clean(repo)} {', '.join(items)}")
    if not parts:
        return f"{head}: none"
    extra = len(parts) - PEERS_LINE_MAX_REPOS
    shown = "; ".join(parts[:PEERS_LINE_MAX_REPOS])
    return f"{head}: {shown}" + (f"; +{extra} more" if extra > 0 else "")


def _peer_segment(spec: dict, conf: dict, now: datetime, cached: dict,
                  ledger: dict) -> str:
    install = str(spec.get("install") or spec.get("repo") or "?")
    entry = cached.get(install) if isinstance(cached.get(install), dict) else {}
    doc = entry.get("doc") if isinstance(entry.get("doc"), dict) else None
    label = _clean((doc or {}).get("label") or install)
    bits = []
    updated = _naive((doc or {}).get("updated_at")) if doc else None
    age_s = (now - updated).total_seconds() if updated is not None else None
    if doc is None or updated is None:
        bits.append("no data")
    elif age_s is not None and age_s > _peer_stale_s(conf):
        bits.append(f"stale {_ago(age_s)} (last ok {_hhmm(updated, now)})")
    else:
        bits.append(f"ok {_ago(age_s or 0)} ago")
    from directive_queue_mcp import relay as fastpath
    url = fastpath.peer_url(spec)
    health = ledger.get(str(url).rstrip("/")) if url else None
    if isinstance(health, dict) and health.get("ok") is False:
        since = _naive(health.get("since") or health.get("at"))
        bits.append(f"unreachable since {_hhmm(since, now)}" if since else "unreachable")
    seg = f"{label} {', '.join(bits)}"
    if doc is not None and updated is not None:      # counts only with their age
        seg += f" | {_pending_tail(doc, age_s)}"
    return seg


def peers_line(settings, now: datetime | None = None) -> str | None:
    """The beat's `peers:` line, from what is already on disk - the peers.json
    cache and the peer_health ledger, never a probe:

        peers: personal-laptop stale 11h (last ok 05:28), unreachable since 06:10
        | pending there (as last published, 11h old): AgentFlow 2 Approved

    Robert can tell "the Laptop is down" from "the Laptop is not picking up".
    A peer never fetched or never published reads `no data`, never zero. None
    when no peers are configured; any bad file degrades to `no data`."""
    conf = getattr(settings, "collective", None) or {}
    specs = [s for s in conf.get("peers") or [] if isinstance(s, dict)]
    if not specs:
        return None
    now = now or datetime.now()
    if now.tzinfo is not None:
        now = now.astimezone().replace(tzinfo=None)
    state_dir = getattr(settings, "state_dir", None)
    try:
        state = peers._load(state_dir) if state_dir else {}
    except Exception:                                                    # noqa: BLE001
        state = {}
    entries = state.get("entries") if isinstance(state, dict) else None
    cached = {str(e.get("install")): e for e in entries
              if isinstance(e, dict)} if isinstance(entries, list) else {}
    try:
        ledger = peer_health.PeerHealth(settings)._load()
    except Exception:                                                    # noqa: BLE001
        ledger = {}
    segs = []
    for spec in specs:
        try:
            segs.append(_peer_segment(spec, conf, now, cached, ledger))
        except Exception:                                                # noqa: BLE001
            segs.append(f"{spec.get('install') or '?'} no data")
    return "peers: " + " || ".join(segs)
