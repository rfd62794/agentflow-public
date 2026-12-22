"""heavy_gate + reclaim_auto: a short first reading gets ONE automatic
reclaim attempt before the refusal, then the same probe re-measures. The
hook never makes the gate pass on a reading it could not take, an injected
free_ram alone is today's byte-identical behaviour, and every failure
falls back to the ORIGINAL refusal."""

from types import SimpleNamespace

from agentflow_loop import heavy_gate


def _settings(tmp_path, harness=None, min_ram=1.5):
    return SimpleNamespace(state_dir=tmp_path, harness=harness,
                           limits=SimpleNamespace(min_free_ram_gb=min_ram))


def _result(steps=("trim: 4 trimmed, 1 skipped",), note=""):
    return SimpleNamespace(steps=list(steps), note=note)


def test_a_short_first_reading_runs_reclaim_once_then_admits(tmp_path):
    calls = []
    readings = iter([2.0, 5.0])
    dec = heavy_gate.admit(_settings(tmp_path), kind="verify", holder="x",
                           log=lambda l: None,
                           free_ram=lambda: next(readings),
                           reclaim=lambda s, need: calls.append(need)
                           or _result())
    assert dec.ok and calls == [4.0]


def test_reclaim_that_falls_short_refuses_with_the_new_reading(tmp_path):
    readings = iter([2.0, 3.5])
    dec = heavy_gate.admit(_settings(tmp_path), kind="verify", holder="x",
                           log=lambda l: None,
                           free_ram=lambda: next(readings),
                           reclaim=lambda s, need: _result())
    assert not dec.ok
    assert dec.reason == "waiting: 3.5 GB free, needs 4.0"


def test_a_reclaim_exception_keeps_the_original_refusal(tmp_path):
    # Even a probe that WOULD now read 9.0 is never consulted again: the
    # exception falls back to the original reading and never admits.
    readings = iter([2.0, 9.0])

    def boom(settings, need):
        raise RuntimeError("reclaim exploded")

    dec = heavy_gate.admit(_settings(tmp_path), kind="verify", holder="x",
                           log=lambda l: None,
                           free_ram=lambda: next(readings), reclaim=boom)
    assert not dec.ok
    assert dec.reason == "waiting: 2.0 GB free, needs 4.0"


def test_a_remeasure_that_cannot_answer_keeps_the_original_refusal(tmp_path):
    calls = {"n": 0}

    def probe():
        calls["n"] += 1
        if calls["n"] == 1:
            return 2.0
        raise OSError("probe lost")

    dec = heavy_gate.admit(_settings(tmp_path), kind="verify", holder="x",
                           log=lambda l: None, free_ram=probe,
                           reclaim=lambda s, need: _result())
    assert not dec.ok and dec.reason == "waiting: 2.0 GB free, needs 4.0"
    readings = iter([2.0, None])          # a None re-measure is the same failure
    dec = heavy_gate.admit(_settings(tmp_path), kind="verify", holder="x",
                           log=lambda l: None,
                           free_ram=lambda: next(readings),
                           reclaim=lambda s, need: _result())
    assert not dec.ok and dec.reason == "waiting: 2.0 GB free, needs 4.0"


def test_an_unmeasurable_first_reading_never_reclaims(tmp_path):
    calls = []

    def blind():
        raise OSError("no probe")

    dec = heavy_gate.admit(_settings(tmp_path), kind="verify", holder="x",
                           log=lambda l: None, free_ram=blind,
                           reclaim=lambda s, need: calls.append(1))
    assert not dec.ok and dec.reason == "free RAM unmeasurable"
    assert calls == []


def test_an_injected_probe_alone_runs_no_reclaim(tmp_path, monkeypatch):
    """free_ram injected + no reclaim seam = today's behaviour, byte for
    byte: even the lazy real reclaim never runs."""
    from agentflow_loop import reclaim_auto
    calls = []
    monkeypatch.setattr(reclaim_auto, "attempt",
                        lambda s, need: calls.append(need))
    dec = heavy_gate.admit(_settings(tmp_path), kind="verify", holder="x",
                           log=lambda l: None, free_ram=lambda: 1.0)
    assert not dec.ok and dec.reason == "waiting: 1.0 GB free, needs 4.0"
    assert calls == []


def test_the_real_probe_path_reaches_reclaim_auto(tmp_path, monkeypatch):
    """No injected probe at all IS the real probe: the lazy default reaches
    reclaim_auto.attempt exactly once and the re-measure decides."""
    from agentflow_loop import reclaim_auto
    calls = []
    monkeypatch.setattr(reclaim_auto, "attempt",
                        lambda s, need: calls.append(need) or _result())
    readings = iter([2.0, 6.0])
    monkeypatch.setattr(heavy_gate, "_free_ram", lambda: next(readings))
    dec = heavy_gate.admit(_settings(tmp_path), kind="verify", holder="x",
                           log=lambda l: None)
    assert dec.ok and calls == [4.0]


def test_a_reclaim_run_notes_one_line(tmp_path):
    logged = []
    readings = iter([2.0, 5.0])
    heavy_gate.admit(_settings(tmp_path), kind="verify", holder="x",
                     log=logged.append, free_ram=lambda: next(readings),
                     reclaim=lambda s, need: _result())
    assert any(line.startswith("heavy-gate:reclaim:") for line in logged)


def test_ram_ok_follows_the_same_rules(tmp_path, monkeypatch):
    calls = []
    readings = iter([2.0, 5.0])
    assert heavy_gate.ram_ok(_settings(tmp_path), log=lambda l: None,
                             free_ram=lambda: next(readings),
                             reclaim=lambda s, need: calls.append(need)
                             or _result()) is True
    assert calls == [4.0]
    from agentflow_loop import reclaim_auto
    real_calls = []
    monkeypatch.setattr(reclaim_auto, "attempt",
                        lambda s, need: real_calls.append(need))
    assert heavy_gate.ram_ok(_settings(tmp_path), log=lambda l: None,
                             free_ram=lambda: 1.0) is False
    assert real_calls == []
