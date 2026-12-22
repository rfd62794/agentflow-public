"""`agentflow verify-lane` and `agentflow verify request` entry points -
moved out of `verify_lane.py` verbatim (the 600-line architecture ratchet;
verify_lane_requests.py was split for the same reason). `verify_lane.main`
and `verify_lane.request_main` remain thin re-exports so
`cli_commands/verify.py`, `cli_commands/verify_lane.py` and every test that
patches `verify_lane.default_ledger` / `verify_lane.run_one` keep working:
the bodies below reach verify_lane's names through the module object, so a
patch lands exactly where it always did.
"""

from __future__ import annotations

from pathlib import Path


def request_main(args) -> int:
    """`agentflow verify request <repo> <branch>@<sha> [--pr N]`."""
    from agentflow_loop import verify_lane
    extra = list(getattr(args, "extra", None) or [])
    if len(extra) != 2:
        print("usage: agentflow verify request <repo> <branch>@<sha> [--pr N]")
        return 2
    ledger = verify_lane.default_ledger()
    if ledger is None:
        print("verify request: this install has no mailbox relay "
              "(a [mailbox] block in agentflow.toml turns it on)")
        return 1
    from directive_queue_mcp import service
    repo_arg = getattr(args, "repo", None)
    repo_root = Path(repo_arg).resolve() if repo_arg and Path(repo_arg).resolve().name == extra[0] else None
    # --tier auto (the default) stamps tier "full" + tier_mode "auto" so a lane
    # without the router behaves as before; full / --force-full is force-full.
    tier = getattr(args, "tier", "auto") or "auto"
    tier_mode = None
    if getattr(args, "force_full", False) or tier in ("auto", "full"):
        tier_mode = "force-full" if getattr(args, "force_full", False) \
            or tier == "full" else "auto"
        tier = "full"
    try:
        rec = verify_lane.request(ledger, extra[0], extra[1],
                                  requester=service.cli_actor(),
                                  pr=getattr(args, "pr", None),
                                  base=getattr(args, "base", "main") or "main",
                                  tier=tier, tier_mode=tier_mode,
                                  priority=getattr(args, "priority", None),
                                  min_free_ram_gb=getattr(args, "min_free_ram",
                                                          None),
                                  cloud_ok=bool(getattr(args, "cloud_ok",
                                                        False)),
                                  repo_root=repo_root)
    except ValueError as exc:
        print(f"verify request: {exc}")
        return 2
    except Exception as exc:                                        # noqa: BLE001
        print(f"verify request: {exc}")
        return 1
    print(rec["id"])
    return 0


def cloud_main(args) -> int:
    """`agentflow verify cloud status|stop|resume` - the remote stop flag a
    one-shot cloud container can still read, and a read-only status
    (docs/VERIFY.md, the Verify_Cloud_Lane directive); and
    `vm-up|vm-status|vm-stop-if-idle|vm-ensure-for-queue`, the verify VM on demand
    (docs/runbooks/verify-vm-on-demand.md)."""
    from agentflow_loop import config, verify_cloud_lane, verify_lane, verify_vm
    extra = list(getattr(args, "extra", None) or [])
    if len(extra) != 1 or extra[0] not in ("status", "stop", "resume", *verify_vm.ACTIONS):
        print("usage: agentflow verify cloud status|stop|resume|"
              + "|".join(verify_vm.ACTIONS))
        return 2
    try:
        settings = config.load(getattr(args, "config", None))
    except Exception as exc:                                # noqa: BLE001
        print(f"verify cloud: {exc}")
        return 1
    if extra[0] in verify_vm.ACTIONS:
        return verify_vm.main(extra[0], settings)
    ledger = verify_lane.default_ledger(settings)
    if ledger is None:
        print("verify cloud: this install has no mailbox relay "
              "(a [mailbox] block in agentflow.toml turns it on)")
        return 1
    action = extra[0]
    if action == "status":
        print(verify_cloud_lane.status_text(settings, ledger))
        return 0
    from directive_queue_mcp import service
    flag = action == "stop"
    try:
        verify_cloud_lane.set_stopped(ledger, flag, by=service.cli_actor())
    except Exception as exc:                                # noqa: BLE001
        print(f"verify cloud {action}: {exc}")
        return 1
    print(f"verify cloud: remote stop flag now "
          f"{'stopped' if flag else 'resumed'}")
    return 0


def main(args) -> int:
    from agentflow_loop import verify_lane
    from agentflow_loop import config
    settings = config.load(args.config) if getattr(args, "config", None) else config.load()
    holder = getattr(settings, "name", "") or "verify-lane"
    if args.dry_run:
        seams = verify_lane.default_seams()
        from directive_queue_mcp import scanner
        seams.scan = lambda root: scanner.scan_workspace(Path(root))
        found = [c for c in verify_lane.candidates(Path(settings.workspace), seams,
                                                   settings)
                 if not verify_lane._reported(settings.state_dir, c)]
        print(f"verify-lane (dry run): {len(found)} candidate(s) need a run" if found
              else "verify-lane (dry run): nothing to do")
        for c in found:
            print(f"  would verify {c.repo}/{c.branch} @ {c.sha[:7]} ({c.sha_source})")
        return 0
    result = verify_lane.run_one(Path(settings.workspace), settings.state_dir, holder,
                                 settings=settings)
    if result is None:
        print("verify-lane: nothing to do (or lock held elsewhere)")
        return 0
    print(f"verify-lane: {result['repo']}/{result['branch']} @ {result['sha'][:7]} "
          f"-> {result['outcome']}")
    print("  (the lane verifies one candidate per pass; run again or let the "
          "loop continue for the rest)")
    if result["outcome"] != "safe":
        print("  " + ("; ".join(result["reasons"]) or "(no reasons recorded - this is a bug, "
                      "report it, do not silently pass)"))
    return 0
