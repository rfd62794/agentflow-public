"""The reviewer-independence knob: [dispatch] independent_lane + reviewer_model.

Review is not independent when the reviewer resolves to the same model as the
builder - it reads its own work as convincing. Two opt-in keys in the
install's [dispatch] table change that: `independent_lane = true` plus a
`reviewer_model` slug. This module is the one resolution every reader shares
(doctor's warn row, catalog_profiles' devin profile render); nothing here
changes dispatch - a queue row's own `Model` row still wins at dispatch time,
and with the knob off the reviewer resolves exactly as before
(cheap_model, then default_model).
"""

from __future__ import annotations


def _text(value) -> str:
    return str(value or "").strip()


def reviewer_model(dispatch) -> str:
    """The slug the reviewer resolves to from the [dispatch] table:
    `reviewer_model` when `independent_lane` is true and it is non-empty,
    else `cheap_model`, else `default_model`. "" when the table sets nothing -
    the same fail-quiet read the other dispatch readers make."""
    dispatch = dispatch if isinstance(dispatch, dict) else {}
    if dispatch.get("independent_lane") and _text(dispatch.get("reviewer_model")):
        return _text(dispatch["reviewer_model"])
    return _text(dispatch.get("cheap_model")) or _text(dispatch.get("default_model"))


def check(dispatch) -> list[tuple[bool, str]]:
    """Warn-only rows (ok True, like the `policy:` warnings in
    doctor.policy_checks): the reviewer resolving to the builder's model, and
    an `independent_lane = true` with no `reviewer_model` behind it."""
    dispatch = dispatch if isinstance(dispatch, dict) else {}
    out: list[tuple[bool, str]] = []
    slug = reviewer_model(dispatch)
    default = _text(dispatch.get("default_model"))
    if slug and slug == default:
        out.append((True, f"reviewer independence: reviewer model == builder model ({slug}); "
                          "set [dispatch] independent_lane and reviewer_model"))
    if dispatch.get("independent_lane") and not _text(dispatch.get("reviewer_model")):
        out.append((True, "reviewer independence: [dispatch] independent_lane is true but "
                          "reviewer_model is empty - the reviewer still resolves to "
                          f"{slug or 'the default'}; set reviewer_model"))
    return out
