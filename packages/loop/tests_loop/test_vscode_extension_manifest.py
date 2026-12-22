"""`packages/vscode/` manifest-and-source checks (Ide_Extension_Phase1_Directive).

Pure Python - no Node: parses package.json and greps the TypeScript sources for
the contract the directive fixes: read-only `--json` shell-outs, a schema-major
guard pinned against docs/schemas/, the Review/Blocked/In progress queue tree,
the configured-checkout cwd for lint and the LSP server, and the ~300-line
logic budget.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
PKG = REPO_ROOT / "packages" / "vscode"
SRC = PKG / "src"
SCHEMA_DIR = REPO_ROOT / "docs" / "schemas"
SPIKE = REPO_ROOT / "docs" / "IDE_EXTENSION_SPIKE.md"

MANIFEST = json.loads((PKG / "package.json").read_text(encoding="utf-8"))

#: Non-flag tokens allowed in any exec'd argument list: the read verbs only.
VERB_TOKENS = {"status", "decisions", "power", "queue", "list", "lint"}

#: Read-only tripwire: a write-verb token as a quoted CLI argument fails, and so
#: does `power` followed by a quoted mode argument (a bare `power` reads the
#: mode; `power <mode>` writes it). `--dispatch` is a lint flag, not the queue
#: verb - the quotes around it are the point of the first pattern.
FORBIDDEN = [
    re.compile(r"""["'](approve|merge|dispatch|set|done|claim)["']"""),
    re.compile(r"""["']power["']\s*,\s*["'][^"'\s-]"""),
]


def _src(name: str) -> str:
    return (SRC / name).read_text(encoding="utf-8")


def _src_files() -> list[Path]:
    return sorted(SRC.glob("*.ts"))


def _pins() -> dict[str, str]:
    """cli.ts's PINNED_SCHEMAS block, as {verb-name: "<name>/<int>"}."""
    body = re.search(r"PINNED_SCHEMAS\s*=\s*{(.*?)}", _src("cli.ts"), re.S)
    assert body, "cli.ts defines no PINNED_SCHEMAS"
    return dict(re.findall(r'"?([A-Za-z][\w-]*)"?\s*:\s*"([\w-]+/\d+)"', body.group(1)))


PINS = _pins()


def test_manifest_declares_activation_view_command_and_settings():
    activation = MANIFEST["activationEvents"]
    assert "workspaceContains:agentflow.toml" in activation
    assert "workspaceContains:docs/directives" in activation
    assert MANIFEST["engines"]["vscode"]

    views = [v for group in MANIFEST["contributes"]["views"].values() for v in group]
    assert any(v["id"] == "agentflow.queue" for v in views)

    cmds = {c["command"]: c for c in MANIFEST["contributes"]["commands"]}
    assert "agentflow.lintActive" in cmds
    assert "Lint" in cmds["agentflow.lintActive"]["title"]

    props = MANIFEST["contributes"]["configuration"]["properties"]
    assert props["agentflow.cliPath"]["default"] == "agentflow"
    assert "agentflow.checkout" in props


def test_cli_ts_shells_out_only_to_json_read_verbs():
    """Every --json arg list in src/ names read verbs only, and every literal
    arg list passed to an exec call ends in --json."""
    assert "execFile" in _src("cli.ts")
    for f in _src_files():
        text = f.read_text(encoding="utf-8")
        for arr in re.findall(r"\[([^\]]*--json[^\]]*)\]", text):
            tokens = re.findall(r'"([^"]+)"', arr)
            verbs = [t for t in tokens if not t.startswith("--")]
            assert set(verbs) <= VERB_TOKENS, f"{f.name}: non-read verb in {arr}"
        for call in re.findall(r'exec\w*\([^)]*\[\s*("[^\]]*)\]', text):
            tokens = re.findall(r'"([^"]+)"', call)
            assert tokens and tokens[-1] == "--json", \
                f"{f.name}: exec arg list without a --json tail: {call}"


def test_cli_ts_has_the_schema_major_guard():
    text = _src("cli.ts")
    assert PINS, "PINNED_SCHEMAS is empty"
    for name, pin in PINS.items():
        assert pin.split("/")[0] == name and pin.split("/")[1].isdigit()
    assert re.search(r"schema", text)
    assert 'split("/")' in text or "split('/')" in text


def test_landed_schema_files_match_the_pins():
    """Each pin must equal the `const` its docs/schemas/cli-<name>.schema.json
    declares. A landed file with a different id is a hard failure - that is the
    contract check the criterion asks for."""
    landed = {p.name: json.loads(p.read_text(encoding="utf-8"))
              for p in SCHEMA_DIR.glob("cli-*.schema.json")}
    for name, pin in PINS.items():
        fname = f"cli-{name}.schema.json"
        if fname in landed:
            assert landed[fname]["properties"]["schema"]["const"] == pin, \
                f"{fname} declares {landed[fname]['properties']['schema']['const']!r}, cli.ts pins {pin!r}"


def test_queue_tree_filters_statuses_and_gates_on_json_links():
    text = _src("queueTree.ts")
    for status in ("Review", "Blocked", "In progress"):
        assert status in text
    for title in ("Open branch", "Open PR", "Open worktree"):
        assert title in text
    for field in ("row.branch", "row.pr_url", "row.worktree"):
        assert field in text
    cli = _src("cli.ts")
    assert '"queue"' in cli and '"list"' in cli


def test_lint_and_lsp_run_from_the_configured_checkout():
    lint = _src("lintCommand.ts")
    lsp = _src("lsp.ts")
    ext = _src("extension.ts")
    assert '"--dispatch"' in lint and '"--json"' in lint
    assert re.search(r"exec\w*\([^)]*\bcheckout\b", lint), \
        "lint must exec with cwd = the configured checkout"
    assert "docs" in lint and "directives" in lint      # the not-a-directive warning
    assert '"lsp"' in lsp and "cwd" in lsp
    assert re.search(r"cwd[:=]\s*checkout", lsp), \
        "the LSP server must start with cwd = the configured checkout"
    for text in (lint, lsp):
        assert "dirname" not in text, "cwd must not be derived from the file's path"
    assert 'getConfiguration("agentflow")' in ext and '"checkout"' in ext


def test_src_is_read_only_no_write_verbs():
    for f in _src_files():
        text = f.read_text(encoding="utf-8")
        for pat in FORBIDDEN:
            hit = pat.search(text)
            assert hit is None, f"{f.name}: write-verb token {hit.group(0)!r}"


def test_src_writes_no_state_of_its_own():
    text = "".join(f.read_text(encoding="utf-8") for f in _src_files())
    for pat in ("writeFile", "writeFileSync", "createWriteStream", ".update("):
        assert pat not in text, f"extension holds state of its own: {pat}"


def test_src_logic_stays_under_the_line_budget():
    total = sum(1 for f in _src_files()
                for line in f.read_text(encoding="utf-8").splitlines()
                if line.strip())
    assert total <= 350, f"src/ logic is {total} non-blank lines (budget: 350)"


def test_spike_doc_exists_and_stays_unticked():
    assert SPIKE.is_file()
    doc = SPIKE.read_text(encoding="utf-8")
    assert "VSIX" in doc and "Open VSX" in doc and "untried" in doc.lower()
    assert "- [ ]" in doc and "- [x]" not in doc


def test_cli_execfile_hides_windows_console() -> None:
    """A status-bar poll must never flash a console window on Windows."""
    text = (SRC / "cli.ts").read_text(encoding="utf-8")
    calls = re.findall(r"execFile\([^;]*?\)\)\s*;|execFile\((?:.|\n)*?\}, \(", text)
    assert calls, "cli.ts no longer calls execFile - update this guard"
    assert all("windowsHide: true" in c for c in calls)
