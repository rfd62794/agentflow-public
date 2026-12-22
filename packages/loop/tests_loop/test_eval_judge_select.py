"""Calibration item selection: `--limit N` takes N SCOREABLE items (a readable
local run log and directive), balanced across accept/sendback, and says why
the rest were skipped. Fake workspace, no model."""

import json
from types import SimpleNamespace

from agentflow_loop import eval_judge as ej
from agentflow_loop import eval_judge_select as sel
from agentflow_loop import scorecard


def _attempt(directive, accepted, started, repo="AgentFlow"):
    return scorecard.Attempt(repo=repo, directive=directive, agent="devin",
                             install="personal-laptop", model="m",
                             agent_type="-", started=started,
                             outcome="review", accepted=accepted)


def _world(tmp_path, specs):
    """specs: (name, accepted, minute, has_log, has_directive)."""
    logs, ws = tmp_path / "logs", tmp_path / "ws"
    (ws / "AgentFlow" / "docs" / "directives").mkdir(parents=True)
    logs.mkdir()
    runs, attempts = [], []
    for name, accepted, minute, has_log, has_dir in specs:
        started = f"2026-10-01 10:{minute:02d}"
        attempts.append(_attempt(name, accepted, started))
        if has_log:
            log = logs / f"{name}.log"
            log.write_text("transcript " + name, encoding="utf-8")
            runs.append({"repo": "AgentFlow", "file": name,
                         "started": started.replace(" ", "T") + ":00",
                         "log": str(log)})
        if has_dir:
            (ws / "AgentFlow" / "docs" / "directives" / name).write_text(
                "# " + name, encoding="utf-8")
    (logs / "runs.jsonl").write_text(
        "\n".join(json.dumps(r) for r in runs) + "\n", encoding="utf-8")
    items = ej.labelled_items(attempts)
    return ej.attach_logs(items, logs, ws)


def test_items_without_logs_do_not_count_toward_the_limit(tmp_path):
    # the 3 newest have no log; limit 2 must still return 2 scoreable ones
    specs = [(f"N{i}.md", True, 50 - i, False, True) for i in range(3)]
    specs += [(f"L{i}.md", True, 20 - i, True, True) for i in range(4)]
    chosen, hist = sel.select_scoreable(_world(tmp_path, specs), 2)
    assert [i["directive"] for i in chosen] == ["L0.md", "L1.md"]
    assert hist == {"no-run-record": 3}


def test_missing_directive_is_a_skip_reason(tmp_path):
    specs = [("A.md", True, 5, True, False), ("B.md", True, 4, True, True)]
    chosen, hist = sel.select_scoreable(_world(tmp_path, specs), 5)
    assert [i["directive"] for i in chosen] == ["B.md"]
    assert hist == {"no-directive": 1}


def test_selection_is_balanced_between_accept_and_sendback(tmp_path):
    specs = [(f"A{i}.md", True, 59 - i, True, True) for i in range(10)]
    specs += [(f"S{i}.md", False, 20 - i, True, True) for i in range(4)]
    chosen, _ = sel.select_scoreable(_world(tmp_path, specs), 6)
    labels = [i["label"] for i in chosen]
    assert labels.count("sendback") == 3 and labels.count("accept") == 3
    started = [i["started"] for i in chosen]
    assert started == sorted(started, reverse=True)


def test_balance_fills_from_the_other_label_when_one_runs_short(tmp_path):
    specs = [(f"A{i}.md", True, 59 - i, True, True) for i in range(10)]
    specs += [("S0.md", False, 1, True, True)]
    chosen, _ = sel.select_scoreable(_world(tmp_path, specs), 6)
    labels = [i["label"] for i in chosen]
    assert len(chosen) == 6 and labels.count("sendback") == 1


def test_histogram_text_names_each_reason_when_short():
    text = sel.shortfall_text({"no-run-record": 187, "unreadable": 19},
                              requested=30, selected=4)
    assert "4 of 30" in text
    assert "no-run-record: 187" in text and "unreadable: 19" in text
    assert sel.shortfall_text({"x": 1}, requested=30, selected=30) == ""


def test_too_few_scoreable_message_is_clear():
    msg = sel.too_few_message({"no-run-record": 9}, selected=3)
    assert "3 scoreable" in msg and f"{sel.MIN_SCOREABLE}" in msg
    assert "no-run-record: 9" in msg


def test_log_dir_prefers_the_install_settings(tmp_path):
    settings = SimpleNamespace(dispatch_logs=tmp_path / "state")
    assert sel.log_dir_for(settings, tmp_path / "queue-default") == tmp_path / "state"
    assert sel.log_dir_for(None, tmp_path / "q") == tmp_path / "q"


def test_main_calibrate_uses_settings_log_dir_and_exits_1_when_too_few(
        tmp_path, capsys, monkeypatch):
    from agentflow_loop import eval_run
    settings = SimpleNamespace(dispatch_logs=tmp_path / "empty",
                               state_dir=tmp_path, free={"providers": {}},
                               secrets_file=None)
    monkeypatch.setattr(eval_run, "_settings", lambda: settings)
    monkeypatch.setattr(scorecard, "collect",
                        lambda ws, prot: [_attempt("X.md", True, "2026-10-01 10:00")])
    args = SimpleNamespace(send_transcripts=True, workspace=str(tmp_path),
                           limit=30, out=str(tmp_path / "r.md"))
    assert ej.main_calibrate(args) == 1
    out = capsys.readouterr().out
    assert "0 scoreable" in out and "no-run-record: 1" in out
    assert not (tmp_path / "r.md").exists()
