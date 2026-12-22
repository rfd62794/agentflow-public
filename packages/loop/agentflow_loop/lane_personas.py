"""Lane/job persona inventory and the specialist lane's composition helper.

The queue already composes `Agent type`/`Persona` rows at the dispatch choke
point. This module is the lane-side half of that contract: one auditable
table naming which job each lane performs, which agent type/persona it uses,
and whether the lane composes a prompt itself or defers to dispatch. The
`agentflow persona` inventory renders this table, so adding a job type
without lane ownership is visible instead of implicit.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class LaneJob:
    lane: str
    job: str
    spawn: str
    agent_type: str | None
    persona: str | None
    composition: str
    providers: tuple[str, ...] = ()


# The audit table. `spawn` names the code path, not a prompt copy, so drift in
# machinery is found here rather than copied into a second place.
LANE_JOBS: tuple[LaneJob, ...] = (
    LaneJob("queue dispatch", "directive build", "directive_queue_mcp.service._dispatch",
            "builder", "steady-builder", "composed at dispatch",
            ("claude", "devin", "agentflow", "agy")),
    LaneJob("cloud-devin build", "directive build", "cloud_agents.dispatch_launch.prepare",
            "builder", "steady-builder", "composed before the cloud POST", ("devin",)),
    LaneJob("cloud-devin review", "pull-request review", "cloud_agents.dispatch_launch.prepare_review",
            "reviewer", "change-reviewer", "composed before the cloud POST", ("devin",)),
    LaneJob("free lane", "directive build", "agentflow_loop.free_run.run",
            "builder", "steady-builder", "dispatch preamble carried in AGENTFLOW_COMPOSED_PREAMBLE",
            ("agentflow",)),
    LaneJob("antigravity lane", "directive build", "agentflow_loop.antigravity_run.run",
            "builder", "steady-builder", "dispatch preamble carried in AGENTFLOW_COMPOSED_PREAMBLE",
            ("agy",)),
    LaneJob("opencode run", "manual worktree task", "cli_commands.opencode.dispatch",
            "builder", "steady-builder",
            "opt-in --agent-type/--persona composition (dispatched runs: composed at dispatch)",
            ("opencode",)),
    LaneJob("eval harness", "measured trial", "agentflow_loop.eval_run._compose",
            None, None, "the config's explicit type/persona, composed before launch",
            ("claude", "devin", "agentflow", "agy")),
    LaneJob("specialists", "dead-run summarize", "agentflow_loop.specialists.run",
            "summarizer", "summarizer", "composed before the specialist ask", ("agentflow",)),
    LaneJob("specialists", "evidence verify", "agentflow_loop.specialists.run",
            "verifier", "verifier", "composed before the specialist ask", ("agentflow",)),
    LaneJob("specialists", "scheduled research", "agentflow_loop.specialists.scheduled",
            "research", "researcher", "composed before the specialist ask", ("agentflow",)),
    LaneJob("review-drain", "independent diff review", "agentflow_loop.review_drain.claim",
            "reviewer", "change-reviewer", "claim output stamps the reviewer type/persona",
            ("claude", "devin", "agy", "opencode")),
    LaneJob("verify lane", "suite verification", "agentflow_loop.verify_lane.run_one",
            "checker", None, "deterministic command - no model prompt", ("agentflow",)),
    LaneJob("merge sweep", "merge-when-green", "agentflow_loop.merge_ready/steward/safe_merge",
            None, "merge-sweeper", "deterministic sweep; merge-sweeper is the persona for an agent driver",
            ("claude", "devin", "agy")),
    LaneJob("janitor", "cleanup triage", "agentflow_loop.janitor/pulse_steps.janitor_step",
            None, "janitor-triage", "deterministic pass; janitor-triage is the persona for judgment calls",
            ("claude", "devin", "agy")),
    LaneJob("mail-eval", "mail-router grading", "agentflow_loop.mail_eval/mail_eval_live",
            None, None, "deterministic - no model prompt", ("agentflow",)),
    LaneJob("propel/backlog", "work generation", "agentflow_loop.propel/backlog",
            "builder", "steady-builder", "creates rows; the eventual dispatch composes them",
            ("claude", "devin", "agentflow", "agy")),
    LaneJob("overseer driver", "overseer beat", "cli_commands.overseer_driver/controller_beat",
            "overseer", "overseer", "driver prompt composition (outside Orchestrator_Persona scope)",
            ("claude", "devin", "agy")),
    LaneJob("reports", "queue snapshot", "agentflow_agents.queue_snapshot",
            "queue_snapshot", None, "deterministic command - no model prompt", ("agentflow",)),
)

_SPECIALIST_TYPES = {
    "summarize": ("summarizer", "summarizer"),
    "verify": ("verifier", "verifier"),
    "research": ("research", "researcher"),
}

def specialist_pair(kind: str) -> tuple[str, str] | None:
    """(agent type, persona) for a specialist ask kind, or None for a custom kind."""
    return _SPECIALIST_TYPES.get(str(kind or ""))


def compose_job(provider: str, agent_type: str, persona: str | None,
                text: str, project: Path) -> str:
    """`text` with one lane job's explicit type/persona preamble prepended.

    Lane prompts degrade to the old bare text when the catalog cannot help:
    an advisory beat or triage pass must not disappear because a manifest is
    missing. A successful composition is byte-for-byte agent_types.compose's
    preamble, so lane and dispatch prompts cannot drift apart.
    """
    try:
        from directive_queue_mcp import agent_types
        typed = agent_types.compose(provider, agent_type, persona, Path(project))
    except Exception:                                                    # noqa: BLE001
        return text
    if typed.hold:
        return text
    return typed.preamble + text


def compose_specialist(kind: str, text: str, project: Path) -> str:
    """`text` with the specialist lane's type/persona preamble prepended."""
    pair = specialist_pair(kind)
    if pair is None:
        return text
    return compose_job("agentflow", pair[0], pair[1], text, project)


def lane_rows() -> tuple[LaneJob, ...]:
    return LANE_JOBS


def inventory(cat) -> dict:
    """The governance view: lane rows, catalog facts and unowned agent types.

    `cat` is an agentflow_agents.catalog.Catalog. The function is pure apart
    from reading the already-scanned entries; tests can drive it with a small
    synthetic catalog.
    """
    lanes = list(LANE_JOBS)
    agents = cat.inventory().get("agent", [])
    personas = cat.inventory().get("persona", [])
    owned_types = {row.agent_type for row in lanes if row.agent_type}
    # Front-door provider kinds (claude, devin) are launch entries for
    # `agentflow agent launch`, not roster job types; no lane owns them.
    from agentflow_agents import front_door
    provider_kinds = set(front_door.known_names(cat))
    uncovered = sorted(entry.spec.name for entry in agents
                       if entry.spec.name not in owned_types
                       and entry.spec.name not in provider_kinds)
    by_persona: dict[str, list[str]] = {}
    missing_personas: list[str] = []
    reach_warnings: list[str] = []
    for row in lanes:
        if not row.persona:
            continue
        by_persona.setdefault(row.persona, []).append(f"{row.lane}/{row.job}")
        hit = cat.canonical("persona", row.persona)
        if hit is None:
            missing_personas.append(row.persona)
            continue
        runs_on = set(getattr(hit.spec, "runs_on", ()) or ())
        unreachable = [p for p in row.providers if p not in runs_on]
        if unreachable and row.composition.startswith(("composed", "dispatch", "optional", "the config")):
            reach_warnings.append(
                f"{row.persona}: {row.lane}/{row.job} reaches {', '.join(unreachable)} "
                "but runs_on omits it")
    type_persona_drift = []
    for entry in agents:
        spec = entry.spec
        if spec.name in owned_types and spec.persona:
            row = next((r for r in lanes if r.agent_type == spec.name), None)
            if row is not None and row.persona and row.persona != spec.persona:
                type_persona_drift.append(
                    f"{spec.name}: catalog persona {spec.persona}, lane persona {row.persona}")
    return {
        "lanes": lanes,
        "personas": [(entry.spec.name, tuple(getattr(entry.spec, "runs_on", ()) or ()),
                      tuple(by_persona.get(entry.spec.name, ())))
                     for entry in personas],
        "uncovered_types": uncovered,
        "missing_personas": sorted(set(missing_personas)),
        "reach_warnings": sorted(set(reach_warnings)),
        "type_persona_drift": sorted(set(type_persona_drift)),
    }
