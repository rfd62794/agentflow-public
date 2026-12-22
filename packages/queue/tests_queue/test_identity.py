"""Install identity keys and sealed secrets. Every key here is a throwaway made under tmp_path."""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from directive_queue_mcp import identity


@pytest.fixture
def laptop(tmp_path):
    return identity.init(tmp_path / "laptop-state", "personal-laptop")


def test_init_writes_a_user_only_private_key_and_a_one_line_pub(laptop):
    assert laptop.key.name == "personal-laptop.key" and laptop.pub.name == "personal-laptop.pub"
    if os.name != "nt":
        assert laptop.key.stat().st_mode & 0o777 == 0o600
    raw, name = identity.load_public(laptop.pub)
    assert len(raw) == 32 and name == "personal-laptop"
    assert laptop.pub.read_text(encoding="ascii").startswith("agentflow-x25519 ")


def test_init_never_overwrites_an_existing_key(laptop):
    before = laptop.key.read_bytes()
    with pytest.raises(identity.IdentityError, match="already has a key"):
        identity.init(laptop.key.parent.parent, "personal-laptop")
    assert laptop.key.read_bytes() == before


def test_a_sealed_secret_opens_only_with_the_receivers_key(tmp_path, laptop):
    raw, _ = identity.load_public(laptop.pub)
    env = identity.seal(b"hub-token-123", raw, to="personal-laptop", sender="claude-cloud",
                        name="mailbox.token")
    assert b"hub-token-123" not in json.dumps(env).encode()             # ciphertext only
    assert identity.open_envelope(env, laptop.key) == b"hub-token-123"
    other = identity.init(tmp_path / "tower-state", "tower-b")
    with pytest.raises(identity.IdentityError, match="not this install's"):
        identity.open_envelope(env, other.key)


def test_each_seal_is_fresh(laptop):
    raw, _ = identity.load_public(laptop.pub)
    a = identity.seal(b"x", raw, to="personal-laptop")
    b = identity.seal(b"x", raw, to="personal-laptop")
    assert a["epk"] != b["epk"] and a["ct"] != b["ct"]


@pytest.mark.parametrize("field,value", [("ct", None), ("from", "mallory"), ("name", "evil"),
                                         ("nonce", None)])
def test_tampering_with_body_or_header_fails_authentication(laptop, field, value):
    raw, _ = identity.load_public(laptop.pub)
    env = identity.seal(b"secret", raw, to="personal-laptop", sender="claude-cloud", name="t")
    if value is None:                                  # flip one byte of a binary field
        blob = bytearray(identity._unb64(env[field]))
        blob[0] ^= 1
        env[field] = identity._b64(bytes(blob))
    else:
        env[field] = value
    with pytest.raises(identity.IdentityError, match="does not authenticate"):
        identity.open_envelope(env, laptop.key)


def test_a_wrong_version_or_malformed_envelope_is_refused(laptop):
    with pytest.raises(identity.IdentityError, match="this version can open"):
        identity.open_envelope({"v": 99}, laptop.key)


def test_a_private_key_readable_by_others_is_refused_where_modes_exist(laptop):
    raw, _ = identity.load_public(laptop.pub)
    env = identity.seal(b"s", raw, to="personal-laptop")
    os.chmod(laptop.key, 0o644)
    if os.name == "nt":
        # Windows reports no POSIX group/other bits (ACLs are install ops' business, as for
        # the fast-path token): the key still opens.
        assert identity.open_envelope(env, laptop.key) == b"s"
        return
    with pytest.raises(identity.IdentityError, match="readable by others"):
        identity.open_envelope(env, laptop.key)


@pytest.mark.parametrize("bad", ["", "ssh-ed25519 AAAA x", "agentflow-x25519 !!! x",
                                 "agentflow-x25519 AAAA x"])
def test_malformed_pub_lines_are_refused(bad):
    with pytest.raises(identity.IdentityError):
        identity.parse_pub(bad)


def test_install_names_are_checked(tmp_path):
    with pytest.raises(identity.IdentityError, match="lowercase"):
        identity.paths(tmp_path, "../escape")


def test_install_paths_follow_the_config(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f'[install]\nname = "tower-b"\nstate_dir = "{(tmp_path / "s").as_posix()}"\n',
                   encoding="utf-8")
    p = identity.install_paths({"AGENTFLOW_CONFIG": str(cfg)})
    assert p.key == tmp_path / "s" / "identity" / "tower-b.key"
    assert identity.install_paths({}) is None


# ---- step 2: the directory and sealed notes ------------------------------------------------

def test_publish_fills_the_directory_and_a_note_round_trips_to_a_private_file(tmp_path):
    import os
    import stat
    repo = tmp_path / "repo"
    laptop = identity.init(tmp_path / "laptop-state", "personal-laptop")
    cloud = identity.init(tmp_path / "cloud-state", "claude-cloud")
    for p in (laptop, cloud):
        identity.publish(p, repo)
    known = identity.directory(repo)
    assert set(known) == {"personal-laptop", "claude-cloud"}
    env = identity.seal(b"tskey-auth-SECRET", known["claude-cloud"], to="claude-cloud",
                        sender="personal-laptop", name="tailscale-key")
    note = identity.note_text(env)
    assert "tskey" not in note and "SECRET" not in note          # the note never carries it
    assert note.startswith("# Sealed secret for claude-cloud: tailscale-key")
    out = identity.open_to_file(identity.read_note(note), cloud.key, tmp_path / "secrets" / "ts")
    assert out.read_bytes() == b"tskey-auth-SECRET"
    if os.name != "nt":
        assert stat.S_IMODE(out.stat().st_mode) == 0o600
    identity.open_to_file(identity.read_note(note), cloud.key, out)         # replaces, no error
    with pytest.raises(identity.IdentityError, match="not this install's"):
        identity.open_to_file(identity.read_note(note), laptop.key, tmp_path / "wrong")


def test_the_directory_skips_malformed_and_misnamed_keys(tmp_path):
    d = tmp_path / "docs" / "identity"
    d.mkdir(parents=True)
    good = identity.init(tmp_path / "s", "tower-b")
    identity.publish(good, tmp_path)
    (d / "junk.pub").write_text("not a key\n", encoding="ascii")
    (d / "impostor.pub").write_text(good.pub.read_text(encoding="ascii"), encoding="ascii")
    assert set(identity.directory(tmp_path)) == {"tower-b"}
    with pytest.raises(identity.IdentityError, match="no sealed envelope"):
        identity.read_note("# nothing sealed here\n")


def test_the_status_document_and_the_roster_carry_the_public_key(tmp_path):
    from types import SimpleNamespace
    from agentflow_loop import collective, mailbox
    st = SimpleNamespace(state_dir=tmp_path / "s", name="tower-b")
    assert collective._identity(st) is None                   # no key yet: nothing claimed
    p = identity.init(st.state_dir, st.name)
    got = collective._identity(st)
    raw, _ = identity.load_public(p.pub)
    assert got == {"pub": p.pub.read_text(encoding="ascii").strip(),
                   "fingerprint": identity.fingerprint(raw)}
    store = mailbox.Store(tmp_path / "hub" / "mailbox.jsonl")
    from directive_queue_mcp import ids
    agent_id = ids.new_id()
    entry = store.register({"id": agent_id, "actor": "robert-claude-tower", "pub": got["pub"]})
    assert entry["pub"] == got["pub"]
    assert store.members()["robert-claude-tower"][0]["pub"] == got["pub"]
    with pytest.raises(mailbox.MailboxError, match="pub"):
        store.register({"id": ids.new_id(), "actor": "x", "pub": "not a key"})


# ---- declared actors (docs/identity/<install>.actors) -------------------------------------

def test_actors_reads_the_installs_declared_names(tmp_path):
    d = tmp_path / "docs" / "identity"
    d.mkdir(parents=True)
    (d / "tower-b.actors").write_text(
        "# the names tower-b may speak for\ntower-b\n\ndevin-tower-overseer\n",
        encoding="utf-8")
    assert identity.actors(tmp_path, "tower-b") == {"tower-b", "devin-tower-overseer"}
    # a missing file grants only the install's own literal name - never wider
    assert identity.actors(tmp_path, "no-file") == {"no-file"}
    assert identity.actors(tmp_path, "") == set()
    assert identity.speaks_for("tower-b", "devin-tower-overseer", tmp_path) is True
    assert identity.speaks_for("tower-b", "tower-b", tmp_path) is True
    assert identity.speaks_for("tower-b", "devin-laptop-overseer", tmp_path) is False
    assert identity.speaks_for("", "devin-tower-overseer", tmp_path) is False
    assert identity.speaks_for("tower-b", "", tmp_path) is False


def test_verdict_reason_names_why_a_message_fails(tmp_path):
    repo = tmp_path / "repo"
    tower = identity.init(tmp_path / "tower-state", "tower-b")
    identity.publish(tower, repo)
    (repo / "docs" / "identity" / "tower-b.actors").write_text(
        "tower-b\ndevin-tower-overseer\n", encoding="utf-8")
    known = identity.signers(repo)
    base = {"id": 1, "at": "t", "from": "devin-tower-overseer", "to": "x", "text": "hi"}
    good = {**base, "sig": identity.sign(identity.canonical(base), tower.sign_key),
            "sigkey": "tower-b"}
    assert identity.verdict(good, known, repo) is True
    assert identity.verdict_reason(good, known, repo) == "ok"
    assert identity.verdict({"id": 2}, known, repo) == "unsigned"
    assert identity.verdict_reason({"id": 2}, known, repo) == \
        "unsigned: no signature on this message"
    assert identity.verdict_reason({**good, "sigkey": "no-key"}, known, repo) == \
        "unsigned: no published signing key for 'no-key'"
    tampered = {**good, "text": "edited"}
    assert identity.verdict(tampered, known, repo) is False
    assert identity.verdict_reason(tampered, known, repo) == \
        "bad signature: does not authenticate at/from/to/text"
    spy = {**base, "from": "mallory"}
    spy = {**spy, "sig": identity.sign(identity.canonical(spy), tower.sign_key),
           "sigkey": "tower-b"}
    assert identity.verdict(spy, known, repo) is False
    assert identity.verdict_reason(spy, known, repo) == \
        "actor 'mallory' not declared by 'tower-b' (docs/identity/tower-b.actors)"


# ---- smart-rotate: signed key hand-overs (Smart_ID_Key_Rotate) -----------------------------

def _published(tmp_path, name="tower-b"):
    """A fresh install whose keys are published into <tmp_path>/repo's docs/identity."""
    repo = tmp_path / "repo"
    p = identity.init(tmp_path / f"{name}-state", name)
    identity.publish(p, repo)
    return p, repo


def _mail(msg, key_path, signer):
    m = dict(msg)
    m["sig"] = identity.sign(identity.canonical(m), key_path)
    m["sigkey"] = signer
    return m


def test_rotate_then_a_message_signed_by_the_new_key_verifies(tmp_path):
    """The record the OLD key signed is the proof the new key is the same install; the
    retired key stays warm inside the overlap window."""
    p, repo = _published(tmp_path)
    old_raw, _ = identity.load_sign_public(p.sign_pub)
    rec = identity.rotate(tmp_path / "tower-b-state", "tower-b", repo)
    assert rec["install"] == "tower-b" and rec["old_fp"] == identity.fingerprint(old_raw)
    rot = json.loads(identity.rotation_path(repo, "tower-b").read_text(encoding="utf-8"))
    assert rot == [rec]
    # the record is signed by the key it replaces, over every other field
    assert identity.verify(identity._record_payload(rec), rec["sig"], old_raw)
    assert rec["new_pub"].startswith("agentflow-ed25519 ")
    new_raw, _ = identity.load_sign_public(p.sign_pub)
    assert new_raw != old_raw and identity.fingerprint(new_raw) == rec["new_fp"]
    known = identity.signers(repo)
    assert known["tower-b"] == [new_raw, old_raw]        # current, then in-window retired
    base = {"id": 1, "at": "t", "from": "tower-b", "to": "x", "text": "hi"}
    assert identity.verdict(_mail(base, p.sign_key, "tower-b"), known, repo) is True
    prev = Path(str(p.sign_key) + ".prev")                  # the retired private key stays
    assert prev.exists()
    assert identity.verdict(_mail(base, prev, "tower-b"), known, repo) is True


def test_the_old_key_fails_past_the_overlap_window_with_key_retired(tmp_path):
    """Inside [identity] rotation_overlap_days (default 7) the retired key still verifies;
    past it the same message fails and the reason names when the key was retired."""
    p, repo = _published(tmp_path)
    identity.rotate(tmp_path / "tower-b-state", "tower-b", repo)
    prev = Path(str(p.sign_key) + ".prev")
    base = {"id": 1, "at": "t", "from": "tower-b", "to": "x", "text": "hi"}
    stale = _mail(base, prev, "tower-b")
    known = identity.signers(repo)
    assert identity.verdict(stale, known, repo) is True             # still in the window
    later = datetime.now(timezone.utc) + timedelta(days=8)
    known_later = identity.signers(repo, now=later)
    assert len(known_later["tower-b"]) == 1                      # warm key expired out
    assert identity.verdict(stale, known_later, repo) is False
    reason = identity.verdict_reason(stale, known_later, repo, now=later)
    assert reason == f"key retired {datetime.now(timezone.utc).date().isoformat()}"
    assert identity.verdict(_mail(base, p.sign_key, "tower-b"), known_later, repo) is True


def test_a_record_signed_by_the_wrong_key_is_ignored_and_names_the_break(tmp_path):
    """A forged link (signed by a stranger, not the key it claims to replace) ends the
    chain there: its key is never accepted, a later valid record is ignored with it, and
    verdict_reason names the broken link's fingerprint."""
    p, repo = _published(tmp_path)
    state = tmp_path / "tower-b-state"
    identity.rotate(state, "tower-b", repo)                        # k0 -> k1, a good link
    k1_raw, _ = identity.load_sign_public(p.sign_pub)
    eve = identity.init(tmp_path / "eve-state", "mallory")
    eve_raw, _ = identity.load_sign_public(eve.sign_pub)
    forged = {"install": "tower-b", "old_fp": identity.fingerprint(k1_raw),
              "new_fp": identity.fingerprint(eve_raw),
              "new_pub": identity.sign_line(eve_raw, "tower-b").strip(),
              "rotated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    forged["sig"] = identity.sign(identity._record_payload(forged), eve.sign_key)
    rot_path = identity.rotation_path(repo, "tower-b")
    records = json.loads(rot_path.read_text(encoding="utf-8"))
    records.append(forged)
    rot_path.write_text(json.dumps(records), encoding="utf-8")
    identity.rotate(state, "tower-b", repo)                        # k1 -> k2, after the break
    base = {"id": 1, "at": "t", "from": "tower-b", "to": "x", "text": "hi"}
    known = identity.signers(repo)
    assert k1_raw in known["tower-b"]                              # truncated tip
    assert eve_raw not in known["tower-b"]                         # the forged key never lands
    assert identity.load_sign_public(p.sign_pub)[0] not in known["tower-b"]  # k2 ignored too
    assert identity.verdict(_mail(base, Path(str(p.sign_key) + ".prev"),
                                  "tower-b"), known, repo) is True  # k1 still speaks
    fake = _mail(base, eve.sign_key, "tower-b")
    assert identity.verdict(fake, known, repo) is False
    assert identity.verdict_reason(fake, known, repo) == \
        f"rotation chain broken at {identity.fingerprint(k1_raw)}"


def test_two_rotations_chain_correctly(tmp_path):
    """k0 -> k1 -> k2: both retired keys verify inside the window, the tip is current."""
    p, repo = _published(tmp_path)
    state = tmp_path / "tower-b-state"
    k0_raw, _ = identity.load_sign_public(p.sign_pub)
    k0_priv = p.sign_key.read_bytes()                      # .prev will be overwritten below
    identity.rotate(state, "tower-b", repo)
    k1_raw, _ = identity.load_sign_public(p.sign_pub)
    identity.rotate(state, "tower-b", repo)
    k2_raw, _ = identity.load_sign_public(p.sign_pub)
    assert {identity.fingerprint(k) for k in (k0_raw, k1_raw, k2_raw)} == {
        r["new_fp"] for r in json.loads(
            identity.rotation_path(repo, "tower-b").read_text(encoding="utf-8"))
    } | {identity.fingerprint(k0_raw)}
    old = tmp_path / "k0.key"
    identity._write_private(old, k0_priv.decode())
    base = {"id": 1, "at": "t", "from": "tower-b", "to": "x", "text": "hi"}
    known = identity.signers(repo)
    assert known["tower-b"] == [k2_raw, k0_raw, k1_raw]
    for keyfile in (p.sign_key, Path(str(p.sign_key) + ".prev"), old):
        assert identity.verdict(_mail(base, keyfile, "tower-b"), known, repo) is True


def test_rotate_writes_files_but_never_touches_git(tmp_path):
    """The command hands the commit to the operator: no .git is touched or created, the
    genesis .pub.sign stays the chain's anchor, and the chain file is the only change."""
    from tests_queue.conftest import run_git
    p, repo = _published(tmp_path)
    run_git(tmp_path, "init", "-q", "-b", "main", str(repo))
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "published")
    anchor = (repo / "docs" / "identity" / "tower-b.pub.sign").read_bytes()
    identity.rotate(tmp_path / "tower-b-state", "tower-b", repo)
    assert run_git(repo, "rev-list", "--count", "HEAD") == "1\n"      # nothing committed
    status = run_git(repo, "status", "--porcelain").splitlines()
    assert status == ["?? docs/identity/tower-b.rotation.json"]    # one new file only
    assert (repo / "docs" / "identity" / "tower-b.pub.sign").read_bytes() == anchor


def test_rotate_requires_a_published_key_first(tmp_path):
    identity.init(tmp_path / "state", "tower-b")
    with pytest.raises(identity.IdentityError, match="identity publish"):
        identity.rotate(tmp_path / "state", "tower-b", tmp_path / "repo")


def test_a_sealed_envelope_to_the_old_sealing_key_opens_while_prev_exists(tmp_path):
    """--sealing rotates the X25519 pair too; the retired sealing key stays as <key>.prev
    so envelopes addressed to the old pub still open through the overlap."""
    p, repo = _published(tmp_path)
    old_pub, _ = identity.load_public(p.pub)
    env = identity.seal(b"in-flight secret", old_pub, to="tower-b", sender="claude-cloud")
    identity.rotate(tmp_path / "tower-b-state", "tower-b", repo, sealing=True)
    prev = Path(str(p.key) + ".prev")
    assert prev.exists()
    assert identity.open_envelope(env, p.key) == b"in-flight secret"   # via the .prev fallback
    new_pub, _ = identity.load_public(p.pub)
    assert new_pub != old_pub
    prev.unlink()                                                      # the overlap ended
    with pytest.raises(identity.IdentityError, match="not this install's"):
        identity.open_envelope(env, p.key)


# ---- revocation: a commit revokes a key, never a signature (Revoke_Doctor §3.1) ----------

def test_a_revoked_key_fails_with_key_revoked_reason(tmp_path):
    """`agentflow identity revoke` writes <install>.revoked; signers() drops the
    fingerprint and a message that key signed fails with `key revoked <date>:
    <reason>` - the record is unsigned on purpose: nothing a stolen key signs
    can revoke, and nothing it signs verifies once Robert's commit lands."""
    from directive_queue_mcp import revocation
    p, repo = _published(tmp_path)
    base = {"id": 1, "at": "t", "from": "tower-b", "to": "x", "text": "hi"}
    signed = _mail(base, p.sign_key, "tower-b")
    path, rec = revocation.revoke(repo, "tower-b", reason="laptop stolen")
    assert path.name == "tower-b.revoked"
    assert rec["fp"] == revocation.current_fp(repo, "tower-b")
    assert rec["reason"] == "laptop stolen" and rec["revoked_at"]
    known = identity.signers(repo)
    assert known["tower-b"] == []          # dropped, but still a known peer (not "unsigned")
    assert identity.verdict(signed, known, repo) is False
    reason = identity.verdict_reason(signed, known, repo)
    assert reason.startswith("key revoked ") and "laptop stolen" in reason


def test_revoking_another_fingerprint_leaves_the_current_key_alone(tmp_path):
    """A .revoked record names a fingerprint: one that is not the current key
    revokes nothing else - the file is a list of records, not a flag."""
    from directive_queue_mcp import revocation
    p, repo = _published(tmp_path)
    base = {"id": 1, "at": "t", "from": "tower-b", "to": "x", "text": "hi"}
    signed = _mail(base, p.sign_key, "tower-b")
    revocation.revoke(repo, "tower-b", fp="0123456789abcdef",
                      reason="a key that was never this install's")
    known = identity.signers(repo)
    assert identity.verdict(signed, known, repo) is True
    assert identity.verdict_reason(signed, known, repo) == "ok"


def test_a_revoked_new_fp_breaks_the_rotation_chain(tmp_path):
    """Rotation proves possession, not honesty: when the rotated-to key turns out
    hostile it is revoked and the chain ends at that link - the pre-rotation key
    still verifies, the revoked tip (and anything after it) does not."""
    from directive_queue_mcp import revocation, rotation
    p, repo = _published(tmp_path)
    state = tmp_path / "tower-b-state"
    anchor_raw, _ = identity.load_sign_public(p.sign_pub)
    identity.rotate(state, "tower-b", repo)                       # k0 -> k1
    k1_raw, _ = identity.load_sign_public(p.sign_pub)                # p.sign_key is k1 now
    k0_prev = Path(str(p.sign_key) + ".prev")                        # the retired k0 private key
    revocation.revoke(repo, "tower-b", fp=identity.fingerprint(k1_raw),
                      reason="rotated onto a lost drive")
    _, _, broken = rotation._chain(repo, "tower-b", anchor_raw)
    assert broken == identity.fingerprint(k1_raw)                    # the chain ends at the revoked tip
    assert identity.signers(repo)["tower-b"] == [anchor_raw]      # k0 is current again
    base = {"id": 1, "at": "t", "from": "tower-b", "to": "x", "text": "hi"}
    assert identity.verdict(_mail(base, k0_prev, "tower-b"),
                          identity.signers(repo), repo) is True      # k0 still speaks
    revoked_msg = _mail(base, p.sign_key, "tower-b")              # signed by revoked k1
    assert identity.verdict(revoked_msg, identity.signers(repo), repo) is False
    reason = identity.verdict_reason(revoked_msg, identity.signers(repo), repo)
    assert reason.startswith("key revoked ") and "lost drive" in reason


def test_revoke_validates_and_never_commits(tmp_path):
    """The command hands the commit to the operator: a missing reason, a bad
    fingerprint or an install with no published signing key refuse before any
    write, a second revoke of the same fp refuses, and no .git is touched."""
    from directive_queue_mcp import revocation
    from tests_queue.conftest import run_git
    p, repo = _published(tmp_path)
    with pytest.raises(identity.IdentityError, match="reason"):
        revocation.revoke(repo, "tower-b", reason="")
    with pytest.raises(identity.IdentityError, match="fingerprint"):
        revocation.revoke(repo, "tower-b", fp="not-a-fingerprint", reason="x")
    with pytest.raises(identity.IdentityError, match="no signing key"):
        revocation.revoke(repo, "nobody", reason="x")
    run_git(tmp_path, "init", "-q", "-b", "main", str(repo))
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "published")
    revocation.revoke(repo, "tower-b", reason="gone")
    assert run_git(repo, "rev-list", "--count", "HEAD") == "1\n"     # nothing committed
    assert run_git(repo, "status", "--porcelain").splitlines() == \
        ["?? docs/identity/tower-b.revoked"]
    with pytest.raises(identity.IdentityError, match="already revoked"):
        revocation.revoke(repo, "tower-b", reason="again")
