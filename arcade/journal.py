"""Append-only hash-chained session journal, redactable text store, and canonical replay loader."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import sqlite3
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

SCHEMA_VERSION = 1
GENESIS_HASH = "0" * 64
SNAPSHOT_INTERVAL = 32
RECENT_MESSAGE_LIMIT = 30
MESSAGE_RETENTION_LIMIT = 500
DEFAULT_MAX_JOURNAL_FRAMES = 500
MIN_JOURNAL_FRAMES = 10

ALLOWED_KINDS = frozenset(
    {
        "baseline",
        "turn_begin",
        "action_commit",
        "game_switch",
        "room_move",
        "visitor_message",
        "agent_reply",
        "agent_dismiss",
        "agent_speech",
        "checkpoint_recovered",
    }
)

MESSAGE_EVENT_KINDS = frozenset({"visitor_message", "agent_reply", "agent_speech"})

FORBIDDEN_PAYLOAD_KEYS = frozenset(
    {"text", "text_salt", "request_id", "client", "authorization", "token"}
)

REQUIRED_EVENT_FIELDS = frozenset(
    {
        "schema_version",
        "event_id",
        "resident_id",
        "kind",
        "seq",
        "game_id",
        "game_frame",
        "at",
        "payload",
        "frame_sha256",
        "prev_hash",
        "entry_hash",
    }
)


class JournalIntegrityError(Exception):
    """Raised when a session journal or canonical JSONL export fails integrity checks."""


@dataclass(frozen=True)
class ExportReceipt:
    path: str
    resident_id: str
    event_count: int
    first_event_id: int | None
    last_event_id: int | None
    anchor_prev_hash: str
    head_hash: str
    file_sha256: str


@dataclass(frozen=True)
class VerificationResult:
    ok: bool
    resident_id: str | None
    event_count: int
    head_hash: str
    anchor_prev_hash: str
    verified_frames: int
    pruned_frames: int
    corrupt_frames: int
    errors: tuple[str, ...]


@dataclass(frozen=True)
class CanonicalReplay:
    resident_id: str | None
    anchor_prev_hash: str
    head_hash: str
    events: tuple[dict[str, Any], ...]

    def __len__(self) -> int:
        return len(self.events)

    def timeline(self) -> list[dict[str, Any]]:
        return project_timeline(self.events)


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _is_hex64(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in "0123456789abcdef" for ch in value)
    )


def compute_entry_hash(
    *,
    schema_version: int,
    event_id: int,
    resident_id: str,
    kind: str,
    seq: int,
    game_id: str | None,
    game_frame: int,
    at: float,
    payload: dict[str, Any],
    frame_sha256: str | None,
    prev_hash: str,
) -> str:
    preimage = {
        "schema_version": int(schema_version),
        "event_id": int(event_id),
        "resident_id": str(resident_id),
        "kind": str(kind),
        "seq": int(seq),
        "game_id": game_id,
        "game_frame": int(game_frame),
        "at": round(float(at), 6),
        "payload": payload,
        "frame_sha256": frame_sha256,
        "prev_hash": str(prev_hash),
    }
    return hashlib.sha256(canonical_json(preimage).encode("utf-8")).hexdigest()


def _validate_payload(payload: dict[str, Any]) -> None:
    if not isinstance(payload, dict):
        raise ValueError("Journal payload must be a dictionary")
    bad = FORBIDDEN_PAYLOAD_KEYS.intersection(payload.keys())
    if bad:
        raise ValueError(f"Forbidden raw fields in journal payload: {sorted(bad)}")


def _summarize_event(event: dict[str, Any]) -> str:
    kind = event.get("kind", "")
    payload = event.get("payload") or {}
    if kind == "baseline":
        return f"Baseline ({payload.get('reason', 'boot')})"
    if kind == "turn_begin":
        return f"Turn started ({payload.get('actions', 0)} actions)"
    if kind == "action_commit":
        buttons = payload.get("buttons") or []
        label = "+".join(buttons) if buttons else "wait"
        return f"Pressed {label} ({payload.get('frames', 0)}f)"
    if kind == "game_switch":
        target = payload.get("to_game_id") or event.get("game_id") or "game"
        return f"Switched game to {target}"
    if kind == "room_move":
        return f"Moved to {payload.get('to_location', 'room')}"
    if kind == "visitor_message":
        return f"Visitor message #{payload.get('message_id', '?')}"
    if kind == "agent_reply":
        speaker = payload.get("speaker") or "Resident"
        return f"{speaker} replied to #{payload.get('message_id', '?')}"
    if kind == "agent_dismiss":
        return f"Dismissed message #{payload.get('message_id', '?')}"
    if kind == "agent_speech":
        speaker = payload.get("speaker") or "Resident"
        return f"{speaker} spoke (#{payload.get('message_id', '?')})"
    if kind == "checkpoint_recovered":
        return f"Checkpoint recovered (gen {payload.get('generation', '?')})"
    return str(kind)


def _row_to_event(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "schema_version": int(row["schema_version"]),
        "event_id": int(row["event_id"]),
        "resident_id": str(row["resident_id"]),
        "kind": str(row["kind"]),
        "seq": int(row["seq"]),
        "game_id": row["game_id"],
        "game_frame": int(row["game_frame"]),
        "at": round(float(row["at"]), 6),
        "payload": json.loads(row["payload_json"]),
        "frame_sha256": row["frame_sha256"],
        "prev_hash": str(row["prev_hash"]),
        "entry_hash": str(row["entry_hash"]),
    }


def _parse_max_frames(max_frames: int | None) -> int:
    raw = (
        os.environ.get("ARCADE_MAX_JOURNAL_FRAMES", str(DEFAULT_MAX_JOURNAL_FRAMES))
        if max_frames is None
        else max_frames
    )
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"ARCADE_MAX_JOURNAL_FRAMES must be an integer >= {MIN_JOURNAL_FRAMES}"
        ) from exc
    if value < MIN_JOURNAL_FRAMES:
        raise ValueError(
            f"ARCADE_MAX_JOURNAL_FRAMES must be >= {MIN_JOURNAL_FRAMES}, got {value}"
        )
    return value


def _table_exists(db: sqlite3.Connection, name: str) -> bool:
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


class SessionJournal:
    """Append-only hash-chained event journal sharing Engine's world.sqlite connection."""

    def __init__(
        self,
        db: sqlite3.Connection,
        *,
        resident_id: str,
        max_frames: int | None = None,
        max_text_rows: int = MESSAGE_RETENTION_LIMIT,
    ):
        self.db = db
        self.resident_id = str(resident_id).strip().lower()
        if not self.resident_id:
            raise ValueError("resident_id must be non-empty")
        self.max_frames = _parse_max_frames(max_frames)
        if int(max_text_rows) < 1:
            raise ValueError("max_text_rows must be >= 1")
        self.max_text_rows = int(max_text_rows)
        self._init_schema()

    def _init_schema(self) -> None:
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS session_journal(
                event_id INTEGER PRIMARY KEY,
                schema_version INTEGER NOT NULL DEFAULT 1 CHECK(schema_version >= 1),
                resident_id TEXT NOT NULL,
                kind TEXT NOT NULL CHECK(length(kind) BETWEEN 1 AND 40),
                seq INTEGER NOT NULL CHECK(seq >= 0),
                game_id TEXT,
                game_frame INTEGER NOT NULL CHECK(game_frame >= 0),
                at REAL NOT NULL,
                payload_json TEXT NOT NULL,
                frame_sha256 TEXT,
                prev_hash TEXT NOT NULL,
                entry_hash TEXT NOT NULL UNIQUE
            );
            CREATE INDEX IF NOT EXISTS idx_session_journal_seq
                ON session_journal(seq, event_id);
            CREATE INDEX IF NOT EXISTS idx_session_journal_kind
                ON session_journal(kind, event_id);
            CREATE TRIGGER IF NOT EXISTS trg_session_journal_no_update
                BEFORE UPDATE ON session_journal
                BEGIN
                    SELECT RAISE(ABORT, 'session_journal is append-only');
                END;
            CREATE TRIGGER IF NOT EXISTS trg_session_journal_no_delete
                BEFORE DELETE ON session_journal
                BEGIN
                    SELECT RAISE(ABORT, 'session_journal is append-only');
                END;
            CREATE TABLE IF NOT EXISTS journal_text(
                event_id INTEGER PRIMARY KEY,
                message_id INTEGER,
                request_id TEXT,
                speaker TEXT NOT NULL,
                kind TEXT NOT NULL,
                text TEXT,
                text_salt TEXT,
                text_sha256 TEXT NOT NULL,
                redacted INTEGER NOT NULL DEFAULT 0,
                redacted_at REAL,
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_journal_text_message_id
                ON journal_text(message_id);
            CREATE TABLE IF NOT EXISTS journal_frames(
                frame_sha256 TEXT PRIMARY KEY,
                png BLOB NOT NULL,
                byte_len INTEGER NOT NULL,
                created_at REAL NOT NULL,
                last_event_id INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS journal_snapshots(
                event_id INTEGER PRIMARY KEY,
                seq INTEGER NOT NULL,
                game_id TEXT,
                location TEXT NOT NULL,
                game_frame INTEGER NOT NULL,
                frame_sha256 TEXT,
                last_action_json TEXT,
                recent_event_ids_json TEXT NOT NULL
            );
            """
        )

    def event_count(self) -> int:
        return int(self.db.execute("SELECT COUNT(*) FROM session_journal").fetchone()[0])

    def head(self) -> tuple[int, str]:
        row = self.db.execute(
            "SELECT event_id, entry_hash FROM session_journal ORDER BY event_id DESC LIMIT 1"
        ).fetchone()
        if not row:
            return 0, GENESIS_HASH
        return int(row["event_id"]), str(row["entry_hash"])

    def _write_snapshot(
        self,
        *,
        event_id: int,
        seq: int,
        game_id: str | None,
        game_frame: int,
        explicit_location: str | None,
    ) -> None:
        snap = self.db.execute(
            "SELECT * FROM journal_snapshots ORDER BY event_id DESC LIMIT 1"
        ).fetchone()
        if snap:
            start_id = int(snap["event_id"])
            location = str(snap["location"])
            frame_sha256 = snap["frame_sha256"]
            last_action = (
                json.loads(snap["last_action_json"])
                if snap["last_action_json"]
                else None
            )
            recent_ids = list(json.loads(snap["recent_event_ids_json"]))
        else:
            start_id = 0
            location = "cabinet"
            frame_sha256 = None
            last_action = None
            recent_ids = []

        tail_rows = self.db.execute(
            "SELECT event_id, kind, seq, at, payload_json, frame_sha256 "
            "FROM session_journal WHERE event_id > ? AND event_id <= ? ORDER BY event_id ASC",
            (start_id, event_id),
        ).fetchall()
        for row in tail_rows:
            payload = json.loads(row["payload_json"])
            kind = str(row["kind"])
            if row["frame_sha256"]:
                frame_sha256 = str(row["frame_sha256"])
            if kind == "baseline":
                location = str(payload.get("location") or location)
            elif kind == "room_move":
                location = str(payload.get("to_location") or location)
            elif kind == "game_switch":
                location = "cabinet"
                last_action = None
            elif kind == "action_commit":
                last_action = {
                    "seq": int(row["seq"]),
                    "buttons": list(payload.get("buttons") or []),
                    "frames": int(payload.get("frames") or 0),
                    "at": round(float(row["at"]), 6),
                }
            elif kind in MESSAGE_EVENT_KINDS:
                recent_ids.append(int(row["event_id"]))
                if len(recent_ids) > RECENT_MESSAGE_LIMIT:
                    recent_ids = recent_ids[-RECENT_MESSAGE_LIMIT:]

        if explicit_location is not None:
            location = str(explicit_location)

        self.db.execute(
            "INSERT INTO journal_snapshots("
            "event_id, seq, game_id, location, game_frame, frame_sha256, "
            "last_action_json, recent_event_ids_json"
            ") VALUES(?,?,?,?,?,?,?,?)",
            (
                event_id,
                seq,
                game_id,
                location,
                game_frame,
                frame_sha256,
                canonical_json(last_action) if last_action is not None else None,
                canonical_json(recent_ids),
            ),
        )

    def _prune_frames(self) -> None:
        self.db.execute(
            "DELETE FROM journal_frames "
            "WHERE frame_sha256 NOT IN ("
            "  SELECT frame_sha256 FROM journal_frames "
            "  ORDER BY last_event_id DESC, frame_sha256 DESC LIMIT ?"
            ") "
            "AND frame_sha256 NOT IN ("
            "  SELECT DISTINCT frame_sha256 FROM journal_snapshots "
            "  WHERE frame_sha256 IS NOT NULL"
            ")",
            (self.max_frames,),
        )

    def prune_text(self) -> None:
        """Enforce bounded 500-message retention while preserving unresolved pending messages."""
        if _table_exists(self.db, "inbox"):
            self.db.execute(
                "DELETE FROM journal_text "
                "WHERE event_id NOT IN ("
                "  SELECT event_id FROM journal_text ORDER BY event_id DESC LIMIT ?"
                ") "
                "AND (message_id IS NULL OR message_id NOT IN ("
                "  SELECT message_id FROM inbox WHERE status='pending'"
                "))",
                (self.max_text_rows,),
            )
        else:
            self.db.execute(
                "DELETE FROM journal_text "
                "WHERE event_id NOT IN ("
                "  SELECT event_id FROM journal_text ORDER BY event_id DESC LIMIT ?"
                ")",
                (self.max_text_rows,),
            )

    def append(
        self,
        *,
        kind: str,
        seq: int,
        game_id: str | None,
        game_frame: int,
        payload: dict[str, Any],
        png: bytes | None = None,
        at: float | None = None,
        location: str | None = None,
    ) -> dict[str, Any]:
        """Append one event inside the caller's active SQLite transaction."""
        if kind not in ALLOWED_KINDS:
            raise ValueError(f"Unsupported journal event kind: {kind!r}")
        if int(seq) < 0 or int(game_frame) < 0:
            raise ValueError("seq and game_frame must be non-negative")
        _validate_payload(payload)

        now = round(float(time.time() if at is None else at), 6)
        last_id, prev_hash = self.head()
        event_id = last_id + 1
        frame_sha256: str | None = None
        if png is not None:
            if not isinstance(png, (bytes, bytearray)):
                raise ValueError("png must be bytes")
            png_bytes = bytes(png)
            frame_sha256 = hashlib.sha256(png_bytes).hexdigest()
        else:
            png_bytes = None

        payload_json = canonical_json(payload)
        entry_hash = compute_entry_hash(
            schema_version=SCHEMA_VERSION,
            event_id=event_id,
            resident_id=self.resident_id,
            kind=kind,
            seq=int(seq),
            game_id=game_id,
            game_frame=int(game_frame),
            at=now,
            payload=payload,
            frame_sha256=frame_sha256,
            prev_hash=prev_hash,
        )

        self.db.execute(
            "INSERT INTO session_journal("
            "event_id, schema_version, resident_id, kind, seq, game_id, game_frame, "
            "at, payload_json, frame_sha256, prev_hash, entry_hash"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                event_id,
                SCHEMA_VERSION,
                self.resident_id,
                kind,
                int(seq),
                game_id,
                int(game_frame),
                now,
                payload_json,
                frame_sha256,
                prev_hash,
                entry_hash,
            ),
        )

        if png_bytes is not None and frame_sha256 is not None:
            self.db.execute(
                "INSERT INTO journal_frames(frame_sha256, png, byte_len, created_at, last_event_id) "
                "VALUES(?,?,?,?,?) "
                "ON CONFLICT(frame_sha256) DO UPDATE SET "
                "last_event_id = MAX(journal_frames.last_event_id, excluded.last_event_id)",
                (frame_sha256, png_bytes, len(png_bytes), now, event_id),
            )

        if (
            kind in ("baseline", "game_switch")
            or event_id == 1
            or (event_id % SNAPSHOT_INTERVAL == 0)
        ):
            self._write_snapshot(
                event_id=event_id,
                seq=int(seq),
                game_id=game_id,
                game_frame=int(game_frame),
                explicit_location=location,
            )

        if png_bytes is not None:
            self._prune_frames()

        return {
            "schema_version": SCHEMA_VERSION,
            "event_id": event_id,
            "resident_id": self.resident_id,
            "kind": kind,
            "seq": int(seq),
            "game_id": game_id,
            "game_frame": int(game_frame),
            "at": now,
            "payload": payload,
            "frame_sha256": frame_sha256,
            "prev_hash": prev_hash,
            "entry_hash": entry_hash,
        }

    def append_message(
        self,
        *,
        kind: str,
        seq: int,
        game_id: str | None,
        game_frame: int,
        message_id: int,
        reply_id: int | None,
        speaker: str,
        text: str,
        request_id: str | None = None,
        at: float | None = None,
        location: str | None = None,
    ) -> dict[str, Any]:
        """Append a redactable message event; hash-chains only salted text_sha256 & request_id_sha256."""
        if kind not in MESSAGE_EVENT_KINDS:
            raise ValueError(f"Unsupported message journal kind: {kind!r}")
        now = round(float(time.time() if at is None else at), 6)
        salt = secrets.token_hex(16)
        text_sha256 = hashlib.sha256((salt + text).encode("utf-8")).hexdigest()
        request_id_sha256 = (
            hashlib.sha256(request_id.encode("utf-8")).hexdigest()
            if request_id is not None
            else None
        )
        payload = {
            "message_id": int(message_id),
            "reply_id": int(reply_id) if reply_id is not None else None,
            "request_id_sha256": request_id_sha256,
            "speaker": str(speaker),
            "text_sha256": text_sha256,
        }
        event = self.append(
            kind=kind,
            seq=seq,
            game_id=game_id,
            game_frame=game_frame,
            payload=payload,
            png=None,
            at=now,
            location=location,
        )
        # Align journal_text.message_id with messages.id (reply_id for agent_reply).
        stored_message_id = int(reply_id) if kind == "agent_reply" and reply_id is not None else int(message_id)
        self.db.execute(
            "INSERT INTO journal_text("
            "event_id, message_id, request_id, speaker, kind, text, text_salt, "
            "text_sha256, redacted, redacted_at, created_at"
            ") VALUES(?,?,?,?,?,?,?,?,0,NULL,?)",
            (
                event["event_id"],
                stored_message_id,
                request_id,
                str(speaker),
                kind,
                text,
                salt,
                text_sha256,
                now,
            ),
        )
        self.prune_text()
        return event

    def redact_message(self, message_id: int) -> dict[str, Any]:
        return redact_message(self.db, message_id)

    def verify(self, *, check_frames: bool = True) -> VerificationResult:
        return verify_chain(self.db, check_frames=check_frames)

    def export_jsonl(
        self,
        dest: Path | str,
        *,
        from_event_id: int = 1,
        to_event_id: int | None = None,
    ) -> ExportReceipt:
        return export_jsonl(
            self.db,
            dest,
            from_event_id=from_event_id,
            to_event_id=to_event_id,
        )


def _resolve_sqlite_path(path: Path) -> Path:
    if path.is_dir():
        return path / "world.sqlite"
    return path


def _open_readonly(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def redact_message(
    source: SessionJournal | sqlite3.Connection | Path | str,
    message_id: int,
) -> dict[str, Any]:
    """Redact message text, salt, and request_id without mutating session_journal."""
    msg_id = int(message_id)
    if msg_id < 1:
        raise ValueError("message_id must be >= 1")

    owned = False
    if isinstance(source, SessionJournal):
        db = source.db
    elif isinstance(source, sqlite3.Connection):
        db = source
    else:
        db_path = _resolve_sqlite_path(Path(source))
        db = sqlite3.connect(db_path, timeout=10.0)
        db.row_factory = sqlite3.Row
        owned = True

    now = round(float(time.time()), 6)
    try:
        def _apply() -> tuple[int, int]:
            c1 = db.execute(
                "UPDATE journal_text "
                "SET text=NULL, text_salt=NULL, request_id=NULL, redacted=1, redacted_at=? "
                "WHERE message_id=?",
                (now, msg_id),
            )
            m_count = 0
            if _table_exists(db, "messages"):
                c2 = db.execute(
                    "UPDATE messages SET text='[redacted]' WHERE id=?", (msg_id,)
                )
                m_count = c2.rowcount
            return c1.rowcount, m_count

        if db.in_transaction:
            j_count, m_count = _apply()
        else:
            with db:
                j_count, m_count = _apply()
        return {
            "message_id": msg_id,
            "journal_rows_redacted": int(j_count),
            "messages_redacted": int(m_count),
            "redacted_at": now,
        }
    finally:
        if owned:
            db.close()


def _atomic_write_text(dest: Path, text: str) -> str:
    dest.parent.mkdir(parents=True, exist_ok=True)
    data = text.encode("utf-8")
    digest = hashlib.sha256(data).hexdigest()
    tmp = dest.parent / f".{dest.name}.tmp.{os.getpid()}.{secrets.token_hex(6)}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, dest)
        dir_fd = os.open(dest.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return digest


def export_jsonl(
    source: SessionJournal | sqlite3.Connection | Path | str,
    dest: Path | str,
    *,
    from_event_id: int = 1,
    to_event_id: int | None = None,
) -> ExportReceipt:
    """Atomically export canonical hash-chained JSONL (zero raw text, salt, or request_id)."""
    if int(from_event_id) < 1:
        raise ValueError("from_event_id must be >= 1")
    if to_event_id is not None and int(to_event_id) < int(from_event_id):
        raise ValueError("to_event_id must be >= from_event_id")

    owned = False
    if isinstance(source, SessionJournal):
        db = source.db
    elif isinstance(source, sqlite3.Connection):
        db = source
    else:
        db = _open_readonly(_resolve_sqlite_path(Path(source)))
        owned = True

    try:
        if to_event_id is None:
            rows = db.execute(
                "SELECT * FROM session_journal WHERE event_id >= ? ORDER BY event_id ASC",
                (int(from_event_id),),
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT * FROM session_journal WHERE event_id >= ? AND event_id <= ? ORDER BY event_id ASC",
                (int(from_event_id), int(to_event_id)),
            ).fetchall()
        events = [_row_to_event(r) for r in rows]
    finally:
        if owned:
            db.close()

    dest_path = Path(dest)
    lines: list[str] = []
    if events:
        resident_id = events[0]["resident_id"]
        first_event_id = events[0]["event_id"]
        last_event_id = events[-1]["event_id"]
        anchor_prev_hash = events[0]["prev_hash"]
        head_hash = events[-1]["entry_hash"]
        if first_event_id > 1:
            header = {
                "record_type": "segment_header",
                "schema_version": SCHEMA_VERSION,
                "resident_id": resident_id,
                "anchor_prev_hash": anchor_prev_hash,
                "first_event_id": first_event_id,
            }
            lines.append(canonical_json(header))
        for event in events:
            _validate_payload(event["payload"])
            lines.append(canonical_json(event))
    else:
        resident_id = ""
        first_event_id = None
        last_event_id = None
        anchor_prev_hash = GENESIS_HASH
        head_hash = GENESIS_HASH

    content = ("\n".join(lines) + "\n") if lines else ""
    file_sha256 = _atomic_write_text(dest_path, content)
    return ExportReceipt(
        path=str(dest_path),
        resident_id=resident_id,
        event_count=len(events),
        first_event_id=first_event_id,
        last_event_id=last_event_id,
        anchor_prev_hash=anchor_prev_hash,
        head_hash=head_hash,
        file_sha256=file_sha256,
    )


def _verify_event_sequence(
    events: Iterable[dict[str, Any]],
    *,
    expected_first_event_id: int = 1,
    anchor_prev_hash: str = GENESIS_HASH,
    expected_resident_id: str | None = None,
) -> tuple[list[str], int, str | None, str]:
    errors: list[str] = []
    count = 0
    resident_id = expected_resident_id
    prev_hash = anchor_prev_hash
    expected_id = expected_first_event_id

    for idx, event in enumerate(events):
        if not isinstance(event, dict):
            errors.append(f"Record {idx} is not a JSON object")
            continue
        missing = REQUIRED_EVENT_FIELDS.difference(event.keys())
        if missing:
            errors.append(f"Record {idx} missing required fields: {sorted(missing)}")
            continue
        schema_version = event["schema_version"]
        event_id = event["event_id"]
        kind = event["kind"]
        seq = event["seq"]
        game_frame = event["game_frame"]
        payload = event["payload"]
        frame_sha256 = event["frame_sha256"]
        ev_prev = event["prev_hash"]
        ev_hash = event["entry_hash"]
        ev_resident = event["resident_id"]

        if not isinstance(schema_version, int) or schema_version < 1:
            errors.append(f"Event {event_id}: invalid schema_version {schema_version!r}")
        if not isinstance(event_id, int) or event_id != expected_id:
            errors.append(
                f"Event sequence gap/mismatch: expected event_id={expected_id}, got {event_id!r}"
            )
            if isinstance(event_id, int):
                expected_id = event_id
        if kind not in ALLOWED_KINDS:
            errors.append(f"Event {event_id}: unsupported kind {kind!r}")
        if not isinstance(seq, int) or seq < 0:
            errors.append(f"Event {event_id}: invalid seq {seq!r}")
        if not isinstance(game_frame, int) or game_frame < 0:
            errors.append(f"Event {event_id}: invalid game_frame {game_frame!r}")
        if not isinstance(payload, dict):
            errors.append(f"Event {event_id}: payload must be a dict")
            payload = {}
        else:
            bad = FORBIDDEN_PAYLOAD_KEYS.intersection(payload.keys())
            if bad:
                errors.append(
                    f"Event {event_id}: forbidden raw fields in payload: {sorted(bad)}"
                )
        if frame_sha256 is not None and not _is_hex64(frame_sha256):
            errors.append(f"Event {event_id}: invalid frame_sha256 {frame_sha256!r}")
        if not _is_hex64(ev_prev) or ev_prev != prev_hash:
            errors.append(
                f"Event {event_id}: prev_hash mismatch (expected {prev_hash}, got {ev_prev})"
            )
        if not isinstance(ev_resident, str) or not ev_resident:
            errors.append(f"Event {event_id}: invalid resident_id")
        elif resident_id is None:
            resident_id = ev_resident
        elif ev_resident != resident_id:
            errors.append(
                f"Event {event_id}: resident_id mismatch ({ev_resident!r} != {resident_id!r})"
            )

        recomputed = compute_entry_hash(
            schema_version=schema_version if isinstance(schema_version, int) else 1,
            event_id=event_id if isinstance(event_id, int) else expected_id,
            resident_id=str(ev_resident),
            kind=str(kind),
            seq=seq if isinstance(seq, int) else 0,
            game_id=event.get("game_id"),
            game_frame=game_frame if isinstance(game_frame, int) else 0,
            at=event["at"],
            payload=payload,
            frame_sha256=frame_sha256,
            prev_hash=str(ev_prev),
        )
        if ev_hash != recomputed:
            errors.append(
                f"Event {event_id}: entry_hash mismatch (expected {recomputed}, got {ev_hash})"
            )

        prev_hash = str(ev_hash)
        expected_id += 1
        count += 1

    return errors, count, resident_id, prev_hash


def load_jsonl(src: Path | str) -> CanonicalReplay:
    """Load and cryptographically verify a canonical JSONL session replay."""
    path = Path(src)
    if not path.is_file():
        raise JournalIntegrityError(f"Replay file not found: {path}")
    raw = path.read_text("utf-8")
    if not raw or not raw.strip():
        raise JournalIntegrityError("Replay file is empty")

    raw_lines = raw.splitlines()
    anchor_prev_hash = GENESIS_HASH
    expected_first_id = 1
    expected_resident: str | None = None
    events: list[dict[str, Any]] = []

    for lineno, line in enumerate(raw_lines, start=1):
        if not line.strip():
            raise JournalIntegrityError(f"Empty line at {path}:{lineno}")
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise JournalIntegrityError(
                f"Malformed JSON at {path}:{lineno}: {exc}"
            ) from exc
        if not isinstance(record, dict):
            raise JournalIntegrityError(f"Line {lineno} is not a JSON object")
        if lineno == 1 and record.get("record_type") == "segment_header":
            anchor = record.get("anchor_prev_hash")
            first_id = record.get("first_event_id")
            if not _is_hex64(anchor):
                raise JournalIntegrityError("Invalid segment_header anchor_prev_hash")
            if not isinstance(first_id, int) or first_id < 1:
                raise JournalIntegrityError("Invalid segment_header first_event_id")
            anchor_prev_hash = str(anchor)
            expected_first_id = int(first_id)
            if record.get("resident_id"):
                expected_resident = str(record["resident_id"])
            continue
        events.append(record)

    if not events:
        raise JournalIntegrityError("Replay file contains zero event records")

    errors, _, resident_id, head_hash = _verify_event_sequence(
        events,
        expected_first_event_id=expected_first_id,
        anchor_prev_hash=anchor_prev_hash,
        expected_resident_id=expected_resident,
    )
    if errors:
        raise JournalIntegrityError("; ".join(errors[:5]))

    return CanonicalReplay(
        resident_id=resident_id,
        anchor_prev_hash=anchor_prev_hash,
        head_hash=head_hash,
        events=tuple(events),
    )


def verify_chain(
    source: SessionJournal | sqlite3.Connection | Path | str | CanonicalReplay | Sequence[dict[str, Any]],
    *,
    check_frames: bool = True,
) -> VerificationResult:
    """Verify hash-chain integrity (and retained frame blobs for SQLite stores)."""
    if isinstance(source, CanonicalReplay):
        errors, count, resident_id, head_hash = _verify_event_sequence(
            source.events,
            expected_first_event_id=(
                source.events[0]["event_id"] if source.events else 1
            ),
            anchor_prev_hash=source.anchor_prev_hash,
            expected_resident_id=source.resident_id,
        )
        return VerificationResult(
            ok=not errors,
            resident_id=resident_id,
            event_count=count,
            head_hash=head_hash,
            anchor_prev_hash=source.anchor_prev_hash,
            verified_frames=0,
            pruned_frames=0,
            corrupt_frames=0,
            errors=tuple(errors),
        )

    if isinstance(source, (list, tuple)):
        first_id = source[0]["event_id"] if source else 1
        anchor = source[0]["prev_hash"] if source else GENESIS_HASH
        errors, count, resident_id, head_hash = _verify_event_sequence(
            source,
            expected_first_event_id=first_id,
            anchor_prev_hash=anchor,
        )
        return VerificationResult(
            ok=not errors,
            resident_id=resident_id,
            event_count=count,
            head_hash=head_hash,
            anchor_prev_hash=anchor,
            verified_frames=0,
            pruned_frames=0,
            corrupt_frames=0,
            errors=tuple(errors),
        )

    if isinstance(source, (Path, str)):
        path = Path(source)
        if path.is_file() and path.suffix.lower() == ".jsonl":
            try:
                replay = load_jsonl(path)
                return VerificationResult(
                    ok=True,
                    resident_id=replay.resident_id,
                    event_count=len(replay.events),
                    head_hash=replay.head_hash,
                    anchor_prev_hash=replay.anchor_prev_hash,
                    verified_frames=0,
                    pruned_frames=0,
                    corrupt_frames=0,
                    errors=(),
                )
            except JournalIntegrityError as exc:
                return VerificationResult(
                    ok=False,
                    resident_id=None,
                    event_count=0,
                    head_hash=GENESIS_HASH,
                    anchor_prev_hash=GENESIS_HASH,
                    verified_frames=0,
                    pruned_frames=0,
                    corrupt_frames=0,
                    errors=(str(exc),),
                )
        db = _open_readonly(_resolve_sqlite_path(path))
        try:
            return verify_chain(db, check_frames=check_frames)
        finally:
            db.close()

    db = source.db if isinstance(source, SessionJournal) else source
    if not _table_exists(db, "session_journal"):
        return VerificationResult(
            ok=False,
            resident_id=None,
            event_count=0,
            head_hash=GENESIS_HASH,
            anchor_prev_hash=GENESIS_HASH,
            verified_frames=0,
            pruned_frames=0,
            corrupt_frames=0,
            errors=("session_journal table does not exist",),
        )

    rows = db.execute("SELECT * FROM session_journal ORDER BY event_id ASC").fetchall()
    events: list[dict[str, Any]] = []
    decode_errors: list[str] = []
    referenced_frames: set[str] = set()
    for row in rows:
        try:
            ev = _row_to_event(row)
        except Exception as exc:
            decode_errors.append(f"Event {row['event_id']}: decode error: {exc}")
            continue
        events.append(ev)
        if ev["frame_sha256"]:
            referenced_frames.add(ev["frame_sha256"])

    seq_errors, count, resident_id, head_hash = _verify_event_sequence(
        events, expected_first_event_id=1, anchor_prev_hash=GENESIS_HASH
    )
    errors = decode_errors + seq_errors

    verified_frames = 0
    pruned_frames = 0
    corrupt_frames = 0
    if check_frames and _table_exists(db, "journal_frames"):
        present: dict[str, tuple[bytes, int]] = {}
        for frow in db.execute("SELECT frame_sha256, png, byte_len FROM journal_frames"):
            present[str(frow["frame_sha256"])] = (
                bytes(frow["png"]),
                int(frow["byte_len"]),
            )
        # Validate every retained blob in journal_frames
        checked_hashes: set[str] = set()
        for sha, (blob, byte_len) in present.items():
            checked_hashes.add(sha)
            actual = hashlib.sha256(blob).hexdigest()
            if actual != sha or len(blob) != byte_len:
                corrupt_frames += 1
                errors.append(
                    f"Corrupt retained frame blob {sha}: digest={actual} len={len(blob)} expected_len={byte_len}"
                )
            else:
                verified_frames += 1
        for ref_sha in referenced_frames:
            if ref_sha not in checked_hashes:
                pruned_frames += 1

    return VerificationResult(
        ok=not errors,
        resident_id=resident_id,
        event_count=count,
        head_hash=head_hash,
        anchor_prev_hash=GENESIS_HASH,
        verified_frames=verified_frames,
        pruned_frames=pruned_frames,
        corrupt_frames=corrupt_frames,
        errors=tuple(errors),
    )


def project_timeline(
    source: CanonicalReplay | SessionJournal | sqlite3.Connection | Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Project a clean, privacy-safe timeline list from any replay or SQLite journal."""
    if isinstance(source, CanonicalReplay):
        events: Sequence[dict[str, Any]] = source.events
    elif isinstance(source, SessionJournal):
        rows = source.db.execute(
            "SELECT * FROM session_journal ORDER BY event_id ASC"
        ).fetchall()
        events = [_row_to_event(r) for r in rows]
    elif isinstance(source, sqlite3.Connection):
        rows = source.execute(
            "SELECT * FROM session_journal ORDER BY event_id ASC"
        ).fetchall()
        events = [_row_to_event(r) for r in rows]
    else:
        events = source

    return [
        {
            "event_id": int(ev["event_id"]),
            "seq": int(ev["seq"]),
            "kind": str(ev["kind"]),
            "game_id": ev.get("game_id"),
            "game_frame": int(ev["game_frame"]),
            "at": round(float(ev["at"]), 6),
            "has_frame": ev.get("frame_sha256") is not None,
            "entry_hash": str(ev["entry_hash"]),
            "summary": _summarize_event(ev),
        }
        for ev in events
    ]


def _cli(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m arcade.journal",
        description="Verify hash-chained session journals or redact stored message text.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_verify = sub.add_parser("verify", help="Verify a resident SQLite journal or JSONL export.")
    group = p_verify.add_mutually_exclusive_group(required=True)
    group.add_argument("--state-dir", help="Resident state directory containing world.sqlite")
    group.add_argument("--jsonl", help="Canonical JSONL replay file to verify")
    p_verify.add_argument("--export", help="Optional path to export verified JSONL")

    p_redact = sub.add_parser(
        "redact",
        help="Redact message text, salt, and request_id without breaking the journal hash chain.",
    )
    p_redact.add_argument(
        "--state-dir", required=True, help="Resident state directory containing world.sqlite"
    )
    p_redact.add_argument(
        "--message-id", required=True, type=int, help="Numeric messages.id to redact"
    )

    args = parser.parse_args(argv)
    if args.command == "verify":
        target = Path(args.jsonl) if args.jsonl else Path(args.state_dir)
        result = verify_chain(target)
        out = asdict(result)
        out["errors"] = list(result.errors)
        if result.ok and args.export and args.state_dir:
            receipt = export_jsonl(Path(args.state_dir), Path(args.export))
            out["export"] = asdict(receipt)
        print(json.dumps(out, sort_keys=True))
        return 0 if result.ok else 1

    if args.command == "redact":
        receipt = redact_message(Path(args.state_dir), args.message_id)
        print(json.dumps(receipt, sort_keys=True))
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(_cli())
