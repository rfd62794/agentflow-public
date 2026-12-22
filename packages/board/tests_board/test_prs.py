import json
import os
from pathlib import Path

from agentflow_board import model, prs


def make(tmp_path: Path, projects: str) -> model.Board:
    root = tmp_path / "ws"
    root.mkdir(exist_ok=True)
    p = tmp_path / "projects.yaml"
    p.write_text(f"scan_roots: [{root.as_posix()}]\ngithub_owners: [me]\nprojects:\n{projects}",
                 encoding="utf-8")
    return model.Board.load(p)


ALPHA_PRS = [
    {"number": 7, "title": "Add thing", "url": "https://github.com/me/Alpha/pull/7",
     "headRefName": "feat/thing", "author": {"login": "devin"}, "isDraft": False},
    {"number": 3, "title": "WIP", "url": "https://github.com/me/Alpha/pull/3",
     "headRefName": "wip", "author": {"login": "robert"}, "isDraft": True},
]
BETA_PRS = [
    {"number": 1, "title": "First", "url": "https://github.com/me/Beta/pull/1",
     "headRefName": "b", "author": {"login": "devin"}, "isDraft": False},
]
TWO_REPOS = ("  - {name: Alpha, tier: active, repo: me/Alpha}\n"
             "  - {name: Beta, tier: parked, repo: me/Beta}\n")


def read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_collect_writes_the_prs_with_the_project_name_sorted(tmp_path):
    b = make(tmp_path, TWO_REPOS)
    replies = {"me/Alpha": json.dumps(ALPHA_PRS), "me/Beta": json.dumps(BETA_PRS)}
    path = prs.collect(b, tmp_path / "state", list_prs=lambda slug: replies[slug])
    data = read(path)
    assert data["generated_at"]
    assert [(p["repo"], p["number"]) for p in data["prs"]] == \
        [("me/Alpha", 3), ("me/Alpha", 7), ("me/Beta", 1)]
    wip = data["prs"][0]
    assert wip["project"] == "Alpha" and wip["title"] == "WIP"
    assert wip["author"] == "robert" and wip["draft"] is True and wip["branch"] == "wip"
    assert wip["url"] == "https://github.com/me/Alpha/pull/3"


def test_the_default_list_asks_gh_for_more_than_thirty(monkeypatch):
    asked = []
    monkeypatch.setattr(prs, "_gh", lambda *a: asked.append(a) or "[]")
    prs._list_prs("o/r")
    assert int(asked[0][asked[0].index("--limit") + 1]) > 50


# ---------------------------------------------------------------------------
# per-owner GH_TOKEN override (2026-12-09): a repo only a second logged-in
# `gh` account can see must not need a global `gh auth switch` first.
# ---------------------------------------------------------------------------

def test_repo_owner_reads_the_owner_out_of_a_repo_flag():
    assert prs._repo_owner(("pr", "list", "--repo", "rfd62794/AgentFlow")) == "rfd62794"


def test_repo_owner_is_none_without_a_repo_flag():
    assert prs._repo_owner(("pr", "list")) is None


def test_repo_owner_reads_the_owner_out_of_a_repo_equals_flag():
    assert prs._repo_owner(("pr", "list", "--repo=rfd62794/AgentFlow")) == "rfd62794"


def test_repo_owner_reads_the_owner_out_of_short_dash_r():
    assert prs._repo_owner(("pr", "list", "-R", "rfd62794/AgentFlow")) == "rfd62794"


def test_repo_owner_reads_the_owner_out_of_a_host_prefixed_repo_value():
    assert prs._repo_owner(("pr", "list", "--repo", "github.com/rfd62794/AgentFlow")) == "rfd62794"


def test_repo_owner_reads_the_owner_out_of_a_bare_gh_api_repos_path():
    # _repo_tree's call shape: no --repo flag at all, owner/repo embedded
    # in the api path itself (2026-12-09 review finding: this call was
    # silently falling through to the active account with no override).
    assert prs._repo_owner(("api", "repos/rfd62794/AgentFlow/git/trees/abc123?recursive=1")) == "rfd62794"


def test_repo_owner_reads_the_owner_out_of_a_full_url_gh_api_path():
    assert prs._repo_owner(
        ("api", "https://api.github.com/repos/rfd62794/AgentFlow/git/trees/abc123")
    ) == "rfd62794"


def test_gh_env_is_none_without_an_owner(monkeypatch):
    monkeypatch.setenv("GH_TOKEN_RFD62794", "tok")
    assert prs._gh_env(None) is None


def test_gh_env_is_none_when_no_override_is_configured_for_that_owner(monkeypatch):
    monkeypatch.delenv("GH_TOKEN_SOMEOWNER", raising=False)
    assert prs._gh_env("someowner") is None


def test_gh_env_overrides_gh_token_for_a_configured_owner(monkeypatch):
    monkeypatch.setenv("GH_TOKEN_RFD62794", "tok-value")
    env = prs._gh_env("rfd62794")
    assert env is not None
    assert env["GH_TOKEN"] == "tok-value"
    assert env["PATH"] == os.environ["PATH"]  # inherits the rest of the env unchanged


def test_gh_env_key_normalizes_non_alnum_owner_chars(monkeypatch):
    monkeypatch.setenv("GH_TOKEN_MY_ORG", "tok")
    assert prs._gh_env("my-org")["GH_TOKEN"] == "tok"


def test_gh_passes_the_owner_scoped_env_to_subprocess(monkeypatch):
    monkeypatch.setenv("GH_TOKEN_RFD62794", "tok-value")
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["env"] = kwargs.get("env")
        class R:
            returncode = 0
            stdout = "[]"
        return R()

    monkeypatch.setattr(prs.subprocess, "run", fake_run)
    prs._gh("pr", "list", "--repo", "rfd62794/AgentFlow")
    assert captured["env"]["GH_TOKEN"] == "tok-value"


def test_gh_passes_no_env_override_for_an_unconfigured_owner(monkeypatch):
    monkeypatch.delenv("GH_TOKEN_MIRROR_USER", raising=False)
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["env"] = kwargs.get("env")
        class R:
            returncode = 0
            stdout = "[]"
        return R()

    monkeypatch.setattr(prs.subprocess, "run", fake_run)
    prs._gh("pr", "list", "--repo", "mirror-user/AgentFlow")
    assert captured["env"] is None


def test_a_failing_repo_does_not_lose_the_others(tmp_path):
    b = make(tmp_path, TWO_REPOS)
    path = prs.collect(b, tmp_path / "state",
                       list_prs=lambda slug: None if slug == "me/Alpha" else json.dumps(BETA_PRS))
    data = read(path)
    assert [(p["repo"], p["number"]) for p in data["prs"]] == [("me/Beta", 1)]


def test_malformed_json_for_a_repo_is_skipped(tmp_path):
    b = make(tmp_path, TWO_REPOS)
    path = prs.collect(b, tmp_path / "state",
                       list_prs=lambda slug: "{not json" if slug == "me/Alpha"
                       else json.dumps(BETA_PRS))
    data = read(path)
    assert [(p["repo"], p["number"]) for p in data["prs"]] == [("me/Beta", 1)]


def test_two_projects_sharing_a_slug_list_it_once_and_the_first_names_it(tmp_path):
    b = make(tmp_path, "  - {name: Alpha, tier: active, repo: me/Same}\n"
                       "  - {name: AlphaSub, tier: parked, repo: me/Same}\n")
    calls = []

    def lister(slug):
        calls.append(slug)
        return json.dumps([{"number": 2, "title": "t", "url": "https://github.com/me/Same/pull/2",
                            "headRefName": "b", "author": {"login": "devin"}, "isDraft": False}])

    data = read(prs.collect(b, tmp_path / "state", list_prs=lister))
    assert calls == ["me/Same"]
    assert data["prs"][0]["project"] == "Alpha"


def test_each_pr_is_annotated_with_its_deletion_count(tmp_path):
    b = make(tmp_path, "  - {name: Alpha, tier: active, repo: me/Alpha}\n")
    items = [{"number": 7, "title": "t", "url": "https://github.com/me/Alpha/pull/7",
              "headRefName": "b", "baseRefName": "main", "author": {"login": "d"},
              "isDraft": False}]
    calls = []

    def counts(slug, number, base):
        calls.append((slug, number, base))
        return (3823, 4)

    data = read(prs.collect(b, tmp_path / "state",
                            list_prs=lambda slug: json.dumps(items), deletion_counts=counts))
    assert calls == [("me/Alpha", 7, "main")]
    assert data["prs"][0]["deleted_files"] == 4
    assert "deletion_note" not in data["prs"][0]


def test_a_mass_deletion_pr_carries_the_note(tmp_path):
    b = make(tmp_path, "  - {name: Alpha, tier: active, repo: me/Alpha}\n")
    items = [{"number": 9, "title": "first", "url": "https://github.com/me/Alpha/pull/9",
              "headRefName": "wip", "baseRefName": "main", "author": {"login": "d"},
              "isDraft": False}]
    data = read(prs.collect(b, tmp_path / "state",
                            list_prs=lambda slug: json.dumps(items),
                            deletion_counts=lambda slug, n, base: (3823, 3812)))
    pr = data["prs"][0]
    assert pr["deleted_files"] == 3812
    assert pr["deletion_note"] == "mass deletion: 3812 of 3823 files (99.7%)"


def test_a_pr_whose_counts_fail_is_kept_unannotated(tmp_path):
    b = make(tmp_path, "  - {name: Alpha, tier: active, repo: me/Alpha}\n")
    data = read(prs.collect(b, tmp_path / "state",
                            list_prs=lambda slug: json.dumps(ALPHA_PRS),
                            deletion_counts=lambda slug, n, base: None))
    assert len(data["prs"]) == 2
    assert all("deleted_files" not in p and "deletion_note" not in p for p in data["prs"])
