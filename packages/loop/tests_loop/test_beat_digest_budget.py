"""The digest under its time budget (Beat_Digest_Time_Budget): a source that
never answers is `unknown` AND `timed_out`, keeps its stored baseline, and
counts as changed - while every other source still prints its lines.

Fake seams as in test_beat_digest.py: no gh, no git, no mailbox, no real
clock; the hang is a `threading.Event` that is never set.
"""

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import beat_budget, beat_digest


def settings(tmp_path, **kw):
    base = dict(name="cleanroom", workspace=tmp_path / "ws",
                state_dir=tmp_path / "state", protected=frozenset())
    base.update(kw)
    return SimpleNamespace(**base)


def seams(**kw):
    base = dict(
        mail_new=lambda: [{"id": 3, "from": "peer",
                           "at": "2026-10-04T11:00:00", "text": "hello"}],
        prs=lambda: {},
        heads=lambda: {"AgentFlow": {"main": "a" * 40}},
        queue_rows=lambda: {"review": set(), "blocked": set(), "held": set()},
        runs=lambda: {"dead": [], "stalled": [], "live": []},
        evidence=lambda repo, head: None,
        clock=lambda: datetime(2026, 10, 4, 12, 0, tzinfo=timezone.utc),
    )
    base.update(kw)
    return SimpleNamespace(**base)


def read_state(st):
    return json.loads((Path(st.state_dir) / "beat-digest.json").read_text())


def test_a_source_that_never_answers_is_unknown_and_timed_out(tmp_path):
    st = settings(tmp_path)
    never = threading.Event()
    sm = seams(prs=lambda: never.wait())
    t0 = time.monotonic()
    out = beat_digest.digest(
        st, sm, budget=beat_budget.Budget(total_s=1, per_source_s=1))
    assert time.monotonic() - t0 < 10            # abandoned, not stuck on it
    assert out["sources"]["prs"] == ["prs: unknown (timed out after 1s)"]
    assert "prs" in out["unknown"] and out["timed_out"] == ["prs"]
    assert out["nothing_new"] is False
    text = "\n".join(out["lines"])
    assert "prs: unknown (timed out after 1s)" in text
    assert "mail #3" in text                     # the other sources still printed
    assert "pushes: AgentFlow main new" in text


def test_a_timed_out_source_keeps_its_baseline(tmp_path):
    st = settings(tmp_path)
    good = seams(prs=lambda: {"AgentFlow": [{"number": 5,
                                           "headRefOid": "abc1234"}]})
    beat_digest.digest(st, good)                 # baseline: pr_heads {A#5}
    base = read_state(st)["pr_heads"]
    never = threading.Event()
    out = beat_digest.digest(
        st, seams(prs=lambda: never.wait()),
        budget=beat_budget.Budget(total_s=1, per_source_s=1))
    assert out["timed_out"] == ["prs"]
    assert read_state(st)["pr_heads"] == base    # baseline carried forward
    # ...so the next good read diffs against it, not an empty map
    assert beat_digest.digest(st, good)["lines"] == ["NOTHING NEW"]


def test_fast_seams_keep_the_output_unchanged(tmp_path):
    st = settings(tmp_path)
    sm = seams()
    beat_digest.digest(st, sm)                   # baseline
    out = beat_digest.digest(
        st, sm, budget=beat_budget.Budget(total_s=5, per_source_s=5))
    assert out["lines"] == ["NOTHING NEW"]
    assert out["timed_out"] == [] and out["unknown"] == []


def test_main_json_output_carries_timed_out(tmp_path, capsys):
    st = settings(tmp_path)
    beat_digest.digest(st, seams())              # baseline
    never = threading.Event()
    code = beat_digest.main(
        st, json_output=True, seams=seams(prs=lambda: never.wait()),
        budget=beat_budget.Budget(total_s=1, per_source_s=1))
    blob = json.loads(capsys.readouterr().out)
    assert code == 0
    assert blob["timed_out"] == ["prs"] and "prs" in blob["unknown"]
    assert blob["nothing_new"] is False


def test_help_states_the_actual_budget_defaults():
    # --help must state the defaults dispatch really falls back to (the
    # directive requires it), and it once drifted (said 90/60 after the
    # defaults moved) - so read them off Budget rather than hard-coding.
    import argparse
    import re

    from agentflow_loop.cli_commands import beat_digest as cmd
    parser = argparse.ArgumentParser(prog="agentflow")
    cmd.add_parser(parser.add_subparsers(dest="cmd"))
    sub = parser._subparsers._group_actions[0].choices["beat-digest"]
    text = " ".join(sub.format_help().split())   # undo argparse wrapping
    default = beat_budget.Budget()
    total = re.search(r"--budget SECONDS total digest time budget "
                      r"\(default ([\d.]+);", text)
    per = re.search(r"--source-timeout SECONDS per-source timeout "
                    r"\(default ([\d.]+);", text)
    assert total and float(total.group(1)) == default.total_s
    assert per and float(per.group(1)) == default.per_source_s
    assert beat_budget.ENV_TOTAL_S in text and beat_budget.ENV_SOURCE_S in text
