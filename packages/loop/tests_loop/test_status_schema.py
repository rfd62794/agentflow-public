"""The collective status document's boundary schema (boundary 2a/3c of
docs/superpowers/specs/2026-09-27-boundary-schemas.md): the live document shape validates
through read_status and build()'s own output passes validate_status, N-1 version tolerance
holds, and the checked-in JSON schema matches model_json_schema() byte-for-byte.
"""

import json
from pathlib import Path

from agentflow_loop import collective, status_schema
from tests_loop.test_collective import NOW, s, seams

# The status document this install's collective.build() served via swarm_status on
# 2026-09-27 14:22, pasted verbatim into Boundary_Schemas_2_Status_Mailbox_Directive.md
# (budget/inflight were empty, focus absent on that older server - both optional).
LIVE_STATUS_JSON = """{
 "install": "cleanroom",
 "label": "cleanroom",
 "updated_at": "2026-09-27T14:22:52.605981",
 "head": "be35e8c6",
 "behind": 248,
 "pulse": {"liveness": null, "flow": "2026-09-27T14:21:58.493268", "attention": null, "full": null},
 "power": {"mode": "normal", "until": null, "set_by": null, "reason": null, "beat_minutes": 5},
 "servers": {},
 "runs": {"agentflow": [], "other_count": 0},
 "queue": {"agentflow": {"Approved": [], "In progress": [], "Review": [], "Blocked": []},
           "other": {"Approved": 0, "In progress": 0, "Review": 0, "Blocked": 0}},
 "budget": [],
 "capacity": {"free_ram_mb": 1474, "agents_running": 0, "agents_max": 0,
              "min_free_ram_mb": 4096, "accepts": ["devin"]},
 "inflight": [],
 "last_error": "2026-09-27 14:22:48 pulse {\\"ahead\\": {\\"origin\\": 0}, ...}",
 "identity": {"pub": "agentflow-x25519 /IRVy2ZZa4OEi0TvZIUkfkaOr+zfZadYpcl6g3ePhho= cleanroom",
              "fingerprint": "f304444566efa1cc"}
}
"""


def test_status_document_validates_the_live_shape():
    doc = json.loads(LIVE_STATUS_JSON)
    got, err = status_schema.read_status(doc)
    assert err == "" and got is doc          # the ORIGINAL dict, not a model dump


def test_build_output_validates(tmp_path):
    doc = collective.build(s(tmp_path), NOW, seams())
    assert status_schema.validate_status(doc) == ""
    assert doc["schema_version"] == 1


def test_read_status_rejects_a_future_version():
    doc = json.loads(LIVE_STATUS_JSON)
    doc["schema_version"] = 3
    got, err = status_schema.read_status(doc)
    assert got is None
    assert err == "status invalid: schema_version 3 not in [0, 1]"


def test_read_status_accepts_a_document_with_no_version():
    doc = json.loads(LIVE_STATUS_JSON)       # a pre-directive peer: no key -> version 1
    assert "schema_version" not in doc
    got, err = status_schema.read_status(doc)
    assert err == "" and got is doc


def test_read_status_names_the_bad_field():
    doc = json.loads(LIVE_STATUS_JSON)
    doc["behind"] = "lots"
    got, err = status_schema.read_status(doc)
    assert got is None and err.startswith("status invalid: behind:")


def test_read_status_tolerates_unknown_keys():
    doc = json.loads(LIVE_STATUS_JSON)
    doc["wibble"] = 1
    doc["power"]["wibble"] = 2               # a newer peer's keys must never break the read
    got, err = status_schema.read_status(doc)
    assert err == "" and got["wibble"] == 1 and got["power"]["wibble"] == 2


def test_collective_status_schema_matches_generated():
    generated = json.dumps(status_schema.StatusDocument.model_json_schema(),
                           indent=2, sort_keys=True) + "\n"
    checked_in = Path(__file__).resolve().parents[3] / "docs" / "schemas" / \
        "collective-status.schema.json"
    assert checked_in.read_text(encoding="utf-8") == generated, (
        "docs/schemas/collective-status.schema.json is stale - regenerate it: "
        "uv run python .devin-scratch/generate_boundary_schemas.py")


def test_the_resources_block_is_typed_on_the_read_side():
    """An install that publishes resource telemetry must still parse for a peer
    whose reader is older or newer: the block is optional and free-form inside
    `agents`, while `typical` keeps the cost fields so a reader can price."""
    doc = json.loads(LIVE_STATUS_JSON)
    doc["resources"] = {"agents": {"999": {"pid": 999, "mb": 512.0, "cpu": 3.0,
                                           "agent_kind": "devin", "n": 2}},
                        "typical": {"devin": {"kind": "devin", "n": 9,
                                              "peak_mb": 4096.0,
                                              "mean_mb": 2100.0,
                                              "peak_cpu": 80.0, "mean_cpu": 22.0,
                                              "source": "measured"}}}
    got, err = status_schema.read_status(doc)
    assert err == "" and got["resources"]["typical"]["devin"]["n"] == 9


def test_a_malformed_resources_block_names_the_field():
    doc = json.loads(LIVE_STATUS_JSON)
    doc["resources"] = {"typical": {"devin": {"n": "many"}}}       # n must be an int
    got, err = status_schema.read_status(doc)
    assert got is None and err.startswith("status invalid: resources")
