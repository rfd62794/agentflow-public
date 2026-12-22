"""The OpenCode lane planner: every candidate gate, the caps and determinism."""

from __future__ import annotations

from agentflow_loop import opencode_lane_plan as plan

PURE = "\n".join(["def add(a, b):", "    return a + b", ""]
                 + [f"# filler {i}" for i in range(25)])
CFG = {"allowed_repos": ["AgentFlow"]}
BS = chr(92)


def row(path="packages/loop/agentflow_loop/calc.py", source=PURE, **kw):
    base = {"repo": "AgentFlow", "path": path, "source": source, "tests": []}
    base.update(kw)
    return base


def names(rows, cfg=CFG, **kw):
    return [t.path for t in plan.plan_lane_tasks(rows, cfg, **kw)]


def test_pure_untested_module_is_planned_with_derived_names():
    (task,) = plan.plan_lane_tasks([row()], CFG)
    assert task.repo == "AgentFlow"
    assert task.slug == "packages-loop-agentflow-loop-calc"
    assert task.test_path == "packages/loop/tests_loop/test_calc.py"
    assert task.lines == len(PURE.splitlines())


def test_banned_imports_are_rejected():
    for imp in ("import subprocess", "import socket", "import requests",
                "import urllib.request", "from http import client",
                "import ctypes", "import winreg"):
        assert names([row(source=imp + "\n" + PURE)]) == [], imp


def test_os_spawn_and_write_calls_rejected_even_with_file_io_for_spawn():
    for call in ("os.system('x')", "os.popen('x')", "os.remove('x')",
                 "os.rename('a','b')", "os.makedirs('d')"):
        src = f"import os\n{PURE}\ndef f():\n    {call}\n"
        assert names([row(source=src)]) == [], call
    spawn = f"import os\n{PURE}\ndef f():\n    os.system('x')\n"
    assert names([row(source=spawn)], {**CFG, "allow_file_io": True}) == []


def test_write_open_and_path_writes_rejected_by_default():
    for body in ("open('f', 'w')", "open('f', mode='a')", "open('f', 'rb+')",
                 "open('f', m)", "p.write_text('x')", "p.touch()"):
        src = f"{PURE}\ndef g(p, m=None):\n    {body}\n"
        assert names([row(source=src)]) == [], body


def test_read_open_is_fine():
    src = f"{PURE}\ndef g():\n    return open('f').read()\n"
    assert len(names([row(source=src)])) == 1


def test_file_io_allowed_only_by_explicit_cfg():
    src = f"{PURE}\ndef g(p):\n    p.write_text('x')\n    open('f', 'w')\n"
    assert names([row(source=src)]) == []
    assert len(names([row(source=src)], {**CFG, "allow_file_io": True})) == 1
    # network stays banned even with file io on
    bad = "import socket\n" + src
    assert names([row(source=bad)], {**CFG, "allow_file_io": True}) == []


def test_dynamic_calls_and_unparsable_source_rejected():
    assert names([row(source=PURE + "\ndef g(s):\n    return eval(s)\n")]) == []
    assert names([row(source="def broken(:\n" + PURE)]) == []


def test_module_without_public_api_rejected():
    src = "\n".join(["def _a():", "    return 1"] + ["# x"] * 25)
    assert names([row(source=src)]) == []


def test_existing_test_reference_or_unknown_rejects():
    assert names([row(tests=["tests_loop/test_calc.py"])]) == []
    unknown = row()
    del unknown["tests"]
    assert names([unknown]) == []


def test_size_cap_and_floor():
    big = PURE + "\n" + "\n".join("# pad" for _ in range(250))
    assert names([row(source=big)]) == []
    assert names([row(source="def f():\n    return 1\n")]) == []
    exactly = "\n".join(["def f():", "    return 1"] + ["#"] * 248)
    assert len(exactly.splitlines()) == 250
    assert len(names([row(source=exactly)])) == 1
    assert names([row(source=exactly + "\n#")]) == []


def test_declared_line_count_cannot_understate_size():
    assert names([row(lines=400)]) == []


def test_larger_cap_is_cfg_only_and_clamped_to_300():
    src = "\n".join(["def f():", "    return 1"] + ["#"] * 288)  # 290 lines
    assert names([row(source=src)]) == []
    assert len(names([row(source=src)], {**CFG, "max_lines": 300})) == 1
    huge = "\n".join(["def f():", "    return 1"] + ["#"] * 348)  # 350 lines
    assert names([row(source=huge)], {**CFG, "max_lines": 9999}) == []


def test_protected_paths_default_tokens():
    for p in ("packages/loop/agentflow_loop/auth_helper.py",
              "packages/loop/agentflow_loop/secrets_cmd.py",
              "packages/loop/agentflow_loop/identity.py",
              "packages/loop/agentflow_loop/credential_store.py",
              "packages/loop/agentflow_loop/token_bucket.py",
              "packages/loop/agentflow_loop/autopilot_x.py",
              "packages/loop/agentflow_loop/merge_gate.py",
              "packages/loop/agentflow_loop/verify_lane_fit.py",
              "packages/core/agentflow_core/anything.py",
              "PACKAGES/LOOP/Auth/x.py"):
        assert names([row(path=p)]) == [], p


def test_protected_globs_only_add_never_remove():
    assert len(names([row()])) == 1
    assert names([row()], {**CFG, "protected_globs": ["packages/loop/*"]}) == []
    # an attempt to "remove" a default by passing an unrelated list changes nothing
    limits = plan.lane_limits({"protected_globs": ["docs/*"]})
    assert "packages/core/*" in limits["protected_globs"]
    assert "docs/*" in limits["protected_globs"]
    assert names([row(path="packages/core/agentflow_core/x.py")],
                 {**CFG, "protected_globs": []}) == []


def test_repo_must_be_allowed_and_default_is_none():
    assert names([row(repo="Other")]) == []
    assert names([row()], {}) == []
    assert names([row()], {"allowed_repos": []}) == []
    assert names([row()], None) == []


def test_non_source_files_rejected():
    for p in ("packages/loop/tests_loop/test_x.py", "packages/loop/agentflow_loop/__init__.py",
              "packages/loop/agentflow_loop/conftest.py", "README.md",
              "packages/loop/agentflow_loop/test_helper.py"):
        assert names([row(path=p)]) == [], p


def test_per_pass_and_per_day_caps():
    rows = [row(path=f"packages/loop/agentflow_loop/m{i}.py") for i in range(6)]
    assert len(names(rows)) == 1                      # default per_pass
    assert len(names(rows, {**CFG, "per_pass": 3})) == 3
    assert len(names(rows, {**CFG, "per_pass": 3}, done_today=3)) == 1  # 4 - 3
    assert names(rows, {**CFG, "per_pass": 3}, done_today=4) == []
    assert names(rows, {**CFG, "per_pass": 3}, done_today=99) == []
    assert len(names(rows, {**CFG, "per_pass": 4, "per_day": 2}, done_today=1)) == 1


def test_ordering_smallest_first_then_path_and_deterministic():
    small = PURE
    bigger = PURE + "\n#a\n#b"
    rows = [row(path="packages/loop/agentflow_loop/zz.py", source=small),
            row(path="packages/loop/agentflow_loop/big.py", source=bigger),
            row(path="packages/loop/agentflow_loop/aa.py", source=small)]
    cfg = {**CFG, "per_pass": 3}
    first = names(rows, cfg)
    assert first == ["packages/loop/agentflow_loop/aa.py",
                     "packages/loop/agentflow_loop/zz.py",
                     "packages/loop/agentflow_loop/big.py"]
    assert names(list(reversed(rows)), cfg) == first


def test_malformed_rows_are_ignored_not_raised():
    assert names([None, "x", {"repo": "AgentFlow"}, row()]) == [
        "packages/loop/agentflow_loop/calc.py"]


def test_explain_reasons_are_stable_strings():
    limits = plan.lane_limits(CFG)
    assert plan.explain(row(), limits) is None
    assert plan.explain(row(repo="X"), limits) == "repo not allowed"
    assert plan.explain(row(path="packages/loop/agentflow_loop/auth.py"),
                        limits) == "protected path"
    assert plan.explain(row(tests=["t"]), limits) == "already has a test"
    assert plan.explain(row(source="import socket\n" + PURE),
                        limits) == "not pure: imports socket"


def test_planner_does_not_mutate_inputs():
    rows = [row()]
    snapshot = [dict(r) for r in rows]
    cfg = {**CFG, "protected_globs": ["x/*"]}
    plan.plan_lane_tasks(rows, cfg)
    assert rows == snapshot and cfg["protected_globs"] == ["x/*"]


def test_derive_test_path_and_dotted_name():
    assert plan.derive_test_path("packages/loop/agentflow_loop/a.py") == \
        "packages/loop/tests_loop/test_a.py"
    assert plan.derive_test_path("src/a.py") == "tests/test_a.py"
    assert plan.dotted_name("packages/loop/agentflow_loop/a.py") == "agentflow_loop.a"
    assert plan.module_slug("Packages\\Loop\\A_b.py") == "packages-loop-a-b"


def impure(body, cfg=CFG, header=""):
    src = f"{header}\n{PURE}\ndef g(p=None, m=None):\n    {body}\n"
    return names([row(source=src)], cfg) == []


def test_aliased_and_from_imported_os_calls_rejected():
    for header, body in (("import os as o", "o.system('x')"),
                         ("import os as o", "o.remove('x')"),
                         ("from os import system", "system('x')"),
                         ("from os import system as s", "s('x')"),
                         ("from os import remove", "remove('x')"),
                         ("from os import unlink as u", "u('x')"),
                         ("import os", "os.execv('a', [])"),
                         ("import os", "os.spawnl(0, 'a')"),
                         ("import os\nalias = os", "alias.kill(1, 9)"),
                         ("import os", "f = os.system")):
        assert impure(body, header=header), (header, body)
    assert plan.impurity("from os import *\n") == "star import from os"


def test_dynamic_import_and_banned_modules_rejected():
    for header, body in (("import importlib", "importlib.import_module('subprocess')"),
                         ("from importlib import import_module", "import_module('x')"),
                         ("import builtins", "builtins.open('f', 'w')"),
                         ("", "__import__('subprocess')"),
                         ("import os", "getattr(os, 'system')('x')"),
                         ("", "exec('x')"), ("", "eval('1')"), ("", "compile('1', 'f', 'eval')"),
                         ("import pickle", "pickle.loads(b'')"),
                         ("import marshal", "marshal.loads(b'')"),
                         ("import shelve", "shelve.open('x')"),
                         ("import socketserver", "pass"),
                         ("import http.server", "pass"), ("import ftplib", "pass"),
                         ("import smtplib", "pass"), ("import ctypes", "pass"),
                         ("import multiprocessing as mp", "mp.Pool()"),
                         ("import asyncio.subprocess", "pass"),
                         ("import subprocess as sp", "sp.run(['x'])"),
                         ("from subprocess import run", "run(['x'])"),
                         ("from urllib.request import urlopen", "urlopen('x')"),
                         ("import shutil", "shutil.rmtree('x')")):
        assert impure(body, header=header), (header, body)
    assert plan.impurity("import shutil\nshutil.rmtree('x')\n", allow_file_io=True) \
        == "calls shutil.rmtree"
    assert plan.impurity("import subprocess\n", allow_file_io=True) == "imports subprocess"


def test_aliased_write_open_rejected_but_reads_and_unrelated_names_pass():
    for header, body in (("from io import open as op", "op('f', 'w')"),
                         ("import io", "io.open('f', mode='a')"),
                         ("", "o = open\n    o('f', 'w')"),
                         ("from pathlib import Path as P", "P('x').write_text('y')")):
        assert impure(body, header=header), (header, body)
    assert not impure("return open('f').read()")
    assert not impure("return code.x + http + requests", header="")
    assert not impure("return os.path.join('a', 'b')", header="import os")
    assert plan.impurity("def f(:\n") == "source does not parse"
    assert plan.impurity("x = 1\x00") == "source does not parse"


def test_file_io_option_allows_tmp_style_io_but_never_process_or_network():
    cfg = {**CFG, "allow_file_io": True}
    assert not impure("os.remove('x')", cfg, header="import os")
    assert not impure("open('f', 'w')", cfg)
    assert impure("o.system('x')", cfg, header="import os as o")
    assert impure("pass", cfg, header="import socket")


def test_protected_path_forms_are_normalised():
    for p in ("./packages/core/x.py", "C:/r/packages/core/x.py",
              BS.join(["C:", "r", "packages", "core", "x.py"]), "PACKAGES/CORE/x.py",
              BS.join(["packages", "core", "x.py"]), "/home/u/repo/packages/core/x.py",
              "packages//core/./x.py", "packages/loop/../core/x.py",
              "../outside.py", "C:/r/no_marker/x.py", "/etc/x.py", "", "packages/a\n/b.py"):
        assert plan.is_protected(p), p
        assert names([row(path=p)]) == [], p
    assert not plan.is_protected("./packages/loop/agentflow_loop/calc.py")
    assert not plan.is_protected(BS.join(["C:", "r", "packages", "loop", "agentflow_loop",
                                          "calc.py"]))


def test_default_globs_cover_gates_lane_files_docs_and_d01():
    for p in ("packages/loop/agentflow_loop/heavy_gate.py",
              "packages/loop/agentflow_loop/scrub.py",
              "packages/loop/agentflow_loop/opencode_agent_x.py",
              "packages/loop/agentflow_loop/opencode_lane_step.py",
              "packages/loop/agentflow_loop/pilot_test_gate.py",
              "packages/loop/agentflow_loop/pilot_test_mutation.py",
              "packages/loop/agentflow_loop/safe_merge.py",
              "packages/loop/agentflow_loop/queue_block_x.py",
              "packages/loop/agentflow_loop/git_locks.py",
              "packages/loop/agentflow_loop/power.py",
              "packages/loop/agentflow_loop/pulse_steps/verify_x.py",
              "packages/loop/agentflow_loop/heavy_gate",
              "docs/identity/x.py", "docs/autopilot/x.py", ".github/workflows/x.py",
              "approvers/x.py", "packages/loop/ProtectedApp/x.py",
              "C:/GitHub/ProtectedLists/packages/loop/x.py", "protectedlists/a/x.py"):
        assert plan.is_protected(p), p
    assert not plan.is_protected("packages/loop/agentflow_loop/calc.py")
    assert not plan.is_protected("docs/guide/x.py")


def test_cfg_globs_cannot_remove_new_defaults():
    limits = plan.lane_limits({"protected_globs": []})
    for g in ("packages/core/**", "**/heavy_gate.py", ".github/**",
              "**/ProtectedApp/**", "**/ProtectedLists/**"):
        assert g in limits["protected_globs"], g
    assert plan.is_protected("packages/loop/agentflow_loop/heavy_gate.py", [])
