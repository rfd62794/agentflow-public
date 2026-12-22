"""Per-install repo exclusion (Strict Pools part 1).

The rule and nothing else: pure - no I/O, no imports from other packages.
Callers pass the install name and the exclusion list in; the queue package
(repo_guard) is where the reads, the stderr line and the jsonl record live.

Robert's hard rule (2026-10-15): an install whose [install] exclude_repos
names a repo can never claim, dispatch, approve, requeue or review a row in
it. Three shapes matter:

- absent key (excluded == ()): today's behaviour - everything allowed;
- malformed key (excluded is None): the value was present but not a list of
  strings, so nothing can be proven allowed - refuse EVERY repo (fail closed);
- present list: refuse the named repos, matched on the bare folder name so
  'rfd62794/X', 'C:\\Github\\X' and 'x' all hit the same entry.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    reason: str = ""          # names the rule and the install; empty when allowed


def normalize(repo: str) -> str:
    """'rfd62794/RFD_YT_Engine', 'C:\\Github\\RFD_YT_Engine' and 'rfd_yt_engine' all -> 'rfd_yt_engine'."""
    return repo.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].strip().casefold()


def decide(repo: str, install: str, excluded: tuple[str, ...] | None) -> Verdict:
    """excluded is None when the config value was present but malformed (fail closed)."""
    if excluded is None:
        return Verdict(
            False,
            f"install exclusion rule [install].exclude_repos is malformed on {install}; "
            "refusing all repos (fail closed)")
    if not excluded:
        return Verdict(True)
    name = normalize(repo or "")
    if not name:
        return Verdict(
            False,
            f"REFUSED by install exclusion rule [install].exclude_repos: repo {repo} "
            f"cannot be named on install {install} (an unknown repo cannot be "
            "proven allowed)")
    if name in {normalize(entry) for entry in excluded}:
        return Verdict(
            False,
            f"REFUSED by install exclusion rule [install].exclude_repos: repo {repo} "
            f"is excluded on install {install}")
    return Verdict(True)
