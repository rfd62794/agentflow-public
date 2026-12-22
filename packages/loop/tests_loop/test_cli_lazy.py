"""The verb registry is lazy: --help comes from the static table and a verb imports only itself."""

import os
import re
import subprocess
import sys


def _run(code: str, **env) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                          env={**os.environ, "PYTHONUTF8": "1", **env}, timeout=120,
                          encoding="utf-8")


def test_help_lists_every_registered_verb_in_registry_order_with_its_help():
    """`agentflow --help` comes from the static table alone: every verb in registry order,
    each with its help text. This replaced a byte-for-byte help fixture (taken when the
    registry went lazy) that every new verb had to regenerate: it was the most-conflicted
    file on main (18 merge-from-main commits in two days), and it re-encoded VERBS."""
    from agentflow_loop import cli_registry

    out = _run("from agentflow_loop import cli; cli.main(['--help'])", COLUMNS="100")
    assert out.returncode == 0, out.stderr
    choices = re.search(r"\{([^}]*)\}", out.stdout)
    assert choices, out.stdout[:400]
    assert choices.group(1).split(",") == list(cli_registry.VERBS)
    flat = "".join(out.stdout.split())   # argparse wraps, also after hyphens
    for verb, (_target, help_text) in cli_registry.VERBS.items():
        if help_text:
            assert "".join(f"{verb}{help_text}".split()) in flat, verb


def test_one_verb_does_not_import_the_rest():
    code = (
        "import sys\n"
        "import agentflow_loop.cli as cli\n"
        "from agentflow_loop import cli_registry\n"
        "mod = cli_registry.load('mailbox')\n"
        "import argparse\n"
        "sub = argparse.ArgumentParser().add_subparsers(dest='cmd')\n"
        "mod.add_parser(sub)\n"
        "bad = [m for m in ('agentflow_free', 'agentflow_loop.scrub', 'agentflow_loop.silver',\n"
        "                   'agentflow_loop.precheck', 'agentflow_loop.tick') if m in sys.modules]\n"
        "print('BAD', bad)\n"
    )
    out = _run(code)
    assert out.stdout.strip().endswith("BAD []"), out.stdout + out.stderr


def test_personas_alias_reaches_the_persona_parser():
    """`agentflow personas` is a second registry verb served by the `persona` module -
    the alias must parse (PR #1387 review: argparse rejected it 'invalid choice')."""
    out = _run("from agentflow_loop import cli; cli.main(['personas', '--help'])")
    assert out.returncode == 0, out.stderr


def test_egress_hook_installed_when_free_client_is_imported():
    code = (
        "import sys, agentflow_loop\n"
        "assert 'agentflow_free' not in sys.modules\n"
        "from agentflow_free import client\n"
        "print('HOOK', client._egress_prompt('hello') == 'hello')\n"
    )
    assert _run(code).stdout.strip().endswith("HOOK True")


def test_collective_serve_import_skips_the_pulse_stack():
    code = (
        "import sys\n"
        "import agentflow_loop.collective_serve\n"
        "print('BAD', [m for m in ('agentflow_loop.tick', 'agentflow_loop.pulse_steps',\n"
        "      'agentflow_loop.collective', 'agentflow_loop.balance', 'agentflow_board')\n"
        "      if m in sys.modules])\n"
    )
    out = _run(code)
    assert out.stdout.strip().endswith("BAD []"), out.stdout + out.stderr
