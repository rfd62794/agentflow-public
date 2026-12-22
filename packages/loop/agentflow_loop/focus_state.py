"""Focus levels: how hard the board's focus binds admission (hyper-focus spec §1, §2.1).

`agentflow_board.focus` (soft focus) only orders - it "never drops or adds
anything". This file is the level record that lets a focus *hold*: `state_dir /
"focus.json"`, written by `agentflow focus <project> --level hard|hyper` or the
chat verb, never by editing agentflow.toml:

    {"level": "hard", "since": "<iso>", "until": "<iso or absent>",
     "set_by": "robert-via-cli"}

`until` is optional and expiry is a read-time check - nothing needs a timer.
A missing or unreadable file, an expired record, or a level this binary does
not know is `soft`, never an error. `current()` re-derives from `Board.focus` +
this file on every read: `off` when no project is focused (a leftover record
under an unfocused board is nothing), `soft` when a project is focused but no
live record exists, otherwise the stored level. power.py's power.json is the
pattern - a different state file with a different key set, so the shape is
copied, not imported.
"""

from __future__ import annotations

import json
import os
import tomllib
from datetime import datetime, timedelta
from pathlib import Path

LEVELS = ("hard", "hyper")
STATE_FILE = "focus.json"


def _path(settings) -> Path:
    return Path(settings.state_dir) / STATE_FILE


def _parse_dt(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _expired(until: datetime, now: datetime) -> bool:
    try:
        return now >= until
    except TypeError:                  # one side aware, one naive: compare naive local
        return now.replace(tzinfo=None) >= until.replace(tzinfo=None)


def load_board(settings):
    """This install's board ([board] file); None when the key is unset or the
    file absent/unreadable. An install without a readable board has no focus to
    level and no family to check a repo against - it gates on nothing, the same
    fail-soft posture the rest of admission.hold takes toward missing config."""
    path = getattr(settings, "board_file", None)
    if not path:
        return None
    try:
        from agentflow_board import model
        return model.Board.load(Path(path))
    except Exception:
        return None


def _split_names(value) -> tuple[str, ...]:
    """A comma-separated name or a list of names as a deduped tuple, order kept."""
    if value is None:
        return ()
    values = (value,) if isinstance(value, str) else tuple(value)
    out = []
    for item in values:
        for part in str(item).split(","):
            name = part.strip()
            if name and name not in out:
                out.append(name)
    return tuple(out)


def configured_families(settings) -> dict[str, tuple[str, ...]]:
    """`[focus.families]` from this install's agentflow.toml.

    The section is focus's own small lookup rather than a new Settings field:
    the command line resolves it once, while tests and future callers may pass
    the same mapping as `settings.focus_families`.
    """
    raw = getattr(settings, "focus_families", None)
    if raw is None:
        raw = {}
        source = getattr(settings, "source", None)
        if source:
            try:
                data = tomllib.loads(Path(source).read_text(encoding="utf-8"))
                focus = data.get("focus", {})
                table = focus.get("families", {}) if isinstance(focus, dict) else {}
                if isinstance(table, dict):
                    raw = table
            except (OSError, TypeError, ValueError):
                raw = {}
    if not isinstance(raw, dict):
        return {}
    return {str(name): _split_names(members) for name, members in raw.items()}


def family_names(board) -> tuple[str, ...]:
    """The active family's project names, oldest boards falling back to the scalar focus."""
    if board is None or not getattr(board, "focus", None):
        return ()
    try:
        names = _split_names(board.setting("focus_family"))
    except AttributeError:
        names = ()
    return names or _split_names(getattr(board, "focus", None))


def unknown_projects(board, names) -> tuple[str, ...]:
    """The family members that are not project names on this board."""
    unknown = []
    for name in names:
        try:
            board.project(name)
        except KeyError:
            unknown.append(name)
    return tuple(unknown)


def resolve_names(settings, board, text: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Resolve a comma list or a `[focus.families]` name to `(members, unknown)`.

    A configured family wins over splitting, so `focus work` can name a list;
    anything else keeps the single-name path's project check verbatim.
    """
    text = (text or "").strip()
    families = configured_families(settings)
    key = text if text in families else next(
        (name for name in families if name.lower() == text.lower()), None)
    members = families[key] if key is not None else _split_names(text)
    return members, unknown_projects(board, members)


def set_family(board, names) -> tuple[str, ...]:
    """Persist the ordered project-name family on the board and return it.

    `Board.focus` keeps its scalar project contract (the first member), which
    preserves the status page and every reader that still expects one project;
    `focus_family` carries the full set to the readers in this module. The
    board model owns the file format, so this reaches its round-trip mapping
    rather than re-serializing YAML here.
    """
    names = tuple(dict.fromkeys(_split_names(names)))
    if not names:
        raise ValueError("a focus family needs at least one project")
    unknown = unknown_projects(board, names)
    if unknown:
        raise KeyError(unknown[0])
    board.focus = names[0]
    data = board._data
    if "focus_family" in data:
        data["focus_family"] = list(names)
    else:
        keys = list(data.keys())
        at = keys.index("focus") + 1 if "focus" in keys else 0
        data.insert(at, "focus_family", list(names))
    return names


def clear_family(board) -> None:
    """Clear both the scalar anchor and the multi-project family."""
    board.focus = None
    board._data.pop("focus_family", None)


def family_label(board) -> str | None:
    """The compact label a peer can republish for this family."""
    names = family_names(board)
    return ",".join(names) if names else None


def family_repos(board, extra_names=()) -> set[str]:
    """The focused family's repo folder names. The mapping lives in
    agentflow_board.focus.focus_repos; this wrapper keeps the queue package's
    admission gate (which may not import agentflow_board - the layered-arch
    ratchet forbids the edge) on the existing loop -> board import, feeding it
    every family member rather than only the scalar focus."""
    from agentflow_board import focus as focus_mod
    extras = _split_names(extra_names)
    return focus_mod.focus_repos(board, (*family_names(board), *extras))


def read(settings, now: datetime | None = None) -> dict | None:
    """The stored level record after read-time expiry; None means `soft` - a
    missing, unreadable, expired or unknown-level file is no record at all."""
    try:
        data = json.loads(_path(settings).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("level") not in LEVELS:
        return None
    until = _parse_dt(data.get("until"))
    if until is not None and _expired(until, now or datetime.now().astimezone()):
        return None
    return data


def current(settings, now: datetime | None = None) -> str:
    """`off`/`soft`/`hard`/`hyper`: `off` when `Board.focus` is unset regardless
    of any stored level record; `soft` when a project is focused but no live
    level record exists; otherwise the stored level."""
    board = load_board(settings)
    if board is None or not family_names(board):
        return "off"
    rec = read(settings, now)
    return str(rec["level"]) if rec else "soft"


def set_level(settings, level: str, *, for_: timedelta | None = None,
              set_by: str = "", now: datetime | None = None) -> dict:
    """Write the level record atomically (focus.json.tmp + os.replace, the
    power.json convention). Returns the stored record."""
    if level not in LEVELS:
        raise ValueError(f"unknown focus level {level!r}; use one of {', '.join(LEVELS)}")
    now = now or datetime.now().astimezone()
    rec = {"level": level, "since": now.isoformat(), "set_by": set_by}
    if for_ is not None:
        rec["until"] = (now + for_).isoformat()
    path = _path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / (path.name + ".tmp")
    tmp.write_text(json.dumps(rec, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return rec


def drop_to_soft(settings, now: datetime | None = None) -> dict | None:
    """Back to ordering-only: delete the level record (`soft` is no record at
    all) and return what it dropped, so the caller's one note can name the level
    that ended. Focus_Propulsion_Reporting_Directive wires the call site - a
    milestone exit closing the focused project's roadmap drops `hard`/`hyper`
    back to `soft` here."""
    rec = read(settings, now)
    try:
        _path(settings).unlink()
    except OSError:
        pass
    return rec


def published(settings, now: datetime | None = None) -> dict | None:
    """The record this install's collective status document carries -
    `{project, level, until, set_by}` - or None at `off`, so a peer following it
    ([collective] follow_focus) sees nothing to adopt."""
    board = load_board(settings)
    project = family_label(board)
    if not project:
        return None
    rec = read(settings, now) or {}
    return {"project": project,
            "level": str(rec["level"]) if rec else "soft",
            "until": rec.get("until"),
            "set_by": rec.get("set_by")}
