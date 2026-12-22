"""verify_router (Verify_Lane_Width P1): the tier router in shadow / auto /
off mode, tier_mode, route-before-fit-and-admit, direct verify, the audit.
Hermetic: fake ledger, fake git seam, fake verify; no real suite runs."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agentflow_loop import (heavy_gate, verify, verify_lane, verify_lane_requests,
                            verify_router, verify_router_ops)

SHA = "c" * 40
DIRECTIVE = ("docs/directives/D.md\n", "4\t2\tdocs/directives/D.md\n")
NOTE = ("docs/notes/n.md\n", "4\t2\tdocs/notes/n.md\n")
PKG = ("packages/loop/agentflow_loop/foo.py\n",
       "4\t2\tpackages/loop/agentflow_loop/foo.py\n")


@pytest.fixture(autouse=True)
def _fresh_cache():
    verify_router._CACHE.clear()
    yield
    verify_router._CACHE.clear()


class FakeLedger:
    def __init__(self, records=()):
        self.records = [dict(r) for r in records]

    def read(self):
        return list(self.records)

    def append(self, rec, message=""):
        self.records.append(dict(rec))

    def claim(self, rid, install):
        if verify_lane._claimable(verify_lane._fold(self.records).get(rid)):
            self.records.append({"type": "claim", "id": rid, "install": install})
            return True
        return False

    def mark_unclaimed(self, rid, install):
        return False


def _git(diff, sha=SHA):
    def git(repo, *a, **k):
        if a[:2] == ("diff", "--name-only"):
            return 0, diff[0]
        if a[:2] == ("diff", "--numstat"):
            return 0, diff[1]
        if a[:3] == ("rev-parse", "--verify", "-q"):
            return 0, sha
        if a[:2] == ("ls-remote", "--heads"):
            return 0, f"{sha} refs/heads/feat\n"
        if a[:2] == ("merge-base", "--is-ancestor"):
            return 1, ""
        return 0, ""
    return git


def _req(rid="vr-1", **extra):
    rec = {"type": "request", "id": rid, "repo": "work", "branch": "feat",
           "sha": SHA, "requester": "devin",
           "requested_at": "2026-01-01T00:00:00+00:00", "min_free_ram_gb": 3.0,
           "base": "main", "tier": "full"}
    rec.update(extra)
    return rec


def _settings(router=None, **verify_cfg):
    cfg = {"accept_requests": True, **verify_cfg}
    if router is not None:
        cfg["router"] = router
    return SimpleNamespace(verify=cfg, limits=SimpleNamespace(min_free_ram_gb=4.0))


def _serve(tmp_path, req, diff, settings, log=None):
    ledger = FakeLedger([req])
    ran = []
    rep = verify.Report(branch="feat", head=SHA, safe=True)

    def fake_verify(repo_root, br, base, suite=None, tier="full", expected_sha=None,
                    force_full=False):
        ran.append(tier + (" force_full" if force_full else ""))
        return rep
    seams = SimpleNamespace(
        scan=lambda root: [], git=_git(diff), ledger=ledger, free_ram=lambda: 20.0,
        mail=lambda *a: None, render=verify.render, verify=fake_verify,
        log=(log.append if log is not None else (lambda line: None)),
        now=lambda: datetime(2026, 1, 1, 1, 0, tzinfo=timezone.utc))
    verify_lane.run_one(tmp_path, tmp_path / "sd", "tower", seams=seams,
                        settings=settings)
    return ran, ledger


def test_mode_defaults_to_shadow_and_reads_per_repo_overrides():
    assert verify_router.mode_for(SimpleNamespace(), "work") == "shadow"
    assert verify_router.mode_for(_settings({"mode": "sideways"}), "work") == "shadow"
    s = _settings({"mode": "off", "repos": {"work": {"mode": "auto"}}})
    assert verify_router.mode_for(s, "work") == "auto"
    assert verify_router.mode_for(s, "other") == "off"


def test_shadow_logs_router_shadow_and_runs_exactly_the_requested_tier(tmp_path):
    log = []
    ran, _ = _serve(tmp_path, _req(), DIRECTIVE, _settings(), log)
    assert ran == ["full"]                               # requested full, ran full
    lines = [x for x in log if x.startswith("router-shadow:")]
    assert lines == ["router-shadow: vr-1 requested=full derived=docs held=no "
                     "runtime-md=no"]
    rec = json.loads((tmp_path / "sd" / verify_router.STATE_FILE).read_text())
    shadow = rec["shadow"]["vr-1"]
    assert (shadow["requested"], shadow["derived"], shadow["held"],
            shadow["runtime_md"]) == ("full", "docs", False, False)


def test_shadow_records_held_and_runtime_md(tmp_path):
    log = []
    diff = ("AGENTS.md\n.devin/skills/x/SKILL.md\n",
            "1\t1\tAGENTS.md\n1\t1\t.devin/skills/x/SKILL.md\n")
    r = verify_router.route(SimpleNamespace(git=_git(diff)), _settings(), tmp_path,
                            _req(), state_dir=tmp_path, log=log.append)
    assert (r.derived, r.held, r.runtime_md, r.run_tier) == ("full", True, True, "full")
    assert log == ["router-shadow: vr-1 requested=full derived=full held=yes "
                   "runtime-md=yes"]


def test_a_cached_diff_recomputes_the_declared_floor_per_request(tmp_path):
    """The cache key is the diff, not the request stamp: a full-stamped first
    route must not freeze a later docs request at full (and one diff is read)."""
    calls = []

    def git(repo, *a, **k):
        calls.append(a[:2])
        return _git(DIRECTIVE)(repo, *a, **k)
    seams = SimpleNamespace(git=git)
    first = verify_router.route(seams, _settings(), tmp_path, _req("vr-full"),
                                state_dir=tmp_path)
    second = verify_router.route(seams, _settings(), tmp_path,
                                 _req("vr-docs", tier="docs", tier_mode="docs"),
                                 state_dir=tmp_path)
    assert (first.run_tier, second.run_tier) == ("full", "docs")
    assert calls.count(("diff", "--name-only")) == 1


def test_auto_authority_uses_the_same_narrowed_docs_globs(tmp_path):
    """A narrowed router allowlist is the lane authority's allowlist too: a
    docs/notes file outside it must not re-derive back to skip in auto mode."""
    router = {"mode": "auto", "docs_globs": ["docs/directives/**"]}
    ran, _ = _serve(tmp_path, _req(tier_mode="auto"), NOTE, _settings(router))
    assert ran == ["full"]


@pytest.mark.parametrize("restart", [False, True])
def test_narrowing_docs_globs_rederives_a_cached_diff(tmp_path, restart):
    """A cached diff must not keep the fast tier an older allowlist earned:
    the fast lane would skip heavy admission and then run full."""
    seams = SimpleNamespace(git=_git(NOTE))

    def route(router):
        return verify_router.route(seams, _settings(router), tmp_path,
                                   _req(tier_mode="auto"), state_dir=tmp_path)
    assert route({"mode": "auto"}).run_tier in verify_router.FAST_TIERS
    if restart:                                  # only the state file survives
        verify_router._CACHE.clear()
    got = route({"mode": "auto", "docs_globs": ["docs/directives/**"]})
    assert (got.derived, got.run_tier) == ("full", "full")


@pytest.mark.parametrize("extra", [{"tier_mode": "auto"}, {}])
def test_auto_runs_docs_for_a_docs_only_diff_on_auto_and_legacy_full(tmp_path, extra):
    ran, ledger = _serve(tmp_path, _req(**extra), DIRECTIVE,
                         _settings({"mode": "auto"}))
    assert ran == ["docs"]
    result = [r for r in ledger.records if r["type"] == "result"][0]
    assert result["tier"] == "docs"


def test_auto_force_full_still_runs_full(tmp_path):
    # the request's force-full reaches verify() (no reuse: verify_reuse.find)
    ran, _ = _serve(tmp_path, _req(tier_mode="force-full"), DIRECTIVE,
                    _settings({"mode": "auto"}))
    assert ran == ["full force_full"]


def test_auto_legacy_full_on_a_code_diff_runs_full(tmp_path):
    ran, _ = _serve(tmp_path, _req(), PKG, _settings({"mode": "auto"}))
    assert ran == ["full"]


def test_targeted_auto_is_ignored_without_a_scoped_recipe_and_backstop(tmp_path):
    router = {"mode": "auto", "repos": {"work": {"targeted": "auto"}}}
    ran, _ = _serve(tmp_path, _req(tier_mode="auto"), PKG, _settings(router))
    assert ran == ["full"]
    router["repos"]["work"]["backstop"] = True
    assert not verify_router.targeted_auto(_settings(router), "work")
    s = _settings(router, recipes={"work": {"steps": []}})
    assert verify_router.targeted_auto(s, "work")
    assert verify_router.auto_tier(s, "work", _req(tier_mode="auto"),
                                   "targeted", "full") == "targeted"


def test_routing_happens_before_the_fit_and_the_admission(tmp_path, monkeypatch):
    order = []
    real_route = verify_router_ops.serve_route
    real_need = verify_lane_requests._request_need
    real_admit = heavy_gate.admit
    monkeypatch.setattr(verify_router_ops, "serve_route",
                        lambda *a, **k: (order.append("route"), real_route(*a, **k))[1])
    monkeypatch.setattr(verify_lane_requests, "_request_need",
                        lambda *a, **k: (order.append(("need", k.get("tier"))),
                                         real_need(*a, **k))[1])
    monkeypatch.setattr(heavy_gate, "admit",
                        lambda *a, **k: (order.append("admit"), real_admit(*a, **k))[1])
    ran, _ = _serve(tmp_path, _req(), DIRECTIVE, _settings({"mode": "auto"}))
    assert order[:3] == ["route", ("need", "docs"), "admit"]
    assert ran == ["docs"]
    order.clear()
    _serve(tmp_path / "s", _req(), DIRECTIVE, _settings())
    assert order[:3] == ["route", ("need", None), "admit"]   # shadow sizes as today


def test_auto_need_uses_the_derived_tier_footprint(tmp_path):
    route = verify_router.Route("full", "docs", "docs", (), False, False, "auto")
    assert verify_lane_requests._request_need([], _req(), "tower",
                                              tier=verify_lane_requests._auto_tier(route)) \
        == verify_lane.SCOPED_MIN_RAM_GB
    assert verify_lane_requests._request_need([], _req(), "tower") == 3.0


def test_off_mode_does_nothing(tmp_path):
    assert verify_router.route(SimpleNamespace(git=_git(DIRECTIVE)),
                               _settings({"mode": "off"}), tmp_path, _req()) is None


def test_authority_only_changes_the_tier_in_auto_mode():
    today = ("full", None, ["docs/directives/D.md"], "full")
    calls = []

    def classify(declared):
        calls.append(declared)
        return "docs", "lint", ["docs/directives/D.md"]
    assert verify_router_ops.authority(_settings(), _req(), today, classify) \
        == ("full", None, ["docs/directives/D.md"])
    assert calls == []
    assert verify_router_ops.authority(_settings({"mode": "auto"}), _req(), today,
                                       classify)[:2] == ("docs", "lint")
    assert verify_router_ops.authority(_settings({"mode": "auto"}),
                                       _req(tier_mode="force-full"), today,
                                       classify)[0] == "full"


def _args(**kw):
    base = dict(branch="feat", repo=".", remote="origin", base="main", suite=None,
                force_full=False, config=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_direct_verify_runs_docs_only_in_auto_and_never_with_force_full(tmp_path):
    log = []
    auto = _settings({"mode": "auto"})
    got = verify_router_ops.direct(_args(repo=str(tmp_path)), auto,
                                   git=_git(DIRECTIVE), log=log.append)
    assert got is not None and got[0] == "docs" and "lint_scope" in got[1]
    assert verify_router_ops.direct(_args(repo=str(tmp_path), force_full=True), auto,
                                    git=_git(DIRECTIVE), log=log.append) is None
    assert verify_router_ops.direct(_args(repo=str(tmp_path)), auto,
                                    git=_git(PKG), log=log.append) is None
    log.clear()
    assert verify_router_ops.direct(_args(repo=str(tmp_path)), _settings(),
                                    git=_git(DIRECTIVE), log=log.append) is None
    assert log and log[0].startswith("router-shadow: direct-")


def test_direct_verify_routes_against_the_remote_verify_will_use(tmp_path, monkeypatch):
    """The router resolves the branch canonical-first, exactly as verify()
    does: a docs branch present only on upstream must not fall back to a
    stale/missing origin ref and silently stay full."""
    from agentflow_loop import verify_head
    monkeypatch.setattr(verify_head, "order", lambda root, preferred: ["upstream", "origin"])
    calls = []

    def git(repo, *a, **k):
        calls.append(a)
        if a[:2] == ("ls-remote", "--heads"):
            return (0, f"{SHA} refs/heads/feat\n") if a[2] == "upstream" else (0, "")
        return _git(DIRECTIVE)(repo, *a, **k)
    got = verify_router_ops.direct(_args(repo=str(tmp_path)),
                                   _settings({"mode": "auto"}), git=git,
                                   log=lambda line: None)
    assert got is not None and got[0] == "docs"
    assert ("fetch", "-q", "upstream") in calls
    assert ("fetch", "-q", "origin") not in calls


def test_audit_reports_disagreements_and_hold_violations(tmp_path):
    shadow = {
        "vr-a": {"repo": "AgentFlow", "requested": "full", "derived": "docs",
                 "held": False, "runtime_md": False, "at": "2026-12-07T10:00:00+00:00"},
        "vr-b": {"repo": "AgentFlow", "requested": "full", "derived": "full",
                 "held": True, "runtime_md": False, "at": "2026-12-08T10:00:00+00:00"},
        "vr-c": {"repo": "Other", "requested": "docs", "derived": "docs",
                 "held": False, "runtime_md": True, "at": "2026-12-05T10:00:00+00:00"},
    }
    (tmp_path / verify_router.STATE_FILE).write_text(json.dumps({"shadow": shadow}))
    summary = verify_router_ops.audit(tmp_path)
    assert summary["records"] == 3 and summary["workdays"] == 2
    assert [r["id"] for r in summary["disagreements"]] == ["vr-a"]
    assert [r["id"] for r in summary["violations"]] == ["vr-c"]
    text = verify_router_ops.audit_text(summary)
    assert "1 violation(s)" in text and "VIOLATION vr-c" in text
    assert verify_router_ops.audit(tmp_path / "missing")["records"] == 0


def test_is_fast_reads_the_routed_class(tmp_path):
    verify_router.route(SimpleNamespace(git=_git(DIRECTIVE)), _settings(), tmp_path,
                        _req(tier="docs"), state_dir=tmp_path)
    assert verify_router.is_fast(_req(tier="docs"), state_dir=tmp_path)
    assert not verify_router.is_fast(_req(rid="vr-unknown"), state_dir=tmp_path)
