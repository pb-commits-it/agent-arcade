"""Fair-queue multi-agent turn scheduler, per-resident rolling budgets, and lease reaper."""

from __future__ import annotations

import os
import sqlite3
import uuid
from dataclasses import asdict, dataclass
from typing import Any

from .engine_errors import Conflict

DEFAULT_MAX_CONCURRENT_AGENTS = 3
DEFAULT_RESIDENT_DAILY_TURNS = 120
DEFAULT_RESIDENT_DAILY_TOKENS = 0
DEFAULT_SESSION_TOKEN_BUDGET = 100000
DEFAULT_LAUNCH_LEASE_SECONDS = 180
MIN_LAUNCH_LEASE_SECONDS = 2
MAX_LAUNCH_LEASE_SECONDS = 3600

TOKEN_UNIT_DESCRIPTION = (
    "reported session context-usage units; not provider billing tokens"
)


@dataclass(frozen=True)
class LeaseRecord:
    lease_id: str
    request_id: str
    subject: str
    kind: str
    owner: str
    epoch: int
    acquired_at: float
    expires_at: float
    status: str
    tokens_used: int = 0
    turns_used: int = 0


def parse_bounded_int(
    name: str,
    explicit: int | None,
    default: int,
    *,
    minimum: int,
    maximum: int | None = None,
) -> int:
    raw = os.environ.get(name, str(default)) if explicit is None else explicit
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be <= {maximum}, got {value}")
    return value


def _row_to_lease(row: sqlite3.Row) -> LeaseRecord:
    return LeaseRecord(
        lease_id=str(row["lease_id"]),
        request_id=str(row["request_id"]),
        subject=str(row["subject"]),
        kind=str(row["kind"]),
        owner=str(row["owner"]),
        epoch=int(row["epoch"]),
        acquired_at=float(row["acquired_at"]),
        expires_at=float(row["expires_at"]),
        status=str(row["status"]),
        tokens_used=int(row["tokens_used"]),
        turns_used=int(row["turns_used"]),
    )


class FairScheduler:
    """Single-connection, caller-locked fair scheduler sharing Manager.db and Manager.lock."""

    def __init__(
        self,
        db: sqlite3.Connection,
        residents: frozenset[str],
        *,
        max_concurrent: int | None = None,
        resident_daily_turns: int | None = None,
        resident_daily_tokens: int | None = None,
        session_token_budget: int | None = None,
        lease_seconds: int | None = None,
    ):
        self.db = db
        self.residents = frozenset(residents)
        self.max_concurrent = parse_bounded_int(
            "ARCADE_MAX_CONCURRENT_AGENTS",
            max_concurrent,
            DEFAULT_MAX_CONCURRENT_AGENTS,
            minimum=1,
            maximum=32,
        )
        self.resident_daily_turns = parse_bounded_int(
            "ARCADE_RESIDENT_DAILY_TURNS",
            resident_daily_turns,
            DEFAULT_RESIDENT_DAILY_TURNS,
            minimum=1,
        )
        self.resident_daily_tokens = parse_bounded_int(
            "ARCADE_RESIDENT_DAILY_TOKENS",
            resident_daily_tokens,
            DEFAULT_RESIDENT_DAILY_TOKENS,
            minimum=0,
        )
        self.session_token_budget = parse_bounded_int(
            "ARCADE_SESSION_TOKEN_BUDGET",
            session_token_budget,
            DEFAULT_SESSION_TOKEN_BUDGET,
            minimum=1,
        )
        self.lease_seconds = parse_bounded_int(
            "ARCADE_LAUNCH_LEASE_SECONDS",
            lease_seconds,
            DEFAULT_LAUNCH_LEASE_SECONDS,
            minimum=MIN_LAUNCH_LEASE_SECONDS,
            maximum=MAX_LAUNCH_LEASE_SECONDS,
        )
        self._init_schema()

    def _init_schema(self) -> None:
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS session_leases(
                lease_id TEXT PRIMARY KEY,
                request_id TEXT UNIQUE NOT NULL,
                subject TEXT NOT NULL,
                kind TEXT NOT NULL,
                owner TEXT NOT NULL,
                epoch INTEGER NOT NULL,
                acquired_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('active', 'completed', 'expired', 'failed')),
                tokens_used INTEGER NOT NULL DEFAULT 0,
                turns_used INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_session_leases_active
                ON session_leases(status, kind, subject, expires_at);
            CREATE INDEX IF NOT EXISTS idx_session_leases_subject_time
                ON session_leases(subject, kind, acquired_at);
            CREATE TABLE IF NOT EXISTS fair_queue(
                subject TEXT PRIMARY KEY,
                last_served_at REAL NOT NULL DEFAULT 0.0,
                total_served INTEGER NOT NULL DEFAULT 0,
                consecutive_grants INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS session_usage(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                subject TEXT NOT NULL,
                lease_id TEXT NOT NULL,
                tokens INTEGER NOT NULL CHECK(tokens >= 0),
                turns INTEGER NOT NULL CHECK(turns >= 0),
                at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_session_usage_subject_at
                ON session_usage(subject, at);
            """
        )
        with self.db:
            for resident in sorted(self.residents):
                self.db.execute(
                    "INSERT OR IGNORE INTO fair_queue(subject, last_served_at, total_served, consecutive_grants) "
                    "VALUES(?, 0.0, 0, 0)",
                    (resident,),
                )

    def lease_for_request(self, request_id: str) -> LeaseRecord | None:
        row = self.db.execute(
            "SELECT * FROM session_leases WHERE request_id=?", (request_id,)
        ).fetchone()
        return _row_to_lease(row) if row else None

    def reap_expired_leases(self, now: float) -> list[LeaseRecord]:
        """Caller holds Manager.lock and an active SQLite write transaction."""
        rows = self.db.execute(
            "SELECT * FROM session_leases WHERE status='active' AND expires_at <= ? ORDER BY acquired_at ASC",
            (now,),
        ).fetchall()
        reaped: list[LeaseRecord] = []
        for row in rows:
            lease_id = str(row["lease_id"])
            subject = str(row["subject"])
            self.db.execute(
                "UPDATE session_leases SET status='expired' WHERE lease_id=?",
                (lease_id,),
            )
            lc = self.db.execute(
                "SELECT failures, next_at FROM lifecycle WHERE subject=?", (subject,)
            ).fetchone()
            if lc is not None:
                failures = int(lc["failures"]) + 1
                backoff = min(300, 15 * (2 ** min(failures, 4)))
                self.db.execute(
                    "UPDATE lifecycle SET status='lease_recovered', failures=?, next_at=MAX(next_at, ?) "
                    "WHERE subject=?",
                    (failures, float(row["expires_at"]) + backoff, subject),
                )
            updated = self.db.execute(
                "SELECT * FROM session_leases WHERE lease_id=?", (lease_id,)
            ).fetchone()
            if updated is not None:
                reaped.append(_row_to_lease(updated))
        return reaped

    def resident_turn_usage_24h(self, subject: str, now: float) -> tuple[int, float]:
        rows = self.db.execute(
            "SELECT acquired_at, status, turns_used FROM session_leases "
            "WHERE subject=? AND kind='resident' AND acquired_at > ? ORDER BY acquired_at ASC",
            (subject, now - 86400),
        ).fetchall()
        used = 0
        costs: list[tuple[int, float]] = []
        for r in rows:
            cost = 1 if r["status"] == "active" else max(1, int(r["turns_used"]))
            used += cost
            costs.append((cost, float(r["acquired_at"])))
        next_at = now
        if used >= self.resident_daily_turns:
            expired = 0
            for cost, at in costs:
                if used - expired < self.resident_daily_turns:
                    break
                expired += cost
                next_at = at + 86400
        return used, next_at

    def resident_token_usage_24h(self, subject: str, now: float) -> tuple[int, float]:
        rows = self.db.execute(
            "SELECT tokens, at FROM session_usage WHERE subject=? AND at > ? ORDER BY at ASC",
            (subject, now - 86400),
        ).fetchall()
        used = sum(int(r["tokens"]) for r in rows)
        next_at = now
        if self.resident_daily_tokens > 0 and used >= self.resident_daily_tokens:
            expired = 0
            for r in rows:
                if used - expired < self.resident_daily_tokens:
                    break
                expired += int(r["tokens"])
                next_at = float(r["at"]) + 86400
        return used, next_at

    def active_resident_leases(self, now: float) -> list[LeaseRecord]:
        rows = self.db.execute(
            "SELECT * FROM session_leases WHERE status='active' AND kind='resident' AND expires_at > ? "
            "ORDER BY expires_at ASC",
            (now,),
        ).fetchall()
        return [_row_to_lease(r) for r in rows]

    def active_lease_for_subject(self, subject: str, now: float) -> LeaseRecord | None:
        row = self.db.execute(
            "SELECT * FROM session_leases WHERE status='active' AND subject=? AND expires_at > ? "
            "ORDER BY acquired_at DESC LIMIT 1",
            (subject, now),
        ).fetchone()
        return _row_to_lease(row) if row else None

    def check_resident_budgets(self, subject: str, now: float) -> dict[str, Any] | None:
        turns_used, turn_next_at = self.resident_turn_usage_24h(subject, now)
        if turns_used >= self.resident_daily_turns:
            return {
                "reserved": False,
                "reason": "resident_turn_budget",
                "next_at": turn_next_at,
                "retry_after": max(1, int(turn_next_at - now)),
            }
        if self.resident_daily_tokens > 0:
            tok_used, tok_next_at = self.resident_token_usage_24h(subject, now)
            if tok_used >= self.resident_daily_tokens:
                return {
                    "reserved": False,
                    "reason": "token_budget",
                    "next_at": tok_next_at,
                    "retry_after": max(1, int(tok_next_at - now)),
                }
        return None

    def check_concurrency(self, now: float) -> dict[str, Any] | None:
        active = self.active_resident_leases(now)
        if len(active) >= self.max_concurrent:
            earliest = active[0].expires_at
            retry_after = max(1, min(30, int(max(1.0, earliest - now))))
            return {
                "reserved": False,
                "reason": "backpressure",
                "next_at": earliest,
                "retry_after": retry_after,
            }
        return None

    def grant_lease(
        self,
        *,
        owner: str,
        request_id: str,
        kind: str,
        subject: str,
        now: float,
    ) -> LeaseRecord:
        """Caller holds Manager.lock and an active SQLite write transaction."""
        max_epoch_row = self.db.execute(
            "SELECT COALESCE(MAX(epoch), 0) FROM session_leases WHERE subject=?",
            (subject,),
        ).fetchone()
        epoch = int(max_epoch_row[0]) + 1
        lease_id = f"lease-{uuid.uuid4().hex}"
        expires_at = now + self.lease_seconds
        self.db.execute(
            "INSERT INTO session_leases("
            "lease_id, request_id, subject, kind, owner, epoch, acquired_at, expires_at, status, tokens_used, turns_used"
            ") VALUES(?,?,?,?,?,?,?,?,'active',0,0)",
            (lease_id, request_id, subject, kind, owner, epoch, now, expires_at),
        )
        if kind == "resident":
            self.db.execute(
                "INSERT INTO fair_queue(subject, last_served_at, total_served, consecutive_grants) "
                "VALUES(?, ?, 1, 1) "
                "ON CONFLICT(subject) DO UPDATE SET "
                "last_served_at=excluded.last_served_at, "
                "total_served=fair_queue.total_served + 1, "
                "consecutive_grants=fair_queue.consecutive_grants + 1",
                (subject, now),
            )
            self.db.execute(
                "UPDATE fair_queue SET consecutive_grants=0 WHERE subject != ?",
                (subject,),
            )
        # Prune old completed/expired leases older than 7 days to keep DB bounded
        self.db.execute(
            "DELETE FROM session_leases WHERE status != 'active' AND acquired_at < ?",
            (now - 7 * 86400,),
        )
        self.db.execute(
            "DELETE FROM session_usage WHERE at < ?",
            (now - 7 * 86400,),
        )
        return LeaseRecord(
            lease_id=lease_id,
            request_id=request_id,
            subject=subject,
            kind=kind,
            owner=owner,
            epoch=epoch,
            acquired_at=now,
            expires_at=expires_at,
            status="active",
        )

    def heartbeat_lease(
        self, owner: str, lease_id: str, epoch: int, now: float
    ) -> dict[str, Any]:
        """Caller holds Manager.lock and an active SQLite write transaction."""
        row = self.db.execute(
            "SELECT * FROM session_leases WHERE lease_id=?", (lease_id,)
        ).fetchone()
        if row is None:
            raise Conflict("Unknown launch lease.")
        if (
            row["status"] != "active"
            or row["owner"] != owner
            or int(row["epoch"]) != int(epoch)
            or float(row["expires_at"]) <= now
        ):
            raise Conflict("Launch lease is expired, inactive, or superseded.")
        new_expiry = now + self.lease_seconds
        self.db.execute(
            "UPDATE session_leases SET expires_at=? WHERE lease_id=?",
            (new_expiry, lease_id),
        )
        return {
            "lease_id": lease_id,
            "epoch": int(epoch),
            "subject": str(row["subject"]),
            "expires_at": new_expiry,
        }

    def finish_lease(
        self,
        *,
        owner: str,
        subject: str,
        outcome: str,
        now: float,
        lease_id: str | None = None,
        tokens_used: int = 0,
        turns_used: int = 1,
    ) -> tuple[bool, LeaseRecord | None]:
        """Close active lease; returns (already_finished, lease_record)."""
        if int(tokens_used) < 0 or int(turns_used) < 0:
            raise ValueError("tokens_used and turns_used must be non-negative")
        target_status = "completed" if outcome == "ok" else "failed"

        if lease_id is not None:
            row = self.db.execute(
                "SELECT * FROM session_leases WHERE lease_id=?", (lease_id,)
            ).fetchone()
            if row is None or row["subject"] != subject or row["owner"] != owner:
                raise Conflict("Unknown or mismatched launch lease.")
            if row["status"] == "expired":
                raise Conflict("Launch lease already expired and was reclaimed.")
            if row["status"] in ("completed", "failed"):
                # Idempotent retry on already-completed lease
                return True, _row_to_lease(row)
            if row["status"] != "active":
                raise Conflict("Launch lease is not active.")
        else:
            row = self.db.execute(
                "SELECT * FROM session_leases "
                "WHERE status='active' AND subject=? AND owner=? "
                "ORDER BY acquired_at DESC LIMIT 1",
                (subject, owner),
            ).fetchone()
            if row is None:
                return False, None
            lease_id = str(row["lease_id"])

        self.db.execute(
            "UPDATE session_leases SET status=?, tokens_used=?, turns_used=? WHERE lease_id=?",
            (target_status, int(tokens_used), int(turns_used), lease_id),
        )
        self.db.execute(
            "INSERT INTO session_usage(subject, lease_id, tokens, turns, at) VALUES(?,?,?,?,?)",
            (subject, lease_id, int(tokens_used), int(turns_used), now),
        )
        updated = self.db.execute(
            "SELECT * FROM session_leases WHERE lease_id=?", (lease_id,)
        ).fetchone()
        return False, _row_to_lease(updated) if updated else None

    def next_eligible(
        self,
        now: float,
        *,
        resident_budget_remaining: int,
    ) -> dict[str, Any]:
        """Pure read-only fair-queue dispatch query (zero SQLite mutations)."""
        active = self.active_resident_leases(now)
        active_subjects = {lease.subject for lease in active}
        slots_available = max(0, self.max_concurrent - len(active))

        fq_rows = {
            str(r["subject"]): r
            for r in self.db.execute("SELECT * FROM fair_queue").fetchall()
        }
        desired_rows = {
            str(r["resident"]): str(r["mode"])
            for r in self.db.execute("SELECT resident, mode FROM desired").fetchall()
        }
        lifecycle_rows = {
            str(r["subject"]): r
            for r in self.db.execute("SELECT * FROM lifecycle").fetchall()
        }

        candidates: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        blocked: list[dict[str, Any]] = []
        for subject in sorted(self.residents):
            if desired_rows.get(subject) != "running":
                blocked.append({"subject": subject, "reason": "operator_pause"})
                continue
            if resident_budget_remaining <= 0:
                blocked.append({"subject": subject, "reason": "work_allowance"})
                continue
            budget_block = self.check_resident_budgets(subject, now)
            if budget_block is not None:
                blocked.append(
                    {"subject": subject, "reason": budget_block["reason"], "next_at": budget_block["next_at"]}
                )
                continue
            if subject in active_subjects:
                blocked.append({"subject": subject, "reason": "running"})
                continue
            lc = lifecycle_rows.get(subject)
            if lc is not None and float(lc["next_at"]) > now:
                blocked.append(
                    {"subject": subject, "reason": str(lc["status"]), "next_at": float(lc["next_at"])}
                )
                continue

            fq = fq_rows.get(subject)
            consecutive = int(fq["consecutive_grants"]) if fq else 0
            total_served = int(fq["total_served"]) if fq else 0
            last_served = float(fq["last_served_at"]) if fq else 0.0
            woken = bool(lc is not None and float(lc["wake_until"]) > now)

            # Anti-starvation deterministic sort key:
            # (consecutive_grants >= 2, not woken, total_served, last_served_at, subject)
            sort_key = (
                consecutive >= 2,
                not woken,
                total_served,
                last_served,
                subject,
            )
            candidates.append(
                (
                    sort_key,
                    {
                        "subject": subject,
                        "woken": woken,
                        "total_served": total_served,
                        "last_served_at": last_served,
                        "consecutive_grants": consecutive,
                    },
                )
            )

        candidates.sort(key=lambda item: item[0])
        ordered = [item[1] for item in candidates]
        retry_after = 0
        if slots_available == 0 and active:
            retry_after = max(1, min(30, int(max(1.0, active[0].expires_at - now))))
        return {
            "eligible": ordered if slots_available > 0 else [],
            "queued": ordered,
            "blocked": blocked,
            "active_count": len(active),
            "max_concurrent": self.max_concurrent,
            "slots_available": slots_available,
            "retry_after": retry_after,
        }

    def summary(self, now: float) -> dict[str, Any]:
        active = self.active_resident_leases(now)
        usage_24h: dict[str, dict[str, int]] = {}
        for subject in sorted(self.residents):
            turns_used, _ = self.resident_turn_usage_24h(subject, now)
            tok_used, _ = self.resident_token_usage_24h(subject, now)
            usage_24h[subject] = {"turns": turns_used, "tokens": tok_used}
        return {
            "max_concurrent": self.max_concurrent,
            "active_leases": [asdict(lease) for lease in active],
            "resident_daily_turns": self.resident_daily_turns,
            "resident_daily_tokens": self.resident_daily_tokens,
            "session_token_budget": self.session_token_budget,
            "launch_lease_seconds": self.lease_seconds,
            "fair_queue": [
                dict(r)
                for r in self.db.execute(
                    "SELECT * FROM fair_queue ORDER BY subject"
                ).fetchall()
            ],
            "usage_24h": usage_24h,
            "token_unit": TOKEN_UNIT_DESCRIPTION,
        }
