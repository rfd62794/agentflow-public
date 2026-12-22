"""The hidden Devin overseer: one resident `devin acp` session per install.

The pulse's `overseer` level used to spawn a fresh `devin -p` beat on a signal
(overseer.py). It now keeps this driver alive instead: a detached pythonw
process that holds a single ACP session open, sends the overseer-loop beat on
the same signal and cadence, wakes immediately on mail to
`devin-<install>-overseer`, and writes every agent message and tool call to
overseer_events.jsonl so `agentflow watch` can show the stream. Nothing opens a
window; Robert's interactive Devin panes keep working because they are separate
sessions.
"""

from __future__ import annotations

import json
import os
import random
import re
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import overseer
from agentflow_loop.config import REPO_ROOT
from agentflow_loop.run_alive import run_alive

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
_DETACH = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
# The ACP child is pure stdio JSON-RPC and needs no console. CREATE_NEW_CONSOLE
# + SW_HIDE startupinfo (the runner.launch treatment for console grandchildren)
# detaches the child's console and `devin acp` then never answers session/new -
# bisected 2026-11-23: flags off = ~1s, flags on = hang (docs/notes/
# 2026-11-23-overseer-persistence-audit.md). CREATE_NO_WINDOW keeps the no-popup
# guarantee without touching stdio.
_ACP_FLAGS = _NO_WINDOW

WORKER = "devin-overseer"
#: The resident driver's pinned model: SWE-2 Max, the free Devin lane
#: (Dispatch_Default_Model_Directive). `devin acp` accepts --model/DEVIN_MODEL;
#: _acp_model_argv drops the flag when the install's catalog snapshot does not
#: know the slug, so an unknown model falls back to the CLI default.
ACP_MODEL = "swe-2-max"
#: The skill name a session/prompt carrying the overseer-loop beat would show.
#: Only the resident driver may send one - every other entity or integration
#: signals the driver (multi-instance spec §11) instead of running a second,
#: unbudgeted beat.
SKILL_SENTINEL = "overseer-loop"
EVENTS_FILE = "overseer_events.jsonl"
STATE_FILE = "overseer-driver.json"
LOCK_FILE = "overseer-driver.lock"
LOG_FILE = "overseer-driver.log"
SKILL_FILE = ".devin/skills/overseer-loop/SKILL.md"
QUEUE_ACTOR = "devin-overseer"  # the queue/MCP identity (matches overseer.py)

POLL_S = 30
CONTROL_TIMEOUT_S = 30
LOAD_TIMEOUT_S = 180              # session/load can legitimately replay a very large session DB
PROMPT_TIMEOUT_S = 30 * 60        # one beat turn can legitimately run this long
RETRY_GAP_S = 120                 # after a failed prompt/session attempt
SPAWN_BACKOFF_S = 300             # after the child cannot start at all
#: The flake/persistent split (Overseer_Survives_Session_Death WP3): the first
#: session-open failure still alerts - with the child's stderr tail now, not
#: bare - mid-streak failures stay on overseer-driver.log only, and failure
#: OPEN_FAIL_ESCALATE emits ONE escalated alert and stretches retries to
#: PERSISTENT_BACKOFF_S. The 2026-11-23 backend flake window produced 1688
#: identical alerts and zero diagnostic signal.
OPEN_FAIL_ESCALATE = 12
LOAD_FAIL_ABANDON = 3               # consecutive session/load failures before the saved id is dropped
PERSISTENT_BACKOFF_S = 1800         # once the outage reads persistent, not flaky
STDERR_ALERT_LINES = 5              # of the child's stderr tail an alert carries
STDERR_SETTLE_S = 2.0               # wait for the stderr reader to reach EOF after a failed open
CHILD_LIMIT = 12
CHILD_TAIL_CHARS = 400
MAIL_PROBE_LOG_EVERY_S = 600

_MAIL_PROBE_LOG_AT: dict[tuple[str, str], float] = {}

# A quota stop is informational, not an exception: one red stream line, then the
# driver sleeps until the local ACU window (next midnight) rather than retrying
# prompts that cannot succeed.
QUOTA_MARKERS = ("quota_exhausted", "resource_exhausted", "quota exceeded",
                 "quota_exceeded", "out of acu", "acu limit")

# session/update kinds that carry no information for the stream.
_HOUSEKEEPING = {"usage_update", "available_commands_update", "current_mode_update",
                 "session_info_update", "config_option_update"}


class OverseerSkillError(ValueError):
    """A non-driver caller tried to send the overseer-loop skill through
    session/prompt - the resident driver alone owns the beat budget."""


def guard_skill_prompt(text: str, *, caller: str) -> None:
    """The one gate on session/prompt carrying the overseer-loop skill: only the
    resident driver (WORKER) may send it. Any entity/IDE path that assembles a
    prompt is expected to call this first; a refusal names the legal route -
    `agentflow overseer signal` - instead of a second ACU-burning beat."""
    if caller != WORKER and SKILL_SENTINEL in str(text or ""):
        raise OverseerSkillError(
            f"only the resident overseer driver ({WORKER}) may send the "
            f"overseer-loop skill as a session/prompt; {caller!r} must signal "
            "the driver instead (`agentflow overseer signal`)")


def events_path(settings) -> Path:
    return settings.state_dir / EVENTS_FILE


def state_path(settings) -> Path:
    return settings.state_dir / STATE_FILE


def lock_path(settings) -> Path:
    return settings.state_dir / LOCK_FILE


def driver_pid(settings) -> int | None:
    """The resident driver's pid, from its lock file; None when absent/unreadable.
    The lock carries state.acquire_lock's JSON ({pid, started}); a bare pid is
    accepted too (tests and hand-written locks)."""
    from agentflow_loop import state as state_mod
    try:
        pid, _started = state_mod._read_lock(lock_path(settings))
    except OSError:
        return None
    return pid


def mail_name(settings) -> str:
    """The overseer's mailbox: `devin-<install>-overseer` (e.g. devin-tower-overseer)."""
    from directive_queue_mcp import config as dq_config
    return dq_config.human_actor("devin") + "-overseer"


def emit(settings, kind: str, text: str, *, level: str = "info", **extra) -> dict:
    """One jsonl line on the worker's event stream - what `agentflow watch` shows.

    Writes through the ledger registry (ledgers.append): every record carries
    `v` and the file's 7d/40 MiB retention is the janitor's ledgers kind, not a
    private rotate. A registry write failure falls back to the raw append so an
    event is never lost over a bookkeeping error."""
    rec = {"ts": datetime.now().astimezone().isoformat(timespec="seconds"),
           "worker": WORKER, "level": level, "kind": kind, "text": str(text)[:2000]}
    rec.update(extra)
    try:
        safe = json.loads(json.dumps(rec, default=str))
        from agentflow_loop import ledgers
        if ledgers.append(settings.state_dir, "overseer_events", safe) is not None:
            return rec
    except Exception:                                                    # noqa: BLE001
        pass
    try:
        path = events_path(settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(rec, default=str) + "\n")
    except OSError:
        pass
    return rec


def _entity_functional_role(settings, entity) -> str:
    """The signaling entity's functional_role, read from its session.json so the
    beat event can attribute who asked (multi-instance spec §10). "" when no
    session is on disk or it is unreadable - an advisory field never blocks a
    beat."""
    from agentflow_loop import overseer_entities
    try:
        session = json.loads(overseer_entities.entity_session_path(
            settings.state_dir, str(entity)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return str(session.get("functional_role") or "")


def _parse_dt(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


def _reply_shape(reply) -> str:
    """Key names only of a JSON-RPC reply, never values (no session content in logs)."""
    if not isinstance(reply, dict):
        return "no reply"
    result = reply.get("result")
    return (f"keys={sorted(reply)} result_keys="
            f"{sorted(result) if isinstance(result, dict) else type(result).__name__} "
            f"error={'yes' if reply.get('error') else 'no'}")


_UNKNOWN_SESSION = re.compile(
    r"unknown[\s_-]*session"
    r"|no[\s_-]+such[\s_-]+session"
    r"|invalid[\s_-]*session"
    r"|session[\s_-]*not[\s_-]*found"
    # `session <id>? not found|expired|does not exist` (id/quotes optional, json-escaped ok)
    r"|session(?:\s+[\w\"'\\.:/-]+){0,2}\s+(?:not\s+found|expired|does\s+not\s+exist|doesn.t\s+exist)",
    re.IGNORECASE)


def _unknown_session(err) -> bool:
    text = json.dumps(err, default=str) if err else ""
    return bool(_UNKNOWN_SESSION.search(text))


def _atomic_write_json(path: Path, data: dict) -> None:
    """JSON through a temp file and os.replace, so a reader never sees a torn
    file (same pattern as quality._atomic_write)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, indent=1))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _quota_marked(obj) -> bool:
    text = json.dumps(obj, default=str).lower()
    return any(marker in text for marker in QUOTA_MARKERS)


def _next_midnight(now: datetime) -> datetime:
    return now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)


def _skill_text() -> str:
    """The overseer-loop beat content (.devin/skills/overseer-loop), sans front-matter."""
    try:
        text = (REPO_ROOT / SKILL_FILE).read_text(encoding="utf-8")
    except OSError:
        return ""
    return re.sub(r"\A---\s*\r?\n.*?\r?\n---\s*\r?\n", "", text, flags=re.S)


def _chunk_text(update: dict) -> str:
    content = update.get("content")
    if isinstance(content, dict) and content.get("type") == "text":
        return str(content.get("text") or "")
    return str(update.get("text") or "")


def _update_text(kind: str, update: dict) -> str:
    if kind == "tool_call":
        return str(update.get("title") or update.get("toolCallId") or "tool call")
    if kind == "tool_call_update":
        status = update.get("status") or ""
        label = update.get("title") or update.get("toolCallId") or "tool"
        return f"{label}: {status}" if status else str(label)
    if kind == "plan":
        entries = update.get("entries") or []
        return f"plan: {len(entries)} item(s)"
    if kind == "agent_stopped":
        return str(update.get("reason") or update.get("stopReason") or "stopped")
    raw = json.dumps(update, default=str)
    return raw[:300] if len(raw) > 2 else ""


class AcpPipe:
    """JSON-RPC to one `devin acp` child: a reader thread resolves responses by id
    and hands everything else (notifications, agent-to-client requests) to the
    driver's on_message callback. acp_probe._AgentPipe, grown up for a resident
    session: notifications become events instead of transcript rows."""

    def __init__(self, proc: subprocess.Popen, on_message):
        self.proc = proc
        self.on_message = on_message
        self.cond = threading.Condition()
        self.responses: dict[int, dict] = {}
        self.next_id = 0
        self.done = threading.Event()
        self.stderr_tail: list[str] = []
        self._send_lock = threading.Lock()
        self._stderr_thread: threading.Thread | None = None

    def start(self) -> None:
        threading.Thread(target=self._reader, name="acp-reader", daemon=True).start()
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr, name="acp-stderr", daemon=True)
        self._stderr_thread.start()

    def send(self, obj: dict) -> None:
        data = json.dumps(obj) + "\n"
        with self._send_lock:
            self.proc.stdin.write(data)
            self.proc.stdin.flush()

    def request(self, method: str, params: dict, timeout_s: float) -> dict | None:
        """One request/response round-trip; None on timeout or a dead child."""
        self.next_id += 1
        rid = self.next_id
        try:
            self.send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        except (OSError, ValueError, BrokenPipeError):
            self.done.set()
            return None
        deadline = time.monotonic() + timeout_s
        with self.cond:
            while rid not in self.responses:
                if self.done.is_set():
                    return None
                wait = deadline - time.monotonic()
                if wait <= 0:
                    self.responses.pop(rid, None)
                    return None
                self.cond.wait(min(wait, 0.5))
            return self.responses.pop(rid)

    def _reader(self) -> None:
        try:
            for line in self.proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if "id" in msg and ("result" in msg or "error" in msg):
                    with self.cond:
                        self.responses[msg["id"]] = msg
                        self.cond.notify_all()
                elif "id" in msg and msg.get("method"):
                    self._answer_agent_request(msg)
                else:
                    self.on_message(msg)
        except (OSError, ValueError):
            pass
        finally:
            self.done.set()

    def _answer_agent_request(self, msg: dict) -> None:
        """agent -> client requests. Permission prompts are cancelled: a headless
        driver cannot answer them, and cancelling grants nothing."""
        method = str(msg.get("method") or "")
        try:
            if "request_permission" in method or method.endswith("requestPermission"):
                self.send({"jsonrpc": "2.0", "id": msg["id"],
                           "result": {"outcome": {"outcome": "cancelled"}}})
            else:
                self.send({"jsonrpc": "2.0", "id": msg["id"], "error": {
                    "code": -32601, "message": f"{method}: not supported by the overseer driver"}})
        except (OSError, ValueError, BrokenPipeError):
            self.done.set()
        self.on_message(msg)

    def _drain_stderr(self) -> None:
        """Keep the child's stderr pipe empty; retain the tail for diagnostics."""
        try:
            for line in self.proc.stderr:
                self.stderr_tail.append(line.rstrip())
                del self.stderr_tail[:-40]
        except (OSError, ValueError):
            pass

    def settled_stderr_tail(self, timeout_s: float) -> list[str]:
        """The stderr tail once the reader has caught up with a closed child.

        A child that writes its diagnostic to stderr and then answers on stdout
        can have its answer handled before the acp-stderr thread is scheduled,
        so reading stderr_tail right away can miss lines that are already in
        the pipe. Call close() first: the child's exit closes the pipe, the
        reader reaches EOF and ends, and the join returns with every line read.
        Bounded by timeout_s - a grandchild still holding stderr open must not
        hang the driver; the tail read so far is returned then."""
        thread = self._stderr_thread
        if thread is not None:
            thread.join(timeout_s)
        return list(self.stderr_tail)

    def alive(self) -> bool:
        return not self.done.is_set() and self.proc.poll() is None

    def close(self) -> None:
        try:
            self.proc.terminate()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                self.proc.kill()
            except OSError:
                pass
        self.done.set()


def _int_id(value) -> int | None:
    try:
        rid = int(value or 0)
    except (TypeError, ValueError):
        return None
    return rid if rid > 0 else None


def _mail_probe_failed(settings, err) -> None:
    """One rate-limited error event per distinct probe failure."""
    text = str(err)
    key = (str(events_path(settings)), text)
    now = time.monotonic()
    last = _MAIL_PROBE_LOG_AT.get(key)
    if last is not None and now - last < MAIL_PROBE_LOG_EVERY_S:
        return
    _MAIL_PROBE_LOG_AT[key] = now
    emit(settings, "error", f"mail probe failed: {text}", level="error")


def _driver_dedup_key(msg: dict):
    rid = _int_id(msg.get("id"))
    if rid is not None:
        return ("id", rid)
    mid = str(msg.get("mid") or "")
    return ("mid", mid) if mid else None


def _hub_mail_message(settings, msg) -> dict | None:
    if not isinstance(msg, dict):
        _mail_probe_failed(settings, f"hub message is not an object: {type(msg).__name__}")
        return None
    from directive_queue_mcp import mailbox_schema
    version = msg.get("schema_version", 1)
    if version not in mailbox_schema.MAIL_ACCEPTED_VERSIONS:
        _mail_probe_failed(settings, f"hub message schema_version {version!r} is not accepted")
        return None
    raw = msg.get("id")
    rid = _int_id(raw)
    if raw not in (None, "", 0) and rid is None:
        _mail_probe_failed(settings, f"malformed hub message id {raw!r}")
        if not str(msg.get("mid") or ""):
            return None
        clean = dict(msg)
        clean.pop("id", None)
        return clean
    if rid is None and not str(msg.get("mid") or ""):
        _mail_probe_failed(settings, "hub message has neither an int id nor a mid")
        return None
    if rid is not None:
        try:
            mailbox_schema.InboxMessage.model_validate(msg)
        except ValueError as exc:
            detail = str(exc).splitlines()[0]
            errors = getattr(exc, "errors", None)
            if callable(errors):
                first = errors()[0]
                field = ".".join(str(p) for p in first["loc"]) or "<root>"
                detail = f"{field}: {first['msg']}"
            _mail_probe_failed(settings, f"malformed hub message {detail}")
            return None
    return msg


def _hub_inbox_path(name: str, cursor: tuple[int, str]) -> str:
    import urllib.parse
    seq, key = cursor
    query = urllib.parse.urlencode({"to": name, "since": seq, "key": key})
    return f"/inbox?{query}"


def _raw_hub_inbox(settings, mailbox_client, mb, tok: str, name: str,
                   cursor: tuple[int, str]) -> list | None:
    try:
        answer, _hub = mailbox_client.request(
            mb.hubs, tok, "GET", _hub_inbox_path(name, cursor))
    except (mailbox_client.MailboxError, TypeError, ValueError) as exc:
        _mail_probe_failed(settings, exc)
        return None
    if not isinstance(answer, dict) or not isinstance(answer.get("messages"), list):
        return None
    return answer["messages"]


def _read_hub_records(settings, mailbox_client, mb, tok: str, name: str,
                      cursor: tuple[int, str]) -> list:
    query = (cursor[0] if cursor[1] else 0, cursor[1])
    try:
        return mailbox_client.read(mb.hubs, tok, name,
                                   {"seq": query[0], "key": query[1]})
    except (mailbox_client.MailboxError, TypeError, ValueError) as exc:
        rows = None
        if "hub answer invalid" in str(exc):
            rows = _raw_hub_inbox(settings, mailbox_client, mb, tok, name, query)
        if rows is None:
            _mail_probe_failed(settings, exc)
            return []
        if not rows:
            _mail_probe_failed(settings, exc)
        return rows


def _buffer_mail_message(rec: dict) -> dict | None:
    rid = _int_id(rec.get("id"))
    mid = str(rec.get("mid") or rec.get("key") or "")
    raw = rec.get("id")
    if not mid and isinstance(raw, str) and raw and _int_id(raw) is None:
        mid = raw
    if rid is None and not mid:
        return None
    out = {"from": rec.get("from_name") or rec.get("from") or "?",
           "at": rec.get("at") or "", "text": rec.get("text") or ""}
    if rid is not None:
        out["id"] = rid
    if mid:
        out["mid"] = mid
    return out


def _mail_read(settings, since) -> list[dict]:
    """New mail for the overseer, hub only (the git relay's fetch is too heavy for
    a 30s poll), merged with anything the pulse's mail beat already fetched into
    mail-new.jsonl. Sorted in mailbox order; [] when the mailbox isn't configured."""
    from directive_queue_mcp import mailbox_client
    from agentflow_loop import mail_beat

    name = mail_name(settings)
    env = {"AGENTFLOW_CONFIG": str(settings.source)}
    cursor = mailbox_client.cursor_pair(since)
    candidates: list[dict] = []
    mb = mailbox_client.settings(env, block=mailbox_client.config_block(env), actor=name)
    if not mb.problems:
        try:
            tok = mailbox_client.token(mb.token_file)
            for raw in _read_hub_records(settings, mailbox_client, mb, tok, name, cursor):
                msg = _hub_mail_message(settings, raw)
                if msg is not None:
                    candidates.append(msg)
        except (mailbox_client.MailboxError, TypeError, ValueError) as exc:
            _mail_probe_failed(settings, exc)
    for rec in mail_beat.load_new(settings.state_dir):
        if rec.get("to_name") != name:
            continue
        msg = _buffer_mail_message(rec)
        if msg is not None:
            candidates.append(msg)
    cursor = mailbox_client.migrate_cursor(cursor, candidates)
    found: dict[tuple, dict] = {}
    for msg in candidates:
        if not mailbox_client.is_new(msg, cursor):
            continue
        key = _driver_dedup_key(msg)
        if key is not None:
            found.setdefault(key, msg)
    return sorted(found.values(), key=mailbox_client.sort_key)


def _devin_ok(settings) -> bool:
    """The devin budget gate - the same check overseer.beat ran before spawning."""
    from agentflow_loop import tick
    try:
        return tick.budget_gates(settings, datetime.now().astimezone(),
                                 lambda *a, **k: "noted")[1]
    except Exception:
        return True


def _log_line(settings, msg: str) -> None:
    """One line on the driver log; pythonw has no stderr, so never print."""
    try:
        with open(settings.state_dir / LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(f"{datetime.now().astimezone().isoformat(timespec='seconds')} "
                     f"overseer-driver: {msg}\n")
    except OSError:
        pass


def _acp_model_argv(settings) -> list[str]:
    """`--model <ACP_MODEL>` when the install's catalog snapshot
    (<state_dir>/models/models_catalog.json, what `devin --model` accepts)
    lists the slug; [] when it cannot be read or the slug is unknown - the ACP
    child then takes the devin CLI's configured default instead of failing on
    a bad pin."""
    from directive_queue_mcp import config as dq_config
    try:
        slugs = dq_config.model_slugs({"AGENTFLOW_CONFIG": str(settings.source)})
    except Exception as exc:                                         # noqa: BLE001
        _log_line(settings, f"model catalog unreadable ({type(exc).__name__}: "
                            f"{exc}) - ACP child takes the CLI default model")
        slugs = None
    return ["--model", ACP_MODEL] if slugs and ACP_MODEL in slugs else []


def _spawn_acp(settings) -> subprocess.Popen:
    """The `devin acp` child: hidden console, clean env, its mailbox name in env."""
    from directive_queue_mcp import mailbox_client, runner

    env = runner.clean_env()
    env.pop("AGENTFLOW_DISPATCHED", None)
    env["PYTHONIOENCODING"] = "utf-8"
    env.update(mailbox_client.run_env(mail_name(settings)))
    env["DQ_ACTOR"] = QUEUE_ACTOR
    return subprocess.Popen(
        [settings.devin_cli, "acp", *_acp_model_argv(settings)], cwd=str(REPO_ROOT),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", env=env,
        creationflags=_ACP_FLAGS, startupinfo=runner.hidden_startupinfo())


def spawn_driver(settings) -> subprocess.Popen:
    """The resident driver process: pythonw, detached, no window, one per install."""
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    pythonw = REPO_ROOT / ".venv" / "Scripts" / "pythonw.exe"
    exe = str(pythonw) if pythonw.is_file() else sys.executable
    log_path = settings.state_dir / LOG_FILE
    with open(log_path, "ab") as log:
        return subprocess.Popen([exe, "-m", "agentflow_loop.cli", "overseer-driver"],
                                cwd=str(REPO_ROOT), stdin=subprocess.DEVNULL,
                                stdout=log, stderr=subprocess.STDOUT, close_fds=True,
                                creationflags=_NO_WINDOW | _DETACH)


def default_seams(settings) -> SimpleNamespace:
    """The real platform calls. Tests replace the whole namespace."""
    from agentflow_loop import levels
    from directive_queue_mcp import runner
    return SimpleNamespace(
        spawn_acp=lambda: _spawn_acp(settings),
        spawn_driver=lambda: spawn_driver(settings),
        signal=lambda: overseer.signal(settings, levels.default_seams()),
        devin_ok=lambda: _devin_ok(settings),
        mail_read=lambda since: _mail_read(settings, since),
        last_runs=runner.last_runs,
        pid_alive=runner.pid_alive,
        log_tail=lambda path, n=CHILD_TAIL_CHARS: runner.log_tail(path, n),
        sleep=time.sleep,
    )


def _merged_seams(settings, seams) -> SimpleNamespace:
    """The pulse's level seams carry no spawn_driver entry; merge them over
    the defaults so a test can inject through either namespace."""
    merged = dict(vars(default_seams(settings)))
    if seams is not None:
        merged.update({k: v for k, v in vars(seams).items() if k in merged})
    return SimpleNamespace(**merged)


def _children_block(kids: list[dict]) -> str:
    lines = ["## Your children (runs.jsonl - the last dispatch record per directive)"]
    if not kids:
        lines.append("none recorded.")
        return "\n".join(lines)
    for kid in kids:
        alive = "alive" if kid.get("alive") else "exited"
        lines.append(f"- {kid['repo']}/{kid['file']} - {kid.get('agent') or '?'} "
                     f"pid {kid.get('pid') or '?'} ({alive}), started {kid.get('started') or '?'}")
        tail = (kid.get("tail") or "").strip()
        if tail:
            lines.append("    tail: " + " / ".join(tail.splitlines()[-3:]))
    return "\n".join(lines)


def _mail_block(name: str, mail: list[dict]) -> str:
    lines = [f"## Mail for {name} ({len(mail)} new)"]
    for msg in mail:
        sender = msg.get("from_name") or msg.get("from") or "?"
        ref = msg.get("id") if _int_id(msg.get("id")) is not None else msg.get("mid") or "?"
        lines.append(f"- #{ref} from {sender} at {msg.get('at') or '?'}: "
                     f"{msg.get('text') or ''}")
    lines.append(f"Read and answer each: `agentflow mailbox send --as {name} --to <sender>` "
                 "(replies to `agent:<id>` senders work too).")
    return "\n".join(lines)


def beat_prompt(settings, reason: str, kids: list[dict], mail: list[dict] | None = None) -> str:
    """The prompt for one beat: the overseer-loop loop body, the signal that woke
    it, its dispatched children with liveness and log tails, and any new mail."""
    name = mail_name(settings)
    parts = [_skill_text(),
             f"Install: {settings.name}. You are the resident overseer - one persistent Devin "
             f"session, driven headless. Your mailbox name is {name}."]
    if reason:
        parts.append(f"Signal this beat: {reason}")
    if mail:
        parts.append(_mail_block(name, mail))
    parts.append(_children_block(kids))
    parts.append("This session is persistent and headless: do not run `agentflow wait` - the "
                 "driver wakes you on the next signal or on mail. Keep the six-item todo list, "
                 "work through it, answer your mail. Your queue actor is devin-overseer; "
                 "`agentflow nudge` and `agentflow mailbox` work as usual.")
    text = "\n\n".join(part for part in parts if part)
    from agentflow_loop import lane_personas
    return lane_personas.compose_job("devin", "overseer", "overseer", text, REPO_ROOT)


def load_state(settings) -> dict:
    try:
        state = json.loads(state_path(settings).read_text(encoding="utf-8"))
        if isinstance(state, dict):
            return state
    except (OSError, ValueError):
        pass
    return {}


class Driver:
    """The resident overseer: holds one `devin acp` session and sends prompts.

    step() is one wake-up (the run loop calls it every POLL_S): reopen a dead
    session, fire an immediate prompt on new mail, and run a beat on cadence
    when overseer.signal finds a reason. Persistent state (session id, pacing,
    mail cursor, quota pause) lives in overseer-driver.json so a driver restart
    resumes the same session instead of starting over."""

    def __init__(self, settings, seams: SimpleNamespace | None = None,
                 control_timeout_s: float = CONTROL_TIMEOUT_S,
                 prompt_timeout_s: float = PROMPT_TIMEOUT_S,
                 load_timeout_s: float = LOAD_TIMEOUT_S):
        self.settings = settings
        self.seams = seams or default_seams(settings)
        self.control_timeout_s = control_timeout_s
        self.load_timeout_s = load_timeout_s
        self.prompt_timeout_s = prompt_timeout_s
        self.pipe: AcpPipe | None = None
        self.state = load_state(settings)
        self._msgbuf: list[str] = []
        self._qlock = threading.Lock()
        self._fresh_load = False
        self._loading = False                # session/load in flight: updates are replay
        self._replayed = 0
        self._now: datetime | None = None    # the current step's clock, for quota windows

    def save(self) -> None:
        self.state["acp_pid"] = self.pipe.proc.pid if self.pipe else None
        try:
            _atomic_write_json(state_path(self.settings), self.state)
        except OSError:
            pass

    def _persist_fields(self, *keys: str) -> None:
        """Write just these state keys now: re-read the file, patch the keys from
        the in-memory state (absent = removed), atomic replace. A concurrent
        writer's other fields survive."""
        disk = load_state(self.settings)
        for key in keys:
            if key in self.state:
                disk[key] = self.state[key]
            else:
                disk.pop(key, None)
        try:
            _atomic_write_json(state_path(self.settings), disk)
        except OSError:
            pass

    def children(self) -> list[dict]:
        """runs.jsonl's latest record per directive with liveness and a log tail -
        the children the overseer checks on (and can `agentflow nudge`)."""
        runs = self.seams.last_runs() or {}

        def started(item):
            rec = item[1]
            return str(rec.get("started") if isinstance(rec, dict) else getattr(rec, "started", "")) or ""

        rows = []
        for (repo, file), rec in sorted(runs.items(), key=started, reverse=True)[:CHILD_LIMIT]:
            if repo in getattr(self.settings, "protected", ()):
                continue
            get = rec.get if isinstance(rec, dict) else lambda k, d=None: getattr(rec, k, d)
            try:
                pid = int(get("pid") or 0) or None
            except (TypeError, ValueError):
                pid = None
            log = str(get("log") or "")
            rows.append({"repo": repo, "file": file, "agent": str(get("agent") or ""),
                         "pid": pid,
                         "alive": run_alive({"pid": pid, "proc_started": get("proc_started")},
                                            pid_check=self.seams.pid_alive),
                         "started": str(get("started") or ""),
                         "tail": self.seams.log_tail(log) if log else ""})
        return rows

    def step(self, now: datetime) -> str | None:
        """One wake-up; returns a short tag describing what it did (for tests/logs)."""
        self._now = now
        until = _parse_dt(self.state.get("quota_until"))
        if until is not None:
            if now < until:
                return "quota-pause"
            self.state["quota_until"] = ""
            emit(self.settings, "state", "devin quota window passed - resuming beats")
        retry = _parse_dt(self.state.get("retry_after"))
        if retry is not None and now < retry:
            return None
        if not self._ensure_session(now):
            return "session-down"
        mail = self._mail()
        ent = self._entity_signal()
        nxt = _parse_dt(self.state.get("next_beat"))
        if nxt is not None and now < nxt and ent is None:
            if mail and self._send_mail_prompt(mail, now):
                return "mail"
            return None
        return self._beat(now, mail, ent)

    def close(self) -> None:
        self._close_session()

    # ---- internals -----------------------------------------------------------

    def _mail_cursor(self) -> tuple[int, str]:
        from directive_queue_mcp import mailbox_client
        return mailbox_client.cursor_pair(self.state.get("mail_since"))

    def _advance_mail_cursor(self, mail: list[dict]) -> None:
        from directive_queue_mcp import mailbox_client
        cursor = mailbox_client.advance_cursor(self._mail_cursor(), mail)
        self.state["mail_since"] = {"seq": cursor[0], "key": cursor[1]} if cursor[1] else cursor[0]

    def _mail(self) -> list[dict]:
        try:
            return self.seams.mail_read(self._mail_cursor())
        except Exception as exc:
            emit(self.settings, "error", f"mail probe failed: {exc}", level="error")
            return []

    def _entity_signal(self) -> dict | None:
        """The install's pending entity-signal lease, consumed once: taking the
        reserved driver-signal lease marks it claimed by the resident driver,
        so further entity signals coalesce behind the first while the marker
        is live (multi-instance spec §10). A live driver-signal already means
        "no change". Advisory only - a lease-store error is logged, never
        allowed to break the step."""
        from agentflow_loop import entity_leases
        try:
            return entity_leases.take_driver_signal(
                self.settings.state_dir,
                str(getattr(self.settings, "name", "") or ""), holder=WORKER)
        except Exception as exc:                                # noqa: BLE001
            emit(self.settings, "error", f"entity signal lease read failed: {exc}")
            return None

    def _send_mail_prompt(self, mail: list[dict], now: datetime) -> bool:
        ok = self._prompt(_mail_block(mail_name(self.settings), mail), now, kind="mail")
        if ok:
            self._advance_mail_cursor(mail)
        return ok

    def _beat(self, now: datetime, mail: list[dict], ent: dict | None = None) -> str:
        pace = self.state.setdefault("pace", {})
        wrap = {"overseer": pace}
        ov = overseer._pace(wrap, now)
        lo, hi = overseer.cadence(self.settings, wrap)
        self.state["next_beat"] = (now + timedelta(minutes=random.uniform(lo, hi))).isoformat()
        try:
            devin_ok = self.seams.devin_ok()
        except Exception:
            devin_ok = True
        if not devin_ok:
            return "budget-hold"
        sig = self.seams.signal() or {}
        reason = sig.get("reason") or ""
        fingerprint = sig.get("fingerprint") or ""
        if ent is not None:
            # An entity's poke is a fresh signal: it supplies the beat's reason
            # when the queue scan found none, and is never fingerprint-deduped.
            if not reason:
                reason = (str(ent.get("reason") or "")
                          or f"entity signal from {ent.get('holder') or '?'}")
            fingerprint = ""
        same = fingerprint and fingerprint == ov.get("fingerprint")
        if (not reason or same) and not mail:
            overseer._quiet(ov)
            return "quiet"
        if (ov["beats_today"] >= self.settings.pulse.overseer_max_beats_per_day
                or len(ov["hour_beats"]) >= self.settings.pulse.overseer_max_beats_per_hour):
            overseer._quiet(ov)
            if mail:
                self._send_mail_prompt(mail, now)
                return "mail"
            return "quiet"
        prompt = beat_prompt(self.settings, reason, self.children(), mail)
        if not self._prompt(prompt, now, kind="beat"):
            return "prompt-failed"
        if fingerprint:
            ov["fingerprint"] = fingerprint
        ov.update(escalate=True, quiet_streak=0, beats_today=ov["beats_today"] + 1,
                  last_beat=now.isoformat())
        ov["hour_beats"].append(now.isoformat())
        if mail:
            self._advance_mail_cursor(mail)
        extra = {}
        if ent is not None:
            holder = str(ent.get("holder") or "")
            extra = {"signaled_by": holder,
                     "functional_role": _entity_functional_role(self.settings, holder)}
        emit(self.settings, "beat", reason or "mail", **extra)
        return "beat"

    def _send_prompt(self, text: str):
        return self.pipe.request("session/prompt", {
            "sessionId": self.state.get("session_id"),
            "prompt": [{"type": "text", "text": text}],
        }, self.prompt_timeout_s)

    def _prompt(self, text: str, now: datetime, *, kind: str) -> bool:
        # The resident driver is the one sanctioned sender of a skill-bearing
        # prompt - every prompt still passes the gate so no code path, here or
        # elsewhere, bypasses it silently.
        guard_skill_prompt(text, caller=WORKER)
        resp = self._send_prompt(text)
        was_fresh = self._fresh_load
        if (self._fresh_load and resp is not None and _unknown_session(resp.get("error"))):
            # The load said ok but the session is dead: drop the saved id once,
            # open a fresh session/new and retry this prompt once (no loop).
            emit(self.settings, "state",
                 "devin acp saved session abandoned: first prompt after session/load "
                 "reported an unknown session; opening session/new")
            self._fresh_load = False
            self.state["session_id"] = ""
            self.state.pop("load_fail_streak", None)
            self._persist_fields("session_id", "load_fail_streak")
            self._close_session()
            if not self._ensure_session(now):
                return False
            was_fresh = False
            resp = self._send_prompt(text)
        self._fresh_load = False
        if resp is None:
            self._count_bad_resume(was_fresh)
            emit(self.settings, "error",
                 "devin acp did not answer session/prompt - reopening the session", level="error")
            self._close_session()
            self.state["retry_after"] = (now + timedelta(seconds=RETRY_GAP_S)).isoformat()
            return False
        err = resp.get("error")
        if err:
            if _quota_marked(err):
                self._mark_quota()
                return False
            emit(self.settings, "error",
                 f"session/prompt refused: {err.get('message') or err}", level="error")
            self.state["retry_after"] = (now + timedelta(seconds=RETRY_GAP_S)).isoformat()
            if was_fresh:
                self._count_bad_resume(True)
                self._close_session()      # the next attempt reloads and re-counts
            return False
        if self.state.pop("load_fail_streak", None) is not None:
            self._persist_fields("load_fail_streak")     # a prompt worked: the id is good
        self._flush_message()
        result = resp.get("result") or {}
        emit(self.settings, "turn", f"{kind} prompt done ({result.get('stopReason') or '?'})")
        return True

    def _stderr_tail(self) -> str:
        tail_lines = self.pipe.stderr_tail if self.pipe is not None else []
        return " / ".join(line.strip() for line in tail_lines[-STDERR_ALERT_LINES:]
                         if line.strip())

    def _load_failed(self, saved: str, reply: dict | None, elapsed_s: float,
                     failures: int) -> None:
        """Report one failed session/load distinctly from a session/new failure.

        Reporting only: `failures` is the one load_fail_streak count, already bumped
        by the caller, and the one place that drops the saved id is the
        LOAD_FAIL_ABANDON check at the top of the next open."""
        dead_child = self.pipe is not None and not self.pipe.alive()
        timed_out = reply is None and not dead_child
        if timed_out:
            reason = "timed out"
            level = "alert"
        elif reply is None:
            reason = "failed - devin acp exited before answering"
            level = "error"
        else:
            err = reply.get("error") or {}
            reason = f"failed - {err.get('message') or reply.get('error')}"
            level = "error"
        _log_line(self.settings, f"session/load {saved} {reason} after {elapsed_s:.1f}s")

        text = f"session/load {reason}; opening fresh session"
        if timed_out:
            tail = self._stderr_tail()
            if tail:
                text += f"; stderr: {tail}"
        emit(self.settings, "load", text, level=level,
             session_id=saved, load_failures=failures)

    def _count_bad_resume(self, was_fresh: bool) -> None:
        """A first prompt that failed right after a successful session/load counts
        toward LOAD_FAIL_ABANDON: a loadable id that never works must not stick."""
        if not was_fresh:
            return
        try:
            streak = int(self.state.get("load_fail_streak") or 0)
        except (TypeError, ValueError):
            streak = 0
        self.state["load_fail_streak"] = streak + 1
        self._persist_fields("load_fail_streak")

    def _open_cause(self, opened: dict | None, via: str) -> str:
        """Why the session open failed, spelled out. The 2026-12-09+ streak
        (open_fail_streak 71+) logged an empty detail for every failure because
        `opened` was None - a request timeout rendered identically to an RPC
        error and to a result missing sessionId. ` - ` separators, not `: ` -
        the ledger scrub masks `session: <text>` as a credential header."""
        if opened is None:
            rc = self.pipe.proc.poll() if self.pipe is not None else None
            child = (f"child exited rc={rc}" if rc is not None
                     else "child still running")
            return (f" - {via} got no response within {self.control_timeout_s:g}s "
                    f"({child})")
        err = opened.get("error")
        if err:
            if isinstance(err, dict):
                return (f" - {via} rpc error {err.get('code', '?')} - "
                        f"{err.get('message') or err}")
            return f" - {via} rpc error - {err}"
        keys = sorted((opened.get("result") or {}).keys())
        # No colon before the key list - the ledger scrub reads `keys: <word>`
        # as a credential header and masks it.
        return (f" - {via} returned no sessionId "
                f"(result keys {', '.join(keys) or 'none'})")

    def _open_failed(self, now: datetime, why: str) -> bool:
        """One session-open failure on the way to "session-down".

        The child's stderr tail (AcpPipe._drain_stderr keeps the last 40 lines)
        finally goes somewhere useful: overseer-driver.log on every failure,
        the alert text when one goes out. Alert policy: the first failure
        alerts once, mid-streak failures are quiet (a retryable backend flake
        buys no second page), failure OPEN_FAIL_ESCALATE emits ONE escalated
        alert and stretches retry_after to PERSISTENT_BACKOFF_S.

        The child is closed before the tail is read, and the stderr reader is
        given STDERR_SETTLE_S to reach EOF: an error written to stderr just
        before the RPC error reply used to be missing from the alert when the
        reader thread had not run yet ("stderr: none [0 lines buffered]")."""
        tail_lines: list[str] = []
        if self.pipe is not None:
            self.pipe.close()
            tail_lines = self.pipe.settled_stderr_tail(STDERR_SETTLE_S)
        tail = " / ".join(line.strip() for line in tail_lines[-STDERR_ALERT_LINES:]
                         if line.strip())
        # The buffered-line count rides along: the 2026-12-09+ streak was 71
        # failures whose stderr tail was all INFO noise - alive child, chatty
        # stderr, silent stdout - and the bare tail said none of that.
        stderr_note = (f"; stderr: {tail} [{len(tail_lines)} lines buffered]"
                       if tail else f"; stderr: none [{len(tail_lines)} lines buffered]")
        _log_line(self.settings, why + stderr_note)
        try:
            streak = int(self.state.get("open_fail_streak") or 0) + 1
        except (TypeError, ValueError):
            streak = 1
        self.state["open_fail_streak"] = streak
        self.state.setdefault("open_fail_since", now.isoformat())
        persistent = streak >= OPEN_FAIL_ESCALATE
        if streak == OPEN_FAIL_ESCALATE:
            emit(self.settings, "alert",
                 f"{why} - {streak} consecutive failures since "
                 f"{self.state['open_fail_since']}; backing off "
                 f"{PERSISTENT_BACKOFF_S // 60}m"
                 + stderr_note, level="alert")
        elif streak == 1:
            emit(self.settings, "alert",
                 why + stderr_note, level="alert")
        self._close_session()
        gap = PERSISTENT_BACKOFF_S if persistent else SPAWN_BACKOFF_S
        self.state["retry_after"] = (now + timedelta(seconds=gap)).isoformat()
        return False

    def _ensure_session(self, now: datetime) -> bool:
        """The ACP session must be up before anything is prompted. A saved session
        id resumes via session/load; anything else opens a fresh session/new."""
        if self.pipe is not None and self.pipe.alive():
            return True
        self._close_session()
        try:
            proc = self.seams.spawn_acp()
        except OSError as exc:
            return self._open_failed(now, f"devin acp failed to start: {exc}")
        self.pipe = AcpPipe(proc, self._on_agent_message)
        self.pipe.start()
        open_t0 = time.monotonic()
        resp = self.pipe.request("initialize", {
            "protocolVersion": 1,
            "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False},
                                   "terminal": False},
        }, self.control_timeout_s)
        if resp is None or resp.get("error"):
            detail = ""
            if resp is not None:
                err = resp.get("error") or {}
                # ` - `, not `: ` - the ledger scrub treats `session: <text>`
                # as a credential header and masks the diagnostic to EOL.
                detail = f" - {err.get('message') or resp['error']}"
            return self._open_failed(
                now, f"devin acp did not answer initialize{detail} "
                     f"after {time.monotonic() - open_t0:.0f}s")
        caps = (resp.get("result") or {}).get("agentCapabilities") or {}
        saved = self.state.get("session_id") or ""
        try:
            load_fails = int(self.state.get("load_fail_streak") or 0)
        except (TypeError, ValueError):
            load_fails = 0
        if saved and load_fails >= LOAD_FAIL_ABANDON:
            message = (f"devin acp saved session {saved} abandoned after {load_fails} "
                       "consecutive session/load attempts without a usable session; "
                       "opening session/new")
            _log_line(self.settings, message)
            emit(self.settings, "state", message)
            self.state["session_id"] = ""
            self.state.pop("load_fail_streak", None)
            self._persist_fields("session_id", "load_fail_streak")
            saved = ""
        opened = None
        loaded = False
        opened_via = "session/new"
        if saved and caps.get("loadSession"):
            opened_via = "session/load"
            self._loading, self._replayed = True, 0
            started = time.monotonic()
            try:
                opened = self.pipe.request("session/load", {
                    "sessionId": saved, "cwd": str(REPO_ROOT), "mcpServers": [],
                }, self.load_timeout_s)
            finally:
                self._loading = False
            elapsed = time.monotonic() - started
            if self._replayed:
                emit(self.settings, "state", f"load replayed {self._replayed} updates")
            _log_line(self.settings, "session/load reply shape: " + _reply_shape(opened))
            loaded = bool(opened) and not opened.get("error")
            if loaded:
                # the streak is not reset here: only a working first prompt
                # proves the id (_prompt pops load_fail_streak)
                _log_line(self.settings,
                          f"session/load {saved} succeeded in {elapsed:.1f}s")
            else:
                self.state["load_fail_streak"] = load_fails + 1
                self._load_failed(saved, opened, elapsed, load_fails + 1)
        if not loaded:
            opened_via = "session/new"
            opened = self.pipe.request("session/new", {
                "cwd": str(REPO_ROOT), "mcpServers": [],
            }, self.control_timeout_s)
        resumed = loaded
        # session/load answers {} - no sessionId key - so a successful resume
        # must count on `loaded` alone; only session/new must return a sessionId.
        reply_id = ((opened or {}).get("result") or {}).get("sessionId")
        if not opened or opened.get("error") or not (reply_id or loaded):
            cause = self._open_cause(opened, opened_via)
            return self._open_failed(
                now, f"devin acp could not open a session "
                     f"after {time.monotonic() - open_t0:.0f}s{cause}")
        session_id = str(reply_id or saved)
        if not loaded:                  # a load that worked is only proven by a prompt
            self.state.pop("load_fail_streak", None)
        self._fresh_load = loaded
        first = session_id != self.state.get("session_id")
        self.state["session_id"] = session_id
        self.state["acp_last_good"] = now.isoformat()     # WP3c: doctor's liveness
        try:
            streak = int(self.state.pop("open_fail_streak", 0) or 0)
        except (TypeError, ValueError):
            streak = 0
        self.state.pop("open_fail_since", None)
        if streak:
            emit(self.settings, "state",
                 f"devin acp session recovered after {streak} consecutive "
                 "open failure(s)")
        emit(self.settings, "state",
             f"devin acp session {session_id} {'resumed' if resumed else 'new'}"
             + (" (previous session lost)" if first and saved and not resumed else ""))
        # Best-effort: the interactive pane runs --permission-mode smart.
        self.pipe.request("session/set_mode",
                          {"sessionId": session_id, "modeId": "smart"}, self.control_timeout_s)
        return True

    def _close_session(self) -> None:
        if self.pipe is not None:
            self.pipe.close()
            self.pipe = None
        self._msgbuf.clear()

    def _on_agent_message(self, msg: dict) -> None:
        """A notification (or agent->client request) from the reader thread:
        agent text is buffered into whole-message events, everything else is one
        event per notification."""
        if self._loading:
            # session/load replays the saved history as notifications: count them,
            # never log or act on them (a replayed agent_stopped is not live quota).
            self._replayed += 1
            return
        method = str(msg.get("method") or "")
        params = msg.get("params") or {}
        if method == "session/update":
            update = params.get("update") or {}
            kind = str(update.get("sessionUpdate") or "")
            if kind == "agent_message_chunk":
                text = _chunk_text(update)
                if text:
                    self._msgbuf.append(text)
                return
            self._flush_message()
            if kind in _HOUSEKEEPING:
                return
            if kind == "agent_stopped" or "stopped" in kind.lower():
                emit(self.settings, "stopped", _update_text(kind, update))
                if _quota_marked(msg):
                    self._mark_quota()
                return
            text = _update_text(kind, update)
            if text:
                emit(self.settings, "event", f"{kind}: {text}" if kind else text)
            return
        self._flush_message()
        if method == "agent_stopped" or method.startswith("_cognition.ai"):
            emit(self.settings, "stopped" if "stopped" in method else "cognition",
                 json.dumps(params, default=str)[:400])
            if _quota_marked(msg):
                self._mark_quota()
            return
        if "id" in msg:
            emit(self.settings, "event", f"agent request {method} (auto-answered)")
            return
        if method:
            emit(self.settings, "event", method)

    def _flush_message(self) -> None:
        if self._msgbuf:
            emit(self.settings, "message", "".join(self._msgbuf).strip())
            self._msgbuf.clear()

    def _mark_quota(self) -> None:
        """One red stream line per quota pause, then silence until the window
        rolls over (the ACU window resets at local midnight)."""
        with self._qlock:
            current = _parse_dt(self.state.get("quota_until"))
            now = self._now or datetime.now().astimezone()
            if current is not None and now < current:
                return
            until = _next_midnight(now)
            self.state["quota_until"] = until.isoformat()
        emit(self.settings, "quota",
             f"devin quota exhausted - overseer pausing prompts until {until:%H:%M}",
             level="alert")


def level(settings, state, now, seams, budget=None) -> dict:
    """The overseer pulse level: keep the resident driver running. The driver
    itself owns beats, mail and quota backoff; the level only respawns it."""
    od = _merged_seams(settings, seams)
    pid = driver_pid(settings)
    if pid is not None and od.pid_alive(pid):
        return {"driver": "running", "pid": pid}
    if pid is not None:
        from agentflow_loop import tick
        tick._log(settings, f"overseer driver pid {pid} is gone - respawning")
    proc = od.spawn_driver()
    from agentflow_loop import tick
    tick._log(settings, f"overseer driver spawned (pid {getattr(proc, 'pid', '?')})")
    return {"driver": "spawned", "pid": getattr(proc, "pid", None)}


def main(settings) -> int:
    """`agentflow overseer-driver`: the resident process. One per install, held
    by the same pid-content lock as the agentflow loop."""
    from agentflow_loop import state as state_mod
    from agentflow_loop import tick

    settings.state_dir.mkdir(parents=True, exist_ok=True)
    lock = lock_path(settings)
    if not state_mod.acquire_lock(lock):
        emit(settings, "state", "overseer driver already running - exiting")
        return 0
    driver = Driver(settings)
    try:
        emit(settings, "state", "overseer driver up")
        while True:
            try:
                lock.touch()  # keep the lock fresh against any mtime staleness check
            except OSError:
                pass
            try:
                driver.step(datetime.now().astimezone())
            except Exception as exc:
                emit(settings, "error", f"step failed: {exc}", level="error")
                tick._log(settings, f"overseer driver step failed: {exc}")
            driver.save()
            driver.seams.sleep(POLL_S)
    finally:
        driver.close()
        state_mod.release_lock(lock)
    return 0
