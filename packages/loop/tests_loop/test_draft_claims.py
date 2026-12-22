"""draft_claims: `agentflow claim-draft` so two installs never draft the same
directive (Directive_Draft_Claims_Directive.md).

Every external surface is an injected seam: git (fetch/ls-tree/ls-remote), gh
(open-PR evidence), mail_read/mail_send, and now. State is a tmp_path claims
file; no test touches a real repo, the hub, or the network.
"""

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import draft_claims, leases

NOW = 1_800_000_000.0          # 2027-01-15T08:00:00Z - fixed, zone-free
T0_ISO = "2027-01-15T04:40:00Z"  # 3 h 20 m before NOW


def _later(hours: float) -> str:
    return draft_claims._iso_utc(NOW + hours * 3600)


def settings(tmp_path, **kw):
    base = dict(name="cleanroom", source=tmp_path / "agentflow.toml",
                state_dir=tmp_path,
                collective={"peers": [{"install": "tower-b"},
                                      {"install": "personal-laptop"}]})
    base.update(kw)
    return SimpleNamespace(**base)


def git_no_evidence(repo, *args):
    """A remote with nothing: fetch ok, file absent everywhere."""
    joined = " ".join(str(a) for a in args)
    if "ls-remote" in joined:
        return 0, "abc123\trefs/heads/feature/unrelated\n"
    return 0, ""


def seams(tmp_path, *, git=git_no_evidence, gh=None, mail=None, sent=None,
          now=NOW):
    """seams.mail is canned messages; seams.mail_send records (to, text)."""
    sent = sent if sent is not None else []
    return SimpleNamespace(
        git=git,
        gh=gh or (lambda repo, *a: (0, "[]")),
        mail_read=mail if callable(mail) else (lambda s: mail or []),
        mail_send=lambda s, to, text: sent.append((to, text)) or 42,
        now=lambda: now)


def mail(text, *, sender="robert-claude-laptop", at=T0_ISO, mid=7):
    return {"id": mid, "from": sender, "at": at, "text": text}


def claims_file(state_dir) -> dict:
    try:
        return json.loads((Path(state_dir) / leases.CLAIMS_FILE)
                          .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def test_refuses_when_file_exists_on_main_pr_or_branch(tmp_path):
    st = settings(tmp_path)

    def on_main(repo, *args):
        joined = " ".join(str(a) for a in args)
        if "ls-remote" in joined:
            return 0, "abc\trefs/heads/x\n"
        if "ls-tree" in joined and "origin/main" in joined:
            return 0, "docs/directives/Foo_Directive.md\n"
        return 0, ""
    with pytest.raises(draft_claims.DraftClaimError, match="origin/main"):
        draft_claims.claim(st, "Foo", seams=seams(tmp_path, git=on_main),
                           actor="me")
    assert claims_file(tmp_path) == {}

    def on_pr(repo, *args):
        return 0, json.dumps([{"number": 123, "files": [
            {"path": "docs/directives/Foo_Directive.md"}]}])
    with pytest.raises(draft_claims.DraftClaimError, match="#123"):
        draft_claims.claim(st, "Foo", seams=seams(tmp_path, gh=on_pr),
                           actor="me")
    assert claims_file(tmp_path) == {}

    def on_branch(repo, *args):
        joined = " ".join(str(a) for a in args)
        if "ls-remote" in joined:
            return 0, "def456\trefs/heads/directive/foo-bar-directive\n"
        if "ls-tree" in joined and "origin/directive/foo-bar-directive" in joined:
            return 0, "docs/directives/Foo_Bar_Directive.md\n"
        return 0, ""
    with pytest.raises(draft_claims.DraftClaimError, match="origin/directive"):
        draft_claims.claim(st, "Foo_Bar",
                           seams=seams(tmp_path, git=on_branch), actor="me")
    assert claims_file(tmp_path) == {}


def test_competing_claim_mail_refuses_but_own_expired_released_do_not(tmp_path):
    st = settings(tmp_path)
    live = mail(f"CLAIMS Foo_Directive.md (drafting, robert-claude-laptop) "
                f"until {_later(10)} - nobody else start it")
    with pytest.raises(draft_claims.DraftClaimError,
                       match="robert-claude-laptop.*mail #7"):
        draft_claims.claim(st, "Foo", seams=seams(tmp_path, mail=[live]),
                           actor="me")
    assert claims_file(tmp_path) == {}

    # Own mail is not a conflict.
    own = mail(f"CLAIMS Foo_Directive.md (drafting, me) until {_later(10)}",
               sender="me")
    draft_claims.claim(st, "Foo", seams=seams(tmp_path, mail=[own]),
                       actor="me")
    (tmp_path / leases.CLAIMS_FILE).unlink()

    # An expired claim is not a conflict.
    expired = mail(f"CLAIMS Foo_Directive.md (drafting, robert-claude-laptop) "
                   f"until {_later(-1)}")
    draft_claims.claim(st, "Foo", seams=seams(tmp_path, mail=[expired]),
                       actor="me")
    (tmp_path / leases.CLAIMS_FILE).unlink()

    # A later RELEASES from the claimer cancels the claim.
    released = mail(f"RELEASES Foo_Directive.md (robert-claude-laptop)",
                    at="2027-01-15T06:00:00Z", mid=8)
    draft_claims.claim(st, "Foo",
                       seams=seams(tmp_path, mail=[live, released]),
                       actor="me")

    # --force takes it anyway, and the override is recorded.
    sent = []
    out = draft_claims.claim(st, "Foo_Bar", force=True,
                             seams=seams(tmp_path, mail=[mail(
                                 f"CLAIMS Foo_Bar_Directive.md (drafting, o) "
                                 f"until {_later(10)}", sender="o")],
                                 sent=sent),
                             actor="me")
    assert out["forced"] is True
    assert claims_file(tmp_path)["draft:Foo_Bar_Directive.md"]["forced"] is True
    assert "forced" in sent[0][1]


def test_success_records_lease_and_sends_claims_mail(tmp_path):
    st = settings(tmp_path)
    sent = []
    out = draft_claims.claim(st, "Foo", seams=seams(tmp_path, sent=sent),
                             actor="me")
    entry = claims_file(tmp_path)["draft:Foo_Directive.md"]
    assert entry["kind"] == "draft" and entry["holder"] == "me"
    assert entry["ttl_s"] == 6 * 3600                       # default --hours
    assert entry["expires_at"] == pytest.approx(NOW + 6 * 3600)
    assert out["until"] == draft_claims._iso_utc(NOW + 6 * 3600)
    peers = {to for to, _ in sent}
    assert peers == {"robert-claude-tower", "robert-claude-laptop"}
    assert sent[0][1].startswith(
        "CLAIMS Foo_Directive.md (drafting, me) until ")

    # --hours overrides; the draft lease may exceed the server's 1 h cap.
    out = draft_claims.claim(st, "Bar", hours=2,
                             seams=seams(tmp_path, sent=[]), actor="me")
    entry = claims_file(tmp_path)["draft:Bar_Directive.md"]
    assert entry["ttl_s"] == 7200 > leases.MAX_TTL_S
    assert out["hours"] == 2
    assert leases.MAX_TTL_S == 3600 < leases.DRAFT_MAX_TTL_S

    # A repeat own claim renews rather than refusing.
    out = draft_claims.claim(st, "Bar", hours=3,
                             seams=seams(tmp_path, sent=[]), actor="me")
    assert claims_file(tmp_path)["draft:Bar_Directive.md"]["ttl_s"] == 10800


def test_claim_expires_and_release_works(tmp_path):
    st = settings(tmp_path)
    draft_claims.claim(st, "Foo", seams=seams(tmp_path), actor="me")
    assert claims_file(tmp_path) != {}
    # TTL passes -> the read drops it, no sweep needed.
    assert leases.load(tmp_path, now=NOW + 7 * 3600) == {}
    # Re-claim then release: the lease goes and one RELEASES mail leaves.
    sent = []
    draft_claims.claim(st, "Foo", seams=seams(tmp_path, sent=sent), actor="me")
    out = draft_claims.release(st, "Foo",
                               seams=seams(tmp_path, sent=sent), actor="me")
    assert claims_file(tmp_path) == {}
    assert out["released"] is True
    assert any(text.startswith("RELEASES Foo_Directive.md")
               for _, text in sent)
    # Releasing a claim nobody holds refuses.
    with pytest.raises(draft_claims.DraftClaimError, match="no live draft"):
        draft_claims.release(st, "Nope", seams=seams(tmp_path), actor="me")


def test_unreachable_mail_or_gh_warns_and_continues(tmp_path):
    st = settings(tmp_path)
    out = draft_claims.claim(
        st, "Foo", actor="me",
        seams=seams(tmp_path, mail=lambda s: None,
                    gh=lambda repo, *a: (-1, "")))
    assert any("cross-install claim check was skipped" in w
               for w in out["warnings"])
    assert any("open-PR check was skipped" in w for w in out["warnings"])
    assert claims_file(tmp_path)["draft:Foo_Directive.md"]["holder"] == "me"

    # A mail_read that raises warns the same way.
    def boom(s):
        raise OSError("hub down")
    out = draft_claims.claim(st, "Baz", actor="me",
                             seams=seams(tmp_path, mail=boom))
    assert any("mailbox read failed" in w for w in out["warnings"])

    # A failed CLAIMS send warns but the local claim stands.
    def fail_send(s, to, text):
        raise OSError("no hub")
    out = draft_claims.claim(st, "Qux", actor="me",
                             seams=SimpleNamespace(
                                 git=git_no_evidence, gh=lambda r, *a: (0, "[]"),
                                 mail_read=lambda s: [], mail_send=fail_send,
                                 now=lambda: NOW))
    assert any("CLAIMS mail to" in w and "local claim stands" in w
               for w in out["warnings"])
    assert claims_file(tmp_path)["draft:Qux_Directive.md"]["holder"] == "me"


def test_lint_warns_on_missing_or_conflicting_claim(tmp_path):
    # seams must carry actor/state_dir for the advisory's own-claim checks.
    def ctx_full(*, git=git_no_evidence, mail=None, actor="me"):
        sm = seams(tmp_path, git=git, mail=mail)
        sm.actor = actor
        sm.state_dir = tmp_path
        return SimpleNamespace(workspace_root=tmp_path, repo="Repo",
                               protected=frozenset(), state=None, seams=sm)

    # New vs origin/main + no claim anywhere -> the advisory.
    assert draft_claims.lint_warnings("Foo_Directive.md", ctx_full()) == [
        "no draft claim for Foo_Directive.md: run agentflow claim-draft"]

    # Another actor's live CLAIMS mail -> the claimed-by warning.
    live = mail(f"CLAIMS Foo_Directive.md (drafting, robert-claude-laptop) "
                f"until {_later(10)}")
    warnings = draft_claims.lint_warnings(
        "Foo_Directive.md", ctx_full(mail=[live]))
    assert warnings == [f"Foo_Directive.md is claimed by "
                        f"robert-claude-laptop until {_later(10)}"]

    # Own lease or own CLAIMS mail -> covered, silent.
    draft_claims.claim(settings(tmp_path), "Foo",
                       seams=seams(tmp_path, sent=[]), actor="me")
    assert draft_claims.lint_warnings("Foo_Directive.md", ctx_full()) == []
    (tmp_path / leases.CLAIMS_FILE).unlink()
    own = mail(f"CLAIMS Foo_Directive.md (drafting, me) until {_later(10)}",
               sender="me")
    assert draft_claims.lint_warnings(
        "Foo_Directive.md", ctx_full(mail=[own])) == []

    # Already on origin/main -> silent; mail unreadable -> silent.
    on_main = lambda repo, *a: (
        (0, "docs/directives/Foo_Directive.md\n")
        if "ls-tree" in " ".join(map(str, a)) else (0, ""))
    assert draft_claims.lint_warnings(
        "Foo_Directive.md", ctx_full(git=on_main)) == []
    assert draft_claims.lint_warnings(
        "Foo_Directive.md", ctx_full(mail=lambda s: None)) == []


def test_create_path_advisory_never_fails_write(tmp_path, monkeypatch):
    from directive_queue_mcp import config, service

    monkeypatch.setattr(config, "WORKSPACE_ROOT", tmp_path)
    monkeypatch.setattr(config, "commit_status_enabled", lambda env=None: False)
    repo = tmp_path / "Repo"
    directives = repo / "docs" / "directives"
    directives.mkdir(parents=True)
    (repo / ".git").mkdir()          # discover_repos requires a .git marker
    (directives / "Parent_Directive.md").write_text(
        "# Parent\n\n<!-- queue:start -->\n## Queue\n\n"
        "| Field | Value |\n|---|---|\n"
        "| Status | In progress |\n| Assigned to | devin |\n"
        "| Branch | directive/parent |\n| Base branch | main |\n"
        "| Priority | normal |\n<!-- queue:end -->\n", encoding="utf-8")

    calls = []

    def advisory(repo_root, filename):
        calls.append(filename)
        return [f"no draft claim for {filename}: run agentflow claim-draft"]
    monkeypatch.setattr(draft_claims, "create_advisory", advisory)
    out = service.create("Repo", "Child", parent="Parent_Directive.md",
                         status="Queued", title="T", body="",
                         assigned_to="devin", actor="devin")
    assert "error" not in out and out["file"] is not None
    assert calls and out["warnings"] == [
        f"no draft claim for {out['file']}: run agentflow claim-draft"]

    # A raising advisory still cannot fail the write.
    monkeypatch.setattr(draft_claims, "create_advisory",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
    out = service.create("Repo", "Child2", parent="Parent_Directive.md",
                         status="Queued", title="T", body="",
                         assigned_to="devin", actor="devin")
    assert "error" not in out and "warnings" not in out


def test_utc_comparison(tmp_path):
    st = settings(tmp_path)
    # A mail stamped UTC must compare against a local-time now in UTC only:
    # a claim "until" one minute in the past is expired even though local
    # wall clocks differ by hours.
    expired_utc = mail(f"CLAIMS Foo_Directive.md (drafting, o) "
                       f"until {_later(-1 / 60)}", at=T0_ISO)
    draft_claims.claim(st, "Foo", seams=seams(tmp_path, mail=[expired_utc]),
                       actor="me")
    (tmp_path / leases.CLAIMS_FILE).unlink()

    live_utc = mail(f"CLAIMS Foo_Directive.md (drafting, o) "
                    f"until {_later(1 / 60)}", at=T0_ISO)
    with pytest.raises(draft_claims.DraftClaimError):
        draft_claims.claim(st, "Foo", seams=seams(tmp_path, mail=[live_utc]),
                           actor="me")

    # A naive stamp is read as UTC (mail stamps are UTC per the clock rule).
    naive = draft_claims._parse_dt("2027-01-15T08:00:00")
    zoned = draft_claims._parse_dt("2027-01-15T08:00:00Z")
    assert naive == zoned == NOW
    aware = draft_claims._parse_dt("2027-01-15T09:00:00+01:00")
    assert aware == NOW
