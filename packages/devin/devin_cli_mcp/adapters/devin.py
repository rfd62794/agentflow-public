"""Turning harness intent into Devin CLI arguments.

Argument order note: `-p/--print` takes an OPTIONAL inline prompt, so it goes LAST,
after --prompt-file, or the parser can swallow the following flag as the prompt.
Verified by hand against the installed CLI on 2026-09-19.

write_config note: the dispatched config's permissions are built fresh from the
reviewed rule lists below. The user's base config is NOT merged in — a real base
config was found carrying malformed rules saved from interactive "always allow"
clicks, plus Fetch(domain:*), and a headless run must not inherit any of it.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from devin_cli_mcp import config

_log = logging.getLogger(__name__)

ALLOW_RULES = [
    # The prompt's contract: report through the queue's own tools. Without
    # these a harness-dispatched run cannot call set_directive_status and dies
    # a permission death at the very step it exists to perform.
    "mcp__directive-queue__get_directive_status",
    "mcp__directive-queue__set_directive_status",
    "Exec(git status)",
    "Exec(git diff)",
    "Exec(git log)",
    "Exec(git add)",
    "Exec(git commit)",
    "Exec(python -m pytest)",
]
DENY_RULES = [
    "Exec(git push)",
    "Exec(git merge)",
    "Exec(git rebase)",
    "Exec(gh repo create)",
]

_RULE_SHAPE = re.compile(r"^[A-Za-z]+\(.*\)$|^mcp__[A-Za-z0-9_-]+__[A-Za-z0-9_-]+$")


class ConfigError(Exception):
    """The Devin configuration could not be prepared; nothing was launched."""


def build_argv(
    prompt_file: Path,
    devin_config: Path | None,
    model: str | None,
    export_path: Path | None,
    resume_session: str | None = None,
) -> list[str]:
    argv: list[str] = [str(config.DEVIN_CLI_PATH)]
    argv += ["--permission-mode", config.PERMISSION_MODE]
    argv += ["--respect-workspace-trust", "false"]
    if devin_config is not None:
        argv += ["--config", str(devin_config)]
    if model:
        argv += ["--model", model]
    if export_path is not None:
        argv += ["--export", str(export_path)]
    if resume_session:
        argv += ["--resume", resume_session]
    argv += ["--prompt-file", str(prompt_file)]
    argv += ["-p"]
    return argv


def _valid_rules(rules: list[str]) -> list[str]:
    out = []
    for rule in rules:
        if _RULE_SHAPE.match(rule):
            out.append(rule)
        else:
            _log.warning("dropping malformed permission rule %r", rule)
    return out


def write_config(path: Path, worktree: Path) -> Path:
    """Write a run config: base config minus its permissions, plus a clean rule set.

    Only the non-permission keys of the base config are carried over. Permissions
    are composed fresh from ALLOW_RULES/DENY_RULES, plus Write(<worktree>) so the
    agent has a declared writable area and does not invent one outside it.
    """
    base = Path(config.DEVIN_BASE_CONFIG)
    payload: dict = {}
    if base.exists():
        try:
            raw = json.loads(base.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            raise ConfigError(f"Devin base config {base} could not be read: {exc}") from exc
        if not isinstance(raw, dict):
            raise ConfigError(f"Devin base config {base} is not a JSON object")
        payload = {key: value for key, value in raw.items() if key != "permissions"}
    payload["permissions"] = {
        "allow": _valid_rules([*ALLOW_RULES, f"Write({worktree})"]),
        "deny": _valid_rules(list(DENY_RULES)),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path
