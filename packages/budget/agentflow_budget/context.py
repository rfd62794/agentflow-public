"""The context ledger's read side: per-session context cost from the transcripts.

docs/directives/Context_Budget_Directive.md (3.1): claude.scan() already writes
state["context"][<transcript stem>] = {"project", "parent", "parent_confidence",
"turns": [{ts, model, context, output, kind}]} - one entry per assistant message,
context = input + cache_creation + cache_read. This module rolls those records up
for `agentflow budget context`, writes the small context-latest.json sidecar the
statusline and the prompt-hook nudge read (a 5 MB budget.json is not something a
50 ms statusline should parse), and derives the Smart Size ceilings the ledger can
supply for a (model, step kind).

Sessions are keyed by the transcript's file stem: a session's own id for a normal
session, "agent-<id>" for a nested subagent - whose "parent" field then holds the
spawning session's id, which is what parent -> children cost joins on.
"""

from __future__ import annotations

import json
import os
import statistics
from datetime import datetime
from pathlib import Path

LATEST_NAME = "context-latest.json"     # the sidecar statusline/nudge read
DEFAULT_SOFT = 120000
DEFAULT_HARD = 180000
ABOVE = 150000                  # the "share above" line the report's table shows
SMART_HEADROOM = 1.5            # p50 context of measured steps, plus headroom
SMART_MIN_SAMPLES = 3


def fmt_tokens(n) -> str:
    """187000 -> '187k'; 130429026 -> '130.4M'."""
    n = float(n or 0)
    if n >= 1e9:
        return f"{n / 1e9:.1f}B"
    if n >= 1e6:
        return f"{n / 1e6:.1f}M"
    if n >= 1e3:
        return f"{n / 1e3:.0f}k"
    return f"{n:.0f}"


def sessions(state: dict) -> dict[str, dict]:
    """state["context"], normalised: {stem: {"project","parent","parent_confidence",
    "turns": [{ts, model, context, output, kind}]}} - malformed entries dropped."""
    out = {}
    for stem, rec in (state.get("context") or {}).items():
        if not isinstance(rec, dict):
            continue
        turns = [t for t in (rec.get("turns") or []) if isinstance(t, dict)]
        if not turns:
            continue
        out[str(stem)] = {"project": str(rec.get("project") or ""),
                          "parent": str(rec.get("parent") or ""),
                          "work": str(rec.get("work") or ""),
                          "parent_confidence": str(rec.get("parent_confidence") or ""),
                          "turns": turns}
    return out


def session_rows(state: dict, *, registry: dict | None = None,
                 above: int = ABOVE) -> list[dict]:
    """One row per session, richest parent first.

    registry is directive_queue_mcp.ids.registry(state_dir) - {agent id: spawn record}.
    A headless run registers its transcript's session id there, so its "step" label
    ("beat", "headless", ...) is what separates beats' tokens from work tokens.
    """
    registry = registry or {}
    rows = []
    for stem, rec in sessions(state).items():
        turns = rec["turns"]
        ctxs = [int(t.get("context") or 0) for t in turns]
        kinds = {}
        for t in turns:
            k = str(t.get("kind") or "")
            kinds[k] = kinds.get(k, 0) + 1
        spawn = registry.get(stem) or {}
        rows.append({
            "session": stem,
            "project": rec["project"],
            # The transcript layout proves a subagent's parent; a headless run's
            # parent comes from agents.jsonl instead (it writes a flat transcript).
            "parent": rec["parent"] or str(spawn.get("parent_id") or ""),
            "work": rec["work"] or str(spawn.get("work_id") or ""),
            "parent_confidence": rec["parent_confidence"]
                                 or ("linked" if spawn.get("parent_id") else ""),
            "model": str(turns[-1].get("model") or ""),
            "turns": len(turns),
            "context": ctxs[-1],
            "input": sum(ctxs),
            "output": sum(int(t.get("output") or 0) for t in turns),
            "over_above": sum(1 for c in ctxs if c >= above),
            "kind": max(kinds.items(), key=lambda kv: kv[1])[0] if kinds else "",
            "step": str(spawn.get("kind") or ""),
            "first_ts": str(turns[0].get("ts") or ""),
            "last_ts": str(turns[-1].get("ts") or ""),
            "children": [],
            "children_input": 0,
        })
    by_session = {r["session"]: r for r in rows}
    for r in rows:
        parent = by_session.get(r["parent"])
        if parent is not None and parent is not r:
            parent["children"].append(r["session"])
            parent["children_input"] += r["input"]
    rows.sort(key=lambda r: -r["input"])
    return rows


def latest_by_project(state: dict) -> dict[str, dict]:
    """{project slug: {"session", "context", "model", "ts"}} - the session with the
    newest last turn under each project. The statusline's `ctx` block and the
    prompt-hook nudge both read this through the context-latest.json sidecar."""
    out: dict[str, dict] = {}
    for stem, rec in sessions(state).items():
        if stem.startswith("agent-"):        # a subagent transcript is never "the" session
            continue
        last = rec["turns"][-1]
        entry = {"session": stem, "context": int(last.get("context") or 0),
                 "model": str(last.get("model") or ""), "ts": str(last.get("ts") or "")}
        cur = out.get(rec["project"])
        if cur is None or entry["ts"] >= str(cur.get("ts") or ""):
            out[rec["project"]] = entry
    return out


SESSION_KEY = "session:"      # sidecar key prefix; a project slug never holds a ':'
SESSIONS_KEEP = 20


def latest_by_session(state: dict) -> dict[str, dict]:
    """{"session:<id>": {"session", "context", "model", "ts"}} for the newest
    SESSIONS_KEEP non-subagent sessions, so a hook that knows its own session_id
    reads that session's context instead of the project's newest."""
    rows = []
    for stem, rec in sessions(state).items():
        if stem.startswith("agent-"):
            continue
        last = rec["turns"][-1]
        rows.append((str(last.get("ts") or ""), stem, {
            "session": stem, "context": int(last.get("context") or 0),
            "model": str(last.get("model") or ""), "ts": str(last.get("ts") or "")}))
    rows.sort(key=lambda r: r[0])
    return {SESSION_KEY + stem: entry for _, stem, entry in rows[-SESSIONS_KEEP:]}


def write_latest(path, state: dict) -> None:
    """Rewrite the context-latest.json sidecar atomically (tmp + os.replace),
    carrying `window`/`used_pct`/`win_ts` forward when the row still names the
    same session - the statusline wrote them (Context_Hook_Real_Window (1))
    and a refresh must not clobber what it did not measure."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    out = {**latest_by_project(state), **latest_by_session(state)}
    try:
        old = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        old = {}
    if isinstance(old, dict):
        for key, rec in out.items():
            prev = old.get(key)
            if isinstance(prev, dict) and prev.get("session") == rec.get("session"):
                for f in _WINDOW_FIELDS:
                    if f in prev:
                        rec[f] = prev[f]                       # merge, not clobber
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(out, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


# ---- the real-window half: one shared level() the nudge, the over-hard listing
# and the statusline all decide with (Context_Hook_Real_Window_Directive (3)) ---

_WINDOW_FIELDS = ("window", "used_pct", "win_ts")
_WINDOW_STALE_S = 24 * 3600


def _fresh_window(rec: dict, *, now=None) -> int | None:
    """rec['window'] when its win_ts is fresh (<24h); else None - a stale figure
    belongs to a window the model may no longer have."""
    try:
        w = int((rec or {}).get("window") or 0)
    except (TypeError, ValueError):
        return None
    if w <= 0:
        return None
    ts = rec.get("win_ts")
    if not ts:
        return w
    try:
        t = datetime.fromisoformat(str(ts))
        ref = now or datetime.now().astimezone()
        if t.tzinfo is None:
            t = t.astimezone()
        if ref.tzinfo is None:
            ref = ref.astimezone()
        if (ref - t).total_seconds() > _WINDOW_STALE_S:
            return None
    except (TypeError, ValueError):
        return None                    # a stamp it cannot read is not provably fresh
    return w


def _used_pct(rec: dict) -> float | None:
    try:
        p = float((rec or {}).get("used_pct"))
    except (TypeError, ValueError):
        return None
    return p if 0 < p <= 100 else None


def _map_window(table, model: str) -> int | None:
    """The [context.windows] model-prefix map; the longest matching prefix wins."""
    if not isinstance(table, dict):
        return None
    best = None
    for prefix, w in table.items():
        try:
            w = int(w)
        except (TypeError, ValueError):
            continue
        if w > 0 and model.startswith(str(prefix)) and \
                (best is None or len(str(prefix)) > best[0]):
            best = (len(str(prefix)), w)
    return best[1] if best else None


def level(ctx, rec: dict, *, now=None):
    """("ok"|"soft"|"hard", pct, window, source) for one sidecar record - the
    single decision the prompt-hook nudge, `over_hard` and the statusline's
    ctx block share.

    Order of truth (Context_Hook_Real_Window (2)): (a) the record's own fresh
    `window`; (b) its `used_pct` (window derived for display); (c) the
    [context.windows] model-prefix map; (d) the fixed session_soft/session_hard
    token line, marked source "fixed". `ctx` is the [context] section - a
    config Context object or a plain dict."""
    get = ctx.get if isinstance(ctx, dict) \
        else (lambda k, d=None: getattr(ctx, k, d))

    def num(key, default):
        try:
            v = float(get(key, default))
            return v if v > 0 else default
        except (TypeError, ValueError):
            return default

    warn_pct, soft_pct = num("warn_pct", 80.0), num("soft_pct", 60.0)
    soft_tok, hard_tok = int(num("session_soft", DEFAULT_SOFT)), \
        int(num("session_hard", DEFAULT_HARD))
    try:
        tokens = int((rec or {}).get("context") or 0)
    except (TypeError, ValueError):
        tokens = 0

    window, pct, source = _fresh_window(rec, now=now), None, None
    if window is not None:
        pct, source = tokens / window * 100, "sidecar"
    else:
        p = _used_pct(rec)
        if p is not None:
            pct, source = p, "payload"
            window = int(tokens / (p / 100)) if p >= 1 and tokens > 0 else None
        else:
            window = _map_window(get("windows"), str((rec or {}).get("model") or ""))
            if window is not None:
                pct, source = tokens / window * 100, "map"
    if source is None:
        lvl = "hard" if tokens >= hard_tok else \
            "soft" if tokens >= soft_tok else "ok"
        return lvl, None, None, "fixed"
    lvl = "hard" if pct >= warn_pct else "soft" if pct >= soft_pct else "ok"
    return lvl, round(pct, 1), window, source


def persist_window(path, session_id: str, *, window=None, used_pct=None) -> None:
    """Merge the statusline's real-window figures into the session's existing
    sidecar record (Context_Hook_Real_Window (1)): `window` tokens, `used_pct`,
    `win_ts` now. A session with no record gets none - a fabricated
    zero-context row would shadow the project row the nudge reads. Never
    raises - the statusline runs after every response and must never block."""
    try:
        if not session_id or (window is None and used_pct is None):
            return
        path = Path(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}
        rec = data.get(f"{SESSION_KEY}{session_id}")
        if not isinstance(rec, dict):
            return                                     # enrich, never fabricate
        if window:
            rec["window"] = int(window)
        if used_pct is not None:
            rec["used_pct"] = float(used_pct)
        rec["win_ts"] = datetime.now().astimezone() \
            .isoformat(timespec="seconds")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:                                                    # noqa: BLE001
        pass


def tokens_by_work(state: dict, *, registry: dict | None = None) -> dict[str, int]:
    """{work_id: context tokens}: what each chargeback key's sessions spent on
    context (input + cache over every recorded turn). The scorecard's
    tokens-per-accepted-directive joins directive slugs on this.

    `registry` is the agents.jsonl spawn records: a headless run's transcript
    self-buckets as "session:<own id>" (a flat transcript never saw the
    worktree slug), so its spawn record's work_id - the directive slug the
    launcher recorded - supplies the chargeback key instead."""
    registry = registry or {}
    out: dict[str, int] = {}
    for stem, rec in sessions(state).items():
        work = rec["work"]
        spawn = registry.get(stem) or {}
        if (not work or work == f"session:{stem}") and spawn.get("work_id"):
            work = str(spawn.get("work_id") or "")
        if work:
            out[work] = out.get(work, 0) + sum(
                int(t.get("context") or 0) for t in rec["turns"])
    return out


def smart_ceilings(state: dict, *, registry: dict | None = None,
                   headroom: float = SMART_HEADROOM,
                   min_samples: int = SMART_MIN_SAMPLES) -> dict[tuple[str, str], int]:
    """{(model, step kind): context tokens} - the p50 context of the turns of each
    measured (model, step) pair, plus headroom. Smart Size (directive 1b): when
    [context] smart_size = true these override the configured ceilings where a kind
    has enough samples; a kind never seen keeps the configured number."""
    registry = registry or {}
    per: dict[tuple[str, str], list[int]] = {}
    for stem, rec in sessions(state).items():
        step = str((registry.get(stem) or {}).get("kind") or "")
        for t in rec["turns"]:
            model = str(t.get("model") or "")
            if not model:
                continue
            key = (model, step or str(t.get("kind") or "?"))
            per.setdefault(key, []).append(int(t.get("context") or 0))
    return {key: int(statistics.median(vals) * headroom)
            for key, vals in per.items() if len(vals) >= min_samples}


def render(rows: list[dict], *, soft: int = DEFAULT_SOFT, hard: int = DEFAULT_HARD,
           above: int = ABOVE) -> str:
    """`agentflow budget context`: one line per session (children indented under
    their parent), then the beats-vs-work split."""
    if not rows:
        return "no context records yet - the ledger fills as transcripts are scanned"
    lines = [f"{'session':<38} {'model':<24} {'kind':<12} {'turns':>5} {'ctx now':>8} "
             f">{fmt_tokens(above):>5} {'total in':>10}"]
    children = {c for r in rows for c in r["children"]}
    beats_in = beats_n = work_in = 0
    for r in rows:
        share = r["over_above"] / r["turns"] * 100 if r["turns"] else 0
        kind = r["step"] or r["kind"]
        marker = "  + " if r["session"] in children else ""
        line = (f"{marker}{r['session']:<38} {r['model'][:24]:<24} {kind[:12]:<12} "
                f"{r['turns']:>5} {fmt_tokens(r['context']):>8} {share:>4.0f}% "
                f"{fmt_tokens(r['input']):>10}")
        if r["children"]:
            line += f"  (+{len(r['children'])} sub: {fmt_tokens(r['children_input'])})"
        if r["context"] >= hard:
            line += "  OVER HARD"
        elif r["context"] >= soft:
            line += "  over soft"
        lines.append(line)
        if r["session"] in children:
            continue                                  # counted under its parent below
        if r["step"] == "beat" or r["kind"] == "loop":
            beats_in += r["input"] + r["children_input"]
            beats_n += 1
        else:
            work_in += r["input"] + r["children_input"]
    work_n = sum(1 for r in rows if r["session"] not in children) - beats_n
    lines.append("")
    lines.append(f"beats: {fmt_tokens(beats_in)} context tokens across {beats_n} "
                 f"session(s); work: {fmt_tokens(work_in)} across {max(work_n, 0)}")
    return "\n".join(lines)


def render_smart(ceilings: dict[tuple[str, str], int]) -> str:
    """`agentflow budget context --smart`: the ledger-derived ceilings."""
    if not ceilings:
        return ("no smart ceilings yet - a (model, step) needs "
                f"{SMART_MIN_SAMPLES} measured turns")
    lines = ["smart size: p50 context x1.5 per (model, step), from the ledger"]
    for (model, step), cap in sorted(ceilings.items()):
        # The turns column is what smart_size would pass as a subagent's
        # --max-turns for this (model, step) - what it would do, before it does.
        lines.append(f"{model:<30} {step:<12} {fmt_tokens(cap):>8}"
                     f"  -> {max(8, cap // 5000)} turns")
    return "\n".join(lines)
