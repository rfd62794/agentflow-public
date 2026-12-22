import os
from pathlib import Path

# The install-isolation scrub lives in directive_queue_mcp.testing so every
# package's own conftest can pull the same two fixtures - the root conftest is
# outside confcutdir whenever a package dir becomes the pytest rootdir, so the
# guards must load from the package side. Imported here too so any root-level
# collection keeps the identical semantics.
from directive_queue_mcp.testing import (  # noqa: F401 - fixtures
    _background_helper_guard,
    _helper_leak_detector,
    _no_install_config,
    _no_live_fastpath_peers,
    helper_launches,
    pytest_sessionfinish,
    pytest_sessionstart,
    pytest_terminal_summary,
    pytest_testnodedown,
)
from directive_queue_mcp import testing_guard


def _scratch_checkout(raw) -> Path | None:
    """The checkout a temp path sits under when it routes through .devin-scratch.

    A dispatched run's TMP/TEMP/TMPDIR (and PYTEST_ADDOPTS --basetemp) point at
    <worktree>/.devin-scratch - the only tree the sandbox grants a run. Accepts
    both `C:\\Github\\...` and the git-bash `/c/Github/...` spelling."""
    parts = [p for p in str(raw).replace("\\", "/").split("/") if p]
    lowered = [p.lower() for p in parts]
    if ".devin-scratch" not in lowered:
        return None
    head = parts[:lowered.index(".devin-scratch")]
    if not head:
        return None
    if str(raw).startswith("/") and len(head[0]) == 1:
        head[0] = head[0].upper() + ":"                # /c/Github -> C:/Github
    return Path("/".join(head))


def pytest_load_initial_conftests(early_config, parser, args):
    """Move pytest's basetemp out of the checkout when the environment pins it in.

    With tmp_path under <worktree>/.devin-scratch, every test that writes an
    agentflow.toml fails config.load's "state_dir lives outside the repo" guard
    and fixture git repos run past the Windows path limit. The session basetemp
    goes to a sibling scratch tree instead - the same throwaway role, just
    outside the repo. A no-op in a normal dev environment, where TMP already
    points elsewhere; a no-op too when the sibling cannot be created."""
    ns = early_config.known_args_namespace
    env = (getattr(ns, "basetemp", None), os.environ.get("TMP"),
           os.environ.get("TEMP"), os.environ.get("TMPDIR"))
    for raw in env:
        checkout = _scratch_checkout(raw)
        if checkout is None:
            continue
        base = checkout.parent / ".devin-scratch" / f"{checkout.name}-pytest"
        try:
            base.mkdir(parents=True, exist_ok=True)
        except OSError:
            return
        ns.basetemp = str(base)
        return


def _ensure_basetemp(config) -> None:
    """A dispatcher pins --basetemp (via PYTEST_ADDOPTS) at a run-scoped dir it
    creates up front - but a stale (pre-#302) or simply racing dispatcher hands the
    run a path nobody made, and pytest's lazy basetemp creation does not cover
    fixtures that mkdir a sibling of tmp_path before the first tmp request
    (the 2026-09-26 cleanroom dispatch: every test errored in setup). The run can
    fix this itself: create the pinned dir at configure time. Purely additive -
    an existing dir or no pinned basetemp changes nothing."""
    basetemp = getattr(config.option, "basetemp", None)
    if basetemp:
        Path(str(basetemp)).mkdir(parents=True, exist_ok=True)


def pytest_configure(config):
    _ensure_basetemp(config)
    testing_guard.register_markers(config)


# Public copy: tests that need the author's private deployment files (install
# identities, swarm keys, live directives) are listed in public_skips.txt and skipped.
_PUBLIC_SKIPS = Path(__file__).with_name("public_skips.txt")


def pytest_collection_modifyitems(config, items):
    if not _PUBLIC_SKIPS.is_file():
        return
    import pytest
    skip_ids = {ln.strip() for ln in _PUBLIC_SKIPS.read_text().splitlines() if ln.strip()}
    mark = pytest.mark.skip(reason="needs the author's private deployment files")
    for item in items:
        if item.nodeid in skip_ids:
            item.add_marker(mark)


def pytest_ignore_collect(collection_path, config):
    # Whole test modules that read private deployment files at import time.
    if not _PUBLIC_SKIPS.is_file():
        return None
    root = Path(__file__).parent
    mods = {ln.strip() for ln in _PUBLIC_SKIPS.read_text().splitlines()
            if ln.strip() and "::" not in ln}
    try:
        rel = collection_path.relative_to(root).as_posix()
    except ValueError:
        return None
    return True if rel in mods else None
