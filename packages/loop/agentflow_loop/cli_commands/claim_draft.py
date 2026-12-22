"""`agentflow claim-draft`: claim a directive filename for drafting so two
installs never draft the same one (draft_claims.py)."""

import json
import sys

from ._shared import load_settings

NAME = "claim-draft"


def add_parser(sub) -> None:
    p = sub.add_parser("claim-draft",
                       help="claim a directive filename for drafting "
                            "(git evidence + CLAIMS mail + local lease)")
    p.add_argument("file", help="<Name>_Directive.md (suffix optional)")
    p.add_argument("--hours", type=float, default=6,
                   help="claim TTL in hours (default 6)")
    p.add_argument("--release", action="store_true",
                   help="drop the claim and mail RELEASES")
    p.add_argument("--force", action="store_true",
                   help="claim over another actor's live CLAIMS mail")
    p.add_argument("--json", action="store_true", dest="json_out")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import draft_claims
    try:
        result = (draft_claims.release(settings, args.file)
                  if args.release else
                  draft_claims.claim(settings, args.file, hours=args.hours,
                                     force=args.force))
    except draft_claims.DraftClaimError as exc:
        print(exc, file=sys.stderr)
        return 1
    if args.json_out:
        print(json.dumps(result, indent=1, default=str))
    else:
        print(result["summary"])
    for warning in result.get("warnings") or []:
        print(f"warning: {warning}", file=sys.stderr)
    return 0
