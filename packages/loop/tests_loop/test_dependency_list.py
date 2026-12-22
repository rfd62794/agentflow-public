"""The dependency list (docs/dependencies.toml) stays current with the repo.

The first tests run the real check over this checkout: a PR that adds a package, an
import, a command, a Terraform provider or a network host without listing it fails here.
The rest build a tiny fake repo to prove each scan actually catches what it claims to.
"""
from __future__ import annotations

import json
import textwrap
from pathlib import Path

from agentflow_loop import deplist

ROOT = Path(__file__).resolve().parents[3]


def test_repo_uses_nothing_off_the_list():
    problems = deplist.check(ROOT)
    assert not problems, "\n".join(problems)


def test_dependencies_page_is_generated_from_the_list():
    expected = deplist.render(deplist.load(ROOT))
    actual = (ROOT / deplist.DOC_PATH).read_text(encoding="utf-8")
    assert actual == expected, "docs/DEPENDENCIES.md is stale: uv run python -m agentflow_loop.deplist --write"


def test_terraform_is_approved_by_robert():
    tf = next(d for d in deplist.load(ROOT)["dep"] if d["name"] == "terraform")
    assert tf["status"] in ("in-use", "approved")
    assert tf["approved_by"] == "Robert"


def test_avoid_list_holds_litellm_and_mcp_agent_mail():
    avoid = {d["name"] for d in deplist.load(ROOT)["dep"] if d["status"] == "avoid"}
    assert {"litellm", "mcp-agent-mail"} <= avoid


# ---------------------------------------------------------------- fake repo checks

BASE_LIST = """
schema = 1
[ignore_hosts]
"json-schema.org" = "schema id"

[[dep]]
name = "pyyaml"
kind = "python"
status = "in-use"
license = "MIT"
purpose = "yaml"
reason = "configs"
imports = ["yaml"]
approved_by = "grandfathered"
approved_on = "2026-12-07"

[[dep]]
name = "hatchling"
kind = "python"
status = "in-use"
license = "MIT"
purpose = "build"
reason = "build backend"
approved_by = "grandfathered"
approved_on = "2026-12-07"

[[dep]]
name = "git"
kind = "cli"
status = "in-use"
license = "GPL-2.0"
purpose = "git"
reason = "core"
commands = ["git"]
approved_by = "grandfathered"
approved_on = "2026-12-07"

[[dep]]
name = "GitHub"
kind = "service"
status = "in-use"
license = "terms"
purpose = "repos"
reason = "code lives there"
hosts = ["github.com"]
approved_by = "grandfathered"
approved_on = "2026-12-07"

[[dep]]
name = "litellm"
kind = "python"
status = "avoid"
license = "MIT"
purpose = "gateway"
reason = "compromised releases"
imports = ["litellm"]
added_by = "an overseer"
added_on = "2026-12-13"
"""


def _repo(tmp_path: Path, code: str = "", deps=("pyyaml>=6",), extra_list: str = "") -> Path:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "dependencies.toml").write_text(BASE_LIST + extra_list, encoding="utf-8")
    pkg = tmp_path / "packages" / "demo"
    (pkg / "demo").mkdir(parents=True)
    (pkg / "pyproject.toml").write_text(textwrap.dedent(f"""
        [project]
        name = "demo"
        dependencies = {json.dumps(list(deps))}
        [build-system]
        requires = ["hatchling"]
    """), encoding="utf-8")
    (pkg / "demo" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "demo" / "core.py").write_text(
        "import subprocess, yaml\n"
        "subprocess.run(['git', 'status'])\n"
        "URL = 'https://github.com/x'\n" + textwrap.dedent(code), encoding="utf-8")
    return tmp_path


def test_clean_fake_repo_passes(tmp_path):
    assert deplist.check(_repo(tmp_path)) == []


def test_undeclared_package_fails(tmp_path):
    problems = deplist.check(_repo(tmp_path, deps=("pyyaml>=6", "requests==2.0")))
    assert any("'requests'" in p for p in problems)


def test_unlisted_import_fails(tmp_path):
    problems = deplist.check(_repo(tmp_path, code="import requests\n"))
    assert any("module 'requests'" in p for p in problems)


def test_unlisted_command_fails(tmp_path):
    problems = deplist.check(_repo(tmp_path, code="subprocess.run(['C:/bin/Terraform.exe', 'plan'])\n"))
    assert any("command 'terraform'" in p for p in problems)


def test_unlisted_which_fails(tmp_path):
    problems = deplist.check(_repo(tmp_path, code="import shutil\nshutil.which('ntfy')\n"))
    assert any("command 'ntfy'" in p for p in problems)


def test_unlisted_host_fails_but_ip_localhost_and_ignored_pass(tmp_path):
    code = ("A = 'https://api.example.org/v1'\nB = 'http://127.0.0.1:8080'\n"
            "C = 'http://localhost'\nD = 'https://json-schema.org/x'\n")
    problems = deplist.check(_repo(tmp_path, code=code))
    assert [p for p in problems if "host" in p] == [p for p in problems if "'api.example.org'" in p]
    assert any("'api.example.org'" in p for p in problems)


def test_unlisted_node_package_and_provider_fail(tmp_path):
    root = _repo(tmp_path)
    (root / "packages" / "ext").mkdir()
    (root / "packages" / "ext" / "package.json").write_text('{"dependencies": {"left-pad": "1"}}')
    (root / "infra").mkdir()
    (root / "infra" / "versions.tf").write_text('terraform {\n required_providers {\n'
                                                 '  aws = { source = "hashicorp/aws" }\n }\n}\n')
    problems = deplist.check(root)
    assert any("'left-pad'" in p for p in problems)
    assert any("'hashicorp/aws'" in p for p in problems)


def test_avoided_package_fails_even_if_declared(tmp_path):
    problems = deplist.check(_repo(tmp_path, deps=("pyyaml", "litellm"), code="import litellm\n"))
    assert any("avoid list but declared" in p for p in problems)
    assert any("avoid list but imported" in p for p in problems)


def test_entry_without_reason_fails(tmp_path):
    extra = """
[[dep]]
name = "requests"
kind = "python"
status = "approved"
license = "Apache-2.0"
purpose = "http"
approved_by = "an overseer"
approved_on = "2026-12-13"
"""
    problems = deplist.check(_repo(tmp_path, extra_list=extra))
    assert any("requests" in p and "needs a reason" in p for p in problems)


def test_avoid_entry_needs_reason_and_who_added_it(tmp_path):
    extra = """
[[dep]]
name = "badpkg"
kind = "python"
status = "avoid"
license = "?"
purpose = "x"
"""
    problems = deplist.check(_repo(tmp_path, extra_list=extra))
    assert any("badpkg" in p and "needs a reason" in p for p in problems)
    assert any("badpkg" in p and "added_by" in p for p in problems)


def test_stale_in_use_entry_fails(tmp_path):
    extra = """
[[dep]]
name = "requests"
kind = "python"
status = "in-use"
license = "Apache-2.0"
purpose = "http"
reason = "calls"
imports = ["requests"]
approved_by = "an overseer"
approved_on = "2026-12-13"
"""
    problems = deplist.check(_repo(tmp_path, extra_list=extra))
    assert any("'requests' is marked in-use but nothing" in p for p in problems)


def test_test_files_only_count_real_subprocess_calls(tmp_path):
    root = _repo(tmp_path)
    tests = root / "packages" / "demo" / "tests_demo"
    tests.mkdir()
    (tests / "test_x.py").write_text(
        "import subprocess\nfake = run(['pretend-tool'])\nsubprocess.run(['realtool'])\n")
    problems = deplist.check(root)
    assert any("'realtool'" in p for p in problems)
    assert not any("pretend-tool" in p for p in problems)


# ---------------------------------------------------- review findings (PR #1516)

def test_check_works_in_a_checkout_under_dot_worktrees(tmp_path):
    lane = tmp_path / ".worktrees" / "AgentFlow--lane"
    lane.mkdir(parents=True)
    extra = """
[[dep]]
name = "hashicorp/google"
kind = "terraform-provider"
status = "in-use"
license = "MPL-2.0"
purpose = "gcp"
reason = "infra"
approved_by = "grandfathered"
approved_on = "2026-12-09"
"""
    root = _repo(lane, extra_list=extra)
    (root / "infra").mkdir()
    (root / "infra" / "versions.tf").write_text(
        'terraform {\n required_providers {\n  google = { source = "hashicorp/google" }\n }\n}\n'
        'module "m" {\n source = "ns/name/provider"\n}\n')
    assert deplist.check(root) == []


def test_bom_files_are_read_and_a_broken_file_is_reported(tmp_path):
    root = _repo(tmp_path)
    core = root / "packages" / "demo" / "demo" / "bom.py"
    core.write_bytes("﻿import requests\n".encode("utf-8"))
    pp = root / "packages" / "demo" / "pyproject.toml"
    pp.write_bytes(b"\xef\xbb\xbf" + pp.read_bytes())
    (root / "packages" / "demo" / "demo" / "broken.py").write_text("def (:\n")
    problems = deplist.check(root)
    assert any("module 'requests'" in p for p in problems)
    assert any("broken.py does not parse" in p for p in problems)


def test_pytest_plugin_loaded_with_dash_p_must_be_listed(tmp_path):
    root = _repo(tmp_path)
    (root / "pyproject.toml").write_text('[tool.pytest.ini_options]\naddopts = "-p no:cacheprovider -p anyio"\n')
    problems = deplist.check(root)
    assert any("pytest plugin 'anyio'" in p for p in problems)
    assert not any("cacheprovider" in p for p in problems)


def test_avoided_package_in_uv_lock_fails(tmp_path):
    root = _repo(tmp_path)
    (root / "uv.lock").write_text('version = 1\n\n[[package]]\nname = "litellm"\nversion = "1.0"\n')
    assert any("uv.lock resolves it" in p for p in deplist.check(root))


def test_argv_built_away_from_the_call_is_seen(tmp_path):
    code = "def args(src):\n    return ['rsync', '--archive', src]\n"
    assert any("command 'rsync'" in p for p in deplist.check(_repo(tmp_path, code=code)))


def test_container_image_in_infra_must_be_listed(tmp_path):
    root = _repo(tmp_path)
    (root / "infra").mkdir()
    (root / "infra" / "submit.py").write_text(
        "STEP = {'name': 'python:3.12-slim'}\nHUB = '127.0.0.1:8789'\n"
        "AT = '02:00'\nPEER = 'tower:8789'\nSSH = 'host.ts.net:22'\n")
    problems = deplist.check(root)
    assert [p for p in problems if "image" in p] == [p for p in problems if "'python:3.12-slim'" in p]
    assert any("image 'python:3.12-slim'" in p for p in problems)


def test_images_in_tuples_defaults_attributes_and_conditionals_are_seen(tmp_path):
    root = _repo(tmp_path)
    (root / "infra").mkdir()
    (root / "infra" / "build.py").write_text(
        "IMAGES = ('alpine:3.20',)\n"
        "PROFILE_IMAGES = {'py': 'debian:12'}\n"
        "def build(*, image: str = 'ubuntu:24.04'):\n    pass\n"
        "class R:\n    def __init__(self, x):\n        self.image = 'busybox:1.36'\n"
        "        run(image='redis:7' if x else 'nginx:1.27')\n")
    problems = deplist.check(root)
    for img in ("alpine:3.20", "debian:12", "ubuntu:24.04", "busybox:1.36", "redis:7", "nginx:1.27"):
        assert any(f"image '{img}'" in p for p in problems), img


def test_check_keeps_no_parse_state_afterwards(tmp_path):
    from agentflow_loop import deplist_scan
    root = _repo(tmp_path, code="import json\n")
    (root / "packages" / "demo" / "demo" / "bad.py").write_text("def (:\n")
    assert any("bad.py" in p for p in deplist.check(root))
    assert not deplist_scan._UNPARSED and not deplist_scan._SIBLING and deplist_scan._SHARED is None


def test_go_argv_and_powershell_probe_are_seen(tmp_path):
    root = _repo(tmp_path)
    (root / "tools" / "setup").mkdir(parents=True)
    (root / "tools" / "setup" / "w.go").write_text('var a = []string{"winget", "install"}\n'
                                                   'p, _ := e.find("choco", nil)\n')
    (root / "install").mkdir()
    (root / "install" / "b.ps1").write_text("if (Get-Command uv) { }\n")
    problems = deplist.check(root)
    assert any("command 'winget'" in p for p in problems)
    assert any("command 'choco'" in p for p in problems)
    assert any("command 'uv'" in p for p in problems)


def test_a_local_file_does_not_hide_a_same_named_package_elsewhere(tmp_path):
    root = _repo(tmp_path, code="import watchdog\n")
    other = root / "packages" / "demo" / "demo" / "cli"
    other.mkdir()
    (other / "__init__.py").write_text("")
    (other / "watchdog.py").write_text("")
    assert any("module 'watchdog'" in p for p in deplist.check(root))


def test_links_in_docstrings_are_not_dependencies(tmp_path):
    code = 'def f():\n    """See https://docs.example.org/page."""\n    return "https://api.example.net"\n'
    problems = deplist.check(_repo(tmp_path, code=code))
    assert any("'api.example.net'" in p for p in problems)
    assert not any("docs.example.org" in p for p in problems)
