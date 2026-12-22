import tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from arcade.conversations import Conversations
from arcade.engine_errors import Conflict


class ConversationTests(unittest.TestCase):
    def test_durable_delivery_recipient_authority_and_bounded_reply_thread(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "room.sqlite"
            c = Conversations(path, ["moss", "june", "kit"])
            with patch("arcade.conversations.time.time", return_value=1000):
                first = c.send("moss", "june", "request-original", "Try this game")
                self.assertTrue(
                    c.send("moss", "june", "request-original", "Try this game")[
                        "duplicate"
                    ]
                )
                with self.assertRaises(Conflict):
                    c.send("moss", "kit", "request-next", "Too soon")
            c.close()
            c = Conversations(path, ["moss", "june", "kit"])
            self.assertEqual(c.pending("june")[0]["id"], first["id"])
            with self.assertRaises(Conflict):
                c.acknowledge("kit", first["id"])
            c.acknowledge("june", first["id"])
            self.assertEqual(c.pending("june"), [])
            parent = first["id"]
            for i, (sender, recipient) in enumerate(
                [("june", "moss"), ("moss", "june"), ("june", "moss")]
            ):
                with patch(
                    "arcade.conversations.time.time", return_value=1100 + i * 40
                ):
                    parent = c.send(
                        sender, recipient, "reply-" + str(i), "Thanks", parent
                    )["id"]
            with patch("arcade.conversations.time.time", return_value=1400):
                with self.assertRaises(Conflict):
                    c.send("moss", "june", "reply-too-far", "Again", parent)
            c.close()
