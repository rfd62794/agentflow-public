"""`agentflow chat serve`, `agentflow chat answer` and `agentflow chat --as <actor>`.

serve: poll the install's adapters and route every message through the one router.
answer: run one conversation turn (spawned by services.ask) and send the answer back.
"""

from __future__ import annotations

import importlib
import json
import time
from datetime import datetime
from pathlib import Path

from agentflow_chat import router
from agentflow_chat.message import Message
from agentflow_chat.services import AgentFlowServices, sessions

ADAPTERS = {"telegram": "agentflow_chat.adapters.telegram",
            "slack": "agentflow_chat.adapters.slack",
            "web": "agentflow_chat.adapters.web"}


def adapter(name: str):
    if name not in ADAPTERS:
        raise KeyError(f"no chat adapter called {name!r}")
    return importlib.import_module(ADAPTERS[name])


def _log(settings, line: str) -> None:
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    with open(settings.state_dir / "chat.log", "a", encoding="utf-8") as handle:
        handle.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {line}\n")


def _offsets(settings) -> dict:
    try:
        return json.loads((settings.state_dir / "chat-offsets.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_offsets(settings, data: dict) -> None:
    path = settings.state_dir / "chat-offsets.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    tmp.replace(path)


def handle_one(settings, cfg: dict, name: str, msg: Message, *, services=None, send=None,
               call=None) -> str | None:
    """Route one incoming message and send the immediate reply. Returns the reply text."""
    mod = adapter(name)
    if not mod.allowed(cfg, msg):
        _log(settings, f"{name}: dropped a message from chat {msg.chat_id}")
        return None
    actor = cfg.get("actor", "robert-claude")
    if actor == "robert-claude":
        # Same treatment as service.current_actor(): only the one literal both
        # installs share gets the install's name; robert-slack/tobor-chat pass through.
        from directive_queue_mcp.config import human_actor
        actor = human_actor(actor)
    services = services or AgentFlowServices(settings, actor=actor)

    def routed() -> "router.Reply":
        try:
            return router.handle(msg, services)
        except Exception as exc:                     # one bad message must not stop the channel
            _log(settings, f"{name}: error on {msg.text[:60]!r}: {exc}")
            return router.Reply(f"that failed: {exc}")

    tap = getattr(mod, "tap", None)
    if msg.callback is not None and tap is not None:
        # A button tap is a reply Robert did not type: the adapter owns the ack and
        # the in-place edits; the desugared text still takes the typed-reply path.
        out = tap(cfg, msg, lambda: routed().text, call=call)
        _log(settings, f"{name}: tap {msg.callback.get('data', '?')} -> {out!r}")
        return out
    reply = routed()
    sent = (send or mod.send)(cfg, msg.chat_id, reply.text, msg.thread, who=reply.who)
    _log(settings, f"{name}: {router.classify(msg.text)[0]} -> {'sent' if sent is not False else 'SEND FAILED'}")
    return reply.text


def serve(settings, *, once: bool = False) -> int:
    names = list(settings.chat.get("adapters", []))
    if not names:
        _log(settings, "chat serve: no adapters configured ([chat] adapters)")
        return 1
    offsets = _offsets(settings)
    timeout = 50 if len(names) == 1 else 10
    _log(settings, f"chat serve started: {names}")
    while True:
        for name in names:
            cfg = settings.chat.get(name, {})
            try:
                got = adapter(name).poll(cfg, offsets.get(name, 0), timeout=timeout)
            except Exception as exc:                     # one bad poll must not kill the channel
                _log(settings, f"{name}: poll failed: {exc}")
                time.sleep(5)
                continue
            if got is None:
                time.sleep(5)
                continue
            messages, offsets[name] = got
            _save_offsets(settings, offsets)          # before acting: a crash cannot replay a command
            for msg in messages:
                handle_one(settings, cfg, name, msg)
        if once:
            return 0


def answer(settings, job_file: Path, *, ask=None, send=None, collect=None,
           beat=None) -> str:
    """One Companion turn for a spawned job file; always releases the chat's lock."""
    from agentflow_chat import companion
    from agentflow_loop import accounts, brief, plugins

    job = json.loads(Path(job_file).read_text(encoding="utf-8"))
    Path(job_file).unlink(missing_ok=True)
    msg = Message(job["channel"], job["chat_id"], job.get("user", ""), job["text"], job.get("thread"))
    s = sessions(settings)
    try:
        fork = s.get(f"{msg.key}#fork")
        if fork:
            s.set(f"{msg.key}#fork", None)
        text, new_session = companion.turn(
            settings, msg, s.get(msg.key), fork, ask=ask, collect=collect, beat=beat,
            ledger=plugins.build(settings.ledger, settings), env=accounts.child_env(settings))
        s.set(msg.key, new_session)
        brief.append(settings.brief_file, msg.channel, brief.turn_entry(msg.text, text))
        target = _answer_target(settings, msg)
        if target is not None:
            name, cfg, chat_id = target
            (send or adapter(name).send)(cfg, chat_id, text, msg.thread, who="claude")
        return text
    finally:
        s.release(msg.key)


def _answer_target(settings, msg: Message):
    """Where an answer goes: back to the chat it came from. A command-line question (Tobor)
    goes to the install's first chat adapter's owner, the way `heartbeat.py --ask` did -
    and a relayed command (chat_id "relay") the same, since the asking channel lives on
    the calling install, not this one."""
    if msg.chat_id == "relay":
        pass                                            # owner-chat fallback below
    elif msg.channel == "web":
        from agentflow_chat.adapters import web
        return "web", {"store": str(web.store(settings.state_dir))}, msg.chat_id
    elif msg.channel in ADAPTERS:
        cfg = settings.chat.get(msg.channel) or {}
        if cfg:                         # a channel this install actually serves answers in place
            return msg.channel, cfg, msg.chat_id
    names = list(settings.chat.get("adapters", []))
    if not names:
        return None
    cfg = settings.chat.get(names[0], {})
    owner = cfg.get("owner_chat_id") or cfg.get("channel_id")
    return (names[0], cfg, owner) if owner else None


def cli_message(settings, text: str, actor: str) -> str:
    """`agentflow chat --as <actor> "<text>"`: one message through the router; reply printed."""
    msg = Message("cli", actor, actor, text)
    return router.handle(msg, AgentFlowServices(settings, actor=actor)).text


def say(settings, actor: str, text: str, *, services=None, send_mail=None) -> str:
    """`agentflow chat say --as <actor> "<text>"`: post a statement to the shared room.

    Append-only: a say is a bulletin-board post, not a question - the router never sees
    it and nobody is expected to answer. After the append, a post that names an agent
    (`@<name> <text>`, or the `devin: <repo>: <task>` dispatch line) is scanned by
    mentions.scan, which turns it into queue work or mail through the normal channels
    - never a reply into the room. Returns a one-line confirmation.
    """
    from agentflow_chat import mentions
    from agentflow_chat.adapters import web
    who = web.clean_who(actor)
    web.append(web.store(settings.state_dir), who, text)
    outcome = mentions.scan(settings, who, text, actor=actor, services=services,
                            send_mail=send_mail)
    if outcome:
        _log(settings, f"say {who}: {outcome}")
    return f"posted as {who}" + (f" - {outcome}" if outcome else "")
