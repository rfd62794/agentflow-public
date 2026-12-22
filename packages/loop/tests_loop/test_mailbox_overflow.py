"""Mailbox overflow (Mailbox_Overflow_Directive): mail over 4000 chars rides as a
3500-char head plus an unsigned {sha256, length} ref on the stored line; the full
body lands in a <mid>.txt file - hub-side under <store>/mailbox-overflow/,
relay-side under relay/overflow/ in the send's own commit - and
`mailbox read-overflow <mid>` returns it only after length and sha256 verify.
"""

import hashlib
import subprocess
from types import SimpleNamespace

import pytest

from agentflow_loop import mailbox, mailbox_overflow as ov, mailbox_relay as mr


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


@pytest.fixture
def remote(tmp_path):
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", str(origin))
    return origin


def clone(tmp_path, remote, name):
    path = tmp_path / name
    git(tmp_path, "clone", "-q", str(remote), str(path))
    git(path, "config", "user.email", "t@example.invalid")
    git(path, "config", "user.name", "t")
    (path / "README.md").write_text("checkout\n")
    return path


MID = "01J0TEST0000000000000000AA-test-install"


def test_4000_chars_stays_inline(tmp_path):
    """The ordinary path is byte-identical: no split, no ref, no file written."""
    text = "x" * ov.MAX_TEXT
    assert ov.split(text) == (text, None)
    store = mailbox.Store(tmp_path / "s" / "mailbox.jsonl")
    msg = store.send("claude-cloud", "robert-claude-laptop", text)
    assert msg["text"] == text and "overflow" not in msg
    assert not (tmp_path / "s" / ov.DIRNAME).exists()


def test_4001_chars_is_split_at_3500_with_ref(tmp_path):
    full = "y" * (ov.MAX_TEXT + 1)
    head, ref = ov.split(full)
    assert head == full[: ov.HEAD_CHARS] and len(head) == ov.HEAD_CHARS
    assert ref == {"sha256": hashlib.sha256(full.encode()).hexdigest(),
                   "length": ov.MAX_TEXT + 1}
    store = mailbox.Store(tmp_path / "s" / "mailbox.jsonl")
    msg = store.send("claude-cloud", "robert-claude-laptop", full)
    assert msg["text"] == head and msg["overflow"] == ref
    body = ov.load(tmp_path / "s" / ov.DIRNAME, msg["mid"], msg["overflow"])
    assert body == full


def test_overflow_file_round_trips_and_verifies(tmp_path):
    text = "the whole review " * 400
    path = ov.store(tmp_path / "ov", MID, text)
    assert path == tmp_path / "ov" / f"{MID}.txt"
    assert ov.load(tmp_path / "ov", MID, ov.ref(text)) == text


def test_load_rejects_tampered_text(tmp_path):
    path = ov.store(tmp_path / "ov", MID, "x" * 5000)
    path.write_text("y" * 5000, encoding="utf-8")          # same length, wrong bytes
    with pytest.raises(ov.OverflowError_, match="sha256"):
        ov.load(tmp_path / "ov", MID, ov.ref("x" * 5000))


def test_load_rejects_wrong_length(tmp_path):
    path = ov.store(tmp_path / "ov", MID, "x" * 5000)
    path.write_text("x" * 4999, encoding="utf-8")
    with pytest.raises(ov.OverflowError_, match="4999"):
        ov.load(tmp_path / "ov", MID, ov.ref("x" * 5000))


def test_mid_with_path_characters_is_refused(tmp_path):
    """A caller-supplied mid becomes a filename only inside this module's check;
    '../', a backslash, a slash inside the suffix and a mid-less id all fail before
    touching the filesystem."""
    ref = ov.ref("x" * 5000)
    for mid in ("../escape", "..\\escape", "01J0TEST0000000000000000AA-../up",
                "01J0TEST0000000000000000AA-a/b", "01J0TEST0000000000000000AA-a\\b",
                "", None):
        with pytest.raises(ov.OverflowError_):
            ov.load(tmp_path / "ov", mid, ref)
        with pytest.raises(ov.OverflowError_):
            ov.store(tmp_path / "ov", mid, "x")
    assert not (tmp_path / "ov").exists()


def test_the_two_body_caps_cannot_drift():
    """mailbox_schema.MAX_BODY is duplicated so queue never imports loop; if the
    pair disagrees the HTTP boundary and the store refuse at different lengths."""
    from directive_queue_mcp import mailbox_schema
    assert mailbox_schema.MAX_BODY == ov.MAX_BODY == 100_000
    assert mailbox_schema.MAX_TEXT == ov.MAX_TEXT == mailbox.MAX_TEXT == 4000
    assert mailbox_schema.HEAD_CHARS == ov.HEAD_CHARS == 3500


def test_cli_read_overflow_prints_full_text(tmp_path, remote, monkeypatch, capsys):
    """A 6000-char relay send, then `mailbox read-overflow <mid>`: the full body
    prints from relay/overflow/<mid>.txt - no hub is configured and no local
    overflow file exists, so this exercises the relay fallback end to end."""
    from agentflow_loop import mailbox_cli
    clone_path = clone(tmp_path, remote, "clone")
    branch = mr.Branch(clone_path)
    full = "review: " + "x" * 5992
    assert mr.relay_send(branch, "claude-cloud", "x", full, extra=["x"]) == 1
    mid = [m["mid"] for m in branch.lines(mr.outbox_path("claude-cloud"))
           if not m.get(mr.REGISTER)][0]
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f"""\
[install]
name = "test-install"
workspace = "{(tmp_path / 'ws').as_posix()}"
state_dir = "{(tmp_path / 'state').as_posix()}"
[approvers]
humans = ["robert"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "org-1"
[accounts.devin]
team_id = "team-1"
[mailbox]
relay = "claude/mailbox-relay"
relay_repo = "{clone_path.as_posix()}"
relay_remote = "origin"
""", encoding="utf-8")
    (tmp_path / "ws").mkdir()
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    # the conftest pins AGENTFLOW_MAILBOX_RELAY=off; the toml is the source here
    monkeypatch.delenv("AGENTFLOW_MAILBOX_RELAY", raising=False)
    args = SimpleNamespace(mailbox_cmd="read-overflow", mid=mid,
                           hub=None, token_file=None, as_="claude-cloud")
    assert mailbox_cli.main(args) == 0
    assert capsys.readouterr().out.rstrip("\n") == full
