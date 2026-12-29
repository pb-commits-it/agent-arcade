"""Credential-free public edge. Fixed routes; private control is never proxied."""
from __future__ import annotations
import asyncio, contextlib, hashlib, hmac, os, time, json
from collections import OrderedDict
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
import httpx
from fastapi import FastAPI, Request, WebSocket, HTTPException
from fastapi.responses import FileResponse, Response, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from pydantic import BaseModel, ConfigDict, Field
from websockets.asyncio.client import connect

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
        self.entries = OrderedDict(); self.size = size
    def accept(self, key, interval):
        now = time.monotonic()
        prior = self.entries.get(key, 0)
        if now - prior < interval: return False
        self.entries[key] = now; self.entries.move_to_end(key)
        while len(self.entries) > self.size: self.entries.popitem(last=False)
        return True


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
    viewers = set(); per_client = {}; rate = RateLimit(); cache = {}; locks = {}

    async def ingest(resident):
        while True:
            try:
                async with connect(upstream.replace('http:', 'ws:') + '/api/live/' + resident,
                                   origin=upstream, max_size=262144, max_queue=1) as ws:
                    async for packet in ws:
                        if isinstance(packet, bytes): latest[resident] = (time.monotonic(), packet)
            except asyncio.CancelledError: raise
            except Exception: await asyncio.sleep(2)

    async def presence_heartbeat(app):
        while True:
            if viewers:
                try:
                    await app.state.client.post('/ingress/presence', headers={'Authorization': 'Bearer ' + secret})
                except httpx.HTTPError:
                    pass  # Engine schedule stays conservative when ingress is unavailable.
            await asyncio.sleep(15)

    @asynccontextmanager
    async def lifespan(app):
        async with httpx.AsyncClient(base_url=upstream, transport=transport, timeout=8,
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=8), trust_env=False) as client:
            app.state.client = client
            tasks = [asyncio.create_task(ingest(r)) for r in RESIDENTS] if start_streams else []
            if start_streams: tasks.append(asyncio.create_task(presence_heartbeat(app)))
            try: yield
            finally:
                for t in tasks: t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)

    def client_key(request):
        # A keyed, daily-changing address digest; no message bodies in application logs.
        text = f'{int(time.time() // 86400)}:{request.client.host}'
        return hmac.new(secret.encode(), text.encode(), hashlib.sha256).hexdigest()

    @app.middleware('http')
    async def bounds(request, call_next):
        if request.method not in ('GET', 'HEAD', 'POST'): return Response(status_code=405)
        if request.method == 'POST':
            if request.headers.get('origin') != origin: return Response(status_code=403)
            body = bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > 2048: return Response(status_code=413)
            request._body = bytes(body)
        response = await call_next(request)
        response.headers.update({
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
            'Referrer-Policy': 'no-referrer', 'X-Frame-Options': 'DENY',
            'Permissions-Policy': 'camera=(), microphone=(), geolocation=()',
            'Content-Security-Policy': "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' blob: data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"})
        return response

    async def read(route, resident):
        key = (route, resident)
        async with locks.setdefault(key, asyncio.Lock()):
            old = cache.get(key)
            if old and time.monotonic() - old[0] < .5: return old[1]
            try: result = await app.state.client.get(route, params={'resident': resident})
            except httpx.HTTPError: raise HTTPException(503, 'The arcade is reconnecting. Please try shortly.')
            content = result.content
            if route == '/api/state' and result.status_code == 200:
                payload = result.json(); payload['server_time'] = time.time()
                content = json.dumps(payload).encode()
            response = Response(content, status_code=result.status_code,
                                media_type=result.headers.get('content-type', 'application/json'))
            if result.status_code == 200: cache[key] = (time.monotonic(), response)
            return response

    @app.get('/arcade')
    def canonical(): return RedirectResponse('/arcade/', status_code=308)

    @app.get('/arcade/')
    def index(): return FileResponse(ROOT / 'web/index.html')

    @app.get('/arcade/api/state')
    async def state(resident: Resident = 'moss'): return await read('/api/state', resident)

    @app.get('/arcade/api/residents')
    async def residents(): return await read('/api/residents', 'moss')

    @app.get('/arcade/api/frame')
    async def frame(resident: Resident = 'moss'): return await read('/api/frame', resident)

    @app.get('/arcade/healthz')
    async def health(): return await read('/healthz', 'moss')

    @app.post('/arcade/api/messages')
    async def message(data: VisitorMessage, request: Request, resident: Resident = 'moss'):
        client = client_key(request)
        if not rate.accept(client, 2): raise HTTPException(429, 'Please wait before sending another message.')
        try:
            result = await app.state.client.post('/api/messages', params={'resident': resident},
                json=data.model_dump(), headers={'Origin': upstream, 'Authorization': 'Bearer ' + secret,
                                                'X-Arcade-Client': client})
        except httpx.HTTPError: raise HTTPException(503, 'Delivery is unconfirmed. Retry the same message.')
        return Response(result.content, status_code=result.status_code, media_type='application/json')

    @app.websocket('/arcade/api/live/{resident}')
    async def live(ws: WebSocket, resident: str):
        if resident not in RESIDENTS or ws.headers.get('origin') != origin:
            await ws.close(code=1008); return
        key = client_key(ws)
        if len(viewers) >= 96 or per_client.get(key, 0) >= 12:
            await ws.close(code=1013); return
        viewers.add(ws); per_client[key] = per_client.get(key, 0) + 1
        try:
            await ws.accept(); last = None
            while True:
                current = latest[resident]
                if current is not None and current is not last:
                    await asyncio.wait_for(ws.send_bytes(current[1]), 2); last = current
                try: incoming = await asyncio.wait_for(ws.receive(), 1 / 15)
                except asyncio.TimeoutError: continue
                if incoming['type'] == 'websocket.disconnect': break
                await ws.close(code=1008); break
        except (RuntimeError, asyncio.TimeoutError): pass
        finally:
            viewers.discard(ws); per_client[key] -= 1
            if not per_client[key]: del per_client[key]
            with contextlib.suppress(Exception): await ws.close()

    app.mount('/arcade/assets', StaticFiles(directory=ROOT / 'web'), name='assets')
    return app
