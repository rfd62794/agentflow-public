"""`agentflow intro`: the install introduces itself, in one screen of plain language.

docs/notes/2026-09-24-friendly-self-introducing-agentflow.md (Robert: "ensure the entire
system is as user friendly, and self-build self introduction as possible"). The same text a
new person reads first, the TUI header shows, and an install can post when it joins:

  I am personal-laptop, an AgentFlow install on Windows. I run the pulse (flow, attention)
  every 3-5 minutes, chat on Telegram, answer peers on the fast path (port 8788) and
  dispatch Claude and Devin runs. My peers: tower-b, claude-cloud. Talk to me: Telegram,
  Claude Desktop (the agentflow MCP server), `agentflow chat`, or the mailbox as
  robert-claude-personal-laptop. Right now: 2 runs live, 3 rows waiting on Robert, power normal.

Facts only - each read is best effort, and one it cannot make says "?" instead of guessing.
"""

from __future__ import annotations

import platform
from datetime import datetime

_OS = {"Windows": "Windows", "Linux": "Linux", "Darwin": "macOS"}


def _minutes(span) -> str:
    try:
        lo, hi = (float(span[0]), float(span[1]))
    except (TypeError, ValueError, IndexError):
        return "?"
    fmt = lambda v: f"{v:g}"                                             # noqa: E731
    return fmt(lo) if lo == hi else f"{fmt(lo)}-{fmt(hi)}"


def _join(items: list[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def _live_runs() -> int | None:
    try:
        from directive_queue_mcp import runner
        return sum(1 for rec in (runner.last_runs() or {}).values() if runner.record_alive(rec))
    except Exception:                                                    # noqa: BLE001
        return None


def _waiting(settings) -> int | None:
    """How many rows `agentflow decisions` would list (protected repos excluded)."""
    try:
        from agentflow_loop import decisions as dec
        from agentflow_loop import deps as deps_mod
        deps = deps_mod.default(settings, None)
        rows = [d for d in deps.directives() if getattr(d, "repo", None) not in settings.protected]
        return len(dec.pending(rows, unmet=getattr(deps, "unmet", None)))
    except Exception:                                                    # noqa: BLE001
        return None


def _human(settings) -> str:
    """The install's human actor, read from the install being introduced (its own config),
    not from whatever AGENTFLOW_CONFIG the shell happens to carry."""
    import os

    from directive_queue_mcp import config as qconfig
    source = getattr(settings, "source", None)
    return qconfig.human_actor("robert-claude",
                               {"AGENTFLOW_CONFIG": str(source)} if source else dict(os.environ))


def _has_mailbox(settings) -> bool:
    try:
        from directive_queue_mcp import mailbox_client
        return bool(mailbox_client.config_block({"AGENTFLOW_CONFIG": str(settings.source)})
                    .get("hub_url"))
    except Exception:                                                    # noqa: BLE001
        return False


def facts(settings, *, caps=None, live_runs=None, waiting=None, power_mode=None,
          system: str | None = None) -> dict:
    """What the introduction says, as data. Seams default to the real readers."""
    from agentflow_loop import doctor
    from agentflow_loop import power as pw
    if caps is None:
        try:
            caps = doctor.capabilities(settings)
        except Exception:                                                # noqa: BLE001
            caps = []
    have = {(g, n) for g, n, present, _ in caps if present}
    if live_runs is None:
        live_runs = _live_runs()
    if waiting is None:
        waiting = _waiting(settings)
    if power_mode is None:
        try:
            power_mode = pw.current(settings, datetime.now().astimezone())
        except Exception:                                                # noqa: BLE001
            power_mode = None
    coll = getattr(settings, "collective", None) or {}
    peers = [str(p.get("install") or p.get("repo") or "") for p in coll.get("peers") or []
             if isinstance(p, dict)]
    fastpath = coll.get("fastpath_port") if (coll.get("fastpath_token_file")
                                             or coll.get("fastpath_port")) else None
    mailbox = _has_mailbox(settings)
    try:
        human = _human(settings)
    except Exception:                                                    # noqa: BLE001
        human = "robert-claude"
    pulse = getattr(settings, "pulse", None)
    return {
        "name": settings.name,
        "os": _OS.get(system or platform.system(), system or platform.system()),
        "pulse_levels": list(getattr(pulse, "levels", ()) or ()),
        "pulse_minutes": _minutes(getattr(pulse, "flow_minutes", None)),
        "telegram": ("adapters", "telegram") in have,
        "slack": ("adapters", "slack") in have,
        "fastpath_port": fastpath,
        "agents": [n for n in ("claude", "devin", "openclaw") if ("agents", n) in have],
        "peers": [p for p in peers if p],
        "mailbox_as": human if mailbox else "",
        "live_runs": live_runs,
        "waiting": waiting,
        "power": power_mode,
    }


def text(f: dict) -> str:
    q = lambda v: "?" if v is None else v                                # noqa: E731
    does = []
    if f["pulse_levels"]:
        does.append(f"run the pulse ({', '.join(f['pulse_levels'])}) every "
                    f"{f['pulse_minutes']} minutes")
    if f["telegram"] or f["slack"]:
        does.append("chat on " + _join([n for n, on in (("Telegram", f["telegram"]),
                                                         ("Slack", f["slack"])) if on]))
    if f["fastpath_port"]:
        does.append(f"answer peers on the fast path (port {f['fastpath_port']})")
    runners = [n.capitalize() for n in f["agents"] if n in ("claude", "devin")]
    if runners:
        does.append(f"dispatch {_join(runners)} runs")
    talk = [n for n, on in (("Telegram", f["telegram"]), ("Slack", f["slack"])) if on]
    talk += ["Claude Desktop (the agentflow MCP server)", "`agentflow chat`"]
    if f["mailbox_as"]:
        talk.append(f"the mailbox as {f['mailbox_as']}")
    lines = [f"I am {f['name']}, an AgentFlow install on {f['os']}."]
    if does:
        lines.append(f"I {_join(does)}.")
    lines.append("My peers: " + (", ".join(f["peers"]) if f["peers"] else "none configured") + ".")
    lines.append("Talk to me: " + ", ".join(talk[:-1]) + (", or " if len(talk) > 1 else "")
                 + talk[-1] + ".")
    runs = q(f["live_runs"])
    lines.append(f"Right now: {runs} run{'' if runs == 1 else 's'} live, {q(f['waiting'])} "
                 f"row{'' if f['waiting'] == 1 else 's'} waiting on Robert, power {q(f['power'])}.")
    return " ".join(lines)


# ---- the mailbox hello ------------------------------------------------------------------------
#
# An install introduces itself to the collective on the mailbox: `agentflow intro --send` posts
# the intro to "all" as the install's human actor, and with `[mailbox] hello = true` the flow
# level posts it on its own - only when the stable part changed ("Right now: ..." is live
# status, not identity), so a hello is news, never a heartbeat. "all" is also rate-limited
# by the hub (10 an hour per sender).

HELLO_STATE = "mailbox-hello.json"


def stable_text(f: dict) -> str:
    """The intro minus its live "Right now:" sentence - what a hello is about."""
    full = text(f)
    return full.split(" Right now:", 1)[0]


def _fingerprint(s: str) -> str:
    import hashlib
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]


def hello(settings, *, force: bool = False, f: dict | None = None, send=None) -> str:
    """Post the intro to "all" when it changed (or `force`). Returns what happened, one line;
    never raises - a hello that cannot go out waits for the next change or the next try."""
    import json
    from directive_queue_mcp import mailbox_client
    f = f if f is not None else facts(settings)
    stable = stable_text(f)
    path = settings.state_dir / HELLO_STATE
    try:
        sent = json.loads(path.read_text(encoding="utf-8")).get("fingerprint")
    except (OSError, ValueError, AttributeError):
        sent = None
    if not force and sent == _fingerprint(stable):
        return "hello: unchanged since the last one"
    actor = _human(settings)
    try:
        if send is None:
            env = {"AGENTFLOW_CONFIG": str(getattr(settings, "source", ""))}
            s = mailbox_client.settings(env, actor=actor)
            block = mailbox_client.config_block(env)
            if not block:
                return "hello: no [mailbox] block - nothing sent"
            # The transport matrix carries it: every live road, and always the
            # local store - an install with zero transports live still answers.
            from agentflow_loop import mailbox_relay
            via, mid, why = mailbox_relay.send_any(s, block, "all", text(f),
                                                   state_dir=settings.state_dir,
                                                   env=env)
            note = f"hello: stored locally as {actor} " \
                   f"(unreachable: {why or 'no transport live'})" if via == "local" \
                else f"hello: sent #{mid} to all as {actor}"
        else:
            mid = send(actor, "all", text(f))
            note = f"hello: sent #{mid} to all as {actor}"
    except Exception as exc:                                             # noqa: BLE001
        return f"hello: not sent ({exc})"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"fingerprint": _fingerprint(stable)}), encoding="utf-8")
    return note


def main(settings, send: bool = False) -> int:
    print(text(facts(settings)))
    if send:
        print(hello(settings, force=True))
    return 0
