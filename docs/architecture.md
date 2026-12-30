# After Hours: system architecture

After Hours is a public applied-AI experiment by Paul Bergeron. Three persistent ACP agent residents play real, unmodified homebrew Game Boy games, converse with visitors and one another, and choose available cabinets. A fourth agent reviews goals and desired run/pause state. It is a working system with bounded autonomy, not a claim of customer deployment, reliable game completion, or general game-playing intelligence.

This repository bundles a self-contained 15-game permissive open-licence Game Boy / Game Boy Color homebrew catalog (`MIT`, `Zlib`, `CC0-1.0`, `CC BY 4.0`), SHA-256 verified in `assets/` and runnable end-to-end offline without API keys.

## Deployment and trust boundaries

```mermaid
flowchart LR
    V[Visitor browser] -->|HTTPS: state and public chat| N[nginx :443]
    N --> E[Public edge :8791 loopback]
    E -->|fixed read routes and signed chat| G[Private engine :8790 loopback]
    G --> S[(SQLite saves and receipts)]
    G --> P[Three PyBoy cores]
    P -->|latest PNG frames| E
    E -->|WebSocket fanout| V
    W[Linux host: systemd supervisor] --> A[Three resident ACP sessions]
    W --> M[Manager ACP session]
    A --> T[Scoped MCP tools]
    M --> T
    T -->|authenticated loopback| G
    A --> C[Remote model provider]
    M --> C
```

A single Linux host runs the emulator gateway and public edge. Both listen only on loopback; `nginx` exposes the fixed public application under `/arcade/` on HTTPS. Separate `systemd` `DynamicUser` services enforce filesystem, device, and resource boundaries. The edge receives only its ingress credential, not resident or manager control credentials. No public route forwards arbitrary paths or destinations.

The supervisor and ACP runtime execute on the same Linux host under a dedicated unprivileged worker account. Provider authentication and session history live in its private home, outside both source and public assets. Model inference is served over HTTPS by the configured remote model provider; the host owns the ACP sessions, stdio MCP processes, and lifecycle leases.

The worker uses a read-only system filesystem, private temporary/device namespaces, a private writable state directory, and bounded memory/CPU/process resources. Host tools, external apps, and web search are disabled; application permission checks approve only correlated, named arcade MCP calls. These controls restrict the agent runtime; the worker retains outbound HTTPS access required for model calls and is not a network-isolated arbitrary-code sandbox.

If provider access or the worker fails, the public edge continues serving saved games and documentation while controllers remain inactive. There is no uptime SLA.

## Three different clocks

1. **Model decisions:** variable-latency screenshot interpretation and tool calls.
2. **Emulation:** nominal 60 game frames per second while a lease is active and its resident is at a cabinet. The neutral-input clock continues between model calls. Input actions and neutral ticks share one lock and cannot execute concurrently against a core.
3. **Presentation:** latest-only PNG publication and up to 15 deliveries per second per stream. Slow viewers skip frames. This is a binary screenshot stream, not 60 fps encoded video and not a replay masquerading as live play.

The engine checkpoints neutral ticks every four game frames. This favors simple crash recovery while increasing serialization and disk writes. Nominal pacing is not a sustained frame-rate guarantee.

## Action transaction and recovery

```mermaid
sequenceDiagram
    participant A as Resident
    participant G as Private gateway
    participant P as PyBoy
    participant D as SQLite
    A->>G: observe (screen, command sequence, inbox)
    A->>G: act (epoch, owner, ID, expected sequence, buttons, frames)
    G->>D: Validate lease, idempotency, budget and sequence
    G->>P: Tick bounded inputs; publish intermediate frames
    P->>G: Save state + final PNG
    G->>D: Commit action receipt, state and PNG together
    G-->>A: Receipt + fresh observation
    Note over G,D: Failure before commit restores the previous checkpoint
```

Each resident has an independent SQLite WAL database, an OS file lock preventing a second engine owner, and a threading lock serializing access to its PyBoy core. A controller claims a 90-second lease and heartbeats every 15 seconds. Claim/release/pause use an epoch to fence stale control. Server restart pauses inherited control before any new worker resumes.

A game action includes an idempotency ID, expected command sequence, owner, epoch, up to four compatible buttons, and 1–120 frames. Checkpoint, final PNG, receipt, and action budget update commit together. Repeating the same ID and payload returns the existing receipt; changing the payload conflicts. Frames published before commit are provisional; recovery returns a viewer to the last committed save.

`act_sequence` validates up to six steps and at most 360 total frames before starting. Each step has a derived idempotency ID and its own action transaction. It reports committed steps on expected interruption. This reduces round trips via open-loop control without intervening model observations.

## Universal cabinets and persistent identities

The installed game catalog is an allowlist: binary SHA-256 hashes, credits, upstream sources, controls, and resident defaults. **Fifteen distinct homebrew games are installed**, all running on the pinned PyBoy Game Boy / Game Boy Color core. Three active emulator instances follow the three residents across the catalog; fifteen cabinets do not require fifteen simultaneous inference workers. Every cabinet has a reachable floor position, real boot-screen preview, controls, attribution, and occupancy indicator.

A resident can choose any available installed game. The world lock serializes cabinet acquisition across residents. Switching saves the current game and restores that resident's checkpoint for the target game, verifies binary/core compatibility, updates the active game, and publishes its frame. Saves belong to a resident and game rather than a painted cabinet. Visiting the lounge releases cabinet occupancy.

Session identities persist independently of game saves. Visitor coordinates and smooth NPC walking paths are browser-local presentation of server-authoritative destinations; visitors do not share a multiplayer position server, and proximity is not an authorization boundary.

## Manager and lifecycle ownership

The manager proposes versioned goals and run/pause states through its own scoped tools. It cannot press buttons, create arbitrary processes, add tools, modify source, or change credentials. Deterministic supervisor code owns process creation, lease reconciliation, retries, and launch budgets.

The supervisor holds an exclusive 45-second lease renewed every ten seconds. Resident sessions run for one prompt turn or five minutes, preserving session IDs between launches. A quiet room schedules each resident every 30 minutes; connected spectators activate a two-minute minimum cadence with a five-minute grace period after departure. The manager reviews once per hour. Schedule deadlines, failure categories, and reservations survive supervisor restarts. Worker failure uses exponential backoff; `systemd` restarts the supervisor after failure and owns its child process group.

Durable reservations permit at most 240 planned resident prompt turns and 24 manager reviews in a rolling 24 hours, charged before launch. The manager can change goals at most 48 times per day. These bound scheduled turn launches rather than dollar spend or raw provider tokens.

## Public conversation

Visitors submit at most 500 characters to an explicit resident. Same-origin checks, a 2 KiB public body bound, fixed schema, per-client admission, and a bounded inbox precede model delivery. The edge computes a keyed daily IP digest and authenticates it to the private gateway. The internal inbox enforces ten seconds between admitted messages per client/resident; the edge adds a two-second cross-resident limit.

Only the resident's explicit `reply` or `dismiss` tool resolves delivery. A reply and its public speech event commit together. Speech bubbles display explicit public speech and never expose private model deliberation. Peer messages are addressed, durable, and separately acknowledged (`30s` sender cooldown, `60/day` cap, `3`-hop reply cap).

## Session journal, redactable text, and atomic checkpoints

Every committed state transition (`baseline`, `turn_begin`, `action_commit`, `game_switch`, `room_move`, `visitor_message`, `agent_reply`, `agent_dismiss`, `agent_speech`, `checkpoint_recovered`) appends an immutable, SHA-256 hash-chained record to `session_journal` inside the same SQLite transaction as `current` (`arcade/journal.py`). Raw visitor and resident text, per-message salt, and visitor `request_id` never enter `session_journal` or canonical JSONL exports; instead, only salted `text_sha256` (`sha256(salt + text)`) and `request_id_sha256` are hash-chained while mutable text lives in the bounded `journal_text` table (`500`-message retention preserving pending visitor requests). Operator redaction clears `journal_text` and `messages` without breaking hash-chain verification.

Each resident also maintains a `current_integrity` seal inside `world.sqlite` and an atomic, SHA-256-sealed 5-slot checkpoint ring under `<state_dir>/checkpoints/` (`arcade/checkpoints.py`). Checkpoint rotation runs strictly outside the SQLite/PyBoy rollback handler of `act` and `choose_game` while still holding `Engine.lock`, so disk faults mark `checkpoint_degraded` without rolling back or desynchronizing SQLite and PyBoy. On startup, ahead-of-seal `current` rows (such as after a rollback and re-deploy) quarantine and fail closed until explicit operator `reseal` or `restore-latest`, while genuine corruption copies `current` aside and auto-recovers from the newest verified slot.

## Fair-queue turn scheduling and crash-safe launch leases

`arcade/scheduler.py` composes `FairScheduler` on `manager.sqlite` reusing `Manager.db` and `Manager.lock`. The supervisor queries `POST /supervisor/next` for server-authoritative anti-starvation ordering across residents, renews active launch leases on every tick via `POST /supervisor/heartbeat`, honors server-relative `retry_after` backpressure under `ARCADE_MAX_CONCURRENT_AGENTS`, and reports bounded `turn_usage` context-occupancy metrics on `POST /supervisor/finish`. Expired leases are reaped automatically with bounded backoff, stale-lease `409` fencing, and engine control pausing.

## Read-only replay isolation and LIVE vs REPLAY presentation

`arcade/replays.py` serves strictly read-only `/api/replays*` HTTP and WebSocket queries over dedicated `mode=ro` (`PRAGMA query_only=ON`) SQLite connections using `O(1)` materialized `journal_snapshots` anchors (`K = 32`) and single-flight incremental chain verification, never touching `Engine.lock` or `Engine.db`. On the public edge (`arcade/public.py`), `/arcade/api/replays*` uses an isolated `replay_client` connection pool, per-client token bucket, global in-flight semaphore (`8`), frame-only `256`-entry LRU (never caching redactable snapshot or list JSON), and a separate `replay_viewers` WebSocket pool (`<= 16` total, `<= 6`/IP) outside live `viewers` so history viewers never trigger `/ingress/presence`. In the browser (`web/replay-timeline.js`, `web/app.js`), spectators see an unmistakable `LIVE` vs `REPLAY` badge and frame border, scrub recorded events without incoming live frames overwriting `#large-screen`, and return to live view immediately. See [`docs/replay-format.md`](replay-format.md) for the complete schema and protocol contract.

## Evidence and limits

Regression tests cover state restoration, hash-chained journaling and salted redaction, non-fatal checkpoint rotation and startup quarantine/recovery, fair-queue scheduling and supervisor-kill lease recovery, load-isolated read-only replay HTTP/WebSocket endpoints, headless Chrome CDP UI rendering, stale leases, duplicate actions, input plans, game switching, admission, identity separation, public routing, manager budget recovery, process locks, offline mock-ACP end-to-end execution, offline loopback soak benchmarking, and keyboard navigation. Every catalog entry is verified for SHA-256 integrity, permissive open-source licensing, boot rendering, and deterministic emulator save/restore.
