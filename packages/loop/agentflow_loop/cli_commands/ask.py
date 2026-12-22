"""`agentflow ask`: queue a question for Claude; the answer goes to the
notifier."""

from ._shared import load_settings

NAME = "ask"


def add_parser(sub) -> None:
    ask = sub.add_parser("ask", help="queue a question for Claude; the answer goes to the notifier")
    ask.add_argument("text")
    ask.add_argument("--queue-only", action="store_true", help="queue it for the next scheduled tick")
    ask.add_argument("--lane", choices=["claude", "free"], default="claude",
                     help="'free' answers now through the native free-model lane "
                          "(agentflow_free); it never touches the inbox or a tick")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    if args.lane == "free":
        from agentflow_free import client
        from agentflow_loop import doctor
        ok, answer, meta = client.ask(settings.free, args.text, kind="ask",
                                      settings=settings,
                                      read_secret=doctor.read_secret)
        print(answer if ok else f"free lane: {answer}")
        return 0 if ok else 1
    from datetime import datetime
    from agentflow_loop import inbox
    now = datetime.now()
    trig = inbox.new_trigger("question", now, f"question:{now.isoformat()}", True, question=args.text)
    inbox.write(trig, settings.inbox)
    if args.queue_only:
        print(f"Queued for Claude ({trig['id']}); the next tick answers it through the notifier.")
        return 0
    # Answer now rather than in up to 30 minutes: run a tick, which picks the question up.
    from agentflow_loop import tick
    print(f"Asked Claude ({trig['id']}): {tick.run(settings)}")
    return 0
