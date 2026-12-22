"""Work-order schema v1 - the typed artifact every dispatched task carries.

Spec: docs/directives/Factory_Contracts_And_Employee_Registry_Directive.md
section 2, "Work-order schema v1" (the spec file lives on branch
directive/factory-contracts; its parent is
docs/directives/Deterministic_Core_Factory_Directive.md).

A work order is a reference-and-envelope, not a second store: the directive
file and its queue block stay the durable record, and the order binds the row
to one employee, one budget window and one output contract. Verify requests
stay `vr-*` ledger rows - a `work_type: "verify"` order describes the row
through `brief_ref`, it does not move it.

Pure domain like the rest of agentflow_core.domain: stdlib only, no I/O. The
wire shape is JSON, but this module speaks dicts - `validate` takes the parsed
mapping and `to_dict` emits one; `loads`/`dumps` are thin json wraps for the
callers that hold text.

Version tolerance is the spec's no-schema-brittle-hard-rejects rule made code:
`contract_version` accepts any integer >= 1, because a v2 artifact must not
hard-reject a v1 reader mid-flight (and a v1 artifact stays valid under a v2
reader). Unknown top-level and `budget_window` keys are carried verbatim in
`extra` and re-emitted by `to_dict`, so a v1 reader that forwards or re-stamps
an order a newer emitter wrote strips nothing it did not understand. The
required fields and their value checks stay strict - tolerating a newer
version is the rule; tolerating a missing `repo` is not.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

#: The version this module writes. `validate` accepts every integer >= 1 -
#: the tolerance rule is about the reader, not the emitter.
CONTRACT_VERSION = 1

#: The v1 work-type vocabulary, seeded from the kinds that already exist
#: (the spec's field table: "starts from the existing kinds and grows by
#: registry addition only"). Sources on faed02d495:
#: - [free.routes] kinds (agentflow_free.routing.DEFAULT_ROUTES):
#:   review, verify, draft, classify, summarize
#: - queue `| Kind |` values (docs/LANES.md):
#:   inventory, verify, mechanical, review, merge, spec, debug, plan, build
#: - AgentSpec definition names - the def name IS the routing kind
#:   (agentflow_agents runner call_model_for / free_persona_call call_for):
#:   builder, checker, overseer, queue_snapshot, research, reviewer,
#:   summarizer, verifier
#: - the spec's [employees] capability sketch (section 3):
#:   build, fix, design, triage, merge-gate, dispatch, mechanical
#: Membership is the assignment layer's gate, never the reader's: `validate`
#: requires only a non-empty string, so an order naming a kind a later
#: registry revision added still parses on a v1 reader.
WORK_TYPES = frozenset({
    "build", "builder", "checker", "classify", "debug", "design", "dispatch",
    "draft", "fix", "inventory", "mechanical", "merge", "merge-gate",
    "overseer", "plan", "queue_snapshot", "research", "review", "reviewer",
    "spec", "summarize", "summarizer", "triage", "verifier", "verify",
})

#: The `brief_ref` union's kinds (the spec's one genuinely new piece for the
#: field): a markdown brief file (a directive path, or any repo-relative .md
#: such as an order file), a `vr-` verify-request ledger id, or a mail id.
BRIEF_KINDS = ("directive", "verify_request", "mail")

# `vr-` ids are minted as f"vr-{ids.new_id().lower()}"
# (verify_lane_requests.py:354); the charset stays loose so a hand-written or
# later-shaped id still classifies instead of falling to None.
_VR_RE = re.compile(r"^vr-[0-9a-z]{1,64}$", re.IGNORECASE)
# A markdown path, never a URL. Directives are docs/directives/<Name>.md but
# the field deliberately accepts any repo-relative .md so an order file
# (docs/orders/<slug>.md) is a legal brief too.
_DIRECTIVE_RE = re.compile(r"^(?!.*://)\S+\.md$")
# Mail references: the explicit `mail:<id>` form cloud_watch.py:516 writes,
# a bare mailbox row id, or a minted mid (<ULID>-<install>, the emit line at
# mailbox_client.py:257). The install segment is `[install].name` emitted
# verbatim - config names carry uppercase and `_` too (e.g. `Tower_A`), so
# the charset is loose rather than the minted lowercase-hyphen subset.
_MAIL_PREFIX_RE = re.compile(r"^mail:\S+$", re.IGNORECASE)
_MAIL_ROW_RE = re.compile(r"^\d+$")
_ULID_MID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}-[0-9A-Za-z_-]+$")


def brief_kind(ref: str) -> str | None:
    """Which member of the `brief_ref` union `ref` is, or None.

    validate rejects a None answer with reason "unknown-brief"; a caller that
    only needs the dispatch shape gets it here without parsing twice.
    """
    if not isinstance(ref, str):
        return None
    if _VR_RE.match(ref):
        return "verify_request"
    if _DIRECTIVE_RE.match(ref):
        return "directive"
    if _MAIL_PREFIX_RE.match(ref) or _MAIL_ROW_RE.match(ref) or _ULID_MID_RE.match(ref):
        return "mail"
    return None


class WorkOrderError(ValueError):
    """A work order that fails schema v1.

    `field` names the offending field ("" for an artifact that is not a
    mapping or not JSON) and `reason` the stable slug a caller switches on:
    "bad-json", "not-a-mapping", "missing-field", "bad-type", "empty-value",
    "bad-value", "unknown-brief".
    """

    def __init__(self, field_: str, reason: str, detail: str = ""):
        self.field = field_
        self.reason = reason
        where = field_ or "work_order"
        super().__init__(f"{where}: {reason}" + (f" - {detail}" if detail else ""))


@dataclass(frozen=True)
class BudgetWindow:
    """The admitted budget, carried with the work (spec: "so the admitted
    budget travels with the work instead of being re-derived per install").

    Serialized key is "class" - `budget_class` because class is reserved in
    Python. `extra` holds keys this version does not know, verbatim.
    """

    budget_class: str                      # "class" on the wire, e.g. "standard"
    max_minutes: int | float               # > 0
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        out = {k: v for k, v in self.extra.items() if k not in ("class", "max_minutes")}
        out["class"] = self.budget_class
        out["max_minutes"] = self.max_minutes
        return out


@dataclass(frozen=True)
class WorkOrder:
    """One typed order per dispatched task, spec section 2's field set.

    `extra` carries every top-level key this version does not know, verbatim,
    so the envelope loses nothing when a newer emitter's order passes through
    a v1 reader that re-serializes it.
    """

    work_type: str
    brief_ref: str
    repo: str
    branch: str
    acceptance: tuple[str, ...]
    budget_window: BudgetWindow
    # A registry id ([employees.<id>]); today's queue-block assignee strings
    # are accepted as aliases during migration (spec: "never a second naming
    # system"). Membership is the registry's gate, not the reader's.
    assigned_employee: str
    contract_version: int = CONTRACT_VERSION
    output_schema_ref: str = ""
    # Optional (spec: "absent, the library resolves from (work_type, employee,
    # model) itself") - None when the order lets the prompt library resolve.
    prompt_ref: str | None = None
    extra: dict = field(default_factory=dict)


_FIELDS = frozenset({
    "contract_version", "work_type", "brief_ref", "repo", "branch",
    "acceptance", "budget_window", "assigned_employee", "output_schema_ref",
    "prompt_ref",
})
_BUDGET_FIELDS = frozenset({"class", "max_minutes"})


def _str_field(raw: Mapping, name: str) -> str:
    """A required non-empty-string field, or WorkOrderError."""
    if name not in raw:
        raise WorkOrderError(name, "missing-field")
    value = raw[name]
    if not isinstance(value, str):
        raise WorkOrderError(name, "bad-type", f"want str, got {type(value).__name__}")
    if not value.strip():
        raise WorkOrderError(name, "empty-value")
    return value


def _budget_window(raw: Mapping) -> BudgetWindow:
    if "budget_window" not in raw:
        raise WorkOrderError("budget_window", "missing-field")
    value = raw["budget_window"]
    if not isinstance(value, Mapping):
        raise WorkOrderError("budget_window", "bad-type",
                             f"want mapping, got {type(value).__name__}")
    cls = value.get("class")
    if cls is None:
        raise WorkOrderError("budget_window.class", "missing-field")
    if not isinstance(cls, str):
        raise WorkOrderError("budget_window.class", "bad-type",
                             f"want str, got {type(cls).__name__}")
    if not cls.strip():
        raise WorkOrderError("budget_window.class", "empty-value")
    minutes = value.get("max_minutes")
    if minutes is None:
        raise WorkOrderError("budget_window.max_minutes", "missing-field")
    # bool is int's subclass and must not slip through the numeric check.
    if isinstance(minutes, bool) or not isinstance(minutes, (int, float)):
        raise WorkOrderError("budget_window.max_minutes", "bad-type",
                             f"want number, got {type(minutes).__name__}")
    if minutes <= 0:
        raise WorkOrderError("budget_window.max_minutes", "bad-value",
                             f"want > 0, got {minutes!r}")
    # `extra` values are shallow: the source mapping's own objects, so a
    # caller mutating them after validate() mutates the order too.
    extra = {k: v for k, v in value.items() if k not in _BUDGET_FIELDS}
    return BudgetWindow(budget_class=cls, max_minutes=minutes, extra=extra)


def validate(raw: Mapping) -> WorkOrder:
    """Parse and check one work-order mapping; the typed artifact or
    WorkOrderError with a named reason.

    `contract_version` accepts any integer >= 1 (v1 must not hard-reject a
    v2-shaped order). Unknown keys never fail validation - they land in
    `extra` and `to_dict` carries them back out.
    """
    if not isinstance(raw, Mapping):
        raise WorkOrderError("", "not-a-mapping", f"got {type(raw).__name__}")

    version = raw.get("contract_version")
    if version is None:
        raise WorkOrderError("contract_version", "missing-field")
    if isinstance(version, bool) or not isinstance(version, int):
        raise WorkOrderError("contract_version", "bad-type",
                             f"want int, got {type(version).__name__}")
    if version < 1:
        raise WorkOrderError("contract_version", "bad-value", f"want >= 1, got {version}")

    work_type = _str_field(raw, "work_type")
    brief_ref = _str_field(raw, "brief_ref")
    if brief_kind(brief_ref) is None:
        raise WorkOrderError("brief_ref", "unknown-brief",
                             f"{brief_ref!r} is no directive path, vr- id or mail id")
    repo = _str_field(raw, "repo")
    branch = _str_field(raw, "branch")

    if "acceptance" not in raw:
        raise WorkOrderError("acceptance", "missing-field")
    acceptance = raw["acceptance"]
    if not isinstance(acceptance, (list, tuple)):
        raise WorkOrderError("acceptance", "bad-type",
                             f"want list, got {type(acceptance).__name__}")
    for i, item in enumerate(acceptance):
        if not isinstance(item, str):
            raise WorkOrderError(f"acceptance[{i}]", "bad-type",
                                 f"want str, got {type(item).__name__}")
        if not item.strip():
            raise WorkOrderError(f"acceptance[{i}]", "empty-value")

    budget_window = _budget_window(raw)
    assigned_employee = _str_field(raw, "assigned_employee")
    output_schema_ref = _str_field(raw, "output_schema_ref")

    # Optional: absent and null both mean "the library resolves". A present
    # value must be a non-empty string - a present-but-broken ref is worse
    # than none. Explicit `prompt_ref: null` normalizes to absent on the way
    # out (null ≡ absent) - the single documented exception to the otherwise
    # byte-exact round-trip.
    prompt_ref = raw.get("prompt_ref")
    if prompt_ref is not None:
        if not isinstance(prompt_ref, str):
            raise WorkOrderError("prompt_ref", "bad-type",
                                 f"want str, got {type(prompt_ref).__name__}")
        if not prompt_ref.strip():
            raise WorkOrderError("prompt_ref", "empty-value")

    # `extra` values are shallow: the source mapping's own objects, so a
    # caller mutating them after validate() mutates the order too.
    extra = {k: v for k, v in raw.items() if k not in _FIELDS}
    return WorkOrder(
        work_type=work_type,
        brief_ref=brief_ref,
        repo=repo,
        branch=branch,
        acceptance=tuple(acceptance),
        budget_window=budget_window,
        assigned_employee=assigned_employee,
        contract_version=version,
        output_schema_ref=output_schema_ref,
        prompt_ref=prompt_ref,
        extra=extra,
    )


def to_dict(order: WorkOrder) -> dict:
    """The spec-shaped mapping for `order` (spec section 2's JSON shape):
    contract_version first, every v1 field, extras last, `prompt_ref` omitted
    when unset. `to_dict(validate(d))` round-trips a valid `d`."""
    out = {
        "contract_version": order.contract_version,
        "work_type": order.work_type,
        "brief_ref": order.brief_ref,
        "repo": order.repo,
        "branch": order.branch,
        "acceptance": list(order.acceptance),
        "budget_window": order.budget_window.to_dict(),
        "assigned_employee": order.assigned_employee,
        "output_schema_ref": order.output_schema_ref,
    }
    if order.prompt_ref is not None:
        out["prompt_ref"] = order.prompt_ref
    # Extras can never shadow a parsed field - _FIELDS membership is filtered
    # at write time, not assumed from how the order was built.
    for key, value in order.extra.items():
        if key not in _FIELDS:
            out[key] = value
    return out


def loads(text: str) -> WorkOrder:
    """JSON text -> validate; malformed JSON is a WorkOrderError too."""
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise WorkOrderError("", "bad-json", str(exc)) from exc
    return validate(raw)


def dumps(order: WorkOrder) -> str:
    """`order` as JSON text - the artifact's wire form."""
    return json.dumps(to_dict(order))
