"""WP2f: list names with ANY mutation/escape are not provable literals; SQL passed to execute*
must be a plain string constant; setenv values must be tmp-derived or numeric/boolean flags."""

from __future__ import annotations

import ast

from agentflow_loop import opencode_lane_gate as gate

T = "def test_x(tmp_path, monkeypatch):\n"
USE = "    for n in L:\n        (tmp_path / n / 'x').write_text('1')\n"
SQ = "import sqlite3\n" + T + "    c = sqlite3.connect(':memory:')\n"
ADVERSARIAL = {
    "append": T + "    L = ['a']\n    L.append('..')\n" + USE,
    "extend": T + "    L = ['a']\n    L.extend(['..'])\n" + USE,
    "insert": T + "    L = ['a']\n    L.insert(0, '..')\n" + USE,
    "slice assign": T + "    L = ['a']\n    L[:] = ['..']\n" + USE,
    "subscript store": T + "    L = ['a']\n    L[0] = '..'\n" + USE,
    "augassign": T + "    L = ['a']\n    L += ['..']\n" + USE,
    "dunder setitem": T + "    L = ['a']\n    L.__setitem__(0, '..')\n" + USE,
    "alias then mutate": T + "    L = ['a']\n    M = L\n    M.append('..')\n" + USE,
    "helper mutates": "def bad(x):\n    x.append('..')\n\n" + T + "    L = ['a']\n    bad(L)\n" + USE,
    "module global mutated elsewhere": "L = ['a']\n\ndef evil():\n    L.append('..')\n\n"
        + T + "    evil()\n" + USE,
    "global decl": "L = ['a']\n\ndef evil():\n    global L\n    L = ['..']\n\n" + T + "    evil()\n" + USE,
    "mutable default": "def put(root, names=['a']):\n    for n in names:\n        (root / n).mkdir()\n\n"
        + T + "    put(tmp_path)\n",
    "mutable default mutated": "def put(root, names=['a']):\n    names.append('..')\n"
        "    for n in names:\n        (root / n).mkdir()\n\n" + T + "    put(tmp_path)\n",
    "set literal add": T + "    L = {'a'}\n    L.add('..')\n" + USE,
    "globals()": T + "    L = ['a']\n    globals()['L'] = ['..']\n" + USE,
    "sql concat": SQ + "    a = 'att'\n    c.execute(a + 'ach \"/x\" as o')\n",
    "sql replace": SQ + "    c.execute('aXtach \"/x\" as o'.replace('X', 't'))\n",
    "sql chr": SQ + "    c.execute(chr(97) + 'ttach \"/x\" as o')\n",
    "sql bytes": SQ + "    c.execute(bytes([97]).decode() + 'ttach \"/x\" as o')\n",
    "sql fstring": SQ + "    k = 'att'\n    c.execute(f'{k}ach \"/x\" as o')\n",
    "sql percent": SQ + "    c.execute('%sach \"/x\" as o' % 'att')\n",
    "sql variable": SQ + "    q = 'select 1'\n    c.execute(q)\n",
    "executescript var": SQ + "    q = 'select 1'\n    c.executescript(q)\n",
    "executemany var": SQ + "    q = 'select 1'\n    c.executemany(q, [])\n",
    "cursor execute": SQ + "    k = 'att'\n    c.cursor().execute(k + 'ach \"/x\" as o')\n",
    "execute alias": SQ + "    f = c.execute\n    f('att' + 'ach \"/x\" as o')\n",
    "getattr execute": SQ + "    getattr(c, 'execute')('att' + 'ach \"/x\" as o')\n",
    "const attach still bad": SQ + "    c.execute('attach \"/x\" as o')\n",
    "setenv empty": T + "    monkeypatch.setenv('AGENTFLOW_STATE_DIR', '')\n",
    "setenv relative": T + "    monkeypatch.setenv('AGENTFLOW_STATE_DIR', 'state')\n",
}
LEGIT = {
    "tuple of literals": T + "    L = ('a', 'b')\n" + USE,
    "tuple loop": T + "    for n in ('a', 'b'):\n        (tmp_path / n).mkdir()\n",
    "parametrize": "import pytest\n\n@pytest.mark.parametrize('name', ['a', 'b'])\ndef test_x(tmp_path, name):\n    (tmp_path / name).mkdir()\n",
    "list never mutated": T + "    L = ['a', 'b']\n" + USE,
    "list read only": T + "    L = ['a', 'b']\n    assert len(L) == 2\n    assert 'a' in L\n" + USE,
    "tuple default": "def put(root, names=('a',)):\n    for n in names:\n        (root / n).mkdir()\n\n" + T + "    put(tmp_path)\n",
    "sql constants": SQ + "    c.execute('create table t(x)')\n    c.executemany('insert into t values (?)', [(1,)])\n    c.executescript('create table u(y);')\n    c.cursor().execute('select 1')\n",
    "setenv tmp": T + "    monkeypatch.setenv('AGENTFLOW_STATE_DIR', str(tmp_path / 'state'))\n    monkeypatch.setenv('AGENTFLOW_X', '1')\n",
}


def test_wp2f_adversarial_sources_are_rejected():
    ok = [n for n, src in ADVERSARIAL.items() if not gate.extra_scan(ast.parse(src))]
    assert not ok, ok


def test_wp2f_legitimate_sources_still_pass():
    bad = {n: gate.extra_scan(ast.parse(src)) for n, src in LEGIT.items()}
    assert not {n: why for n, why in bad.items() if why}, bad
