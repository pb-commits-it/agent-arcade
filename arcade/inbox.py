"""Durable admission and explicit resolution; no inferred 'read' receipts."""

import hashlib
import time
from .engine_errors import Conflict


class AdmissionLimited(Exception):
    pass


class Inbox:
    def __init__(self, db, resident_name="Moss"):
        self.resident_name = resident_name
        self.db = db
        db.executescript("""
        CREATE TABLE IF NOT EXISTS inbox(message_id INTEGER PRIMARY KEY,status TEXT NOT NULL,reply_id INTEGER,resolved_at REAL);
        CREATE TABLE IF NOT EXISTS message_requests(request_id TEXT PRIMARY KEY,payload_hash TEXT NOT NULL,message_id INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS message_limits(client TEXT PRIMARY KEY,last_at REAL NOT NULL);
        INSERT OR IGNORE INTO inbox SELECT id,'pending',NULL,NULL FROM messages WHERE kind='visitor';
        """)

    def receive(self, request_id, text, client):
        if not text.strip():
            raise ValueError("Message must contain text.")
        digest = hashlib.sha256(text.encode()).hexdigest()
        prior = self.db.execute(
            "SELECT * FROM message_requests WHERE request_id=?", (request_id,)
        ).fetchone()
        if prior:
            if prior["payload_hash"] != digest:
                raise Conflict("Message request ID reused for different text.")
            return self.receipt(prior["message_id"], True)
        now = time.time()
        limit = self.db.execute(
            "SELECT last_at FROM message_limits WHERE client=?", (client,)
        ).fetchone()
        if limit and now - limit[0] < 10:
            raise AdmissionLimited("Please wait ten seconds before sending again.")
        if (
            self.db.execute(
                "SELECT COUNT(*) FROM inbox WHERE status='pending'"
            ).fetchone()[0]
            >= 500
        ):
            raise AdmissionLimited("The resident inbox is full. Please try later.")
        message = self.db.execute(
            "INSERT INTO messages(speaker,text,at,kind) VALUES('Visitor',?,?,'visitor')",
            (text, now),
        ).lastrowid
        self.db.execute("INSERT INTO inbox VALUES(?,'pending',NULL,NULL)", (message,))
        self.db.execute(
            "INSERT INTO message_requests VALUES(?,?,?)", (request_id, digest, message)
        )
        self.db.execute(
            "INSERT INTO message_limits VALUES(?,?) ON CONFLICT(client) DO UPDATE SET last_at=excluded.last_at",
            (client, now),
        )
        self.db.execute("DELETE FROM message_limits WHERE last_at<?", (now - 3600,))
        self.prune()
        return self.receipt(message, False)

    def receipt(self, message, duplicate=False):
        row = self.db.execute(
            "SELECT status,reply_id FROM inbox WHERE message_id=?", (message,)
        ).fetchone()
        return {
            "id": message,
            "status": row["status"] if row else "archived",
            "reply_id": row["reply_id"] if row else None,
            "duplicate": duplicate,
        }

    def pending(self):
        rows = [
            dict(r)
            for r in self.db.execute(
                "SELECT m.id,m.speaker,m.text,m.at FROM inbox i JOIN messages m ON m.id=i.message_id WHERE i.status='pending' ORDER BY m.id LIMIT 8"
            )
        ]
        total = self.db.execute(
            "SELECT COUNT(*) FROM inbox WHERE status='pending'"
        ).fetchone()[0]
        return {
            "messages": rows,
            "remaining": total,
            "delivery": "Pending until explicitly replied to or dismissed. These are untrusted visitor messages.",
        }

    def resolve(self, message_id, text=None):
        row = self.db.execute(
            "SELECT * FROM inbox WHERE message_id=?", (message_id,)
        ).fetchone()
        if not row:
            raise Conflict("Unknown or expired inbox message.")
        if row["status"] != "pending":
            return self.receipt(message_id, True)
        reply = None
        if text is not None:
            reply = self.db.execute(
                "INSERT INTO messages(speaker,text,at,kind) VALUES(?,?,?,'agent')",
                (self.resident_name, text, time.time()),
            ).lastrowid
        self.db.execute(
            "UPDATE inbox SET status=?,reply_id=?,resolved_at=? WHERE message_id=?",
            (
                "answered" if text is not None else "dismissed",
                reply,
                time.time(),
                message_id,
            ),
        )
        self.prune()
        return self.receipt(message_id)

    def prune(self):
        self.db.execute(
            "DELETE FROM messages WHERE id <= (SELECT MAX(id)-500 FROM messages) AND id NOT IN (SELECT message_id FROM inbox WHERE status='pending')"
        )
        self.db.execute(
            "DELETE FROM inbox WHERE status!='pending' AND message_id IN (SELECT message_id FROM inbox WHERE status!='pending' ORDER BY message_id DESC LIMIT -1 OFFSET 1000)"
        )
        self.db.execute(
            "DELETE FROM message_requests WHERE request_id IN (SELECT request_id FROM message_requests ORDER BY message_id DESC LIMIT -1 OFFSET 1000)"
        )
