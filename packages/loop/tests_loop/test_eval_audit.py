"""Eval audit: the reclassification rules on real-shaped log tails (2026-10-04
eval-matrix spec section 3.5). No real logs, no provider calls - fixtures only."""

import subprocess
from pathlib import Path

from agentflow_loop import eval_audit as ea
from agentflow_loop import eval_stats as es


# Real-shaped aider log tails (trimmed from the 2026-09-29 aider+gemini-pro
# sweep; the shapes are verbatim, the content shortened).

LOG_402_LOOP = """\
Aider v0.86.2
Model: gemini/gemini-pro-latest with whole edit format
Scanning repo: 100%|██████████| 734/734 [00:05<00:00, 137.34it/s]
litellm.APIConnectionError: GeminiException - {
  "error": {
    "code": 402,
    "message": "Your prepayment credits are depleted. Please go to AI Studio at
https://ai.studio/projects to manage your project and billing. Learn more at
https://ai.google.dev/gemini-api/docs/billing#prepay. ",
    "status": "RESOURCE_EXHAUSTED"
  }
}

Retrying in 0.2 seconds...
litellm.APIConnectionError: GeminiException - {
  "error": {
    "code": 402,
    "message": "Your prepayment credits are depleted.",
    "status": "RESOURCE_EXHAUSTED"
  }
}

Retrying in 32.0 seconds...

https://ai.studio/projects
"""

LOG_ASK_FOR_FILES = """\
Aider v0.86.2
Model: gemini/gemini-pro-latest with whole edit format
Git repo: .git with 635 files

To implement the capability primitives, I will need to create several new
files and hook them into your existing CLI structure.

Please add the following files to the chat if they exist, or let me know if I
should create them from scratch:

**Files to create (I will generate these):**

* `packages/models/agentflow_models/specs.py`

Tokens: 11k sent, 983 received. Cost: $0.03 message, $0.03 session.
"""

LOG_TOKEN_LIMIT = """\
packages\\queue\\tests_queue\\test_service.py

```diff
@@ -1847,5 +1847,6 @@
 def test_mark_done_resolves_via_the_remote_tracking_ref(ws):
 1851 / 2194 lines [█████████████████████████░░░░░]  84%
```

Model gemini/gemini-pro-latest has hit a token limit!
Token counts below are approximate.

Input tokens: ~109,130 of 1,048,576
Output tokens: ~40,554 of 65,536

https://aider.chat/docs/troubleshooting/token-limits.html
"""

LOG_REFUSAL = """\
exec uv run --no-sync pytest -q: Rejected
Refused by permission rule; stopping.
"""

LOG_CLEAN_FAIL = """\
packages\\web\\tests_web\\test_app.py

Tokens: 51k sent, 19k received. Cost: $0.33 message, $0.82 session.
Applied edit to packages\\web\\tests_web\\test_app.py
Applied edit to packages\\web\\agentflow_web\\pages.py
Commit dcc9f0a feat: move quick commands to an iframe to prevent terminal reloads
Summarization failed for model gemini/gemini-pro-latest: cannot schedule new futures after shutdown
summarizer unexpectedly failed for all models
"""

LOG_CLEAN_PASS = """\
Applied edit to packages/loop/agentflow_loop/overseer.py
Commit 76521f8 feat: fingerprint the overseer waiting set
Tokens: 40k sent, 9k received. Cost: $0.20 message, $0.20 session.
"""

LOG_TIMEOUT = """\
# limit_minutes 60
Model: claude-sonnet with diff edit format
work continues for a long while
timed out after 60 min
"""


def test_a_402_retry_loop_is_infra_lost_never_a_fair_trial():
    """The motivating bug: 23 aider+gemini-pro logs end exactly like this and
    every one was counted 'unresolved'. A provider quota wall is infra."""
    row = {"resolved": False, "exit": 0, "minutes": 1.9, "f2p": [0, 1],
           "note": "", "refused": 0}
    assert ea.classify_trial(row, LOG_402_LOOP) == "infra-lost"
    assert ea.infra_reason(row, LOG_402_LOOP) == "provider-402/429"


def test_quota_billing_token_limit_timeout_and_refusal_are_infra():
    row = {"resolved": False, "exit": 0, "minutes": 8.0, "f2p": [0, 5]}
    assert ea.classify_trial(row, LOG_TOKEN_LIMIT) == "infra-lost"
    assert ea.classify_trial(row, LOG_REFUSAL) == "infra-lost"
    assert ea.classify_trial(row, LOG_TIMEOUT) == "infra-lost"
    assert ea.classify_trial({**row, "note": "billing: payment required"},
                             "") == "infra-lost"
    assert ea.classify_trial({**row, "note": "", "refused": 2},
                             LOG_CLEAN_FAIL) == "infra-lost"
    assert ea.classify_trial({**row, "exit": 1}, LOG_CLEAN_FAIL) == "infra-lost"
    assert ea.classify_trial({**row, "note": "no diff produced"},
                             LOG_CLEAN_FAIL) == "infra-lost"


def test_a_settimeout_inside_an_applied_diff_is_not_a_timeout():
    """Regression from the real recount: chat-quick-frame's log quotes its own
    applied diff, which contains `setTimeout(()=>location.reload(),4000)` -
    a bare 'timeout' match reclassified that fair trial as infra."""
    row = {"resolved": False, "exit": 0, "minutes": 12.0, "f2p": [10, 13]}
    log = LOG_CLEAN_FAIL + \
        '+\n+            \'<script>setTimeout(()=>location.reload(),4000)' \
        '</script>\') if\n'
    assert ea.classify_trial(row, log) == "fair"


def test_a_fast_exit_zero_trial_with_no_diff_is_suspect_never_unresolved():
    """capability-specs's real shape: aider begged for files, the headless run
    ended in 0.6 min with nothing applied. exit 0 + <3 min + f2p 0 + no diff."""
    row = {"resolved": False, "exit": 0, "minutes": 0.59, "f2p": [0, 33],
           "note": "", "refused": 0}
    assert ea.classify_trial(row, LOG_ASK_FOR_FILES) == "suspect"


def test_suspect_needs_the_whole_shape():
    """Any one leg missing makes it a fair (or infra) call, not suspect."""
    slow = {"resolved": False, "exit": 0, "minutes": 8.0, "f2p": [0, 33]}
    assert ea.classify_trial(slow, LOG_ASK_FOR_FILES) == "fair"       # not fast
    died = {"resolved": False, "exit": 1, "minutes": 1.0, "f2p": [0, 33]}
    assert ea.classify_trial(died, LOG_ASK_FOR_FILES) == "infra-lost"  # exit != 0
    scored = {"resolved": False, "exit": 0, "minutes": 1.0, "f2p": [2, 13]}
    assert ea.classify_trial(scored, LOG_ASK_FOR_FILES) == "fair"      # f2p > 0
    edited = {"resolved": False, "exit": 0, "minutes": 1.0, "f2p": [0, 13]}
    assert ea.classify_trial(edited, LOG_CLEAN_FAIL) == "fair"         # a diff
    no_log = {"resolved": False, "exit": 0, "minutes": 1.0, "f2p": [0, 13]}
    assert ea.classify_trial(no_log, "") == "fair"                     # unproven


def test_a_clean_fail_and_a_clean_pass_are_fair():
    """A real attempt the grader failed (commit + f2p 0) and a resolved trial
    are both fair trials - the only kind a capability gap can be counted on."""
    fail = {"resolved": False, "exit": 0, "minutes": 7.9, "f2p": [10, 13]}
    assert ea.classify_trial(fail, LOG_CLEAN_FAIL) == "fair"
    done = {"resolved": True, "exit": 0, "minutes": 7.9, "f2p": [13, 13]}
    assert ea.classify_trial(done, LOG_CLEAN_PASS) == "fair"


def test_pinned_inventory_counts_by_contract_and_size(tmp_path):
    tasks = tmp_path / "tasks"
    for name, contract, f2p in (("small-pinned", "pinned", 2),
                                ("mid-pinned", "pinned", 5),
                                ("big-pinned", "pinned", 30),
                                ("gap-one", "gap", 1),
                                ("gap-two", "gap", 9)):
        d = tasks / name
        d.mkdir(parents=True)
        (d / "task.toml").write_text(
            f'id = "{name}"\nrepo = "AgentFlow"\ncontract = "{contract}"\n',
            encoding="utf-8")
        listed = ", ".join(f'"t{i}"' for i in range(f2p))
        (d / "check.toml").write_text(f"fail_to_pass = [{listed}]\n",
                                      encoding="utf-8")
    inv = ea.pinned_inventory(tasks)
    assert inv["tasks"] == 5
    assert inv["by_contract"] == {"pinned": 3, "gap": 2}
    assert inv["by_size"] == {"small": 2, "medium": 2, "large": 1}
    assert inv["by_contract_size"]["pinned"] == {"small": 1, "medium": 1,
                                                 "large": 1}
    assert [r["id"] for r in inv["detail"]] == [
        "big-pinned", "gap-one", "gap-two", "mid-pinned", "small-pinned"]


def test_grader_sanity_is_green_only_when_control_passes_and_known_fail_never():
    rows = [{"task": ea.CONTROL_TASK, "resolved": True},
            {"task": ea.CONTROL_TASK, "resolved": True},
            {"task": ea.KNOWN_FAIL_TASK, "resolved": False},
            {"task": ea.KNOWN_FAIL_TASK, "resolved": False},
            {"task": "other", "resolved": True}]
    rep = ea.grader_sanity(rows)
    assert rep["ok"] and rep["reasons"] == []
    assert rep["control"]["resolved"] == 2 and rep["known_fail"]["resolved"] == 0

    rep = ea.grader_sanity([{**rows[0], "resolved": False}] + rows[2:])
    assert not rep["ok"] and "control-always-pass" in rep["reasons"][0]

    rep = ea.grader_sanity(rows[:2] + [{**rows[2], "resolved": True}] + rows[4:])
    assert not rep["ok"] and any("known-fail-inverted" in r for r in rep["reasons"])

    assert not ea.grader_sanity(rows[4:])["ok"]          # neither ran: unproven
    assert ea.grader_sanity({ea.CONTROL_TASK: [True, True],
                             ea.KNOWN_FAIL_TASK: False})["ok"]


# -- the results-table wiring (eval_stats is the module `eval results` reads) --

def test_eval_stats_classify_uses_the_audit_log(tmp_path):
    log = tmp_path / "trial.log"
    log.write_text(LOG_402_LOOP, encoding="utf-8")
    row = {"resolved": False, "refused": 0, "exit": 0, "minutes": 1.9,
           "f2p": [0, 1], "note": "", "log": str(log)}
    assert es.classify(row) == ("infra", "provider-402/429")

    clean = tmp_path / "clean.log"
    clean.write_text(LOG_CLEAN_FAIL, encoding="utf-8")
    row["log"] = str(clean)
    row["minutes"] = 8.0
    assert es.classify(row) == ("unresolved", "")


def test_eval_stats_counts_a_suspect_trial_outside_fair(tmp_path):
    log = tmp_path / "stall.log"
    log.write_text(LOG_ASK_FOR_FILES, encoding="utf-8")
    rows = [
        {"task": "t", "config": "aider:x", "resolved": True, "refused": 0,
         "f2p": [1, 1], "minutes": 8.0},
        {"task": "t", "config": "aider:x", "resolved": False, "refused": 0,
         "exit": 0, "minutes": 0.6, "f2p": [0, 1], "note": "", "log": str(log)},
    ]
    [s] = es.summarize(rows, k=1)
    assert (s.resolved, s.unresolved, s.suspect, s.infra) == (1, 0, 1, 0)
    assert s.as_dict()["suspect"] == 1 and s.fair == 1
    assert "suspect" in es.report_text([s])


def test_existing_eval_result_records_still_classify(tmp_path):
    """Regression: the pre-refusal-tracking and fully-signalled shapes keep
    their outcomes when no log can be read."""
    assert es.classify({"resolved": False, "refused": 0}) == ("unresolved", "")
    outcome, _ = es.classify({"resolved": False})
    assert outcome == "unknown"


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t",
                           "-c", "user.email=t@e", *args],
                          check=True, capture_output=True, text=True).stdout


def test_the_control_pair_task_dirs_parse_and_their_patches_apply(tmp_path):
    """The shipped controls: task/check/directive files load through
    eval_tasks.load, and every hand-written patch git-applies to a
    base-shaped tree - the same path grade() takes at trial time."""
    from agentflow_loop import eval_tasks, verify
    from agentflow_loop.config import REPO_ROOT
    tasks_dir = Path(REPO_ROOT) / eval_tasks.TASKS_DIR
    tree = tmp_path / "tree"
    _git(tmp_path, "init", "-q", str(tree))
    # The control reference patch edits eval_stats.py's per_task: the
    # synthetic tree gets the real file so the hunk's context exists.
    stats = (tree / "packages/loop/agentflow_loop/eval_stats.py")
    stats.parent.mkdir(parents=True)
    stats.write_text(
        (Path(REPO_ROOT) / "packages/loop/agentflow_loop/eval_stats.py")
        .read_text(encoding="utf-8"), encoding="utf-8")
    for task_id in (ea.CONTROL_TASK, ea.KNOWN_FAIL_TASK):
        task = eval_tasks.load(tasks_dir / task_id)
        assert task["id"] == task_id and task["contract"] == "pinned"
        check = task["check"]
        assert check["fail_to_pass"] and "{files}" in check["command"]
        for name in (check.get("test_patch", "test.patch"), "reference.patch"):
            eval_tasks._apply(
                tree, (tasks_dir / task_id / name).read_text(encoding="utf-8"),
                verify._git, name.split(".")[0])
    assert (tree / "packages/loop/tests_loop/test_eval_control.py").exists()
    assert (tree / "packages/loop/tests_loop/test_eval_known_fail.py").exists()
    assert 'SENTINEL = "intact"' in (
        tree / "packages/loop/agentflow_loop/eval_control_sentinel.py"
    ).read_text(encoding="utf-8")


def test_a_devin_log_is_not_scanned_for_provider_walls():
    row = {"config": "devin:swe-1.5", "exit": 0, "minutes": 1.0, "f2p": [0, 1]}
    assert ea.classify_trial(row, "prepayment credits are depleted\n") == "fair"
    assert ea.classify_trial(row, "refused: tool call blocked\n") == "infra-lost"
    aider = dict(row, config="aider:gemini/x")
    assert ea.classify_trial(aider, "prepayment credits are depleted\n") == "infra-lost"
