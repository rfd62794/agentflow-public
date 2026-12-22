"""agentflow_core.domain.repo_exclusion.decide: the pure exclusion rule
(Strict_Pools_And_Tower_Names_1_Repo_Exclusion_Directive)."""

import pytest

from agentflow_core.domain.repo_exclusion import decide, normalize


def test_an_absent_key_allows_everything():
    """excluded == () (the default) is today's behaviour: every repo, even an
    unnamable one, is allowed on every install."""
    assert decide("RFD_YT_Engine", "tower-b", ()).allowed
    assert decide("AgentFlow", "tower-b", ()).allowed
    assert decide("", "tower-b", ()).allowed


@pytest.mark.parametrize("repo", [
    "RFD_YT_Engine",
    "rfd62794/RFD_YT_Engine",          # an owner prefix never hides the name
    "C:\\Github\\RFD_YT_Engine",       # a local path folds to the folder name
    "C:/Github/RFD_YT_Engine",
    "rfd_yt_engine",
    "RFD_YT_ENGINE",
])
def test_an_excluded_repo_is_refused_case_and_prefix_insensitive(repo):
    v = decide(repo, "tower-b", ("RFD_YT_Engine",))
    assert not v.allowed
    assert "exclusion rule" in v.reason
    assert "tower-b" in v.reason and repo in v.reason


def test_the_exclusion_entries_normalize_too():
    """A list entry carrying an owner or different case still matches."""
    assert not decide("RFD_YT_Engine", "tower-b",
                      ("rfd62794/rfd_yt_engine",)).allowed


def test_an_unlisted_repo_is_allowed():
    v = decide("AgentFlow", "tower-b",
               ("RFDGameStudio", "RFD_IT_Services_Site", "RFD_Blog_Engine",
                "RFD_YT_Engine"))
    assert v.allowed and v.reason == ""


def test_a_malformed_value_refuses_every_repo():
    """excluded=None means the key was present but not a list of strings -
    fail closed on ALL repos, including ones the list would have allowed."""
    for repo in ("AgentFlow", "RFD_YT_Engine", "anything"):
        v = decide(repo, "tower-b", None)
        assert not v.allowed
        assert "malformed" in v.reason and "tower-b" in v.reason
        assert "fail closed" in v.reason


def test_an_unnamable_repo_is_refused_when_exclusions_exist():
    """An empty repo name cannot be proven allowed - refuse; the reason still
    names the rule and the install."""
    v = decide("", "tower-b", ("RFD_YT_Engine",))
    assert not v.allowed and "exclusion rule" in v.reason
    assert "tower-b" in v.reason
    assert not decide("   ", "tower-b", ("RFD_YT_Engine",)).allowed
    assert not decide("/", "tower-b", ("RFD_YT_Engine",)).allowed


def test_normalize_folds_owner_path_and_case():
    assert normalize("rfd62794/RFD_YT_Engine") == "rfd_yt_engine"
    assert normalize("C:\\Github\\RFD_YT_Engine") == "rfd_yt_engine"
    assert normalize("RFD_YT_Engine/") == "rfd_yt_engine"
    assert normalize("  Mixed_Case  ") == "mixed_case"
    assert normalize("") == ""
