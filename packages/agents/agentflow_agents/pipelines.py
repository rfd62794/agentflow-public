"""Pipelines: a workflow written down as ordered steps, each an agent type (or a person).

docs/directives/Pipeline_Spec_Directive.md (agent-types spec, 2026-09-24). The directive
lifecycle, the overseer beat, a dead run, the merge sweep and the specialist lane were each
implicit in code; as `kind: pipeline` manifests they can be read, checked and reused, and
"builder is not checker" becomes a rule a pipeline cannot load without.

Phase 1 describes only: `agentflow pipeline show <name>` renders one in plain language and
`agentflow pipeline check [name]` applies the rules. Nothing here runs a step - the queue stays
the state machine (phase 2 drives a pipeline through child directives).

The rules, applied at check time against the catalog:
  1. every step's type is an agent type in the catalog that composes (prompt, model, tools),
     and its persona, when named, exists;
  2. a step that `checks:` another is a different type, a different persona when both name
     one, and comes after it; a checker that is not a deterministic command is a warning;
  3. `takes:` is the output contract of the nearest agent step before it;
  4. `on_fail: back:<id>` names an earlier step; gates are the existing ones (the schema).
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

from agentflow_agents import catalog as catalog_mod
from agentflow_agents import specs

NO_PERSONA = "none"


@dataclass(frozen=True)
class Problem:
    pipeline: str
    step: str
    message: str
    warning: bool = False

    def __str__(self) -> str:
        level = "warning" if self.warning else "error"
        return f"{self.pipeline}/{self.step}: {level}: {self.message}"


def check(pipe: specs.PipelineSpec, cat: catalog_mod.Catalog) -> list[Problem]:
    out: list[Problem] = []
    by_id = {s.id: (i, s) for i, s in enumerate(pipe.steps)}
    types: dict[str, specs.AgentSpec] = {}

    def err(step, msg, warning=False):
        out.append(Problem(pipe.name, step.id, msg, warning))

    for i, step in enumerate(pipe.steps):
        if step.type:
            entry = cat.canonical("agent", step.type)
            if entry is None:
                err(step, f"no agent type {step.type!r} in the catalog")
            else:
                types[step.id] = entry.spec
                got = catalog_mod.resolve(entry.spec, cat)
                for miss in got.missing:
                    err(step, f"{step.type} does not compose: {miss}")
        if step.persona and step.persona != NO_PERSONA and \
                cat.canonical("persona", step.persona) is None:
            err(step, f"no persona {step.persona!r} in the catalog")
        if step.checks:
            target = by_id.get(step.checks)
            if target is None:
                err(step, f"checks {step.checks!r}, which is not a step here")
            else:
                j, checked = target
                if j >= i:
                    err(step, f"checks {checked.id!r}, which comes after it")
                if step.type and step.type == checked.type:
                    err(step, f"builder is not checker: {step.id} checks {checked.id} with the "
                              f"same type {step.type!r}")
                if step.persona and step.persona != NO_PERSONA and \
                        step.persona == checked.persona:
                    err(step, f"builder is not checker: {step.id} checks {checked.id} as the "
                              f"same persona {step.persona!r}")
                mine = types.get(step.id)
                if mine is not None and mine.model != "deterministic":
                    err(step, f"checker {step.type!r} is a model, not a command - a "
                              "deterministic check is preferred", warning=True)
        if step.takes:
            before = [s for s in pipe.steps[:i] if s.type]
            prev = types.get(before[-1].id) if before else None
            if prev is None:
                err(step, f"takes {step.takes!r} but no agent step before it produces anything")
            elif prev.output != step.takes:
                err(step, f"takes {step.takes!r} but {before[-1].id} ({prev.name}) hands back "
                          f"{prev.output or 'nothing declared'!r}")
        if step.on_fail.startswith("back:"):
            target = by_id.get(step.on_fail[5:])
            if target is None or target[0] >= i:
                err(step, f"on_fail {step.on_fail!r} must name an earlier step")
    return out


def render(pipe: specs.PipelineSpec, cat: catalog_mod.Catalog) -> str:
    """One pipeline in plain language, a line per step."""
    lines = [f"{pipe.name}: {pipe.description}"]
    for n, step in enumerate(pipe.steps, 1):
        if step.human:
            who = "a person"
        else:
            entry = cat.canonical("agent", step.type)
            lane = entry.spec.model if entry else "?"
            gives = entry.spec.output if entry and entry.spec.output else "-"
            who = f"{step.type} ({lane}, hands back {gives})"
        if step.persona and step.persona != NO_PERSONA:
            who += f" as {step.persona}"
        parts = [f"  {n}. {step.id}: {who}"]
        if step.gate:
            parts.append(f"waits for {step.gate}")
        if step.checks:
            parts.append(f"checks {step.checks}")
        if step.takes:
            parts.append(f"takes {step.takes}")
        if step.on_fail:
            parts.append("on failure " + ("holds" if step.on_fail == "hold"
                                          else f"goes back to {step.on_fail[5:]}"))
        if step.on_flag:
            parts.append("a FLAG holds")
        lines.append("; ".join(parts) + (f"  - {step.note}" if step.note else ""))
    return "\n".join(lines)


def pipelines(cat: catalog_mod.Catalog) -> list[specs.PipelineSpec]:
    return sorted((e.spec for e in cat.entries if e.spec.kind == "pipeline"),
                  key=lambda p: p.name)


def main(args, cat: catalog_mod.Catalog | None = None, out=sys.stdout) -> int:
    cat = cat or catalog_mod.scan(catalog_mod.default_roots(None, Path(args.project), None))
    pipes = pipelines(cat)
    if args.name:
        pipes = [p for p in pipes if p.name == args.name]
        if not pipes:
            print(f"no pipeline {args.name!r}; known: "
                  + (", ".join(p.name for p in pipelines(cat)) or "none"), file=out)
            return 1
    if args.pipeline_cmd == "show":
        print("\n\n".join(render(p, cat) for p in pipes) or "no pipelines", file=out)
        return 0
    problems = [pr for p in pipes for pr in check(p, cat)]
    for pr in problems:
        print(str(pr), file=out)
    errors = [pr for pr in problems if not pr.warning]
    print(f"{len(pipes)} pipeline(s), {len(errors)} error(s), "
          f"{len(problems) - len(errors)} warning(s)", file=out)
    return 1 if errors else 0
