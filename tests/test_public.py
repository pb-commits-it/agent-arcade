import unittest, httpx
from fastapi.testclient import TestClient
from arcade.public import create_public_app, RateLimit

class PublicBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        def handle(request):
            self.calls.append(request)
            return httpx.Response(200, json={'ok': True, 'status': 'pending'})
        self.client = TestClient(create_public_app(transport=httpx.MockTransport(handle), token='test-ingress', start_streams=False))
        self.client.__enter__()
    def tearDown(self): self.client.__exit__(None,None,None)
    def test_controls_and_private_files_are_not_routed(self):
        for route in ['/control/claim','/manager/goal','/supervisor/tick','/supervisor/finish','/ingress/presence','/.state/control-token','/openapi.json','/assets/../arcade/server.py','/api/clip']:
            self.assertEqual(self.client.get('/arcade'+route).status_code,404,route)
        self.assertEqual(self.calls,[])
    def test_message_origin_size_and_authority(self):
        body={'request_id':'request-00001','text':'hello'}
        self.assertEqual(self.client.post('/arcade/api/messages',json=body).status_code,403)
        headers={'Origin':'https://drbee.me','Authorization':'Bearer attacker','X-Arcade-Client':'attacker'}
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
        for path,origin in [('moss','https://untrusted.example'),('unknown','https://drbee.me')]:
            with self.assertRaises(WebSocketDisconnect):
                with self.client.websocket_connect('/arcade/api/live/'+path,headers={'Origin':origin}): pass
    def test_admission_memory_is_bounded(self):
        limit=RateLimit(size=3)
        for i in range(20): self.assertTrue(limit.accept(str(i),1))
        self.assertEqual(len(limit.entries),3)
        self.assertFalse(limit.accept('19',1))
