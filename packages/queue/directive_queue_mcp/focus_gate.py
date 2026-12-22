"""The focus gate of dispatch admission: the *which* gate.

Moved out of admission.py unchanged to keep that module under the size limit;
admission re-imports every name here.
"""

from __future__ import annotations


def _peer_docs(settings, now) -> list[dict]:
    """The configured peers' cached status documents - the focus-follow rule's
    read (peers.cached already bounds how often a real fetch happens)."""
    from agentflow_loop import peers
    return peers.cached(settings, now)


def _followed_focus(settings, now, seams) -> tuple[str, str] | None:
    """`(project, level)` adopted from a peer's published focus, or None.

    Consulted only when this install has no local focus of its own - a local
    record always wins. The follow needs [collective] follow_focus (default
    true), a configured peer, and a peer document fresh under
    peers.stale_check's bound; a published `until` already past reads as the
    level it expired to."""
    conf = getattr(settings, "collective", None)
    if not isinstance(conf, dict) or not conf.get("follow_focus", True) \
            or not conf.get("peers"):
        return None
    try:
        from agentflow_loop import focus_state, peers
    except Exception:
        return None
    probe = getattr(seams, "peer_docs", None) or _peer_docs
    try:
        entries = probe(settings, now) or []
    except Exception:
        return None                     # an unreadable peer channel follows nothing
    try:
        stale_minutes = float(conf.get("stale_minutes") or peers.DEFAULT_STALE_MINUTES)
    except (TypeError, ValueError):
        stale_minutes = peers.DEFAULT_STALE_MINUTES
    for entry in entries:
        doc = entry.get("doc") if isinstance(entry, dict) else None
        if not isinstance(doc, dict):
            continue
        age = peers._age_s(doc.get("updated_at"), now)
        if age is None or age > stale_minutes * 60:
            continue                    # a stale document is never adopted
        focus = doc.get("focus")
        if not isinstance(focus, dict) or not focus.get("project"):
            continue
        level = str(focus.get("level") or "soft")
        if level not in ("soft",) + focus_state.LEVELS:
            level = "soft"              # a level this binary does not know is soft
        until = focus_state._parse_dt(focus.get("until"))
        if until is not None and focus_state._expired(until, now):
            level = "soft"              # the peer's level expired since it published
        return str(focus["project"]), level
    return None


def _focus_hold(repo: str, settings, now, seams) -> str | None:
    """The hard/hyper focus hold (hyper-focus spec §2.1): the refusal reason
    when `repo` is outside the focused family, else None.

    `off`/`soft` never hold; an unreadable or absent board gates on nothing -
    the same fail-open posture the rest of `hold` takes toward a settings-less
    install. The family resolves through this install's own board: the local
    `Board.focus` when one is set, else a followed peer's published project;
    [board] focus_local names always count as family either way."""
    try:
        from agentflow_loop import focus_state
    except Exception:
        return None
    board = focus_state.load_board(settings)
    if board is None:
        return None
    project = board.focus
    extras = tuple(getattr(settings, "board_focus_local", ()) or ())
    if project:
        rec = focus_state.read(settings, now)
        level = str(rec["level"]) if rec else "soft"
        names = extras                  # focus_repos already unions board.focus
    else:
        followed = _followed_focus(settings, now, seams)
        if followed is None:
            return None
        project, level = followed
        names = (project, *extras)
    if level not in focus_state.LEVELS:
        return None
    try:
        repos = focus_state.family_repos(board, names)
    except Exception:
        return None
    if str(repo).lower() not in {str(r).lower() for r in repos}:
        return f"outside focus ({project}, level {level})"
    return None
