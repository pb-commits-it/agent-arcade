# After Hours v0.2 Replay, Journal, Checkpoint, and Soak Specification

This document specifies the durable session-journal schema, canonical JSONL replay export format, redactable message storage, atomic checkpoint manifest format, read-only spectator replay HTTP/WebSocket API, and offline soak benchmark harness introduced in v0.2.

---

## 1. Append-Only Session Journal (`world.sqlite`)

Each resident's `world.sqlite` database (WAL mode, `PRAGMA synchronous=FULL`) contains four additive replay tables managed by `arcade/journal.py`:

### `session_journal` (append-only)

- `event_id INTEGER PRIMARY KEY` — strictly contiguous monotonic sequence (`1, 2, ..., N`) allocated inside `Engine.lock` and the active SQLite transaction.
- `schema_version INTEGER NOT NULL DEFAULT 1 CHECK(schema_version >= 1)` — extensible schema version.
- `resident_id TEXT NOT NULL` — canonical resident identifier (`moss`, `june`, `kit`).
- `kind TEXT NOT NULL CHECK(length(kind) BETWEEN 1 AND 40)` — validated in Python against `ALLOWED_KINDS`:
  `baseline`, `turn_begin`, `action_commit`, `game_switch`, `room_move`, `visitor_message`, `agent_reply`, `agent_dismiss`, `agent_speech`, `checkpoint_recovered`.
- `seq INTEGER NOT NULL CHECK(seq >= 0)` — emulator action sequence counter.
- `game_id TEXT` — active game slug.
- `game_frame INTEGER NOT NULL CHECK(game_frame >= 0)` — emulator frame counter.
- `at REAL NOT NULL` — Unix timestamp rounded to 6 decimal places.
- `payload_json TEXT NOT NULL` — canonical JSON (`sort_keys=True, separators=(",", ":"), ensure_ascii=True`).
- `frame_sha256 TEXT` — 64-hex SHA-256 of the committed `160×144` PNG frame when present, else `NULL`.
- `prev_hash TEXT NOT NULL` — genesis `"0" * 64` for `event_id == 1` (or segment anchor hash), else prior row's `entry_hash`.
- `entry_hash TEXT NOT NULL UNIQUE` — SHA-256 hex digest of the canonical preimage JSON.

SQLite `BEFORE UPDATE` and `BEFORE DELETE` triggers (`trg_session_journal_no_update`, `trg_session_journal_no_delete`) enforce append-only immutability.

### Hash-Chain Preimage Formula

```json
{
  "at": 1767111000.123456,
  "event_id": 1,
  "frame_sha256": "<64-hex-or-null>",
  "game_frame": 120,
  "game_id": "tobu-tobu-girl-deluxe",
  "kind": "baseline",
  "payload": {},
  "prev_hash": "0000000000000000000000000000000000000000000000000000000000000000",
  "resident_id": "moss",
  "schema_version": 1,
  "seq": 0
}
```

Serialized with `json.dumps(preimage, sort_keys=True, separators=(",", ":"), ensure_ascii=True)` and hashed via UTF-8 SHA-256 to produce `entry_hash`.

### Redactable Text Store (`journal_text`) & Privacy Contract

Raw visitor/agent message text, per-message salt, raw visitor `request_id`, client IP/HMAC digests, bearer tokens, and raw ACP transcripts **never** enter `session_journal.payload_json` or JSONL exports.

For `visitor_message`, `agent_reply`, and `agent_speech`, `payload_json` stores only:

```json
{
  "message_id": 1,
  "reply_id": null,
  "request_id_sha256": "<64-hex-or-null>",
  "speaker": "Visitor",
  "text_sha256": "<sha256(text_salt + text)>"
}
```

Mutable message text, its random 16-byte hex `text_salt`, and `request_id` reside in `journal_text`, bounded to the documented 500-message retention cap (preserving unresolved `pending` visitor messages until resolved).

Operator redaction:

```bash
python -m arcade.journal redact --state-dir <resident-state-dir> --message-id <id>
python -m arcade.journal verify --state-dir <resident-state-dir>
```

Redaction atomically nulls `journal_text.text`, `journal_text.text_salt`, and `journal_text.request_id`, sets `redacted = 1` and `redacted_at`, and replaces `messages.text` with `"[redacted]"` without mutating `session_journal`, so `verify_chain()` stays green and redacted messages cannot be dictionary-confirmed against `text_sha256`.

### Frame Store (`journal_frames`) & Materialized Snapshots (`journal_snapshots`)

- `journal_frames` stores content-addressed `160×144` PNG blobs for `baseline`, `action_commit`, `game_switch`, and `checkpoint_recovered` events (never idle 15 Hz neutral ticks). Retention is bounded by `ARCADE_MAX_JOURNAL_FRAMES` (default `500`, validated `>= 10`) while always preserving frames referenced by `journal_snapshots`. Verification classifies missing pruned frames as `"pruned"` and fails closed on any retained blob whose SHA-256 mismatches.
- `journal_snapshots` materializes `(seq, game_id, location, game_frame, frame_sha256, last_action_json, recent_event_ids_json)` on `baseline`, `game_switch`, and every `K = 32` journal events so snapshot reconstruction runs in `O(log N + K)` = `O(1)` time.

### Canonical JSONL Export & Loader

`export_jsonl(source, dest, from_event_id=1, to_event_id=None)` writes canonical UTF-8 lines atomically (`0o600`, `os.fsync`, `os.replace`, parent dir `fsync`). Exports starting at `event_id > 1` prepend a `segment_header` record carrying `anchor_prev_hash` and `first_event_id`. `load_jsonl(path)` validates contiguous `event_id`s, `prev_hash` links, recomputed `entry_hash` values, and forbidden payload keys, raising `JournalIntegrityError` on any tampering.

---

## 2. Save-State Checkpoints (`<state_dir>/checkpoints/`)

`arcade/checkpoints.py` maintains an atomic ring (`ARCADE_MAX_CHECKPOINTS`, default `5`, dir mode `0o700`, file mode `0o600`) paired with the `current_integrity` seal row inside `world.sqlite`:

- Files: `slot-NNNNNN.state`, `slot-NNNNNN.png`, `manifest.json` (self-hashed with `manifest_sha256`, `schema_version: 1`), and `manifest.prev.json` (torn-manifest fallback).
- Write order: atomic `.state` (`fsync` + `os.replace`) → atomic `.png` → copy prior valid `manifest.json` to `manifest.prev.json` → atomic `manifest.json` → directory `fsync` → post-commit prune of obsolete slots and stale `.*.tmp.*` files.
- Non-fatal rotation: inside `Engine.act` and `Engine.choose_game`, checkpoint rotation runs strictly outside the SQLite/PyBoy rollback `try/except` block while still holding `Engine.lock`, catching `Exception`, logging a bounded structured warning to `stderr`, and setting `checkpoint_degraded = True` without desynchronizing SQLite and PyBoy.
- Startup integrity policy:
  1. Legacy v0.1 DB (`current` present, `current_integrity` missing): verifies ROM/core and PyBoy load, writes `current_integrity`, and rotates an initial slot if needed.
  2. Valid seal: skips boot-time rotation when the newest verified slot already matches `state_sha256` (zero crash-loop churn).
  3. Ahead-of-seal `current` (`(current.seq, current.frames) > (seal.seq, seal.frames)` and `load_state` succeeds, e.g., after a v0.1 rollback and v0.2 re-deploy): quarantines `current` untouched and fails closed with `CheckpointSealMismatchError`.
  4. Genuine corruption (unloadable `current`, invalid PNG, or unchanged/regressed `(seq, frames)` with SHA-256 mismatch): copies `current` aside to `quarantine-current-<utc>-<nonce>.{state,json}` (`0o600`), restores the newest verified matching slot from `manifest.json` (or `manifest.prev.json`), appends `checkpoint_recovered` to `session_journal`, and publishes live `phase="recovered"`.

Operator CLI (must run while the engine is stopped; `reseal` and `restore-latest` acquire `engine.lock` non-blocking and refuse while an engine process is live):

```bash
python -m arcade.checkpoints verify --state-dir <resident-state-dir>
python -m arcade.checkpoints reseal --state-dir <resident-state-dir>
python -m arcade.checkpoints restore-latest --state-dir <resident-state-dir>
```

---

## 3. Read-Only Spectator Replay HTTP & WebSocket API

All replay endpoints are strictly read-only (`GET` / read-only `WS`), served on private engine `:8790` via dedicated `mode=ro` (`PRAGMA query_only=ON`) SQLite connections with short per-query transactions (never acquiring `Engine.lock` or `Engine.db`) and exposed on public edge `:8791` through an isolated `replay_client` (`max_connections=8`), per-client token bucket (burst `10`, refill `5`/s → `429`), global in-flight semaphore (`8` → `429`), and frame-only `256`-entry LRU (never caching snapshot/list JSON containing redactable text):

| Public Edge Route | Private Engine Route | Semantics |
|---|---|---|
| `GET /arcade/api/replays` | `GET /api/replays` | Cursor-paginated event list (`cursor` regex `^[1-9][0-9]{0,9}:[0-9a-f]{16}$`, `limit` `1..100`, `kind`, `order=asc\|desc`). Redacted or expired message text returns `text: null, text_redacted: true`. |
| `GET /arcade/api/replays/timeline` | `GET /api/replays/timeline` | Downsampled timeline points (`from_event`, `to_event`, `buckets` `1..200`) with `head_hash` and incremental single-flight `chain_verified`. |
| `GET /arcade/api/replays/snapshot` | `GET /api/replays/snapshot` | `O(1)` reconstructed state at exact `event_id` XOR `seq` (400 if both/neither, 404 if missing). |
| `GET /arcade/api/replays/frame` | `GET /api/replays/frame` | SHA-256-verified `160×144` PNG with `X-Replay-Mode: true`, `X-Replay-Event-Id`, `X-Replay-Seq`, `X-Replay-Hash` (`404` if missing/pruned, `500` if corrupt). |
| `WS /arcade/api/replays/stream/{resident}` | `WS /api/replays/stream/{resident}` | Separate `replay_viewers` cap (`<= 16` total aligned across edge/engine, `<= 6`/IP on edge), strictly outside live `viewers` (never calls `/ingress/presence`). Binary packets: `!I` header length + JSON (`mode:"replay", phase:"replay"`) + PNG (`<= 262144` B). Bounded JSON commands (`<= 512` B): `pause`, `play`, `seek`, `step`. `60 s` idle timeout, `300 s` max lifetime (`1000`). |

### WebSocket Refusal Contract

- **Pre-accept refusals** (mismatched `Origin`, unknown resident, invalid query params, or viewer/per-IP cap overflow): closed before ASGI `accept()`, returning **HTTP `403`** over TCP handshake.
- **Post-accept protocol violations** (malformed/oversized `> 512` B/unknown op on replay socket; unexpected client frame on live socket): closed with WebSocket close code **`1008`**.

---

## 4. Offline Loopback Soak & Throughput Harness

Run deterministic offline loopback soak benchmarks with zero paid API calls:

```bash
# Fast functional integrity smoke check (also wired as step 7 of ./scripts/verify.sh)
.venv/bin/python scripts/benchmark_soak.py --mode smoke --report-only

# Quick soak enforcing strict latency and throughput budgets
.venv/bin/python scripts/benchmark_soak.py --mode quick --enforce-budgets

# Extended local soak
.venv/bin/python scripts/benchmark_soak.py --mode full --enforce-budgets --json-out /tmp/soak-full.json
```

Strict budgets enforced under `--enforce-budgets`:

- Public edge 2-hop live fanout latency: `p50 <= 150.0 ms`, `p95 <= 250.0 ms`, `p99 <= 400.0 ms`
- Frame integrity / PNG / monotonicity violations: `== 0` (always-on functional gate)
- Edge 13th same-IP WebSocket pre-accept cap refusal: HTTP `403` (always-on functional gate)
- Durable SQLite WAL (`synchronous=FULL`) journal writes: `>= 40.0 events/sec`, `p99 <= 150.0 ms`
- Hash-chain verification: `>= 2000.0 events/sec` and `chain_verified == true` (always-on functional gate)
- Concurrent replay API load: `0` HTTP `5xx` (always-on functional gate) and `p95 <= 150.0 ms`
