"""agentflow identity publish | peers | seal | open | rotate: a secret goes laptop -> cloud
as a note; rotate re-keys and signs the hand-over record."""

import os
from types import SimpleNamespace

from agentflow_loop import cli
from agentflow_loop import config as loop_config
from directive_queue_mcp import identity


def args(cmd, path=None, **kw):
    return SimpleNamespace(identity_cmd=cmd, path=path, to=kw.get("to"), name=kw.get("name"),
                           out=kw.get("out"), sealing=kw.get("sealing", False))


def test_a_secret_travels_as_a_note_and_is_never_printed(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "checkout"
    monkeypatch.setattr(loop_config, "REPO_ROOT", repo)
    laptop = SimpleNamespace(name="personal-laptop", state_dir=tmp_path / "laptop")
    cloud = SimpleNamespace(name="claude-cloud", state_dir=tmp_path / "cloud")
    for s in (laptop, cloud):
        identity.init(s.state_dir, s.name)
        assert cli._identity_step2(args("publish"), s, identity) == 0
    assert cli._identity_step2(args("peers"), laptop, identity) == 0
    assert "claude-cloud" in capsys.readouterr().out
    secret = tmp_path / "ts.key"
    secret.write_text("tskey-auth-VERYSECRET\n", encoding="utf-8")
    note = tmp_path / "note.enc.md"
    assert cli._identity_step2(args("seal", str(secret), to="claude-cloud", name="tailscale-key",
                                    out=str(note)), laptop, identity) == 0
    assert cli._identity_step2(args("open", str(note)), cloud, identity) == 0
    printed = capsys.readouterr().out
    assert "VERYSECRET" not in printed and "VERYSECRET" not in note.read_text(encoding="utf-8")
    assert (cloud.state_dir / "secrets" / "tailscale-key").read_text(encoding="utf-8") == \
        "tskey-auth-VERYSECRET\n"
    assert cli._identity_step2(args("seal", str(secret), to="tower-b"), laptop, identity) == 1
    assert "no public key for tower-b" in capsys.readouterr().out


def test_init_makes_both_pairs_and_upgrades_a_sealing_only_install(tmp_path, monkeypatch, capsys):
    """Relay_Message_Signing: one init makes the X25519 sealing pair and the Ed25519 signing
    pair; an install from before signing gets only the signing pair; peers shows both
    fingerprints, and "-" for a peer that has not published a signing key."""
    import pytest
    repo = tmp_path / "checkout"
    monkeypatch.setattr(loop_config, "REPO_ROOT", repo)
    cloud = SimpleNamespace(name="claude-cloud", state_dir=tmp_path / "cloud")
    p = identity.init(cloud.state_dir, cloud.name)
    assert p.key.exists() and p.sign_key.exists() and p.sign_pub.exists()
    if os.name != "nt":
        assert p.sign_key.stat().st_mode & 0o777 == 0o600
    with pytest.raises(identity.IdentityError, match="already has a key"):
        identity.init(cloud.state_dir, cloud.name)
    old = SimpleNamespace(name="personal-laptop", state_dir=tmp_path / "laptop")
    q = identity.paths(old.state_dir, old.name)
    identity.init(old.state_dir, old.name)
    seal_before = q.key.read_bytes()
    q.sign_key.unlink()
    q.sign_pub.unlink()                                  # as installed before signing existed
    assert cli._identity_step2(args("publish"), old, identity) == 0
    assert "no signing key yet" in capsys.readouterr().out
    identity.init(old.state_dir, old.name)                # the upgrade: signing pair only
    assert q.key.read_bytes() == seal_before and q.sign_key.exists()
    assert cli._identity_step2(args("publish"), cloud, identity) == 0
    assert (repo / "docs" / "identity" / "claude-cloud.pub.sign").read_text().startswith(
        "agentflow-ed25519 ")
    assert (repo / "docs" / "identity" / "claude-cloud.pub").read_text().count("\n") == 1
    capsys.readouterr()
    assert cli._identity_step2(args("peers"), cloud, identity) == 0
    lines = capsys.readouterr().out.splitlines()
    cloud_line = next(x for x in lines if x.startswith("claude-cloud"))
    laptop_line = next(x for x in lines if x.startswith("personal-laptop"))
    assert "seal " in cloud_line and "sign -" not in cloud_line
    assert laptop_line.endswith("sign -")                  # sealing key published, no signing yet


def test_rotate_appends_a_signed_record_and_prints_the_commit_line(tmp_path, monkeypatch,
                                                                   capsys):
    """`identity rotate` hands the signing key over: the record the old key signed lands in
    docs/identity, the output prints the git add line, and peers accepts the new key while
    the retired one is still warm."""
    import json
    repo = tmp_path / "checkout"
    monkeypatch.setattr(loop_config, "REPO_ROOT", repo)
    tower = SimpleNamespace(name="tower-b", state_dir=tmp_path / "tower")
    p = identity.init(tower.state_dir, tower.name)
    old_raw, _ = identity.load_sign_public(p.sign_pub)
    assert cli._identity_step2(args("publish"), tower, identity) == 0
    assert cli._identity_step2(args("rotate"), tower, identity) == 0
    out = capsys.readouterr().out
    assert "rotation.json" in out and "git add" in out
    recs = json.loads(
        (repo / "docs" / "identity" / "tower-b.rotation.json").read_text(encoding="utf-8"))
    assert len(recs) == 1 and recs[0]["old_fp"] == identity.fingerprint(old_raw)
    new_raw, _ = identity.load_sign_public(p.sign_pub)
    assert recs[0]["new_fp"] == identity.fingerprint(new_raw)
    known = identity.signers(repo)
    assert known["tower-b"] == [new_raw, old_raw]
    assert cli._identity_step2(args("rotate", sealing=True), tower, identity) == 0
    assert len(json.loads((repo / "docs" / "identity" / "tower-b.rotation.json")
                          .read_text(encoding="utf-8"))) == 2


def test_identity_rotate_help_documents_the_overlap_window(capsys):
    import pytest
    with pytest.raises(SystemExit) as exc:
        cli.main(["identity", "rotate", "--help"])
    assert exc.value.code == 0
    assert "rotation_overlap_days" in capsys.readouterr().out
