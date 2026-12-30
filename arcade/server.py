"""Private loopback emulator and control gateway. Public routes live in public.py."""

from __future__ import annotations
import contextlib, hashlib, json, os, secrets, uuid, asyncio, threading
from pathlib import Path
from typing import Literal
from fastapi import FastAPI, Query, Request, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import Response, FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from pydantic import BaseModel, ConfigDict, Field
from .engine import Engine, Conflict
from .inbox import AdmissionLimited
from .manager import Manager
from .conversations import Conversations
from .library import installed
from .replays import (
    ReplayCorruptionError,
    ReplayService,
    VALID_SPEEDS,
    parse_ws_command,
)

ROOT = Path(__file__).resolve().parents[1]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Lease(Strict):
    owner: str = Field(min_length=1, max_length=80)
    epoch: int = Field(ge=0)


class Claim(Strict):
    owner: str = Field(min_length=1, max_length=80)


class Action(Lease):
    action_id: str = Field(min_length=8, max_length=100)
    expected_seq: int = Field(ge=0)
    buttons: list[
        Literal["up", "down", "left", "right", "a", "b", "start", "select"]
    ] = Field(max_length=4)
    frames: int = Field(ge=1, le=120)


class InputStep(Strict):
    buttons: list[
        Literal["up", "down", "left", "right", "a", "b", "start", "select"]
    ] = Field(max_length=4)
    frames: int = Field(ge=1, le=120)


class InputPlan(Lease):
    plan_id: str = Field(min_length=8, max_length=80)
    expected_seq: int = Field(ge=0)
    steps: list[InputStep] = Field(min_length=1, max_length=6)


class GameChoice(Lease):
    request_id: str = Field(min_length=8, max_length=80)
    game_id: str = Field(min_length=1, max_length=80)


class Move(Lease):
    destination: Literal["cabinet", "lounge", "noticeboard"]


class Turn(Lease):
    actions: int = Field(ge=1, le=6)


class PeerSpeech(Lease):
    recipient: Literal["moss", "june", "kit"]
    request_id: str = Field(min_length=8, max_length=80)
    text: str = Field(min_length=1, max_length=500)
    reply_to: int | None = Field(default=None, ge=1)


class Speech(Lease):
    text: str = Field(min_length=1, max_length=600)


class Status(Lease):
    activity: Literal["playing", "waiting", "paused", "offline", "starting"]
    model: str = Field(max_length=80)
    service_tier_requested: str | None = Field(
        default=None, pattern=r"^[a-z0-9_-]{1,32}$"
    )
    effort: Literal["low", "medium"]
    turns: int = Field(ge=0)
    session_resumed: bool = False


class ResidentMode(Strict):
    resident: Literal["moss", "june", "kit"]
    mode: Literal["running", "paused"]
    expected_revision: int = Field(ge=0)


class Launch(Strict):
    owner: str = Field(min_length=8, max_length=80)
    request_id: str = Field(min_length=8, max_length=80)
    kind: Literal["resident", "manager"]
    subject: Literal["moss", "june", "kit", "manager"] | None = None


class SupervisorNext(Strict):
    owner: str = Field(min_length=8, max_length=80)
    request_id: str = Field(min_length=8, max_length=80)


class SupervisorHeartbeat(Strict):
    owner: str = Field(min_length=8, max_length=80)
    lease_id: str = Field(min_length=8, max_length=80)
    epoch: int = Field(ge=1)


class LifecycleResult(Strict):
    owner: str = Field(min_length=8, max_length=80)
    subject: Literal["moss", "june", "kit", "manager"]
    outcome: Literal["ok", "provider_limit", "provider_error", "runtime_error"]
    lease_id: str | None = Field(default=None, min_length=8, max_length=80)
    tokens_used: int = Field(default=0, ge=0, le=10_000_000)
    turns_used: int = Field(default=1, ge=0, le=100)


class ManagerGoal(Strict):
    request_id: str = Field(min_length=8, max_length=80)
    resident: Literal["moss", "june", "kit"]
    expected_revision: int = Field(ge=0)
    goal: str = Field(min_length=1, max_length=600)
    reason: str = Field(min_length=1, max_length=600)


class Message(Strict):
    request_id: str = Field(
        default_factory=lambda: str(uuid.uuid4()), min_length=8, max_length=80
    )
    text: str = Field(min_length=1, max_length=500)


class Reply(Lease):
    message_id: int = Field(ge=1)
    text: str = Field(min_length=1, max_length=600)


class Dismiss(Lease):
    message_id: int = Field(ge=1)


def create_app(state_dir=None, rom=None, continuous=False):
    state_dir = Path(state_dir or os.environ.get("ARCADE_STATE", ROOT / ".state"))
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    token_path = state_dir / "control-token"
    if not token_path.exists():
        fd = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_urlsafe(32))
    token = token_path.read_text().strip()
    manager_token_path = state_dir / "manager-token"
    if not manager_token_path.exists():
        fd = os.open(manager_token_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_urlsafe(32))
    manager_token = manager_token_path.read_text().strip()
    ingress_path = state_dir / "ingress-token"
    if not ingress_path.exists():
        fd = os.open(ingress_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f: f.write(secrets.token_urlsafe(32))
    ingress_token = ingress_path.read_text().strip()
    games, registry = installed()
    world_lock = threading.RLock()
    engine_games = {
        ident: {**g, "path": str(ROOT / "assets" / g["rom_file"])}
        for ident, g in games.items()
    }
    roots = {
        r.id: state_dir if r.id == "moss" else state_dir / "players" / r.id
        for r in registry.residents.values()
    }
    tokens = {"moss": token}
    for ident, root in roots.items():
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if ident == "moss":
            continue
        file = root / "control-token"
        if not file.exists():
            fd = os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(secrets.token_urlsafe(32))
        tokens[ident] = file.read_text().strip()
    if (
        rom is not None
        and hashlib.sha256(Path(rom).read_bytes()).hexdigest()
        != games[registry.residents["moss"].game_id]["sha256"]
    ):
        raise ValueError("ROM override must match Moss's manifest")

    @contextlib.asynccontextmanager
    async def lifespan(app):
        app.state.engines = {}
        try:
            for ident, resident in registry.residents.items():
                game = games[resident.game_id]
                app.state.engines[ident] = Engine(
                    roots[ident],
                    ROOT / "assets" / game["rom_file"],
                    realtime=True,
                    continuous=continuous,
                    resident_name=resident.name,
                    resident_id=ident,
                    games=engine_games,
                    game_id=resident.game_id,
                )
            def _fence_reaped(rec):
                worker = app.state.engines.get(rec.subject)
                if worker is not None:
                    worker.pause()

            app.state.replays = {
                ident: ReplayService(
                    roots[ident] / "world.sqlite",
                    resident_id=ident,
                    games=games,
                )
                for ident in registry.residents
            }
            app.state.manager = Manager(
                state_dir / "manager.sqlite",
                registry.residents,
                on_reap=_fence_reaped,
            )
            try:
                app.state.conversations = Conversations(
                    state_dir / "conversations.sqlite", registry.residents
                )
                try:
                    yield
                finally:
                    app.state.conversations.close()
            finally:
                app.state.manager.close()
        finally:
            for worker in app.state.engines.values():
                worker.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"]
    )

    def resident_id(request):
        ident = request.query_params.get("resident", "moss")
        if ident not in registry.residents:
            raise HTTPException(404, "Unknown resident")
        return ident

    def engine(request):
        return app.state.engines[resident_id(request)]

    def auth(request):
        if not secrets.compare_digest(
            request.headers.get("authorization", ""),
            "Bearer " + tokens[resident_id(request)],
        ):
            raise HTTPException(401, "Control authentication required.")

    @app.middleware("http")
    async def bounds(request, call_next):
        try:
            length = int(request.headers.get("content-length", "0"))
        except ValueError:
            return Response(status_code=400)
        if length < 0:
            return Response(status_code=400)
        if length > 8192:
            return Response(status_code=413)
        if request.method == "POST":
            body = bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > 8192:
                    return Response(status_code=413)
            request._body = bytes(body)
        if request.method == "POST":
            origin = request.headers.get("origin")
            if origin and origin != str(request.base_url).rstrip("/"):
                return Response(status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' blob: data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        return response

    @app.exception_handler(Conflict)
    async def conflict(request, exc):
        return Response(
            json.dumps({"detail": str(exc)}), 409, media_type="application/json"
        )

    @app.exception_handler(ValueError)
    async def invalid(request, exc):
        return Response(
            json.dumps({"detail": str(exc)}), 400, media_type="application/json"
        )

    @app.exception_handler(LookupError)
    async def not_found(request, exc):
        return Response(
            json.dumps({"detail": str(exc)}), 404, media_type="application/json"
        )

    @app.exception_handler(ReplayCorruptionError)
    async def replay_corrupt(request, exc):
        return Response(
            json.dumps({"detail": str(exc)}), 500, media_type="application/json"
        )

    viewers = set()
    replay_viewers = set()

    def cabinet_owner(game_id):
        for ident, worker in app.state.engines.items():
            with worker.lock:
                if (
                    worker.game_id == game_id
                    and worker.db.execute("SELECT location FROM world").fetchone()[0]
                    == "cabinet"
                ):
                    return ident
        return None

    def require_available(game_id, ident):
        occupant = cabinet_owner(game_id)
        if occupant is not None and occupant != ident:
            raise Conflict("Cabinet is occupied; choose an available game or wait")

    def game_for(request):
        return games[engine(request).game_id]

    def manager_auth(request):
        if not secrets.compare_digest(
            request.headers.get("authorization", ""), "Bearer " + manager_token
        ):
            raise HTTPException(401, "Manager authentication required.")

    @app.post("/manager/observe")
    def manager_observe(request: Request):
        manager_auth(request)
        return {
            "manager": app.state.manager.observe(),
            "residents": registry.public(),
            "games": [
                {"id": game["id"], "title": game["title"],
                 "genre": game.get("genre", "Homebrew")}
                for game in games.values()
            ],
            "players": {
                ident: worker.state() for ident, worker in app.state.engines.items()
            },
        }

    @app.post("/manager/mode")
    def manager_mode(data: ResidentMode, request: Request):
        manager_auth(request)
        return app.state.manager.set_mode(**data.model_dump())

    @app.post("/supervisor/tick")
    def supervisor_tick(data: Claim, request: Request):
        manager_auth(request)
        return app.state.manager.supervisor_tick(data.owner)

    @app.post("/supervisor/next")
    def supervisor_next(data: SupervisorNext, request: Request):
        manager_auth(request)
        return app.state.manager.next_eligible(**data.model_dump())

    @app.post("/supervisor/heartbeat")
    def supervisor_heartbeat(data: SupervisorHeartbeat, request: Request):
        manager_auth(request)
        return app.state.manager.heartbeat_lease(**data.model_dump())

    @app.post("/supervisor/reserve")
    def supervisor_reserve(data: Launch, request: Request):
        manager_auth(request)
        return app.state.manager.reserve_launch(**data.model_dump())

    @app.post("/supervisor/finish")
    def supervisor_finish(data: LifecycleResult, request: Request):
        manager_auth(request)
        return app.state.manager.finish(**data.model_dump())

    @app.post("/manager/goal")
    def manager_goal(data: ManagerGoal, request: Request):
        manager_auth(request)
        return app.state.manager.set_goal(**data.model_dump())

    @app.get("/api/residents")
    def residents():
        return {
            "residents": [
                {**r, "game_id": app.state.engines[r["id"]].game_id}
                for r in registry.public()
            ],
            "distinct_games_required": True,
        }

    @app.websocket("/api/live/{resident_id}")
    async def live(websocket: WebSocket, resident_id: str):
        expected = (
            "https://" if websocket.url.scheme == "wss" else "http://"
        ) + websocket.headers.get("host", "")
        if (
            resident_id not in registry.residents
            or websocket.headers.get("origin") != expected
        ):
            await websocket.close(code=1008)
            return
        if len(viewers) >= 32:
            await websocket.close(code=1013)
            return
        viewers.add(websocket)
        try:
            await websocket.accept()
            version = -1
            while True:
                current, packet = app.state.engines[resident_id].live.latest()
                if packet is not None and current != version:
                    await asyncio.wait_for(websocket.send_bytes(packet), timeout=2)
                    version = current
                # Also observes disconnects while the game clock is held.
                try:
                    message = await asyncio.wait_for(
                        websocket.receive(), timeout=1 / 15
                    )
                except asyncio.TimeoutError:
                    continue
                if message["type"] == "websocket.disconnect":
                    break
                await websocket.close(code=1008)
                break
        except (WebSocketDisconnect, asyncio.TimeoutError, RuntimeError):
            pass
        finally:
            viewers.discard(websocket)
            with contextlib.suppress(Exception):
                await websocket.close()

    @app.get("/api/replays")
    def replays_list(
        request: Request,
        cursor: str | None = None,
        limit: int = Query(25, ge=1, le=100),
        kind: str | None = None,
        order: Literal["asc", "desc"] = "asc",
    ):
        ident = resident_id(request)
        return app.state.replays[ident].list_events(
            cursor=cursor, limit=limit, kind=kind, order=order
        )

    @app.get("/api/replays/timeline")
    def replays_timeline(
        request: Request,
        from_event: int | None = Query(None, ge=1),
        to_event: int | None = Query(None, ge=1),
        buckets: int = Query(100, ge=1, le=200),
    ):
        ident = resident_id(request)
        return app.state.replays[ident].get_timeline(
            from_event=from_event, to_event=to_event, buckets=buckets
        )

    @app.get("/api/replays/snapshot")
    def replays_snapshot(
        request: Request,
        event_id: int | None = Query(None, ge=1),
        seq: int | None = Query(None, ge=0),
    ):
        ident = resident_id(request)
        return app.state.replays[ident].get_snapshot(event_id=event_id, seq=seq)

    @app.get("/api/replays/frame")
    def replays_frame(
        request: Request,
        event_id: int = Query(..., ge=1),
    ):
        ident = resident_id(request)
        png, ev_id, ev_seq, entry_hash = app.state.replays[ident].get_frame(event_id)
        return Response(
            png,
            media_type="image/png",
            headers={
                "X-Replay-Mode": "true",
                "X-Replay-Event-Id": str(ev_id),
                "X-Replay-Seq": str(ev_seq),
                "X-Replay-Hash": entry_hash,
                "Cache-Control": "no-store",
            },
        )

    @app.websocket("/api/replays/stream/{resident_id}")
    async def replay_stream(websocket: WebSocket, resident_id: str):
        expected = (
            "https://" if websocket.url.scheme == "wss" else "http://"
        ) + websocket.headers.get("host", "")
        if (
            resident_id not in registry.residents
            or websocket.headers.get("origin") != expected
        ):
            await websocket.close(code=1008)
            return
        try:
            from_event = int(websocket.query_params.get("from_event", "1"))
            speed_str = websocket.query_params.get("speed", "1")
            max_events = int(websocket.query_params.get("max_events", "100"))
        except ValueError:
            await websocket.close(code=1008)
            return
        if (
            from_event < 1
            or speed_str not in VALID_SPEEDS
            or not 1 <= max_events <= 200
        ):
            await websocket.close(code=1008)
            return
        if len(replay_viewers) >= 16:
            await websocket.close(code=1013)
            return

        idle_limit = max(
            0.5, float(os.environ.get("ARCADE_REPLAY_IDLE_SECONDS", "60"))
        )
        max_lifetime = max(
            1.0, float(os.environ.get("ARCADE_REPLAY_MAX_LIFETIME_SECONDS", "300"))
        )
        replay_viewers.add(websocket)
        try:
            await websocket.accept()
            loop = asyncio.get_running_loop()
            started_at = loop.time()
            last_activity = started_at
            service = app.state.replays[resident_id]
            cursor_ev = from_event
            speed = float(speed_str)
            playing = True
            emitted = 0
            send_now = True

            while True:
                now = loop.time()
                if now - started_at >= max_lifetime:
                    await websocket.close(code=1000)
                    break
                if now - last_activity >= idle_limit:
                    await websocket.close(code=1000)
                    break

                if send_now:
                    item = service.get_stream_packet(cursor_ev)
                    send_now = False
                    if item is not None:
                        packet, actual_ev, total_ev = item
                        cursor_ev = actual_ev
                        await asyncio.wait_for(websocket.send_bytes(packet), timeout=2)
                        emitted += 1
                        last_activity = loop.time()
                        if playing:
                            if emitted >= max_events or cursor_ev >= total_ev:
                                playing = False
                    else:
                        playing = False

                remaining_life = max(0.05, max_lifetime - (loop.time() - started_at))
                remaining_idle = max(0.05, idle_limit - (loop.time() - last_activity))
                wait_for_cmd = min(remaining_life, remaining_idle)
                if playing:
                    wait_for_cmd = min(wait_for_cmd, max(0.02, 0.35 / speed))

                try:
                    message = await asyncio.wait_for(
                        websocket.receive(), timeout=wait_for_cmd
                    )
                except asyncio.TimeoutError:
                    if playing:
                        cursor_ev += 1
                        send_now = True
                    continue

                if message["type"] == "websocket.disconnect":
                    break
                raw_text = message.get("text")
                if raw_text is None:
                    await websocket.close(code=1008)
                    break
                try:
                    cmd = parse_ws_command(raw_text)
                except ValueError:
                    await websocket.close(code=1008)
                    break

                last_activity = loop.time()
                op = cmd["op"]
                if op == "pause":
                    playing = False
                elif op == "play":
                    if "speed" in cmd:
                        speed = float(cmd["speed"])
                    playing = True
                    emitted = 0
                    send_now = True
                elif op == "seek":
                    cursor_ev = cmd["event_id"]
                    send_now = True
                elif op == "step":
                    playing = False
                    cursor_ev = max(1, cursor_ev + cmd["delta"])
                    send_now = True
        except (WebSocketDisconnect, asyncio.TimeoutError, RuntimeError):
            pass
        finally:
            replay_viewers.discard(websocket)
            with contextlib.suppress(Exception):
                await websocket.close()

    @app.get("/healthz")
    def health():
        return {"ok": True, "mode": os.environ.get("ARCADE_MODE", "local-development")}

    @app.get("/api/state")
    def state(request: Request):
        # Public occupancy is a snapshot, not an authority check. Read each core
        # once instead of reacquiring up to 45 core locks for the catalog.
        occupancy = {}
        for ident, worker in app.state.engines.items():
            with worker.lock:
                if worker.db.execute("SELECT location FROM world").fetchone()[0] == "cabinet":
                    occupancy[worker.game_id] = ident
        manager = app.state.manager.observe()
        return {
            **engine(request).state(),
            "peer_speech": app.state.conversations.recent(resident_id(request)),
            "manager_goals": manager["goals"],
            "lifecycle": next(r for r in manager["lifecycle"] if r["subject"] == resident_id(request)),
            "work_budget": manager["work_budget"]["resident"],
            "game": game_for(request)["title"],
            "game_info": game_for(request),
            "available_games": [
                {"id": g["id"], "title": g["title"], "occupant": occupancy.get(g["id"])}
                for g in games.values()
            ],
            "resident_id": resident_id(request),
            "resident_name": registry.residents[resident_id(request)].name,
            "mode": os.environ.get("ARCADE_MODE", "local-development"),
            "assistance": "Screenshots and public game instructions; no game memory reads",
            "completion_verified": False,
        }

    @app.get("/api/frame")
    def frame(request: Request):
        seq, png = engine(request).frame()
        return Response(
            png,
            media_type="image/png",
            headers={"X-Frame-Sequence": str(seq), "Cache-Control": "no-store"},
        )

    @app.get("/api/clip")
    def clip(request: Request):
        return Response(
            json.dumps(engine(request).clip()),
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/control/talk_to")
    def talk_to(data: PeerSpeech, request: Request):
        auth(request)
        with engine(request).lock:
            engine(request).check(data.owner, data.epoch)
            return app.state.conversations.send(
                sender=resident_id(request),
                **data.model_dump(exclude={"owner", "epoch"}),
            )

    @app.post("/control/peers")
    def peer_inbox(data: Lease, request: Request):
        auth(request)
        with engine(request).lock:
            engine(request).check(data.owner, data.epoch)
            return app.state.conversations.pending(resident_id(request))

    @app.post("/control/ack_peer")
    def acknowledge_peer(data: Dismiss, request: Request):
        auth(request)
        with engine(request).lock:
            engine(request).check(data.owner, data.epoch)
            return app.state.conversations.acknowledge(
                resident_id(request), data.message_id
            )

    @app.post("/control/inbox")
    def inbox(data: Lease, request: Request):
        auth(request)
        return engine(request).pending_messages(**data.model_dump())

    @app.post("/control/reply")
    def reply(data: Reply, request: Request):
        auth(request)
        return engine(request).resolve_message(**data.model_dump())

    @app.post("/control/dismiss")
    def dismiss(data: Dismiss, request: Request):
        auth(request)
        return engine(request).resolve_message(**data.model_dump())

    @app.post("/control/claim")
    def claim(data: Claim, request: Request):
        auth(request)
        return engine(request).claim(data.owner)

    @app.post("/control/heartbeat")
    def heartbeat(data: Lease, request: Request):
        auth(request)
        engine(request).heartbeat(**data.model_dump())
        return {"ok": True}

    @app.post("/control/pause")
    def pause(request: Request):
        auth(request)
        engine(request).pause()
        return {"paused": True}

    @app.post("/control/release")
    def release(data: Lease, request: Request):
        auth(request)
        with engine(request).lock:
            engine(request).check(data.owner, data.epoch)
            engine(request).pause()
        return {"paused": True}

    @app.post("/control/turn")
    def turn(data: Turn, request: Request):
        auth(request)
        engine(request).begin_turn(**data.model_dump())
        return {"ok": True}

    @app.post("/control/choose_game")
    def choose_game(data: GameChoice, request: Request):
        auth(request)
        with world_lock:
            require_available(data.game_id, resident_id(request))
            return engine(request).choose_game(**data.model_dump())

    @app.post("/control/move")
    def move(data: Move, request: Request):
        auth(request)
        with world_lock:
            if data.destination == "cabinet":
                require_available(engine(request).game_id, resident_id(request))
            return engine(request).move(**data.model_dump())

    @app.post("/control/act_sequence")
    def act_sequence(data: InputPlan, request: Request):
        auth(request)
        return engine(request).act_sequence(**data.model_dump())

    @app.post("/control/act")
    def act(data: Action, request: Request):
        auth(request)
        return engine(request).act(**data.model_dump())

    @app.post("/control/say")
    def say(data: Speech, request: Request):
        auth(request)
        with engine(request).lock:
            engine(request).check(data.owner, data.epoch)
            return engine(request).say(
                registry.residents[resident_id(request)].name, data.text, "agent"
            )

    @app.post("/control/status")
    def status(data: Status, request: Request):
        auth(request)
        with engine(request).lock:
            engine(request).check(data.owner, data.epoch)
            engine(request).set_status(data.model_dump(exclude={"owner", "epoch"}))
        return {"ok": True}

    @app.post("/ingress/presence")
    def visitor_presence(request: Request):
        if not secrets.compare_digest(request.headers.get("authorization", ""), "Bearer " + ingress_token):
            raise HTTPException(401, "Ingress authentication required")
        for ident in app.state.engines:
            app.state.manager.wake(ident)
        return {"ok": True}

    @app.post("/api/messages")
    def message(data: Message, request: Request):
        if request.headers.get("origin") != str(request.base_url).rstrip("/"):
            raise HTTPException(403, "Same-origin room messages only.")
        client = hashlib.sha256(request.client.host.encode()).hexdigest()
        supplied = request.headers.get("x-arcade-client", "")
        if supplied:
            if not secrets.compare_digest(request.headers.get("authorization", ""), "Bearer " + ingress_token):
                raise HTTPException(401, "Ingress authentication required")
            if len(supplied) != 64 or any(c not in "0123456789abcdef" for c in supplied):
                raise HTTPException(400, "Invalid client identifier")
            client = supplied
        try:
            receipt = engine(request).receive_message(
                data.request_id, data.text.strip(), client
            )
            app.state.manager.wake(resident_id(request))
            return receipt
        except AdmissionLimited as error:
            raise HTTPException(429, str(error))

    @app.get("/")
    def index():
        return FileResponse(ROOT / "web/index.html")

    app.mount("/assets", StaticFiles(directory=ROOT / "web"), name="web")
    return app


def create_production_app():
    return create_app(continuous=True)


class _LazyASGIApp:
    """Defer .state/ token creation and ROM verification until ASGI startup."""

    def __init__(self, factory):
        self._factory = factory
        self._app = None
        self._lock = threading.Lock()

    def _resolve(self):
        if self._app is None:
            with self._lock:
                if self._app is None:
                    self._app = self._factory()
        return self._app

    async def __call__(self, scope, receive, send):
        target = self._resolve()
        await target(scope, receive, send)


app = _LazyASGIApp(create_production_app)
