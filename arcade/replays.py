"""Load-isolated read-only spectator replay service using dedicated query_only SQLite connections."""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import sqlite3
import struct
import threading
from pathlib import Path
from typing import Any, Iterator

from .checkpoints import PNG_MAGIC
from .journal import (
    ALLOWED_KINDS,
    GENESIS_HASH,
    MESSAGE_EVENT_KINDS,
    RECENT_MESSAGE_LIMIT,
    _row_to_event,
    _summarize_event,
    compute_entry_hash,
)

CURSOR_RE = re.compile(r"^[1-9][0-9]{0,9}:[0-9a-f]{16}$")
VALID_SPEEDS = frozenset({"0.5", "1", "2", "4"})
MAX_WS_COMMAND_BYTES = 512
MAX_REPLAY_FRAME_BYTES = 262144


class ReplayCorruptionError(Exception):
    """Raised when a retained replay frame blob fails SHA-256 verification."""


def encode_cursor(event_id: int, entry_hash: str) -> str:
    return f"{int(event_id)}:{str(entry_hash)[:16]}"


def parse_cursor(cursor: str) -> tuple[int, str]:
    if not isinstance(cursor, str) or len(cursor) > 40 or not CURSOR_RE.match(cursor):
        raise ValueError("Invalid replay cursor format")
    ev_part, hash_prefix = cursor.split(":", 1)
    return int(ev_part), hash_prefix


def parse_ws_command(raw: str | bytes) -> dict[str, Any]:
    """Strictly validate bounded (<= 512 B) replay WebSocket control JSON."""
    if isinstance(raw, bytes):
        if len(raw) > MAX_WS_COMMAND_BYTES:
            raise ValueError("Replay command exceeds 512-byte limit")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("Replay command must be valid UTF-8") from exc
    elif isinstance(raw, str):
        if len(raw.encode("utf-8")) > MAX_WS_COMMAND_BYTES:
            raise ValueError("Replay command exceeds 512-byte limit")
        text = raw
    else:
        raise ValueError("Replay command must be text JSON")

    try:
        obj = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError("Malformed JSON replay command") from exc
    if not isinstance(obj, dict):
        raise ValueError("Replay command must be a JSON object")

    op = obj.get("op")
    if op == "pause":
        if set(obj.keys()) != {"op"}:
            raise ValueError("Unexpected fields for pause command")
        return {"op": "pause"}

    if op == "play":
        extra = set(obj.keys()) - {"op", "speed"}
        if extra:
            raise ValueError("Unexpected fields for play command")
        speed = obj.get("speed")
        if speed is not None:
            speed_str = str(speed)
            if speed_str not in VALID_SPEEDS:
                raise ValueError("Unsupported replay speed")
            return {"op": "play", "speed": speed_str}
        return {"op": "play"}

    if op == "seek":
        if set(obj.keys()) != {"op", "event_id"}:
            raise ValueError("seek command requires exact key 'event_id'")
        ev = obj["event_id"]
        if isinstance(ev, bool) or not isinstance(ev, int) or ev < 1:
            raise ValueError("seek event_id must be a positive integer")
        return {"op": "seek", "event_id": ev}

    if op == "step":
        extra = set(obj.keys()) - {"op", "delta"}
        if extra:
            raise ValueError("Unexpected fields for step command")
        delta = obj.get("delta", 1)
        if isinstance(delta, bool) or not isinstance(delta, int) or delta not in (-1, 1):
            raise ValueError("step delta must be -1 or 1")
        return {"op": "step", "delta": delta}

    raise ValueError(f"Unsupported replay command op: {op!r}")


class ReplayService:
    """Dedicated read-only replay queries over world.sqlite; never touches Engine.lock or Engine.db."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        resident_id: str,
        games: dict[str, dict[str, Any]] | None = None,
    ):
        self.db_path = Path(db_path)
        self.resident_id = str(resident_id).strip().lower()
        self.games = games or {}
        self._verify_lock = threading.Lock()
        self._verified_event_id = 0
        self._verified_hash = GENESIS_HASH
        self._chain_ok = True

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(
            f"file:{self.db_path}?mode=ro", uri=True, timeout=5.0
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only=ON")
            yield conn
        finally:
            conn.close()

    def _head_stats(self, conn: sqlite3.Connection) -> tuple[int, int | None, int | None, str]:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt, MIN(event_id) AS min_id, MAX(event_id) AS max_id "
            "FROM session_journal"
        ).fetchone()
        total = int(row["cnt"])
        min_id = int(row["min_id"]) if row["min_id"] is not None else None
        max_id = int(row["max_id"]) if row["max_id"] is not None else None
        if max_id is None:
            return 0, None, None, GENESIS_HASH
        head_row = conn.execute(
            "SELECT entry_hash FROM session_journal WHERE event_id=?", (max_id,)
        ).fetchone()
        head_hash = str(head_row["entry_hash"]) if head_row else GENESIS_HASH
        return total, min_id, max_id, head_hash

    def _verify_chain_incremental(self, conn: sqlite3.Connection) -> tuple[bool, str, int, int | None, int | None]:
        """Single-flight locked post-restart incremental cached high-water-mark chain verifier."""
        with self._verify_lock:
            total, min_id, max_id, head_hash = self._head_stats(conn)
            if total == 0 or max_id is None:
                self._verified_event_id = 0
                self._verified_hash = GENESIS_HASH
                self._chain_ok = True
                return True, GENESIS_HASH, 0, None, None

            if (
                self._chain_ok
                and self._verified_event_id == max_id
                and self._verified_hash == head_hash
                and total == max_id
            ):
                return True, head_hash, total, min_id, max_id

            # Incremental path when chain was valid up to _verified_event_id and grew forward
            if (
                self._chain_ok
                and self._verified_event_id > 0
                and max_id > self._verified_event_id
            ):
                anchor_row = conn.execute(
                    "SELECT entry_hash FROM session_journal WHERE event_id=?",
                    (self._verified_event_id,),
                ).fetchone()
                if anchor_row and str(anchor_row["entry_hash"]) == self._verified_hash:
                    start_after = self._verified_event_id
                    prev_hash = self._verified_hash
                    expected_id = self._verified_event_id + 1
                else:
                    start_after = 0
                    prev_hash = GENESIS_HASH
                    expected_id = 1
            else:
                start_after = 0
                prev_hash = GENESIS_HASH
                expected_id = 1

            ok = True
            last_id = start_after
            last_hash = prev_hash
            rows = conn.execute(
                "SELECT * FROM session_journal WHERE event_id > ? ORDER BY event_id ASC",
                (start_after,),
            ).fetchall()
            for r in rows:
                ev = _row_to_event(r)
                if ev["event_id"] != expected_id or ev["prev_hash"] != prev_hash:
                    ok = False
                    break
                recomputed = compute_entry_hash(
                    schema_version=ev["schema_version"],
                    event_id=ev["event_id"],
                    resident_id=ev["resident_id"],
                    kind=ev["kind"],
                    seq=ev["seq"],
                    game_id=ev["game_id"],
                    game_frame=ev["game_frame"],
                    at=ev["at"],
                    payload=ev["payload"],
                    frame_sha256=ev["frame_sha256"],
                    prev_hash=ev["prev_hash"],
                )
                if ev["entry_hash"] != recomputed:
                    ok = False
                    break
                prev_hash = ev["entry_hash"]
                last_id = ev["event_id"]
                last_hash = prev_hash
                expected_id += 1

            if ok and (last_id != max_id or total != max_id):
                ok = False

            self._chain_ok = ok
            if ok:
                self._verified_event_id = last_id
                self._verified_hash = last_hash
            else:
                self._verified_event_id = 0
                self._verified_hash = GENESIS_HASH
            return ok, head_hash, total, min_id, max_id

    def _hydrate_text_map(
        self, conn: sqlite3.Connection, event_ids: list[int]
    ) -> dict[int, tuple[str | None, bool]]:
        if not event_ids:
            return {}
        placeholders = ",".join("?" for _ in event_ids)
        rows = conn.execute(
            f"SELECT event_id, text, redacted FROM journal_text WHERE event_id IN ({placeholders})",
            tuple(event_ids),
        ).fetchall()
        found: dict[int, tuple[str | None, bool]] = {}
        for r in rows:
            ev_id = int(r["event_id"])
            if int(r["redacted"]) == 0 and r["text"] is not None:
                found[ev_id] = (str(r["text"]), False)
            else:
                found[ev_id] = (None, True)
        return found

    def _format_event(
        self,
        ev: dict[str, Any],
        text_map: dict[int, tuple[str | None, bool]],
        retained_hashes: set[str],
    ) -> dict[str, Any]:
        out: dict[str, Any] = {
            "event_id": ev["event_id"],
            "seq": ev["seq"],
            "kind": ev["kind"],
            "game_id": ev["game_id"],
            "game_frame": ev["game_frame"],
            "at": ev["at"],
            "payload": ev["payload"],
            "has_frame": bool(
                ev["frame_sha256"] and ev["frame_sha256"] in retained_hashes
            ),
            "entry_hash": ev["entry_hash"],
            "summary": _summarize_event(ev),
        }
        if ev["kind"] in MESSAGE_EVENT_KINDS:
            if ev["event_id"] in text_map:
                text, redacted = text_map[ev["event_id"]]
            else:
                text, redacted = None, True
            out["text"] = text
            out["text_redacted"] = redacted
        return out

    def _retained_frame_hashes(
        self, conn: sqlite3.Connection, hashes: set[str]
    ) -> set[str]:
        if not hashes:
            return set()
        placeholders = ",".join("?" for _ in hashes)
        rows = conn.execute(
            f"SELECT frame_sha256 FROM journal_frames WHERE frame_sha256 IN ({placeholders})",
            tuple(hashes),
        ).fetchall()
        return {str(r["frame_sha256"]) for r in rows}

    def list_events(
        self,
        *,
        cursor: str | None = None,
        limit: int = 25,
        kind: str | None = None,
        order: str = "asc",
    ) -> dict[str, Any]:
        if not 1 <= int(limit) <= 100:
            raise ValueError("limit must be between 1 and 100")
        if order not in ("asc", "desc"):
            raise ValueError("order must be 'asc' or 'desc'")
        if kind is not None and kind not in ALLOWED_KINDS:
            raise ValueError(f"Unsupported event kind: {kind!r}")

        cursor_id: int | None = None
        cursor_prefix: str | None = None
        if cursor is not None:
            cursor_id, cursor_prefix = parse_cursor(cursor)

        with self._connect() as conn:
            chain_ok, head_hash, total, min_id, max_id = self._verify_chain_incremental(conn)
            if cursor_id is not None and cursor_prefix is not None:
                c_row = conn.execute(
                    "SELECT entry_hash FROM session_journal WHERE event_id=?",
                    (cursor_id,),
                ).fetchone()
                if c_row is None or not str(c_row["entry_hash"]).startswith(cursor_prefix):
                    raise ValueError("Cursor does not match any journal event")

            clauses: list[str] = []
            params: list[Any] = []
            if cursor_id is not None:
                clauses.append("event_id > ?" if order == "asc" else "event_id < ?")
                params.append(cursor_id)
            if kind is not None:
                clauses.append("kind = ?")
                params.append(kind)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            direction = "ASC" if order == "asc" else "DESC"
            rows = conn.execute(
                f"SELECT * FROM session_journal {where} ORDER BY event_id {direction} LIMIT ?",
                (*params, int(limit) + 1),
            ).fetchall()

            has_more = len(rows) > int(limit)
            page_rows = rows[: int(limit)]
            events = [_row_to_event(r) for r in page_rows]
            msg_ids = [
                e["event_id"] for e in events if e["kind"] in MESSAGE_EVENT_KINDS
            ]
            text_map = self._hydrate_text_map(conn, msg_ids)
            hashes = {e["frame_sha256"] for e in events if e["frame_sha256"]}
            retained = self._retained_frame_hashes(conn, hashes)
            formatted = [self._format_event(e, text_map, retained) for e in events]
            next_cursor = (
                encode_cursor(events[-1]["event_id"], events[-1]["entry_hash"])
                if has_more and events
                else None
            )
            return {
                "mode": "replay",
                "resident_id": self.resident_id,
                "total_events": total,
                "head_hash": head_hash,
                "chain_verified": chain_ok,
                "min_event_id": min_id,
                "max_event_id": max_id,
                "events": formatted,
                "next_cursor": next_cursor,
            }

    def get_timeline(
        self,
        *,
        from_event: int | None = None,
        to_event: int | None = None,
        buckets: int = 100,
    ) -> dict[str, Any]:
        if from_event is not None and int(from_event) < 1:
            raise ValueError("from_event must be >= 1")
        if to_event is not None and int(to_event) < 1:
            raise ValueError("to_event must be >= 1")
        if from_event is not None and to_event is not None and int(from_event) > int(to_event):
            raise ValueError("from_event must be <= to_event")
        if not 1 <= int(buckets) <= 200:
            raise ValueError("buckets must be between 1 and 200")

        with self._connect() as conn:
            chain_ok, head_hash, total, min_id, max_id = self._verify_chain_incremental(conn)
            clauses: list[str] = []
            params: list[Any] = []
            if from_event is not None:
                clauses.append("event_id >= ?")
                params.append(int(from_event))
            if to_event is not None:
                clauses.append("event_id <= ?")
                params.append(int(to_event))
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = conn.execute(
                f"SELECT * FROM session_journal {where} ORDER BY event_id ASC",
                tuple(params),
            ).fetchall()

            n = len(rows)
            if n <= int(buckets):
                chosen_rows = rows
            elif int(buckets) == 1:
                chosen_rows = [rows[-1]]
            else:
                indices: list[int] = []
                seen_idx: set[int] = set()
                for i in range(int(buckets)):
                    idx = round(i * (n - 1) / (int(buckets) - 1))
                    if idx not in seen_idx:
                        seen_idx.add(idx)
                        indices.append(idx)
                chosen_rows = [rows[idx] for idx in indices]

            chosen_events = [_row_to_event(r) for r in chosen_rows]
            hashes = {e["frame_sha256"] for e in chosen_events if e["frame_sha256"]}
            retained = self._retained_frame_hashes(conn, hashes)
            points = [
                {
                    "event_id": ev["event_id"],
                    "seq": ev["seq"],
                    "kind": ev["kind"],
                    "game_id": ev["game_id"],
                    "game_frame": ev["game_frame"],
                    "at": ev["at"],
                    "has_frame": bool(
                        ev["frame_sha256"] and ev["frame_sha256"] in retained
                    ),
                    "summary": _summarize_event(ev),
                }
                for ev in chosen_events
            ]
            return {
                "mode": "replay",
                "resident_id": self.resident_id,
                "total_events": total,
                "min_event_id": min_id,
                "max_event_id": max_id,
                "head_hash": head_hash,
                "chain_verified": chain_ok,
                "points": points,
            }

    def get_snapshot(
        self,
        *,
        event_id: int | None = None,
        seq: int | None = None,
    ) -> dict[str, Any]:
        """O(1) snapshot reconstruction from journal_snapshots + bounded <= 32 delta tail."""
        if (event_id is None) == (seq is None):
            raise ValueError("Specify exactly one of event_id or seq")
        if event_id is not None and int(event_id) < 1:
            raise ValueError("event_id must be >= 1")
        if seq is not None and int(seq) < 0:
            raise ValueError("seq must be >= 0")

        with self._connect() as conn:
            chain_ok, _, _, _, _ = self._verify_chain_incremental(conn)
            if seq is not None:
                target_row = conn.execute(
                    "SELECT * FROM session_journal WHERE seq = ? ORDER BY event_id DESC LIMIT 1",
                    (int(seq),),
                ).fetchone()
                if target_row is None:
                    raise LookupError(f"No replay event found for seq={seq}")
            else:
                target_row = conn.execute(
                    "SELECT * FROM session_journal WHERE event_id = ?",
                    (int(event_id),),
                ).fetchone()
                if target_row is None:
                    raise LookupError(f"Replay event_id={event_id} not found")

            target_ev = _row_to_event(target_row)
            target_id = target_ev["event_id"]

            # O(log N) materialized snapshot anchor + bounded <= 32 delta tail
            snap = conn.execute(
                "SELECT * FROM journal_snapshots WHERE event_id <= ? ORDER BY event_id DESC LIMIT 1",
                (target_id,),
            ).fetchone()
            if snap is not None:
                start_id = int(snap["event_id"])
                location = str(snap["location"])
                game_id = snap["game_id"]
                game_frame = int(snap["game_frame"])
                cur_seq = int(snap["seq"])
                frame_sha256 = snap["frame_sha256"]
                last_action = (
                    json.loads(snap["last_action_json"])
                    if snap["last_action_json"]
                    else None
                )
                recent_ids: list[int] = list(json.loads(snap["recent_event_ids_json"]))
            else:
                start_id = 0
                location = "cabinet"
                game_id = target_ev["game_id"]
                game_frame = target_ev["game_frame"]
                cur_seq = target_ev["seq"]
                frame_sha256 = None
                last_action = None
                recent_ids = []

            tail_rows = conn.execute(
                "SELECT * FROM session_journal WHERE event_id > ? AND event_id <= ? ORDER BY event_id ASC",
                (start_id, target_id),
            ).fetchall()
            latest_frame_event_id: int | None = None
            for r in tail_rows:
                ev = _row_to_event(r)
                cur_seq = ev["seq"]
                game_id = ev["game_id"]
                game_frame = ev["game_frame"]
                if ev["frame_sha256"]:
                    frame_sha256 = ev["frame_sha256"]
                    latest_frame_event_id = ev["event_id"]
                if ev["kind"] == "baseline":
                    location = str(ev["payload"].get("location") or location)
                elif ev["kind"] == "room_move":
                    location = str(ev["payload"].get("to_location") or location)
                elif ev["kind"] == "game_switch":
                    location = "cabinet"
                    last_action = None
                elif ev["kind"] == "action_commit":
                    last_action = {
                        "seq": ev["seq"],
                        "buttons": list(ev["payload"].get("buttons") or []),
                        "frames": int(ev["payload"].get("frames") or 0),
                        "at": ev["at"],
                    }
                elif ev["kind"] in MESSAGE_EVENT_KINDS:
                    recent_ids.append(ev["event_id"])
                    if len(recent_ids) > RECENT_MESSAGE_LIMIT:
                        recent_ids = recent_ids[-RECENT_MESSAGE_LIMIT:]

            # Resolve frame_event_id if snapshot carried the active frame
            if latest_frame_event_id is None and frame_sha256 is not None:
                f_ev = conn.execute(
                    "SELECT event_id FROM session_journal "
                    "WHERE event_id <= ? AND frame_sha256 = ? ORDER BY event_id DESC LIMIT 1",
                    (target_id, frame_sha256),
                ).fetchone()
                if f_ev is not None:
                    latest_frame_event_id = int(f_ev["event_id"])

            retained = self._retained_frame_hashes(
                conn, {frame_sha256} if frame_sha256 else set()
            )
            has_frame = bool(
                frame_sha256 and frame_sha256 in retained and latest_frame_event_id is not None
            )
            frame_url = (
                f"/arcade/api/replays/frame?resident={self.resident_id}&event_id={latest_frame_event_id}"
                if has_frame
                else None
            )

            # Hydrate recent messages (<= 30) and target event text safely
            all_msg_ids = list(dict.fromkeys(recent_ids + ([target_id] if target_ev["kind"] in MESSAGE_EVENT_KINDS else [])))
            text_map = self._hydrate_text_map(conn, all_msg_ids)

            recent_messages: list[dict[str, Any]] = []
            if recent_ids:
                placeholders = ",".join("?" for _ in recent_ids)
                m_rows = conn.execute(
                    f"SELECT * FROM session_journal WHERE event_id IN ({placeholders}) ORDER BY event_id ASC",
                    tuple(recent_ids),
                ).fetchall()
                for mr in m_rows:
                    mev = _row_to_event(mr)
                    mp = mev["payload"]
                    if mev["event_id"] in text_map:
                        mtext, mred = text_map[mev["event_id"]]
                    else:
                        mtext, mred = None, True
                    recent_messages.append(
                        {
                            "event_id": mev["event_id"],
                            "message_id": mp.get("message_id"),
                            "reply_id": mp.get("reply_id"),
                            "kind": mev["kind"],
                            "speaker": mp.get("speaker") or "Resident",
                            "at": mev["at"],
                            "text": mtext,
                            "text_redacted": mred,
                        }
                    )

            target_retained = self._retained_frame_hashes(
                conn, {target_ev["frame_sha256"]} if target_ev["frame_sha256"] else set()
            )
            formatted_event = self._format_event(target_ev, text_map, target_retained)
            game_info = self.games.get(game_id) if game_id else None
            game_title = game_info["title"] if game_info else game_id

            return {
                "mode": "replay",
                "resident_id": self.resident_id,
                "event_id": target_id,
                "seq": cur_seq,
                "game_id": game_id,
                "game_title": game_title,
                "game_frame": game_frame,
                "location": location,
                "last_action": last_action,
                "recent_messages": recent_messages,
                "event": formatted_event,
                "has_frame": has_frame,
                "frame_url": frame_url,
                "entry_hash": target_ev["entry_hash"],
                "chain_verified": chain_ok,
            }

    def get_frame(self, event_id: int) -> tuple[bytes, int, int, str]:
        """Return verified (png_bytes, event_id, seq, entry_hash); 404 on missing/pruned, 500 on corrupt."""
        if int(event_id) < 1:
            raise ValueError("event_id must be >= 1")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT event_id, seq, frame_sha256, entry_hash FROM session_journal WHERE event_id=?",
                (int(event_id),),
            ).fetchone()
            if row is None or not row["frame_sha256"]:
                raise LookupError(f"No frame associated with event_id={event_id}")
            expected_sha = str(row["frame_sha256"])
            frow = conn.execute(
                "SELECT png, byte_len FROM journal_frames WHERE frame_sha256=?",
                (expected_sha,),
            ).fetchone()
            if frow is None:
                raise LookupError(f"Frame for event_id={event_id} was pruned")
            png = bytes(frow["png"])
            byte_len = int(frow["byte_len"])
            if (
                len(png) != byte_len
                or len(png) > MAX_REPLAY_FRAME_BYTES
                or not png.startswith(PNG_MAGIC)
                or hashlib.sha256(png).hexdigest() != expected_sha
            ):
                raise ReplayCorruptionError(
                    f"Retained frame blob failed SHA-256 verification for event_id={event_id}"
                )
            return png, int(row["event_id"]), int(row["seq"]), str(row["entry_hash"])

    def get_stream_packet(self, event_id: int) -> tuple[bytes, int, int] | None:
        """Short per-event read-only transaction building a binary replay WS packet."""
        with self._connect() as conn:
            total, _, max_id, _ = self._head_stats(conn)
            if total == 0 or max_id is None:
                return None
            clamped_id = max(1, min(int(event_id), max_id))
            row = conn.execute(
                "SELECT * FROM session_journal WHERE event_id=?", (clamped_id,)
            ).fetchone()
            if row is None:
                return None
            ev = _row_to_event(row)
            frame_sha = ev["frame_sha256"]
            if not frame_sha:
                prior_f = conn.execute(
                    "SELECT frame_sha256 FROM session_journal "
                    "WHERE event_id <= ? AND frame_sha256 IS NOT NULL ORDER BY event_id DESC LIMIT 1",
                    (clamped_id,),
                ).fetchone()
                if prior_f:
                    frame_sha = prior_f["frame_sha256"]
            png = b""
            if frame_sha:
                frow = conn.execute(
                    "SELECT png, byte_len FROM journal_frames WHERE frame_sha256=?",
                    (frame_sha,),
                ).fetchone()
                if frow is not None:
                    candidate = bytes(frow["png"])
                    if (
                        len(candidate) == int(frow["byte_len"])
                        and len(candidate) <= MAX_REPLAY_FRAME_BYTES
                        and candidate.startswith(PNG_MAGIC)
                        and hashlib.sha256(candidate).hexdigest() == str(frame_sha)
                    ):
                        png = candidate

        header = json.dumps(
            {
                "mode": "replay",
                "phase": "replay",
                "resident_id": self.resident_id,
                "event_id": ev["event_id"],
                "total_events": total,
                "action_seq": ev["seq"],
                "game_id": ev["game_id"],
                "game_frame": ev["game_frame"],
                "kind": ev["kind"],
                "entry_hash": ev["entry_hash"],
                "published_at": ev["at"],
            },
            separators=(",", ":"),
        ).encode("utf-8")
        packet = struct.pack("!I", len(header)) + header + png
        return packet, ev["event_id"], total
