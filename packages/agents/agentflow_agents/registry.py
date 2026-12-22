"""The specialist roster: definitions as data, loaded from defs/*.toml + defs/*.md.

A specialist is a toml row (name, model lane, identity file, output contract,
time budget) plus a markdown identity — OpenClaw's agents/*/IDENTITY.md shape,
carried in the repo so every install shares the same roster from git.

Validation happens at LOAD, not at dispatch: an unknown lane, a missing
identity file or a bad contract name raises RegistryError when load() is
called, so a broken definition can never reach a run.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

DEFS_DIR = Path(__file__).resolve().parent / "defs"

# The lane vocabulary is closed: a definition names a lane the system knows, and
# agentflow.toml's [agents] table maps a model spec onto each lane it supports.
# "cheap" and "strong" are the names the queue's cheap-lane work already uses;
# "deterministic" (tier 0 - a command, no model at all) and "free" (tier 1 - a
# model lane that fails closed unless its spec is a marked free-pool spec) are
# the deterministic-first ladder's lower rungs (2026-09-23 spec).
LANES = ("deterministic", "free", "cheap", "strong")

# The output contracts the runner can enforce. markdown_note is non-empty text;
# verifier_json is one JSON object {verdict: PASS|FLAG, explanation, issues[]}.
# A name not in this list fails at load.
CONTRACTS = ("markdown_note", "verifier_json")

DEFAULT_MAX_MINUTES = 5


class RegistryError(ValueError):
    """A definition that cannot run: unknown name, unknown lane, missing
    identity file, bad contract, or malformed toml."""


@dataclass(frozen=True)
class Definition:
    name: str
    model_lane: str
    identity: str          # the defs/*.md filename from the toml row
    output: str            # a CONTRACTS member
    max_minutes: float
    defs_dir: Path
    command: str = ""      # deterministic lane only: the shell string the runner executes

    @property
    def identity_path(self) -> Path:
        return self.defs_dir / self.identity

    def identity_text(self) -> str:
        return self.identity_path.read_text(encoding="utf-8")

    def prompt(self, task_text: str) -> str:
        """Identity + task as one headless prompt — the whole input a run gets."""
        return f"{self.identity_text()}\n\n---\n\n{task_text}"


def _from_manifest(path: Path, defs_dir: Path) -> Definition:
    """A roster Definition from its catalog AgentSpec (defs/agents/<name>.yaml) and the prompt
    manifest it names (defs/prompts/<prompt>.yaml, whose body_ref is the identity .md) - the
    one definition the catalog, `agentflow capabilities` and the runner all read."""
    from agentflow_agents import specs                  # late: specs imports LANES from here
    try:
        agent = specs.load_manifest(path)
    except specs.ManifestError as exc:
        raise RegistryError(str(exc)) from exc
    if agent.kind != "agent" or agent.name != path.stem:
        raise RegistryError(f"{path.name}: must be an agent manifest named {path.stem!r}")
    if agent.model not in LANES:
        raise RegistryError(f"{path.name}: model {agent.model!r} must be a lane ({list(LANES)})")
    if agent.output not in CONTRACTS:
        raise RegistryError(f"{path.name}: output {agent.output!r} is not a roster contract "
                            f"({list(CONTRACTS)})")
    prompt_path = defs_dir / "prompts" / f"{agent.prompt}.yaml"
    try:
        prompt = specs.load_manifest(prompt_path)
    except specs.ManifestError as exc:
        raise RegistryError(f"{path.name}: prompt {agent.prompt!r}: {exc}") from exc
    identity = (prompt_path.parent / prompt.body_ref).resolve()
    if identity.parent != defs_dir.resolve() or not identity.is_file():
        raise RegistryError(f"{path.name}: prompt {agent.prompt!r} must body_ref an identity "
                            f"file in {defs_dir}")
    return Definition(name=agent.name, model_lane=agent.model, identity=identity.name,
                      output=agent.output,
                      max_minutes=float(agent.loop.max_minutes or DEFAULT_MAX_MINUTES),
                      defs_dir=defs_dir, command=agent.command.strip())


def load(name: str, defs_dir: Path | None = None) -> Definition:
    """Load and validate one definition. RegistryError on anything unusable.

    The shipped roster lives as catalog manifests (defs/agents/<name>.yaml); a defs dir that
    still holds the older <name>.toml row loads exactly as it always did."""
    defs_dir = Path(defs_dir) if defs_dir is not None else DEFS_DIR
    manifest = defs_dir / "agents" / f"{name}.yaml"
    if manifest.is_file():
        return _from_manifest(manifest, defs_dir)
    path = defs_dir / f"{name}.toml"
    if not path.is_file():
        raise RegistryError(f"unknown specialist {name!r} (no {path.name} in {defs_dir})")
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise RegistryError(f"{path.name}: {exc}") from exc
    if not isinstance(raw, dict):
        raise RegistryError(f"{path.name}: not a table")

    def need(key):
        value = raw.get(key)
        if value in (None, ""):
            raise RegistryError(f"{path.name}: {key} is required")
        return value

    if need("name") != path.stem:
        raise RegistryError(f"{path.name}: name {raw['name']!r} does not match the filename")
    lane = need("model_lane")
    if lane not in LANES:
        raise RegistryError(f"{path.name}: unknown model_lane {lane!r}; use one of {list(LANES)}")
    command = str(raw.get("command") or "").strip()
    if lane == "deterministic" and not command:
        raise RegistryError(f"{path.name}: model_lane 'deterministic' needs a command to run")
    if lane != "deterministic" and command:
        raise RegistryError(f"{path.name}: command is only meaningful on the deterministic lane")
    contract = need("output")
    if contract not in CONTRACTS:
        raise RegistryError(f"{path.name}: unknown output {contract!r}; use one of {list(CONTRACTS)}")
    identity = need("identity")
    if Path(str(identity)).name != str(identity):
        raise RegistryError(f"{path.name}: identity must be a file in defs/, not a path")
    if not (defs_dir / str(identity)).is_file():
        raise RegistryError(f"{path.name}: identity file {identity!r} is missing from {defs_dir}")
    try:
        max_minutes = float(raw.get("max_minutes", DEFAULT_MAX_MINUTES))
    except (TypeError, ValueError):
        raise RegistryError(f"{path.name}: max_minutes must be a number")
    if max_minutes <= 0:
        raise RegistryError(f"{path.name}: max_minutes must be positive")
    return Definition(name=str(raw["name"]), model_lane=str(lane), identity=str(identity),
                      output=str(contract), max_minutes=max_minutes, defs_dir=defs_dir,
                      command=command)


def roster_names(defs_dir: Path | None = None) -> list[str]:
    """The roster: agent manifests whose output the runner enforces (builder, checker and the
    other types in defs/agents/ are catalog types, not roster specialists), plus any legacy
    <name>.toml rows."""
    import yaml
    defs_dir = Path(defs_dir) if defs_dir is not None else DEFS_DIR
    names = {p.stem for p in defs_dir.glob("*.toml")}
    for p in (defs_dir / "agents").glob("*.yaml"):
        try:
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            names.add(p.stem)                  # unreadable: load() will say why, loudly
            continue
        if not isinstance(data, dict) or data.get("output") in CONTRACTS:
            names.add(p.stem)
    return sorted(names)


def all(defs_dir: Path | None = None) -> list[Definition]:
    """Every shipped definition, validated. A malformed one fails loudly here."""
    defs_dir = Path(defs_dir) if defs_dir is not None else DEFS_DIR
    return [load(name, defs_dir) for name in roster_names(defs_dir)]
