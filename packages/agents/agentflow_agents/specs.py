"""Capability primitives: the Pydantic schema of record for every manifest.

Six kinds share one envelope (2026-09-23 capability-primitives spec, C1/C2):
prompt, model, tool, persona, agent, connector. A manifest is YAML frontmatter
over a markdown body (prompts, personas) or a bare YAML file (models, tools);
it parses into exactly one of the *Spec models below, and a manifest that
fails validation is a lint error, never a runtime surprise.

The crossover rule keeps the taxonomy honest: prompts never execute, tools
never prompt. A prompt that wants something run declares `executes: true` and
names the tool in `needs:`; a tool that wants judgment names an agent there.

References (`tools:`, `needs:`, an agent's `prompt:`/`model:`) are shape-checked
here only; resolving them against a catalog is the composition step's job.

`lint(path)` validates one manifest or a directory of them and returns
kind-aware findings with file:line; `main()` is the `agentflow capabilities
lint` entry point and exits nonzero on any error.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, Union

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeFloat,
    NonNegativeInt,
    PositiveInt,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

from agentflow_agents.registry import LANES

KINDS = ("prompt", "model", "tool", "persona", "agent", "connector", "pipeline")

# The harnesses a manifest can declare in runs_on (C6). An unknown name is a
# lint warning, not an error: the catalog reports the missing adapter.
HARNESSES = ("claude", "devin", "agy", "windsurf", "agentflow", "tobor")

# The frontmatter key a harness-native render carries to name its canonical
# manifest: a generated file ("a render, not the capability") rather than a
# hand-written native file. Reads into spec.harness, so any render — a shim
# SKILL.md or a devin subagent profile — is a shim-shaped catalog entry.
POINTER_KEY = "agentflow-pointer"

# A capability id: lowercase, digits, dot, dash, underscore; "/" allows a
# provider-scoped model slug. No colon — that is the needs-prefix separator.
_SLUG = re.compile(r"^[a-z0-9][a-z0-9._/-]*$")
# Env var NAMES only (needs env:, tool auth) — never a value.
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")
# A needs entry is "<prefix>:<value>"; grant values are free-form
# (the `## Sandbox needs` Exec(...) shape), the rest are checked per prefix.
NEEDS_PREFIXES = ("grant", "env", "mcp", *KINDS)

Slug = Annotated[str, Field(pattern=_SLUG.pattern)]


def parse_need(entry: str) -> tuple[str, str]:
    """Split and shape-check one needs entry; raise ValueError naming what is wrong."""
    prefix, sep, value = entry.partition(":")
    if not sep or not value.strip():
        raise ValueError(f"needs entry {entry!r} must be '<prefix>:<value>' "
                         f"with prefix one of {', '.join(NEEDS_PREFIXES)}")
    if prefix not in NEEDS_PREFIXES:
        raise ValueError(f"needs entry {entry!r}: unknown prefix {prefix!r} "
                         f"(one of {', '.join(NEEDS_PREFIXES)})")
    if prefix == "env" and not _ENV_NAME.match(value):
        raise ValueError(f"needs entry {entry!r}: env names are UPPER_SNAKE variable names, never values")
    if prefix in ("mcp", *KINDS) and not _SLUG.match(value):
        raise ValueError(f"needs entry {entry!r}: {value!r} is not a capability id")
    return prefix, value


class CapabilitySpec(BaseModel):
    """The envelope every kind shares: the always-cheap index layer."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: str
    name: Slug
    description: str = Field(min_length=1)
    runs_on: list[str] = Field(default_factory=list)   # empty = undeclared
    needs: list[str] = Field(default_factory=list)     # grants, env names, capability ids
    source: Literal["", "machine", "project", "ecosystem"] = ""  # set by the catalog scan
    # Harness-native keys carried through untouched (e.g. a SKILL.md's
    # allowed-tools); the schema does not interpret them.
    harness: dict[str, Any] = Field(default_factory=dict)

    @field_validator("description")
    @classmethod
    def _one_line_ish(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("description must not be blank")
        return v.strip()

    @field_validator("runs_on")
    @classmethod
    def _runs_on_shape(cls, v: list[str]) -> list[str]:
        for h in v:
            if not _SLUG.match(h):
                raise ValueError(f"runs_on entry {h!r} is not a harness name")
        return list(dict.fromkeys(v))

    @field_validator("needs")
    @classmethod
    def _needs_shape(cls, v: list[str]) -> list[str]:
        for entry in v:
            parse_need(entry)
        return list(dict.fromkeys(v))

    def needs_of(self, *prefixes: str) -> list[str]:
        """The values of the needs entries carrying any of these prefixes."""
        return [val for p, val in map(parse_need, self.needs) if p in prefixes]

    def unknown_harnesses(self) -> list[str]:
        return [h for h in self.runs_on if h not in HARNESSES]


class PromptSpec(CapabilitySpec):
    """Prompt-side: skills, rules, system prompts, directives. Runs nothing."""

    kind: Literal["prompt"] = "prompt"
    role: Literal["skill", "rule", "system", "directive"] = "skill"
    body_ref: str = ""                 # path to the markdown body, when not inline
    body: str = ""                     # the markdown under the frontmatter
    variables: list[Slug] = Field(default_factory=list)  # declared template slots
    # True = this prompt wants something executed. Prompts never execute, so
    # it must then name the tool (or connector) that does, in needs:.
    executes: bool = False

    @model_validator(mode="after")
    def _crossover(self) -> "PromptSpec":
        if self.executes and not self.needs_of("tool", "connector"):
            raise ValueError("prompts never execute: a prompt declaring executes: true must "
                             "name the tool that runs it in needs: (tool:<id> or connector:<id>)")
        if not self.body_ref and not self.body.strip():
            raise ValueError("a prompt needs a body: markdown under the frontmatter or body_ref")
        return self


class ModelPrices(BaseModel):
    """USD per million tokens, the Model_Inventory catalog's units."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    input_per_mtok: NonNegativeFloat | None = None
    cached_per_mtok: NonNegativeFloat | None = None
    output_per_mtok: NonNegativeFloat | None = None
    free: bool = False


class ModelSpec(CapabilitySpec):
    """A model catalog entry; manifest-only, no body."""

    kind: Literal["model"] = "model"
    family: str = Field(min_length=1)
    provider: str = ""
    context_tokens: PositiveInt | None = None
    prices: ModelPrices = Field(default_factory=ModelPrices)
    aliases: list[Slug] = Field(default_factory=list)
    capabilities: list[str] = Field(default_factory=list)


class ToolSpec(CapabilitySpec):
    """Execution-side: an MCP tool, a local script, a remote endpoint. Never prompts."""

    kind: Literal["tool"] = "tool"
    transport: Literal["mcp-stdio", "mcp-http", "script", "remote"]
    entry: str = Field(min_length=1)   # command, module or URL
    contract: str = ""                 # what it takes and returns
    # Undeclared side effects are assumed to write: the conservative default.
    side_effects: Literal["none", "read", "write", "external"] = "write"
    auth: list[str] = Field(default_factory=list)  # env var NAMES, never values

    @model_validator(mode="before")
    @classmethod
    def _tools_never_prompt(cls, data: Any) -> Any:
        if isinstance(data, dict):
            prompt_keys = sorted({"prompt", "body_ref", "variables", "model", "persona"} & data.keys())
            if prompt_keys:
                raise ValueError(f"tools never prompt: {', '.join(prompt_keys)} not allowed on a "
                                 f"{data.get('kind', 'tool')}; name an agent in needs: instead")
        return data

    @field_validator("auth")
    @classmethod
    def _auth_names(cls, v: list[str]) -> list[str]:
        for name in v:
            if not _ENV_NAME.match(name):
                raise ValueError(f"auth entry {name!r} must be an env var NAME (UPPER_SNAKE), never a value")
        return v

    @model_validator(mode="after")
    def _judgment_via_agent(self) -> "ToolSpec":
        direct = self.needs_of("prompt", "persona")
        if direct:
            raise ValueError(f"tools never prompt: needs names prompt/persona {direct}; "
                             "a tool that wants judgment names an agent: entry")
        return self


class ConnectorSpec(ToolSpec):
    """A Tool whose transport is remote and authenticated (not a new primitive)."""

    kind: Literal["connector"] = "connector"
    transport: Literal["mcp-http", "remote"]
    auth_scheme: Literal["bearer", "api-key", "basic", "oauth"]

    @model_validator(mode="after")
    def _authenticated(self) -> "ConnectorSpec":
        # oauth tokens are held by the harness after a browser flow; every
        # other scheme reads its secret from a named env var.
        if self.auth_scheme != "oauth" and not self.auth:
            raise ValueError(f"a {self.auth_scheme} connector must name its secret's env var in auth:")
        return self


class PersonaSpec(CapabilitySpec):
    """Prompt + voice + charter + actor binding (the identity model)."""

    kind: Literal["persona"] = "persona"
    prompt: Slug | None = None         # a prompt capability id, or the body below
    body: str = ""
    voice: str = ""
    charter: str = ""
    actor: Slug                        # the queue actor this persona acts as

    @model_validator(mode="after")
    def _has_prompt(self) -> "PersonaSpec":
        if not self.prompt and not self.body.strip():
            raise ValueError("a persona needs its prompt: a prompt: id or a markdown body")
        return self


class LoopSpec(BaseModel):
    """The controlled loop's per-agent policy: caps, budget ref, liveness."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_turns: PositiveInt | None = None
    max_minutes: PositiveInt | None = None
    budget: Slug | None = None         # a budget source/lane name, resolved at compose time
    stalled_minutes: PositiveInt | None = None  # same meaning as agentflow.toml [kill]
    retries: NonNegativeInt = 0


# What an agent type hands back (docs/superpowers/specs/2026-09-24-agent-types-and-pipelines.md).
# registry.CONTRACTS are the ones the specialist runner enforces today; the rest name what a
# builder, checker, reviewer or overseer produces, so a pipeline step can say what it takes.
OUTPUTS = ("markdown_note", "verifier_json", "branch_pushed", "verify_line", "review_json",
           "overseer_actions", "builder_report")


class AgentSpec(CapabilitySpec):
    """Prompt x Model x Tool[] inside a controlled loop; composed by reference.

    An agent TYPE: builder, checker, reviewer, summarizer... reused by every spawn of that
    kind. `output` is its contract; `command` is what a deterministic-lane type runs instead
    of a model."""

    kind: Literal["agent"] = "agent"
    prompt: Slug
    model: Slug                        # a declared ModelSpec name/alias, a model slug, or a lane
    tools: list[Slug] = Field(default_factory=list)
    persona: Slug | None = None
    loop: LoopSpec = Field(default_factory=LoopSpec)
    output: Literal[OUTPUTS] | Literal[""] = ""   # type: ignore[valid-type]
    command: str = ""                  # deterministic lane only: the shell string it runs
    # Front-door entries use the agent primitive for a provider kind rather
    # than a roster type: the cli template is argv, the auth fields name env
    # variables (never values), and model_policy names a harness selection
    # policy instead of pinning a model id in the catalog.
    cli: list[str] = Field(default_factory=list)
    env: list[str] = Field(default_factory=list)
    key_var: str = ""
    model_policy: dict[str, Any] = Field(default_factory=dict)
    skill: Slug | None = None
    lanes: list[Slug] = Field(default_factory=list)
    sandbox_profile: str = ""

    @model_validator(mode="after")
    def _command_iff_deterministic(self) -> "AgentSpec":
        if self.model == "deterministic" and not self.command.strip():
            raise ValueError("model 'deterministic' needs a command: to run")
        if self.model != "deterministic" and self.command.strip():
            raise ValueError("command: is only meaningful on the deterministic lane")
        return self

    @field_validator("tools")
    @classmethod
    def _no_dupes(cls, v: list[str]) -> list[str]:
        dupes = sorted({t for t in v if v.count(t) > 1})
        if dupes:
            raise ValueError(f"tools listed twice: {dupes}")
        return v

    @field_validator("env")
    @classmethod
    def _env_names_only(cls, v: list[str]) -> list[str]:
        for name in v:
            if not _ENV_NAME.match(name):
                raise ValueError(f"env entry {name!r} must be an env var NAME (UPPER_SNAKE), never a value")
        return list(dict.fromkeys(v))

    @field_validator("key_var")
    @classmethod
    def _key_var_name_only(cls, v: str) -> str:
        if v and not _ENV_NAME.match(v):
            raise ValueError(f"key_var {v!r} must be an env var NAME (UPPER_SNAKE), never a value")
        return v

    @property
    def model_is_lane(self) -> bool:
        return self.model in LANES


# The gates a pipeline step may name - the existing ones only, and every one of them holds;
# none kills (docs/superpowers/specs/2026-09-24-agent-types-and-pipelines.md, rule 4).
GATES = ("approved", "budget", "preflight", "verify", "human")


class StepSpec(BaseModel):
    """One step of a pipeline: an agent type, or a person."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: Slug
    type: Slug | None = None           # an AgentSpec name; None only for a human step
    human: bool = False                # a person does this step (Robert, or a delegate)
    persona: Slug | None = None
    takes: str = ""                    # the output contract this step expects from the one before
    checks: Slug | None = None         # the step whose work this one checks
    gate: Literal[GATES] | Literal[""] = ""        # type: ignore[valid-type]
    on_fail: str = ""                  # "" | "hold" | "back:<earlier step id>"
    on_flag: Literal["", "hold"] = ""
    note: str = ""

    @model_validator(mode="after")
    def _who(self) -> "StepSpec":
        if self.human == bool(self.type):
            raise ValueError(f"step {self.id}: exactly one of type: or human: true")
        if self.on_fail and self.on_fail != "hold" and not re.match(r"^back:[a-z0-9][a-z0-9._-]*$", self.on_fail):
            raise ValueError(f"step {self.id}: on_fail is '', 'hold' or 'back:<step id>'")
        return self


class PipelineSpec(CapabilitySpec):
    """A workflow as ordered steps, each an agent type (or a person). Describes; never runs."""

    kind: Literal["pipeline"] = "pipeline"
    steps: list[StepSpec] = Field(min_length=1)

    @field_validator("steps")
    @classmethod
    def _unique_ids(cls, v: list[StepSpec]) -> list[StepSpec]:
        ids = [s.id for s in v]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise ValueError(f"step ids used twice: {dupes}")
        return v


AnySpec = Annotated[
    Union[PromptSpec, ModelSpec, ToolSpec, PersonaSpec, AgentSpec, ConnectorSpec, PipelineSpec],
    Field(discriminator="kind"),
]
_ADAPTER: TypeAdapter[Any] = TypeAdapter(AnySpec)
SPEC_BY_KIND: dict[str, type[CapabilitySpec]] = {
    "prompt": PromptSpec, "model": ModelSpec, "tool": ToolSpec,
    "persona": PersonaSpec, "agent": AgentSpec, "connector": ConnectorSpec,
    "pipeline": PipelineSpec,
}


# --- loading -----------------------------------------------------------------

class ManifestError(ValueError):
    """A manifest that does not parse or validate; carries file:line."""

    def __init__(self, path: Path, line: int | None, kind: str, message: str):
        self.path, self.line, self.kind, self.message = path, line, kind, message
        super().__init__(str(self))

    def __str__(self) -> str:
        where = f"{self.path}:{self.line}" if self.line else str(self.path)
        return f"{where}: [{self.kind or '?'}] {self.message}"


_BODY_KINDS = ("prompt", "persona")
_MANIFEST_SUFFIXES = (".md", ".yaml", ".yml")


def _split_frontmatter(text: str) -> tuple[str, str, int] | None:
    """(yaml, body, first yaml line) for '---' frontmatter, else None."""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return "".join(lines[1:i]), "".join(lines[i + 1:]), 2
    return None


def _key_line(yaml_text: str, key: object, offset: int) -> int | None:
    """The file line of a top-level key, for pointing a validation error at it."""
    if not isinstance(key, str):
        return None
    for i, line in enumerate(yaml_text.splitlines()):
        if re.match(rf"^{re.escape(key)}\s*:", line):
            return offset + i
    return None


def _raw(path: Path) -> tuple[dict, str, int, str]:
    """Parse a manifest file into (data, yaml_text, yaml offset, body)."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ManifestError(path, None, "", f"unreadable: {exc}") from exc
    if path.suffix == ".md":
        split = _split_frontmatter(text)
        if split is None:
            raise ManifestError(path, 1, "", "no '---' frontmatter block")
        yaml_text, body, offset = split
    else:
        yaml_text, body, offset = text, "", 1
    try:
        data = yaml.safe_load(yaml_text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        line = offset + mark.line if mark is not None else None
        raise ManifestError(path, line, "", f"YAML: {getattr(exc, 'problem', exc)}") from exc
    if not isinstance(data, dict):
        raise ManifestError(path, offset, "", "frontmatter must be a mapping")
    return data, yaml_text, offset, body


def load_manifest(path: Path) -> CapabilitySpec:
    """Validate one manifest file into its Spec model; raise ManifestError.

    A harness-native SKILL.md with no `kind:` is read as-is (no retro-migration)
    as a skill prompt: keys the schema does not know move into `harness`. The
    same holds for any file carrying the pointer key — a render, by convention
    (a devin .devin/agents profile is rendered in devin's flat frontmatter,
    with no kind:).
    """
    path = Path(path)
    data, yaml_text, offset, body = _raw(path)
    data = dict(data)
    if "kind" not in data and (path.name == "SKILL.md" or POINTER_KEY in data):
        fields = set(PromptSpec.model_fields) - {"harness"}
        native = {k: data.pop(k) for k in list(data) if k not in fields}
        data = {**data, "kind": "prompt", "role": "skill", "harness": native}
    kind = data.get("kind")
    if kind not in KINDS:
        line = _key_line(yaml_text, "kind", offset) or offset
        raise ManifestError(path, line, "", f"kind must be one of {', '.join(KINDS)} (got {kind!r})")
    if kind in _BODY_KINDS and body.strip() and "body" not in data:
        data["body"] = body
    try:
        return _ADAPTER.validate_python(data)
    except ValidationError as exc:
        err = exc.errors()[0]
        loc = list(err["loc"])
        if loc and loc[0] == kind:
            loc = loc[1:]  # drop the discriminator tag
        field = ".".join(str(p) for p in loc)
        line = _key_line(yaml_text, loc[0], offset) if loc else offset
        msg = err["msg"].removeprefix("Value error, ")
        extra = f" (+{exc.error_count() - 1} more)" if exc.error_count() > 1 else ""
        raise ManifestError(path, line or offset, kind, f"{field + ': ' if field else ''}{msg}{extra}") from exc


def _is_manifest(path: Path) -> bool:
    """Directory mode: a SKILL.md, or a file whose frontmatter (whole text, for
    yaml) declares kind: — or the render pointer key, which marks a generated
    file the same way a SKILL.md name does."""
    if path.name == "SKILL.md":
        return True
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    if path.suffix == ".md":
        split = _split_frontmatter(text)
        text = split[0] if split else ""
    return (re.search(r"(?m)^kind\s*:", text) is not None
            or re.search(rf"(?m)^{POINTER_KEY}\s*:", text) is not None)


def manifest_paths(root: Path) -> list[Path]:
    root = Path(root)
    if root.is_file():
        return [root]
    return sorted(p for p in root.rglob("*")
                  if p.is_file() and p.suffix in _MANIFEST_SUFFIXES and _is_manifest(p))


# --- lint --------------------------------------------------------------------

@dataclass(frozen=True)
class Finding:
    path: Path
    line: int | None
    kind: str
    message: str
    level: Literal["error", "warning"] = "error"

    def __str__(self) -> str:
        where = f"{self.path}:{self.line}" if self.line else str(self.path)
        return f"{where}: {self.level}: [{self.kind or '?'}] {self.message}"


@dataclass(frozen=True)
class LintResult:
    specs: list[CapabilitySpec]
    findings: list[Finding]

    @property
    def errors(self) -> list[Finding]:
        return [f for f in self.findings if f.level == "error"]

    @property
    def ok(self) -> bool:
        return not self.errors


def lint(path: Path) -> LintResult:
    """Validate a manifest file or every manifest under a directory.

    Errors: unparseable or invalid manifests, the crossover rule, duplicate
    (kind, name) pairs, a missing path. Warnings: runs_on harnesses with no
    known adapter. Catalog-wide resolution of references is not done here.
    """
    path = Path(path)
    if not path.exists():
        return LintResult([], [Finding(path, None, "", "no such file or directory")])
    specs: list[CapabilitySpec] = []
    findings: list[Finding] = []
    seen: dict[tuple[str, str], Path] = {}
    for p in manifest_paths(path):
        try:
            spec = load_manifest(p)
        except ManifestError as exc:
            findings.append(Finding(exc.path, exc.line, exc.kind, exc.message))
            continue
        key = (spec.kind, spec.name)
        if key in seen:
            findings.append(Finding(p, None, spec.kind, f"duplicate {spec.kind} {spec.name!r} (also {seen[key]})"))
            continue
        seen[key] = p
        specs.append(spec)
        for h in spec.unknown_harnesses():
            findings.append(Finding(p, None, spec.kind, f"runs_on {h!r}: no adapter for this harness "
                                                        f"(known: {', '.join(HARNESSES)})", "warning"))
    return LintResult(specs, findings)


def main(path: str | Path, out=None) -> int:
    """`agentflow capabilities lint <path>`: print findings, exit 1 on any error."""
    out = out or sys.stdout
    result = lint(Path(path))
    for f in result.findings:
        print(f, file=out)
    kinds = sorted({s.kind for s in result.specs})
    print(f"{len(result.specs)} valid manifest(s) ({', '.join(kinds) or 'none'}), "
          f"{len(result.errors)} error(s), {len(result.findings) - len(result.errors)} warning(s)", file=out)
    return 0 if result.ok else 1
