"""`agentflow model-probe`: the fixed probe task, its probes.jsonl record and
the `models report` probes table. No test spawns a model - the launcher,
session lookup and clock are all seams."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agentflow_loop import model_probe, models

CATALOG = {"fetched_at": "2026-09-24T09:00:00+00:00", "families": [
    {"name": "SWE", "id": "swe", "aliases": [],
     "variants": [{"id": "swe-1.5", "label": "SWE-1.5"}]}]}
KEYS = {"ts", "slug", "success", "acu", "credits", "minutes", "session_id", "note"}


@pytest.fixture
def state(tmp_path):
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "models_catalog.json").write_text(json.dumps(CATALOG), encoding="utf-8")
    return tmp_path


class Proc:
    def __init__(self, exits_after_polls, code=0):
        self.polls, self.after, self.code, self.killed = 0, exits_after_polls, code, False

    def poll(self):
        self.polls += 1
        return self.code if self.polls > self.after else None

    def kill(self):
        self.killed = True


def seams(*, writes=True, proc=None, sessions=(), ticks=None, launch_error=None,
          nonce="abc123def456"):
    """A launcher that 'runs' the probe by writing the marker it was asked for."""
    clock = iter(ticks or [0.0, 30.0, 60.0, 90.0, 120.0, 150.0, 180.0, 600.0])
    seen = {}

    def launch(cli, slug, text, workdir, log_path):
        if launch_error:
            raise launch_error
        seen.update(cli=cli, slug=slug, text=text, workdir=workdir)
        if writes:
            (workdir / model_probe.MARKER).write_text(
                model_probe.expected_marker(nonce) + "\n", encoding="utf-8")
        return proc or Proc(1)

    s = model_probe.Seams(launch=launch, sessions=lambda wd: list(sessions),
                          clock=lambda: next(clock), sleep=lambda s: None,
                          now=lambda: datetime(2026, 9, 24, 10, 0, tzinfo=timezone.utc),
                          nonce=lambda: nonce)
    return s, seen


def _lines(state):
    return [json.loads(l) for l in (state / "models" / "probes.jsonl").read_text(
        encoding="utf-8").splitlines()]


def test_the_probe_prompt_is_the_committed_task_with_the_nonce():
    text = model_probe.prompt("n0nce")
    assert "probe-marker.txt" in text and "AGENTFLOW-PROBE-OK n0nce" in text
    assert "{nonce}" not in text


def test_a_successful_probe_appends_one_record_with_the_schema(state):
    session = SimpleNamespace(id="sess-1", last_activity=5, acu=0.4211, credits=1.25)
    s, seen = seams(sessions=[SimpleNamespace(id="old", last_activity=1, acu=9, credits=9), session])
    rec = model_probe.run(state, "devin.exe", "swe-1.5", seams=s)
    assert seen["slug"] == "swe-1.5" and seen["cli"] == "devin.exe"
    assert seen["workdir"].parent == state / "models" / "probes"
    lines = _lines(state)
    assert lines == [rec]
    assert set(rec) == KEYS
    assert rec["success"] is True and rec["session_id"] == "sess-1"
    assert rec["acu"] == 0.4211 and rec["credits"] == 1.25
    assert rec["minutes"] == 1.0 and rec["ts"] == "2026-09-24T10:00:00+00:00"


def test_probes_append_rather_than_overwrite(state):
    for nonce in ("aaaaaa000000", "bbbbbb000000"):
        s, _ = seams(nonce=nonce)
        model_probe.run(state, "devin", "swe-1.5", seams=s)
    assert [r["success"] for r in _lines(state)] == [True, True]


def test_a_missing_marker_is_recorded_as_a_failure(state):
    s, _ = seams(writes=False)
    rec = model_probe.run(state, "devin", "swe-1.5", seams=s)
    assert rec["success"] is False and "marker" in rec["note"]
    assert _lines(state)[0]["success"] is False


def test_a_wrong_marker_is_a_failure(state, tmp_path):
    (tmp_path / "m").mkdir()
    (tmp_path / "m" / model_probe.MARKER).write_text("AGENTFLOW-PROBE-OK other", encoding="utf-8")
    assert model_probe.verify(tmp_path / "m", "abc") is False


def test_a_timeout_kills_the_run_and_still_records(state):
    proc = Proc(exits_after_polls=10**6)
    s, _ = seams(writes=False, proc=proc, ticks=[0.0, 30.0, 700.0, 700.0, 700.0])
    rec = model_probe.run(state, "devin", "swe-1.5", timeout_minutes=10, seams=s)
    assert proc.killed and rec["success"] is False
    assert "timed out" in rec["note"]
    assert len(_lines(state)) == 1


def test_a_launch_failure_is_recorded_then_raised(state):
    s, _ = seams(launch_error=OSError("no devin"))
    with pytest.raises(model_probe.ProbeError, match="launch failed"):
        model_probe.run(state, "devin", "swe-1.5", seams=s)
    assert _lines(state)[0]["note"].startswith("launch failed")


def test_an_unknown_slug_is_refused_before_any_spawn(state):
    s, seen = seams()
    with pytest.raises(model_probe.ProbeError, match="not in the models catalog"):
        model_probe.run(state, "devin", "gpt-nonesuch", seams=s)
    assert seen == {}
    assert not (state / "models" / "probes.jsonl").exists()


def test_no_snapshot_is_refused_before_any_spawn(tmp_path):
    s, seen = seams()
    with pytest.raises(model_probe.ProbeError, match="models refresh"):
        model_probe.run(tmp_path, "devin", "swe-1.5", seams=s)
    assert seen == {}


def test_the_probes_table_aggregates_per_slug():
    recs = [
        {"slug": "swe-1.5", "success": True, "acu": 0.2, "credits": 1.0, "minutes": 2.0},
        {"slug": "swe-1.5", "success": False, "acu": 0.4, "credits": 3.0, "minutes": 4.0},
        {"slug": "claude-sonnet-5", "success": True, "acu": 1.0, "credits": 8.0, "minutes": 3.0},
    ]
    text = model_probe.probes_text(recs)
    lines = text.splitlines()
    assert lines[0].split() == ["probe", "slug", "runs", "ok%", "acu", "credits", "min"]
    assert lines[1].split() == ["swe-1.5", "2", "50%", "0.30", "2.00", "3.0"]
    assert lines[2].split() == ["claude-sonnet-5", "1", "100%", "1.00", "8.00", "3.0"]


def test_the_probes_table_says_so_when_empty():
    assert "no probes yet" in model_probe.probes_text([])


def test_read_skips_malformed_lines(tmp_path):
    f = tmp_path / "probes.jsonl"
    f.write_text('{"slug": "a", "success": true}\nnot json\n[1]\n{"no": "slug"}\n', encoding="utf-8")
    assert [r["slug"] for r in model_probe.read(f)] == ["a"]


def test_models_report_prints_the_probes_table(state, tmp_path, monkeypatch, capsys):
    model_probe.append(state / "models" / model_probe.PROBES_FILE,
                       {"ts": "t", "slug": "swe-1.5", "success": True, "acu": 0.5,
                        "credits": 2.0, "minutes": 1.5, "session_id": "s", "note": ""})
    from agentflow_models import outcomes, usage
    monkeypatch.setattr(usage, "per_model", lambda: {})
    monkeypatch.setattr(outcomes, "per_model", lambda runs_file: {})
    settings = SimpleNamespace(state_dir=state, dispatch_logs=tmp_path / "logs")
    assert models.main(settings, SimpleNamespace(models_cmd="report")) == 0
    out = capsys.readouterr().out
    assert "probe slug" in out and "swe-1.5" in out and "100%" in out
