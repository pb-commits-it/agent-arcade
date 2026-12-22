import io, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from arcade.engine import Engine, Conflict

ROM = Path(__file__).resolve().parents[1] / "assets/tobudx.gb"


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.e = Engine(self.root, ROM)
        self.epoch = self.e.claim("first")["epoch"]
        self.e.begin_turn("first", self.epoch, 6)

    def tearDown(self):
        self.e.close()
        self.tmp.cleanup()

    def action(self, **kw):
        args = dict(
            owner="first",
            epoch=self.epoch,
            action_id="action-0001",
            expected_seq=0,
            buttons=["start"],
            frames=60,
        )
        args.update(kw)
        return self.e.act(**args)

    def test_room_move_is_durable_and_fences_game_inputs(self):
        self.e.move("first", self.epoch, "lounge")
        with self.assertRaises(Conflict):
            self.action()
        self.assertEqual(self.e.state()["seq"], 0)
        self.e.close()
        self.e = Engine(self.root, ROM)
        self.assertEqual(self.e.state()["world"]["location"], "lounge")
        self.epoch = self.e.claim("first")["epoch"]
        self.e.begin_turn("first", self.epoch, 6)
        self.e.move("first", self.epoch, "cabinet")
        self.action()
        self.assertEqual(self.e.state()["seq"], 1)

    def test_clip_is_bounded_and_ends_at_committed_frame(self):
        import base64

        self.action(frames=120)
        clip = self.e.clip()
        self.assertEqual(len(clip["frames"]), 31)
        self.assertEqual(clip["seq"], self.e.frame()[0])
        self.assertEqual(base64.b64decode(clip["frames"][-1]["png"]), self.e.frame()[1])
        self.assertEqual(clip["duration_frames"], 121)
        with patch.object(
            self.e, "snapshot", side_effect=RuntimeError("injected failure")
        ):
            with self.assertRaises(RuntimeError):
                self.action(expected_seq=1, action_id="next-action")
        self.assertEqual(self.e.clip(), clip)

    def test_duplicate_receipt_does_not_advance(self):
        a = self.action()
        frame = self.e.frame()
        b = self.action()
        self.assertEqual(a["seq"], b["seq"])
        self.assertTrue(b["duplicate"])
        self.assertEqual(frame, self.e.frame())
        with self.assertRaises(Conflict):
            self.action(frames=61)

    def test_restart_restores_screen_and_rejects_old_lease(self):
        self.action()
        before = self.e.frame()
        self.e.close()
        self.e = Engine(self.root, ROM)
        self.assertEqual(before, self.e.frame())
        self.assertTrue(self.e.state()["paused"])
        with self.assertRaises(Conflict):
            self.action(expected_seq=1, action_id="action-0002")
        self.epoch = self.e.claim("first")["epoch"]
        self.e.begin_turn("first", self.epoch, 1)
        self.assertEqual(self.action(expected_seq=1, action_id="action-0002")["seq"], 2)

    def test_stale_controller_and_frame_rejected(self):
        with self.assertRaises(Conflict):
            self.e.claim("second")
        self.action()
        with self.assertRaises(Conflict):
            self.action(action_id="action-0002")
        self.e.pause()
        with self.assertRaises(Conflict):
            self.action(expected_seq=1, action_id="action-0002")

    def test_action_budget_enforced_after_duplicate(self):
        self.e.begin_turn("first", self.epoch, 1)
        self.action()
        self.action()
        with self.assertRaises(Conflict):
            self.action(expected_seq=1, action_id="action-0002")

    def test_failure_rolls_back_core_and_database(self):
        before = self.e.snapshot()
        with patch.object(
            self.e, "snapshot", side_effect=RuntimeError("injected checkpoint failure")
        ):
            with self.assertRaises(RuntimeError):
                self.action()
        self.assertEqual(self.e.state()["seq"], 0)
        self.assertEqual(self.e.snapshot(), before)
        # The restored core must evolve exactly like a separately loaded checkpoint.
        self.e.pyboy.load_state(io.BytesIO(before[0]))
        self.action()
        expected = self.e.snapshot()
        self.e.pyboy.load_state(io.BytesIO(before[0]))
        self.e.pyboy.button_press("start")
        self.e.pyboy.tick(60, True)
        self.e.pyboy.button_release("start")
        self.e.pyboy.tick(1, True)
        self.assertEqual(self.e.snapshot(), expected)

    def test_duplicate_emulator_cannot_open_state(self):
        with self.assertRaises(Conflict):
            Engine(self.root, ROM)

    def test_opposed_buttons_do_not_change_state(self):
        before = self.e.frame()
        with self.assertRaises(ValueError):
            self.action(buttons=["up", "down"])
        self.assertEqual(self.e.frame(), before)


if __name__ == "__main__":
    unittest.main()
