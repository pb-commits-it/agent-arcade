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

    def test_default_origin_is_loopback_and_rejects_drbee(self):
        legacy_host = 'dr' + 'bee.me'
        legacy_origin = 'https://' + legacy_host
        body = {'request_id': 'request-loopback-1', 'text': 'hello'}
        self.assertEqual(
            self.client.post('/arcade/api/messages', json=body, headers={'Origin': DEFAULT_ORIGIN}).status_code,
            200,
        )
        self.assertEqual(
            self.client.post('/arcade/api/messages', json=body, headers={'Origin': legacy_origin}).status_code,
            403,
        )
        self.assertEqual(
            self.client.get('/arcade/healthz', headers={'Host': legacy_host}).status_code,
            400,
        )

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
