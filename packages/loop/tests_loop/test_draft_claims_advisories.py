"""draft_claims_advisories: the warn-only layer over draft claims.

The public surfaces are lint_warnings() and create_advisory(); both must stay
silent whenever evidence is unavailable rather than inventing a warning. The
git/mail/config surfaces are injected seams or monkeypatched here - no test
touches a real repository, mailbox, or install config.
"""

from types import SimpleNamespace

from agentflow_loop import config, leases
from agentflow_loop import draft_claims_advisories as advisories

NOW = 1_800_000_000.0            # 2027-01-15T08:00:00Z - fixed, zone-free
T0_ISO = "2027-01-15T04:40:00Z"  # 3 h 20 m before NOW
UNTIL_ISO = "2027-01-15T18:00:00Z"  # 10 h after NOW
FILE = "Foo_Directive.md"
MISSING = f"no draft claim for {FILE}: run agentflow claim-draft"


def missing_config(monkeypatch):
    def boom():
        raise OSError("no install config")
    monkeypatch.setattr(config, "load", boom)


def claim_mail(actor="robert-claude-laptop", until=UNTIL_ISO):
    return {"id": 7, "from": actor, "at": T0_ISO,
            "text": f"CLAIMS {FILE} (drafting, {actor}) until {until}"}


def write_lease(state_dir, holder="me", expires_at=NOW + 3600):
    return leases.save(state_dir, {
        f"{leases.DRAFT_KIND}:{FILE}": {
            "kind": leases.DRAFT_KIND, "key": FILE, "holder": holder,
            "ttl_s": 3600, "claimed_at": NOW, "expires_at": expires_at,
        }
    })


def seam_set(*, git, mail=None, actor="me", state_dir=None, now=lambda: NOW):
    return SimpleNamespace(
        git=git,
        mail_read=mail if callable(mail) else (lambda s: mail or []),
        actor=actor,
        state_dir=state_dir,
        now=now)


def lint_ctx(tmp_path, seams):
    return SimpleNamespace(workspace_root=tmp_path, repo="Repo", seams=seams)


def empty_git(repo, *args):
    return 0, ""


def main_git(repo, *args):
    return 0, f"docs/directives/{FILE}\n"


def failed_git(repo, *args):
    return 1, "no origin"


def raising_git(repo, *args):
    raise OSError("git missing")


def test_advisory_reports_missing_and_competing_claims():
    assert advisories._advisory(
        FILE, state_dir=None, actor="me", mail_read=lambda: [], now=NOW
    ) == [MISSING]

    warnings = advisories._advisory(
        FILE, state_dir=None, actor="me",
        mail_read=lambda: [claim_mail()], now=NOW)
    assert warnings == [
        f"{FILE} is claimed by robert-claude-laptop until {UNTIL_ISO}"]


def test_advisory_lease_boundaries_and_own_claims_are_silent(tmp_path):
    assert write_lease(tmp_path, holder="me")
    assert advisories._advisory(
        FILE, state_dir=tmp_path, actor="me",
        mail_read=lambda: [claim_mail()], now=NOW) == []

    # Before the actor resolves, any live lease on this install still covers it.
    assert advisories._advisory(
        FILE, state_dir=tmp_path, actor=None, mail_read=lambda: [], now=NOW) == []

    # Another holder's lease is evidence of a conflict, not coverage for me.
    assert write_lease(tmp_path, holder="someone-else")
    assert advisories._advisory(
        FILE, state_dir=tmp_path, actor="me", mail_read=lambda: [], now=NOW
    ) == [MISSING]

    # An expires_at exactly at now is already dead, so the advisory returns.
    assert write_lease(tmp_path, holder="me", expires_at=NOW)
    assert advisories._advisory(
        FILE, state_dir=tmp_path, actor="me", mail_read=lambda: [], now=NOW
    ) == [MISSING]

    # Without a lease, this actor's own live CLAIMS mail is coverage too.
    assert leases.save(tmp_path, {})
    own = claim_mail(actor="me")
    assert advisories._advisory(
        FILE, state_dir=tmp_path, actor="me", mail_read=lambda: [own],
        now=NOW) == []


def test_advisory_degrades_to_silence_when_mail_cannot_answer():
    assert advisories._advisory(
        FILE, state_dir=None, actor="me", mail_read=None, now=NOW) == []

    def boom():
        raise OSError("hub down")
    assert advisories._advisory(
        FILE, state_dir=None, actor="me", mail_read=boom, now=NOW) == []
    assert advisories._advisory(
        FILE, state_dir=None, actor="me", mail_read=lambda: None, now=NOW) == []


def test_live_ctx_prefers_seams_and_wraps_mail_with_settings(monkeypatch,
                                                            tmp_path):
    settings = SimpleNamespace(state_dir=tmp_path / "settings-state")
    monkeypatch.setattr(config, "load", lambda: settings)
    seen = []

    def read(settings_arg):
        seen.append(settings_arg)
        return []

    seam_state = tmp_path / "seam-state"
    seams = SimpleNamespace(state_dir=seam_state, actor="seam-actor",
                            mail_read=read)
    state_dir, actor, mail_read = advisories._live_ctx(seams)
    assert state_dir == seam_state
    assert actor == "seam-actor"
    assert mail_read() == []
    assert seen == [settings]


def test_live_ctx_falls_back_to_settings(monkeypatch, tmp_path):
    settings = SimpleNamespace(state_dir=tmp_path)
    monkeypatch.setattr(config, "load", lambda: settings)
    monkeypatch.setattr(advisories, "_actor", lambda s: "settings-actor")
    seen = []

    def read(settings_arg):
        seen.append(settings_arg)
        return []
    monkeypatch.setattr(advisories, "_mail_read", read)

    state_dir, actor, mail_read = advisories._live_ctx(SimpleNamespace())
    assert state_dir == tmp_path
    assert actor == "settings-actor"
    assert mail_read() == []
    assert seen == [settings]


def test_live_ctx_resolution_failures_degrade_to_none(monkeypatch, tmp_path):
    settings = SimpleNamespace(state_dir=tmp_path)
    monkeypatch.setattr(config, "load", lambda: settings)

    def bad_actor(settings_arg):
        raise OSError("no actor")
    monkeypatch.setattr(advisories, "_actor", bad_actor)
    state_dir, actor, mail_read = advisories._live_ctx(SimpleNamespace())
    assert state_dir == tmp_path
    assert actor is None
    assert callable(mail_read)

    missing_config(monkeypatch)
    seen = []

    def read(settings_arg):
        seen.append(settings_arg)
        return []
    state_dir, actor, mail_read = advisories._live_ctx(
        SimpleNamespace(mail_read=read))
    assert state_dir is None and actor is None
    assert mail_read() == []
    assert seen == [None]
    assert advisories._live_ctx(SimpleNamespace()) == (None, None, None)


def test_lint_warnings_git_failures_and_existing_files_are_silent(
        monkeypatch, tmp_path):
    missing_config(monkeypatch)
    for git in (raising_git, failed_git, main_git):
        seams = seam_set(git=git)
        assert advisories.lint_warnings(
            FILE, lint_ctx(tmp_path, seams)) == []


def test_lint_warnings_new_file_queries_origin_main_and_advises(
        monkeypatch, tmp_path):
    missing_config(monkeypatch)
    calls = []

    def git(repo, *args):
        calls.append((repo, args))
        return 0, ""
    seams = seam_set(git=git)
    warnings = advisories.lint_warnings(FILE, lint_ctx(tmp_path, seams))
    assert warnings == [MISSING]
    assert calls == [(
        tmp_path / "Repo",
        ("ls-tree", "--name-only", "origin/main", "--",
         f"docs/directives/{FILE}"))]


def test_lint_warnings_accepts_scalar_now_and_uses_own_lease(
        monkeypatch, tmp_path):
    missing_config(monkeypatch)
    assert write_lease(tmp_path, holder="me")
    seams = seam_set(git=empty_git, state_dir=tmp_path, now=NOW)
    assert advisories.lint_warnings(FILE, lint_ctx(tmp_path, seams)) == []

    assert leases.save(tmp_path, {})
    assert advisories.lint_warnings(
        FILE, lint_ctx(tmp_path, seams)) == [MISSING]


def test_create_advisory_git_failures_and_existing_files_are_silent(
        monkeypatch, tmp_path):
    missing_config(monkeypatch)
    repo = tmp_path / "Repo"
    for git in (raising_git, failed_git, main_git):
        assert advisories.create_advisory(
            repo, FILE, seams=seam_set(git=git)) == []


def test_create_advisory_new_file_queries_origin_main_and_advises(
        monkeypatch, tmp_path):
    missing_config(monkeypatch)
    calls = []

    def git(repo, *args):
        calls.append((repo, args))
        return 0, ""
    repo = tmp_path / "Repo"
    warnings = advisories.create_advisory(
        repo, FILE, seams=seam_set(git=git))
    assert warnings == [MISSING]
    assert calls == [(
        repo,
        ("ls-tree", "--name-only", "origin/main", "--",
         f"docs/directives/{FILE}"))]


def test_create_advisory_reports_a_competing_claim(monkeypatch, tmp_path):
    missing_config(monkeypatch)
    warnings = advisories.create_advisory(
        tmp_path / "Repo", FILE,
        seams=seam_set(git=empty_git, mail=[claim_mail()]))
    assert warnings == [
        f"{FILE} is claimed by robert-claude-laptop until {UNTIL_ISO}"]
