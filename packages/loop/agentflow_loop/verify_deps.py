"""Which test-dependency lane a repo's pyproject declares.

`uv run` syncs [dependency-groups], never [project.optional-dependencies]
extras: a repo keeping pytest under `dev` loses it to a PATH pytest (third
occurrence 2026-10-10). verify splices `--extra <name>` into its default
suite; doctor names such repos."""

from __future__ import annotations

import os
import re
import subprocess
import tomllib
from pathlib import Path

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

# The extras names verify treats as "the test lane", in priority order.
_TEST_EXTRAS = ("dev", "test", "tests")


def _dist_name(req) -> str:
    """A requirement string's normalised distribution name ("" if not a string)."""
    if not isinstance(req, str):
        return ""
    m = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", req)
    return _norm(m.group(1)) if m else ""


def _norm(name: str) -> str:
    """PEP 503/735 name normalisation: "Test_Deps" -> "test-deps"."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _default_groups(doc: dict, groups: dict) -> list[str]:
    """The groups `uv run` syncs: tool.uv.default-groups when a list of names
    ("all" means every group), else ["dev"]."""
    tool = doc.get("tool")
    uv = tool.get("uv") if isinstance(tool, dict) else None
    chosen = uv.get("default-groups") if isinstance(uv, dict) else None
    if chosen == "all":
        return list(groups)
    if isinstance(chosen, list) and all(isinstance(n, str) for n in chosen):
        return chosen
    return ["dev"]


def _groups_provide_pytest(doc: dict, groups: dict) -> bool:
    """True when a default group, following {include-group = ...} entries
    (cycle-safe, names normalised), requires the distribution `pytest` itself.
    Legacy [tool.uv] dev-dependencies count as part of the `dev` group."""
    table = {_norm(k): list(v) for k, v in groups.items()
             if isinstance(k, str) and isinstance(v, list)}
    tool = doc.get("tool")
    uv = tool.get("uv") if isinstance(tool, dict) else None
    legacy = uv.get("dev-dependencies") if isinstance(uv, dict) else None
    if isinstance(legacy, list):
        table["dev"] = table.get("dev", []) + legacy
    seen: set[str] = set()
    todo = [_norm(n) for n in _default_groups(doc, groups)]
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        for entry in table.get(name, []):
            if isinstance(entry, dict) and isinstance(entry.get("include-group"), str):
                todo.append(_norm(entry["include-group"]))
            elif _dist_name(entry) == "pytest":
                return True
    return False


def _test_extras(pyproject_text: str) -> list[str] | None:
    """None when [dependency-groups] exists and the groups `uv run` syncs provide
    pytest, or when no test extra exists to fall back on (groups win - plain
    `uv run`); else the declared _TEST_EXTRAS names, in order. Never raises."""
    try:
        doc = tomllib.loads(pyproject_text)
        project = doc.get("project")
        declared = (project.get("optional-dependencies")
                    if isinstance(project, dict) else None)
        names = ([name for name in _TEST_EXTRAS if name in declared]
                 if isinstance(declared, dict) else [])
        groups = doc.get("dependency-groups")
        if isinstance(groups, dict) and (not names or _groups_provide_pytest(doc, groups)):
            return None
        return names
    except Exception:                                                    # noqa: BLE001
        return []


def suite_prefix(pyproject_text: str) -> list[str]:
    """The `uv run` argv the default suite starts with: ["uv", "run"] for groups
    that provide pytest,
    neither table or unparsable TOML; plus one "--extra" <name> per test extra."""
    prefix = ["uv", "run"]
    for name in _test_extras(pyproject_text) or []:
        prefix += ["--extra", name]
    return prefix


def deps_mode(pyproject_text: str) -> str:
    """"groups" | "extras:<names>" (_TEST_EXTRAS order) | "none"."""
    names = _test_extras(pyproject_text)
    if names is None:
        return "groups"
    return f"extras:{','.join(names)}" if names else "none"


def suite_with_prefix(default_suite: str, prefix: list[str]) -> str:
    """`default_suite` with its leading `uv run` swapped for the joined prefix;
    a `["uv", "run"]` prefix returns the command byte-identical."""
    if not default_suite.startswith("uv run"):
        return default_suite
    return " ".join(prefix) + default_suite[len("uv run"):]


def pyproject_text(repo_root) -> str:
    """<repo>/pyproject.toml's text; "" when missing or unreadable."""
    try:
        return (Path(repo_root) / "pyproject.toml").read_text(encoding="utf-8")
    except OSError:
        return ""


def repo_prefix(repo_root) -> list[str]:
    """suite_prefix() for a repo on disk - suite_decision's one-call helper."""
    return suite_prefix(pyproject_text(repo_root))


def record_mode(repo_root, suite_cmd: str, default_suite: str) -> str:
    """The Evidence `deps_mode`: "recipe" / "explicit" for recipe and own-check
    runs, else this repo's deps_mode() - the field never lies. The sharded
    default command (DEFAULT_SUITE + the testing_shard flags) is still the
    default suite: worker/shard count never changes the deps lane."""
    cmd = str(suite_cmd or "")
    if cmd.startswith("recipe:"):
        return "recipe"
    text = pyproject_text(repo_root)
    default = suite_with_prefix(default_suite, suite_prefix(text))
    if cmd == default or cmd.startswith(default + " -n "):
        return deps_mode(text)
    from agentflow_loop import verify_suite        # lazy: it imports verify_deps
    if cmd.startswith(default + verify_suite.SHARD_FLAGS.split("{n}")[0]):
        return deps_mode(text)
    return "explicit"


def _agentflow_check(repo) -> str:
    """The repo's `git config agentflow.check`; "" when unset or git fails."""
    try:
        p = subprocess.run(["git", "-C", str(repo), "config", "--get",
                            "agentflow.check"],
                           capture_output=True, text=True, timeout=15,
                           stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
        return p.stdout.strip() if p.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _extras_reason(text: str, extras: str) -> str:
    """Doctor's middle clause: no [dependency-groups] table at all, or one whose
    default groups (the ones `uv run` syncs) lack pytest."""
    try:
        doc = tomllib.loads(text)
        groups = doc.get("dependency-groups")
        if isinstance(groups, dict):
            names = ",".join(_default_groups(doc, groups)) or "none"
            return (f"has dependency-groups but its default groups ({names}) lack "
                    f"pytest; test deps come from extras ({extras})")
    except Exception:                                                    # noqa: BLE001
        pass
    return f"keeps test deps only under extras ({extras}), no dependency-groups"


def no_test_deps_checks(workspace, recipe_for) -> list[tuple[bool, str]]:
    """One doctor finding per repo whose pytest comes only from a test extra
    (no groups table, or default groups without pytest), with no recipe and no
    agentflow.check. Never raises: doctor must not die on a bad manifest."""
    from directive_queue_mcp import scanner
    try:
        repos = scanner.discover_repos(Path(workspace))
    except Exception:                                                    # noqa: BLE001
        return []
    out = []
    for repo in repos:
        try:
            text = pyproject_text(repo)
            mode = deps_mode(text)
            flagged = (mode.startswith("extras:") and recipe_for(repo) is None
                       and not _agentflow_check(repo))
        except Exception:                                                # noqa: BLE001
            flagged = False
        if flagged:
            reason = _extras_reason(text, mode.split(":", 1)[1])
            out.append((False, f"verify: {repo.name} {reason}, no recipe - verify "
                               "passes --extra for it; confirm the suite runs"))
    return out
