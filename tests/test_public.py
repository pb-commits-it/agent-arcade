import os, unittest, httpx
from unittest.mock import patch
from fastapi.testclient import TestClient
from arcade.public import create_public_app, RateLimit

DEFAULT_ORIGIN = 'http://127.0.0.1:8791'


class PublicBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        def handle(request):
            self.calls.append(request)
            return httpx.Response(200, json={'ok': True, 'status': 'pending'})
        self._env = patch.dict(os.environ, {}, clear=False)
        self._env.start()
        os.environ.pop('ARCADE_PUBLIC_ORIGIN', None)
        os.environ.pop('ARCADE_TRUSTED_HOSTS', None)
        self.client = TestClient(create_public_app(transport=httpx.MockTransport(handle), token='test-ingress', start_streams=False))
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self._env.stop()

    def test_controls_and_private_files_are_not_routed(self):
        for route in ['/control/claim','/manager/goal','/supervisor/tick','/supervisor/finish','/ingress/presence','/.state/control-token','/openapi.json','/assets/../arcade/server.py','/api/clip']:
            self.assertEqual(self.client.get('/arcade'+route).status_code,404,route)
        self.assertEqual(self.calls,[])

    def test_message_origin_size_and_authority(self):
        body={'request_id':'request-00001','text':'hello'}
        self.assertEqual(self.client.post('/arcade/api/messages',json=body).status_code,403)
        headers={'Origin':DEFAULT_ORIGIN,'Authorization':'Bearer attacker','X-Arcade-Client':'attacker'}
        self.assertEqual(self.client.post('/arcade/api/messages',json={**body,'owner':'intruder'},headers=headers).status_code,422)
        self.assertEqual(self.client.post('/arcade/api/messages',content=b'x'*2049,headers=headers).status_code,413)
        self.assertEqual(self.client.post('/arcade/api/messages?resident=kit',json=body,headers=headers).status_code,200)
        call=self.calls[-1]
        self.assertEqual(call.headers['authorization'],'Bearer test-ingress')
        self.assertEqual(len(call.headers['x-arcade-client']),64)
        self.assertEqual(call.url.params['resident'],'kit')
        self.assertEqual(self.client.post('/arcade/api/messages',json=body,headers=headers).status_code,429)

    def test_fixed_destination_and_read_coalescing(self):
        for _ in range(5): self.assertEqual(self.client.get('/arcade/api/state?resident=june&url=https://untrusted.example').status_code,200)
        self.assertEqual(len(self.calls),1)
        self.assertIsInstance(self.client.get('/arcade/api/state?resident=june').json()['server_time'],float)
        self.assertEqual(str(self.calls[0].url),'http://127.0.0.1:8790/api/state?resident=june')
        self.assertEqual(self.client.get('/arcade/api/state?resident=../../control').status_code,422)

    def test_sockets_reject_cross_origin_and_unknown_resident(self):
        from starlette.websockets import WebSocketDisconnect
        for path,origin in [('moss','https://untrusted.example'),('unknown',DEFAULT_ORIGIN)]:
            with self.assertRaises(WebSocketDisconnect):
                with self.client.websocket_connect('/arcade/api/live/'+path,headers={'Origin':origin}): pass

    def test_admission_memory_is_bounded(self):
        limit=RateLimit(size=3)
        for i in range(20): self.assertTrue(limit.accept(str(i),1))
        self.assertEqual(len(limit.entries),3)
        self.assertFalse(limit.accept('19',1))

    def test_default_origin_is_loopback_and_rejects_untrusted_origin(self):
        untrusted_host = 'untrusted.example'
        untrusted_origin = 'https://' + untrusted_host
        body = {'request_id': 'request-loopback-1', 'text': 'hello'}
        self.assertEqual(
            self.client.post('/arcade/api/messages', json=body, headers={'Origin': DEFAULT_ORIGIN}).status_code,
            200,
        )
        self.assertEqual(
            self.client.post('/arcade/api/messages', json=body, headers={'Origin': untrusted_origin}).status_code,
            403,
        )
        self.assertEqual(
            self.client.get('/arcade/healthz', headers={'Host': untrusted_host}).status_code,
            400,
        )

    def test_replay_routes_read_only_methods_and_rate_limit_isolation(self):
        # PUT/DELETE/PATCH -> 405
        for method in ('PUT', 'DELETE', 'PATCH'):
            self.assertEqual(
                self.client.request(method, '/arcade/api/replays').status_code, 405
            )
        # POST without matching origin -> 403
        self.assertEqual(
            self.client.post('/arcade/api/replays', json={}).status_code, 403
        )
        # POST with matching origin against GET-only replay route -> 405
        self.assertEqual(
            self.client.post(
                '/arcade/api/replays', json={}, headers={'Origin': DEFAULT_ORIGIN}
            ).status_code,
            405,
        )
        # Burst 10 succeeds, 11th returns 429 while /arcade/api/state remains 200 OK
        codes = [
            self.client.get('/arcade/api/replays?resident=moss').status_code
            for _ in range(12)
        ]
        self.assertIn(200, codes)
        self.assertIn(429, codes)
        self.assertEqual(self.client.get('/arcade/api/state?resident=moss').status_code, 200)
        self.assertEqual(self.client.get('/arcade/healthz').status_code, 200)

    def test_replay_frame_lru_only_caches_frames_not_snapshots(self):
        counter = {'snap': 0, 'frame': 0}

        def handle(request):
            if request.url.path == '/api/replays/snapshot':
                counter['snap'] += 1
                return httpx.Response(200, json={'mode': 'replay', 'call': counter['snap']})
            if request.url.path == '/api/replays/frame':
                counter['frame'] += 1
                return httpx.Response(
                    200,
                    content=b'\x89PNG\r\n\x1a\nFRAME',
                    headers={'content-type': 'image/png', 'x-replay-mode': 'true'},
                )
            return httpx.Response(200, json={'ok': True})

        app = create_public_app(
            transport=httpx.MockTransport(handle),
            token='test-ingress',
            start_streams=False,
        )
        with TestClient(app) as c:
            s1 = c.get('/arcade/api/replays/snapshot?resident=moss&event_id=1').json()
            s2 = c.get('/arcade/api/replays/snapshot?resident=moss&event_id=1').json()
            self.assertEqual(s1['call'], 1)
            self.assertEqual(s2['call'], 2)  # NEVER cached!

            f1 = c.get('/arcade/api/replays/frame?resident=moss&event_id=1')
            f2 = c.get('/arcade/api/replays/frame?resident=moss&event_id=1')
            self.assertEqual(f1.status_code, 200)
            self.assertEqual(f2.status_code, 200)
            self.assertEqual(counter['frame'], 1)  # Frame PNG cached in LRU!

    def test_custom_origin_and_trusted_hosts_env(self):
        def handle(request):
            return httpx.Response(200, json={'ok': True, 'status': 'pending'})
        with patch.dict(
            os.environ,
            {
                'ARCADE_PUBLIC_ORIGIN': 'https://arcade.example.com',
                'ARCADE_TRUSTED_HOSTS': 'alt.example.com',
            },
            clear=False,
        ):
            app = create_public_app(
                transport=httpx.MockTransport(handle),
                token='test-ingress',
                start_streams=False,
            )
            with TestClient(app) as client:
                body = {'request_id': 'request-custom-01', 'text': 'hello'}
                self.assertEqual(
                    client.get('/arcade/healthz', headers={'Host': 'arcade.example.com'}).status_code,
                    200,
                )
                self.assertEqual(
                    client.post(
                        '/arcade/api/messages',
                        json=body,
                        headers={'Host': 'arcade.example.com', 'Origin': 'https://arcade.example.com'},
                    ).status_code,
                    200,
                )
                self.assertEqual(
                    client.post(
                        '/arcade/api/messages',
                        json=body,
                        headers={'Host': 'arcade.example.com', 'Origin': DEFAULT_ORIGIN},
                    ).status_code,
                    403,
                )
                self.assertEqual(
                    client.get('/arcade/healthz', headers={'Host': 'alt.example.com'}).status_code,
                    200,
                )
                self.assertEqual(
                    client.get('/arcade/healthz', headers={'Host': 'evil.example'}).status_code,
                    400,
                )

        with patch.dict(os.environ, {'ARCADE_TRUSTED_HOSTS': '*'}, clear=False):
            with self.assertRaises(ValueError):
                create_public_app(
                    transport=httpx.MockTransport(handle),
                    token='test-ingress',
                    start_streams=False,
                )

        with patch.dict(os.environ, {'ARCADE_PUBLIC_ORIGIN': 'ftp://arcade.example.com'}, clear=False):
            with self.assertRaises(ValueError):
                create_public_app(
                    transport=httpx.MockTransport(handle),
                    token='test-ingress',
                    start_streams=False,
                )
