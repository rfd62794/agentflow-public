"""The agent front door: provider-kind launch through the capability catalog.

`agentflow devin` / `agentflow claude` deliberately use a dynamic positional
fallback rather than two frozen registry verbs: provider kinds are catalog data,
and an unknown first word must fail closed with the catalog's entries instead of
needing a CLI table edit for every future kind. The deterministic core is
ensured first; the provider CLI is then launched in its own console with a
resolved persona/prompt, a harness-selected model and an employee lease.
"""

from __future__ import annotations

import shlex
import uuid
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import employees


class FrontDoorError(Exception):
    """A fail-closed launch error; nothing was started."""


class ModelPickError(FrontDoorError):
    """The harness model selection policy could not choose a model."""


@dataclass(frozen=True)
class LaunchOutcome:
    ok: bool
    message: str
    pid: int | None = None
    model: str = ""
    record_path: Path | None = None
    argv: tuple[str, ...] = ()


# --- core, catalog and prompt resolution ---------------------------------------


def default_ensure_core(settings) -> None:
    """Bring the deterministic core up once, detached; reuse core_up wholesale."""
    from agentflow_loop import core_up
    args = SimpleNamespace(detach=True, layout=None, once=True, every=None,
                           claude=False, devin=False, agent=[])
    lines: list[str] = []
    rc = core_up.up(settings, args, out=lines.append)
    if rc:
        detail = lines[-1] if lines else f"core up exited {rc}"
        raise FrontDoorError(f"deterministic core unavailable: {detail}")


def load_catalog(project: Path | None = None, workspace: Path | None = None):
    from agentflow_agents import catalog
    if project is None:
        from agentflow_loop.config import REPO_ROOT
        project = REPO_ROOT
    return catalog.scan(catalog.default_roots(project=project, workspace=workspace))


def resolve_entry(cat, name: str):
    from agentflow_agents import front_door as fd_catalog
    entry = fd_catalog.resolve(cat, name)
    if entry is not None:
        return entry
    wanted = (name or "").strip().lower()
    for e in cat.entries:
        if e.is_shim or e.spec.kind != "agent" or e.spec.name.lower() != wanted:
            continue
        if not getattr(e.spec, "cli", None):
            raise FrontDoorError(
                f"agent kind {name!r} has no cli template in its catalog entry")
    known = ", ".join(fd_catalog.known_names(cat)) or "none"
    raise FrontDoorError(
        f"unknown agent kind {name!r}; catalog entries: {known}")


def resolve_persona_text(cat, entry) -> str:
    if not entry.spec.persona:
        return ""
    from agentflow_agents import catalog as catalog_mod
    persona = cat.canonical("persona", entry.spec.persona)
    if persona is None:
        raise FrontDoorError(
            f"{entry.name}: persona:{entry.spec.persona} is not in the catalog")
    text = catalog_mod.persona_text(persona, cat).strip()
    if not text:
        raise FrontDoorError(f"{entry.name}: persona:{entry.spec.persona} is empty")
    return text


def resolve_skill_text(cat, entry) -> str:
    """The skill bootstrap named by the entry, resolved as a prompt capability."""
    if not entry.spec.skill:
        return ""
    from agentflow_agents import catalog as catalog_mod
    skill = cat.canonical("prompt", entry.spec.skill)
    if skill is None:
        raise FrontDoorError(
            f"{entry.name}: skill:{entry.spec.skill} is not in the catalog")
    text = catalog_mod._prompt_text(skill)
    if text is None:
        raise FrontDoorError(
            f"{entry.name}: skill:{entry.spec.skill} body_ref is unreadable")
    return text.strip()


def compose_prompt(cat, entry, settings, record_path: Path) -> str:
    """Persona + skill + prompt + tether, all resolved by reference through the catalog."""
    from agentflow_agents import catalog as catalog_mod
    resolved = catalog_mod.resolve(entry.spec, cat)
    if not resolved.ok:
        raise FrontDoorError(
            f"{entry.name}: unresolved catalog references: "
            + "; ".join(resolved.missing))
    persona_text = resolve_persona_text(cat, entry)
    skill_text = resolve_skill_text(cat, entry)
    heartbeat_cmd = f"uv run agentflow agent heartbeat --file {shlex.quote(str(record_path))}"
    lanes = ", ".join(entry.spec.lanes) or "the configured lanes"
    tether = "\n".join([
        f"You are the {entry.name} employee of the {settings.name} AgentFlow install.",
        f"Serve these lanes: {lanes}.",
        "You are tethered to the deterministic core; do not start, stop, rebuild or replace it.",
        "Refresh your employee heartbeat whenever your loop starts a cycle with:",
        f"  {heartbeat_cmd}",
        "Never print or copy credential values; the catalog names only the environment variables that may hold them.",
    ])
    parts = [part for part in (persona_text, skill_text,
                               resolved.prompt_text.strip(), tether) if part]
    return "\n\n---\n\n".join(parts)


# --- model selection ------------------------------------------------------------


def _configured_devin_model() -> str:
    from directive_queue_mcp import config as qconfig
    configured = qconfig.default_model().strip()
    if not configured:
        return ""
    slugs = qconfig.model_slugs()
    if slugs is not None and configured.lower() not in slugs:
        return ""
    return configured


def _devin_inventory_model(settings) -> str:
    """Configured default, else the least-used free variant in the live inventory snapshot."""
    configured = _configured_devin_model()
    if configured:
        return configured
    try:
        from agentflow_models import inventory, usage
        snapshot = inventory.load_snapshot(Path(settings.state_dir) / "models")
        if snapshot is None:
            return ""
        usage_rows = usage.per_model()
        free = [v for v in snapshot.variants() if v.free]
        if not free:
            return ""
        def cost(variant):
            row = usage_rows.get(variant.id)
            return (float(getattr(row, "credits", 0.0) or 0.0),
                    int(getattr(row, "sessions", 0) or 0),
                    -(variant.context_tokens or 0), variant.id)
        return sorted(free, key=cost)[0].id
    except Exception as exc:                                            # noqa: BLE001
        raise ModelPickError(f"devin inventory unreadable: {exc}") from exc


def choose_model(settings, entry, *, picker=None) -> str:
    """The harness's model pick for this employee. The caller never names one."""
    if picker is not None:
        try:
            value = picker(settings, entry)
        except FrontDoorError:
            raise
        except Exception as exc:                                        # noqa: BLE001
            raise ModelPickError(f"model picker failed: {type(exc).__name__}: {exc}") from exc
        if value is None:
            raise ModelPickError("model picker returned no model")
        return str(value)
    policy = entry.spec.model_policy or {}
    router = str(policy.get("router") or "")
    if router == "claude-lanes":
        from directive_queue_mcp import config as qconfig
        lane = qconfig.claude_default_lane()
        slug = qconfig.claude_slug_for(lane)
        if not slug:
            raise ModelPickError(f"no claude slug configured for the {lane!r} lane")
        return str(slug)
    if router == "devin-inventory":
        model = _devin_inventory_model(settings)
        if model:
            return model
        if str(policy.get("fallback") or "") == "provider-default":
            return ""
        raise ModelPickError("devin inventory has no usable model")
    raise ModelPickError(f"unknown model policy router {router!r}")


# --- launch ---------------------------------------------------------------------


def resolve_cli_binary(entry) -> str:
    """The executable `{cli}` renders to: the queue's configured resolver for
    the live kinds, the template's own first token (or PATH resolution) for a
    config-only future kind."""
    if entry.name in ("claude", "devin"):
        from directive_queue_mcp import runner
        try:
            return str(runner.resolve_cli(entry.name))
        except Exception as exc:                                        # noqa: BLE001
            raise FrontDoorError(f"{entry.name}: {exc}") from exc
    raw = str(entry.spec.cli[0]) if entry.spec.cli else ""
    if raw == "{cli}":
        raw = entry.name
    import shutil
    return str(shutil.which(raw) or raw)


def write_prompt_file(settings, lease_id: str, prompt: str) -> Path:
    """The pre-prompt artifact under state_dir; Devin's verified CLI shape reads
    it with --prompt-file rather than trusting a long optional -p argument."""
    root = Path(settings.state_dir) / "front-door-prompts"
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"employee-{lease_id}.md"
    path.write_text(prompt, encoding="utf-8")
    return path


def render_argv(template, *, prompt: str, prompt_file: str, model: str,
                permission_mode: str, cli: str) -> list[str]:
    argv: list[str] = []
    skip_next = False
    for i, raw in enumerate(template):
        if skip_next:
            skip_next = False
            continue
        part = str(raw).format(prompt=prompt, prompt_file=prompt_file,
                               model=model, cli=cli,
                               permission_mode=permission_mode)
        # A provider-default pick injects no --model pair at all.
        if part == "--model" and not model and i + 1 < len(template) and \
                "{model}" in str(template[i + 1]):
            skip_next = True
            continue
        argv.append(part)
    return argv


def availability(settings, entry) -> tuple[bool, str]:
    """CLI + power/budget availability. The two live families reuse the existing
    checks exactly; a third catalog kind is config-only: its cli template names
    the binary and the untracked spend family is allowed by spend.verdict."""
    from agentflow_loop import shell_agents
    client = shell_agents.AgentClient(entry.name, entry.name)
    if entry.name in ("claude", "devin"):
        return shell_agents.available(settings, client)
    import shutil
    binary = str(entry.spec.cli[0]) if entry.spec.cli else ""
    if binary == "{cli}":
        binary = entry.name
    if not binary or (not shutil.which(binary) and not Path(binary).exists()):
        return False, f"{entry.name} CLI not found ({binary or 'no cli template'})"
    return shell_agents._signal_available(settings, client)


def claim_controller_if_free(settings, *, kind: str, lease_id: str, pid: int,
                             pid_alive) -> str:
    """Hold the existing controller lease while this interactive employee lives.

    overseer_terminal.ps1 does the same around the hand-launched pane; a
    pid-bearing lease needs no reaper because controller_held stops honoring it
    as soon as the employee pid exits. A live holder is never displaced.
    """
    try:
        from agentflow_loop import controller_beat
        held = controller_beat.controller_held(settings.state_dir, pid_alive)
        if held:
            return f"controller-held-by-{held}"
        controller_beat.claim(settings.state_dir,
                              f"employee:{kind}:{lease_id}", pid=pid)
        return "controller-claimed"
    except Exception:                                                    # noqa: BLE001
        return "controller-claim-unavailable"


def default_spawn(argv: list[str], cwd, env: dict):
    """The existing own-console spawn seam; returns a pid."""
    from agentflow_loop import shell_agents
    return shell_agents.default_spawn(argv, cwd, env)


def default_pid_alive(pid: int, started=None) -> bool:
    try:
        from devin_cli_mcp import process
        return process.pid_alive(pid, started)
    except Exception:                                                    # noqa: BLE001
        return False


def default_proc_started(pid: int) -> float | None:
    try:
        from devin_cli_mcp import process
        return process.process_started(pid)
    except Exception:                                                    # noqa: BLE001
        return None


def launch_employee(settings, name: str, *, project: Path | None = None,
                    ensure_core=None, spawn=None, picker=None, pid_alive=None,
                    proc_started=None, now=None, cli_resolver=None,
                    launch_resource_sampler=None) -> LaunchOutcome:
    """Ensure core, resolve catalog, pick a model, launch, write the employee lease."""
    ensure_core = ensure_core or default_ensure_core
    pid_alive = pid_alive or default_pid_alive
    proc_started = proc_started or default_proc_started
    try:
        # Core-before-model/spawn is the ordering guarantee: no provider process
        # and no model choice happens when the deterministic core cannot come up.
        # Resolve the kind first (pure catalog read) so a typo never starts core.
        cat = load_catalog(project=project, workspace=settings.workspace)
        entry = resolve_entry(cat, name)
        ensure_core(settings)
        ok, reason = availability(settings, entry)
        if not ok:
            raise FrontDoorError(f"{entry.name}: unavailable ({reason})")
        reclaimed = employees.prune_stale(settings.state_dir, pid_alive,
                                          kind=entry.name, now=now)
        lease_id = uuid.uuid4().hex[:12]
        planned_record = employees.record_path(settings.state_dir, entry.name, 0, lease_id)
        prompt = compose_prompt(cat, entry, settings, planned_record)
        model = choose_model(settings, entry, picker=picker)
        cli_binary = (cli_resolver or resolve_cli_binary)(entry)
        prompt_file = write_prompt_file(settings, lease_id, prompt)
        argv = render_argv(entry.spec.cli, prompt=prompt, prompt_file=str(prompt_file),
                           model=model, cli=cli_binary,
                           permission_mode=entry.spec.sandbox_profile or "default")
        from agentflow_loop import shell_agents
        env = shell_agents.client_env(settings, entry.name)
        env["AGENTFLOW_EMPLOYEE_FILE"] = str(planned_record)
        env["AGENTFLOW_EMPLOYEE_KIND"] = entry.name
        spawn = spawn or default_spawn
        pid = int(spawn(argv, None, env))
        tether = claim_controller_if_free(
            settings, kind=entry.name, lease_id=lease_id, pid=pid, pid_alive=pid_alive)
        started = proc_started(pid)
        console = f"new-console:pid:{pid}" + (f":started:{started:.3f}" if started else "")
        record_path = employees.write_record(
            settings.state_dir, kind=entry.name, pid=pid, console=console,
            lanes=entry.spec.lanes, model=model or "provider-default",
            proc_started=started, persona=entry.spec.persona or "",
            skill=entry.spec.skill or "", sandbox_profile=entry.spec.sandbox_profile,
            lease_id=lease_id, now=now)
        if launch_resource_sampler is None:
            from agentflow_loop import resource_sampler
            resource_sampler.spawn(pid, agent_kind=entry.name,
                                   state_dir=settings.state_dir,
                                   repo="agentflow", file="employee",
                                   key=lease_id)
        elif launch_resource_sampler is not False:
            launch_resource_sampler(pid, agent_kind=entry.name,
                                    state_dir=settings.state_dir, key=lease_id)
        extra = f" (reclaimed {len(reclaimed)} stale)" if reclaimed else ""
        lanes = ",".join(entry.spec.lanes) or "none"
        return LaunchOutcome(True, f"{entry.name}: launched (pid {pid}, model "
                                   f"{model or 'provider-default'}, lanes {lanes}, "
                                   f"{tether}){extra}",
                             pid=pid, model=model or "provider-default",
                             record_path=record_path, argv=tuple(argv))
    except FrontDoorError as exc:
        return LaunchOutcome(False, str(exc))
    except Exception as exc:                                            # noqa: BLE001
        return LaunchOutcome(False, f"{name}: launch failed ({type(exc).__name__}: {exc})")


def heartbeat(path: str | Path) -> int:
    """`agentflow agent heartbeat --file ...`: the loop hook's one-line refresh."""
    ok = employees.refresh_heartbeat(Path(path))
    print("employee heartbeat refreshed" if ok else f"employee heartbeat not refreshed ({path})")
    return 0 if ok else 1
