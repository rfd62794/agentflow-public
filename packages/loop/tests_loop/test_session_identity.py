"""Session identification for mail actors (agentflow_loop.session_identity): tag
derivation across clients, the per-actor lease, duplicate detection, stale takeover, the
warning prefix, the opt-in refusal and fail-soft behaviour - all through fake seams,
never the real process table, ~/.claude or the install's state dir."""

import os
import types

import pytest

from agentflow_loop import mailbox_cli, session_identity as si

CODE_ENV = {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "ea8a5202-9dfa-4ac3-b648-e5a9154257fb",
            "CLAUDE_PID": "56708", "CLAUDE_CODE_ENTRYPOINT": "cli"}
T0 = 1_800_000_000.0           # an arbitrary fixed clock
DESKTOP_EXE = "C:\\Program Files\\WindowsApps\\Claude_2.3_x64__pz\\app\\Claude.exe"


def seams(now=T0, alive=True, chain=(), record=None, ppid=4242, code="abc12345",
          registered=("claude-app-tower",)):
    return si.Seams(chain=lambda: list(chain), ppid=lambda: ppid,
                    session_record=lambda pid: record, pid_alive=lambda pid: alive,
                    now=lambda: now, code_commit=lambda: code,
                    registered_actors=lambda: set(registered))


def sess(client="claude-code", sid="aaaaaaaa", pid=None):
    return si.Session(client, sid, os.getpid() if pid is None else pid, T0 - 3600)


def args(**kw):
    return types.SimpleNamespace(**kw)


# ---- derivation -------------------------------------------------------------------------

def test_derive_claude_code_from_env_with_start_time():
    rec = {"sessionId": CODE_ENV["CLAUDE_CODE_SESSION_ID"], "startedAt": 1_792_003_074_381}
    s = si.derive(CODE_ENV, seams(record=rec))
    assert (s.client, s.sid, s.pid) == ("claude-code", "ea8a5202", 56708)
    assert s.started == 1_792_003_074.381
    assert s.label.startswith("claude-code ea8a5202 pid 56708 started ")


def test_derive_ignores_start_time_of_a_different_session():
    rec = {"sessionId": "ffffffff-0000", "startedAt": 1_792_003_074_381}
    assert si.derive(CODE_ENV, seams(record=rec)).started is None


def test_derive_desktop_entrypoint_env():
    s = si.derive({**CODE_ENV, "CLAUDE_CODE_ENTRYPOINT": "claude-desktop"}, seams())
    assert s.client == "claude-desktop"


def test_derive_desktop_from_parent_process_when_env_is_empty():
    chain = [{"pid": 11, "name": "node.exe", "path": "C:\\x\\node.exe", "started": 5.0},
             {"pid": 22, "name": "Claude.exe", "started": 100.0, "path": DESKTOP_EXE},
             {"pid": 33, "name": "Claude.exe", "started": 90.0, "path": DESKTOP_EXE},
             {"pid": 44, "name": "explorer.exe", "path": "C:\\Windows\\explorer.exe"}]
    s = si.derive({}, seams(chain=chain))          # pid 33: the app's main process
    assert (s.client, s.pid, s.sid, s.started) == ("claude-desktop", 33, "", 90.0)
    assert s.key == "claude-desktop:33"
    assert "claude-desktop pid 33" in s.label


def test_derive_client_by_install_path_and_devin():
    code = [{"pid": 7, "name": "claude.exe", "path": "C:\\Users\\r\\.local\\bin\\claude.exe"}]
    assert si.derive({}, seams(chain=code)).client == "claude-code"
    dev = [{"pid": 8, "name": "devin.exe", "path": "C:\\d\\devin.exe"}]
    assert si.derive({}, seams(chain=dev)).client == "devin"


def test_derive_unknown_client_with_no_env_and_no_chain():
    s = si.derive({}, seams(ppid=77))
    assert s.client == si.UNKNOWN and s.pid == 77 and s.sid == ""


def test_derive_never_raises():
    def boom(*a):
        raise OSError("no process table")
    bad = si.Seams(chain=boom, ppid=boom, session_record=boom, pid_alive=boom,
                   code_commit=boom)
    assert si.derive({}, bad).client == si.UNKNOWN


def test_derive_records_mcp_actor_and_code_commit_for_the_stamp():
    s = si.derive({**CODE_ENV, "DQ_ACTOR": "claude-app-tower"}, seams(code="3dd5fc0a"))
    assert (s.mcp_actor, s.code) == ("claude-app-tower", "3dd5fc0a")
    assert s.stamp_label.endswith("mcp-actor claude-app-tower code 3dd5fc0a")
    assert "mcp-actor" not in s.label and "code" not in s.key      # display only
    assert si.derive({}, seams(code="")).stamp_label == si.derive({}, seams(code="")).label


def test_derive_client_override():
    assert si.derive({"AGENTFLOW_SESSION_CLIENT": "tester"}, seams()).client == "tester"


# ---- lease: write/read, duplicate, takeover -----------------------------------------------

def test_first_send_writes_lease_and_same_session_refreshes(tmp_path):
    a = sess()
    v = si.check(tmp_path, "robert-claude-tower", a, seams(now=T0))
    assert v.status == "free" and v.wrote
    rec = si.read_lease(tmp_path, "robert-claude-tower")
    assert rec["holder"]["label"] == a.label and rec["stamped_at"] == T0
    v = si.check(tmp_path, "robert-claude-tower", a, seams(now=T0 + 60))
    assert v.status == "mine"
    assert si.read_lease(tmp_path, "robert-claude-tower")["stamped_at"] == T0 + 60


def test_second_session_is_detected_and_holder_keeps_lease(tmp_path):
    a, b = sess(sid="aaaaaaaa", pid=100), sess("claude-desktop", "", 200)
    si.check(tmp_path, "robert-claude-tower", a, seams(now=T0))
    v = si.check(tmp_path, "robert-claude-tower", b, seams(now=T0 + 120))
    assert v.second and v.holder["client"] == "claude-code"
    rec = si.read_lease(tmp_path, "robert-claude-tower")
    assert rec["holder"]["key"] == a.key and rec["challenger"]["key"] == b.key
    assert si.check(tmp_path, "robert-claude-tower", a, seams(now=T0 + 180)).status == "mine"


def test_stale_by_age_is_taken_over(tmp_path):
    a, b = sess(), sess("devin", "", 200)
    si.check(tmp_path, "x", a, seams(now=T0))
    v = si.check(tmp_path, "x", b, seams(now=T0 + si.STALE_MINUTES * 60 + 1))
    assert v.status == "takeover"
    assert si.read_lease(tmp_path, "x")["holder"]["key"] == b.key


def test_just_inside_the_window_is_still_a_second_session(tmp_path):
    si.check(tmp_path, "x", sess(), seams(now=T0))
    other = sess(sid="bbbbbbbb", pid=9)
    assert si.check(tmp_path, "x", other,
                    seams(now=T0 + si.STALE_MINUTES * 60 - 1)).second


def test_dead_holder_pid_is_taken_over_immediately(tmp_path):
    si.check(tmp_path, "x", sess(), seams(now=T0))
    v = si.check(tmp_path, "x", sess(sid="bbbbbbbb", pid=9), seams(now=T0 + 5, alive=False))
    assert v.status == "takeover"


def test_lease_window_env_override(tmp_path):
    si.check(tmp_path, "x", sess(), seams(now=T0))
    v = si.check(tmp_path, "x", sess(sid="bbbbbbbb", pid=9), seams(now=T0 + 120),
                 env={"AGENTFLOW_SESSION_LEASE_MINUTES": "1"})
    assert v.status == "takeover"


# ---- prefix, stamp, warning ----------------------------------------------------------------

def test_prefix_and_warning_name_both_sessions_and_the_holder_client(tmp_path):
    a, b = sess(), sess("devin", "", 200)
    si.check(tmp_path, "robert-claude-tower", a, seams(now=T0))
    v = si.check(tmp_path, "robert-claude-tower", b, seams(now=T0 + 600))
    assert si.prefix_for("robert-claude-tower", b, v) == (
        f"[2nd session on robert-claude-tower: {b.label} (lease held by {a.label})]")
    warn = si.warning_for("robert-claude-tower", b, v)
    assert "claude-code" in warn and "10m ago" in warn and "robert-claude-tower-devin" in warn


def test_stamp_text_appends_next_to_the_signature_and_prefixes_when_second():
    s = sess()
    assert si.stamp_text("hello", s) == f"hello\n[session {s.label}]"
    assert si.stamp_text("hello", s, "[2nd session on a: b (lease held by c)]") \
        .startswith("[2nd session on a: b (lease held by c)]\nhello")


def test_stamp_rides_the_head_of_a_long_message():
    s = sess()
    assert si.stamp_text("x" * 3900, s).startswith(f"[session {s.label}]\n")


# ---- fail soft -----------------------------------------------------------------------------

def test_unwritable_state_dir_is_not_an_error(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    v = si.check(blocker / "sub", "x", sess(), seams())      # the parent is a file
    assert v.status == "free" and v.wrote is False
    assert si.check(None, "x", sess(), seams()).status == "none"
    assert si.read_lease(blocker / "sub", "x") is None


def test_corrupt_lease_file_reads_as_free(tmp_path):
    p = si.lease_path(tmp_path, "x")
    p.parent.mkdir(parents=True)
    p.write_text("{not json", encoding="utf-8")
    assert si.check(tmp_path, "x", sess(), seams()).status == "free"


def test_actor_name_cannot_escape_the_lease_dir(tmp_path):
    assert si.lease_path(tmp_path, "../../evil").parent == tmp_path / si.LEASE_DIR


# ---- overseer sessions ------------------------------------------------------------------------

def test_overview_flags_duplicates_and_stale(tmp_path):
    a, b = sess(), sess("claude-desktop", "", 200)
    si.check(tmp_path, "robert-claude-tower", a, seams(now=T0))
    si.check(tmp_path, "robert-claude-tower", b, seams(now=T0 + 30))
    si.check(tmp_path, "quiet-actor", sess(sid="cccccccc", pid=5), seams(now=T0 - 7200))
    rows = {r["actor"]: r for r in si.leases_overview(tmp_path, seams(now=T0 + 60))}
    assert rows["robert-claude-tower"]["duplicate"] and not rows["robert-claude-tower"]["stale"]
    assert rows["robert-claude-tower"]["challenger"]["client"] == "claude-desktop"
    assert rows["quiet-actor"]["stale"] and not rows["quiet-actor"]["duplicate"]


def test_sessions_cli_touch_exit_codes(tmp_path, monkeypatch, capsys):
    from agentflow_loop.cli_commands import overseer_sessions as oss
    monkeypatch.setattr(si, "derive", lambda *a, **k: sess())
    settings = types.SimpleNamespace(state_dir=tmp_path)
    ns = args(touch=True, as_="robert-claude-tower")
    assert oss.dispatch(ns, settings) == 0
    monkeypatch.setattr(si, "derive", lambda *a, **k: sess("claude-desktop", "", 200))
    assert oss.dispatch(ns, settings) == 3
    cap = capsys.readouterr()
    assert "DUPLICATE" in cap.out and "WARNING: 2nd session" in cap.err


# ---- the mailbox send path ----------------------------------------------------------------------

@pytest.fixture
def wired(tmp_path, monkeypatch):
    monkeypatch.setattr(mailbox_cli, "_session_state_dir", lambda: tmp_path)
    monkeypatch.delenv("AGENTFLOW_SESSION_STRICT", raising=False)
    return tmp_path


def test_stamped_adds_tag_and_holder_is_recorded(wired, monkeypatch):
    monkeypatch.setattr(si, "derive", lambda *a, **k: sess())
    out = mailbox_cli._stamped(args(), "robert-claude-tower", {}, "hi")
    assert out == f"hi\n[session {sess().label}]"
    assert si.read_lease(wired, "robert-claude-tower")["holder"]["client"] == "claude-code"


def test_stamped_second_session_warns_on_stderr_and_prefixes(wired, monkeypatch, capsys):
    monkeypatch.setattr(si, "derive", lambda *a, **k: sess())
    mailbox_cli._stamped(args(), "robert-claude-tower", {}, "first")
    monkeypatch.setattr(si, "derive", lambda *a, **k: sess("claude-desktop", "", 200))
    out = mailbox_cli._stamped(args(), "robert-claude-tower", {}, "second")
    assert out.startswith("[2nd session on robert-claude-tower: claude-desktop pid 200")
    assert "lease held by claude-code aaaaaaaa pid" in out
    assert "WARNING: 2nd session" in capsys.readouterr().err


def test_strict_refuses_only_when_opted_in(wired, monkeypatch):
    monkeypatch.setattr(si, "derive", lambda *a, **k: sess())
    mailbox_cli._stamped(args(), "a", {}, "first")
    monkeypatch.setattr(si, "derive", lambda *a, **k: sess("claude-desktop", "", 200))
    assert mailbox_cli._stamped(args(), "a", {}, "ok").startswith("[2nd")
    with pytest.raises(mailbox_cli.MailboxError, match="refusing to send"):
        mailbox_cli._stamped(args(refuse_2nd_session=True), "a", {}, "no")
    with pytest.raises(mailbox_cli.MailboxError):
        mailbox_cli._stamped(args(), "a", {"session_strict": True}, "no")
    monkeypatch.setenv("AGENTFLOW_SESSION_STRICT", "1")
    with pytest.raises(mailbox_cli.MailboxError):
        mailbox_cli._stamped(args(), "a", {}, "no")


def test_stamped_fails_soft_when_identity_code_explodes(wired, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("identity broke")
    monkeypatch.setattr(si, "derive", boom)
    assert mailbox_cli._stamped(args(), "a", {}, "still sends") == "still sends"


def test_stamped_with_no_state_dir_still_stamps(monkeypatch):
    monkeypatch.setattr(mailbox_cli, "_session_state_dir", lambda: None)
    monkeypatch.setattr(si, "derive", lambda *a, **k: si.Session())
    assert mailbox_cli._stamped(args(), "a", {}, "x") == "x\n[session unknown-client]"


def test_send_command_stamps_the_text_and_keeps_the_question_hook(wired, monkeypatch, tmp_path):
    """Through mailbox_cli.main with the transport faked: the text handed to send_any
    carries the stamp, and a trailing '?' still counts as a question."""
    from agentflow_loop import mailbox_relay as mr, pacing
    monkeypatch.setattr(si, "derive", lambda *a, **k: sess())
    sent, started = {}, []
    monkeypatch.setattr(mr, "send_any", lambda s, block, to, text, **kw:
                        (sent.update(text=text) or ("hub", 7, "")))
    monkeypatch.setattr(mr, "aliased", lambda *a, **k: None)
    monkeypatch.setattr(pacing, "start", lambda *a, **k: started.append(a))
    monkeypatch.setattr(mailbox_cli, "_timed", lambda write: write(wired, None))
    tok = tmp_path / "t.token"
    tok.write_text("s3cret\n", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_MAILBOX_TOKEN_FILE", str(tok))
    monkeypatch.setenv("AGENTFLOW_MAILBOX_HUB", "http://127.0.0.1:1")
    monkeypatch.setenv("AGENTFLOW_AGENT", "robert-claude-tower")
    ns = args(mailbox_cmd="send", to="devin-overseer", text="ready?", text_file=None,
              kind="", topic="", as_=None, hub=None, token_file=None,
              refuse_2nd_session=False)
    assert mailbox_cli.main(ns) == 0
    assert sent["text"] == f"ready?\n[session {sess().label}]"
    assert started, "the trailing-? pacing start must see the original text"


# ---- Claude Desktop sending as the terminal actor ------------------------------------------

def test_home_actor_convention():
    d = sess("claude-desktop", "", 200)
    reg = {"claude-app-tower"}
    assert si.home_actor(d, "robert-claude-tower", reg) == "claude-app-tower"
    assert si.home_actor(d, "claude-app-tower", reg) == ""
    assert si.home_actor(sess(), "robert-claude-tower", reg) == ""
    # never a guessed name: not registered (laptop has no claude-app-laptop) -> no hint
    assert si.home_actor(d, "robert-claude-laptop", reg) == ""
    assert si.home_actor(d, "devin-overseer", reg) == ""
    assert si.home_mismatch(d, "robert-claude-laptop") and not si.home_mismatch(sess(), "x")


def test_desktop_sending_as_the_terminal_actor_is_a_second_session_even_with_no_lease(tmp_path):
    d = sess("claude-desktop", "", 200)
    v = si.check(tmp_path, "robert-claude-tower", d, seams())
    assert v.second and v.home == "claude-app-tower"
    assert si.read_lease(tmp_path, "robert-claude-tower") is None       # never takes it
    assert "have their own actor, claude-app-tower" in si.prefix_for("robert-claude-tower", d, v)
    assert "--as claude-app-tower" in si.warning_for("robert-claude-tower", d, v)


def test_desktop_mismatch_does_not_displace_a_live_terminal_holder(tmp_path):
    a, d = sess(), sess("claude-desktop", "", 200)
    si.check(tmp_path, "robert-claude-tower", a, seams(now=T0))
    v = si.check(tmp_path, "robert-claude-tower", d, seams(now=T0 + 60))
    assert v.second and v.holder["client"] == "claude-code"
    rec = si.read_lease(tmp_path, "robert-claude-tower")
    assert rec["holder"]["key"] == a.key and rec["challenger"]["client"] == "claude-desktop"


def test_desktop_under_its_own_actor_is_quiet(tmp_path):
    d = sess("claude-desktop", "", 200)
    assert si.check(tmp_path, "claude-app-tower", d, seams()).status == "free"


def test_stamp_with_no_session_info_at_all_is_unknown_client():
    out = si.stamp_text("hi", si.derive({}, seams(ppid=0, code="")))
    assert out == "hi" + chr(10) + "[session unknown-client]"


# ---- review round: /clear, Devin under Claude, hints, corrupt leases, sanitising ---------------

def test_clear_or_forked_resume_in_the_same_process_is_still_the_holder(tmp_path):
    old, new = sess(sid="aaaaaaaa", pid=100), sess(sid="bbbbbbbb", pid=100)
    si.check(tmp_path, "robert-claude-tower", old, seams(now=T0))
    v = si.check(tmp_path, "robert-claude-tower", new, seams(now=T0 + 30))
    assert v.status == "mine" and not v.second
    assert si.read_lease(tmp_path, "robert-claude-tower")["holder"]["sid"] == "bbbbbbbb"
    # a different process with a new id is still a second session
    other = sess(sid="cccccccc", pid=101)
    assert si.check(tmp_path, "robert-claude-tower", other, seams(now=T0 + 60)).second
    # pid 0 (unknown) never matches on pid alone
    z1, z2 = si.Session("unknown-client", "", 0), si.Session("unknown-client", "dddddddd", 0)
    si.check(tmp_path, "z", z1, seams(now=T0))
    assert si.check(tmp_path, "z", z2, seams(now=T0 + 5)).second


def test_headless_devin_under_a_claude_session_is_devin_not_claude():
    chain = [{"pid": 900, "name": "devin.exe", "path": "C:\\d\\devin.exe", "started": 50.0},
             {"pid": 56708, "name": "claude.exe",
              "path": "C:\\Users\\r\\.local\\bin\\claude.exe"}]
    s = si.derive(CODE_ENV, seams(chain=chain))
    assert (s.client, s.pid, s.sid, s.started) == ("devin", 900, "", 50.0)
    # Claude nearest (devin only above it): the env wins
    assert si.derive(CODE_ENV, seams(chain=list(reversed(chain)))).client == "claude-code"
    # an explicit AGENTFLOW_SESSION_ID is trusted, no process walk
    assert si.derive({**CODE_ENV, "AGENTFLOW_SESSION_ID": "feedface-1"},
                     seams(chain=chain)).client == "claude-code"


def test_mismatch_hint_only_names_registered_actors(tmp_path):
    d = sess("claude-desktop", "", 200)
    v = si.check(tmp_path, "robert-claude-laptop", d, seams())     # claude-app-laptop: unregistered
    assert v.second and v.mismatch and v.home == ""
    warn = si.warning_for("robert-claude-laptop", d, v)
    assert "--as claude-app-laptop" not in warn and "registered actor" in warn
    assert "claude-app-* actor" in si.prefix_for("robert-claude-laptop", d, v)
    ok = si.check(tmp_path, "robert-claude-tower", d, seams())      # registered: named
    assert ok.home == "claude-app-tower"
    assert "--as claude-app-tower" in si.warning_for("robert-claude-tower", d, ok)


def test_corrupt_leases_never_traceback_and_check_rewrites_them(tmp_path):
    import json
    a = sess()
    bad = [{"actor": "p", "holder": {"pid": 1, "key": "k"}, "stamped_at": "soon"},
           {"actor": "q", "holder": {"pid": 1, "key": "k"}, "stamped_at": T0,
            "challenger": "oops"},
           {"actor": "r", "holder": "nope", "stamped_at": T0}]
    for rec in bad:
        path = si.lease_path(tmp_path, rec["actor"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rec), encoding="utf-8")
    assert si.leases_overview(tmp_path, seams(now=T0)) == []
    for name in "pqr":
        assert si.check(tmp_path, name, a, seams(now=T0)).status == "free"
        assert si.read_lease(tmp_path, name)["holder"]["key"] == a.key
    assert {r["actor"] for r in si.leases_overview(tmp_path, seams(now=T0 + 1))} \
        == {"p", "q", "r"}


def test_stamp_fields_are_sanitised():
    env = {**CODE_ENV, "AGENTFLOW_SESSION_CLIENT": "evil]" + chr(10) + "[session fake",
           "DQ_ACTOR": "a" + chr(10) + "b]c"}
    s = si.derive(env, seams(code="ab" + chr(10) + "cd"))
    body = si.stamp_text("hi", s).split(chr(10), 1)[1]
    assert chr(10) not in body and body.count("[") == 1 and body.count("]") == 1
    v = si.Verdict("second", {"label": "x]" + chr(10) + "[2nd session on fake",
                              "client": "c" + chr(10)})
    assert chr(10) not in si.prefix_for("a", s, v)
    assert chr(10) not in si.warning_for("a", s, v)


def test_code_commit_is_cached_and_skips_non_checkouts(monkeypatch):
    import subprocess
    calls = []
    top = str(si.Path(si.__file__).resolve().parents[3])

    def fake_run(toplevel):
        def run(argv, **kw):
            calls.append(kw)
            return types.SimpleNamespace(returncode=0, stdout=toplevel + chr(10) + "3dd5fc0a")
        return run
    monkeypatch.setattr(si, "_CODE_COMMIT", [])
    monkeypatch.setattr(subprocess, "run", fake_run(top))
    assert si._code_commit() == "3dd5fc0a" and si._code_commit() == "3dd5fc0a"
    assert len(calls) == 1 and "creationflags" in calls[0]
    # a toplevel that does not contain this package (an unrelated parent repo) -> ''
    monkeypatch.setattr(si, "_CODE_COMMIT", [])
    monkeypatch.setattr(subprocess, "run", fake_run("C:/elsewhere"))
    assert si._code_commit() == ""


def test_derive_agy_from_env_and_process_chain():
    env = {"ANTIGRAVITY_AGENT": "1",
           "ANTIGRAVITY_CONVERSATION_ID": "0885dd2b-cebd-422f-a223-0e5dbe071fb6"}
    s = si.derive(env, seams(ppid=4242))
    assert (s.client, s.sid, s.pid) == ("agy", "0885dd2b", 4242)

    agy_chain = [{"pid": 9, "name": "agy.exe",
                  "path": "C:\\Users\\r\\AppData\\Local\\agy\\bin\\agy.exe", "started": 12.0}]
    s_chain = si.derive({}, seams(chain=agy_chain))
    assert (s_chain.client, s_chain.pid, s_chain.started) == ("agy", 9, 12.0)

    devin_from_agy = [{"pid": 19, "name": "devin.exe", "path": "C:\\d\\devin.exe", "started": 55.0}]
    s_dev = si.derive(env, seams(chain=devin_from_agy))
    assert (s_dev.client, s_dev.pid, s_dev.sid) == ("devin", 19, "")
