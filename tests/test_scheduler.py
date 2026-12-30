import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from arcade.engine_errors import Conflict
from arcade.manager import Manager
from arcade.scheduler import FairScheduler, LeaseRecord


class SchedulerTests(unittest.TestCase):
    def test_single_connection_and_config_validation(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "manager.sqlite"
            with self.assertRaises(ValueError):
                Manager(path, ["moss"], lease_seconds=1)
            with self.assertRaises(ValueError):
                Manager(path, ["moss"], max_concurrent=0)
            with self.assertRaises(ValueError):
                Manager(path, ["moss"], resident_daily_turns=0)
            with self.assertRaises(ValueError):
                Manager(path, ["moss"], resident_daily_tokens=-1)
            with patch.dict(os.environ, {"ARCADE_LAUNCH_LEASE_SECONDS": "0"}):
                with self.assertRaises(ValueError):
                    Manager(path, ["moss"])

            m = Manager(path, ["moss", "june", "kit"])
            self.assertIsInstance(m.scheduler, FairScheduler)
            # FairScheduler MUST reuse Manager's single SQLite connection
            self.assertIs(m.scheduler.db, m.db)
            obs = m.observe()
            self.assertEqual(obs["scheduler"]["launch_lease_seconds"], 180)
            self.assertEqual(obs["scheduler"]["max_concurrent"], 3)
            self.assertEqual(obs["scheduler"]["resident_daily_turns"], 120)
            self.assertEqual(obs["scheduler"]["resident_daily_tokens"], 0)
            self.assertIn("context-usage", obs["scheduler"]["token_unit"])
            m.close()

    def test_multithreaded_concurrency_backpressure_gate(self):
        with tempfile.TemporaryDirectory() as d:
            now = [100000.0]
            m = Manager(
                Path(d) / "manager.sqlite",
                ["moss", "june", "kit"],
                clock=lambda: now[0],
                max_concurrent=1,
                active_seconds=1,
                quiet_seconds=1,
            )
            now[0] += 500
            m.supervisor_tick("sup-race")

            results = []
            barrier = threading.Barrier(3)

            def worker(subj):
                barrier.wait()
                res = m.reserve_launch("sup-race", f"race-{subj}", "resident", subj)
                results.append((subj, res))

            threads = [
                threading.Thread(target=worker, args=(s,))
                for s in ("moss", "june", "kit")
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            granted = [(s, r) for s, r in results if r["reserved"]]
            denied = [(s, r) for s, r in results if not r["reserved"]]
            self.assertEqual(len(granted), 1)
            self.assertEqual(len(denied), 2)
            for _, r in denied:
                self.assertEqual(r["reason"], "backpressure")
                self.assertGreaterEqual(r["retry_after"], 1)

            # Completing the granted lease frees the slot for the next resident
            winner_subj, winner_res = granted[0]
            m.finish(
                "sup-race",
                winner_subj,
                "ok",
                lease_id=winner_res["lease_id"],
                tokens_used=128,
                turns_used=1,
            )
            next_subj = denied[0][0]
            res2 = m.reserve_launch("sup-race", "race-after-free", "resident", next_subj)
            self.assertTrue(res2["reserved"])
            m.close()

    def test_fair_queue_anti_starvation_under_continuous_wake(self):
        with tempfile.TemporaryDirectory() as d:
            now = [100000.0]
            m = Manager(
                Path(d) / "manager.sqlite",
                ["moss", "june", "kit"],
                clock=lambda: now[0],
                max_concurrent=1,
                active_seconds=10,
                quiet_seconds=10,
            )
            now[0] += 500
            m.supervisor_tick("sup-fair")

            served_order = []
            for i in range(6):
                # Continuously wake moss on every single iteration!
                m.wake("moss")
                plan = m.next_eligible("sup-fair", f"plan-{i:04d}")
                self.assertTrue(plan["eligible"], f"expected eligible candidate at step {i}")
                chosen = plan["eligible"][0]["subject"]
                res = m.reserve_launch("sup-fair", f"fair-{i:04d}", "resident", chosen)
                self.assertTrue(res["reserved"], res)
                served_order.append(chosen)
                m.finish(
                    "sup-fair",
                    chosen,
                    "ok",
                    lease_id=res["lease_id"],
                    tokens_used=64,
                    turns_used=1,
                )
                now[0] += 15
                m.supervisor_tick("sup-fair")

            # Moss may win at most 2 consecutive grants before june/kit MUST be served!
            self.assertIn("june", served_order)
            self.assertIn("kit", served_order)
            for idx in range(len(served_order) - 2):
                self.assertFalse(
                    served_order[idx] == served_order[idx + 1] == served_order[idx + 2],
                    f"Starvation detected in order: {served_order}",
                )
            m.close()

    def test_per_resident_turn_and_optional_token_budgets_survive_restart(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "manager.sqlite"
            now = [100000.0]
            # 1. Default resident_daily_tokens == 0 (off) does not block even with high usage
            m = Manager(
                path,
                ["moss", "june"],
                clock=lambda: now[0],
                resident_limit=100,
                resident_daily_turns=2,
                resident_daily_tokens=0,
                active_seconds=5,
                quiet_seconds=5,
            )
            now[0] += 200
            m.supervisor_tick("sup-b")
            r1 = m.reserve_launch("sup-b", "b-1", "resident", "moss")
            self.assertTrue(r1["reserved"])
            m.finish("sup-b", "moss", "ok", lease_id=r1["lease_id"], tokens_used=999999, turns_used=1)
            now[0] += 10
            m.supervisor_tick("sup-b")
            r2 = m.reserve_launch("sup-b", "b-2", "resident", "moss")
            self.assertTrue(r2["reserved"])
            m.finish("sup-b", "moss", "ok", lease_id=r2["lease_id"], tokens_used=999999, turns_used=1)
            now[0] += 10
            m.supervisor_tick("sup-b")
            m.close()

            # Restart and confirm per-resident turn budget persists!
            m = Manager(
                path,
                ["moss", "june"],
                clock=lambda: now[0],
                resident_limit=100,
                resident_daily_turns=2,
                resident_daily_tokens=0,
                active_seconds=5,
                quiet_seconds=5,
            )
            m.supervisor_tick("sup-b")
            blocked = m.reserve_launch("sup-b", "b-3", "resident", "moss")
            self.assertFalse(blocked["reserved"])
            self.assertEqual(blocked["reason"], "resident_turn_budget")
            # June still has its own budget
            june_ok = m.reserve_launch("sup-b", "b-j1", "resident", "june")
            self.assertTrue(june_ok["reserved"])
            m.finish("sup-b", "june", "ok", lease_id=june_ok["lease_id"], tokens_used=500, turns_used=1)
            m.close()

            # 2. Enabling resident_daily_tokens > 0 enforces rolling 24h usage cap across restart
            now[0] += 10
            m = Manager(
                path,
                ["moss", "june"],
                clock=lambda: now[0],
                resident_limit=100,
                resident_daily_turns=10,
                resident_daily_tokens=400,
                active_seconds=5,
                quiet_seconds=5,
            )
            m.supervisor_tick("sup-b")
            tok_blocked = m.reserve_launch("sup-b", "b-j2", "resident", "june")
            self.assertFalse(tok_blocked["reserved"])
            self.assertEqual(tok_blocked["reason"], "token_budget")
            m.close()

    def test_lease_expiry_recovery_stale_fencing_heartbeat_and_legacy_finish(self):
        with tempfile.TemporaryDirectory() as d:
            now = [100000.0]
            m = Manager(
                Path(d) / "manager.sqlite",
                ["moss", "june"],
                clock=lambda: now[0],
                max_concurrent=1,
                lease_seconds=10,
                active_seconds=5,
                quiet_seconds=5,
            )
            now[0] += 200
            m.supervisor_tick("sup-1")
            res = m.reserve_launch("sup-1", "lease-req-1", "resident", "moss")
            self.assertTrue(res["reserved"])
            lease_id = res["lease_id"]
            epoch = res["epoch"]

            # Duplicate reserve returns exact same lease_id and epoch
            dup = m.reserve_launch("sup-1", "lease-req-1", "resident", "moss")
            self.assertTrue(dup["duplicate"])
            self.assertEqual(dup["lease_id"], lease_id)
            self.assertEqual(dup["epoch"], epoch)

            # Heartbeat extends lease_id, rejects wrong epoch/owner
            now[0] += 6
            m.supervisor_tick("sup-1")
            hb = m.heartbeat_lease("sup-1", lease_id, epoch)
            self.assertEqual(hb["expires_at"], now[0] + 10)
            with self.assertRaises(Conflict):
                m.heartbeat_lease("sup-1", lease_id, epoch + 1)
            with self.assertRaises(Conflict):
                m.heartbeat_lease("sup-1", "lease-nonexistent", epoch)

            # Let lease expire without finish (simulate crashed supervisor/worker)
            now[0] += 20
            reaped = m.reap_expired_leases()
            m.supervisor_tick("sup-2")
            self.assertEqual(len(reaped), 1)
            self.assertIsInstance(reaped[0], LeaseRecord)
            self.assertEqual(reaped[0].lease_id, lease_id)
            self.assertEqual(reaped[0].status, "expired")

            # Lifecycle updated to lease_recovered with bounded backoff from expiry and slot freed!
            lc = next(r for r in m.observe()["lifecycle"] if r["subject"] == "moss")
            self.assertEqual(lc["status"], "lease_recovered")
            self.assertEqual(lc["failures"], 1)
            self.assertGreaterEqual(lc["next_at"], hb["expires_at"] + 30)
            self.assertGreater(lc["next_at"], now[0])

            # Stale finish with expired lease_id MUST raise Conflict (409)!
            with self.assertRaises(Conflict):
                m.finish("sup-2", "moss", "ok", lease_id=lease_id)

            # June can immediately claim the freed concurrency slot
            j_res = m.reserve_launch("sup-2", "lease-req-june", "resident", "june")
            self.assertTrue(j_res["reserved"])

            # Legacy finish WITHOUT lease_id closes june's active lease cleanly
            m.finish("sup-2", "june", "ok")
            # Re-finishing june's completed lease_id is idempotent
            m.finish("sup-2", "june", "ok", lease_id=j_res["lease_id"])
            active = m.observe()["scheduler"]["active_leases"]
            self.assertEqual(active, [])
            m.close()


if __name__ == "__main__":
    unittest.main()
