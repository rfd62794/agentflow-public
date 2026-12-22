"""`agentflow wake`: watch | check | ack - the no-model event watcher that lets
a quiet overseer beat skip the model turn (Event_Wake_Overseers_Directive).
watch is the foreground poller; check prints RUN (exit 0) or SKIP (exit 10);
ack clears wake reasons up to the seq the beat saw."""

from ._shared import load_settings

NAME = "wake"


def add_parser(sub) -> None:
    p = sub.add_parser(
        "wake",
        help="the no-model overseer wake watcher: watch | check | ack. check "
             "prints RUN (exit 0) or SKIP (exit 10) so a quiet beat can skip "
             "the model turn; nothing here ever makes an error a SKIP.")
    p.add_argument("wake_cmd", choices=("watch", "check", "ack"))
    p.add_argument("--seq", type=int, default=None, metavar="N",
                   help="ack only through this wake-file seq (the seq the beat "
                        "saw); default: the file's current seq")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import wake
    if args.wake_cmd == "watch":
        return wake.main_watch(settings)
    if args.wake_cmd == "ack":
        return wake.main_ack(settings, seq=args.seq)
    return wake.main_check(settings)
