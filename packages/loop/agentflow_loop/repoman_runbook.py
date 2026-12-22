"""The RepoMan runbook (RepoMan_Role_Runbook_Directive, 2026-10-11): which
orientation files a granted repo must carry (missing), the assembled session
brief (brief), and the doctor check row (repoman_runbook_checks). Pure string
assembly - the only I/O is the Path.exists probes inside the small _found
helper."""

from __future__ import annotations

from pathlib import Path

#: The files a RepoMan's repo must carry. Each is accepted at docs/<name> or
#: the repo root - plenty of repos keep direction at the root; _found says
#: which location won.
REQUIRED_FILES = ("docs/REPOMAN.md", "docs/DIRECTION.md", "docs/ROADMAP.md")


def _found(repo_path: Path, rel: str) -> str | None:
    """The relative location `rel` exists at - docs/<name> first, then the
    root <name> - or None."""
    for candidate in (rel, Path(rel).name):
        if (repo_path / candidate).exists():
            return candidate
    return None


def missing(repo_path) -> list[str]:
    """The REQUIRED_FILES absent from repo_path at either accepted location."""
    repo_path = Path(repo_path)
    return [rel for rel in REQUIRED_FILES if _found(repo_path, rel) is None]


def _grant_line(grant) -> str:
    if grant is None:
        return "none - ask the overseer for a [[repoman_grant]] before acting"
    from directive_queue_mcp import repoman_grants
    where = "all repos" if grant.repo == repoman_grants.WILDCARD else grant.repo
    return (f"{grant.actor} may {', '.join(grant.actions) or 'nothing'} "
            f"on {where}")


def brief(repo_path, persona_text: str, runbook_text: str, grant) -> str:
    """Persona text, then the runbook, then the 'your repo' block - path, grant
    actions, which orientation files exist (and where) - and the first-move
    claim-draft reminder."""
    repo_path = Path(repo_path)
    lines = [persona_text.strip(), "",
             runbook_text.strip(), "",
             "## Your repo", "",
             f"- path: {repo_path}",
             f"- grant: {_grant_line(grant)}",
             "- orientation files:"]
    found = [f"  - {_found(repo_path, rel)}" for rel in REQUIRED_FILES
             if _found(repo_path, rel) is not None]
    lines += found or ["  - none"]
    lines += ["",
              "First move for every file you will author:",
              "`uv run agentflow claim-draft <Name>_Directive.md`"]
    return "\n".join(lines) + "\n"


def repoman_runbook_checks(settings) -> list[tuple[bool, str]]:
    """repoman-runbook: a repo named by a [[repoman_grant]] must carry the
    runbook's required files - warn per repo that lacks any, ok per repo that
    has them all. One ok-line when nothing is granted; a malformed grant file
    yields one ok-line saying unreadable and never raises (same contract as
    doctor.repo_registration_checks). Granted repos carrying a readable
    docs/children.json then get repoman_child_doctor's per-child rows."""
    from directive_queue_mcp import repoman_grants
    grants, problem = repoman_grants.load()
    if problem is not None:
        return [(True, f"repoman-runbook: grants unreadable ({problem})")]
    if not grants:
        return [(True, "repoman-runbook: no repos granted")]
    out: list[tuple[bool, str]] = []
    # A "*" grant names no single repo: one ok-line, no per-repo probe.
    if any(g.repo == repoman_grants.WILDCARD for g in grants):
        out.append((True, "repoman-runbook: all repos granted (*); runbook files "
                          "are checked per repo, not here"))
    repos = sorted({g.repo for g in grants} - {repoman_grants.WILDCARD})
    for repo in repos:
        lack = missing(Path(settings.workspace) / repo)
        if lack:
            out.append((False, f"repoman-runbook: {repo} is granted but lacks "
                               f"{', '.join(lack)}"))
        else:
            out.append((True, f"repoman-runbook: {repo} has the runbook files"))
    try:
        from agentflow_loop import repoman_child_doctor
        out += repoman_child_doctor.child_checks(settings.workspace, repos)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"repoman-runbook: child checks unreadable ({exc})"))
    return out
