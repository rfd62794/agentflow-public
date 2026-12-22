"""Transcript reads for the context ledger's consumers.

Split out of claude.py to keep it under the size ratchet; claude re-exports
these names, so `claude.session_turns` and friends keep working.
"""

from __future__ import annotations

import json
from pathlib import Path

CTX_TURNS_KEEP = 500          # newest turns kept per session in state["context"]
CTX_SESSIONS_KEEP = 50        # newest sessions kept there (evicted by last-turn ts)


def record_turn(state: dict, stem: str, project: str, lin, row) -> None:
    """The context ledger (Context_Budget_Directive 3.1): one turn entry per
    assistant message, keyed by the transcript's own name (the JSONL stem - a
    session id, or agent-<id> for a subagent, which keeps its parent's session id
    in parent)."""
    ctx = state.setdefault("context", {}).setdefault(
        stem, {"project": project, "parent": "", "work": "", "turns": []})
    ctx["project"] = project
    ctx["parent"] = lin.parent_id or ""
    ctx["work"] = lin.work_id or ""
    ctx["parent_confidence"] = lin.parent_confidence
    ctx["turns"].append(
        {"ts": row.ts.isoformat(), "model": row.model,
         "context": row.input_tokens + row.cache_creation_input_tokens
                    + row.cache_read_input_tokens,
         "output": row.output_tokens, "kind": row.kind})


def _message_text(msg: dict) -> str:
    """The text of a message's content blocks (user and assistant rows both carry a
    content list of {type: "text", ...} dicts; a plain string content is taken as is)."""
    content = (msg or {}).get("content")
    if isinstance(content, str):
        return content
    parts = [str(item.get("text") or "") for item in content or []
             if isinstance(item, dict) and item.get("type") == "text"]
    return "\n".join(p for p in parts if p)


def session_turns(path, limit: int = 10) -> list[tuple[str, str]]:
    """The transcript's last `limit` (user text, assistant final text) pairs.

    For the resume brief (Context_Budget_Directive 3.3): what the session was doing,
    as the clipped turns brief.turn_entry renders. A user row opens a pair; the next
    assistant row's text closes it. Tool results and sidechain rows are skipped -
    their "user" rows carry tool_result blocks, not words.
    """
    pairs: list[tuple[str, str]] = []
    pending: str | None = None
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return pairs
    for line in lines:
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict) or obj.get("isSidechain"):
            continue
        kind = obj.get("type")
        if kind == "user":
            text = _message_text(obj.get("message"))
            # A tool_result user row has no text; keep the pair that is open.
            if text:
                pending = text
        elif kind == "assistant" and pending is not None:
            text = _message_text(obj.get("message"))
            if text:
                pairs.append((pending, text))
                pending = None
    return pairs[-limit:]


def transcript_context(path) -> int:
    """The context tokens a transcript spent, deduped by message id like scan():
    input + cache_creation + cache_read over every assistant usage row."""
    seen: set = set()
    total = 0
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return 0
    for line in lines:
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict) or obj.get("type") != "assistant":
            continue
        usage = (obj.get("message") or {}).get("usage")
        if not isinstance(usage, dict):
            continue
        msg_id = obj["message"].get("id") or ""
        if msg_id and msg_id in seen:
            continue
        seen.add(msg_id)
        total += (int(usage.get("input_tokens") or 0)
                  + int(usage.get("cache_creation_input_tokens") or 0)
                  + int(usage.get("cache_read_input_tokens") or 0))
    return total


def _prune_context(state: dict) -> None:
    """Bound state["context"]: the newest CTX_TURNS_KEEP turns per session, and the
    CTX_SESSIONS_KEEP sessions with the newest last turn."""
    ctx = state.get("context")
    if not isinstance(ctx, dict):
        return
    for rec in ctx.values():
        turns = rec.get("turns") if isinstance(rec, dict) else None
        if isinstance(turns, list) and len(turns) > CTX_TURNS_KEEP:
            del turns[:-CTX_TURNS_KEEP]
    if len(ctx) > CTX_SESSIONS_KEEP:
        def last_ts(key):
            turns = ctx[key].get("turns") if isinstance(ctx[key], dict) else None
            return str(turns[-1].get("ts") or "") if turns else ""
        for key in sorted(ctx, key=last_ts)[:-CTX_SESSIONS_KEEP]:
            ctx.pop(key, None)
