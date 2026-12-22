"""`agentflow orchestrator-persona`: the leased Sonnet reader over
`agentflow orchestrator-digest` (Orchestrator_Persona_Directive, 2026-10-17).

The digest is the cheap deterministic layer - Devices / Ongoing / Remaining /
Resolved / Attention, NOTHING NEW on a quiet read, exit 2 when anything needs
eyes. This module is the thin model layer that directive left for later: one
scheduled read on a slow cadence, exactly one runner per read, and a model call
only when the digest itself says something needs a human. The rules it pins:

- cadence: `[collective] orchestrator_minutes` (default 60) decides when a read
  is due; every invocation records its attempt in
  <state_dir>/orchestrator-persona.json (tmp + replace), so a failed read paces
  like a good one instead of re-running on every call;
- one runner: the read rides claims.json through leases.locked() - the same
  atomic load-decide-save the entity leases and the controller beat use, no
  second mechanism. A call that finds `orchestrator-persona:digest` live
  yields; the claim is released when the run ends, so a wedged run self-clears
  on TTL and the next cadence still fires;
- the deterministic gate stays deterministic: `orchestrator_digest.digest()`
  runs first. A read with an empty Attention section records and ends - no
  model. A non-empty one is the digest's exit-2: ONE bounded Sonnet pass
  (headless.run, the judgment pass's machinery) turns exactly that section's
  text into at most MAIL_CAP lines, which mailbox_relay.send_any mails to this
  install's robert-claude-<suffix> human actor;
- read + report only, the digest's own boundary: nothing here approves, merges,
  dispatches, requeues, marks Done or writes a queue row. The only writes are
  the persona's state file, the digest's own baseline, the claims.json lease,
  and - behind `[collective] orchestrator_daily_note` (off by default) - one
  docs/notes/ summary a day, committed through queue store.commit_file the way
  daily_report publishes;
- a source that fails is logged and skipped, never retried into a model call:
  a raising digest seam ends the run with `last_outcome` "error: ..."; a failed
  model or mail send is one logged line and the run is over;
- `paused` power mode stops the scheduled read like it stops the levels (a
  manual `--force` read still runs), and the tick's
  own claude budget verdict (pulse_steps.budget.budget_gates) can veto the
  Sonnet pass without failing the read.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import leases
from agentflow_loop.config import REPO_ROOT

STATE_FILE = "orchestrator-persona.json"
MCP_FILE = "orchestrator-persona-mcp.json"
CLAIM_KIND = "orchestrator-persona"
CLAIM_KEY = "digest"
CLAIM = f"{CLAIM_KIND}:{CLAIM_KEY}"

DEFAULT_MINUTES = 60.0        # [collective] orchestrator_minutes
MAIL_CAP = 8                  # "at most a few mailed lines" per Attention run
MODEL_TIMEOUT_S = 300         # one small text pass; never a multi-minute hang
# The lease must outlive one whole read (digest + model pass + mail), not just
# the cadence - a 0-minute cadence would otherwise lease for 1 s.
LEASE_MARGIN_S = 300
MAX_TURNS = 4                 # the pass needs no tools; a tight cap bounds spend
LANE = "sonnet"

PROMPT = """You are the AgentFlow swarm orchestrator persona - a read-only
reporter over `agentflow orchestrator-digest`. Several installs each run their
own sub-swarm; the lines below are the digest's Attention section - the whole
input this pass gets - the only things the deterministic layer flagged as
needing a human.

Write at most {cap} short lines to mail Robert: one line per thing that needs
a human, naming what it is and where. No preamble, no markdown, no headers,
nothing beyond what the input already says. You must not edit files, run
tests, or change any queue or workflow state - this persona reads and reports
only.

Attention section:
{attention}"""


# --- state file --------------------------------------------------------------

def _state_path(settings) -> Path:
    return Path(settings.state_dir) / STATE_FILE


def _load_state(settings) -> dict:
    """{} on a missing or corrupt file - a first run is simply due."""
    try:
        data = json.loads(_state_path(settings).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(settings, state: dict) -> None:
    path = _state_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _naive(dt: datetime) -> datetime:
    return dt.astimezone().replace(tzinfo=None) if dt.tzinfo is not None else dt


def _parse_dt(value) -> datetime | None:
    try:
        return _naive(datetime.fromisoformat(str(value)))
    except (TypeError, ValueError):
        return None


def cadence_minutes(settings) -> float:
    """`[collective] orchestrator_minutes` (default 60): how often one leased
    read may run. 0 or a negative value means every call is due; an unparsable
    value reads as the default - a typo must not wedge the persona or melt the
    loop."""
    cfg = getattr(settings, "collective", None) or {}
    raw = cfg.get("orchestrator_minutes")
    if raw is None:
        return DEFAULT_MINUTES
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return DEFAULT_MINUTES


def _daily_note_enabled(settings) -> bool:
    """`[collective] orchestrator_daily_note` (default off): the optional
    publish variant - one docs/notes/ swarm summary per day per install."""
    cfg = getattr(settings, "collective", None) or {}
    return bool(cfg.get("orchestrator_daily_note"))


# --- the lease: claims.json through leases.locked(), no second mechanism ------

def lease_ttl_s(minutes: float) -> int:
    """The claim's TTL: the cadence, but never shorter than one full read."""
    return int(max(minutes * 60, MODEL_TIMEOUT_S + LEASE_MARGIN_S))


def _claim(state_dir, holder: str, ttl_s) -> tuple[bool, str]:
    """(took, detail) for one `orchestrator-persona:digest` claim. detail names
    the standing holder when a live lease blocks, or the lock/save failure -
    a lease that cannot be proven held must not pretend to be."""
    ttl = leases.clamp_ttl(ttl_s)
    now = time.time()
    try:
        with leases.locked(state_dir, now=now) as held:
            existing = held.get(CLAIM)
            if existing is not None:
                return False, str(existing.get("holder") or "another overseer")
            held[CLAIM] = {"kind": CLAIM_KIND, "key": CLAIM_KEY,
                           "holder": holder, "ttl_s": ttl,
                           "claimed_at": now, "expires_at": now + ttl}
            if not leases.save(state_dir, held):
                return False, "claims save failed"
            return True, ""
    except TimeoutError:
        return False, "claims lock timeout"


def _release(state_dir, holder: str) -> None:
    """Drop the claim when this run still holds it; a missing or foreign entry
    is a no-op, and a claims-lock timeout only delays the TTL's own cleanup."""
    try:
        with leases.locked(state_dir) as held:
            entry = held.get(CLAIM)
            if entry is not None and str(entry.get("holder") or "") == holder:
                del held[CLAIM]
                leases.save(state_dir, held)
    except TimeoutError:
        pass


# --- the machine-touching defaults; tests replace this whole namespace --------

def _power_mode(settings) -> str:
    """The install's power mode; an unreadable one is `normal`, never a stop."""
    try:
        from agentflow_loop import power
        return power.current(settings)
    except Exception:                                               # noqa: BLE001
        return "normal"


def _claude_ok(settings) -> bool:
    """The tick's claude budget verdict; a gate that cannot be read allows the
    call, the budget step's own rule."""
    try:
        from agentflow_loop.pulse_steps import budget
        ok, _devin = budget.budget_gates(settings, datetime.now().astimezone(),
                                         lambda *a, **kw: None)
        return bool(ok)
    except Exception:                                               # noqa: BLE001
        return True


def _log(settings, line: str) -> None:
    try:
        from agentflow_loop import pulse_steps
        pulse_steps._log(settings, f"orchestrator-persona: {line}")
    except Exception:                                               # noqa: BLE001
        pass


def _mail_to() -> str:
    """This install's Robert mailbox: robert-claude-<install suffix>."""
    from directive_queue_mcp import config as dq_config
    return dq_config.human_actor("robert-claude")


def _mail_from() -> str:
    """The persona's sender name, install-scoped like the other actors."""
    from directive_queue_mcp import config as dq_config
    return dq_config.human_actor("orchestrator")


def _send_mail(settings, to: str, text: str):
    """The judgment pass's own route: send_any tries the hub, then the git
    relay; a refusal or a missing route raises and the caller logs it."""
    from agentflow_loop import mailbox_relay
    from directive_queue_mcp import mailbox_client
    block = mailbox_client.config_block()
    return mailbox_relay.send_any(
        mailbox_client.settings(block=block, actor=_mail_from()), block,
        to, text, kind="fyi", topic="orchestrator")


def _sonnet_lines(settings, attention_text: str) -> list[str] | None:
    """The one bounded Sonnet pass over the Attention text; None on any
    failure (a timeout, a CLI that will not start, an empty answer). The
    prompt's whole input is that text - nothing else from the digest or the
    queue is shown to the model."""
    from agentflow_loop import accounts, headless
    from directive_queue_mcp import config as qconfig
    env = {"AGENTFLOW_CONFIG": str(getattr(settings, "source", ""))}
    slug = qconfig.claude_slug_for(LANE, env) or qconfig.CLAUDE_LANES[LANE]
    mcp = Path(settings.state_dir) / MCP_FILE
    mcp.parent.mkdir(parents=True, exist_ok=True)
    mcp.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    seen: list[dict] = []
    parsed, _raw = headless.run(
        settings.claude_cli,
        PROMPT.format(cap=MAIL_CAP, attention=attention_text),
        mcp, slug, REPO_ROOT, MODEL_TIMEOUT_S,
        task="orchestrator-persona", env=accounts.child_env(settings),
        max_turns=MAX_TURNS, on_envelope=seen.append, harness="claude")
    envelope = seen[-1] if seen else {}
    text = str((parsed or {}).get("summary") or envelope.get("result") or "")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()][:MAIL_CAP]
    return lines or None


def _commit(repo_root: Path, path: Path, message: str):
    """Lazy like daily_report._commit: the queue store is imported at call time."""
    from directive_queue_mcp import store
    return store.commit_file(repo_root, path, message)


def default_seams(settings) -> SimpleNamespace:
    """The real reads and writes; a test substitutes the namespace and never
    touches a process, the network or a mailbox. The digest seam writes the
    baseline (write=True): the persona IS the digest's scheduled reader."""
    from agentflow_loop import orchestrator_digest
    return SimpleNamespace(
        clock=lambda: datetime.now(),
        power_mode=lambda: _power_mode(settings),
        digest=lambda: orchestrator_digest.digest(settings, write=True),
        claude_ok=lambda: _claude_ok(settings),
        model=lambda attention_text: _sonnet_lines(settings, attention_text),
        mail_to=_mail_to,
        mail=lambda to, text: _send_mail(settings, to, text),
        notes_dir=lambda: REPO_ROOT / "docs" / "notes",
        commit=_commit,
        log=lambda line: _log(settings, line),
    )


# --- the run -------------------------------------------------------------------

def _log_line(seams, line: str) -> None:
    try:
        seams.log(line)
    except Exception:                                               # noqa: BLE001
        pass


def _record(settings, state: dict, now: datetime, outcome: str) -> None:
    """Stamp the attempt: `last_read` is what paces the cadence, so an errored
    read is recorded like a good one - a broken source must not spin the loop."""
    _save_state(settings, {**state,
                           "last_read": now.isoformat(timespec="seconds"),
                           "last_outcome": outcome})


def _daily_note(settings, seams, result: dict, now: datetime) -> str | None:
    """The opt-in publish half: docs/notes/<date>-orchestrator-<install>.md
    once a day, carrying the digest's own render verbatim."""
    date = now.date().isoformat()
    install = str(getattr(settings, "name", "") or "install")
    try:
        path = Path(seams.notes_dir()) / f"{date}-orchestrator-{install}.md"
        if path.exists():
            return None
        body = "\n".join([
            f"# Orchestrator swarm summary - {date} ({install})", "",
            "Written by `agentflow orchestrator-persona`'s scheduled read; the text",
            "below is `agentflow orchestrator-digest`'s own render for the same run.",
            "", "```", *(result.get("lines") or []), "```", ""])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        committed = seams.commit(REPO_ROOT, path,
                                 f"orchestrator note {date} ({install})")
        return str(path) + (f" committed {committed}" if committed else "")
    except Exception as exc:                                        # noqa: BLE001
        _log_line(seams, f"daily note failed: {exc}")
        return None


def _read_and_report(settings, seams, state: dict, now: datetime, out: dict) -> dict:
    """The held-lease half: digest -> (maybe) one Sonnet pass -> mail."""
    out["ran"] = True
    try:
        result = seams.digest()
    except Exception as exc:                                        # noqa: BLE001
        _record(settings, state, now, f"error: {exc}")
        _log_line(seams, f"digest failed: {exc}")
        out.update(skipped=f"digest failed: {exc}", digest="failed")
        return out
    attention = [str(a) for a in (result.get("attention") or [])]
    out["digest"] = "attention" if attention else "quiet"
    out["attention"] = len(attention)
    if _daily_note_enabled(settings):
        out["note"] = _daily_note(settings, seams, result, now)
    if not attention:
        _record(settings, state, now, "quiet")
        _log_line(seams, "quiet read - no model")
        return out
    # The digest's exit-2: ONE Sonnet pass whose whole input is the Attention
    # section's text; the budget gate can veto it without failing the read.
    try:
        claude_ok = seams.claude_ok()
    except Exception:                                               # noqa: BLE001
        claude_ok = True
    if not claude_ok or not str(getattr(settings, "claude_cli", "") or ""):
        _record(settings, state, now, "attention")
        out["skipped"] = "claude budget gate" if not claude_ok \
            else "no claude cli on this install"
        return out
    try:
        lines = seams.model("\n".join(attention))
    except Exception as exc:                                        # noqa: BLE001
        _record(settings, state, now, "attention")
        _log_line(seams, f"model call failed: {exc}")
        out["skipped"] = f"model failed: {exc}"
        return out
    out["model"] = True
    if not lines:
        _record(settings, state, now, "attention")
        _log_line(seams, "model returned no lines - nothing mailed")
        out["skipped"] = "model returned no lines"
        return out
    out["lines"] = list(lines)
    try:
        to = seams.mail_to()
        seams.mail(to, "\n".join(lines))
    except Exception as exc:                                        # noqa: BLE001
        _record(settings, state, now, "attention")
        _log_line(seams, f"mail failed: {exc}")
        out["skipped"] = f"mail failed: {exc}"
        return out
    _record(settings, state, now, "attention")
    _log_line(seams, f"attention {len(attention)} -> mailed {len(lines)} to {to}")
    out.update(mailed=True, to=to)
    return out


def run_once(settings, seams=None, *, force: bool = False) -> dict:
    """One scheduled read: cadence gate -> lease -> digest -> (maybe) Sonnet ->
    mail. Always returns a dict; `skipped` names why a non-run stopped.
    `force` bypasses the cadence gate (a manual read), never the lease."""
    seams = seams or default_seams(settings)
    out = {"ran": False, "skipped": None, "digest": None, "attention": 0,
           "model": False, "mailed": False, "lines": [], "note": None}
    now = _naive(seams.clock())
    try:
        mode = seams.power_mode()
    except Exception:                                               # noqa: BLE001
        mode = "normal"
    if mode == "paused" and not force:
        out["skipped"] = "power mode paused"
        return out

    state = _load_state(settings)
    minutes = cadence_minutes(settings)
    last = _parse_dt(state.get("last_read"))
    if not force and last is not None \
            and now - last < timedelta(minutes=minutes):
        out["skipped"] = f"not due (orchestrator_minutes {minutes:g})"
        return out

    holder = f"orchestrator-persona:{os.getpid()}"
    took, detail = _claim(settings.state_dir, holder, lease_ttl_s(minutes))
    if not took:
        out["skipped"] = f"lease held ({detail})"
        out["error"] = detail in ("claims save failed", "claims lock timeout")
        return out
    try:
        # Re-read under the lease: a contender that passed the cadence gate
        # while another overseer held the lease would otherwise run a second
        # read the moment that holder recorded its read and released.
        state = _load_state(settings)
        last = _parse_dt(state.get("last_read"))
        if not force and last is not None \
                and now - last < timedelta(minutes=minutes):
            out["skipped"] = f"not due (orchestrator_minutes {minutes:g})"
            return out
        return _read_and_report(settings, seams, state, now, out)
    finally:
        _release(settings.state_dir, holder)


def main(settings, force: bool = False, seams=None) -> int:
    """`agentflow orchestrator-persona [--force]` - one scheduled read. Prints
    the outcome in one line; exit 2 only when something actually failed."""
    out = run_once(settings, seams, force=force)
    if out["skipped"]:
        print(f"orchestrator-persona: {out['skipped']}")
        return 2 if out.get("error") or "failed" in out["skipped"] else 0
    if out["mailed"]:
        print(f"orchestrator-persona: mailed {len(out['lines'])} line(s) "
              f"to {out['to']}")
    else:
        print("orchestrator-persona: quiet read - no model")
    return 0
