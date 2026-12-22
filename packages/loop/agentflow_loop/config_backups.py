"""The agentflow.toml.bak* overflow ring (Config_Example_Split_And_Backup_Ring).

config.backup() rotates a bounded five-slot ring beside agentflow.toml, but the
timestamped `agentflow.toml.bak-<label>` files from hand edits sit outside it and
were never pruned. prune_backups() caps the whole set: the newest `keep` bak
files stay put, the rest are quarantined to <state_dir>/config-backups/ - a
move, never a delete, the janitor's quarantine rule. The call lives beside the
automatic ring's write (setup.py's config.backup() call); doctor surfaces the
overflow as the `config-backups-outside-ring` finding via doctor_check().
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

#: Glob for every backup of the live toml: config.backup()'s .bak / .bak.N ring
#: slots and the .bak-<label> files hand edits leave behind, in one set.
BACKUP_GLOB = "agentflow.toml.bak*"

#: How many bak files may sit beside the live toml before the rest quarantine.
BACKUP_KEEP = 10


def backups(directory: Path) -> list[Path]:
    """Every agentflow.toml.bak* file in `directory`, newest first by mtime."""
    try:
        found = [p for p in Path(directory).glob(BACKUP_GLOB) if p.is_file()]
    except OSError:
        return []
    return sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)


def stray_backups(directory: Path, keep: int = BACKUP_KEEP) -> list[Path]:
    """The bak files beyond the newest `keep` - the set prune_backups() moves
    and doctor_check() reports."""
    return backups(directory)[keep:]


def _slot(quarantine: Path, name: str) -> Path:
    """A collision-safe destination in `quarantine`: <name>, else <name>-2,
    -3, ... - two prunes can never overwrite each other's files."""
    candidate = quarantine / name
    n = 1
    while candidate.exists():
        n += 1
        candidate = quarantine / f"{name}-{n}"
    return candidate


def prune_backups(directory: Path, keep: int = BACKUP_KEEP,
                  quarantine_dir: Path | None = None) -> list[Path]:
    """Move every agentflow.toml.bak* file beyond the newest `keep` out of
    `directory` into `quarantine_dir` (<state_dir>/config-backups/ from the
    setup call site; <directory>/config-backups/ when unset) and return the
    destinations. Move, never delete - the janitor's quarantine rule. The
    os.rename is atomic for files on the same volume; a cross-volume OSError
    falls back to shutil.move, whose copy+delete still ends in one move."""
    directory = Path(directory)
    quarantine = (Path(quarantine_dir) if quarantine_dir is not None
                  else directory / "config-backups")
    moved = []
    for path in stray_backups(directory, keep):
        quarantine.mkdir(parents=True, exist_ok=True)
        dest = _slot(quarantine, path.name)
        try:
            os.rename(path, dest)
        except OSError:
            shutil.move(str(path), dest)
        moved.append(dest)
    return moved


def doctor_check(settings) -> tuple[bool, str]:
    """doctor's row: FAILs as `config-backups-outside-ring` when more than
    BACKUP_KEEP bak files sit beside the live toml (settings.source)."""
    strays = stray_backups(Path(settings.source).parent)
    if strays:
        return (False,
                f"config backups: {len(strays)} agentflow.toml.bak* file(s) "
                f"beside {Path(settings.source).name} sit beyond the newest "
                f"{BACKUP_KEEP} - the next config write quarantines them to "
                "<state_dir>/config-backups/")
    return (True, f"config backups: within the {BACKUP_KEEP}-file ring")
