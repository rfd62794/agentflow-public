"""Eval judge: binary-verdict parsing, the labelled-Review join, Cohen's
kappa, and the calibration report - the model call itself is always faked."""

import json

from types import SimpleNamespace

from agentflow_loop import eval_judge as ej
from agentflow_loop import scorecard


def attempt(repo="AgentFlow", directive="D.md", accepted=True,
            started="2026-10-01 10:00", agent="devin", agent_id=""):
    a = scorecard.Attempt(repo=repo, directive=directive, agent=agent,
                          install="personal-laptop", model="m", agent_type="-",
                          started=started, outcome="review", accepted=accepted,
                          agent_id=agent_id)
    return a


def ask_always(text):
    return True, "VERDICT: accept\nSCOPE: kept\nEVIDENCE: clean diff", \
        {"model": "gemini/test"}


def ask_sendback(text):
    return True, "VERDICT: sendback\nSCOPE: crept\nEVIDENCE: wandered", \
        {"model": "gemini/test"}


def test_parse_field_and_evidence():
    text = "VERDICT: accept\nSCOPE: crept\nEVIDENCE: went past the ask\n"
    assert ej._parse_field(text, "verdict", ej.VERDICTS) == "accept"
    assert ej._parse_field(text, "scope", ej.SCOPES) == "crept"
    assert ej._evidence(text) == "went past the ask"
    assert ej._parse_field("no verdict here", "verdict", ej.VERDICTS) == ""
    # a verdict the parser does not know is not one
    assert ej._parse_field("VERDICT: maybe", "verdict", ej.VERDICTS) == ""


def test_judge_one_folds_failures_into_verdicts():
    out = ej.judge_one(ask_always, "p")
    assert out["verdict"] == "accept" and out["scope"] == "kept"
    assert out["model"] == "gemini/test"
    out = ej.judge_one(lambda p: (False, "HTTP 429", {"model": "m"}), "p")
    assert out["verdict"] == "error" and "429" in out["evidence"]
    out = ej.judge_one(lambda p: (True, "prose, no fields", {}), "p")
    assert out["verdict"] == "unparseable"


def test_labelled_items_only_take_decided_reviews():
    items = ej.labelled_items(
        [attempt(accepted=True), attempt(accepted=False),
         attempt(accepted=None)])
    assert len(items) == 2
    labels = {i["label"] for i in items}
    assert labels == {"accept", "sendback"}


def test_attach_logs_nearest_run_and_skips(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    old = logs / "old.log"
    new = logs / "new.log"
    old.write_text("old run", encoding="utf-8")
    new.write_text("new run transcript", encoding="utf-8")
    runs = logs / "runs.jsonl"
    runs.write_text("\n".join([
        json.dumps({"repo": "AgentFlow", "file": "D.md",
                    "started": "2026-09-30T09:00:00", "log": str(old)}),
        json.dumps({"repo": "AgentFlow", "file": "D.md",
                    "started": "2026-10-01T10:01:00", "log": str(new)}),
    ]) + "\n", encoding="utf-8")
    items = ej.labelled_items(
        [attempt(started="2026-10-01 10:00"),
         attempt(repo="Protected", directive="X.md", accepted=True),
         attempt(directive="NoRun.md", accepted=False)])
    items = ej.attach_logs(items, logs, tmp_path,
                           protected=frozenset({"Protected"}))
    by_directive = {i["directive"]: i for i in items}
    assert by_directive["D.md"]["log_tail"] == "new run transcript"
    assert by_directive["X.md"]["skip"] == "protected-skipped"
    assert by_directive["NoRun.md"]["skip"] == "no-run-record"


def _runs_file(logs, records):
    (logs / "runs.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def test_exact_join_beats_time(tmp_path):
    """An attempt carrying the dispatch note's agent_id joins ITS run even
    when another run on the same directive stamps nearer - the key beats the
    clock (the bug the time join had: two close attempts got each other's
    transcripts)."""
    logs = tmp_path / "logs"
    logs.mkdir()
    near = logs / "near.log"
    mine = logs / "mine.log"
    near.write_text("the nearer run's transcript", encoding="utf-8")
    mine.write_text("my own run's transcript", encoding="utf-8")
    _runs_file(logs, [
        {"repo": "AgentFlow", "file": "D.md", "agent_id": "01NEAR",
         "started": "2026-10-01T10:00:30", "log": str(near)},
        {"repo": "AgentFlow", "file": "D.md", "agent_id": "01MINE",
         "started": "2026-10-01T10:30:00", "log": str(mine)},
    ])
    items = ej.attach_logs(
        ej.labelled_items([attempt(agent_id="01MINE")]), logs, tmp_path)
    assert items[0]["log_tail"] == "my own run's transcript"
    assert items[0]["join"] == "exact"


def test_time_join_fallback_marked(tmp_path):
    """A pre-key attempt - no agent_id on the note - still joins the nearest
    run by time, and the row says the join was by time. A keyed attempt with
    no matching record joins nothing rather than a neighbour's log."""
    logs = tmp_path / "logs"
    logs.mkdir()
    old = logs / "old.log"
    new = logs / "new.log"
    old.write_text("old run", encoding="utf-8")
    new.write_text("new run transcript", encoding="utf-8")
    _runs_file(logs, [
        {"repo": "AgentFlow", "file": "D.md",
         "started": "2026-09-30T09:00:00", "log": str(old)},
        {"repo": "AgentFlow", "file": "D.md", "agent_id": "01OTHER",
         "started": "2026-10-01T10:01:00", "log": str(new)},
    ])
    items = ej.attach_logs(ej.labelled_items([attempt()]), logs, tmp_path)
    assert items[0]["log_tail"] == "new run transcript"
    assert items[0]["join"] == "time"
    # a keyed attempt whose id no record carries never falls back to the clock
    items = ej.attach_logs(
        ej.labelled_items([attempt(agent_id="01GONE")]), logs, tmp_path)
    assert items[0]["skip"] == "no-run-record"
    assert "join" not in items[0]


def test_report_join_and_truncation_lines(tmp_path):
    """The calibration report counts how the scored items were joined and how
    much transcript the tail cut away: a short log joins exact and whole, a
    long one joins by time and reports its truncation plus the median
    length."""
    logs = tmp_path / "logs"
    logs.mkdir()
    short = logs / "short.log"
    long_ = logs / "long.log"
    short.write_text("s" * 100, encoding="utf-8")
    long_.write_text("l" * (ej.LOG_TAIL_CHARS + 2000), encoding="utf-8")
    _runs_file(logs, [
        {"repo": "AgentFlow", "file": "A.md", "agent_id": "01A",
         "started": "2026-10-01T10:00:00", "log": str(short)},
        {"repo": "AgentFlow", "file": "B.md",
         "started": "2026-10-01T11:00:00", "log": str(long_)},
    ])
    items = ej.attach_logs(ej.labelled_items([
        attempt(directive="A.md", agent_id="01A"),
        attempt(directive="B.md", started="2026-10-01 11:00"),
    ]), logs, tmp_path)
    by_directive = {i["directive"]: i for i in items}
    a, b = by_directive["A.md"], by_directive["B.md"]
    assert a["join"] == "exact" and not a["tail_truncated"]
    assert a["log_chars"] == 100 and a["log_tail"] == "s" * 100
    assert b["join"] == "time" and b["tail_truncated"]
    assert b["log_chars"] == ej.LOG_TAIL_CHARS + 2000
    assert len(b["log_tail"]) == ej.LOG_TAIL_CHARS
    report = ej.calibrate(items, ask_always)
    report["date"] = "2026-10-10"
    text = ej.render_calibration(report)
    assert "exact joins 1 / time joins 1" in text
    assert "tail truncated on 1 of 2 scored " \
        "(median log length 4050 chars)" in text
    assert "label | join | judge" in text        # the Rows table's new column
    assert "| A.md | accept | exact | accept |" in text


def test_cohen_kappa_known_answers():
    # perfect agreement -> 1.0; chance-level -> ~0; undefined marginals -> None
    assert ej.cohen_kappa(["a", "b", "a"], ["a", "b", "a"]) == 1.0
    truth = ["a"] * 50 + ["b"] * 50
    given = ["a"] * 25 + ["b"] * 25 + ["a"] * 25 + ["b"] * 25
    assert abs(ej.cohen_kappa(truth, given)) < 1e-9      # marginals = chance
    assert ej.cohen_kappa(["a", "a"], ["a", "a"]) is None  # one-sided: undefined
    assert ej.cohen_kappa([], []) is None


def test_calibrate_scores_and_confuses(tmp_path):
    items = [
        {"repo": "R", "directive": "a.md", "label": "accept",
         "log_tail": "t", "directive_head": "h", "skip": None},
        {"repo": "R", "directive": "b.md", "label": "sendback",
         "log_tail": "t", "directive_head": "h", "skip": None},
        {"repo": "R", "directive": "c.md", "label": "sendback",
         "log_tail": "t", "directive_head": "h", "skip": None},
        {"repo": "P", "directive": "d.md", "label": "accept",
         "log_tail": "", "directive_head": "", "skip": "protected-skipped"},
    ]
    calls = []
    def ask(prompt):
        calls.append(prompt)
        # judge agrees on a.md and c.md, disagrees on b.md
        return ask_sendback(prompt) if "b.md" in prompt else ask_always(prompt)
    report = ej.calibrate(items, ask)
    assert report["scored"] == 3 and report["skipped"] == 1
    assert report["matches"] == 2
    assert report["confusion"]["sendback"]["sendback"] == 1
    assert report["confusion"]["sendback"]["accept"] == 1
    assert len(calls) == 3                                   # skips never asked
    assert report["models"] == ["gemini/test"]


def test_render_calibration_has_kappa_verdict_and_rows():
    report = {"date": "2026-10-10", "models": ["gemini/test"], "scored": 3,
              "skipped": 1, "limit": 30, "matches": 2,
              "rate": 66.7, "kappa": 0.62,
              "confusion": {"accept": {"accept": 1},
                            "sendback": {"sendback": 1, "accept": 1}},
              "items": [{"repo": "R", "directive": "a.md",
                         "started": "2026-10-01 10:00", "label": "accept",
                         "judge": "accept"}]}
    text = ej.render_calibration(report)
    assert "Kappa: 0.62" in text and "PASS" in text
    assert "| accept |" in text and "a.md" in text


def test_judge_trials_newest_first_and_unreadable(tmp_path):
    good = tmp_path / "good.log"
    good.write_text("trial transcript", encoding="utf-8")
    records = [
        {"task": "t1", "config": "devin:x", "trial": 1, "resolved": True,
         "refused": 0, "log": str(good), "ts": "2026-10-02T00:00", "exit": 0},
        {"task": "t2", "config": "devin:x", "trial": 1, "resolved": False,
         "refused": 0, "log": str(tmp_path / "gone.log"),
         "ts": "2026-10-01T00:00", "exit": 0},
        {"task": "t3", "config": "devin:x", "trial": 1, "resolved": False,
         "refused": 3, "log": str(good), "ts": "2026-10-03T00:00", "exit": 0},
    ]
    rows = ej.judge_trials(records, {"t1": {"directive": "do t1"}}, ask_always)
    # t3 is infra (refused): never judged; t2's log is gone: recorded unreadable
    assert len(rows) == 2
    assert rows[0]["task"] == "t1" and rows[0]["verdict"] == "accept"
    assert rows[1]["task"] == "t2" and rows[1]["verdict"] == "unreadable"


def test_main_judge_without_providers_stops(tmp_path, capsys, monkeypatch):
    from agentflow_loop import eval_run
    f = tmp_path / "evals.jsonl"
    f.write_text(json.dumps({"task": "t", "config": "devin:x", "trial": 1,
                             "resolved": True, "refused": 0, "exit": 0,
                             "ts": "2026-10-01T00:00"}) + "\n", encoding="utf-8")
    monkeypatch.setattr(eval_run, "_settings",
                        lambda: SimpleNamespace(free={}, state_dir=tmp_path))
    args = SimpleNamespace(file=str(f), tasks=str(tmp_path / "notasks"),
                           limit=None, out=str(tmp_path),
                           send_transcripts=True)
    assert ej.main_judge(args) == 1
    assert "no [free] providers" in capsys.readouterr().out


# --- egress gate: transcript text leaves the machine only on an explicit opt-in


def _judge_args(tmp_path, **over):
    base = dict(file=str(tmp_path / "evals.jsonl"), tasks=str(tmp_path / "t"),
                limit=None, out=str(tmp_path), send_transcripts=False)
    return SimpleNamespace(**{**base, **over})


def test_judge_refuses_without_egress_opt_in(tmp_path, capsys, monkeypatch):
    from agentflow_loop import eval_run
    monkeypatch.setattr(eval_run, "_settings",
                        lambda: SimpleNamespace(free={}, state_dir=tmp_path))
    assert ej.main_judge(_judge_args(tmp_path)) == 2
    assert "judge_egress" in capsys.readouterr().out


def test_judge_egress_opt_in_by_flag_or_config(tmp_path, capsys, monkeypatch):
    from agentflow_loop import eval_run
    monkeypatch.setattr(eval_run, "_settings",
                        lambda: SimpleNamespace(free={}, state_dir=tmp_path))
    # the flag passes the gate; the run then stops at "no [free] providers"
    assert ej.main_judge(_judge_args(tmp_path, send_transcripts=True)) == 1
    assert "no [free] providers" in capsys.readouterr().out
    monkeypatch.setattr(
        eval_run, "_settings",
        lambda: SimpleNamespace(free={"judge_egress": True},
                                state_dir=tmp_path))
    assert ej.main_judge(_judge_args(tmp_path)) == 1
    assert "no [free] providers" in capsys.readouterr().out


def test_calibrate_refuses_without_egress_opt_in(capsys, monkeypatch):
    from agentflow_loop import eval_run
    monkeypatch.setattr(eval_run, "_settings",
                        lambda: SimpleNamespace(free={}, state_dir=None))
    args = SimpleNamespace(limit=None, workspace=None, out=None,
                           send_transcripts=False)
    assert ej.main_calibrate(args) == 2
    assert "judge_egress" in capsys.readouterr().out


# --- redact(): what leaves the machine is stripped before the prompt is built


def test_redact_strips_env_lines_tokens_and_the_secrets_path(tmp_path):
    secrets = tmp_path / "secrets.env"
    key = "gsk_" + "a" * 30
    text = (
        f"GROQ_API_KEY={key}\n"
        f"export OPENAI_API_KEY=sk-{'b' * 24}\n"
        f"Bearer {'c' * 24} in a header line\n"
        f"google key AIza{'d' * 40} mid-prose\n"
        f"the file is {secrets} (name {secrets.name})\n"
        "ordinary transcript line stays\n")
    out = ej.redact(text, secrets)
    for leaked in (key, "sk-" + "b" * 24, "c" * 24, "AIza" + "d" * 40,
                   str(secrets), secrets.name):
        assert leaked not in out
    assert "GROQ_API_KEY=[redacted]" in out     # the name stays, the value goes
    assert "export OPENAI_API_KEY=[redacted]" in out
    assert "ordinary transcript line stays" in out


def test_redact_works_without_a_secrets_file():
    token = "ghp_" + "e" * 30
    out = ej.redact(f"saw {token} in the log\nFOO_BAR=x9y8z7\n")
    assert token not in out and "x9y8z7" not in out


def test_prompts_never_ship_a_secret(tmp_path):
    token = "sk-" + "f" * 30
    item = {"repo": "R", "directive": "d.md", "label": "accept",
            "log_tail": f"did the work\nTOKEN={token}",
            "directive_head": f"deploy with {token}", "skip": None}
    assert token not in ej.calibration_prompt(item)
    log = tmp_path / "t.log"
    log.write_text(f"trial tail {token}", encoding="utf-8")
    prompt = ej.trial_prompt({"task": "t", "log": str(log)},
                             f"the task says {token}")
    assert token not in prompt


def test_calibrate_feeds_the_fake_token_redacted():
    token = "ghp_" + "0" * 30
    items = [{"repo": "R", "directive": "d.md", "label": "accept",
              "log_tail": f"ran it, saw {token}", "directive_head": "head",
              "skip": None}]
    seen = []
    ej.calibrate(items, lambda p: seen.append(p) or ask_always(p))
    assert len(seen) == 1 and token not in seen[0]


# --- the second redaction round: shapes the first pass still shipped --------


def test_redact_strips_json_quoted_assignments():
    # the closing quote after the name defeats a bare NAME: / NAME= check
    text = ('{"api_key": "s3cr3t-value-123", "password":"hunter2x", '
            '"note": "kept"}')
    out = ej.redact(text)
    assert "s3cr3t-value-123" not in out and "hunter2x" not in out
    assert '"api_key": "[redacted]"' in out
    assert '"note": "kept"' in out                 # a non-secret field stays


def test_redact_strips_url_userinfo():
    out = ej.redact(
        "ran git clone https://robert:s3cret-pw@github.com/org/repo.git ok")
    assert "s3cret-pw" not in out
    # the generic pass then treats the >=16-char host/path after @ as a
    # token too - conservative, the whole authority+path span goes
    assert "https://robert:[redacted]@[redacted]" in out


def test_redact_strips_lowercase_midline_and_short_assignments():
    out = ej.redact("used export db_password=short1 for it\n"
                    "and mid-line db_token=tiny too\n")
    assert "short1" not in out and "tiny" not in out
    assert "export db_password=[redacted]" in out
    assert "db_token=[redacted]" in out


def test_redact_strips_pem_private_key_blocks():
    text = ("before\n"
            "-----BEGIN RSA PRIVATE KEY-----\n"
            "MIIEvwIBADANBgkqhkiG9w0BAQEFAASC\n"
            "b2thZmFrZWJhc2U2NGxpbmU=\n"
            "-----END RSA PRIVATE KEY-----\n"
            "after")
    out = ej.redact(text)
    assert "MIIEvw" not in out and "PRIVATE KEY" not in out
    assert "before" in out and "after" in out


def test_redact_strips_a_truncated_pem_body():
    # a log tail cut mid-key: the armored body still goes even with no END
    text = ("log line\n"
            "-----BEGIN OPENSSH PRIVATE KEY-----\n"
            "b3BlbnNzaC1rZXktdjEAAAAA\n"
            "bW9yZWZha2VkYXRh==\n")
    out = ej.redact(text)
    assert "b3BlbnNzaC1rZXktdjEAAAAA" not in out
    assert "bW9yZWZha2VkYXRh" not in out
    assert "log line" in out


def test_redact_strips_cookie_and_session_headers():
    text = ("Cookie: session=abc123; other=x\n"
            "Set-Cookie: sid=deadbeef; Path=/\n"
            "Authorization: Basic dXNlcjpwYXNz\n"
            "X-Session-Id: zz9zz9\n"
            "Content-Type: text/json\n")
    out = ej.redact(text)
    for leaked in ("abc123", "deadbeef", "dXNlcjpwYXNz", "zz9zz9"):
        assert leaked not in out
    assert "Cookie: [redacted]" in out
    # a non-credential header keeps its value (under the generic pass's
    # 16-char floor; `application/json` itself now counts as a token)
    assert "Content-Type: text/json" in out


def test_redact_masks_the_secrets_path_written_with_forward_slashes(tmp_path):
    secrets = tmp_path / "nested" / "agentflow-secrets.env"
    posix_form = str(secrets).replace("\\", "/")
    out = ej.redact(f"read {posix_form} then moved on", secrets)
    assert posix_form not in out
    assert "nested/" not in out          # the whole path goes, not only the name
    assert "moved on" in out


def test_redact_keeps_author_and_prose_readable():
    out = ej.redact("commit author: Robert D <r@x>\nsaw the ghp_ prefix doc")
    assert "author: Robert D" in out
    assert "prefix doc" in out


# --- the generic-redactor round: every listed shape in one table -------------


def test_redact_table_covers_every_shape(tmp_path):
    """One row per shipped shape - rounds 2-3 plus the five survivors the
    generic pass exists for. Each row asserts the secret VALUE is gone, not
    merely that some part of the line was masked."""
    secrets = tmp_path / "nested" / "secrets.env"
    posix = str(secrets).replace("\\", "/")
    win_upper = str(secrets).replace("/", "\\").upper()
    long_tok = "tk-" + "z" * 24
    aiza = "AIza" + "d" * 16 + "-" + "e" * 16 + "__x"   # widened: - and _
    table = [
        # the named rules still in force
        ("env line", f"GROQ_API_KEY={'g' * 24}\n", ["g" * 24]),
        ("export line", f"export OPENAI_API_KEY=sk-{'b' * 24}",
         ["sk-" + "b" * 24]),
        ("bearer token", f"sent Bearer {'c' * 24}", ["c" * 24]),
        ("google key widened", f"saw {aiza} in text", [aiza]),
        ("json quoted", '{"api_key": "s3cr3t-value-1234"}',
         ["s3cr3t-value-1234"]),
        ("json short value", '{"password":"hunter2x"}', ["hunter2x"]),
        ("url userinfo", "clone https://u:s3cret-pw@h/r", ["s3cret-pw"]),
        ("mid-line short", "used db_token=tiny here", ["tiny"]),
        ("pem block",
         "-----BEGIN RSA PRIVATE KEY-----\nMIIEvwIBADAN\n"
         "-----END RSA PRIVATE KEY-----\n", ["MIIEvwIBADAN"]),
        ("truncated pem",
         "-----BEGIN OPENSSH PRIVATE KEY-----\nb3Bsa2V5\n", ["b3Bsa2V5"]),
        ("cookie header", "Cookie: sid=deadbeef99\n", ["deadbeef99"]),
        ("auth header", "Authorization: Basic dXNlcjpwYXNz\n",
         ["dXNlcjpwYXNz"]),
        ("secrets path", f"read {secrets} ok", [str(secrets)]),
        ("secrets path posix", f"read {posix} ok", [posix]),
        # the five survivors the generic pass now masks
        ("json value next line", '{"token":\n "' + long_tok + '"}',
         [long_tok]),
        ("indented truncated pem",
         "  -----BEGIN PRIVATE KEY-----\n    aGVsbG9rZW9wZW4=\n",
         ["aGVsbG9rZW9wZW4="]),
        ("curl -H mid-line",
         'curl -H "Authorization: Basic dXNlcjpwYXNzdQ==" -o out',
         ["dXNlcjpwYXNzdQ=="]),
        ("secrets path upper", f"read {win_upper} ok", [win_upper]),
        ("bare name upper", "read SECRETS.ENV ok", ["SECRETS.ENV"]),
        ("after = mid-line", "see cfg=" + "p" * 20, ["p" * 20]),
        ("session mid-line query", "GET /x?a=1 session=sessval7777abc",
         ["sessval7777abc"]),
        ("session short mid-line", "x session=abc123 y", ["abc123"]),
        ("cookie short mid-line", "a cookie=zz9 b", ["zz9"]),
    ]
    for name, text, leaked in table:
        out = ej.redact(text, secrets)
        for value in leaked:
            assert value not in out, f"{name}: {value!r} survived redact()"


# --- the calibration-signal wiring: --signal log is byte-identical, review
# mode builds its prompt from the signal, redactions and subset kappa land


def test_signal_log_prompt_is_byte_identical_to_the_baseline():
    item = {"repo": "R", "directive": "d.md", "label": "accept",
            "log_tail": "the tail text", "directive_head": "the head",
            "skip": None}
    assert ej.calibration_prompt(item) == ej._CALIBRATION_PROMPT.format(
        repo="R", directive="d.md",
        directive_head=ej.redact("the head"), tail=ej.redact("the tail text"))


def test_empty_signal_is_a_skip_reason():
    from agentflow_loop import eval_judge_select as sel
    from agentflow_loop import judge_signal
    item = {"repo": "R", "directive": "d.md", "label": "accept",
            "log_tail": "t", "directive_head": "h", "skip": None,
            "signal": judge_signal.Signal()}
    assert sel.skip_reason(item) == "no-signal"
    # no signal attached at all (--signal log) keeps the old scoreable rules
    del item["signal"]
    assert sel.skip_reason(item) is None


def test_calibrate_uses_the_prompt_fn_and_counts_redactions():
    seen = []
    items = [{"repo": "R", "directive": "d.md", "label": "accept",
              "log_tail": "LOG TEXT NOT SENT", "directive_head": "h",
              "skip": None, "signal": None,
              "directive_text": "## Scope\nS"}]
    from agentflow_loop import judge_prompt, judge_signal
    signal = judge_signal.Signal(
        diff_stat="f.py | 1 +", verify="suite - 1 passed",
        review="review verdict - MERGE", sources=("diff", "verify", "review"))
    items[0]["signal"] = signal
    ej.calibrate(items,
                 lambda p: seen.append(p) or ask_always(p),
                 prompt_fn=lambda i: judge_prompt.build(i, i["signal"]))
    assert len(seen) == 1 and "Diff stat" in seen[0]
    assert "LOG TEXT NOT SENT" not in seen[0]
    assert items[0]["redactions"] == seen[0].count("[redacted]")


def test_kappa_subset_excludes_harness_rows():
    def item(name, label, reason_class=""):
        return {"repo": "R", "directive": name, "label": label,
                "reason_class": reason_class,
                "log_tail": "t", "directive_head": "h", "skip": None}
    items = [item("a.md", "accept"), item("b.md", "accept"),
             item("c.md", "sendback", "verify"),
             item("d.md", "sendback", "harness"),
             item("e.md", "sendback", "harness")]
    # judge disagrees only on d.md/e.md (the two harness bounces)
    ask = lambda p: ask_sendback(p) if "c.md" in p else ask_always(p)
    report = ej.calibrate(items, ask)
    assert report["kappa"] is not None and report["kappa"] < 1.0
    assert report["kappa_subset"] == 1.0       # the harness bounces excluded
