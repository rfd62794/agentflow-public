"""Work-order schema v1 - the Factory spec's typed dispatch artifact.

Covers the spec's acceptance line for the component: every v1 field carried,
round-trip lossless across versions (a v1 artifact under a v2 reader and a
v2-shaped artifact under the v1 reader - unknown fields tolerated, never
hard-rejected), `brief_ref` accepting a directive path, a `vr-` id and a mail
id, and malformed orders refused with named reasons.
"""

import pytest

from agentflow_core.domain.work_order import (
    BRIEF_KINDS, CONTRACT_VERSION, WORK_TYPES,
    BudgetWindow, WorkOrder, WorkOrderError,
    brief_kind, dumps, loads, to_dict, validate,
)

# The spec section 2 example, verbatim modulo the real directive filename.
V1_ORDER = {
    "contract_version": 1,
    "work_type": "build",
    "brief_ref": "docs/directives/Widget_Directive.md",
    "repo": "AgentFlow",
    "branch": "directive/widget",
    "acceptance": ["uv run pytest is green", "the PR names the directive"],
    "budget_window": {"class": "standard", "max_minutes": 60},
    "assigned_employee": "devin-laptop-overseer",
    "output_schema_ref": "schemas/work-order/builder-report.v1.json",
    "prompt_ref": "build/devin-laptop",
}

# A v2-shaped order: every v1-required field present plus fields this reader
# has never heard of - at the top level and inside budget_window.
V2_ORDER = {
    **V1_ORDER,
    "contract_version": 2,
    "work_type": "council-review",               # a kind this seed predates
    "employee_pool": ["devin", "agy"],           # unknown top-level field
    "escalation": {"on": "blocked", "to": "robert"},
    "budget_window": {"class": "standard", "max_minutes": 60,
                      "retry_credit": 2},        # unknown nested field
}


def _reasons(excinfo) -> tuple[str, str]:
    err = excinfo.value
    return err.field, err.reason


def test_spec_example_validates_and_round_trips_verbatim():
    order = validate(V1_ORDER)
    assert order.contract_version == 1
    assert order.work_type == "build"
    assert order.brief_ref == "docs/directives/Widget_Directive.md"
    assert order.repo == "AgentFlow" and order.branch == "directive/widget"
    assert order.acceptance == ("uv run pytest is green", "the PR names the directive")
    assert order.budget_window == BudgetWindow("standard", 60)
    assert order.assigned_employee == "devin-laptop-overseer"
    assert order.output_schema_ref == "schemas/work-order/builder-report.v1.json"
    assert order.prompt_ref == "build/devin-laptop"
    assert to_dict(order) == V1_ORDER


def test_v2_order_is_tolerated_and_reemitted_unchecked():
    """contract_version > 1 never hard-rejects; unknown fields ride `extra`
    verbatim - top-level AND nested - and come back out through to_dict."""
    order = validate(V2_ORDER)
    assert order.contract_version == 2
    assert order.work_type == "council-review"   # unknown to WORK_TYPES: fine
    assert order.extra["employee_pool"] == ["devin", "agy"]
    assert order.extra["escalation"]["to"] == "robert"
    assert order.budget_window.extra == {"retry_credit": 2}
    assert to_dict(order) == V2_ORDER            # nothing the reader predates is stripped


def test_round_trip_loses_nothing_required_either_direction():
    """v1 -> reader -> dict keeps every v1 field; v2 -> reader -> dict keeps
    them too (plus the unknowns). The spec's symmetric acceptance check."""
    assert to_dict(validate(V1_ORDER)) == V1_ORDER
    assert to_dict(validate(V2_ORDER)) == V2_ORDER


def test_json_wire_round_trip():
    order = loads(dumps(validate(V2_ORDER)))
    assert to_dict(order) == V2_ORDER


def test_brief_ref_accepts_each_union_member():
    assert brief_kind("docs/directives/Widget_Directive.md") == "directive"
    assert brief_kind("docs/orders/widget.md") == "directive"      # order files count
    assert brief_kind("vr-01m5511245abcdefghijklmn") == "verify_request"
    assert brief_kind("vr-x") == "verify_request"                  # loose charset
    assert brief_kind("mail:12") == "mail"                         # cloud_watch's mail:<id>
    assert brief_kind("12") == "mail"                              # bare mailbox row id
    assert brief_kind("01J8K3Z0V1X2Y3Z4A5B6C7D8E9-personal-laptop") == "mail"  # minted mid


def test_mid_install_segment_allows_verbatim_install_names():
    """new_mid emits `[install].name` verbatim - config names carry uppercase
    and `_` (e.g. Tower_A), and the reader must still classify the mid."""
    mid = "01J8K3Z0V1X2Y3Z4A5B6C7D8E9-Tower_A"
    assert brief_kind(mid) == "mail"
    assert validate({**V1_ORDER, "brief_ref": mid}).brief_ref == mid


@pytest.mark.parametrize("ref", [
    "just some words",
    "https://example.com/x.md",          # a URL is not a repo path
    "directives/Widget.md.bak",
    "vr-",                               # prefix with no id
    "mail:",                             # prefix with no id
    "",
])
def test_brief_ref_rejects_non_union_values(ref):
    assert brief_kind(ref) is None
    bad = {**V1_ORDER, "brief_ref": ref}
    with pytest.raises(WorkOrderError) as excinfo:
        validate(bad)
    assert _reasons(excinfo) == ("brief_ref", "empty-value" if not ref else "unknown-brief")


@pytest.mark.parametrize("field", [
    "contract_version", "work_type", "brief_ref", "repo", "branch",
    "acceptance", "budget_window", "assigned_employee", "output_schema_ref",
])
def test_missing_required_fields_are_named(field):
    bad = {k: v for k, v in V1_ORDER.items() if k != field}
    with pytest.raises(WorkOrderError) as excinfo:
        validate(bad)
    assert excinfo.value.field == field
    assert excinfo.value.reason == "missing-field"


@pytest.mark.parametrize("patch,field,reason", [
    ({"contract_version": 0}, "contract_version", "bad-value"),
    ({"contract_version": "1"}, "contract_version", "bad-type"),
    ({"contract_version": True}, "contract_version", "bad-type"),  # bool is not int here
    ({"contract_version": None}, "contract_version", "missing-field"),
    ({"work_type": ""}, "work_type", "empty-value"),
    ({"work_type": 7}, "work_type", "bad-type"),
    ({"repo": ""}, "repo", "empty-value"),
    ({"branch": 3}, "branch", "bad-type"),
    ({"acceptance": "a criterion"}, "acceptance", "bad-type"),
    ({"acceptance": ["ok", 3]}, "acceptance[1]", "bad-type"),
    ({"acceptance": ["ok", " "]}, "acceptance[1]", "empty-value"),
    ({"budget_window": "standard"}, "budget_window", "bad-type"),
    ({"budget_window": {"max_minutes": 60}}, "budget_window.class", "missing-field"),
    ({"budget_window": {"class": "standard"}}, "budget_window.max_minutes", "missing-field"),
    ({"budget_window": {"class": "", "max_minutes": 60}}, "budget_window.class", "empty-value"),
    ({"budget_window": {"class": "standard", "max_minutes": 0}},
     "budget_window.max_minutes", "bad-value"),
    ({"budget_window": {"class": "standard", "max_minutes": -5}},
     "budget_window.max_minutes", "bad-value"),
    ({"budget_window": {"class": "standard", "max_minutes": "60"}},
     "budget_window.max_minutes", "bad-type"),
    ({"assigned_employee": " "}, "assigned_employee", "empty-value"),
    ({"output_schema_ref": None}, "output_schema_ref", "bad-type"),
    ({"prompt_ref": 42}, "prompt_ref", "bad-type"),
    ({"prompt_ref": ""}, "prompt_ref", "empty-value"),
])
def test_malformed_orders_rejected_with_named_reasons(patch, field, reason):
    bad = {**V1_ORDER, **patch}
    with pytest.raises(WorkOrderError) as excinfo:
        validate(bad)
    assert (excinfo.value.field, excinfo.value.reason) == (field, reason)


def test_non_mapping_artifacts_are_rejected():
    for bad in (["not", "a", "mapping"], "docs/directives/x.md", 7, None):
        with pytest.raises(WorkOrderError) as excinfo:
            validate(bad)
        assert excinfo.value.reason == "not-a-mapping"


def test_loads_rejects_bad_json_with_a_named_reason():
    with pytest.raises(WorkOrderError) as excinfo:
        loads("{not json")
    assert excinfo.value.reason == "bad-json"


def test_prompt_ref_absent_and_null_both_mean_library_resolves():
    for variant in ({k: v for k, v in V1_ORDER.items() if k != "prompt_ref"},
                    {**V1_ORDER, "prompt_ref": None}):
        order = validate(variant)
        assert order.prompt_ref is None
        assert "prompt_ref" not in to_dict(order)     # omitted, never serialized as null


def test_empty_acceptance_list_is_a_legal_shape():
    """The list may be empty - the checker answers 'no criteria carry
    evidence'; the schema only guarantees the field is a string list."""
    order = validate({**V1_ORDER, "acceptance": []})
    assert order.acceptance == ()


def test_assigned_employee_accepts_registry_ids_and_legacy_aliases():
    """Registry id, today's queue-block assignee, or a later id the registry
    adds - membership is the registry's gate, never the reader's."""
    for name in ("devin", "agy", "devin-laptop", "claude-cloud", "next-kind-1"):
        assert validate({**V1_ORDER, "assigned_employee": name}).assigned_employee == name


def test_work_types_seed_starts_from_the_existing_kinds():
    """Spec: the vocabulary starts from the existing kinds. Every family the
    spec names as a source is in the seed - route kinds, queue kinds, agent
    def names and the registry capability sketch."""
    for kind in ("review", "verify", "draft", "classify", "summarize",       # free routes
                 "inventory", "mechanical", "merge", "spec", "debug",
                 "plan", "build",                                          # queue | Kind |
                 "builder", "checker", "reviewer", "summarizer", "verifier",
                 "overseer", "research", "queue_snapshot",                  # AgentSpec defs
                 "fix", "design", "triage", "merge-gate", "dispatch"):      # registry sketch
        assert kind in WORK_TYPES, kind
    assert "build" in WORK_TYPES            # the spec example's own value


def test_extra_never_shadows_a_parsed_field():
    """A hand-built order's extra dict cannot overwrite a real field."""
    order = WorkOrder(
        work_type="build", brief_ref="docs/directives/x.md", repo="AgentFlow",
        branch="directive/x", acceptance=("a",),
        budget_window=BudgetWindow("standard", 60, extra={"class": "forged"}),
        assigned_employee="devin", extra={"repo": "ForgedRepo"},
    )
    assert to_dict(order)["repo"] == "AgentFlow"
    assert to_dict(order)["budget_window"]["class"] == "standard"


def test_brief_kinds_and_version_constant():
    assert set(BRIEF_KINDS) == {"directive", "verify_request", "mail"}
    assert CONTRACT_VERSION == 1
