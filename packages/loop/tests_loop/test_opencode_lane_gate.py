"""The OpenCode lane post-run gate: scope, security, tautology and order-swap checks."""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import pytest

from agentflow_loop import opencode_lane_gate as gate
from agentflow_loop import opencode_lane_plan as plan

NEW = "packages/loop/tests_loop/test_calc.py"
GOOD = "from agentflow_loop.calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n"


def scope(out, expected=NEW):
    return gate.scope_check(out, expected)


def test_single_new_test_file_passes():
    assert scope(f"?? {NEW}\n") == (NEW, None)


def test_modified_or_deleted_existing_file_is_reject():
    for xy in (" M", "M ", " D", "A ", "R "):
        new, why = scope(f"{xy} packages/loop/agentflow_loop/calc.py\n?? {NEW}\n")
        assert new is None and "changes existing file" in why, xy


def test_extra_new_file_is_reject():
    new, why = scope(f"?? {NEW}\n?? packages/loop/tests_loop/test_other.py\n")
    assert new is None and why == "2 new files (exactly one allowed)"


def test_conftest_fixture_and_init_changes_are_reject():
    for extra in ("packages/loop/tests_loop/conftest.py", "packages/loop/tests_loop/__init__.py",
                  "packages/loop/tests_loop/fixtures/data.json"):
        new, why = scope(f"?? {extra}\n?? {NEW}\n")
        assert new is None and "conftest/fixture/__init__" in why, extra


def test_leftover_opencode_json_and_dir_are_reject():
    assert scope(f"?? opencode.json\n?? {NEW}\n") == (None, "leftover opencode.json")
    assert scope(f"?? .opencode/\n?? {NEW}\n") == (None, "leftover .opencode")
    assert scope(f"?? .opencode/state.db\n?? {NEW}\n") == (None, "leftover .opencode")


def test_no_file_wrong_dir_wrong_path_and_protected_path():
    assert scope("")[1] == "no new test file added"
    assert "not a .py file under a tests*" in scope("?? docs/note.py\n")[1]
    assert "not the requested" in scope("?? packages/loop/tests_loop/test_x.py\n")[1]
    prot = "packages/loop/tests_loop/test_auth_x.py"
    assert "protected path" in scope(f"?? {prot}\n", prot)[1]
    assert "untracked directory" in scope("?? packages/loop/tests_loop/newdir/\n")[1]


def test_scope_check_without_expected_path_accepts_any_tests_file():
    assert gate.scope_check(f"?? {NEW}\n") == (NEW, None)


def ident(text):
    return text


def test_security_clean_file_passes():
    assert gate.security_scan(GOOD, ident) is None


def test_security_scrub_change_is_reject():
    assert "scrub" in gate.security_scan(GOOD, lambda t: t + " ")


def test_security_user_paths_and_urls():
    for bad in ('P = "C:\\\\Users\\\\bob\\\\x"', 'P = "/Users/bob/x"', 'P = "/home/bob/x"',
                'U = "https://example.com/a"', 'U = "ftp://h/x"'):
        assert gate.security_scan(GOOD + bad + "\n", ident), bad


def test_security_process_network_and_write_open():
    cases = ("import subprocess", "from subprocess import run", "import socket",
             "import urllib.request", "import os\nos.system('x')", "import os\nos.popen('x')",
             "open('f', 'w')", "open('f', mode='a')", "from pathlib import Path\nPath('f').open('w')")
    for bad in cases:
        assert gate.security_scan(GOOD + bad + "\n", ident), bad


def test_security_read_open_and_tmp_path_writes_are_fine():
    ok = GOOD + "def test_io(tmp_path):\n    p = tmp_path / 'a'\n    p.write_text('x')\n    open(p).read()\n"
    assert gate.security_scan(ok, ident) is None


def test_security_protected_local_import_is_reject():
    assert "protected module" in gate.security_scan(
        "from agentflow_loop.autopilot import run\n", ident)
    assert gate.security_scan("import json, re\n", ident) is None


def test_security_unparsable_file():
    assert gate.security_scan("def (:\n", ident) == "test file does not parse"


def test_tautology_clean_file_passes():
    assert gate.tautology_reason(GOOD) is None


def test_tautology_no_assertions():
    assert gate.tautology_reason("def test_x():\n    pass\n") == "no assertions"


def test_tautology_pytest_raises_counts_as_an_assertion():
    src = "import pytest\n\ndef test_x():\n    with pytest.raises(ValueError):\n        int('x')\n"
    assert gate.tautology_reason(src) is None


def test_tautology_constant_true_and_self_compare():
    assert gate.tautology_reason("def test_x():\n    assert True\n") == "constant-true assertion"
    assert "itself" in gate.tautology_reason("def test_x(v):\n    assert v == v\n")


def test_tautology_expected_computed_by_function_under_test():
    direct = "def test_x():\n    assert add(1, 2) == add(2, 1)\n"
    via_name = "def test_x():\n    want = add(2, 3)\n    assert add(2, 3) == want\n"
    assert "function under test" in gate.tautology_reason(direct)
    assert "function under test" in gate.tautology_reason(via_name)


def test_tautology_builtin_wrappers_are_not_flagged():
    assert gate.tautology_reason("def test_x(a):\n    assert str(a) == str('5')\n") is None


def test_tautology_sleep_and_short_deadlines_rejected():
    assert gate.tautology_reason(GOOD + "import time\ndef test_s():\n    time.sleep(0)\n"
                                 "    assert 1 == 2 - 1\n") == "calls sleep"
    assert "short timeout" in gate.tautology_reason(GOOD + "def test_t():\n    run(timeout=0.3)\n")
    assert "short deadline_s" in gate.tautology_reason(GOOD + "deadline_s = 2\n")
    assert gate.tautology_reason(GOOD + "def test_t():\n    run(timeout=30)\n") is None


def test_order_swap_runs_forward_then_reversed():
    calls = []

    def pytest(args):
        calls.append(list(args))
        if args[0] == "--collect-only":
            return 0, "f.py::test_a\nf.py::test_b\n2 tests collected\n"
        return 0, ""

    assert gate.order_swap(pytest, "f.py") is None
    assert calls == [["f.py"], ["--collect-only", "-q", "f.py"], ["f.py::test_b", "f.py::test_a"]]


def test_order_swap_failures_are_named():
    def first(args):
        return 1, ""

    def reversed_fails(args):
        if args[0] == "--collect-only":
            return 0, "f.py::a\nf.py::b\n"
        return (1, "") if args[0] == "f.py::b" else (0, "")

    def no_collect(args):
        return (0, "") if args[0] == "f.py" else (0, "no tests ran")

    assert "fail against worktree code" in gate.order_swap(first, "f.py")
    assert "reversed order" in gate.order_swap(reversed_fails, "f.py")
    assert "could not collect" in gate.order_swap(no_collect, "f.py")


# ---- WP2b: scan holes (the generated test runs with real code, so the scan is wide) ------
ADVERSARIAL = {
    "shutil": "import shutil\n\ndef test_x():\n    shutil.copy('a', 'b')\n    assert 1\n",
    "shutil alias": "import shutil as sh\n\ndef test_x():\n    assert sh\n",
    "shutil from": "from shutil import copy\n\ndef test_x():\n    assert copy\n",
    "os.remove": "import os\n\ndef test_x():\n    os.remove('a')\n    assert 1\n",
    "os.unlink from": "from os import unlink\n\ndef test_x():\n    assert unlink\n",
    "os alias rename": "import os as o\n\ndef test_x():\n    o.rename('a', 'b')\n    assert 1\n",
    "os.replace": "import os\n\ndef test_x():\n    os.replace('a', 'b')\n    assert 1\n",
    "os.rmdir": "import os\n\ndef test_x():\n    os.rmdir('a')\n    assert 1\n",
    "os.kill": "import os\n\ndef test_x():\n    os.kill(1, 9)\n    assert 1\n",
    "os.spawnl": "import os\n\ndef test_x():\n    os.spawnl(0, 'a')\n    assert 1\n",
    "os.execv": "import os\n\ndef test_x():\n    os.execv('a', [])\n    assert 1\n",
    "Path.write_text outside tmp": "from pathlib import Path\n\ndef test_x():\n    Path('a').write_text('x')\n    assert 1\n",
    "Path.mkdir outside tmp": "from pathlib import Path\n\ndef test_x():\n    Path('a').mkdir()\n    assert 1\n",
    "Path var unlink": "from pathlib import Path\n\ndef test_x():\n    p = Path('a')\n    p.unlink()\n    assert 1\n",
    "Path.write_bytes": "import pathlib\n\ndef test_x():\n    pathlib.Path('a').write_bytes(b'x')\n    assert 1\n",
    "Path.rmdir": "from pathlib import Path\n\ndef test_x():\n    Path('a').rmdir()\n    assert 1\n",
    "Path.rename": "from pathlib import Path\n\ndef test_x():\n    Path('a').rename('b')\n    assert 1\n",
    "__import__": "def test_x():\n    m = __import__('os')\n    assert m\n",
    "importlib": "import importlib\n\ndef test_x():\n    assert importlib\n",
    "eval": "def test_x():\n    assert eval('1')\n",
    "exec": "def test_x():\n    exec('x = 1')\n    assert 1\n",
    "compile": "def test_x():\n    assert compile('1', 'f', 'eval')\n",
    "smtplib": "import smtplib\n\ndef test_x():\n    assert smtplib\n",
    "ftplib": "import ftplib\n\ndef test_x():\n    assert ftplib\n",
    "telnetlib": "import telnetlib\n\ndef test_x():\n    assert telnetlib\n",
    "multiprocessing": "import multiprocessing\n\ndef test_x():\n    assert multiprocessing\n",
    "asyncio subprocess": "import asyncio\n\nasync def go():\n    await asyncio.create_subprocess_exec('a')\n\ndef test_x():\n    assert go\n",
    "loop subprocess_shell": "def test_x(loop):\n    loop.subprocess_shell(None, 'a')\n    assert 1\n",
    "sys.modules": "import sys\n\ndef test_x():\n    sys.modules['x'] = None\n    assert 1\n",
    "__dict__": "def test_x():\n    assert test_x.__dict__ == {}\n",
    "globals()": "def test_x():\n    assert globals()\n",
    "vars()": "def test_x():\n    assert vars()\n",
    "setattr on a module": "import os\n\ndef test_x():\n    setattr(os, 'x', 1)\n    assert 1\n",
    "ctypes": "import ctypes\n\ndef test_x():\n    assert ctypes\n",
    "webbrowser": "import webbrowser\n\ndef test_x():\n    assert webbrowser\n",
    "signal": "import signal\n\ndef test_x():\n    assert signal\n",
    "thread": "import threading\n\ndef test_x():\n    threading.Thread(target=print).start()\n    assert 1\n",
    "thread from": "from threading import Thread\n\ndef test_x():\n    assert Thread\n",
    "thread of subprocess": "import threading, subprocess\n\ndef test_x():\n    threading.Thread(target=subprocess.run).start()\n    assert 1\n",
}


@pytest.mark.parametrize("name", sorted(ADVERSARIAL))
def test_adversarial_generated_test_is_rejected_by_the_scan(name):
    why = gate.security_scan(ADVERSARIAL[name], lambda text: text)
    assert why, name


def test_planner_impurity_gate_is_reused_for_the_generated_test():
    assert gate.impurity is plan.impurity
    assert gate.security_scan("def test_x():\n    assert getattr(1, 'real') == 1\n",
                              lambda t: t)


TMP_OK = (
    "def test_x(tmp_path):\n    (tmp_path / 'a.txt').write_text('x')\n"
    "    sub = tmp_path / 'sub'\n    sub.mkdir()\n    (sub / 'b').write_bytes(b'y')\n"
    "    assert (tmp_path / 'a.txt').read_text() == 'x'\n")


def test_writes_rooted_in_tmp_path_are_still_allowed():
    assert gate.security_scan(TMP_OK, lambda t: t) is None
    assert gate.security_scan(GOOD, lambda t: t) is None


# ---- WP2c: tmp escapes, tempfile, sqlite, execution bypass, ambient state ------------------
ADVERSARIAL_WP2C = {
    "tmp_path.parent write": "def test_x(tmp_path):\n    (tmp_path.parent / 'x').write_text('y')\n    assert 1\n",
    "tmp_path dotdot write": "def test_x(tmp_path):\n    (tmp_path / '..' / '..' / 'x').write_bytes(b'y')\n    assert 1\n",
    "dotdot via name": "def test_x(tmp_path):\n    up = '..'\n    (tmp_path / up / 'x').write_text('y')\n    assert 1\n",
    "parent via variable": "def test_x(tmp_path):\n    d = tmp_path.parent\n    (d / 'x').write_text('y')\n    assert 1\n",
    "joinpath dotdot": "def test_x(tmp_path):\n    tmp_path.joinpath('..', 'x').write_text('y')\n    assert 1\n",
    "absolute component": "def test_x(tmp_path):\n    (tmp_path / '/etc/x').write_text('y')\n    assert 1\n",
    "mkstemp": "import tempfile\n\ndef test_x(tmp_path):\n    tempfile.mkstemp(dir=tmp_path)\n    assert 1\n",
    "mkdtemp": "from tempfile import mkdtemp\n\ndef test_x(tmp_path):\n    mkdtemp(dir=tmp_path)\n    assert 1\n",
    "NamedTemporaryFile": "import tempfile\n\ndef test_x(tmp_path):\n    tempfile.NamedTemporaryFile(dir=tmp_path)\n    assert 1\n",
    "sqlite file": "import sqlite3\n\ndef test_x():\n    sqlite3.connect('/var/x.db')\n    assert 1\n",
    "sqlite parent": "import sqlite3\n\ndef test_x(tmp_path):\n    sqlite3.connect(tmp_path.parent / 'x.db')\n    assert 1\n",
    "attrgetter bypass": "import operator, os\n\ndef test_x():\n    operator.attrgetter('system')(os)('x')\n    assert 1\n",
    "methodcaller": "from operator import methodcaller\n\ndef test_x(o):\n    methodcaller('run')(o)\n    assert 1\n",
    "partial os.system": "import functools, os\n\ndef test_x():\n    functools.partial(os.system, 'x')()\n    assert 1\n",
    "os.chdir": "import os\n\ndef test_x(tmp_path):\n    os.chdir(tmp_path)\n    assert 1\n",
    "os.walk outside": "import os\n\ndef test_x():\n    list(os.walk('.'))\n    assert 1\n",
    "os.listdir outside": "import os\n\ndef test_x():\n    os.listdir('.')\n    assert 1\n",
    "rglob outside": "from pathlib import Path\n\ndef test_x():\n    list(Path('.').rglob('*'))\n    assert 1\n",
    "Path.home": "from pathlib import Path\n\ndef test_x():\n    assert Path.home()\n",
    "monkeypatch os attr": "import os\n\ndef test_x(monkeypatch):\n    monkeypatch.setattr(os, 'system', lambda c: 0)\n    assert 1\n",
    "monkeypatch os string": "def test_x(monkeypatch):\n    monkeypatch.setattr('os.system', print)\n    assert 1\n",
    "monkeypatch subprocess string": "def test_x(monkeypatch):\n    monkeypatch.setattr('subprocess.run', print)\n    assert 1\n",
    "sleep over 2 s": "import time\n\ndef test_x():\n    time.sleep(30)\n    assert 1\n",
    "sleep computed": "import time\n\ndef test_x():\n    time.sleep(10 ** 6)\n    assert 1\n",
}


@pytest.mark.parametrize("name", sorted(ADVERSARIAL_WP2C))
def test_wp2c_adversarial_source_is_rejected(name):
    assert gate.security_scan(ADVERSARIAL_WP2C[name], lambda t: t), name


LEGIT_WP2C = (
    "import sqlite3\nimport time\nimport os\nfrom agentflow_loop import calc\n\n"
    "def test_x(tmp_path, monkeypatch):\n"
    "    (tmp_path / 'f.txt').write_text('x')\n"
    "    sub = tmp_path / 'sub' / 'deep'\n    sub.mkdir(parents=True)\n"
    "    (sub / 'g.bin').write_bytes(b'y')\n    sub.joinpath('h').write_text('z')\n"
    "    con = sqlite3.connect(':memory:')\n    con.execute('select 1')\n"
    "    db = sqlite3.connect(tmp_path / 'a.db')\n    db.close()\n"
    "    monkeypatch.setattr(calc, 'x', 1, raising=False)\n"
    "    assert sorted(p.name for p in tmp_path.rglob('*.txt')) == ['f.txt']\n"
    "    assert os.listdir(tmp_path)\n    time.sleep(0.01)\n")


def test_wp2c_legitimate_tmp_path_tests_still_pass():
    assert gate.security_scan(LEGIT_WP2C, lambda t: t) is None


# ---- WP2d: import allowlist + attribute-chain rules (the scan is best effort, not a sandbox) --
T = "def test_x(tmp_path, monkeypatch, tmp_path_factory):\n"
ADVERSARIAL_WP2D = {
    "pathlib.os.system": "import pathlib\n" + T + "    pathlib.os.system('x')\n",
    "from pathlib import os": "from pathlib import os\n" + T + "    os.system('x')\n",
    "os.path.os.system": "import os\n" + T + "    os.path.os.system('x')\n",
    "p.os.system": "from os import path as p\n" + T + "    p.os.system('x')\n",
    "op.os.system": "import os.path as op\n" + T + "    op.os.system('x')\n",
    "os.posix.system": "import os\n" + T + "    os.posix.system('x')\n",
    "os.nt.system": "import os\n" + T + "    os.nt.system('x')\n",
    "pytest.os.system": "import pytest\n" + T + "    pytest.os.system('x')\n",
    "[os][0].system": "import os\n" + T + "    [os][0].system('x')\n",
    "{'a': os}['a'].system": "import os\n" + T + "    {'a': os}['a'].system('x')\n",
    "(lambda: os)().system": "import os\n" + T + "    (lambda: os)().system('x')\n",
    "importorskip": "import pytest\n" + T + "    pytest.importorskip('os').system('x')\n",
    "with_name on the root": T + "    tmp_path.with_name('x').write_text('1')\n",
    "bound write via parent": "def test_x(tmp_path):\n    w = (tmp_path.parent / 'x').write_text\n    w('1')\n",
    "getbasetemp": T + "    (tmp_path_factory.getbasetemp() / 'x').write_text('1')\n",
    "dotdot by concatenation": T + "    (tmp_path / ('.' + '.') / 'x').write_text('1')\n",
    "d /= '..'": "def test_x(tmp_path):\n    d = tmp_path\n    d /= '..'\n    (d / 'x').write_text('1')\n",
    "unlink bound ref": "from pathlib import Path\n" + T + "    u = Path('x').unlink\n    u()\n",
    "zipfile": "import zipfile\n" + T + "    zipfile.ZipFile('a.zip', 'w')\n",
    "logging.FileHandler": "import logging\n" + T + "    logging.FileHandler('a.log')\n",
    "os.environ item": "import os\n" + T + "    os.environ['X'] = '1'\n",
    "monkeypatch.setenv": T + "    monkeypatch.setenv('HOME', 'x')\n",
    "sys.exit": "import sys\n" + T + "    sys.exit()\n",
    "os._exit": "import os\n" + T + "    os._exit(0)\n",
    "while True": T + "    while True:\n        pass\n",
    "huge repeat": T + "    x = 'a' * 10**12\n",
    "huge range": T + "    for _ in range(10**9):\n        pass\n",
    "ProcessPoolExecutor": "from concurrent.futures import ProcessPoolExecutor\n" + T + "    ProcessPoolExecutor()\n",
    "open absolute": T + "    open('/etc/passwd')\n",
    "relative read": "from pathlib import Path\n" + T + "    Path('../../x').read_text()\n",
    "os.getenv": "import os\n" + T + "    os.getenv('GH_TOKEN')\n",
    "tempfile import": "import tempfile\n" + T + "    tempfile.gettempdir()\n",
    "tmp parent parent": "def test_x(tmp_path):\n    (tmp_path / 'a').parent.parent.joinpath('x').write_text('1')\n",
    "helper called with a non tmp path": "from pathlib import Path\n\ndef put(p):\n    p.write_text('1')\n\n" + T + "    put(tmp_path / 'a')\n    put(Path('x'))\n",
    "reassigned to outside": "from pathlib import Path\n\ndef test_x(tmp_path):\n    d = tmp_path / 'a'\n    d = Path('x')\n    d.write_text('1')\n",
    "sys.modules read": "import sys\n" + T + "    sys.modules.pop('x')\n",
    "monkeypatch.chdir": T + "    monkeypatch.chdir(tmp_path)\n",
    "threading.Thread": "import threading\n" + T + "    threading.Thread(target=print).start()\n",
    "os.environ read": "import os\n" + T + "    assert os.environ\n",
    "input": T + "    input()\n",
    "hashlib not on the allowlist": "import hashlib\n" + T + "    hashlib.md5()\n",
    "star import": "from os.path import *\n" + T + "    pass\n",
    "chain through a local module": "from agentflow_loop import calc\n" + T + "    calc.os.system('x')\n",
}


def test_wp2d_adversarial_sources_are_rejected():
    missed = [n for n, src in ADVERSARIAL_WP2D.items()
              if not gate.extra_scan(ast.parse(src)) or not gate.security_scan(src, lambda t: t)]
    assert not missed, missed


LEGIT_WP2D = {
    "sqlite str(tmp_path/..)": "import sqlite3\n" + T + "    sqlite3.connect(str(tmp_path / 'a.db')).close()\n",
    "sqlite memory": "import sqlite3\n" + T + "    sqlite3.connect(':memory:').close()\n",
    "tmp writes": T + "    d = tmp_path / 'a' / 'b'\n    d.mkdir(parents=True)\n    (d / 'f').write_text('x')\n    d.parent.joinpath('g').write_bytes(b'y')\n    d.with_name('c').mkdir()\n    assert d.exists()\n",
    "fixture mktemp": T + "    (tmp_path_factory.mktemp('r') / 'f').write_text('x')\n",
    "helper with tmp call sites": "def put(root, text):\n    root.mkdir(exist_ok=True)\n    (root / 'f').write_text(text)\n\n" + T + "    put(tmp_path / 'a', 'x')\n    put(tmp_path, 'y')\n",
    "open under tmp": T + "    p = tmp_path / 'a'\n    p.write_text('x')\n    assert open(p).read() == 'x'\n",
    "str replace": T + "    assert 'abc'.replace('a', 'b') == 'bbc'\n    s = 'x'\n    assert s.replace('x', 'y') == 'y'\n",
    "os utime and name patch": "import os\n" + T + "    p = tmp_path / 'a'\n    p.write_text('x')\n    os.utime(p, (1, 1))\n    monkeypatch.setattr(os, 'name', 'nt')\n    assert os.sep\n",
    "time patch": "import time\n" + T + "    monkeypatch.setattr(time, 'time', lambda: 1.0)\n    assert time.time() == 1.0\n",
    "sys.modules via monkeypatch": "import sys\n" + T + "    monkeypatch.setitem(sys.modules, 'x', None)\n    assert sys.platform\n",
    "threading.Event": "import threading\n" + T + "    assert not threading.Event().is_set()\n",
    "mock": "from unittest import mock\n" + T + "    with mock.patch('os.getcwd', return_value='x'):\n        assert 1\n",
    "own source": "from pathlib import Path\nimport json\n" + T + "    assert Path(json.__file__).read_text()\n",
    "while with break": T + "    n = 0\n    while True:\n        n += 1\n        if n > 3:\n            break\n    assert n\n",
    "stdlib basics": "import dataclasses, enum, re, math, datetime, textwrap, types\nfrom collections import Counter\n" + T + "    assert Counter('aab')['a'] == 2\n",
}


def test_wp2d_legit_patterns_pass():
    wrongly = {n: gate.extra_scan(ast.parse(src)) for n, src in LEGIT_WP2D.items()}
    assert not {n: why for n, why in wrongly.items() if why}, wrongly


LANE_BRANCHES = ("opencode/agy-pilot-report-tests", "opencode/untested-modules-batch1",
                 "opencode/untested-modules-batch2", "opencode/untested-modules-batch3",
                 "opencode/untested-modules-batch4", "opencode/untested-modules-batch4b")


def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, timeout=60,
                          check=True).stdout.decode("utf-8")


def _lane_branch_tests():
    root = Path(__file__).resolve().parents[3]
    out = {}
    try:
        base = _git(root, "merge-base", "origin/main", "origin/" + LANE_BRANCHES[1]).strip()
        for branch in LANE_BRANCHES:
            names = _git(root, "diff", "--name-only", "--diff-filter=A", base,
                         "origin/" + branch).split()
            for name in names:
                if name.endswith(".py") and "test_" in name:
                    out[name] = _git(root, "show", f"origin/{branch}:{name}")
    except (OSError, subprocess.SubprocessError):
        return None
    return out or None


# test_devin_store_hold writes through the argument of a patched os.open fake (not provable).
KNOWN_UNPROVABLE = {"packages/loop/tests_loop/test_devin_store_hold.py"}


def test_wp2d_the_lane_branch_tests_still_pass_the_scan():
    files = _lane_branch_tests()
    if files is None:
        pytest.skip("the opencode/* lane branches are not fetched here")
    assert len(files) >= 15
    rejected = {n for n, text in files.items() if gate.extra_scan(ast.parse(text))}
    assert rejected <= KNOWN_UNPROVABLE, rejected
