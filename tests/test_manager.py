import tempfile, unittest
from pathlib import Path
from arcade.manager import Manager
from arcade.engine_errors import Conflict


class ManagerTests(unittest.TestCase):
    def test_restart_retry_and_stale_decision(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "manager.sqlite"
            manager = Manager(path, ["moss"])
            args = dict(
                request_id="decision-001",
                resident="moss",
                expected_revision=0,
                goal="Practice upward dashes",
                reason="No verified level completion yet",
            )
            receipt = manager.set_goal(**args)
            manager.close()
            manager = Manager(path, ["moss"])
            self.assertEqual(manager.set_goal(**args), receipt)
            self.assertEqual(manager.observe()["goals"][0], receipt)
            with self.assertRaises(Conflict):
                manager.set_goal(**{**args, "goal": "Different"})
            with self.assertRaises(Conflict):
                manager.set_goal(**{**args, "request_id": "decision-002"})
            with self.assertRaises(ValueError):
                manager.set_goal(**{**args, "resident": "nonexistent"})
            manager.close()

    def test_budget_survives_restart_and_duplicate_still_returns(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "manager.sqlite"
            manager = Manager(path, ["moss"])
            for i in range(48):
                manager.set_goal(
                    f"decision-{i:03}", "moss", i, "Practice", "Observed gameplay"
                )
            manager.close()
            manager = Manager(path, ["moss"])
            self.assertEqual(
                manager.set_goal(
                    "decision-047", "moss", 47, "Practice", "Observed gameplay"
                )["revision"],
                48,
            )
            with self.assertRaises(Conflict):
                manager.set_goal(
                    "decision-048", "moss", 48, "Practice", "Observed gameplay"
                )
            manager.close()

    def test_scheduling_restart_budget_and_duplicate(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "manager.sqlite"
            now = [100000.0]
            config = dict(clock=lambda: now[0], resident_limit=2)
            m = Manager(path, ["moss"], **config)
            m.supervisor_tick("world-one")
            with self.assertRaises(Conflict): m.supervisor_tick("world-two")
            first = m.reserve_launch("world-one", "launch-one", "resident", "moss")
            self.assertEqual(first["cost"], 1)
            self.assertEqual(first["next_at"], now[0] + 1800)
            m.finish("world-one", "moss", "ok")
            self.assertFalse(m.reserve_launch("world-one", "too-early", "resident", "moss")["reserved"])
            m.close()
            m = Manager(path, ["moss"], **config)
            self.assertTrue(m.reserve_launch("world-one", "launch-one", "resident", "moss")["duplicate"])
            now[0] += 1800
            m.supervisor_tick("world-one")
            self.assertTrue(m.reserve_launch("world-one", "launch-two", "resident", "moss")["reserved"])
            exhausted = m.reserve_launch("world-one", "overflow", "resident", "moss")
            self.assertEqual(exhausted["reason"], "work_allowance")
            self.assertEqual(exhausted["next_at"], 186400)
            now[0] = 186400
            m.supervisor_tick("world-one")
            self.assertTrue(m.reserve_launch("world-one", "next-day", "resident", "moss")["reserved"])
            m.close()

    def test_presence_wakes_but_cannot_bypass_failure_or_operator_pause(self):
        with tempfile.TemporaryDirectory() as d:
            now = [100000.0]
            m = Manager(Path(d) / "manager.sqlite", ["moss"], clock=lambda: now[0])
            m.supervisor_tick("owner")
            m.reserve_launch("owner", "first", "resident", "moss")
            m.finish("owner", "moss", "ok")
            m.wake("moss")
            row = m.observe()["lifecycle"][1]
            self.assertEqual(row["next_at"], now[0] + 120)
            now[0] += 120
            m.supervisor_tick("owner")
            self.assertTrue(m.reserve_launch("owner", "awake", "resident", "moss")["reserved"])
            m.finish("owner", "moss", "provider_limit")
            m.wake("moss")
            blocked = m.reserve_launch("owner", "cannot-bypass", "resident", "moss")
            self.assertEqual(blocked["reason"], "provider_limit")
            self.assertGreaterEqual(blocked["next_at"], now[0] + 3600)
            m.set_mode("moss", "paused", 0)
            now[0] += 3600
            m.supervisor_tick("owner")
            m.wake("moss")
            self.assertEqual(m.reserve_launch("owner", "paused", "resident", "moss")["reason"], "operator_pause")
            m.close()

    def test_empty_room_full_day_has_bounded_heartbeat(self):
        with tempfile.TemporaryDirectory() as d:
            now = [100000.0]
            m = Manager(Path(d) / "manager.sqlite", ["moss", "june", "kit"], clock=lambda: now[0])
            counts = {s: 0 for s in ("moss", "june", "kit", "manager")}
            for tick in range(8640):
                m.supervisor_tick("owner")
                for subject in counts:
                    kind = "manager" if subject == "manager" else "resident"
                    result = m.reserve_launch("owner", f"{subject}-{tick}", kind, subject)
                    if result["reserved"]:
                        counts[subject] += 1
                        m.finish("owner", subject, "ok")
                now[0] += 10
            self.assertEqual(counts, {"moss": 48, "june": 48, "kit": 48, "manager": 24})
            m.close()
