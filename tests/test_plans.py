import tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from arcade.engine import Engine, Conflict

ROM = Path(__file__).resolve().parents[1] / "assets/tobudx.gb"


class InputPlanTests(unittest.TestCase):
    def test_two_moves_validate_before_execution_and_retry_without_replay(self):
        with tempfile.TemporaryDirectory() as d:
            e = Engine(Path(d), ROM)
            epoch = e.claim("test")["epoch"]
            e.begin_turn("test", epoch, 6)
            args = dict(
                owner="test",
                epoch=epoch,
                plan_id="two-step-plan",
                expected_seq=0,
                steps=[
                    dict(buttons=["start"], frames=10),
                    dict(buttons=["a"], frames=10),
                ],
            )
            with self.assertRaises(ValueError):
                e.act_sequence(
                    **{
                        **args,
                        "steps": [
                            args["steps"][0],
                            dict(buttons=["up", "down"], frames=1),
                        ],
                    }
                )
            self.assertEqual(e.state()["seq"], 0)
            r = e.act_sequence(**args)
            self.assertEqual(r["completed_steps"], 2)
            self.assertFalse(r["interrupted"])
            frame = e.frame()
            r = e.act_sequence(**args)
            self.assertTrue(all(x["duplicate"] for x in r["receipts"]))
            self.assertEqual(e.frame(), frame)
            with self.assertRaises(Conflict):
                e.act_sequence(**{**args, "steps": [dict(buttons=["b"], frames=10)]})
            e.close()

    def test_pause_between_steps_returns_partial_completion(self):
        with tempfile.TemporaryDirectory() as d:
            e = Engine(Path(d), ROM)
            epoch = e.claim("test")["epoch"]
            e.begin_turn("test", epoch, 6)
            act = e.act

            def pause_after(**args):
                result = act(**args)
                e.pause()
                return result

            with patch.object(e, "act", side_effect=pause_after):
                result = e.act_sequence(
                    "test",
                    epoch,
                    "interrupt-plan",
                    0,
                    [dict(buttons=["start"], frames=1), dict(buttons=["a"], frames=1)],
                )
            self.assertTrue(result["interrupted"])
            self.assertEqual(result["completed_steps"], 1)
            self.assertEqual(e.state()["seq"], 1)
            e.close()

    def test_one_step_plan_valid_and_bounds_enforced(self):
        with tempfile.TemporaryDirectory() as d:
            e = Engine(Path(d), ROM)
            epoch = e.claim("test")["epoch"]
            e.begin_turn("test", epoch, 6)
            one = e.act_sequence(
                "test",
                epoch,
                "single-step-plan",
                0,
                [dict(buttons=["start"], frames=8)],
            )
            self.assertEqual(one["completed_steps"], 1)
            self.assertFalse(one["interrupted"])
            self.assertEqual(e.state()["seq"], 1)
            with self.assertRaises(ValueError):
                e.act_sequence("test", epoch, "zero-step-plan", 1, [])
            with self.assertRaises(ValueError):
                e.act_sequence(
                    "test",
                    epoch,
                    "seven-step-plan",
                    1,
                    [dict(buttons=["a"], frames=2) for _ in range(7)],
                )
            e.close()

