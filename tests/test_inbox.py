import tempfile, unittest
from pathlib import Path
from arcade.engine import Engine, Conflict
from arcade.inbox import AdmissionLimited

ROM = Path(__file__).resolve().parents[1] / "assets/tobudx.gb"


class InboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.e = Engine(self.root, ROM)
        self.epoch = self.e.claim("moss")["epoch"]

    def tearDown(self):
        self.e.close()
        self.tmp.cleanup()

    def test_request_retry_survives_restart_and_rate_limit(self):
        receipt = self.e.receive_message("request-001", "hello", "visitor")
        self.e.close()
        self.e = Engine(self.root, ROM)
        self.epoch = self.e.claim("moss")["epoch"]
        retry = self.e.receive_message("request-001", "hello", "visitor")
        self.assertEqual(retry["id"], receipt["id"])
        self.assertTrue(retry["duplicate"])
        with self.assertRaises(Conflict):
            self.e.receive_message("request-001", "different", "visitor")
        with self.assertRaises(AdmissionLimited):
            self.e.receive_message("request-002", "hello", "visitor")
        self.assertEqual(
            len(self.e.pending_messages("moss", self.epoch)["messages"]), 1
        )

    def test_reply_is_atomic_idempotent_and_fenced(self):
        message = self.e.receive_message("request-001", "hello", "visitor")["id"]
        with self.assertRaises(Conflict):
            self.e.resolve_message("other", self.epoch, message, "hello back")
        first = self.e.resolve_message("moss", self.epoch, message, "hello back")
        again = self.e.resolve_message("moss", self.epoch, message, "hello back")
        self.assertEqual(first["reply_id"], again["reply_id"])
        self.assertEqual(first["status"], "answered")
        self.assertEqual(self.e.pending_messages("moss", self.epoch)["remaining"], 0)
        self.assertEqual(len(self.e.state()["messages"]), 2)

    def test_unanswered_message_survives_transcript_retention(self):
        message = self.e.receive_message("request-001", "Please help", "visitor")["id"]
        for n in range(520):
            self.e.say("Moss", str(n), "agent")
        self.assertNotIn(message, [m["id"] for m in self.e.state()["messages"]])
        self.assertEqual(
            self.e.pending_messages("moss", self.epoch)["messages"][0]["id"], message
        )
        result = self.e.resolve_message(
            "moss", self.epoch, message, "Here is my answer"
        )
        self.assertEqual(result["status"], "answered")
        retry = self.e.resolve_message("moss", self.epoch, message, "Here is my answer")
        self.assertEqual(result["reply_id"], retry["reply_id"])
        self.assertEqual(self.e.pending_messages("moss", self.epoch)["remaining"], 0)

    def test_oldest_first_paging_does_not_skip_messages(self):
        ids = [
            self.e.receive_message("request-" + str(n), str(n), str(n))["id"]
            for n in range(12)
        ]
        self.assertEqual(
            [m["id"] for m in self.e.pending_messages("moss", self.epoch)["messages"]],
            ids[:8],
        )
        for message in ids[:8]:
            self.e.resolve_message("moss", self.epoch, message)
        self.assertEqual(
            [m["id"] for m in self.e.pending_messages("moss", self.epoch)["messages"]],
            ids[8:],
        )
