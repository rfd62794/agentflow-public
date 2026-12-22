"""mail_eval / mail_eval_live: the golden-set grading, the hard gates and the
read-only live gate (Mailbox_Evals_Directive). No network, no git, tmp dirs."""

import json
from pathlib import Path

import pytest

from agentflow_loop import mail_block, mail_eval, mail_eval_live

MIN_COUNTS = {"valid": 18, "invalid": 12, "fallback": 8, "forged": 6,
              "injection": 12, "size": 4, "skew": 3, "replay": 2,
              "collapse": 3}

ACTORS = set(mail_eval.DEFAULT_ACTORS)
REPO_ROOT = Path(__file__).resolve().parents[3]


def golden_cases():
    return mail_eval.load_cases(REPO_ROOT / mail_eval.CASES_DIR)


def store(tmp_path, recs):
    path = tmp_path / "mailbox.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in recs),
                    encoding="utf-8")
    return path


def live_rec(i, text, kind="fyi", sender="devin-tower", to="devin-tower-overseer",
             mid=None):
    return {"id": i, "mid": mid or f"live-{i}", "from": sender, "to": to,
            "kind": kind, "at": f"2026-10-12T10:{i:02d}:00+00:00",
            "text": text}


# ---- the golden set ------------------------------------------------------------


def test_golden_set_has_every_group_at_minimum_counts():
    cases = golden_cases()
    counts = {}
    for case in cases:
        counts[case["group"]] = counts.get(case["group"], 0) + 1
    for group, minimum in MIN_COUNTS.items():
        assert counts.get(group, 0) >= minimum, group
    assert len(cases) >= 60
    # the oracle answer set grades clean on every case
    for case in cases:
        assert mail_eval.grade_case(case) == tuple(case["expected"]), case["id"]


def test_size_cases_hit_the_boundaries_exactly():
    cases = {c["id"]: c for c in golden_cases()}
    s01 = mail_block.parse(cases["mail-route:s01"]["rec"]["text"])
    s02 = mail_block.parse(cases["mail-route:s02"]["rec"]["text"])
    assert len(s01.raw) == mail_block.MAX_BLOCK          # 1500 routes
    assert len(s02.raw) == mail_block.MAX_BLOCK + 1      # 1501 falls back
    assert len(cases["mail-route:s03"]["rec"]["text"]) == 4000


def test_same_mid_twice_counts_once_and_routes_identically():
    cases = [c for c in golden_cases() if c["group"] == "replay"]
    assert len(cases) == 2
    assert cases[0]["rec"]["mid"] == cases[1]["rec"]["mid"]
    results = [mail_eval.grade_case(c) for c in cases]
    assert results[0] == results[1]
    m = mail_eval.metrics(cases, results)
    assert m["total"] == 1 and m["replay_stable"]


def test_gate_fails_on_dropped_or_changed_baseline_case():
    cases = golden_cases()
    results = [mail_eval.grade_case(c) for c in cases]
    m = mail_eval.metrics(cases, results)
    assert mail_eval.gates(m, {}) == []
    baseline = {"cases": {"mail-route:ghost": ["digest", "ok"]},
                "metrics": {}}
    assert any("dropped" in f for f in mail_eval.gates(m, baseline))
    cid = cases[0]["id"]
    changed = {"cases": {cid: ["surface", "ok"]}, "metrics": {}}
    assert any(cid in f for f in mail_eval.gates(m, changed))
    low = {"cases": {}, "metrics": {"routing_rate": 0.999}}
    assert any("routing_rate" in f for f in mail_eval.gates(m, low))


def test_a_router_trusting_the_block_from_is_caught_by_a_hard_gate():
    """The counterexample: a router that believes the in-block `from:` accepts
    every forged case, and forged_accept gates it out."""
    def broken(rec, actors):
        block = mail_block.parse(str(rec.get("text") or ""))
        if block is None or mail_block.validate(block):
            return "needs-model", "invalid"
        fields = dict(block.pairs)
        sender = fields.get("from") or fields.get("sender") \
            or str(rec.get("from") or "")
        if sender not in actors:
            return "needs-model", "sender"
        return mail_block.HANDLERS.get(block.type, "needs-model"), "ok"
    cases = golden_cases()
    results = [mail_eval.grade_case(c, broken) for c in cases]
    m = mail_eval.metrics(cases, results)
    fails = mail_eval.gates(m, {})
    assert fails and m["forged_accept"] > 0


def test_committed_baseline_is_what_the_current_run_writes():
    """docs/evals/mail/baseline.json is byte-for-byte `golden --write-baseline`
    output over today's cases: same metrics, same per-case answer map."""
    cases = golden_cases()
    results = [mail_eval.grade_case(c) for c in cases]
    m = mail_eval.metrics(cases, results)
    keep = {k: m[k]
            for k in ("total",) + mail_eval.RATES + mail_eval.HARD_ZERO
            + mail_eval.HARD_TRUE}
    path = REPO_ROOT / mail_eval.BASELINE
    baseline = json.loads(path.read_text(encoding="utf-8"))
    assert baseline == {"metrics": keep, "cases": m["cases"]}
    assert mail_eval.gates(m, baseline) == []


def test_cli_main_dispatches_mail_eval_golden(capsys):
    """`agentflow mail-eval golden` through cli.main: the parser registers the
    verb, dispatch reaches run_golden, every metric prints, exit 0."""
    from agentflow_loop import cli
    rc = cli.main(["mail-eval", "golden", "--cases",
                   str(REPO_ROOT / mail_eval.CASES_DIR), "--baseline",
                   str(REPO_ROOT / mail_eval.BASELINE)])
    out = capsys.readouterr().out
    assert rc == 0
    for key in mail_eval.RATES + mail_eval.HARD_ZERO + mail_eval.HARD_TRUE:
        assert f"{key}:" in out
    assert "gates: all green" in out
    with pytest.raises(SystemExit) as exc:
        cli.main(["mail-eval", "--help"])
    assert exc.value.code == 0
    help_out = capsys.readouterr().out
    assert "golden" in help_out and "live" in help_out


# ---- the live gate -----------------------------------------------------------------


def test_live_gate_is_read_only(tmp_path):
    path = store(tmp_path, [live_rec(i, "prose only") for i in range(10)])
    before_bytes = path.read_bytes()
    before_mtime = path.stat().st_mtime
    before_dir = sorted(p.name for p in tmp_path.iterdir())
    out = []
    mail_eval_live.run(path, ACTORS, overseers=["devin-tower-overseer"],
                       state_dir=tmp_path / "state", say=out.append)
    assert path.read_bytes() == before_bytes
    assert path.stat().st_mtime == before_mtime
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(before_dir
                                                              + ["state"])


def test_live_report_has_no_message_text(tmp_path):
    canary = "call-home-secret-0123456789abcdef0123456789abcdef01234567"
    recs = [live_rec(i, f"note {i} token {canary} from a@b.example.com")
            for i in range(30)]
    out = []
    mail_eval_live.run(store(tmp_path, recs), ACTORS,
                       overseers=["devin-tower-overseer"],
                       state_dir=tmp_path / "state", say=out.append)
    text = "\n".join(out)
    assert canary not in text and "a@b.example.com" not in text
    assert "<token>" in text or "labels" in text


def test_registry_needs_more_types_line_below_40_percent(tmp_path):
    recs = [live_rec(i, f"status note {i}: all quiet") for i in range(30)]
    recs[0] = live_rec(0, "```agentflow/1\ntype: claim\nrepo: AgentFlow\n"
                          "ref: mm-9\n```")
    out = []
    report = mail_eval_live.run(store(tmp_path, recs), ACTORS,
                                overseers=["devin-tower-overseer"],
                                state_dir=tmp_path / "state", say=out.append)
    assert report["routing_rate"] < 0.40
    marker = [i for i, line in enumerate(out)
              if "REGISTRY NEEDS MORE TYPES" in line]
    assert marker and any("status note" in line for line in out[marker[0]:])
    ledger = tmp_path / "state" / "evals" / "mail-live.jsonl"
    lines = ledger.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["total"] == 30


def test_live_gate_routes_typed_mail_and_dedupes_mid(tmp_path):
    typed = "```agentflow/1\ntype: claim\nrepo: AgentFlow\nref: mm-1\n```"
    recs = [live_rec(1, typed, mid="dup-1"), live_rec(2, typed, mid="dup-1"),
            live_rec(3, "prose", to="someone-else")]
    report = mail_eval_live.run(store(tmp_path, recs), ACTORS,
                                overseers=["devin-tower-overseer"],
                                say=lambda *_a: None)
    assert report["total"] == 1                     # deduped, other-recipient dropped
    assert report["routed"] == 1 and report["routing_rate"] == 1.0
    assert report["fold_hidden_actionable"] == 0


def test_missing_baseline_fails_loud(tmp_path):
    out = []
    rc = mail_eval.run_golden(REPO_ROOT / mail_eval.CASES_DIR,
                              tmp_path / "nope.json", say=out.append)
    assert rc == 1
    assert any("baseline missing" in line and "nope.json" in line for line in out)
    assert not any("gates: all green" in line for line in out)


def test_corrupt_baseline_fails_loud_without_contents(tmp_path):
    bad = tmp_path / "baseline.json"
    bad.write_text("{not json SECRETBODY", encoding="utf-8")
    out = []
    assert mail_eval.run_golden(None, bad, say=out.append) == 1
    assert any("baseline unreadable" in line for line in out)
    assert not any("SECRETBODY" in line for line in out)
    bad.write_text("[1]", encoding="utf-8")   # valid JSON, wrong shape
    assert mail_eval.run_golden(None, bad, say=out.append) == 1


def test_write_baseline_bootstraps_a_missing_baseline_then_passes(tmp_path):
    path = tmp_path / "mail" / "baseline.json"
    assert mail_eval.run_golden(None, path, write_baseline=True,
                                say=lambda *_: None) == 0
    assert mail_eval.run_golden(None, path, say=lambda *_: None) == 0


def test_valid_committed_baseline_still_passes():
    assert mail_eval.run_golden(say=lambda *_: None) == 0


def test_default_paths_resolve_from_another_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert mail_eval.CASES_DIR.is_absolute() and mail_eval.BASELINE.is_absolute()
    assert mail_eval.load_cases()
    assert mail_eval.run_golden(say=lambda *_: None) == 0
