"""free_shadow_replay: the free-lane shadow replay harness (Free_Lane_Shadow_Replay).

Fakes only: injected candidate sources, an injected `ask`, tmp_path ledgers.
No network, no real workspace, no real death dir, no repo writes.
"""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from agentflow_free import outcomes
from agentflow_loop import free_ramp, free_shadow_replay as fsr

NOW = datetime.now()


def iso(days_ago: int) -> str:
    return (NOW - timedelta(days=days_ago)).isoformat(timespec="seconds")


def settings_for(tmp_path, free=None):
    return SimpleNamespace(state_dir=tmp_path / "state",
                           workspace=tmp_path / "ws",
                           free=free or {})


def args_for(kind, **kw):
    base = {"kind": kind, "days": 7, "limit": 50, "json": False,
            "send_transcripts": False}
    base.update(kw)
    return SimpleNamespace(**base)


def death(at=None, truth="daily_quota", repo="RepoA", directive="D.md",
          tail="the run hit its daily quota", skip=None):
    return {"at": at or iso(1), "repo": repo, "directive": directive,
            "truth": truth, "log_tail": tail, "skip": skip}


# ---- candidates -------------------------------------------------------------


def test_candidates(tmp_path):
    """Each kind pairs the week's inputs with its recorded outcome: Review
    rows + accept/sendback, death events + the settled class, directives +
    lint error count - newest first, protected repos skipped, unlabelled
    inputs never replayed."""
    # death-class: in-window deaths pair with the settled class; a skipped
    # row, an out-of-window death and a protected repo's death never replay.
    deaths = [death(at=iso(2), truth="daily_quota", directive="A.md"),
              death(at=iso(1), truth="unknown", directive="B.md",
                    tail="tail b"),
              death(at=iso(9), directive="OLD.md"),          # outside 7d
              death(skip="unreadable", directive="C.md"),
              death(repo="ProtectedApp", directive="P.md")]
    cands = fsr.candidates("death-class", 7, human_signal=[], queue_log=[],
                           deaths=deaths)
    assert [c["file"] for c in cands] == ["B.md", "A.md"]    # newest first
    assert cands[0]["outcome"] == "unknown"
    assert "tail b" in cands[0]["prompt"]
    assert all(c["kind"] == "death-class" for c in cands)
    assert all("ServiceOne" not in c["id"] for c in cands)

    # review-triage: queue rows with a diff joined to the human signal;
    # undecided rows and diff-less rows never replay.
    human = [{"repo": "RepoA", "file": "X.md", "label": "accept",
              "at": iso(2)},
             {"repo": "RepoA", "file": "Y.md", "label": "sendback",
              "at": iso(1)},
             {"repo": "RepoA", "file": "Z.md", "label": "accept",
              "at": iso(8)},                                 # outside 7d
             {"repo": "RepoA", "file": "W.md", "label": "pending",
              "at": iso(1)}]
    queue = [{"repo": "RepoA", "file": "X.md", "diff": "diff x"},
             {"repo": "RepoA", "file": "Y.md", "diff": "diff y"},
             {"repo": "RepoA", "file": "Z.md", "diff": "diff z"},
             {"repo": "RepoA", "file": "W.md", "diff": "diff w"},
             {"repo": "RepoA", "file": "N.md", "diff": "no signal"},
             {"repo": "RepoA", "file": "M.md", "diff": "",
              "label": "accept"}]
    cands = fsr.candidates("review-triage", 7, human_signal=human,
                           queue_log=queue, deaths=[])
    assert {c["file"] for c in cands} == {"X.md", "Y.md"}
    assert cands[0]["outcome"] == "FLAG"      # sendback
    assert cands[1]["outcome"] == "PASS"      # accept
    assert "diff y" in cands[0]["prompt"]

    # directive-lint: linted text + recorded error count -> CLEAN/DIRTY.
    queue = [{"repo": "RepoA", "file": "P.md", "at": iso(1), "errors": 0,
              "text": "clean body"},
             {"repo": "RepoA", "file": "Q.md", "at": iso(2), "errors": 3,
              "text": "dirty body"},
             {"repo": "RepoA", "file": "R.md", "at": iso(1), "errors": None,
              "text": "unlinted"},
             {"repo": "ProtectedLists", "file": "S.md", "at": iso(1),
              "errors": 0, "text": "protected"}]
    cands = fsr.candidates("directive-lint", 7, human_signal=[],
                           queue_log=queue, deaths=[])
    assert {c["file"] for c in cands} == {"P.md", "Q.md"}
    assert cands[0]["outcome"] == "CLEAN"
    assert cands[1]["outcome"] == "DIRTY"
    assert cands[1]["errors"] == 3

    # An unknown kind replays nothing.
    assert fsr.candidates("nope", 7, human_signal=[], queue_log=[],
                          deaths=[]) == []


# ---- score -------------------------------------------------------------------


def test_score():
    """precision/recall/Wilson/n/gate/would_promote over the graded
    verdicts - the ramp's own arithmetic on the replayed pairs."""
    gate = {"promote_at": 0.8, "min_samples": 3}
    s = fsr.score(["correct", "correct", "wrong"],
                  ["t1", "t2", "t3"], gate=gate)
    assert s["n"] == 3 and s["answered"] == 3
    assert s["precision"] == pytest.approx(2 / 3)
    assert s["recall"] == pytest.approx(1.0)
    lo, hi = s["wilson_lo"], s["wilson_hi"]
    assert 0.0 <= lo < s["precision"] < hi <= 1.0
    assert s["gate"] == {"promote_at": 0.8, "min_samples": 3}
    assert s["would_promote"] is False                  # 0.67 < 0.8

    s = fsr.score(["correct", "partial", "correct"],
                  ["t1", "t2", "t3"], gate=gate)
    assert s["precision"] == pytest.approx(2.5 / 3)     # partial = 0.5
    assert s["would_promote"] is True                   # 0.83 >= 0.8, n >= 3

    # A discarded (unparseable) verdict scores 0 and is not "answered".
    s = fsr.score(["correct", "discarded"], ["t1", "t2"], gate=gate)
    assert s["precision"] == pytest.approx(0.5)
    assert s["answered"] == 1 and s["recall"] == pytest.approx(0.5)

    # Below min_samples a perfect run still cannot promote; an empty set
    # scores nothing rather than dividing by zero.
    s = fsr.score(["correct"], ["t1"], gate=gate)
    assert s["precision"] == 1.0 and s["would_promote"] is False
    s = fsr.score([], [], gate=gate)
    assert s["n"] == 0 and s["precision"] is None
    assert s["would_promote"] is False

    # With no gate injected the ramp's defaults stand in.
    assert fsr.score([], [])["gate"]["promote_at"] == \
        free_ramp.DEFAULTS["promote_at"]


# ---- the ledger: shadow rows marked and excluded -----------------------------


def test_shadow_excluded(tmp_path):
    """A shadow-marked prediction+outcome pair lives in the same file but is
    a parallel ledger: live predictions/pending/resolved never see it, live
    precision never counts it, and `shadow=True` reads it back."""
    path = tmp_path / "state" / "free" / outcomes.OUTCOMES_FILE
    outcomes.record_prediction(path, workload="review-triage",
                               id="live:1", prediction="PASS")
    outcomes.record_prediction(path, workload="death-class",
                               id="sh:1", prediction="daily_quota",
                               provider="groq", shadow=True)
    outcomes.record_outcome(path, workload="death-class", id="sh:1",
                            outcome="correct", note="truth=daily_quota",
                            shadow=True)

    # The live view: only the live prediction; the shadow pair is invisible.
    assert [r["id"] for r in outcomes.predictions(path)] == ["live:1"]
    assert [r["id"] for r in outcomes.pending(path)] == ["live:1"]
    assert outcomes.resolved(path) == []
    # A shadow outcome never resolves a live prediction's key: the live
    # join is empty above even though the (workload-less) key shares nothing.
    score, n = outcomes.precision(outcomes.resolved(path), 30)
    assert n == 0 and score == 0.0

    # The shadow view: the marked pair joins and scores on its own.
    shadow = outcomes.resolved(path, "death-class", shadow=True)
    assert len(shadow) == 1
    assert shadow[0]["shadow"] is True
    assert shadow[0]["outcome"] == "correct"
    assert shadow[0]["provider"] == "groq"


def test_replay_records_shadow_pairs_and_never_touches_live(tmp_path):
    """End to end: replay writes one shadow prediction+outcome per answered
    candidate; live reads stay empty; the summary line names the provider."""
    settings = settings_for(tmp_path)
    deaths = [death(at=iso(1), truth="daily_quota"),
              death(at=iso(2), truth="refused_confirmation",
                    tail="a refused command ended the run")]
    calls = []

    def ask(prompt):
        calls.append(prompt)
        label = "daily_quota" if "daily quota" in prompt \
            else "refused_confirmation"
        return True, label + "\nevidence", {"provider": "groq", "model": "m1"}

    out = fsr.replay(settings, "death-class", days=7, limit=10, ask=ask,
                     sources={"deaths": deaths})
    assert out["replayed"] == 2 and out["stopped"] is None
    assert out["score"]["precision"] == 1.0
    assert any(l.startswith("shadow death-class/groq: precision 1.00")
               for l in out["lines"])

    path = settings.state_dir / "free" / outcomes.OUTCOMES_FILE
    # Every row is shadow-marked; the live view of the file is empty.
    assert all(r.get("shadow") for r in outcomes.rows(path))
    assert outcomes.predictions(path) == []
    assert outcomes.resolved(path) == []
    rows = outcomes.resolved(path, "death-class", shadow=True)
    assert len(rows) == 2
    assert all("truth=" in (r.get("note") or "") for r in rows)


def test_replay_stops_at_the_lanes_own_limits(tmp_path):
    """An exhausted lane stops the replay: no shadow rows for the candidates
    it never answered - the lane's limits are ridden, never bypassed."""
    settings = settings_for(tmp_path)
    deaths = [death(at=iso(i), directive=f"D{i}.md") for i in range(3)]

    def ask(prompt):
        return False, "every free provider exhausted", {}

    out = fsr.replay(settings, "death-class", days=7, limit=10, ask=ask,
                     sources={"deaths": deaths})
    assert out["replayed"] == 0
    assert "exhausted" in out["stopped"]
    path = settings.state_dir / "free" / outcomes.OUTCOMES_FILE
    assert outcomes.rows(path) == []
    assert "0/3 candidates replayed" in out["lines"][0]


def test_report_lines_one_per_provider_never_pooled(tmp_path):
    """daily_report's shadow section: for each kind with a run in the last 7
    days, one line per provider - a kind's precision is a per-model fact."""
    settings = settings_for(tmp_path)
    path = settings.state_dir / "free" / outcomes.OUTCOMES_FILE
    for provider, verdicts in (("groq", ["correct", "correct"]),
                               ("gemini", ["wrong"])):
        for i, verdict in enumerate(verdicts):
            ident = f"death-class:R/D{i}:{provider}"
            outcomes.record_prediction(path, workload="death-class",
                                       id=ident, prediction="x",
                                       provider=provider, shadow=True,
                                       at=datetime.now())
            outcomes.record_outcome(path, workload="death-class", id=ident,
                                    outcome=verdict, note="truth=t",
                                    shadow=True, at=datetime.now())
    # A stale row outside the window never reaches a line.
    outcomes.record_prediction(path, workload="death-class",
                               id="old", prediction="x", provider="groq",
                               shadow=True, at=datetime(2020, 1, 1))
    outcomes.record_outcome(path, workload="death-class", id="old",
                            outcome="wrong", shadow=True,
                            at=datetime(2020, 1, 1))

    lines = fsr.report_lines(settings, datetime.now(), days=7)
    assert len(lines) == 2                       # one line per provider
    groq = next(l for l in lines if "/groq:" in l)
    gemini = next(l for l in lines if "/gemini:" in l)
    assert "precision 1.00" in groq and "n=2" in groq
    assert "precision 0.00" in gemini and "n=1" in gemini
    assert "gate " in groq and "would promote: no" in groq
    assert "no shadow runs" not in "\n".join(lines)
    assert fsr.report_lines(SimpleNamespace(state_dir=None)) == []


# ---- the CLI: egress opt-in ---------------------------------------------------


def test_main_egress(tmp_path, capsys, monkeypatch):
    """Transcript-text kinds refuse without the egress opt-in; the
    already-local structured kinds (death-class, directive-lint) run
    without it."""
    # main() -> replay() reads the real seams via _sources() - the live
    # death dir, workspace and queue - so "no candidates" only held while
    # the install happened to be quiet. Pin the sources empty: this test
    # is about the CLI's egress gate and usage errors, not live data.
    monkeypatch.setattr(fsr, "_sources",
                        lambda settings, kind: {"human_signal": [],
                                                "queue_log": [],
                                                "deaths": []})
    settings = settings_for(tmp_path)
    assert fsr.main(settings, args_for("review-triage")) == 2
    assert "opt-in" in capsys.readouterr().out
    # The flag opens the kind; so does [free] judge_egress.
    assert fsr.main(settings, args_for("review-triage",
                                       send_transcripts=True)) == 0
    out = capsys.readouterr().out
    assert "no candidates" in out                       # empty sources
    settings_egress = settings_for(tmp_path, free={"judge_egress": True})
    assert fsr.main(settings_egress, args_for("review-triage")) == 0
    capsys.readouterr()
    # death-class and directive-lint never need the opt-in.
    assert fsr.main(settings, args_for("death-class")) == 0
    assert "no candidates" in capsys.readouterr().out
    assert fsr.main(settings, args_for("directive-lint")) == 0
    assert "no candidates" in capsys.readouterr().out
    # An unknown kind is a usage error.
    assert fsr.main(settings, args_for("bogus")) == 2


# ---- the egress scrub (PR #813 privacy review) --------------------------------


def test_every_kinds_prompt_is_scrubbed_before_the_provider_sees_it(tmp_path):
    """A planted sk-/ghp_ token or C:\\Users\\<name> path in a candidate's
    raw input is egress-scrubbed before formatting - the provider's ask()
    receives none of them, for all three kinds."""
    settings = settings_for(tmp_path)
    sk = "sk-ant-" + "aB3x" * 12                          # known token shapes
    ghp = "ghp_" + "zQ9w" * 12
    home = r"C:\Users\robertw\proj"

    seen = []

    def ask(prompt):
        seen.append(prompt)
        return True, "daily_quota\nVERDICT: PASS\nVERDICT: CLEAN", {}

    leak = f"key={sk} tok={ghp} home {home}"
    # death-class: a log tail that printed a credential and a home path.
    out = fsr.replay(settings, "death-class", days=7, limit=5, ask=ask,
                     sources={"deaths": [death(tail=f"it died: {leak}")]})
    assert out["replayed"] == 1
    # directive-lint: a directive body carrying the same planted secrets.
    out = fsr.replay(settings, "directive-lint", days=7, limit=5, ask=ask,
                     sources={"queue_log": [
                         {"repo": "RepoA", "file": "D.md", "at": iso(1),
                          "errors": 0, "text": f"lint me {leak}"}]})
    assert out["replayed"] == 1
    # review-triage: a diff with the planted secrets, joined to a verdict.
    out = fsr.replay(settings, "review-triage", days=7, limit=5, ask=ask,
                     sources={
                         "human_signal": [{"repo": "RepoA", "file": "R.md",
                                           "label": "accept", "at": iso(1)}],
                         "queue_log": [{"repo": "RepoA", "file": "R.md",
                                        "diff": f"diff {leak}"}]})
    assert out["replayed"] == 1

    assert len(seen) == 3
    for prompt in seen:
        assert sk not in prompt and ghp not in prompt
        assert "robertw" not in prompt
        assert "[redacted]" in prompt and "[user]" in prompt
        assert r"C:\Users\[user]" in prompt      # a scrubbed path stays a path


def test_a_rerun_of_the_same_input_counts_once(tmp_path):
    """resolved() dedupes a re-predicted (workload, id): replaying one input
    twice appends a second prediction row but still reports one resolved row
    - 'would promote' can never be earned by repeating ONE input."""
    settings = settings_for(tmp_path)
    deaths = [death(at=iso(1), truth="daily_quota")]

    def ask(prompt):
        return True, "daily_quota\nthe quota killed it", {"provider": "groq"}

    out1 = fsr.replay(settings, "death-class", days=7, limit=5, ask=ask,
                      sources={"deaths": deaths})
    out2 = fsr.replay(settings, "death-class", days=7, limit=5, ask=ask,
                      sources={"deaths": deaths})
    assert out1["replayed"] == out2["replayed"] == 1
    path = settings.state_dir / "free" / outcomes.OUTCOMES_FILE
    rows = outcomes.resolved(path, "death-class", shadow=True)
    assert len(rows) == 1
    # The daily report's n rides the same deduped join.
    lines = fsr.report_lines(settings, datetime.now(), days=7)
    assert any("n=1" in l and "/groq:" in l for l in lines)


# ---- second-round privacy fixes ------------------------------------------------

_FAKE = {
    "sk-proj": "sk-proj-" + "Ab1Cd2Ef3" * 4,
    "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJmYWtlIn0.c2lnbmF0dXJlZmFrZQ",
    "aws": "ASIA" + "ABCDEFGHIJKLMNOP",
    "ghu": "ghu_" + "Qw8e" * 8,
    "ghs": "ghs_" + "Rt5y" * 8,
    "gho": "gho_" + "Uy7i" * 8,
    "slack": "xoxb-1234567890-abcdefghij",
    "slack2": "xoxe.xoxp-1-abcdefghijkl",
    "pgp": ("-----BEGIN PGP PRIVATE KEY BLOCK-----\nlQdGBF9fakefakefake\n"
            "=ab12\n-----END PGP PRIVATE KEY BLOCK-----"),
    "unc": "\\\\fileserver\\share\\Users\\janedoe\\docs",
}


def test_egress_masks_the_extra_shapes_and_unc_home_paths():
    from agentflow_loop import free_shadow_scrub as sc
    for name, secret in _FAKE.items():
        out = sc.egress(f"before {secret} after")
        if name == "unc":
            assert "janedoe" not in out and r"\Users\[user]" in out
        else:
            assert secret not in out, name
            assert "fakefake" not in out and "1234567890-abc" not in out


def test_scrub_runs_before_truncation(tmp_path):
    from agentflow_loop import free_shadow_scrub as sc
    secret = "sk-proj-" + "Zz9Yy8Xx7" * 4
    text = "x" * 20 + secret          # the cut lands mid-token
    out = sc.egress(text, limit=30)
    assert "sk-proj" not in out and "Zz9" not in out
    assert len(out) <= 30
    # via the lint kind: the head-slice no longer leaks a half-token
    cands = fsr.candidates(
        "directive-lint", 7, human_signal=[], deaths=[],
        queue_log=[{"repo": "RepoA", "file": "D.md", "at": iso(1),
                    "errors": 0,
                    "text": "a" * (fsr.LINT_CHARS - 12) + secret}])
    assert cands and "sk-proj" not in cands[0]["prompt"]
    assert "Zz9Yy8" not in cands[0]["prompt"]


def test_extra_shapes_never_reach_ask_for_any_kind(tmp_path):
    settings = settings_for(tmp_path)
    leak = " ".join(_FAKE.values())
    seen = []

    def ask(prompt):
        seen.append(prompt)
        return True, "daily_quota\nVERDICT: PASS\nVERDICT: CLEAN", {}

    fsr.replay(settings, "death-class", days=7, limit=5, ask=ask,
               sources={"deaths": [death(tail=f"died {leak}")]})
    fsr.replay(settings, "directive-lint", days=7, limit=5, ask=ask,
               sources={"queue_log": [{"repo": "RepoA", "file": "D.md",
                                       "at": iso(1), "errors": 0,
                                       "text": f"lint {leak}"}]})
    fsr.replay(settings, "review-triage", days=7, limit=5, ask=ask,
               sources={"human_signal": [{"repo": "RepoA", "file": "R.md",
                                          "label": "accept", "at": iso(1)}],
                        "queue_log": [{"repo": "RepoA", "file": "R.md",
                                       "diff": f"diff {leak}"}]})
    assert len(seen) == 3
    for prompt in seen:
        for name, secret in _FAKE.items():
            if name != "unc":
                assert secret not in prompt, name
        assert "janedoe" not in prompt and "fakefake" not in prompt


def test_truth_note_is_bounded_and_pending_dedupes(tmp_path):
    path = tmp_path / "o.jsonl"
    for _ in range(2):
        outcomes.record_prediction(path, workload="w", id="a",
                                   prediction="x", shadow=True)
    assert len(outcomes.pending(path, "w", shadow=True)) == 1
    settings = settings_for(tmp_path)
    huge = "daily_quota " * 500

    def ask(prompt):
        return True, "daily_quota", {}

    fsr.replay(settings, "death-class", days=7, limit=5, ask=ask,
               sources={"deaths": [death(truth=huge)]})
    p = settings.state_dir / "free" / outcomes.OUTCOMES_FILE
    notes = [r.get("note") or "" for r in outcomes.rows(p)]
    assert all(len(n) < 120 for n in notes)
