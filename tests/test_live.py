import base64, json, struct, tempfile, threading, time, unittest
from pathlib import Path
from unittest.mock import patch
from arcade.engine import Engine
from arcade.residents import Resident, ResidentRegistry

ROM = Path(__file__).resolve().parents[1] / "assets/tobudx.gb"


def decode(packet):
    n = struct.unpack("!I", packet[:4])[0]
    return json.loads(packet[4 : 4 + n]), packet[4 + n :]


class LiveTests(unittest.TestCase):
    def test_stream_arrives_before_action_commits_and_recovers_on_failure(self):
        with tempfile.TemporaryDirectory() as d:
            e = Engine(Path(d), ROM, realtime=True)
            epoch = e.claim("moss")["epoch"]
            e.begin_turn("moss", epoch, 1)
            original = e.frame()
            errors = []

            def run():
                try:
                    e.act(
                        owner="moss",
                        epoch=epoch,
                        action_id="stream-test",
                        expected_seq=0,
                        buttons=["start"],
                        frames=30,
                    )
                except Exception as err:
                    errors.append(str(err))

            with patch.object(
                e, "snapshot", side_effect=RuntimeError("checkpoint failure")
            ):
                worker = threading.Thread(target=run)
                worker.start()
                running = None
                limit = time.monotonic() + 2
                while time.monotonic() < limit:
                    meta, png = decode(e.live.latest()[1])
                    if meta["phase"] == "running":
                        running = meta
                        break
                    time.sleep(0.01)
                self.assertIsNotNone(running)
                self.assertTrue(worker.is_alive())
                worker.join(3)
            self.assertEqual(errors, ["checkpoint failure"])
            meta, png = decode(e.live.latest()[1])
            self.assertEqual(meta["phase"], "recovered")
            self.assertEqual(png, original[1])
            self.assertEqual(e.frame(), original)
            e.close()

    def test_residents_require_different_games_and_state(self):
        residents = [
            Resident("moss", "Moss", "game1", "one"),
            Resident("june", "June", "game2", "two"),
            Resident("kit", "Kit", "game3", "three"),
        ]
        self.assertEqual(len(ResidentRegistry(residents).public()), 3)
        with self.assertRaises(ValueError):
            ResidentRegistry([residents[0], Resident("june", "June", "game1", "two")])
        with self.assertRaises(ValueError):
            ResidentRegistry([residents[0], Resident("june", "June", "game2", "one")])

    def test_continuous_clock_advances_without_model_commands_and_stops_on_pause(self):
        with tempfile.TemporaryDirectory() as d:
            e = Engine(Path(d), ROM, continuous=True)
            initial = e.state()["frames"]
            e.claim("clock-test")
            deadline = time.monotonic() + 2
            while e.state()["frames"] == initial and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertGreater(e.state()["frames"], initial)
            self.assertEqual(e.state()["seq"], 0)
            e.pause()
            paused = e.state()["frames"]
            frame = e.frame()
            time.sleep(0.15)
            self.assertEqual(e.state()["frames"], paused)
            e.close()
            e = Engine(Path(d), ROM, continuous=True)
            self.assertEqual(e.frame(), frame)
            self.assertEqual(e.state()["frames"], paused)
            e.close()
