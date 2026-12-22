"""Run one specialist: identity + task into a single headless model call.

`call_model` is the seam: run() takes a callable (prompt -> answer text) and
knows nothing about transports. Tests pass a fake; production wiring
(call_model_for) resolves the definition's lane through the install's
[agents] table and calls the repo's existing client, `claude -p` — the same
binary and env handling agentflow_loop.headless uses, with no MCP servers and
no tool grants, so the lane cannot reach a tool.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Callable

from agentflow_agents.registry import Definition
from agentflow_loop import procs

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


class RunnerError(Exception):
    """The specialist could not produce a usable answer."""


def run(definition: Definition, task_text: str, *,
        call_model: Callable[[str], str] | None = None,
        cwd: Path | None = None,
        retry_contract: Callable[[Definition, str, Callable[[str], str]], str] | None = None,
        ) -> str:
    """One specialist run, contract-enforced. Returns the note text.

    A `deterministic` def runs its `command` and takes stdout - no model
    client is touched, so a `call_model` that would raise is never called.
    Every other lane makes one headless call through `call_model`.

    markdown_note: non-empty text, nothing more — the callable returns a
    string, there is no tool surface anywhere on this path.

    verifier_json: one JSON object {verdict: PASS|FLAG, explanation, issues[]};
    the note is the verdict rendered as text — verdict line, explanation, then
    the issues as bullets — so a FLAG is greppable and a human can read it.

    retry_contract: an optional seam (agentflow_agents.contract_retry) that
    takes (definition, prompt, call_model) and returns the validated note,
    re-asking the same callable when an answer breaks the contract. None -
    the default - is the single call above. A deterministic def never uses it.
    """
    if definition.model_lane == "deterministic":
        answer = _command_output(definition, cwd)
    else:
        if call_model is None:
            raise RunnerError(f"{definition.name}: model lane {definition.model_lane!r} needs a call_model")
        if retry_contract is not None and definition.output in ("markdown_note", "verifier_json"):
            return retry_contract(definition, definition.prompt(task_text), call_model)
        answer = call_model(definition.prompt(task_text))
    if definition.output == "markdown_note":
        text = (answer or "").strip()
        if not text:
            raise RunnerError("markdown_note produced empty output")
        return text
    if definition.output == "verifier_json":
        return _verdict_note(answer or "")
    raise RunnerError(f"no runner for output contract {definition.output!r}")


def _verdict_note(answer: str) -> str:
    """Validate a verifier answer and render it as the note's body text."""
    data = _json_object(answer)
    if data is None:
        raise RunnerError("verifier_json produced no JSON object")
    verdict = str(data.get("verdict") or "").strip().upper()
    if verdict not in ("PASS", "FLAG"):
        raise RunnerError(f"verifier_json verdict must be PASS or FLAG, got {data.get('verdict')!r}")
    explanation = str(data.get("explanation") or "").strip()
    if not explanation:
        raise RunnerError("verifier_json requires a non-empty explanation")
    issues = data.get("issues", [])
    if not isinstance(issues, list):
        raise RunnerError("verifier_json issues must be a list")
    lines = [verdict, "", explanation]
    for issue in issues:
        lines.append(f"- {issue}")
    return "\n".join(lines)


def _json_object(text: str) -> dict | None:
    """The first decodable JSON object in `text` — cheap models wrap the answer
    in prose or a code fence, so scan rather than demand the whole body parse.
    Same raw_decode walk as _envelope, minus the envelope-key check."""
    start = text.find("{")
    while start != -1:
        try:
            data, _ = json.JSONDecoder().raw_decode(text, start)
        except (json.JSONDecodeError, ValueError):
            start = text.find("{", start + 1)
            continue
        if isinstance(data, dict):
            return data
        start = text.find("{", start + 1)
    return None


def _command_output(definition: Definition, cwd: Path | None) -> str:
    """The deterministic lane's whole job: run the def's shell command with
    `max_minutes` as its timeout and hand back stdout. A non-zero exit or a
    timeout is the same failure surface as a dead model call.

    Timeout kills the whole process tree (agentflow_loop.procs.run_killing_tree),
    not just the shell - the same fix as agentflow_loop.precheck (2026-09-26)."""
    timeout_s = definition.max_minutes * 60
    try:
        code, out = procs.run_killing_tree(
            definition.command, cwd=str(cwd) if cwd else None, timeout=timeout_s)
    except OSError as exc:
        raise RunnerError(f"could not start command: {exc}")
    if code == "timeout":
        raise RunnerError(f"command timed out after {timeout_s:g}s: {out}")
    if code != 0:
        tail = out.strip()[-300:]
        raise RunnerError(f"command exited {code}: {tail or 'no output'}")
    return out


def lane_spec(settings, lane: str) -> str | None:
    """The model spec an install maps onto `lane` ([agents] in agentflow.toml),
    or None — absent lane config means specialists are disabled, fail closed."""
    agents = getattr(settings, "agents", None) or {}
    spec = agents.get(lane)
    return str(spec) if spec else None


def agents_harness(settings) -> str:
    """Which CLI the specialist lanes run through: `[agents] harness` in
    agentflow.toml, "claude" (the default) or "devin". Anything else is a
    RunnerError - a typo must not silently pick a harness."""
    harness = str((getattr(settings, "agents", None) or {}).get("harness") or "claude").lower()
    if harness not in ("claude", "devin"):
        raise RunnerError(f"[agents] harness {harness!r} is not 'claude' or 'devin'")
    return harness


def free_specs(settings) -> frozenset:
    """The spec strings an install marks as free-pool: `[agents] free_pools` in
    agentflow.toml. A config convention, not a probe — membership in this set is
    what makes a spec legal for the `free` lane."""
    marked = (getattr(settings, "agents", None) or {}).get("free_pools") or []
    if isinstance(marked, str):
        marked = [marked]
    return frozenset(str(spec) for spec in marked)


def call_model_for(settings, definition: Definition) -> Callable[[str], str]:
    """The production callable for a definition's lane.

    Fails closed when the lane is unconfigured; reuses `claude -p
    --output-format json` (agentflow_loop.headless's client and env handling).
    `deterministic` has no model client at all, and `free` refuses any spec the
    install did not mark as free-pool — a paid model on that lane is the exact
    spend the lane exists to prevent (T2: free pools only).
    """
    if definition.model_lane == "deterministic":
        raise RunnerError(f"{definition.name}: the deterministic lane has no model to resolve")
    if definition.model_lane == "free" and (getattr(settings, "free", None) or {}).get("providers"):
        # The native free lane: agentflow_free.client.ask through the loop's
        # adapter - scrubbed at the boundary, one ask per call, advisory only.
        from agentflow_loop import free_persona_call
        return free_persona_call.call_for(settings, kind=definition.name)
    if agents_harness(settings) == "devin":
        # `devin -p` under the read-only role config; its model comes from the
        # install's [dispatch] lanes, so no [agents] lane entry is needed.
        from agentflow_agents import devin_call
        return devin_call.devin_call(settings, timeout_s=definition.max_minutes * 60)
    spec = lane_spec(settings, definition.model_lane)
    if spec is None:
        raise RunnerError(
            f"lane {definition.model_lane!r} is not configured ([agents] in agentflow.toml); "
            "specialists are disabled")
    if definition.model_lane == "free" and spec not in free_specs(settings):
        raise RunnerError(
            f"lane 'free' resolved to {spec!r}, which no [agents] free_pools entry marks "
            "as free-pool; specialists are disabled")
    refused = _lane_refusal(settings, spec, definition.model_lane)
    if refused:
        raise RunnerError(
            f"lane {definition.model_lane!r} resolved to {spec!r}, which {refused}; "
            "specialists are disabled")
    return spec_call(settings, spec, timeout_s=definition.max_minutes * 60)


def _lane_refusal(settings, spec: str, lane: str) -> str | None:
    """The model registry's verdict on `spec` for `lane` (quarantined, wrong
    lane, probe-bad or probe-absent on the cheap lane) — the quarantine feed
    into lane resolution. A spec the registry does not ship gets no shipped
    opinion; a probe file under state_dir speaks for any spec it names."""
    from agentflow_models import registry as model_registry
    return model_registry.refusal(spec, lane, getattr(settings, "state_dir", None))


def spec_call(settings, spec: str, *, timeout_s: float) -> Callable[[str], str]:
    """`claude -p` for one resolved spec string — the model client the
    specialist lanes and the compat probe share (same argv, env handling and
    envelope parsing). --max-turns is the context cap (context.subagent_turns);
    the transcript's session id registers in agents.jsonl so the context
    ledger's parent -> children join sees the specialist under its caller.

    A spec the install marks free-pool gets its prompt scrubbed here, at the
    sink: `claude -p` never crosses client.ask, and a specialist prompt's
    log-tail text can carry a token. Pinning the scrub inside call() covers
    every caller of the sink, not just the known call sites."""
    cli = getattr(settings, "claude_cli", "claude") or "claude"
    try:
        from agentflow_loop import context as ctx_mod
        turns = ctx_mod.subagent_turns(settings, model=spec)
    except Exception:
        turns = None
    free_pool = spec in free_specs(settings)

    def call(prompt: str) -> str:
        # No --mcp-config and no --allowedTools: nothing is pre-granted, so a
        # tool call would need a confirmation a headless run cannot answer.
        if free_pool:
            from agentflow_loop import free_egress
            prompt = free_egress.egress_text(prompt, settings)
        resolved = shutil.which(cli) or cli
        argv = [resolved, "-p", prompt, "--model", spec, "--output-format", "json"]
        if turns is not None:
            argv += ["--max-turns", str(turns)]
        parent = None
        try:
            from agentflow_loop import headless
            env = headless.child_env()
            try:
                from directive_queue_mcp import ids
                parent = ids.current(env, actor="specialist")
                env.update(ids.child_env(parent, actor="specialist"))
            except Exception:
                parent = None
        except Exception:
            env = None
        try:
            result = subprocess.run(argv, capture_output=True, text=True,
                                    encoding="utf-8", errors="replace", timeout=timeout_s,
                                    creationflags=_NO_WINDOW, stdin=subprocess.DEVNULL, env=env)
        except subprocess.TimeoutExpired:
            raise RunnerError(f"model call timed out after {timeout_s:g}s")
        except OSError as exc:
            raise RunnerError(f"could not start {cli}: {exc}")
        envelope = _envelope(result.stdout or "")
        if envelope is None:
            tail = ((result.stdout or "") + (result.stderr or "")).strip()[-300:]
            raise RunnerError(f"model call produced no result: {tail or 'no output'}")
        try:
            from agentflow_loop import headless as _hl
            _hl.register_session(getattr(settings, "state_dir", None), envelope,
                                 parent=parent, kind="specialist", model=spec,
                                 install=str(getattr(settings, "name", "") or ""))
        except Exception:
            pass
        return str(envelope.get("result") or "")

    return call


def _envelope(text: str) -> dict | None:
    """The `claude --output-format json` envelope, or None for plain text.
    Same scan as agentflow_loop.headless._envelope."""
    start = text.find("{")
    while start != -1:
        try:
            data, _ = json.JSONDecoder().raw_decode(text, start)
        except (json.JSONDecodeError, ValueError):
            start = text.find("{", start + 1)
            continue
        if isinstance(data, dict) and "result" in data and "session_id" in data:
            return data
        start = text.find("{", start + 1)
    return None
