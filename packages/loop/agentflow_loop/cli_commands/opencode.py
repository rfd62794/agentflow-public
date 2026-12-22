"""`agentflow opencode`: run one prompt through the OpenCode CLI in a worktree,
drain the eligible queue rows onto the opencode lane, or control the unattended
lane step (`lane status|pause|resume|plan|run-once`)."""

import argparse
from pathlib import Path

from ._shared import load_settings

NAME = "opencode"


def add_parser(sub) -> None:
    oc = sub.add_parser("opencode", help="run one task through the OpenCode CLI in a worktree")
    ocsub = oc.add_subparsers(dest="opencode_cmd", required=True)
    run = ocsub.add_parser("run", help="run one prompt file once in an allow-listed worktree")
    run.add_argument("worktree")
    run.add_argument("--prompt-file", required=True, metavar="FILE")
    run.add_argument("--model", default=None, metavar="PROVIDER/MODEL")
    run.add_argument("--directive", default=None, metavar="FILE",
                     help="dispatched mode: report the row's status (Review/Blocked) "
                          "when the run ends - the dispatcher passes this")
    run.add_argument("--agent-type", default=None, metavar="TYPE",
                     help="capability-catalog agent type to compose (e.g. builder); "
                          "with neither this nor --persona the prompt is sent as is")
    run.add_argument("--persona", default=None, metavar="NAME",
                     help="persona override; 'none' opts out")
    drain = ocsub.add_parser("drain", help="launch eligible Queued/Approved rows onto the "
                             "opencode lane, oldest first, under the usage gate and "
                             "[opencode] max_concurrent")
    drain.add_argument("--limit", type=int, default=None, metavar="N",
                       help="launch at most N runs this drain")
    drain.add_argument("--dry-run", action="store_true",
                       help="pick and gate the rows, launch nothing")
    lane = ocsub.add_parser("lane", help="the OpenCode lane: status, pause, resume, plan, run-once")
    lane.add_argument("lane_cmd", choices=["status", "pause", "resume", "plan", "run-once"])
    lane.add_argument("--unattended", action="store_true", help=argparse.SUPPRESS)


def _percent(value) -> str:
    return "unknown" if value is None else f"{float(value):g}%"


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    if args.opencode_cmd == "lane":
        return _lane(settings, args)
    if args.opencode_cmd == "drain":
        from agentflow_loop import opencode_lane
        return opencode_lane.drain(settings, limit=args.limit, dry_run=args.dry_run)
    directive = getattr(args, "directive", None)
    lane_seams = branch = head_before = None
    if directive:
        from agentflow_loop import opencode_lane
        lane_seams = opencode_lane.run_seams()
        branch, head_before = opencode_lane.start_dispatched(args.worktree, lane_seams)
    try:
        prompt = Path(args.prompt_file).read_text(encoding="utf-8-sig")
    except OSError:
        print("failed prompt file unreadable; 0.0s; usage unknown -> unknown")
        if directive:
            from agentflow_loop import opencode_lane
            repo = opencode_lane.run_repo(settings, args.worktree, lane_seams)
            if repo:
                lane_seams.set_status(repo, directive, "Blocked", "In progress",
                                      branch=branch or None,
                                      note="opencode: prompt file unreadable")
        return 1
    from agentflow_loop import opencode_agent
    # Composition is opt-in (--agent-type/--persona). The queue dispatcher
    # already writes the composed preamble into the prompt file it hands this
    # verb, so composing by default would stamp a dispatched run twice. Same
    # posture as lane_personas.compose_job: a failed composition degrades to
    # the bare prompt, so a run never vanishes over a missing manifest.
    agent_type = getattr(args, "agent_type", None)
    persona = getattr(args, "persona", None)
    full_prompt = prompt
    if agent_type is not None or persona is not None:
        from agentflow_loop import lane_personas
        from agentflow_loop.config import REPO_ROOT
        full_prompt = lane_personas.compose_job("opencode", agent_type, persona,
                                                prompt, Path(REPO_ROOT))
    # repo=None: the repo comes from git's own worktree metadata, not the directory name.
    result = opencode_agent.run(settings, None, args.worktree, full_prompt,
                                model=args.model)
    status = "ok" if result.ok else "refused" if opencode_agent.refused(result) else "failed"
    print(f"{status} {result.reason}; {result.seconds:.1f}s; usage "
          f"{_percent(result.percent_before)} -> {_percent(result.percent_after)}")
    if status != "refused":
        print(f"output: {result.output_path or 'not saved'}")
    if result.reason == opencode_agent.DISABLED:
        print("note: the deny rules are guardrails, not a sandbox; see docs/opencode-smoke-test.md")
    if directive:
        from agentflow_loop import opencode_lane
        return opencode_lane.finish_dispatched(settings, args.worktree, directive, result,
                                               branch=branch, head_before=head_before,
                                               seams=lane_seams)
    return 0 if result.ok else 3 if status == "refused" else 1


def _lane(settings, args) -> int:
    from datetime import datetime
    from agentflow_loop import opencode_lane_ctl as ctl
    state_dir = settings.state_dir
    if args.lane_cmd == "pause":
        ctl.pause(state_dir)
        print("opencode lane paused (cooperative: a running child stops at its next phase "
              "boundary; it does not kill a call already in flight)")
    elif args.lane_cmd == "resume":
        ctl.resume(state_dir)
        print("opencode lane resumed (reject streak cleared)")
    elif args.lane_cmd == "status":
        for ok, text in ctl.checks(settings, datetime.now()):
            print(("ok   " if ok else "WARN ") + text)
    elif args.lane_cmd == "plan":
        from agentflow_loop import opencode_lane_plan as plan
        from agentflow_loop import opencode_lane_seams as live
        from agentflow_loop.config import REPO_ROOT
        cfg = ctl.lane_cfg(settings)
        rows = live.gather_rows(REPO_ROOT, cfg["allowed_repos"])
        done = ctl.count_today(ctl.read_lane_rows(settings), datetime.now())
        tasks = plan.plan_lane_tasks(rows, cfg, done)
        for t in tasks:
            print(f"{t.repo}: {t.path} ({t.lines} lines) -> {t.test_path}")
        if not tasks:
            print("no candidate modules (dry run)")
    else:
        from agentflow_loop.pulse_steps import opencode_lane_step
        res = opencode_lane_step.run_pass(settings, datetime.now(),
                                          supervised=not args.unattended)
        print(f"{res.outcome}: {res.reason}" + (f" PR #{res.pr} {res.sha}" if res.pr else ""))
        return 0 if res.outcome in ("accept", "skip", "off") else 1
    return 0
