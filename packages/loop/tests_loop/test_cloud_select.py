"""choose_where: the role-to-lane selection rule (spec 3.3), one test per branch."""

from agentflow_loop.cloud_agents.select import choose_where
from agentflow_loop.cloud_agents.settings import CloudSettings

PROTECTED = ("ProtectedApp", "ProtectedLists")


def _cfg(enabled=True, roles=("reviewer", "research")):
    return CloudSettings(enabled=enabled, roles=roles)


def test_protected_repo_never_cloud():
    for repo in PROTECTED:
        choice = choose_where("reviewer", repo, {"explicit": "cloud-devin"},
                              _cfg(), PROTECTED)
        assert choice.where == "local" and choice.provider == ""
        assert choice.reason == "protected repo"


def test_disabled_returns_local():
    choice = choose_where("reviewer", "Repo", {"local_saturated": True},
                          _cfg(enabled=False), PROTECTED)
    assert choice.where == "local" and choice.reason == "cloud agents off"


def test_explicit_wins_for_unprotected():
    cfg = _cfg(roles=("builder",))
    choice = choose_where("builder", "Repo", {"explicit": "cloud-claude"},
                          cfg, PROTECTED)
    assert choice.where == "cloud-claude" and choice.provider == "claude"
    devin = choose_where("builder", "Repo", {"explicit": "cloud-devin"},
                         cfg, PROTECTED)
    assert devin.where == "cloud-devin" and devin.provider == "devin"
    assert not devin.gated


def test_verifier_runs_local():
    choice = choose_where("verifier", "Repo", {"local_saturated": True,
                                               "fan_out": 9}, _cfg(), ())
    assert choice.where == "local"


def test_reviewer_cloud_only_when_saturated():
    cfg = _cfg()
    dry = choose_where("reviewer", "Repo", {"local_saturated": False}, cfg, ())
    wet = choose_where("reviewer", "Repo",
                       {"local_saturated": True, "devin_quota_ok": True}, cfg, ())
    assert dry.where == "local"
    assert wet.where == "cloud-devin" and wet.provider == "devin"


def test_research_cloud_only_at_fan_out_3():
    small = choose_where("research", "Repo", {"fan_out": 2}, _cfg(), ())
    big = choose_where("research", "Repo",
                       {"fan_out": 3, "devin_quota_ok": False}, _cfg(), ())
    assert small.where == "local"
    assert big.where == "cloud-claude" and big.provider == "claude"


def test_builder_cloud_only_with_linux_or_fanout():
    cfg = _cfg(roles=("builder",))
    assert choose_where("builder", "Repo", {}, cfg, ()).where == "local"
    linux = choose_where("builder", "Repo", {"needs_linux": True}, cfg, ())
    assert linux.where == "cloud-devin" and linux.provider == "devin"
    fan = choose_where("builder", "Repo", {"fan_out": 2}, cfg, ())
    assert fan.where == "cloud-devin" and fan.provider == "devin"
    row = choose_where("builder", "Repo",
                       {"fan_out": 2, "model_provider": "claude"}, cfg, ())
    assert row.where == "cloud-claude" and row.provider == "claude"


def test_builder_not_in_roles_stays_local_with_reason():
    choice = choose_where("builder", "Repo", {"needs_linux": True},
                          _cfg(), ())
    assert choice.where == "local" and choice.provider == ""
    assert choice.reason == "builder not in [cloud_agents].roles"


def test_role_not_in_roles_stays_local():
    assert choose_where("summarizer", "Repo", {"fan_out": 9},
                        _cfg(), ()).where == "local"
    assert choose_where("reviewer", "Repo", {"local_saturated": True},
                        _cfg(roles=("research",)), ()).where == "local"


def test_explicit_wins_over_every_role_default():
    # Execute-On still picks among the roles the config allows; an empty role
    # keeps the old explicit behaviour.
    for role in ("reviewer", "research", ""):
        choice = choose_where(role, "Repo", {"explicit": "cloud-devin"},
                              _cfg(), PROTECTED)
        assert choice.where == "cloud-devin" and choice.provider == "devin", role
        assert not choice.gated
    builder = choose_where("builder", "Repo", {"explicit": "cloud-devin"},
                           _cfg(), PROTECTED)
    assert builder.where == "local"
    assert builder.reason == \
        "explicit Execute-On ignored: builder not in [cloud_agents].roles"
    assert builder.gated
    verifier = choose_where("verifier", "Repo", {"explicit": "cloud-devin"},
                            _cfg(), PROTECTED)
    assert verifier.where == "local"
    assert verifier.reason == \
        "explicit Execute-On ignored: verifier not in [cloud_agents].roles"
    assert verifier.gated
