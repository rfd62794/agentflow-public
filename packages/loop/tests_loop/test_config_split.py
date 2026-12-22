"""Config_Example_Split_And_Backup_Ring: the shipped example config is two files -
agentflow.example.toml (the sections a fresh install needs) and
agentflow.advanced.example.toml (every opt-in section, verbatim) - plus the
agentflow.toml.bak* overflow prune that quarantines hand-edit backups to
<state_dir>/config-backups/ and doctor's config-backups-outside-ring finding.
"""

import os
import tomllib
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import config, config_backups, doctor
from agentflow_loop.config_schema import CoreConfigDocument

CORE = config.REPO_ROOT / "agentflow.example.toml"
ADVANCED = config.REPO_ROOT / "agentflow.advanced.example.toml"


def _tables(path: Path) -> set[str]:
    """The dotted table paths a TOML doc defines: `[accounts.claude]` yields
    `accounts` and `accounts.claude`; scalar keys and commented-out headers
    yield nothing."""
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    stack: list[tuple[tuple[str, ...], dict]] = [((), raw)]
    while stack:
        prefix, table = stack.pop()
        for key, value in table.items():
            if isinstance(value, dict):
                name = prefix + (key,)
                found.add(".".join(name))
                stack.append((name, value))
    return found


def test_both_example_files_parse():
    tomllib.loads(CORE.read_text(encoding="utf-8"))
    tomllib.loads(ADVANCED.read_text(encoding="utf-8"))


def test_sections_partition():
    """Every `[section]` the readers in config.py know sits in exactly one of the
    two files: the split duplicates nothing and drops nothing - the union is
    exactly the set the single file documented."""
    core, adv = _tables(CORE), _tables(ADVANCED)
    assert core == {
        "install", "approvers", "repos", "accounts", "accounts.claude",
        "accounts.devin", "plugins", "schedule", "limits", "budget",
    }
    assert adv == {
        "queue", "identity", "dispatch", "sandbox", "wip", "verify",
        "verify.recipes", "verify.recipes.RFDGameStudio",
        "verify.recipes.RFDGameStudio.timeouts", "free", "pulse",
        "pulse.ports", "collective", "mailbox", "cli", "features", "board",
        "audit", "kill", "janitor", "janitor.kinds", "janitor.caps",
        "review", "review.checks", "verify_lane", "chat", "chat.telegram",
        "chat.slack", "web", "economics", "context", "specialists", "power",
        "power.profiles", "power.profiles.relocate",
        "power.profiles.overnight", "orders", "core",
    }
    assert not core & adv
    # every section the readers in config.py know is present in at most one of
    # the two files ([sandbox] is documented but newer than _KNOWN_SECTIONS, so
    # the check runs known -> partition, never documented -> known)
    for name in config._KNOWN_SECTIONS | set(config._KNOWN_KEYS):
        assert not (name in core and name in adv), name


def test_core_alone_validates():
    """A config built from the core example alone passes the boundary schema and
    strict validation: no reader requires a key only the advanced file documents."""
    raw = tomllib.loads(CORE.read_text(encoding="utf-8"))
    CoreConfigDocument.model_validate(raw)
    assert config._validate_strict(raw) == []


def test_prune_quarantines(tmp_path):
    """prune_backups keeps the newest `keep` bak files and moves - never deletes -
    the rest into the quarantine dir; the live toml and everything else in the
    directory is untouched."""
    live = tmp_path / "agentflow.toml"
    live.write_text("[install]\n", encoding="utf-8")
    other = tmp_path / "other.toml"
    other.write_text("x = 1\n", encoding="utf-8")
    ring = tmp_path / "agentflow.toml.bak"
    ring.write_text("ring\n", encoding="utf-8")
    for i in range(12):
        p = tmp_path / f"agentflow.toml.bak-hand-{i:02d}"
        p.write_text(f"v{i}\n", encoding="utf-8")
        os.utime(p, (1_000_000 + i, 1_000_000 + i))
    os.utime(ring, (2_000_000, 2_000_000))          # newest: always kept
    quarantine = tmp_path / "state" / "config-backups"

    moved = config_backups.prune_backups(tmp_path, keep=10, quarantine_dir=quarantine)

    remaining = sorted(p.name for p in tmp_path.glob("agentflow.toml.bak*"))
    assert remaining == (["agentflow.toml.bak"]
                         + [f"agentflow.toml.bak-hand-{i:02d}" for i in range(3, 12)])
    assert len(moved) == 3
    assert all(p.parent == quarantine for p in moved)
    for i in range(3):                              # the three oldest moved, whole
        assert (quarantine / f"agentflow.toml.bak-hand-{i:02d}").read_text() == f"v{i}\n"
    assert live.read_text() == "[install]\n" and other.read_text() == "x = 1\n"
    # idempotent: a second pass sees a clean ring and moves nothing
    assert config_backups.prune_backups(tmp_path, keep=10,
                                        quarantine_dir=quarantine) == []


def test_doctor_bak_finding(tmp_path):
    """More than BACKUP_KEEP bak files beside the live toml is the
    config-backups-outside-ring finding; at or under the cap it stays ok."""
    toml_path = tmp_path / "agentflow.toml"
    toml_path.write_text("[install]\n", encoding="utf-8")
    st = SimpleNamespace(source=toml_path)
    assert doctor._classify(config_backups.doctor_check(st)[1], 1)[0] == \
        "config-backups-outside-ring"
    for i in range(config_backups.BACKUP_KEEP + 1):
        (tmp_path / f"agentflow.toml.bak-{i:02d}").write_text("x\n", encoding="utf-8")
    ok, message = config_backups.doctor_check(st)
    assert not ok
    check_id, severity, hint = doctor._classify(message, 1)
    assert check_id == "config-backups-outside-ring" and severity == "warn"
