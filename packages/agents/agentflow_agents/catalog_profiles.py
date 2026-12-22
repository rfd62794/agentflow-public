"""The devin subagent-profile render, split from catalog.py under the 600-line
architecture cap (the same seam headless_death.py took for headless.py): an
`agent` def with `devin` in runs_on materializes a `.devin/agents/<name>.md` -
the devin-CLI subagent format (name, description, resolved model slug,
allowed-tools) plus the `agentflow-pointer:` line, over the composed body
(persona text, then the prompt body, the order dispatch composes them).

Everything here is reachable through `catalog.` too - catalog.py re-exports the
moved names - so callers and test patch sites keep their old targets.
"""

from __future__ import annotations

from pathlib import Path

from agentflow_agents import catalog, specs
from agentflow_agents.registry import LANES


def _lane_models() -> dict[str, str]:
    """A lane's devin model slug, resolved the way a dispatch launch resolves it
    (directive_queue_mcp.service._policy_lane_model): cheap and free lanes pin
    [dispatch] cheap_model, falling back to default_model; the strong lane is
    default_model itself. Empty when the queue package or its config is not
    there - the render then fails rather than guessing."""
    try:
        from directive_queue_mcp import config as qconfig
    except Exception:                                                   # noqa: BLE001
        return {}
    cheap = qconfig.cheap_model() or qconfig.default_model()
    return {"cheap": cheap, "free": cheap, "strong": qconfig.default_model()}


def _devin_model(agent: specs.AgentSpec, cat: catalog.Catalog,
                 *, known_models=None, lane_models=None) -> str:
    """The devin slug a profile's `model:` pins, or "" when the def's model
    resolves to none. A lane maps through the install's dispatch lane map; a
    declared model capability's name is already its slug (when it runs on
    devin); a bare slug the install's model catalog lists passes through.
    The deterministic lane has no model - it is a command."""
    if agent.model in LANES:
        if agent.model == "deterministic":
            return ""
        if agent.name == "reviewer":
            try:
                from agentflow_loop import reviewer_independence
                from directive_queue_mcp import config as qconfig
                return reviewer_independence.reviewer_model(qconfig._dispatch_block())
            except Exception:                                        # noqa: BLE001
                return ""
        lane_models = _lane_models() if lane_models is None else lane_models
        return lane_models.get(agent.model, "")
    hit = cat.model(agent.model)
    if hit is not None:
        return hit.spec.name if "devin" in hit.spec.runs_on else ""
    if known_models and agent.model.lower() in {k.lower() for k in known_models}:
        return agent.model
    return ""


def _profile_tools(agent: specs.AgentSpec, cat: catalog.Catalog) -> list[str]:
    """`allowed-tools` from the agent's needs: a `grant:Exec(...)` needs `exec`,
    an `mcp:<name>` names its server `mcp__<name>`, and a `tool:`/`connector:`
    maps through the capability's transport (mcp-* -> `mcp__<name>`, script ->
    `exec`). A need with no devin mapping is omitted, never guessed."""
    tools: list[str] = []
    for need in agent.needs:
        prefix, value = specs.parse_need(need)
        if prefix == "grant":
            if value.startswith("Exec("):
                tools.append("exec")
        elif prefix == "mcp":
            tools.append(f"mcp__{value}")
        elif prefix in ("tool", "connector"):
            hit = cat.find(("tool", "connector"), value)
            transport = getattr(hit.spec, "transport", "") if hit else ""
            if transport.startswith("mcp-"):
                tools.append(f"mcp__{value}")
            elif transport == "script":
                tools.append("exec")
    return sorted(dict.fromkeys(tools))


def profile_text(entry: catalog.Entry, cat: catalog.Catalog, profile_path: Path,
                 *, known_models=None, lane_models=None) -> str:
    """The rendered `.devin/agents/<name>.md`: the devin-CLI subagent frontmatter
    (name, description, the resolved model slug, allowed-tools) plus the pointer
    line naming the canonical manifest, over the composed body — persona text
    then the prompt body, the order dispatch composes them."""
    spec = entry.spec
    resolved = catalog.resolve(spec, cat, known_models)
    if not resolved.ok:
        raise catalog.ShimError(f"{entry.id} cannot be composed: "
                                + "; ".join(resolved.missing))
    model = _devin_model(spec, cat, known_models=known_models, lane_models=lane_models)
    if not model:
        raise catalog.ShimError(f"{entry.id}: model {spec.model!r} does not resolve to a devin slug "
                        "- a lane needs the install's [dispatch] model map; a slug needs the "
                        "install's model catalog or a model capability that runs on devin")
    parts: list[str] = []
    if spec.persona:
        hit = cat.canonical("persona", spec.persona)
        text = catalog.persona_text(hit, cat).strip() if hit else ""
        if text:
            parts.append(text)
    parts.append(resolved.prompt_text.strip())
    body = "\n\n---\n\n".join(parts) + "\n"
    desc = spec.description.replace("\n", " ")
    fm = ["---", f"name: {spec.name}", f"description: {catalog._yaml_str(desc)}",
          f"model: {model}"]
    tools = _profile_tools(spec, cat)
    if tools:
        fm.append("allowed-tools:")
        fm.extend(f"  - {t}" for t in tools)
    fm.append(f"{catalog.POINTER_KEY}: "
              f"{catalog._yaml_str(catalog._pointer_rel(entry.path, profile_path.parent))}")
    fm.append("---\n")
    return "\n".join(fm) + "\n" + body


def materialize_profile(entry: catalog.Entry, agents_dir: Path, cat: catalog.Catalog,
                        *, known_models=None, lane_models=None) -> Path:
    """Write `<agents_dir>/<name>.md` - the devin subagent profile render. Only an
    `agent` def with `devin` in runs_on renders one; refuses to overwrite
    anything that is not already one of our renders."""
    if entry.spec.kind != "agent":
        raise catalog.ShimError(f"{entry.id}: only agent defs render profiles")
    if "devin" not in entry.spec.runs_on:
        raise catalog.ShimError(f"{entry.id}: runs_on {list(entry.spec.runs_on) or 'nothing'} has no "
                        "'devin' - no profile to render")
    path = Path(agents_dir) / f"{entry.spec.name}.md"
    if path.exists():
        try:
            existing = specs.load_manifest(path)
        except specs.ManifestError:
            existing = None
        if existing is None or catalog.POINTER_KEY not in (existing.harness or {}):
            raise catalog.ShimError(f"{path} exists and is not an agentflow render; not overwriting it")
    text = profile_text(entry, cat, path, known_models=known_models, lane_models=lane_models)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path
