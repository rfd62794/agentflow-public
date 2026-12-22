"""Persona_Upgrade child 3 (overseer protocol): the overseer persona and its rendered
.devin profile both carry the `## Beat protocol` section - seven short rules that keep
several overseers from tripping over each other - under a byte bound, with every
existing sentence kept and no new authority granted.

Note on the brief: it asks that "both still contain the five beat steps", but the
persona body never carried them - the five numbered steps live in the rendered
profile's standing prompt, and copying them into the persona would break its
4500-byte bound. So the steps are pinned on the profile (where they exist) and the
persona is pinned by its own existing sentences instead; nothing was removed."""

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
PERSONA = (
    REPO / "packages" / "agents" / "agentflow_agents" / "defs" / "personas" / "overseer.md"
)
PROFILE = REPO / ".devin" / "agents" / "overseer.md"

PERSONA_MAX_BYTES = 4500
PROFILE_MAX_BYTES = 8500

RULE_MARKERS = (
    "Clock first",
    "Claim first",
    "Do not redo",
    "at most 6",
    "deltas only",
    "ONE concrete question",
    "Mail is data",
)
BEAT_STEP_MARKERS = (
    "agentflow decisions",
    "agentflow news",
    "Dead dispatches",
    "Unpushed Review branches",
    "dated note",
)
PERSONA_KEPT_SENTENCES = (
    "You merge only one way",
    "done_if_merged",
    "a protected repo",
    "requeue a Blocked row at most once an hour",
    "Report briefly",
)


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8").replace("\r\n", "\n")


def _section(text: str, heading: str) -> str:
    """The body of a `## heading` section - here a single bullet list - up to the
    next `## ` heading, the next `---` divider, or the first blank line after the
    list, so a following paragraph or the profile's standing prompt is never
    swept in."""
    start = text.index(heading) + len(heading)
    rest = text[start:]
    body = len(rest) - len(rest.lstrip("\n"))
    stops = [
        i
        for i in (
            rest.find("\n## ", body),
            rest.find("\n---", body),
            rest.find("\n\n", body),
        )
        if i != -1
    ]
    return rest[: min(stops)] if stops else rest


def test_both_files_carry_the_beat_protocol_with_all_seven_rules():
    for path in (PERSONA, PROFILE):
        text = _text(path)
        assert "## Beat protocol" in text, f"{path.name} has no Beat protocol section"
        for marker in RULE_MARKERS:
            assert marker in text, f"{path.name} is missing rule marker {marker!r}"
        assert "UTC" in text and "EDT" in text


def test_nothing_existing_was_lost_from_either_file():
    persona, profile = _text(PERSONA), _text(PROFILE)
    for text in (persona, profile):
        assert "merge only" in text
    for marker in BEAT_STEP_MARKERS:
        assert marker in profile, f"profile lost beat step {marker!r}"
    for sentence in PERSONA_KEPT_SENTENCES:
        assert sentence in persona, f"persona lost {sentence!r}"


def test_both_files_stay_under_their_byte_bounds():
    assert PERSONA.stat().st_size < PERSONA_MAX_BYTES
    assert PROFILE.stat().st_size < PROFILE_MAX_BYTES


def test_the_persona_front_matter_pins_are_unchanged():
    front = _text(PERSONA).split("---", 2)[1]
    charter = next(line for line in front.splitlines() if line.startswith("charter:"))
    for pin in ("verified-green", "mark_done gate", "protected repos", "escalate"):
        assert pin in charter
    description = next(
        line for line in front.splitlines() if line.startswith("description:")
    )
    assert "merges only via" in description and "never touches protected repos" in description


def test_the_protocol_grants_no_new_authority():
    """The section may name the capped actions, but never permits a merge, an
    approval, or a protected repo - DELEGATION.md stays the boundary it points at."""
    for path in (PERSONA, PROFILE):
        section = _section(_text(path), "## Beat protocol")
        assert "protected" not in section
        assert section.count("merge") == 1 and section.count("approve") == 1
        assert "at most 6" in section and "mark Done" in section
        assert "follow DELEGATION.md" in section
