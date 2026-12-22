"""docs/QUICKSTART.md may only name verbs and sections that exist.

A stranger-facing quickstart that references a command or config section that
does not exist is worse than none: every `agentflow <verb>` in the doc must be
a real `sub.add_parser` verb in cli.py, and every `[section]` a real top-level
table in agentflow.example.toml or agentflow.advanced.example.toml. The doc
must also carry no install-specific names - it is written for a stranger on a
fresh machine.
"""

import re

from agentflow_loop.config import REPO_ROOT

QUICKSTART = REPO_ROOT / "docs" / "QUICKSTART.md"
CLI = REPO_ROOT / "packages" / "loop" / "agentflow_loop" / "cli.py"
CLI_COMMANDS = REPO_ROOT / "packages" / "loop" / "agentflow_loop" / "cli_commands"
EXAMPLE_TOML = REPO_ROOT / "agentflow.example.toml"
ADVANCED_TOML = REPO_ROOT / "agentflow.advanced.example.toml"


def _cli_verbs() -> set:
    """Top-level verbs: `sub.add_parser("<verb>"` only - the nested parsers
    (mosub, blsub, drsub, ...) hold sub-verbs, not CLI verbs. Verb registration
    lives in cli_commands/ modules since the cli.py split."""
    out = set()
    for path in (CLI, *sorted(CLI_COMMANDS.glob("*.py"))):
        out |= set(re.findall(r"\bsub\.add_parser\(\"([\w-]+)\"",
                              path.read_text(encoding="utf-8")))
    return out


def _toml_sections() -> set:
    """Top-level `[section]` headers across both example files, normalised to
    the part before the first dot - `[[web.pane]]` array headers and
    commented-out sections never match the line-anchored regex."""
    out = set()
    for path in (EXAMPLE_TOML, ADVANCED_TOML):
        for line in path.read_text(encoding="utf-8").splitlines():
            m = re.match(r"\[([\w.]+)\]", line)
            if m:
                out.add(m.group(1).split(".")[0])
    return out


def test_quickstart_exists():
    assert QUICKSTART.is_file()


def test_every_agentflow_verb_in_quickstart_is_real():
    text = QUICKSTART.read_text(encoding="utf-8")
    used = set(re.findall(r"\bagentflow ([\w-]+)", text))
    unknown = used - _cli_verbs()
    assert not unknown, f"QUICKSTART names non-existent verbs: {sorted(unknown)}"


def test_every_toml_section_in_quickstart_is_real():
    text = QUICKSTART.read_text(encoding="utf-8")
    used = set(re.findall(r"\[([\w]+)\]", text))
    unknown = used - _toml_sections()
    assert not unknown, f"QUICKSTART names non-existent sections: {sorted(unknown)}"


def test_quickstart_names_no_specific_install():
    text = QUICKSTART.read_text(encoding="utf-8").lower()
    for word in ("robert", "tower", "dq_actor", "mirror-org"):
        assert word not in text
