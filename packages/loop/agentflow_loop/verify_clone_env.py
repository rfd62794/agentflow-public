"""The verify clone's settings seed (the ~338 env-suspect failures of 2026-10-10).

A verify suite runs in a throwaway worktree - effectively a clone of the repo -
which never has the gitignored agentflow.toml the live checkout has. Without one
the tests that resolve settings put install.state_dir inside the clone and trip
config's `install.state_dir must be outside` guard: the Tower A's verify
clones failed ~338 tests on every base while the same install's live checkout,
whose toml points state_dir outside the repo, ran green.

env_for_clone() writes a minimal toml under the install's own state_dir - never
inside the clone - carrying only the sections a settings load needs: [install]
with state_dir repointed at a per-(repo, sha) directory under it (created,
empty), plus [approvers], [accounts.*] and [repos] when the install's toml has
them. Everything else - [mailbox] hub URLs, [dispatch] lanes - stays out on
purpose: a suite must never act on them. The install's models catalog
snapshot is copied into the generated state dir too - the docs tier's
lint_scope vetoes a `Model` row it cannot check against it. The returned env
is base_env plus AGENTFLOW_CONFIG at that toml; AgentFlow's own suite also gets
--basetemp=<generated state dir>/pytest in PYTEST_ADDOPTS when the base env pins
none, so tmp_path lands outside the clone too.
"""

from __future__ import annotations

import json
import os
import tomllib
from pathlib import Path


def _scalar(value) -> str:
    """One TOML value: strings as basic strings (JSON escaping is valid TOML),
    bools/numbers bare, lists and inline tables recursively."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, dict):
        return "{" + ", ".join(f"{k} = {_scalar(v)}" for k, v in value.items()) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_scalar(v) for v in value) + "]"
    return json.dumps(str(value))


def _seed_toml(raw: dict, settings, state_dir: Path) -> str:
    """The minimal document: [install] from the install's own toml with
    state_dir repointed at `state_dir`, then [approvers]/[repos]/[accounts.*]
    verbatim when present - the tables a config.load() reads - and nothing else,
    so defaults apply to every section a test does not need."""
    install = dict(raw.get("install") or {})
    install["name"] = install.get("name") or getattr(settings, "name", "verify-clone")
    install["workspace"] = str(install.get("workspace")
                               or getattr(settings, "workspace", ""))
    install["state_dir"] = str(state_dir)
    sections = [("install", install)]
    for name in ("approvers", "repos"):
        if isinstance(raw.get(name), dict):
            sections.append((name, raw[name]))
    lines = []
    for name, table in sections:
        lines.append(f"[{name}]")
        lines += [f"{k} = {_scalar(v)}" for k, v in table.items()]
        lines.append("")
    for name, sub in sorted((raw.get("accounts") or {}).items()):
        if isinstance(sub, dict):
            lines.append(f"[accounts.{name}]")
            lines += [f"{k} = {_scalar(v)}" for k, v in sub.items()]
            lines.append("")
    return "\n".join(lines)


def _seed_models_catalog(state_root: Path, state_dir: Path) -> None:
    """Copy the install's models catalog snapshot into the generated state dir.

    ``<state_dir>/models/models_catalog.json`` is the only input
    ``directive_queue_mcp.config.model_slugs()`` reads, and the docs tier's
    lint_scope vetoes any directive `Model` row it cannot check - without the
    seed every docs verify of a Model-carrying directive fails closed on
    "no models catalog snapshot" (PR #1080, 2026-11-15). Read-only reference
    data, same posture as the toml seed; a missing or unreadable source is a
    no-op, never a failed env."""
    src = Path(state_root) / "models" / "models_catalog.json"
    try:
        if not src.is_file():
            return
        dst = state_dir / "models" / "models_catalog.json"
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(src.read_bytes())
    except OSError:
        pass


def _source_raw(settings) -> dict:
    """The install's parsed toml, or {} when settings carries no readable
    source - the seed then holds the synthesized [install] alone."""
    source = getattr(settings, "source", None)
    if not source:
        return {}
    try:
        return tomllib.loads(Path(source).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def env_for_clone(settings, clone_root: Path, *, repo: str, sha: str,
                  base_env: dict = None) -> dict:
    """The subprocess env for a verify suite run in a clone: base_env plus
    AGENTFLOW_CONFIG at <state_dir>/verify/env/<repo>-<sha[:12]>.toml - the
    generated minimal toml whose [install] state_dir is the created, empty
    <state_dir>/verify/state/<repo>-<sha[:12]>, a path that never derives from
    clone_root. A repo other than AgentFlow's gets the env unchanged except
    AGENTFLOW_CONFIG (harmless - its suite never loads agentflow.toml); for
    AgentFlow, PYTEST_ADDOPTS gains --basetemp=<that state dir>/pytest unless
    the base env already sets one.

    Pure given settings and base_env: the only I/O is the toml write and the
    mkdirs. No settings (a bare clone, an unconfigured install) or a failed
    write returns base_env unchanged - never a config pointing at a file that
    is not there."""
    env = dict(os.environ if base_env is None else base_env)
    state_root = getattr(settings, "state_dir", None)
    if state_root is None:
        return env
    key = f"{repo}-{str(sha)[:12]}"
    state_dir = Path(state_root) / "verify" / "state" / key
    toml_path = Path(state_root) / "verify" / "env" / f"{key}.toml"
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        toml_path.parent.mkdir(parents=True, exist_ok=True)
        toml_path.write_text(_seed_toml(_source_raw(settings), settings, state_dir),
                             encoding="utf-8")
        _seed_models_catalog(state_root, state_dir)
    except OSError:
        return env
    env["AGENTFLOW_CONFIG"] = str(toml_path)
    if repo == "AgentFlow" and not str(env.get("PYTEST_ADDOPTS") or "").strip():
        env["PYTEST_ADDOPTS"] = f"--basetemp={(state_dir / 'pytest').as_posix()}"
    return env
