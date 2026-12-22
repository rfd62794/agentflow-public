"""Join the pieces into one `Desk`. Pure apart from the seams it is handed."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import decisions as decisions_mod
from . import harness as harness_mod
from . import index as index_mod
from . import queue_facts, repo_facts
from .model import Desk, Finding, Harness, RepoEntry

DECISIONS_REL = Path("docs") / "work_desk" / "decisions.toml"
WORKERS = 8


def _config(settings) -> tuple[dict, list[Finding]]:
    raw = getattr(settings, "work_desk", None) or {}
    cfg, findings = dict(repo_facts.DEFAULTS), []
    for key, default in repo_facts.DEFAULTS.items():
        if key in raw:
            if isinstance(raw[key], int) and not isinstance(raw[key], bool) and raw[key] > 0:
                cfg[key] = raw[key]
            else:
                findings.append(Finding("config", "warn",
                                        f"[work_desk] {key} must be a positive integer; "
                                        f"using {default}"))
    for key in ("exclude", "hands_off"):
        val = raw.get(key, [])
        if isinstance(val, list) and all(isinstance(v, str) for v in val):
            cfg[key] = list(val)
        else:
            cfg[key] = []
            findings.append(Finding("config", "warn",
                                    f"[work_desk] {key} must be a list of repo names; ignored"))
    cfg["themes"] = raw.get("themes") if isinstance(raw.get("themes"), dict) else {}
    cfg["pr_remote"] = raw.get("pr_remote") if isinstance(raw.get("pr_remote"), str) else "origin"
    cfg["decisions_file"] = raw.get("decisions_file") \
        if isinstance(raw.get("decisions_file"), str) else None
    return cfg, findings


def _collect_one(path: Path, *, cfg, seams, now, network, hands_off, reason, purpose, theme,
                 rows) -> tuple[RepoEntry, list[str]]:
    entry = RepoEntry(name=path.name, theme=theme, purpose=purpose, hands_off=hands_off,
                      hands_off_reason=reason)
    notes: list[str] = []
    if not hands_off:
        entry.queue = queue_facts.build(rows, now=now, review_days=cfg["review_days"])
        entry.base_branch = entry.queue.base_branch
    try:
        repo_facts.local_facts(entry, path, seams.git, now)
        if network and not hands_off:
            notes += repo_facts.pr_facts(entry, path, seams.git, seams.gh, cfg["pr_limit"],
                                         cfg["pr_remote"])
        elif not hands_off:
            entry.prs_note = "not looked up (--no-network)"
    except Exception as exc:                                         # noqa: BLE001
        notes.append(f"{path.name}: {type(exc).__name__}: {exc}"[:200])
    entry.flags = repo_facts.derive_flags(entry, cfg)
    return entry, notes


def collect(settings, *, workspace, network: bool, seams, decisions_path=None,
            probes=None, harness: bool = True) -> Desk:
    workspace = Path(workspace)
    now = seams.now()
    cfg, findings = _config(settings)
    protected = {n.lower() for n in getattr(settings, "protected", ())}
    hands_off = protected | {n.lower() for n in cfg["hands_off"]}
    excluded = ({n.lower() for n in getattr(settings, "exclude_repos", ())}
                | {n.lower() for n in cfg["exclude"]}) - hands_off

    index = index_mod.parse_repos_md(seams.read_text(workspace / "Agents" / "REPOS.md"))
    board_file = getattr(settings, "board_file", None)
    try:
        board = index_mod.board_themes(seams.read_text(board_file)) if board_file else {}
    except ValueError as exc:
        board = {}
        findings.append(Finding("config", "warn", str(exc)))

    paths = list(seams.discover(workspace))
    skipped = [{"name": p.name, "reason": "excluded (personal or off-limits on this install)"}
               for p in paths if p.name.lower() in excluded]
    paths = [p for p in paths if p.name.lower() not in excluded]

    by_repo: dict[str, list] = {}
    if any(p.name.lower() not in hands_off for p in paths):
        try:
            by_repo = {k.lower(): v for k, v in queue_facts.group_rows(seams.scan(workspace)).items()}
        except Exception as exc:                                     # noqa: BLE001
            findings.append(Finding("queue", "warn",
                                    f"queue scan failed ({type(exc).__name__}); counts omitted"))

    def one(path: Path):
        off = path.name.lower() in hands_off
        reason = ("protected repo: local git state only" if path.name.lower() in protected
                  else "hands off ([work_desk] hands_off): local git state only") if off else ""
        return _collect_one(
            path, cfg=cfg, seams=seams, now=now, network=network, hands_off=off, reason=reason,
            purpose=index_mod.purpose_for(path.name, path, index,
                                          (lambda _p: None) if off else seams.read_text),
            theme=index_mod.theme_for(path.name, board=board, config_map=cfg["themes"],
                                      index=index),
            rows=by_repo.get(path.name.lower(), []))

    repos: list[RepoEntry] = []
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for entry, notes in pool.map(one, paths):
            repos.append(entry)
            findings += [Finding(entry.name, "warn", n) for n in notes]
    if not paths:
        findings.append(Finding("workspace", "warn", f"no repos found under {workspace}"))

    dpath = Path(decisions_path) if decisions_path else (
        Path(cfg["decisions_file"]) if cfg["decisions_file"] else _default_decisions())
    decisions, dfind = decisions_mod.parse(seams.read_text(dpath))
    findings += dfind

    hz = harness_mod.build(settings, repos, seams.read_text, probes) if harness \
        else Harness()
    findings += hz.findings
    hz.findings = []
    return Desk(generated_at=now.isoformat(timespec="seconds"), workspace=str(workspace),
                network=network, repos=repos, decisions=decisions, harness=hz,
                findings=findings, skipped=skipped)


def _default_decisions() -> Path:
    from agentflow_loop.config import REPO_ROOT
    return REPO_ROOT / DECISIONS_REL
