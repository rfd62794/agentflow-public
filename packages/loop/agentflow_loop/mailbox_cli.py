"""The mailbox's client half: the `agentflow mailbox` CLI and the thin wrappers over
directive_queue_mcp.mailbox_client. Split out of mailbox.py when the hub module crossed
the architecture ratchet's 600-line cap - the hub (Store, the HTTP server, the addressing
rules) stays in mailbox.py; everything a caller invokes lives here. The old names
(`mailbox.main`, `mailbox.send`, `mailbox.resolve`, ...) keep working through the lazy
re-export at the bottom of mailbox.py, so existing callers and tests are unchanged.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from agentflow_loop import mailbox_overflow, pacing
from agentflow_loop.mailbox import (MAX_KEEP, WAIT_SECONDS, MailboxError,
                                    Store, check_bind, serve)


def _keep(block: dict) -> int:
    """`[mailbox] keep`: how many messages a serving hub retains (default MAX_KEEP);
    a missing, unreadable or non-positive value keeps the default."""
    try:
        value = int(block.get("keep") or 0)
    except (TypeError, ValueError):
        value = 0
    return value if value > 0 else MAX_KEEP


# ---- client (directive_queue_mcp.mailbox_client, shared with the MCP tools) --------------

def send(hub, token: str, sender: str, to: str, text: str, kind: str = "") -> int:
    from directive_queue_mcp import mailbox_client
    try:
        head = mailbox_overflow.split(text)[0]
        return mailbox_client.send(hub, token, sender, to, head, kind=kind,
                                   overflow_text=text if head != text else "")
    except mailbox_client.MailboxError as exc:
        raise MailboxError(str(exc)) from exc


def read(hub, token: str, name: str, since: int = 0) -> list[dict]:
    from directive_queue_mcp import mailbox_client
    try:
        return mailbox_client.read(hub, token, name, since)
    except mailbox_client.MailboxError as exc:
        raise MailboxError(str(exc)) from exc


def _triage_default(s, env: dict):
    """`s` with the session actor filled in for a bare `mailbox triage`, else `s` unchanged.

    Only triage gets a default: it reads from the saved cursor but never writes it
    (see main's triage branch), so a wrong name costs a view, never a consumed inbox.
    `read` saves the cursor and keeps refusing "no identity". Runs only after env and
    the [mailbox] headless tier (mailbox_identity.fill_agent) resolved nothing, so
    those still win. Never inside a dispatched run: every actor-less run would share
    one "dispatched" inbox. The defaulted name is announced on stderr."""
    from directive_queue_mcp import service
    if env.get(service.DISPATCHED_ENV):
        return s
    actor = service.cli_actor(env)
    if not actor or actor in ("unknown", "dispatched"):
        return s
    import dataclasses
    print(f"reading as {actor} (defaulted; set AGENTFLOW_AGENT to choose)", file=sys.stderr)
    return dataclasses.replace(
        s, agent=actor,
        problems=tuple(p for p in s.problems if not p.startswith("no identity")))


def resolve(args, env: dict | None = None):
    """(client Settings, the [mailbox] block) for this call: flags first, then env, then the
    install's [mailbox] block (AGENTFLOW_CONFIG, else this checkout's agentflow.toml)."""
    from agentflow_loop.config import REPO_ROOT
    from directive_queue_mcp import mailbox_client
    live = env is None
    env = dict(os.environ if env is None else env)
    default_cfg = REPO_ROOT / "agentflow.toml"
    if not env.get("AGENTFLOW_CONFIG") and default_cfg.is_file():
        env["AGENTFLOW_CONFIG"] = str(default_cfg)
        if live:                                   # the signer finds this install's key there
            os.environ.setdefault("AGENTFLOW_CONFIG", str(default_cfg))
    for flag, var in (("hub", "AGENTFLOW_MAILBOX_HUB"), ("token_file", "AGENTFLOW_MAILBOX_TOKEN_FILE"),
                      ("as_", "AGENTFLOW_AGENT")):
        value = getattr(args, flag, None)
        if value:
            env[var] = value
    block = mailbox_client.config_block(env)
    s = mailbox_client.settings(env, block=block, actor=env.get("DQ_ACTOR"))
    if args.mailbox_cmd == "triage" and (not s.agent or s.agent == "unknown"):
        s = _triage_default(s, env)
    if getattr(args, "hub", None):
        # The operator named this hub: clear any stale dead mark so the call that
        # follows is real - a still-dead hub re-marks itself, a live one clears for all.
        from directive_queue_mcp import mailbox_hub_state
        for hub in s.hubs:
            mailbox_hub_state.mark_alive(hub)
    return s, block


def _timed(write) -> None:
    """A mailbox round trip for the smart timers (agentflow_loop.pacing), when this checkout
    has an agentflow.toml to find the state dir in. Never fails a send or a read."""
    try:
        from agentflow_loop import config
        write(config.load().state_dir, datetime.now(timezone.utc))
    except Exception:                                                    # noqa: BLE001
        pass


def _session_state_dir():
    """The install's state dir for the session lease, or None (no config, no lease)."""
    try:
        from agentflow_loop import config
        return config.load().state_dir
    except Exception:                                                    # noqa: BLE001
        return None


def _stamped(args, agent: str, block: dict, text: str) -> str:
    """`text` with the automatic session stamp (agentflow_loop.session_stamp)."""
    from agentflow_loop import session_stamp
    return session_stamp.stamped(
        agent, block, text, refuse=getattr(args, "refuse_2nd_session", False),
        state_dir_fn=_session_state_dir, error=MailboxError)


def _answered(state_dir, msgs: list[dict], now) -> None:
    """A question to X is answered by the next message from X: close its open start."""
    senders = {m.get("from") for m in msgs}
    for rec in pacing.open_starts(pacing.history(state_dir)):
        if rec["kind"] == "mailbox" and rec.get("key") in senders:
            pacing.record(state_dir, "mailbox", rec["key"], pacing._iso(rec["started"]), now)


def _typed(args, text, sender: str) -> tuple[str, str]:
    """(text, kind) after the optional --type/-f block (docs/MAIL_FORMATS.md), with
    any format notes printed to stderr. Notes never stop a send."""
    from agentflow_loop import mail_block
    kind = getattr(args, "kind", "") or ""
    mail_type = getattr(args, "mail_type", "") or ""
    fields = getattr(args, "fields", None) or []
    if fields and not mail_type:
        raise MailboxError("-f/--field needs --type")
    if mail_type:
        pairs = {}
        for item in fields:
            key, sep, value = str(item).partition("=")
            if not sep or not key.strip():
                raise MailboxError(f"--field {item!r}: expected KEY=VALUE")
            if key.strip() in pairs:
                raise MailboxError(f"--field {key.strip()!r} given twice")
            pairs[key.strip()] = value
        try:
            text = mail_block.compose(mail_type, pairs, text or "")
        except ValueError as exc:
            raise MailboxError(f"--type {mail_type}: {exc}") from None
        want = mail_block.REGISTRY[mail_type].kind
        if kind and kind != want:
            raise MailboxError(f"--type {mail_type} is kind {want}, not {kind}")
        kind = want
    elif not kind:
        kind = mail_block.type_kind(text)          # a hand-written block keeps its kind
    notes = mail_block.lint(text, sender)
    if mail_block.kind_note(text, kind):
        notes.append(mail_block.kind_note(text, kind))
    for note in notes:
        print(f"format: {note} (docs/MAIL_FORMATS.md)", file=sys.stderr)
    return text, kind


def _relay(args, s, block: dict) -> int:
    """`mailbox replicate` (kept alias `bridge`) and `mailbox relay`: the hub<->branch
    sync, and the agent's side of the git road."""
    from agentflow_loop import mailbox_relay as mr
    from directive_queue_mcp import mailbox_client
    branch = mr.Branch(Path(args.repo), args.branch)
    if args.mailbox_cmd == "relay":
        agent = args.as_ or os.environ.get("AGENTFLOW_AGENT") or mr.DEFAULT_AGENT
        if args.relay_cmd == "send":
            if not args.to or not (args.text or getattr(args, "mail_type", "")):
                raise MailboxError("relay send needs --to and the text (or --type)")
            final = mr.check_declared(args.to, mailbox_client.HARNESS_ROOT,
                                      mr.relay_agents(block))
            text, kind = _typed(args, args.text, agent)
            seq = mr.relay_send(branch, agent, final,
                                _stamped(args, agent, block, text),
                                kind=kind,
                                topic=getattr(args, "topic", "") or "",
                                extra=mr.relay_agents(block))
            if final != args.to:
                print(f"redirected {args.to} -> {final}")
            print(f"sent #{seq} to {final} on {args.branch} "
                  "(outbox + inboxes, one commit)")
            return 0
        shared = mailbox_client.Settings(agent=agent)            # the one read cursor
        mr.adopt_relay_cursor(shared)
        msgs = mr.relay_read(branch, agent, mailbox_client.cursor_path(shared.cursor_name),
                             args.since, strict=block.get("strict") is not False)
        for m in msgs:
            print(mailbox_client.render(m))
        if not msgs:
            print("no new messages")
        return 0
    # replicate / bridge: this install's store <-> the relay branch, both ways.
    # The store is the configured hubs over HTTP when set, else the local file -
    # every install replicates, hub or not (mailbox_replicate_task).
    from agentflow_loop import mailbox_replicate_task
    return mailbox_replicate_task.run(
        block, env=dict(os.environ), once=bool(getattr(args, "once", False))
        or not args.every, every=args.every or 60, branch=branch,
        store_path=args.store, repo=mailbox_client.HARNESS_ROOT)


# ---- janitor: archive-then-prune of the hub store (mailbox_janitor) ------------------

def _janitor(args, block: dict) -> int:
    """`mailbox janitor`: archive then prune the hub store (mailbox_janitor).
    Always a plan first; `--apply` mutates only when [mailbox.janitor] dry_run
    is also off - the two-key shape [beat] mail_fold uses."""
    from agentflow_loop import mailbox_janitor
    store = args.store or block.get("store")
    if not store:
        raise MailboxError("janitor needs a store: --store or [mailbox] store")
    if args.archive_dir:
        archive_dir = Path(os.path.expandvars(os.path.expanduser(str(args.archive_dir))))
    else:
        try:
            from agentflow_loop import config
            state_dir = config.load().state_dir
        except Exception:                                                    # noqa: BLE001
            state_dir = Path.home() / ".agentflow"
        archive_dir = state_dir / "mailbox-archive"
    from agentflow_loop.mailbox_lock import LockTimeout
    try:
        report = mailbox_janitor.run(
            Path(os.path.expandvars(os.path.expanduser(str(store)))), archive_dir,
            block.get("janitor"), None, apply=bool(args.apply))
    except LockTimeout as exc:
        raise MailboxError(f"janitor: store busy, left untouched ({exc}); retry") from exc
    print(json.dumps(report, indent=2, default=str))
    if args.apply and not report["applied"]:
        print("janitor: nothing changed - [mailbox.janitor] dry_run is on; "
              "set dry_run = false to permit --apply")
    return 0


# ---- read-overflow: the verified full text behind a stored message's overflow ref ------

def _overflow_dir(block: dict) -> Path:
    """The hub-side overflow directory: next to the configured store file when
    [mailbox] store is set, else <state_dir>/mailbox-overflow - the same state_dir
    resolution the serve and bridge paths already fall back to."""
    store = str(block.get("store") or "").strip()
    if store:
        return Path(os.path.expandvars(os.path.expanduser(store))).parent \
            / mailbox_overflow.DIRNAME
    try:
        from agentflow_loop import config
        return Path(config.load().state_dir) / mailbox_overflow.DIRNAME
    except Exception:                                                    # noqa: BLE001
        return Path.home() / ".agentflow" / mailbox_overflow.DIRNAME


def _ref_or_refuse(m: dict) -> dict:
    """The message's overflow ref when it carries one; a found message WITHOUT a ref
    fails here rather than being mistaken for 'no such message'."""
    ref = m.get("overflow")
    if isinstance(ref, dict) and ref.get("sha256") and ref.get("length") is not None:
        return ref
    raise MailboxError(f"message {m.get('mid')} carries no overflow ref")


def _overflow_ref(mid: str, s, block) -> dict:
    """Find the stored message with `mid` on either road - the configured hubs' merged
    inbox view, else this agent's relay inbox+outbox - and return its ref."""
    from directive_queue_mcp import mailbox_client
    if s.hubs and s.token_file:
        try:
            got, _ = mailbox_client.read_all(
                s.hubs, mailbox_client.token(s.token_file), s.agent, 0, key="",
                agent=s.agent_id, install=s.install)
        except mailbox_client.MailboxError:
            got = []
        for m in got:
            if str(m.get("mid") or "") == mid:
                return _ref_or_refuse(m)
    from agentflow_loop import mailbox_relay as mr
    branch = mr.open_relay(block)
    if branch is not None:
        tip = branch.fetch()
        for path in (mr.inbox_path(s.agent), mr.outbox_path(s.agent)):
            for m in branch.lines(path, tip):
                if str(m.get("mid") or "") == mid:
                    return _ref_or_refuse(m)
    raise MailboxError(f"no message {mid} is visible on hub or relay")


def _read_overflow(args, s, block) -> int:
    """`mailbox read-overflow <mid>`: print the message's verified full text - the
    hub-side file when it is here, else the copy the relay committed with the line."""
    from agentflow_loop import mailbox_relay as mr
    mid = str(args.mid or "")
    ref = _overflow_ref(mid, s, block)
    try:
        text = mailbox_overflow.load(_overflow_dir(block), mid, ref)
    except mailbox_overflow.OverflowError_ as exc:
        raise MailboxError(str(exc)) from exc       # fail loudly: which check failed
    except FileNotFoundError:
        branch = mr.open_relay(block)
        if branch is None:
            raise MailboxError(f"no overflow file for {mid} and [mailbox] relay is off")
        body = branch.read(mailbox_overflow.relay_path(mid), branch.fetch())
        if not body:
            raise MailboxError(f"no overflow text for {mid} on the relay")
        try:
            text = mailbox_overflow.check(body, ref, mid)
        except mailbox_overflow.OverflowError_ as exc:
            raise MailboxError(str(exc)) from exc
    print(text)
    return 0


def main(args) -> int:
    from directive_queue_mcp import mailbox_client
    s, block = resolve(args)
    try:
        if args.mailbox_cmd == "janitor":
            return _janitor(args, block)
        if args.mailbox_cmd in ("bridge", "relay", "replicate"):
            return _relay(args, s, block)
        if args.mailbox_cmd == "serve":
            if not s.token_file:
                raise MailboxError("--token-file (or [mailbox] token_file) is required")
            token = mailbox_client.token(s.token_file)
            store = args.store or block.get("store")
            if not store:
                raise MailboxError("--store (or [mailbox] store) is required")
            bind = args.bind or block.get("serve_bind") or "127.0.0.1"
            check_bind(bind)          # the queue MCP listener obeys the same bind rule
            if os.getenv("DQ_ACTOR"):
                # One process, many callers: each is identified by its bearer token
                # (service.current_actor), and a process-level actor can never
                # describe a remote caller. Refuse rather than serve with a name
                # every enrolled token could borrow.
                raise MailboxError(
                    f"refusing to serve: DQ_ACTOR={os.environ['DQ_ACTOR']!r} is set in this "
                    "process's environment. The hub identifies each MCP caller by its enrolled "
                    "bearer token; a process actor would speak for all of them. Unset DQ_ACTOR "
                    "and start again.")
            store = os.path.expandvars(os.path.expanduser(str(store)))
            store_obj = Store(Path(store), install=s.install, keep=_keep(block))
            from agentflow_loop import mailbox_manager
            server = serve(store_obj, token, bind, args.port,
                           wait=getattr(args, "wait", WAIT_SECONDS),
                           retention=mailbox_manager.retention_of(block))
            from agentflow_loop import mailbox_relay as mr
            relay_branch = mr.open_relay(block)
            if relay_branch is not None:
                # Every install that serves a hub replicates it: the same Store object, the
                # relay branch, once a minute, for as long as the server runs.
                try:
                    from agentflow_loop import config
                    state_dir = config.load().state_dir
                except Exception:                                        # noqa: BLE001
                    state_dir = Path.home() / ".agentflow"
                threading.Thread(
                    target=mr.replicate_loop,
                    args=(store_obj, relay_branch, state_dir),
                    kwargs={"every": 60, "extra": mr.relay_agents(block),
                            "repo": mailbox_client.HARNESS_ROOT},
                    daemon=True).start()
                print("mailbox replicator running (relay <-> hub, every 60s)")
            print(f"mailbox serving on http://{bind}:{args.port} (store {store})")
            from agentflow_loop import mailbox_mcp
            mailbox_mcp.start(args, block, bind)
            server.serve_forever()
            return 0
        if args.mailbox_cmd == "read-overflow":
            return _read_overflow(args, s, block)
        from agentflow_loop import mailbox_relay as mr
        if args.mailbox_cmd == "send":
            text_file = getattr(args, "text_file", None)
            text_arg = getattr(args, "text", None)
            if text_file and text_arg:
                raise MailboxError("use either --text-file or text, not both")
            if text_file:
                text = Path(text_file).read_text(encoding="utf-8").rstrip("\n")
            elif text_arg:
                text = text_arg
            elif getattr(args, "mail_type", ""):
                text = ""
            else:
                raise MailboxError("text or --text-file is required")
            text, kind = _typed(args, text, s.agent)
            if not text.strip():
                raise MailboxError("text is empty")
            asked = (text.rstrip().endswith("?")         # before the stamp trails it
                     or kind == "request")               # a typed question ends in ```
            text = _stamped(args, s.agent, block, text)
            if len(text) > mailbox_overflow.MAX_BODY:
                raise MailboxError(f"text is over {mailbox_overflow.MAX_BODY} characters")
            final = mr.aliased(args.to, mailbox_client.HARNESS_ROOT,
                               mr.relay_agents(block))
            via, mid, why = mr.send_any(s, block, args.to, text,
                                        kind=kind,
                                        topic=getattr(args, "topic", "") or "")
            if final:
                print(f"redirected {args.to} -> {final}")
            if via == "hub":
                print(f"sent #{mid} to {final or args.to}")
            elif via == "local":
                print(f"stored {mid} to {final or args.to} in the local mailbox store "
                      f"({why or 'no transport live'}; a replicator carries it next pass)")
            else:
                print(f"queued #{mid} to {final or args.to} via {via} "
                      f"(the local store holds it too; {why})")
            if asked:
                _timed(lambda sd, now: pacing.start(sd, "mailbox", args.to, now))
            return 0
        if args.mailbox_cmd == "members":
            if s.problems:
                raise MailboxError("; ".join(s.problems))
            roster = mailbox_client.members(s.hubs, mailbox_client.token(s.token_file))
            for actor, agents in roster.items():
                print(f"{actor}: " + ", ".join(
                    f"{a['id'][-6:]}" + (f" ({a['work_id']})" if a.get("work_id") else "")
                    for a in agents))
            if not roster:
                print("no live agents registered")
            return 0
        if args.mailbox_cmd == "ack":
            if not s.agent or s.agent == "unknown":
                raise MailboxError("ack needs an agent name (AGENTFLOW_AGENT or --as)")
            upto = str(getattr(args, "upto", "") or "").strip()
            if upto:
                # a mid or a bare seq id: fold the named point into the cursor and
                # never move it backwards - ack --upto can only mark read
                seq, key = mailbox_client.load_cursor(s.cursor_name)
                if upto.lstrip("-").isdigit():
                    seq = max(seq, int(upto))
                else:
                    key = max(key, upto)
                mailbox_client.save_cursor(s.cursor_name, (seq, key))
                print(f"ack: cursor is now seq {seq}, key {key or '(none)'}")
                return 0
            if not getattr(args, "all_", False):
                raise MailboxError("ack needs --upto <mid|seq> or --all")
            if s.problems:
                raise MailboxError("; ".join(s.problems))
            _via, msgs, why = mr.read_any(s, block, None)
            print(f"ack: marked {len(msgs)} message(s) read"
                  + (f" ({why})" if why else ""))
            return 0
        if args.mailbox_cmd == "triage":
            # A view like digest, never a consume: the read starts from the saved
            # cursor, so the file is never written past what it already holds.
            from directive_queue_mcp import mailbox_window
            extra: dict = {}
            via, _msgs, why = mr.read_any(
                s, block,
                mailbox_client.read_cursor(mailbox_client.cursor_path(s.cursor_name)),
                select=mailbox_window.selector(mode="triage", extra=extra))
            t = extra.get("triage") or {}
            if getattr(args, "json", False):
                print(json.dumps({**t, "as": s.agent, "via": via,
                                  "oldest_unread_at": extra.get("oldest_unread_at"),
                                  **({"why": why} if why else {})},
                                 indent=2, default=str))
                return 0
            needs = t.get("needs_action", [])
            for m in needs:
                print(f"{m.get('kind') or '?'} {m.get('at') or '?'} "
                      f"{m.get('from') or '?'}: {m.get('text') or ''}")
            if not needs:
                print("nothing needs action")
            print(f"triage: {len(needs)} need action, {t.get('fyi_count', 0)} fyi, "
                  f"{t.get('stale_count', 0)} stale, "
                  f"{len(t.get('by_topic_latest', []))} topic latest"
                  + (f" ({why})" if why else ""))
            return 0
        via, msgs, why = mr.read_any(s, block, args.since)
        if via == "relay" and not msgs:
            print(f"(read the relay: {why})")
        if msgs:
            _timed(lambda sd, now: _answered(sd, msgs, now))
        for m in msgs:
            print(mailbox_client.render(m))
        if not msgs:
            print("no new messages")
        return 0
    except (MailboxError, mailbox_client.MailboxError) as exc:
        print(f"mailbox: {exc}")
        return 1
