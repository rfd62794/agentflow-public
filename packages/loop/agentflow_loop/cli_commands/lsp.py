"""`agentflow lsp`: the stdio LSP server publishing directive-lint
diagnostics — the same lint that gates approve(), inline in any
LSP-capable editor (docs/EDITORS_LSP.md)."""

NAME = "lsp"


def add_parser(sub) -> None:
    sub.add_parser("lsp", help="stdio LSP server: directive-lint diagnostics "
                               "for docs/directives/*.md in any LSP editor")


def dispatch(args) -> int:
    from agentflow_loop import lsp_server
    return lsp_server.main()
