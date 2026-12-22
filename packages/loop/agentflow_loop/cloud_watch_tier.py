"""cloud-watch's tiered verify: the same diff gate the Tower's lane uses.

`agentflow cloud-watch` used to run the full merged-tree suite on every PR, so a
docs-only or one-package PR could time out on the laptop (the 2026-11-10 #1037 and
#1038 runs hit the 5400s recipe timeout). This module classifies the PR's diff with
`verify_tier.classify` - the lane's own helper, no rules duplicated here - and
passes the resulting suite/tier into `verify()`. Fail closed, as the lane does: a
protected repo, an unreadable diff or any classification error runs `full`.
It is a small module of its own because cloud_watch.py is over the size ratchet.
"""

from __future__ import annotations

from pathlib import Path


def classify(repo, branch: str, base: str, *, git=None, remote: str | None = None,
             expected_sha: str | None = None, settings=None):
    """(tier, suite) for `remote/base...remote/branch`; ("full", None) on any doubt.

    `remote` is the lane's own resolution (`verify_reports._remote`: the canonical
    remote, never assumed to be `origin` - on the Tower `origin` is the fork).
    A docs/targeted verdict also needs `expected_sha` (the PR/verify head) to equal
    that remote's branch tip: a stale mirror or moved head would otherwise earn the
    cheap tier for a diff verify() is not testing. No sha, no match, or no
    resolution means full. `settings` carries the [verify] guard_tests the
    scoped suite unions in (None = verify_tier's own fail-soft config load)."""
    try:
        from agentflow_loop import verify as verify_mod
        from agentflow_loop import verify_reports, verify_tier
        git, root = git or verify_mod._git, Path(repo)
        remote = remote or verify_reports._remote(root, root.resolve().name)
        code, _out = git(root, "fetch", "-q", remote)
        if code != 0:
            return "full", None
        tier, suite, _files = verify_tier.classify(
            git, root, root.resolve().name, f"{remote}/{base}", f"{remote}/{branch}",
            remote=remote, settings=settings)
        if tier not in ("docs", "targeted") or not suite or not expected_sha:
            return "full", None
        code, out = git(root, "rev-parse", "--verify", "-q", f"{remote}/{branch}")
        tip = out.strip().splitlines()[0].strip().lower() if code == 0 and out.strip() else ""
        return (tier, suite) if tip and tip == expected_sha.strip().lower() else ("full", None)
    except Exception:                                                    # noqa: BLE001
        return "full", None


def tiered_verify(repo, branch: str, base: str, *, timing=None, verify=None, git=None,
                  expected_sha: str | None = None, remote: str | None = None,
                  settings=None):
    """verify() for this PR under the tier its diff earns. The full tier calls
    verify() exactly as before (no suite/tier), so its own resolution stands.
    `expected_sha` is the PR head being verified: the classified branch tip must
    match it, and a non-full verify is pinned to it as well."""
    if verify is None:
        from agentflow_loop import verify as verify_mod
        verify = verify_mod.verify
    tier, suite = classify(repo, branch, base, git=git, remote=remote,
                           expected_sha=expected_sha, settings=settings)
    if tier == "full":
        return verify(repo, branch, base=base, timing=timing)
    return verify(repo, branch, base=base, timing=timing, suite=suite, tier=tier,
                  expected_sha=expected_sha)


def disclosure(rep) -> str:
    """The comment/record line naming the tier the verdict was earned under,
    in the lane's own spelling (`tier=docs`, `tier=targeted`, `tier=full`)."""
    return f"Verify tier: `tier={getattr(rep, 'tier', None) or 'full'}`"
