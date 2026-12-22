"""Cloud-devin prompt: the repo's real default branch, the per-repo setup
recipe ([cloud_agents.setup]) and the --body-file BOM strip. All offline."""

import subprocess

from agentflow_loop.cloud_agents import base_branch, prompt, spawn_dry_run
from agentflow_loop.cloud_agents import settings as cloud_settings

_ORIGINAL_RULE = ("You are non-interactive: install nothing, ask nothing; a "
                  "refused command is an outcome, report it.")


def _git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True,
                   capture_output=True, text=True)


def _repo_with_origin(tmp_path, branch):
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "-b", branch)
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-b", branch)
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit",
         "--allow-empty", "-m", "init")
    _git(work, "remote", "add", "origin", str(origin))
    _git(work, "push", "origin", branch)
    return work


def test_default_branch_master_via_origin_head(tmp_path):
    work = _repo_with_origin(tmp_path, "master")
    _git(work, "remote", "set-head", "origin", "master")
    assert base_branch.default_branch(work) == "master"


def test_default_branch_main_via_origin_head(tmp_path):
    work = _repo_with_origin(tmp_path, "main")
    _git(work, "remote", "set-head", "origin", "main")
    assert base_branch.default_branch(work) == "main"


def test_default_branch_missing_origin_head_asks_remote(tmp_path):
    work = _repo_with_origin(tmp_path, "master")
    # no `remote set-head`: origin/HEAD is absent, ls-remote answers
    assert base_branch.default_branch(work) == "master"


def test_default_branch_falls_back_to_main(tmp_path):
    bare = tmp_path / "plain"
    bare.mkdir()
    _git(bare, "init", "-b", "master")           # no origin at all
    assert base_branch.default_branch(bare) == "main"
    assert base_branch.default_branch(tmp_path / "absent") == "main"


def _build(setup=()):
    return prompt.build_prompt(
        directive_text="d", persona_text="", repo_url="https://github.com/a/b",
        base_branch="master", branch="directive/x", run_id="r", setup=setup)


def test_prompt_without_setup_keeps_original_wording():
    text = _build()
    assert "Base branch: master" in text
    assert _ORIGINAL_RULE in text
    assert text == prompt.build_prompt(
        directive_text="d", persona_text="", repo_url="https://github.com/a/b",
        base_branch="master", branch="directive/x", run_id="r")


def test_prompt_with_setup_lists_commands():
    text = _build(("cd agents && npm ci", "uv run --with pytest"))
    assert "Setup commands you may run before testing: " \
           "cd agents && npm ci; uv run --with pytest; install nothing else." in text
    assert "install nothing, ask nothing" not in text


def test_secret_scan_still_runs_on_setup():
    try:
        _build(("export K=sk-" + "a" * 40,))
    except ValueError as exc:
        assert "secret-like" in str(exc)
    else:
        raise AssertionError("secret scan skipped")


def _cfg(tmp_path, body):
    f = tmp_path / "agentflow.toml"
    f.write_text(body, encoding="utf-8")

    class S:
        source = f
    return cloud_settings.load(S())


def test_setup_setting_loads_and_rejects_windows_paths(tmp_path):
    cfg = _cfg(tmp_path, """
[cloud_agents.setup]
example-lab = ["cd agents && npm ci", "uv run --with pytest"]
PokeAgent = ["copy C:/roms/x.gb ."]
Empty = []
""")
    assert cfg.setup_for("example-lab") == ("cd agents && npm ci",
                                            "uv run --with pytest")
    assert cfg.setup_for("PokeAgent") == ()
    assert cfg.setup_for("Empty") == ()
    assert cfg.setup_for("Other") == ()
    assert sum("[cloud_agents.setup]" in w for w in cfg.warnings) == 2


def test_no_setup_table_means_empty(tmp_path):
    assert _cfg(tmp_path, "[cloud_agents]\nenabled = false\n").setup == {}


def test_read_body_file_strips_bom(tmp_path):
    f = tmp_path / "b.md"
    f.write_bytes(b"\xef\xbb\xbfhello\n")
    assert spawn_dry_run.read_body_file(f) == "hello\n"


def test_windows_path_forms_all_rejected(tmp_path):
    import json
    bs = chr(92)
    bad = ["cat C:" + bs + "Users" + bs + "x", "cat C:/Users/x",
           "cat " + bs * 2 + "server" + bs + "share" + bs + "x",
           "cat C:foo", "cp d:" + bs + "a ."]
    for cmd in bad:
        f = tmp_path / "agentflow.toml"
        f.write_text("[cloud_agents.setup]\nR = [%s]\n" % json.dumps(cmd),
                     encoding="utf-8")

        class S:
            source = f
        cfg = cloud_settings.load(S())
        assert cfg.setup_for("R") == (), cmd
    f.write_text('[cloud_agents.setup]\nR = ["cd agents && npm ci"]\n',
                 encoding="utf-8")
    assert cloud_settings.load(S()).setup_for("R") == ("cd agents && npm ci",)
