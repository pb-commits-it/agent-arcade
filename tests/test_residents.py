import tempfile, unittest
from pathlib import Path
from fastapi.testclient import TestClient
from arcade.server import create_app


class ResidentTests(unittest.TestCase):
    def test_controls_frames_inboxes_and_saves_are_independent(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            with TestClient(create_app(root)) as c:
                headers = {
                    ident: {
                        "Authorization": "Bearer "
                        + (
                            root
                            / (
                                "control-token"
                                if ident == "moss"
                                else f"players/{ident}/control-token"
                            )
                        ).read_text()
                    }
                    for ident in ["moss", "june", "kit"]
                }
                before = {
                    ident: c.get("/api/frame?resident=" + ident).content
                    for ident in headers
                }
                self.assertEqual(len(set(before.values())), 3)
                self.assertEqual(
                    c.post(
                        "/control/claim?resident=june",
                        json={"owner": "wrong"},
                        headers=headers["moss"],
                    ).status_code,
                    401,
                )
                self.assertEqual(
                    c.post(
                        "/control/claim?resident=moss",
                        json={"owner": "wrong"},
                        headers=headers["june"],
                    ).status_code,
                    401,
                )
                self.assertEqual(c.get("/api/frame?resident=unknown").status_code, 404)
                lease = c.post(
                    "/control/claim?resident=june",
                    json={"owner": "test-june"},
                    headers=headers["june"],
                ).json()
                lease = {"owner": "test-june", "epoch": lease["epoch"]}
                self.assertEqual(
                    c.post(
                        "/control/turn?resident=june",
                        json={**lease, "actions": 1},
                        headers=headers["june"],
                    ).status_code,
                    200,
                )
                action = {
                    **lease,
                    "action_id": "june-action-001",
                    "expected_seq": 0,
                    "buttons": ["start"],
                    "frames": 60,
                }
                self.assertEqual(
                    c.post(
                        "/control/act?resident=june",
                        json=action,
                        headers=headers["june"],
                    ).status_code,
                    200,
                )
                self.assertEqual(c.get("/api/state?resident=june").json()["seq"], 1)
                for ident in ["moss", "kit"]:
                    self.assertEqual(
                        c.get("/api/frame?resident=" + ident).content, before[ident]
                    )
                    self.assertEqual(
                        c.get("/api/state?resident=" + ident).json()["seq"], 0
                    )
                msg = c.post(
                    "/api/messages?resident=june",
                    json={"request_id": "june-message-001", "text": "Hello June"},
                    headers={"Origin": "http://testserver"},
                ).json()
                reply = c.post(
                    "/control/reply?resident=june",
                    json={**lease, "message_id": msg["id"], "text": "Hello from June"},
                    headers=headers["june"],
                )
                self.assertEqual(reply.status_code, 200)
                self.assertEqual(
                    c.get("/api/state?resident=june").json()["messages"][-1]["speaker"],
                    "June",
                )
                self.assertEqual(
                    c.get("/api/state?resident=moss").json()["messages"], []
                )
                saved = c.get("/api/frame?resident=june").content
            with TestClient(create_app(root)) as c:
                self.assertEqual(c.get("/api/frame?resident=june").content, saved)
                self.assertTrue(c.get("/api/state?resident=june").json()["paused"])

    def test_any_resident_can_switch_to_a_free_game_and_restore_own_save(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            with TestClient(create_app(root)) as c:
                h = {
                    id: {
                        "Authorization": "Bearer "
                        + (
                            root
                            / (
                                "control-token"
                                if id == "moss"
                                else f"players/{id}/control-token"
                            )
                        ).read_text()
                    }
                    for id in ["moss", "june", "kit"]
                }
                leases = {}
                for id in h:
                    lease = c.post(
                        "/control/claim?resident=" + id,
                        json={"owner": id + "-controller"},
                        headers=h[id],
                    ).json()
                    leases[id] = {"owner": id + "-controller", "epoch": lease["epoch"]}
                    c.post(
                        "/control/turn?resident=" + id,
                        json={**leases[id], "actions": 6},
                        headers=h[id],
                    )
                before = c.get("/api/frame").content
                choice = {
                    **leases["moss"],
                    "request_id": "choose-big2small",
                    "game_id": "big2small",
                }
                self.assertEqual(
                    c.post(
                        "/control/choose_game", json=choice, headers=h["moss"]
                    ).status_code,
                    409,
                )
                c.post(
                    "/control/move?resident=june",
                    json={**leases["june"], "destination": "lounge"},
                    headers=h["june"],
                )
                chosen = c.post("/control/choose_game", json=choice, headers=h["moss"])
                self.assertEqual(chosen.status_code, 200)
                self.assertEqual(c.get("/api/state").json()["game_id"], "big2small")
                self.assertEqual(
                    c.post(
                        "/control/choose_game", json=choice, headers=h["moss"]
                    ).json(),
                    chosen.json(),
                )
                self.assertEqual(
                    c.post(
                        "/control/move?resident=june",
                        json={**leases["june"], "destination": "cabinet"},
                        headers=h["june"],
                    ).status_code,
                    409,
                )
                back = {
                    **leases["moss"],
                    "request_id": "choose-original",
                    "game_id": "tobu-tobu-girl-deluxe",
                }
                self.assertTrue(
                    c.post("/control/choose_game", json=back, headers=h["moss"]).json()[
                        "resumed_save"
                    ]
                )
                self.assertEqual(c.get("/api/frame").content, before)
                c.post(
                    "/control/choose_game",
                    json={**choice, "request_id": "choose-again-001"},
                    headers=h["moss"],
                )
            with TestClient(create_app(root)) as c:
                self.assertEqual(c.get("/api/state").json()["game_id"], "big2small")
                self.assertEqual(
                    c.get("/api/state?resident=june").json()["world"]["location"],
                    "lounge",
                )

    def test_presence_requires_ingress_and_only_changes_scheduling(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            app = create_app(root)
            with TestClient(app) as c:
                before = c.get('/api/state?resident=moss').json()
                self.assertEqual(c.post('/ingress/presence').status_code, 401)
                response = c.post('/ingress/presence', headers={'Authorization': 'Bearer ' + (root/'ingress-token').read_text()})
                self.assertEqual(response.status_code, 200)
                after = c.get('/api/state?resident=moss').json()
                self.assertGreater(after['lifecycle']['wake_until'], before['lifecycle']['wake_until'])
                self.assertEqual(after['seq'], before['seq'])
                self.assertEqual(after['controller_active'], before['controller_active'])
