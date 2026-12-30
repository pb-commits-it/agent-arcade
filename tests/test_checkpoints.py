import hashlib
import json
import os
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from arcade.checkpoints import (
    CheckpointCorruptionError,
    CheckpointSealMismatchError,
    CheckpointStore,
    RecoveryReport,
    SlotRecord,
    VerificationReport,
    write_atomic,
)
from arcade.engine import Engine
from arcade.journal import verify_chain
from arcade.library import installed

ROOT = Path(__file__).resolve().parents[1]
ROM = ROOT / "assets/tobudx.gb"
FAKE_PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


class CheckpointStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cp_dir = self.root / "checkpoints"

    def tearDown(self):
        self.tmp.cleanup()

    def test_rotation_ring_bounds_permissions_and_orphan_cleanup(self):
        store = CheckpointStore(self.cp_dir, resident_id="moss", max_slots=3)
        # Seed stale orphan temp files
        (self.cp_dir / ".slot-000001.state.tmp.99999.deadbeef").write_bytes(b"junk")
        (self.cp_dir / ".manifest.json.tmp.99999.deadbeef").write_bytes(b"junk")

        for i in range(1, 6):
            rec = store.rotate(
                seq=i,
                frames=120 + i * 10,
                game_id="tobu-tobu-girl-deluxe",
                rom_hash="a" * 64,
                core="2.9.1",
                state_bytes=f"state-{i}".encode(),
                png_bytes=FAKE_PNG + f"-{i}".encode(),
            )
            self.assertIsInstance(rec, SlotRecord)
            self.assertEqual(rec.generation, i)

        self.assertEqual(os.stat(self.cp_dir).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(self.cp_dir / "manifest.json").st_mode & 0o777, 0o600)

        # Only newest 3 slots remain on disk, orphan temps pruned
        state_files = sorted(p.name for p in self.cp_dir.glob("slot-*.state"))
        self.assertEqual(
            state_files,
            ["slot-000003.state", "slot-000004.state", "slot-000005.state"],
        )
        self.assertEqual(list(self.cp_dir.glob(".*.tmp.*")), [])

        report = store.verify()
        self.assertIsInstance(report, VerificationReport)
        self.assertTrue(report.ok, report.errors)
        self.assertEqual(report.active_generation, 5)
        self.assertEqual(report.valid_slots, 3)

    def test_fsync_precedes_os_replace_during_atomic_rotation(self):
        store = CheckpointStore(self.cp_dir, resident_id="moss", max_slots=3)
        events = []
        real_fsync = os.fsync
        real_replace = os.replace

        def spy_fsync(fd):
            events.append(("fsync", fd))
            return real_fsync(fd)

        def spy_replace(src, dst):
            events.append(("replace", Path(dst).name))
            return real_replace(src, dst)

        with patch("os.fsync", side_effect=spy_fsync), patch(
            "os.replace", side_effect=spy_replace
        ):
            store.rotate(
                seq=1,
                frames=130,
                game_id="tobu-tobu-girl-deluxe",
                rom_hash="b" * 64,
                core="2.9.1",
                state_bytes=b"state-data",
                png_bytes=FAKE_PNG,
            )

        # Every replace must be immediately preceded by at least one fsync, and followed by dir fsync
        replace_indices = [i for i, e in enumerate(events) if e[0] == "replace"]
        self.assertGreaterEqual(len(replace_indices), 3)  # state, png, manifest
        for idx in replace_indices:
            self.assertGreater(idx, 0)
            self.assertEqual(events[idx - 1][0], "fsync")
        self.assertEqual(events[-1][0], "fsync")

    def test_torn_slot_and_torn_manifest_fallback_to_prev(self):
        store = CheckpointStore(self.cp_dir, resident_id="moss", max_slots=5)
        for i in range(1, 4):
            store.rotate(
                seq=i,
                frames=120 + i * 10,
                game_id="tobu-tobu-girl-deluxe",
                rom_hash="c" * 64,
                core="2.9.1",
                state_bytes=f"state-{i}".encode(),
                png_bytes=FAKE_PNG + f"-{i}".encode(),
            )

        # Corrupt slot 3 state file -> iterator skips slot 3 and yields slot 2
        (self.cp_dir / "slot-000003.state").write_bytes(b"TORN-BYTES")
        slots = list(store.iter_verified_slots(rom_hash="c" * 64, core="2.9.1"))
        self.assertEqual([s[0].generation for s in slots], [2, 1])

        # Also corrupt manifest.json -> falls back cleanly to manifest.prev.json!
        (self.cp_dir / "manifest.json").write_text("{torn json", encoding="utf-8")
        slots2 = list(store.iter_verified_slots(rom_hash="c" * 64, core="2.9.1"))
        self.assertEqual([s[0].generation for s in slots2], [2, 1])
        self.assertEqual(slots2[0][1], "manifest.prev.json")

    def test_path_traversal_rejected_in_manifest(self):
        store = CheckpointStore(self.cp_dir, resident_id="moss", max_slots=5)
        store.rotate(
            seq=1,
            frames=120,
            game_id="tobu-tobu-girl-deluxe",
            rom_hash="d" * 64,
            core="2.9.1",
            state_bytes=b"state-1",
            png_bytes=FAKE_PNG,
        )
        evil_file = self.root / "escape.state"
        evil_file.write_bytes(b"evil")
        body = {
            "schema_version": 1,
            "resident_id": "moss",
            "active_generation": 1,
            "slots": [
                {
                    "generation": 1,
                    "seq": 1,
                    "frames": 120,
                    "game_id": "tobu-tobu-girl-deluxe",
                    "rom_hash": "d" * 64,
                    "core": "2.9.1",
                    "state_file": "../escape.state",
                    "state_bytes": 4,
                    "state_sha256": hashlib.sha256(b"evil").hexdigest(),
                    "png_file": "slot-000001.png",
                    "png_bytes": len(FAKE_PNG),
                    "png_sha256": hashlib.sha256(FAKE_PNG).hexdigest(),
                    "created_at": round(time.time(), 6),
                }
            ],
        }
        digest = hashlib.sha256(
            json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
        ).hexdigest()
        write_atomic(
            self.cp_dir / "manifest.json",
            json.dumps({**body, "manifest_sha256": digest}).encode("utf-8"),
        )
        # Also remove prev so only tampered manifest exists
        (self.cp_dir / "manifest.prev.json").unlink(missing_ok=True)
        report = store.verify()
        self.assertFalse(report.ok)
        self.assertEqual(
            list(store.iter_verified_slots(rom_hash="d" * 64, core="2.9.1")), []
        )


class EngineCheckpointIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        games, _ = installed()
        self.engine_games = {
            ident: {**g, "path": str(ROOT / "assets" / g["rom_file"])}
            for ident, g in games.items()
        }
        self.e = Engine(
            self.root,
            ROM,
            resident_name="Moss",
            resident_id="moss",
            games=self.engine_games,
            game_id="tobu-tobu-girl-deluxe",
        )
        self.epoch = self.e.claim("cp-owner")["epoch"]
        self.e.begin_turn("cp-owner", self.epoch, 6)

    def tearDown(self):
        self.e.close()
        self.tmp.cleanup()

    def test_nonfatal_rotate_faults_in_act_and_choose_game_keep_sqlite_and_pyboy_in_sync(self):
        # 1. OSError during Engine.act rotate() must NOT roll back SQLite or PyBoy
        with patch.object(
            self.e.checkpoints, "rotate", side_effect=OSError(28, "No space left on device")
        ):
            res = self.e.act(
                owner="cp-owner",
                epoch=self.epoch,
                action_id="cp-fault-act-oserr",
                expected_seq=0,
                buttons=["start"],
                frames=20,
            )
        self.assertEqual(res["seq"], 1)
        self.assertTrue(self.e.checkpoint_degraded)
        self.assertEqual(self.e.state()["seq"], 1)
        row = self.e.db.execute("SELECT state, png FROM current").fetchone()
        snap_state, snap_png = self.e.snapshot()
        self.assertEqual(bytes(row["state"]), snap_state)
        self.assertEqual(bytes(row["png"]), snap_png)

        # 2. Generic Exception during Engine.choose_game rotate() must NOT roll back SQLite or PyBoy
        with patch.object(
            self.e.checkpoints, "rotate", side_effect=RuntimeError("unexpected serializer fault")
        ):
            sw = self.e.choose_game("cp-owner", self.epoch, "cp-fault-switch-exc", "2048")
        self.assertEqual(sw["game_id"], "2048")
        self.assertEqual(sw["seq"], 2)
        self.assertTrue(self.e.checkpoint_degraded)
        self.assertEqual(self.e.game_id, "2048")
        row2 = self.e.db.execute("SELECT seq, state, png FROM current").fetchone()
        self.assertEqual(row2["seq"], 2)
        snap_state2, snap_png2 = self.e.snapshot()
        self.assertEqual(bytes(row2["state"]), snap_state2)
        self.assertEqual(bytes(row2["png"]), snap_png2)

        # 3. Next healthy act clears checkpoint_degraded
        res3 = self.e.act(
            owner="cp-owner",
            epoch=self.epoch,
            action_id="cp-recover-healthy",
            expected_seq=2,
            buttons=["right"],
            frames=12,
        )
        self.assertEqual(res3["seq"], 3)
        self.assertFalse(self.e.checkpoint_degraded)
        self.assertTrue(self.e.verify_checkpoints().ok)

    def test_v01_upgrade_fixture_auto_seals_from_current(self):
        self.e.act(
            owner="cp-owner",
            epoch=self.epoch,
            action_id="cp-v01-seed",
            expected_seq=0,
            buttons=["start"],
            frames=20,
        )
        self.e.close()

        # Simulate a pure v0.1 DB: remove current_integrity table and checkpoints dir
        conn = sqlite3.connect(self.root / "world.sqlite")
        with conn:
            conn.execute("DROP TABLE IF EXISTS current_integrity")
        conn.close()
        for p in sorted((self.root / "checkpoints").rglob("*"), reverse=True):
            if p.is_file():
                p.unlink()
        (self.root / "checkpoints").rmdir()

        self.e = Engine(
            self.root,
            ROM,
            resident_name="Moss",
            resident_id="moss",
            games=self.engine_games,
            game_id="tobu-tobu-girl-deluxe",
        )
        self.assertEqual(self.e.state()["seq"], 1)
        seal = self.e.db.execute("SELECT * FROM current_integrity WHERE id=1").fetchone()
        self.assertIsNotNone(seal)
        self.assertEqual(seal["seq"], 1)
        self.assertTrue(self.e.verify_checkpoints().ok)

    def test_repeated_restart_zero_churn_idempotency(self):
        for i in range(5):
            self.e.act(
                owner="cp-owner",
                epoch=self.epoch,
                action_id=f"cp-ring-{i:04d}",
                expected_seq=i,
                buttons=["a"],
                frames=10,
            )
        before_report = self.e.verify_checkpoints()
        before_gen = before_report.active_generation
        before_slots = sorted(
            p.name for p in (self.root / "checkpoints").glob("slot-*.state")
        )

        # Restart 6 times with no new actions -> active_generation & slot ring MUST NOT advance!
        for _ in range(6):
            self.e.close()
            self.e = Engine(
                self.root,
                ROM,
                resident_name="Moss",
                resident_id="moss",
                games=self.engine_games,
                game_id="tobu-tobu-girl-deluxe",
            )

        after_report = self.e.verify_checkpoints()
        self.assertEqual(after_report.active_generation, before_gen)
        after_slots = sorted(
            p.name for p in (self.root / "checkpoints").glob("slot-*.state")
        )
        self.assertEqual(after_slots, before_slots)

    def test_revert_then_reland_quarantines_and_requires_explicit_reseal_or_restore(self):
        self.e.act(
            owner="cp-owner",
            epoch=self.epoch,
            action_id="cp-ahead-01",
            expected_seq=0,
            buttons=["start"],
            frames=20,
        )
        # Capture state at seq=1, then advance PyBoy cleanly to seq=2 in current WITHOUT updating current_integrity
        self.e.pyboy.tick(16, True)
        advanced_state, advanced_png = self.e.snapshot()
        self.e.close()

        conn = sqlite3.connect(self.root / "world.sqlite")
        with conn:
            conn.execute(
                "UPDATE current SET seq=2, frames=frames+16, state=?, png=?, updated=?",
                (advanced_state, advanced_png, time.time()),
            )
        conn.close()

        # Boot MUST fail closed with CheckpointSealMismatchError and leave current untouched!
        with self.assertRaises(CheckpointSealMismatchError):
            Engine(
                self.root,
                ROM,
                resident_name="Moss",
                resident_id="moss",
                games=self.engine_games,
                game_id="tobu-tobu-girl-deluxe",
            )
        conn = sqlite3.connect(self.root / "world.sqlite")
        self.assertEqual(conn.execute("SELECT seq FROM current").fetchone()[0], 2)
        conn.close()

        # Verify CLI refuses while an engine holds engine.lock, and succeeds when stopped
        # First test reseal CLI when stopped -> accepts seq=2!
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "arcade.checkpoints",
                "reseal",
                "--state-dir",
                str(self.root),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res_data = json.loads(proc.stdout)
        self.assertEqual(res_data["seq"], 2)

        self.e = Engine(
            self.root,
            ROM,
            resident_name="Moss",
            resident_id="moss",
            games=self.engine_games,
            game_id="tobu-tobu-girl-deluxe",
        )
        self.assertEqual(self.e.state()["seq"], 2)

        # While Engine is live (holding engine.lock), CLI reseal & restore-latest MUST refuse!
        for cmd in ("reseal", "restore-latest"):
            live_proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "arcade.checkpoints",
                    cmd,
                    "--state-dir",
                    str(self.root),
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(live_proc.returncode, 0, f"{cmd} must fail while engine.lock is held")

        # Now test restore-latest CLI when stopped after simulating another rollback mismatch
        self.e.close()
        conn = sqlite3.connect(self.root / "world.sqlite")
        with conn:
            conn.execute("UPDATE current SET seq=99, frames=frames+400")
        conn.close()

        proc_restore = subprocess.run(
            [
                sys.executable,
                "-m",
                "arcade.checkpoints",
                "restore-latest",
                "--state-dir",
                str(self.root),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc_restore.returncode, 0, proc_restore.stderr)
        restored = json.loads(proc_restore.stdout)
        self.assertEqual(restored["seq"], 2)
        self.assertTrue(Path(restored["quarantine_state_path"]).is_file())

        self.e = Engine(
            self.root,
            ROM,
            resident_name="Moss",
            resident_id="moss",
            games=self.engine_games,
            game_id="tobu-tobu-girl-deluxe",
        )
        self.assertEqual(self.e.state()["seq"], 2)
        self.assertTrue(verify_chain(self.e.journal).ok)

    def test_unchanged_seq_frames_hash_mismatch_quarantines_and_auto_recovers(self):
        self.e.act(
            owner="cp-owner",
            epoch=self.epoch,
            action_id="cp-corrupt-seed",
            expected_seq=0,
            buttons=["start"],
            frames=24,
        )
        good_state, good_png = self.e.snapshot()
        self.e.close()

        # Bit-rot: mutate one byte of current.state WITHOUT changing (seq, frames)
        mutated = bytearray(good_state)
        mutated[-1] ^= 0xFF
        conn = sqlite3.connect(self.root / "world.sqlite")
        with conn:
            conn.execute("UPDATE current SET state=? WHERE id=1", (bytes(mutated),))
        conn.close()

        # Boot detects unchanged-(seq, frames) hash mismatch -> copies aside + auto-recovers!
        self.e = Engine(
            self.root,
            ROM,
            resident_name="Moss",
            resident_id="moss",
            games=self.engine_games,
            game_id="tobu-tobu-girl-deluxe",
        )
        self.assertEqual(self.e.state()["seq"], 1)
        recovered_state, recovered_png = self.e.snapshot()
        self.assertEqual(recovered_state, good_state)
        self.assertEqual(recovered_png, good_png)

        # Quarantine files exist with 0o600
        q_states = list((self.root / "checkpoints").glob("quarantine-current-*.state"))
        q_metas = list((self.root / "checkpoints").glob("quarantine-current-*.json"))
        self.assertEqual(len(q_states), 1)
        self.assertEqual(len(q_metas), 1)
        self.assertEqual(os.stat(q_states[0]).st_mode & 0o777, 0o600)
        self.assertEqual(q_states[0].read_bytes(), bytes(mutated))

        # Journal recorded checkpoint_recovered and remains chain-valid
        kinds = [
            r[0]
            for r in self.e.db.execute(
                "SELECT kind FROM session_journal ORDER BY event_id ASC"
            )
        ]
        self.assertEqual(kinds[-1], "checkpoint_recovered")
        self.assertTrue(verify_chain(self.e.journal).ok)

        # Live frame published with phase="recovered"
        _, packet = self.e.live.latest()
        hdr_len = struct.unpack("!I", packet[:4])[0]
        meta = json.loads(packet[4 : 4 + hdr_len])
        self.assertEqual(meta["phase"], "recovered")

    def test_zero_valid_slots_under_corruption_fails_closed(self):
        self.e.close()
        conn = sqlite3.connect(self.root / "world.sqlite")
        with conn:
            conn.execute("UPDATE current SET state=? WHERE id=1", (b"NOT-A-PYBOY-STATE",))
        conn.close()
        # Destroy all checkpoint slots and manifests
        for p in (self.root / "checkpoints").iterdir():
            p.unlink()

        with self.assertRaises(CheckpointCorruptionError):
            Engine(
                self.root,
                ROM,
                resident_name="Moss",
                resident_id="moss",
                games=self.engine_games,
                game_id="tobu-tobu-girl-deluxe",
            )
        # Re-create fresh temp dir for tearDown safety
        self.e = Engine(self.root / "clean-teardown", ROM, resident_id="moss")

    def test_clock_loop_seals_current_integrity_without_slot_churn(self):
        self.e.close()
        self.e = Engine(
            self.root,
            ROM,
            resident_name="Moss",
            resident_id="moss",
            games=self.engine_games,
            game_id="tobu-tobu-girl-deluxe",
            continuous=True,
        )
        before_gen = self.e.verify_checkpoints().active_generation
        self.e.claim("clock-owner")
        time.sleep(0.35)
        self.e.pause()
        row = self.e.db.execute("SELECT seq, frames, state, png FROM current").fetchone()
        seal = self.e.db.execute("SELECT * FROM current_integrity WHERE id=1").fetchone()
        self.assertGreater(row["frames"], 120)
        self.assertEqual(seal["frames"], row["frames"])
        self.assertEqual(seal["state_sha256"], hashlib.sha256(bytes(row["state"])).hexdigest())
        self.assertEqual(seal["png_sha256"], hashlib.sha256(bytes(row["png"])).hexdigest())
        # Zero extra slot rotations from 15 Hz clock loop
        self.assertEqual(self.e.verify_checkpoints().active_generation, before_gen)

    def test_engine_verify_and_restore_methods(self):
        self.e.act(
            owner="cp-owner",
            epoch=self.epoch,
            action_id="cp-method-01",
            expected_seq=0,
            buttons=["start"],
            frames=15,
        )
        rep = self.e.verify_checkpoints()
        self.assertTrue(rep.ok)
        res = self.e.reseal_current()
        self.assertEqual(res["seq"], 1)
        rec = self.e.restore_latest_checkpoint()
        self.assertIsInstance(rec, RecoveryReport)
        self.assertEqual(rec.seq, 1)


if __name__ == "__main__":
    unittest.main()
