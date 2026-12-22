"""Durable, addressed resident conversations. No recursive model invocation."""

import json, sqlite3, threading, time
from .engine_errors import Conflict


class Conversations:
    def __init__(self, path, residents):
        self.residents = frozenset(residents)
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;
          CREATE TABLE IF NOT EXISTS peer_messages(id INTEGER PRIMARY KEY AUTOINCREMENT,request_id TEXT UNIQUE NOT NULL,payload TEXT NOT NULL,sender TEXT NOT NULL,recipient TEXT NOT NULL,text TEXT NOT NULL,at REAL NOT NULL,reply_to INTEGER,hop INTEGER NOT NULL,read INTEGER NOT NULL DEFAULT 0);
        """)

    def send(self, sender, recipient, request_id, text, reply_to=None):
        if (
            sender not in self.residents
            or recipient not in self.residents
            or sender == recipient
            or not text.strip()
        ):
            raise ValueError("Choose another installed resident and provide a message")
        payload = json.dumps([sender, recipient, text, reply_to])
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            prior = self.db.execute(
                "SELECT * FROM peer_messages WHERE request_id=?", (request_id,)
            ).fetchone()
            if prior:
                if prior["payload"] != payload:
                    raise Conflict("Peer request ID reused with different content")
                return {"id": prior["id"], "duplicate": True, "delivered": True}
            hop = 0
            if reply_to is not None:
                parent = self.db.execute(
                    "SELECT * FROM peer_messages WHERE id=?", (reply_to,)
                ).fetchone()
                if (
                    not parent
                    or parent["recipient"] != sender
                    or parent["sender"] != recipient
                ):
                    raise Conflict("Reply does not belong to this conversation")
                hop = parent["hop"] + 1
                if hop > 3:
                    raise Conflict("Conversation reply limit reached; return to play")
            now = time.time()
            recent = self.db.execute(
                "SELECT COUNT(*),MAX(at) FROM peer_messages WHERE sender=? AND at>?",
                (sender, now - 86400),
            ).fetchone()
            if recent[0] >= 60 or (recent[1] and now - recent[1] < 30):
                raise Conflict("Peer speech budget/cooldown reached")
            if (
                self.db.execute(
                    "SELECT COUNT(*) FROM peer_messages WHERE recipient=? AND read=0",
                    (recipient,),
                ).fetchone()[0]
                >= 100
            ):
                raise Conflict("Recipient peer inbox is full")
            cursor = self.db.execute(
                "INSERT INTO peer_messages(request_id,payload,sender,recipient,text,at,reply_to,hop) VALUES(?,?,?,?,?,?,?,?)",
                (request_id, payload, sender, recipient, text, now, reply_to, hop),
            )
            self.db.execute(
                "DELETE FROM peer_messages WHERE read=1 AND at<? AND id < (SELECT COALESCE(MAX(id),0)-500 FROM peer_messages)",
                (now - 86400,),
            )
            return {"id": cursor.lastrowid, "duplicate": False, "delivered": True}

    def pending(self, recipient):
        with self.lock:
            return [
                dict(r)
                for r in self.db.execute(
                    "SELECT id,sender,recipient,text,at,reply_to,hop FROM peer_messages WHERE recipient=? AND read=0 ORDER BY id LIMIT 8",
                    (recipient,),
                )
            ]

    def acknowledge(self, recipient, message_id):
        with self.lock, self.db:
            row = self.db.execute(
                "SELECT recipient FROM peer_messages WHERE id=?", (message_id,)
            ).fetchone()
            if not row or row["recipient"] != recipient:
                raise Conflict("Message does not belong to this resident")
            self.db.execute("UPDATE peer_messages SET read=1 WHERE id=?", (message_id,))
            return {"id": message_id, "read": True}

    def recent(self, resident):
        with self.lock:
            return [
                dict(r)
                for r in self.db.execute(
                    "SELECT id,sender,recipient,text,at,read FROM peer_messages WHERE sender=? OR recipient=? ORDER BY id DESC LIMIT 20",
                    (resident, resident),
                )
            ][::-1]

    def close(self):
        self.db.close()
