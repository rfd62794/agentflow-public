"""agentflow.toml's eight core install-time sections as a boundary schema
(docs/superpowers/specs/2026-09-27-boundary-schemas.md): the live file's shape
validates through both CoreConfigDocument and config.load(), out-of-scope
sections are tolerated via extra="ignore", and the checked-in JSON schema
matches model_json_schema() byte-for-byte (the drift test).
"""

import json
import tomllib
from pathlib import Path

import pytest
from pydantic import ValidationError

from agentflow_loop import config
from agentflow_loop.config_schema import CoreConfigDocument
from tests_loop.test_config import GOOD, write

# The core sections of this repo's own live agentflow.toml (read 2026-09-27 and
# pasted into Boundary_Schemas_1_Config_Policy_Directive.md), plus an out-of-scope
# [plugins] block proving extra="ignore" tolerates sections a later boundary
# directive owns.
LIVE_CORE = """
[limits]
max_concurrent_agents = 4
agent_ram_gb          = 1.5
max_wakes_per_day     = 60
min_free_ram_gb       = 2

[schedule]
tick_minutes = 30

[cli]
claude = "claude"

[features]
memory_triage = false

[plugins]
notifier = "portfolio_plugins.telegram:TelegramNotifier"
ledger   = "portfolio_plugins.openclaw_ledger:OpenClawLedger"
paths    = ["C:/GitHub/Portfolio"]
"""


def test_core_config_document_validates_the_live_shape(tmp_path):
    path = write(tmp_path, GOOD + LIVE_CORE)
    # config.load() validates the same document before building Settings, and
    # the model itself accepts the live shape - including [plugins], which this
    # directive deliberately does not model.
    assert config.load(path).name == "test"
    CoreConfigDocument.model_validate(tomllib.loads(path.read_text(encoding="utf-8")))


def test_the_context_section_is_registered_and_type_checked(tmp_path):
    # [context] is modelled: a good block loads, a wrong-typed one is a
    # ValidationError on the model and a ConfigError naming the field in load().
    path = write(tmp_path, GOOD + "\n[context]\nsession_soft = 90000\n")
    assert config.load(path).context.session_soft == 90000
    doc = CoreConfigDocument.model_validate(
        tomllib.loads(path.read_text(encoding="utf-8")))
    assert doc.context.session_soft == 90000
    bad_raw = tomllib.loads((GOOD + '\n[context]\nsession_soft = "many"\n')
                          .format(ws="w", sd="s"))
    with pytest.raises(ValidationError):
        CoreConfigDocument.model_validate(bad_raw)
    path.write_text((GOOD + '\n[context]\nsession_soft = "many"\n').format(
        ws=(tmp_path / "ws").as_posix(), sd=(tmp_path / "state").as_posix()),
        encoding="utf-8")
    with pytest.raises(config.ConfigError, match="context.session_soft"):
        config.load(path)


def test_the_beat_section_loads_and_defaults_off(tmp_path):
    # [beat] is a passthrough table (like [wake]): the three mail_fold keys are
    # registered so a typo cannot drop silently onto the defaults.
    path = write(tmp_path, GOOD + '\n[beat]\nmail_fold = true\n'
                                'known_senders = ["peer-a"]\n')
    s = config.load(path)
    assert s.beat == {"mail_fold": True, "known_senders": ["peer-a"]}
    assert config.load(write(tmp_path, GOOD)).beat == {}
    with pytest.raises(config.ConfigError, match="mail_fold"):
        config.load(write(tmp_path, GOOD + '\n[beat]\nmail_fol = true\n'))


def test_agentflow_config_core_schema_matches_generated():
    generated = json.dumps(CoreConfigDocument.model_json_schema(), indent=2, sort_keys=True) + "\n"
    checked_in = Path(__file__).resolve().parents[3] / "docs" / "schemas" / "agentflow-config-core.schema.json"
    assert checked_in.read_text(encoding="utf-8") == generated, (
        "docs/schemas/agentflow-config-core.schema.json is stale - regenerate it: "
        "uv run python .devin-scratch/generate_boundary_schemas.py "
        "(then add a trailing newline)")
