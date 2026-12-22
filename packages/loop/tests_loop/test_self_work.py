"""self_work: the harness-wide self-work ratio (work-prioritization spec §6).

local_picture sums this install's own costs.jsonl over [harness].self_work_window_days,
classifying each record's directive by its `Policy` queue-block row (non-null ==
machine-authored); harness_picture adds every fresh peer's published self_work block;
current() is the spend.current()-idiom cache the admission hold reads.
"""

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import self_work

NOW = datetime(2026, 9, 28, 12, 0)

DIRECTIVE = """# {file}

<!-- queue:start -->
## Queue

| Field | Value |
|---|---|
| Status | Review |
| Assigned to | devin-tower |
{extra}<!-- queue:end -->
"""


def _directive(workspace: Path, repo: str, file: str, policy: str | None = None) -> Path:
    path = workspace / repo / "docs" / "directives" / file
    path.parent.mkdir(parents=True, exist_ok=True)
    extra = f"| Policy | {policy} |\n" if policy else ""
    path.write_text(DIRECTIVE.format(file=file, extra=extra), encoding="utf-8")
    return path


def _settings(tmp_path, **kw):
    base = dict(workspace=tmp_path / "ws", state_dir=tmp_path / "state",
                log_dir=tmp_path / "logs", harness={}, collective={})
    base.update(kw)
    return SimpleNamespace(**base)


def _write_costs(log_dir: Path, records: list[dict]) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "costs.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def _rec(repo, file, minutes, ended=None, **kw):
    rec = {"repo": repo, "file": file, "wall_minutes": minutes,
           "ended": (ended or NOW).isoformat(), "outcome": "review"}
    rec.update(kw)
    return rec


# --- Picture.share -------------------------------------------------------------


def test_share_is_none_on_no_data():
    """"No data" reads as "allow" - the fail-open convention every admission probe takes."""
    assert self_work.Picture(0.0, 0.0).share is None
    assert self_work.Picture(20.0, 100.0).share == 0.2


# --- local_picture --------------------------------------------------------------


def test_local_picture_on_an_empty_ledger(tmp_path):
    p = self_work.local_picture(_settings(tmp_path), NOW)
    assert p == self_work.Picture(0.0, 0.0) and p.share is None


def test_local_picture_counts_policy_rows_as_self_work(tmp_path):
    s = _settings(tmp_path)
    _directive(s.workspace, "AgentFlow", "Self_Directive.md", policy="backlog")
    _directive(s.workspace, "AgentFlow", "Human_Directive.md")          # no Policy row
    _write_costs(s.log_dir, [
        _rec("AgentFlow", "Self_Directive.md", 30),
        _rec("AgentFlow", "Human_Directive.md", 70),
    ])
    p = self_work.local_picture(s, NOW)
    assert p == self_work.Picture(30.0, 100.0) and p.share == 0.3


def test_a_directive_without_a_queue_block_is_not_self_work(tmp_path):
    s = _settings(tmp_path)
    path = s.workspace / "AgentFlow" / "docs" / "directives" / "Plain.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# Plain\n", encoding="utf-8")
    _write_costs(s.log_dir, [_rec("AgentFlow", "Plain.md", 40)])
    assert self_work.local_picture(s, NOW) == self_work.Picture(0.0, 40.0)


def test_an_unreadable_directive_counts_toward_total_but_not_self(tmp_path):
    """The safe direction to fail in: under-counting self-work, never over."""
    s = _settings(tmp_path)                        # no directive file is ever written
    _write_costs(s.log_dir, [_rec("AgentFlow", "Gone.md", 50)])
    assert self_work.local_picture(s, NOW) == self_work.Picture(0.0, 50.0)


def test_records_outside_the_window_are_ignored(tmp_path):
    s = _settings(tmp_path)
    _directive(s.workspace, "AgentFlow", "Self_Directive.md", policy="propel")
    _write_costs(s.log_dir, [
        _rec("AgentFlow", "Self_Directive.md", 30),
        _rec("AgentFlow", "Self_Directive.md", 999,
             ended=NOW - timedelta(days=8)),                    # outside the 7d default
    ])
    assert self_work.local_picture(s, NOW) == self_work.Picture(30.0, 30.0)


def test_the_window_comes_from_harness_config(tmp_path):
    s = _settings(tmp_path, harness={"self_work_window_days": 2})
    _write_costs(s.log_dir, [
        _rec("AgentFlow", "Any.md", 10, ended=NOW - timedelta(days=1)),
        _rec("AgentFlow", "Any.md", 90, ended=NOW - timedelta(days=3)),
    ])
    assert self_work.local_picture(s, NOW) == self_work.Picture(0.0, 10.0)


def test_records_with_no_timestamp_or_minutes_are_skipped(tmp_path):
    s = _settings(tmp_path)
    _write_costs(s.log_dir, [
        {"repo": "AgentFlow", "file": "A.md", "ended": "not-a-time", "wall_minutes": 10},
        {"repo": "AgentFlow", "file": "A.md", "ended": NOW.isoformat()},
        {"repo": "AgentFlow", "file": "A.md", "ended": NOW.isoformat(), "wall_minutes": 5},
    ])
    assert self_work.local_picture(s, NOW) == self_work.Picture(0.0, 5.0)


def test_a_record_with_no_repo_or_file_counts_only_toward_the_total(tmp_path):
    s = _settings(tmp_path)
    _write_costs(s.log_dir, [
        {"wall_minutes": 15, "ended": NOW.isoformat(), "outcome": "review"},
        _rec("AgentFlow", "Any.md", 5),
    ])
    assert self_work.local_picture(s, NOW) == self_work.Picture(0.0, 20.0)


# --- harness_picture: this install plus every fresh peer document ---------------


def _peer_entry(self_minutes, total_minutes, minutes_old=3):
    return {"install": "laptop-b", "error": "", "fetched_at": NOW.isoformat(),
            "doc": {"install": "laptop-b",
                    "updated_at": (NOW - timedelta(minutes=minutes_old)).isoformat(),
                    "self_work": {"self_minutes": self_minutes,
                                  "total_minutes": total_minutes}}}


def _local(tmp_path, self_minutes=20.0, total=100.0, **kw):
    """A settings with one self-work run of `self_minutes` and total `total`."""
    s = _settings(tmp_path, **kw)
    _directive(s.workspace, "AgentFlow", "Self_Directive.md", policy="backlog")
    _directive(s.workspace, "AgentFlow", "Human_Directive.md")
    _write_costs(s.log_dir, [
        _rec("AgentFlow", "Self_Directive.md", self_minutes),
        _rec("AgentFlow", "Human_Directive.md", total - self_minutes),
    ])
    return s


def test_harness_picture_sums_local_plus_fresh_peers(tmp_path):
    s = _local(tmp_path)                                          # 20/100 local
    seams = SimpleNamespace(peer_docs=lambda st, now: [_peer_entry(10.0, 50.0)])
    p = self_work.harness_picture(s, NOW, seams)
    assert p == self_work.Picture(30.0, 150.0) and p.share == 0.2


def test_a_stale_peer_document_never_contributes(tmp_path):
    s = _local(tmp_path)
    seams = SimpleNamespace(peer_docs=lambda st, now: [_peer_entry(10.0, 50.0, minutes_old=45)])
    assert self_work.harness_picture(s, NOW, seams) == self_work.Picture(20.0, 100.0)


def test_collective_stale_minutes_gates_peer_freshness(tmp_path):
    s = _local(tmp_path, collective={"stale_minutes": 1})
    seams = SimpleNamespace(peer_docs=lambda st, now: [_peer_entry(10.0, 50.0)])
    assert self_work.harness_picture(s, NOW, seams) == self_work.Picture(20.0, 100.0)


def test_a_peer_document_without_the_block_contributes_nothing(tmp_path):
    """A peer on older code publishes no self_work key - it is skipped, not zeroed."""
    s = _local(tmp_path)
    entry = {"install": "laptop-b",
             "doc": {"install": "laptop-b", "updated_at": NOW.isoformat()}}
    seams = SimpleNamespace(peer_docs=lambda st, now: [entry])
    assert self_work.harness_picture(s, NOW, seams) == self_work.Picture(20.0, 100.0)


def test_an_unreadable_peer_channel_contributes_nothing(tmp_path):
    s = _local(tmp_path)

    def boom(st, now):
        raise RuntimeError("peers.json corrupt")

    seams = SimpleNamespace(peer_docs=boom)
    assert self_work.harness_picture(s, NOW, seams) == self_work.Picture(20.0, 100.0)


def test_no_peers_configured_means_the_local_picture(tmp_path):
    s = _local(tmp_path)                             # collective={} -> no peers configured
    assert self_work.harness_picture(s, NOW) == self_work.Picture(20.0, 100.0)


# --- current()/refresh(): the spend.current() tick-scoped cache ------------------


def test_current_serves_the_cache_inside_the_staleness_window(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(self_work, "harness_picture",
                        lambda s, now, seams=None:
                        calls.append(now) or self_work.Picture(1.0, 4.0))
    s = _settings(tmp_path)
    assert self_work.current(s, NOW) == self_work.Picture(1.0, 4.0)
    assert self_work.current(s, NOW + timedelta(minutes=2)) == self_work.Picture(1.0, 4.0)
    assert calls == [NOW]                             # the second read never re-scanned


def test_current_recomputes_when_the_cache_is_stale(tmp_path, monkeypatch):
    pictures = iter([self_work.Picture(1.0, 4.0), self_work.Picture(2.0, 8.0)])
    monkeypatch.setattr(self_work, "harness_picture",
                        lambda s, now, seams=None: next(pictures))
    s = _settings(tmp_path)
    assert self_work.current(s, NOW) == self_work.Picture(1.0, 4.0)
    assert self_work.current(s, NOW + timedelta(minutes=6)) == self_work.Picture(2.0, 8.0)


def test_a_corrupt_cache_file_recomputes(tmp_path, monkeypatch):
    s = _settings(tmp_path)
    s.state_dir.mkdir(parents=True)
    (s.state_dir / self_work.PICTURE_FILE).write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(self_work, "harness_picture",
                        lambda s, now, seams=None: self_work.Picture(1.0, 2.0))
    assert self_work.current(s, NOW) == self_work.Picture(1.0, 2.0)
