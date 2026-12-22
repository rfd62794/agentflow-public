"""cost_per_work: dollars per unit of work between spend readings."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace

from agentflow_loop import cost_per_work as cw

CSV = """timestamp_et,left_usd,week_budget_usd,note
2026-12-06 06:56,100.00,200,first
2026-12-06 12:59,90.00,200,second
2026-12-06 13:18,85.00,200,third
2026-12-07 07:05,200.00,200,after reset
2026-12-07 08:05,190.00,200,
bad,row,,
"""


def _utc(s):
    return datetime.fromisoformat(s).replace(tzinfo=UTC)


def test_readings_convert_eastern_to_utc_and_skip_bad_rows(tmp_path):
    f = tmp_path / "c.csv"
    f.write_text(CSV)
    reads = cw.readings(str(f))
    assert reads[0] == (_utc("2026-12-06T11:56:00"), 100.0)
    assert len(reads) == 5


def test_windows_skip_a_reset(tmp_path):
    f = tmp_path / "c.csv"
    f.write_text(CSV)
    wins = cw.windows(cw.readings(str(f)))
    assert [w[2] for w in wins] == [10.0, 5.0, 10.0]


def test_count_suites_mail_and_verdicts_once():
    start, end = _utc("2026-12-06T18:00:00"), _utc("2026-12-06T19:00:00")
    ledger = [
        {"type": "result", "at": "2026-12-06T18:10:00+00:00", "outcome": "safe",
         "effective_tier": "full", "install": "towera"},
        {"type": "result", "at": "2026-12-06T18:20:00+00:00", "outcome": "safe",
         "effective_tier": "skip", "install": "towera"},
        {"type": "result", "at": "2026-12-06T18:30:00+00:00", "outcome": "moved",
         "install": "towera"},
        {"type": "result", "at": "2026-12-06T20:00:00+00:00", "outcome": "safe",
         "install": "towera"},
    ]
    mail = [
        {"at": "2026-12-06T18:01:00+00:00", "from": "a", "kind": "verdict",
         "text": "```agentflow/1\ntype: verify_result\nrepo: R\nref: #1\nsha: 1\nsafe: true\n```"},
        {"at": "2026-12-06T18:02:00+00:00", "from": "a", "kind": "fyi",
         "text": "```agentflow/1\ntype: delivered\nrepo: R\nref: #1\npr: 2\n```"},
        {"at": "2026-12-06T18:03:00+00:00", "from": "b", "kind": "fyi",
         "text": "```agentflow/1\ntype: verify_result\nrepo: R\nref: #1\nsha: 1\nsafe: false\n```"},
        {"at": "2026-12-06T17:00:00+00:00", "from": "a", "kind": "verdict", "text": "old"},
    ]
    work = cw.count(ledger, mail, start, end)
    assert (work["suite_runs"], work["mail"], work["verdict_mail"],
            work["delivered_mail"]) == (1, 3, 2, 1)
    only_a = cw.count(ledger, mail, start, end, agents=["A"])
    assert (only_a["mail"], only_a["verdict_mail"], only_a["suite_runs"]) == (2, 1, 0)


def test_github_counts_merged_opened_and_claude_heads():
    start, end = _utc("2026-12-06T18:00:00"), _utc("2026-12-06T19:00:00")
    prs = [{"merged_at": "2026-12-06T18:30:00Z", "created_at": "2026-12-01T00:00:00Z",
            "updated_at": "2026-12-06T18:30:00Z", "head": {"ref": "claude/x"}},
           {"merged_at": None, "created_at": "2026-12-06T18:40:00Z",
            "updated_at": "2026-12-06T18:40:00Z", "head": {"ref": "fix/y"}},
           {"merged_at": None, "created_at": "2026-11-01T00:00:00Z",
            "updated_at": "2026-11-01T00:00:00Z", "head": {"ref": "z"}}]
    calls = []

    def runner(args):
        calls.append(args)
        return json.dumps(prs)
    got = cw.github_prs(["o/r"], start, end, runner)
    assert got == {"prs_merged": 1, "prs_opened": 1, "claude_prs_merged": 1}
    assert len(calls) == 1          # the oldest update predates the window: stop paging


def test_run_prints_lines_and_appends_csv(tmp_path, capsys):
    f = tmp_path / "c.csv"
    f.write_text(CSV)
    out = tmp_path / "out.csv"
    mail = [{"at": "2026-12-06T18:05:00+00:00", "from": "a", "kind": "verdict",
             "text": "no block, kind says verdict"}]
    args = SimpleNamespace(readings=str(f), agent=[], github=[], last=2, out=str(out),
                           relay_repo=".", no_fetch=True)
    assert cw.run(args, relay=([], mail)) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == ("COST 2026-12-06 17:59-18:18Z 19m $5.00 ($15.79/h) | suites=0 "
                        "mail=1 verdicts=1 delivered=0 | per verdict=$5.00")
    assert lines[1].startswith("COST 2026-12-07 12:05-13:05Z 60m $10.00")
    assert out.read_text().count("\n") == 3          # header + 2 rows
    assert cw.run(args, relay=([], mail)) == 0
    assert out.read_text().count("\n") == 5          # appended, no second header


def test_no_window_is_exit_2(tmp_path, capsys):
    f = tmp_path / "c.csv"
    f.write_text("timestamp_et,left_usd\n2026-12-06 06:56,100\n")
    args = SimpleNamespace(readings=str(f), agent=[], github=[], last=0, out=None,
                           relay_repo=".", no_fetch=True)
    assert cw.run(args, relay=([], [])) == 2


def test_an_unreadable_source_warns_instead_of_counting_zero(tmp_path, capsys):
    f = tmp_path / "c.csv"
    f.write_text(CSV)
    args = SimpleNamespace(readings=str(f), agent=[], github=["o/r"], last=1, out=None,
                           relay_repo=".", no_fetch=True)
    assert cw.run(args, relay=([], []), gh_runner=lambda a: "") == 0
    out = capsys.readouterr().out
    assert "WARN could not read PRs of o/r (gh api): its PRs count as 0" in out
    assert out.count("WARN") == 1


def test_eastern_fallback_matches_the_tz_database_across_both_switches():
    from datetime import timedelta
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    rule = cw._USEastern()
    # Checked against ZoneInfo("America/New_York"): the gap's 02:30 reads as EST
    # (fold 0, PEP 495) and the repeated 01:30 as its first pass, EDT.
    expected = {
        "2026-03-08 01:59": "2026-03-08T06:59:00", "2026-03-08 02:30": "2026-03-08T07:30:00",
        "2026-03-08 03:00": "2026-03-08T07:00:00", "2026-07-04 12:00": "2026-07-04T16:00:00",
        "2026-11-01 00:59": "2026-11-01T04:59:00", "2026-11-01 01:30": "2026-11-01T05:30:00",
        "2026-11-01 02:00": "2026-11-01T07:00:00", "2026-12-06 06:56": "2026-12-06T11:56:00",
    }
    for stamp, utc in expected.items():
        assert cw._utc(stamp, tz=rule) == _utc(utc), stamp
    # fold 1 picks the other offset in both the gap and the repeated hour.
    for local, utc in (((2026, 3, 8, 2, 30), "2026-03-08T06:30:00"),
                       ((2026, 11, 1, 1, 30), "2026-11-01T06:30:00")):
        assert (datetime(*local, tzinfo=rule, fold=1).astimezone(UTC)
                == _utc(utc)), local
    try:
        real = ZoneInfo("America/New_York")
    except ZoneInfoNotFoundError:  # Windows without tzdata: the fixed values above stand
        real = None
    if real is not None:
        for stamp in expected:
            assert cw._utc(stamp, tz=rule) == cw._utc(stamp, tz=real), stamp
        t = datetime(2026, 1, 1)  # noqa: DTZ001
        while t.year == 2026:
            for fold in (0, 1):
                assert (t.replace(tzinfo=rule, fold=fold).astimezone(UTC)
                        == t.replace(tzinfo=real, fold=fold).astimezone(UTC)), (t, fold)
            t += timedelta(minutes=30)


def test_mail_sent_with_an_empty_kind_still_counts(tmp_path):
    import subprocess
    repo = tmp_path / "r"
    def git(*a):
        subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    git("config", "user.email", "t@t")
    git("config", "user.name", "t")
    (repo / "relay").mkdir()
    (repo / "relay" / "a.inbox.jsonl").write_text(
        json.dumps({"at": "2026-12-06T18:01:00+00:00", "from": "a", "to": "b",
                    "text": "no kind — sent bare"}) + "\n"
        + json.dumps({"note": "not mail"}) + "\n", encoding="utf-8")
    git("add", ".")
    git("-c", "commit.gpgsign=false", "commit", "-qm", "relay")
    git("update-ref", "refs/remotes/origin/claude/mailbox-relay", "HEAD")
    warn = []
    _, mail = cw.relay_records(str(repo), fetch=False, warn=warn)
    assert [m["from"] for m in mail] == ["a"]
