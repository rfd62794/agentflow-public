"""`agentflow repo add`'s manifest: one declarative act registers a repo, or refuses loudly.

Registration used to be four separate surfaces nobody named as "registration" -
the `repos` list and `quality.checks.<Repo>.suite` in backlog_policy.yaml,
`[verify.recipes.<Repo>]` in agentflow.toml, and the repo's own docs/DIRECTION.md
+ docs/ROADMAP.md. Nothing tied them together, so a repo with no suite command
"simply never produces" failing-test, skipped-test or coverage findings - the
quiet failure docs/PRIORITIES.md records. A RepoManifest is the declared shape
of one registration; validate() is the loud refusal every comparable system
(Devin blueprints, copilot-setup-steps.yml, AGENTS.md) has and this harness was
missing.

Pure module: no I/O. validate() reasons over the manifest alone, and
merge_policy() transforms a parsed policy document in memory - the file read
and write live in cli_commands/repo.py.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

TIERS = ("active", "infra", "parked")


@dataclass(frozen=True)
class RepoManifest:
    """What `agentflow repo add` was asked to register."""
    name: str
    suite: str                          # required, non-empty - the whole point of the command
    tier: str = "active"
    sandbox_needs: tuple[str, ...] = ()
    coverage_target: int | None = None


_EXEC_RE = re.compile(r"^Exec\((?P<prefix>.*)\)$", re.DOTALL)


def _is_sandbox_rule(entry: str) -> bool:
    """One entry in devin_rules.json vocabulary: `Exec(<prefix>)` or
    `mcp__<server>__<tool>`. Mirrors directive_queue_mcp.sandbox._is_rule's Exec/mcp
    branches - duplicated here because that module's package binds env config at
    import and this module stays pure."""
    match = _EXEC_RE.match(entry)
    if match is not None:
        return bool(match.group("prefix").strip())
    if entry.startswith("mcp__") and " " not in entry:
        server, sep, tool = entry[len("mcp__"):].partition("__")
        return bool(sep) and bool(server.strip("_")) and bool(tool.strip("_"))
    return False


def validate(manifest: RepoManifest, *, protected: frozenset) -> list[str]:
    """The reasons `repo add` must refuse this manifest; empty means register it.

    Each refusal names the field that failed, so the reason alone tells the
    caller what to fix. The suite check is the heart of it: a registered repo
    without a verify command is exactly the silent gap this command exists to
    close, so an empty one refuses rather than registering a repo the quality
    floor can never see.
    """
    reasons: list[str] = []
    if not manifest.name.strip() or any(c in manifest.name for c in "/\\"):
        reasons.append(f"name: {manifest.name!r} is not a plain workspace folder name")
    if not manifest.suite.strip():
        reasons.append("suite: required and non-empty - a repo with no verify command "
                       "fails quietly (no failing-test, skipped-test or coverage findings)")
    if manifest.name in protected:
        reasons.append(f"name: {manifest.name} is a protected repo - it is never registered "
                       "for agent work")
    if manifest.tier not in TIERS:
        reasons.append(f"tier: {manifest.tier!r} is unknown - one of {', '.join(TIERS)}")
    for entry in manifest.sandbox_needs:
        if not _is_sandbox_rule(entry):
            reasons.append(f"sandbox: {entry!r} is not devin_rules.json vocabulary "
                           "(Exec(<command>) or mcp__<server>__<tool>)")
    return reasons


def merge_policy(doc: dict, manifest: RepoManifest) -> list[str]:
    """Merge a manifest's registration into a parsed backlog_policy document.

    Pure data on a plain dict (or a ruamel CommentedMap - the caller's
    round-trip preserves the file's comments): adds `name` to `repos` and sets
    `quality.checks.<name>.suite`, plus `quality.coverage.<name>` when a target
    was given. Other repos' entries are never touched. Returns the planned
    writes as human lines - `repo add` prints them for --dry-run and for the
    real write's report.
    """
    plan: list[str] = []
    repos = doc.setdefault("repos", [])
    if manifest.name in repos:
        plan.append(f"repos: {manifest.name} already listed")
    else:
        repos.append(manifest.name)
        plan.append(f"repos: += {manifest.name}")
    quality = doc.setdefault("quality", {})
    checks = quality.setdefault("checks", {})
    entry = checks.setdefault(manifest.name, {})
    entry["suite"] = manifest.suite
    plan.append(f"quality.checks.{manifest.name}.suite = {manifest.suite!r}")
    if manifest.coverage_target is not None:
        quality.setdefault("coverage", {})[manifest.name] = manifest.coverage_target
        plan.append(f"quality.coverage.{manifest.name} = {manifest.coverage_target}")
    return plan
