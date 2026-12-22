"""`agentflow context`: the context-pack surface - pack | propose | brief |
ack | seed. The composition root: this is the only place adapters are wired
to the builder. The HTTP route waits for the shell client API (spec 10)."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import config
from ._shared import load_settings

NAME = "context"


class _Clock:
    def now_iso(self) -> str:
        return datetime.now(timezone.utc).isoformat()

    def now_ts(self) -> float:
        return datetime.now(timezone.utc).timestamp()


def add_parser(sub) -> None:
    ctx = sub.add_parser("context", help="the context pack: pack | propose | "
                                         "brief | ack | seed")
    ctx.add_argument("context_cmd",
                     choices=("pack", "propose", "brief", "ack", "seed"))
    ctx.add_argument("--agent", default="",
                     help="pack/brief/ack: the calling agent's name")
    ctx.add_argument("--task", default="",
                     help="pack: a one-line task statement, used only as the "
                          "recall query")
    ctx.add_argument("--install", default=None,
                     help="pack/brief: the install name (default this one)")
    ctx.add_argument("--budget", type=int, default=0,
                     help="pack: total token budget (default the code "
                          "heuristic)")
    ctx.add_argument("--cursor", type=int, default=None,
                     help="pack/ack: the event id the caller already has")
    ctx.add_argument("--json", action="store_true",
                     help="pack: print the canonical pack")
    ctx.add_argument("--write", default=None,
                     help="pack: also write the pack bytes to PATH")
    ctx.add_argument("--scope", default=None,
                     help="propose: personal | team | shared")
    ctx.add_argument("--text", default=None,
                     help="propose/brief: the proposal or brief text")
    ctx.add_argument("--source", default="cli",
                     help="propose: where this proposal comes from")
    ctx.add_argument("--supersedes", default=None,
                     help="propose: the older proposal id this corrects")
    ctx.add_argument("--pack-hash", default=None,
                     help="ack: the pack hash being acknowledged")
    ctx.add_argument("--file", default=None,
                     help="seed: the seed file path")
    ctx.add_argument("--apply", action="store_true",
                     help="seed: actually write (default dry-run)")


def _memory_db(settings) -> str:
    mem = getattr(settings, "memory", None) or {}
    db = mem.get("db")
    return str(Path(settings.state_dir) / (db or "memory.db"))


def _sources(settings, clock):
    from agentflow_loop.context_pack import (handoff_store, memory_adapter,
                                             sources)
    return SimpleNamespace(
        rules=sources.RepoRulesSource(config.REPO_ROOT),
        snapshot=sources.SnapshotSource(settings),
        memory=memory_adapter.StoreMemoryPort(_memory_db(settings)),
        handoff=handoff_store.FileHandoffStore(settings.state_dir),
        clock=clock)


def _pack_dict(pack) -> dict:
    return {
        "version": pack.version, "hash": pack.hash,
        "generated_at": pack.generated_at, "staleness": pack.staleness,
        "redactions": pack.redactions, "error": pack.error,
        "sections": [
            {"name": s.name, "state": s.state, "tokens": s.tokens,
             "truncated": list(s.truncated),
             "items": [{"id": i.id, "kind": i.kind, "text": i.text,
                        "source": i.source, "written_at": i.written_at,
                        "scope": i.scope, "tag": i.tag}
                       for i in s.items]}
            for s in pack.sections],
    }


def _pack_text(pack) -> str:
    lines = [f"context pack v{pack.version} "
             f"{'ERROR: ' + pack.error if pack.error else pack.hash[:12]}"]
    for s in pack.sections:
        state = f" [{s.state}]" if s.state != "ok" else ""
        lines.append(f"== {s.name} ({s.tokens} tok{state}) ==")
        for i in s.items:
            lines.append(f"  [{i.id}] {i.text[:120]}")
        for t in s.truncated:
            lines.append(f"  (truncated: {t})")
    lines.append(f"staleness: {pack.staleness}  redactions: {pack.redactions}")
    return "\n".join(lines)


def _cmd_pack(args, settings, clock) -> int:
    from agentflow_loop.context_pack import builder, sources
    from agentflow_loop.context_pack.types import PackRequest
    request = PackRequest(
        agent=args.agent, install=args.install or settings.name,
        task=args.task or "", budget_tokens=args.budget, cursor=args.cursor,
        caller_scope=sources.caller_scope_from_settings(settings))
    pack = builder.build_pack(request, _sources(settings, clock))
    body = json.dumps(_pack_dict(pack), indent=2, ensure_ascii=False,
                      default=str) if args.json else _pack_text(pack)
    print(body)
    if args.write:
        Path(args.write).write_text(body + "\n", encoding="utf-8")
    return 0 if pack.error is None else 1


def _cmd_propose(args, settings, clock) -> int:
    from agentflow_loop.context_pack import proposals
    proposal, refusal = proposals.propose(
        settings.state_dir, scope=args.scope or "personal",
        text=args.text or "", source=args.source,
        supersedes=args.supersedes, clock=clock)
    if refusal:
        print(refusal)
        return 1
    print(f"proposed {proposal.id}")
    return 0


def _cmd_brief(args, settings, clock) -> int:
    from agentflow_loop.context_pack import handoff_store
    brief = handoff_store.write_brief(
        settings.state_dir, args.agent, text=args.text or "",
        install=args.install or settings.name, cursor=args.cursor, clock=clock)
    print(f"brief {brief.agent} @ {brief.written_at}")
    return 0


def _cmd_ack(args, settings, clock) -> int:
    from agentflow_loop.context_pack import handoff_store
    # No events.jsonl writer is exposed on main (shell spec section 5 is not
    # built); emit stays unset - the report notes the context.ack event is
    # skipped until that writer exists.
    receipt = handoff_store.ack(settings.state_dir, args.agent,
                                args.pack_hash or "", args.cursor, clock=clock)
    print(f"ack {receipt.agent} {receipt.pack_hash} @ {receipt.ts}")
    return 0


def _cmd_seed(args, settings, clock) -> int:
    from agentflow_loop.context_pack import memory_adapter, redact
    from agentflow_memory import config_loader, store
    if not args.file:
        print("seed needs --file PATH")
        return 2
    try:
        entries = json.loads(Path(args.file).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"seed: cannot read {args.file}: {exc.__class__.__name__}")
        return 2
    if not isinstance(entries, list):
        print("seed: file must be a JSON list")
        return 2
    cfg = config_loader.service_config()
    port = memory_adapter.StoreMemoryPort(cfg["db_path"])
    planned = []
    for entry in entries:
        key = str(entry.get("key") or "")
        text = str(entry.get("text") or entry.get("content") or "")
        if not key or not text:
            print("seed: every entry needs key and text")
            return 2
        if redact.scan(text):
            print(f"seed: entry {key} carries a secret-shaped string - refuse")
            return 2
        planned.append((entry, port.get(key) is not None))
    if not args.apply:
        for entry, exists in planned:
            mark = "exists" if exists else "new"
            print(f"seed[{mark}] {entry.get('key')} "
                  f"({entry.get('layer', '?')}/{entry.get('scope', '?')})")
        print(f"dry-run: {len(planned)} entries; --apply to write")
        return 0
    for entry, _ in planned:
        asyncio.run(store.store_memory(
            str(entry["key"]), str(entry.get("text") or entry.get("content")),
            layer=str(entry.get("layer") or "lessons"),
            source=str(entry.get("source") or "seed"),
            db_path=cfg["db_path"], scope=str(entry.get("scope") or "shared"),
            hold=cfg["scopes"]["hold"]))
    print(f"seeded {len(planned)} entries")
    return 0


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    clock = _Clock()
    if args.context_cmd == "pack":
        return _cmd_pack(args, settings, clock)
    if args.context_cmd == "propose":
        return _cmd_propose(args, settings, clock)
    if args.context_cmd == "brief":
        return _cmd_brief(args, settings, clock)
    if args.context_cmd == "ack":
        return _cmd_ack(args, settings, clock)
    if args.context_cmd == "seed":
        return _cmd_seed(args, settings, clock)
    return 2
