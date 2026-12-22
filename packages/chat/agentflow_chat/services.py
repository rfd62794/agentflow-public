"""What the router's commands do on an AgentFlow install. The router itself stays pure."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from datetime import datetime
from pathlib import Path

from agentflow_chat.conversation import Sessions, live_session
from agentflow_chat.message import Message

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
_DETACH = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
ANSWER_TIMEOUT_S = 15 * 60
# The verbs `low` power refuses: the ones that create or move dispatched work.
# Reads, questions and the board stay on - the mode dims the install, not the chat.
LOW_REFUSED_KINDS = frozenset({"devin", "approve", "roadmap", "queue_action",
                               "requeue", "dispatch", "done", "kill"})


def sessions(settings) -> Sessions:
    return Sessions(settings.state_dir / "chat-sessions.json")


def _human_actors() -> frozenset:
    """The queue's roster of Robert-at-a-keyboard actors; empty if the queue is
    absent, which fails the power setter closed rather than open."""
    try:
        from directive_queue_mcp import queue_block
        return queue_block.HUMAN_ACTORS
    except ImportError:
        return frozenset()


def _power_label(rec: dict) -> str:
    """The mode token in a power report: an auto-detected gaming mode says how it
    got there (`gaming (auto: <reason>)`); every other record is its bare mode."""
    if rec.get("mode") == "gaming" and rec.get("set_by") == "auto-detect":
        return f"gaming (auto: {rec.get('reason') or 'detected'})"
    return str(rec["mode"])


def claude_project_dir(settings) -> Path:
    """Where Claude Code keeps this workspace's transcripts (C:\\GitHub -> C--GitHub)."""
    name = str(settings.workspace).replace(":", "-").replace("\\", "-").replace("/", "-")
    return Path.home() / ".claude" / "projects" / name


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo_root), *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                          creationflags=_NO_WINDOW)


def _changed(repo_root: Path, rel: str) -> bool:
    """Whether `rel` differs from HEAD or is untracked - i.e. a commit would do something."""
    return bool(_git(repo_root, "status", "--porcelain", "--", rel).stdout.strip())


def spawn_answer(settings, msg: Message) -> None:
    """Run one conversation turn in a detached process; its answer is sent by that process.

    The message goes through a file rather than argv, so a long question is never cut off.
    """
    pending = settings.state_dir / "chat-pending"
    pending.mkdir(parents=True, exist_ok=True)
    job = pending / f"{uuid.uuid4().hex}.json"
    job.write_text(json.dumps({"channel": msg.channel, "chat_id": msg.chat_id, "user": msg.user,
                               "text": msg.text, "thread": msg.thread}), encoding="utf-8")
    try:
        # The answer turn runs the agent CLI: bind its whole tree (its own tool
        # spawns included) to the hidden desktop, same as runner.launch.
        from directive_queue_mcp.runner import hidden_startupinfo
        startupinfo = hidden_startupinfo()
    except Exception:
        startupinfo = None
    subprocess.Popen([sys.executable, "-m", "agentflow_loop.cli", "chat", "answer", str(job)],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     close_fds=True, creationflags=_NO_WINDOW | _DETACH,
                     startupinfo=startupinfo)


class AgentFlowServices:
    """The router's Services for one install and one channel identity (the queue actor)."""

    def __init__(self, settings, *, actor: str, spawn=spawn_answer, queue_service=None):
        self.settings = settings
        self.actor = actor
        self._spawn = spawn
        self._queue_service = queue_service

    # --- read-only -----------------------------------------------------------------
    def status(self) -> str:
        from agentflow_loop import tick
        text = tick.decisions_text(self.settings)
        try:
            from agentflow_loop import peers
            conf = getattr(self.settings, "collective", None) or {}
            if conf.get("peers"):
                now = datetime.now().astimezone()
                stale = float(conf.get("stale_minutes") or peers.DEFAULT_STALE_MINUTES)
                for entry in peers.cached(self.settings, now):
                    doc = entry.get("doc")
                    text += "\n" + (peers.line(doc, now, stale) if isinstance(doc, dict)
                                    else f"{entry.get('install', '?')}: not reachable")
        except Exception:
            pass                    # a peer read never breaks status
        return text

    def budget(self) -> str:
        from agentflow_loop import spend
        try:
            return spend.text(self.settings)
        except Exception as exc:          # never let a budget read break the chat
            return f"Could not read the budget: {exc}"

    def brief(self) -> str:
        from agentflow_loop import brief
        return brief.render(self.settings.brief_file)

    # --- power modes -----------------------------------------------------------------
    def power_gate(self, kind: str) -> str | None:
        """The refusal line for a verb the install's power mode blocks, or None to
        route it. `paused` narrows chat to status/power/help and says so; `low`
        refuses the verbs that create or move work and lets everything else talk."""
        from agentflow_loop import power
        ov = power.overlay(self.settings)
        if ov.chat_allow is not None:
            if kind in ov.chat_allow:
                return None
            rec = power.read(self.settings) or {}
            since = power.clock(rec.get("since"))
            return f'paused{f" since {since}" if since else ""}; say "power normal" to resume'
        if power.effective_mode(self.settings) == "low" and kind in LOW_REFUSED_KINDS:
            return "install is in low power mode"
        return None

    def power(self, mode: str | None = None, for_: str | None = None) -> str:
        """`power` reports the install's mode; `power <mode> [for 90m]` sets it.

        Setting is Robert-only, checked against the queue's own HUMAN_ACTORS
        roster - the same list an approve verb's actor lands in - so a
        robert-claude/robert-slack/tobor-chat channel sets it and anything else
        gets the read-only answer."""
        from agentflow_loop import power
        now = datetime.now().astimezone()
        if mode is None or self.actor not in _human_actors():
            rec = power.read(self.settings, now)
            if rec is None:
                return f"{self.settings.name}: normal power"
            line = f"{self.settings.name}: {_power_label(rec)} power"
            if rec.get("until"):
                line += f" until {power.clock(rec['until'])}"
            return line
        known = power.known_modes(self.settings)
        if mode not in known:
            return f"no power mode {mode!r} - say one of {', '.join(known)}"
        delta = None
        if for_:
            delta = power.parse_duration(for_)
            if delta is None:
                return f"bad duration {for_!r} - say e.g. power {mode} for 90m"
        was = power.current(self.settings, now)
        try:
            rec = power.set_mode(self.settings, mode, for_=delta, set_by=self.actor, now=now)
        except ValueError as exc:                 # `max` refuses a missing or over-cap `for`
            return f"{self.settings.name}: {exc}"
        if rec is None:                          # `normal` deletes the file
            return f"{self.settings.name} -> normal (was {was})"
        until = f" until {power.clock(rec['until'])}" if rec.get("until") else ""
        return f"{self.settings.name} -> {_power_label(rec)} power{until} (was {was})"

    # --- the conversation ------------------------------------------------------------
    def new_thread(self, key: str) -> None:
        sessions(self.settings).set(key, None)

    def sync_thread(self, key: str) -> str:
        s = sessions(self.settings)
        if s.busy(key, ANSWER_TIMEOUT_S):
            return "Still working on your last question - try /sync again in a moment."
        project = claude_project_dir(self.settings)
        parent = live_session(project, exclude=s.get(key))
        if not parent:
            return f"Found no Claude Code transcript in {project}."
        s.set(f"{key}#fork", parent)
        return f"Next message picks up my live session ({parent[:8]})."

    def ask(self, msg: Message) -> str:
        s = sessions(self.settings)
        if s.busy(msg.key, ANSWER_TIMEOUT_S):
            return "Still working on your last question - one at a time, so the thread stays intact."
        if msg.channel == "tui":
            # The Companion (Companion_Watch_Directive): the TUI has no adapter a
            # spawned answer could send back into, so the turn runs inline - the
            # command line already submits on a worker thread - and its text is
            # the reply shown in the feed.
            from agentflow_chat import companion
            return companion.answer(self.settings, msg, s)
        s.hold(msg.key)
        try:
            self._spawn(self.settings, msg)
        except OSError as exc:
            s.release(msg.key)
            return f"Could not start the answer: {exc}"
        return "Thinking - the answer comes back here."

    # --- actions -----------------------------------------------------------------------
    def queue_reply(self, text: str, msg: Message) -> str:
        from agentflow_loop import tick
        return tick.apply_reply(self.settings, text, actor=self.actor)

    def queue_action(self, text: str, msg: Message) -> str:
        """`approve`/`done`/`requeue` <repo> <file> — the queue's own transitions, verbatim.

        `<file>` alone resolves by scanning the workspace; more than one repo with the
        same filename is reported, never guessed. The queue service stays authoritative:
        a refusal comes back as the reply unchanged.
        """
        service = self._queue_service
        if service is None:
            from directive_queue_mcp import service
        verb, _, rest = text.partition(" ")
        verb = verb.lower()
        args = rest.split()
        if len(args) == 1 and args[0].isdigit():
            # a decisions number - the same numbering `retry N` and the digest use
            found = self._numbered(int(args[0]))
            if found is None:
                return f"no such item: {args[0]} (agentflow decisions lists the numbers)"
            repo, filename = found
            args = [repo, filename]
        if len(args) >= 2:
            repo, filename = args[0], " ".join(args[1:])
        else:
            from directive_queue_mcp import scanner
            filename = args[0] if args else ""
            matches = [d for d in scanner.scan_workspace(Path(self.settings.workspace))
                       if d.path.name.lower() == filename.lower()]
            if not matches:
                return f"No directive named {filename!r} in any repo under {self.settings.workspace}."
            if len(matches) > 1:
                repos = ", ".join(sorted({d.repo for d in matches}))
                return f"{filename} is in more than one repo ({repos}) - say {verb} <repo> {filename}."
            repo = matches[0].repo
        if verb == "approve":
            result = service.approve(repo, filename, actor=self.actor)
        elif verb == "done":
            result = service.mark_done(repo, filename, actor=self.actor)
        else:
            result = service.set_status(repo, filename, "Queued", "Blocked", actor=self.actor)
        if "error" in result:
            return result["error"]
        out = f"{result.get('repo', repo)} / {result.get('file', filename)}: {result.get('status')}"
        if result.get("note"):
            out += f" - {result['note']}"
        return out

    def _numbered(self, n: int) -> tuple[str, str] | None:
        """(repo, file) the decisions numbering gives `n`, or None when nothing pending has it."""
        from agentflow_loop import deps as deps_mod
        from agentflow_loop import tick
        deps = deps_mod.default(self.settings, None)
        raw = deps.directives
        deps.directives = lambda: [x for x in raw()
                                   if getattr(x, "repo", None) not in self.settings.protected]
        for d in tick._decisions(self.settings, deps):
            if d.n == n:
                return d.repo, d.file
        return None

    def board_reply(self, text: str, msg: Message) -> str:
        from agentflow_loop import board
        if not board.enabled(self.settings):
            return "No board on this install."
        from agentflow_board import run as board_run
        return board_run.answer(self.settings.board_file, text, self.settings.state_dir) or f"not understood: {text}"

    def focus(self, args: str | None) -> str:
        """`focus` reports; `focus <project> [level hard|hyper|soft] [for 90m]` sets.

        `level` is the hard/hyper admission hold (hyper-focus spec §1) and `for`
        is its expiry, parsed with power's own duration grammar; `level soft`
        drops a stored level record back to ordering-only. `focus off` clears
        the focus entirely, the chat spelling of the CLI's --clear."""
        from agentflow_loop import board
        if not board.enabled(self.settings):
            return "No board on this install."
        from agentflow_board import run as board_run
        from agentflow_loop import focus_state, power
        words = (args or "").split()
        if not words:
            extra = getattr(self.settings, "board_focus_local", ())
            repos = board_run.focus_repos(self.settings.board_file, extra)
            level = focus_state.current(self.settings)
            line = f"focus repos: {', '.join(sorted(repos))}" if repos else "no focus set"
            return f"{line} (level {level})"
        name, rest = words[0], words[1:]
        level = for_ = None
        i = 0
        while i < len(rest):
            tok = rest[i].lstrip("-").lower()
            if tok in ("level", "for") and i + 1 < len(rest):
                if tok == "level":
                    level = rest[i + 1].lower()
                else:
                    for_ = rest[i + 1]
                i += 2
            else:
                return (f"not understood: {args!r} - say "
                        "focus <project> [level hard|hyper|soft] [for 90m]")
        if name.lower() in ("off", "clear", "none"):
            out = board_run.set_focus(self.settings.board_file, None)
            focus_state.drop_to_soft(self.settings)
            return out
        delta = None
        if for_ is not None:
            delta = power.parse_duration(for_)
            if delta is None:
                return f"bad duration {for_!r} - say e.g. focus {name} level hard for 90m"
            if level is None:
                return "a `for` duration needs a level - say focus <project> level hard for 90m"
        if level is not None and level != "soft" and level not in focus_state.LEVELS:
            return f"no focus level {level!r} - say hard, hyper or soft"
        try:
            out = board_run.set_focus(self.settings.board_file, name)
        except KeyError:
            return f"no project called {name!r} on the board"
        if level is None:
            return out                                   # a bare name keeps today's soft focus
        if level == "soft":
            dropped = focus_state.drop_to_soft(self.settings)
            return out + (" - level soft" if dropped else "")
        rec = focus_state.set_level(self.settings, level, for_=delta, set_by=self.actor)
        until = f" until {power.clock(rec['until'])}" if rec.get("until") else ""
        return f"{out} - level {rec['level']}{until}"

    def devin(self, task: str, msg: Message) -> str:
        from agentflow_chat.devin import devin_do
        service = self._queue_service
        if service is None:
            from directive_queue_mcp import service
        result = devin_do(task, datetime.now(), self.settings.workspace, service, actor=self.actor,
                          channel=msg.channel, protected=frozenset(self.settings.protected))
        if "error" in result:
            return f"Devin task not started: {result['error']}"
        return f"Devin is on it: {result.get('repo')}/{result.get('file')} on {result.get('branch')}"

    def approve_roadmap(self, repo: str) -> str:
        """`approve roadmap <repo>`: stamp docs/ROADMAP.md approved and commit just that
        file in that repo. The repo must be on the board; protected repos and unknown
        names are refused. Never pushes - the repo's owner/auto-update does that."""
        if repo in self.settings.protected:
            return f"{repo} is protected; approve its roadmap by hand"
        from agentflow_loop import board
        if not board.enabled(self.settings):
            return "No board on this install."
        from agentflow_board import model, roadmap
        known = {f for p in model.Board.load(Path(self.settings.board_file)).projects()
                 for f in p.folders()}
        if repo not in known:
            return f"no repo called {repo!r} on the board"
        root = Path(self.settings.workspace) / repo
        path = root / "docs" / "ROADMAP.md"
        if not path.is_file():
            return f"{repo} has no docs/ROADMAP.md to approve"
        msg = roadmap.approve(path, who=self.actor, today=datetime.now().strftime("%Y-%m-%d"))
        rm = roadmap.load(root)
        if rm is None or rm.errors or rm.status != "approved":
            return msg                     # refused: nothing was stamped, nothing to commit
        rel = "docs/ROADMAP.md"
        if not _changed(root, rel):
            return msg                     # re-approving an identical stamp moves nothing
        _git(root, "add", "--", rel)
        done = _git(root, "commit", "--only", "-q", "-m",
                    f"Roadmap approved ({self.actor})", "--", rel)
        if done.returncode != 0:
            return f"{msg}; commit failed: {done.stderr.strip()}"
        return f"{msg}; committed in {repo}"

    def direction(self, repo: str, answer: str | None) -> str:
        """`direction <repo>` asks the next questionnaire question; `direction
        <repo> = <answer>` records it for that question under this channel's
        actor - so Tobor relaying Robert in his direct chat counts as human and
        a scheduled job does not (the writer raises PermissionError). Writes to
        protected repos are refused; answer those by hand."""
        if repo in self.settings.protected:
            return f"{repo} is protected; answer its direction by hand"
        from agentflow_board import direction as dmod
        root = Path(self.settings.workspace) / repo
        d = dmod.load(root)
        if d is not None and d.errors:
            return f"{repo}: " + "; ".join(d.errors)
        q = dmod.next_question(d)
        if q is None:
            return f"{repo}: all six direction questions are answered"
        key, prompt, options = q
        if answer is None:
            hint = f" ({' | '.join(options)})" if options else ""
            return f"{repo} - {key}: {prompt}{hint}"
        try:
            return dmod.answer(root / "docs" / "DIRECTION.md", key, answer,
                               who=self.actor,
                               today=datetime.now().strftime("%Y-%m-%d"))
        except PermissionError as exc:
            return str(exc)

    def approve_directive(self, repo: str, file: str) -> str:
        """`approve <repo> <file.md>`: approve + dispatch a Queued directive, stamped
        with the channel's actor. The queue's own transition rules decide whether
        that actor may approve - a refusal is reported verbatim, never bypassed.
        Works without a model, so it answers even when Claude is over budget."""
        service = self._queue_service
        if service is None:
            from directive_queue_mcp import service
        try:
            result = service.approve(repo, file, actor=self.actor)
        except Exception as exc:
            return f"Not approved: {exc}"
        if "error" in result:
            return f"Not approved: {result['error']}"
        if result.get("branch"):
            return f"Approved and dispatched: {repo}/{file} on {result['branch']}"
        return f"Approved: {repo}/{file} (status {result.get('status', '?')})"

    def queue_list(self, repo: str | None) -> str:
        """`queue`/`queue <repo>`: directives waiting on a human move, compact -
        Queued (approve), Review (done), Blocked (requeue). Read-only."""
        from directive_queue_mcp import scanner
        try:
            items = scanner.scan_workspace(Path(self.settings.workspace))
        except Exception as exc:
            return f"Could not scan the queue: {exc}"
        rows = [i for i in items
                if (repo is None or i.repo == repo) and i.status in ("Queued", "Review", "Blocked")]
        if not rows:
            return f"nothing waiting{'' if repo is None else f' in {repo}'}"
        lines = [f"{i.status:8} {i.repo}/{i.path.name}" for i in rows[:15]]
        if len(rows) > 15:
            lines.append(f"... and {len(rows) - 15} more")
        return f"{len(rows)} waiting on you:\n" + "\n".join(lines)

    def queue_move(self, verb: str, repo: str, file: str) -> str:
        """`requeue`/`dispatch`/`done <repo> <file.md>`: the queue's lifecycle verbs.
        Each maps to one service call stamped with the channel's actor; the queue's
        own rules decide whether that actor may make the move - a refusal is
        reported verbatim, never bypassed."""
        service = self._queue_service
        if service is None:
            from directive_queue_mcp import service
        try:
            if verb == "requeue":
                result = service.set_status(repo, file, "Queued", "Blocked", actor=self.actor)
            elif verb == "dispatch":
                result = service.redispatch(repo, file, actor=self.actor)
            else:
                result = service.mark_done(repo, file, actor=self.actor)
        except Exception as exc:
            return f"{verb} failed: {exc}"
        if "error" in result:
            return f"{verb} refused: {result['error']}"
        out = f"{verb}: {repo}/{file} -> {result.get('status', '?')}"
        if result.get("branch"):
            out += f" on {result['branch']}"
        return out

    def kill_run(self, repo: str, file: str) -> str:
        """`kill <repo> <file>`: the smart-kill aimed at one recorded run - the
        /runs Kill button's verb. agentflow_loop.kill puts the record through
        the sweep's own evidence tiers and only a per-run kill verdict ends
        the process; the refusal (not recorded / not stale / healthy /
        ambiguous) comes back as the reply verbatim."""
        from agentflow_loop import kill
        try:
            return kill.kill_one(self.settings, repo, file)
        except Exception as exc:
            return f"{repo}/{file}: not killed - the smart-kill path failed: {exc}"

    def relay(self, install: str, command: str, msg: Message) -> str:
        """`@tower status`: run the command on the named peer's router and return its
        reply into this channel (collective-fastpath spec).

        The relay transports, never re-authors: the peer's router sees this
        channel's own actor (Robert via slack), not this install's name, and its
        refusals come back verbatim. A peer that cannot be reached falls back to
        the git plane - one log line, no retry storm - which can answer a status
        question from the last published document and nothing else."""
        from directive_queue_mcp import relay as fastpath
        try:
            result = fastpath.relay(install, command, channel=msg.channel,
                                    actor=self.actor or msg.user)
        except Exception as exc:
            result = {"error": str(exc), "unreachable": True}
        if "reply" in result:
            return result["reply"]
        error = str(result.get("error") or "no answer")
        if result.get("unreachable"):
            self._log_relay(f"relay {install}: {error}")
            fallback = self._relay_fallback(install, command)
            if fallback:
                return fallback
        return error

    def _relay_fallback(self, install: str, command: str) -> str:
        """The git plane's answer when the fast path is down. Only a status question
        has a git-plane equivalent - the peer's last published document - so
        anything else returns "" rather than pretend the command ran."""
        from agentflow_chat import router
        if router.classify(command)[0] != "status":
            return ""
        try:
            from agentflow_loop import peers
            from directive_queue_mcp import relay as fastpath
            conf = getattr(self.settings, "collective", None) or {}
            now = datetime.now().astimezone()
            stale = float(conf.get("stale_minutes") or peers.DEFAULT_STALE_MINUTES)
            spec = fastpath.peer_spec(install)
            name = str(spec.get("install")) if spec else install
            for entry in peers.cached(self.settings, now):
                if entry.get("install") != name:
                    continue
                doc = entry.get("doc")
                if isinstance(doc, dict):
                    return (f"{name} is unreachable on the fast path; "
                            f"last published status: " + peers.line(doc, now, stale))
        except Exception:
            pass                        # a fallback never breaks the answer path
        return ""

    def _log_relay(self, line: str) -> None:
        """One chat.log line for a relay that had to fall back - same file the
        channel traffic already logs to."""
        try:
            from agentflow_chat import serve
            serve._log(self.settings, line)
        except Exception:
            pass
