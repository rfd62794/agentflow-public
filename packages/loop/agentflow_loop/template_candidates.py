"""Template candidates: the directive template + dispatch prompt as gated artifacts.

Template_Regression_Candidates_Directive.md (Robert, 2026-10-10: "train the
harness, not the model"). The directive template, the dispatch prompt, the
sandbox allowlist and the restart prompt are the model<->repo interface
SWE-agent proved matters - and they are edited by hand on a hunch. This
module makes a template change a CANDIDATE: pinned under
`<state_dir>/template-candidates/<name>/`, run as an eval config
`template:<name>` on the regression suite, and compared against `template:live`
by eval_stats' paired gate before a human promotes it by copying it over the
live file.

- `Candidate(name, template_path, prompt_path | None, variant_path | None,
  note, gated_under)` - `template_path` stands in for
  `docs/templates/directive.template.md`; `prompt_path` stands in for the
  eval dispatch preamble (eval_run's PREAMBLE/ROLE_PREAMBLE), None meaning
  the stock preamble; `variant_path` is a prompt-contract variant
  (`docs/prompts/variants/<lane>.md` - see docs/prompts/CONTRACT.md).
- `register(state_dir, candidate)` pins a copy under
  `<state_dir>/template-candidates/<name>/` so a later `eval run` uses those
  exact files even if the source files move on - the pin is the audit trail.
  A candidate records the model config it was gated under (`gated_under:
  <agent:model>`, scaffold parity); a note asking for promotion without one is
  refused - a promotion that cannot name its model is the DSPy transfer trap
  waiting silently. A variant is bound harder: its filename's lane must equal
  the lane gated_under encodes - a variant gated under one lane and shipped
  to another is the transfer trap exactly.
- `resolve(state_dir, name)` reads the pin back; `config_for(candidate)` names
  the eval config `template:<name>` the runner resolves (eval_run). The name
  `live` resolves to the live repo file when no live pin exists, so the
  baseline never needs a registration to exist - only to be gated.
- `Resolved.pin` digests the pin's template text, prompt text, variant text
  and gated_under: it is the resume/gate key eval_run records on every
  template trial, so a re-registered candidate (edited text, variant included)
  or a live baseline re-pinned under a different model is a different
  measurement - never resumed against or gated against trials the old pin
  produced.
- `suggest(deaths, judge_rows, human_signal, *, k=3)` is the only generator
  this phase: it lists the template sections most often named in the last 30
  days of scope-crept judge verdicts and two-strike deaths, with counts - a
  list for Robert to edit from, never a rewrite (no model call here).
  `suggest --tools` (`suggest_tools`) is the same report for the other fixed
  surface: the MCP tools ranked by the last 30 days' refused calls naming
  them - which docstrings to edit, never an edit itself. The suggest half
  lives in `template_suggest.py` (the 600-line architecture ratchet is
  shrink-only); its names are re-exported here so `tc.suggest`,
  `tc.suggest_tools`, `tc._row_dt` and `tc._tool_docs` keep resolving.

`binding_flags` is the daily report's half of the model binding: a pin gated
under one model while the last week of dispatches ran another is the same
transfer trap made visible.
"""

from __future__ import annotations

import hashlib
import re
import tomllib
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from agentflow_loop.template_suggest import (
    _row_dt, _tool_docs, suggest, suggest_tools)

CANDIDATES_DIR = "template-candidates"
LIVE = "live"
LIVE_TEMPLATE = Path("docs") / "templates" / "directive.template.md"
WINDOW_DAYS = 30
_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*")


class CandidateError(Exception):
    """Register/resolve refused before anything was written or run."""


@dataclass(frozen=True)
class Candidate:
    """A template change offered for gating: the files to pin, and the model
    config it was (or will be) gated under."""
    name: str
    template_path: Path
    prompt_path: Path | None = None
    note: str = ""
    gated_under: str | None = None       # "<agent:model[:type[:persona]]>"
    # docs/prompts/variants/<lane>.md - last, so positional callers keep
    # (name, template, prompt, note, ...) working.
    variant_path: Path | None = None


@dataclass(frozen=True)
class Resolved:
    """What a `template:<name>` eval config resolves to for one trial's
    dispatch: the pinned template text written into the trial checkout at
    `template_relpath`, the pinned prompt used as that trial's dispatch
    preamble (None = the stock preamble), the pinned prompt-contract variant
    (None = the default rules body), the gated_under config it runs under."""
    name: str
    gated_under: str | None
    template_text: str
    prompt_text: str | None
    template_relpath: str
    registered: bool
    variant_text: str | None = None

    @property
    def pin(self) -> str:
        """The resume/gate key a template trial records: a digest of the
        pin's template text, prompt text, variant text and gated_under. A
        re-registered candidate (edited text, variant included) or the live
        baseline re-pinned under a different model digests differently, so
        eval_run's resume and the paired gate never count or compare trials
        the old pin produced (send-back 2026-10-11: a resume keyed on the
        config name alone reuses a baseline measured under a different
        model). variant_text joins the payload only when the pin actually
        carries one - an `or ""` slot would digest every no-variant resolve
        differently from the pins recorded before variants existed, moving
        the resume key out from under every standing trial."""
        fields = [self.gated_under or "", self.template_text,
                  self.prompt_text or ""]
        if self.variant_text:
            fields.append(self.variant_text)
        payload = "\x00".join(fields)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def candidates_dir(state_dir) -> Path:
    return Path(state_dir) / CANDIDATES_DIR


def config_for(candidate: Candidate) -> str:
    """The eval config name the runner resolves: `template:<name>`."""
    return f"template:{candidate.name}"


def live_template_path() -> Path:
    from agentflow_loop.config import REPO_ROOT
    return Path(REPO_ROOT) / LIVE_TEMPLATE


def _check_name(name: str) -> str:
    name = str(name or "").strip().lower()
    if not _NAME_RE.fullmatch(name):
        raise CandidateError(f"candidate name {name!r}: use [a-z0-9-] "
                             "(e.g. 'sandbox-needs-tighter')")
    return name


def load_meta(candidate_dir) -> dict | None:
    """candidate.toml's parsed fields, or None when unreadable/missing."""
    try:
        with open(Path(candidate_dir) / "candidate.toml", "rb") as fh:
            data = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _q(value: str) -> str:
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _variant_lane(gated_under: str) -> str | None:
    """The prompt-variant lane a `gated_under` config binds to: the claude
    lane name a `Model` row spells for claude configs, `free`/`antigravity`
    for the wrapper lanes, the model slug otherwise; the bare agent name
    when the config names no model. Matches the key service._dispatch hands
    prompt_contract.assemble."""
    from agentflow_loop import eval_run
    cfg = eval_run.Config.parse(gated_under)
    agent = str(cfg.agent or "")
    if agent.startswith("claude"):
        if not cfg.model:
            return None
        from directive_queue_mcp import config as qconfig
        return qconfig.claude_lane_for(cfg.model) or cfg.model
    if agent.startswith("aider") or agent.startswith("free"):
        return "free"
    if agent.startswith("antigravity"):
        return "antigravity"
    return cfg.model or agent


def _check_variant(name: str, variant_path: Path, gated_under: str | None) -> str:
    """The variant's text once it passes the same checks dispatch applies -
    a variant is never pinned under a lane its gated_under does not encode
    (promoted anywhere else it runs ungated, the transfer trap verbatim),
    and never pinned at all when prompt_contract would refuse it at
    assemble time: over the byte cap, undecodable as UTF-8, empty, or
    missing an invariant. A pin that could never run is a candidate nobody
    can gate."""
    if not gated_under:
        raise CandidateError(
            f"candidate {name!r}: a variant needs gated_under - the model "
            "config it was gated under (register --under <agent:model>)")
    try:
        lane = _variant_lane(gated_under)
    except Exception as exc:
        raise CandidateError(f"candidate {name!r}: bad gated_under "
                             f"{gated_under!r}: {exc}")
    file_lane = Path(variant_path).stem
    if not lane or file_lane != lane:
        raise CandidateError(
            f"candidate {name!r}: variant {variant_path} is for lane "
            f"{file_lane!r} but gated_under {gated_under!r} binds lane "
            f"{(lane or '?')!r} - a variant is gated under the lane it is for")
    from directive_queue_mcp import prompt_contract
    path = Path(variant_path)
    try:
        if path.stat().st_size > prompt_contract.MAX_VARIANT_BYTES:
            raise CandidateError(
                f"candidate {name!r}: variant {path} is over the "
                f"{prompt_contract.MAX_VARIANT_BYTES}-byte cap - a file "
                "that size was never a prompt body")
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CandidateError(f"cannot read variant {variant_path}: {exc}")
    except UnicodeDecodeError as exc:
        raise CandidateError(
            f"candidate {name!r}: variant {variant_path} is not UTF-8 "
            f"({exc}) - a prompt body is text")
    if not text.strip():
        raise CandidateError(
            f"candidate {name!r}: variant {variant_path} is empty - "
            "a prompt body it is not")
    try:
        prompt_contract._check_invariants(text, path)
    except prompt_contract.PromptContractError as exc:
        raise CandidateError(f"candidate {name!r}: {exc}")
    return text


def register(state_dir, candidate: Candidate) -> Path:
    """Pin the candidate under <state_dir>/template-candidates/<name>/: copies
    of its template (and prompt/variant, when given) plus a candidate.toml
    recording the note and the gated_under model binding. Refuses a promotion
    note without a gated_under - a candidate promoted with no recorded model
    is a comparison nobody can rerun - and a variant whose lane its
    gated_under does not encode or that prompt_contract would refuse at
    dispatch (empty, non-UTF-8, over the byte cap, missing an invariant)."""
    name = _check_name(candidate.name)
    if "promot" in str(candidate.note or "").lower() and not candidate.gated_under:
        raise CandidateError(
            f"candidate {name!r}: a promotion note needs gated_under - the "
            "model config it was gated under (register --under <agent:model>)")
    template_path = Path(candidate.template_path)
    try:
        template_text = template_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CandidateError(f"cannot read template {template_path}: {exc}")
    prompt_text = None
    if candidate.prompt_path is not None:
        try:
            prompt_text = Path(candidate.prompt_path).read_text(encoding="utf-8")
        except OSError as exc:
            raise CandidateError(f"cannot read prompt {candidate.prompt_path}: {exc}")
    variant_text = None
    if candidate.variant_path is not None:
        variant_text = _check_variant(name, candidate.variant_path,
                                      candidate.gated_under)
    dest = candidates_dir(state_dir) / name
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "template.md").write_text(template_text, encoding="utf-8", newline="\n")
    if prompt_text is not None:
        (dest / "prompt.md").write_text(prompt_text, encoding="utf-8", newline="\n")
    else:
        (dest / "prompt.md").unlink(missing_ok=True)   # a re-register without
        # --prompt drops the old pin's prompt instead of silently keeping it
    if variant_text is not None:
        (dest / "variant.md").write_text(variant_text, encoding="utf-8", newline="\n")
    else:
        (dest / "variant.md").unlink(missing_ok=True)  # a re-register without
        # --variant drops the old pin's variant instead of silently keeping it
    meta = [
        f"name = {_q(name)}",
        f"note = {_q(candidate.note or '')}",
        f"gated_under = {_q(candidate.gated_under or '')}",
        f"template_relpath = {_q(LIVE_TEMPLATE.as_posix())}",
        f"registered_at = {_q(datetime.now().astimezone().isoformat(timespec='seconds'))}",
        f"source_template = {_q(template_path)}",
    ]
    if candidate.prompt_path is not None:
        meta.append(f"source_prompt = {_q(candidate.prompt_path)}")
    if candidate.variant_path is not None:
        meta.append(f"source_variant = {_q(candidate.variant_path)}")
        meta.append(f"variant_lane = {_q(_variant_lane(candidate.gated_under))}")
    (dest / "candidate.toml").write_text("\n".join(meta) + "\n",
                                       encoding="utf-8", newline="\n")
    return dest


def resolve(state_dir, name: str) -> Resolved:
    """The pinned files for `template:<name>`. `live` reads the repo's live
    template when no live pin was ever registered; any other unregistered
    name is a CandidateError, never a silent fall-through to live."""
    name = _check_name(name)
    dest = candidates_dir(state_dir) / name
    meta = load_meta(dest)
    if meta is not None:
        try:
            template_text = (dest / "template.md").read_text(encoding="utf-8")
        except OSError as exc:
            raise CandidateError(f"candidate {name!r} has no readable "
                                 f"template.md under {dest}: {exc}")
        try:
            prompt_text = (dest / "prompt.md").read_text(encoding="utf-8")
        except OSError:
            prompt_text = None
        try:
            variant_text = (dest / "variant.md").read_text(encoding="utf-8")
        except OSError:
            variant_text = None
        return Resolved(name=name, gated_under=meta.get("gated_under") or None,
                        template_text=template_text, prompt_text=prompt_text,
                        template_relpath=meta.get("template_relpath")
                        or LIVE_TEMPLATE.as_posix(),
                        registered=True, variant_text=variant_text)
    if name != LIVE:
        raise CandidateError(
            f"no template candidate {name!r} under {candidates_dir(state_dir)} - "
            f"register it first (`eval template register {name} <template.md>`)")
    try:
        template_text = live_template_path().read_text(encoding="utf-8")
    except OSError as exc:
        raise CandidateError(f"cannot read the live template "
                             f"{live_template_path()}: {exc}")
    return Resolved(name=LIVE, gated_under=None, template_text=template_text,
                    prompt_text=None, template_relpath=LIVE_TEMPLATE.as_posix(),
                    registered=False)


def _state_dir() -> Path:
    from agentflow_loop import eval_run
    return eval_run._state_dir()


# ---- the model binding, made visible ----------------------------------------


def _bound(gated_under) -> tuple[str, str | None]:
    """gated_under -> (agent, model) through eval_run's Config parse: a
    `:type:persona` tail is metadata, not a different model, and a binding
    that names no model reports model=None instead of a fabricated name
    (send-back 2026-10-11: comparing the raw string against 'agent:model'
    drift-flagged every persona-carrying pin and every missing model)."""
    from agentflow_loop import eval_run
    try:
        cfg = eval_run.Config.parse(str(gated_under))
    except eval_run.RunError:
        return "", None
    return cfg.agent, cfg.model


def binding_flags(state_dir, dispatch_rows, *, days: int = 7, now=None) -> list[str]:
    """One warning per registered pin whose gated_under model binding is not
    what the last `days` days of dispatches actually ran - the DSPy transfer
    trap (a prompt optimised for one model does not transfer) made visible
    instead of silent, for the live pin and every candidate, not just `live`.

    `dispatch_rows` are silver-shaped dicts (agent/model/started). A row that
    records no model proves nothing either way, so it is skipped rather than
    voted into a fabricated `default` config; and a binding that names no
    model is a wildcard - it can only drift-flag when the agent itself
    differs. A flag fires only on a provable mismatch."""
    pins = []
    for meta_path in sorted(candidates_dir(state_dir).glob("*/candidate.toml")):
        meta = load_meta(meta_path.parent)
        if meta and meta.get("gated_under"):
            pins.append((meta_path.parent.name, str(meta["gated_under"])))
    if not pins:
        return []
    now = (now or datetime.now()).replace(tzinfo=None)
    cutoff = now - timedelta(days=days)
    configs = Counter(
        (str(r.get("agent") or ""), str(r.get("model") or ""))
        for r in dispatch_rows
        if r.get("agent") and r.get("model")
        and (_row_dt(r) is None or _row_dt(r) >= cutoff))
    if not configs:
        return []
    actual, n = configs.most_common(1)[0]
    out = []
    for name, gated_under in pins:
        agent, model = _bound(gated_under)
        if agent == actual[0] and (model is None or model == actual[1]):
            continue
        label = "the live template" if name == LIVE else f"candidate {name!r}"
        out.append(f"template binding drift: {label} was gated under "
                   f"{gated_under} but the last {days}d of dispatches ran "
                   f"{actual[0]}:{actual[1]} ({n} of {sum(configs.values())}) "
                   "- prompts optimised for one model do not transfer; "
                   "re-gate before trusting the pass@1")
    return out


# ---- the three `eval template` verbs -----------------------------------------


def main_register(args) -> int:
    from agentflow_loop import eval_run
    try:
        if getattr(args, "under", None):
            eval_run.Config.parse(args.under)          # shape check before writing
        dest = register(_state_dir(), Candidate(
            name=args.name, template_path=Path(args.path),
            prompt_path=Path(args.prompt) if getattr(args, "prompt", None) else None,
            variant_path=Path(args.variant) if getattr(args, "variant", None) else None,
            note=getattr(args, "note", "") or "",
            gated_under=getattr(args, "under", None)))
    except (CandidateError, eval_run.RunError) as exc:
        print(f"eval template register refused: {exc}")
        return 1
    print(f"registered {args.name} under {dest} - eval config "
          f"template:{args.name}; gate it with `eval template gate {args.name}`")
    return 0


def _main_suggest_tools(args) -> int:
    """`eval template suggest --tools`: the refusal ledger's per-tool ranking
    for the docstring surface - a report, like suggest's section list."""
    from agentflow_loop import eval_run, refusals
    path = Path(args.refusals) if getattr(args, "refusals", None) \
        else refusals.ledger_path()
    try:
        rows = eval_run.read_ledger(path)
    except eval_run.RunError as exc:
        print(f"eval template suggest --tools: {exc}")
        return 1
    ranked = suggest_tools(rows, tools=_tool_docs())
    if not ranked:
        print(f"no refused call named a tool in the last {WINDOW_DAYS} days "
              "- the docstring surface has no ranked edits to make")
        return 0
    print(f"MCP tools ranked by refused calls naming them (last {WINDOW_DAYS} "
          "days of refused_calls.jsonl) - docstrings to hand-edit and gate; "
          "suggest never rewrites:")
    for row in ranked:
        print(f"{row['tool']}: {row['count']}"
              + (f"  - {row['doc']}" if row["doc"] else ""))
    return 0


def main_suggest(args) -> int:
    from agentflow_loop import eval_run, ledgers
    if getattr(args, "tools", False):
        return _main_suggest_tools(args)
    state_dir = _state_dir()
    try:
        deaths, _bad = ledgers.read(state_dir, "dispatch_logs/death_events")
    except Exception:                                                  # noqa: BLE001
        deaths = []
    judge_rows = eval_run.read_ledger(Path(state_dir) / "evals" / "judge.jsonl")
    # The human signal: silver rows Robert sent back (accepted is False) -
    # their free-text fields are where a section gets named.
    silver_rows = eval_run.read_ledger(Path(state_dir) / "evals" / "silver.jsonl")
    human = [r for r in silver_rows if r.get("accepted") is False]
    rows = suggest(deaths, judge_rows, human, k=int(getattr(args, "k", 3) or 3))
    if not rows:
        print("no template section was named in the last 30 days of "
              "scope-crept judge verdicts or two-strike deaths")
        return 0
    print(f"template sections most often named in the last {WINDOW_DAYS} days "
          "of crept judge verdicts and two-strike deaths (edit candidates "
          "from this list; suggest never rewrites):")
    for row in rows:
        print(f"## {row['section']}: {row['count']} "
              f"(deaths {row['deaths']}, judge {row['judge']}, human {row['human']})")
    return 0


def _ensure_live_pin(state_dir, gated_under: str, say=print) -> None:
    """The baseline for a template gate: a pin named `live` holding the
    current live template under the same gated_under the candidate carries.
    (Re)pinned when absent or bound to a different model - a paired gate under
    two models would measure the model, not the template. A re-pin digests to
    a different `pin`, so trials the old baseline produced can no longer count
    toward k or feed the paired compare."""
    meta = load_meta(candidates_dir(state_dir) / LIVE)
    if meta and meta.get("gated_under") == gated_under:
        return
    register(state_dir, Candidate(
        name=LIVE, template_path=live_template_path(),
        note="live baseline pinned by eval template gate",
        gated_under=gated_under))
    say(f"pinned baseline template:live under {gated_under}")


def main_gate(args) -> int:
    """`eval template gate <name>`: run the regression suite under the
    existing eval budget for template:live and template:<name>, then the
    paired gate - `eval gate --baseline template:live --candidate
    template:<name>` - and print the paired result. Read-only on the live
    template: trials run on pins under state_dir, the repo file is never
    written. Only trials recorded under the CURRENT pins count - the gate
    never compares a baseline measured under a different model or a
    candidate pin that has since been edited."""
    from agentflow_loop import eval_run, eval_stats, scorecard
    from agentflow_loop.config import REPO_ROOT
    from directive_queue_mcp import config as qconfig
    state_dir = _state_dir()
    meta = load_meta(candidates_dir(state_dir) / args.name)
    if meta is None:
        print(f"eval template gate: no candidate {args.name!r} registered - "
              f"`eval template register {args.name} <template.md> --under "
              "<agent:model>` first")
        return 1
    if not meta.get("gated_under"):
        print(f"eval template gate: candidate {args.name!r} has no gated_under "
              "model binding - re-register it with --under <agent:model>")
        return 1
    try:
        _ensure_live_pin(state_dir, str(meta["gated_under"]))
        s = eval_run._settings()
        tasks_dir = Path(args.tasks) if args.tasks \
            else Path(REPO_ROOT) / "docs" / "evals" / "tasks"
        tasks = eval_run.select(tasks_dir, (), getattr(args, "suite", None) or "regression")
        if not tasks:
            raise eval_run.RunError("no regression tasks selected")
        root = scorecard.workspace(getattr(args, "workspace", None))
        repos = {t["repo"]: root / t["repo"] for t in tasks
                 if t["repo"] and (root / t["repo"]).is_dir()}
        repos.setdefault("", Path(REPO_ROOT))
        protected = sorted({t["repo"] for t in tasks} & set(qconfig.PROTECTED_REPOS))
        if protected:
            raise eval_run.RunError(f"protected repo(s) {protected}: never run")
        out_dir = Path(args.out) if args.out else state_dir / "evals"
        allowance = eval_run.Allowance.from_budget(
            eval_run._ceilings(s), share=eval_run.eval_share(s))
        baseline, candidate = "template:live", f"template:{args.name}"
        for config_name in (baseline, candidate):
            eval_run.run(tasks, eval_run.Config.parse(config_name),
                         k=int(getattr(args, "k", 3) or 3),
                         max_credits=getattr(args, "max_credits", None),
                         repos=repos, out_dir=out_dir,
                         timeout_minutes=float(getattr(args, "timeout", 60.0) or 60.0),
                         allowance=allowance, state_dir=state_dir)
        # The paired gate reads only trials recorded under the current pins -
        # a re-pinned baseline or a re-registered candidate cannot compare
        # against (or resume from) trials the old pin produced.
        pins = {baseline: resolve(state_dir, LIVE).pin,
                candidate: resolve(state_dir, args.name).pin}
        records = [r for r in eval_stats.load(Path(out_dir) / eval_run.EVALS_FILE)
                   if r.get("config") in pins
                   and r.get("pin") == pins[r["config"]]]
        ok, reasons = eval_stats.gate(records, baseline, candidate)
        cmp = eval_stats.paired(records, baseline, candidate)
        if cmp["tasks"]:
            print(f"{candidate} vs {baseline}: {cmp['mean_diff']:+.0%} over "
                  f"{cmp['tasks']} tasks (95% CI {cmp['ci95'][0]:+.0%} to "
                  f"{cmp['ci95'][1]:+.0%})")
        print("gate: PASS" if ok else "gate: FAIL - " + "; ".join(reasons))
        return 0 if ok else 1
    except (eval_run.RunError, CandidateError) as exc:
        print(f"eval template gate refused: {exc}")
        return 1


def main(args) -> int:
    verb = getattr(args, "template_cmd", None)
    if verb == "register":
        return main_register(args)
    if verb == "suggest":
        return main_suggest(args)
    if verb == "gate":
        return main_gate(args)
    print("usage: agentflow eval template <suggest|register|gate>")
    return 2
