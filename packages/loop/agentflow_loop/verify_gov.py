"""verify_gov: the suite governor's pure policy (Verify_Suite_Governor_Directive).

Admission controls (worker_decision's -n, heavy_test_slot's one slot) size a
suite at launch and then let it run flat out for up to three hours; below-
normal priority still eats every idle cycle. The governor is the runtime
bound under that: a Posture machine (idle -> busy -> hot) over machine
readings, driving a Windows Job Object's CPU-rate cap (verify_gov_job) - or,
where jobs are unavailable, a per-pid priority demotion - and, past a
hot-posture grace, a resource-kill that reports like queue_timeout, never
like a code failure.

Config is permissive `[verify.governor]` (dark by default: enabled = false
changes nothing); a recipe's `[verify.recipes.<repo>.governor]` dict overrides
per repo, and `governor = "off"` opts one out - a known-heavy suite Robert
runs attended. The `governor = "kill"` flag (opt a recipe into kills) is
noted in the directive for later, not built: every enabled run can kill.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from types import SimpleNamespace

#: [verify.governor] keys and the ships-dark defaults (the directive's table,
#: plus the hot-posture knobs its section 6 names). Every key is permissive:
#: a malformed value falls back to the default, never a run failure.
DEFAULTS = {
    "enabled": False,
    "cpu_cap_pct": 75.0,
    "cpu_cap_busy_pct": 35.0,
    "cpu_cap_hot_pct": 15.0,
    "busy_threshold_pct": 60.0,
    "hot_cpu_pct": 95.0,
    "sample_s": 5.0,
    "sustain_s": 20.0,
    "hot_sustain_s": 30.0,
    "hot_grace_s": 120.0,
    "mem_limit_mb": 0,
    "min_free_ram_mb": 1024.0,
}


@dataclass(frozen=True)
class GovConfig:
    enabled: bool = False
    cpu_cap_pct: float = DEFAULTS["cpu_cap_pct"]
    cpu_cap_busy_pct: float = DEFAULTS["cpu_cap_busy_pct"]
    cpu_cap_hot_pct: float = DEFAULTS["cpu_cap_hot_pct"]
    busy_threshold_pct: float = DEFAULTS["busy_threshold_pct"]
    hot_cpu_pct: float = DEFAULTS["hot_cpu_pct"]
    sample_s: float = DEFAULTS["sample_s"]
    sustain_s: float = DEFAULTS["sustain_s"]
    hot_sustain_s: float = DEFAULTS["hot_sustain_s"]
    hot_grace_s: float = DEFAULTS["hot_grace_s"]
    mem_limit_mb: int = 0
    min_free_ram_mb: float = DEFAULTS["min_free_ram_mb"]
    #: The thermal warn line the resolved hardware profile sets (sensors'
    #: zone_temp_warn_c / profile thermal warn); not a [verify.governor] key.
    thermal_warn_c: float = 80.0

    def cap_for(self, posture: str) -> float:
        """The whole-machine CPU ceiling a posture applies."""
        return {"idle": self.cpu_cap_pct, "busy": self.cpu_cap_busy_pct,
                "hot": self.cpu_cap_hot_pct}.get(posture, self.cpu_cap_pct)


def _bool(v, default) -> bool:
    return v if isinstance(v, bool) else bool(default)


def _num(v, default) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return float(default)


def _opt(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def config_of(settings, overrides=None) -> GovConfig:
    """The resolved [verify.governor]: defaults <- the install's section <-
    `overrides` (a recipe's [verify.recipes.<repo>.governor] dict). Every key
    permissive; a non-dict section or overrides contributes nothing."""
    raw = getattr(settings, "verify", None)
    cfg = raw.get("governor") if isinstance(raw, dict) else None
    merged = dict(DEFAULTS)
    for source in (cfg, overrides):
        if isinstance(source, dict):
            merged.update(source)
    kw = {}
    for key in DEFAULTS:
        if key == "enabled":
            kw[key] = _bool(merged.get(key), DEFAULTS[key])
        elif key == "mem_limit_mb":
            kw[key] = int(_num(merged.get(key), DEFAULTS[key]))
        else:
            kw[key] = _num(merged.get(key), DEFAULTS[key])
    return GovConfig(**kw)


def resolve(settings, recipe=None) -> dict | None:
    """The governor spec _verify hands the suite seam, or None when the
    governor is off for this run. A recipe's governor="off" is a hard opt-out;
    a dict merges over [verify.governor], so a recipe can also enable or
    retune it. Resolved once per run, beside the recipe's other resolutions
    (_resolve_workers) - no second config read."""
    if settings is None:
        return None
    overrides = getattr(recipe, "governor", None) if recipe is not None else None
    if isinstance(overrides, str):
        if overrides.strip().lower() == "off":
            return None
        overrides = None
    cfg = config_of(settings, overrides if isinstance(overrides, dict) else None)
    if not cfg.enabled:
        return None
    return {"config": cfg, "settings": settings}


def _streak(since, holds, now):
    """The since-clock for a condition: when `holds` the run's standing start
    (or its new start), else None."""
    if not holds:
        return None
    return since if since is not None else now


class Posture:
    """The governor's posture machine - pure policy, fully unit-tested.

    idle -> busy -> hot with hysteresis: every transition waits on its
    condition holding for `sustain_s` (a burst never flaps the cap), except
    the immediate hot triggers (a thermal reading at the profile's warn line,
    free RAM under min_free_ram_mb) which enter at once, and the CPU-hot
    trigger which needs `hot_sustain_s` at >= hot_cpu_pct. An unknown reading
    (None) neither builds nor breaks a run - hardware_health._qualifies'
    "could not look is not a no". hot past `hot_grace_s` reports kill due;
    the tree's death is the Governor's call, not the machine's.
    """

    def __init__(self, cfg: GovConfig, *, clock=time.monotonic):
        self.cfg = cfg
        self._clock = clock
        self.state = "idle"
        self.since = float(clock())
        self.transitions: list[dict] = []
        self._busy_since = self._calm_since = self._hot_cpu_since = None

    def _held(self, since, window, now) -> bool:
        return since is not None and now - since >= window

    def update(self, reading: dict) -> dict:
        """One sample: {"cpu_load_pct", "free_ram_mb", "thermal_max_c"} (any
        may be None). Returns {state, cap_pct, transition, kill, why}."""
        now = float(self._clock())
        cfg = self.cfg
        cpu = _opt(reading.get("cpu_load_pct"))
        ram = _opt(reading.get("free_ram_mb"))
        therm = _opt(reading.get("thermal_max_c"))

        if cpu is not None:
            over = cpu >= cfg.busy_threshold_pct
            self._busy_since = _streak(self._busy_since, over, now)
            self._calm_since = _streak(self._calm_since, not over, now)
            self._hot_cpu_since = _streak(self._hot_cpu_since,
                                          cpu >= cfg.hot_cpu_pct, now)

        hot = ((therm is not None and therm >= cfg.thermal_warn_c)
               or (ram is not None and ram < cfg.min_free_ram_mb)
               or self._held(self._hot_cpu_since, cfg.hot_sustain_s, now))
        if hot:
            desired = "hot"
        elif cpu is None:
            desired = self.state            # an unknown load changes nothing
        elif cpu >= cfg.busy_threshold_pct:
            desired = "busy"
        else:
            desired = "idle"

        transition = ""
        if desired != self.state:
            window = self._busy_since if desired == "busy" else self._calm_since
            if desired == "hot" or self._held(window, cfg.sustain_s, now):
                transition = f"{self.state}->{desired}"
                self.transitions.append(
                    {"at": round(now, 1), "from": self.state, "to": desired,
                     "cpu_load_pct": cpu, "free_ram_mb": ram,
                     "thermal_c": therm})
                self.state, self.since = desired, now

        kill = self.state == "hot" \
            and self._held(self.since, cfg.hot_grace_s, now)
        why = (f"hot {cfg.hot_grace_s:g}s+ (cpu_load_pct={cpu}, "
               f"free_ram_mb={ram}, thermal_max_c={therm})") if kill else ""
        return {"state": self.state, "cap_pct": cfg.cap_for(self.state),
                "transition": transition, "kill": kill, "why": why}


class Governor:
    """The daemon thread bound to one suite run - resource_sampler.Sampler's
    exact shape: start(proc) through the same on_spawn seam, finish() when
    the run ends. Every sample lands in self.samples AND the shared
    extra_holder["governor"] block the run's resource record carries
    (additive; readers ignore unknown keys)."""

    def __init__(self, *, config: GovConfig, job=None, readers=None,
                 extra_holder=None, restore_class=None, log=None,
                 clock=time.monotonic, sleeper=None):
        self.cfg = config
        self.job = job
        self._readers = readers if readers is not None else _default_readers()
        self._holder = extra_holder if isinstance(extra_holder, dict) else None
        self._restore_class = restore_class      # the launch class idle restores
        self._log = log
        self._machine = Posture(config, clock=clock)
        self._clock = clock
        self._t0 = float(clock())
        self._sleep = sleeper
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._proc = None
        self._applied_cap: float | None = None
        self._applied_cls: int | None = None
        self.samples: list[dict] = []
        self.transitions = self._machine.transitions
        self.killed_reason: str | None = None
        self.mem_note: str | None = None

    def start(self, proc) -> None:
        """Sampler.start's twin: bind the run's proc, launch the loop. Any
        failure leaves a no-thread governor - the run itself is untouched."""
        try:
            self._proc = proc
            self._actuate()                     # the idle cap goes on at spawn
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()
        except Exception:                                                # noqa: BLE001
            self._thread = None

    def _read(self) -> dict:
        out = {"cpu_load_pct": None, "free_ram_mb": None, "thermal_max_c": None}
        for key in out:
            try:
                out[key] = getattr(self._readers, key)()
            except Exception:                                            # noqa: BLE001
                pass
        return out

    def step(self) -> dict:
        """One governed sample: read -> posture -> actuate -> kill -> publish;
        the sample and the cap land before a due kill, and the publish lands
        last so the record carries the kill's reason. The thread's body and
        the unit tests' driver."""
        reading = self._read()
        out = self._machine.update(reading)
        self.samples.append({
            "t": round(float(self._clock()) - self._t0, 1),
            "cpu_load_pct": reading["cpu_load_pct"],
            "free_ram_mb": reading["free_ram_mb"],
            "posture": out["state"], "cpu_cap_pct": out["cap_pct"],
            **({"thermal_c": reading["thermal_max_c"]}
               if reading["thermal_max_c"] is not None else {})})
        self._actuate()
        if out.get("kill"):
            self._kill(out.get("why") or "hot posture past grace")
        self._publish()
        return out

    def _run(self) -> None:
        try:
            wait = self._sleep or self._stop.wait
            while not self._stop.is_set():
                if self.step().get("kill"):
                    return
                wait(max(0.0, float(self.cfg.sample_s)))
        except Exception:                                                # noqa: BLE001
            pass

    def _actuate(self) -> None:
        """Apply the posture's cap: the job's CpuRate when a live job exists,
        else the per-pid priority demotion (IDLE class under busy/hot, the
        launch class back under idle). Only a change costs a syscall."""
        if self.job is not None and self.job.ok:
            cap = self.cfg.cap_for(self._machine.state)
            if cap != self._applied_cap:
                try:
                    if self.job.set_cpu_cap(cap):
                        self._applied_cap = cap
                except Exception:                                        # noqa: BLE001
                    pass
            return
        cls = self._restore_class if self._machine.state == "idle" \
            else _idle_class()
        if cls is None or cls == self._applied_cls or self._proc is None:
            return
        try:
            from agentflow_loop import verify_gov_job
            pids = list(self._readers.tree_pids(int(self._proc.pid)))
            verify_gov_job.set_tree_priority(pids, cls)
            self._applied_cls = cls
        except Exception:                                                # noqa: BLE001
            pass

    def _kill(self, why: str) -> None:
        self.killed_reason = why
        self._emit(f"verify governor: resource-kill - {why}")
        ok = False
        if self.job is not None and self.job.ok:
            try:
                ok = bool(self.job.terminate())
            except Exception:                                            # noqa: BLE001
                ok = False
        if not ok and self._proc is not None:
            try:
                from agentflow_loop import procs
                procs._kill_tree(self._proc)
            except Exception:                                            # noqa: BLE001
                pass

    def _publish(self) -> None:
        if self._holder is None:
            return
        try:
            self._holder["governor"] = {
                "posture": self._machine.state,
                "cpu_cap_pct": self._applied_cap,
                "samples": self.samples[-100:],
                "transitions": list(self._machine.transitions),
                **({"killed": self.killed_reason} if self.killed_reason else {}),
                **({"mem_note": self.mem_note} if self.mem_note else {})}
        except Exception:                                                # noqa: BLE001
            pass

    def _emit(self, line: str) -> None:
        try:
            if self._log is not None:
                self._log(line)
        except Exception:                                                # noqa: BLE001
            pass

    def finish(self, exit=None, timeout_s: float = 5.0) -> None:
        """Stop the loop, stamp the mem-limit note, close the job; never
        blocks longer than timeout_s and never raises - Sampler.finish's
        contract, so _run's tail stays one shape."""
        try:
            self._stop.set()
            if self._thread is not None:
                self._thread.join(timeout_s)
        except Exception:                                                # noqa: BLE001
            pass
        try:
            if self.job is not None and self.cfg.mem_limit_mb > 0:
                from agentflow_loop import verify_gov_job
                if self.job.violation_flags() \
                        & verify_gov_job.JOB_OBJECT_LIMIT_PROCESS_MEMORY:
                    self.mem_note = (f"suite breached the "
                                     f"{self.cfg.mem_limit_mb:g} MB job "
                                     "memory limit")
        except Exception:                                                # noqa: BLE001
            pass
        try:
            if self.job is not None:
                self.job.close()
        except Exception:                                                # noqa: BLE001
            pass
        self._publish()


def _idle_class():
    try:
        from agentflow_loop import verify_gov_job
        return verify_gov_job.IDLE_PRIORITY_CLASS
    except Exception:                                                    # noqa: BLE001
        return None


def _default_readers():
    """The live machine seams: resources' probes plus hardware_health_io's
    thermal read and resource_sampler_io's tree walk - all already fail-soft."""
    from agentflow_loop import resource_sampler_io, resources

    def thermal_max_c():
        try:
            from agentflow_loop import hardware_health_io
            zones = hardware_health_io.read_thermal_zones() or []
            return max(zones) if zones else None
        except Exception:                                                # noqa: BLE001
            return None

    return SimpleNamespace(
        cpu_load_pct=lambda: resources.cpu_load_pct(0.25),
        free_ram_mb=lambda: resources.free_ram_gb() * 1024,
        thermal_max_c=thermal_max_c,
        tree_pids=resource_sampler_io.default_readers().tree_pids)


def _thermal_warn(settings) -> float:
    """The install's resolved thermal warn line: the hardware profile's
    zone_temp_warn_c through hardware_health.thresholds (explicit [hardware]
    keys still win there); the sensors default 80 when nothing resolves."""
    try:
        from agentflow_loop import hardware_health
        return float(hardware_health.thresholds(settings).get(
            "zone_temp_warn_c", hardware_health.DEFAULTS["zone_temp_warn_c"]))
    except Exception:                                                    # noqa: BLE001
        return 80.0


def governor_for(spec, *, extra_holder=None, priority="normal", log=None,
                 readers=None, job=None, clock=None, sleeper=None):
    """The Governor for one _run call, or None. `spec` is resolve()'s dict; a
    None/non-dict spec or a disabled config is a no-governor - exactly
    today's behaviour. job/readers/clock/sleeper are the test seams;
    production callers pass only spec (+holder/priority/log)."""
    if not isinstance(spec, dict):
        return None
    cfg = spec.get("config")
    if not isinstance(cfg, GovConfig) or not cfg.enabled:
        return None
    try:
        cfg = replace(cfg, thermal_warn_c=_thermal_warn(spec.get("settings")))
    except Exception:                                                    # noqa: BLE001
        pass
    try:
        from agentflow_loop import verify_gov_job
        if job is None:
            job = verify_gov_job.Job(mem_limit_mb=cfg.mem_limit_mb)
        return Governor(config=cfg, job=job, readers=readers,
                        extra_holder=extra_holder,
                        restore_class=verify_gov_job.PRIORITY_CLASSES.get(
                            str(priority),
                            verify_gov_job.NORMAL_PRIORITY_CLASS),
                        log=log if log is not None else print,
                        clock=clock or time.monotonic, sleeper=sleeper)
    except Exception:                                                    # noqa: BLE001
        return None


def doctor_row(settings, *, now=None) -> tuple[bool, str]:
    """The `verify: governor` doctor line: enabled?, posture transitions and
    resource-kills in the last 24 h, and how many governed runs actually
    engaged a posture cap - read off the governor blocks the sampler's
    resource-runs.jsonl records carry. Always ok=True (informational)."""
    cfg = config_of(settings)
    if not cfg.enabled:
        return True, "verify: governor disabled ([verify.governor] enabled=false)"
    try:
        from agentflow_loop import resource_sampler_io
        records = resource_sampler_io.read_records(
            resource_sampler_io.runs_path(getattr(settings, "state_dir", "")))
    except Exception:                                                    # noqa: BLE001
        records = []
    try:
        cutoff = (now or datetime.now()) - timedelta(hours=24)
    except Exception:                                                    # noqa: BLE001
        cutoff = datetime.now() - timedelta(hours=24)
    runs = transitions = kills = engaged = 0
    for rec in records:
        gov = rec.get("governor")
        if not isinstance(gov, dict):
            continue
        at = resource_sampler_io._parse(rec.get("at"))
        if at is None:
            continue
        if at.tzinfo is not None:
            at = at.replace(tzinfo=None)    # a naive compare; the ledger is local
        if at < cutoff:
            continue
        runs += 1
        trs = [t for t in (gov.get("transitions") or [])
               if isinstance(t, dict)]
        transitions += len(trs)
        kills += 1 if gov.get("killed") else 0
        engaged += 1 if any(t.get("to") in ("busy", "hot") for t in trs) else 0
    return True, (f"verify: governor enabled, cap {cfg.cpu_cap_pct:g}% "
                  f"(busy {cfg.cpu_cap_busy_pct:g}%, hot "
                  f"{cfg.cpu_cap_hot_pct:g}%); {runs} governed run(s) in 24h, "
                  f"{transitions} posture transition(s), caps engaged on "
                  f"{engaged}, {kills} resource-kill(s)")


def mark_resource_kill(rep, text, *, loose: bool = False) -> bool:
    """Stamp `rep` as governor-killed when `text` carries the runner's
    `<resource-kill: why>` marker (`loose`: a bare marker line with no
    parsable reason still counts, reason ""). True when it stamped."""
    from agentflow_loop.verify_recipe import RESOURCE_KILL_RE
    m = RESOURCE_KILL_RE.search(text or "")
    if m is None and not (loose and "<resource-kill" in (text or "")):
        return False
    rep.resource_kill = True
    rep.resource_kill_reason = m.group("why").strip() if m else ""
    rep.reasons.append(f"resource-kill: {rep.resource_kill_reason}")
    return True
