"""Core_Extract (layered migration step 1): the moved domain modules work with
no queue or loop package behind them.

The behaviour tests stay where they were (tests_queue / tests_loop import the old
paths through the shims); these cover what is new at the core level - the
injected seams that replaced each moved piece's I/O, and that each core module
runs on its own. Nothing here imports directive_queue_mcp or agentflow_loop.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_core.domain import config, gates, identity_rules, queue_block, subtasks
from agentflow_core.domain.queue_state import QueueState, parse, render


# ---- queue_block: delegates are injected, and read only when vouched ----------------

def _never():
    raise AssertionError("delegates read on a write nobody vouched as delegated")


def test_a_human_write_never_reads_the_delegate_set():
    queue_block.check_transition("Queued", "Approved", "robert-claude", delegates=_never)
    text = queue_block.apply("# D\n", "Queued", "robert-claude", "2026-10-01 10:00",
                             delegates=_never)
    assert parse(text).status == "Queued"


def test_an_injected_delegate_carries_the_stamp_only_when_vouched():
    # A name OUTSIDE the built-in set: every claude/devin/agy install-scoped
    # overseer is built in since 2026-12-01 (Robert: equal rights), so an injected
    # extra is only meaningful for a name the built-ins do not already cover.
    name = "claude-extra-overseer"
    assert name not in queue_block.DELEGATE_ACTORS
    extra = lambda: frozenset({name})  # noqa: E731
    queue_block.check_transition("Queued", "Approved", name,
                                 delegated=True, delegates=extra)
    with pytest.raises(queue_block.TransitionError):
        queue_block.check_transition("Queued", "Approved", name,
                                     delegated=False, delegates=extra)
    with pytest.raises(queue_block.TransitionError):
        queue_block.check_transition("Queued", "Approved", name,
                                     delegated=True, delegates=lambda: queue_block.DELEGATE_ACTORS)
    # and the stamp is still required of a built-in overseer
    with pytest.raises(queue_block.TransitionError):
        queue_block.check_transition("Queued", "Approved", "claude-cleanroom-overseer",
                                     delegated=False, delegates=lambda: queue_block.DELEGATE_ACTORS)


def test_delegates_has_no_default():
    with pytest.raises(TypeError):
        queue_block.check_transition("Queued", "Approved", "robert-claude")


def test_apply_logs_a_carried_stamp_as_delegated():
    start = render(QueueState(status="Queued"))
    out = queue_block.apply(start, "Approved", "devin-overseer", "2026-10-01 10:00",
                            delegated=True, delegates=lambda: queue_block.DELEGATE_ACTORS)
    assert "devin-overseer (delegated) · Queued → Approved" in parse(out).log[-1]


def test_priority_row_validates_against_the_core_bands():
    with pytest.raises(queue_block.TransitionError, match="malformed Priority"):
        queue_block.check_fields(QueueState(priority="whenever"))
    for band in queue_block.PRIORITY_BANDS:
        queue_block.check_fields(QueueState(priority=band))


# ---- subtasks: the pure half -------------------------------------------------------

def test_subtasks_parse_and_check_off_round_trip():
    text = "# P\n\n## Sub-tasks\n- [ ] cover errors | tests | devin | parser failures\n"
    (item,) = subtasks.parse(text).items
    assert (item.title, item.kind, item.assignee) == ("cover errors", "tests", "devin")
    ticked = subtasks.check_off(text, item, "P_cover_errors.md")
    assert "- [x] cover errors → P_cover_errors.md" in ticked
    assert subtasks.parse(ticked).items[0].spawned == "P_cover_errors.md"
    assert subtasks.declared_item(text, title="Cover  Errors", slug="") == item


# ---- gates: seams are required, and are the only way to the filesystem -------------

def _seams(states):
    return SimpleNamespace(
        read_state=lambda path: states.get(Path(path).name),
        default_branch=lambda root: "main",
        merged=lambda root, branch, into, base: branch == "merged-branch",
    )


def test_unmet_reads_only_through_the_given_seams(tmp_path):
    states = {
        "Done.md": QueueState(status="Done"),
        "Rev.md": QueueState(status="Review", branch="merged-branch"),
        "Open.md": QueueState(status="Review", branch="wip"),
    }
    me = QueueState(depends_on=["Done.md", "Rev.md", "Open.md", "Gone.md"])
    assert gates.unmet("R", me, tmp_path, _seams(states)) == [
        "Open.md is in Review, not yet merged", "Gone.md: not found"]


@pytest.mark.parametrize("status", [
    "Done", "Complete", "Completed", "complete", "COMPLETE",
    "Complete (merged, commit abc)", "Completed - merged to main",
    "Done (merged #12)", "Done.", "Resolved", "done; merged",
])
def test_unmet_counts_done_words_as_satisfied(tmp_path, status):
    states = {"Dep.md": QueueState(status=status)}
    assert gates.unmet("R", QueueState(depends_on=["Dep.md"]), tmp_path, _seams(states)) == []


@pytest.mark.parametrize("status", [
    "Review", "Blocked", "Draft", "Queued", "Approved", "In progress", "Superseded",
    "In progress (nearly complete)", "Verified", "Implemented", "Reviewed",
    "Done-ish", "Donezo", "Completion pending", "Completely stuck",
])
def test_unmet_keeps_every_non_done_status_unmet(tmp_path, status):
    states = {"Dep.md": QueueState(status=status)}
    out = gates.unmet("R", QueueState(depends_on=["Dep.md"]), tmp_path, _seams(states))
    assert out and out[0].startswith("Dep.md")


def test_illegal_status_lists_only_non_members(tmp_path):
    states = {"A.md": QueueState(status="Complete"), "B.md": QueueState(status="Done"),
              "C.md": QueueState(status="Complete (merged abc)")}
    me = QueueState(depends_on=["A.md", "B.md", "C.md", "Gone.md"])
    out = gates.illegal_status("R", me, tmp_path, _seams(states))
    assert [line.split(":")[0] for line in out] == ["A.md", "C.md"]
    assert "not a legal status" in out[0]


def test_unmet_names_a_cycle(tmp_path):
    states = {"B.md": QueueState(status="Queued", depends_on=["A.md"])}
    me = QueueState(depends_on=["B.md"])
    out = gates.unmet("R", me, tmp_path, _seams(states), file="A.md")
    assert out[-1] == "dep cycle: A.md -> B.md -> A.md"
    assert gates.held(out, ["B.md"]) == ["B.md", "dep cycle: A.md -> B.md -> A.md"]


def test_core_unmet_has_no_default_seams(tmp_path):
    with pytest.raises(TypeError):
        gates.unmet("R", QueueState(), tmp_path)


# ---- identity_rules: verify and the declared-actor source are injected -------------

MSG = {"at": "t", "from": "devin-laptop", "to": "agent:x", "text": "hi",
       "sig": "s", "sigkey": "personal-laptop"}
KNOWN = {"personal-laptop": [b"k"]}


def test_verdict_uses_the_injected_verify_and_speaks_for():
    yes = lambda *a: True  # noqa: E731
    no = lambda *a: False  # noqa: E731
    assert identity_rules.verdict(MSG, KNOWN, yes, yes) is True
    assert identity_rules.verdict(MSG, KNOWN, no, yes) is False
    assert identity_rules.verdict(MSG, KNOWN, yes, no) is False
    assert identity_rules.verdict({**MSG, "sig": ""}, KNOWN, yes, yes) == "unsigned"
    assert identity_rules.verdict(MSG, {}, yes, yes) == "unsigned"


def test_verdict_verifies_the_canonical_bytes():
    seen = []
    identity_rules.verdict(MSG, KNOWN, lambda data, sig, key: seen.append(data) or True,
                           lambda *a: True)
    assert seen == [identity_rules.canonical(MSG)] == [b"t\ndevin-laptop\nagent:x\nhi"]


def test_speaks_for_skips_the_lookup_for_an_empty_name():
    def declared(install):
        raise AssertionError("declared() consulted for an empty name")
    assert identity_rules.speaks_for("", "devin-laptop", declared) is False
    assert identity_rules.speaks_for("personal-laptop", "", declared) is False
    assert identity_rules.speaks_for("personal-laptop", "devin-laptop",
                                     lambda i: {i, "devin-laptop"}) is True


def test_known_peer_asks_each_known_install():
    asked = []
    assert identity_rules.known_peer(
        "devin-laptop", {"a": [], "b": []},
        lambda install, agent: asked.append(install) or install == "b") is True
    assert asked == ["a", "b"]


# ---- config: the schema stands alone ------------------------------------------------

def test_settings_paths_derive_from_state_dir(tmp_path):
    s = config.Settings(
        name="x", workspace=tmp_path, state_dir=tmp_path / "st", approvers=(), protected=frozenset(),
        claude=config.ClaudeAccount("oauth", "org"), devin=config.DevinAccount("team"),
        notifier="", ledger="", tick_minutes=5, quiet_hours="", limits=config.Limits(),
        claude_cli="claude", devin_cli="devin", memory_triage=False, source=tmp_path / "a.toml",
    )
    assert s.state_file == tmp_path / "st" / "state.json"
    assert s.brief_file == tmp_path / "st" / "brief.md"
    assert s.pulse == config.Pulse() and s.kill == config.Kill()
    assert issubclass(config.ConfigError, ValueError)


# ---- queue_state: `Depends on` empty-equivalents mean no dependency ----------------

def _block(depends):
    return ("<!-- queue:start -->\n| Field | Value |\n|---|---|\n| Status | Queued |\n"
            f"| Depends on | {depends} |\n<!-- queue:end -->\n")


@pytest.mark.parametrize("cell", ["none", "None", "NONE", "n/a", "N/A", "-", "—", ""])
def test_depends_on_empty_equivalents_are_no_dependency(cell):
    assert parse(_block(cell)).depends_on == []


def test_depends_on_multi_and_repo_file_entries_still_parse():
    assert parse(_block("A.md, Other:B.md")).depends_on == ["A.md", "Other:B.md"]
    assert parse(_block("none, A.md")).depends_on == ["A.md"]
    assert parse(_block("Other:C.md")).depends_on == ["Other:C.md"]
