"""Layer-2 ports: the typed shape of what today's `seams` namespaces carry.

Each `Protocol` names one concern's real seam attributes, with the signatures
their consumers already use - a description of what exists, measured across
the `default_seams()` builders in agentflow_loop, not a design for what might.
A seam attribute that is a bare callable becomes a method of the same name;
the one bare function carrying a whole port - `seams.git` - becomes `Git.run`.

`ModelClient` is deliberately absent: nothing calls a model API through a
seam - `devin`/`claude` always run as CLI subprocesses (ProcessRunner's
`devin`/`launch` members), so there is no consumer for a model-client port
(Ports_Formalize_Directive.md section 1).
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable


@runtime_checkable
class Git(Protocol):
    """`seams.git` (collective._git): one git call -> (exit code, output)."""

    def run(self, repo, *args, input_text: str | None = None) -> tuple[int, str]: ...


@runtime_checkable
class ProcessRunner(Protocol):
    """Runs or probes external commands and processes.

    `launch` keeps `*args, **kwargs` on purpose: its real signatures differ per
    builder - model_probe's (devin_cli, slug, text, workdir, log_path),
    eval_run's (cfg, text, workdir, log_path), digest_gate's (argv, cwd, env) -
    and this port describes them rather than picking one.
    """

    def run_command(self, command: list, timeout_s: float) -> tuple: ...
    def spawn(self, repo, parent, item, **kw) -> dict: ...
    def launch(self, *args, **kwargs): ...
    def terminate(self, pid: int) -> bool: ...
    def stop_pid(self, pid: int) -> bool: ...
    def pid_alive(self, pid: int, proc_started=None) -> bool: ...
    def ps(self, command: str) -> tuple[int, str]: ...
    def kill(self, pid: int) -> bool: ...
    def devin(self, exe: str, *args) -> tuple[int, str]: ...
    def uv_sync(self, repo) -> tuple[int, str]: ...
    def exists(self, path) -> bool: ...
    def build(self, settings) -> dict: ...


@runtime_checkable
class StateStore(Protocol):
    """Directive/queue reads and writes plus run and budget records.

    `read_state` is the dominant (path) shape - beat_known's builder passes
    (repo, file) instead. `scan` takes a workspace - overseer_status's builder
    binds it and takes no argument. `snapshot` is board.snapshot's
    (settings, now); cloud_watch's builder carries news.snapshot's (repo).
    Those variants are the seams' real diversity, noted rather than smoothed
    over.
    """

    def read_state(self, path): ...
    def directive_state(self, root, filename): ...
    def scan(self, workspace_root) -> list: ...
    def last_runs(self) -> dict: ...
    def snapshot(self, settings, now=None): ...
    def set_status(self, repo, filename, status, expected_status, *,
                   assigned_to=None, branch=None, note=None, actor=None,
                   delegated=False, trailing_note="") -> dict: ...
    def approve(self, repo, filename, *, assigned_to=None, base_branch=None,
                via_chat=False, actor=None, note=None, force=None,
                lint_override=None, lane_kind=None,
                lane_model=None) -> dict: ...
    def mark_run(self, run, tier, evidence, now) -> None: ...
    def budget_lines(self, settings) -> list: ...


@runtime_checkable
class Clock(Protocol):
    """Time reads and sleeping.

    `clock` is a monotonic float everywhere but digest_gate, whose builder
    hands a datetime; `now` is a datetime in admission/model_probe but epoch
    seconds in review_drain/draft_claims - left unannotated on purpose.
    """

    def clock(self) -> float: ...
    def now(self): ...
    def monotonic(self) -> float: ...
    def sleep(self, seconds: float) -> None: ...


@runtime_checkable
class Notifier(Protocol):
    """`seams.notify` (the message function) and `seams.notifier` (its factory)."""

    def notify(self, text: str, urgent: bool = False, message=None) -> str: ...
    def notifier(self, settings): ...


@runtime_checkable
class MailTransport(Protocol):
    """`seams.read_mail`/`seams.send_mail` - cloud_watch's and failover's mailbox."""

    def read_mail(self, name, since) -> list: ...
    def send_mail(self, to, text, topic: str = ""): ...


@runtime_checkable
class Dispatcher(Protocol):
    """The `spawn_*` seams: relaunch the agentflow CLI itself as a detached beat."""

    def spawn_tick(self): ...
    def spawn_cloud_watch(self): ...
    def spawn_overseer(self, settings, prompt_path, reason: str = "") -> dict: ...
    def spawn_pipelines(self): ...
