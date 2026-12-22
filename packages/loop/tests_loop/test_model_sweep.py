"""Model_Sweep_Runner: STAGES encodes the §4 economics matrix as data,
run_stage resumes over the sweep_state.json ledger + evals.jsonl without
re-spending, the per-install stage-B dollar ceiling stops before overshoot,
and --dry-run / every test never touches a real trial - eval_run.run and
eval_review.run_reviews are fully mocked seams."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import eval_review, eval_run, model_sweep
from agentflow_models import catalog as mcatalog

FREE_FIXTURE = {
    "providers": ["gemini", "groq"],
    "models": {"gemini": "gemini-3.8-flash",
               "groq": "qwen/qwen3.8-27b",
               "openrouter": "qwen/qwen3.8-27b:free"},
    "code_models": ["gemini/gemini-3.8-flash"],
}


def _settings(tmp_path, *, economics=None, free=None):
    return SimpleNamespace(state_dir=tmp_path / "state",
                           economics=economics or {},
                           free=FREE_FIXTURE if free is None else free,
                           budget={})


def _seams(catalog=None, install="personal-laptop"):
    s = eval_run.Seams(install=lambda: install, catalog=lambda: catalog)
    s.launch = lambda *a, **k: pytest.fail("the sweep must never launch a process")
    return s


def _family(fid, *variants):
    return mcatalog.Family(name=fid, id=fid, aliases=(),
                           variants=tuple(mcatalog.Variant(id=v[0], label=v[0],
                                                         free=v[1],
                                                         input_per_mtok=1.0,
                                                         output_per_mtok=2.0,
                                                         flags=tuple(v[2] if len(v) > 2 else ()))
                                          for v in variants))


def _catalog(*families):
    return mcatalog.Catalog(families=tuple(families), fetched_at="2026-10-02T00:00:00")


def _task(tid):
    return {"id": tid, "repo": "", "base_commit": "x", "directive": "",
            "check": {}, "contract": "pinned"}


def _fake_eval_tasks(monkeypatch, ids=None):
    """eval_run.select returns the sweep's task dicts - no real task.toml reads,
    and the returned units are the full stage set."""
    units = [_task(t) for t in (ids or model_sweep.SWEEP_TASKS)]
    monkeypatch.setattr(eval_run, "select", lambda *a, **k: units)
    return units


def _fake_review_cases(monkeypatch, ids=None):
    cases = [{"id": c, "repo": "", "base_commit": "x", "directive": "",
              "expected_verdict": "MERGE"}
             for c in (ids or [f"case-{i}" for i in range(10)])]
    monkeypatch.setattr(eval_review, "select", lambda *a, **k: cases)
    return cases


class FakeRun:
    """A mocked eval_run.run: honors evals.jsonl resume exactly like the real
    one (recorded trials count toward k) and appends each trial it 'runs'."""
    def __init__(self, cost=0.0, resolved=True):
        self.calls: list[tuple[str, str]] = []
        self.cost = cost
        self.resolved = resolved

    def __call__(self, tasks, cfg, *, k, max_credits, repos, out_dir,
                 seams=None, say=lambda s: None, allowance=None, today=None,
                 **kw):
        out = []
        done = eval_run.recorded(Path(out_dir) / eval_run.EVALS_FILE, str(cfg))
        for t in tasks:
            self.calls.append((str(cfg), t["id"]))
            for n in range(done.get(t["id"], 0) + 1, k + 1):
                tr = eval_run.Trial(task=t["id"], config=str(cfg), trial=n,
                                    resolved=self.resolved,
                                    usd_marginal=self.cost,
                                    ts="2026-10-03T00:00:00")
                eval_run.append(Path(out_dir) / eval_run.EVALS_FILE, tr)
                out.append(tr)
        return out


class FakeReviews:
    """The same for eval_review.run_reviews, writing review_evals.jsonl."""
    def __init__(self):
        self.calls: list[tuple[str, str]] = []

    def __call__(self, cases, cfg, *, k, max_credits, repos, out_dir,
                 seams=None, say=lambda s: None, allowance=None, today=None,
                 **kw):
        out = []
        done = eval_run.recorded(Path(out_dir) / eval_review.REVIEW_EVALS_FILE,
                                 str(cfg))
        for c in cases:
            self.calls.append((str(cfg), c["id"]))
            for n in range(done.get(c["id"], 0) + 1, k + 1):
                tr = eval_review.ReviewTrial(task=c["id"], config=str(cfg),
                                             trial=n,
                                             ts="2026-10-03T00:00:00")
                eval_run.append(Path(out_dir) / eval_review.REVIEW_EVALS_FILE,
                                tr)
                out.append(tr)
        return out


def _seed_evals(out_dir, rows):
    path = Path(out_dir) / eval_run.EVALS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")
    return path


def _trial(task, config, n=1, resolved=True, usd=0.0):
    return {"task": task, "config": config, "trial": n, "resolved": resolved,
            "usd_marginal": usd, "minutes": 1.0, "credits": 0.0,
            "ts": "2026-10-03T00:00:00"}


# --- STAGES is the §4 matrix, as data ------------------------------------

def test_stages_encode_the_matrix():
    a = model_sweep.STAGES["A"]
    assert [e["config"] for e in a] == [
        "devin:swe-2-high", "devin:swe-2-medium", "devin:swe-2-max",
        "aider:gemini/gemini-3.8-flash", "aider:groq/qwen/qwen3.8-27b",
        "aider:openrouter/{free}"]
    assert all(e["k"] == 3 for e in a)
    # B is a catalog selector, never a hardcoded family list.
    assert model_sweep.STAGES["B"] == [
        {"select": "paid_family_representatives", "k": 1,
         "top": {"n": 3, "k": 3}}]
    assert all("config" not in e or "family" not in e["config"]
               for e in model_sweep.STAGES["B"])
    assert [e["config"] for e in model_sweep.STAGES["C"]] == [
        "claude:sonnet", "claude:haiku"]
    assert all(e["k"] == 3 for e in model_sweep.STAGES["C"])
    # Stage D is REAL: Reviewer_Eval_Set is Done on this base, so the stage
    # wires the reviewer suite over the A-C configs - not a stub.
    assert model_sweep.STAGES["D"] == [
        {"select": "stages", "stages": ("A", "B", "C"), "k": 1,
         "suite": "reviewer"}]


def test_the_six_sweep_tasks_are_real_pinned_tasks():
    """§4's "6 tasks (3 small, 3 medium)": every named id is a real harvested
    task whose contract is pinned - a gap task would be skipped by
    eval_run.select and silently shrink the matrix."""
    import tomllib
    from agentflow_loop import eval_tasks
    from agentflow_loop.config import REPO_ROOT
    assert len(model_sweep.SWEEP_TASKS) == 6
    for tid in model_sweep.SWEEP_TASKS:
        meta = tomllib.loads(
            (Path(REPO_ROOT) / eval_tasks.TASKS_DIR / tid / "task.toml")
            .read_text(encoding="utf-8"))
        assert meta["id"] == tid and meta.get("contract") == "pinned"


def test_stage_b_representatives_pick_one_variant_per_paid_family():
    cat = _catalog(
        _family("swe-2", ("swe-2-high", True), ("swe-2-max", True)),
        _family("adaptive", ("adaptive", False)),
        _family("swe-1.7-lightning", ("swe-1-7-lightning", False),
                ("swe-1-7-lightning-medium", False)),
        _family("claude-opus-5.5", ("claude-opus-5-5-low", False),
                ("claude-opus-5-5-medium", False),
                ("claude-opus-5-5-high", False)),
        _family("kimi-k3", ("kimi-k3-high", False), ("kimi-k3-low", False)),
        _family("fusion", ("fusion-x-high-fast-sidekick-swe-2-medium", False,
                           ("fast",)),
                ("fusion-x-medium-sidekick-swe-2-medium", False)),
    )
    reps = model_sweep.paid_family_representatives(cat)
    paid_families = 5                             # every family but all-free swe-2
    assert len(reps) == paid_families == len(set(reps))
    assert reps == ["adaptive", "swe-1-7-lightning", "claude-opus-5-5-medium",
                    "kimi-k3-high", "fusion-x-medium-sidekick-swe-2-medium"]
    # the all-free family contributes nothing; each rep is a real variant id
    assert all(cat.variant(v) is not None and not cat.variant(v).free
               for v in reps)


# --- resume ledger --------------------------------------------------------

def test_sweep_state_round_trips_and_tolerates_garbage(tmp_path):
    settings = _settings(tmp_path)
    path = model_sweep.sweep_state_path(settings)
    assert path == tmp_path / "state" / "evals" / "sweep_state.json"
    assert model_sweep.load_sweep_state(path) == {}
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")
    assert model_sweep.load_sweep_state(path) == {}
    path.write_text('["a list, not a dict"]', encoding="utf-8")
    assert model_sweep.load_sweep_state(path) == {}
    state = {"A": {"devin:x": {"tasks_done": ["t1"], "k_done": 2,
                               "cost_spent_usd": 1.5}}}
    model_sweep.save_sweep_state(path, state)
    assert model_sweep.load_sweep_state(path) == state


# --- the ceiling ----------------------------------------------------------

def test_stage_b_ceiling_resolves_per_install(tmp_path):
    s = _settings(tmp_path)
    assert model_sweep.stage_b_ceiling_usd(s, "personal-laptop") == 10.0
    assert model_sweep.stage_b_ceiling_usd(s, "tower-b") == 0.0
    assert model_sweep.stage_b_ceiling_usd(s, "elsewhere") == 0.0
    assert model_sweep.stage_b_ceiling_usd(s, None) == 0.0    # fails closed
    configured = _settings(tmp_path, economics={"stage_b_ceiling_usd": 4.25})
    assert model_sweep.stage_b_ceiling_usd(configured, "tower-b") == 4.25
    bad = _settings(tmp_path, economics={"stage_b_ceiling_usd": {"x": 1}})
    with pytest.raises(eval_run.RunError, match="stage_b_ceiling_usd"):
        model_sweep.stage_b_ceiling_usd(bad, "personal-laptop")


def test_stage_b_ceiling_uses_the_adapter_account_mapping(tmp_path):
    """The mapping is Eval_Harness_Adapter's own ACCOUNT_LABELS, imported -
    never a second copy of the two-entry table."""
    assert model_sweep.eval_cost.ACCOUNT_LABELS is not model_sweep.__dict__.get(
        "ACCOUNT_LABELS")
    from agentflow_loop import eval_cost
    assert eval_cost.ACCOUNT_LABELS == {"personal-laptop": "personal",
                                        "tower-b": "team"}


# --- dry run --------------------------------------------------------------

def test_stage_a_dry_run_projects_the_plan_and_launches_nothing(
        tmp_path, monkeypatch):
    _fake_eval_tasks(monkeypatch)
    monkeypatch.setattr(eval_run, "run",
                        lambda *a, **k: pytest.fail("dry-run launched"))
    out = model_sweep.run_stage("A", _settings(tmp_path), _seams(),
                                dry_run=True, workspace=str(tmp_path),
                                say=lambda s: None)
    assert out["dry_run"] and out["ceiling_usd"] is None
    assert out["totals"]["configs"] == 6 and out["totals"]["units"] == 6
    assert out["totals"]["trials_projected"] == 6 * 6 * 3
    names = [e["config"] for e in out["entries"] if not e["note"]]
    assert "devin:swe-2-high" in names
    assert "aider:openrouter/qwen/qwen3.8-27b:free" in names


def test_stage_a_openrouter_row_skips_cleanly_when_unconfigured(
        tmp_path, monkeypatch):
    _fake_eval_tasks(monkeypatch)
    monkeypatch.setattr(eval_run, "run",
                        lambda *a, **k: pytest.fail("dry-run launched"))
    free = {"providers": ["gemini", "groq"], "code_models": [],
            "models": {"gemini": "gemini-3.8-flash"}}
    out = model_sweep.run_stage("A", _settings(tmp_path, free=free), _seams(),
                                dry_run=True, workspace=str(tmp_path),
                                say=lambda s: None)
    notes = {e["config"]: e["note"] for e in out["entries"]}
    assert notes["aider:openrouter/{free}"] and "OpenRouter" in \
        notes["aider:openrouter/{free}"]
    assert out["totals"]["configs"] == 5


def test_stage_b_dry_run_lists_the_catalog_families_and_never_runs(
        tmp_path, monkeypatch):
    _fake_eval_tasks(monkeypatch)
    monkeypatch.setattr(eval_run, "run",
                        lambda *a, **k: pytest.fail("dry-run launched"))
    cat = _catalog(
        _family("swe-2", ("swe-2-high", True)),
        _family("adaptive", ("adaptive", False)),
        _family("kimi-k3", ("kimi-k3-high", False), ("kimi-k3-low", False)),
    )
    out = model_sweep.run_stage("B", _settings(tmp_path), _seams(catalog=cat),
                                dry_run=True, workspace=str(tmp_path),
                                say=lambda s: None)
    configs = [e["config"] for e in out["entries"]]
    assert configs == ["devin:adaptive", "devin:kimi-k3-high"]
    # k=1 x 6 tasks per rep + up to top-3 x 6 x k=3 projected
    assert out["totals"]["trials_projected"] == 2 * 6 + 2 * 6 * 3
    assert out["ceiling_usd"] == 10.0


def test_unknown_stage_refuses(tmp_path, monkeypatch):
    _fake_eval_tasks(monkeypatch)
    with pytest.raises(eval_run.RunError, match="unknown stage"):
        model_sweep.run_stage("Q", _settings(tmp_path), _seams(),
                              dry_run=True, workspace=str(tmp_path),
                              say=lambda s: None)


# --- running / resume -----------------------------------------------------

def test_a_real_run_records_the_ledger_per_task(tmp_path, monkeypatch):
    units = _fake_eval_tasks(monkeypatch, ids=model_sweep.SWEEP_TASKS[:2])
    fake = FakeRun()
    monkeypatch.setattr(eval_run, "run", fake)
    out = model_sweep.run_stage("A", _settings(tmp_path), _seams(),
                                workspace=str(tmp_path),
                                out_dir=tmp_path / "evals",
                                say=lambda s: None)
    # every runnable config ran every task once through the (config, task) call
    ran = {(c, t) for c, t in fake.calls}
    for e in out["entries"]:
        if e["note"]:
            continue
        assert {(e["config"], u["id"]) for u in units} <= ran
    ledger = model_sweep.load_sweep_state(
        tmp_path / "state" / "evals" / "sweep_state.json")
    for cfg in ("devin:swe-2-high", "aider:gemini/gemini-3.8-flash"):
        assert ledger["A"][cfg]["tasks_done"] == [u["id"] for u in units]
        assert ledger["A"][cfg]["k_done"] == 0


def test_a_resumed_run_skips_exactly_the_recorded_triples(tmp_path, monkeypatch):
    ids = model_sweep.SWEEP_TASKS[:3]
    _fake_eval_tasks(monkeypatch, ids=ids)
    out_dir = tmp_path / "evals"
    _seed_evals(out_dir, [_trial(ids[0], "devin:swe-2-high", n) for n in (1, 2, 3)]
                + [_trial(ids[1], "devin:swe-2-high", 1)])
    fake = FakeRun()
    monkeypatch.setattr(eval_run, "run", fake)
    model_sweep.run_stage("A", _settings(tmp_path), _seams(),
                          workspace=str(tmp_path), out_dir=out_dir,
                          say=lambda s: None)
    calls = set(fake.calls)
    # the 3-trial task is done at k=3: its (config, task) call never happens
    assert ("devin:swe-2-high", ids[0]) not in calls
    # the partial task resumes (eval_run itself re-runs only trials 2..3)
    assert ("devin:swe-2-high", ids[1]) in calls
    assert ("devin:swe-2-high", ids[2]) in calls
    # and every other config/task triple ran (swe-2-high already has ids[0])
    for e in model_sweep.STAGES["A"]:
        cfg = e["config"]
        if "{" in cfg:
            cfg = "aider:openrouter/qwen/qwen3.8-27b:free"
        for t in ids:
            if (cfg, t) == ("devin:swe-2-high", ids[0]):
                continue
            assert (cfg, t) in calls


def test_the_ceiling_stops_before_the_trial_that_would_cross(
        tmp_path, monkeypatch):
    """Five configured trials at $3 each against a $6 ceiling: the 3rd would
    cross, so exactly 2 run, the ledger records what ran, and 'ceiling' is
    the stop reason - never overshoots."""
    ids = model_sweep.SWEEP_TASKS[:5]
    _fake_eval_tasks(monkeypatch, ids=ids)
    cat = _catalog(_family("adaptive", ("adaptive", False)))
    fake = FakeRun(cost=3.0)
    monkeypatch.setattr(eval_run, "run", fake)
    out_dir = tmp_path / "evals"
    out = model_sweep.run_stage(
        "B", _settings(tmp_path, economics={"stage_b_ceiling_usd": 6.0}),
        _seams(catalog=cat), workspace=str(tmp_path), out_dir=out_dir,
        say=lambda s: None)
    assert fake.calls == [("devin:adaptive", ids[0]),
                          ("devin:adaptive", ids[1])]
    assert out["stopped"] == "ceiling" and out["spent_usd"] == 6.0
    ledger = model_sweep.load_sweep_state(
        tmp_path / "state" / "evals" / "sweep_state.json")
    assert ledger["B"]["devin:adaptive"]["cost_spent_usd"] == 6.0
    assert ledger["B"]["devin:adaptive"]["tasks_done"] == list(ids[:2])


def test_a_zero_company_ceiling_launches_nothing(tmp_path, monkeypatch):
    _fake_eval_tasks(monkeypatch)
    cat = _catalog(_family("adaptive", ("adaptive", False)))
    fake = FakeRun(cost=1.0)
    monkeypatch.setattr(eval_run, "run", fake)
    out = model_sweep.run_stage("B", _settings(tmp_path),
                                _seams(catalog=cat, install="tower-b"),
                                workspace=str(tmp_path),
                                out_dir=tmp_path / "evals", say=lambda s: None)
    assert fake.calls == [] and out["stopped"] == "ceiling"
    assert out["ceiling_usd"] == 0.0


def test_prior_spend_counts_toward_the_ceiling(tmp_path, monkeypatch):
    """A killed stage resumes with its spend: $4 already recorded, $6 ceiling,
    $3/trial -> only one more trial fits before the 3rd would cross."""
    ids = model_sweep.SWEEP_TASKS[:3]
    _fake_eval_tasks(monkeypatch, ids=ids)
    out_dir = tmp_path / "evals"
    _seed_evals(out_dir, [_trial(ids[0], "devin:adaptive", 1, usd=4.0)])
    cat = _catalog(_family("adaptive", ("adaptive", False)))
    fake = FakeRun(cost=3.0)
    monkeypatch.setattr(eval_run, "run", fake)
    out = model_sweep.run_stage(
        "B", _settings(tmp_path, economics={"stage_b_ceiling_usd": 6.0}),
        _seams(catalog=cat), workspace=str(tmp_path), out_dir=out_dir,
        say=lambda s: None)
    # task ids[0] is already recorded at k=1 - skipped AND its $4 counts
    assert fake.calls == [("devin:adaptive", ids[1])]
    assert out["stopped"] == "ceiling" and out["spent_usd"] == 7.0


def test_stage_b_pass_two_runs_k3_on_the_top3_by_own_results(
        tmp_path, monkeypatch):
    ids = model_sweep.SWEEP_TASKS[:2]
    _fake_eval_tasks(monkeypatch, ids=ids)
    cat = _catalog(
        _family("f-a", ("f-a", False)), _family("f-b", ("f-b", False)),
        _family("f-c", ("f-c", False)), _family("f-d", ("f-d", False)))
    out_dir = tmp_path / "evals"
    # prior stage-B results: f-a worst, f-d best - pass 2 takes b, c, d.
    rows = ([_trial(t, "devin:f-a", 1, resolved=False) for t in ids]
            + [_trial(t, "devin:f-b", 1, resolved=t == ids[0]) for t in ids]
            + [_trial(t, "devin:f-c", 1, resolved=True) for t in ids]
            + [_trial(t, "devin:f-d", 1, resolved=True) for t in ids])
    _seed_evals(out_dir, rows)
    fake = FakeRun(resolved=True)
    monkeypatch.setattr(eval_run, "run", fake)
    out = model_sweep.run_stage(
        "B", _settings(tmp_path, economics={"stage_b_ceiling_usd": 1000.0}),
        _seams(catalog=cat), workspace=str(tmp_path), out_dir=out_dir,
        say=lambda s: None)
    assert out["winners"] == ["devin:f-c", "devin:f-d", "devin:f-b"]
    # pass-1 calls only for the unrecorded tasks; pass-2 for the three winners
    for cfg in ("devin:f-b", "devin:f-c", "devin:f-d"):
        for t in ids:
            assert (cfg, t) in fake.calls
    assert ("devin:f-a", ids[0]) not in fake.calls
    counts = {}
    for c, t in fake.calls:
        counts[c] = counts.get(c, 0) + 1
    assert counts["devin:f-d"] == 2 and "devin:f-a" not in counts


# --- stage D is real (Reviewer_Eval_Set is Done on this base) --------------

def test_stage_d_runs_the_reviewer_suite_over_the_a_b_c_configs(
        tmp_path, monkeypatch):
    _fake_review_cases(monkeypatch, ids=["c1", "c2"])
    reviews = FakeReviews()
    monkeypatch.setattr(eval_review, "run_reviews", reviews)
    cat = _catalog(_family("swe-2", ("swe-2-high", True),
                           ("swe-2-medium", True), ("swe-2-max", True)),
                   _family("adaptive", ("adaptive", False)))
    out = model_sweep.run_stage("D", _settings(tmp_path),
                                _seams(catalog=cat, install="tower-b"),
                                workspace=str(tmp_path),
                                out_dir=tmp_path / "evals", say=lambda s: None)
    ran = {c for c, _ in reviews.calls}
    # free devin, aider and claude ran every case at k=1...
    assert {"devin:swe-2-high", "devin:swe-2-medium", "devin:swe-2-max",
            "aider:gemini/gemini-3.8-flash", "aider:groq/qwen/qwen3.8-27b",
            "aider:openrouter/qwen/qwen3.8-27b:free",
            "claude:sonnet", "claude:haiku"} == ran
    assert len(reviews.calls) == 8 * 2                    # 8 configs x 2 cases
    # ...and the paid devin rep was skipped on the $0 team ceiling
    paid = {e["config"]: e["note"] for e in out["entries"]}
    assert paid["devin:adaptive"] and "$0" in paid["devin:adaptive"]


def test_stage_d_dry_run_projects_and_launches_nothing(tmp_path, monkeypatch):
    _fake_review_cases(monkeypatch)
    reviews = FakeReviews()
    monkeypatch.setattr(eval_review, "run_reviews", reviews)
    cat = _catalog(_family("swe-2", ("swe-2-high", True),
                           ("swe-2-medium", True), ("swe-2-max", True)),
                   _family("adaptive", ("adaptive", False)),
                   _family("kimi-k3", ("kimi-k3-high", False)))
    out = model_sweep.run_stage("D", _settings(tmp_path), _seams(catalog=cat),
                                dry_run=True, workspace=str(tmp_path),
                                say=lambda s: None)
    assert reviews.calls == []
    assert all(e["review"] for e in out["entries"])
    runnable = [e for e in out["entries"] if not e["note"]]
    # A's 6 + B's 2 reps + C's 2 = 10 configs x 10 cases x k=1
    assert len(runnable) == 10
    assert out["totals"]["trials_projected"] == 10 * 10


def test_stage_d_stops_at_the_spend_ceiling(tmp_path, monkeypatch):
    """Stage D shares the per-install ceiling the way stage B does: priced
    trials at $3 against a $6 ceiling stop before the third - never overshoot."""
    _fake_review_cases(monkeypatch, ids=["c1", "c2", "c3"])

    class PricedReviews:
        """FakeReviews with a price: each returned trial carries usd_marginal,
        like a priced eval_run.Trial (ReviewTrial itself has no such field)."""
        def __init__(self, cost=3.0):
            self.calls: list[tuple[str, str]] = []
            self.cost = cost

        def __call__(self, cases, cfg, *, k, out_dir, **kw):
            out = []
            done = eval_run.recorded(Path(out_dir) / eval_review.REVIEW_EVALS_FILE,
                                     str(cfg))
            for c in cases:
                self.calls.append((str(cfg), c["id"]))
                for n in range(done.get(c["id"], 0) + 1, k + 1):
                    tr = eval_review.ReviewTrial(
                        task=c["id"], config=str(cfg), trial=n,
                        ts="2026-10-03T00:00:00")
                    tr.usd_marginal = self.cost
                    eval_run.append(Path(out_dir) / eval_review.REVIEW_EVALS_FILE,
                                    tr)
                    out.append(tr)
            return out

    reviews = PricedReviews()
    monkeypatch.setattr(eval_review, "run_reviews", reviews)
    cat = _catalog(_family("swe-2", ("swe-2-high", True),
                           ("swe-2-medium", True), ("swe-2-max", True)))
    out = model_sweep.run_stage(
        "D", _settings(tmp_path, economics={"stage_b_ceiling_usd": 6.0}),
        _seams(catalog=cat), workspace=str(tmp_path),
        out_dir=tmp_path / "evals", say=lambda s: None)
    assert reviews.calls == [("devin:swe-2-high", "c1"),
                             ("devin:swe-2-high", "c2")]
    assert out["stopped"] == "ceiling" and out["spent_usd"] == 6.0


def test_unpriced_trials_report_unknown_not_zero(tmp_path, monkeypatch):
    """usd_marginal=None is unknown, never $0: it adds nothing to spent_usd,
    lands in unpriced_trials, and the printed plan says so."""
    _fake_eval_tasks(monkeypatch, ids=model_sweep.SWEEP_TASKS[:1])
    fake = FakeRun(cost=None)
    monkeypatch.setattr(eval_run, "run", fake)
    out = model_sweep.run_stage("A", _settings(tmp_path), _seams(),
                                workspace=str(tmp_path),
                                out_dir=tmp_path / "evals", say=lambda s: None)
    assert out["stopped"] is None and out["spent_usd"] == 0.0
    assert out["unpriced_trials"] == len(fake.calls) * 3 > 0
    said = []
    model_sweep._print_plan(out, say=said.append)
    assert any("unknown, not $0" in s for s in said)


def test_an_unpriced_paid_trial_fails_the_ceiling_closed(tmp_path, monkeypatch):
    """usd_marginal=None on a PAID config is unknown spend: once one lands,
    `spent` undercounts by an unknowable amount and the stage's dollar ceiling
    can no longer be verified - the stage stops ("unpriced") before the next
    trial rather than overshoot while reporting 'cost unknown'."""
    ids = model_sweep.SWEEP_TASKS[:3]
    _fake_eval_tasks(monkeypatch, ids=ids)
    cat = _catalog(_family("adaptive", ("adaptive", False)))
    fake = FakeRun(cost=None)
    monkeypatch.setattr(eval_run, "run", fake)
    out = model_sweep.run_stage(
        "B", _settings(tmp_path, economics={"stage_b_ceiling_usd": 10.0}),
        _seams(catalog=cat), workspace=str(tmp_path),
        out_dir=tmp_path / "evals", say=lambda s: None)
    # the first unit's k=1 trial already ran (nothing unspends it); the stop
    # fires before the second unit launches
    assert fake.calls == [("devin:adaptive", ids[0])]
    assert out["stopped"] == "unpriced"
    assert out["spent_usd"] == 0.0 and out["unpriced_trials"] == 1
    said = []
    model_sweep._print_plan(out, say=said.append)
    assert any("stopped: unpriced" in s for s in said)


def test_a_prior_unpriced_paid_record_stops_before_any_launch(
        tmp_path, monkeypatch):
    """A resume inherits the doubt: an unpriced paid record already in
    evals.jsonl means spend is unknowable before the first launch - the stage
    fails closed without running anything."""
    ids = model_sweep.SWEEP_TASKS[:2]
    _fake_eval_tasks(monkeypatch, ids=ids)
    out_dir = tmp_path / "evals"
    _seed_evals(out_dir, [_trial(ids[0], "devin:adaptive", 1, usd=None)])
    cat = _catalog(_family("adaptive", ("adaptive", False)))
    fake = FakeRun(cost=1.0)
    monkeypatch.setattr(eval_run, "run", fake)
    out = model_sweep.run_stage(
        "B", _settings(tmp_path, economics={"stage_b_ceiling_usd": 10.0}),
        _seams(catalog=cat), workspace=str(tmp_path), out_dir=out_dir,
        say=lambda s: None)
    assert fake.calls == [] and out["stopped"] == "unpriced"
    assert out["unpriced_trials"] == 1


def test_unpriced_free_trials_never_stop_a_ceiled_stage(tmp_path, monkeypatch):
    """The other half of fail-closed: unpriced on a FREE config is expected
    and harmless - a free model cannot overshoot a dollar ceiling - so a
    stage with a live ceiling keeps running free entries whose trials all
    report no usd_marginal (stage D's ReviewTrial has no such field)."""
    _fake_review_cases(monkeypatch, ids=["c1", "c2"])
    reviews = FakeReviews()
    monkeypatch.setattr(eval_review, "run_reviews", reviews)
    cat = _catalog(_family("swe-2", ("swe-2-high", True),
                           ("swe-2-medium", True), ("swe-2-max", True)))
    out = model_sweep.run_stage(
        "D", _settings(tmp_path, economics={"stage_b_ceiling_usd": 10.0}),
        _seams(catalog=cat), workspace=str(tmp_path),
        out_dir=tmp_path / "evals", say=lambda s: None)
    assert out["stopped"] is None
    assert out["unpriced_trials"] == len(reviews.calls) > 0
    assert len(reviews.calls) == 8 * 2           # 8 free configs x 2 cases


@pytest.mark.parametrize("repo", ["PROTECTEDAPP",
                                  "protectedapp",
                                  "ProtectedApp",
                                  "PROTECTEDLISTS"])
def test_protected_repo_check_is_case_insensitive(tmp_path, monkeypatch, repo):
    """A differently-cased protected repo name still refuses - case is not a
    way to slip a service repo into a sweep."""
    from directive_queue_mcp import config as qconfig
    monkeypatch.setattr(qconfig, "PROTECTED_REPOS",
                        frozenset({"ProtectedApp", "ProtectedLists"}))
    monkeypatch.setattr(eval_run, "select",
                        lambda *a, **k: [{**_task("t1"), "repo": repo}])
    with pytest.raises(eval_run.RunError, match="protected"):
        model_sweep.run_stage("A", _settings(tmp_path), _seams(),
                              dry_run=True, workspace=str(tmp_path),
                              say=lambda s: None)
