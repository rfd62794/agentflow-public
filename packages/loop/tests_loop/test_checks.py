import json
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import checks, doctor, pulse

REPO = Path("C:/Github/AgentFlow")


def s(tmp_path):
    sd = tmp_path / "state"
    return SimpleNamespace(workspace=tmp_path / "ws", state_dir=sd, log_file=sd / "agentflow.log")


class Notes:
    def __init__(self):
        self.lines = []
    def notify(self, text, *, urgent=False):
        self.lines.append(text)
        return "sent"


def fake_git(behind=None):
    """pulse.py's git stand-in (wrapped by popen_fake): one `origin` remote, per-remote behind counts.
    Every other git call answers (0, "") - empty worktree list, empty ls-tree, empty show."""
    behind = behind or {}
    def run(cmd, **kw):
        args = cmd[3:]
        if args[0] == "remote":
            return SimpleNamespace(returncode=0, stdout="origin\n")
        if args[0] == "fetch":
            return SimpleNamespace(returncode=0, stdout="")
        if args[0] == "rev-list":
            ahead, back = behind.get("origin", (0, 0))
            return SimpleNamespace(returncode=0, stdout=f"{ahead}\t{back}\n")
        return SimpleNamespace(returncode=0, stdout="")
    return run


class _PopenFake:
    """subprocess.Popen stand-in around a synchronous fake_git run function:
    pulse._git goes through hard_stop.run_process (Popen + communicate)."""

    def __init__(self, run, cmd, kw):
        self._run, self._cmd, self._kw = run, cmd, kw
        self.args = cmd
        self.pid = 4242
        self.started = 100.0
        self.returncode = None

    def communicate(self, input=None, timeout=None):
        result = self._run(self._cmd, **self._kw)
        self.returncode = result.returncode
        return result.stdout, getattr(result, "stderr", "")

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode


def popen_fake(run):
    return lambda cmd, **kw: _PopenFake(run, cmd, kw)


def run_pulse(st, notes):
    return pulse.run(st, notifier=notes, repo=REPO,
                     scan=lambda ws: [], last_runs=lambda: {}, pid_alive=lambda pid: False)


def directive(status):
    return ("# T\n\n<!-- queue:start -->\n## Queue\n\n| Field | Value |\n|---|---|\n"
            f"| Status | {status} |\n| Assigned to | devin |\n<!-- queue:end -->\n")


# --- checks.doctor_findings ----------------------------------------------------


def test_doctor_findings_returns_only_the_non_ok_lines():
    run_checks = lambda st, pulse=False: [
        (True, "account claude: ok"),
        (False, "queue servers: multiple installs serving (a, b)"),
        (False, "mcp directive-queue: runs this install's code")]
    assert checks.doctor_findings(object(), run_checks=run_checks) == [
        "queue servers: multiple installs serving (a, b)",
        "mcp directive-queue: runs this install's code"]


def test_doctor_findings_runs_the_checks_in_pulse_mode(monkeypatch):
    """doctor_findings IS the pulse's pass: the real doctor.checks gets
    pulse=True so peer probes honor the peer_health backoff. A hand-run
    doctor keeps the False default."""
    seen = []
    monkeypatch.setattr(doctor, "checks", lambda st, pulse=False, **kw: seen.append(pulse) or [])
    checks.doctor_findings(object())
    assert seen == [True]


def test_an_injected_run_checks_keeps_its_one_argument_contract():
    """The `run_checks` seam predates pulse mode - callers inject a plain
    (settings) callable, which a `pulse=` kwarg would break with TypeError."""
    seen = []
    out = checks.doctor_findings(
        object(), run_checks=lambda st: seen.append(st) or [(False, "x")])
    assert out == ["x"] and len(seen) == 1


# --- checks.stale_worktrees -----------------------------------------------------


PORCELAIN = (
    "worktree C:/repo\nHEAD aaa\nbranch refs/heads/main\n\n"
    "worktree C:/wt/done\nHEAD bbb\nbranch refs/heads/directive/done\n\n"
    "worktree C:/wt/dirty\nHEAD ccc\nbranch refs/heads/directive/dirty\n\n"
    "worktree C:/wt/wip\nHEAD ddd\nbranch refs/heads/directive/wip\n\n"
    "worktree C:/wt/detached\nHEAD bbb\ndetached\n"
)


def worktree_git(repo, *args):
    """bbb/ccc are merged (ancestors of main), ddd is not; only C:/wt/dirty is dirty."""
    if args[:2] == ("worktree", "list"):
        return 0, PORCELAIN
    if args[:1] == ("rev-list",):          # origin/main does not exist in this fake
        return (0, "aaa\nbbb\nccc") if args[1] == "main" else (128, "")
    if args[:1] == ("status",):
        return 0, (" M file.py\n" if repo.name == "dirty" else "")
    return 1, ""


def test_stale_worktrees_reports_merged_and_clean_only():
    out = checks.stale_worktrees(Path("C:/repo"), git=worktree_git)
    # the primary checkout, the dirty worktree and the unmerged branch never appear
    assert out == [("C:/wt/done", "directive/done"), ("C:/wt/detached", None)]


def test_stale_worktrees_is_empty_when_git_cannot_list(tmp_path):
    assert checks.stale_worktrees(tmp_path, git=lambda repo, *a: (1, "")) == []


# --- checks.queue_divergence ----------------------------------------------------


def test_queue_divergence_names_statuses_that_differ(tmp_path):
    repo = tmp_path / "repo"
    d = repo / "docs" / "directives"
    d.mkdir(parents=True)
    (d / "Same.md").write_text(directive("Review"), encoding="utf-8")
    (d / "Moved.md").write_text(directive("In progress"), encoding="utf-8")
    (d / "New.md").write_text(directive("Draft"), encoding="utf-8")
    origin = {"docs/directives/Same.md": directive("Review"),
              "docs/directives/Moved.md": directive("Done"),
              "docs/directives/Gone.md": directive("Blocked")}

    def git(repo, *args):
        if args[0] == "ls-tree":
            return 0, "".join(f"{p}\n" for p in origin)
        if args[0] == "show":
            text = origin.get(args[1].split(":", 1)[1])
            return (0, text) if text is not None else (128, "")
        return 1, ""

    assert checks.queue_divergence(repo, git=git) == [
        ("Gone", None, "Blocked"), ("Moved", "In progress", "Done"), ("New", "Draft", None)]


def test_queue_divergence_is_empty_without_a_directives_dir(tmp_path):
    git = lambda repo, *a: (0, "") if a[0] == "ls-tree" else (1, "")
    assert checks.queue_divergence(tmp_path, git=git) == []


def divergence_git(origin, changed=(), untracked=(), diff_fails=False):
    """A git stand-in that answers the candidate-diff commands for real:
    ls-tree from `origin`, diff/ls-files from the given path lists, show from
    `origin`. `shown` records every `show` call so tests can assert which
    paths were actually fetched."""
    shown = []

    def git(repo, *args):
        if args[0] == "ls-tree":
            return 0, "".join(f"{p}\n" for p in origin)
        if args[0] == "diff":
            return (1, "") if diff_fails else (0, "".join(f"{p}\n" for p in changed))
        if args[0] == "ls-files":
            return 0, "".join(f"{p}\n" for p in untracked)
        if args[0] == "show":
            shown.append(args[1])
            text = origin.get(args[1].split(":", 1)[1])
            return (0, text) if text is not None else (128, "")
        return 1, ""

    git.shown = shown
    return git


def test_queue_divergence_skips_git_show_for_identical_files(tmp_path):
    """The perf fix: a file identical on both sides is never `git show`n - that was
    one subprocess per directive per pulse. Only real divergence candidates are."""
    repo = tmp_path / "repo"
    d = repo / "docs" / "directives"
    d.mkdir(parents=True)
    (d / "Same.md").write_text(directive("Review"), encoding="utf-8")
    (d / "Moved.md").write_text(directive("In progress"), encoding="utf-8")
    origin = {"docs/directives/Same.md": directive("Review"),
              "docs/directives/Moved.md": directive("Done")}
    git = divergence_git(origin, changed=["docs/directives/Moved.md"])

    assert checks.queue_divergence(repo, git=git) == [("Moved", "In progress", "Done")]
    assert git.shown == ["origin/main:docs/directives/Moved.md"]


def test_queue_divergence_reports_untracked_and_deleted_files(tmp_path):
    """Untracked local files never appear in `git diff` - ls-files --others must
    surface them; locally-deleted files appear in the diff (and the path sets)."""
    repo = tmp_path / "repo"
    d = repo / "docs" / "directives"
    d.mkdir(parents=True)
    # Untracked locally yet present on origin: in BOTH path sets, invisible to
    # `git diff` - only `ls-files --others` makes it a divergence candidate.
    (d / "Fresh.md").write_text(directive("Draft"), encoding="utf-8")
    origin = {"docs/directives/Fresh.md": directive("Queued"),
              "docs/directives/Gone.md": directive("Blocked"),
              "docs/directives/Same.md": directive("Review")}
    (d / "Same.md").write_text(directive("Review"), encoding="utf-8")
    git = divergence_git(origin,
                          changed=["docs/directives/Gone.md"],
                          untracked=["docs/directives/Fresh.md"])

    assert checks.queue_divergence(repo, git=git) == [
        ("Fresh", "Draft", "Queued"), ("Gone", None, "Blocked")]
    assert "origin/main:docs/directives/Same.md" not in git.shown


def test_queue_divergence_checks_everything_when_diff_fails(tmp_path):
    """A failed `git diff` means the differ-set is unknowable: fall back to
    checking every path (the old one-show-per-file behavior), never skip."""
    repo = tmp_path / "repo"
    d = repo / "docs" / "directives"
    d.mkdir(parents=True)
    (d / "Same.md").write_text(directive("Review"), encoding="utf-8")
    origin = {"docs/directives/Same.md": directive("Review")}
    git = divergence_git(origin, diff_fails=True)

    assert checks.queue_divergence(repo, git=git) == []
    assert git.shown == ["origin/main:docs/directives/Same.md"]


# --- pulse wiring ----------------------------------------------------------------


def test_a_doctor_finding_is_announced_once_not_every_pulse(tmp_path, monkeypatch):
    st, notes = s(tmp_path), Notes()
    monkeypatch.setattr(pulse.subprocess, "Popen", popen_fake(fake_git()))
    findings = [[(True, "ok"), (False, "queue servers: multiple installs serving (a, b)")]]
    monkeypatch.setattr(doctor, "checks", lambda st, **kw: findings[0])
    run_pulse(st, notes)
    run_pulse(st, notes)                                   # same finding: silent
    assert len(notes.lines) == 1 and "multiple installs" in notes.lines[0]
    assert "doctor: queue servers" in notes.lines[0]
    findings[0] = [(True, "ok"), (False, "mcp directive-queue: not registered")]
    run_pulse(st, notes)                                   # a different finding is new information
    assert len(notes.lines) == 2 and "not registered" in notes.lines[1]


def test_a_stale_worktree_is_announced_once_per_path(tmp_path, monkeypatch):
    st, notes = s(tmp_path), Notes()
    monkeypatch.setattr(pulse.subprocess, "Popen", popen_fake(fake_git()))
    monkeypatch.setattr(doctor, "checks", lambda st, **kw: [(True, "ok")])
    stale = [[("C:/wt/old", "directive/done")]]
    monkeypatch.setattr(checks, "stale_worktrees", lambda repo, **kw: stale[0])
    run_pulse(st, notes)
    run_pulse(st, notes)                                   # still there: silent
    assert len(notes.lines) == 1 and "old" in notes.lines[0] and "directive/done" in notes.lines[0]
    stale[0] = [("C:/wt/old", "directive/done"), ("C:/wt/new", "directive/other")]
    run_pulse(st, notes)                                   # a second stale path is new information
    assert len(notes.lines) == 2 and "new" in notes.lines[1]


def test_behind_origin_names_divergent_statuses_capped_and_debounced(tmp_path, monkeypatch):
    st, notes = s(tmp_path), Notes()
    counts = {"origin": (0, 3)}
    monkeypatch.setattr(pulse.subprocess, "Popen", popen_fake(fake_git(behind=counts)))
    monkeypatch.setattr(doctor, "checks", lambda st, **kw: [(True, "ok")])
    monkeypatch.setattr(checks, "stale_worktrees", lambda repo, **kw: [])
    divs = [[(f"D{i}", "Review", "Done") for i in range(7)]]
    monkeypatch.setattr(checks, "queue_divergence", lambda repo: divs[0])
    run_pulse(st, notes)
    text = notes.lines[0]
    assert "behind origin/main" in text
    assert text.count("queue divergence:") == 6            # 5 named + the "...and 2 more" line
    assert "D0: local Review, origin Done" in text and "...and 2 more" in text
    run_pulse(st, notes)                                   # same count: the whole report is silent
    assert len(notes.lines) == 1
    counts["origin"] = (0, 4)                              # behind grew: the check fires again
    run_pulse(st, notes)                                   # but the same divergences stay seen
    assert len(notes.lines) == 2 and "queue divergence" not in notes.lines[1]
    counts["origin"] = (0, 5)
    divs[0][0] = ("D0", "Review", "Superseded")            # a NEW (file, origin status) pair
    run_pulse(st, notes)
    assert len(notes.lines) == 3 and "D0: local Review, origin Superseded" in notes.lines[2]


def test_divergence_is_only_checked_when_the_behind_check_fires(tmp_path, monkeypatch):
    st, notes = s(tmp_path), Notes()
    monkeypatch.setattr(pulse.subprocess, "Popen", popen_fake(fake_git()))
    monkeypatch.setattr(doctor, "checks", lambda st, **kw: [(True, "ok")])
    monkeypatch.setattr(checks, "stale_worktrees", lambda repo, **kw: [])
    calls = []
    monkeypatch.setattr(checks, "queue_divergence", lambda repo: calls.append(repo) or [])
    run_pulse(st, notes)                                   # even with origin: no check, no report
    assert calls == [] and notes.lines == []


def test_a_partial_stale_worktree_pass_says_so_and_keeps_deferred_seen(tmp_path, monkeypatch):
    st, notes = s(tmp_path), Notes()
    monkeypatch.setattr(pulse.subprocess, "Popen", popen_fake(fake_git()))
    monkeypatch.setattr(doctor, "checks", lambda st, **kw: [(True, "ok")])
    seen_args = []

    def fake(repo, *, stats=None, **kw):
        seen_args.append(kw)
        if len(seen_args) == 1:                            # pass 1: complete, two stale
            return [("C:/wt/a", "ba"), ("C:/wt/b", "bb")]
        stats.update(partial=True, budget_s=45.0, deferred=1, total=2,
                     deferred_paths=["C:/wt/b"])           # pass 2: b not re-checked
        return [("C:/wt/a", "ba")]

    monkeypatch.setattr(checks, "stale_worktrees", fake)
    run_pulse(st, notes)
    out = run_pulse(st, notes)
    assert seen_args[0]["budget_s"] == 45.0 and seen_args[0]["state_dir"] == st.state_dir
    assert out["stale_worktrees_partial"].startswith("stale worktrees: partial (budget 45s")
    assert "1 of 2" in out["stale_worktrees_partial"]
    seen = json.loads((st.state_dir / pulse.SEEN_FILE).read_text())
    assert seen["worktrees"] == {"C:/wt/a": "ba", "C:/wt/b": "bb"}   # b stays seen: no re-announce
    run_pulse(st, notes)                                   # (pass 3 partial again) still silent
    assert len(notes.lines) == 1
