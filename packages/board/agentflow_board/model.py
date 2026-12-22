"""The board file: one install's projects, read and edited without losing a single comment.

The file is hand-edited by Robert and full of comments, so every agent edit goes through
ruamel.yaml's round-trip mode. A plain yaml.dump would silently drop all of them.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap

TIERS = ("active", "infra", "parked", "external", "done", "archived", "untriaged")
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


@dataclass
class Project:
    """One board entry: its name, tier, optional path and repo, and the text fields."""

    name: str
    tier: str
    path: str | None = None
    repo: str | None = None
    what: str = ""
    next: str = ""
    waiting: list[str] = field(default_factory=list)
    repos: list[str] = field(default_factory=list)

    def folders(self) -> set[str]:
        """The repo folder names this project covers (what the queue calls a repo)."""
        out = set(self.repos)
        if self.path:
            out.add(Path(self.path).name)
        if self.repo:
            out.add(self.repo.split("/")[-1])
        return out


def _yaml() -> YAML:
    y = YAML()          # round-trip
    y.preserve_quotes = True
    y.width = 4096      # never re-wrap Robert's long lines
    y.indent(mapping=2, sequence=4, offset=2)
    return y


class Board:
    """The board file as round-trip data, read and edited while keeping its comments."""

    def __init__(self, path: Path, data: CommentedMap, newline: str = "\n"):
        """Wrap parsed board data; newline is the line ending used when saving."""
        self.path = Path(path)
        self._data = data
        self._newline = newline      # keep the file's own line endings (CRLF on Windows checkouts)

    @classmethod
    def load(cls, path: Path) -> "Board":
        """Read the board file, keeping its line endings, and ensure a projects list exists."""
        raw = Path(path).read_bytes()
        newline = "\r\n" if b"\r\n" in raw else "\n"
        data = _yaml().load(raw.decode("utf-8").replace("\r\n", "\n")) or CommentedMap()
        data.setdefault("projects", [])
        return cls(Path(path), data, newline)

    def save(self) -> None:
        """Write the board to a .tmp file beside it, then replace the board file with it."""
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8", newline=self._newline) as handle:
            _yaml().dump(self._data, handle)
        os.replace(tmp, self.path)

    # ------------------------------------------------------------------ reading

    def setting(self, key: str, default=None):
        """Return the top-level board value for key, or default when it is absent."""
        return self._data.get(key, default)

    def github_owners(self) -> list[str]:
        """Return the github_owners list plus github_owner, without duplicates."""
        owners = list(self._data.get("github_owners") or [])
        single = self._data.get("github_owner")
        if single and single not in owners:
            owners.append(single)
        return owners

    def _raw(self, name: str) -> CommentedMap:
        for item in self._data["projects"]:
            if item.get("name") == name:
                return item
        raise KeyError(name)

    def projects(self) -> list[Project]:
        """Return every project on the board, in file order."""
        return [self._to_project(item) for item in self._data["projects"]]

    def project(self, name: str) -> Project:
        """Return the project with this name; raises KeyError when there is none."""
        return self._to_project(self._raw(name))

    @staticmethod
    def _to_project(item) -> Project:
        return Project(
            name=str(item.get("name", "")), tier=str(item.get("tier", "untriaged")),
            path=item.get("path"), repo=item.get("repo"), what=item.get("what") or "",
            next=item.get("next") or "", waiting=list(item.get("waiting") or []),
            repos=list(item.get("repos") or []),
        )

    @property
    def focus(self) -> str | None:
        """The focus project name, or None when the focus key is unset or empty."""
        return self._data.get("focus") or None

    @focus.setter
    def focus(self, name: str | None) -> None:
        """Set focus to a known project, or remove the focus key when given None."""
        if name is None:
            self._data.pop("focus", None)
            return
        self._raw(name)                       # KeyError for an unknown project
        if "focus" in self._data:
            self._data["focus"] = name
        else:
            self._data.insert(0, "focus", name)   # top of the file, where Robert will look

    # ------------------------------------------------------------------ editing

    def add_project(self, name: str, *, tier: str = "untriaged", path: str | None = None,
                    repo: str | None = None) -> None:
        """Append a project entry; raises ValueError for an unknown tier or a duplicate name."""
        if tier not in TIERS:
            raise ValueError(f"unknown tier {tier!r}")
        if any(item.get("name") == name for item in self._data["projects"]):
            raise ValueError(f"project {name!r} is already on the board")
        item = CommentedMap(name=name, tier=tier)
        if path:
            item["path"] = path
        if repo:
            item["repo"] = repo
        self._data["projects"].append(item)

    def set_path(self, name: str, path: str) -> None:
        """Set the path of the named project; raises KeyError when it is unknown."""
        self._raw(name)["path"] = path

    def drop_path(self, name: str) -> None:
        """Remove the path of the named project, if it has one."""
        self._raw(name).pop("path", None)

    def set_tier(self, name: str, tier: str) -> None:
        """Set the tier of the named project; raises ValueError for an unknown tier."""
        if tier not in TIERS:
            raise ValueError(f"unknown tier {tier!r}")
        self._raw(name)["tier"] = tier

    def set_what(self, name: str, what: str) -> None:
        """Set the what text of the named project."""
        self._raw(name)["what"] = what

    def add_ignore(self, folder: str, note: str) -> None:
        """Record folder with its note under ignore_folders, creating the mapping if needed."""
        ignore = self._data.get("ignore_folders")
        if ignore is None:
            ignore = CommentedMap()
            self._data["ignore_folders"] = ignore
        ignore[folder] = note

    def add_housekeeping(self, text: str) -> None:
        """Add text to the housekeeping list, creating the list if needed; skips duplicates."""
        items = self._data.get("housekeeping")
        if items is None:
            self._data["housekeeping"] = [text]
        elif text not in items:
            items.append(text)


def commit_edit(path: Path, message: str) -> bool:
    """Commit only the board file, so each automatic edit is its own entry in history.

    Returns False when there was nothing to commit or the folder is not a git repo.
    """
    path = Path(path)
    folder = str(path.parent)

    def git(*args):
        return subprocess.run(["git", "-C", folder, *args], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                              creationflags=_NO_WINDOW)

    if git("diff", "--quiet", "--", path.name).returncode == 0:
        return False
    if git("add", "--", path.name).returncode != 0:
        return False
    return git("commit", "-q", "-m", message, "--", path.name).returncode == 0
