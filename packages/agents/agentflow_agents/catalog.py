"""The capability catalog: what this install can run, derived from the files (never stored).

Capability primitives (2026-09-23 spec, C3-C5/C7) on top of specs.py:
- scan: machine (~/.claude/skills, devin dirs, ~/.gemini/config/skills), project
  (.claude/skills, .devin/skills, .devin/agents, .agents/skills, .windsurf/rules, defs),
  and ecosystem (workspace Agents/). Validation errors become report rows.
- report: inventory, duplicates, and pointer-shim drift.
- pointer shims (C4) & devin profiles: harness-native renders pointing to canonical manifests.
- composition (C7) & needs preflight (C5): resolve AgentSpec and check grants/env/mcp/catalog.

Describes, never runs: nothing here executes a tool or launches an agent.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path

from agentflow_agents import specs
from agentflow_agents.registry import LANES

SCOPES = ("machine", "project", "ecosystem")
POINTER_KEY = specs.POINTER_KEY
SHIM_DIRS = {"claude": Path(".claude") / "skills", "devin": Path(".devin") / "skills",
             "agy": Path(".agents") / "skills"}
# The devin-CLI subagent profile dir, per harness.
PROFILE_DIRS = {"devin": Path(".devin") / "agents"}


def devin_agents_dir(home: Path | None = None) -> Path:
    """User-scope devin subagent profile dir (%APPDATA%\\devin\\agents on Windows)."""
    home = Path(home or Path.home())
    if os.name == "nt":
        return home / "AppData" / "Roaming" / "devin" / "agents"
    return home / ".config" / "devin" / "agents"


def default_roots(home: Path | None = None, project: Path | None = None,
                  workspace: Path | None = None) -> dict[str, list[Path]]:
    """The directories each scope is read from; missing or unreadable ones are skipped."""
    home = Path(home or Path.home())
    roots: dict[str, list[Path]] = {
        "machine": [home / ".claude" / "skills", home / ".config" / "devin" / "skills",
                    devin_agents_dir(home), home / ".gemini" / "config" / "skills"],
        "project": [],
        "ecosystem": [],
    }
    if project is not None:
        project = Path(project)
        roots["project"] = [project / ".claude" / "skills", project / ".devin" / "skills",
                            project / ".devin" / "agents", project / ".agents" / "skills",
                            project / ".windsurf" / "rules",
                            project / "packages" / "agents" / "agentflow_agents" / "defs",
                            project / "packages" / "loop" / "agentflow_loop" / "prompt_defs"]
    if workspace is not None:
        roots["ecosystem"] = [Path(workspace) / "Agents"]
    return roots


@dataclass(frozen=True)
class Entry:
    spec: specs.CapabilitySpec
    path: Path
    scope: str
    pointer: Path | None = None        # a shim's canonical target, resolved

    @property
    def id(self) -> str:
        return f"{self.spec.kind}/{self.spec.name}"

    @property
    def is_shim(self) -> bool:
        return self.pointer is not None

    @property
    def is_profile(self) -> bool:
        """A pointer render living in an `agents/` dir - a devin subagent profile."""
        return self.is_shim and "agents" in self.path.parts


@dataclass
class Catalog:
    entries: list[Entry] = field(default_factory=list)
    failures: list[specs.Finding] = field(default_factory=list)

    # ---- lookup -------------------------------------------------------------------------

    def canonical(self, kind: str, name: str) -> Entry | None:
        """The capability's own manifest (never a shim), wider scopes winning ties:
        ecosystem, then project, then machine."""
        found = [e for e in self.entries
                 if e.spec.kind == kind and e.spec.name == name and not e.is_shim]
        found.sort(key=lambda e: -SCOPES.index(e.scope))
        return found[0] if found else None

    def find(self, kinds, name: str) -> Entry | None:
        for kind in kinds:
            hit = self.canonical(kind, name)
            if hit:
                return hit
        return None

    def model(self, name: str) -> Entry | None:
        """A model by name or alias."""
        for e in self.entries:
            if e.spec.kind == "model" and not e.is_shim and \
                    (e.spec.name == name or name in getattr(e.spec, "aliases", ())):
                return e
        return None

    def has(self, kind: str, name: str) -> bool:
        return (self.model(name) if kind == "model" else self.canonical(kind, name)) is not None

    # ---- report ---------------------------------------------------------------------------

    def inventory(self) -> dict[str, list[Entry]]:
        out: dict[str, list[Entry]] = {}
        for e in self.entries:
            if not e.is_shim:
                out.setdefault(e.spec.kind, []).append(e)
        return {k: sorted(v, key=lambda e: e.spec.name) for k, v in sorted(out.items())}

    def installed_where(self, kind: str, name: str) -> list[Entry]:
        """Every copy of the capability, plus every shim that points at one of them."""
        own = [e for e in self.entries
               if e.spec.kind == kind and e.spec.name == name and not e.is_shim]
        targets = {e.path.resolve() for e in own}
        shims = [e for e in self.entries if e.is_shim and e.pointer in targets]
        return own + shims

    def dupes(self) -> list[tuple[str, list[Entry]]]:
        """Same kind and name, different content, among canonical manifests."""
        groups: dict[str, list[Entry]] = {}
        for e in self.entries:
            if not e.is_shim:
                groups.setdefault(e.id, []).append(e)
        out = []
        for cid, group in sorted(groups.items()):
            if len({_digest(e.path) for e in group}) > 1:
                out.append((cid, group))
        return out

    def drift(self) -> list[tuple[Entry, str]]:
        """Pointer shims that no longer match their canonical manifest."""
        out = []
        for e in self.entries:
            if not e.is_shim:
                continue
            if not e.pointer.is_file():
                out.append((e, f"points at {e.pointer}, which no longer exists"))
                continue
            try:
                target = specs.load_manifest(e.pointer)
            except specs.ManifestError as exc:
                out.append((e, f"its target no longer validates: {exc.message}"))
                continue
            if target.name != e.spec.name:
                out.append((e, f"its target is now named {target.name!r}"))
            elif target.description != e.spec.description:
                out.append((e, "its target's description changed - re-create the shim"))
        return out


def _digest(path: Path) -> str:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return ""


def _pointer_of(spec: specs.CapabilitySpec, path: Path) -> Path | None:
    target = (spec.harness or {}).get(POINTER_KEY)
    if not target:
        return None
    target = Path(str(target))
    return target if target.is_absolute() else (Path(path).parent / target).resolve()


def scan(roots: dict[str, list[Path]]) -> Catalog:
    """Read every manifest under every root; unreadable roots/files are skipped softly."""
    cat = Catalog()
    seen: set[Path] = set()
    for scope in SCOPES:
        for root in roots.get(scope) or []:
            root = Path(root)
            try:
                if not root.exists():
                    continue
                paths = list(specs.manifest_paths(root))
            except OSError:
                continue
            for p in paths:
                try:
                    key = p.resolve()
                except OSError:
                    continue
                if key in seen:
                    continue
                seen.add(key)
                try:
                    spec = specs.load_manifest(p)
                except OSError:
                    continue
                except specs.ManifestError as exc:
                    cat.failures.append(specs.Finding(exc.path, exc.line, exc.kind, exc.message))
                    continue
                spec = spec.model_copy(update={"source": scope})
                cat.entries.append(Entry(spec, p, scope, _pointer_of(spec, p)))
    return cat


# ---- pointer shims (C4) ---------------------------------------------------------------------

class ShimError(ValueError):
    pass


def _pointer_rel(target: Path, from_dir: Path) -> str:
    """A shim/profile's pointer value: `target` relative to `from_dir`, posix."""
    try:
        rel = os.path.relpath(Path(target).resolve(), Path(from_dir).resolve())
    except ValueError:                                   # another drive on Windows
        rel = str(Path(target).resolve())
    return Path(rel).as_posix()


def shim_text(entry: Entry, shim_path: Path) -> str:
    """A SKILL.md naming the canonical manifest: name + description for the harness index,
    the pointer, and one line telling the reader where the real body lives."""
    rel = _pointer_rel(entry.path, shim_path.parent)
    desc = entry.spec.description.replace("\n", " ")
    return ("---\n"
            f"name: {entry.spec.name}\n"
            f"description: {_yaml_str(desc)}\n"
            f"{POINTER_KEY}: {_yaml_str(rel)}\n"
            "---\n\n"
            f"This is a pointer, not a copy. The canonical {entry.spec.kind} lives at `{rel}` - "
            "read that file for the full text.\n")


def _yaml_str(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def materialize(entry: Entry, harness: str, root: Path,
                catalog: "Catalog | None" = None,
                *, known_models=None, lane_models=None) -> Path:
    """Write `entry`'s render for `harness` under `root`: a pointer SKILL.md under
    `.claude/skills` or `.devin/skills` for a prompt/persona, or — for an `agent`
    entry and the devin harness — the `.devin/agents/<name>.md` subagent profile,
    which needs the scanned catalog to compose its body. Refuses to overwrite
    anything that is not already one of our renders."""
    if entry.is_shim:
        raise ShimError(f"{entry.id} at {entry.path} is itself a shim; point at its target")
    if entry.spec.kind == "agent":
        if harness not in PROFILE_DIRS:
            raise ShimError(f"{entry.id}: an agent renders as a devin .devin/agents profile; "
                            f"there is no {harness} profile adapter")
        if catalog is None:
            raise ShimError(f"{entry.id}: a profile render composes against the scanned "
                            "catalog (persona, prompt, model); pass it in")
        from agentflow_agents import catalog_profiles
        return catalog_profiles.materialize_profile(
            entry, Path(root) / PROFILE_DIRS[harness], catalog,
            known_models=known_models, lane_models=lane_models)
    if entry.spec.kind not in ("prompt", "persona"):
        raise ShimError(f"{entry.id}: only prompt-side capabilities (prompt, persona) become "
                        "skills; a tool reaches a harness through its MCP config")
    if harness not in SHIM_DIRS:
        raise ShimError(f"no shim adapter for {harness!r} (have: {', '.join(SHIM_DIRS)})")
    path = Path(root) / SHIM_DIRS[harness] / entry.spec.name / "SKILL.md"
    if path.exists():
        try:
            existing = specs.load_manifest(path)
        except specs.ManifestError:
            existing = None
        if existing is None or POINTER_KEY not in (existing.harness or {}):
            raise ShimError(f"{path} exists and is not an agentflow pointer; not overwriting it")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(shim_text(entry, path), encoding="utf-8")
    return path


# ---- devin subagent profiles -----------------------------------------------------------------
# The render lives in catalog_profiles.py (split under the 600-line cap); these
# names stay importable here for every `catalog.<name>` caller.

_PROFILE_NAMES = frozenset({
    "_devin_model", "_lane_models", "_profile_tools",
    "materialize_profile", "profile_text"})


def __getattr__(name):                                           # noqa: PEP562
    if name in _PROFILE_NAMES:
        from agentflow_agents import catalog_profiles
        return getattr(catalog_profiles, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# ---- composition (C7) ------------------------------------------------------------------------

@dataclass(frozen=True)
class Resolved:
    agent: str
    prompt_text: str = ""
    model: str = ""
    tools: tuple[specs.CapabilitySpec, ...] = ()
    persona: specs.CapabilitySpec | None = None
    loop: specs.LoopSpec | None = None
    missing: tuple[str, ...] = ()
    parts: tuple[specs.CapabilitySpec, ...] = ()     # every spec composed, for needs

    @property
    def ok(self) -> bool:
        return not self.missing


def _prompt_text(entry: Entry) -> str | None:
    spec = entry.spec
    if getattr(spec, "body", ""):
        return spec.body
    ref = getattr(spec, "body_ref", "")
    if not ref:
        return ""
    try:
        return (entry.path.parent / ref).read_text(encoding="utf-8")
    except OSError:
        return None


def resolve(agent: specs.AgentSpec, catalog: Catalog,
            known_models: set[str] | frozenset[str] | None = None) -> Resolved:
    """The effective agent, or exactly what is missing. The model may be a lane, a declared
    ModelSpec (by name or alias), or a slug the install's model catalog lists."""
    missing: list[str] = []
    parts: list[specs.CapabilitySpec] = [agent]
    prompt_text = ""
    p = catalog.canonical("prompt", agent.prompt)
    if p is None:
        missing.append(f"prompt:{agent.prompt} (no such prompt in the catalog)")
    else:
        text = _prompt_text(p)
        if text is None:
            missing.append(f"prompt:{agent.prompt} (its body_ref {p.spec.body_ref!r} is unreadable)")
        else:
            prompt_text = text
            parts.append(p.spec)
    model = ""
    if agent.model in LANES:
        model = agent.model
    else:
        m = catalog.model(agent.model)
        if m is not None:
            model = m.spec.name
            parts.append(m.spec)
        elif known_models and agent.model.lower() in {k.lower() for k in known_models}:
            model = agent.model
        else:
            missing.append(f"model:{agent.model} (not a lane, not a declared model, "
                           "not in the install's model catalog)")
    tools = []
    for t in agent.tools:
        hit = catalog.find(("tool", "connector"), t)
        if hit is None:
            missing.append(f"tool:{t} (no such tool or connector in the catalog)")
        else:
            tools.append(hit.spec)
            parts.append(hit.spec)
    persona = None
    if agent.persona:
        hit = catalog.canonical("persona", agent.persona)
        if hit is None:
            missing.append(f"persona:{agent.persona} (no such persona in the catalog)")
        else:
            persona = hit.spec
            parts.append(hit.spec)
    return Resolved(agent.name, prompt_text, model, tuple(tools), persona, agent.loop,
                    tuple(missing), tuple(parts))


# ---- needs preflight (C5) --------------------------------------------------------------------

@dataclass(frozen=True)
class Preflight:
    missing: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.missing


def _granted(need: str, grants) -> bool:
    """A declared grant is met by the same rule, or by an Exec(...) allow rule whose command
    it extends - allow rules match by prefix, exactly as the sandbox reads them."""
    if need in grants:
        return True
    if need.startswith("Exec(") and need.endswith(")"):
        cmd = need[5:-1]
        for g in grants:
            if g.startswith("Exec(") and g.endswith(")") and cmd.startswith(g[5:-1]):
                return True
    return False


def preflight(parts, catalog: Catalog, *, grants=(), env_names=(), mcp_servers=()) -> Preflight:
    """Every needs entry of every composed part, checked against this install."""
    grants, env_names, mcp_servers = set(grants), set(env_names), set(mcp_servers)
    missing: list[str] = []
    for spec in parts:
        for entry in spec.needs:
            prefix, value = specs.parse_need(entry)
            ok = (_granted(value, grants) if prefix == "grant" else
                  value in env_names if prefix == "env" else
                  value in mcp_servers if prefix == "mcp" else
                  catalog.has(prefix, value))
            if not ok:
                missing.append(f"{entry} (needed by {spec.kind} {spec.name})")
    return Preflight(tuple(dict.fromkeys(missing)))


def install_mcp_servers(home: Path | None = None) -> set[str]:
    """MCP server names known on this machine (Claude Code and Antigravity), best effort."""
    import json
    h = Path(home or Path.home())
    servers: set[str] = set()
    for cfg in (h / ".claude.json",
                h / ".gemini" / "antigravity-cli" / "mcp_config.json",
                h / ".gemini" / "config" / "mcp_config.json"):
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        servers |= set((data.get("mcpServers") or {}).keys())
        for proj in (data.get("projects") or {}).values():
            if isinstance(proj, dict):
                servers |= set((proj.get("mcpServers") or {}).keys())
    return servers


# ---- `agentflow capabilities` ------------------------------------------------------------

def _where(e: Entry) -> str:
    return f"{e.scope}: {e.path}" + (f" -> {e.pointer}" if e.is_shim else "")


def report_text(cat: Catalog) -> str:
    """The plain-language catalog: what is here, where, and what needs a look."""
    lines = []
    inv = cat.inventory()
    width = max((len(e.spec.name) for v in inv.values() for e in v), default=0)
    total = sum(len(v) for v in inv.values())
    lines.append(f"{total} capabilities" + (": " + ", ".join(f"{len(v)} {k}"
                                                              for k, v in inv.items()) if inv else ""))
    for kind, entries in inv.items():
        lines.append(f"\n{kind}s:")
        for e in entries:
            copies = cat.installed_where(kind, e.spec.name)
            extra = f" ({len(copies)} copies)" if len(copies) > 1 else ""
            lines.append(f"  {e.spec.name:{width}} {e.scope:9} {e.spec.description[:70]}{extra}")
    dupes, drift = cat.dupes(), cat.drift()
    if dupes:
        lines.append("\nsame name, different content (pick one canonical copy):")
        for cid, group in dupes:
            lines.append(f"  {cid}: " + "; ".join(_where(e) for e in group))
    if drift:
        lines.append("\nshims out of step with what they point at (reported, not rewritten):")
        for e, why in drift:
            lines.append(f"  {e.path}: {why}")
    if cat.failures:
        lines.append("\nmanifests that do not validate (fix these first):")
        lines.extend(f"  {f}" for f in cat.failures)
    if not (dupes or drift or cat.failures):
        lines.append("\nno duplicates, no drift, every manifest valid")
    return "\n".join(lines)


def _entry(cat: Catalog, ref: str) -> Entry | None:
    kind, _, name = ref.partition("/")
    if not name:                                   # a bare name: any kind, agents first
        return cat.find(("agent", *specs.KINDS), kind)
    return cat.model(name) if kind == "model" else cat.canonical(kind, name)


def persona_text(hit: Entry, cat: Catalog) -> str:
    """The persona's resolved prompt text: its own body, else the prompt capability it
    names, else its bare charter - the same rule directive_queue_mcp.agent_types._persona_text
    applies for a dispatch preamble (agent_types.py:134-139). Duplicated here, not imported,
    so a caller outside a dispatch (a review subagent's brief) can print the same text without
    pulling in directive_queue_mcp. Do not change agent_types._persona_text to call this, and
    do not change its behavior at all - it is the live dispatch path."""
    spec = hit.spec
    if spec.body.strip():
        return spec.body
    p = cat.canonical("prompt", spec.prompt) if spec.prompt else None
    return (getattr(p.spec, "body", "") if p is not None else "") or spec.charter or ""


def _install_known_models() -> set[str]:
    try:
        from directive_queue_mcp import config as qconfig
        return set(qconfig.model_slugs() or ())
    except Exception:                                                   # noqa: BLE001
        return set()


def _install_grants() -> set[str]:
    try:
        from directive_queue_mcp import config as qconfig
        return set(qconfig.DEVIN_ALLOW_RULES)
    except Exception:                                                   # noqa: BLE001
        return set()


def main(args, out=None) -> int:
    """`agentflow capabilities list|show|dupes|drift|shim|profile|resolve|preflight`."""
    import sys
    out = out or sys.stdout
    cmd = args.capabilities_cmd
    cat = scan(default_roots(args.home, args.project, args.workspace))
    if cmd == "list":
        print(report_text(cat), file=out)
        return 1 if cat.failures else 0
    if cmd == "dupes":
        dupes = cat.dupes()
        for cid, group in dupes:
            print(f"{cid}: " + "; ".join(_where(e) for e in group), file=out)
        print("no duplicates" if not dupes else f"{len(dupes)} duplicated capabilities", file=out)
        return 1 if dupes else 0
    if cmd == "drift":
        drift = cat.drift()
        for e, why in drift:
            print(f"{e.path}: {why}", file=out)
        print("no drift" if not drift else f"{len(drift)} shims out of step", file=out)
        return 1 if drift else 0
    entry = _entry(cat, args.ref)
    if entry is None:
        print(f"no capability {args.ref!r} in the catalog (try `agentflow capabilities list`)",
              file=out)
        return 2
    if cmd == "show":
        s = entry.spec
        print(f"{entry.id} - {s.description}", file=out)
        for e in cat.installed_where(s.kind, s.name):
            print(f"  at {_where(e)}", file=out)
        if s.runs_on:
            print(f"  runs on: {', '.join(s.runs_on)}", file=out)
        if s.needs:
            print(f"  needs: {', '.join(s.needs)}", file=out)
        return 0
    if cmd == "shim":
        try:
            path = materialize(entry, args.to, args.project, catalog=cat,
                               known_models=_install_known_models())
        except ShimError as exc:
            print(f"not written: {exc}", file=out)
            return 1
        what = "a render of" if entry.spec.kind == "agent" else "a pointer to"
        print(f"wrote {path} ({what} {entry.path})", file=out)
        return 0
    if cmd == "profile":
        agents_dir = (devin_agents_dir(args.home) if getattr(args, "machine", False)
                      else Path(args.project) / PROFILE_DIRS["devin"])
        try:
            from agentflow_agents import catalog_profiles
            path = catalog_profiles.materialize_profile(
                entry, agents_dir, cat, known_models=_install_known_models())
        except ShimError as exc:
            print(f"not written: {exc}", file=out)
            return 1
        print(f"wrote {path} (a render of {entry.path})", file=out)
        return 0
    if entry.spec.kind != "agent":
        print(f"{entry.id} is a {entry.spec.kind}; resolve and preflight take an agent", file=out)
        return 2
    r = resolve(entry.spec, cat, _install_known_models())
    if cmd == "resolve":
        if not r.ok:
            print(f"{entry.id} cannot be composed; missing:", file=out)
            print("\n".join(f"  {m}" for m in r.missing), file=out)
            return 1
        print(f"{entry.id}: model {r.model}; tools {', '.join(t.name for t in r.tools) or '-'}; "
              f"persona {r.persona.name if r.persona else '-'}; "
              f"prompt {len(r.prompt_text)} chars", file=out)
        return 0
    pf = preflight(r.parts, cat, grants=_install_grants(), env_names=set(os.environ),
                   mcp_servers=install_mcp_servers(args.home))
    missing = list(r.missing) + list(pf.missing)
    if missing:
        print(f"{entry.id} cannot run on this install yet; missing:", file=out)
        print("\n".join(f"  {m}" for m in missing), file=out)
        return 1
    print(f"{entry.id} can run here: every need is met", file=out)
    return 0
