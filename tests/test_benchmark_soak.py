import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/benchmark_soak.py"


def _load_module():
    if not SCRIPT.is_file():
        raise FileNotFoundError(str(SCRIPT))
    spec = importlib.util.spec_from_file_location("benchmark_soak", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class BenchmarkSoakTests(unittest.TestCase):
    def test_percentile_math_exactness(self):
        mod = _load_module()
        self.assertEqual(mod.percentile([], 50), 0.0)
        self.assertEqual(mod.percentile([42.0], 99), 42.0)
        data = [float(i) for i in range(1, 101)]
        self.assertAlmostEqual(mod.percentile(data, 50), 50.5, places=4)
        self.assertAlmostEqual(mod.percentile(data, 95), 95.05, places=4)
        self.assertAlmostEqual(mod.percentile(data, 99), 99.01, places=4)

    def test_budget_evaluator_enforces_functional_and_timing_gates(self):
        mod = _load_module()
        healthy = {
            "fanout_p50_ms": 50.0,
            "fanout_p95_ms": 110.0,
            "fanout_p99_ms": 180.0,
            "frame_errors": 0,
            "monotonicity_errors": 0,
            "cap_rejection_status": 403,
            "journal_write_eps": 120.0,
            "journal_write_p99_ms": 30.0,
            "journal_verify_eps": 8000.0,
            "chain_verified": True,
            "replay_http_5xx": 0,
            "replay_p95_ms": 25.0,
        }
        ok, failures = mod.evaluate_budgets(healthy, enforce_budgets=True)
        self.assertTrue(ok, failures)
        self.assertEqual(failures, [])

        # Functional gate fails closed even when enforce_budgets=False (--report-only)
        bad_func = {**healthy, "cap_rejection_status": 200}
        ok2, failures2 = mod.evaluate_budgets(bad_func, enforce_budgets=False)
        self.assertFalse(ok2)
        self.assertTrue(any("403" in f for f in failures2))

        bad_chain = {**healthy, "chain_verified": False}
        ok3, _ = mod.evaluate_budgets(bad_chain, enforce_budgets=False)
        self.assertFalse(ok3)

        bad_5xx = {**healthy, "replay_http_5xx": 1}
        ok4, _ = mod.evaluate_budgets(bad_5xx, enforce_budgets=False)
        self.assertFalse(ok4)

        # Timing budget fails under enforce_budgets=True, passes under --report-only
        slow = {**healthy, "fanout_p95_ms": 999.0}
        ok5, failures5 = mod.evaluate_budgets(slow, enforce_budgets=True)
        self.assertFalse(ok5)
        self.assertTrue(any("fanout_p95_ms" in f for f in failures5))
        ok6, _ = mod.evaluate_budgets(slow, enforce_budgets=False)
        self.assertTrue(ok6)

    def test_cli_smoke_mode_functional_and_impossible_budget_exit_1(self):
        self.assertTrue(SCRIPT.is_file(), "scripts/benchmark_soak.py must exist")
        self.assertTrue(os.access(SCRIPT, os.X_OK), "scripts/benchmark_soak.py must be executable")

        with tempfile.TemporaryDirectory() as d:
            out_file = Path(d) / "smoke.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--mode",
                    "smoke",
                    "--report-only",
                    "--json-out",
                    str(out_file),
                ],
                cwd=ROOT,
                env={
                    **os.environ,
                    "SDL_VIDEODRIVER": "dummy",
                    "SDL_AUDIODRIVER": "dummy",
                    "PYTHONDONTWRITEBYTECODE": "1",
                },
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + "\n" + proc.stdout)
            summary = json.loads(proc.stdout)
            self.assertEqual(summary["mode"], "smoke")
            self.assertTrue(summary["ok"])
            m = summary["metrics"]
            self.assertEqual(m["frame_errors"], 0)
            self.assertEqual(m["monotonicity_errors"], 0)
            self.assertEqual(m["replay_http_5xx"], 0)
            self.assertEqual(m["cap_rejection_status"], 403)
            self.assertTrue(m["chain_verified"])
            self.assertTrue(out_file.is_file())

            # Impossible budget under --enforce-budgets MUST exit 1!
            proc_fail = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--mode",
                    "smoke",
                    "--enforce-budgets",
                    "--budget-override",
                    json.dumps({"max_fanout_p50_ms": 0.0001}),
                ],
                cwd=ROOT,
                env={
                    **os.environ,
                    "SDL_VIDEODRIVER": "dummy",
                    "SDL_AUDIODRIVER": "dummy",
                    "PYTHONDONTWRITEBYTECODE": "1",
                },
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc_fail.returncode, 1, proc_fail.stdout)
            fail_summary = json.loads(proc_fail.stdout)
            self.assertFalse(fail_summary["ok"])
            self.assertTrue(fail_summary["failures"])


if __name__ == "__main__":
    unittest.main()
