"""Smart Inventory §3.4: the daily fill's stage order, the provider-cap stop,
and the evals-only-after-real-work gate."""

from types import SimpleNamespace

from agentflow_free import scheduler, scorecard


def settings(tmp_path, lane=None):
    return SimpleNamespace(
        free=lane or {"providers": ["openrouter"], "models": {"openrouter": "m"}},
        secrets_file=None, state_dir=tmp_path)


def make_seams(items_by_stage, *, cap=None, calls=None, spy=None, **over):
    """A test seam set: `spy` records every stage move; `cap` makes all_gated
    flip after that many asks. ask returns an answer echoing the item key."""
    calls = calls if calls is not None else []
    spy = spy if spy is not None else []

    def ask(kind, prompt, item):
        calls.append((kind, item.get("key")))
        return True, f"answer:{item.get('key')}", {"model": "m1"}

    base = dict(
        specialists=lambda: spy.append("specialists"),
        items=lambda stage: list(items_by_stage.get(stage) or []),
        ask=ask,
        store=lambda stage, item, ok, text, meta: spy.append(
            ("store", stage, item.get("key"), ok)),
        eval_trial=None, eval_sweep=None,
        all_gated=lambda: cap is not None and len(calls) >= cap,
        reference_grade=None)
    base.update(over)
    return SimpleNamespace(**base), calls, spy


# ---- §4 case 7: fills tasks in §3.4 order and stops at the cap ---------------------------

def test_fill_serves_in_stage_order_and_stops_at_the_cap(tmp_path):
    items = {"reviews": [{"key": "r1", "kind": "review", "prompt": "p"},
                         {"key": "r2", "kind": "review", "prompt": "p"}],
             "classify": [{"key": "c1", "kind": "classify", "prompt": "p"}],
             "drafts": [{"key": "d1", "kind": "draft", "prompt": "p"}],
             "evals": [{"key": "e1", "kind": "eval", "model": "m1"}]}
    seams, calls, spy = make_seams(items, cap=3)
    out = scheduler.daily_fill(settings(tmp_path), seams=seams)
    # specialists ran first (the callable), then reviews, classify - d1 and the
    # eval never saw an ask because the cap closed after the third call
    assert spy[0] == "specialists"
    assert [k for _, k in calls] == ["r1", "r2", "c1"]
    assert out["stopped"] == "all free providers at their cap"
    assert out["served"]["reviews"] == 2 and out["served"]["classify"] == 1
    assert out["served"]["drafts"] == 0 and out["served"]["evals"] == 0


def test_served_items_are_never_asked_twice(tmp_path):
    items = {"reviews": [{"key": "r1", "kind": "review", "prompt": "p"}]}
    seams, calls, _ = make_seams(items)
    out1 = scheduler.daily_fill(settings(tmp_path), seams=seams)
    out2 = scheduler.daily_fill(settings(tmp_path), seams=seams)
    assert out1["served"]["reviews"] == 1 and out2["served"]["reviews"] == 0
    assert len(calls) == 1                      # the second pass asked nothing


# ---- §4 case 8: eval sweeps only start after the day's real work is served -----------------

PATCH = "+++ b/src/x.py\n+new line one\n+new line two\n"


def test_evals_wait_while_real_work_is_pending(tmp_path):
    """Unserved specialists items hold the evals stage back entirely."""
    items = {"specialists": [{"key": "s1", "kind": "summarize", "prompt": "p"}],
             "evals": [{"key": "e1", "task": "t1", "model": "m1",
                        "directive": "do x", "reference": PATCH}]}
    # no specialists callable -> its items stay unserved
    seams, calls, _ = make_seams(items, specialists=None)
    out = scheduler.daily_fill(settings(tmp_path), seams=seams)
    assert out["served"]["evals"] == 0
    assert out["remaining"]["evals"] == 1
    assert calls == []


def test_evals_run_once_real_work_is_served(tmp_path):
    items = {"reviews": [{"key": "r1", "kind": "review", "prompt": "p"}],
             "evals": [{"key": "e1", "task": "t1", "model": "m1",
                        "directive": "do x", "reference": PATCH}]}
    # the fallback path: ask the model for a patch, grade it vs reference.patch
    def grader(answer, reference):
        return True
    seams, calls, spy = make_seams(items, reference_grade=grader)
    out = scheduler.daily_fill(settings(tmp_path), seams=seams)
    assert [k for _, k in calls] == ["r1", "e1"]      # eval asked after review
    assert out["served"]["evals"] == 1
    card = scorecard.load(tmp_path)
    assert card["m1"]["pass"] == 1


def test_eval_sweep_seam_marks_launched_items_served(tmp_path):
    items = {"evals": [{"key": "e1", "task": "t1", "model": "m1"},
                       {"key": "e2", "task": "t2", "model": "m1"}]}
    swept = []
    seams, calls, _ = make_seams(
        items, eval_sweep=lambda its: swept.extend(i["key"] for i in its) or
        [i["key"] for i in its])
    out = scheduler.daily_fill(settings(tmp_path), seams=seams)
    assert out["served"]["evals"] == 2 and swept == ["e1", "e2"]
    assert calls == []                              # the sweep path spends no asks


def test_eval_trial_none_stops_the_stage(tmp_path):
    items = {"evals": [{"key": "e1", "task": "t1", "model": "m1"},
                       {"key": "e2", "task": "t2", "model": "m2"}]}
    tried = []
    seams, _, _ = make_seams(
        items, eval_trial=lambda i: tried.append(i["key"]) or None)
    out = scheduler.daily_fill(settings(tmp_path), seams=seams)
    assert out["stopped"] == "eval quota spent"
    assert tried == ["e1"]                          # the second trial never ran


def test_eval_limits_event_writes_no_scorecard_row_and_no_store_row(tmp_path):
    """A truncation/null-content limits record is not a quality failure."""
    items = {"evals": [{"key": "e1", "task": "t1", "model": "m1",
                        "directive": "do x", "reference": PATCH}]}

    def limited_ask(kind, prompt, item):
        return False, "truncated after retries", {"model": "m1", "limits_event": "truncated"}

    seams, _, _ = make_seams(items, ask=limited_ask, store=None)
    out = scheduler.daily_fill(settings(tmp_path), seams=seams)
    assert out["served"]["evals"] == 1
    assert scorecard.load(tmp_path) == {}
    assert not (tmp_path / "free" / "scorecard.json").exists()
    served = tmp_path / "free" / "served"
    assert not served.exists() or list(served.glob("*.md")) == []


def test_eval_ok_answer_still_writes_the_scorecard_and_store_row(tmp_path):
    items = {"evals": [{"key": "e1", "task": "t1", "model": "m1",
                        "directive": "do x", "reference": PATCH}]}

    def ok_ask(kind, prompt, item):
        return True, PATCH, {"model": "m1"}

    seams, _, _ = make_seams(items, ask=ok_ask, store=None,
                             reference_grade=lambda answer, reference: True)
    out = scheduler.daily_fill(settings(tmp_path), seams=seams)
    assert out["served"]["evals"] == 1
    assert scorecard.load(tmp_path)["m1"]["pass"] == 1
    served = list((tmp_path / "free" / "served").glob("*.md"))
    assert len(served) == 1
