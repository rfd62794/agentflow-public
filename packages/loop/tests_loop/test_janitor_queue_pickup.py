"""The queue_pickup janitor kind and `agentflow queue-pickup`
(Queue_Pickup_Janitor_Directive WP2): every detector fires on its fixture row
and stays quiet on a healthy twin; the report is written atomically and the
kind is off by default."""

import json
import os
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import janitor, janitor_queue_pickup
from agentflow_loop import janitor_queue_pickup_facts as facts

NOW = datetime(2026, 12, 7, 12, 0)
OLD = "2026-11-20 10:00 · devin · "          # 17 days before NOW
NEW = "2026-12-07 11:00 · devin · "          # one hour before NOW


def row(name, status, *, log=(), block=True, assigned="devin", branch=None,
        base=None, repo="DemoRepo", policy=None):
    return SimpleNamespace(repo=repo, queue_name=name, path=Path(f"/ws/{repo}/{name}"),
                           explicit_status=status, has_queue_block=block,
                           queue_log=tuple(log), assigned_to=assigned, branch=branch,
                           base_branch=base, policy=policy, last_modified=0)


def seams(**over):
    base = {"explain": lambda r: [], "is_merged": lambda r: None,
            "own_dispatch_claim": lambda r: True, "run_alive": lambda r: True, "lint_ok": lambda r: True,
            "claude_runner": lambda a: True, "linked_worktree": lambda r: False,
            "row_text": lambda r: "", "last_refusal": lambda r: None}
    base.update(over)
    return SimpleNamespace(**base)


def run(rows, cfg=None, **over):
    return facts.detect(rows, NOW, cfg or facts.Config(), seams(**over))


def by(found, det):
    return [f for f in found if f.detector == det]


def test_d1_approved_held_lists_every_hold_and_skips_a_fresh_twin():
    holds = {"Held.md": [("depends_on", "held for unmet dependencies: A.md", "finish A"),
                         ("budget", "held for budget: week", "wait")]}
    old = row("Held.md", "Approved", log=[OLD + "Queued → Approved"])
    fresh = row("Fresh.md", "Approved", log=[NEW + "Queued → Approved"])
    found = by(run([old, fresh], explain=lambda r: holds.get(r.queue_name, [])),
               "approved_held")
    assert [f.file for f in found] == ["Held.md"]
    assert "depends_on" in found[0].reason and "budget" in found[0].reason
    assert [h["gate"] for h in found[0].data["holds"]] == ["depends_on", "budget"]


def test_d1_without_a_read_only_hold_quotes_the_log():
    old = row("Stuck.md", "Approved", log=[OLD + "Queued → Approved"])
    found = by(run([old], last_refusal=lambda r: "remote vote refused Stuck.md"),
               "approved_held")
    assert "from_log: remote vote refused" in found[0].reason


def test_d2_status_log_disagree():
    bad = row("Bad.md", "Approved", log=[NEW + "Queued → Approved", NEW + "Approved → Done — merged",
                                         NEW + "Priority → high"])
    good = row("Good.md", "Approved", log=[NEW + "Queued → Approved — ok"])
    found = by(run([bad, good]), "status_log_disagree")
    assert [f.file for f in found] == ["Bad.md"]
    assert "Done" in found[0].reason


def test_d3_merged_still_open_needs_an_existing_merged_branch():
    merged = row("M.md", "Approved", branch="feat/m", log=[NEW + "Queued → Approved"])
    nobranch = row("N.md", "Queued", log=[NEW + "Draft → Queued"])
    unmerged = row("U.md", "In progress", branch="feat/u", log=[NEW + "Approved → In progress"])
    answers = {"M.md": True, "U.md": False}
    found = by(run([merged, nobranch, unmerged],
                   is_merged=lambda r: answers.get(r.queue_name)), "merged_still_open")
    assert [f.file for f in found] == ["M.md"]


def test_d4_in_progress_orphan_only_judges_this_installs_own_claims():
    orphan = row("O.md", "In progress", log=[OLD + "Approved → In progress"])
    live = row("L.md", "In progress", log=[OLD + "Approved → In progress"])
    peer = row("P.md", "In progress", log=[OLD + "Approved → In progress"])
    alive = {"O.md": False, "L.md": True, "P.md": False}
    found = by(run([orphan, live, peer], run_alive=lambda r: alive[r.queue_name],
                   own_dispatch_claim=lambda r: r.queue_name != "P.md"),
               "in_progress_orphan")
    assert [f.file for f in found] == ["O.md"]


def test_own_dispatch_claim_reads_the_newest_in_progress_entry(monkeypatch):
    from directive_queue_mcp import config as qconfig
    from directive_queue_mcp import store
    monkeypatch.setattr(qconfig, "INSTALL_NAME", "tower-a")
    monkeypatch.setattr(store, "read_state", lambda p: SimpleNamespace(pipeline=None))
    own = row("A.md", "In progress", log=[
        OLD + "Approved → In progress — dispatched devin on tower-a in 3s"])
    peer = row("B.md", "In progress", log=[
        OLD + "Approved → In progress — dispatched devin on personal-laptop in 3s"])
    hand = row("C.md", "In progress", log=[
        OLD + "Approved → In progress — interactive claim: building it"])
    cloud = row("D.md", "In progress", assigned="claude-cloud", log=own.queue_log)
    claim = janitor_queue_pickup._own_dispatch_claim
    assert [claim(r) for r in (own, peer, hand, cloud)] == [True, False, False, False]
    monkeypatch.setattr(store, "read_state", lambda p: SimpleNamespace(pipeline="p"))
    assert claim(own) is False


def test_d5_queued_waiting_splits_lint_and_t3():
    rows = [row(n, "Queued", log=[OLD + "Draft → Queued"]) for n in ("A.md", "B.md", "T.md")]
    young = row("Y.md", "Queued", log=[NEW + "Draft → Queued"])
    found = by(run(rows + [young], lint_ok=lambda r: r.queue_name != "B.md",
                   row_text=lambda r: "Deploy to production" if r.queue_name == "T.md" else ""),
               "queued_waiting")
    reasons = {f.file: f.reason for f in found}
    assert set(reasons) == {"A.md", "B.md", "T.md"}
    assert "approvable" in reasons["A.md"]
    assert "lint fails" in reasons["B.md"]
    assert "report only" in reasons["T.md"]


def test_d6_no_runner_for_robert_and_runnerless_claude_but_not_judgment():
    rows = [row("R.md", "Queued", assigned="robert", log=[NEW]),
            row("C.md", "Approved", assigned="claude-laptop", log=[NEW]),
            row("J.md", "Queued", assigned="claude", policy="judgment", log=[NEW]),
            row("D.md", "Queued", assigned="devin", log=[NEW])]
    found = by(run(rows, claude_runner=lambda a: False), "no_runner")
    assert sorted(f.file for f in found) == ["C.md", "R.md"]
    assert not by(run(rows[1:2], claude_runner=lambda a: True), "no_runner")


def test_d7_unparseable_and_d8_not_ours():
    legacy = row("Old.md", "Complete", block=False)
    illegal = row("Ill.md", "Draft (Robert reviews)")
    doc = row("Doc.md", None, block=False)
    copy = row("Copy.md", "Approved", repo="DemoRepo-wt", log=[OLD + "Queued → Approved"])
    found = run([legacy, illegal, doc, copy],
                linked_worktree=lambda r: r.repo == "DemoRepo-wt",
                explain=lambda r: [("budget", "x", "y")])
    assert sorted(f.file for f in by(found, "unparseable")) == ["Ill.md", "Old.md"]
    assert [f.file for f in by(found, "not_ours")] == ["Copy.md"]
    assert not by(found, "approved_held")         # the copy is not double-counted


def test_never_list_and_seam_errors_fail_closed():
    old = row("Skip.md", "Approved", log=[OLD + "Queued → Approved"])
    assert run([old], cfg=facts.Config(never=("Skip.md",))) == []

    def boom(r):
        raise RuntimeError("git gone")
    orphan = row("O.md", "In progress", log=[OLD + "Approved → In progress"])
    assert by(run([orphan], run_alive=boom), "in_progress_orphan") == []   # unknown: not flagged


def test_config_defaults_off_and_bad_values_keep_defaults():
    cfg = facts.Config.from_settings(SimpleNamespace(janitor={}))
    assert cfg.enabled is False and cfg.apply is False and cfg.approved_days == 3.0
    cfg = facts.Config.from_settings(SimpleNamespace(janitor={"queue_pickup": {
        "enabled": True, "approved_days": "x", "queued_days": -1, "never": ["A.md"]}}))
    assert cfg.enabled and cfg.approved_days == 3.0 and cfg.queued_days == 3.0
    assert cfg.never == ("A.md",)


def test_build_writes_the_report_atomically(tmp_path):
    settings = SimpleNamespace(state_dir=str(tmp_path), janitor={})
    rows = [row("R.md", "Queued", assigned="robert", log=[NEW])]
    sm = seams(scan=lambda: rows)
    report = janitor_queue_pickup.build(settings, NOW, sm)
    root = tmp_path / "janitor" / "queue_pickup"
    data = json.loads((root / "report.json").read_text(encoding="utf-8"))
    assert data["counts"]["no_runner"] == 1 and data["rows_scanned"] == 1
    md = (root / "report.md").read_text(encoding="utf-8")
    assert "## no_runner (1)" in md and "DemoRepo:R.md" in md
    assert report["path"].endswith("report.md")
    assert not [p for p in root.iterdir() if p.suffix == ".tmp"]


def test_kind_is_off_by_default_and_registered(tmp_path):
    assert "queue_pickup" in janitor.KINDS
    assert janitor._cfg(SimpleNamespace(janitor={}))["kinds"]["queue_pickup"] is False
    out = {"skipped": [], "reported": []}
    settings = SimpleNamespace(state_dir=str(tmp_path), janitor={})
    janitor_queue_pickup.queue_pickup_kind(settings, NOW, None, out, {"log": True})
    assert out == {"skipped": [], "reported": []} and not (tmp_path / "janitor").exists()
    settings.janitor = {"queue_pickup": {"enabled": True}}
    sm = SimpleNamespace(queue_pickup=seams(scan=list))
    janitor_queue_pickup.queue_pickup_kind(settings, NOW, sm, out, {"log": True})
    assert out["reported"][0].startswith("queue-pickup: 0 approved_held")
    assert (tmp_path / "janitor" / "queue_pickup" / "report.json").exists()


def test_last_transition_target_parses_both_arrow_forms():
    assert facts.last_transition_target(["2026 · a · Queued → Approved — x"]) == "Approved"
    assert facts.last_transition_target(["a · Approved -> In progress; under y"]) == "In progress"
    assert facts.last_transition_target(["worktree note, no arrow"]) is None
    assert facts.last_transition_target(["a · Queued → Approved", "b · Parent → X.md"]) \
        == "Approved"
    # A note that quotes another transition never beats the line's own.
    assert facts.last_transition_target(
        ["a · Review → Approved — was Review → Done by mistake"]) == "Approved"


def test_build_survives_a_report_held_open(tmp_path, monkeypatch):
    settings = SimpleNamespace(state_dir=str(tmp_path), janitor={})

    def locked(path, text):
        raise PermissionError("report.md is open in another process")
    monkeypatch.setattr(janitor_queue_pickup, "_atomic_write", locked)
    report = janitor_queue_pickup.build(settings, NOW, seams(scan=list))
    assert "open in another process" in report["write_error"] and "path" not in report


def test_lint_ok_fails_closed_when_the_linter_breaks(monkeypatch):
    from agentflow_loop import directive_lint

    def boom(*a, **k):
        raise RuntimeError("linter gone")
    monkeypatch.setattr(directive_lint, "lint", boom)
    assert janitor_queue_pickup._lint_ok(row("A.md", "Queued")) is None


def test_claude_runner_follows_the_runner(monkeypatch):
    from directive_queue_mcp import runner

    def missing(agent):
        raise runner.RunnerError("claude CLI not found on PATH")
    monkeypatch.setattr(runner, "resolve_cli", missing)
    assert janitor_queue_pickup._claude_runner("claude-laptop") is False
    assert janitor_queue_pickup._claude_runner("claude-cloud") is True     # self-claiming
    assert janitor_queue_pickup._claude_runner("claude-nobody") is None
    monkeypatch.setattr(runner, "resolve_cli", lambda agent: "/bin/claude")
    assert janitor_queue_pickup._claude_runner("claude") is True


def _git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True,
                   text=True, env={**os.environ, "GIT_AUTHOR_NAME": "t",
                                   "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                                   "GIT_COMMITTER_EMAIL": "t@t"})


def _commit(repo, name):
    (repo / name).write_text(name, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", name)


def test_is_merged_against_a_real_repo(tmp_path):
    """Merged work is flagged; a fresh branch, an unmerged branch, a branch cut
    from a merged tip and a missing branch are not."""
    repo = tmp_path / "DemoRepo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _commit(repo, "base.txt")
    _git(repo, "branch", "fresh")
    _git(repo, "checkout", "-q", "-b", "feat")
    _commit(repo, "feat.txt")
    _git(repo, "checkout", "-q", "-b", "stacked")          # cut from feat's tip, no work
    _git(repo, "checkout", "-q", "-b", "open", "main")
    _commit(repo, "open.txt")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "main2.txt")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge feat", "feat")
    merged = janitor_queue_pickup._is_merged

    def r(branch):
        return row("X.md", "Approved", branch=branch, base="main")
    assert merged(tmp_path, r("feat")) is True
    assert merged(tmp_path, r("open")) is False
    assert merged(tmp_path, r("fresh")) is False
    assert merged(tmp_path, r("gone")) is None
    stacked = row("S.md", "Approved", branch="stacked", base="main")
    stacked.base_commit = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "stacked"], capture_output=True,
        text=True, check=True).stdout.strip()
    assert merged(tmp_path, stacked) is False


# --- WP5 next_approval ---------------------------------------------------------------


def _q(name, repo="Ext", log=None, **kw):
    return row(name, "Queued", repo=repo, log=log or [OLD + "Draft → Queued"], **kw)


def test_next_approval_picks_the_oldest_eligible_external_row():
    older = _q("Older.md", log=["2026-11-01 10:00 · d · Draft → Queued"])
    newer = _q("Newer.md")
    home = _q("Home.md", repo="AgentFlow", log=["2026-10-01 10:00 · d · Draft → Queued"])
    na = facts.next_approval([newer, older, home], NOW, facts.Config(), seams())
    assert (na["repo"], na["file"]) == ("Ext", "Older.md")


def test_next_approval_skips_held_lint_t3_and_robert_rows():
    rows = [_q("Held.md", log=["2026-11-01 10:00 · d · Draft → Queued"]),
            _q("Lint.md", log=["2026-11-02 10:00 · d · Draft → Queued"]),
            _q("T3.md", log=["2026-11-03 10:00 · d · Draft → Queued"]),
            _q("Rob.md", assigned="robert", log=["2026-11-04 10:00 · d · Draft → Queued"]),
            _q("Ok.md")]
    sm = seams(explain=lambda r: [("depends_on", "x", "y")] if r.queue_name == "Held.md" else [],
               lint_ok=lambda r: r.queue_name != "Lint.md",
               row_text=lambda r: "rotate the IAM role" if r.queue_name == "T3.md" else "")
    assert facts.next_approval(rows, NOW, facts.Config(), sm)["file"] == "Ok.md"
    none = facts.next_approval(rows[:4], NOW, facts.Config(), sm)
    assert "none eligible" in none["none"] and "1 held" in none["none"] \
        and "1 lint" in none["none"] and "1 T3" in none["none"]


def test_next_approval_unknown_lint_or_gates_is_not_eligible():
    row_ = _q("A.md")
    assert "none" in facts.next_approval([row_], NOW, facts.Config(),
                                         seams(lint_ok=lambda r: None))
    assert "none" in facts.next_approval([row_], NOW, facts.Config(),
                                         seams(explain=lambda r: None))
    assert facts.next_approval([], NOW, facts.Config(), seams()) == {
        "none": "no external Queued rows"}


def test_next_approval_checks_at_most_ten_rows_and_says_so():
    rows = [_q(f"R{i:02d}.md") for i in range(25)]
    seen = []
    sm = seams(explain=lambda r: seen.append(r.queue_name) or [("budget", "x", "y")])
    na = facts.next_approval(rows, NOW, facts.Config(), sm)
    assert len(seen) == facts.NEXT_APPROVAL_MAX_CHECKED
    assert "15 unchecked (cap)" in na["none"]


def test_next_approval_ignores_dispatch_only_holds_and_flagged_rows():
    cloud = _q("Cloud.md", assigned="claude-cloud")
    sm = seams(explain=lambda r: [("self_claiming", "x", "y"), ("host_scope", "x", "y")])
    assert facts.next_approval([cloud], NOW, facts.Config(), sm)["file"] == "Cloud.md"
    assert "none" in facts.next_approval([cloud], NOW, facts.Config(), sm,
                                         exclude={("Ext", "Cloud.md")})


def test_build_never_suggests_a_merged_row_and_lints_once(tmp_path):
    settings = SimpleNamespace(state_dir=str(tmp_path), janitor={})
    merged = _q("Merged.md", branch="feat/m")
    linted = []
    sm = seams(scan=lambda: [merged], is_merged=lambda r: True,
               lint_ok=lambda r: linted.append(r.queue_name) or True)
    report = janitor_queue_pickup.build(settings, NOW, sm)
    assert report["counts"]["merged_still_open"] == 1
    assert "none" in report["next_approval"]
    assert linted == ["Merged.md"]


def test_report_carries_next_approval(tmp_path):
    settings = SimpleNamespace(state_dir=str(tmp_path), janitor={})
    report = janitor_queue_pickup.build(settings, NOW, seams(scan=lambda: [_q("A.md")]))
    assert report["next_approval"]["file"] == "A.md"
    md = (tmp_path / "janitor" / "queue_pickup" / "report.md").read_text(encoding="utf-8")
    assert md.rstrip().endswith("next_approval: Ext:A.md (Queued 17d)")


# --- WP6 beat and doctor surfaces ----------------------------------------------------


def _saved(tmp_path, generated_at, held=1):
    settings = SimpleNamespace(state_dir=str(tmp_path), janitor={})
    root = tmp_path / "janitor" / "queue_pickup"
    root.mkdir(parents=True, exist_ok=True)
    findings = [{"detector": "approved_held", "repo": "Ext", "file": "H.md",
                 "reason": "x", "data": {"age_days": 30.2}}] * held
    counts = dict.fromkeys(facts.DETECTORS, 0)
    counts["approved_held"] = held
    counts["queued_waiting"] = 5
    (root / "report.json").write_text(json.dumps({
        "generated_at": generated_at, "counts": counts, "findings": findings,
        "next_approval": {"repo": "Ext", "file": "Next.md", "age_days": 4}}),
        encoding="utf-8")
    return settings


def test_pickup_line_reads_the_saved_report(tmp_path):
    settings = _saved(tmp_path, "2026-12-07T10:00:00")
    line = janitor_queue_pickup.pickup_line(janitor_queue_pickup.load_report(settings), NOW)
    assert line == ("pickup: 1 approved held (oldest 30d), 5 queued waiting, "
                    "0 merged-still-open, 0 orphan in-progress; next: Ext:Next.md "
                    "(report 2h old)")
    assert janitor_queue_pickup.pickup_line(None, NOW) is None


def test_doctor_line_ok_stale_and_held(tmp_path):
    empty = SimpleNamespace(state_dir=str(tmp_path / "none"), janitor={})
    assert janitor_queue_pickup.doctor_line(empty, NOW)[0] is True
    fresh_clean = _saved(tmp_path / "a", "2026-12-07T11:30:00", held=0)
    assert janitor_queue_pickup.doctor_line(fresh_clean, NOW)[0] is True
    fresh_held = _saved(tmp_path / "b", "2026-12-07T11:30:00", held=1)
    assert janitor_queue_pickup.doctor_line(fresh_held, NOW)[0] is False
    stale = _saved(tmp_path / "c", "2026-12-07T05:00:00", held=0)
    assert janitor_queue_pickup.doctor_line(stale, NOW)[0] is True   # kind off: manual run
    stale.janitor = {"queue_pickup": {"enabled": True}}
    ok, msg = janitor_queue_pickup.doctor_line(stale, NOW)
    assert ok is False and "stale" in msg


def test_beat_report_prints_the_pickup_line_and_survives_a_failure():
    from agentflow_loop import beat_report
    base = {"swarm": dict, "mail_new": list, "dead": list,
            "decisions": list, "git": lambda *a, **k: None, "held": list}
    settings = SimpleNamespace(state_dir="/nonexistent", workspace="/nonexistent")
    out = beat_report.render(settings, SimpleNamespace(
        **base, pickup=lambda: "pickup: 0 approved held; next: none (report 1m old)"))
    assert out.splitlines()[-1].startswith("pickup: 0 approved held")

    def boom():
        raise RuntimeError("bad report")
    out = beat_report.render(settings, SimpleNamespace(**base, pickup=boom))
    assert "pickup" not in out
def test_build_accepts_the_janitors_aware_utc_clock(tmp_path):
    from datetime import UTC
    settings = SimpleNamespace(state_dir=str(tmp_path), janitor={})
    rows = [row("A.md", "Queued", log=[OLD + "Draft → Queued"])]
    report = janitor_queue_pickup.build(settings, datetime.now(UTC), seams(scan=lambda: rows))
    assert report["counts"]["queued_waiting"] == 1
