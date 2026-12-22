"""The named auto-approve rules (Auto_Approve_Rules_Directive): a Queued
AgentFlow row carrying a small fix/docs scope and no Robert-only needs names
the first catalog rule that fires; every never-list item blocks it. The
catalog is code - tests pin the two opening rules' exact reach."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import approval_rules as ar
from directive_queue_mcp import config as queue_config


def info(repo="AgentFlow", label="Queued", assigned="devin", parent=None,
         priority=None, title="Fix the lint gate", depends_on=()):
    """The attrs approval_rules reads off scanner.DirectiveInfo."""
    return SimpleNamespace(repo=repo, queue_label=label, assigned_to=assigned,
                           parent=parent, priority=priority, policy=None,
                           title=title, depends_on=depends_on,
                           path=Path(f"C:/ws/{repo}/docs/directives/X.md"),
                           queue_log=())


def text(scope="`packages/loop/agentflow_loop/foo.py`", required="- None",
         size="S", kind="fix", title="Fix the lint gate", why="A small repair."):
    """A directive body shaped like the workspace's own: numbered sections,
    backticked scope paths, the lint's named fields, a real queue block."""
    return f"""# {title}

**Assignee:** devin. **Size:** {size}.

## 1. Why this exists

{why}

## 2. Scope

- {scope}

## Required from User

{required}

<!-- queue:start -->
## Queue

| Field | Value |
|---|---|
| Status | Queued |
| Assigned to | devin |
| Kind | {kind} |

<!-- queue:end -->
"""


# --- the two rules -----------------------------------------------------------


def test_harness_small_fires_and_names_itself():
    assert ar.match(info(), text()) == "harness-small"


def test_followup_names_itself_when_the_parent_is_live():
    d = info(parent="Parent.md")
    for status in ("Approved", "In progress", "Review", "Done"):
        assert ar.fires("followup-of-approved-parent", d, text(), status)
    assert ar.match(d, text(), "Review") == "followup-of-approved-parent"


def test_a_child_whose_parent_is_draft_is_not_a_followup():
    d = info(parent="Parent.md")
    assert not ar.fires("followup-of-approved-parent", d, text(), "Draft")
    # ...but the same row is still a small harness row.
    assert ar.match(d, text(), "Draft") == "harness-small"


def test_a_parentless_row_is_never_a_followup():
    assert not ar.fires("followup-of-approved-parent", info(), text(), "Done")


def test_enabled_and_unknown_split_the_configured_names():
    assert ar.enabled(["harness-small", "bogus", "followup-of-approved-parent"]) \
        == ("followup-of-approved-parent", "harness-small")
    assert ar.unknown(["harness-small", "bogus"]) == ["bogus"]


# --- the shared requirements -------------------------------------------------


def test_another_repo_never_matches():
    assert ar.match(info(repo="ExampleMCP"), text()) is None


def test_a_protected_repo_never_matches(monkeypatch):
    monkeypatch.setattr(queue_config, "PROTECTED_REPOS", frozenset({"AgentFlow"}))
    assert ar.match(info(), text()) is None


def test_assigned_to_robert_never_matches():
    assert ar.match(info(assigned="robert"), text()) is None


def test_an_urgent_band_never_matches():
    assert ar.match(info(priority="urgent"), text()) is None


@pytest.mark.parametrize("label", ["Draft", "Approved", "In progress", "Review",
                                   "Done", "Blocked", "Superseded"])
def test_any_status_but_queued_never_matches(label):
    assert ar.match(info(label=label), text()) is None


def test_required_from_user_must_say_none():
    assert ar.match(info(), text(required="- a decision on the lanes")) is None
    assert ar.match(info(), text(required="- A credential name")) is None
    # A missing section fails too, and the "None to start" phrasing passes.
    no_req = text().replace("## Required from User\n\n- None\n", "")
    assert ar.match(info(), no_req) is None
    assert ar.match(info(), text(required="- None to start. After merge Robert "
                                          "turns it on in agentflow.toml")) \
        == "harness-small"


def test_size_l_matches_neither_rule():
    assert ar.match(info(), text(size="L")) is None
    assert ar.match(info(parent="Parent.md"), text(size="M"), "Done") \
        == "followup-of-approved-parent"


def test_an_unknown_or_missing_kind_matches_neither():
    assert ar.match(info(), text(kind="build")) is None
    assert ar.match(info(), text(kind="docs")) == "harness-small"


@pytest.mark.parametrize("scope", [
    "`pyproject.toml`", "`uv.lock`", "`deploy/x.service`",
    "`.github/workflows/a.yml`", "`agentflow.toml`",
    "`packages/loop/agentflow_loop/approval_rules.py`",
    "`packages/loop/agentflow_loop/merge_defer.py`",
    "`packages/queue/directive_queue_mcp/queue_block.py`",
    "`packages/queue/directive_queue_mcp/service.py`",
    "`docs/DELEGATION.md`", "`RULES.md`", "`packages/x/AGENTS.md`",
    "`scripts/sandbox.py`", "`x/devin_rules.json`", "`.env`", "`secrets.env`",
    "`assets/logo.png`", "`packages/web/agentflow_web/app.py`",
])
def test_a_deny_path_in_scope_matches_neither(scope):
    assert ar.match(info(), text(scope=scope)) is None


def test_a_scope_line_ref_is_stripped_before_the_deny_check():
    assert ar.match(info(), text(scope="`pyproject.toml:12-30`")) is None


@pytest.mark.parametrize("title", [
    "Deploy the new lane", "Rotate the token store", "Publish the blog",
])
def test_a_never_word_in_the_title_blocks_it(title):
    assert ar.match(info(title=title), text(title=title)) is None


@pytest.mark.parametrize("why", [
    "The run needs a new repo registered.",
    "A deploy step ships it.",
    "A credential is missing.",
    "Service data is misfiled.",
])
def test_a_never_word_in_the_why_paragraph_blocks_it(why):
    assert ar.match(info(), text(why=why)) is None
