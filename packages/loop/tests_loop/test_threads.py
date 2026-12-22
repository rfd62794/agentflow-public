"""Shared agent threads (Shared_Agent_Threads_Directive, 2026-11-17).

Named, append-only JSONL files under <state_dir>/threads/<name>.jsonl - the
cheap middle between heavyweight mail and durable docs/notes for agents on
one install. The entry carries {seq, ts, actor, kind, text, refs}: seq is the
--since cursor, refs the structured pointers a peer acts on.
"""

import json
from datetime import datetime

import pytest

from agentflow_loop import cli, threads


# --- the store -------------------------------------------------------------------


def test_post_read_round_trip(tmp_path):
    threads.post(tmp_path, "tower", "devin-tower-overseer", "mid-verify on #12",
                 refs={"repo": "AgentFlow", "pr": 12})
    [entry] = threads.read(tmp_path, "tower")
    assert entry["actor"] == "devin-tower-overseer"
    assert entry["kind"] == "note"
    assert entry["text"] == "mid-verify on #12"
    assert entry["refs"] == {"repo": "AgentFlow", "pr": 12}
    assert entry["seq"] == 1 and entry["ts"]


def test_seq_increments_and_survives_a_process_restart(tmp_path):
    """File-backed by construction: a reader in a fresh process (nothing cached
    module-level - read() opens the file every call) sees what a writer left."""
    threads.post(tmp_path, "t", "a", "one")
    threads.post(tmp_path, "t", "b", "two")
    path = tmp_path / "threads" / "t.jsonl"
    assert path.is_file()
    raw = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [e["seq"] for e in raw] == [1, 2]
    assert [e["text"] for e in threads.read(tmp_path, "t")] == ["one", "two"]


def test_since_returns_only_entries_after_the_cursor(tmp_path):
    for i in range(3):
        threads.post(tmp_path, "t", "a", f"e{i + 1}")
    assert [e["seq"] for e in threads.read(tmp_path, "t", since=1)] == [2, 3]
    assert threads.read(tmp_path, "t", since=3) == []


def test_last_bounds_the_read_to_the_newest_entries(tmp_path):
    for i in range(3):
        threads.post(tmp_path, "t", "a", f"e{i + 1}")
    assert [e["seq"] for e in threads.read(tmp_path, "t", last=2)] == [2, 3]
    # --since and --last compose: filter first, then bound.
    assert [e["seq"] for e in threads.read(tmp_path, "t", since=1, last=1)] == [3]


def test_a_thread_nobody_posted_to_reads_empty(tmp_path):
    # Open reads: a peer polling a thread before its first post gets quiet, not an error.
    assert threads.read(tmp_path, "nope") == []
    assert threads.list_threads(tmp_path) == []


def test_list_orders_by_last_activity_and_names_the_tail(tmp_path):
    threads.post(tmp_path, "alpha", "a", "first",
                 now=datetime(2026, 11, 17, 11, 0).astimezone())
    threads.post(tmp_path, "beta", "b", "second",
                 now=datetime(2026, 11, 17, 12, 0).astimezone())
    threads.post(tmp_path, "alpha", "a", "third",
                 now=datetime(2026, 11, 17, 13, 0).astimezone())
    rows = threads.list_threads(tmp_path)
    assert [r["name"] for r in rows] == ["alpha", "beta"]
    assert rows[0]["entries"] == 2 and rows[0]["last_actor"] == "a"


def test_a_corrupt_line_does_not_take_the_thread_down(tmp_path):
    path = tmp_path / "threads" / "t.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text('{"seq": 1, "ts": "t", "actor": "a", "kind": "note", "text": "ok"}\n'
                    "not json\n", encoding="utf-8")
    assert [e["text"] for e in threads.read(tmp_path, "t")] == ["ok"]
    # and the next post still gets seq 2, not a fresh sequence
    assert threads.post(tmp_path, "t", "a", "more")["seq"] == 2


# --- what is refused ---------------------------------------------------------------


@pytest.mark.parametrize("name", ["", "  ", "Bad Name", "UPPER", "../etc", "a/b",
                                  "con", "nul", "x" * 65])
def test_malformed_names_are_refused(tmp_path, name):
    with pytest.raises(threads.ThreadError):
        threads.post(tmp_path, name, "a", "text")
    with pytest.raises(threads.ThreadError):
        threads.read(tmp_path, name)


@pytest.mark.parametrize("text", ["", "   ", "x" * 4001])
def test_malformed_text_is_refused(tmp_path, text):
    with pytest.raises(threads.ThreadError):
        threads.post(tmp_path, "t", "a", text)


@pytest.mark.parametrize("actor", ["", "  ", "two words", "x" * 81])
def test_malformed_actor_is_refused(tmp_path, actor):
    with pytest.raises(threads.ThreadError):
        threads.post(tmp_path, "t", actor, "text")


def test_unknown_kind_is_refused(tmp_path):
    with pytest.raises(threads.ThreadError):
        threads.post(tmp_path, "t", "a", "text", kind="judgment")


def test_refs_parse_and_validate():
    refs = threads.parse_refs(["repo=AgentFlow", "pr=12", "branch=directive/x"])
    assert refs == {"repo": "AgentFlow", "pr": 12, "branch": "directive/x"}
    for bad in ("no-equals", "bogus=1", "repo=", "sha=" + "x" * 201):
        with pytest.raises(threads.ThreadError):
            threads.parse_refs([bad])


def test_post_refuses_a_ref_key_outside_the_fixed_set(tmp_path):
    with pytest.raises(threads.ThreadError):
        threads.post(tmp_path, "t", "a", "text", refs={"bogus": "1"})


def test_two_overlapping_posts_never_share_a_seq(tmp_path, monkeypatch):
    import threading
    import time
    real = threads._entries

    def slow(path):                      # widen the read-then-append window
        out = real(path)
        time.sleep(0.05)
        return out

    monkeypatch.setattr(threads, "_entries", slow)
    errors = []

    def writer(who):
        try:
            for i in range(4):
                threads.post(tmp_path, "race", who, f"{who} {i}")
        except Exception as exc:         # noqa: BLE001
            errors.append(exc)

    ts = [threading.Thread(target=writer, args=(w,)) for w in ("a", "b")]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errors
    seqs = [e["seq"] for e in real(tmp_path / "threads" / "race.jsonl")]
    assert sorted(seqs) == list(range(1, 9))
    assert [r["name"] for r in threads.list_threads(tmp_path)] == ["race"]   # lock file is no thread


# --- the beat-report line -----------------------------------------------------------


def test_beat_line_is_none_until_a_thread_exists(tmp_path):
    # Degrades quietly: a beat on an install nobody ever threaded on prints nothing.
    assert threads.beat_line(tmp_path) is None


def test_beat_line_writes_nothing_until_a_thread_exists(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    assert threads.beat_line(state) is None
    assert list(state.iterdir()) == []          # no threads/ dir, no cursor file


def test_beat_line_counts_unread_then_goes_quiet(tmp_path):
    threads.post(tmp_path, "tower", "a", "one")
    threads.post(tmp_path, "merge", "b", "two")
    assert threads.beat_line(tmp_path) == "threads: 2 unread (tower: 1, merge: 1)"
    assert threads.beat_line(tmp_path) == "threads: none new (2 named)"
    threads.post(tmp_path, "tower", "a", "three")
    assert threads.beat_line(tmp_path) == "threads: 1 unread (tower: 1)"


# --- the CLI verb --------------------------------------------------------------------


def _write_config(tmp_path, monkeypatch):
    """A minimal install config: state_dir outside both workspace and checkout."""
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
    return tmp_path / "state"


def test_cli_post_read_list_round_trip(tmp_path, monkeypatch, capsys):
    _write_config(tmp_path, monkeypatch)
    text = tmp_path / "note.txt"
    text.write_text("hold dispatch on Y\n", encoding="utf-8")
    assert cli.main(["thread", "post", "tower", "--as", "devin-x",
                     "--text-file", str(text), "--ref", "pr=9"]) == 0
    assert "posted #1" in capsys.readouterr().out
    assert cli.main(["thread", "read", "tower"]) == 0
    out = capsys.readouterr().out
    assert "devin-x" in out and "hold dispatch on Y" in out and '"pr":9' in out
    assert cli.main(["thread", "list"]) == 0
    assert "tower: 1 entries" in capsys.readouterr().out


def test_cli_post_defaults_the_actor_to_the_cli_actor(tmp_path, monkeypatch, capsys):
    _write_config(tmp_path, monkeypatch)
    text = tmp_path / "note.txt"
    text.write_text("hi\n", encoding="utf-8")
    assert cli.main(["thread", "post", "t", "--text-file", str(text)]) == 0
    [entry] = threads.read(tmp_path / "state", "t")
    assert entry["actor"].startswith("robert-claude")   # conftest scrubs the env actors


def test_cli_refuses_a_bad_name_and_a_missing_text_file(tmp_path, monkeypatch, capsys):
    _write_config(tmp_path, monkeypatch)
    text = tmp_path / "note.txt"
    text.write_text("hi\n", encoding="utf-8")
    assert cli.main(["thread", "post", "Bad Name", "--as", "a",
                     "--text-file", str(text)]) == 2
    assert "Bad Name" in capsys.readouterr().err
    assert cli.main(["thread", "post", "t", "--as", "a",
                     "--text-file", str(tmp_path / "nope.txt")]) == 2
    assert "--text-file" in capsys.readouterr().err


def test_beat_report_omits_the_thread_line_when_there_are_none(tmp_path):
    from types import SimpleNamespace
    from agentflow_loop import beat_report
    seams = SimpleNamespace(
        swarm=lambda: {"self": {"label": "t", "runs": {}}, "peers": {"items": []}},
        mail_new=lambda: [],
        dead=lambda: [],
        decisions=lambda: [],
        git=lambda *a: (1, ""),
        held=lambda: [],
        threads=lambda: threads.beat_line(tmp_path),
    )
    settings = SimpleNamespace(state_dir=tmp_path)
    assert not any(line.startswith("threads:") for line in
                   beat_report.render(settings, seams).splitlines())
    threads.post(tmp_path, "tower", "a", "hi")
    out = beat_report.render(settings, seams)
    assert "threads: 1 unread (tower: 1)" in out.splitlines()


def test_beat_report_survives_a_threads_seam_that_raises(tmp_path):
    from types import SimpleNamespace
    from agentflow_loop import beat_report
    seams = SimpleNamespace(
        swarm=lambda: {"self": {"label": "t", "runs": {}}, "peers": {"items": []}},
        mail_new=lambda: [], dead=lambda: [], decisions=lambda: [],
        git=lambda *a: (1, ""), held=lambda: [],
        threads=lambda: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    settings = SimpleNamespace(state_dir=tmp_path)
    out = beat_report.render(settings, seams)
    assert not any(line.startswith("threads:") for line in out.splitlines())
