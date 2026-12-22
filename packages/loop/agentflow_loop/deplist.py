"""The AgentFlow dependency list: load, check against the repo, render.

`docs/dependencies.toml` lists every package, tool and service the harness uses, plus
what is approved, proposed and to avoid. `check(root)` scans the repo and reports
anything used that is not on the list (and list entries that are no longer used), so a
PR that adds a dependency without listing it fails `test_dependency_list.py`.

    uv run python -m agentflow_loop.deplist --check   # print problems, exit 1 if any
    uv run python -m agentflow_loop.deplist --write   # regenerate docs/DEPENDENCIES.md

What it scans: Python (pyproject requirements, extras, groups, build backends, infra
requirements files, third-party imports, pytest `-p` plugins, literal subprocess argvs,
`shutil.which` names, URL hosts), `package.json`, Terraform `required_providers` and
enabled GCP APIs, container images named in infra Python, uv.lock (for avoided packages),
`[]string{"cmd", ...}`, `find("cmd"` and `argv0("cmd"` in the Go setup tool and `Get-Command` probes in PowerShell.
It cannot see a command built entirely at run time (a variable argv or a shell string);
the same-PR rule in RULES.md still covers those, and review catches them.

Stdlib only, so the check runs in any checkout.
"""
from __future__ import annotations

import argparse
import tomllib
from pathlib import Path

from agentflow_loop.deplist_scan import (
    _UNPARSED, _read, canon, reset_cache, commands, hosts, images, locked_packages, node_packages,
    pytest_plugins, python_imports, python_requirements, terraform_providers,
)

LIST_PATH = Path("docs/dependencies.toml")
DOC_PATH = Path("docs/DEPENDENCIES.md")

STATUSES = ("in-use", "approved", "proposed", "avoid")
KINDS = ("python", "node", "terraform-provider", "cli", "toolchain", "image", "service", "data")
KIND_TITLES = {"python": "Python packages", "node": "Node packages (VS Code extension)",
               "terraform-provider": "Terraform providers", "cli": "Command-line tools",
               "toolchain": "Toolchains", "image": "Container images", "service": "Outside services and APIs",
               "data": "Data files"}


def load(root: Path) -> dict:
    return tomllib.loads(_read(root / LIST_PATH))


# --------------------------------------------------------------------------- check

def validate(data: dict) -> list[str]:
    """Problems with the list itself (missing fields, bad values, duplicates)."""
    problems = []
    seen = set()
    for i, dep in enumerate(data.get("dep", [])):
        label = f"entry {i} ({dep.get('name', '?')})"
        for field in ("name", "kind", "status", "license", "purpose"):
            if not str(dep.get(field, "")).strip():
                problems.append(f"{label}: missing {field}")
        if dep.get("status") not in STATUSES:
            problems.append(f"{label}: status must be one of {', '.join(STATUSES)}")
        if dep.get("kind") not in KINDS:
            problems.append(f"{label}: kind must be one of {', '.join(KINDS)}")
        status = dep.get("status")
        if status in ("in-use", "approved", "avoid") and not str(dep.get("reason", "")).strip():
            problems.append(f"{label}: {status} needs a reason so it can be reviewed")
        if status in ("in-use", "approved"):
            for field in ("approved_by", "approved_on"):
                if not str(dep.get(field, "")).strip():
                    problems.append(f"{label}: {status} needs {field}")
        if status == "avoid":
            for field in ("added_by", "added_on"):
                if not str(dep.get(field, "")).strip():
                    problems.append(f"{label}: avoid needs {field}")
        if status == "proposed" and not str(dep.get("proposed_by", "")).strip():
            problems.append(f"{label}: proposed needs proposed_by")
        key = (dep.get("kind"), canon(str(dep.get("name", ""))))
        if key in seen:
            problems.append(f"{label}: duplicate {key[0]} entry")
        seen.add(key)
    return problems


def _where(paths: set[str]) -> str:
    items = sorted(paths)
    return ", ".join(items[:3]) + (f" (+{len(items) - 3} more)" if len(items) > 3 else "")


def check(root: Path) -> list[str]:
    """Everything the repo uses that the list doesn't allow, and stale list entries.

    The parse caches live only for one check, so a long-lived process (a test worker) frees them."""
    reset_cache(share=True)
    try:
        return _check(root)
    finally:
        reset_cache()


def _check(root: Path) -> list[str]:
    data = load(root)
    problems = validate(data)
    deps = data.get("dep", [])
    usable = [d for d in deps if d.get("status") in ("in-use", "approved")]
    in_use = [d for d in deps if d.get("status") == "in-use"]
    avoid = [d for d in deps if d.get("status") == "avoid"]

    def names(kind, pool):
        return {canon(d["name"]) for d in pool if d.get("kind") == kind}

    def keys(field, pool):
        return {v.lower() for d in pool for v in d.get(field, [])}

    reqs = python_requirements(root)
    imports = python_imports(root)
    nodes = node_packages(root)
    providers = terraform_providers(root)
    cmds = commands(root)
    used_hosts = hosts(root)
    plugins = pytest_plugins(root)
    used_images = images(root)
    locked = locked_packages(root)

    ok_py = names("python", usable)
    ok_imports = keys("imports", [d for d in usable if d.get("kind") == "python"])
    for name, where in sorted(reqs.items()):
        if name not in ok_py:
            problems.append(f"python package {name!r} declared in {_where(where)} is not on the list")
    for mod, where in sorted(imports.items()):
        if mod.lower() not in ok_imports:
            problems.append(f"python module {mod!r} imported in {_where(where)} is not on the list "
                            "(add it, or add the module to an entry's `imports`)")
    ok_node = {d["name"] for d in usable if d.get("kind") == "node"}
    for name, where in sorted(nodes.items()):
        if name not in ok_node:
            problems.append(f"node package {name!r} in {_where(where)} is not on the list")
    ok_prov = {d["name"].lower() for d in usable if d.get("kind") == "terraform-provider"}
    for name, where in sorted(providers.items()):
        if name not in ok_prov:
            problems.append(f"terraform provider {name!r} in {_where(where)} is not on the list")
    ok_plugins = keys("pytest_plugins", usable)
    for name, where in sorted(plugins.items()):
        if name.lower() not in ok_plugins:
            problems.append(f"pytest plugin {name!r} loaded by {_where(where)} is not on the list "
                            "(add it to an entry's `pytest_plugins`)")
    ok_images = keys("images", usable)
    for name, where in sorted(used_images.items()):
        if name.lower() not in ok_images:
            problems.append(f"container image {name!r} in {_where(where)} is not on the list")
    ok_cmds = keys("commands", usable) | {c.lower() for c in data.get("ignore_commands", {})}
    for name, where in sorted(cmds.items()):
        if name not in ok_cmds:
            problems.append(f"command {name!r} run in {_where(where)} is not on the list "
                            "(add it to a tool's `commands`, or to [ignore_commands] with why)")
    ok_hosts = keys("hosts", usable) | {h.lower() for h in data.get("ignore_hosts", {})}
    for host, where in sorted(used_hosts.items()):
        if host not in ok_hosts:
            problems.append(f"host {host!r} used in {_where(where)} is not on the list "
                            "(add it to a service's `hosts`, or to [ignore_hosts] with why)")

    # Avoided items must not be used.
    for dep in avoid:
        if dep.get("kind") == "python" and canon(dep["name"]) in locked:
            problems.append(f"{dep['name']!r} is on the avoid list but uv.lock resolves it "
                            "(something pulls it in transitively)")
        if dep.get("kind") == "python" and canon(dep["name"]) in reqs:
            problems.append(f"{dep['name']!r} is on the avoid list but declared in "
                            f"{_where(reqs[canon(dep['name'])])}")
        for mod in dep.get("imports", []):
            if mod in imports:
                problems.append(f"{dep['name']!r} is on the avoid list but imported in {_where(imports[mod])}")
        for cmd in dep.get("commands", []):
            if cmd.lower() in cmds:
                problems.append(f"{dep['name']!r} is on the avoid list but run in {_where(cmds[cmd.lower()])}")

    # Stale entries: marked in-use but no longer found (kinds the scan can see fully).
    for dep in in_use:
        kind = dep.get("kind")
        if kind == "python":
            if (canon(dep["name"]) not in reqs and not any(m in imports for m in dep.get("imports", []))
                    and not any(pl in plugins for pl in dep.get("pytest_plugins", []))):
                problems.append(f"python package {dep['name']!r} is marked in-use but nothing declares, "
                                "imports or loads it (mark it approved, or remove it)")
        elif kind == "node" and dep["name"] not in nodes:
            problems.append(f"node package {dep['name']!r} is marked in-use but no package.json has it")
        elif kind == "terraform-provider" and dep["name"].lower() not in providers:
            problems.append(f"terraform provider {dep['name']!r} is marked in-use but no .tf file has it")
    for path in sorted(_UNPARSED):
        problems.append(f"{path} does not parse, so its imports and commands were not checked")
    return problems


# -------------------------------------------------------------------------- render

def _cell(value) -> str:
    if isinstance(value, list):
        value = ", ".join(value)
    return str(value or "").replace("|", "\\|").replace("\n", " ")


def render(data: dict) -> str:
    deps = data.get("dep", [])
    out = [
        "# AgentFlow dependencies",
        "",
        "<!-- Generated from docs/dependencies.toml by "
        "`uv run python -m agentflow_loop.deplist --write`. Edit the TOML, not this file. -->",
        "",
        "Everything the harness uses, what is approved, what is proposed and what to avoid. "
        "The rules are in `RULES.md` (Dependencies). `packages/loop/tests_loop/test_dependency_list.py` "
        "fails when the code, tests or infra use something not on the list, when an entry is missing "
        "its reason, or when this page is out of date.",
        "",
        "- **in-use**: used today and approved.",
        "- **approved**: approved, not used yet.",
        "- **proposed**: a candidate; the PR that adopts it records who approved it, when and why.",
        "- **avoid**: must not be used. Overseers may add with a reason; only Robert removes.",
        "",
        "\"grandfathered\" means the item was in the repo when the list started (2026-12-13).",
        "",
    ]
    counts = {s: sum(1 for d in deps if d.get("status") == s) for s in STATUSES}
    out.append("Totals: " + ", ".join(f"{counts[s]} {s}" for s in STATUSES) + ".")
    out.append("")

    out.append("## In use")
    out.append("")
    for kind in KINDS:
        rows = [d for d in deps if d.get("status") == "in-use" and d.get("kind") == kind]
        if not rows:
            continue
        out += [f"### {KIND_TITLES[kind]}", "",
                "| Name | Version | License | Purpose | Reason | Approved |",
                "|---|---|---|---|---|---|"]
        for d in rows:
            name = d["name"] + (f" (`{', '.join(d['commands'])}`)" if d.get("commands") else "")
            out.append(f"| {_cell(name)} | {_cell(d.get('version'))} | {_cell(d.get('license'))} | "
                       f"{_cell(d.get('purpose'))} | {_cell(d.get('reason'))} | "
                       f"{_cell(d.get('approved_by'))}, {_cell(d.get('approved_on'))} |")
        out.append("")

    out += ["## Approved, not used yet", ""]
    rows = [d for d in deps if d.get("status") == "approved"]
    if rows:
        out += ["| Name | Kind | License | Purpose | Reason | Approved |", "|---|---|---|---|---|---|"]
        for d in rows:
            out.append(f"| {_cell(d['name'])} | {d['kind']} | {_cell(d.get('license'))} | "
                       f"{_cell(d.get('purpose'))} | {_cell(d.get('reason'))} | "
                       f"{_cell(d.get('approved_by'))}, {_cell(d.get('approved_on'))} |")
    else:
        out.append("None.")
    out.append("")

    out += ["## Proposed", "", "| Name | Kind | License | Purpose | Directive | Note |",
            "|---|---|---|---|---|---|"]
    for d in deps:
        if d.get("status") == "proposed":
            out.append(f"| {_cell(d['name'])} | {d['kind']} | {_cell(d.get('license'))} | "
                       f"{_cell(d.get('purpose'))} | {_cell(d.get('directive'))} | {_cell(d.get('note'))} |")
    out.append("")

    out += ["## Avoid", "", "| Name | Kind | Reason | Added |", "|---|---|---|---|"]
    for d in deps:
        if d.get("status") == "avoid":
            out.append(f"| {_cell(d['name'])} | {d['kind']} | {_cell(d.get('reason'))} | "
                       f"{_cell(d.get('added_by'))}, {_cell(d.get('added_on'))} |")
    out.append("")

    notes = [d for d in deps if d.get("note") and d.get("status") in ("in-use", "approved")]
    if notes:
        out += ["## Notes", ""]
        out += [f"- **{d['name']}**: {d['note']}" for d in notes]
        out.append("")

    ignored = data.get("ignore_hosts", {})
    if ignored:
        out += ["## Hosts in code that are not dependencies", ""]
        out += [f"- `{h}`: {why}" for h, why in ignored.items()]
        out.append("")
    ignored = data.get("ignore_commands", {})
    if ignored:
        out += ["## Words that look like commands but are not", ""]
        out += [f"- `{c}`: {why}" for c, why in ignored.items()]
        out.append("")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="agentflow_loop.deplist", description=__doc__.splitlines()[0])
    ap.add_argument("--root", type=Path, default=Path.cwd())
    ap.add_argument("--write", action="store_true", help="regenerate docs/DEPENDENCIES.md")
    ap.add_argument("--check", action="store_true", help="report anything used but not listed")
    args = ap.parse_args(argv)
    root = args.root.resolve()
    rc = 0
    if args.write:
        (root / DOC_PATH).write_text(render(load(root)), encoding="utf-8", newline="\n")
        print(f"wrote {DOC_PATH}")
    if args.check or not args.write:
        problems = check(root)
        if (root / DOC_PATH).read_text(encoding="utf-8") != render(load(root)):
            problems.append(f"{DOC_PATH} is out of date: run with --write")
        for p in problems:
            print(p)
        print(f"{len(problems)} problem(s)" if problems else "dependency list OK")
        rc = 1 if problems else 0
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
