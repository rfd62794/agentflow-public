"""peer_events: the peer-events log /announce records and news/pulse read back."""

import json

from agentflow_loop import peer_events


def test_record_stamps_received_at_and_recent_reads_back(tmp_path):
    stored = peer_events.record(tmp_path, {"kind": "main_advanced",
                                           "install": "tower-b",
                                           "repo": "AgentFlow", "remote": "origin",
                                           "sha": "abc123"})
    assert stored["received_at"]                     # a local stamp the approve check compares
    lines = peer_events.events_path(tmp_path).read_text(encoding="utf-8").splitlines()
    assert json.loads(lines[0])["sha"] == "abc123"
    assert peer_events.recent(tmp_path) == [stored]


def test_record_bounds_the_file_at_keep(tmp_path):
    for i in range(10):
        peer_events.record(tmp_path, {"kind": "status_changed", "n": i}, keep=6)
    lines = peer_events.events_path(tmp_path).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 6
    assert json.loads(lines[0])["n"] == 4            # the oldest fell off the front
    assert json.loads(lines[-1])["n"] == 9
    assert peer_events.KEEP == 500


def test_record_returns_none_when_the_state_dir_cannot_be_written(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    assert peer_events.record(blocker / "state", {"kind": "status_changed"}) is None


def test_recent_returns_the_last_n_and_drops_junk(tmp_path):
    peer_events.record(tmp_path, {"kind": "status_changed", "n": 0})
    with open(peer_events.events_path(tmp_path), "a", encoding="utf-8") as fh:
        fh.write("not json\n")
    peer_events.record(tmp_path, {"kind": "status_changed", "n": 1})
    assert [e["n"] for e in peer_events.recent(tmp_path)] == [0, 1]
    assert [e["n"] for e in peer_events.recent(tmp_path, 1)] == [1]
    assert peer_events.recent(tmp_path / "missing") == []


def test_main_ahead_flags_shas_the_local_repo_lacks(tmp_path):
    repo = tmp_path / "AgentFlow"
    repo.mkdir()
    sd = tmp_path / "state"
    peer_events.record(sd, {"kind": "main_advanced", "install": "tower-b",
                            "repo": "AgentFlow", "remote": "upstream",
                            "sha": "f" * 40})
    # a different repo's event and a non-main_advanced kind are both ignored
    peer_events.record(sd, {"kind": "main_advanced", "install": "tower-b",
                            "repo": "OtherRepo", "remote": "origin", "sha": "e" * 40})
    peer_events.record(sd, {"kind": "status_changed", "install": "tower-b",
                            "repo": "AgentFlow", "directive": "X.md",
                            "from": "Queued", "to": "Approved", "actor": "robert"})

    def git(r, *args):
        assert args[:2] == ("cat-file", "-e")
        return (128, "") if args[2].startswith("f" * 40) else (0, "")

    out = peer_events.main_ahead(repo, sd, git=git)
    assert [e["sha"] for e in out] == ["f" * 40]
    # names the peer's sha and the remote to fetch; keeps pulse's " behind " + "/main"
    assert peer_events.ahead_lines(repo, sd, git=git) == [
        f"AgentFlow: main is behind upstream/main - peer tower-b is at "
        f"{'f' * 12}, fetch upstream"]


def test_main_ahead_against_a_real_repo(tmp_path):
    import subprocess

    repo = tmp_path / "AgentFlow"
    repo.mkdir()

    def run(*args):
        return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t",
                               "-c", "user.email=t@e", *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    run("init", "-q", "-b", "main")
    (repo / "f.txt").write_text("x\n", encoding="utf-8")
    run("add", ".")
    run("commit", "-q", "-m", "init")
    held = run("rev-parse", "HEAD")
    sd = tmp_path / "state"
    peer_events.record(sd, {"kind": "main_advanced", "install": "laptop",
                            "repo": "AgentFlow", "remote": "origin", "sha": held})
    peer_events.record(sd, {"kind": "main_advanced", "install": "tower",
                            "repo": "AgentFlow", "remote": "upstream", "sha": "d" * 40})
    assert [e["install"] for e in peer_events.main_ahead(repo, sd)] == ["tower"]


def test_a_sha_main_already_holds_is_not_ahead(tmp_path):
    repo = tmp_path / "AgentFlow"
    repo.mkdir()
    sd = tmp_path / "state"
    peer_events.record(sd, {"kind": "main_advanced", "install": "tower-b",
                            "repo": "AgentFlow", "remote": "origin", "sha": "f" * 40})
    assert peer_events.main_ahead(repo, sd, git=lambda r, *a: (0, "")) == []
    assert peer_events.ahead_lines(repo, sd, git=lambda r, *a: (0, "")) == []


def test_main_ahead_reads_only_the_newest_event_per_install(tmp_path):
    repo = tmp_path / "AgentFlow"
    repo.mkdir()
    sd = tmp_path / "state"
    peer_events.record(sd, {"kind": "main_advanced", "install": "tower-b",
                            "repo": "AgentFlow", "remote": "origin", "sha": "a" * 40})
    peer_events.record(sd, {"kind": "main_advanced", "install": "tower-b",
                            "repo": "AgentFlow", "remote": "origin", "sha": "b" * 40})
    checked = []

    def git(r, *args):
        checked.append(args[2].split("^")[0])
        return 0, ""

    assert peer_events.main_ahead(repo, sd, git=git) == []
    assert checked == ["b" * 40]
