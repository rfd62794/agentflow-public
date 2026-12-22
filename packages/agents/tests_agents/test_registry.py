import pytest

from agentflow_agents import registry
from agentflow_agents.registry import RegistryError


def write_def(defs_dir, stem, **fields):
    base = dict(name=stem, model_lane="cheap", identity=f"{stem}.md",
                output="markdown_note", max_minutes=5)
    base.update(fields)
    text = "\n".join(f"{k} = {v!r}".replace("'", '"') for k, v in base.items())
    (defs_dir / f"{stem}.toml").write_text(text + "\n", encoding="utf-8")


def write_identity(defs_dir, name, text="# persona\n"):
    (defs_dir / f"{name}.md").write_text(text, encoding="utf-8")


# --- the shipped roster -----------------------------------------------------------


def test_the_shipped_summarizer_loads():
    d = registry.load("summarizer")
    assert d.name == "summarizer"
    assert d.model_lane == "cheap"
    assert d.output == "markdown_note"
    assert d.max_minutes == 5
    assert d.identity_path.is_file()
    assert "summarizer" in d.identity_text().lower()


def test_the_shipped_research_loads():
    d = registry.load("research")
    assert d.name == "research"
    assert d.model_lane == "cheap"
    assert d.output == "markdown_note"
    assert d.max_minutes == 5
    assert d.identity_path.is_file()
    assert "research" in d.identity_text().lower()


def test_the_shipped_verifier_loads():
    d = registry.load("verifier")
    assert d.name == "verifier"
    assert d.model_lane == "cheap"
    assert d.output == "verifier_json"
    assert d.max_minutes == 5
    assert d.identity_path.is_file()
    assert "verifier" in d.identity_text().lower()


def test_all_loads_every_shipped_def():
    defs = registry.all()
    assert len(defs) >= 3
    assert {"summarizer", "research", "verifier"} <= {d.name for d in defs}


def test_the_shipped_queue_snapshot_loads():
    d = registry.load("queue_snapshot")
    assert d.name == "queue_snapshot"
    assert d.model_lane == "deterministic"
    assert d.output == "markdown_note"
    assert d.command                          # the deterministic lane's whole job
    assert d.identity_path.is_file()


# --- the deterministic and free lanes --------------------------------------------------


def test_a_deterministic_def_without_a_command_fails(tmp_path):
    write_def(tmp_path, "x", model_lane="deterministic")
    write_identity(tmp_path, "x")
    with pytest.raises(RegistryError, match="command"):
        registry.load("x", defs_dir=tmp_path)


def test_a_deterministic_def_with_a_command_loads(tmp_path):
    write_def(tmp_path, "x", model_lane="deterministic", command="echo hi")
    write_identity(tmp_path, "x")
    d = registry.load("x", defs_dir=tmp_path)
    assert d.model_lane == "deterministic" and d.command == "echo hi"


def test_a_command_on_a_model_lane_fails(tmp_path):
    """command on cheap/free/strong is an ambiguous definition - load refuses it."""
    write_def(tmp_path, "x", model_lane="cheap", command="echo hi")
    write_identity(tmp_path, "x")
    with pytest.raises(RegistryError, match="command"):
        registry.load("x", defs_dir=tmp_path)


def test_the_free_lane_is_a_model_lane(tmp_path):
    write_def(tmp_path, "x", model_lane="free")
    write_identity(tmp_path, "x")
    d = registry.load("x", defs_dir=tmp_path)
    assert d.model_lane == "free" and not d.command


# --- validation happens at load, not at dispatch -------------------------------------


def test_an_unknown_name_fails(tmp_path):
    with pytest.raises(RegistryError, match="unknown specialist"):
        registry.load("nosuch", defs_dir=tmp_path)


def test_an_unknown_lane_fails_at_load(tmp_path):
    write_def(tmp_path, "x", model_lane="turbo")
    write_identity(tmp_path, "x")
    with pytest.raises(RegistryError, match="model_lane"):
        registry.load("x", defs_dir=tmp_path)


def test_a_missing_identity_file_fails_at_load(tmp_path):
    write_def(tmp_path, "x")
    with pytest.raises(RegistryError, match="identity file"):
        registry.load("x", defs_dir=tmp_path)


def test_a_bad_contract_name_fails_at_load(tmp_path):
    write_def(tmp_path, "x", output="json_verdict")
    write_identity(tmp_path, "x")
    with pytest.raises(RegistryError, match="output"):
        registry.load("x", defs_dir=tmp_path)


def test_a_name_that_does_not_match_the_filename_fails(tmp_path):
    write_def(tmp_path, "x", name="y")
    write_identity(tmp_path, "x")
    with pytest.raises(RegistryError, match="does not match"):
        registry.load("x", defs_dir=tmp_path)


def test_all_fails_loudly_on_one_bad_def(tmp_path):
    write_def(tmp_path, "good")
    write_identity(tmp_path, "good")
    write_def(tmp_path, "bad", output="bogus")
    write_identity(tmp_path, "bad")
    with pytest.raises(RegistryError, match="output"):
        registry.all(defs_dir=tmp_path)


def test_malformed_toml_fails(tmp_path):
    (tmp_path / "x.toml").write_text("not [toml", encoding="utf-8")
    with pytest.raises(RegistryError):
        registry.load("x", defs_dir=tmp_path)
