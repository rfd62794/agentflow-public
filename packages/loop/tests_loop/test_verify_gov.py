"""Verify_Suite_Governor: the posture machine, cap selection, the Job Object
binding (faked - no real jobs are ever created in the suite), the
`<resource-kill>` marker's flow through the run seam and the recipe parser,
per-recipe overrides, the lane's hold class, and the doctor row.
"""

import json
import sys
import time
from types import SimpleNamespace

from agentflow_loop import (evidence, procs, verify, verify_failure_evidence,
                            verify_gov, verify_gov_job, verify_lane_skip,
                            verify_recipe, verify_reports, verify_setup_env)


def _clock_box(start=1000.0):
    """(t-list, clock): advance the clock by writing t[0] += seconds."""
    t = [float(start)]
    return t, (lambda: t[0])


def _settings(verify=None):
    return SimpleNamespace(verify=dict(verify or {}), state_dir="")


def _recipe(governor=None):
    return verify_recipe.Recipe(setup=[], build=[], test=["t"],
                                governor=governor)


def _reading(cpu=10.0, ram=4096.0, therm=None):
    return {"cpu_load_pct": cpu, "free_ram_mb": ram, "thermal_max_c": therm}


# --- config + resolve ---------------------------------------------------------


def test_the_config_ships_dark_and_parses_permissively():
    cfg = verify_gov.config_of(_settings())           # no [verify.governor]
    assert cfg.enabled is False
    assert cfg.cpu_cap_pct == verify_gov.DEFAULTS["cpu_cap_pct"]
    # A malformed value falls back to the default, never raises.
    cfg = verify_gov.config_of(_settings(
        {"governor": {"enabled": True, "cpu_cap_pct": "garbage",
                      "sustain_s": None}}))
    assert cfg.enabled is True
    assert cfg.cpu_cap_pct == verify_gov.DEFAULTS["cpu_cap_pct"]
    assert cfg.sustain_s == verify_gov.DEFAULTS["sustain_s"]
    cfg = verify_gov.config_of(_settings(
        {"governor": {"enabled": True, "cpu_cap_pct": 50,
                      "mem_limit_mb": "8192"}}))
    assert cfg.cpu_cap_pct == 50 and cfg.mem_limit_mb == 8192


def test_resolve_is_none_when_disabled_settingsless_or_opted_out():
    assert verify_gov.resolve(None) is None
    assert verify_gov.resolve(_settings()) is None                  # disabled
    on = _settings({"governor": {"enabled": True, "cpu_cap_pct": 60}})
    spec = verify_gov.resolve(on)
    assert spec is not None and spec["config"].cpu_cap_pct == 60
    # A recipe's governor = "off" is a hard opt-out even with the governor on.
    assert verify_gov.resolve(on, _recipe("off")) is None
    assert verify_gov.resolve(on, _recipe(" OFF ")) is None


def test_resolve_overlays_a_recipes_governor_dict():
    on = _settings({"governor": {"enabled": True, "cpu_cap_pct": 60,
                                 "cpu_cap_hot_pct": 10}})
    spec = verify_gov.resolve(on, _recipe({"cpu_cap_pct": 20}))
    assert spec["config"].cpu_cap_pct == 20          # the overlay wins
    assert spec["config"].cpu_cap_hot_pct == 10      # the rest is the section
    # A non-dict non-"off" override is ignored: the section alone stands.
    spec = verify_gov.resolve(on, _recipe(5))
    assert spec["config"].cpu_cap_pct == 60


# --- the posture machine -------------------------------------------------------


def _machine(**over):
    cfg = verify_gov.GovConfig(**{"enabled": True, **over})
    t, clock = _clock_box()
    return t, verify_gov.Posture(cfg, clock=clock)


def test_idle_stays_idle_on_calm_readings():
    t, m = _machine()
    out = m.update(_reading(cpu=10))
    assert out["state"] == "idle" and out["cap_pct"] == m.cfg.cpu_cap_pct
    assert out["transition"] == "" and not out["kill"]


def test_idle_to_busy_needs_the_full_sustain_a_burst_never_flaps():
    t, m = _machine(sustain_s=20, busy_threshold_pct=60)
    m.update(_reading(cpu=70))                      # starts the busy run
    t[0] += 10
    out = m.update(_reading(cpu=10))                # a dip resets the run
    assert out["state"] == "idle"
    m.update(_reading(cpu=70))                      # a new run starts
    t[0] += 19
    assert m.update(_reading(cpu=70))["state"] == "idle"     # 19 < 20
    t[0] += 1
    out = m.update(_reading(cpu=70))
    assert out["transition"] == "idle->busy" and out["state"] == "busy"
    assert out["cap_pct"] == m.cfg.cpu_cap_busy_pct


def test_busy_to_idle_waits_on_the_calm_sustain():
    t, m = _machine(sustain_s=20, busy_threshold_pct=60)
    m.update(_reading(cpu=70))
    t[0] += 25
    assert m.update(_reading(cpu=70))["state"] == "busy"
    m.update(_reading(cpu=10))                      # the calm run starts
    t[0] += 10
    assert m.update(_reading(cpu=10))["state"] == "busy"     # still held
    t[0] += 15
    out = m.update(_reading(cpu=10))
    assert out["transition"] == "busy->idle" and out["state"] == "idle"


def test_a_thermal_reading_at_the_warn_line_goes_hot_at_once():
    t, m = _machine(thermal_warn_c=80)
    out = m.update(_reading(cpu=10, therm=80.0))
    assert out["transition"] == "idle->hot" and out["state"] == "hot"
    assert out["cap_pct"] == m.cfg.cpu_cap_hot_pct
    assert not out["kill"]                          # hot gets its grace first


def test_free_ram_under_the_floor_goes_hot_at_once():
    t, m = _machine(min_free_ram_mb=1024)
    out = m.update(_reading(cpu=10, ram=1023.0))
    assert out["state"] == "hot"
    out = m.update(_reading(cpu=10, ram=1024.0))
    assert out["state"] == "hot"                    # at the line, not under,
    # stays hot - de-escalation waits on the calm sustain either way


def test_sustained_cpu_over_the_hot_line_goes_hot():
    t, m = _machine(hot_cpu_pct=95, hot_sustain_s=30, sustain_s=60,
                    busy_threshold_pct=60)
    m.update(_reading(cpu=96))
    t[0] += 29
    out = m.update(_reading(cpu=96))
    assert out["state"] == "idle"                   # 29 < 30
    t[0] += 1
    out = m.update(_reading(cpu=96))
    assert out["transition"] == "idle->hot"         # cpu trigger, not busy
    # (the sustain for busy was deliberately made longer than hot's)


def test_hot_past_grace_reports_the_kill_with_a_reason():
    t, m = _machine(hot_grace_s=120, thermal_warn_c=80)
    m.update(_reading(therm=81.0))                  # hot at once
    t[0] += 119
    assert not m.update(_reading(therm=81.0))["kill"]
    t[0] += 1
    out = m.update(_reading(therm=81.0))
    assert out["kill"] and "hot 120s" in out["why"]


def test_hot_escalates_down_only_after_calm_holds():
    t, m = _machine(sustain_s=20, thermal_warn_c=80)
    m.update(_reading(therm=81.0))                  # hot
    m.update(_reading(cpu=10, ram=4096, therm=None))
    t[0] += 10
    assert m.update(_reading(cpu=10))["state"] == "hot"
    t[0] += 15
    out = m.update(_reading(cpu=10))
    assert out["transition"] == "hot->idle"


def test_unknown_readings_neither_build_nor_break_a_run():
    t, m = _machine(sustain_s=20, busy_threshold_pct=60)
    m.update(_reading(cpu=70))                      # a busy run starts
    t[0] += 10
    out = m.update({"cpu_load_pct": None, "free_ram_mb": "garbage",
                    "thermal_max_c": object()})
    assert out["state"] == "idle"                   # an unknown changes nothing
    t[0] += 15
    out = m.update(_reading(cpu=70))
    assert out["state"] == "busy"                   # the run simply resumes


def test_cap_selection_follows_the_posture():
    cfg = verify_gov.GovConfig(enabled=True, cpu_cap_pct=75,
                               cpu_cap_busy_pct=35, cpu_cap_hot_pct=15)
    assert cfg.cap_for("idle") == 75
    assert cfg.cap_for("busy") == 35
    assert cfg.cap_for("hot") == 15


# --- the Job Object binding (a fake kernel32; no real jobs) ---------------------


class _FakeK32:
    """kernel32's job API as a recording fake: no real job exists, the calls
    and their payloads are what is under test."""

    def __init__(self, assign_ok=True):
        self.calls = []
        self.assign_ok = assign_ok

    def CreateJobObjectW(self, a, b):
        self.calls.append(("create",))
        return 0xABCD

    def AssignProcessToJobObject(self, job, proc):
        self.calls.append(("assign", job, proc))
        return self.assign_ok

    def SetInformationJobObject(self, job, klass, info, size):
        import ctypes
        data = ctypes.string_at(info, size)
        self.calls.append(("set", klass, data))
        return True

    def QueryInformationJobObject(self, job, klass, info, size, ret):
        import ctypes
        src = verify_gov_job._JOBOBJECT_LIMIT_VIOLATION_INFORMATION()
        src.ViolationLimitFlags = \
            verify_gov_job.JOB_OBJECT_LIMIT_PROCESS_MEMORY
        ctypes.memmove(info, ctypes.byref(src), ctypes.sizeof(src))
        self.calls.append(("query", klass))
        return True

    def TerminateJobObject(self, job, code):
        self.calls.append(("terminate", code))
        return True

    def CloseHandle(self, handle):
        self.calls.append(("close", handle))
        return True

    def OpenProcess(self, access, inherit, pid):
        self.calls.append(("open", pid))
        return 0xBEEF

    def SetPriorityClass(self, handle, klass):
        self.calls.append(("priority", klass))
        return True


def test_cpu_rate_units_map_a_whole_machine_share():
    # 10,000 units = one whole processor; pct x cpus x 100.
    assert verify_gov_job.cpu_rate_units(75, 16) == 120000
    assert verify_gov_job.cpu_rate_units(25, 16) == 40000
    assert verify_gov_job.cpu_rate_units(15, 28) == 42000
    assert verify_gov_job.cpu_rate_units(0, 8) == 0
    assert verify_gov_job.cpu_rate_units(400, 8) == 80000   # clamped to 100%


def test_a_job_creates_assigns_caps_terminates_and_closes():
    k32 = _FakeK32()
    job = verify_gov_job.Job(mem_limit_mb=512, k32=k32, cpus=16)
    assert job.create()
    calls = [c[0] for c in k32.calls]
    assert calls[:2] == ["create", "set"]            # the memory limit landed
    assert job.assign(SimpleNamespace(_handle=1234))
    assert job.ok
    assert job.set_cpu_cap(25)
    setcall = [c for c in k32.calls if c[0] == "set"][-1]
    info = verify_gov_job._JOBOBJECT_CPU_RATE_CONTROL_INFORMATION.from_buffer_copy(
        setcall[2])
    assert info.CpuRate == 40000                      # 25 x 16 x 100
    assert info.ControlFlags == (verify_gov_job.JOB_OBJECT_CPU_RATE_CONTROL_ENABLE
                               | verify_gov_job.JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP)
    assert job.terminate()
    job.close()
    assert k32.calls[-1][0] == "close" and job.handle is None


def test_set_tree_priority_default_still_sets_every_pid():
    """The governor's restore actuator keeps its old unconditional behavior;
    the never-raise rule belongs only to the new ceiling=True call shape."""
    k32 = _FakeK32()
    changed = verify_gov_job.set_tree_priority(
        [11, 12], verify_gov_job.BELOW_NORMAL_PRIORITY_CLASS, k32=k32)
    assert changed == 2
    assert [c for c in k32.calls if c[0] == "priority"] == [
        ("priority", verify_gov_job.BELOW_NORMAL_PRIORITY_CLASS),
        ("priority", verify_gov_job.BELOW_NORMAL_PRIORITY_CLASS)]


def test_an_assign_failure_leaves_an_unjobbed_run():
    job = verify_gov_job.Job(k32=_FakeK32(assign_ok=False))
    job.create()
    assert not job.assign(SimpleNamespace(_handle=1))
    assert not job.ok and "AssignProcessToJobObject" in job.error
    job.close()                                      # never raises


def test_mem_limit_flags_read_back_as_a_violation_note():
    job = verify_gov_job.Job(mem_limit_mb=512, k32=_FakeK32())
    job.create()
    assert job.violation_flags() \
        & verify_gov_job.JOB_OBJECT_LIMIT_PROCESS_MEMORY


def test_run_killing_tree_creates_and_assigns_the_job_around_popen(tmp_path):
    order = []

    class FakeJob:
        ok = True
        def create(self):
            order.append("create")
        def assign(self, proc):
            order.append(("assign", proc.pid))

    code, out = procs.run_killing_tree(
        f'"{sys.executable}" -c "print(1)"', cwd=tmp_path, timeout=30,
        job=FakeJob())
    assert code == 0 and out.strip() == "1"
    assert order[0] == "create" and order[1][0] == "assign"


def test_a_throwing_job_never_touches_the_run(tmp_path):
    class BadJob:
        def create(self):
            raise RuntimeError("no job api")
        def assign(self, proc):
            raise RuntimeError("assign failed")

    code, out = procs.run_killing_tree(
        f'"{sys.executable}" -c "print(2)"', cwd=tmp_path, timeout=30,
        job=BadJob())
    assert code == 0 and out.strip() == "2"


# --- the run seam's markers ----------------------------------------------------


class _FakeGovernor:
    def __init__(self, killed=None, mem_note=None):
        self.job = None
        self.killed_reason = killed
        self.mem_note = mem_note
        self.started = self.finished = 0

    def start(self, proc):
        self.started += 1

    def finish(self, code):
        self.finished += 1


def _run_with_governor(monkeypatch, governor, run_out=(0, "out")):
    monkeypatch.setattr(verify_gov, "governor_for",
                        lambda *a, **k: governor)
    monkeypatch.setattr(verify_setup_env.procs, "run_killing_tree",
                        lambda *a, **k: run_out)
    return verify_setup_env._run(
        "echo hi", ".", 60, governor={"config": verify_gov.GovConfig(enabled=True)})


def test_a_governor_kill_returns_the_resource_kill_marker(tmp_path, monkeypatch):
    gov = _FakeGovernor(killed="hot 120s+ (cpu_load_pct=98)")
    code, out = _run_with_governor(monkeypatch, gov, run_out=(1, "partial"))
    assert code == 1
    assert out.endswith("<resource-kill: hot 120s+ (cpu_load_pct=98)>")
    assert gov.finished == 1


def test_the_timeout_marker_stays_distinct_from_a_governor_kill(tmp_path,
                                                              monkeypatch):
    gov = _FakeGovernor()
    code, out = _run_with_governor(monkeypatch, gov,
                                 run_out=("timeout", "timed out after 60s"))
    assert code == 1 and out.endswith("<timed out>")
    assert "resource-kill" not in out


def test_a_mem_limit_note_rides_the_runs_tail(tmp_path, monkeypatch):
    gov = _FakeGovernor(mem_note="suite breached the 4096 MB job memory limit")
    code, out = _run_with_governor(monkeypatch, gov, run_out=(0, "ok"))
    assert code == 0 and "<governor: suite breached" in out


def test_a_disabled_spec_creates_no_governor(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(verify_gov, "governor_for",
                        lambda *a, **k: called.append(k) or None)
    monkeypatch.setattr(verify_setup_env.procs, "run_killing_tree",
                        lambda *a, **k: (0, "ok"))
    code, out = verify_setup_env._run("echo hi", ".", 60,
                                      governor={"config": verify_gov.GovConfig()})
    assert code == 0 and out == "ok"
    # disabled -> governor_for still consulted, returns None -> no job, no spawn kwargs
    assert called and called[0].get("extra_holder") is not None


def test_no_governor_spec_means_no_consultation_at_all(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(verify_gov, "governor_for",
                        lambda *a, **k: called.append(1))
    monkeypatch.setattr(verify_setup_env.procs, "run_killing_tree",
                        lambda *a, **k: (0, "ok"))
    code, _ = verify_setup_env._run("echo hi", ".", 60)
    assert code == 0 and called == []               # byte-identical path


# --- the Governor over a fake machine ------------------------------------------


class _FakeJob:
    def __init__(self):
        self.ok = True
        self.caps = []
        self.killed = []
        self.closed = False

    def set_cpu_cap(self, pct):
        self.caps.append(pct)
        return True

    def terminate(self):
        self.killed.append(True)
        return True

    def violation_flags(self):
        return 0

    def close(self):
        self.closed = True


def _readers(cpu=10.0, ram=4096.0, therm=None):
    return SimpleNamespace(cpu_load_pct=lambda: cpu,
                           free_ram_mb=lambda: ram,
                           thermal_max_c=lambda: therm,
                           tree_pids=lambda pid: [pid, pid + 1])


def test_governor_step_drives_the_job_cap_and_publishes():
    t, clock = _clock_box()
    job = _FakeJob()
    holder = {}
    cfg = verify_gov.GovConfig(enabled=True, sustain_s=20,
                               busy_threshold_pct=60)
    gov = verify_gov.Governor(config=cfg, job=job, readers=_readers(cpu=70),
                              extra_holder=holder, clock=clock)
    gov._proc = SimpleNamespace(pid=11)
    gov.step()                                       # idle: the 75% cap
    assert job.caps == [cfg.cpu_cap_pct]
    t[0] += 25
    gov.step()                                       # busy: the cap tightens
    assert job.caps[-1] == cfg.cpu_cap_busy_pct
    block = holder["governor"]
    assert block["posture"] == "busy" and block["samples"]
    assert block["transitions"][-1]["to"] == "busy"


def test_governor_kills_through_the_job_and_records_the_reason():
    t, clock = _clock_box()
    job = _FakeJob()
    holder = {}
    cfg = verify_gov.GovConfig(enabled=True, hot_grace_s=30,
                               thermal_warn_c=80)
    gov = verify_gov.Governor(config=cfg, job=job,
                              readers=_readers(therm=85),
                              extra_holder=holder, clock=clock)
    gov._proc = SimpleNamespace(pid=11)
    gov.step()                                       # hot at once
    t[0] += 31
    out = gov.step()                                 # past grace: the kill
    assert out["kill"] and job.killed == [True]
    assert gov.killed_reason
    assert holder["governor"]["killed"] == gov.killed_reason
    gov.finish()
    assert job.closed


def test_the_priority_fallback_actuates_when_no_job_exists(monkeypatch):
    t, clock = _clock_box()
    holder = {}
    seen = []
    monkeypatch.setattr(verify_gov_job, "set_tree_priority",
                        lambda pids, cls: seen.append((list(pids), cls)) or len(pids))
    cfg = verify_gov.GovConfig(enabled=True, sustain_s=20,
                               busy_threshold_pct=60)
    gov = verify_gov.Governor(config=cfg, job=None, readers=_readers(cpu=70),
                              extra_holder=holder, clock=clock,
                              restore_class=verify_gov_job.BELOW_NORMAL_PRIORITY_CLASS)
    gov._proc = SimpleNamespace(pid=11)
    gov.step()                                       # idle: restores, no demote
    t[0] += 25
    gov.step()                                       # busy: demotes the tree
    assert seen and seen[-1][1] == verify_gov_job.IDLE_PRIORITY_CLASS


# --- the recipe path ------------------------------------------------------------


def test_recipe_for_carries_the_governor_override(tmp_path, monkeypatch):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f"""\
[install]
name = "t"
workspace = "{tmp_path.as_posix()}/ws"
state_dir = "{tmp_path.as_posix()}/sd"
[approvers]
humans = ["t"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "o"
[accounts.devin]
team_id = "t"
[verify.recipes.work]
test = ["t1"]
governor = "off"
""", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    work = tmp_path / "work"
    work.mkdir()
    recipe = verify_recipe.recipe_for(work)
    assert recipe is not None and recipe.governor == "off"

    cfg.write_text(cfg.read_text(encoding="utf-8").replace(
        'governor = "off"', '[verify.recipes.work.governor]\ncpu_cap_pct = 20'),
        encoding="utf-8")
    recipe = verify_recipe.recipe_for(work)
    assert recipe is not None and recipe.governor == {"cpu_cap_pct": 20}


def test_a_recipe_steps_resource_kill_marker_sets_the_report(tmp_path):
    rep = verify.Report(branch="b")
    recipe = _recipe()
    seams = SimpleNamespace(
        run=lambda c, cwd, t: (1, "ran a while\n<resource-kill: thermal>"))
    code = verify_recipe._run_recipe(seams, recipe, tmp_path, 60, rep)
    assert code == 1
    assert rep.resource_kill and rep.resource_kill_reason == "thermal"
    assert rep.tail[-1].startswith("<resource-kill")
    assert rep.reasons == ["resource-kill: thermal"]
    assert not rep.timed_out


def test_the_flat_parse_names_resource_kill_beside_timed_out(tmp_path):
    # verify.py's flat-suite branch: the same marker the recipe reads.
    out = "some output\n<resource-kill: hot 120s+ (cpu_load_pct=98)>\n"
    m = verify_recipe.RESOURCE_KILL_RE.search(out)
    assert m is not None and m.group("why").startswith("hot 120s")
    assert verify_recipe.TIMED_OUT not in out.splitlines()


def test_render_names_the_resource_killed_outcome():
    rep = verify.Report(branch="b", resource_kill=True,
                        resource_kill_reason="hot 120s+")
    rep.reasons.append("resource-kill: hot 120s+")
    text = verify.render(rep)
    assert text.splitlines()[-1].startswith(
        "RESOURCE-KILLED (machine pressure, no verdict):")


def test_setup_steps_stay_ungoverned_in_the_basetemp_seam(tmp_path):
    from agentflow_loop.verify_basetemp import _basetemp_seams
    seen = []

    def fake_run(command, cwd, timeout, **kw):
        seen.append((command, kw.get("governor"), kw.get("extra_env")))
        return 0, "ok"

    seams = SimpleNamespace(run=fake_run)
    recipe = verify_recipe.Recipe(setup=["setup-cmd"], build=[], test=["test-cmd"])
    spec = {"config": verify_gov.GovConfig(enabled=True)}
    wrapped = _basetemp_seams(seams, tmp_path / "bt", recipe, fake_run,
                              {"UV_LINK_MODE": "copy"}, governor=spec)
    wrapped.run("setup-cmd", tmp_path, 60)
    wrapped.run("test-cmd", tmp_path, 60)
    assert seen[0][1] is None                        # setup: ungoverned
    assert seen[1][1] is spec                        # suite work: governed


# --- outcome / evidence / lane --------------------------------------------------


def test_outcome_and_evidence_fields_name_the_kill():
    rep = verify.Report(branch="b", resource_kill=True,
                        resource_kill_reason="hot grace")
    assert verify_reports.outcome_of(rep) == "resource-kill"
    fields = verify_failure_evidence.evidence_fields(rep)
    assert fields["resource_kill"] is True
    assert fields["resource_kill_reason"] == "hot grace"


def test_a_resource_killed_suite_record_never_reads_clean():
    ev = {"suite": {"passed": 5, "failed": 0, "skipped": 0, "cmd": "pytest",
                    "resource_kill": True, "tier": "local-verify",
                    "run_tier": "x", "verifier": "v"}}
    assert evidence.suite_is_clean(ev["suite"], "tree-sha") is False


def test_the_skip_ledger_parks_a_resource_killed_sha(tmp_path):
    now = time.time()
    verify_lane_skip.record_resource_kill(tmp_path, "r", "b", "sha1", now)
    left = verify_lane_skip.resource_kill_backoff_left(
        tmp_path, "r", "b", "sha1", now + 10)
    assert 3500 < left <= 3600                        # the one-hour park
    assert verify_lane_skip.backoff_left(tmp_path, "r", "b", "sha1", now) == 0
    assert verify_lane_skip.stale_backoff_left(tmp_path, "r", "b", "sha1",
                                               now) == 0
    # A different sha is a different key - never backed off.
    assert verify_lane_skip.resource_kill_backoff_left(
        tmp_path, "r", "b", "other", now) == 0
    # A later non-timeout outcome clears the key.
    verify_lane_skip.clear_timeout(tmp_path, "r", "b", "sha1")
    assert verify_lane_skip.resource_kill_backoff_left(
        tmp_path, "r", "b", "sha1", now) == 0


def test_the_lane_holds_a_resource_killed_rep_without_a_report(tmp_path):
    # verify_lane.run_one's hold path is the ledger park above plus a lane-log
    # line; the payload/merge side is covered by merge_ready's hold test.
    rep = verify.Report(branch="b", resource_kill=True,
                        resource_kill_reason="governor")
    payload = {"outcome": verify_reports.outcome_of(rep)}
    assert payload["outcome"] == "resource-kill"


def test_merge_ready_holds_a_resource_killed_rep():
    from agentflow_loop import merge_ready
    rep = verify.Report(branch="b", resource_kill=True,
                        resource_kill_reason="hot grace")
    rep.safe = False
    seams = SimpleNamespace(default_branch=lambda: "main",
                            # reviewed: the review half is test_merge_review.py's
                            review_hold=lambda branch, head, view: None,
                            verify=lambda *a, **k: rep)
    pr = {"number": 7, "title": "t", "isDraft": False,
          "baseRefName": "main", "headRefName": "b", "headRefOid": "abc"}
    view = {"comments": [], "files": [],
            "headRefOid": "abc"}
    outcome, _, _ = merge_ready.assess_pr(seams, "o/r", pr, verify=True,
                                        view=view)
    assert outcome.action == "held" and "resource-kill" in outcome.detail


# --- the doctor row --------------------------------------------------------------


def test_doctor_row_reports_disabled_and_enabled(tmp_path):
    ok, line = verify_gov.doctor_row(_settings())
    assert ok and "disabled" in line
    settings = _settings({"governor": {"enabled": True, "cpu_cap_pct": 75,
                                       "cpu_cap_busy_pct": 35,
                                       "cpu_cap_hot_pct": 15}})
    settings.state_dir = tmp_path
    from agentflow_loop import resource_sampler_io
    path = resource_sampler_io.runs_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    from datetime import datetime
    rec = {"at": datetime.now().isoformat(timespec="seconds"),
           "governor": {"posture": "hot", "cpu_cap_pct": 15,
                        "transitions": [{"from": "idle", "to": "busy"},
                                        {"from": "busy", "to": "hot"}],
                        "killed": "hot 120s+"}}
    path.write_text(json.dumps(rec) + "\n", encoding="utf-8")
    ok, line = verify_gov.doctor_row(settings)
    assert ok
    assert "enabled" in line and "cap 75" in line
    assert "1 governed run(s)" in line and "2 posture transition(s)" in line
    assert "caps engaged on 1" in line and "1 resource-kill(s)" in line


def test_run_composes_governor_and_adaptive_kwargs(tmp_path):
    # Both seams ride one _run: the watched runner still finishes the governor
    # and surfaces its kill marker.
    import inspect
    from agentflow_loop import verify_setup_env
    params = inspect.signature(verify_setup_env._run).parameters
    assert params["governor"].default is None
    assert params["adaptive"].default is None
    cfg = {"enabled": True, "stall_s": 0, "project_min_pct": 0}

    class Gov:
        job = None
        killed_reason = "hot 120s+"
        mem_note = ""
        finished = None

        def start(self, proc):
            pass

        def finish(self, code):
            Gov.finished = code

    gov = Gov()
    from unittest import mock
    with mock.patch.object(verify_setup_env, "_governor_for", return_value=gov):
        code, out = verify_setup_env._run(
            f"\"{sys.executable}\" -c pass", tmp_path, 30, governor={"x": 1},
            adaptive={**verify_setup_env.verify_adaptive.config_for({}), **cfg,
                      "enabled": True})
    assert Gov.finished == 0
    assert code == 1 and "<resource-kill: hot 120s+>" in out
