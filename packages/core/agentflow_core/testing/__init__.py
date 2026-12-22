"""In-memory fakes for the agentflow_core ports.

One fake per port, deterministic, recording every call so a test can assert
what the service asked for. No fake touches the filesystem, the network, a
real clock or a real subprocess.
"""

from __future__ import annotations


class FakeProcess:
    """What `launch` returns: a scripted exit code (None while "running")."""

    def __init__(self, code=None):
        self._code = code
        self.killed = False

    def poll(self):
        return self._code

    def kill(self):
        self.killed = True
        if self._code is None:
            self._code = -9


class FakeGit:
    """`Git`: records every call; results are scripted per args tuple."""

    def __init__(self, results=None, default=(0, "")):
        self.results = dict(results or {})
        self.default = default
        self.calls = []

    def run(self, repo, *args, input_text=None):
        self.calls.append((repo, args, input_text))
        return self.results.get(tuple(args), self.default)


class FakeProcessRunner:
    """`ProcessRunner`: records calls; `alive`/`existing`/`scripted` steer answers."""

    def __init__(self, scripted=None):
        self.scripted = dict(scripted or {})
        self.calls = []
        self.alive = set()
        self.existing = set()

    def _rec(self, name, *args, **kw):
        self.calls.append((name, args, kw))

    def run_command(self, command, timeout_s):
        self._rec("run_command", command, timeout_s)
        return self.scripted.get("run_command", (0, ""))

    def spawn(self, repo, parent, item, **kw):
        self._rec("spawn", repo, parent, item, **kw)
        return dict(self.scripted.get("spawn", {"file": "child.md"}))

    def launch(self, *args, **kwargs):
        self._rec("launch", *args, **kwargs)
        return self.scripted.get("launch", FakeProcess(0))

    def terminate(self, pid):
        self._rec("terminate", pid)
        self.alive.discard(pid)
        return self.scripted.get("terminate", True)

    def stop_pid(self, pid):
        self._rec("stop_pid", pid)
        self.alive.discard(pid)
        return self.scripted.get("stop_pid", True)

    def pid_alive(self, pid, proc_started=None):
        self._rec("pid_alive", pid, proc_started)
        return pid in self.alive

    def ps(self, command):
        self._rec("ps", command)
        return self.scripted.get("ps", (0, ""))

    def kill(self, pid):
        self._rec("kill", pid)
        self.alive.discard(pid)
        return self.scripted.get("kill", True)

    def devin(self, exe, *args):
        self._rec("devin", exe, *args)
        return self.scripted.get("devin", (-1, "devin not found"))

    def uv_sync(self, repo):
        self._rec("uv_sync", repo)
        return self.scripted.get("uv_sync", (0, ""))

    def exists(self, path):
        self._rec("exists", path)
        return str(path) in self.existing

    def build(self, settings):
        self._rec("build", settings)
        return dict(self.scripted.get("build", {}))


class FakeStateStore:
    """`StateStore`: dicts and lists for a store; every write is recorded."""

    def __init__(self, scripted=None):
        self.scripted = dict(scripted or {})
        self.states = {}
        self.directive_states = {}
        self.directives = []
        self.runs = {}
        self.budget = []
        self.snapshot_calls = []
        self.status_writes = []
        self.approvals = []
        self.marks = []

    def read_state(self, path):
        return self.states.get(str(path))

    def directive_state(self, root, filename):
        return self.directive_states.get((str(root), filename))

    def scan(self, workspace_root):
        return list(self.directives)

    def last_runs(self):
        return dict(self.runs)

    def snapshot(self, settings, now=None):
        self.snapshot_calls.append((settings, now))
        return self.scripted.get("snapshot")

    def set_status(self, repo, filename, status, expected_status, *,
                   assigned_to=None, branch=None, note=None, actor=None,
                   delegated=False, trailing_note=""):
        self.status_writes.append(
            (repo, filename, status, expected_status,
             {"assigned_to": assigned_to, "branch": branch, "note": note,
              "actor": actor, "delegated": delegated,
              "trailing_note": trailing_note}))
        return dict(self.scripted.get("set_status", {"status": status}))

    def approve(self, repo, filename, *, assigned_to=None, base_branch=None,
                via_chat=False, actor=None, note=None, force=None,
                lint_override=None, lane_kind=None, lane_model=None):
        self.approvals.append(
            (repo, filename,
             {"assigned_to": assigned_to, "base_branch": base_branch,
              "via_chat": via_chat, "actor": actor, "note": note,
              "force": force, "lint_override": lint_override,
              "lane_kind": lane_kind, "lane_model": lane_model}))
        return dict(self.scripted.get("approve", {"status": "Approved"}))

    def mark_run(self, run, tier, evidence, now):
        self.marks.append((run, tier, evidence, now))

    def budget_lines(self, settings):
        return list(self.budget)


class FakeClock:
    """`Clock`: `t` is the settable clock/monotonic time, `now_value` what now() says."""

    def __init__(self, t=0.0, now=None):
        self.t = t
        self.now_value = now
        self.slept = []

    def clock(self):
        return self.t

    def now(self):
        return self.now_value

    def monotonic(self):
        return self.t

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.t += seconds


class FakeNotifier:
    """`Notifier`: appends every notification; notifier() returns itself."""

    def __init__(self):
        self.sent = []
        self.built_for = []

    def notify(self, text, urgent=False, message=None):
        self.sent.append((text, urgent, message))
        return "sent"

    def notifier(self, settings):
        self.built_for.append(settings)
        return self


class FakeMailTransport:
    """`MailTransport`: `inbox` is what read_mail returns, `sent` what was mailed."""

    def __init__(self):
        self.inbox = []
        self.sent = []
        self.reads = []

    def read_mail(self, name, since):
        self.reads.append((name, since))
        return list(self.inbox)

    def send_mail(self, to, text, topic=""):
        self.sent.append((to, text))


class FakeDispatcher:
    """`Dispatcher`: records which beat name was requested; spawns nothing."""

    def __init__(self, result=None):
        self.result = result
        self.requested = []

    def spawn_tick(self):
        self.requested.append("tick")
        return self.result

    def spawn_cloud_watch(self):
        self.requested.append("cloud-watch")
        return self.result

    def spawn_overseer(self, settings, prompt_path, reason=""):
        self.requested.append(("overseer", reason))
        return dict(self.result or {})

    def spawn_pipelines(self):
        self.requested.append("pipelines")
        return self.result
