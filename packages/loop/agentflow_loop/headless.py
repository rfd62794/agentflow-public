"""Headless fallback: run one trigger with `claude -p` when the resident session isn't picking work up."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import prompts
from agentflow_loop.ledger import usage_from

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

ALLOWED_TOOLS = (
    # Read-only only: a headless review reads the diff. Running a repo's tests would execute
    # code another agent just wrote, unattended, with Robert's rights (security review 2026-09-19).
    "Read", "Grep", "Glob",
    "Bash(git diff *)", "Bash(git log *)", "Bash(git show *)", "Bash(git status *)", "Bash(git rev-parse *)",
    "mcp__directive-queue__get_directive_status", "mcp__directive-queue__list_pending_directives",
    "mcp__rfd-memory__memory_list", "mcp__rfd-memory__memory_recall", "mcp__rfd-memory__memory_get",
)

_TASKS = {
    "review": prompts.text("review-branch"),          # prompt_defs/review-branch.md
    "review-verdict": prompts.text("review-verdict"),   # prompt_defs/review-verdict.md
    "exited": "The agent run for directive {path} (repo {repo}, pid {pid}) exited without reporting. Read its log {log} "
              "and the worktree state and diagnose in one line why it stopped. Set status_change to Blocked with that line.",
    "triage": "Directive {path} (repo {repo}) has no queue status. Read it and enough repo context to suggest an assignee "
              "(claude, devin, tobor or robert) with a one-line reason. Set status_change to Queued with assigned_to.",
    "memory": "Tidy the shared RFD Memory: list recent entries, find duplicates and stale entries, and propose (do not "
              "perform) deletions and consolidations in details_md.",
    "question": "Robert asked, via {channel}: {question} -- Answer concisely in details_md.",
    "audit": "Look at repo {repo} for one specific, well-scoped improvement worth a directive - a bug, "
             "a missing test for real behavior, a stale/broken dependency, a genuine correctness or "
             "safety issue. Read enough of the repo to be sure it is real, not speculative. If you find "
             "one: write it as a proper directive in {repo}/docs/directives/ following this workspace's "
             "template (see any existing directive in that repo, or Agents/templates/directive.template.md "
             "if the repo has none), status Draft, and say in status_change.note what you found and why. "
             "If you find nothing worth a directive, say so in details_md and set status_change to null - "
             "do not force one to exist.",
}
_CONTRACT = prompts.text("headless-contract")         # prompt_defs/headless-contract.md


class _Prompt(str):
    """build_prompt()'s return: a plain str that still remembers its trigger, so
    run() can hand an "exited" death to the death classifier before spending a
    model call. Every other kind and every plain-str prompt behaves exactly as
    before - the text itself is what subprocess.run receives."""

    def __new__(cls, text: str, trigger: dict):
        obj = super().__new__(cls, text)
        obj.trigger = trigger
        return obj


def build_prompt(trigger: dict) -> str:
    fields = {k: trigger.get(k) or "-" for k in ("repo", "path", "branch", "pid", "log", "question",
                                                 "workdir", "sha", "integrity")}
    fields["base"] = trigger.get("base_branch") or "its default branch"
    # Telegram triggers never set this field, so the default keeps their prompt byte-identical
    # to before Slack existed. A channel-aware trigger (e.g. Slack) sets it explicitly.
    fields["channel"] = trigger.get("channel") or "Tobor on Telegram"
    task = _TASKS[trigger["kind"]].format(**fields)
    return _Prompt(" ".join(f"{task} {_CONTRACT}".split()), trigger)


def write_mcp_config(path: Path, queue_repo: Path, workspace: Path, memory_sse: str, actor: str = "claude-heartbeat",
                     extra_env: dict | None = None, memory_mcp: str = "") -> Path:
    """MCP servers for one headless run. `queue_repo` is the folder whose .venv runs the queue.

    RFD Memory is included when either URL is set (the Tower B has no memory
    service, and a server that cannot connect is noise in every run). With
    `memory_mcp` set, `rfd-memory` registers over Streamable HTTP - the shape
    SSE-only clients cannot speak - and `memory_sse` demotes to a parallel
    `rfd-memory-sse` entry, so a client that prefers either transport finds one.
    Without `memory_mcp` the SSE entry keeps the `rfd-memory` name exactly as
    every config written before /mcp existed.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    servers = {
        "directive-queue": {
            "command": str(queue_repo / ".venv" / "Scripts" / "python.exe"),
            "args": ["-m", "directive_queue_mcp.server"],
            "env": {"DQ_ACTOR": actor, "WORKSPACE_ROOT": str(workspace), **(extra_env or {})},
        },
    }
    if memory_mcp:
        servers["rfd-memory"] = {"type": "http", "url": memory_mcp}
        if memory_sse:
            servers["rfd-memory-sse"] = {"type": "sse", "url": memory_sse}
    elif memory_sse:
        servers["rfd-memory"] = {"type": "sse", "url": memory_sse}
    payload = {"mcpServers": servers}
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def _is_claude(cli: str) -> bool:
    """Is this cli a Claude one? `--max-turns` is a Claude flag - a launcher that
    is not claude (a devin/aider headless) gets the cap reported, not passed."""
    return Path(str(cli)).stem.lower().startswith("claude")


def build_command(cli: str, prompt: str, mcp_path: Path, model: str,
                  *, max_turns: int | None = None, harness: str = "claude") -> list[str]:
    if harness == "devin":
        # `devin -p` prints plain text to stdout - no JSON envelope, so the
        # fenced-json contract survives in the text itself and parse_result
        # finds it there. `--permission-mode auto` auto-approves read-only
        # tools only: for the review roles that IS the guardrail - anything
        # write-shaped (or simply unlisted) needs a confirmation a headless
        # run cannot give, so it is refused outright. `mcp_path` here carries
        # the run's scoped devin config (--config), not a claude --mcp-config.
        return [cli, "-p", prompt, "--permission-mode", "auto",
                "--respect-workspace-trust", "false",
                "--config", str(mcp_path), "--model", model]
    # --output-format json is what makes the cost knowable: the envelope carries
    # total_cost_usd and a token breakdown, and nothing in OpenClaw's gateway log sees a
    # `claude -p` at all. The fenced-json contract then lives inside the envelope's `result`.
    cmd = [cli, "-p", prompt, "--model", model, "--output-format", "json",
           "--mcp-config", str(mcp_path), "--strict-mcp-config",
           "--allowedTools", *ALLOWED_TOOLS]
    if max_turns is not None and _is_claude(cli):
        cmd += ["--max-turns", str(int(max_turns))]
    return cmd


def register_session(state_dir, envelope: dict | None, *, parent, kind: str = "",
                     model: str = "", install: str = "") -> None:
    """Best-effort agents.jsonl record keyed by the run's transcript session id.

    A `claude -p` run writes a FLAT transcript - no subagents/ parent link - so
    its parentage exists only here: the spawn record joins the ledger's
    (agentflow_budget.context) parent -> children view and `tokens_by_work`.
    `parent` is a directive_queue_mcp.ids.Agent (ids.current of the launcher,
    propagated through ids.child_env). A bad record never eats the run.
    """
    try:
        from directive_queue_mcp import ids
        session = str((envelope or {}).get("session_id") or "")
        if not session or state_dir is None or parent is None:
            return
        ids.record_spawn(state_dir, ids.Agent(
            id=session, parent_id=parent.id,
            work_id=parent.work_id, actor=parent.actor),
            kind=kind, model=model, install=install)
    except Exception:                                            # noqa: BLE001
        pass


def child_env(base: dict | None = None) -> dict:
    """The environment for `claude -p`, without any API-key auth source.

    Robert's ANTHROPIC_API_KEY is set at User scope, so every scheduled task inherits
    it. The CLI prefers it over his Max login and the key's account has no credit, so
    on 2026-09-20 every headless run died in six seconds with "Credit balance is too
    low" while the same command run interactively (where the key is absent from the
    process env) succeeded. Dropping it here is deliberately narrow: the User-scope
    variable is left alone for whatever else legitimately uses it.

    The browser no-op rides along too (Chrome_Watchdog 2026-10-11): a headless
    claude/devin's own children must not reach webbrowser.open with a real
    browser behind it.
    """
    env = dict(os.environ if base is None else base)
    for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        env.pop(key, None)
    try:
        from directive_queue_mcp import runner
        env.update(runner.NO_BROWSER_ENV)
    except Exception:                                                    # noqa: BLE001
        pass                                # no queue package: env is still usable
    return env


_REASONS = (
    ("auth", ("credit balance is too low", "invalid api key", "authentication_error", "please run /login")),
    ("timeout", ("timed out after",)),
    ("cli-missing", ("could not start",)),
    ("usage-limit", ("usage limit reached", "rate limit")),
)


def failure_reason(raw: str) -> str:
    """Why a run produced no result. "unparsed" is only for output that really had no JSON.

    A single outcome word for every failure is what let a day of auth failures look
    like a formatting problem. The raw text is already saved; this puts the cause in
    the log line and the Telegram message too.
    """
    low = (raw or "").lower()
    for reason, markers in _REASONS:
        if any(marker in low for marker in markers):
            return reason
    return "unparsed"


def parse_result(text: str) -> dict | None:
    text = text or ""
    # Find the LAST occurrence of "```json"
    idx = text.rfind("```json")
    if idx == -1:
        return None
    # Start from just after "```json"
    start = idx + len("```json")
    # Skip whitespace
    while start < len(text) and text[start] in " \t\n\r":
        start += 1
    # Decode one JSON value using raw_decode
    try:
        data, _ = json.JSONDecoder().raw_decode(text, start)
    except (json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) and "summary" in data else None


def run(cli: str, prompt: str, mcp_path: Path, model: str, cwd: Path, timeout: int,
        task: str | None = None, *, ledger=None, env: dict | None = None,
        max_turns: int | None = None, on_envelope=None, harness: str = "claude") -> tuple[dict | None, str]:
    """Run one headless review. Also reports the call's real cost into `ledger` (a UsageLedger).

    `env` is the child environment the caller built (AgentFlow passes accounts.child_env);
    without it the module's own child_env() is used. `max_turns` is the context cap from
    context.subagent_turns: a Claude cli gets it as --max-turns; another launcher takes no
    such flag, so its cap is reported in `raw` instead. `on_envelope`, when given, receives
    the parsed JSON envelope (its session_id is what agents.jsonl registers).

    A timeout or a CLI that will not start reports nothing: no model call happened, and
    recording usage for it would inflate the ledger with traffic never sent.

    A death the classifier recognises costs no model call at all: an "exited"
    trigger is classified from its log tail and worktree facts, its policy
    applied here, and the death recorded - the model path only runs for a death
    nothing recognises (death_classifier.py, Death_Classifier_Policy_Directive).
    """
    trigger = getattr(prompt, "trigger", None)
    exited = isinstance(trigger, dict) and trigger.get("kind") == "exited"
    death_inputs = _death_inputs(trigger) if exited else None
    if death_inputs is not None:
        try:
            handled = _classified_death(trigger, *death_inputs)
        except Exception:
            # A broken classifier must not eat the fallback - the run is already dead.
            handled = None
        if handled is not None:
            return handled
    # On Windows, `claude` is a .cmd/.ps1 shim: subprocess.run(["claude", ...]) without shell=True
    # or PATHEXT resolution raises WinError 2 even though the same bare name resolves fine in an
    # interactive shell. shutil.which does that resolution the way an interactive shell would
    # (confirmed on the Tower B, 2026-09-21: every scheduled-task tick failed "cli-missing"
    # this way, while the identical command worked run by hand).
    resolved_cli = shutil.which(cli) or cli
    try:
        result = subprocess.run(
            build_command(resolved_cli, prompt, mcp_path, model, max_turns=max_turns,
                          harness=harness),
            cwd=str(cwd), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, creationflags=_NO_WINDOW, stdin=subprocess.DEVNULL,
            env=env if env is not None else child_env(),
        )
    except subprocess.TimeoutExpired:
        return None, f"timed out after {timeout}s"
    except OSError as exc:
        return None, f"could not start {cli}: {exc}"

    raw = (result.stdout or "") + (result.stderr or "")
    if max_turns is not None and not _is_claude(resolved_cli):
        raw += (f"\ncontext cap {int(max_turns)} turns reported only - "
                f"{Path(str(resolved_cli)).name} takes no --max-turns")
    envelope = _envelope(result.stdout)
    if envelope is not None:
        if on_envelope is not None:
            try:
                on_envelope(envelope)
            except Exception:                                        # noqa: BLE001
                pass                   # a broken registry seam never eats the run
        if ledger is not None:
            ledger.record(usage_from(envelope, task=task or "review"))
        # The contract the prompt asked for is inside the envelope's `result` text.
        parsed = parse_result(str(envelope.get("result") or ""))
    else:
        # A hard failure (bad auth, a refused tool) prints plain text rather than an envelope, so
        # the raw output still has to reach failure_reason - that is how the dead API key of
        # 2026-09-20 was finally identified.
        parsed = parse_result(result.stdout)
    if exited and isinstance(parsed, dict):
        _record_unknown(trigger, parsed, death_inputs)
    return parsed, raw

from agentflow_loop.headless_death import _apply_death_action, _classified_death,     _death_dir, _death_inputs, _envelope, _exit_extra, _log_tail,     _record_unknown, _repo_root, _requeue, _requeues_used, _salvage,     _set_status, _sibling_assignee, _worktree_dir, _worktree_facts,     _default_branch_of, _directive_state
