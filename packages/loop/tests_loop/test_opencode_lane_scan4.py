"""WP2e: string-evaluating stdlib names (typing.get_type_hints...) and tmp_path path components
must be rejected by the OpenCode lane scan; legitimate shapes still pass."""

from __future__ import annotations

import ast

from agentflow_loop import opencode_lane_gate as gate

T = "def test_x(tmp_path, monkeypatch):\n"
EVAL = '__import__("os").getpid()'
ADVERSARIAL = {
    "get_type_hints": f"import typing\ndef f(a: '{EVAL}'): ...\n" + T + "    typing.get_type_hints(f)\n",
    "from typing import get_type_hints": f"from typing import get_type_hints\ndef f(a: '{EVAL}'): ...\n" + T + "    get_type_hints(f)\n",
    "alias get_type_hints": f"import typing as t\ndef f(a: '{EVAL}'): ...\n" + T + "    t.get_type_hints(f)\n",
    "ForwardRef": "import typing\n" + T + f"    typing.ForwardRef('{EVAL}')._evaluate({{}}, {{}}, frozenset())\n",
    "evaluate_forward_ref": "import typing\n" + T + f"    typing.evaluate_forward_ref(typing.List['x'])\n",
    "forward ref via subscript": "import typing\n" + T + f"    typing.List['{EVAL}'].__args__[0]._evaluate({{}}, {{}}, frozenset())\n",
    "make_dataclass": "import dataclasses, typing\n" + T + f"    typing.get_type_hints(dataclasses.make_dataclass('C', [('a', '{EVAL}')]))\n",
    "make_dataclass alone": "import dataclasses\n" + T + f"    dataclasses.make_dataclass('C', [('a', '{EVAL}')])\n",
    "string.Formatter": "import string\n" + T + "    string.Formatter().vformat('{0.__class__}', (1,), {})\n",
    "singledispatch": f"import functools\n" + T + f"    @functools.singledispatch\n    def g(a): ...\n    def h(a: '{EVAL}'): ...\n    g.register(h)\n",
    "typing.sys": "import typing\n" + T + "    typing.sys.modules\n",
    "tmp_path / f'{n}' ('..')": T + "    n = '..'\n    (tmp_path / f'{n}' / 'x').write_text('1')\n",
    "tmp_path / n ('..')": T + "    n = '..'\n    (tmp_path / n / 'x').write_text('1')\n",
    "tmp_path / d['a']": T + "    d = {'a': '..'}\n    (tmp_path / d['a'] / 'x').write_text('1')\n",
    "helper component": "def up():\n    return '..'\n\n" + T + "    (tmp_path / up() / 'x').write_text('1')\n",
    "helper component 2": "def f(a):\n    return a\n\n" + T + "    (tmp_path / f('..') / 'x').write_text('1')\n",
    "joinpath(*)": T + "    tmp_path.joinpath(*['..']).joinpath('x').write_text('1')\n",
    "f-string sep injection": T + "    n = '../..'\n    (tmp_path / f'a{n}').mkdir()\n",
    "parameter component": "def put(tmp_path, n):\n    (tmp_path / n).mkdir()\n\n" + T + "    put(tmp_path, '..')\n",
    "absolute component": T + "    (tmp_path / '/etc' / 'x').write_text('1')\n",
    "drive component": T + "    (tmp_path / 'C:/x').write_text('1')\n",
    "ATTACH": "import sqlite3\n" + T + "    c = sqlite3.connect(':memory:')\n    c.execute(\"ATTACH DATABASE '/tmp/x.db' AS o\")\n",
    "ATTACH via variable": "import sqlite3\n" + T + "    c = sqlite3.connect(':memory:')\n    q = \"attach '/tmp/x.db' as o\"\n    c.execute(q)\n",
    "ATTACH split": "import sqlite3\n" + T + "    c = sqlite3.connect(':memory:')\n    c.execute('ATT' + 'ACH /tmp/x.db AS o')\n",
    "VACUUM INTO": "import sqlite3\n" + T + "    c = sqlite3.connect(':memory:')\n    c.execute(\"VACUUM INTO '/tmp/x.db'\")\n",
    "setenv abs": T + "    monkeypatch.setenv('AGENTFLOW_STATE_DIR', '/etc')\n",
    "setenv computed": T + "    import_me = input\n    monkeypatch.setenv('AGENTFLOW_STATE_DIR', str(tmp_path.parent))\n",
    "os.utime outside": "import os\n" + T + "    os.utime('/etc/hosts', (1, 1))\n",
    "os.stat outside": "import os\n" + T + "    os.stat('/etc/hosts')\n",
    "glob ../": T + "    list(tmp_path.glob('../*'))\n",
    "rglob /": T + "    list(tmp_path.rglob('/etc/*'))\n",
    "glob nested ..": T + "    list(tmp_path.glob('a/../../*'))\n",
    "glob variable": T + "    p = input\n    list(tmp_path.glob(p))\n",
}

LEGIT = {
    "typing annotations": "from __future__ import annotations\nimport typing\nfrom typing import Any, Optional, TYPE_CHECKING, cast\nif TYPE_CHECKING:\n    pass\n\ndef f(a: Optional[int] = None) -> typing.List[Any]:\n    return cast('list', [a])\n\n" + T + "    assert f(1) == [1]\n",
    "dataclass": "import dataclasses\nfrom dataclasses import dataclass, field\n\n@dataclass\nclass C:\n    a: int = field(default=1)\n\n" + T + "    assert dataclasses.asdict(C()) == {'a': 1}\n",
    "string consts": "import string\n" + T + "    assert string.digits\n",
    "functools": "import functools\n\n@functools.lru_cache(maxsize=None)\ndef g(a):\n    return a\n\n" + T + "    assert g(1) == 1\n",
    "literal components": T + "    (tmp_path / 'a' / 'b').mkdir(parents=True)\n    (tmp_path / 'a' / 'b.txt').write_text('1')\n    assert list(tmp_path.glob('a/*.txt'))\n",
    "loop and enumerate components": T + "    for n in ('a', 'b'):\n        (tmp_path / n).mkdir()\n    for i, t in enumerate('xy'):\n        (tmp_path / f'c{i}').mkdir()\n        (tmp_path / str(i)).mkdir()\n",
    "helper params with literal call sites": "def mk(root, names=('z',)):\n    for n in names:\n        (root / n).mkdir()\n\n" + T + "    mk(tmp_path, ['a', 'b'])\n    mk(tmp_path / 'q')\n",
    "parametrize components": "import pytest\n\n@pytest.mark.parametrize('name', ['a', 'b'])\ndef test_x(tmp_path, name):\n    (tmp_path / name).mkdir()\n",
    "sqlite in tmp": "import sqlite3\n" + T + "    c = sqlite3.connect(str(tmp_path / 'a.db'))\n    c.execute('create table t(x)')\n    c.close()\n",
    "setenv tmp and literal": T + "    monkeypatch.setenv('AGENTFLOW_STATE_DIR', str(tmp_path / 'state'))\n    monkeypatch.setenv('AGENTFLOW_X', '1')\n",
    "utime and stat under tmp": "import os\n" + T + "    p = tmp_path / 'a'\n    p.write_text('x')\n    os.utime(p, (1, 1))\n    assert os.stat(p)\n",
}


def test_wp2e_adversarial_sources_are_rejected():
    ok = [n for n, src in ADVERSARIAL.items() if not gate.extra_scan(ast.parse(src))]
    assert not ok, ok


def test_wp2e_legitimate_sources_still_pass():
    bad = {n: gate.extra_scan(ast.parse(src)) for n, src in LEGIT.items()}
    assert not {n: why for n, why in bad.items() if why}, bad
