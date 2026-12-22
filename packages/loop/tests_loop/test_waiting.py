"""`wait --until-change`: the overseer loop's pacer (Devin_Beat_Skill_Directive).

Every probe is a seams member, so these tests never touch the network, git or
real files - a fake clock makes each poll instant. `queue_stamp` additionally
gets one test against the real probe, which reads a tmp directives dir.
"""

import json
import os
from types import SimpleNamespace

from agentflow_loop import waiting


def settings(tmp_path):
    return SimpleNamespace(state_dir=tmp_path / "state", inbox=tmp_path / "inbox")


class Clock:
    """A monotonic clock `sleep` advances - a 600 s wait costs no real time."""

    def __init__(self):
        self.t = 0.0

    def monotonic(self):
        return self.t

    def sleep(self, s):
        self.t += s


def seams(clock, **kw):
    """The all-quiet baseline; tests override the one probe that changes."""
    base = dict(
        pending=lambda: [],
        mail_newest=lambda since: since,      # a reachable hub with nothing newer
        remote_main=lambda: None,
        runs=lambda: {},
        record_alive=lambda rec: False,
        queue_stamp=lambda: "",
        clock=clock.monotonic,
        sleep=clock.sleep,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def cursor_path(st):
    return st.state_dir / waiting.CURSOR_NAME


# --- quiet: nothing moved ----------------------------------------------------


def test_quiet_until_the_deadline_returns_none(tmp_path):
    clock = Clock()
    st = settings(tmp_path)
    assert waiting.until_change(st, 20, seams(clock)) is None
    assert clock.t == 20.0
    assert not cursor_path(st).exists()              # a quiet wait wrote no cursor


def test_an_unreachable_hub_and_failing_git_are_no_change(tmp_path):
    clock = Clock()

    def dead_hub(since):
        raise OSError("hub unreachable")

    def dead_git():
        raise OSError("no git")

    st = settings(tmp_path)
    sm = seams(clock, mail_newest=dead_hub, remote_main=dead_git)
    assert waiting.until_change(st, 70, sm) is None   # spans one 60 s git poll
    assert not cursor_path(st).exists()


def test_a_git_read_that_recovers_is_not_a_move(tmp_path):
    """ls-remote failing at the start read then answering later is a baseline,
    not 'origin/main moved'."""
    clock = Clock()
    sm = seams(clock, remote_main=lambda: None if clock.t < 60 else "a" * 40)
    assert waiting.until_change(settings(tmp_path), 70, sm) is None


def test_a_new_dispatch_run_is_not_a_death(tmp_path):
    """Only a record alive at start counts; one that appears mid-wait is news
    for the queue probe, not a dead run."""
    clock = Clock()
    sm = seams(clock, runs=lambda: {} if clock.t < 10 else
               {("agentflow", "x.md"): {"pid": 9, "proc_started": 1.0}})
    assert waiting.until_change(settings(tmp_path), 20, sm) is None


# --- each change kind wakes it -------------------------------------------------


def test_a_trigger_in_the_inbox_wakes_it(tmp_path):
    trig = tmp_path / "inbox" / "20260925-140000-question-ab12.json"
    assert waiting.until_change(settings(tmp_path), 60,
                                seams(Clock(), pending=lambda: [trig])) == \
        ("trigger", str(trig))


def test_new_mail_wakes_it_and_writes_the_cursor(tmp_path):
    st = settings(tmp_path)
    hit = waiting.until_change(st, 60, seams(Clock(), mail_newest=lambda since: 42))
    assert hit == ("mail", "id 42")
    assert json.loads(cursor_path(st).read_text(encoding="utf-8")) == {"id": 42}


def test_the_saved_cursor_quiets_already_reported_mail(tmp_path):
    """The wait reported id 42 already and the agent read it: the same newest id
    is not new mail. The wait's own cursor - never the agent's - is the memory."""
    st = settings(tmp_path)
    st.state_dir.mkdir(parents=True)
    cursor_path(st).write_text(json.dumps({"id": 42}), encoding="utf-8")
    sm = seams(Clock(), mail_newest=lambda since: max(since, 42))
    assert waiting.until_change(st, 10, sm) is None


def test_origin_main_moved_wakes_it(tmp_path):
    clock = Clock()
    calls = []

    def remote_main():
        calls.append(clock.t)
        return "a" * 40 if clock.t < 60 else "b" * 40

    hit = waiting.until_change(settings(tmp_path), 90,
                               seams(clock, remote_main=remote_main))
    assert hit == ("main", f"origin/main {'a' * 10} -> {'b' * 10}")
    assert calls == [0.0, 60.0]         # the start read, then every 60 s


def test_a_dispatch_run_that_died_wakes_it(tmp_path):
    clock = Clock()
    rec = {"repo": "AgentFlow", "file": "X.md", "pid": 11, "proc_started": 1.0,
           "started": "2026-09-25T14:00:00"}
    sm = seams(clock, runs=lambda: {("agentflow", "x.md"): rec},
               record_alive=lambda r: clock.t < 10)
    assert waiting.until_change(settings(tmp_path), 30, sm) == \
        ("run", "agentflow/x.md died")


def test_a_queue_stamp_change_wakes_it(tmp_path):
    clock = Clock()
    sm = seams(clock, queue_stamp=lambda: "2026-09-25 14:00" if clock.t < 15
               else "2026-09-25 14:05")
    assert waiting.until_change(settings(tmp_path), 30, sm) == \
        ("queue", "2026-09-25 14:05")


# --- the real probes over tmp files -----------------------------------------


def test_the_real_queue_probe_reads_the_newest_status_log_stamp(tmp_path):
    directives = tmp_path / "directives"
    directives.mkdir()
    (directives / "A.md").write_text(
        "# A\n\n**Status log**\n- 2026-09-25 14:00 · x · Queued → Approved\n",
        encoding="utf-8")
    (directives / "B.md").write_text(
        "# B\n\n**Status log**\n- 2026-09-25 15:30 · y · Approved → In progress\n"
        "- 2026-09-25 15:31 · y · In progress → Review\n", encoding="utf-8")
    probe = waiting._queue_stamp_probe(directives)
    assert probe() == "2026-09-25 15:31"
    # an mtime bump with no stamp change rescans but reports the same stamp
    (directives / "A.md").write_text("# A edited\n", encoding="utf-8")
    os.utime(directives / "A.md", (1_900_000_000, 1_900_000_000))
    assert probe() == "2026-09-25 15:31"
    (directives / "C.md").write_text(
        "# C\n\n**Status log**\n- 2026-09-25 16:01 · z · none → Queued\n",
        encoding="utf-8")
    os.utime(directives / "C.md", (2_000_000_000, 2_000_000_000))
    assert probe() == "2026-09-25 16:01"


# --- the CLI lines -----------------------------------------------------------


def write_config(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f"""
[install]
name = "t"
workspace = "{ws.as_posix()}"
state_dir = "{(tmp_path / 'state').as_posix()}"
[approvers]
humans = ["robert"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "o"
[accounts.devin]
team_id = "d"
""", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))


def test_wait_until_change_prints_changed_and_exits_0(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    monkeypatch.setattr(waiting, "until_change", lambda s, n, seams=None: ("mail", "id 42"))
    from agentflow_loop import cli
    assert cli.main(["wait", "600", "--until-change"]) == 0
    assert capsys.readouterr().out.strip() == "changed: mail id 42"


def test_wait_until_change_prints_quiet_and_exits_1(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    monkeypatch.setattr(waiting, "until_change", lambda s, n, seams=None: None)
    from agentflow_loop import cli
    assert cli.main(["wait", "600", "--until-change"]) == 1
    assert capsys.readouterr().out.strip() == "quiet 600s"
