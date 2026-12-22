"""Every sweep entry point hands merge_hold_clear the install's trusted logins
and the row-builder seam (Merge_Ready_Hold_Clear_Parity_Directive, D-209):
`agentflow merge-ready`, the no-ref `agentflow merge` sweep and the TUI's PR
pane. Without settings each one still fails closed - no clear drops a hold."""

from types import SimpleNamespace

from agentflow_loop import config, merge_identity, merge_ready, pr_pane, safe_merge

SLUG = "o/AgentFlow"


def _settings(tmp_path):
    return SimpleNamespace(accounts={"robert": "rfd62794"}, workspace=tmp_path,
                           protected=())


def test_default_seams_carry_the_install_trusted_logins_and_builder(tmp_path):
    seams = merge_ready.default_seams(tmp_path, _settings(tmp_path))
    assert seams.trusted_logins == frozenset({"rfd62794"}) and callable(seams.builder)
    assert merge_ready.default_seams(tmp_path).trusted_logins == frozenset()


def test_the_sweep_builds_its_seams_with_the_install_settings(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(merge_ready, "default_seams", lambda repo, settings=None: (
        seen.append(settings) or SimpleNamespace(gh=lambda *a: None)))
    st = _settings(tmp_path)
    out = merge_ready.sweep(tmp_path, slug=SLUG, settings=st)
    assert seen == [st] and out[0].action == "error"


def test_merge_ready_main_hands_the_sweep_the_install_settings(tmp_path, monkeypatch):
    st, kwargs = _settings(tmp_path), {}
    monkeypatch.delenv("AGENTFLOW_DISPATCHED", raising=False)
    monkeypatch.setattr(merge_identity, "resolve_actor", lambda: "claude-duet-overseer")
    monkeypatch.setattr(merge_identity, "repoman_refusal", lambda actor, repo: None)
    monkeypatch.setattr(merge_ready, "_settings_or_none", lambda: st)
    monkeypatch.setattr(merge_ready, "sweep", lambda *a, **k: kwargs.update(k) or [])
    args = SimpleNamespace(repo=str(tmp_path), slug=SLUG, apply=False, limit=3)
    assert merge_ready.main(args) == 0 and kwargs["settings"] is st


def test_no_loadable_settings_means_none_the_fail_closed_answer(monkeypatch):
    def boom():
        raise RuntimeError("no agentflow.toml")
    monkeypatch.setattr(config, "load", boom)
    assert merge_ready._settings_or_none() is None


def test_the_pr_pane_builds_its_seams_with_the_install_settings(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(merge_ready, "default_seams", lambda repo, settings=None: (
        seen.append((repo, settings)) or SimpleNamespace(gh=lambda *a: "[]")))
    st, repo = _settings(tmp_path), tmp_path / "AgentFlow"
    rows = pr_pane.collect_prs(st, discover=lambda ws: [repo], slug_of=lambda r: SLUG)
    assert rows == () and seen == [(repo, st)]


def test_the_no_ref_merge_sweep_carries_trusted_logins_and_builder(tmp_path, monkeypatch):
    got = []
    monkeypatch.setattr(merge_ready, "sweep", lambda *a, **k: got.append(k["seams"]) or [])
    fake = SimpleNamespace(gh=lambda *a: None, verify=lambda *a, **k: None)
    safe_merge.merge(tmp_path, [], base="main", slug=SLUG, settings=_settings(tmp_path),
                     seams=fake, actor="claude-duet-overseer")
    assert got[0].trusted_logins == frozenset({"rfd62794"}) and callable(got[0].builder)
