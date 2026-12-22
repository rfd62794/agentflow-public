"""One-shot overseer orientation brief (`agentflow overseer brief`).

Loads the canonical overseer persona, harness-specific loop skill, optional harness guide,
MCP tool/resource reference, and install handoff without requiring `agentflow.toml` or
user-profile directories that may be inaccessible inside a restricted sandbox.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import yaml

from agentflow_loop import agy_setup

MCP_TOOLS = (
    "whoami",
    "hello",
    "mailbox_read",
    "mailbox_send",
    "runs",
    "swarm_status",
    "list_pending_directives",
    "get_directive_status",
    "set_directive_status",
    "approve_directive",
    "dispatch_directive",
)

MCP_RESOURCES = (
    "agentflow://overseer/persona",
    "agentflow://overseer/skill",
    "agentflow://overseer/beat",
    "agentflow://queue/{repo}",
    "agentflow://session/brief",
)


def detect_harness(env: dict | None = None) -> str:
    """Infer active overseer harness from environment variables, defaulting to `agy`."""
    env = os.environ if env is None else env
    if env.get("ANTIGRAVITY_AGENT") or env.get("ANTIGRAVITY_CONVERSATION_ID"):
        return "agy"
    if env.get("CLAUDECODE") or env.get("CLAUDE_CODE_SESSION_ID"):
        return "claude"
    if env.get("DEVIN_SESSION_ID") or env.get("DEVIN_WORKSPACE"):
        return "devin"
    return "agy"


def _strip_frontmatter(text: str) -> tuple[dict, str]:
    """Split optional YAML frontmatter (`--- ... ---`) from markdown body; never raises."""
    if not text.startswith("---"):
        return {}, text.strip()
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}, text.strip()
    try:
        meta = yaml.safe_load(parts[1]) or {}
    except yaml.YAMLError:
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    return meta, parts[2].strip()


def _read_optional(path: Path) -> str:
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError:
        return ""


def _skill_path(project: Path, harness: str) -> Path:
    if harness == "claude":
        return project / ".claude" / "skills" / "claude-loop" / "SKILL.md"
    if harness == "devin":
        return project / ".devin" / "skills" / "overseer-loop" / "SKILL.md"
    agy_path = project / ".agents" / "skills" / "agy-loop" / "SKILL.md"
    if agy_path.is_file():
        return agy_path
    return project / ".devin" / "skills" / "overseer-loop" / "SKILL.md"


def build_brief(*, project: Path, harness: str = "auto", settings=None,
                env: dict | None = None) -> dict:
    """Assemble the structured orientation brief from project files and optional settings."""
    project = Path(project)
    resolved = detect_harness(env) if harness == "auto" else harness
    install = getattr(settings, "name", "") or "unknown"
    actor_hint = agy_setup.overseer_actor(resolved, install)
    protected = sorted(str(r) for r in (getattr(settings, "protected", ()) or ()))

    persona_path = project / "packages" / "agents" / "agentflow_agents" / "defs" / "personas" / "overseer.md"
    p_meta, persona_body = _strip_frontmatter(_read_optional(persona_path))
    persona_charter = str(p_meta.get("charter") or "").strip()

    skill_file = _skill_path(project, resolved)
    _, loop_skill = _strip_frontmatter(_read_optional(skill_file))

    guide_file = project / ".agents" / "skills" / "agentflow-harness" / "SKILL.md"
    _, harness_guide = _strip_frontmatter(_read_optional(guide_file)) if resolved == "agy" else ({}, "")

    handoff = ""
    handoff_path = ""
    state_dir = getattr(settings, "state_dir", None)
    if state_dir:
        candidate = Path(state_dir) / "overseer-handoff.md"
        handoff_path = str(candidate)
        handoff = _read_optional(candidate).strip()

    return {
        "harness": resolved,
        "install": install,
        "actor_hint": actor_hint,
        "protected_repos": protected,
        "persona_charter": persona_charter,
        "persona": persona_body,
        "loop_skill": loop_skill,
        "harness_guide": harness_guide,
        "handoff": handoff,
        "mcp_tools": list(MCP_TOOLS),
        "mcp_resources": list(MCP_RESOURCES),
        "paths": {
            "project": str(project),
            "persona": str(persona_path),
            "loop_skill": str(skill_file),
            "harness_guide": str(guide_file) if harness_guide else "",
            "handoff": handoff_path,
        },
    }


def render_brief(brief: dict) -> str:
    """Format a brief dict as readable Markdown."""
    protected = ", ".join(brief["protected_repos"]) or "none"
    sections = [
        "# Overseer Orientation Brief",
        "",
        "## Identity & Install",
        f"- **Harness:** `{brief['harness']}`",
        f"- **Install:** `{brief['install']}`",
        f"- **Actor hint:** `{brief['actor_hint']}`",
        f"- **Protected repos:** {protected}",
        "",
        "## Directive-Queue MCP",
        "- **Tools:** " + ", ".join(f"`{t}`" for t in brief["mcp_tools"]),
        "- **Resources:** " + ", ".join(f"`{r}`" for r in brief["mcp_resources"]),
    ]
    if brief["persona_charter"] or brief["persona"]:
        sections += ["", "## Overseer Persona"]
        if brief["persona_charter"]:
            sections += [f"**Charter:** {brief['persona_charter']}", ""]
        if brief["persona"]:
            sections.append(brief["persona"])
    if brief["loop_skill"]:
        sections += ["", "## Loop Skill", "", brief["loop_skill"]]
    if brief["harness_guide"]:
        sections += ["", "## Harness Guide", "", brief["harness_guide"]]
    if brief["handoff"]:
        sections += ["", "## Install Handoff", "", brief["handoff"]]
    return "\n".join(sections)


def main(args, settings=None) -> int:
    """`agentflow overseer brief [--harness ...] [--project ...] [--json]`."""
    brief = build_brief(
        project=getattr(args, "project", Path.cwd()),
        harness=getattr(args, "harness", "auto"),
        settings=settings,
    )
    if getattr(args, "json", False):
        print(json.dumps(brief, indent=2))
    else:
        print(render_brief(brief))
    return 0
