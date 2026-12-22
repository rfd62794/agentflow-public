"""The `Model` row: an explicit model slug on a directive, resolved at the
launch choke point ahead of the policy lane, refused at write time when the
models catalog snapshot does not list it."""

import json
from types import SimpleNamespace

from directive_queue_mcp import config, queue_block as qb, runner, service, store
from tests_queue.conftest import run_git
from tests_queue.test_service import CHEAP_POLICY, _lane_install, ws  # noqa: F401 - fixture


CATALOG = {
    "fetched_at": "2026-09-24T09:00:00+00:00",
    "families": [
        {"name": "SWE", "id": "swe", "aliases": ["swe-latest"],
         "variants": [{"id": "swe-1", "label": "SWE-1"}, {"id": "swe-1.5", "label": "SWE-1.5"}]},
        {"name": "Claude", "id": "claude", "aliases": ["opus"],
         "variants": [{"id": "claude-sonnet-5", "label": "Sonnet 5"}]},
    ],
}


def _catalog(tmp_path, data=CATALOG):
    models = tmp_path / "state" / "models"
    models.mkdir(parents=True, exist_ok=True)
    (models / "models_catalog.json").write_text(json.dumps(data), encoding="utf-8")


def _install(tmp_path, monkeypatch, policy=CHEAP_POLICY, catalog=True):
    _lane_install(tmp_path, monkeypatch, policy)
    if catalog:
        _catalog(tmp_path)


def _install_with_default(tmp_path, monkeypatch, model="swe-2-high"):
    """_install plus `[dispatch] default_model` - appended into the [dispatch]
    table _lane_install's toml already ends with."""
    _install(tmp_path, monkeypatch)
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + f'default_model = "{model}"\n',
                   encoding="utf-8")


def add_model_directive(repo, model, status="Queued", assigned="devin", policy=None,
                        name="Pinned_Directive.md", escalated=None):
    path = repo / "docs" / "directives" / name
    # A stamp is row + status-log line in one write (stamp_escalation): the
    # parser honors an `Escalated` row only beside the verb's own line.
    log = (f"2026-10-11 22:30 · agentflow-tick · Escalated {escalated}",) \
        if escalated else ()
    path.write_text("# Pinned\n\n" + qb.render(qb.QueueState(
        status, assigned, policy=policy, model=model, escalated=escalated,
        log=log)) + "\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "model directive")
    run_git(repo, "push", "-q", "origin", "main")
    return path


def _dispatch_note(path):
    return next(e for e in store.read_state(path).log if "Approved → In progress" in e)


# --- the row itself -----------------------------------------------------------


def test_the_model_row_round_trips_and_survives_every_write():
    text = "# T\n\n" + qb.render(qb.QueueState("Draft", "devin", model="swe-1.5")) + "\n"
    assert "| Model | swe-1.5 |" in text
    assert qb.parse(text).model == "swe-1.5"
    after = qb.apply(text, "Queued", "robert-claude", "2026-09-24 10:00")
    assert qb.parse(after).model == "swe-1.5"


def test_no_model_row_renders_nothing():
    assert "Model" not in qb.render(qb.QueueState("Draft", "devin"))


def test_model_slugs_reads_ids_family_ids_and_aliases(tmp_path, monkeypatch):
    _install(tmp_path, monkeypatch)
    assert {"swe-1", "swe-1.5", "swe", "swe-latest", "claude-sonnet-5", "opus"} <= config.model_slugs()


def test_model_slugs_is_none_without_a_snapshot(tmp_path, monkeypatch):
    _install(tmp_path, monkeypatch, catalog=False)
    assert config.model_slugs() is None
    assert config.model_slugs({}) is None


# --- resolution precedence at launch ------------------------------------------


def test_an_explicit_model_launches_on_that_model(ws, tmp_path, monkeypatch):  # noqa: F811
    repo, launched = ws
    _install(tmp_path, monkeypatch)
    path = add_model_directive(repo, "claude-sonnet-5")
    out = service.approve("DemoRepo", path.name, actor="robert-claude")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert cmd[cmd.index("--model") + 1] == "claude-sonnet-5"
    note = _dispatch_note(path)
    assert "lane=explicit; model=claude-sonnet-5" in note


def test_an_explicit_model_beats_the_cheap_policy_lane(ws, tmp_path, monkeypatch):  # noqa: F811
    repo, launched = ws
    _install(tmp_path, monkeypatch)
    path = add_model_directive(repo, "swe-1.5", policy="untested-module")
    out = service.approve("DemoRepo", path.name, actor="backlog-policy")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert cmd[cmd.index("--model") + 1] == "swe-1.5"
    assert "lane=explicit; model=swe-1.5" in _dispatch_note(path)


def test_without_a_model_row_the_cheap_lane_still_applies(ws, tmp_path, monkeypatch):  # noqa: F811
    repo, launched = ws
    _install(tmp_path, monkeypatch)
    path = add_model_directive(repo, None, policy="untested-module")
    out = service.approve("DemoRepo", path.name, actor="backlog-policy")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert cmd[cmd.index("--model") + 1] == "swe-1"
    assert "lane=cheap; model=swe-1" in _dispatch_note(path)


def test_neither_row_nor_policy_is_strong_on_the_default_model(ws, tmp_path, monkeypatch):  # noqa: F811
    repo, launched = ws
    _install(tmp_path, monkeypatch)
    path = add_model_directive(repo, None)
    out = service.approve("DemoRepo", path.name, actor="robert-claude")
    assert out["status"] == "In progress", out
    assert "--model" not in launched[0][0]
    assert "lane=strong; model=default" in _dispatch_note(path)


def test_a_configured_default_model_launches_on_it(ws, tmp_path, monkeypatch):  # noqa: F811
    """`[dispatch] default_model` - no `Model` row, no policy lane: the devin
    dispatch still launches on the install's named model (`--model <slug>`),
    not the account default. The slug needs no catalog snapshot entry."""
    repo, launched = ws
    _install_with_default(tmp_path, monkeypatch)
    path = add_model_directive(repo, None)
    out = service.approve("DemoRepo", path.name, actor="robert-claude")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert cmd[cmd.index("--model") + 1] == "swe-2-high"
    assert "lane=default; model=swe-2-high" in _dispatch_note(path)


def test_a_model_row_beats_the_default_model(ws, tmp_path, monkeypatch):  # noqa: F811
    repo, launched = ws
    _install_with_default(tmp_path, monkeypatch)
    path = add_model_directive(repo, "claude-sonnet-5")
    out = service.approve("DemoRepo", path.name, actor="robert-claude")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert cmd[cmd.index("--model") + 1] == "claude-sonnet-5"
    assert "lane=explicit; model=claude-sonnet-5" in _dispatch_note(path)


def test_a_policy_lane_beats_the_default_model(ws, tmp_path, monkeypatch):  # noqa: F811
    repo, launched = ws
    _install_with_default(tmp_path, monkeypatch)
    path = add_model_directive(repo, None, policy="untested-module")
    out = service.approve("DemoRepo", path.name, actor="backlog-policy")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert cmd[cmd.index("--model") + 1] == "swe-1"
    assert "lane=cheap; model=swe-1" in _dispatch_note(path)


def test_a_non_devin_agent_never_gets_the_devin_default_model(ws, tmp_path, monkeypatch):  # noqa: F811
    """`[dispatch] default_model` is a devin slug: a claude dispatch must never
    launch on `swe-2-high`. With no `Model` row it takes the claude default
    lane instead (§3.1)."""
    repo, launched = ws
    _install_with_default(tmp_path, monkeypatch)
    path = add_model_directive(repo, None, assigned="claude")
    out = service.approve("DemoRepo", path.name, actor="robert-claude")
    assert out["status"] == "In progress", out
    cmd = launched[0][0]
    assert cmd[cmd.index("--model") + 1] == "claude-sonnet-5"
    assert "swe-2-high" not in cmd
    assert "lane=sonnet (default)" in _dispatch_note(path)


def test_a_policy_lane_naming_a_listed_slug_launches_on_it(ws, tmp_path, monkeypatch):  # noqa: F811
    repo, launched = ws
    _install(tmp_path, monkeypatch, policy="authorised:\n  - kind: untested-module\n"
                                           "    repos: [DemoRepo]\n    lane: swe-1.5\n")
    path = add_model_directive(repo, None, policy="untested-module")
    out = service.approve("DemoRepo", path.name, actor="backlog-policy")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert cmd[cmd.index("--model") + 1] == "swe-1.5"
    assert "lane=policy; model=swe-1.5" in _dispatch_note(path)


def test_a_policy_lane_naming_an_unlisted_slug_falls_back_to_strong(ws, tmp_path, monkeypatch):  # noqa: F811
    repo, launched = ws
    _install(tmp_path, monkeypatch, policy="authorised:\n  - kind: untested-module\n"
                                           "    repos: [DemoRepo]\n    lane: gpt-nonesuch\n")
    path = add_model_directive(repo, None, policy="untested-module")
    out = service.approve("DemoRepo", path.name, actor="backlog-policy")
    assert out["status"] == "In progress", out
    assert "--model" not in launched[0][0]
    assert "lane=strong" in _dispatch_note(path)


def test_a_model_row_unlisted_at_launch_falls_back_to_strong(ws, tmp_path, monkeypatch):  # noqa: F811
    """Listed when approved, gone from a refreshed snapshot by dispatch time
    (redispatch): strong, never the policy lane, and the note says why."""
    repo, launched = ws
    _install(tmp_path, monkeypatch)
    path = add_model_directive(repo, "swe-1.5", status="Approved", policy="untested-module")
    _catalog(tmp_path, {"families": []})
    out = service.redispatch("DemoRepo", path.name, actor="robert-claude")
    assert out["status"] == "In progress", out
    assert "--model" not in launched[0][0]
    note = _dispatch_note(path)
    assert "lane=strong; model=default" in note and "Model swe-1.5 not honoured" in note


# --- the free SWE-2 quota lane (Free_Model_Quota_Gate) -------------------------


PLENTY_FREE_GB = 500.0   # the fake state-drive meter: far above the 60 GB floor
PLENTY_FREE_RAM_GB = 64.0  # the fake free-RAM meter: far above the 4 GB heavy-lease floor


def _budget_gate(monkeypatch, row, free_gb=PLENTY_FREE_GB, free_ram_gb=PLENTY_FREE_RAM_GB):
    """The settings + spend reads an enabled devin budget gate would see, fed
    one fixed verdict row - same seam style test_admission uses. The conftest
    stubs service.admission to an always-admit namespace, so the real module
    goes back first or the hold path under test never runs. The state-drive
    free-space meter is faked too (admission._state_volumes, the real form of
    the `disk_free_gb` seam), so the dispatch disk floor never depends on the
    machine's real free space, and so is the free-RAM meter (admission._free_ram,
    the heavy-lease floor), so neither depends on what else the machine runs."""
    from agentflow_loop import spend
    from directive_queue_mcp import admission
    fake = SimpleNamespace(limits=SimpleNamespace(max_concurrent_agents=0),
                           budget={"devin": {}})
    monkeypatch.setattr(service, "admission", admission)
    monkeypatch.setattr(admission, "_load_settings", lambda: fake)
    monkeypatch.setattr(admission, "_resources_ok", lambda s: (True, ""))
    monkeypatch.setattr(admission, "_state_volumes", lambda _volume: free_gb)
    monkeypatch.setattr(admission, "_free_ram", lambda: free_ram_gb)
    monkeypatch.setattr(spend, "latest", lambda s, now=None: "picture")
    monkeypatch.setattr(spend, "verdict", lambda picture, lane: row)


def test_a_free_model_dispatch_is_not_held_by_the_quota_pause(ws, tmp_path, monkeypatch):  # noqa: F811
    """`[dispatch] default_model` resolves swe-2-high before the budget gate;
    the row's free_ok lets it through while the paid lane is paused."""
    repo, launched = ws
    _install_with_default(tmp_path, monkeypatch)
    _budget_gate(monkeypatch, {"ok": False, "reason": "weekly quota 100% used",
                               "free_ok": True, "free_reason": "within ceilings"})
    path = add_model_directive(repo, None)
    out = service.approve("DemoRepo", path.name, actor="robert-claude")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert cmd[cmd.index("--model") + 1] == "swe-2-high"


def test_a_paid_model_dispatch_is_held_at_the_quota_pause(ws, tmp_path, monkeypatch):  # noqa: F811
    """NEGATIVE CONTROL: `| Model | swe-1 |` resolves but is not in the free
    set - the dispatch is held and the row keeps Approved for the next tick."""
    repo, launched = ws
    _install_with_default(tmp_path, monkeypatch)
    _budget_gate(monkeypatch, {"ok": False, "reason": "weekly quota 100% used",
                               "free_ok": True, "free_reason": "within ceilings"})
    path = add_model_directive(repo, "swe-1")
    out = service.approve("DemoRepo", path.name, actor="robert-claude")
    assert out["error"] == "held: devin budget paused: weekly quota 100% used", out
    assert out["status"] == "Approved"
    assert store.read_state(path).status == "Approved"
    assert launched == []


def test_a_devin_slug_row_on_a_claude_assignee_is_refused(ws, tmp_path, monkeypatch):  # noqa: F811
    """`Model | swe-1.5` on claude is not silently dropped: the row names a
    lane now, so an unknown value refuses the approval with the lane table in
    the reason (§5 case 3)."""
    repo, launched = ws
    _install(tmp_path, monkeypatch)
    path = add_model_directive(repo, "swe-1.5", assigned="claude")
    out = service.approve("DemoRepo", path.name, actor="robert-claude")
    assert "is not a claude lane" in out["error"]
    assert "haiku" in out["error"] and "sonnet" in out["error"]
    assert store.read_state(path).status == "Queued"
    assert launched == []


# --- refusal at write time ----------------------------------------------------


def test_an_unknown_slug_keeps_the_directive_in_draft(ws, tmp_path, monkeypatch):  # noqa: F811
    repo, _ = ws
    _install(tmp_path, monkeypatch)
    path = add_model_directive(repo, "gpt-nonesuch", status="Draft")
    out = service.set_status("DemoRepo", path.name, "Queued", "Draft", actor="robert-claude")
    assert "not in the models catalog snapshot" in out["error"]
    assert store.read_state(path).status == "Draft"


def test_a_listed_slug_leaves_draft(ws, tmp_path, monkeypatch):  # noqa: F811
    repo, _ = ws
    _install(tmp_path, monkeypatch)
    path = add_model_directive(repo, "SWE-1.5", status="Draft")            # case-insensitive
    out = service.set_status("DemoRepo", path.name, "Queued", "Draft", actor="robert-claude")
    assert out["status"] == "Queued", out


def test_no_snapshot_refuses_a_model_row(ws, tmp_path, monkeypatch):  # noqa: F811
    repo, _ = ws
    _install(tmp_path, monkeypatch, catalog=False)
    path = add_model_directive(repo, "swe-1.5", status="Draft")
    out = service.set_status("DemoRepo", path.name, "Queued", "Draft", actor="robert-claude")
    assert "agentflow models refresh" in out["error"]
    assert store.read_state(path).status == "Draft"


def test_a_malformed_model_row_is_refused(ws, tmp_path, monkeypatch):  # noqa: F811
    repo, _ = ws
    _install(tmp_path, monkeypatch)
    path = add_model_directive(repo, "swe 1.5; rm", status="Draft")
    out = service.set_status("DemoRepo", path.name, "Queued", "Draft", actor="robert-claude")
    assert "malformed Model" in out["error"]


def test_approve_refuses_an_unknown_slug_and_launches_nothing(ws, tmp_path, monkeypatch):  # noqa: F811
    repo, launched = ws
    _install(tmp_path, monkeypatch)
    path = add_model_directive(repo, "gpt-nonesuch")
    out = service.approve("DemoRepo", path.name, actor="robert-claude")
    assert "not in the models catalog snapshot" in out["error"]
    assert store.read_state(path).status == "Queued"
    assert launched == []


# --- claude lanes (Claude_Model_Lanes §3.1) ------------------------------------


def test_a_claude_assignee_launches_on_the_rows_lane(ws, tmp_path, monkeypatch):  # noqa: F811
    """§5 case 1: `Model | haiku` on a claude assignee -> `--model
    claude-haiku-4-5-20251001`, and the run record + dispatch note carry the
    lane name."""
    repo, launched = ws
    _install(tmp_path, monkeypatch)
    path = add_model_directive(repo, "haiku", assigned="claude")
    out = service.approve("DemoRepo", path.name, actor="robert-claude")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert cmd[0] == "C:/bin/claude.exe"
    assert cmd[cmd.index("--model") + 1] == "claude-haiku-4-5-20251001"
    record = runner.last_runs()[("demorepo", path.name.lower())]
    assert record["lane"] == "haiku"
    assert record["model"] == "claude-haiku-4-5-20251001"
    assert "lane=haiku; model=claude-haiku-4-5-20251001" in _dispatch_note(path)


def test_a_full_model_id_row_resolves_to_its_lane(ws, tmp_path, monkeypatch):  # noqa: F811
    """The row accepts a slug the lane table lists verbatim — the `Model`
    row's own contract — and it lands as an explicit lane, not a default."""
    repo, launched = ws
    _install(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "INSTALL_NAME", "personal-laptop")
    path = add_model_directive(repo, "claude-sonnet-5", assigned="claude-laptop",
                               name="Pinned_Claude.md")
    out = service.approve("DemoRepo", path.name, actor="robert-claude")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert cmd[cmd.index("--model") + 1] == "claude-sonnet-5"
    record = runner.last_runs()[("demorepo", path.name.lower())]
    assert record["lane"] == "sonnet"
    assert "lane=sonnet; model=claude-sonnet-5" in _dispatch_note(path)


def test_no_model_row_uses_the_claude_default_lane(ws, tmp_path, monkeypatch):  # noqa: F811
    """§5 case 2: a claude directive with no `Model` row launches on
    [dispatch] claude_default_lane — sonnet — marked "(default)" in the note."""
    repo, launched = ws
    _install(tmp_path, monkeypatch)
    path = add_model_directive(repo, None, assigned="claude")
    out = service.approve("DemoRepo", path.name, actor="robert-claude")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert cmd[cmd.index("--model") + 1] == "claude-sonnet-5"
    assert "lane=sonnet (default); model=claude-sonnet-5" in _dispatch_note(path)


def test_the_default_lane_is_configurable_to_haiku(ws, tmp_path, monkeypatch):  # noqa: F811
    repo, launched = ws
    _install(tmp_path, monkeypatch)
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + 'claude_default_lane = "haiku"\n',
                   encoding="utf-8")
    path = add_model_directive(repo, None, assigned="claude")
    out = service.approve("DemoRepo", path.name, actor="robert-claude")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert cmd[cmd.index("--model") + 1] == "claude-haiku-4-5-20251001"
    assert "lane=haiku (default)" in _dispatch_note(path)


def test_opus_is_never_the_default_even_when_configured(ws, tmp_path, monkeypatch):  # noqa: F811
    """§5 case 2, the pin: opus/fable must be asked for by name — a config
    value pointing the default at opus resolves to sonnet instead."""
    repo, launched = ws
    _install(tmp_path, monkeypatch)
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + 'claude_default_lane = "opus"\n',
                   encoding="utf-8")
    path = add_model_directive(repo, None, assigned="claude")
    out = service.approve("DemoRepo", path.name, actor="robert-claude")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert cmd[cmd.index("--model") + 1] == "claude-sonnet-5"


def test_an_explicit_opus_row_is_honoured(ws, tmp_path, monkeypatch):  # noqa: F811
    repo, launched = ws
    _install(tmp_path, monkeypatch)
    path = add_model_directive(repo, "opus", assigned="claude", name="Opus_Directive.md")
    out = service.approve("DemoRepo", path.name, actor="robert-claude")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert cmd[cmd.index("--model") + 1] == "claude-opus-5-5"
    assert runner.last_runs()[("demorepo", path.name.lower())]["lane"] == "opus"


def test_claude_lane_overrides_repoint_a_slug(ws, tmp_path, monkeypatch):  # noqa: F811
    """`[dispatch.claude_lanes]` per install: `Model | sonnet` launches on the
    overridden slug, and an added alias is a lane the row can name."""
    repo, launched = ws
    _install(tmp_path, monkeypatch)
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(cfg.read_text(encoding="utf-8")
                   + '[dispatch.claude_lanes]\nsonnet = "claude-sonnet-custom"\n'
                   + 'opusmini = "claude-opus-mini"\n', encoding="utf-8")
    path = add_model_directive(repo, "sonnet", assigned="claude")
    out = service.approve("DemoRepo", path.name, actor="robert-claude")
    assert out["status"] == "In progress", out
    assert launched[0][0][launched[0][0].index("--model") + 1] == "claude-sonnet-custom"
    path2 = add_model_directive(repo, "opusmini", assigned="claude", name="Alias_Directive.md")
    out = service.approve("DemoRepo", path2.name, actor="robert-claude")
    assert out["status"] == "In progress", out
    assert launched[1][0][launched[1][0].index("--model") + 1] == "claude-opus-mini"


def test_a_claude_row_needs_no_models_catalog_snapshot(ws, tmp_path, monkeypatch):  # noqa: F811
    """The lane table is code + agentflow.toml, not the devin catalog: no
    `agentflow models refresh` snapshot is needed to queue a lane row."""
    repo, _ = ws
    _install(tmp_path, monkeypatch, catalog=False)
    path = add_model_directive(repo, "haiku", status="Draft", assigned="claude")
    out = service.set_status("DemoRepo", path.name, "Queued", "Draft",
                             actor="robert-claude")
    assert out["status"] == "Queued", out


def test_a_bad_claude_default_lane_config_falls_back_to_sonnet(tmp_path, monkeypatch):
    """claude_default_lane only ever answers haiku or sonnet."""
    _install(tmp_path, monkeypatch)
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + 'claude_default_lane = "bogus"\n',
                   encoding="utf-8")
    assert config.claude_default_lane() == "sonnet"


def test_a_hand_written_child_cannot_escalate_past_its_parent(ws, tmp_path, monkeypatch):  # noqa: F811
    """The lane ceiling is checked at the dispatch choke point too, not just at
    create(): a `Parent` + `Model | opus` pair written by hand never passed
    through the spawn verb and refuses on approve."""
    repo, launched = ws
    _install(tmp_path, monkeypatch)
    (repo / "docs" / "directives" / "Parent_Directive.md").write_text(
        "# P\n\n" + qb.render(qb.QueueState("In progress", "claude", model="haiku"))
        + "\n", encoding="utf-8")
    child = repo / "docs" / "directives" / "Parent__1_work_Directive.md"
    child.write_text(
        "# C\n\n" + qb.render(qb.QueueState("Queued", "claude", model="opus",
                                          parent="Parent_Directive.md", depth=1))
        + "\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "child")
    run_git(repo, "push", "-q", "origin", "main")
    out = service.approve("DemoRepo", "Parent__1_work_Directive.md",
                          actor="robert-claude")
    assert "lane ceiling" in out["error"]
    assert launched == []
    # The refusal is a hold, not a rollback: the approval stands and the next
    # tick asks again (the parent may have moved to opus by then).
    assert store.read_state(child).status == "Approved"


# --- [dispatch.escalation]: the stamp and the pin at launch ---------------------


def _install_escalation(tmp_path, monkeypatch, floors=None):
    """_install plus an enabled `[dispatch.escalation]` allowlisting small-fix
    and a stubbed floor read - the cheap-first policy the review bump rides."""
    _install(tmp_path, monkeypatch)
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(cfg.read_text(encoding="utf-8")
                   + '[dispatch.escalation]\nenabled = true\n'
                   + 'families = ["small-fix"]\n', encoding="utf-8")
    from agentflow_loop import escalation
    monkeypatch.setattr(escalation, "measured_floors", lambda: floors or {})


def test_a_stamped_requeue_launches_on_the_bumped_lane(ws, tmp_path, monkeypatch):  # noqa: F811
    """The `Escalated` stamp + bumped `Model` row are the launch's answer:
    re-resolving the family floor would relaunch the retry on the lane it
    already missed under while the report counts a bump that never ran."""
    repo, launched = ws
    _install_escalation(tmp_path, monkeypatch, {"small-fix": "claude:haiku"})
    path = add_model_directive(
        repo, "sonnet", assigned="claude", name="Small_Fix_X_Directive.md",
        escalated="haiku → sonnet (review NEEDS_CHANGES)")
    out = service.approve("DemoRepo", path.name, actor="robert-claude")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert cmd[cmd.index("--model") + 1] == "claude-sonnet-5"
    assert "claude-haiku" not in " ".join(cmd)
    assert "lane=sonnet" in _dispatch_note(path)


def test_an_author_pin_beats_the_escalation_floor(ws, tmp_path, monkeypatch):  # noqa: F811
    """An unstamped `Model` row is the author's pin: cheap-first applies only
    to row-less directives, so an allowlisted family's measured floor must not
    downgrade an explicit opus."""
    repo, launched = ws
    _install_escalation(tmp_path, monkeypatch, {"small-fix": "claude:haiku"})
    path = add_model_directive(repo, "opus", assigned="claude",
                               name="Small_Fix_X_Directive.md")
    out = service.approve("DemoRepo", path.name, actor="robert-claude")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert cmd[cmd.index("--model") + 1] == "claude-opus-5-5"
    assert "lane=opus" in _dispatch_note(path)


def test_a_stamp_to_the_no_row_lane_stays_strong(ws, tmp_path, monkeypatch):  # noqa: F811
    """A devin bump to `strong` removes the `Model` row and leaves only the
    stamp: the cheap policy lane must not pull the requeue back down."""
    repo, launched = ws
    _install_escalation(tmp_path, monkeypatch, {"small-fix": "devin:swe-1"})
    path = add_model_directive(
        repo, None, assigned="devin", policy="untested-module",
        name="Small_Fix_X_Directive.md",
        escalated="default → strong (review NEEDS_CHANGES)")
    out = service.approve("DemoRepo", path.name, actor="backlog-policy")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert "--model" not in cmd
    assert "lane=strong" in _dispatch_note(path)
