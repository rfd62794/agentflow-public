"""One bounded OpenCode Go agent run in an allow-listed worktree.

The default posture is closed: no `[opencode] enabled`, no allow-listed repo, no
allow-listed model, a model absent from the D2 registry, no recorded smoke pass for the
CURRENT permission config, unknown usage, or an unsafe permission order means no process
is ever spawned, and nothing touches the network or the disk before the pure gates pass.

The permission denies are guardrails, not a sandbox: the child runs as the owner's OS
user. See docs/opencode-smoke-test.md for what the smoke gate does and does not prove.
Pure builders live in `opencode_agent_env`, filesystem gates in `opencode_agent_guard`,
the subprocess seam in `opencode_agent_proc`.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from numbers import Real
from pathlib import Path

from agentflow_free.opencode_usage import UsageReading, WINDOW_NAMES, Window, read_usage
from agentflow_loop import ledger, scrub, secrets_cmd
from agentflow_loop.opencode_agent_env import (  # noqa: F401  (re-exported seams)
    KEY_VAR, build_argv, build_env, build_project_config, permission_order_ok,
    redact_key, valid_model)
from agentflow_loop.opencode_agent_guard import (
    SMOKE_REPO, branch_of, cli_refusal, has_foreign_config, registry_verdict,
    resolve_worktree, smoke_recorded)
from agentflow_loop.opencode_agent_proc import default_runner  # noqa: F401

DEFAULT_MODEL = "opencode-go/claude-haiku-5-5"
DEFAULT_MAX_PERCENT = 80
DEFAULT_TIMEOUT_S = 900
MAX_TIMEOUT_S = 3600
PROMPT_FILE_CHARS = 8000
OUTPUT_TAIL_CHARS = 2000

DISABLED = "opencode agent disabled until smoke test recorded"
REPO_REFUSED = "repo not allow-listed for opencode"
MODEL_REFUSED = "model not allow-listed"
MODEL_INVALID = "model name invalid"
USAGE_REFUSED = "usage unknown or at limit"
REGISTRY_REFUSED = "model refused: hosted outside Europe and the United States"
REGISTRY_UNKNOWN = "model not listed as allowed in the opencode registry"
SMOKE_REFUSED = "smoke test not recorded for the current permission config"
PERMISSION_REFUSED = "permission order unsafe"
CONFIG_EXISTS = "worktree already has opencode.json"
CONFIG_FOREIGN = "worktree already has opencode config (opencode.jsonc or .opencode)"
CLI_MISSING = "opencode cli not found"
CLI_UNSAFE = "opencode cli must resolve to a .exe on Windows"
KEY_MISSING = "opencode key not found"
WORKTREE_REFUSED = "not a .worktrees git worktree"
REFUSALS = frozenset({
    DISABLED, REPO_REFUSED, MODEL_REFUSED, MODEL_INVALID, USAGE_REFUSED, REGISTRY_REFUSED,
    REGISTRY_UNKNOWN, SMOKE_REFUSED, PERMISSION_REFUSED, CONFIG_EXISTS, CONFIG_FOREIGN,
    CLI_MISSING, CLI_UNSAFE, KEY_MISSING, WORKTREE_REFUSED})


@dataclass(frozen=True)
class RunResult:
    ok: bool
    reason: str
    model: str
    seconds: float
    percent_before: float | None
    percent_after: float | None
    output_tail: str
    exit_code: int | None
    output_path: str | None = None  # the whole redacted output, under the state dir


def _string_list(value, default: tuple[str, ...]) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return list(default)
    if any(not isinstance(item, str) for item in value):
        return list(default)
    return list(value)


def _number(value, default: float, *, positive: bool = False,
            maximum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        return default
    number = float(value)
    if positive and number <= 0:
        return default
    if maximum is not None and not 0 <= number <= maximum:
        return default
    return number


def normalise_config(raw: dict | None) -> dict:
    """The `[opencode]` table with every wrong type folded back to its safe default."""
    raw = raw if isinstance(raw, dict) else {}
    cli = raw.get("cli", "")
    enabled = raw.get("enabled")
    return {
        "cli": cli.strip() if isinstance(cli, str) else "",
        "allowed_repos": _string_list(raw.get("allowed_repos"), ()),
        "models": _string_list(raw.get("models"), (DEFAULT_MODEL,)),
        "max_percent": _number(raw.get("max_percent"), DEFAULT_MAX_PERCENT,
                               maximum=100),
        "timeout_s": _number(raw.get("timeout_s"), DEFAULT_TIMEOUT_S,
                             positive=True, maximum=MAX_TIMEOUT_S),
        # False (default), True, or the bootstrap mode "smoke" (OpenCodeSmoke repo only).
        "enabled": enabled if isinstance(enabled, bool) or enabled == "smoke" else False,
    }


def config_sha256() -> str:
    """Hash of the permission config the launcher writes; a change re-arms the smoke gate."""
    text = json.dumps(build_project_config(), sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def check_static(repo: str, model: str, cfg: dict) -> str | None:
    """The pure gates (no network, no writes): the first refusal, or None.

    Order: enabled, repo, model, registry, smoke. `enabled = "smoke"` admits only the
    OpenCodeSmoke repo and skips the registry-allow and smoke-record requirements (the
    smoke test is what produces the record) but still honours a refused model.
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    clean = normalise_config(cfg)
    mode = clean["enabled"]
    if not mode:
        return DISABLED
    if mode == "smoke":
        if repo != SMOKE_REPO:
            return REPO_REFUSED
    elif repo not in clean["allowed_repos"]:
        return REPO_REFUSED
    if not valid_model(model):
        return MODEL_INVALID
    if model not in clean["models"]:
        return MODEL_REFUSED
    state_dir = cfg.get("state_dir")
    verdict = registry_verdict(model, state_dir)
    if verdict == "refused":
        return REGISTRY_REFUSED
    if mode == "smoke":
        return None
    if verdict == "unknown":
        return REGISTRY_UNKNOWN
    if not smoke_recorded(state_dir, config_sha256()):
        return SMOKE_REFUSED
    return None


def check_usage(cfg: dict, usage: UsageReading) -> str | None:
    clean = normalise_config(cfg if isinstance(cfg, dict) else {})
    try:
        headroom = usage.has_headroom(clean["max_percent"])
    except Exception:                                                    # noqa: BLE001
        headroom = False
    return None if headroom else USAGE_REFUSED


def check(repo: str, model: str, cfg: dict, usage: UsageReading) -> str | None:
    """The first refusal under the closed gates, or None when the run may proceed."""
    return check_static(repo, model, cfg) or check_usage(cfg, usage)


def _read_secret(path, names) -> str | None:
    for name in names:
        value, _count = secrets_cmd.read_secret_ex(path, name)
        if value:
            return value
    return None


def _key(settings, env=None) -> str | None:
    env = os.environ if env is None else env
    value = (env.get(KEY_VAR) or "").strip()
    if value:
        return value
    path = getattr(settings, "secrets_file", None)
    if not path:
        return None
    try:
        return _read_secret(Path(path), {KEY_VAR})
    except Exception:                                                    # noqa: BLE001
        return None


def _unknown_usage() -> UsageReading:
    return UsageReading({name: Window("unknown", None, None) for name in WINDOW_NAMES})


def _call_usage(usage_fn, settings, now) -> UsageReading:
    """Call the usage seam, supplying production secrets only when its signature accepts them."""
    kwargs = {}
    signature_known = True
    try:
        params = inspect.signature(usage_fn).parameters
        any_kwargs = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
        if any_kwargs or "now" in params:
            kwargs["now"] = now
        if any_kwargs or "read_secret" in params:
            kwargs["read_secret"] = _read_secret
    except (TypeError, ValueError):
        signature_known = False
        kwargs = {"now": now, "read_secret": _read_secret}
    try:
        try:
            reading = usage_fn(settings, **kwargs)
        except TypeError:
            if signature_known:
                raise
            reading = usage_fn(settings)
    except Exception:                                                    # noqa: BLE001
        return _unknown_usage()
    return reading if hasattr(reading, "has_headroom") else _unknown_usage()


def _percent(reading) -> float | None:
    try:
        return reading.worst_percent()
    except Exception:                                                    # noqa: BLE001
        return None


def _needs_prompt_file(prompt: str) -> bool:
    return len(prompt) > PROMPT_FILE_CHARS or prompt.startswith("-")


def _write_prompt_file(prompt: str) -> Path:
    fd, name = tempfile.mkstemp(suffix=".md")
    path = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(prompt)
    except Exception:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _combined_output(completed) -> str:
    stdout = _text(getattr(completed, "stdout", ""))
    stderr = _text(getattr(completed, "stderr", ""))
    if stdout and stderr:
        return stdout + ("\n" if not stdout.endswith("\n") else "") + stderr
    return stdout or stderr


def _scrub_output(text: str, key: str, settings) -> str:
    text = redact_key(text, key)
    scrubbed = scrub.scrub_text(text, secrets_file=getattr(settings, "secrets_file", None))
    return redact_key(scrubbed, key)


def _save_output(settings, repo: str, text: str) -> str | None:
    """Write the redacted output to a new file under `<state_dir>/opencode/runs`, or None."""
    state_dir = getattr(settings, "state_dir", None)
    if not state_dir:
        return None
    try:
        folder = Path(state_dir) / "opencode" / "runs"
        folder.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%S")
        fd, name = tempfile.mkstemp(prefix=f"{stamp}-{repo}-", suffix=".log", dir=folder)
        with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as handle:
            handle.write(text)
    except Exception:                                                    # noqa: BLE001
        return None
    return name


def _result(ok: bool, reason: str, model: str, seconds: float,
            percent_before=None, percent_after=None, output_tail: str = "",
            exit_code=None, output_path=None) -> RunResult:
    return RunResult(ok, reason, str(model or ""), round(seconds, 3),
                     percent_before, percent_after, output_tail, exit_code, output_path)


def _record(settings, repo: str, branch: str, model: str, seconds: float,
            percent_before, percent_after, output_tail: str, ok: bool) -> None:
    entry = {
        "agent": "opencode",
        "task": f"{repo}/{branch}",
        "model": model,
        "seconds": round(seconds, 3),
        "usage_before": percent_before,
        "usage_after": percent_after,
        "cost_basis": "subscription-flat",
        "ok": ok,
        # Length and hash only: the output itself never lands in the ledger.
        "output_len": len(output_tail),
        "output_sha256": hashlib.sha256(output_tail.encode("utf-8")).hexdigest(),
    }
    try:
        ledger.LocalLedger(settings).record(entry)
    except Exception:                                                    # noqa: BLE001
        pass


def _create_config(path: Path, project_config: dict) -> str | None:
    """Create opencode.json exclusively (O_EXCL); a concurrent run loses instead of clobbering."""
    try:
        with open(path, "x", encoding="utf-8") as handle:
            handle.write(json.dumps(project_config, indent=2) + "\n")
    except FileExistsError:
        return CONFIG_EXISTS
    except OSError:
        return "opencode.json write failed"
    return None


def run(settings, repo, worktree, prompt, model=None, *, runner=default_runner,
        usage_fn=read_usage, now=None) -> RunResult:
    """Run exactly one prompt once, after every closed gate passes.

    `repo` may be None: the repo is then the live checkout's name taken from git's own
    worktree metadata. A repo that disagrees with that metadata is refused.
    """
    started = time.monotonic()
    cfg = normalise_config(getattr(settings, "opencode", {}))
    model = str(model or (cfg["models"][0] if cfg["models"] else ""))

    def refuse(reason, **kw):
        return _result(False, reason, model, time.monotonic() - started, **kw)

    if not cfg["enabled"]:
        return refuse(DISABLED)
    found = resolve_worktree(settings, worktree)
    if found is None:
        return refuse(WORKTREE_REFUSED)
    worktree_path, _live, derived, gitdir = found
    if repo and str(repo).lower() != derived.lower():
        return refuse(WORKTREE_REFUSED)
    repo = derived

    state_dir = getattr(settings, "state_dir", None)
    gate_cfg = dict(getattr(settings, "opencode", None) or {})
    gate_cfg["state_dir"] = state_dir
    reason = check_static(repo, model, gate_cfg)
    if reason:
        return refuse(reason)
    # Only now, with every pure gate passed, may usage be fetched (network + cache write).
    usage_before = _call_usage(usage_fn, settings, now)
    percent_before = _percent(usage_before)
    reason = check_usage(gate_cfg, usage_before)
    if reason:
        return refuse(reason, percent_before=percent_before)

    cli = cfg["cli"] or shutil.which("opencode-cli")
    if not cli:
        return refuse(CLI_MISSING, percent_before=percent_before)
    reason = cli_refusal(cli)
    if reason:
        return refuse(reason, percent_before=percent_before)
    key = _key(settings)
    if not key:
        return refuse(KEY_MISSING, percent_before=percent_before)

    project_config = build_project_config()
    if not permission_order_ok(project_config):
        return refuse(PERMISSION_REFUSED, percent_before=percent_before)
    config_path = worktree_path / "opencode.json"
    if has_foreign_config(worktree_path):
        return refuse(CONFIG_FOREIGN, percent_before=percent_before)
    if config_path.exists():
        return refuse(CONFIG_EXISTS, percent_before=percent_before)

    prompt_path = None
    scratch = None
    wrote_config = False
    output = ""
    exit_code = None
    ok = False
    try:
        if _needs_prompt_file(str(prompt)):
            prompt_path = _write_prompt_file(str(prompt))
        scratch = tempfile.mkdtemp(prefix="opencode-scratch-")
        Path(scratch, "gitconfig").write_text("", encoding="utf-8")
        Path(scratch, "gh").mkdir()
    except Exception:                                                    # noqa: BLE001
        reason = "prompt file write failed"
    else:
        reason = None
    try:
        if reason:
            return refuse(reason, percent_before=percent_before)
        argv = build_argv(cli, model, str(prompt), prompt_file=prompt_path)
        env = build_env(os.environ, key, scratch=scratch, config_path=config_path)
        failure = _create_config(config_path, project_config)
        if failure:
            return refuse(failure, percent_before=percent_before)
        wrote_config = True
        launch_started = time.monotonic()
        try:
            completed = runner(argv, env, worktree_path, cfg["timeout_s"])
            output = _scrub_output(_combined_output(completed), key, settings)
            try:
                exit_code = int(getattr(completed, "returncode", None))
            except (TypeError, ValueError):
                exit_code = None
            if exit_code == 0:
                ok, reason = True, "ok"
            elif exit_code is None:
                reason = "runner returned no exit code"
            else:
                reason = f"exit {exit_code}"
        except subprocess.TimeoutExpired as expired:
            output = _scrub_output(_combined_output(expired), key, settings)
            reason = f"timeout after {cfg['timeout_s']:g}s"
        except Exception as exc:                                          # noqa: BLE001
            reason = f"runner error: {type(exc).__name__}"
        seconds = time.monotonic() - launch_started
        output_tail = output[-OUTPUT_TAIL_CHARS:]
        output_path = _save_output(settings, repo, output)

        usage_after = _call_usage(usage_fn, settings, now)
        percent_after = _percent(usage_after)
        _record(settings, repo, branch_of(gitdir), model, seconds,
                percent_before, percent_after, output_tail, ok)
        return _result(ok, reason, model, seconds, percent_before, percent_after,
                       output_tail, exit_code, output_path)
    finally:
        for leftover in (prompt_path,):
            if leftover is not None:
                try:
                    leftover.unlink(missing_ok=True)
                except OSError:
                    pass
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)
        if wrote_config:
            try:
                config_path.unlink(missing_ok=True)
            except OSError:
                pass


def refused(result: RunResult) -> bool:
    """Whether a negative result is a pre-launch refusal rather than a failed run."""
    return (not result.ok) and result.reason in REFUSALS
