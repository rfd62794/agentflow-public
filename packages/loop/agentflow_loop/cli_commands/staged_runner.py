"""`agentflow test-runner`: staged, resumable per-unit test runs."""

import sys
from pathlib import Path

from ._shared import load_settings

NAME = "test-runner"


def add_parser(sub) -> None:
    tr = sub.add_parser("test-runner", help="run a test suite as resumable per-file units")
    verbs = tr.add_subparsers(dest="test_runner_cmd", required=True)
    run = verbs.add_parser("run", help="run or resume one staged suite")
    run.add_argument("--suite", required=True,
                     help="unit recipe: pytest-files or command")
    run.add_argument("--repo", required=True, help="repo under test")
    run.add_argument("--resume", action="store_true",
                     help="skip units already recorded for this run id")
    run.add_argument("--timeout-per-unit", type=float, default=None,
                     help="seconds before one unit is killed and recorded TIMEOUT (default 600)")
    run.add_argument("--run-id", default=None,
                     help="record set to resume (default <suite>-<sha>-<date>)")
    run.add_argument("--unit-glob", default=None,
                     help="only units matching this glob, for a bounded proof or slice")
    run.add_argument("--list", dest="list_only", action="store_true",
                     help="print the unit plan without running it")
    run.add_argument("--command", default=None,
                     help="the fixed command for --suite command")
    run.add_argument("--ledger", choices=("on", "off"), default="on",
                     help="append slow rows to docs/state/slow-tests.csv (default on)")
    run.add_argument("--no-ledger", action="store_true",
                     help="alias for --ledger off")


def _secs(value) -> str:
    number = float(value)
    if number.is_integer():
        return str(int(number))
    return f"{number:.2f}".rstrip("0").rstrip(".")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    if args.timeout_per_unit is not None and args.timeout_per_unit <= 0:
        print("test-runner: --timeout-per-unit must be positive", file=sys.stderr)
        return 2
    from agentflow_loop import staged_runner as staged
    repo = Path(args.repo)
    try:
        if args.list_only:
            units = staged.enumerate_units(repo, args.suite, unit_glob=args.unit_glob,
                                           command=args.command)
            for unit in units:
                print(unit.id)
            return 0
        result = staged.run_suite(
            settings, repo, args.suite, resume=args.resume,
            timeout_per_unit=args.timeout_per_unit, run_id=args.run_id,
            unit_glob=args.unit_glob, command=args.command,
            ledger=args.ledger == "on" and not args.no_ledger)
    except staged.TestRunnerError as exc:
        print(f"test-runner: {exc}", file=sys.stderr)
        return 2
    totals = result.totals
    print(f"run_id={result.run_id}")
    print(f"units={totals['units']} pass={totals['pass']} fail={totals['fail']} "
          f"timeout={totals['timeout']} skip={totals['skip']} error={totals['error']} "
          f"empty={totals['empty']} unrun={totals['unrun']} "
          f"secs={_secs(totals['secs'])} ledger=+{result.ledger_added}")
    return result.exit_code
