"""Tower-side acceptance of Linux cloud verify results (Verify_Cloud_Lane P2)."""

from __future__ import annotations

import re

from agentflow_loop import (cloud_watch, merge_peer_evidence, merge_ready,
                            peers, verify_cache, verify_cloud_audit,
                            verify_cloud_lane, verify_tier)
from agentflow_loop.verify_cloud_red import non_linux_red
from agentflow_loop.verify_cloud_merge import auto_stamp_eligible, merge_rep  # noqa: F401
from agentflow_loop.verify_cloud_paths import (
    DEFAULT_DENY_GLOBS, MAX_CLOSURE_FILES, MAX_CLOSURE_SECONDS, check_paths,
    ids_sha, list_sha, parse_skip_list, skipped_files,
)
from agentflow_loop.verify_cloud_provenance import provenance, read_skip_list_at  # noqa: F401

_HEX40 = re.compile(r"^[0-9a-fA-F]{40}$")
_ALLOWED_OUTCOMES = frozenset({"safe", "not_safe"})
_LOGIN_KEYS = ("github", "gh_user", "github_login", "login")


def _drift_tier(repo: str, files: list) -> str:
    """The tier main's own gate (verify_tier.tier_for, plus the merge_ready
    hold check verify_tier.classify applies) puts this file list at. One
    classifier, not a second one: held paths, directive files, runtime data
    under docs/ and anything outside DOCS_GLOBS all land above `skip`."""
    tier = verify_tier.tier_for(files, None, repo).tier
    if tier != "full" and merge_ready.hold_reason(list(files)):
        return "full"
    return tier


def _docs_only_drift(git, repo_root, repo: str, res_base: str,
                     base_tip: str) -> tuple[bool, str]:
    """Docs-only drift allowance (Robert, 2026-12-19): main may advance while a
    cloud run is in flight without invalidating the result, but only by a diff
    main's verify_tier would put at tier `skip` (provably zero-behavior: no
    check at all). Fail-closed: an unknown sha, unreadable or empty diff, or
    any tier above `skip` refuses."""
    moved = "base moved since the cloud run (or base tip unknown)"
    if not _HEX40.match(str(res_base or "")) or not _HEX40.match(str(base_tip or "")):
        return False, moved
    if git is None or repo_root is None:
        return False, moved
    code, out = git(repo_root, "diff", "--no-renames", "--name-only", res_base, base_tip)
    files = [ln.strip() for ln in str(out or "").splitlines() if ln.strip()]
    if code != 0 or not files:
        return False, moved
    # git never prints these; one that does is not a path the gate can judge.
    odd = next((f for f in files if f.startswith("/") or "\\" in f
                or ".." in f.split("/")), None)
    if odd is not None:
        return False, f"base moved since the cloud run (non-docs drift: {odd})"
    tier = _drift_tier(repo, files)
    if tier != "skip":
        bad = next((f for f in files if _drift_tier(repo, [f]) != "skip"), files[0])
        return False, (f"base moved since the cloud run (non-docs drift: {bad}; "
                       f"verify tier {tier}, not skip)")
    return True, ""


def accept_enabled(settings) -> bool:
    return verify_cloud_lane._cloud(settings).get("accept") is True


def pure_globs(settings) -> tuple:
    return verify_cloud_lane._str_list(verify_cloud_lane._cloud(settings).get("pure_globs"))


def deny_globs(settings) -> tuple:
    raw = verify_cloud_lane._cloud(settings).get("deny_globs")
    return DEFAULT_DENY_GLOBS if raw is None else verify_cloud_lane._str_list(raw)


def _int(val) -> int:
    if isinstance(val, bool) or val is None:
        return -1
    try:
        return int(val)
    except (TypeError, ValueError):
        return -1


def _peer_identities(settings, verifier: str) -> set[str]:
    ids = {verifier}
    for spec in peers._specs(settings):
        if peers._install(spec) == verifier:
            for k in _LOGIN_KEYS:
                v = spec.get(k)
                if isinstance(v, str) and v.strip():
                    ids.add(v.strip())
    cp = cloud_watch.cloud_peer(settings)
    if isinstance(cp, dict) and cp.get("install") == verifier:
        for k in _LOGIN_KEYS:
            v = cp.get(k)
            if isinstance(v, str) and v.strip():
                ids.add(v.strip())
    return ids


def _is_collective_peer(settings, verifier: str) -> bool:
    if verifier in verify_cache._peer_names(settings):
        return True
    cp = cloud_watch.cloud_peer(settings)
    return bool(isinstance(cp, dict) and cp.get("install") == verifier)


def raw_skipped(res: dict) -> int:
    """The run's own skip count: JUnit's when present (verify's `counts` take
    Windows-only skips out off Windows, #1372), else `counts`."""
    src = res.get("junit_counts") if isinstance(res.get("junit_counts"), dict) \
        else res.get("counts")
    return max(_int((src or {}).get("skipped")), 0)


def _skips_ok(res: dict, counts: dict, jc: dict, list_ids) -> tuple[bool, str]:
    """Every raw skip (JUnit) is exactly the approved list, and verify's own
    counts read one of two ways: all of them still counted, with the exact
    skip-floor reason (a pre-#1372 result), or none counted, with no reason and a
    safe outcome - honest_counts excused every one as `windows-only:`, which is
    Robert's 2026-12-12 rule (RULES.md, "Linux runs and Windows-only tests").
    Any count in between means an ordinary skip remains, and that still holds."""
    n_list = len(list_ids)
    if any(_int(jc.get(k)) != _int(counts.get(k)) for k in ("passed", "failed", "error")):
        return False, "junit_counts disagree with counts"
    j_skip, skipped_n = _int(jc.get("skipped")), _int(counts.get("skipped"))
    if j_skip != n_list:
        return False, f"skipped count {j_skip} != approved list count {n_list}"
    if str(res.get("skipped_ids_sha") or "") != ids_sha(list_ids):
        return False, "skipped_ids_sha mismatch"
    reasons = list(res.get("reasons") or [])
    if skipped_n == n_list:
        if reasons != [f"{n_list} skipped (the floor is 0 skipped)"]:
            return False, "reasons do not match exact skip-floor reason"
        return True, ""
    if skipped_n == 0:
        if reasons or res.get("outcome") != "safe" or res.get("safe") is not True:
            return False, "windows-only skips excused but the result is not a clean safe"
        return True, ""
    return False, (f"skipped count {skipped_n} after windows-only skips are excused: "
                   f"an ordinary skip remains (the floor is 0 skipped)")


def report_line(head: str, skipped_n: int, skip_list_sha: str) -> str:
    return (f"safe-merge: verified {head[:12]} - tier=full linux-cloud, "
            f"{skipped_n} linux-only skips (approved list {skip_list_sha[:12]})")


def accept(settings, req, claim, res, *, head, files, diff, builder,
           branch_ref, author, list_at_base, list_at_tip, repo_root=None,
           git=None, ledger=None, now=None, pr_body: str = "",
           max_files: int = MAX_CLOSURE_FILES,
           max_seconds: float = MAX_CLOSURE_SECONDS,
           base_tip: str | None = None) -> tuple[bool, str]:
    """Return `(True, '')` only when every P2 safety condition holds.

    NOTE: this does NOT verify signatures cryptographically. `require_sig` only
    checks that a non-empty `sig` and `sigkey` are present; a forged value
    passes. Until real verification lands, G0/cloud results are advisory
    evidence and rely on the other conditions (trusted authors, path purity,
    audit/breaker) plus the mandatory review verdict.
    """
    if not accept_enabled(settings):
        return False, "cloud accept disabled"
    ok_st, why_st, _k, _st = verify_cloud_audit.ensure_state(
        getattr(settings, "state_dir", None), now=now)
    if not ok_st:
        return False, why_st
    if not isinstance(req, dict) or not isinstance(claim, dict) or not isinstance(res, dict):
        return False, "missing request, claim, or result"
    # P2 checks field presence (sig/sigkey) only; cryptographic signature
    # verification is deferred to P3.
    if verify_cloud_lane._cloud(settings).get("require_sig") is True \
            and not (res.get("sig") and res.get("sigkey")):
        return False, "cloud signature required (require_sig=true)"
    if not str(res.get("platform") or "").startswith("linux"):
        return False, "not a linux platform result"
    verifier = str(res.get("install") or "").strip()
    if not verifier or verifier not in verify_cloud_lane.cloud_peers(settings):
        return False, f"install {verifier!r} not in [verify.cloud] peers"
    if not _is_collective_peer(settings, verifier):
        return False, f"install {verifier!r} not a configured collective peer"
    if verifier != str(claim.get("install") or "").strip():
        return False, "result install != claim install"
    if verifier == str(req.get("requester") or "").strip():
        return False, "verifier is the requester"
    author_s = str(author or "").strip()
    if author_s and verifier == author_s:
        return False, "verifier is the PR author"
    if str(branch_ref or req.get("branch") or "").startswith("claude/"):
        return False, "cloud-built branch (claude/*)"
    if cloud_watch._ASSIGNEE_RE.search(str(pr_body or "")):
        return False, "cloud-assigned PR (assignee: claude-cloud*)"
    peer_ids = _peer_identities(settings, verifier)
    builder_s = str(builder or "").strip()
    if builder_s in peer_ids or author_s in peer_ids:
        return False, "builder or author matches cloud verifier identity"
    if not author_s or author_s not in merge_peer_evidence.trusted_logins(settings):
        return False, "PR author not in trusted_logins"
    repo = str(req.get("repo") or "")
    if not repo or str(res.get("repo") or "") != repo:
        return False, "result repo does not match request repo"
    if repo not in verify_cloud_lane.cloud_repos(settings):
        return False, f"repo {repo!r} outside [verify.cloud] repos"
    if repo in merge_ready.PROTECTED or repo in set(getattr(settings, "protected", None) or ()):
        return False, f"repo {repo!r} is protected"
    if str(res.get("tier") or "") != "full" or str(req.get("tier") or "full") != "full":
        return False, "not a full-tier verify"
    head_s, rsha = str(head or ""), str(res.get("sha") or "")
    if not _HEX40.match(head_s) or rsha != head_s:
        return False, "result sha does not equal full 40-hex head"
    outcome = str(res.get("outcome") or "")
    if outcome not in _ALLOWED_OUTCOMES:
        return False, f"disallowed outcome: {outcome or 'missing'}"
    res_base = str(res.get("base_sha") or "")
    if not res_base:
        return False, "missing base_sha"
    # A moved base refuses unless main's verify_tier puts the drift at `skip` (zero-behavior);
    # an unknown current base always refuses.
    if res_base != str(base_tip or ""):
        ok_d, why_d = _docs_only_drift(git, repo_root, repo, res_base,
                                       str(base_tip or ""))
        if not ok_d:
            return False, why_d
    red = non_linux_red(settings, ledger, repo, head_s)
    if red:
        return False, red
    list_ids = parse_skip_list(list_at_base)
    if not list_ids or not isinstance(list_at_tip, str) or not list_at_tip.strip():
        return False, "skip list absent or empty"
    base_lsha, tip_lsha = list_sha(list_at_base), list_sha(list_at_tip)
    if base_lsha != tip_lsha:
        return False, "skip list changed between base_sha and base tip"
    if str(res.get("skip_list_sha") or "") != base_lsha:
        return False, "skip_list_sha mismatch"
    counts, jc = res.get("counts"), res.get("junit_counts")
    if not isinstance(counts, dict) or not isinstance(jc, dict):
        return False, "missing counts or junit_counts"
    if _int(counts.get("failed")) != 0 or _int(counts.get("error")) != 0 or _int(counts.get("passed")) <= 0:
        return False, "counts not green"
    ok_s, why_s = _skips_ok(res, counts, jc, list_ids)
    if not ok_s:
        return False, why_s
    ok_p, why_p = check_paths(
        files, diff, pure_globs=pure_globs(settings), deny_globs=deny_globs(settings),
        skipped_test_files=skipped_files(list_ids), repo_root=repo_root,
        base_sha=res_base, git=git, max_files=max_files, max_seconds=max_seconds)
    if not ok_p:
        return False, why_p
    return verify_cloud_audit.gate(settings, req, res, ledger=ledger, now=now)
