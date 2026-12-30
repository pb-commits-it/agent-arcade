import asyncio
import json
import os
import socket
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
import uvicorn
import websockets
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from arcade.journal import redact_message
from arcade.public import create_public_app
from arcade.server import create_app


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _LoopbackServer:
    def __init__(self, app, port: int):
        self.config = uvicorn.Config(
            app, host="127.0.0.1", port=port, log_level="error", access_log=False
        )
        self.server = uvicorn.Server(self.config)
        self.server.install_signal_handlers = lambda: None
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self):
        self.thread.start()
        deadline = time.monotonic() + 15.0
        while not self.server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        if not self.server.started:
            raise RuntimeError("Loopback uvicorn server failed to start")

    def stop(self):
        self.server.should_exit = True
        self.thread.join(timeout=10.0)


class ReplaysEngineAPITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.app = create_app(self.root)
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.headers = {
            "Authorization": "Bearer " + (self.root / "control-token").read_text().strip()
        }
        self.ingress_token = (self.root / "ingress-token").read_text().strip()

        # Seed rich journal history (> 36 events to cross K=32 snapshot boundary)
        claim = self.client.post(
            "/control/claim", json={"owner": "replay-seeder"}, headers=self.headers
        ).json()
        self.epoch = claim["epoch"]
        self.canary_req_id = "canary-visitor-req-replay-778899"
        msg = self.client.post(
            "/api/messages?resident=moss",
            json={"request_id": self.canary_req_id, "text": "Canary visitor question"},
            headers={"Origin": "http://testserver"},
        ).json()
        self.visitor_msg_id = msg["id"]
        reply = self.client.post(
            "/control/reply?resident=moss",
            json={
                "owner": "replay-seeder",
                "epoch": self.epoch,
                "message_id": self.visitor_msg_id,
                "text": "Moss answered the canary question",
            },
            headers=self.headers,
        ).json()
        self.reply_msg_id = reply["reply_id"]

        seq = 0
        for batch in range(6):
            self.client.post(
                "/control/turn?resident=moss",
                json={"owner": "replay-seeder", "epoch": self.epoch, "actions": 6},
                headers=self.headers,
            )
            for step in range(5):
                r = self.client.post(
                    "/control/act?resident=moss",
                    json={
                        "owner": "replay-seeder",
                        "epoch": self.epoch,
                        "action_id": f"seed-act-{batch:02d}-{step:02d}",
                        "expected_seq": seq,
                        "buttons": ["a" if step % 2 == 0 else "right"],
                        "frames": 6,
                    },
                    headers=self.headers,
                )
                self.assertEqual(r.status_code, 200, r.text)
                seq = r.json()["seq"]
            self.client.post(
                "/control/say?resident=moss",
                json={
                    "owner": "replay-seeder",
                    "epoch": self.epoch,
                    "text": f"Progress checkpoint {batch}",
                },
                headers=self.headers,
            )

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.tmp.cleanup()

    def test_cursor_pagination_walk_without_gaps_or_duplicates_and_canary_exclusion(self):
        seen_asc = []
        cursor = None
        while True:
            params = {"resident": "moss", "limit": 7, "order": "asc"}
            if cursor:
                params["cursor"] = cursor
            res = self.client.get("/api/replays", params=params)
            self.assertEqual(res.status_code, 200, res.text)
            self.assertNotIn(self.canary_req_id, res.text)
            data = res.json()
            self.assertEqual(data["mode"], "replay")
            self.assertTrue(data["chain_verified"])
            seen_asc.extend(ev["event_id"] for ev in data["events"])
            cursor = data["next_cursor"]
            if not cursor:
                break

        total = data["total_events"]
        self.assertGreater(total, 36)
        self.assertEqual(seen_asc, list(range(1, total + 1)))

        # Walk descending and confirm exact reverse order
        seen_desc = []
        cursor = None
        while True:
            params = {"resident": "moss", "limit": 11, "order": "desc"}
            if cursor:
                params["cursor"] = cursor
            res = self.client.get("/api/replays", params=params)
            self.assertEqual(res.status_code, 200)
            body = res.json()
            seen_desc.extend(ev["event_id"] for ev in body["events"])
            cursor = body["next_cursor"]
            if not cursor:
                break
        self.assertEqual(seen_desc, list(range(total, 0, -1)))

        # Kind filter
        res_kind = self.client.get(
            "/api/replays", params={"resident": "moss", "kind": "visitor_message"}
        )
        self.assertEqual(res_kind.status_code, 200)
        self.assertEqual(len(res_kind.json()["events"]), 1)
        self.assertEqual(res_kind.json()["events"][0]["text"], "Canary visitor question")
        self.assertFalse(res_kind.json()["events"][0]["text_redacted"])

        # Bad / mismatched cursor -> 400
        self.assertEqual(
            self.client.get("/api/replays", params={"cursor": "not-a-cursor"}).status_code,
            400,
        )
        self.assertEqual(
            self.client.get("/api/replays", params={"cursor": "1:0000000000000000"}).status_code,
            400,
        )
        self.assertEqual(
            self.client.get("/api/replays", params={"limit": 500}).status_code, 422
        )

    def test_timeline_snapshot_frame_and_redaction_accuracy(self):
        tl = self.client.get(
            "/api/replays/timeline", params={"resident": "moss", "buckets": 15}
        )
        self.assertEqual(tl.status_code, 200)
        self.assertNotIn(self.canary_req_id, tl.text)
        tl_data = tl.json()
        self.assertEqual(tl_data["mode"], "replay")
        self.assertTrue(tl_data["chain_verified"])
        self.assertEqual(len(tl_data["points"]), 15)
        self.assertEqual(tl_data["points"][0]["event_id"], 1)
        self.assertEqual(tl_data["points"][-1]["event_id"], tl_data["max_event_id"])

        # Bad range -> 400
        self.assertEqual(
            self.client.get(
                "/api/replays/timeline", params={"from_event": 10, "to_event": 5}
            ).status_code,
            400,
        )

        # Snapshot XOR validation -> 400
        self.assertEqual(
            self.client.get("/api/replays/snapshot").status_code, 400
        )
        self.assertEqual(
            self.client.get(
                "/api/replays/snapshot", params={"event_id": 1, "seq": 0}
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.get("/api/replays/snapshot", params={"event_id": 999999}).status_code,
            404,
        )

        # Snapshot at event beyond K=32 boundary
        max_id = tl_data["max_event_id"]
        snap = self.client.get("/api/replays/snapshot", params={"event_id": max_id})
        self.assertEqual(snap.status_code, 200)
        self.assertNotIn(self.canary_req_id, snap.text)
        snap_data = snap.json()
        self.assertEqual(snap_data["mode"], "replay")
        self.assertTrue(snap_data["chain_verified"])
        self.assertTrue(snap_data["has_frame"])
        self.assertIsNotNone(snap_data["last_action"])
        self.assertTrue(any(m["message_id"] == self.visitor_msg_id for m in snap_data["recent_messages"]))

        # Snapshot by seq
        snap_seq = self.client.get("/api/replays/snapshot", params={"seq": 5})
        self.assertEqual(snap_seq.status_code, 200)
        self.assertEqual(snap_seq.json()["seq"], 5)

        # Verified PNG frame endpoint
        frame_res = self.client.get("/api/replays/frame", params={"event_id": 1})
        self.assertEqual(frame_res.status_code, 200)
        self.assertEqual(frame_res.headers["content-type"], "image/png")
        self.assertEqual(frame_res.headers["x-replay-mode"], "true")
        self.assertTrue(frame_res.content.startswith(b"\x89PNG\r\n\x1a\n"))

        # Redact visitor message -> immediately reflected with text: null, text_redacted: true!
        redact_message(self.root / "world.sqlite", self.visitor_msg_id)
        snap_after = self.client.get("/api/replays/snapshot", params={"event_id": max_id}).json()
        self.assertTrue(snap_after["chain_verified"])
        red_msg = next(
            m for m in snap_after["recent_messages"] if m["message_id"] == self.visitor_msg_id
        )
        self.assertIsNone(red_msg["text"])
        self.assertTrue(red_msg["text_redacted"])

        list_after = self.client.get(
            "/api/replays", params={"resident": "moss", "kind": "visitor_message"}
        ).json()
        self.assertIsNone(list_after["events"][0]["text"])
        self.assertTrue(list_after["events"][0]["text_redacted"])

    def test_replay_ws_controls_and_validation_testclient(self):
        # Pre-accept rejection on bad origin or unknown resident
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect(
                "/api/replays/stream/moss", headers={"Origin": "https://untrusted.example"}
            ):
                pass
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect(
                "/api/replays/stream/unknown", headers={"Origin": "http://testserver"}
            ):
                pass

        with self.client.websocket_connect(
            "/api/replays/stream/moss?from_event=1&speed=4&max_events=1",
            headers={"Origin": "http://testserver"},
        ) as ws:
            packet = ws.receive_bytes()
            hdr_len = struct.unpack("!I", packet[:4])[0]
            meta = json.loads(packet[4 : 4 + hdr_len])
            png = packet[4 + hdr_len :]
            self.assertEqual(meta["mode"], "replay")
            self.assertEqual(meta["phase"], "replay")
            self.assertEqual(meta["resident_id"], "moss")
            self.assertEqual(meta["event_id"], 1)
            self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))

            ws.send_text(json.dumps({"op": "pause"}))
            ws.send_text(json.dumps({"op": "seek", "event_id": 5}))
            p_seek = ws.receive_bytes()
            hdr_len2 = struct.unpack("!I", p_seek[:4])[0]
            meta2 = json.loads(p_seek[4 : 4 + hdr_len2])
            self.assertEqual(meta2["event_id"], 5)

            ws.send_text(json.dumps({"op": "step", "delta": 1}))
            p_step = ws.receive_bytes()
            hdr_len3 = struct.unpack("!I", p_step[:4])[0]
            meta3 = json.loads(p_step[4 : 4 + hdr_len3])
            self.assertEqual(meta3["event_id"], 6)

            # Invalid post-accept command -> closes with 1008
            ws.send_text(json.dumps({"op": "evil_write"}))
            with self.assertRaises(WebSocketDisconnect) as ctx:
                ws.receive_bytes()
            self.assertEqual(ctx.exception.code, 1008)

    def test_frame_corruption_returns_500_and_pruned_returns_404(self):
        # Event 2 is visitor_message (has no frame) -> 404
        self.assertEqual(
            self.client.get("/api/replays/frame", params={"event_id": 2}).status_code,
            404,
        )
        # Corrupt event 1's retained PNG blob in SQLite -> 500
        engine = self.app.state.engines["moss"]
        with engine.lock, engine.db:
            sha = engine.db.execute(
                "SELECT frame_sha256 FROM session_journal WHERE event_id=1"
            ).fetchone()[0]
            engine.db.execute(
                "UPDATE journal_frames SET png=? WHERE frame_sha256=?",
                (b"CORRUPTED-PNG", sha),
            )
        self.assertEqual(
            self.client.get("/api/replays/frame", params={"event_id": 1}).status_code,
            500,
        )

    def test_replay_ws_idle_and_max_lifetime_close_1000(self):
        with patch.dict(
            os.environ,
            {
                "ARCADE_REPLAY_IDLE_SECONDS": "0.6",
                "ARCADE_REPLAY_MAX_LIFETIME_SECONDS": "5",
            },
            clear=False,
        ):
            with self.client.websocket_connect(
                "/api/replays/stream/moss?from_event=1&speed=4&max_events=1",
                headers={"Origin": "http://testserver"},
            ) as ws:
                _ = ws.receive_bytes()
                with self.assertRaises(WebSocketDisconnect) as ctx:
                    ws.receive_bytes()
                self.assertEqual(ctx.exception.code, 1000)


class ReplaysLoopbackEdgeIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.engine_port = _free_port()
        self.edge_port = _free_port()
        self.engine_origin = f"http://127.0.0.1:{self.engine_port}"
        self.edge_origin = f"http://127.0.0.1:{self.edge_port}"

        self.env_patch = patch.dict(
            os.environ,
            {
                "ARCADE_REPLAY_IDLE_SECONDS": "3",
                "ARCADE_REPLAY_MAX_LIFETIME_SECONDS": "15",
            },
            clear=False,
        )
        self.env_patch.start()

        self.engine_app = create_app(self.root)
        self.engine_srv = _LoopbackServer(self.engine_app, self.engine_port)
        self.engine_srv.start()

        self.ingress_token = (self.root / "ingress-token").read_text().strip()
        self.control_token = (self.root / "control-token").read_text().strip()
        self.edge_app = create_public_app(
            upstream=self.engine_origin,
            public_origin=self.edge_origin,
            token=self.ingress_token,
            start_streams=True,
        )
        self.edge_srv = _LoopbackServer(self.edge_app, self.edge_port)
        self.edge_srv.start()

        # Seed a visitor message + 3 actions on engine
        self.canary_req_id = "canary-edge-req-11223344"
        with httpx.Client(base_url=self.engine_origin, timeout=5) as c:
            claim = c.post(
                "/control/claim",
                json={"owner": "edge-seeder"},
                headers={"Authorization": "Bearer " + self.control_token},
            ).json()
            epoch = claim["epoch"]
            c.post(
                "/control/turn",
                json={"owner": "edge-seeder", "epoch": epoch, "actions": 6},
                headers={"Authorization": "Bearer " + self.control_token},
            )
            msg = c.post(
                "/api/messages?resident=moss",
                json={"request_id": self.canary_req_id, "text": "Edge redactable visitor message"},
                headers={"Origin": self.engine_origin},
            ).json()
            self.visitor_msg_id = msg["id"]
            for i in range(3):
                c.post(
                    "/control/act",
                    json={
                        "owner": "edge-seeder",
                        "epoch": epoch,
                        "action_id": f"edge-seed-act-{i:02d}",
                        "expected_seq": i,
                        "buttons": ["start"],
                        "frames": 8,
                    },
                    headers={"Authorization": "Bearer " + self.control_token},
                )

    def tearDown(self):
        self.edge_srv.stop()
        self.engine_srv.stop()
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_post_redaction_non_stale_edge_snapshot_and_list(self):
        with httpx.Client(base_url=self.edge_origin, timeout=5) as c:
            tl = c.get("/arcade/api/replays/timeline?resident=moss").json()
            max_id = tl["max_event_id"]

            # Read snapshot and list via public edge BEFORE redaction
            s1 = c.get(f"/arcade/api/replays/snapshot?resident=moss&event_id={max_id}")
            self.assertEqual(s1.status_code, 200)
            self.assertNotIn(self.canary_req_id, s1.text)
            self.assertEqual(
                next(m for m in s1.json()["recent_messages"] if m["message_id"] == self.visitor_msg_id)["text"],
                "Edge redactable visitor message",
            )
            l1 = c.get("/arcade/api/replays?resident=moss&kind=visitor_message")
            self.assertEqual(l1.status_code, 200)
            self.assertEqual(l1.json()["events"][0]["text"], "Edge redactable visitor message")

            # Redact message on SQLite
            redact_message(self.root / "world.sqlite", self.visitor_msg_id)

            # Immediately re-read snapshot and list via public edge -> MUST NOT be stale!
            s2 = c.get(f"/arcade/api/replays/snapshot?resident=moss&event_id={max_id}")
            self.assertEqual(s2.status_code, 200)
            m2 = next(m for m in s2.json()["recent_messages"] if m["message_id"] == self.visitor_msg_id)
            self.assertIsNone(m2["text"])
            self.assertTrue(m2["text_redacted"])

            l2 = c.get("/arcade/api/replays?resident=moss&kind=visitor_message")
            self.assertEqual(l2.status_code, 200)
            self.assertIsNone(l2.json()["events"][0]["text"])
            self.assertTrue(l2.json()["events"][0]["text_redacted"])

    def test_loopback_ws_403_pre_accept_1008_post_accept_and_presence_isolation(self):
        ws_base = f"ws://127.0.0.1:{self.edge_port}"

        async def scenario():
            # 1. Pre-accept HTTP 403 on bad Origin & unknown resident
            for path, orig in (
                ("/arcade/api/replays/stream/moss", "https://untrusted.example"),
                ("/arcade/api/replays/stream/unknown", self.edge_origin),
            ):
                with self.assertRaises(websockets.exceptions.InvalidStatus) as ctx:
                    async with websockets.connect(
                        ws_base + path, origin=orig
                    ):
                        pass
                self.assertEqual(ctx.exception.response.status_code, 403)

            # 2. Per-IP cap (6) on edge replay WS -> 7th connection gets HTTP 403 pre-accept!
            held = []
            try:
                for _ in range(6):
                    ws = await websockets.connect(
                        f"{ws_base}/arcade/api/replays/stream/moss?from_event=1&speed=4&max_events=2",
                        origin=self.edge_origin,
                    )
                    held.append(ws)
                with self.assertRaises(websockets.exceptions.InvalidStatus) as cap_ctx:
                    async with websockets.connect(
                        f"{ws_base}/arcade/api/replays/stream/moss?from_event=1",
                        origin=self.edge_origin,
                    ):
                        pass
                self.assertEqual(cap_ctx.exception.response.status_code, 403)

                # 3. Post-accept invalid command closes with 1008
                await held[0].send(json.dumps({"op": "bad_op"}))
                with self.assertRaises(websockets.exceptions.ConnectionClosed) as close_ctx:
                    while True:
                        await asyncio.wait_for(held[0].recv(), timeout=3)
                self.assertEqual(close_ctx.exception.rcvd.code, 1008)

                # Oversized > 512 B command also closes with 1008
                await held[1].send("x" * 600)
                with self.assertRaises(websockets.exceptions.ConnectionClosed) as over_ctx:
                    while True:
                        await asyncio.wait_for(held[1].recv(), timeout=3)
                self.assertEqual(over_ctx.exception.rcvd.code, 1008)
            finally:
                for ws in held:
                    try:
                        await ws.close()
                    except Exception:
                        pass

        asyncio.run(scenario())

        # 4. Presence isolation: replay WS never wakes residents (june/kit wake_until stays 0)
        manager_token = (self.root / "manager-token").read_text().strip()
        with httpx.Client(base_url=self.engine_origin, timeout=5) as c:
            obs = c.post(
                "/manager/observe",
                headers={"Authorization": "Bearer " + manager_token},
            ).json()
            june_lc = next(r for r in obs["manager"]["lifecycle"] if r["subject"] == "june")
            kit_lc = next(r for r in obs["manager"]["lifecycle"] if r["subject"] == "kit")
            self.assertEqual(june_lc["wake_until"], 0)
            self.assertEqual(kit_lc["wake_until"], 0)

    def test_concurrent_replay_flood_isolates_live_state_and_healthz(self):
        async def flood():
            async with httpx.AsyncClient(base_url=self.edge_origin, timeout=5) as c:
                # Fire 24 concurrent replay requests (exceeding burst=10 -> triggers 429s)
                replay_tasks = [
                    c.get("/arcade/api/replays?resident=moss&limit=5")
                    for _ in range(24)
                ]
                # Concurrently hammer live /arcade/api/state and /arcade/healthz
                live_tasks = [
                    c.get("/arcade/api/state?resident=moss") for _ in range(8)
                ] + [
                    c.get("/arcade/healthz") for _ in range(8)
                ]
                replay_res = await asyncio.gather(*replay_tasks)
                live_res = await asyncio.gather(*live_tasks)
                replay_codes = [r.status_code for r in replay_res]
                live_codes = [r.status_code for r in live_res]
                self.assertIn(200, replay_codes)
                self.assertIn(429, replay_codes)
                self.assertTrue(all(code in (200, 429) for code in replay_codes), replay_codes)
                self.assertTrue(all(code == 200 for code in live_codes), live_codes)

        asyncio.run(flood())


if __name__ == "__main__":
    unittest.main()
