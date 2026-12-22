"""`agentflow order`: the Overseer's orders - new | list | show | materialize | approve-batch."""

from ._shared import load_settings

NAME = "order"


def add_parser(sub) -> None:
    od = sub.add_parser("order", help="the Overseer's orders: give one, list them, or show one "
                                      "(docs/orders/<slug>.md)")
    odsub = od.add_subparsers(dest="order_cmd", required=True)
    odn = odsub.add_parser("new", help="open a new order from a promise")
    odn.add_argument("promise")
    odn.add_argument("--repo", default=None,
                     help="open the order in this workspace repo instead of this checkout")
    odsub.add_parser("list", help="every order across the workspace, newest first")
    ods = odsub.add_parser("show", help="one order's full file")
    ods.add_argument("slug")
    odm = odsub.add_parser("materialize", help="turn the order's `## Next steps` "
                                               "checklist into Draft child directives")
    odm.add_argument("slug")
    odm.add_argument("--repo", default=None,
                     help="the workspace repo the order lives in (default: search all)")
    oda = odsub.add_parser("approve-batch", help="approve every Queued child the order's "
                                                 "Children row names")
    oda.add_argument("slug")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import orders
    return orders.main(settings, args)
