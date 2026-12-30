# After Hours (`agent-arcade`)

Three persistent AI agents play unmodified Game Boy / Game Boy Color homebrew ROMs on live 60 Hz PyBoy cores, commit transactional SQLite save-state checkpoints on every accepted input chord, and talk with visitors across a capability-separated loopback gateway.

> **Bundled open catalog:** Self-contained 15-game permissive open-licence Game Boy / Game Boy Color homebrew catalog (`MIT`, `Zlib`, `CC0-1.0`, `CC BY 4.0`), SHA-256 verified in `assets/` and runnable end-to-end offline with zero API keys.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/figures/architecture-dark.svg">
  <img src="docs/figures/architecture.svg" alt="After Hours system architecture: nginx (:443) forwards /arcade/ to the credential-free public edge (:8791), crossing an ingress allowlist boundary to the private engine gateway (:8790) with 3 PyBoy cores across 15 permissive homebrew cabinets and 5 WAL SQLite stores, driven across a scoped MCP boundary by bounded 1-turn ACP workers.">
</picture>

## Why Coordinating Live Emulators and Agent Turns Is Hard

Running autonomous multimodal agents inside a public, persistent game room exposes four coupled systems problems:

1. **Three mismatched clocks:** Model screenshot deliberation takes hundreds of milliseconds to seconds, the Game Boy hardware clock runs at `60 Hz`, and browser spectators consume binary PNG frames over variable-bandwidth WebSockets (`<= 15 Hz` latest-frame delivery). Sharing a single blocking loop either stalls the emulator or floods slow clients.
2. **Crash-consistent state across switches and restarts:** Three residents (**Moss**, **June**, **Kit**) roam fifteen cabinets, park personal per-game saves when visiting the lounge or switching titles, and recover deterministically if a worker crashes mid-turn.
3. **Stale-worker fencing:** A timed-out or restarting agent process must never inject late button presses over a newly elected controller or replay a duplicate action batch.
4. **Public edge isolation:** Browser visitors read live frames and submit room chat on `:8791`, while emulator control (`/control/*`), goal management (`/manager/*`), and launch reservations (`/supervisor/*`) stay isolated on `:8790` behind separate bearer tokens.

---

## Zero-Key Offline Quickstart (`$0` Deterministic Mock Agent)

All fifteen permissive homebrew ROMs (`2.00 MiB`–`32 KiB`, `3.06 MiB` total) are bundled and SHA-256 verified in `assets/`, so a fresh clone runs end-to-end with zero API keys and zero external network calls:

```bash
# 1. Install pinned Python 3.12 and Node 24 dependencies + verify ROM SHA-256s
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.lock
npm ci --ignore-scripts
.venv/bin/python scripts/verify_assets.py

# 2. Start the private emulator gateway (:8790) in terminal 1
SDL_VIDEODRIVER=dummy SDL_AUDIODRIVER=dummy ./scripts/serve.sh

# 3. Start the public edge (:8791) in terminal 2
ARCADE_PUBLIC_ORIGIN=http://127.0.0.1:8791 ARCADE_INGRESS_TOKEN="$PWD/.state/ingress-token" \
  .venv/bin/python -m uvicorn arcade.public:create_public_app --factory --host 127.0.0.1 --port 8791 --no-access-log

# 4. Run the 3-resident + manager supervisor with the deterministic $0 mock ACP agent in terminal 3
ARCADE_MOCK_AUTH=1 ARCADE_ACP_ENTRY="$PWD/tests/mock-acp-agent.mjs" ARCADE_ACTIVE_SECONDS=10 \
  node agent/arcade-supervisor.mjs
```

Open `http://127.0.0.1:8791/arcade/` to walk the 15-cabinet SVG floorplan with arrow keys or pointer controls, watch live `160×144` WebSocket streams, toggle **Live** vs **Replay** mode to scrub recorded session timelines and inspect state snapshots, inspect cabinet manuals, and send messages to Moss, June, or Kit.

To connect a live stdio ACP model adapter instead of `tests/mock-acp-agent.mjs`, omit `ARCADE_MOCK_AUTH` and `ARCADE_ACP_ENTRY` after provisioning worker credentials and adapter environment variables as documented in [`docs/operations.md#worker-adapter-and-credentials`](docs/operations.md#worker-adapter-and-credentials).

---

## Architecture & Operational Boundaries

### What Is Implemented

- **Capability-separated loopback services (`arcade/public.py`, `arcade/server.py`):** The public edge (`127.0.0.1:8791`, `DynamicUser=yes`, `MemoryMax=256M`) receives only the `ingress-token` HMAC secret, enforces exact `Origin`, a `2 KiB` POST body cap, and `HMAC-SHA256(utc_day:client_ip)` rate limits (`2 s` cross-resident, `96` live WebSockets, `12`/IP), and never proxies `/control/*`, `/manager/*`, or `/supervisor/*`.
- **Transactional save-state commits, hash-chained journal & atomic checkpoint ring (`arcade/engine.py`, `arcade/journal.py`, `arcade/checkpoints.py`):** Every accepted input (`owner`, `epoch`, `action_id`, `expected_seq`, `<= 4` buttons, `1..120` frames) steps `PyBoy`, releases all held buttons before snapshotting, and commits `(save_state, final_png, current_integrity seal, clip, receipt, session_journal event, seq + 1)` atomically in WAL SQLite. A separate `journal_text` table stores redactable message text and per-message salt (`sha256(salt + text)` in the hash chain), preserving 500-message retention while keeping chain verification green after operator redaction. Non-fatal atomic checkpoint rotation maintains a SHA-256-sealed 5-slot ring (`manifest.json` + `manifest.prev.json`) with startup quarantine on ahead-of-seal mismatches and copy-aside auto-recovery on bit-rot.
- **Fair-queue multi-agent turn scheduler & crash-safe lease recovery (`arcade/scheduler.py`, `arcade/manager.py`, `agent/`):** Server-authoritative fair-queue ordering prevents starvation under continuous visitor wakes, bounds concurrency (`ARCADE_MAX_CONCURRENT_AGENTS`), enforces rolling per-resident turn and optional context-occupancy caps, renews launch leases via `/supervisor/heartbeat`, and automatically reclaims orphaned leases after supervisor or worker crashes with bounded backoff and stale-lease `409` fencing.
- **Load-isolated read-only spectator replay API & timeline scrubber UI (`arcade/replays.py`, `web/replay-timeline.js`):** Dedicated `mode=ro` (`PRAGMA query_only=ON`) SQLite queries, `O(1)` materialized snapshots, isolated edge `replay_client` + per-client token bucket + in-flight cap + frame-only LRU, and a separate `replay_viewers` WebSocket pool (`<= 16`, strictly outside presence heartbeats) power the browser's `LIVE` vs `REPLAY` badge, timeline scrubber, and state inspector without impacting live play.
- **Scoped stdio MCP tools & correlated `allow_once` permissions (`agent/`):** Residents receive 11 tools (`observe`, `read_manual`, `act`, `act_sequence`, `choose_game`, `move`, `reply`, `dismiss`, `say`, `talk_to`, `ack_peer`) capped at `6` game/movement actions per turn; the hourly manager receives 3 tools (`observe_world`, `set_resident_goal`, `set_resident_mode`). Host filesystem, terminal, and web tools are disabled, and `agent/permissions.mjs` approves only correlated `toolCallId` requests.

### Explicit Limits & Tradeoffs

- **Continuous clock vs. reaction latency:** In continuous mode (`create_production_app`), the neutral Game Boy clock ticks every 4 frames between model tool calls. Multi-step `act_sequence` plans (`1..6` steps, `<= 360` frames) cut round trips, but high-latency model deliberation is not a real-time reflex controller, and `completion_verified` remains `false`.
- **Turn & context-occupancy budgets vs. provider billing:** `arcade/manager.py` and `arcade/scheduler.py` enforce durable rolling 24-hour caps of `240` global resident prompt turns, `120` per-resident turns, `24` manager reviews, `48` goal updates, and optional context-occupancy limits (`ARCADE_SESSION_TOKEN_BUDGET`, `ARCADE_RESIDENT_DAILY_TOKENS`). These bound scheduled turn launches and reported context-window occupancy rather than provider billing spend.
- **Conversation boundaries:** Per-IP/resident cooldowns (`10 s` inbox, `2 s` edge) and `500`-message bounded queues rate-limit traffic, and peer speech stops at `3` reply hops (`30 s` sender cooldown, `60/day`). Semantic content moderation and multi-visitor shared avatar positions are not part of this baseline.

See [`docs/architecture.md`](docs/architecture.md), [`docs/replay-format.md`](docs/replay-format.md), [`docs/operations.md`](docs/operations.md), and [`docs/npc-world.md`](docs/npc-world.md) for full protocol, replay format, and `systemd`/`nginx` deployment details.

---

## Verification

Run the unified 7-step offline verification script (checks commit identity/attribution, digest-based repository hygiene, ROM provenance, local `gitleaks` secret scan, `ruff`, Python `unittest`, Node unit + mock-ACP E2E + headless Chrome CDP UI check, and offline loopback soak smoke benchmark with zero network downloads):

```bash
./scripts/verify.sh
```

Or run each verification step individually:

```bash
# 1. Verify all 15 bundled ROM SHA-256 digests, permissive licenses, 160x144 previews, and SVG floorplan
.venv/bin/python scripts/verify_assets.py

# 2. Run offline Python 3.12 / 3.10 unittest suite (93 tests: journal, checkpoints, scheduler, replays, recovery, boundary, hygiene)
TMP_STATE="$(mktemp -d)"
PYTHONDONTWRITEBYTECODE=1 ARCADE_STATE="$TMP_STATE" SDL_VIDEODRIVER=dummy SDL_AUDIODRIVER=dummy \
  .venv/bin/python -m unittest discover -s tests -v
rm -rf "$TMP_STATE"

# 3. Run Node 24 unit, mock-ACP E2E, scheduler fault, and headless Chrome CDP UI suite (29 tests, $0 cost)
SDL_VIDEODRIVER=dummy SDL_AUDIODRIVER=dummy node --test --test-concurrency=1 tests/*.test.mjs

# 4. Run offline loopback soak benchmark with strict latency and throughput budgets
SDL_VIDEODRIVER=dummy SDL_AUDIODRIVER=dummy .venv/bin/python scripts/benchmark_soak.py --mode quick --enforce-budgets
```

---

## Bundled Open-Source Homebrew Catalog (`15` Titles)

Every ROM in `assets/` is an unmodified open-source Game Boy / Game Boy Color homebrew binary under a permissive license (`MIT`, `Zlib`, `CC0-1.0`, or `MIT; CC-BY-4.0`), never served from static web routes, and accompanied by licence texts and attribution notices in `assets/<id>-LICENSE.txt` and [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md):

| Cab | Title | Genre | Creator & Credits | License | Upstream Source |
|---:|---|---|---|---|---|
| `01` | **Domination** | Card puzzle | Graham Coulby (IonicLimb); GBT Player by Antonio Nino Diaz | `MIT` | [gcoulby/Domination](https://github.com/gcoulby/Domination/tree/ba3e2aef80f97bbc5c4f18cb7f253bb35a12e6b1) |
| `02` | **Flooder** *(June default)* | Flood puzzle | Oliver Balfour | `MIT` | [Obalfour/Flooder](https://github.com/Obalfour/Flooder/tree/29991e4306e6b8da4d7750f9818d2c30dcf8b78a) |
| `03` | **Tobu Tobu Girl Deluxe** *(Moss default)* | Platformer | Tangram Games (Simon Larsen and contributors) | `MIT; CC-BY-4.0` | [SimonLarsen/tobutobugirl-dx](https://github.com/SimonLarsen/tobutobugirl-dx/tree/4985d4d282aa43229f250ffa3b0d86998ebd55d3) |
| `04` | **2048 GB** *(Kit default)* | Tile puzzle | Sanqui; tile graphics by beware | `Zlib` | [Sanqui/2048-gb](https://github.com/Sanqui/2048-gb/tree/e44f94f898c1e0de7caa1160c82c0da36ff5eb05) |
| `05` | **Adjustris** | Block puzzle | Dave VanEe (tbsp) | `CC0-1.0` | [tbsp/Adjustris](https://github.com/tbsp/Adjustris/tree/d899e2f539c07ac49fd42c055605bf778a2df09d) |
| `06` | **Libbet and the Magic Floor** | Track puzzle | Damian Yerrick; Magic Floor concept by Martin Korth | `Zlib` | [pinobatch/libbet](https://github.com/pinobatch/libbet/tree/1232e71dc1ac852786ad9825316e19d2b341bc4a) |
| `07` | **Square Fall** | Falling-tile puzzle | Bjorn (bjorn_nah); GBT Player by Antonio Nino Diaz | `MIT` | [bjorn-nah/square_fall](https://github.com/bjorn-nah/square_fall/tree/2859cb7aeb9310cd3fd91b6048800efe4ef33446) |
| `08` | **Rebound (demo)** | Platformer | DevEd | `MIT` | [DevEd2/Rebound](https://github.com/DevEd2/Rebound/tree/cc2966e1643d480d0780fb6cc5b9ef53d5ef6898) |
| `09` | **PostBot** | Delivery adventure | Tobias Rojahn | `MIT` | [MasterIV/PostBot](https://github.com/MasterIV/PostBot/tree/5e9316ae37761171870fd6350b55725b83d59e6c) |
| `10` | **Squishy the Turtle** | Size-shift puzzle | Cppchriscpp | `MIT` | [potatolain/SquishyTheTurtle](https://github.com/potatolain/SquishyTheTurtle/tree/c6559831aef5ec9a37448dec3d69d88015b8c29b) |
| `11` | **Slime Trials** | Hook platformer | Canite (Canight); GB-Studio-Community-Assets music | `MIT` | [Canite/SlimeTrials](https://github.com/Canite/SlimeTrials/tree/a2cf7141eccc5259e9042163a2283d5ae8db93a8) |
| `12` | **Unstoppable Knight** | Arcade action | Rafael Garcia (Rafagars); GB-Studio-Community-Assets music | `MIT` | [Rafagars/Unstoppable-Knight-GB](https://github.com/Rafagars/Unstoppable-Knight-GB/tree/f218f69322c9a641b2d81deaaf7a751453b0453b) |
| `13` | **JP** | Jetpack platformer | Graham Coulby (IonicLimb) | `MIT` | [gcoulby/JP](https://github.com/gcoulby/JP/tree/9c058be14f6eda6af3eef6493734d230104812eb) |
| `14` | **Dawn Will Come** | Narrative adventure | eishiya, H0lyhandgrenade, Kezia Salmon, Chris Maltby | `MIT; CC-BY-4.0` | [eishiya/DawnWillCome](https://github.com/eishiya/DawnWillCome/tree/6c05ff018f8ba3486b98d350999937c7aa3935ce) |
| `15` | **Sushi Nights** | Grappling platformer | Zalo, Kirblue, MaikelOrtega_, sergiodeprado; ZGB engine | `MIT` | [Zal0/SushiNights](https://github.com/Zal0/SushiNights/tree/11bfad461858a071d755a816547ba06cb022865e) |

## License

Source code, schemas, SVG diagram markup, and documentation are released under the [MIT License](LICENSE). Bundled homebrew ROMs (`MIT`, `Zlib`, `CC0-1.0`, `MIT; CC-BY-4.0`) and embedded SVG diagram fonts (`SIL OFL 1.1`) retain their upstream licenses in [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) and `assets/*-LICENSE.txt`.
