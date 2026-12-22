"""The hidden Claude controller beat: what the visible `/loop` Claude pane did,
as a `claude -p` run nobody has to watch.

The pulse's `controller` level checks cheap triggers about once a minute - queue
decisions pending, mail for robert-claude-<install>, or the 10-minute idle
ceiling - and spawns one detached `agentflow controller-beat` when any fire.
That process holds the "controller" lease on claims.json for its whole run, so
two beats never overlap and a hidden beat yields while Robert's interactive
Claude session (overseer_terminal.ps1 claims the same lease) is open. The
session is resumed with `claude -p --resume <id>` so judgment threads survive
between beats; output lands in controller_events.jsonl for `agentflow watch`.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import headless
from agentflow_loop.config import REPO_ROOT

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
_DETACH = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0

WORKER = "claude-controller"
EVENTS_FILE = "controller_events.jsonl"
STATE_FILE = "controller-state.json"
LOG_FILE = "controller-beat.log"
CLAIM_KIND = "controller"
CLAIM_KEY = "beat"
CLAIM = f"{CLAIM_KIND}:{CLAIM_KEY}"

IDLE_MINUTES = 10            # "otherwise every 10 minutes" - the beat ceiling
CLAIM_TTL_S = 60 * 60        # generous; a live holder pid matters more than ttl
RUN_TIMEOUT_S = 30 * 60
MODEL = "opus"
WORKSPACE_PROMPT = ".claude/loop.md"        # the beat contract, per install
SEED_PROMPT = "docs/overseer/loop.seed.md"  # repo fallback when none exists


def events_path(settings) -> Path:
    return settings.state_dir / EVENTS_FILE


def state_path(settings) -> Path:
    return settings.state_dir / STATE_FILE


def emit(settings, kind: str, text: str, *, level: str = "info", **extra) -> dict:
    """One jsonl line on the worker's event stream - what `agentflow watch` shows."""
    rec = {"ts": datetime.now().astimezone().isoformat(timespec="seconds"),
           "worker": WORKER, "level": level, "kind": kind, "text": str(text)[:2000]}
    rec.update(extra)
    try:
        path = events_path(settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(rec, default=str) + "\n")
    except OSError:
        pass
    return rec


def mail_name(settings) -> str:
    """The controller's mailbox: `robert-claude-<install>` (e.g. robert-claude-tower)."""
    from directive_queue_mcp import config as dq_config
    return dq_config.human_actor("robert-claude")


def prompt_text(settings) -> str:
    """The beat contract: <workspace>/.claude/loop.md, falling back to the repo's
    loop.seed.md so a fresh install still gets a working prompt."""
    for path in (settings.workspace / ".claude" / "loop.md",
                 REPO_ROOT / SEED_PROMPT):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if text.strip():
            return text.strip()
    return ("You are the AgentFlow controller. Check the queue (agentflow decisions), "
            "read your mail (agentflow mailbox read), nudge stalled runs "
            "(agentflow nudge), and report briefly.")


def _load_state(settings) -> dict:
    try:
        state = json.loads(state_path(settings).read_text(encoding="utf-8"))
        if isinstance(state, dict):
            return state
    except (OSError, ValueError):
        pass
    return {}


def _save_state(settings, state: dict) -> None:
    try:
        state_path(settings).write_text(json.dumps(state, indent=1), encoding="utf-8")
    except OSError:
        pass


def _parse_dt(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


def _mail_read(settings, since: int) -> list[dict]:
    """New mail for the controller, hub only (a git fetch is too heavy for the
    level's cadence), merged with anything mail_beat already fetched into
    mail-new.jsonl. Sorted by id; [] when the mailbox isn't configured."""
    from directive_queue_mcp import mailbox_client
    from agentflow_loop import mail_beat

    name = mail_name(settings)
    env = {"AGENTFLOW_CONFIG": str(settings.source), "AGENTFLOW_AGENT": name}
    found: dict[int, dict] = {}
    mb = mailbox_client.settings(env, block=mailbox_client.config_block(env))
    if not mb.problems:
        try:
            tok = mailbox_client.token(mb.token_file)
            for msg in mailbox_client.read(mb.hubs, tok, name, since):
                found[int(msg.get("id") or 0)] = msg
        except mailbox_client.MailboxError:
            pass
    for rec in mail_beat.load_new(settings.state_dir):
        rid = int(rec.get("id") or 0)
        if rec.get("to_name") == name and rid > since:
            found.setdefault(rid, {"id": rid, "from": rec.get("from_name") or rec.get("from") or "?",
                                   "at": rec.get("at") or "", "text": rec.get("text") or ""})
    return [found[k] for k in sorted(found)]


def _needs_judgment(settings) -> list:
    """beat-report's pending queue decisions - the judgment work a beat exists for."""
    from agentflow_loop import beat_report
    return beat_report._decisions(settings)


def _claude_ok(settings) -> bool:
    """The claude budget gate - the same check the old overseer beat ran."""
    from agentflow_loop import tick
    try:
        return tick.budget_gates(settings, datetime.now().astimezone(),
                                 lambda *a, **k: "noted")[0]
    except Exception:
        return True


def _env(settings) -> dict:
    """claude -p's environment: headless.child_env drops the inherited API key,
    run_env gives the beat its mailbox name."""
    from directive_queue_mcp import mailbox_client
    env = headless.child_env()
    env.update(mailbox_client.run_env(mail_name(settings)))
    env["AGENTFLOW_CONFIG"] = str(settings.source)
    return env


def _argv(settings, prompt: str, session_id: str) -> list[str]:
    cli = shutil.which(settings.claude_cli) or settings.claude_cli
    argv = [cli, "-p", prompt, "--model", MODEL, "--permission-mode", "auto",
            "--output-format", "json"]
    if session_id:
        argv += ["--resume", session_id]
    return argv


def _run_claude(argv: list[str], cwd: Path, env: dict,
                timeout_s: float = RUN_TIMEOUT_S) -> subprocess.CompletedProcess:
    return subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout_s,
                          stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW, env=env)


def _raw_claims(state_dir) -> dict:
    """claims.json, unfiltered. NOT leases.load: load() drops expired entries and
    rewrites the file, which would delete an interactive session's expired-but-
    live claim mid-session - the pid check below is this lease's staleness rule."""
    from agentflow_loop import leases
    try:
        raw = json.loads((Path(state_dir) / leases.CLAIMS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _save_claims(state_dir, raw: dict) -> None:
    from agentflow_loop import leases
    leases.save(state_dir, raw)


def controller_held(state_dir, pid_alive, now_ts: float | None = None) -> str | None:
    """Who holds the controller lease, or None. A pid-bearing entry counts while
    its pid lives (a beat or an interactive session that outlived its ttl); a
    pid-less entry counts until it expires."""
    now_ts = now_ts if now_ts is not None else time.time()
    entry = _raw_claims(state_dir).get(CLAIM)
    if not isinstance(entry, dict):
        return None
    holder = str(entry.get("holder") or "?")
    try:
        pid = int(entry["pid"]) if entry.get("pid") else None
    except (TypeError, ValueError):
        pid = None
    if pid is not None:
        return holder if pid_alive(pid) else None
    try:
        expires = float(entry.get("expires_at") or 0)
    except (TypeError, ValueError):
        expires = 0
    return holder if expires > now_ts else None


def claim(state_dir, holder: str, pid: int | None = None,
          ttl_s: float = CLAIM_TTL_S) -> dict:
    """Take the controller lease."""
    now = time.time()
    entry = {"kind": CLAIM_KIND, "key": CLAIM_KEY, "holder": holder,
             "ttl_s": int(ttl_s), "claimed_at": now, "expires_at": now + ttl_s}
    if pid:
        entry["pid"] = int(pid)
    raw = _raw_claims(state_dir)
    raw[CLAIM] = entry
    _save_claims(state_dir, raw)
    return entry


def release(state_dir, *, holder: str | None = None, pid: int | None = None) -> bool:
    """Drop the controller lease when the caller owns it; True when removed."""
    raw = _raw_claims(state_dir)
    entry = raw.get(CLAIM)
    if not isinstance(entry, dict):
        return False
    if pid is not None and entry.get("pid") not in (None, int(pid)):
        return False
    if holder is not None and entry.get("holder") not in (None, holder):
        return False
    del raw[CLAIM]
    _save_claims(state_dir, raw)
    return True


def check(settings, now: datetime, *, seams: SimpleNamespace | None = None) -> list[str]:
    """Why a beat should run now, or []. Reads only - nothing is consumed here;
    the beat itself re-reads mail and advances the cursor on success."""
    seams = seams or default_seams(settings)
    state = _load_state(settings)
    reasons = []
    mail = seams.mail_peek(int(state.get("mail_since") or 0))
    if mail:
        reasons.append(f"{len(mail)} new message(s) for {mail_name(settings)}")
    needs = seams.needs()
    if needs:
        reasons.append(f"{len(needs)} queue decision(s) pending")
    last = _parse_dt(state.get("last_beat"))
    if last is None or now - last >= timedelta(minutes=IDLE_MINUTES):
        reasons.append(f"idle ceiling ({IDLE_MINUTES}m)")
    return reasons


def beat(settings, now: datetime | None = None, *, seams: SimpleNamespace | None = None,
         force: bool = False) -> dict:
    """One controller beat. Gated on triggers, the budget, and the controller
    lease; resumes the saved session so judgment threads continue."""
    seams = seams or default_seams(settings)
    now = now or datetime.now().astimezone()
    state = _load_state(settings)
    since = int(state.get("mail_since") or 0)
    reasons = ["forced"] if force else check(settings, now, seams=seams)
    if not reasons:
        return {"ran": False, "reason": "quiet"}
    held = controller_held(settings.state_dir, seams.pid_alive)
    if held:
        return {"ran": False, "reason": f"controller lease held by {held}"}
    try:
        claude_ok = seams.claude_ok()
    except Exception:
        claude_ok = True
    if not claude_ok:
        return {"ran": False, "reason": "claude budget gate"}
    mail = seams.mail_peek(since)
    claim(settings.state_dir, f"beat:{os.getpid()}", pid=os.getpid())
    try:
        emit(settings, "beat", "beat triggered: " + "; ".join(reasons))
        prompt = prompt_text(settings)
        if mail:
            name = mail_name(settings)
            lines = [f"\n\n## Mail for {name} ({len(mail)} new)"]
            for msg in mail:
                sender = msg.get("from_name") or msg.get("from") or "?"
                lines.append(f"- #{msg.get('id')} from {sender}: {msg.get('text') or ''}")
            lines.append(f"Answer each with `agentflow mailbox send --as {name} --to <sender>`.")
            prompt += "\n".join(lines)
        env = _env(settings)
        session_id = str(state.get("session_id") or "")
        proc = seams.run_claude(_argv(settings, prompt, session_id), settings.workspace, env)
        if proc.returncode != 0 and session_id:
            # A stale session id fails the whole run; retry once without --resume.
            emit(settings, "state", f"session {session_id} refused - starting fresh")
            proc = seams.run_claude(_argv(settings, prompt, ""), settings.workspace, env)
        if proc.returncode != 0:
            tail = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()[-800:]
            emit(settings, "error", f"claude -p exited {proc.returncode}: {tail}", level="error")
            return {"ran": True, "ok": False, "reason": f"claude exited {proc.returncode}"}
        envelope = headless._envelope(proc.stdout or "")
        if envelope:
            new_session = str(envelope.get("session_id") or "")
            if new_session:
                state["session_id"] = new_session
            emit(settings, "result", str(envelope.get("result") or "(no result)"))
        else:
            emit(settings, "result", (proc.stdout or "").strip()[-2000:] or "(no output)")
        state["last_beat"] = now.isoformat()
        if mail:
            state["mail_since"] = max(int(m.get("id") or 0) for m in mail)
        return {"ran": True, "ok": True, "reason": "; ".join(reasons)}
    finally:
        release(settings.state_dir, pid=os.getpid())
        _save_state(settings, state)


def spawn_beat(settings) -> subprocess.Popen:
    """One detached beat worker: pythonw, no window, claims the lease itself."""
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    pythonw = REPO_ROOT / ".venv" / "Scripts" / "pythonw.exe"
    exe = str(pythonw) if pythonw.is_file() else sys.executable
    log_path = settings.state_dir / LOG_FILE
    with open(log_path, "ab") as log:
        return subprocess.Popen([exe, "-m", "agentflow_loop.cli", "controller-beat"],
                                cwd=str(REPO_ROOT), stdin=subprocess.DEVNULL,
                                stdout=log, stderr=subprocess.STDOUT, close_fds=True,
                                creationflags=_NO_WINDOW | _DETACH)


def default_seams(settings) -> SimpleNamespace:
    """The real platform calls. Tests replace the whole namespace."""
    from directive_queue_mcp import runner
    return SimpleNamespace(
        mail_peek=lambda since: _mail_read(settings, since),
        needs=lambda: _needs_judgment(settings),
        pid_alive=runner.pid_alive,
        claude_ok=lambda: _claude_ok(settings),
        run_claude=_run_claude,
        spawn_beat=lambda: spawn_beat(settings),
    )


def _merged_seams(settings, seams) -> SimpleNamespace:
    """The pulse's level seams carry no mail/needs entries; merge them over the
    defaults so a test can inject through either namespace."""
    merged = dict(vars(default_seams(settings)))
    if seams is not None:
        merged.update({k: v for k, v in vars(seams).items() if k in merged})
    return SimpleNamespace(**merged)


def level(settings, state, now, seams, budget=None) -> dict:
    """The controller pulse level: a cheap trigger check each cycle; a hit
    spawns one detached beat (the beat re-verifies gates itself)."""
    cb = _merged_seams(settings, seams)
    reasons = check(settings, now, seams=cb)
    if not reasons:
        return {"skipped": "quiet"}
    held = controller_held(settings.state_dir, cb.pid_alive)
    if held:
        return {"skipped": f"controller lease held by {held}"}
    proc = cb.spawn_beat()
    from agentflow_loop import tick
    tick._log(settings, f"controller beat spawned (pid {getattr(proc, 'pid', '?')}): "
              + "; ".join(reasons))
    return {"spawned": True, "pid": getattr(proc, "pid", None), "reason": "; ".join(reasons)}


def main(settings, force: bool = False) -> int:
    """`agentflow controller-beat`: run one beat (the spawned worker entry)."""
    try:
        result = beat(settings, force=force)
        emit(settings, "state", f"beat {result.get('reason', 'done')}"
             + ("" if result.get("ran") else " (skipped)"))
        return 0
    except Exception as exc:  # noqa: BLE001 - the worker must never die silently
        emit(settings, "error", f"controller beat crashed: {exc}", level="error")
        return 1


def claim_cli(settings, args) -> int:
    """`agentflow controller-claim`: an interactive Claude session holds the
    lease so hidden beats yield while it runs (`--release` drops it)."""
    if getattr(args, "release", False):
        removed = release(settings.state_dir, pid=getattr(args, "pid", None))
        print("controller lease released" if removed else "no matching controller claim")
        return 0
    pid = getattr(args, "pid", None)
    entry = claim(settings.state_dir, f"interactive:{pid or os.getpid()}",
                  pid=pid, ttl_s=getattr(args, "ttl", None) or CLAIM_TTL_S)
    print(f"controller lease held by {entry['holder']} "
          f"until {time.strftime('%H:%M', time.localtime(entry['expires_at']))}")
    return 0
