"""The specialist lane: cheap advisory passes over the queue, run from `flow`.

A specialist is an install-provided plug-in (`[plugins] specialist = "module:Class"`)
with one method: `ask(kind, text) -> (ok, answer)` where kind is "summarize",
"verify" or "research". This module asks it to explain why a dispatched run died
and to check a finished run's report against its log - work that would otherwise
cost a Claude turn.

Everything here is advisory (spec T1): a note in `state_dir/specialists/`, a line
on the shared brief, at most one notification per flagged review. It writes no
queue status, approves nothing, and touches no repo. It is also capped: a daily
ask budget (`[specialists] max_per_day`) and the install's budget gate for the
specialist's agent both have to say yes before a single ask is spent.

It also runs scheduled jobs (spec T4): a `[specialists.jobs.<name>]` table whose
`command` AgentFlow executes once a day at `daily_at`, sending just the stdout to
a specialist for judgement. The deterministic part is the command; the model only
reads its output.

State lives in `state_dir / "specialists.json"`:

    {"done": {"<kind>:<repo>/<file>:<pid or branch>": "<iso>"},
     "jobs": {"<job name>": "YYYY-MM-DD"},
     "day": "YYYY-MM-DD", "count": <asks spent today>}

A recorded key is never asked again - even a failed ask is done, so a broken
specialist cannot retry-storm.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import tempfile
from datetime import datetime, time
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import brief, builder_report, messages, plugins, prompts, run_alive, spend, tick
from agentflow_loop.messages import Message

STATE_FILE = "specialists.json"
TAIL_CHARS = 3000

SUMMARIZE_PROMPT = prompts.text("summarize-dead-run")    # prompt_defs/*.md, catalog PromptSpecs
VERIFY_PROMPT = prompts.text("verify-run-report")


def _lane_text(kind: str, text: str) -> str:
    """The ask text carrying the lane's agent-type/persona stamp."""
    from agentflow_loop import lane_personas
    from agentflow_loop.config import REPO_ROOT
    return lane_personas.compose_specialist(kind, text, REPO_ROOT)


def _load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    done = data.get("done")
    jobs = data.get("jobs")
    try:
        count = int(data.get("count", 0))
    except (TypeError, ValueError):
        count = 0
    return {"done": dict(done) if isinstance(done, dict) else {},
            "jobs": dict(jobs) if isinstance(jobs, dict) else {},
            "day": str(data.get("day") or ""), "count": count}


def _save(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(state, indent=2, sort_keys=True, default=str) + "\n")
    os.replace(tmp, path)


def _label(d) -> str:
    return (getattr(d, "queue_label", "") or "").strip()


def _first_line(answer: str) -> str:
    for line in (answer or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


def _repo_scope(repo):
    """The usage-row repo label for a specialist ask - a no-op context when
    agentflow_free is absent (plug-in-only installs) or the import fails."""
    try:
        from agentflow_free import call_meta
        return call_meta.repo_scope(repo)
    except Exception:                                       # noqa: BLE001
        return contextlib.nullcontext()


def _note(settings, now: datetime, kind: str, repo: str, file: str, answer: str) -> Path:
    folder = settings.state_dir / "specialists"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{now:%Y-%m-%d}-{kind}-{repo}-{Path(file).stem}.md"
    path.write_text(f"# {kind}: {repo}/{file} ({now.isoformat()}) - advisory, from Tobor\n\n"
                    f"{answer}\n", encoding="utf-8")
    return path


def _job_note(settings, now: datetime, name: str, answer: str) -> Path:
    folder = settings.state_dir / "specialists"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{now:%Y-%m-%d}-job-{name}.md"
    path.write_text(f"# job: {name} ({now.isoformat()}) - advisory, from Tobor\n\n"
                    f"{answer}\n", encoding="utf-8")
    return path


_WEEKDAYS = {name: i for i, name in
             enumerate(("mon", "tue", "wed", "thu", "fri", "sat", "sun"))}


def _daily_at(value) -> tuple[int | None, time | None]:
    """(weekday, time) - 'sat 07:30' (or 'saturday 07:30') is due only on that
    weekday, a bare '07:30' every day. An unparseable time gives (weekday,
    None): never due."""
    text = str(value or "").strip().lower()
    weekday = None
    head, sep, rest = text.partition(" ")
    if sep and head[:3] in _WEEKDAYS:
        weekday, text = _WEEKDAYS[head[:3]], rest.strip()
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            return weekday, datetime.strptime(text, fmt).time()
        except ValueError:
            pass
    return weekday, None


def _candidates(directives, runs, done, seams) -> tuple[list, list]:
    """(dead runs to summarize, reviews to verify) - each as (repo, file, key, log)."""
    dead, reviews = [], []
    from directive_queue_mcp import scanner
    for d in directives:
        repo, path = getattr(d, "repo", None), getattr(d, "path", None)
        file = scanner.queue_name(path) if path is not None else None
        if not repo or not file:
            continue
        run = runs.get((str(repo).lower(), file.lower()))
        status = _label(d)
        if status == "In progress":
            if not run:
                continue
            pid = run.get("pid", 0)
            alive = run_alive.run_alive(run, pid_check=seams.pid_alive)
            key = f"summarize:{repo}/{file}:{pid}"
            if not alive and key not in done:
                dead.append((repo, file, key, run.get("log") or ""))
        elif status == "Review":
            log = (run or {}).get("log") or ""
            key = f"verify:{repo}/{file}:{getattr(d, 'branch', None) or ''}"
            if log and key not in done:
                reviews.append((repo, file, key, log))
    return dead, reviews


def run(settings, now: datetime | None = None, seams=None) -> dict:
    """One advisory pass. Returns {"skipped": why} or the four result lists."""
    now = now or datetime.now()
    seams = seams or default_seams(settings, now)
    path = settings.state_dir / STATE_FILE
    state = _load(path)
    today = now.date().isoformat()
    if state["day"] != today:
        state["day"], state["count"] = today, 0
    cfg = getattr(settings, "specialists", None) or {}
    try:
        max_per_day = int(cfg.get("max_per_day", 12))
    except (TypeError, ValueError):
        max_per_day = 12

    if not getattr(settings, "specialist", "") and not getattr(settings, "free", None):
        return {"skipped": "no specialist configured"}
    try:
        gate_ok = seams.budget_ok(settings)
    except Exception as exc:                                       # noqa: BLE001
        tick._log(settings, f"specialist budget gate unreadable, not gating: {exc}")
        gate_ok = True
    if not gate_ok:
        return {"skipped": "budget gate"}
    if state["count"] >= max_per_day:
        return {"skipped": f"daily cap ({max_per_day} asks)"}

    try:
        directives = seams.directives()
        runs = seams.last_runs()
    except Exception as exc:
        return {"skipped": f"queue unavailable: {exc}"}
    done = state["done"]
    dead, reviews = _candidates(directives, runs, done, seams)
    out = {"summarized": [], "verified": [], "flags": [], "failed": []}
    if not dead and not reviews:
        return out

    agent = seams.specialist(settings)
    count = state["count"]

    for repo, file, key, log in dead:
        # Deterministic first (Robert, 2026-09-21): the queue already recognises the common
        # causes of death. A known cause costs no model call and no share of the daily cap.
        cause = seams.diagnose(repo, file, log) if getattr(seams, "diagnose", None) else None
        if cause:
            done[key] = now.isoformat()
            label = f"{repo}/{file}"
            _note(settings, now, "summarize", repo, file, f"{cause} (known cause - no model asked)")
            seams.brief(f"{label} died: {cause}")
            out["summarized"].append(label)
            _save(path, state)
            continue
        if count >= max_per_day:
            break
        try:
            with _repo_scope(repo):
                ok, answer = agent.ask(
                    "summarize",
                    _lane_text("summarize", SUMMARIZE_PROMPT.format(tail=seams.read_tail(log))))
        except Exception as exc:
            ok, answer = False, f"ask raised: {exc}"
        count += 1
        done[key] = now.isoformat()
        label = f"{repo}/{file}"
        if ok:
            _note(settings, now, "summarize", repo, file, answer)
            seams.brief(f"{label} died: {_first_line(answer)}")
            out["summarized"].append(label)
        else:
            tick._log(settings, f"specialist summarize failed for {label}: {answer}")
            out["failed"].append(label)
        state["count"] = count
        _save(path, state)

    for repo, file, key, log in reviews:
        if count >= max_per_day:
            break
        try:
            with _repo_scope(repo):
                tail = seams.read_tail(log)
                ok, answer = agent.ask("verify", _lane_text("verify", VERIFY_PROMPT.format(
                    tail=builder_report.mechanical_prefix(tail) + tail)))
        except Exception as exc:
            ok, answer = False, f"ask raised: {exc}"
        count += 1
        done[key] = now.isoformat()
        label = f"{repo}/{file}"
        if ok:
            _note(settings, now, "verify", repo, file, answer)
            out["verified"].append(label)
            if answer.lstrip().startswith("FLAG"):
                messages.deliver(seams.notify, Message(
                    sender=messages.sender_of(settings), category="alert",
                    what=f"verifier flagged {label}",
                    affects=_first_line(answer),
                    reply="advisory - the run's claim and its log disagree; "
                          "the specialists note has the detail"))
                out["flags"].append(label)
        else:
            tick._log(settings, f"specialist verify failed for {label}: {answer}")
            out["failed"].append(label)
        state["count"] = count
        _save(path, state)

    return out


def scheduled(settings, now: datetime | None = None, seams=None) -> dict:
    """Due `[specialists.jobs.<name>]` entries: run the command, let a specialist
    judge its stdout, deliver the answer. Returns {"ran", "skipped", "failed"}.

    A job is due once `daily_at` has passed today and `state["jobs"][name]` is not
    today. A `daily_at` carrying a weekday name ('sat 07:30') makes the job due
    only on that weekday - the weekly-job form. A budget refusal or a spent
    daily cap skips the job without recording the day - it stays due and a
    later flow picks it up. Every other outcome records the day exactly once:
    a `skip_if` match or a `silent_reply` answer ends there; otherwise the
    answer is notified and noted.
    """
    now = now or datetime.now()
    cfg = getattr(settings, "specialists", None) or {}
    jobs = cfg.get("jobs")
    out = {"ran": [], "skipped": [], "failed": []}
    if not isinstance(jobs, dict) or not jobs:
        return out
    seams = seams or default_seams(settings, now)
    path = settings.state_dir / STATE_FILE
    state = _load(path)
    today = now.date().isoformat()
    if state["day"] != today:
        state["day"], state["count"] = today, 0
    try:
        max_per_day = int(cfg.get("max_per_day", 12))
    except (TypeError, ValueError):
        max_per_day = 12
    done_days = state.setdefault("jobs", {})
    agent = None

    for name, job in jobs.items():
        if not isinstance(job, dict):
            continue
        weekday, at = _daily_at(job.get("daily_at"))
        if at is None or (weekday is not None and now.weekday() != weekday) \
                or now.time() < at or done_days.get(name) == today:
            continue
        if not seams.budget_ok(settings) or state["count"] >= max_per_day:
            out["skipped"].append(name)          # the day is not recorded: still due
            continue
        command = job.get("command")
        try:
            timeout_s = float(job.get("timeout_s", 300))
        except (TypeError, ValueError):
            timeout_s = 300
        if isinstance(command, list) and command:
            try:
                code, stdout = seams.run_command(command, timeout_s)
            except Exception as exc:
                code, stdout = f"raised: {exc}", ""
        else:
            code, stdout = "no command configured", ""
        if code != 0:
            done_days[name] = today
            out["failed"].append(name)
            _save(path, state)
            messages.deliver(seams.notify, Message(
                sender=messages.sender_of(settings), category="alert",
                what=f"specialist job {name} failed",
                affects=f"its command exited {code}",
                reply="it retries at its next daily time"))
            tick._log(settings, f"specialist job {name}: command failed ({code})")
            continue
        skip_if = job.get("skip_if")
        if skip_if is not None and (stdout or "").strip() == str(skip_if).strip():
            done_days[name] = today
            out["ran"].append(name)
            _save(path, state)
            continue
        kind = str(job.get("kind") or "research")
        prompt = str(job.get("prompt") or "{output}")
        try:
            if agent is None:
                agent = seams.specialist(settings)
            with _repo_scope(job.get("repo")):
                ok, answer = agent.ask(
                    kind, _lane_text(kind, prompt.format(output=(stdout or "")[-6000:])))
        except Exception as exc:
            ok, answer = False, f"ask raised: {exc}"
        state["count"] += 1                      # even a failed ask spends the slot
        done_days[name] = today
        _save(path, state)
        if not ok:
            out["failed"].append(name)
            messages.deliver(seams.notify, Message(
                sender=messages.sender_of(settings), category="alert",
                what=f"specialist job {name} failed",
                affects=f"the specialist errored: {answer}",
                reply="it retries at its next daily time"))
            tick._log(settings, f"specialist job {name}: specialist failed: {answer}")
            continue
        silent = job.get("silent_reply")
        if silent is not None and (answer or "").strip() == str(silent).strip():
            out["ran"].append(name)
            continue
        lines = [ln for ln in str(answer).splitlines() if ln.strip()]
        messages.deliver(seams.notify, Message(
            sender=messages.sender_of(settings), category="fyi",
            what=f"{name}: {lines[0]}" if lines else f"specialist job {name}",
            affects="\n".join(lines[1:])))
        _job_note(settings, now, name, answer)
        out["ran"].append(name)

    return out


# --- the machine-touching defaults; tests replace this whole namespace ---------


_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def _run_command(command: list, timeout_s: float) -> tuple:
    """Run the job's argv list (never a shell) and return (exit code, stdout)."""
    try:
        r = subprocess.run(command, capture_output=True, text=True, timeout=timeout_s,
                           stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except subprocess.TimeoutExpired:
        return "timeout", ""
    except OSError as exc:
        return f"spawn failed: {exc}", ""
    return r.returncode, r.stdout or ""


def _diagnose(repo, file, log) -> str | None:
    """The queue's own known-cause reading of a run (no model)."""
    try:
        from directive_queue_mcp.runner import diagnose_run
        return diagnose_run(repo, file, log)
    except Exception:
        return None


class _NativeSpecialist:
    """Adapts agentflow_free.client.ask to the plug-in's ask(kind, text) -> (ok, answer)
    contract, so default_seams needs no other change and every existing caller
    (agent.ask("summarize", ...), agent.ask("verify", ...), the scheduled-job kind)
    keeps working unmodified."""

    def __init__(self, settings):
        self._settings = settings

    def ask(self, kind: str, text: str) -> tuple[bool, str]:
        from agentflow_free import client
        from agentflow_loop import doctor
        ok, answer, _meta = client.ask(self._settings.free, text, kind=kind,
                                       settings=self._settings,
                                       read_secret=doctor.read_secret)
        return ok, answer


class _ScrubbedSpecialist:
    """The plug-in door's egress scrub. client.ask is the boundary for the
    native lane, but a configured plug-in's ask(kind, text) may send the same
    text through its own transport - wrap it so free_egress.egress_text runs
    on every ask before the plug-in sees it."""

    def __init__(self, agent, settings):
        self._agent = agent
        self._settings = settings

    def ask(self, kind: str, text: str) -> tuple[bool, str]:
        from agentflow_loop import free_egress
        return self._agent.ask(
            kind, free_egress.egress_text(text, self._settings))


def _resolve_specialist(s):
    if s.specialist:
        return _ScrubbedSpecialist(plugins.build(s.specialist, s), s)  # explicit opt-in always wins (F5)
    if isinstance(getattr(s, "free", None), dict) and s.free.get("providers"):
        return _NativeSpecialist(s)                    # [free] native lane configured, no plug-in set
    return _ScrubbedSpecialist(plugins.build(s.specialist, s), s)      # neither set: unchanged behaviour


def default_seams(settings, now: datetime) -> SimpleNamespace:
    from directive_queue_mcp import runner, scanner

    def directives():
        return [d for d in scanner.scan_workspace(settings.workspace)
                if getattr(d, "repo", None) not in settings.protected]

    def read_tail(path, n=TAIL_CHARS):
        try:
            with open(path, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                handle.seek(max(0, handle.tell() - n))
                return handle.read().decode("utf-8", errors="replace")
        except (OSError, TypeError, ValueError):
            return ""

    def _notify(text, urgent=False, message=None):
        notifier = plugins.build_notifier(settings)
        if message is not None:
            return messages.deliver(notifier.notify, message, urgent=urgent)
        return notifier.notify(text, urgent=urgent)

    return SimpleNamespace(
        specialist=_resolve_specialist,
        budget_ok=lambda s: bool(spend.verdict(spend.current(s), "tobor").get("ok", True)),
        directives=directives, last_runs=runner.last_runs, pid_alive=runner.pid_alive,
        read_tail=read_tail, run_command=_run_command,
        notify=_notify,
        brief=lambda text: brief.append(settings.brief_file, "tobor", text, now),
        diagnose=_diagnose)
