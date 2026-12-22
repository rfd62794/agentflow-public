"""agentflow memory — operate the memory service for this install.

    agentflow memory serve             run the combined HTTP+SSE service
                                       (blocks; this is what a service
                                       manager or `agentflow install` wires up)
    agentflow memory serve --stdio     stdio MCP transport instead — a headless
                                       harness spawns this itself
    agentflow memory import <db>       merge an old memory DB (e.g. the
                                       standalone RFD_Memory_MCP memory.db)
                                       into this install's configured store

Both resolve the install's agentflow.toml via config_loader.service_config;
`import` accepts --config to point at another toml and --layer-map old=new,...
to rename layers on the way in. Import never overwrites: a key already in
the target is skipped.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agentflow memory", description=__doc__,
                                   formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="run the memory service (blocks)")
    p_serve.add_argument("--stdio", action="store_true",
                         help="stdio MCP transport instead of HTTP+SSE")

    p_import = sub.add_parser("import", help="import an old memory DB into the install's store")
    p_import.add_argument("source", help="path to the old memory.db (opened read-only)")
    p_import.add_argument("--config", metavar="TOML",
                          help="resolve the target DB from this agentflow.toml instead of the default")
    p_import.add_argument("--layer-map", default="", metavar="OLD=NEW,...",
                          help="rename layers on import, e.g. 'trinity=harness,old=new'")

    args = parser.parse_args(argv)
    if args.command == "serve":
        from . import server
        if args.stdio:
            server.main_stdio()
        else:
            server.main_http()
        return 0

    # import
    from .config_loader import service_config
    from .seed import import_db

    config = service_config(Path(args.config) if args.config else None)
    layer_map: dict[str, str] = {}
    for pair in str(args.layer_map).split(","):
        pair = pair.strip()
        if not pair:
            continue
        old, sep, new = pair.partition("=")
        if not sep or not old.strip() or not new.strip():
            parser.error(f"--layer-map expects OLD=NEW pairs, got {pair!r}")
        layer_map[old.strip()] = new.strip()
    counts = import_db(args.source, config["db_path"], layer_map)
    if "error" in counts:
        print(f"memory import failed: {counts['error']}", file=sys.stderr)
        return 1
    print(f"imported {counts['memories']} memories "
          f"({counts['skipped']} skipped — already present), "
          f"{counts['audit']} audit rows, {counts['embeddings']} embeddings "
          f"into {config['db_path']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
