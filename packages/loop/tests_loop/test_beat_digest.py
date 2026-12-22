"""`agentflow beat-digest` (Beat_Digest_Command_Directive): the overseer beat's
deterministic what-changed read - five fail-soft sources diffed against
<state_dir>/beat-digest.json, exactly `NOTHING NEW` on a quiet beat.

All seams are fakes: no gh, no git, no mailbox, no model. The only real write
any test allows is the digest's own state file under tmp_path.
"""

import json
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import beat_digest, beat_pool


def settings(tmp_path, **kw):
    base = dict(name="cleanroom", workspace=tmp_path / "ws",
                state_dir=tmp_path / "state", protected=frozenset())
    base.update(kw)
    return SimpleNamespace(**base)


def seams(**kw):
    base = dict(
        mail_new=lambda: [],
        prs=lambda: {},
        heads=lambda: {},
        queue_rows=lambda: {"review": set(), "blocked": set(), "held": set()},
        runs=lambda: {"dead": [], "stalled": [], "live": []},
        evidence=lambda repo, head: None,
        clock=lambda: datetime(2026, 10, 4, 12, 0, tzinfo=timezone.utc),
    )
    base.update(kw)
    return SimpleNamespace(**base)


def ev(failed=0, passed=10):
    return SimpleNamespace(suite={"failed": failed, "passed": passed})


def mail(id_, sender="peer", at="2026-10-04T11:00:00", text="hello"):
    return {"id": id_, "from": sender, "at": at, "text": text}


def read_state(st):
    return json.loads((Path(st.state_dir) / "beat-digest.json").read_text())


# --- the anchored contract tests ----------------------------------------------


def test_digest_groups_new_items_by_source(tmp_path):
    st = settings(tmp_path)
    sm = seams(
        mail_new=lambda: [mail(7, "robert-claude-tower"),
                          mail(8, "devin-laptop-overseer")],
        prs=lambda: {"AgentFlow": [{"number": 512, "title": "t",
                                    "headRefOid": "3fa9c1de"},
                                   {"number": 513, "title": "u",
                                    "headRefOid": "9d2e1100"}]},
        heads=lambda: {"AgentFlow": {"docs/foo": "9d2e11aa" * 5}},
        queue_rows=lambda: {"review": {"AgentFlow/Foo.md", "AgentFlow/Bar.md"},
                            "blocked": set(), "held": set()},
        runs=lambda: {"dead": [("AgentFlow/Baz.md", "pid gone")],
                      "stalled": [], "live": []},
        evidence=lambda repo, head: ev() if head.startswith("3fa9") else None,
    )
    out = beat_digest.digest(st, sm)
    text = "\n".join(out["lines"])
    assert "mail #7 robert-claude-tower" in text
    assert "mail #8 devin-laptop-overseer" in text
    assert "prs: AgentFlow#512 new (head 3fa9c1d, verify green)" in text
    assert "prs: AgentFlow#513 new (head 9d2e110, verify none)" in text
    assert "pushes: AgentFlow docs/foo new -> 9d2e11a" in text
    assert "review: AgentFlow/Bar.md" in text and "review: AgentFlow/Foo.md" in text
    assert "runs: AgentFlow/Baz.md (pid gone) appeared" in text
    # grouped in the pinned order
    order = ("mail #", "prs:", "pushes:", "review:", "runs:")
    positions = [i for l in out["lines"]
                 for i, p in enumerate(order) if l.startswith(p)]
    assert positions == sorted(positions)
    assert positions                                          # every source printed
    assert out["nothing_new"] is False


def test_nothing_new_exact_string(tmp_path):
    st = settings(tmp_path)
    sm = seams()
    beat_digest.digest(st, sm)                       # first run writes the baseline
    out = beat_digest.digest(st, sm)
    assert out["lines"] == ["NOTHING NEW"]
    assert out["nothing_new"] is True


def test_state_makes_second_run_quiet(tmp_path):
    st = settings(tmp_path)
    sm = seams(mail_new=lambda: [mail(5)])
    first = beat_digest.digest(st, sm)
    assert any("mail #5" in l for l in first["lines"])
    second = beat_digest.digest(st, sm)
    assert second["lines"] == ["NOTHING NEW"]
    # a change in exactly one source surfaces only that item
    sm.prs = lambda: {"AgentFlow": [{"number": 9, "headRefOid": "abc1234"}]}
    third = beat_digest.digest(st, sm)
    assert third["lines"] == ["prs: AgentFlow#9 new (head abc1234, verify none)"]


def test_fail_soft_per_source(tmp_path):
    st = settings(tmp_path)
    beat_digest.digest(st, seams())                  # baseline
    sm = seams(mail_new=lambda: (_ for _ in ()).throw(RuntimeError("hub down")),
               prs=lambda: {"AgentFlow": [{"number": 1, "headRefOid": "aaabbb1"}]})
    out = beat_digest.digest(st, sm)
    text = "\n".join(out["lines"])
    assert "mail: unknown (RuntimeError" in text
    assert "prs: AgentFlow#1 new" in text            # the other sources still print
    assert out["nothing_new"] is False
    assert "NOTHING NEW" not in text


def test_missing_or_corrupt_state_is_first_run(tmp_path):
    st = settings(tmp_path)
    (Path(st.state_dir)).mkdir(parents=True)
    (Path(st.state_dir) / "beat-digest.json").write_text("{corrupt")
    sm = seams(mail_new=lambda: [mail(1)])
    out = beat_digest.digest(st, sm)
    assert out["first_run"] is True
    assert any("mail #1" in l for l in out["lines"])
    state = read_state(st)                           # state was still written
    assert state["mail_last_id"] == 1
    # and a second run is quiet now
    assert beat_digest.digest(st, sm)["lines"] == ["NOTHING NEW"]


def test_since_and_json(tmp_path, capsys):
    st = settings(tmp_path)
    sm = seams(mail_new=lambda: [mail(4, at="2026-10-03T09:00:00")])
    beat_digest.digest(st, sm)
    before = read_state(st)
    old = dict(before)

    # --since re-shows mail older than the stored id but newer than the override,
    # and never rewrites the stored ids
    out = beat_digest.digest(st, sm, since=datetime(2026, 10, 2, tzinfo=timezone.utc))
    assert any("mail #4" in l for l in out["lines"])
    assert read_state(st) == old

    code = beat_digest.main(st, json_output=True, seams=sm)
    blob = json.loads(capsys.readouterr().out)
    assert code == 0
    assert set(blob) == {"nothing_new", "sources", "unknown", "timed_out"}
    assert blob["nothing_new"] is True
    # --json on a changed beat reports per-source lines
    sm.prs = lambda: {"AgentFlow": [{"number": 3, "headRefOid": "fedcba9"}]}
    beat_digest.main(st, json_output=True, seams=sm)
    blob = json.loads(capsys.readouterr().out)
    assert blob["nothing_new"] is False
    assert blob["sources"]["prs"] == ["prs: AgentFlow#3 new (head fedcba9, verify none)"]


def test_digest_is_read_only(tmp_path):
    """The digest writes beat-digest.json and nothing else; the shared mailbox
    cursor is never touched (the mail seam is the same non-advancing read
    beat_report uses - this asserts no file besides the state file appears)."""
    st = settings(tmp_path)
    state_dir = Path(st.state_dir)
    state_dir.mkdir(parents=True)
    (state_dir / "mailbox-cursor.json").write_text('{"since": 3}')
    beat_digest.digest(st, seams(mail_new=lambda: [mail(9)]))
    assert json.loads((state_dir / "mailbox-cursor.json").read_text()) == {"since": 3}
    assert {p.name for p in state_dir.iterdir()} == {"mailbox-cursor.json",
                                                     "beat-digest.json"}
    beat_digest.digest(st, seams())
    assert {p.name for p in state_dir.iterdir()} == {"mailbox-cursor.json",
                                                     "beat-digest.json"}


def test_protected_repos_skipped(tmp_path):
    st = settings(tmp_path, protected=frozenset(
        {"ProtectedApp", "ProtectedLists"}))
    sm = seams(
        prs=lambda: {"ProtectedApp": [{"number": 1, "headRefOid": "aaaaaaa"}],
                     "AgentFlow": []},
        heads=lambda: {"ProtectedLists": {"main": "b" * 40}, "AgentFlow": {}},
        queue_rows=lambda: {"review": {"ProtectedApp/X.md",
                                      "AgentFlow/Y.md"},
                            "blocked": {"ProtectedLists/Z.md"}, "held": set()},
        runs=lambda: {"dead": [("ProtectedLists/Q.md", "pid gone")],
                      "stalled": ["ProtectedApp/R.md (stalled)"],
                      "live": ["AgentFlow/W.md (live)"]},
    )
    out = beat_digest.digest(st, sm)
    text = "\n".join(out["lines"])
    for word in ("ServiceOne", "ServiceList"):
        assert word not in text
    assert "review: AgentFlow/Y.md" in text
    assert "runs: AgentFlow/W.md (live) appeared" in text


def test_verify_lane_temp_clones_skipped(tmp_path):
    """A verify lane clone (agentflow-verify-*) beside the real repos is not a repo:
    one fresh clone flooded the Tower digest with 400+ "new" branches (2026-10-10)."""
    clone = "agentflow-verify-4bji81j1"
    sm = seams(
        prs=lambda: {clone: [{"number": 1, "headRefOid": "aaaaaaa"}], "AgentFlow": []},
        heads=lambda: {clone: {"build/x": "b" * 40}, "AgentFlow": {}},
        queue_rows=lambda: {"review": {f"{clone}/X.md", "AgentFlow/Y.md"},
                            "blocked": set(), "held": set()},
        runs=lambda: {"dead": [(f"{clone}/Q.md", "pid gone")], "stalled": [],
                      "live": ["AgentFlow/W.md (live)"]},
    )
    text = "\n".join(beat_digest.digest(settings(tmp_path), sm)["lines"])
    assert "agentflow-verify" not in text
    assert "review: AgentFlow/Y.md" in text


def test_hidden_covers_protected_and_verify_lane_clones():
    assert beat_digest._hidden("ProtectedLists", frozenset({"ProtectedLists"}))
    assert beat_digest._hidden("agentflow-verify-abc", frozenset())
    assert not beat_digest._hidden("AgentFlow", frozenset())


def test_loop_seed_uses_beat_digest():
    seed = (Path(__file__).resolve().parents[3] / "docs" / "overseer"
            / "loop.seed.md").read_text(encoding="utf-8")
    assert "beat-digest" in seed
    assert "NOTHING NEW" in seed


# --- supplementary: the compact cap --------------------------------------------


def test_a_failed_source_keeps_its_baseline(tmp_path):
    """#523 review: a source that errors must not reset its stored set - the
    next good beat diffs against the last good read, not an empty map."""
    st = settings(tmp_path)
    sm = seams(prs=lambda: {"AgentFlow": [{"number": 1, "headRefOid": "aaaaaa1"}]})
    beat_digest.digest(st, sm)                       # baseline: pr_heads {A#1}
    broken = seams(prs=lambda: (_ for _ in ()).throw(RuntimeError("gh down")))
    out = beat_digest.digest(st, broken)             # prs: unknown -> baseline kept
    assert "prs: unknown" in "\n".join(out["lines"])
    # the next good read sees the SAME pr list -> not "new" again
    out2 = beat_digest.digest(st, sm)
    assert out2["lines"] == ["NOTHING NEW"]


def test_a_source_caps_at_five_items_plus_more(tmp_path):
    st = settings(tmp_path)
    msgs = [mail(i) for i in range(1, 10)]
    out = beat_digest.digest(st, seams(mail_new=lambda: msgs))
    mails = [l for l in out["lines"] if l.startswith("mail #")]
    assert len(mails) == 5
    assert "(+4 more)" in "\n".join(out["lines"])


# --- peek: the non-consuming diff (Adaptive_Overseer_Beat_Cadence) --------------


def test_peek_diffs_without_consuming(tmp_path):
    st = settings(tmp_path)
    beat_digest.digest(st, seams())                  # baseline
    before = (Path(st.state_dir) / "beat-digest.json").read_bytes()
    sm = seams(mail_new=lambda: [mail(11)])
    out = beat_digest.peek(st, sm)
    assert out["changed"] is True
    assert out["sources"]["mail"] == ["mail #11 peer: hello"]
    assert out["unknown"] == []
    assert (Path(st.state_dir) / "beat-digest.json").read_bytes() == before
    assert not (Path(st.state_dir) / "beat-fingerprint.json").exists()
    # the pending change still surfaces on the consuming digest
    assert any("mail #11" in l for l in beat_digest.digest(st, sm)["lines"])


def test_peek_first_run_is_changed_and_writes_nothing(tmp_path):
    st = settings(tmp_path)
    Path(st.state_dir).mkdir(parents=True)
    out = beat_digest.peek(st, seams())
    assert out["changed"] is True                     # no baseline to be quiet against
    assert {p.name for p in Path(st.state_dir).iterdir()} == set()


def test_peek_marks_unknown_sources_changed(tmp_path):
    st = settings(tmp_path)
    beat_digest.digest(st, seams())
    out = beat_digest.peek(st, seams(
        mail_new=lambda: (_ for _ in ()).throw(RuntimeError("hub down"))))
    assert out["changed"] is True and out["unknown"] == ["mail"]
    assert out["sources"]["mail"][0].startswith("mail: unknown")


# --- the real seam bundle's net phase: pooled, budgeted, memoized -------------
# (the Tower's ~1s-per-spawn box made the sequential sweep take minutes)


def _repo_dirs(workspace: Path, names) -> None:
    for name in names:
        (workspace / name / ".git").mkdir(parents=True)


def _net_seams(tmp_path, monkeypatch, *, names=("A", "B", "C"),
               budget_s=60.0, slug=None, git=None, list_prs=None,
               index_names=None):
    """A REAL default_seams bundle over fake repo dirs: slug_of, list_prs and
    pulse._git are patched out so no gh, git or network runs; the local
    sources (mail/queue/runs/hardware) are quiet fakes. Returns
    (settings, seams, counters)."""
    from agentflow_loop import merge_ready, pulse
    beat_digest._SLUGS.clear()      # the process-lifetime memo
    monkeypatch.setattr(beat_pool, "_sleep", lambda s: None)   # no retry pause
    ws = tmp_path / "ws"
    _repo_dirs(ws, names)
    # a usable repo index (the digest says so when it is not); default: every name
    (ws / "Agents").mkdir()
    (ws / "Agents" / "REPOS.md").write_text(
        "".join(f"| `{n}` | x |" + chr(10)
                for n in (names if index_names is None else index_names)),
        encoding="utf-8")
    calls = {"slug": 0, "scan": 0}

    def fake_slug(path):
        calls["slug"] += 1
        return slug(path) if slug else f"acct/{Path(path).name}"
    monkeypatch.setattr(merge_ready, "slug_of", fake_slug)
    monkeypatch.setattr(merge_ready, "list_prs",
                        list_prs or (lambda seams, slug: []))
    monkeypatch.setattr(pulse, "_git", git or (lambda repo, *a: (0, "")))

    real_iterdir = Path.iterdir
    def counting_iterdir(self):
        if self == ws:
            calls["scan"] += 1
        return real_iterdir(self)
    monkeypatch.setattr(Path, "iterdir", counting_iterdir)

    st = settings(tmp_path, workspace=ws)
    sm = beat_digest.default_seams(st, budget_s=budget_s)
    sm.mail_new = lambda: []
    sm.queue_rows = lambda: {"review": set(), "blocked": set(), "held": set()}
    sm.runs = lambda: {"dead": [], "stalled": [], "live": []}
    sm.hardware_lines = lambda: []
    return st, sm, calls


def test_repos_scan_and_slug_reads_run_once_per_gather(tmp_path, monkeypatch):
    """The Tower timeout's first half: every net source used to redo the
    workspace scan and its ~2 git spawns of slug_of per repo - ~150s before
    the first remote call. Now the bundle resolves once and _slug_of is
    cached for the process lifetime."""
    st, sm, calls = _net_seams(tmp_path, monkeypatch)
    beat_digest.digest(st, sm)                       # prs AND pushes read repos
    assert calls["scan"] == 1 and calls["slug"] == 3
    # a second digest on the SAME bundle re-scans nothing, and even a fresh
    # bundle resolves no slug twice (the lru cache spans bundles)
    beat_digest.digest(st, sm)
    beat_digest.digest(st, beat_digest.default_seams(st))
    assert calls["slug"] == 3


def test_the_per_repo_net_calls_run_in_parallel(tmp_path, monkeypatch):
    """8 repos x 0.3s ls-remote: sequential is ~2.4s, the 6-wide pool lands it
    near one call's cost."""
    names = [f"R{i}" for i in range(8)]
    def slow_git(repo, *a):
        time.sleep(0.3)
        return 0, "a" * 40 + "\trefs/heads/main"
    st, sm, _ = _net_seams(tmp_path, monkeypatch, names=names, git=slow_git)
    t0 = time.monotonic()
    got = sm.heads()
    assert time.monotonic() - t0 < 1.5
    assert got == {n: {"main": "a" * 40} for n in names}


def test_a_repo_past_the_net_budget_is_unknown_not_quiet(tmp_path, monkeypatch):
    """One repo's ls-remote outliving the shared deadline fails its source:
    `pushes: unknown (TimeoutError: ...)`, which counts as changed."""
    def slow_git(repo, *a):
        if Path(repo).name == "SlowRepo":
            time.sleep(0.5)
        return 0, "b" * 40 + "\trefs/heads/main"
    st, sm, _ = _net_seams(tmp_path, monkeypatch,
                           names=("FastRepo", "SlowRepo"),
                           budget_s=0.2, git=slow_git)
    out = beat_digest.digest(st, sm)
    assert out["unknown"] == ["pushes"]
    assert out["sources"]["pushes"][0].startswith("pushes: unknown (TimeoutError")
    assert out["nothing_new"] is False and "NOTHING NEW" not in out["lines"]


def test_an_exhausted_net_budget_marks_the_net_sources_unknown(tmp_path,
                                                             monkeypatch):
    """A slug pass that burns the whole budget leaves both net sources
    `unknown` - the deadline is ONE shared wall clock, never per-call."""
    def slow_slug(path):
        time.sleep(0.3)
        return f"acct/{Path(path).name}"
    st, sm, _ = _net_seams(tmp_path, monkeypatch, names=("A", "B"),
                           budget_s=0.05, slug=slow_slug)
    out = beat_digest.digest(st, sm)
    assert set(out["unknown"]) == {"prs", "pushes"}
    assert out["nothing_new"] is False


# --- the pooled net phase: daemon workers, fail-closed, deterministic ----------

_STUCK_NET = '''
import sys, threading, time
from pathlib import Path
from types import SimpleNamespace
from agentflow_loop import beat_digest, merge_ready
ws = Path(sys.argv[1]) / "ws"
for i in range(24):
    (ws / f"r{i:02d}" / ".git").mkdir(parents=True)
never = threading.Event()
merge_ready.slug_of = lambda path: never.wait() or "a/b"
st = SimpleNamespace(workspace=ws, state_dir=Path(sys.argv[1]) / "st",
                     protected=frozenset())
sm = beat_digest.default_seams(st, budget_s=0.5)
t0 = time.monotonic()
try:
    sm.prs()
except TimeoutError as exc:
    print("TimeoutError", round(time.monotonic() - t0, 2), exc)
'''


def test_a_stuck_net_phase_cannot_keep_the_process_alive(tmp_path):
    """The #873 hang, repeated: workers stuck forever (24 repos, 0.5s budget)
    must neither delay the raise nor hold the interpreter open at exit. A
    ThreadPoolExecutor would join its workers (and run the queued rows) in an
    atexit hook and never exit here."""
    script = tmp_path / "stuck_net.py"
    script.write_text(_STUCK_NET, encoding="utf-8")
    started = time.monotonic()
    done = subprocess.run([sys.executable, str(script), str(tmp_path)],
                          capture_output=True, text=True, timeout=60)
    wall = time.monotonic() - started
    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith("TimeoutError")
    assert "0 of 24 repos finished" in done.stdout
    assert wall < 15


def test_a_per_repo_exception_through_the_pool_makes_the_source_unknown(
        tmp_path, monkeypatch):
    def git(repo, *a):
        if Path(repo).name == "B":
            return 128, ""
        return 0, "c" * 40 + "\trefs/heads/main"
    st, sm, _ = _net_seams(tmp_path, monkeypatch, git=git)
    out = beat_digest.digest(st, sm)
    assert out["unknown"] == ["pushes"]
    assert "git ls-remote exited 128 for B" in out["sources"]["pushes"][0]
    assert out["nothing_new"] is False


def test_pooled_output_follows_rows_order_not_completion_order(
        tmp_path, monkeypatch):
    names = ["R0", "R1", "R2", "R3"]
    delays = {"R0": 0.4, "R1": 0.3, "R2": 0.2, "R3": 0.0}     # reversed finish
    done_order = []
    def git(repo, *a):
        n = Path(repo).name
        time.sleep(delays[n])
        done_order.append(n)
        return 0, f"{n[1]}" * 40 + "\trefs/heads/main"
    st, sm, _ = _net_seams(tmp_path, monkeypatch, names=names, git=git)
    got = sm.heads()
    assert done_order == ["R3", "R2", "R1", "R0"]
    assert list(got) == sorted(names) == list(got)
    assert got == {n: {"main": n[1] * 40} for n in names}


def test_a_timed_out_prs_source_keeps_its_baseline_through_the_pool(
        tmp_path, monkeypatch):
    block = threading.Event()
    mode = {"slow": False}
    def prs(seams, slug):
        if mode["slow"]:
            block.wait(5)
        return [{"number": 7, "headRefOid": "abc1234"}]
    st, sm, _ = _net_seams(tmp_path, monkeypatch, names=("A",),
                           list_prs=prs, budget_s=0.3)
    beat_digest.digest(st, sm)                       # good baseline
    base = read_state(st)["pr_heads"]
    assert base
    mode["slow"] = True
    slow = beat_digest.default_seams(st, budget_s=0.3)
    slow.mail_new, slow.runs = sm.mail_new, sm.runs
    slow.queue_rows, slow.hardware_lines = sm.queue_rows, sm.hardware_lines
    out = beat_digest.digest(st, slow)
    block.set()
    assert "prs" in out["unknown"] and out["nothing_new"] is False
    assert read_state(st)["pr_heads"] == base       # baseline carried forward


def _git_with_remote(repo, *args):
    """pulse._git fake: every checkout has an `origin`; ls-remote lists nothing."""
    return (0, "origin") if args == ("remote",) else (0, "")


def test_a_remoteless_checkout_is_skipped_and_noted(tmp_path, monkeypatch):
    """A fresh `git init` (no remote at all) used to fail the slug pass and
    blind prs AND pushes for every repo. It has nothing on GitHub to vanish
    from: skip it, keep the rest readable, and say so once."""
    def slug(path):
        return None if Path(path).name == "B" else f"acct/{Path(path).name}"
    def git(repo, *args):
        if args == ("remote",):
            return (0, "" if Path(repo).name == "B" else "origin")
        return (0, "")
    st, sm, _ = _net_seams(tmp_path, monkeypatch, slug=slug, git=git)
    out = beat_digest.digest(st, sm)
    assert out["unknown"] == []
    assert out["sources"]["repos"] == [
        "repos: skipped 1 remote-less checkouts (B)"]
    assert "repos: skipped 1 remote-less checkouts (B)" in out["lines"]
    assert set(sm.heads()) == {"A", "C"} and set(sm.prs()) == {"A", "C"}
    # the note is a change of set, not a standing alarm: next beat is quiet
    again = beat_digest.digest(st, sm)
    assert again["nothing_new"] is True and again["sources"]["repos"] == []


def test_a_checkout_with_a_remote_but_no_slug_is_still_unknown(tmp_path,
                                                               monkeypatch):
    def slug(path):
        return None if Path(path).name == "B" else f"acct/{Path(path).name}"
    st, sm, _ = _net_seams(tmp_path, monkeypatch, slug=slug,
                           git=_git_with_remote)
    out = beat_digest.digest(st, sm)
    assert set(out["unknown"]) == {"prs", "pushes"}
    assert "no slug for 1 of 3" in out["sources"]["prs"][0]
    assert out["sources"]["repos"] == []


def test_a_failed_remote_read_is_not_taken_for_no_remote(tmp_path,
                                                         monkeypatch):
    st, sm, _ = _net_seams(tmp_path, monkeypatch, slug=lambda p: None,
                           git=lambda repo, *a: (-1, ""))
    out = beat_digest.digest(st, sm)
    assert set(out["unknown"]) == {"prs", "pushes"}


def test_a_transient_slug_failure_is_unknown_and_not_cached(tmp_path,
                                                            monkeypatch):
    flaky = {"fail": True}
    def slug(path):
        if Path(path).name == "B" and flaky["fail"]:
            return None
        return f"acct/{Path(path).name}"
    st, sm, calls = _net_seams(tmp_path, monkeypatch, slug=slug,
                               git=_git_with_remote)
    out = beat_digest.digest(st, sm)
    assert set(out["unknown"]) == {"prs", "pushes"}  # B did not just vanish
    assert "no slug for 1 of 3" in out["sources"]["prs"][0]
    flaky["fail"] = False
    out = beat_digest.digest(st, sm)                 # same bundle retries
    assert out["unknown"] == []
    assert set(sm.heads()) == {"A", "B", "C"}


def test_the_net_phase_is_capped_at_net_workers(tmp_path, monkeypatch):
    lock = threading.Lock()
    live = {"now": 0, "peak": 0}
    def git(repo, *a):
        with lock:
            live["now"] += 1
            live["peak"] = max(live["peak"], live["now"])
        time.sleep(0.05)
        with lock:
            live["now"] -= 1
        return 0, "d" * 40 + "\trefs/heads/main"
    names = [f"R{i:02d}" for i in range(20)]
    st, sm, _ = _net_seams(tmp_path, monkeypatch, names=names, git=git)
    assert len(sm.heads()) == 20
    assert 1 < live["peak"] <= beat_digest.NET_WORKERS


def test_no_new_spawn_starts_after_the_deadline(tmp_path, monkeypatch):
    started = []
    def git(repo, *a):
        started.append(Path(repo).name)
        time.sleep(0.4)
        return 0, ""
    names = [f"R{i:02d}" for i in range(24)]
    st, sm, _ = _net_seams(tmp_path, monkeypatch, names=names, git=git,
                           budget_s=0.2)
    with pytest.raises(TimeoutError, match=r"0 of 24 repos finished"):
        sm.heads()
    time.sleep(0.6)                                  # let the abandoned finish
    assert len(started) <= beat_digest.NET_WORKERS


# --- WP3: the hardstops source renders in digest() ----------------------------


def test_a_hard_stop_streak_prints_its_digest_line(tmp_path):
    """The gather collected `hardstops` but digest()'s render loop skipped the
    source, so a level hanging every cycle produced changed=True with no
    line - the `hard stops:` row sat invisible for a month (WP3 review)."""
    st = settings(tmp_path)
    beat_digest.digest(st, seams())                  # quiet baseline
    sm = seams(hard_stops=lambda: ["hard stops: flow x223 at watch"])
    out = beat_digest.digest(st, sm)
    assert "hard stops: flow x223 at watch" in out["lines"]
    assert out["nothing_new"] is False
    # while the streak persists the line stays loud - it is not diffed away
    out = beat_digest.digest(st, sm)
    assert "hard stops: flow x223 at watch" in out["lines"]
    # cleared streaks go quiet again
    out = beat_digest.digest(st, seams())
    assert out["lines"] == ["NOTHING NEW"]


def test_a_missing_hard_stops_seam_is_quiet(tmp_path):
    """A seams bundle without hard_stops (the old shape) gathers an empty
    source, not an unknown one."""
    st = settings(tmp_path)
    beat_digest.digest(st, seams())
    out = beat_digest.digest(st, seams())
    assert out["lines"] == ["NOTHING NEW"] and "hardstops" not in out["unknown"]


# --- the doctor source: the pulse's debounced findings, diffed like the rest --


def test_a_new_doctor_finding_prints_then_stays_quiet(tmp_path):
    """Digest_Doctor_Source: a fixture stall appears in the next digest, and
    a known-constant row does not - the baseline diff is the debounce."""
    st = settings(tmp_path)
    beat_digest.digest(st, seams())                  # quiet baseline
    findings = [
        "stall: dispatch: queue step skipped 3 passes in a row "
        "(another tick is running) - dispatch starved",
        "stall: verify: request r7 open 42 min - past its 20 min TTL, "
        "the lane never reached it",
        "level flow hard-stopped twice at step watch",
    ]
    sm = seams(doctor_findings=lambda: findings)
    out = beat_digest.digest(st, sm)
    for f in findings:
        assert f"doctor: {f}" in out["lines"]
    assert out["nothing_new"] is False
    # while the findings persist they do not re-print - constant rows stay out
    out = beat_digest.digest(st, sm)
    assert out["lines"] == ["NOTHING NEW"]
    # a finding going away says so once, then the section is quiet again
    sm.doctor_findings = lambda: findings[:1]
    out = beat_digest.digest(st, sm)
    assert f"doctor: {findings[1]} cleared" in out["lines"]
    assert f"doctor: {findings[2]} cleared" in out["lines"]
    assert f"doctor: {findings[0]} cleared" not in out["lines"]
    out = beat_digest.digest(st, sm)
    assert out["lines"] == ["NOTHING NEW"]


def test_a_doctor_finding_marks_peek_changed_without_consuming(tmp_path):
    st = settings(tmp_path)
    beat_digest.digest(st, seams())                  # baseline
    before = (Path(st.state_dir) / "beat-digest.json").read_bytes()
    sm = seams(doctor_findings=lambda: ["stall: inbox: 2 queue trigger(s) "
                                      "unclaimed past 30 min - intake starved"])
    out = beat_digest.peek(st, sm)
    assert out["changed"] is True
    assert out["sources"]["doctor"][0].startswith("doctor: stall: inbox:")
    assert (Path(st.state_dir) / "beat-digest.json").read_bytes() == before


def test_a_missing_doctor_findings_seam_is_quiet(tmp_path):
    """A seams bundle without doctor_findings (the old shape) gathers an empty
    source, not an unknown one."""
    st = settings(tmp_path)
    beat_digest.digest(st, seams())
    out = beat_digest.digest(st, seams())
    assert out["lines"] == ["NOTHING NEW"] and "doctor" not in out["unknown"]


def test_a_failed_doctor_source_is_unknown_and_keeps_its_baseline(tmp_path):
    st = settings(tmp_path)
    good = seams(doctor_findings=lambda: ["stall: worktrees: climbing "
                                        "1 -> 4 -> 9 over 3 passes - cleanup starved"])
    beat_digest.digest(st, good)                     # baseline holds the row
    broken = seams(doctor_findings=lambda: (_ for _ in ())
                   .throw(RuntimeError("state dir gone")))
    out = beat_digest.digest(st, broken)
    assert out["unknown"] == ["doctor"]
    assert out["sources"]["doctor"][0].startswith("doctor: unknown (RuntimeError")
    # the failure never reset the stored set: the same finding is not "new" again
    assert beat_digest.digest(st, good)["lines"] == ["NOTHING NEW"]


def test_the_default_seam_reads_the_pulse_findings_file(tmp_path):
    """The real seam consumes pulse-doctor-findings.json - what the pulse's
    detached doctor worker last wrote - and never re-runs doctor.checks."""
    st = settings(tmp_path)
    Path(st.state_dir).mkdir(parents=True)
    rows = ["stall: queue-push: Repo has 2 unpushed status commit(s), "
            "oldest 31 min - over 3 flow passes"]
    (Path(st.state_dir) / "pulse-doctor-findings.json").write_text(
        json.dumps({"at": "2026-11-20T12:00:00", "epoch": 1.0,
                    "findings": rows}), encoding="utf-8")
    sm = beat_digest.default_seams(st)
    assert sm.doctor_findings() == rows
    # no findings file: the honest empty answer, not a doctor run
    (Path(st.state_dir) / "pulse-doctor-findings.json").unlink()
    assert sm.doctor_findings() == []


def test_ls_remote_that_fails_once_is_retried_and_succeeds(tmp_path, monkeypatch):
    """A flaky `pushes: unknown (git ls-remote exited 128 ...)`: the same call
    worked seconds later, so one retry (after a pause) absorbs it."""
    attempts, pauses = {}, []
    def git(repo, *a):
        n = Path(repo).name
        attempts[n] = attempts.get(n, 0) + 1
        if n == "B" and attempts[n] == 1:
            return 128, ""
        return 0, "c" * 40 + "\trefs/heads/main"
    st, sm, _ = _net_seams(tmp_path, monkeypatch, git=git)
    monkeypatch.setattr(beat_pool, "_sleep", pauses.append)
    got = sm.heads()
    assert got["B"] == {"main": "c" * 40}
    assert attempts == {"A": 1, "B": 2, "C": 1}
    assert pauses == [beat_pool.RETRY_PAUSE_S]


def test_ls_remote_failing_twice_still_raises(tmp_path, monkeypatch):
    attempts = []
    def git(repo, *a):
        attempts.append(Path(repo).name)
        return 128, ""
    st, sm, _ = _net_seams(tmp_path, monkeypatch, names=("B",), git=git)
    with pytest.raises(RuntimeError, match="git ls-remote exited 128 for B"):
        sm.heads()
    assert attempts == ["B", "B"]


def test_gh_pr_list_that_fails_once_is_retried_and_succeeds(tmp_path, monkeypatch):
    attempts = {}
    def prs(seams, slug):
        attempts[slug] = attempts.get(slug, 0) + 1
        if slug == "acct/A" and attempts[slug] == 1:
            return None
        return [{"number": 1}]
    st, sm, _ = _net_seams(tmp_path, monkeypatch, names=("A", "B"), list_prs=prs)
    assert sm.prs() == {"A": [{"number": 1}], "B": [{"number": 1}]}
    assert attempts == {"acct/A": 2, "acct/B": 1}


def test_gh_pr_list_failing_twice_still_raises(tmp_path, monkeypatch):
    attempts = []
    def prs(seams, slug):
        attempts.append(slug)
        return None
    st, sm, _ = _net_seams(tmp_path, monkeypatch, names=("A",), list_prs=prs)
    with pytest.raises(RuntimeError, match="gh pr list failed for acct/A"):
        sm.prs()
    assert attempts == ["acct/A", "acct/A"]


def test_no_retry_when_its_pause_would_overrun_the_net_budget(tmp_path,
                                                              monkeypatch):
    """The retry lives inside the net budget (and so inside beat_budget's
    per_source_s): when the pause would end past the deadline the first
    failure is raised as before - no pause, no second spawn."""
    attempts, pauses = [], []
    def git(repo, *a):
        attempts.append(Path(repo).name)
        return 128, ""
    st, sm, _ = _net_seams(tmp_path, monkeypatch, names=("B",), git=git,
                           budget_s=beat_pool.RETRY_PAUSE_S / 2)
    monkeypatch.setattr(beat_pool, "_sleep", pauses.append)
    with pytest.raises(RuntimeError, match="git ls-remote exited 128 for B"):
        sm.heads()
    assert attempts == ["B"] and pauses == []


def test_a_dash_leading_repo_name_reaches_git_as_an_absolute_path(
        tmp_path, monkeypatch):
    """`sample_project` failed every beat: even with a RELATIVE
    workspace, the path handed to git/gh must be absolute so a leading dash can
    never be read as an option."""
    seen, slugged = [], []
    def git(repo, *a):
        seen.append(str(repo))
        return 0, "d" * 40 + "\trefs/heads/main"
    st, sm, _ = _net_seams(
        tmp_path, monkeypatch, names=("-Dash_Repo",), git=git,
        slug=lambda path: slugged.append(str(path)) or "acct/-Dash_Repo")
    monkeypatch.chdir(tmp_path)
    st.workspace = Path("ws")                     # relative, as a CLI user may pass
    assert sm.heads() == {"-Dash_Repo": {"main": "d" * 40}}
    assert seen and slugged
    for path in seen + slugged:
        assert Path(path).is_absolute() and not path.startswith("-")
