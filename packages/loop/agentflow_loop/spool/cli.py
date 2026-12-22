"""The ``agentflow spool`` argparse wrapper.

The parser only collects arguments, calls :mod:`agentflow_loop.spool.ops` and
prints the result. Exit codes are the transfer contract: 0 when a command (or
verification) succeeds, 1 when verification finds missing or mismatched files,
and 2 for usage or layout errors.
"""

from __future__ import annotations

import argparse
import json
import sys

from . import ops
from .receipt import to_dict as receipt_to_dict


def add_parser(sub) -> None:
    spool = sub.add_parser("spool", help="move large files with manifests and receipts")
    verbs = spool.add_subparsers(dest="spool_cmd", required=True)

    def base(name: str, help_text: str) -> argparse.ArgumentParser:
        parser = verbs.add_parser(name, help=help_text)
        parser.add_argument("--root", required=True, help="the local spool root")
        parser.add_argument("--json", dest="json_output", action="store_true",
                            help="print the result as JSON")
        return parser

    def transfer(name: str, help_text: str) -> argparse.ArgumentParser:
        parser = base(name, help_text)
        parser.add_argument("transfer_id", help="the transfer id")
        parser.add_argument("--lease-seconds", type=int, default=3600,
                            help="receipt lease length in seconds (default 3600)")
        return parser

    ship = transfer("ship", "manifest and push a transfer")
    ship.add_argument("--to", dest="destination", required=True,
                      help="the destination spool root")

    fetch = transfer("fetch", "pull a transfer into this spool")
    fetch.add_argument("--from", dest="source", required=True,
                       help="the source spool root")

    verify = base("verify", "verify a local transfer payload")
    verify.add_argument("transfer_id", help="the transfer id")
    verify.add_argument("--receiver", default="local", help="the receiver name on the receipt")

    base("status", "show transfer states")


def _print_json(value) -> None:
    print(json.dumps(value, sort_keys=True))


def dispatch(args) -> int:
    try:
        if args.spool_cmd == "ship":
            state = ops.ship(args.root, args.transfer_id, args.destination,
                             lease_seconds=args.lease_seconds)
            if args.json_output:
                _print_json(state)
            else:
                verb = "already verified" if state.get("noop") else state.get("status")
                print(f"spool ship {args.transfer_id}: {verb} "
                      f"({state.get('file_count', 0)} file(s), {state.get('bytes', 0)} bytes)")
            return 0
        if args.spool_cmd == "fetch":
            state = ops.fetch(args.root, args.transfer_id, args.source,
                              lease_seconds=args.lease_seconds)
            if args.json_output:
                _print_json(state)
            else:
                verb = "already verified" if state.get("noop") else state.get("status")
                print(f"spool fetch {args.transfer_id}: {verb} "
                      f"({state.get('file_count', 0)} file(s), {state.get('bytes', 0)} bytes)")
            return 0
        if args.spool_cmd == "verify":
            receipt = ops.verify(args.root, args.transfer_id, receiver=args.receiver)
            if args.json_output:
                _print_json(receipt_to_dict(receipt))
            else:
                outcome = "verified" if receipt.verified else "incomplete"
                print(f"spool verify {args.transfer_id}: {outcome} "
                      f"(missing {len(receipt.missing)}, mismatched {len(receipt.mismatched)}, "
                      f"extra {len(receipt.extra)})")
            return 0 if receipt.verified else 1
        rows = ops.status(args.root)
        if args.json_output:
            _print_json(rows)
        elif rows:
            for row in rows:
                print(f"{row.get('transfer_id')}: {row.get('status')} "
                      f"({row.get('file_count', 0)} file(s), {row.get('bytes', 0)} bytes)")
        else:
            print("no transfers")
        return 0
    except (OSError, ops.SpoolError, ValueError) as exc:
        print(f"spool: {exc}", file=sys.stderr)
        return 2
