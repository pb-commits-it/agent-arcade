import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from arcade.engine import Engine, Conflict
from arcade.journal import (
    ALLOWED_KINDS,
    CanonicalReplay,
    ExportReceipt,
    JournalIntegrityError,
    SessionJournal,
    VerificationResult,
    export_jsonl,
    load_jsonl,
    project_timeline,
    redact_message,
    verify_chain,
)
from arcade.library import installed

ROOT = Path(__file__).resolve().parents[1]
ROM = ROOT / "assets/tobudx.gb"


class JournalTests(unittest.TestCase):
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
        self.epoch = self.e.claim("owner-1")["epoch"]
        self.e.begin_turn("owner-1", self.epoch, 6)

    def tearDown(self):
        self.e.close()
        self.tmp.cleanup()

    def test_append_only_triggers_block_update_and_delete(self):
        with self.assertRaises(sqlite3.DatabaseError):
            with self.e.db:
                self.e.db.execute(
                    "UPDATE session_journal SET seq = 999 WHERE event_id = 1"
                )
        with self.assertRaises(sqlite3.DatabaseError):
            with self.e.db:
                self.e.db.execute("DELETE FROM session_journal WHERE event_id = 1")

    def test_sqlite_jsonl_roundtrip_and_bit_level_tamper_detection(self):
        self.e.act(
            owner="owner-1",
            epoch=self.epoch,
            action_id="act-roundtrip-01",
            expected_seq=0,
            buttons=["start"],
            frames=60,
        )
        self.e.choose_game("owner-1", self.epoch, "choice-roundtrip-01", "2048")
        self.e.move("owner-1", self.epoch, "lounge")
        self.e.move("owner-1", self.epoch, "lounge")  # no-op, should not journal
        self.e.say("Moss", "Reached lounge cleanly.", "agent")

        res = verify_chain(self.e.journal)
        self.assertIsInstance(res, VerificationResult)
        self.assertTrue(res.ok, res.errors)
        self.assertEqual(res.event_count, 6)  # baseline, turn_begin, action_commit, game_switch, room_move, agent_speech
        self.assertEqual(res.corrupt_frames, 0)
        self.assertGreaterEqual(res.verified_frames, 2)

        dest = self.root / "export.jsonl"
        receipt = export_jsonl(self.e.journal, dest)
        self.assertIsInstance(receipt, ExportReceipt)
        self.assertEqual(receipt.event_count, 6)
        self.assertEqual(receipt.head_hash, res.head_hash)
        self.assertEqual(os.stat(dest).st_mode & 0o777, 0o600)

        replay = load_jsonl(dest)
        self.assertIsInstance(replay, CanonicalReplay)
        self.assertEqual(len(replay.events), 6)
        self.assertEqual(replay.head_hash, res.head_hash)
        self.assertEqual([e["kind"] for e in replay.events], [
            "baseline",
            "turn_begin",
            "action_commit",
            "game_switch",
            "room_move",
            "agent_speech",
        ])

        timeline = project_timeline(replay)
        self.assertEqual(len(timeline), 6)
        self.assertTrue(timeline[0]["has_frame"])
        self.assertTrue(timeline[2]["has_frame"])
        self.assertTrue(timeline[3]["has_frame"])
        self.assertFalse(timeline[4]["has_frame"])

        # Bit-level tamper: alter one character in payload
        lines = dest.read_text("utf-8").splitlines()
        tampered = self.root / "tampered.jsonl"
        obj = json.loads(lines[2])
        obj["payload"]["frames"] = 13
        lines[2] = json.dumps(obj, sort_keys=True, separators=(",", ":"))
        tampered.write_text("\n".join(lines) + "\n", encoding="utf-8")
        with self.assertRaises(JournalIntegrityError):
            load_jsonl(tampered)
        self.assertFalse(verify_chain(tampered).ok)

        # Tamper: reorder / gap event_id
        gap_file = self.root / "gap.jsonl"
        raw_lines = dest.read_text("utf-8").splitlines()
        gap_file.write_text("\n".join([raw_lines[0], raw_lines[2]]) + "\n", encoding="utf-8")
        with self.assertRaises(JournalIntegrityError):
            load_jsonl(gap_file)

        # Tamper: empty line / malformed JSON
        bad_file = self.root / "bad.jsonl"
        bad_file.write_text(raw_lines[0] + "\n\n" + raw_lines[1] + "\n", encoding="utf-8")
        with self.assertRaises(JournalIntegrityError):
            load_jsonl(bad_file)

        empty_file = self.root / "empty.jsonl"
        empty_file.write_text("", encoding="utf-8")
        with self.assertRaises(JournalIntegrityError):
            load_jsonl(empty_file)

    def test_anchored_segment_export_and_load(self):
        for i in range(4):
            self.e.act(
                owner="owner-1",
                epoch=self.epoch,
                action_id=f"act-seg-{i:04d}",
                expected_seq=i,
                buttons=["a"],
                frames=8,
            )
        seg_path = self.root / "segment.jsonl"
        receipt = export_jsonl(self.e.journal, seg_path, from_event_id=3)
        self.assertEqual(receipt.first_event_id, 3)
        replay = load_jsonl(seg_path)
        self.assertEqual(replay.events[0]["event_id"], 3)
        self.assertEqual(replay.anchor_prev_hash, receipt.anchor_prev_hash)
        self.assertTrue(verify_chain(seg_path).ok)

    def test_rollback_atomicity_on_snapshot_and_db_error(self):
        before_count = self.e.journal.event_count()
        with patch.object(
            self.e, "snapshot", side_effect=RuntimeError("injected snapshot error")
        ):
            with self.assertRaises(RuntimeError):
                self.e.act(
                    owner="owner-1",
                    epoch=self.epoch,
                    action_id="act-fail-snap-01",
                    expected_seq=0,
                    buttons=["start"],
                    frames=10,
                )
        self.assertEqual(self.e.journal.event_count(), before_count)
        self.assertEqual(self.e.state()["seq"], 0)

        # Mid-transaction error inside journal.append rolls back current/actions/budget/clips too
        with patch.object(
            self.e.journal, "append", side_effect=sqlite3.OperationalError("injected journal write error")
        ):
            with self.assertRaises(sqlite3.OperationalError):
                self.e.act(
                    owner="owner-1",
                    epoch=self.epoch,
                    action_id="act-fail-db-01",
                    expected_seq=0,
                    buttons=["start"],
                    frames=10,
                )
        self.assertEqual(self.e.journal.event_count(), before_count)
        self.assertEqual(self.e.state()["seq"], 0)
        self.assertIsNone(self.e.clip())
        self.assertEqual(
            self.e.db.execute("SELECT remaining FROM budget").fetchone()[0], 6
        )
        self.assertTrue(verify_chain(self.e.journal).ok)

    def test_idempotent_retry_dedupe_and_restart_continuity(self):
        self.e.act(
            owner="owner-1",
            epoch=self.epoch,
            action_id="act-idem-0001",
            expected_seq=0,
            buttons=["start"],
            frames=10,
        )
        after_first_act = self.e.journal.event_count()
        # Duplicate act must not append again
        dup = self.e.act(
            owner="owner-1",
            epoch=self.epoch,
            action_id="act-idem-0001",
            expected_seq=0,
            buttons=["start"],
            frames=10,
        )
        self.assertTrue(dup["duplicate"])
        self.assertEqual(self.e.journal.event_count(), after_first_act)

        # Message receive + duplicate retry
        msg = self.e.receive_message("req-idem-0001", "Hello resident!", "client-hash-secret-abc")
        after_msg = self.e.journal.event_count()
        msg_dup = self.e.receive_message("req-idem-0001", "Hello resident!", "client-hash-secret-abc")
        self.assertTrue(msg_dup["duplicate"])
        self.assertEqual(self.e.journal.event_count(), after_msg)

        # Resolve + duplicate resolve
        res1 = self.e.resolve_message("owner-1", self.epoch, msg["id"], "Hi visitor!")
        self.assertFalse(res1["duplicate"])
        after_reply = self.e.journal.event_count()
        res2 = self.e.resolve_message("owner-1", self.epoch, msg["id"], "Hi visitor!")
        self.assertTrue(res2["duplicate"])
        self.assertEqual(self.e.journal.event_count(), after_reply)

        # Game switch + duplicate switch
        sw1 = self.e.choose_game("owner-1", self.epoch, "choice-idem-0001", "2048")
        self.assertTrue(sw1["changed"])
        after_sw = self.e.journal.event_count()
        sw2 = self.e.choose_game("owner-1", self.epoch, "choice-idem-0001", "2048")
        self.assertEqual(sw1["seq"], sw2["seq"])
        self.assertEqual(self.e.journal.event_count(), after_sw)

        # Restart continuity: no duplicate baseline, chain continues cleanly
        head_before = verify_chain(self.e.journal).head_hash
        count_before = self.e.journal.event_count()
        self.e.close()
        self.e = Engine(
            self.root,
            ROM,
            resident_name="Moss",
            resident_id="moss",
            games=self.engine_games,
            game_id="tobu-tobu-girl-deluxe",
        )
        self.assertEqual(self.e.journal.event_count(), count_before)
        self.assertEqual(verify_chain(self.e.journal).head_hash, head_before)
        self.epoch = self.e.claim("owner-2")["epoch"]
        self.e.begin_turn("owner-2", self.epoch, 2)
        self.assertEqual(self.e.journal.event_count(), count_before + 1)
        self.assertTrue(verify_chain(self.e.journal).ok)

    def test_v01_upgrade_seeds_single_baseline_event(self):
        # Simulate a v0.1 database by dropping journal tables and triggers
        self.e.close()
        conn = sqlite3.connect(self.root / "world.sqlite")
        with conn:
            conn.executescript("""
                DROP TRIGGER IF EXISTS trg_session_journal_no_update;
                DROP TRIGGER IF EXISTS trg_session_journal_no_delete;
                DROP TABLE IF EXISTS session_journal;
                DROP TABLE IF EXISTS journal_text;
                DROP TABLE IF EXISTS journal_frames;
                DROP TABLE IF EXISTS journal_snapshots;
            """)
        conn.close()

        self.e = Engine(
            self.root,
            ROM,
            resident_name="Moss",
            resident_id="moss",
            games=self.engine_games,
            game_id="tobu-tobu-girl-deluxe",
        )
        self.assertEqual(self.e.journal.event_count(), 1)
        row = self.e.db.execute("SELECT * FROM session_journal WHERE event_id=1").fetchone()
        self.assertEqual(row["kind"], "baseline")
        payload = json.loads(row["payload_json"])
        self.assertEqual(payload["reason"], "v0.1_upgrade")
        self.assertTrue(verify_chain(self.e.journal).ok)

    def test_salted_redaction_and_canary_request_id_and_secret_exclusion(self):
        canary_req_id = "canary-visitor-req-99887766"
        canary_text = "Secret visitor phrase 42"
        canary_client = "deadbeef" * 8
        msg = self.e.receive_message(canary_req_id, canary_text, canary_client)
        reply = self.e.resolve_message("owner-1", self.epoch, msg["id"], "Reply secret phrase 99")

        # 1. Verify raw text, request_id, and client digest NEVER appear in session_journal
        rows = self.e.db.execute("SELECT * FROM session_journal").fetchall()
        for row in rows:
            raw_json = row["payload_json"]
            self.assertNotIn(canary_req_id, raw_json)
            self.assertNotIn(canary_text, raw_json)
            self.assertNotIn("Reply secret phrase 99", raw_json)
            self.assertNotIn(canary_client, raw_json)

        # Verify visitor_message payload has salted text_sha256 and request_id_sha256
        vrow = self.e.db.execute(
            "SELECT * FROM session_journal WHERE kind='visitor_message'"
        ).fetchone()
        vpayload = json.loads(vrow["payload_json"])
        self.assertEqual(
            vpayload["request_id_sha256"],
            hashlib.sha256(canary_req_id.encode("utf-8")).hexdigest(),
        )
        # text_sha256 must NOT equal unsalted sha256(text)
        self.assertNotEqual(
            vpayload["text_sha256"],
            hashlib.sha256(canary_text.encode("utf-8")).hexdigest(),
        )
        jt = self.e.db.execute(
            "SELECT * FROM journal_text WHERE event_id=?", (vrow["event_id"],)
        ).fetchone()
        self.assertIsNotNone(jt["text_salt"])
        self.assertEqual(
            vpayload["text_sha256"],
            hashlib.sha256((jt["text_salt"] + canary_text).encode("utf-8")).hexdigest(),
        )

        # 2. Verify JSONL export and timeline projection never leak canary_req_id or raw text
        dest = self.root / "privacy.jsonl"
        export_jsonl(self.e.journal, dest)
        exported_text = dest.read_text("utf-8")
        self.assertNotIn(canary_req_id, exported_text)
        self.assertNotIn(canary_text, exported_text)
        self.assertNotIn("Reply secret phrase 99", exported_text)
        self.assertNotIn(canary_client, exported_text)
        self.assertNotIn(jt["text_salt"], exported_text)

        tl_str = json.dumps(project_timeline(self.e.journal))
        self.assertNotIn(canary_req_id, tl_str)
        self.assertNotIn(canary_text, tl_str)

        # 3. Redact visitor message and agent reply; chain MUST stay 100% green
        r1 = redact_message(self.e.db, msg["id"])
        self.assertEqual(r1["journal_rows_redacted"], 1)
        self.assertEqual(r1["messages_redacted"], 1)
        r2 = redact_message(self.e.db, reply["reply_id"])
        self.assertEqual(r2["journal_rows_redacted"], 1)
        self.assertEqual(r2["messages_redacted"], 1)

        jt_after = self.e.db.execute(
            "SELECT * FROM journal_text WHERE event_id=?", (vrow["event_id"],)
        ).fetchone()
        self.assertIsNone(jt_after["text"])
        self.assertIsNone(jt_after["text_salt"])
        self.assertIsNone(jt_after["request_id"])
        self.assertEqual(jt_after["redacted"], 1)
        self.assertIsNotNone(jt_after["redacted_at"])

        m_after = self.e.db.execute(
            "SELECT text FROM messages WHERE id=?", (msg["id"],)
        ).fetchone()
        self.assertEqual(m_after["text"], "[redacted]")

        # Chain still verifies 100% green!
        self.assertTrue(verify_chain(self.e.journal).ok)

    def test_journal_text_500_retention_preserves_pending_visitor_message(self):
        pending_msg = self.e.receive_message("req-pending-stay", "Hold onto me!", "client-p")
        for i in range(520):
            self.e.say("Moss", f"speech-{i}", "agent")
        count = self.e.db.execute("SELECT COUNT(*) FROM journal_text").fetchone()[0]
        self.assertLessEqual(count, 501)
        # Pending visitor message text MUST still exist
        row = self.e.db.execute(
            "SELECT text FROM journal_text WHERE message_id=?", (pending_msg["id"],)
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["text"], "Hold onto me!")
        # Older agent speech must have been pruned
        oldest = self.e.db.execute(
            "SELECT text FROM journal_text WHERE text='speech-0'"
        ).fetchone()
        self.assertIsNone(oldest)

        # Once dismissed, retention prunes the old resolved message too
        self.e.resolve_message("owner-1", self.epoch, pending_msg["id"], text=None)
        row_after = self.e.db.execute(
            "SELECT text FROM journal_text WHERE message_id=?", (pending_msg["id"],)
        ).fetchone()
        self.assertIsNone(row_after)
        self.assertTrue(verify_chain(self.e.journal).ok)

    def test_snapshot_preserving_frame_pruning_and_corruption_detection(self):
        self.e.close()
        with patch.dict(os.environ, {"ARCADE_MAX_JOURNAL_FRAMES": "5"}):
            with self.assertRaises(ValueError):
                Engine(self.root, ROM, resident_id="moss")

        with patch.dict(os.environ, {"ARCADE_MAX_JOURNAL_FRAMES": "10"}):
            self.e = Engine(
                self.root,
                ROM,
                resident_name="Moss",
                resident_id="moss",
                games=self.engine_games,
                game_id="tobu-tobu-girl-deluxe",
            )
            self.epoch = self.e.claim("owner-prune")["epoch"]
            # Append 40 distinct frame events directly via journal.append so each PNG is unique
            for i in range(40):
                fake_png = f"\x89PNG\r\n\x1a\nFRAME-{i:04d}".encode("latin1")
                with self.e.db:
                    self.e.journal.append(
                        kind="action_commit",
                        seq=i + 1,
                        game_id="tobu-tobu-girl-deluxe",
                        game_frame=120 + (i + 1) * 10,
                        payload={
                            "action_id": f"synth-{i:04d}",
                            "buttons": ["a"],
                            "frames": 9,
                            "advanced_frames": 10,
                        },
                        png=fake_png,
                        location="cabinet",
                    )

            # Snapshot-referenced frames MUST still be retained in journal_frames
            snap_hashes = {
                r[0]
                for r in self.e.db.execute(
                    "SELECT DISTINCT frame_sha256 FROM journal_snapshots WHERE frame_sha256 IS NOT NULL"
                )
            }
            retained_hashes = {
                r[0]
                for r in self.e.db.execute("SELECT frame_sha256 FROM journal_frames")
            }
            self.assertTrue(snap_hashes.issubset(retained_hashes))
            self.assertGreaterEqual(len(snap_hashes), 2)

            # Some non-snapshot frames MUST have been pruned, and verify_chain classifies them as pruned (ok=True)
            v = verify_chain(self.e.journal)
            self.assertTrue(v.ok, v.errors)
            self.assertGreater(v.pruned_frames, 0)
            self.assertEqual(v.corrupt_frames, 0)

            # Corrupt a retained PNG blob -> verify_chain MUST fail closed!
            some_hash = next(iter(retained_hashes))
            with self.e.db:
                self.e.db.execute(
                    "UPDATE journal_frames SET png=? WHERE frame_sha256=?",
                    (b"CORRUPTED-BYTES", some_hash),
                )
            v_bad = verify_chain(self.e.journal)
            self.assertFalse(v_bad.ok)
            self.assertEqual(v_bad.corrupt_frames, 1)

    def test_cli_verify_and_redact(self):
        msg = self.e.receive_message("req-cli-0001", "CLI redact target", "cli-client")
        self.e.close()

        proc = subprocess.run(
            [sys.executable, "-m", "arcade.journal", "verify", "--state-dir", str(self.root)],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data["ok"])

        proc_redact = subprocess.run(
            [
                sys.executable,
                "-m",
                "arcade.journal",
                "redact",
                "--state-dir",
                str(self.root),
                "--message-id",
                str(msg["id"]),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc_redact.returncode, 0, proc_redact.stderr)
        red = json.loads(proc_redact.stdout)
        self.assertEqual(red["journal_rows_redacted"], 1)

        # Verify still exits 0 after redaction
        proc2 = subprocess.run(
            [sys.executable, "-m", "arcade.journal", "verify", "--state-dir", str(self.root)],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertTrue(json.loads(proc2.stdout)["ok"])

        # Re-open for tearDown safety
        self.e = Engine(self.root, ROM, resident_id="moss")

    def test_allowed_kinds_and_validation(self):
        self.assertIsInstance(self.e.journal, SessionJournal)
        self.assertIn("baseline", ALLOWED_KINDS)
        self.assertIn("checkpoint_recovered", ALLOWED_KINDS)
        with self.assertRaises(ValueError):
            with self.e.db:
                self.e.journal.append(
                    kind="unknown_kind",
                    seq=0,
                    game_id="tobu-tobu-girl-deluxe",
                    game_frame=120,
                    payload={},
                    location="cabinet",
                )
        with self.assertRaises(Conflict):
            # Reusing existing test check just to verify Conflict import stays clean
            self.e.claim("other-owner")


if __name__ == "__main__":
    unittest.main()
