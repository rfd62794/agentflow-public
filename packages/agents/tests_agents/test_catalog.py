"""The capability catalog: three-scope scan, dupes/drift, pointer shims, composition and
needs preflight. Every scope is a tmp_path tree built from the committed fixtures."""

import shutil
from pathlib import Path

import pytest

from agentflow_agents import catalog, catalog_profiles, specs

FIX = Path(__file__).parent / "fixtures" / "capabilities"


def tree(tmp_path):
    """machine: the pdf-tools skill; project: prompts, persona, tool, model;
    ecosystem: the run-verifier agent."""
    home, proj, ws = tmp_path / "home", tmp_path / "repo", tmp_path / "ws"
    shutil.copytree(FIX / "skills" / "pdf-tools", home / ".claude" / "skills" / "pdf-tools")
    rules = proj / ".windsurf" / "rules"
    rules.mkdir(parents=True)
    for sub in ("prompts", "personas", "tools", "models"):
        for f in (FIX / sub).iterdir():
            shutil.copy(f, rules / f.name)
    (ws / "Agents").mkdir(parents=True)
    shutil.copy(FIX / "agents" / "run-verifier.yaml", ws / "Agents" / "run-verifier.yaml")
    return home, proj, ws


def scan(tmp_path):
    home, proj, ws = tree(tmp_path)
    return catalog.scan(catalog.default_roots(home, proj, ws)), home, proj, ws


def test_the_scan_reads_all_three_scopes(tmp_path):
    cat, *_ = scan(tmp_path)
    inv = cat.inventory()
    assert {k: [e.spec.name for e in v] for k, v in inv.items()}["agent"] == ["run-verifier"]
    scopes = {e.spec.name: e.scope for e in cat.entries}
    assert scopes["pdf-tools"] == "machine" and scopes["summarize-run"] == "project"
    assert scopes["run-verifier"] == "ecosystem"
    assert all(e.spec.source == e.scope for e in cat.entries)
    assert cat.failures == []


def test_a_broken_manifest_is_a_report_row_not_an_exception(tmp_path):
    home, proj, ws = tree(tmp_path)
    (proj / ".windsurf" / "rules" / "bad.yaml").write_text("kind: tool\nname: x\n", encoding="utf-8")
    cat = catalog.scan(catalog.default_roots(home, proj, ws))
    assert len(cat.failures) == 1 and "bad.yaml" in str(cat.failures[0].path)
    assert cat.canonical("agent", "run-verifier") is not None          # the rest still scanned


def test_dupes_are_same_id_different_content_and_identical_copies_are_not(tmp_path):
    home, proj, ws = tree(tmp_path)
    same = ws / "Agents" / "summarize-run.md"
    shutil.copy(FIX / "prompts" / "summarize-run.md", same)
    cat = catalog.scan(catalog.default_roots(home, proj, ws))
    assert cat.dupes() == []                                           # installed twice, same bytes
    same.write_text(same.read_text(encoding="utf-8") + "\nEdited.\n", encoding="utf-8")
    cat = catalog.scan(catalog.default_roots(home, proj, ws))
    (cid, group), = cat.dupes()
    assert cid == "prompt/summarize-run" and {e.scope for e in group} == {"project", "ecosystem"}
    assert cat.canonical("prompt", "summarize-run").scope == "ecosystem"   # wider scope wins


def test_a_shim_points_and_never_copies(tmp_path):
    cat, home, proj, ws = scan(tmp_path)
    entry = cat.canonical("prompt", "summarize-run")
    path = catalog.materialize(entry, "claude", proj)
    assert path == proj / ".claude" / "skills" / "summarize-run" / "SKILL.md"
    text = path.read_text(encoding="utf-8")
    assert "agentflow-pointer:" in text and "three plain lines" in text      # the index line
    assert "Line 1: what the run" not in text                               # never the body
    shim = specs.load_manifest(path)
    assert shim.name == "summarize-run"
    rescanned = catalog.scan(catalog.default_roots(home, proj, ws))
    where = rescanned.installed_where("prompt", "summarize-run")
    assert [e.is_shim for e in where] == [False, True]
    assert rescanned.drift() == []
    catalog.materialize(entry, "devin", proj)
    assert (proj / ".devin" / "skills" / "summarize-run" / "SKILL.md").is_file()


def test_shims_are_for_prompt_side_capabilities_and_never_clobber(tmp_path):
    cat, home, proj, ws = scan(tmp_path)
    with pytest.raises(catalog.ShimError, match="only prompt-side"):
        catalog.materialize(cat.canonical("tool", "queue-snapshot"), "claude", proj)
    with pytest.raises(catalog.ShimError, match="no shim adapter"):
        catalog.materialize(cat.canonical("prompt", "summarize-run"), "windsurf", proj)
    mine = proj / ".claude" / "skills" / "summarize-run" / "SKILL.md"
    mine.parent.mkdir(parents=True)
    mine.write_text("---\nname: summarize-run\ndescription: hand-written\n---\nMine.\n",
                    encoding="utf-8")
    with pytest.raises(catalog.ShimError, match="not an agentflow pointer"):
        catalog.materialize(cat.canonical("prompt", "summarize-run"), "claude", proj)
    assert "Mine." in mine.read_text(encoding="utf-8")


def test_drift_is_reported_never_rewritten(tmp_path):
    cat, home, proj, ws = scan(tmp_path)
    path = catalog.materialize(cat.canonical("prompt", "summarize-run"), "claude", proj)
    before = path.read_text(encoding="utf-8")
    target = proj / ".windsurf" / "rules" / "summarize-run.md"
    target.write_text(target.read_text(encoding="utf-8").replace(
        "Say in three plain lines", "Say in two plain lines"), encoding="utf-8")
    (entry, why), = catalog.scan(catalog.default_roots(home, proj, ws)).drift()
    assert entry.path == path and "description changed" in why
    target.rename(target.with_name("moved.md"))
    (entry, why), = catalog.scan(catalog.default_roots(home, proj, ws)).drift()
    assert "no longer exists" in why
    assert path.read_text(encoding="utf-8") == before                        # untouched


def test_an_agent_composes_from_the_catalog(tmp_path):
    cat, *_ = scan(tmp_path)
    agent = cat.canonical("agent", "run-verifier").spec
    r = catalog.resolve(agent, cat)
    assert r.ok and r.model == "cheap"                                        # a lane
    assert "three plain lines" not in r.prompt_text and "{log_tail}" in r.prompt_text
    assert [t.name for t in r.tools] == ["queue-snapshot"]
    assert r.persona.name == "verifier" and r.loop.max_turns == 4


def test_composition_names_exactly_what_is_missing(tmp_path):
    cat, *_ = scan(tmp_path)
    agent = specs.AgentSpec(name="ghost", description="d", prompt="nope", model="gpt-nonesuch",
                            tools=["queue-snapshot", "hammer"], persona="nobody")
    r = catalog.resolve(agent, cat)
    assert not r.ok
    assert [m.split(" ")[0] for m in r.missing] == \
        ["prompt:nope", "model:gpt-nonesuch", "tool:hammer", "persona:nobody"]


def test_models_resolve_by_alias_or_the_install_catalog(tmp_path):
    cat, *_ = scan(tmp_path)
    base = dict(name="a", description="d", prompt="summarize-run")
    assert catalog.resolve(specs.AgentSpec(model="sonnet", **base), cat).model == "claude-sonnet-5"
    r = catalog.resolve(specs.AgentSpec(model="swe-1.5", **base), cat, known_models={"SWE-1.5"})
    assert r.ok and r.model == "swe-1.5"


def test_needs_preflight_ok_and_missing(tmp_path):
    cat, *_ = scan(tmp_path)
    r = catalog.resolve(cat.canonical("agent", "run-verifier").spec, cat)
    ok = catalog.preflight(r.parts, cat, grants={"Exec(uv run agentflow)"})
    assert ok.ok                                   # the prefix grant covers `agentflow status`
    bad = catalog.preflight(r.parts, cat, grants=set())
    assert bad.missing == ("grant:Exec(uv run agentflow status) (needed by tool queue-snapshot)",)
    spec = specs.ToolSpec(name="t", description="d", transport="mcp-stdio", entry="x",
                          needs=["env:SLACK_TOKEN", "mcp:slack", "tool:queue-snapshot"])
    pf = catalog.preflight([spec], cat, env_names={"PATH"}, mcp_servers=set())
    assert [m.split(" ")[0] for m in pf.missing] == ["env:SLACK_TOKEN", "mcp:slack"]
    assert catalog.preflight([spec], cat, env_names={"SLACK_TOKEN"}, mcp_servers={"slack"}).ok


def test_install_mcp_servers_reads_claude_json(tmp_path):
    (tmp_path / ".claude.json").write_text(
        '{"mcpServers": {"directive-queue": {}}, "projects": {"/r": {"mcpServers": {"x": {}}}}}',
        encoding="utf-8")
    assert catalog.install_mcp_servers(tmp_path) == {"directive-queue", "x"}
    assert catalog.install_mcp_servers(tmp_path / "none") == set()


# ---- the CLI verbs ----------------------------------------------------------------------------

def run(tmp_path, cmd, ref=None, **kw):
    import io
    from types import SimpleNamespace
    home, proj, ws = tree(tmp_path) if not (tmp_path / "home").exists() else \
        (tmp_path / "home", tmp_path / "repo", tmp_path / "ws")
    out = io.StringIO()
    args = SimpleNamespace(capabilities_cmd=cmd, ref=ref, home=home, project=proj, workspace=ws,
                           to=kw.get("to"), machine=kw.get("machine", False))
    code = catalog.main(args, out)
    return code, out.getvalue()


def test_list_reports_inventory_and_problems_in_plain_words(tmp_path):
    code, text = run(tmp_path, "list")
    assert code == 0 and text.startswith("7 capabilities: 1 agent")
    assert "no duplicates, no drift, every manifest valid" in text
    (tmp_path / "repo" / ".windsurf" / "rules" / "bad.yaml").write_text("kind: tool\n", encoding="utf-8")
    code, text = run(tmp_path, "list")
    assert code == 1 and "manifests that do not validate (fix these first)" in text


def test_show_shim_resolve_and_preflight_verbs(tmp_path):
    code, text = run(tmp_path, "show", "prompt/summarize-run")
    assert code == 0 and "at project:" in text and "runs on: claude, devin, agentflow" in text
    code, text = run(tmp_path, "shim", "prompt/summarize-run", to="claude")
    assert code == 0 and text.startswith("wrote ")
    code, text = run(tmp_path, "show", "summarize-run")
    assert "-> " in text                                              # the shim is listed
    code, text = run(tmp_path, "resolve", "run-verifier")
    assert code == 0 and "model cheap; tools queue-snapshot; persona verifier" in text
    code, text = run(tmp_path, "preflight", "agent/run-verifier")
    assert code == 0 and "can run here" in text                      # the real allow list grants it
    code, text = run(tmp_path, "resolve", "prompt/summarize-run")
    assert code == 2 and "take an agent" in text
    code, text = run(tmp_path, "show", "nope")
    assert code == 2 and "no capability 'nope'" in text


def test_persona_text_prefers_body_then_prompt_then_charter(tmp_path):
    cat, *_ = scan(tmp_path)
    entry = cat.canonical("persona", "verifier")
    assert entry is not None
    assert "You are the verifier" in catalog.persona_text(entry, cat)


def test_dupes_and_drift_verbs_exit_nonzero_when_they_find_something(tmp_path):
    assert run(tmp_path, "dupes")[0] == 0 and run(tmp_path, "drift")[0] == 0
    run(tmp_path, "shim", "prompt/summarize-run", to="devin")
    (tmp_path / "repo" / ".windsurf" / "rules" / "summarize-run.md").unlink()
    code, text = run(tmp_path, "drift")
    assert code == 1 and "no longer exists" in text


# ---- devin subagent profiles -------------------------------------------------------------------

def _devin_def(proj, name="builder", model="cheap", runs_on="[claude, devin]", needs=()):
    """Write a devin-capable agent def into the project's rules dir."""
    rules = proj / ".windsurf" / "rules"
    lines = ["kind: agent", f"name: {name}",
             "description: Builds one directive on its own branch and pushes it.",
             "prompt: summarize-run", f"model: {model}", "persona: verifier",
             f"runs_on: {runs_on}"]
    if needs:
        lines.append("needs:")
        lines += [f"  - {n}" for n in needs]
    (rules / f"{name}.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _rescan(home, proj, ws):
    return catalog.scan(catalog.default_roots(home, proj, ws))


def test_a_devin_profile_renders_frontmatter_body_and_pointer(tmp_path):
    cat, home, proj, ws = scan(tmp_path)
    _devin_def(proj, needs=["grant:Exec(uv run pytest)", "mcp:directive-queue",
                            "tool:queue-snapshot", "env:SOME_TOKEN", "agent:run-verifier"])
    cat = _rescan(home, proj, ws)
    entry = cat.canonical("agent", "builder")
    path = catalog.materialize(entry, "devin", proj, catalog=cat,
                               lane_models={"cheap": "swe-1-lite"})
    assert path == proj / ".devin" / "agents" / "builder.md"
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\nname: builder\n")
    assert 'description: "Builds one directive on its own branch and pushes it."' in text
    assert "\nmodel: swe-1-lite\n" in text                       # the lane's resolved devin slug
    assert "\nallowed-tools:\n  - exec\n  - mcp__directive-queue\n" in text
    # env:/agent: needs have no devin mapping - omitted, and the script tool's grant
    # collapses to the same `exec` entry.
    assert "SOME_TOKEN" not in text and "run-verifier" not in text
    assert "agentflow-pointer: " in text and "builder.yaml" in text
    persona_at, prompt_at = text.index("You are the verifier"), text.index("You are the summarizer")
    assert 0 < persona_at < prompt_at                              # persona body, then prompt body
    again = catalog.materialize(entry, "devin", proj, catalog=cat,
                                lane_models={"cheap": "swe-1-lite"})
    assert again.read_bytes() == path.read_bytes()                 # byte-stable re-render
    rescan = _rescan(home, proj, ws)
    render = rescan.installed_where("agent", "builder")[-1]
    assert render.is_shim and render.is_profile and render.scope == "project"
    assert render.spec.kind == "prompt"                            # a shim-shaped entry
    assert rescan.drift() == []


def test_a_profile_needs_devin_runs_on_and_a_resolvable_model(tmp_path):
    cat, home, proj, ws = scan(tmp_path)
    with pytest.raises(catalog.ShimError, match="no 'devin'"):
        catalog.materialize_profile(cat.canonical("agent", "run-verifier"),
                                    proj / ".devin" / "agents", cat)
    with pytest.raises(catalog.ShimError, match="only agent defs"):
        catalog.materialize_profile(cat.canonical("prompt", "summarize-run"),
                                    proj / ".devin" / "agents", cat)
    with pytest.raises(catalog.ShimError, match="no claude profile adapter"):
        catalog.materialize(cat.canonical("agent", "run-verifier"), "claude", proj, catalog=cat)
    _devin_def(proj, name="ghost", model="gpt-nonesuch")
    _devin_def(proj, name="laned")
    _devin_def(proj, name="slugged", model="swe-1.5")
    _devin_def(proj, name="claudey", model="sonnet")
    cat = _rescan(home, proj, ws)
    with pytest.raises(catalog.ShimError, match="cannot be composed"):
        catalog.materialize_profile(cat.canonical("agent", "ghost"),
                                    proj / ".devin" / "agents", cat)
    with pytest.raises(catalog.ShimError, match="does not resolve to a devin slug"):
        catalog.materialize_profile(cat.canonical("agent", "laned"),
                                    proj / ".devin" / "agents", cat, lane_models={})
    with pytest.raises(catalog.ShimError, match="does not resolve to a devin slug"):
        # a model capability that runs only on claude/agentflow is not a devin slug
        catalog.materialize_profile(cat.canonical("agent", "claudey"),
                                    proj / ".devin" / "agents", cat)
    path = catalog.materialize_profile(cat.canonical("agent", "slugged"),
                                       proj / ".devin" / "agents", cat,
                                       known_models={"SWE-1.5"})
    assert "\nmodel: swe-1.5\n" in path.read_text(encoding="utf-8")


def test_a_profile_never_clobbers_and_drift_flags_a_moved_def(tmp_path):
    cat, home, proj, ws = scan(tmp_path)
    _devin_def(proj)
    cat = _rescan(home, proj, ws)
    entry = cat.canonical("agent", "builder")
    mine = proj / ".devin" / "agents" / "builder.md"
    mine.parent.mkdir(parents=True)
    mine.write_text("---\nname: builder\ndescription: hand-written\nmodel: swe-1\n---\nMine.\n",
                    encoding="utf-8")
    with pytest.raises(catalog.ShimError, match="not an agentflow render"):
        catalog.materialize_profile(entry, proj / ".devin" / "agents", cat,
                                    lane_models={"cheap": "swe-1"})
    mine.unlink()
    catalog.materialize_profile(entry, proj / ".devin" / "agents", cat,
                                lane_models={"cheap": "swe-1"})
    target = proj / ".windsurf" / "rules" / "builder.yaml"
    target.write_text(target.read_text(encoding="utf-8").replace(
        "pushes it.", "never pushes."), encoding="utf-8")
    (e, why), = _rescan(home, proj, ws).drift()
    assert e.path == mine and "description changed" in why
    target.unlink()
    (e, why), = _rescan(home, proj, ws).drift()
    assert "no longer exists" in why
    assert run(tmp_path, "dupes")[0] == 0                          # a render is not a dupe


def test_the_machine_agents_dir_is_scanned_and_home_derived(tmp_path):
    home, proj, ws = tree(tmp_path)
    _devin_def(proj)
    cat = _rescan(home, proj, ws)
    agents_dir = catalog.devin_agents_dir(home)
    assert agents_dir.parent.name == "devin" and str(agents_dir).startswith(str(home))
    path = catalog.materialize_profile(cat.canonical("agent", "builder"), agents_dir, cat,
                                       lane_models={"cheap": "swe-1"})
    render = [e for e in _rescan(home, proj, ws).entries if e.path == path]
    assert len(render) == 1 and render[0].is_profile and render[0].scope == "machine"


def test_the_profile_verb_writes_project_and_machine_rosters(tmp_path, monkeypatch):
    monkeypatch.setattr(catalog_profiles, "_lane_models", lambda: {"cheap": "swe-1"})
    home, proj, ws = tree(tmp_path)
    _devin_def(proj)
    code, text = run(tmp_path, "profile", "agent/builder")
    assert code == 0 and "wrote" in text
    assert (proj / ".devin" / "agents" / "builder.md").is_file()
    code, text = run(tmp_path, "profile", "agent/builder", machine=True)
    assert code == 0
    assert (catalog.devin_agents_dir(home) / "builder.md").is_file()
    code, text = run(tmp_path, "profile", "agent/run-verifier")
    assert code == 1 and "no 'devin'" in text
    code, text = run(tmp_path, "profile", "prompt/summarize-run")
    assert code == 1 and "only agent defs" in text


def test_list_and_drift_cover_profile_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(catalog_profiles, "_lane_models", lambda: {"cheap": "swe-1"})
    home, proj, ws = tree(tmp_path)
    _devin_def(proj)
    code, text = run(tmp_path, "profile", "agent/builder")
    assert code == 0
    code, text = run(tmp_path, "list")
    assert "builder" in text and "2 copies" in text                 # own def + the render
    code, text = run(tmp_path, "drift")
    assert code == 0 and "no drift" in text
    (proj / ".windsurf" / "rules" / "builder.yaml").unlink()
    code, text = run(tmp_path, "drift")
    assert code == 1 and "builder.md" in text and "no longer exists" in text


def test_agy_shim_roots_and_mcp_servers(tmp_path):
    home, proj, ws = tree(tmp_path)
    roots = catalog.default_roots(home, proj, ws)
    assert proj / ".agents" / "skills" in roots["project"]
    assert home / ".gemini" / "config" / "skills" in roots["machine"]

    cat = _rescan(home, proj, ws)
    entry = cat.canonical("prompt", "summarize-run")
    path = catalog.materialize(entry, "agy", proj)
    assert path == proj / ".agents" / "skills" / "summarize-run" / "SKILL.md"
    assert "agentflow-pointer:" in path.read_text(encoding="utf-8")

    rescanned = _rescan(home, proj, ws)
    where = rescanned.installed_where("prompt", "summarize-run")
    assert [e.is_shim for e in where] == [False, True]
    assert rescanned.drift() == []

    antigravity_cfg = home / ".gemini" / "antigravity-cli" / "mcp_config.json"
    antigravity_cfg.parent.mkdir(parents=True)
    antigravity_cfg.write_text('{"mcpServers": {"directive-queue": {}, "agy-extra": {}}}',
                               encoding="utf-8")
    gemini_cfg = home / ".gemini" / "config" / "mcp_config.json"
    gemini_cfg.parent.mkdir(parents=True)
    gemini_cfg.write_text('{"mcpServers": {"gemini-tool": {}}}', encoding="utf-8")
    assert catalog.install_mcp_servers(home) == {"directive-queue", "agy-extra", "gemini-tool"}


def test_scan_skips_unreadable_roots(tmp_path, monkeypatch):
    home, proj, ws = tree(tmp_path)
    blocked = home / ".claude" / "skills"
    orig_exists = Path.exists

    def guarded_exists(self):
        if self == blocked:
            raise PermissionError("sandbox denied")
        return orig_exists(self)

    monkeypatch.setattr(Path, "exists", guarded_exists)
    cat = catalog.scan(catalog.default_roots(home, proj, ws))
    assert cat.canonical("agent", "run-verifier") is not None
    assert cat.canonical("prompt", "summarize-run") is not None
