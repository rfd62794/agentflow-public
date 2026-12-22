# Installing AgentFlow

New to AgentFlow? Start with [QUICKSTART.md](QUICKSTART.md).
Robert's two-machine (Tower/laptop) install notes moved to [robert/INSTALL_ROBERT.md](robert/INSTALL_ROBERT.md).

The example config is split in two: `agentflow.example.toml` holds the sections
a fresh install needs (`[install]`, `[approvers]`, `[repos]`, `[accounts.*]`,
`[plugins]`, `[schedule]`, `[limits]` and the `[budget]` ceilings) — copy it to
`agentflow.toml` and fill in, or let `agentflow setup` write it. Every opt-in
section (pulse levels, mailbox, collective, chat adapters, verify recipes, the
rest of `[budget]`, and more) is documented in `agentflow.advanced.example.toml`;
copy a block into your `agentflow.toml` and uncomment it.

## Bringing the core up at boot

`agentflow core up` is the single command that brings the deterministic core up:
the `pulse --serve` supervisor, every lane enabled under `[core]`
(`janitor_lane`, `verify_lane`, `runner`, `watchdog`), and — when a layout is
chosen with `--layout` or `[core] layout` — the overseer deck windows. It is
idempotent: a second run attaches and starts nothing. `agentflow core status`
prints the read-only panel (`--json` for the document), and
`agentflow core stop` stops the lanes in reverse start order, then the runner,
then the supervisor — graceful first, never touching agent processes without
`--agents` or the watchdog without `--all`. `core up` with no flags needs no
overseer at all.

To bring the core up at boot before any logon, register the one at-startup
task (elevated shell):

```
uv run agentflow install-task core                    # AtStartup, needs elevation
uv run agentflow install-task core --logon-fallback   # AtLogOn, no elevation
uv run agentflow install-task core --dry-run          # print the registration, touch nothing
uv run agentflow install-task core --uninstall        # remove it
```

The task runs `agentflow core up --detach` two minutes after boot under an S4U
principal — no stored password, no interactive session. It supersedes
`AgentFlow Boot Overseer` only when explicitly migrated:
`--replace-boot-overseer` unregisters the older task in the same pass. Until
then both may stay registered — their work is idempotent and safe together.
Nothing runs until you register it; `agentflow doctor` reports the task as not
registered with this command as the remedy.

## Fixing slow Windows Defender scanning

On Windows, real-time scanning of worktrees, `.venv` dirs and the uv cache makes
every process spawn and `git` call slow. `agentflow doctor` has a `defender:`
row naming which hot paths (workspace/worktrees, uv cache, state dir) are not
under a Defender path exclusion; `agentflow doctor --av-bench` times the effect.

```
uv run agentflow defender fix            # dry run: an Add-MpPreference (and its Remove- undo) per missing path
uv run agentflow defender fix --apply    # y/N confirmation, then adds them; Windows UAC prompt if not admin
uv run agentflow defender fix --remove   # undo: removes only the paths this tool recorded adding
```

`--apply` and `--remove` change Defender, so they refuse to run when
`AGENTFLOW_DISPATCHED` is set or stdin/stdout is not a terminal (agents never run
them), print the exact plan, and wait for a typed `y` (default no). If the shell is
already elevated there is no UAC prompt, so you must type the word `APPLY` (or
`REMOVE`) instead. The elevated window runs a fixed script template: path text is
never put into script source, only into a base64 blob it decodes, and the script
is one `Add-/Remove-MpPreference` loop plus a read-back - no repo code. Every
PowerShell launch (the query, the direct add, and the elevated `Start-Process
-FilePath`) uses the one absolute `%SystemRoot%\System32\WindowsPowerShell\v1.0\
powershell.exe`, never the bare name a planted file could shadow; if it is missing
the tool refuses. An unusually large set is split into several elevated runs (one
UAC prompt each) so no command line grows past a fixed cap. Printed paths and
reasons are escaped (control characters and ESC shown as `\xNN`). Paths must
be absolute drive-letter paths of ASCII letters, digits, space and `_ - . ( )` (no
quotes of any kind, `$ ; & |`, or non-ASCII), under the workspace, state dir, uv
cache (itself only under the workspace, `%LOCALAPPDATA%` or `%APPDATA%`),
`%LOCALAPPDATA%` or `%APPDATA%`. System roots (`C:\`, `C:\Windows`, `C:\Users`,
Program Files, ProgramData, the profile root) and profile shell folders
(Desktop, Downloads, Documents, `AppData`, the Startup folder) are refused after
junctions and symlinks are resolved.

It also covers `%LOCALAPPDATA%\AgentFlow`, `%LOCALAPPDATA%\DevinHarness` and
`%APPDATA%\uv\python` when they exist (listed as `[extra]` in the plan). Path
exclusions only, never processes. The UAC click is the consent: it never bypasses
UAC, never disables Defender and never touches the registry. Re-running adds
nothing. Every run appends a line to `<state_dir>/defender-fix.jsonl`; `--remove`
reads its `added` and `requested` entries. An unelevated `Get-MpPreference`
answers `N/A: Must be an administrator to view exclusions`; that is treated as
"coverage unknown", never as a list. So a UAC run from a normal shell is recorded
as unverified: `added` stays empty and the run's paths go under `requested`.
`--remove` includes `requested` paths (re-validated, and only if still excluded
when readable), which can include a path that was already excluded before you ran
this - such entries are labelled `requested - unverified` in the plan; read it
before typing `y`. A UAC run whose elevated window is still
open after 10 minutes is logged as unknown, not declined. If the audit line cannot
be written, a warning with the touched paths goes to stderr. With a third-party
antivirus (no Defender cmdlets) it says so and changes nothing.

Residual limits, stated plainly: `AGENTFLOW_DISPATCHED` is an advisory env flag (a
process that unsets it passes), and the console check (`GetConsoleMode` on stdin
and stdout) only proves a console is attached, not that a human is typing. The real
barriers are the typed confirmation and, from a normal shell, Windows' own UAC
prompt; from an already-elevated shell the typed word is the only one.

## Enabling the ownership sweep

The ownership sweep is opt-in and dry-run by default. Set
`ownership_sweep = true` in `[queue]` — with `ownership_sweep_dry_run = true`
(the default) the sweep only logs `ownership (<kind>) would ...` plan lines
and writes nothing.

Run `agentflow doctor` periodically: it prints
`ownership-sweep: dry-run N beats, M planned, K risk`. When the log has
accumulated at least 20 dry-run beats with zero risk, doctor adds a
`ready-to-enable` note — only then set `ownership_sweep_dry_run = false`.

The risk count is the number of planned releases whose queue row changed
status within an hour of the dry-run plan — proof the sweep was about to
release live work. Any risk means the sweep's stale/offline thresholds are
misfiring on this install's real rows, so live mode stays off until a clean
20-beat stretch says otherwise.
