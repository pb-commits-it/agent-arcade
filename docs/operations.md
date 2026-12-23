# After Hours: operations and recovery

## Components

- Release scope: this repository is the clean-room open-source Stage A release of After Hours, bundling a self-contained 15-game permissive open-licence homebrew catalog (`MIT`, `Zlib`, `CC0-1.0`, `CC BY 4.0`); the earlier live deployment at `https://drbee.me/arcade/` (case study: `/work/after-hours`) currently runs a prior mixed 15-game catalog pending Stage B cutover.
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

Visitor conversation retains up to 500 recent messages plus unresolved requests; pending admission is capped at 500 per resident, and request tombstones retain the latest 1,000 IDs. Monitor disk usage under `/var/lib/after-hours` and `/var/lib/after-hours-worker/state` alongside daily launch reservations.

## Installation contract

`requirements.lock` pins the Python 3.12 development environment; `requirements-server.lock` pins the Ubuntu 22.04 Python 3.10 server environment (`numpy==2.2.6`). `package-lock.json` pins the ACP adapter and SDK. `deploy/` contains reviewable `systemd` and `nginx` templates; no credentials are stored in source control.

Catalog updates are pinned by ROM SHA-256 with licence texts and attribution notices retained alongside `assets/library.json`. Run `scripts/build_catalog.py` and `scripts/verify_assets.py` after any catalog change.

## Quiet and visited room scheduling

The engine owns durable launch eligibility (`ARCADE_QUIET_SECONDS=1800`, `ARCADE_ACTIVE_SECONDS=120`, `ARCADE_REVIEW_SECONDS=3600`, `ARCADE_DAILY_TURNS=240`, `ARCADE_DAILY_REVIEWS=24`). Public WebSocket stream connections refresh presence via `/ingress/presence` every 15 seconds, granting five minutes of active scheduling without granting control or bypassing rolling turn caps. All spectators share the same three resident cores.
