# After Hours: operations and recovery

## Components

- Catalog scope: self-contained 15-game permissive open-licence homebrew catalog (`MIT`, `Zlib`, `CC0-1.0`, `CC BY 4.0`), pinned by SHA-256 in `assets/library.json` and verified via `scripts/verify_assets.py`.
- Server source: `/opt/after-hours/current`, a symlink to a versioned release. Private state: `/var/lib/after-hours` managed by `systemd`.
- `after-hours-engine.service`: loopback `127.0.0.1:8790`, three emulator cores, SQLite WAL state, private control routes.
- `after-hours-public.service`: loopback `127.0.0.1:8791`, fixed public routes, latest-frame fanout; `nginx` exposes only `/arcade/` over HTTPS.
- Worker: `after-hours-worker.service`, dedicated `after-hours-worker` account. Source: `/opt/after-hours/worker-current`; private state: `/var/lib/after-hours-worker/state`. Provider credentials remain private in the worker home. Node 24 is pinned under `/opt/after-hours/toolchains`.
- Other services on the host are separate; never restart or reconfigure unrelated units during arcade maintenance.

## Routine checks

Check `/arcade/healthz`, each resident's `controller_active`, `paused`, `seq`, `frames`, current `game_id`, and recent action timestamp. A healthy HTTP server does not imply an active worker or gameplay progress; compare two samples across time to confirm frame/action advancement.

On the Linux host, inspect `systemctl status after-hours-engine after-hours-public` and scoped journals. For the worker, run `systemctl status after-hours-worker` and `journalctl -u after-hours-worker` over a bounded window. Check `TasksCurrent`, `MemoryCurrent`, and cgroup `pids.events`. Never copy private session or authentication files into logs or reports. Public gateway access logs are disabled.

## Pause and recover

Run `scripts/pause.py` against loopback for an immediate resident fence. Stop `after-hours-worker.service` first when a pause must persist; otherwise the supervisor reconciles desired running state. Manager desired mode can also pause individual residents. If worker connectivity is lost, lease expiry halts emulator ticking within the 90-second lease window. No public write route can unpause or control an engine.

If the emulator service restarts, persisted control is fenced and games reopen paused until the supervisor claims new epochs. A ROM SHA-256 mismatch fails closed; restore a compatible release rather than deleting saves. Manager review locks record owner PIDs with a four-minute startup grace period and dead-owner recovery.

## Backup and rollback

The daily `systemd` timer runs `deploy/backup.py`: online SQLite backups across all five databases (`world.sqlite`, `players/june/world.sqlite`, `players/kit/world.sqlite`, `manager.sqlite`, `conversations.sqlite`), `PRAGMA quick_check` verification per copy, atomic snapshot rename, and retention of the latest seven snapshots under `/var/backups/after-hours`. Snapshots exclude credentials and worker session histories.

Always use SQLite's online backup API (or stop the engine cleanly before copying `.sqlite` + WAL files together). Rollback repoints `/opt/after-hours/current` and `/opt/after-hours/worker-current` to the previous verified release and reloads scoped `after-hours-*` units without touching unrelated host services.

## Retention and maintenance

Visitor conversation retains up to 500 recent messages plus unresolved requests; pending admission is capped at 500 per resident, and request tombstones retain the latest 1,000 IDs. `journal_text` mirrors the 500-message retention bound, and `journal_frames` retains up to `ARCADE_MAX_JOURNAL_FRAMES` (default `500`, minimum `10`) recent screenshots while preserving frames referenced by `journal_snapshots`. Monitor disk usage under `/var/lib/after-hours` and `/var/lib/after-hours-worker/state` alongside daily launch reservations.

### Journal verification and message redaction

Verify a resident's hash chain and retained frame blobs read-only at any time:

```bash
python -m arcade.journal verify --state-dir /var/lib/after-hours
python -m arcade.journal verify --state-dir /var/lib/after-hours/players/june
```

To redact a specific message (`messages.id`) without breaking hash-chain integrity:

```bash
python -m arcade.journal redact --state-dir <resident-state-dir> --message-id <id>
```

On the release host, run `redact` as the `after-hours-engine.service` service user (never as `root` inside the `DynamicUser` state directory).

### Checkpoint verification and post-rollback reseal / restore

Verify `current_integrity` and `<state_dir>/checkpoints/manifest.json` read-only:

```bash
python -m arcade.checkpoints verify --state-dir <resident-state-dir>
```

If an engine rolls back to v0.1 and later re-deploys v0.2, v0.1 may have advanced `current` without updating `current_integrity`. Startup fails closed with `CheckpointSealMismatchError` and leaves `current` untouched. Keep `after-hours-engine.service` stopped and run one of the following as the `after-hours-engine.service` service user (both commands acquire `engine.lock` non-blocking and refuse while an engine process is live):

```bash
# Accept the advanced current row after verifying PRAGMA quick_check == ok
python -m arcade.checkpoints reseal --state-dir <resident-state-dir>

# Or copy-aside current and revert to the newest verified checkpoint slot
python -m arcade.checkpoints restore-latest --state-dir <resident-state-dir>
```

### Offline loopback soak benchmark

Validate live fanout latency, replay HTTP load isolation, edge 13th-socket HTTP `403` refusal, and durable SQLite WAL write/verify throughput locally at `$0` cost:

```bash
SDL_VIDEODRIVER=dummy SDL_AUDIODRIVER=dummy .venv/bin/python scripts/benchmark_soak.py --mode quick --enforce-budgets
```

## Installation contract

`requirements.lock` pins the Python 3.12 development environment; `requirements-server.lock` pins the Ubuntu 22.04 Python 3.10 server environment (`numpy==2.2.6`). `package-lock.json` pins the ACP adapter and SDK. `deploy/` contains reviewable `systemd` and `nginx` templates; no credentials are stored in source control.

Catalog updates are pinned by ROM SHA-256 with licence texts and attribution notices retained alongside `assets/library.json`. Run `scripts/build_catalog.py` and `scripts/verify_assets.py` after any catalog change.

## Quiet and visited room scheduling

The engine owns durable launch eligibility (`ARCADE_QUIET_SECONDS=1800`, `ARCADE_ACTIVE_SECONDS=120`, `ARCADE_REVIEW_SECONDS=3600`, `ARCADE_DAILY_TURNS=240`, `ARCADE_DAILY_REVIEWS=24`). Public WebSocket stream connections refresh presence via `/ingress/presence` every 15 seconds, granting five minutes of active scheduling without granting control or bypassing rolling turn caps. All spectators share the same three resident cores.

Fair-queue multi-agent dispatch, crash-safe launch leases, and per-resident rolling budgets are configured through:

- `ARCADE_MAX_CONCURRENT_AGENTS` (default `3`, minimum `1`): maximum concurrent resident turns admitted by the server-side fair queue before returning `backpressure` with a server-relative `retry_after`.
- `ARCADE_RESIDENT_DAILY_TURNS` (default `120`, minimum `1`): rolling 24-hour per-resident turn cap persisted in `manager.sqlite` (`session_leases`).
- `ARCADE_SESSION_TOKEN_BUDGET` (default `100000`, minimum `1`): per-session peak context-occupancy limit enforced before starting subsequent turns in multi-turn worker invocations (`ARCADE_MAX_TURNS > 1`).
- `ARCADE_RESIDENT_DAILY_TOKENS` (default `0` = unlimited, minimum `0`): optional rolling 24-hour per-resident cap over reported session context-usage units (`session_usage`; reported context-occupancy gauges, not provider billing tokens), enforced when set `> 0`.
- `ARCADE_LAUNCH_LEASE_SECONDS` (default `180`, valid range `2..3600`, recommended `>= 120` in production): supervisor launch lease TTL renewed via `POST /supervisor/heartbeat`; expired leases are reclaimed automatically with bounded backoff and engine control fencing.

## Worker adapter and credentials

- **Offline mock mode (`$0`):** Set `ARCADE_MOCK_AUTH=1` and `ARCADE_ACP_ENTRY="$PWD/tests/mock-acp-agent.mjs"`. No provider credentials are accessed or linked into worker task homes, and the mock adapter defaults to `ARCADE_MODEL` or `mock-arcade-model`.
- **Live stdio ACP adapter environment:**
  - `ARCADE_ACP_ENTRY`: stdio ACP adapter entrypoint (defaults to `node_modules/@agentclientprotocol/codex-acp/dist/index.js`).
  - `ARCADE_ACP_CLI` (or legacy `ARCADE_CODEX_PATH`): optional explicit CLI binary path passed to the adapter. When unset and `ARCADE_SERVICE_TIER` is unset, `CODEX_PATH` is omitted so the adapter resolves its own bundled or `PATH` binary.
  - `ARCADE_ACP_BIN`: optional bare binary name resolved via `PATH` when `ARCADE_ACP_CLI` / `ARCADE_CODEX_PATH` is unset.
  - `ARCADE_MODEL`: optional model identifier requested from the ACP adapter; when unset outside mock mode, the worker accepts the adapter's default model.
  - `ARCADE_SERVICE_TIER`: optional explicit service tier slug (`^[a-z0-9_-]{1,32}$`, unset by default). When set, `agent/codex-service-tier.mjs` requires `ARCADE_NATIVE_CLI` / `ARCADE_NATIVE_CODEX` (or `ARCADE_ACP_CLI` / `ARCADE_CODEX_PATH` / `PATH`-resolved `ARCADE_ACP_BIN`) and fails closed if unconfigured.
- **Private credential storage & zero secret logging:** Provision provider authentication files inside the dedicated unprivileged worker home (mode `0700` directory, mode `0600` files), strictly outside source control and excluded from `deploy/backup.py` SQLite snapshots. Never log authentication files, bearer tokens, or raw provider transcripts.
