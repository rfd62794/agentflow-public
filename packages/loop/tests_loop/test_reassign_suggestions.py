"""reassign_suggestions.suggest - the pure stale-assignee nudge behind the
`agentflow decisions` section (Default_Assignee_Devin_Directive 3.2).

Every test row is a namespace carrying what pending() attaches: repo, file,
queue_label, assigned_to, queue_log and the parsed `## Sandbox needs`
(`needs`). suggest does no I/O and no queue writes - the file was already
read by the caller, so an exploding read_text proves it never touches one.
"""

from types import SimpleNamespace

import pytest

from agentflow_loop import reassign_suggestions as rs
from directive_queue_mcp import config, sandbox


def _row(file="Row.md", repo="DemoRepo", label="Queued", who="robert",
         log=(), needs=()):
    return SimpleNamespace(repo=repo, file=file, queue_label=label,
                           assigned_to=who, queue_log=tuple(log), needs=needs)


# A first log line exactly as backlog.write_directive writes it for the
# generated missing-direction question sheets (HUMAN_ONLY_KINDS).
_OWNER_LOG = ("2026-09-28 00:00 · agentflow · none → Queued — generated from a "
              "missing-direction finding; asks the repo's owner - "
              "DemoRepo has no DIRECTION.md",)


def test_a_queued_robert_row_is_suggested():
    [s] = rs.suggest([_row()])
    assert s.repo == "DemoRepo" and s.file == "Row.md" and s.assigned_to == "robert"


def test_an_approved_claude_cloud_row_is_suggested():
    [s] = rs.suggest([_row(label="Approved", who="claude-cloud")])
    assert s.line == ("DemoRepo/Row.md: assigned to claude-cloud, nothing "
                      "dispatches it - reassign to devin?")


@pytest.mark.parametrize("label", ["Blocked", "Review", "In progress", "Done"])
def test_other_statuses_are_not_suggested(label):
    # Blocked robert rows have their own surface (wip.stale_blocked); this
    # section covers only the statuses a stalled assignee can silently sit at.
    assert rs.suggest([_row(label=label)]) == []


def test_a_devin_row_is_not_suggested():
    assert rs.suggest([_row(who="devin")]) == []
    assert rs.suggest([_row(who="devin-tower")]) == []


def test_a_decision_only_row_is_not_suggested():
    # The generated missing-direction sheet is written `robert` on purpose:
    # its first log line says it asks the repo's owner, and that text is the
    # marker - the file name or kind is never consulted.
    assert rs.suggest([_row(file="Auto_missing_direction.md",
                            log=_OWNER_LOG)]) == []


def test_a_reassigned_row_keeps_its_marker():
    # The marker lives in the first log line; later entries (a requeue, a
    # note) do not hide it.
    log = _OWNER_LOG + ("2026-10-01 09:00 · robert · Queued → Queued — noted",)
    assert rs.suggest([_row(log=log)]) == []


@pytest.mark.parametrize("rule", ["Exec(tailscale status)",
                                  "Exec(tailscaled)",
                                  "Read(C:/live-config/agentflow.toml)"])
def test_a_row_needing_tailscale_or_live_config_is_not_suggested(rule):
    assert rs.suggest([_row(needs=(rule,))]) == []
    needs = sandbox.parse_needs(f"# X\n\n## Sandbox needs\n\n- {rule}\n")
    assert rs.suggest([_row(needs=needs)]) == []


def test_a_malformed_tailscale_need_still_excludes():
    # An unparseable grant line lands in Needs.malformed and still signals the
    # need - never suggest blind.
    needs = sandbox.parse_needs("# X\n\n## Sandbox needs\n\nExec(tailscale up\n")
    assert needs.malformed
    assert rs.suggest([_row(needs=needs)]) == []


def test_an_unreadable_file_is_not_suggested():
    # needs=None is the caller's "could not read it" - silence beats a guess.
    assert rs.suggest([_row(needs=None)]) == []


def test_a_protected_repo_row_is_not_suggested(monkeypatch):
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset({"SecretRepo"}))
    assert rs.suggest([_row(repo="SecretRepo")]) == []


def test_suggest_keeps_the_rows_order_and_does_no_io(tmp_path):
    # Rows carry real Path objects whose read_text would explode - suggest
    # must never call it (the caller already parsed `needs`).
    class ExplodingPath:
        name = "B.md"

        def read_text(self, *a, **k):
            raise AssertionError("suggest touched the filesystem")

    rows = [SimpleNamespace(repo="DemoRepo", file="A.md", queue_label="Queued",
                            assigned_to="robert", queue_log=(), needs=()),
            SimpleNamespace(repo="DemoRepo", path=ExplodingPath(), file="",
                            queue_label="Approved", assigned_to="claude-cloud",
                            queue_log=(), needs=()),
            _row(file="C.md", who="devin")]
    got = rs.suggest(rows)
    assert [s.file for s in got] == ["A.md", "B.md"]
    assert [s.assigned_to for s in got] == ["robert", "claude-cloud"]
