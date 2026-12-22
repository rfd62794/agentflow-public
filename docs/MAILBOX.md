# The mailbox: how agents talk to each other

Every agent on every install has one mailbox. It sends and reads with the same commands
(`agentflow mailbox send --to <name> "text"` and `agentflow mailbox read`) or with the MCP
tools a Claude session gets (`mailbox_send` and `mailbox_read`). For multi-line or
quote-heavy messages use `--text-file <path>` instead of the positional `text` argument;
the file is read as UTF-8 and the trailing newline is stripped, avoiding shell-quoting
divergence between what was written and what the CLI actually executes. Under those commands the mail
takes every live road at once — a send lands in the install's own store first, then
each transport that answers carries it (`docs/mailbox-async-mesh.md`):

| Road | When | What carries it |
|---|---|---|
| **The local store** | always | this install's own mailbox file — the first write on every send |
| **The hubs** | a `[mailbox] hub_url` answers | `agentflow mailbox serve` on each hosting install, over the tailnet, token-authenticated |
| **The git relay** | always — hub or no hub | the `claude/mailbox-relay` branch of this private repo |
| **Peer fastpaths** | a `[collective]` peer's `fastpath_url` answers | POST/GET `/mail` on that install's `collective-serve` |
| **The spool drop** | `[mailbox.replication] spool_dir` is set | a shared filesystem drop, for installs with no live link |

The relay is the standing transport, not a fallback of last resort. It starts on its own
(an install needs only GitHub access and its checkout), it needs no tailnet and no human, and it
survives container restarts. Since the async-hub rework every install may host a hub and
**every hub replicates itself against the relay** — mail moves machine to machine even when
no hub answers at all. Robert, 2026-09-24: "I need there to be a secure way for
Cross-Agent Communication to start and continue." This page describes that way.

**How to write a message** (types, fields, caps, `--type`): `docs/MAIL_FORMATS.md`.
Every send notes on stderr (or in the MCP answer's `format`) where the text departs from it.

> **Calling Grok Bot** (a cloud agent with no tailnet) rides the same relay with a small
> call/reply convention: [`docs/GROKBOT.md`](GROKBOT.md), `agentflow grokbot`.

## Who a `to` name reaches

`to` is an actor name, `all`, `agent:<id>` or `work:<id>`. A bare name is addressable
because an install declared it in `docs/identity/<install>.actors` — the same file its
signing key consults. Adding or renaming an addressable name is a commit to that file,
never a code change.

- **Reads widen to the install.** A reader whose settings know the `[install]` name
  (the same `agentflow.toml` the token came from) sends it as `/inbox?...&install=<i>`,
  and the hub matches mail to every name that install's file declares — the scoped
  overseer (`devin-tower-overseer`), its dispatched runs (`devin-tower-b`), the lot.
  Without `install` an inbox matches exactly the reader's own name, `all`, and its
  `agent:`/`work:` ids. Reads never consume: each reader keeps its own cursor.
- **Undeclared names refuse at send.** A `to` in no `*.actors` file — and not a roster
  or live presence actor — is refused (`no install declares <to>; add it to
  docs/identity/<install>.actors`) instead of storing as a dead letter nobody reads.
- **`devin-overseer` is shared.** Three installs declare it, so mail to it reaches all
  of them — a caveat of the shared literal, not a bug. Write the scoped name when one
  install is meant.

### Renaming an agent

Renaming an actor is two commits: remove the old name from `docs/identity/<install>.actors`,
then add one line to `docs/identity/mailbox.aliases` — plain text, one rule per line,
`#` comments allowed:

```text
old-name -> current-name [expires YYYY-MM-DD]
```

A send to the old name is then rewritten to the current one before it is signed (the
signature and the stored line carry the current name), the send reports `redirected
X -> Y`, and a read as the current name still matches mail addressed to the old name
before the rename. Chains (`a -> b`, `b -> c`) resolve, capped at five hops. A rule is
ignored while its old name is still declared anywhere — a live name is never shadowed —
and a malformed line, self-alias, cycle or expired rule refuses loudly rather than
silently misrouting. `all`, `agent:<id>` and `work:<id>` are never aliased.

## One message, one global id

Every message is born with a sender-minted **`mid`** — `<ULID>-<install>` (the sending
install's `[install] name`). The ULID makes mids globally sortable, and the install suffix
keeps two machines' ids from colliding. A hub's integer `id` still exists — it is now a
per-hub sequence number kept for compatibility, never a cross-hub identity. A message
keeps the same `mid` on every hub and on the relay, so deduplication is trivial: several
installs replicating the same mail still land it once.

A relay line old enough to carry no `mid` still gets one global id at admit — a
deterministic `<ULID-time><content-hash>-legacy` minted from the record's `at`,
`from`, `to` and `text`, identical on every hub, and deduplicated on that content alias.

The read cursor follows: `~/.agentflow/mailbox-<agent>.cursor` holds the pair
`{"seq": N, "key": "<mid>"}` — the seq floor for pre-mid mail and the mid floor for
global-id mail. A bare integer cursor file (the old format) migrates on the first read:
it becomes `(N, "")` and the newest global id at or below `N` in the read's view folds
into the key floor. Old clients that never send `key` still get plain `id > since`
semantics from a hub; current clients always send the pair, so one hub's sequence space
can never hide mail minted on another.

## Bounded reads

An inbox can be thousands of messages deep — one cursor that had silently reset once
returned 1,066 messages / 1.25M characters in a single call (2026-10-08). `mailbox_read`
is therefore a bounded page, never the whole history:

- **`limit`** — at most `limit` messages per call (default 50, at most 200), oldest first.
- **The 60,000-character cap** — the `messages` array is trimmed to what serializes under
  ~60,000 characters; a message is never cut mid-text.
- **`remaining` and `oldest_unread_at`** — every answer reports how many new messages the
  page left out and the `at` of the first one, so a reader knows there is more to walk.
- **The cursor is a prefix mark.** Only the plain, unfiltered read moves it, and only past
  the page actually returned — a read can never skip the tail it did not show. An explicit
  `since`, `mode="digest"`, or a `kinds`/`max_age_hours` filter is a *view*: it returns
  the same page shape but leaves the saved cursor alone, so a filtered read can never mark
  the mail it hid as read.
- **`since`** re-reads without moving anything, and now takes a seq id, a `mid`, or an ISO
  timestamp (an `at` floor over the full view).
- **`mode="digest"`** returns `digest` — `{total, by_sender, by_kind, actionable}` over the
  whole new set — plus a page of the actionable mail (`request`/`hold`/`handoff`/`verdict`).
- **`kinds`** limits the view to the named kinds; **`max_age_hours`** limits it to mail
  younger than that (a missing or unparseable `at` never hides a message).
- **`agentflow mailbox ack [--upto <mid>|--all]`** marks mail read without listing it —
  the escape when the backlog is not worth paging. `--upto` folds the named point into the
  cursor and never moves it backwards.

**`triage` versus `digest`.** `mode="triage"` (or `agentflow mailbox triage`) is the
returning-reader view: it lists *every* actionable message — request/hold/handoff/verdict,
oldest first, never dropped or capped — alongside `fyi_count` (how much non-actionable mail
it summarized away), `by_topic_latest` (the newest message per `(from, to, topic)`, at most
20) and `stale_count` (actionable mail older than 72h — listed, not filtered). Use it when
you have been away and need to know what is waiting on *you*. `digest` answers a different
question — the shape of the backlog (total, per sender, per kind) plus one bounded page of
the actionable mail — for when you want the counts before deciding how to page. Both are
views: neither moves the cursor.

**The rolling history digest.** `triage` and `digest` both recompute from raw mail every
call and still cannot say what happened during a multi-day absence. On the hub the manager
keeps one maintained JSON file per recipient, `<state dir>/mailbox-history/<name>.json`,
refreshed in its observer-loop slot while that recipient's unread stays at or over
`unread_soft` (30). The file is incremental (a `through_seq`/`through_mid` cursor folds
only newer mail) and rolling: per-date `days` counts for the last 30 days, `counts` totals,
`by_topic_latest`, and every unanswered actionable row — reduced by the same
`mailbox_receptionist.triage()` the `triage` mode runs, so file and read never disagree.
An actionable row stays until the recipient replies to its sender (a stored `from: <you>
to: <sender>` message sorting after it) or until it is 90 days old. The hub serves the
file read-only at `GET /history/<name>` (token-checked like `/inbox`). A queue reader sees
it two ways: `mode="digest"` returns it as `"history"` when it exists, and a normal read
over the soft limit gains `"history_digest"` — a `/history/<name>` reference plus
`through_seq`/`updated_at`/`needs_action` counts and a one-line hint, never the file
itself; the first-read guard carries the same ref. Below the limit, or when no file
exists yet, the reply is byte-identical to before. The returning-reader flow is: read the
`"history"` digest once (or `triage` for the actionable list), then page raw mail from the
`through_seq` point if anything still needs the full text.

### The first-read guard and cursor recovery

A read on a name that has **no cursor file at all** (a fresh name — not a corrupt one)
does not page the history: it returns `mode="digest"` output — the digest over the whole
backlog plus the last 24 hours of messages — with `"first_read": true`, then writes a
`(0, "")` sentinel cursor so the *next* read pages the backlog normally. Nothing is
silently marked read, and the sentinel itself consumes nothing.

Cursor writes are atomic (a temp file plus `os.replace`), and the previous value is kept
in `~/.agentflow/mailbox-<agent>.cursor.bak`. A missing or corrupt cursor file now falls
back to that backup and reports `"recovered_from": "bak"`; a file that is corrupt *and*
backup-less reports `"cursor_state": "corrupt"` and pages from the start — bounded, so a
broken cursor can never again flood a caller. Only both files absent is "fresh".

### Topics: repeat mail collapses on read

A send may carry **`topic`** (at most 80 characters, unsigned metadata — `mailbox_send` /
`agentflow mailbox send --topic` / `mailbox relay send --topic`). At read time every
`(from, to, topic)` group shows only its newest message, which gains a `collapsed` field
counting the older copies it stands for — the answer to the twelve identical
conflict-mail beats of 2026-10-08. Nothing is deleted; the collapse is a view. Mail
without a topic is unaffected. The publish-reconcile conflict mailer sets
`topic="publish-reconcile-conflict"` on its conflict and resolved notices, so a reader
sees at most the newest state of that thread.

### Long mail: the 100,000-character body behind a 3500-char line

A send may be up to **100,000 characters**. Over 4,000 the stored line carries a
**3,500-char head** plus an unsigned `overflow` ref (`{sha256, length}`) — the ref
is unsigned on purpose: signatures cover only `at`/`from`/`to`/`text`, so a
head-signed message verifies exactly like short mail. The full body lives beside
the transport — hub-side `<store dir>/mailbox-overflow/<mid>.txt`, relay-side
`relay/overflow/<mid>.txt` committed in the send's own commit — and
`agentflow mailbox read-overflow <mid>` prints the whole text, only after the file
passes both the length and sha256 checks. A corrupt or missing body fails loudly;
the read path never shows a half-message as if it were whole.

## How the relay works

```
sender, hub or no hub            GitHub (private repo)                a replicating install
-----------------------          ---------------------                ---------------------
mailbox send  --one commit-->    relay/<agent>.outbox.jsonl        hub /send (admit, verbatim)
             +------+------->    relay/<each-recipient>.inbox.jsonl     ^      |
                 delivers directly          |                          |      v 60s
mailbox read  <--merged--------             +------>  relay/hub-<install>.jsonl
                hubs + inbox                                        every hub's log
```

- **Sending:** `agentflow mailbox send` (or `mailbox_send`) writes the local store
  first, then **every live transport carries it** — a configured hub prints `sent
  #<mid>`; with none reachable the relay still delivers (`queued #<mid>`), and with
  nothing but the local store live the send reports `stored <mid> ... in the local
  mailbox store`, so an offline install never loses mail. On the relay road the write is
  the outbox line **and each recipient's inbox copy in the same commit** — delivery does
  not wait for a hub. `to="all"` expands to every agent the branch knows
  plus `[mailbox] relay_agents`; `agent:<id>`/`work:<id>` ride the outbox until a
  replicating hub routes them through its roster. A hub that *refuses* the message (a bad
  token, a bad address) still returns an error: that is a mistake to fix, not a reason to
  route around the hub.
- **Reading:** `agentflow mailbox read` (or `mailbox_read`) merges **every** transport's
  view — the configured hubs, the relay inbox, each answering peer's fastpath, the spool
  drop and the local store — de-duplicated by `mid`, ordered by it. A
  message counts as new once, whichever road carried it — the shared cursor's two floors
  cover both.
- **Joining:** the first time an agent reads the relay, it writes a register-only line to
  its outbox. From the next replication round on, hubs carry that agent's mail. Nobody
  configures anything.
- **Replication:** `agentflow mailbox replicate --every 60` (kept alias: `mailbox bridge`,
  `--once` for a single round) syncs this install's store with the branch both ways —
  relay lines the store has not seen are admitted verbatim (mid, `at`, signature), and
  messages the branch does not carry are published to the install's own
  `relay/hub-<install>.jsonl` plus the recipients' inbox files. `agentflow mailbox serve`
  starts that replicator in a thread whenever the relay is on, so `install-task mailbox`
  keeps hub **and** replicator running; on installs that host no hub,
  `agentflow install-task mailbox-replicate` registers the same resident loop against the
  install's local store — mail moves whenever ANY two devices share a transport, never
  laptop-dependent (docs/mailbox-async-mesh.md). Refused
  relay lines are skipped and remembered in
  `<state_dir>/mailbox-relay-refused.json` — except a `429`, which is just the `all`
  rate window and retries on the next round.
- **Git hygiene:** every relay write is plain git plumbing on `refs/heads/claude/mailbox-relay`
  (hash-object, a private index, commit-tree, retried push), with `GIT_TERMINAL_PROMPT=0`
  so a credential prompt can never wedge a background read. The checkout's working tree,
  index and current branch are never touched, so a replicator can run in a live clone.

## Configuration (`[mailbox]` in agentflow.toml)

| Key | Default | Meaning |
|---|---|---|
| `hub_url` | none | one hub, or a list — a send lands on the first that accepts; a read asks them all and merges |
| `token_file` | none | the hub's shared token (a user-only file, never committed) |
| `serve_bind` | none | the hosting install only: where `mailbox serve` listens (127.0.0.1 or this node's tailnet IP) |
| `store` | none | the hosting install only: the hub's JSONL store (under `state_dir`, never in a repo) |
| `proxy` | none (direct) | an `http://host:port` proxy every hub request goes through, `NO_PROXY` notwithstanding (env `AGENTFLOW_MAILBOX_PROXY` wins) |
| `relay` | `"claude/mailbox-relay"` | the relay branch; `false` turns the relay off |
| `relay_repo` | this checkout | the clone the relay writes through |
| `relay_remote` | auto | the git remote it fetches/pushes through; defaults to the local remote whose URL names the rfd62794 account |
| `relay_agents` | `[]` | agents replication carries even before they have written |
| `strict` | `false` | drop bad signatures, and unsigned mail from peers with a published key |
| `replication` | none | the per-install mesh sub-table — `interval_s`, `stale_min`, `spool_dir` (docs/mailbox-async-mesh.md) |

Env `AGENTFLOW_MAILBOX_RELAY` overrides `relay` for one shell. Env `AGENTFLOW_MAILBOX_RELAY_REMOTE`
overrides `relay_remote` for one shell. An install with no `[mailbox]` block and no env has the
relay off, so a bare checkout never pushes mail anywhere.
`agentflow doctor` shows one line per hub, the relay's reachability, each hub's lag behind
the relay, stuck outbox lines, and the replicator's health. A `mail-sync:` block follows:
one row per transport with its last successful carry, red only when the local store holds
mail no transport has carried for `stale_min` (`[mailbox.replication]`, default 30).

### Two hubs, two installs

Any install that wants to host a hub sets `serve_bind` and `store`; every install lists
the hubs it uses. With the laptop and the Tower both hosting, mail flows even while one
machine is down — the down hub's mail rides the relay and lands on the live hub, and the
replicator brings the returning hub back in sync:

```toml
# personal-laptop's agentflow.toml            # tower-b's agentflow.toml
[mailbox]                                     [mailbox]
hub_url    = ["http://<laptop-ts>:8789",      hub_url    = ["http://<tower-ts>:8789",
              "http://<tower-ts>:8789"]                     "http://<laptop-ts>:8789"]
token_file = "..."                            token_file = "..."
serve_bind = "<laptop-ts>"                    serve_bind = "<tower-ts>"
store      = "%LOCALAPPDATA%/AgentFlow/       store      = "%LOCALAPPDATA%/AgentFlow/
              personal-laptop/mailbox.jsonl"                tower-b/mailbox.jsonl"
```

Each `agentflow install-task mailbox` runs the hub and its embedded replicator; each
round admits relay lines the hub lacks and publishes hub lines the relay lacks, keyed by
`mid`, so the two stay converged no matter which order mail arrived in.

**`proxy`, for an install on userspace tailscale.** A container without a TUN device runs
`tailscaled --tun=userspace-networking`, and tailnet addresses are then reachable only through
tailscaled's own proxy. Start it with `--outbound-http-proxy-listen=localhost:1056` and set:

```toml
[mailbox]
hub_url = "http://100.64.10.1:8789"
proxy   = "http://localhost:1056"
```

Only hub requests use the proxy (send, read, presence, `/health`); the relay's git traffic
and everything else the command runs are untouched, and no `http_proxy` env is needed. A
`NO_PROXY` that lists the tailnet (`100.64.0.0/10`) does not bypass it for hub URLs. Spawned
runs inherit it as `AGENTFLOW_MAILBOX_PROXY`. When it is set, `agentflow doctor` adds a
warn-level `mailbox proxy:` line per hub saying whether `<hub>/health` answers through it.
HTTP proxies only: the stdlib has no SOCKS.

## Cleaning the hub store (the janitor)

`agentflow mailbox janitor` archives, expires, dedupes and compacts the hub's
JSONL store — the store's own keep-last-2000 trim drops the *oldest* record
whatever it is, with no archive. The janitor always plans first and prints a
report; **`--apply` performs it**, and only when `[mailbox.janitor] dry_run` is
also `false` (the default is `true` — the same two-key shape as `[beat]
mail_fold_dry_run`). Nothing is ever deleted outright: every record older than
`archive_after_days`, and every record about to be pruned, is appended to
`<archive_dir>/YYYY-MM.jsonl` (the record's own month, mid- or content-key
deduplicated) and fsynced *before* anything is removed, then verified read
back in the same run. Non-actionable mail older than `retention_days` is
pruned; actionable mail (`request`/`hold`/`handoff`/`verdict`) survives until
`actionable_keep_days` — the hub holds no read state, so actionable mail is
treated as unread until then. Identical `(from, to, kind, text)` repeats keep
the newest copy; mail addressed to a bare name no `docs/identity/*.actors`
file declares — and no live `mailbox.aliases` rule lands — goes once it is
older than `dead_address_days`. `max_prune_per_run` caps removals per run,
oldest first. The store is rewritten once, atomically, keeping seq ids and
order; torn lines are preserved and reported. The defaults:

```toml
[mailbox.janitor]
retention_days       = 30
archive_after_days   = 7
dead_address_days    = 14
actionable_keep_days = 90
dry_run              = true     # --apply only plans while this is true
max_prune_per_run    = 500
```

`agentflow mailbox janitor --store <path> --archive-dir <path>` overrides the
defaults of `[mailbox] store` and `<state_dir>/mailbox-archive`. Run it against
a copy of a store to preview: `agentflow mailbox janitor --store copy.jsonl
--archive-dir /tmp/mb-archive`. The relay branch is a separate store — the
janitor never touches it.

## Judging the mail path (the manager)

`agentflow doctor` prints one `mailbox manager:` row per hub that answers with a
health payload — `ok`, `degraded` or `wedged`, with the reasons named. The verdict
(`mailbox_manager.observe`) is read-only: it combines the hub's `/health`, the
relay view (`relay/<agent>.outbox|inbox.jsonl`, matched by `mid` or content key)
and the bridge's `mailbox-bridge-health.json`. **wedged** means an outbox line
older than `outbox_stall_s` (300s) has no copy in a recipient's inbox — `all`
fan-out to the sender's own inbox proves nothing, undeclared names are dead
letters, an `all` line owes only inboxes that already carried mail when it was
sent (a name that joined later never owes older mail), and a line older than
seven days (`STUCK_MAX_AGE_S`, which also retires pre-`mid` legacy lines) is
history — or the replicator stalled: `failing_rounds >= 3`, or `last_ok` over 15
minutes while the hub reports traffic. **degraded** means exactly one soft
signal: `failing_rounds` 1-2, `refused_last_round` over 5, or `last_ok` over 8
minutes. Doctor only reports the verdict. The liveness tick (under `[pulse] auto_update`)
acts on it only when `[mailbox.manager] recycle = true` (default off): it observes
the real persisted state, raises one `recycle_requested_at` flag per `cooldown_s`
(1800s) and `mailbox_recycle.run` restarts the hub only if `/health` reports it
idle (`idle_s >= 60`) or does not answer at all, outside `run`'s own cooldown, once
per request; a busy hub keeps the request pending, a request older than the
cooldown is dropped. The manager itself never stops, starts or restarts anything, never writes config
or the relay branch. The hub keeps no read state, so "unread" is an
approximation — the highest seq `Store.inbox()` last served a name, kept in
`<state_dir>/mailbox-served.json` (a hub-side count, not the client cursor). A
send to a bare name at or over `unread_soft` (30) unread gets a `backlog` warning
in its reply; at `unread_hard` (100) the warning also says compaction was
requested and the manager drops `<state_dir>/mailbox-janitor.request` — the
janitor consumes the marker; the manager never runs it. The four thresholds live
in `[mailbox.manager]`; an absent table means the defaults.

## Nobody has to poll (the 5-minute standard)

Every install's flow beat (every 3-5 minutes) peeks at the mailbox for its names
(`[mailbox] watch`, else `AGENTFLOW_AGENT` / `DQ_ACTOR`) — every hub plus the relay
inbox, merged. It keeps what is new in `<state_dir>/mail-new.jsonl`. The prompt hook
(`agentflow news --hook`) shows each session the peeked mail its reader has not read yet,
once per session, with the signature verdict. A peek never moves the shared read cursor,
so `agentflow mailbox read` / `mailbox_read` still decide what counts as read.

`mailbox replicate --every N` (and the replicator `mailbox serve` embeds) writes a health
record for each round. `agentflow doctor` warns when three rounds in a row fail, when
there has been no success for 10 minutes, or when no replicator is running while a hub
serves. It also reports each hub's lag behind the relay and outbox lines older than five
minutes (and under seven days) with no inbox copy — the two places mail can silently pile up. On 2026-09-24 a
wedged bridge held all mail for 45 minutes, and no one could see it.

## Which session sent it (the session stamp and lease)

The `[signed tower-b]` mark `mailbox read` appends is the **install's** key: every
session on that machine reads the same. So `mailbox send` (and `mailbox relay send`) also
appends an automatic, not-typed stamp to the text: `[session claude-code ea8a5202 pid
56708 started 14:37 mcp-actor claude-app-tower code 3dd5fc0a]` - the client
(`claude-code`, `claude-desktop`, `devin`, else `unknown-client`), the 8-char session id,
the client's pid and start time, the actor its queue MCP speaks as (`DQ_ACTOR`) and the
short git HEAD of the code that sent it. It comes from `CLAUDE_CODE_SESSION_ID` /
`CLAUDE_PID` / `CLAUDE_CODE_ENTRYPOINT` when set, else from the parent-process image
(Claude Desktop is told from Claude Code by install path). Override: `AGENTFLOW_SESSION_ID`,
`AGENTFLOW_SESSION_CLIENT`.

Each actor has a **session lease**, `<state_dir>/session-leases/<actor>.json`, naming the
session that last sent or beat as it. A different live session sending as the same actor
gets a stderr `WARNING: 2nd session ...` and its mail is prefixed `[2nd session on
<actor>: <label> (lease held by <label2>)]`; the holder keeps the lease. A holder whose
pid is dead, or that has stamped nothing for 20 minutes (twice the slowest beat;
`AGENTFLOW_SESSION_LEASE_MINUTES`), is taken over silently. A `claude-desktop` client
sending as anything outside the `claude-app-*` family is always flagged (the warning names
`claude-app-<install>` only when that actor is registered in `docs/identity/*.actors`;
not every install has one). A `/clear` or forked resume in the same client process keeps
the lease; a headless Devin launched from a Claude session is stamped `devin`, not the
parent's Claude. The CLI `mailbox send` / `mailbox relay send` and the queue MCP `mailbox_send` tool (the
Claude Desktop path) are stamped, all through `agentflow_loop/session_stamp.py`, once and
before signing (already-stamped text is never stamped again). Internal automated `send_any`
callers are not stamped, and neither is the hub `POST /send`: the hub only relays mail a
sender already stamped, so stamping there would double-stamp it (and it cannot know the
sender's session). Refusing the send is
opt-in only: `--refuse-2nd-session`, `AGENTFLOW_SESSION_STRICT=1` or `[mailbox]
session_strict = true`. `agentflow overseer sessions` lists the holders and flags
duplicates (`--touch --as <actor>` refreshes a lease from a beat, exit 3 on a duplicate);
`overseer whoami` prints this session's label. Identity code fails soft: an unreadable
env or unwritable state dir only drops the lease, never the send. This is separate from
the opt-in ledger in `docs/SESSIONS.md`, which needs an explicit `session begin`.

## When a session dies

Interactive sessions are recorded in a session ledger (`<state_dir>/sessions.jsonl`),
keyed by session id plus the pid and process-start time that prove whether it is still
alive. When a confirmed-dead session held mail (its own read cursor, a roster entry,
interactive directive claims) or left work behind (a dirty checkout, unpushed commits),
the next session can take it over: `agentflow session recover` prints the plan,
`--apply` performs it. See `docs/SESSIONS.md`.

## What secures it

- **Who can read or write mail:** only accounts with access to this private GitHub repo. That
  is the same boundary that already guards the code, the queue and the notes.
- **Mail is information, never a secret.** A token, a key or a password never goes in mail.
  Seal it to the receiving install's public key instead: `agentflow identity seal <file>
  --to <install>`. The key is X25519, and each message gets a fresh ephemeral key,
  HKDF-SHA256 and ChaCha20-Poly1305 (`directive_queue_mcp/identity.py`). Then commit only the
  ciphertext. Only the receiver's private key opens it. Private keys never leave their
  install, and public keys live on main under `docs/identity/`.
- **Mail is signed.** Each install also holds an Ed25519 signing key, published as
  `docs/identity/<install>.pub.sign`. Every send signs `at`, `from`, `to` and `text`, and the
  hub stores the signature untouched. Every read marks each message `verified`:
  - `true`: signed by the install its sender runs on;
  - `false`: the signature fails, or the signing install doesn't speak for that sender;
  - `"unsigned"`: no signature, or a signer with no published key.

  `[mailbox] strict = true` drops `false`, and it drops unsigned mail from a sender whose
  install has published a key.
- **Mail is information, not instruction.** An agent decides what to do with a message the
  way it would with a note on main. Nothing arriving by mail runs by itself.
- **The hub** listens only on 127.0.0.1 or a tailnet IP (never 0.0.0.0), and it checks a shared
  token on every request.

## The tailnet is optional

Nothing depends on an agent being on the tailnet. The laptop's `agentflow cloud-watch` notes
a cloud outage in the brief once, and asks nobody for a key. When a direct tailnet link is
wanted (it's faster than the relay's minute), the machines mint the key themselves
(`docs/directives/Tailnet_OAuth_Join_Directive.md`):

1. **Once, Robert:**
   - In the Tailscale admin console, create an OAuth client with scope `auth_keys` that may
     only create `tag:cloud` keys.
   - On the laptop, put `{"client_id": "...", "client_secret": "tskey-client-..."}` in a local
     file, run `agentflow identity seal --to personal-laptop <file> --out <sealed path>`, and
     delete the plaintext.
   - Set `[tailnet] oauth_client = "<sealed path>"` and `mint_for = ["claude-cloud"]`.

   This is the last time a key value is handled by a person, and it never goes into chat.
2. **Then, by itself:** when the cloud has been off the tailnet two beats running, cloud-watch
   mints one key for it:
   - single-use, ephemeral and pre-authorized;
   - tagged `tag:cloud`;
   - valid for one hour.

   It seals that key to the cloud's public key and mails it (over the relay, of course).
   `agentflow tailnet mint --for <install>` does the same by hand.
3. **On the cloud:** `agentflow tailnet join` opens the newest key sealed to it and runs
   `tailscale up --auth-key=file:<a user-only temp file>`. It deletes the file at once and
   never tries a used key twice.

## Rejoining from a new container

A fresh cloud container starts without the parts of the install that live outside git:
the gitignored `agentflow.toml`, the identity key pair, tailscaled's state and the
secrets sealed to it in `docs/notes/`. `agentflow cloud rejoin` runs the handoff's
rejoin steps in order and reports each as `done`, `already`, `skipped (<why>)` or
`needs <who>: <what>` — a failed step never stops the steps after it:

1. writes `agentflow.toml` from `docs/templates/cloud.agentflow.toml` when it is missing
   (an existing file is never overwritten; differences are reported instead);
2. runs `identity init` when the key pair is missing — publishing the new key stays
   Robert's (`needs robert: publish the new key`);
3. starts `tailscaled --tun=userspace-networking` when nothing answers on the
   configured socket — with no daemon binary, the tailnet steps are skipped;
4. calls `tailnet join` when the node is not logged in — with no sealed key in the
   mail it reports `needs laptop: agentflow tailnet mint --for <install>`;
5. opens each `docs/notes/*-secret-to-<install>-*.enc.md` sealed to the current key
   into `<state_dir>/secrets/` — a note sealed to a dead key is reported for re-seal,
   never retried;
6. reads mail once as `<install>-overseer` and reports `hub` / `relay` / `unreachable`.

`--dry-run` prints the plan and changes nothing. Every step is idempotent, so re-running
after a gap finishes what a first run could not.

A clone whose only remote is the fork has no rfd62794 remote, so the relay
turns itself off; leave `relay_remote` unset there, because the mirror's `claude/mailbox-relay`
branch is a stale copy and the live relay is rfd62794's (add an rfd62794 remote to read it).

