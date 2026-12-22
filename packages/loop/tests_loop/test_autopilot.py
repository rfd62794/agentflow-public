"""autopilot.py: Robert's signed, expiring, named-grant record under docs/autopilot/
(Autopilot_Mode_Directive, phase 1: record + CLI + doctor, deliberately inert -
no gate consumes active() yet). Every key here is a throwaway made under tmp_path;
the "repo" is a tmp_path directory holding docs/identity/ + docs/autopilot/."""

import tomllib
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from agentflow_loop import autopilot, cli, doctor
from directive_queue_mcp import identity

NOW = datetime(2026, 9, 24, 22, 40).astimezone()
LATER = NOW + timedelta(hours=4)


def install(tmp_path, name="personal-laptop"):
    """A throwaway install: a state_dir with a fresh identity key pair."""
    st = SimpleNamespace(name=name, state_dir=tmp_path / f"state-{name}")
    st.paths = identity.init(st.state_dir, st.name)
    return st


def repo_with(tmp_path, *installs):
    """A fake repo root carrying each install's published key directory."""
    repo = tmp_path / "repo"
    for st in installs:
        identity.publish(st.paths, repo)
    return repo


def _signed_record(st, grants=("safe_merges",), since=NOW, until=LATER):
    rec = {"set_by": st.name, "since": since.isoformat(), "until": until.isoformat(),
           "grants": list(grants)}
    rec["sig"] = identity.sign(autopilot.canonical(rec), st.paths.sign_key)
    return rec


# --- on(): the write path, Robert-only ---------------------------------------


def test_on_writes_a_signed_record_under_docs_autopilot(tmp_path):
    st = install(tmp_path)
    repo = repo_with(tmp_path, st)
    path = autopilot.on(st, LATER, ("safe_merges", "done_marks"),
                        actor="robert-claude", now=NOW, repo=repo)
    assert path == repo / "docs" / "autopilot" / "personal-laptop.toml"
    rec = tomllib.loads(path.read_text(encoding="utf-8"))
    assert rec["set_by"] == "personal-laptop"
    assert datetime.fromisoformat(rec["since"]) == NOW
    assert datetime.fromisoformat(rec["until"]) == LATER
    assert rec["grants"] == ["safe_merges", "done_marks"]
    assert rec["sig"]
    state = autopilot.verify_record(rec, repo, now=NOW)
    assert state == autopilot.AutopilotState(set_by="personal-laptop", since=NOW,
                                           until=LATER, grants=("safe_merges", "done_marks"))


def test_on_refuses_everything_but_a_human_actor(tmp_path):
    st = install(tmp_path)
    repo = repo_with(tmp_path, st)
    for actor in ("devin-laptop", "agentflow-tick", "devin-overseer", "claude",
                  "robert-claude-mallory"):   # no robert-claude-* prefix shortcut
        with pytest.raises(autopilot.AutopilotError):
            autopilot.on(st, LATER, ("safe_merges",), actor=actor, now=NOW, repo=repo)
    assert not (repo / "docs" / "autopilot").exists()


def test_every_human_actor_may_set(tmp_path):
    st = install(tmp_path)
    repo = repo_with(tmp_path, st)
    for i, actor in enumerate(("robert-claude", "robert-claude-laptop",
                               "robert-claude-tower", "robert-claude-cleanroom",
                               "tobor-chat", "robert-slack")):
        path = autopilot.on(st, LATER, ("safe_merges",), actor=actor,
                            now=NOW + timedelta(minutes=i), repo=repo)
        assert path.exists()


def test_on_refuses_an_unknown_grant_name(tmp_path):
    st = install(tmp_path)
    repo = repo_with(tmp_path, st)
    with pytest.raises(autopilot.AutopilotError, match="not in the catalogue"):
        autopilot.on(st, LATER, ("safe_merges", "fly_the_plane"),
                     actor="robert-claude", now=NOW, repo=repo)
    assert not (repo / "docs" / "autopilot").exists()


def test_on_refuses_a_past_until_and_no_grants(tmp_path):
    st = install(tmp_path)
    repo = repo_with(tmp_path, st)
    with pytest.raises(autopilot.AutopilotError, match="not in the future"):
        autopilot.on(st, NOW - timedelta(minutes=1), ("safe_merges",),
                     actor="robert-claude", now=NOW, repo=repo)
    with pytest.raises(autopilot.AutopilotError, match="no grants"):
        autopilot.on(st, LATER, (), actor="robert-claude", now=NOW, repo=repo)
    assert not (repo / "docs" / "autopilot").exists()


# --- read_record / verify_record: every failure reads as absent ---------------


def test_read_record_is_none_on_missing_or_malformed(tmp_path):
    repo = tmp_path / "repo"
    assert autopilot.read_record(repo, "personal-laptop") is None
    d = repo / "docs" / "autopilot"
    d.mkdir(parents=True)
    (d / "personal-laptop.toml").write_text("not toml {{{", encoding="utf-8")
    assert autopilot.read_record(repo, "personal-laptop") is None


def test_verify_record_needs_the_signature_and_the_published_key(tmp_path):
    st = install(tmp_path)
    repo = repo_with(tmp_path, st)
    unsigned = _signed_record(st)
    del unsigned["sig"]
    assert autopilot.verify_record(unsigned, repo, now=NOW) is None
    # a correctly-signed record is still absent where the setter's key was never published
    signed = _signed_record(st)
    assert autopilot.verify_record(signed, tmp_path / "no-keys-repo", now=NOW) is None


def test_verify_record_refuses_a_tampered_record_and_an_expired_one(tmp_path):
    st = install(tmp_path)
    repo = repo_with(tmp_path, st)
    tampered = _signed_record(st)
    tampered["grants"] = ["tower_config"]            # widened after signing
    assert autopilot.verify_record(tampered, repo, now=NOW) is None
    expired = _signed_record(st, until=NOW - timedelta(minutes=1))
    assert autopilot.verify_record(expired, repo, now=NOW) is None
    assert autopilot.verify_record(expired, repo, now=NOW - timedelta(hours=1)) is not None


def test_verify_record_drops_unknown_grants_but_keeps_the_valid_ones(tmp_path):
    st = install(tmp_path)
    repo = repo_with(tmp_path, st)
    rec = _signed_record(st, ("safe_merges", "fly_the_plane", "done_marks"))
    state = autopilot.verify_record(rec, repo, now=NOW)
    assert state is not None
    assert state.grants == ("safe_merges", "done_marks")


def test_verify_record_is_none_for_a_forged_set_by(tmp_path):
    st = install(tmp_path)
    mallory = install(tmp_path, "mallory-box")
    repo = repo_with(tmp_path, st, mallory)
    # mallory's own record verifies; a record claiming personal-laptop's name
    # but signed by mallory's key does not - the sig is checked under set_by's key
    forged = dict(_signed_record(mallory), set_by="personal-laptop")
    forged["sig"] = identity.sign(autopilot.canonical(forged), mallory.paths.sign_key)
    assert autopilot.verify_record(forged, repo, now=NOW) is None


# --- active(): the one read every gate will make ------------------------------


def test_active_returns_the_record_that_names_the_grant(tmp_path):
    st = install(tmp_path)
    repo = repo_with(tmp_path, st)
    assert autopilot.active("safe_merges", repo=repo, now=NOW) is None
    autopilot.on(st, LATER, ("safe_merges",), actor="robert-claude", now=NOW, repo=repo)
    state = autopilot.active("safe_merges", repo=repo, now=NOW)
    assert state is not None and state.set_by == "personal-laptop"
    assert autopilot.active("done_marks", repo=repo, now=NOW) is None
    assert autopilot.active("safe_merges", repo=repo,
                            now=LATER + timedelta(seconds=1)) is None


def test_active_never_raises_on_garbage_records(tmp_path):
    repo = tmp_path / "repo"
    d = repo / "docs" / "autopilot"
    d.mkdir(parents=True)
    (d / "junk.toml").write_text("{{{ not toml", encoding="utf-8")
    (d / "half.toml").write_text('set_by = "ghost"\n', encoding="utf-8")
    assert autopilot.active("safe_merges", repo=repo, now=NOW) is None
    assert autopilot.active("safe_merges", repo=tmp_path / "gone", now=NOW) is None


def test_two_active_records_from_two_installs_both_count(tmp_path):
    """A1: more than one setter may hold a record - active() answers by grant."""
    st = install(tmp_path)
    tower = install(tmp_path, "tower-b")
    repo = repo_with(tmp_path, st, tower)
    autopilot.on(st, LATER, ("safe_merges",), actor="robert-claude", now=NOW, repo=repo)
    autopilot.on(tower, LATER, ("tower_config",), actor="robert-claude", now=NOW, repo=repo)
    assert autopilot.active("safe_merges", repo=repo, now=NOW).set_by == "personal-laptop"
    assert autopilot.active("tower_config", repo=repo, now=NOW).set_by == "tower-b"


# --- off(): closing a record early --------------------------------------------


def test_off_rewrites_until_to_now_and_resigns(tmp_path):
    st = install(tmp_path)
    repo = repo_with(tmp_path, st)
    path = autopilot.on(st, LATER, ("safe_merges",), actor="robert-claude", now=NOW, repo=repo)
    closed = autopilot.off(st, actor="robert-claude", now=NOW + timedelta(hours=1), repo=repo)
    assert closed == path
    rec = autopilot.read_record(repo, "personal-laptop")
    assert datetime.fromisoformat(rec["until"]) == NOW + timedelta(hours=1)
    assert autopilot.active("safe_merges", repo=repo, now=NOW + timedelta(hours=1)) is None
    state, reason = autopilot._verify(rec, repo, now=NOW + timedelta(hours=1))
    assert state is None and reason == "expired"          # still signed; merely over


def test_off_refuses_without_a_record_or_for_a_non_human(tmp_path):
    st = install(tmp_path)
    repo = repo_with(tmp_path, st)
    with pytest.raises(autopilot.AutopilotError, match="no active"):
        autopilot.off(st, actor="robert-claude", now=NOW, repo=repo)
    autopilot.on(st, LATER, ("safe_merges",), actor="robert-claude", now=NOW, repo=repo)
    with pytest.raises(autopilot.AutopilotError):
        autopilot.off(st, actor="devin-laptop", now=NOW, repo=repo)
    assert autopilot.active("safe_merges", repo=repo, now=NOW) is not None


# --- status_line / report -----------------------------------------------------


def test_status_line(tmp_path):
    st = install(tmp_path)
    repo = repo_with(tmp_path, st)
    assert autopilot.status_line(repo, NOW) == "autopilot=off"
    autopilot.on(st, LATER, ("safe_merges", "done_marks"), actor="robert-claude",
                 now=NOW, repo=repo)
    line = autopilot.status_line(repo, NOW)
    assert line.startswith("autopilot=on") and "set_by=personal-laptop" in line
    assert "grants=safe_merges,done_marks" in line and "until=" in line
    assert autopilot.status_line(repo, LATER + timedelta(hours=1)) == "autopilot=off"


def test_report_says_so_when_nothing_is_recorded(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    assert autopilot.report(repo, workspace=tmp_path, now=NOW) == \
        "no autopilot-gated actions recorded"


def test_report_collects_queue_log_and_brief_lines_since_the_record(tmp_path):
    st = install(tmp_path)
    repo = repo_with(tmp_path, st)
    autopilot.on(st, LATER, ("safe_merges",), actor="robert-claude", now=NOW, repo=repo)
    ws = tmp_path / "ws"
    directives = ws / "other-repo" / "docs" / "directives"
    directives.mkdir(parents=True)
    (ws / "other-repo" / ".git").mkdir()
    (directives / "d.md").write_text(
        "# D\n\n<!-- queue:start -->\n## Queue\n\n| Field | Value |\n|---|---|\n"
        "| Status | Review |\n\n**Status log**\n"
        "- 2026-09-24 21:00 · devin-laptop · In progress → Review — autopilot:done_marks closed #9\n"
        "- 2026-09-24 23:00 · devin-laptop · In progress → Review — autopilot:safe_merges merged #12\n"
        "<!-- queue:end -->\n", encoding="utf-8")
    brief = tmp_path / "brief.md"
    brief.write_text("- [2026-09-24 21:30] claude: autopilot:safe_merges too early\n"
                     "- [2026-09-24 23:30] claude: autopilot:done_marks closed D\n",
                     encoding="utf-8")
    # the record's `since` (22:40) bounds the window: the two 21:xx lines drop
    out = autopilot.report(repo, workspace=ws, brief_path=brief, now=NOW)
    lines = out.splitlines()
    assert len(lines) == 2
    assert "merged #12" in lines[0] and "closed D" in lines[1]   # oldest first
    # an explicit since widens the window back over them
    out = autopilot.report(repo, since=NOW - timedelta(hours=3), workspace=ws,
                           brief_path=brief, now=NOW)
    assert len(out.splitlines()) == 4


# --- the CLI verbs ------------------------------------------------------------


def _write_config(tmp_path, monkeypatch, name="t"):
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f"""
[install]
name = "{name}"
workspace = "{ws.as_posix()}"
state_dir = "{(tmp_path / 'state').as_posix()}"
[approvers]
humans = ["robert"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "o"
[accounts.devin]
team_id = "d"
[budget]
claude_roots = []
devin_sessions_db = "{(tmp_path / 'no-such-sessions.db').as_posix()}"
openclaw_db = "{(tmp_path / 'no-such-modelcatalog.db').as_posix()}"
""", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    return SimpleNamespace(name=name, state_dir=tmp_path / "state",
                           workspace=ws)


def _fake_repo(tmp_path, monkeypatch, st):
    """A fake checkout: a fresh throwaway identity key, published into
    docs/identity/, with REPO_ROOT monkeypatched at it."""
    from agentflow_loop import config
    repo = tmp_path / "repo"
    identity.publish(identity.init(st.state_dir, st.name), repo)
    monkeypatch.setattr(config, "REPO_ROOT", repo)
    return repo


def test_cli_on_status_off_against_a_fake_docs_autopilot(tmp_path, monkeypatch, capsys):
    st = _write_config(tmp_path, monkeypatch)
    repo = _fake_repo(tmp_path, monkeypatch, st)
    assert cli.main(["autopilot", "status"]) == 0
    assert "autopilot=off" in capsys.readouterr().out
    until = (datetime.now().astimezone() + timedelta(hours=2)).isoformat()
    assert cli.main(["autopilot", "on", "--until", until, "--grant", "safe_merges"]) == 0
    assert "wrote" in capsys.readouterr().out
    assert (repo / "docs" / "autopilot" / "t.toml").exists()
    assert cli.main(["autopilot", "status"]) == 0
    out = capsys.readouterr().out
    assert "autopilot=on" in out and "set_by=t" in out and "grants=safe_merges" in out
    assert cli.main(["autopilot", "off"]) == 0
    assert cli.main(["autopilot", "status"]) == 0
    assert "autopilot=off" in capsys.readouterr().out


def test_cli_on_accepts_a_power_style_duration(tmp_path, monkeypatch, capsys):
    st = _write_config(tmp_path, monkeypatch)
    repo = _fake_repo(tmp_path, monkeypatch, st)
    assert cli.main(["autopilot", "on", "--until", "4h", "--grant", "done_marks"]) == 0
    capsys.readouterr()
    rec = autopilot.read_record(repo, "t")
    assert rec is not None and rec["grants"] == ["done_marks"]
    assert datetime.fromisoformat(rec["until"]) > datetime.now().astimezone()


def test_cli_refuses_a_non_human_actor(tmp_path, monkeypatch, capsys):
    st = _write_config(tmp_path, monkeypatch)
    _fake_repo(tmp_path, monkeypatch, st)
    monkeypatch.setenv("DQ_ACTOR", "devin-laptop")
    until = (datetime.now().astimezone() + timedelta(hours=2)).isoformat()
    assert cli.main(["autopilot", "on", "--until", until, "--grant", "safe_merges"]) == 2
    assert "autopilot:" in capsys.readouterr().err
    assert cli.main(["autopilot", "off"]) == 2


def test_cli_on_refuses_a_bad_until(tmp_path, monkeypatch, capsys):
    st = _write_config(tmp_path, monkeypatch)
    _fake_repo(tmp_path, monkeypatch, st)
    assert cli.main(["autopilot", "on", "--until", "soon", "--grant", "safe_merges"]) == 2
    assert "bad --until" in capsys.readouterr().err


def test_cli_report(tmp_path, monkeypatch, capsys):
    st = _write_config(tmp_path, monkeypatch)
    _fake_repo(tmp_path, monkeypatch, st)
    assert cli.main(["autopilot", "report"]) == 0
    assert "no autopilot-gated actions recorded" in capsys.readouterr().out


def test_power_output_carries_the_autopilot_line(tmp_path, monkeypatch, capsys):
    """The statusline surface (3.8): `agentflow power` ends with the one
    autopilot.status_line line, so the same line shows everywhere power does."""
    st = _write_config(tmp_path, monkeypatch)
    _fake_repo(tmp_path, monkeypatch, st)
    assert cli.main(["power"]) == 0
    assert "autopilot=off" in capsys.readouterr().out


# --- doctor's finding (3.7) ---------------------------------------------------


def test_doctor_autopilot_off_by_default(tmp_path):
    assert doctor.autopilot_checks(repo=tmp_path / "repo", now=NOW) == \
        [(True, "autopilot: off (no records)")]


def test_doctor_names_the_active_grants_setter_and_time_left(tmp_path):
    st = install(tmp_path)
    repo = repo_with(tmp_path, st)
    autopilot.on(st, LATER, ("safe_merges", "done_marks"), actor="robert-claude",
                 now=NOW, repo=repo)
    [row] = doctor.autopilot_checks(repo=repo, now=NOW)
    ok, msg = row
    assert ok and "personal-laptop" in msg and "safe_merges, done_marks" in msg
    assert "3h59m left" in msg or "4h00m left" in msg


def test_doctor_names_why_a_record_does_not_verify(tmp_path):
    st = install(tmp_path)
    repo = repo_with(tmp_path, st)
    d = repo / "docs" / "autopilot"
    d.mkdir(parents=True)
    rec = _signed_record(st)
    rec["grants"] = ["tower_config"]                    # tampered after signing
    (d / "personal-laptop.toml").write_text(autopilot._render(rec), encoding="utf-8")
    [row] = doctor.autopilot_checks(repo=repo, now=NOW)
    assert row[0] is False and "did not verify" in row[1] and "bad signature" in row[1]
    # expired is not a failure - the grant simply lapsed
    expired = dict(_signed_record(st, until=NOW - timedelta(hours=1)))
    (d / "personal-laptop.toml").write_text(autopilot._render(expired), encoding="utf-8")
    [row] = doctor.autopilot_checks(repo=repo, now=NOW)
    assert row == (True, "autopilot: personal-laptop.toml expired")


def test_doctor_warns_when_two_setters_hold_active_records(tmp_path):
    st = install(tmp_path)
    tower = install(tmp_path, "tower-b")
    repo = repo_with(tmp_path, st, tower)
    autopilot.on(st, LATER, ("safe_merges",), actor="robert-claude", now=NOW, repo=repo)
    autopilot.on(tower, LATER, ("tower_config",), actor="robert-claude", now=NOW, repo=repo)
    out = doctor.autopilot_checks(repo=repo, now=NOW)
    assert [ok for ok, _ in out][:2] == [True, True]
    assert out[-1][0] is False and "more than one setter" in out[-1][1]
