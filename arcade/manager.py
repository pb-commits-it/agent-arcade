"""Durable manager goals, fair-queue scheduler, and crash-safe launch leases."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Callable

from .engine_errors import Conflict
from .scheduler import FairScheduler, LeaseRecord


class Manager:
    def __init__(
        self,
        path,
        residents,
        *,
        clock=time.time,
        resident_limit=None,
        manager_limit=None,
        quiet_seconds=None,
        active_seconds=None,
        review_seconds=None,
        max_concurrent=None,
        resident_daily_turns=None,
        resident_daily_tokens=None,
        session_token_budget=None,
        lease_seconds=None,
        on_reap: Callable[[LeaseRecord], None] | None = None,
    ):
        self.clock = clock
        self._on_reap = on_reap
        self.limits = {
            "resident": int(
                resident_limit
                if resident_limit is not None
                else os.environ.get("ARCADE_DAILY_TURNS", 240)
            ),
            "manager": int(
                manager_limit
                if manager_limit is not None
                else os.environ.get("ARCADE_DAILY_REVIEWS", 24)
            ),
        }
        self.quiet_seconds = int(
            quiet_seconds
            if quiet_seconds is not None
            else os.environ.get("ARCADE_QUIET_SECONDS", 1800)
        )
        self.active_seconds = int(
            active_seconds
            if active_seconds is not None
            else os.environ.get("ARCADE_ACTIVE_SECONDS", 120)
        )
        self.review_seconds = int(
            review_seconds
            if review_seconds is not None
            else os.environ.get("ARCADE_REVIEW_SECONDS", 3600)
        )
        if (
            min(
                *self.limits.values(),
                self.quiet_seconds,
                self.active_seconds,
                self.review_seconds,
            )
            < 1
        ):
            raise ValueError("Positive bounded scheduling configuration required")
        self.residents = frozenset(residents)
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;
            CREATE TABLE IF NOT EXISTS launch_subjects(id TEXT PRIMARY KEY,subject TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS lifecycle(subject TEXT PRIMARY KEY,last_start REAL NOT NULL DEFAULT 0,next_at REAL NOT NULL DEFAULT 0,wake_until REAL NOT NULL DEFAULT 0,status TEXT NOT NULL DEFAULT 'scheduled',failures INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS desired(resident TEXT PRIMARY KEY,mode TEXT NOT NULL,revision INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS launches(id TEXT PRIMARY KEY,kind TEXT NOT NULL,cost INTEGER NOT NULL,at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS supervisor(id INTEGER PRIMARY KEY,owner TEXT NOT NULL,expires REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS goals(resident TEXT PRIMARY KEY, revision INTEGER NOT NULL, goal TEXT NOT NULL, reason TEXT NOT NULL, updated REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS decisions(request_id TEXT PRIMARY KEY, payload TEXT NOT NULL, receipt TEXT NOT NULL, at REAL NOT NULL);
        """)
        with self.db:
            for index, resident in enumerate(sorted(residents)):
                self.db.execute(
                    "INSERT OR IGNORE INTO lifecycle(subject,next_at) VALUES(?,?)",
                    (resident, self.clock() + index * self.active_seconds),
                )
                self.db.execute(
                    "INSERT OR IGNORE INTO desired VALUES(?,'running',0)", (resident,)
                )
            self.db.execute("INSERT OR IGNORE INTO lifecycle(subject) VALUES('manager')")
        try:
            self.scheduler = FairScheduler(
                self.db,
                self.residents,
                max_concurrent=max_concurrent,
                resident_daily_turns=resident_daily_turns,
                resident_daily_tokens=resident_daily_tokens,
                session_token_budget=session_token_budget,
                lease_seconds=lease_seconds,
            )
        except BaseException:
            self.db.close()
            raise

    def _notify_reaped(self, reaped: list[LeaseRecord]) -> None:
        if self._on_reap is None:
            return
        for rec in reaped:
            try:
                self._on_reap(rec)
            except Exception:
                pass

    def observe(self):
        with self.lock:
            now = self.clock()
            return {
                "mission": "Help residents learn games, share useful discoveries and welcome visitors. Report only evidenced progress.",
                "goals": [
                    dict(r)
                    for r in self.db.execute("SELECT * FROM goals ORDER BY resident")
                ],
                "recent_decisions": [
                    json.loads(r[0])
                    for r in self.db.execute(
                        "SELECT receipt FROM decisions ORDER BY at DESC LIMIT 12"
                    )
                ],
                "desired": [
                    dict(r)
                    for r in self.db.execute("SELECT * FROM desired ORDER BY resident")
                ],
                "capabilities": [
                    "observe_world",
                    "set_resident_goal",
                    "set_resident_mode",
                ],
                "worker_management_available": True,
                "lifecycle": [
                    dict(r)
                    for r in self.db.execute("SELECT * FROM lifecycle ORDER BY subject")
                ],
                "work_budget": self._budget(now),
                "cadence": {
                    "quiet_seconds": self.quiet_seconds,
                    "active_seconds": self.active_seconds,
                    "review_seconds": self.review_seconds,
                    "turns_per_launch": 1,
                },
                "scheduler": self.scheduler.summary(now),
            }

    def set_goal(self, request_id, resident, expected_revision, goal, reason):
        if resident not in self.residents:
            raise ValueError("Resident is not installed.")
        if not goal.strip() or not reason.strip():
            raise ValueError("A goal and rationale are required.")
        payload = json.dumps([resident, expected_revision, goal, reason])
        with self.lock, self.db:
            # Serialize across processes too. A duplicate receipt never spends budget.
            self.db.execute("BEGIN IMMEDIATE")
            prior = self.db.execute(
                "SELECT * FROM decisions WHERE request_id=?", (request_id,)
            ).fetchone()
            if prior:
                if prior["payload"] != payload:
                    raise Conflict("Decision ID was reused with different arguments.")
                return json.loads(prior["receipt"])
            now = self.clock()
            if (
                self.db.execute(
                    "SELECT COUNT(*) FROM decisions WHERE at>?", (now - 86400,)
                ).fetchone()[0]
                >= 48
            ):
                raise Conflict(
                    "Manager goal-change budget exhausted for the rolling day."
                )
            current = self.db.execute(
                "SELECT revision FROM goals WHERE resident=?", (resident,)
            ).fetchone()
            revision = current[0] if current else 0
            if revision != expected_revision:
                raise Conflict("Goal changed; observe before deciding again.")
            result = {
                "resident": resident,
                "revision": revision + 1,
                "goal": goal,
                "reason": reason,
                "updated": now,
            }
            self.db.execute(
                "INSERT INTO goals VALUES(?,?,?,?,?) ON CONFLICT(resident) DO UPDATE SET revision=excluded.revision,goal=excluded.goal,reason=excluded.reason,updated=excluded.updated",
                tuple(result.values()),
            )
            self.db.execute(
                "INSERT INTO decisions VALUES(?,?,?,?)",
                (request_id, payload, json.dumps(result), now),
            )
            return result

    def set_mode(self, resident, mode, expected_revision):
        if resident not in self.residents or mode not in ("running", "paused"):
            raise ValueError("Invalid resident mode")
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            current = self.db.execute(
                "SELECT * FROM desired WHERE resident=?", (resident,)
            ).fetchone()
            if current["revision"] != expected_revision:
                raise Conflict("Mode changed; observe before retrying")
            self.db.execute(
                "UPDATE desired SET mode=?,revision=revision+1 WHERE resident=?",
                (mode, resident),
            )
            return {
                "resident": resident,
                "mode": mode,
                "revision": expected_revision + 1,
            }

    def supervisor_tick(self, owner):
        ttl = min(45, self.scheduler.lease_seconds)
        reaped: list[LeaseRecord] = []
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            current = self.db.execute("SELECT * FROM supervisor WHERE id=1").fetchone()
            now = self.clock()
            if current and current["owner"] != owner and current["expires"] > now:
                raise Conflict("Another world supervisor is active")
            self.db.execute(
                "INSERT INTO supervisor VALUES(1,?,?) ON CONFLICT(id) DO UPDATE SET owner=excluded.owner,expires=excluded.expires",
                (owner, now + ttl),
            )
            reaped = self.scheduler.reap_expired_leases(now)
        self._notify_reaped(reaped)
        return {"expires": now + ttl}

    def _budget(self, now):
        result = {}
        for kind, limit in self.limits.items():
            rows = list(
                self.db.execute(
                    "SELECT cost,at FROM launches WHERE kind=? AND at>? ORDER BY at",
                    (kind, now - 86400),
                )
            )
            used = sum(r["cost"] for r in rows)
            expired = 0
            next_at = now
            for row in rows:
                if used - expired < limit:
                    break
                expired += row["cost"]
                next_at = row["at"] + 86400
            result[kind] = {
                "limit": limit,
                "reserved": used,
                "remaining": max(0, limit - used),
                "next_at": next_at,
                "unit": "reserved prompt turns; not model requests or subscription tokens",
            }
        return result

    def wake(self, subject):
        """An admitted visitor interaction grants five minutes of bounded responsiveness.

        Never bypass a provider backoff, operator pause, or rolling allowance.
        """
        if subject not in self.residents:
            raise ValueError("Unknown resident")
        now = self.clock()
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                "SELECT * FROM lifecycle WHERE subject=?", (subject,)
            ).fetchone()
            next_at = row["next_at"]
            if row["status"] in ("scheduled", "running"):
                next_at = min(next_at, max(now, row["last_start"] + self.active_seconds))
            self.db.execute(
                "UPDATE lifecycle SET wake_until=?,next_at=? WHERE subject=?",
                (now + 300, next_at, subject),
            )

    def reap_expired_leases(self) -> list[LeaseRecord]:
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            reaped = self.scheduler.reap_expired_leases(self.clock())
        self._notify_reaped(reaped)
        return reaped

    def next_eligible(self, owner: str, request_id: str) -> dict:
        if not owner or not request_id:
            raise ValueError("owner and request_id are required")
        with self.lock:
            now = self.clock()
            self._supervisor(owner, now)
            budget = self._budget(now)["resident"]
            plan = self.scheduler.next_eligible(
                now, resident_budget_remaining=budget["remaining"]
            )
            return {"request_id": request_id, **plan}

    def heartbeat_lease(self, owner: str, lease_id: str, epoch: int) -> dict:
        reaped: list[LeaseRecord] = []
        try:
            with self.lock:
                now = self.clock()
                with self.db:
                    self.db.execute("BEGIN IMMEDIATE")
                    self._supervisor(owner, now)
                    reaped = self.scheduler.reap_expired_leases(now)
                with self.db:
                    self.db.execute("BEGIN IMMEDIATE")
                    return self.scheduler.heartbeat_lease(owner, lease_id, epoch, now)
        finally:
            self._notify_reaped(reaped)

    def finish(
        self,
        owner,
        subject,
        outcome,
        *,
        lease_id: str | None = None,
        tokens_used: int = 0,
        turns_used: int = 1,
    ):
        if subject not in self.residents | {"manager"} or outcome not in (
            "ok",
            "provider_limit",
            "provider_error",
            "runtime_error",
        ):
            raise ValueError("Invalid lifecycle outcome")
        reaped: list[LeaseRecord] = []
        try:
            with self.lock:
                now = self.clock()
                with self.db:
                    self.db.execute("BEGIN IMMEDIATE")
                    self._supervisor(owner, now)
                    reaped = self.scheduler.reap_expired_leases(now)
                with self.db:
                    self.db.execute("BEGIN IMMEDIATE")
                    already_finished, _ = self.scheduler.finish_lease(
                        owner=owner,
                        subject=subject,
                        outcome=outcome,
                        now=now,
                        lease_id=lease_id,
                        tokens_used=tokens_used,
                        turns_used=turns_used,
                    )
                    if not already_finished:
                        row = self.db.execute(
                            "SELECT * FROM lifecycle WHERE subject=?", (subject,)
                        ).fetchone()
                        count = 0 if outcome == "ok" else row["failures"] + 1
                        delay = (
                            0
                            if outcome == "ok"
                            else (
                                3600
                                if outcome == "provider_limit"
                                else min(1800, 30 * 2 ** min(count, 6))
                            )
                        )
                        self.db.execute(
                            "UPDATE lifecycle SET status=?,failures=?,next_at=MAX(next_at,?) WHERE subject=?",
                            (
                                "scheduled" if outcome == "ok" else outcome,
                                count,
                                now + delay,
                                subject,
                            ),
                        )
                    return dict(
                        self.db.execute(
                            "SELECT * FROM lifecycle WHERE subject=?", (subject,)
                        ).fetchone()
                    )
        finally:
            self._notify_reaped(reaped)

    def _supervisor(self, owner, now):
        lease = self.db.execute("SELECT * FROM supervisor WHERE id=1").fetchone()
        if not lease or lease["owner"] != owner or lease["expires"] <= now:
            raise Conflict("Supervisor lease expired")

    def reserve_launch(self, owner, request_id, kind, subject=None):
        subject = subject or (
            "manager" if kind == "manager" else sorted(self.residents)[0]
        )
        if (
            kind not in self.limits
            or (kind == "manager" and subject != "manager")
            or (kind == "resident" and subject not in self.residents)
        ):
            raise ValueError("Unknown launch kind or subject")
        reaped: list[LeaseRecord] = []
        try:
            with self.lock, self.db:
                self.db.execute("BEGIN IMMEDIATE")
                now = self.clock()
                # 1. Supervisor lease validation + duplicate request_id idempotency check
                self._supervisor(owner, now)
                prior = self.db.execute(
                    "SELECT * FROM launches WHERE id=?", (request_id,)
                ).fetchone()
                if prior:
                    binding = self.db.execute(
                        "SELECT subject FROM launch_subjects WHERE id=?", (request_id,)
                    ).fetchone()
                    if prior["kind"] != kind or (binding and binding[0] != subject):
                        raise Conflict("Launch ID reused")
                    prior_lease = self.scheduler.lease_for_request(request_id)
                    result = {
                        "reserved": True,
                        "duplicate": True,
                        "cost": prior["cost"],
                    }
                    if prior_lease is not None:
                        result["lease_id"] = prior_lease.lease_id
                        result["epoch"] = prior_lease.epoch
                        result["expires_at"] = prior_lease.expires_at
                    return result

                # 2. Reap expired leases before evaluating admission gates
                reaped = self.scheduler.reap_expired_leases(now)

                # 3. Operator pause gate
                if (
                    kind == "resident"
                    and self.db.execute(
                        "SELECT mode FROM desired WHERE resident=?", (subject,)
                    ).fetchone()[0]
                    != "running"
                ):
                    return {
                        "reserved": False,
                        "reason": "operator_pause",
                        "next_at": now + 60,
                        "retry_after": 60,
                    }

                # 4. Global rolling 24h work_allowance gate
                budget = self._budget(now)[kind]
                if not budget["remaining"]:
                    return {
                        "reserved": False,
                        "reason": "work_allowance",
                        "next_at": budget["next_at"],
                        "retry_after": max(1, int(budget["next_at"] - now)),
                    }

                # 5. Per-resident rolling 24h turn & optional token budget gate
                if kind == "resident":
                    budget_denial = self.scheduler.check_resident_budgets(subject, now)
                    if budget_denial is not None:
                        return budget_denial

                # 6. Subject cooldown / active unexpired lease gate
                active_subject = self.scheduler.active_lease_for_subject(subject, now)
                if active_subject is not None:
                    return {
                        "reserved": False,
                        "reason": "running",
                        "next_at": active_subject.expires_at,
                        "retry_after": max(
                            1, min(30, int(max(1.0, active_subject.expires_at - now)))
                        ),
                    }
                row = self.db.execute(
                    "SELECT * FROM lifecycle WHERE subject=?", (subject,)
                ).fetchone()
                if row["next_at"] > now:
                    return {
                        "reserved": False,
                        "reason": row["status"],
                        "next_at": row["next_at"],
                        "retry_after": max(1, int(row["next_at"] - now)),
                    }

                # 7. Concurrency backpressure gate (residents)
                if kind == "resident":
                    bp = self.scheduler.check_concurrency(now)
                    if bp is not None:
                        return bp

                # Grant reservation + launch lease + fair_queue update atomically
                interval = (
                    self.review_seconds
                    if kind == "manager"
                    else (
                        self.active_seconds
                        if row["wake_until"] > now
                        else self.quiet_seconds
                    )
                )
                self.db.execute(
                    "INSERT INTO launches VALUES(?,?,?,?)", (request_id, kind, 1, now)
                )
                self.db.execute(
                    "INSERT INTO launch_subjects VALUES(?,?)", (request_id, subject)
                )
                self.db.execute(
                    "UPDATE lifecycle SET last_start=?,next_at=?,status='running' WHERE subject=?",
                    (now, now + interval, subject),
                )
                self.db.execute(
                    "DELETE FROM launches WHERE at<?", (now - 7 * 86400,)
                )
                self.db.execute(
                    "DELETE FROM launch_subjects WHERE id NOT IN (SELECT id FROM launches)"
                )
                lease = self.scheduler.grant_lease(
                    owner=owner,
                    request_id=request_id,
                    kind=kind,
                    subject=subject,
                    now=now,
                )
                return {
                    "reserved": True,
                    "duplicate": False,
                    "cost": 1,
                    "remaining": budget["remaining"] - 1,
                    "next_at": now + interval,
                    "lease_id": lease.lease_id,
                    "epoch": lease.epoch,
                    "expires_at": lease.expires_at,
                }
        finally:
            self._notify_reaped(reaped)

    def close(self):
        self.db.close()
