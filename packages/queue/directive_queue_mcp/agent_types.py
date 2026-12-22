"""Dispatch by agent type: a directive names the KIND of agent that builds it, not only who.

docs/directives/Dispatch_By_Agent_Type_Directive.md (agent-types spec, 2026-09-24). A directive's
queue block may carry two hand-written rows, carried forward like `Model`:

    | Agent type | reviewer |       an AgentSpec in the capability catalog
    | Persona    | claude-cloud |   a PersonaSpec in the catalog

At the launch choke point (service._dispatch) the type is composed through the catalog
(agentflow_agents.catalog.resolve) and its `needs` preflighted against this install:

- **No row -> the type's declared persona, if it resolves** (2026-09-25: personas enter
  immediate use, Robert). The type defaults from the assignee (claude/devin -> builder);
  when that type's manifest names a `persona:` that resolves in the catalog, its text is
  prepended to the prompt. Every failure on this path - no catalog, no such type, no such
  persona - degrades to today's dispatch exactly: an unmarked directive never holds on a
  persona problem, and the type prompt itself stays out (explicit rows only).
- **An explicit row that cannot run is a hold, never a kill**: unknown type or persona, a
  missing prompt/model/tool, an unmet need, or a type that is a command rather than a
  dispatch (the checker is `agentflow verify`). The directive keeps its status; the reason
  names what is missing.
- **An explicit row that resolves** puts the type's prompt (and the effective persona's) ahead
  of the directive prompt, so the run knows what it is and what it hands back. `Agent type`
  alone uses that type's declared `persona:`; a named `Persona` overrides it; `Persona | none`
  is the explicit opt-out (`-` still means absent).

agentflow_agents is optional here, as devin_cli_mcp is: an install without it dispatches as
before, and an explicit row there is a hold that says so.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from directive_queue_mcp import runner

DEFAULT_TYPE = "builder"
NO_PERSONA = "none"
#: Wrapper lanes (`free-run`, `antigravity-run`) cannot receive the prompt argv
#: Claude/Devin receive; the dispatcher hands them the exact composed preamble
#: through this environment variable instead, so provider lanes cannot drift.
COMPOSED_PREAMBLE_ENV = "AGENTFLOW_COMPOSED_PREAMBLE"


def provider_key(agent: str | None) -> str | None:
    """The catalog `runs_on` name for a spawn provider.

    Queue assignees carry routing suffixes (`claude-tower`, `devin-any`) and
    wrapper lanes have their own queue names (`antigravity`, `aider`); neither
    is a capability-provider name. Catalog entries name the provider they
    actually compose for: claude, devin, agentflow (the native/free lane),
    agy, or opencode.
    """
    name = str(agent or "")
    if not name:
        return None
    if name.startswith("claude"):
        return "claude"
    if name.startswith("devin") or name.startswith("cloud-devin"):
        return "devin"
    if name.startswith("antigravity") or name == "agy":
        return "agy"
    if name.startswith("aider") or name.startswith("free"):
        return "agentflow"
    if name == "opencode":
        return "opencode"
    return name


@dataclass(frozen=True)
class Composition:
    type: str | None                     # the agent type the run is recorded as
    persona: str | None = None
    explicit: bool = False               # a row named it (only then can it hold or add a prompt)
    preamble: str = ""                   # prepended to the directive prompt
    output: str = ""
    missing: tuple[str, ...] = field(default_factory=tuple)

    @property
    def hold(self) -> str | None:
        if not self.missing:
            return None
        what = self.type if self.persona is None else f"{self.type} as {self.persona}"
        return f"agent type {what} cannot run here: " + "; ".join(self.missing)


def default_type(agent: str | None) -> str | None:
    return DEFAULT_TYPE if agent in runner.CODE_AGENTS else None


def _catalog(project: Path):
    from agentflow_agents import catalog
    return catalog, catalog.scan(catalog.default_roots(None, project, None))


def _with_type_default(name: str | None, project: Path, load) -> Composition:
    """No rows: the default type, plus its declared persona's text when it resolves.

    Never holds: a minimal install has no catalog, and a manifest bug must not stop
    unmarked work - every lookup failure returns the plain default composition.
    """
    if name is None:
        return Composition(None)
    try:
        catalog, cat = load(project)
        entry = cat.canonical("agent", name)
        pname = getattr(entry.spec, "persona", None) if entry else None
        hit = cat.canonical("persona", pname) if pname else None
        if hit is None:
            return Composition(name)
        preamble = f"## Persona: {pname}\n\n{_persona_text(hit, cat).strip()}\n\n---\n\n"
        return Composition(name, pname, False, preamble, entry.spec.output)
    except Exception:                                                    # noqa: BLE001
        return Composition(name)


def compose(agent: str | None, agent_type: str | None, persona: str | None, project: Path,
            *, load=_catalog, env_names=None) -> Composition:
    """The run's type and preamble, or the hold that names what is missing."""
    explicit = bool(agent_type or persona)
    name = agent_type or default_type(agent)
    persona_name = None if persona == NO_PERSONA else persona
    if not explicit:
        return _with_type_default(name, project, load)
    if name is None:
        return Composition(None, persona_name, True,
                           missing=(f"{agent} runs no agent type; drop the Persona row",))
    try:
        catalog, cat = load(project)
    except Exception as exc:                                             # noqa: BLE001
        return Composition(name, persona_name, True,
                           missing=(f"the capability catalog is unavailable ({exc})",))
    entry = cat.canonical("agent", name)
    if entry is None:
        return Composition(name, persona_name, True,
                           missing=(f"no agent type {name!r} in the catalog",))
    spec = entry.spec
    effective_persona = spec.persona if persona is None else persona_name
    missing: list[str] = []
    provider = provider_key(agent)
    if spec.runs_on and provider not in spec.runs_on:
        missing.append(f"{name} does not run on {provider or agent} "
                       f"(runs_on: {', '.join(spec.runs_on)})")
    if spec.model == "deterministic":
        missing.append(f"{name} is a command ({spec.command}), not a dispatch")
    # Resolve the type without its declared persona when a Persona row names one or says
    # `none`: only the effective persona should be composed and preflighted.
    type_spec = spec if persona is None else spec.model_copy(update={"persona": None})
    got = catalog.resolve(type_spec, cat)
    missing += list(got.missing)
    parts = list(got.parts)
    persona_text = ""
    if effective_persona:
        hit = cat.canonical("persona", effective_persona)
        if hit is None:
            if persona_name is not None:
                missing.append(f"no persona {effective_persona!r} in the catalog")
        else:
            if hit.spec.runs_on and provider not in hit.spec.runs_on:
                missing.append(f"persona {effective_persona} does not run on {provider or agent} "
                               f"(runs_on: {', '.join(hit.spec.runs_on)})")
            if persona_name is not None:
                parts.append(hit.spec)
            persona_text = _persona_text(hit, cat)
    import os
    pre = catalog.preflight(parts, cat, env_names=set(env_names if env_names is not None
                                                      else os.environ))
    missing += list(pre.missing)
    preamble = ""
    if not missing:
        preamble = f"## Agent type: {name}\n\n{got.prompt_text.strip()}\n"
        if spec.output:
            preamble += f"\nWhat you hand back: {spec.output}.\n"
        if effective_persona:
            preamble += f"\n## Persona: {effective_persona}\n\n{persona_text.strip()}\n"
        preamble += "\n---\n\n"
    return Composition(name, effective_persona, True, preamble, spec.output, tuple(missing))


def _persona_text(hit, cat) -> str:
    spec = hit.spec
    if spec.body.strip():
        return spec.body
    p = cat.canonical("prompt", spec.prompt) if spec.prompt else None
    return (getattr(p.spec, "body", "") if p is not None else "") or spec.charter or ""


# ---- the run's identity ------------------------------------------------------------------

def spawn_env(agent: str, work_id: str, env=None) -> dict[str, str]:
    """The four AGENTFLOW_* id variables for the launched run: a fresh ULID, the dispatching
    process as its parent, the directive as its work."""
    from directive_queue_mcp import ids
    parent = ids.current(env, actor="dispatcher", work_id=work_id)
    return ids.child_env(parent, actor=agent, work_id=work_id)


def record(state_dir: Path | None, child: dict[str, str], *, kind: str, model: str,
           install: str) -> None:
    """agents.jsonl: best effort - a registry that cannot be written never stops a launch."""
    if state_dir is None:
        return
    from directive_queue_mcp import ids
    try:
        ids.record_spawn(state_dir, ids.as_agent(child), kind=kind, model=model, install=install)
    except OSError:
        pass
