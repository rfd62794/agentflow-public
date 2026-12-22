"""The flow level's judgment sweep: queued Judgment rows get one bounded
Claude answer, then Review/Blocked, the ledger, and mail to the asker."""
import dataclasses
from pathlib import Path

from directive_queue_mcp import config as qconfig, store

from agentflow_loop import accounts, headless, judgment_ledger, judgment_rows
from agentflow_loop.config import REPO_ROOT
from agentflow_loop.pulse_steps import _label, _log

ACTOR = "agentflow-tick"


def _repo_root(path: Path) -> Path:
    """The repo root, whatever docs/directives/ depth the file sits at."""
    from directive_queue_mcp import scanner
    return scanner.repo_root(path)


def _qname(path: Path) -> str:
    """The queue name - 'rebuild/Foo.md' for a subdirectory directive."""
    from directive_queue_mcp import scanner
    return scanner.queue_name(path)


def _move(path: Path, to: str, note: str, *, body=None) -> None:
    """`body` under ## Answer plus a block-only status splice (ADR-003)."""
    cur = store.read_state(path)
    entry = f"{store.now_stamp()} · {ACTOR} · {cur.status or 'none'} → {to} — {note}"
    store.splice_write(
        path, _repo_root(path),
        dataclasses.replace(cur, status=to, log=cur.log + (entry,)), ACTOR,
        body_fn=(lambda t: judgment_rows.apply_answer(t, body)) if body is not None else None)


def _answer(settings, path: Path, repo: str, j, lane: str, *, run, conn, cfg: dict):
    """One headless call: (answer dict | None, turns, seconds, raw text)."""
    seen = []
    _parsed, raw = run(settings.claude_cli, judgment_rows.prompt(j, repo), conn,
                       qconfig.CLAUDE_LANES[lane], _repo_root(path),
                       int(cfg.get("timeout_s") or 600),
                       task=f"judgment:{repo}/{_qname(path)}", ledger=None,
                       env=accounts.child_env(settings),
                       max_turns=int(cfg.get("max_turns") or 30),
                       on_envelope=seen.append, harness="claude")
    envp = seen[-1] if seen else {}
    return (judgment_rows.parse_answer(str(envp.get("result") or "") or raw),
            envp.get("num_turns"),
            round((envp.get("duration_ms") or 0) / 1000, 1), raw)


def judgment_pass(settings, deps, now, notify_fn, seams=None,
                  *, claude_ok: bool = True) -> dict:
    """Answer queued Judgment rows, at most `[judgment] per_hour` a pulse."""
    out, cfg = {"answered": [], "blocked": [], "errors": []}, \
        getattr(settings, "judgment", None) or {}
    if not claude_ok or not getattr(settings, "claude_cli", ""):
        return {"skipped": "no claude lane on this install", **out}
    per_hour, used = int(cfg.get("per_hour") or 6), \
        judgment_ledger.used_in_hour(settings.state_dir, now)
    if used >= per_hour:
        return {"skipped": f"judgment cap {per_hour}/hour used", **out}
    try:
        conn = headless.write_mcp_config(
            Path(settings.state_dir) / "judgment-mcp.json", REPO_ROOT,
            Path(settings.workspace), getattr(settings, "memory_sse", "") or "",
            actor=ACTOR, memory_mcp=getattr(settings, "memory_mcp", "") or "",
            extra_env={"AGENTFLOW_CONFIG": str(getattr(settings, "source", ""))})
        protected = set(settings.protected or ())
        candidates = [d for d in deps.directives()
                      if judgment_rows.is_judgment(getattr(d, "path", None), d)
                      and _label(d) in ("Queued", "Approved")
                      and getattr(d, "repo", "") not in protected]
    except Exception as exc:                                    # noqa: BLE001
        return {"skipped": f"judgment setup failed: {exc}", **out}
    run = getattr(seams, "headless_run", None) or headless.run

    def _mail(to: str, text: str, *, topic: str):
        from agentflow_loop import mailbox_relay
        from directive_queue_mcp import mailbox_client
        block = mailbox_client.config_block()
        return mailbox_relay.send_any(
            mailbox_client.settings(block=block, actor=ACTOR), block, to, text,
            kind="fyi", topic=topic)
    mail = getattr(seams, "mail_send", None) or _mail
    for d in candidates[:per_hour - used]:
        try:
            path, repo = d.path, d.repo
            qname = _qname(path)
            j = judgment_rows.parse(path.read_text(encoding="utf-8"))
            lane = j.lane if j.lane in judgment_rows.LANES else "sonnet"
            answer, turns, seconds, raw = _answer(
                settings, path, repo, j, lane, run=run, conn=conn, cfg=cfg)
            if answer is None:
                outcome = "timeout" if headless.failure_reason(raw) == "timeout" else "error"
                _move(path, "Blocked", f"judgment {outcome}: {(raw or 'no answer')[:220]}")
                option = None
            else:
                chosen = judgment_rows.chosen_option(j, answer)
                _move(path, "Review", f"judgment: {chosen}"[:300],
                      body=judgment_rows.answer_body(j, answer, lane, turns, seconds))
                outcome, option = "answered", int(answer.get("option") or 0)
                try:
                    mail(j.asked_by, f"{answer.get('verdict') or chosen}"
                                     f" - {repo}/docs/directives/{qname}",
                         topic=f"judgment:{path.stem[9:-10]}")
                except Exception as exc:                        # noqa: BLE001
                    _log(settings, f"judgment mail failed: {exc}")
            judgment_ledger.append(settings.state_dir, at=now, repo=repo,
                                   file=qname, lane=lane, asked_by=j.asked_by,
                                   turns=turns, seconds=seconds, outcome=outcome,
                                   chosen_option=option)
            out["blocked" if answer is None else "answered"].append(qname)
        except Exception as exc:                                # noqa: BLE001
            out["errors"].append(f"{getattr(d, 'queue_name', '') or d.path.name}: {exc}")
    return out


def register_steps(registry) -> None:
    registry("judgment_pass", judgment_pass)
