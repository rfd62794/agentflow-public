"""mailbox_names: the declared-name union and the relay's dead-letter guard."""

import pytest

from agentflow_loop import mailbox_names
from agentflow_loop.mailbox_relay import RelayError


def _repo(tmp_path, files):
    """A tmp checkout: <repo>/docs/identity/<install>.actors per {install: [names]}."""
    repo = tmp_path / "repo"
    directory = repo / "docs" / "identity"
    directory.mkdir(parents=True)
    for install, names in files.items():
        (directory / f"{install}.actors").write_text(
            "\n".join([install, *names]) + "\n", encoding="utf-8")
    return repo


def test_declared_names_unions_every_actors_file(tmp_path):
    repo = _repo(tmp_path, {"tower-b": ["devin-tower"],
                            "personal-laptop": ["devin-laptop"]})
    got = mailbox_names.declared_names(repo)
    # every install's file contributes its declared names plus its own literal name
    assert {"tower-b", "devin-tower",
            "personal-laptop", "devin-laptop"} <= got
    assert mailbox_names.declared_names(tmp_path / "absent") == set()


def test_check_declared_refuses_a_name_nobody_declared(tmp_path):
    repo = _repo(tmp_path, {"tower-b": ["devin-tower"]})
    mailbox_names.check_declared("devin-tower", repo)                  # declared: passes
    for ok in ("all", "agent:01J0TEST00000000000000AAAA", "work:w1"):
        mailbox_names.check_declared(ok, repo)                         # routed kinds pass
    mailbox_names.check_declared("roster-name", repo, ["roster-name"])  # relay_agents pass
    with pytest.raises(RelayError, match="no install declares nobody-here"):
        mailbox_names.check_declared("nobody-here", repo)
    with pytest.raises(RelayError):
        mailbox_names.check_declared("nobody-here", repo, ["someone-else"])
    with pytest.raises(RelayError):
        mailbox_names.check_declared("NOT A NAME", repo)


def test_recipients_expands_all_and_named_only(tmp_path):
    names = mailbox_names._recipients
    assert names("devin", {"devin", "claude-cloud"}) == {"devin"}
    assert names("all", {"devin", "claude-cloud"}) == {"devin", "claude-cloud"}
    assert names("NOT A NAME", {"devin"}) == set()
    members = {"devin": [{"id": "A", "work_id": "w1"}],
               "claude-cloud": [{"id": "B", "work_id": "w2"}]}
    assert names("agent:A", {"devin"}, members) == {"devin"}
    assert names("work:w1", set(), members) == {"devin"}
    assert names("agent:A", {"devin"}) == set()         # no roster: nobody's inbox gets a copy
