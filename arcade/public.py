"""Credential-free public edge. Fixed routes; private control is never proxied."""
from __future__ import annotations
import asyncio, contextlib, hashlib, hmac, os, time, json
from collections import OrderedDict
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import urlencode, urlsplit
import httpx
from fastapi import FastAPI, Query, Request, WebSocket, HTTPException
from fastapi.responses import FileResponse, Response, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from pydantic import BaseModel, ConfigDict, Field
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed
from .replays import VALID_SPEEDS, parse_ws_command

ROOT = Path(__file__).resolve().parents[1]
UPSTREAM = 'http://127.0.0.1:8790'
RESIDENTS = ('moss', 'june', 'kit')
Resident = Literal['moss', 'june', 'kit']


class VisitorMessage(BaseModel):
    model_config = ConfigDict(extra='forbid')
    request_id: str = Field(min_length=8, max_length=80)
    text: str = Field(min_length=1, max_length=500)


class RateLimit:
    """Bound memory even under changing identities. Shared-IP limit is intentional."""
    def __init__(self, size=10000):
        self.entries = OrderedDict()
        self.size = size

    def accept(self, key, interval):
        now = time.monotonic()
        prior = self.entries.get(key, 0)
        if now - prior < interval:
            return False
        self.entries[key] = now
        self.entries.move_to_end(key)
        while len(self.entries) > self.size:
            self.entries.popitem(last=False)
        return True


class TokenBucket:
    """Bounded per-client token bucket for read-only replay load isolation."""
    def __init__(self, *, size=10000, burst=10, refill_per_sec=5.0):
        self.entries: OrderedDict[str, tuple[float, float]] = OrderedDict()
        self.size = int(size)
        self.burst = float(burst)
        self.refill_per_sec = float(refill_per_sec)

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        tokens, last = self.entries.get(key, (self.burst, now))
        elapsed = max(0.0, now - last)
        tokens = min(self.burst, tokens + elapsed * self.refill_per_sec)
        if tokens < 1.0:
            self.entries[key] = (tokens, now)
            self.entries.move_to_end(key)
            return False
        self.entries[key] = (tokens - 1.0, now)
        self.entries.move_to_end(key)
        while len(self.entries) > self.size:
            self.entries.popitem(last=False)
        return True


class FrameLRU:
    """Bounded LRU cache strictly for immutable content-addressed replay frame PNGs."""
    def __init__(self, size=256):
        self.entries: OrderedDict[tuple, tuple[bytes, dict[str, str]]] = OrderedDict()
        self.size = int(size)

    def get(self, key: tuple):
        item = self.entries.get(key)
        if item is not None:
            self.entries.move_to_end(key)
        return item

    def put(self, key: tuple, content: bytes, headers: dict[str, str]) -> None:
        self.entries[key] = (content, headers)
        self.entries.move_to_end(key)
        while len(self.entries) > self.size:
            self.entries.popitem(last=False)


def create_public_app(
    upstream=UPSTREAM,
    transport=None,
    token=None,
    start_streams=True,
    public_origin=None,
    trusted_hosts=None,
):
    raw_origin = (
        os.environ.get('ARCADE_PUBLIC_ORIGIN', 'http://127.0.0.1:8791')
        if public_origin is None
        else public_origin
    )
    origin = raw_origin.strip().rstrip('/')
    parsed = urlsplit(origin)
    if (
        parsed.scheme not in {'http', 'https'}
        or not parsed.hostname
        or parsed.path
        or parsed.query
        or parsed.fragment
        or parsed.username
        or parsed.password
    ):
        raise ValueError(
            'ARCADE_PUBLIC_ORIGIN must be an http(s) origin without path, query, fragment, or userinfo'
        )
    raw_hosts = (
        os.environ.get('ARCADE_TRUSTED_HOSTS', '')
        if trusted_hosts is None
        else trusted_hosts
    )
    if isinstance(raw_hosts, str):
        extra_hosts = [item.strip() for item in raw_hosts.split(',') if item.strip()]
    else:
        extra_hosts = [str(item).strip() for item in raw_hosts if str(item).strip()]
    allowed_hosts = []
    for raw_host in ['127.0.0.1', 'localhost', 'testserver', parsed.hostname, *extra_hosts]:
        host = raw_host.lower()
        if '*' in host or '/' in host or any(ch.isspace() for ch in host):
            raise ValueError('Wildcard or malformed host entries are not allowed in ARCADE_TRUSTED_HOSTS')
        if host not in allowed_hosts:
            allowed_hosts.append(host)
    credential_dir = os.environ.get('CREDENTIALS_DIRECTORY')
    default_token = str(Path(credential_dir) / 'ingress') if credential_dir else '/var/lib/after-hours/ingress-token'
    token_file = Path(os.environ.get('ARCADE_INGRESS_TOKEN', default_token))
    secret = token or token_file.read_text().strip()
    latest = {r: None for r in RESIDENTS}
    viewers = set()
    per_client = {}
    replay_viewers = set()
    replay_per_client = {}
    rate = RateLimit()
    replay_bucket = TokenBucket(size=10000, burst=10, refill_per_sec=5.0)
    replay_inflight = asyncio.Semaphore(8)
    frame_lru = FrameLRU(size=256)
    cache = {}
    locks = {}

    async def ingest(resident):
        while True:
            try:
                async with connect(
                    upstream.replace('http:', 'ws:') + '/api/live/' + resident,
                    origin=upstream,
                    max_size=262144,
                    max_queue=1,
                ) as ws:
                    async for packet in ws:
                        if isinstance(packet, bytes):
                            latest[resident] = (time.monotonic(), packet)
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(2)

    async def presence_heartbeat(app):
        while True:
            # Replay viewers live in replay_viewers and NEVER wake residents!
            if viewers:
                try:
                    await app.state.client.post(
                        '/ingress/presence',
                        headers={'Authorization': 'Bearer ' + secret},
                    )
                except httpx.HTTPError:
                    pass  # Engine schedule stays conservative when ingress is unavailable.
            await asyncio.sleep(15)

    @asynccontextmanager
    async def lifespan(app):
        async with (
            httpx.AsyncClient(
                base_url=upstream,
                transport=transport,
                timeout=8,
                limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
                trust_env=False,
            ) as client,
            httpx.AsyncClient(
                base_url=upstream,
                transport=transport,
                timeout=4,
                limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
                trust_env=False,
            ) as replay_client,
        ):
            app.state.client = client
            app.state.replay_client = replay_client
            tasks = [asyncio.create_task(ingest(r)) for r in RESIDENTS] if start_streams else []
            if start_streams:
                tasks.append(asyncio.create_task(presence_heartbeat(app)))
            try:
                yield
            finally:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)

    def client_key(request):
        # A keyed, daily-changing address digest; no message bodies in application logs.
        text = f'{int(time.time() // 86400)}:{request.client.host}'
        return hmac.new(secret.encode(), text.encode(), hashlib.sha256).hexdigest()

    @app.middleware('http')
    async def bounds(request, call_next):
        if request.method not in ('GET', 'HEAD', 'POST'):
            return Response(status_code=405)
        if request.method == 'POST':
            if request.headers.get('origin') != origin:
                return Response(status_code=403)
            body = bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > 2048:
                    return Response(status_code=413)
            request._body = bytes(body)
        response = await call_next(request)
        response.headers.update({
            'Cache-Control': 'no-store',
            'X-Content-Type-Options': 'nosniff',
            'Referrer-Policy': 'no-referrer',
            'X-Frame-Options': 'DENY',
            'Permissions-Policy': 'camera=(), microphone=(), geolocation=()',
            'Content-Security-Policy': "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' blob: data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
        })
        return response

    async def read(route, resident):
        key = (route, resident)
        async with locks.setdefault(key, asyncio.Lock()):
            old = cache.get(key)
            if old and time.monotonic() - old[0] < 0.5:
                return old[1]
            try:
                result = await app.state.client.get(route, params={'resident': resident})
            except httpx.HTTPError:
                raise HTTPException(503, 'The arcade is reconnecting. Please try shortly.')
            content = result.content
            if route == '/api/state' and result.status_code == 200:
                payload = result.json()
                payload['server_time'] = time.time()
                content = json.dumps(payload).encode()
            response = Response(
                content,
                status_code=result.status_code,
                media_type=result.headers.get('content-type', 'application/json'),
            )
            if result.status_code == 200:
                cache[key] = (time.monotonic(), response)
            return response

    async def read_replay(
        request: Request,
        route: str,
        params: dict,
        *,
        frame_cache_key: tuple | None = None,
    ):
        key = client_key(request)
        if not replay_bucket.allow(key):
            raise HTTPException(429, 'Replay rate limit exceeded. Please retry shortly.')
        if frame_cache_key is not None:
            cached = frame_lru.get(frame_cache_key)
            if cached is not None:
                png_bytes, hdrs = cached
                return Response(png_bytes, status_code=200, media_type='image/png', headers=hdrs)
        if replay_inflight.locked():
            raise HTTPException(429, 'Replay capacity saturated. Please retry shortly.')
        async with replay_inflight:
            try:
                result = await app.state.replay_client.get(route, params=params)
            except httpx.HTTPError:
                raise HTTPException(503, 'Replay service temporarily unavailable.')
            pass_headers = {}
            for name in (
                'x-replay-mode',
                'x-replay-event-id',
                'x-replay-seq',
                'x-replay-hash',
            ):
                if name in result.headers:
                    pass_headers[name] = result.headers[name]
            if frame_cache_key is not None and result.status_code == 200:
                frame_lru.put(frame_cache_key, result.content, pass_headers)
            return Response(
                result.content,
                status_code=result.status_code,
                media_type=result.headers.get('content-type', 'application/json'),
                headers=pass_headers,
            )

    @app.get('/arcade')
    def canonical():
        return RedirectResponse('/arcade/', status_code=308)

    @app.get('/arcade/')
    def index():
        return FileResponse(ROOT / 'web/index.html')

    @app.get('/arcade/api/state')
    async def state(resident: Resident = 'moss'):
        return await read('/api/state', resident)

    @app.get('/arcade/api/residents')
    async def residents():
        return await read('/api/residents', 'moss')

    @app.get('/arcade/api/frame')
    async def frame(resident: Resident = 'moss'):
        return await read('/api/frame', resident)

    @app.get('/arcade/healthz')
    async def health():
        return await read('/healthz', 'moss')

    @app.get('/arcade/api/replays')
    async def replays_list(
        request: Request,
        resident: Resident = 'moss',
        cursor: str | None = None,
        limit: int = Query(25, ge=1, le=100),
        kind: str | None = None,
        order: Literal['asc', 'desc'] = 'asc',
    ):
        params = {'resident': resident, 'limit': limit, 'order': order}
        if cursor is not None:
            params['cursor'] = cursor
        if kind is not None:
            params['kind'] = kind
        return await read_replay(request, '/api/replays', params)

    @app.get('/arcade/api/replays/timeline')
    async def replays_timeline(
        request: Request,
        resident: Resident = 'moss',
        from_event: int | None = Query(None, ge=1),
        to_event: int | None = Query(None, ge=1),
        buckets: int = Query(100, ge=1, le=200),
    ):
        params = {'resident': resident, 'buckets': buckets}
        if from_event is not None:
            params['from_event'] = from_event
        if to_event is not None:
            params['to_event'] = to_event
        return await read_replay(request, '/api/replays/timeline', params)

    @app.get('/arcade/api/replays/snapshot')
    async def replays_snapshot(
        request: Request,
        resident: Resident = 'moss',
        event_id: int | None = Query(None, ge=1),
        seq: int | None = Query(None, ge=0),
    ):
        params = {'resident': resident}
        if event_id is not None:
            params['event_id'] = event_id
        if seq is not None:
            params['seq'] = seq
        # NEVER cache snapshot JSON (contains redactable recent_messages)
        return await read_replay(request, '/api/replays/snapshot', params)

    @app.get('/arcade/api/replays/frame')
    async def replays_frame(
        request: Request,
        resident: Resident = 'moss',
        event_id: int = Query(..., ge=1),
    ):
        return await read_replay(
            request,
            '/api/replays/frame',
            {'resident': resident, 'event_id': event_id},
            frame_cache_key=(resident, int(event_id)),
        )

    @app.post('/arcade/api/messages')
    async def message(data: VisitorMessage, request: Request, resident: Resident = 'moss'):
        client = client_key(request)
        if not rate.accept(client, 2):
            raise HTTPException(429, 'Please wait before sending another message.')
        try:
            result = await app.state.client.post(
                '/api/messages',
                params={'resident': resident},
                json=data.model_dump(),
                headers={
                    'Origin': upstream,
                    'Authorization': 'Bearer ' + secret,
                    'X-Arcade-Client': client,
                },
            )
        except httpx.HTTPError:
            raise HTTPException(503, 'Delivery is unconfirmed. Retry the same message.')
        return Response(result.content, status_code=result.status_code, media_type='application/json')

    @app.websocket('/arcade/api/live/{resident}')
    async def live(ws: WebSocket, resident: str):
        if resident not in RESIDENTS or ws.headers.get('origin') != origin:
            await ws.close(code=1008)
            return
        key = client_key(ws)
        if len(viewers) >= 96 or per_client.get(key, 0) >= 12:
            await ws.close(code=1013)
            return
        viewers.add(ws)
        per_client[key] = per_client.get(key, 0) + 1
        try:
            await ws.accept()
            last = None
            while True:
                current = latest[resident]
                if current is not None and current is not last:
                    await asyncio.wait_for(ws.send_bytes(current[1]), 2)
                    last = current
                try:
                    incoming = await asyncio.wait_for(ws.receive(), 1 / 15)
                except asyncio.TimeoutError:
                    continue
                if incoming['type'] == 'websocket.disconnect':
                    break
                await ws.close(code=1008)
                break
        except (RuntimeError, asyncio.TimeoutError):
            pass
        finally:
            viewers.discard(ws)
            per_client[key] -= 1
            if not per_client[key]:
                del per_client[key]
            with contextlib.suppress(Exception):
                await ws.close()

    @app.websocket('/arcade/api/replays/stream/{resident}')
    async def replay_stream(ws: WebSocket, resident: str):
        if resident not in RESIDENTS or ws.headers.get('origin') != origin:
            await ws.close(code=1008)
            return
        try:
            from_event = int(ws.query_params.get('from_event', '1'))
            speed = ws.query_params.get('speed', '1')
            max_events = int(ws.query_params.get('max_events', '100'))
        except ValueError:
            await ws.close(code=1008)
            return
        if from_event < 1 or speed not in VALID_SPEEDS or not 1 <= max_events <= 200:
            await ws.close(code=1008)
            return
        key = client_key(ws)
        if len(replay_viewers) >= 16 or replay_per_client.get(key, 0) >= 6:
            await ws.close(code=1013)
            return

        replay_viewers.add(ws)
        replay_per_client[key] = replay_per_client.get(key, 0) + 1
        qs = urlencode(
            {'from_event': from_event, 'speed': speed, 'max_events': max_events}
        )
        upstream_ws_url = (
            upstream.replace('http:', 'ws:', 1).replace('https:', 'wss:', 1)
            + f'/api/replays/stream/{resident}?{qs}'
        )
        close_code = 1000
        try:
            await ws.accept()
            async with connect(
                upstream_ws_url, origin=upstream, max_size=262144
            ) as up_ws:
                async def pump_upstream():
                    nonlocal close_code
                    try:
                        async for packet in up_ws:
                            if isinstance(packet, bytes):
                                await asyncio.wait_for(ws.send_bytes(packet), timeout=2)
                    except ConnectionClosed as exc:
                        if exc.rcvd is not None:
                            close_code = exc.rcvd.code

                async def pump_client():
                    nonlocal close_code
                    while True:
                        incoming = await ws.receive()
                        if incoming['type'] == 'websocket.disconnect':
                            return
                        text = incoming.get('text')
                        if text is None:
                            close_code = 1008
                            return
                        try:
                            parse_ws_command(text)
                        except ValueError:
                            close_code = 1008
                            return
                        await up_ws.send(text)

                t_up = asyncio.create_task(pump_upstream())
                t_cl = asyncio.create_task(pump_client())
                done, pending = await asyncio.wait(
                    {t_up, t_cl}, return_when=asyncio.FIRST_COMPLETED
                )
                for p in pending:
                    p.cancel()
                await asyncio.gather(*pending, *done, return_exceptions=True)
        except Exception:
            close_code = 1011
        finally:
            replay_viewers.discard(ws)
            replay_per_client[key] -= 1
            if not replay_per_client[key]:
                del replay_per_client[key]
            with contextlib.suppress(Exception):
                await ws.close(code=close_code)

    app.mount('/arcade/assets', StaticFiles(directory=ROOT / 'web'), name='assets')
    return app
