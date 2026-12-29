import subprocess, sys, tempfile, unittest
from pathlib import Path
from fastapi.testclient import TestClient
from arcade.server import create_app


class ImportSafetyTests(unittest.TestCase):
    def test_importing_server_module_has_zero_filesystem_side_effects(self):
        with tempfile.TemporaryDirectory() as tmp:
            sentinel_state = Path(tmp) / "uninitialized-state"
            proc = subprocess.run(
                [sys.executable, "-c", "import arcade.server; assert callable(arcade.server.app)"],
                cwd=Path(__file__).resolve().parents[1],
                env={
                    "PATH": "/usr/bin:/bin",
                    "ARCADE_STATE": str(sentinel_state),
                    "PYTHONDONTWRITEBYTECODE": "1",
                },
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse(
                sentinel_state.exists(),
                "Importing arcade.server must not create or mutate ARCADE_STATE",
            )


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.client = TestClient(create_app(self.root))
        self.client.__enter__()
        self.headers = {
            "Authorization": "Bearer " + (self.root / "control-token").read_text()
        }

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.tmp.cleanup()

    def test_live_stream_checks_origin_and_sends_latest_frame(self):
        import json, struct
        from starlette.websockets import WebSocketDisconnect

        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect(
                "/api/live/moss", headers={"origin": "https://unrelated.example"}
            ):
                pass
        with self.client.websocket_connect(
            "/api/live/moss", headers={"origin": "http://testserver"}
        ) as socket:
            packet = socket.receive_bytes()
            length = struct.unpack("!I", packet[:4])[0]
            meta = json.loads(packet[4 : 4 + length])
            self.assertEqual(meta["phase"], "committed")
            self.assertEqual(
                packet[4 + length :], self.client.get("/api/frame").content
            )

    def test_manager_authority_is_separate_from_player_and_public(self):
        payload = {
            "request_id": "manager-test",
            "resident": "moss",
            "expected_revision": 0,
            "goal": "Practice",
            "reason": "Observed gameplay",
        }
        self.assertEqual(
            self.client.post("/manager/goal", json=payload).status_code, 401
        )
        self.assertEqual(
            self.client.post(
                "/manager/goal", json=payload, headers=self.headers
            ).status_code,
            401,
        )
        manager_headers = {
            "Authorization": "Bearer " + (self.root / "manager-token").read_text()
        }
        self.assertEqual(
            self.client.post(
                "/control/claim", json={"owner": "manager"}, headers=manager_headers
            ).status_code,
            401,
        )
        self.assertEqual(
            self.client.post(
                "/manager/goal", json=payload, headers=manager_headers
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.get("/api/state").json()["manager_goals"][0]["goal"], "Practice"
        )

    def test_public_has_no_control_authority(self):
        self.assertEqual(
            self.client.post("/control/claim", json={"owner": "intruder"}).status_code,
            401,
        )
        state = self.client.get("/api/state")
        self.assertEqual(state.status_code, 200)
        self.assertNotIn(self.headers["Authorization"].split()[1], state.text)
        self.assertEqual(
            self.client.get("/assets/../.state/control-token").status_code, 404
        )

    def test_origin_bounds_and_chat_receipt(self):
        self.assertEqual(
            self.client.post("/api/messages", json={"text": "hello"}).status_code, 403
        )
        self.assertEqual(
            self.client.post(
                "/api/messages",
                json={"text": "hello"},
                headers={"Origin": "https://unrelated.example"},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post("/api/messages", content="x" * 9000).status_code, 413
        )
        r = self.client.post(
            "/api/messages",
            json={"text": "hello"},
            headers={"Origin": "http://testserver"},
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            self.client.get("/api/state").json()["messages"][0]["id"], r.json()["id"]
        )
        self.assertEqual(
            self.client.post(
                "/api/messages",
                json={"text": "again"},
                headers={"Origin": "http://testserver"},
            ).status_code,
            429,
        )

    def test_old_runner_cannot_release_new_controller(self):
        a = self.client.post(
            "/control/claim", json={"owner": "a"}, headers=self.headers
        ).json()
        self.client.post("/control/pause", headers=self.headers)
        self.client.post("/control/claim", json={"owner": "b"}, headers=self.headers)
        self.assertEqual(
            self.client.post(
                "/control/release",
                json={"owner": "a", "epoch": a["epoch"]},
                headers=self.headers,
            ).status_code,
            409,
        )
        self.assertTrue(self.client.get("/api/state").json()["controller_active"])

    def test_status_accepts_parameterized_service_tier_and_rejects_invalid_slug(self):
        claim = self.client.post(
            "/control/claim", json={"owner": "tier-tester"}, headers=self.headers
        ).json()
        base = {
            "owner": "tier-tester",
            "epoch": claim["epoch"],
            "activity": "playing",
            "model": "mock-arcade-model",
            "effort": "low",
            "turns": 1,
        }
        self.assertEqual(
            self.client.post(
                "/control/status",
                json={**base, "service_tier_requested": None},
                headers=self.headers,
            ).status_code,
            200,
        )
        for tier in ("default", "flex", "priority"):
            self.assertEqual(
                self.client.post(
                    "/control/status",
                    json={**base, "service_tier_requested": tier},
                    headers=self.headers,
                ).status_code,
                200,
            )
        for bad in ("", "BAD TIER", "../escape", "a" * 33):
            self.assertEqual(
                self.client.post(
                    "/control/status",
                    json={**base, "service_tier_requested": bad},
                    headers=self.headers,
                ).status_code,
                422,
            )



if __name__ == "__main__":
    unittest.main()
