"""One emulator, one durable state. SQLite commits state/frame/action as a unit."""

from __future__ import annotations
import contextlib, fcntl, hashlib, io, json, sqlite3, sys, threading, time, base64
from pathlib import Path
from importlib.metadata import version
from pyboy import PyBoy
from .checkpoints import (
    CheckpointCorruptionError,
    CheckpointSealMismatchError,
    CheckpointStore,
    PNG_MAGIC,
    RecoveryReport,
    VerificationReport,
)
from .inbox import Inbox
from .journal import SessionJournal
from .live import LiveFrame
from .engine_errors import Conflict

BUTTONS = frozenset(("up", "down", "left", "right", "a", "b", "start", "select"))


class Engine:
    def __init__(
        self,
        state_dir: Path,
        rom: Path,
        realtime=False,
        resident_name="Moss",
        resident_id: str | None = None,
        games=None,
        game_id=None,
        continuous=False,
    ):
        self.continuous = continuous
        self.resident_name = resident_name
        self.resident_id = (resident_id or resident_name).strip().lower()
        self.clock_stop = threading.Event()
        self.clock_thread = None
        self.games = games or {}
        self.game_id = game_id
        self.realtime = realtime
        self.live = LiveFrame()
        self.live.continuous = continuous
        self.root = state_dir
        self.root.mkdir(parents=True, exist_ok=True)
        self.guard = (state_dir / "engine.lock").open("a+")
        try:
            fcntl.flock(self.guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.guard.close()
            raise Conflict("Another emulator owns this state directory.")
        self.lock = threading.RLock()
        try:
            self.db = sqlite3.connect(
                state_dir / "world.sqlite", check_same_thread=False
            )
            self.db.row_factory = sqlite3.Row
            self.db.executescript("""PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;
              CREATE TABLE IF NOT EXISTS current(id INTEGER PRIMARY KEY CHECK(id=1), seq INTEGER NOT NULL, frames INTEGER NOT NULL, rom_hash TEXT NOT NULL, core TEXT NOT NULL, state BLOB NOT NULL, png BLOB NOT NULL, updated REAL NOT NULL);
              CREATE TABLE IF NOT EXISTS input_plans(plan_id TEXT PRIMARY KEY,payload_hash TEXT NOT NULL,created REAL NOT NULL);
              CREATE TABLE IF NOT EXISTS actions(action_id TEXT PRIMARY KEY, payload_hash TEXT NOT NULL, seq INTEGER NOT NULL, buttons TEXT NOT NULL, frames INTEGER NOT NULL, at REAL NOT NULL);
              CREATE TABLE IF NOT EXISTS control(id INTEGER PRIMARY KEY CHECK(id=1), epoch INTEGER NOT NULL, owner TEXT, expires REAL NOT NULL, paused INTEGER NOT NULL);
              INSERT OR IGNORE INTO control VALUES(1,0,NULL,0,1);
              CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT, speaker TEXT NOT NULL, text TEXT NOT NULL, at REAL NOT NULL, kind TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS budget(id INTEGER PRIMARY KEY CHECK(id=1),remaining INTEGER NOT NULL);
              INSERT OR IGNORE INTO budget VALUES(1,0);
              CREATE TABLE IF NOT EXISTS world(id INTEGER PRIMARY KEY CHECK(id=1),location TEXT NOT NULL);
              INSERT OR IGNORE INTO world VALUES(1,'cabinet');
              CREATE TABLE IF NOT EXISTS clips(id INTEGER PRIMARY KEY CHECK(id=1),seq INTEGER NOT NULL,data TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS game_saves(game_id TEXT PRIMARY KEY,rom_hash TEXT NOT NULL,core TEXT NOT NULL,frames INTEGER NOT NULL,state BLOB NOT NULL,png BLOB NOT NULL);
              CREATE TABLE IF NOT EXISTS game_choices(request_id TEXT PRIMARY KEY,game_id TEXT NOT NULL,receipt TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS world_events(id INTEGER PRIMARY KEY AUTOINCREMENT,destination TEXT NOT NULL,at REAL NOT NULL);
              CREATE TABLE IF NOT EXISTS current_integrity(id INTEGER PRIMARY KEY CHECK(id=1), seq INTEGER NOT NULL, frames INTEGER NOT NULL, game_id TEXT, rom_hash TEXT NOT NULL, core TEXT NOT NULL, state_sha256 TEXT NOT NULL, png_sha256 TEXT NOT NULL, updated REAL NOT NULL);

            """)
            self.inbox = Inbox(self.db, resident_name)
            self.journal = SessionJournal(self.db, resident_id=self.resident_id)
            self.checkpoints = CheckpointStore(
                state_dir / "checkpoints", resident_id=self.resident_id
            )
            self.checkpoint_degraded = False
            active = self.db.execute(
                "SELECT value FROM meta WHERE key='active_game'"
            ).fetchone()
            if active and self.games:
                self.game_id = active[0]
                if self.game_id not in self.games:
                    raise Conflict("Saved game is not installed")
                rom = Path(self.games[self.game_id]["path"])
            self.live.game_id = self.game_id
            self.rom_hash = hashlib.sha256(rom.read_bytes()).hexdigest()
            self.core = version("pyboy")
            self.pyboy = PyBoy(
                io.BytesIO(rom.read_bytes()), window="null", sound_emulated=False
            )
            row = self.db.execute("SELECT * FROM current").fetchone()
            existed_before = row is not None
            recovered_on_boot = False
            if row:
                if row["rom_hash"] != self.rom_hash or row["core"] != self.core:
                    self.close()
                    raise Conflict(
                        "Save belongs to a different ROM or emulator version."
                    )
                seal = self.db.execute(
                    "SELECT * FROM current_integrity WHERE id=1"
                ).fetchone()
                state_bytes = bytes(row["state"])
                png_bytes = bytes(row["png"])
                state_sha = hashlib.sha256(state_bytes).hexdigest()
                png_sha = hashlib.sha256(png_bytes).hexdigest()
                png_ok = png_bytes.startswith(PNG_MAGIC)
                if seal is None:
                    # Case 1 — Legacy v0.1 DB: verify loadable, seal from current, rotate once if needed.
                    loaded = False
                    if png_ok:
                        try:
                            self.pyboy.load_state(io.BytesIO(state_bytes))
                            loaded = True
                        except Exception:
                            loaded = False
                    if loaded:
                        now = time.time()
                        with self.db:
                            self._write_integrity(
                                seq=row["seq"],
                                frames=row["frames"],
                                game_id=self.game_id,
                                rom_hash=row["rom_hash"],
                                state_bytes=state_bytes,
                                png_bytes=png_bytes,
                                updated=now,
                            )
                        if (
                            self.checkpoints.newest_verified_state_sha256(
                                rom_hash=self.rom_hash, core=self.core
                            )
                            != state_sha
                        ):
                            self._rotate_checkpoint_nonfatal(
                                seq=row["seq"],
                                frames=row["frames"],
                                game_id=self.game_id,
                                rom_hash=row["rom_hash"],
                                core=row["core"],
                                state_bytes=state_bytes,
                                png_bytes=png_bytes,
                            )
                    else:
                        self._recover_from_checkpoints(
                            row, reason="legacy_current_unreadable"
                        )
                        recovered_on_boot = True
                else:
                    seal_matches = (
                        int(row["seq"]) == int(seal["seq"])
                        and int(row["frames"]) == int(seal["frames"])
                        and state_sha == seal["state_sha256"]
                        and png_sha == seal["png_sha256"]
                        and row["rom_hash"] == seal["rom_hash"]
                        and row["core"] == seal["core"]
                    )
                    if seal_matches:
                        # Case 2 — Valid seal: boot normally; skip boot-time rotation if newest slot matches.
                        loaded = False
                        if png_ok:
                            try:
                                self.pyboy.load_state(io.BytesIO(state_bytes))
                                loaded = True
                            except Exception:
                                loaded = False
                        if loaded:
                            if (
                                self.checkpoints.newest_verified_state_sha256(
                                    rom_hash=self.rom_hash, core=self.core
                                )
                                != state_sha
                            ):
                                self._rotate_checkpoint_nonfatal(
                                    seq=row["seq"],
                                    frames=row["frames"],
                                    game_id=self.game_id,
                                    rom_hash=row["rom_hash"],
                                    core=row["core"],
                                    state_bytes=state_bytes,
                                    png_bytes=png_bytes,
                                )
                        else:
                            self._recover_from_checkpoints(
                                row, reason="sealed_current_load_failed"
                            )
                            recovered_on_boot = True
                    else:
                        is_ahead = (int(row["seq"]), int(row["frames"])) > (
                            int(seal["seq"]),
                            int(seal["frames"]),
                        )
                        loaded = False
                        if is_ahead and png_ok:
                            try:
                                self.pyboy.load_state(io.BytesIO(state_bytes))
                                loaded = True
                            except Exception:
                                loaded = False
                        if is_ahead and loaded:
                            # Case 3 — Ahead of stale seal (e.g. rollback to v0.1 then re-land v0.2): quarantine & fail closed.
                            raise CheckpointSealMismatchError(
                                f"current row (seq={row['seq']}, frames={row['frames']}) is ahead of "
                                f"current_integrity seal (seq={seal['seq']}, frames={seal['frames']}); "
                                f"verify PRAGMA quick_check and run `python -m arcade.checkpoints reseal --state-dir {state_dir}` "
                                f"or `python -m arcade.checkpoints restore-latest --state-dir {state_dir}` while stopped."
                            )
                        # Case 4 — Genuine corruption: unchanged/regressed (seq, frames) hash mismatch or unloadable state.
                        self._recover_from_checkpoints(
                            row, reason="current_integrity_mismatch"
                        )
                        recovered_on_boot = True
            else:
                self.pyboy.tick(120, True)
                state, png = self.snapshot()
                now = time.time()
                with self.db:
                    self.db.execute(
                        "INSERT INTO current VALUES(1,0,120,?,?,?,?,?)",
                        (self.rom_hash, self.core, state, png, now),
                    )
                    self._write_integrity(
                        seq=0,
                        frames=120,
                        game_id=self.game_id,
                        rom_hash=self.rom_hash,
                        state_bytes=state,
                        png_bytes=png,
                        updated=now,
                    )
                self._rotate_checkpoint_nonfatal(
                    seq=0,
                    frames=120,
                    game_id=self.game_id,
                    rom_hash=self.rom_hash,
                    core=self.core,
                    state_bytes=state,
                    png_bytes=png,
                )
            if self.journal.event_count() == 0:
                cur_row = self.db.execute("SELECT seq,frames,png FROM current").fetchone()
                loc_row = self.db.execute("SELECT location FROM world").fetchone()
                loc = loc_row[0] if loc_row else "cabinet"
                with self.db:
                    self.journal.append(
                        kind="baseline",
                        seq=cur_row["seq"],
                        game_id=self.game_id,
                        game_frame=cur_row["frames"],
                        payload={
                            "location": loc,
                            "reason": "v0.1_upgrade" if existed_before else "fresh_boot",
                        },
                        png=cur_row["png"],
                        location=loc,
                    )
            # A new server invalidates any old process's control lease. State is preserved.
            with self.db:
                self.db.execute(
                    "UPDATE control SET epoch=epoch+1,owner=NULL,expires=0,paused=1"
                )
            current = self.db.execute("SELECT seq,frames,png FROM current").fetchone()
            self.live.publish(
                current["png"],
                seq=current["seq"],
                game_frame=current["frames"],
                phase="recovered" if recovered_on_boot else "committed",
            )
        except BaseException:
            self.close()
            raise
        if continuous:
            self.clock_thread = threading.Thread(
                target=self._clock_loop, name="emulator-clock", daemon=True
            )
            self.clock_thread.start()

    def _write_integrity(
        self,
        *,
        seq: int,
        frames: int,
        game_id: str | None,
        rom_hash: str,
        state_bytes: bytes,
        png_bytes: bytes,
        updated: float,
    ) -> None:
        state_sha = hashlib.sha256(state_bytes).hexdigest()
        png_sha = hashlib.sha256(png_bytes).hexdigest()
        self.db.execute(
            "INSERT INTO current_integrity VALUES(1,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET seq=excluded.seq,frames=excluded.frames,"
            "game_id=excluded.game_id,rom_hash=excluded.rom_hash,core=excluded.core,"
            "state_sha256=excluded.state_sha256,png_sha256=excluded.png_sha256,updated=excluded.updated",
            (
                int(seq),
                int(frames),
                game_id,
                str(rom_hash),
                self.core,
                state_sha,
                png_sha,
                float(updated),
            ),
        )

    def _rotate_checkpoint_nonfatal(
        self,
        *,
        seq: int,
        frames: int,
        game_id: str | None,
        rom_hash: str,
        core: str,
        state_bytes: bytes,
        png_bytes: bytes,
    ) -> None:
        try:
            self.checkpoints.rotate(
                seq=seq,
                frames=frames,
                game_id=game_id,
                rom_hash=rom_hash,
                core=core,
                state_bytes=state_bytes,
                png_bytes=png_bytes,
            )
            self.checkpoint_degraded = False
        except Exception as exc:
            self.checkpoint_degraded = True
            print(
                json.dumps(
                    {
                        "event": "checkpoint_rotation_degraded",
                        "resident_id": self.resident_id,
                        "seq": int(seq),
                        "error_type": type(exc).__name__,
                        "error": str(exc)[:200],
                    },
                    sort_keys=True,
                ),
                file=sys.stderr,
            )

    def _recover_from_checkpoints(self, bad_row, *, reason: str) -> RecoveryReport:
        q_state, q_meta = self.checkpoints.quarantine_current(bad_row, reason=reason)
        for slot, source_name, state_bytes, png_bytes in self.checkpoints.iter_verified_slots(
            rom_hash=self.rom_hash, core=self.core
        ):
            try:
                self.pyboy.load_state(io.BytesIO(state_bytes))
            except Exception:
                continue
            now = time.time()
            loc_row = self.db.execute("SELECT location FROM world").fetchone()
            loc = loc_row[0] if loc_row else "cabinet"
            with self.db:
                self.db.execute(
                    "UPDATE current SET seq=?,frames=?,rom_hash=?,core=?,state=?,png=?,updated=? WHERE id=1",
                    (
                        slot.seq,
                        slot.frames,
                        slot.rom_hash,
                        slot.core,
                        state_bytes,
                        png_bytes,
                        now,
                    ),
                )
                self._write_integrity(
                    seq=slot.seq,
                    frames=slot.frames,
                    game_id=slot.game_id or self.game_id,
                    rom_hash=slot.rom_hash,
                    state_bytes=state_bytes,
                    png_bytes=png_bytes,
                    updated=now,
                )
                if self.journal.event_count() == 0:
                    self.journal.append(
                        kind="baseline",
                        seq=slot.seq,
                        game_id=slot.game_id or self.game_id,
                        game_frame=slot.frames,
                        payload={"location": loc, "reason": "recovery_baseline"},
                        png=png_bytes,
                        at=now,
                        location=loc,
                    )
                self.journal.append(
                    kind="checkpoint_recovered",
                    seq=slot.seq,
                    game_id=slot.game_id or self.game_id,
                    game_frame=slot.frames,
                    payload={
                        "generation": slot.generation,
                        "source": source_name,
                        "reason": reason,
                    },
                    png=png_bytes,
                    at=now,
                    location=loc,
                )
            return RecoveryReport(
                resident_id=self.resident_id,
                generation=slot.generation,
                seq=slot.seq,
                frames=slot.frames,
                game_id=slot.game_id or self.game_id,
                manifest_source=source_name,
                quarantine_state_path=str(q_state),
                quarantine_meta_path=str(q_meta),
                reason=reason,
            )
        raise CheckpointCorruptionError(
            f"current save state failed integrity check ({reason}) and no verified checkpoint matched ROM/core."
        )

    def verify_checkpoints(self) -> VerificationReport:
        with self.lock:
            return self.checkpoints.verify()

    def reseal_current(self) -> dict:
        with self.lock:
            row = self.db.execute("SELECT * FROM current WHERE id=1").fetchone()
            if row is None:
                raise CheckpointCorruptionError("current row missing")
            state_bytes = bytes(row["state"])
            png_bytes = bytes(row["png"])
            if not png_bytes.startswith(PNG_MAGIC):
                raise CheckpointCorruptionError("current.png fails PNG magic check")
            now = time.time()
            with self.db:
                self._write_integrity(
                    seq=row["seq"],
                    frames=row["frames"],
                    game_id=self.game_id,
                    rom_hash=row["rom_hash"],
                    state_bytes=state_bytes,
                    png_bytes=png_bytes,
                    updated=now,
                )
            state_sha = hashlib.sha256(state_bytes).hexdigest()
            if (
                self.checkpoints.newest_verified_state_sha256(
                    rom_hash=self.rom_hash, core=self.core
                )
                != state_sha
            ):
                self._rotate_checkpoint_nonfatal(
                    seq=row["seq"],
                    frames=row["frames"],
                    game_id=self.game_id,
                    rom_hash=row["rom_hash"],
                    core=row["core"],
                    state_bytes=state_bytes,
                    png_bytes=png_bytes,
                )
            return {
                "ok": True,
                "resident_id": self.resident_id,
                "seq": int(row["seq"]),
                "frames": int(row["frames"]),
                "state_sha256": state_sha,
            }

    def restore_latest_checkpoint(self) -> RecoveryReport:
        with self.lock:
            row = self.db.execute("SELECT * FROM current WHERE id=1").fetchone()
            if row is None:
                raise CheckpointCorruptionError("current row missing")
            report = self._recover_from_checkpoints(row, reason="explicit_restore_latest")
            current = self.db.execute("SELECT seq,frames,png FROM current").fetchone()
            self.live.publish(
                current["png"],
                seq=current["seq"],
                game_frame=current["frames"],
                phase="recovered",
            )
            return report

    def _clock_loop(self):
        # The same lock serializes game input, idle ticks, switching and checkpoints.
        # Never catch up a backlog after a long model command or system sleep.
        next_tick = time.monotonic() + 4 / 60
        while not self.clock_stop.wait(max(0, next_tick - time.monotonic())):
            next_tick = time.monotonic() + 4 / 60
            with self.lock:
                control = self.db.execute("SELECT * FROM control").fetchone()
                if (
                    control["paused"]
                    or not control["owner"]
                    or control["expires"] <= time.time()
                ):
                    continue
                if (
                    self.db.execute("SELECT location FROM world").fetchone()[0]
                    != "cabinet"
                ):
                    continue
                before = self.db.execute("SELECT * FROM current").fetchone()
                try:
                    self.pyboy.tick(4, True)
                    saved, png = self.snapshot()
                    now = time.time()
                    new_frames = before["frames"] + 4
                    with self.db:
                        self.db.execute(
                            "UPDATE current SET frames=?,state=?,png=?,updated=?",
                            (new_frames, saved, png, now),
                        )
                        self._write_integrity(
                            seq=before["seq"],
                            frames=new_frames,
                            game_id=self.game_id,
                            rom_hash=self.rom_hash,
                            state_bytes=saved,
                            png_bytes=png,
                            updated=now,
                        )
                    self.live.publish(
                        png,
                        seq=before["seq"],
                        phase="running",
                        game_frame=new_frames,
                    )
                except BaseException:
                    self.pyboy.load_state(io.BytesIO(before["state"]))
                    self.pause()
                    self.live.publish(
                        before["png"],
                        seq=before["seq"],
                        phase="recovered",
                        game_frame=before["frames"],
                    )
                    return

    def snapshot(self):
        save, frame = io.BytesIO(), io.BytesIO()
        self.pyboy.save_state(save)
        self.pyboy.screen.image.save(frame, format="PNG")
        return save.getvalue(), frame.getvalue()

    def state(self):
        with self.lock:
            row = self.db.execute(
                "SELECT seq,frames,rom_hash,core,updated FROM current"
            ).fetchone()
            c = self.db.execute("SELECT * FROM control").fetchone()
            m = self.db.execute(
                "SELECT value FROM meta WHERE key='resident_status'"
            ).fetchone()
            last_action = self.db.execute(
                "SELECT seq,buttons,frames,at FROM actions ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            last_choice = self.db.execute(
                "SELECT receipt FROM game_choices ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            if last_action and last_choice and json.loads(last_choice[0])["seq"] >= last_action["seq"]:
                last_action = None
            location = self.db.execute("SELECT location FROM world").fetchone()[0]
            return {
                **dict(row),
                "game_id": self.game_id,
                "clock_mode": "continuous" if self.continuous else "decision-paced",
                "world": {
                    "location": location,
                    "destinations": ["cabinet", "lounge", "noticeboard"],
                    "events": [
                        dict(r)
                        for r in self.db.execute(
                            "SELECT * FROM world_events ORDER BY id DESC LIMIT 6"
                        )
                    ],
                },
                "last_action": {
                    **dict(last_action),
                    "buttons": json.loads(last_action["buttons"]),
                }
                if last_action
                else None,
                "paused": bool(c["paused"]),
                "controller_active": bool(c["owner"] and c["expires"] > time.time()),
                "resident": json.loads(m[0])
                if m
                else {"activity": "offline", "model": None},
                "messages": [
                    dict(r)
                    for r in self.db.execute(
                        "SELECT m.id,m.speaker,m.text,m.at,m.kind,i.status AS delivery FROM messages m LEFT JOIN inbox i ON i.message_id=m.id ORDER BY m.id DESC LIMIT 30"
                    )
                ][::-1],
            }

    def frame(self):
        with self.lock:
            row = self.db.execute("SELECT seq,png FROM current").fetchone()
            return row["seq"], row["png"]

    def claim(self, owner):
        with self.lock, self.db:
            c = self.db.execute("SELECT * FROM control").fetchone()
            if c["owner"] and c["expires"] > time.time() and c["owner"] != owner:
                raise Conflict("Resident already has a controller.")
            epoch = c["epoch"] + 1
            self.db.execute(
                "UPDATE control SET epoch=?,owner=?,expires=?,paused=0",
                (epoch, owner, time.time() + 90),
            )
            return {"epoch": epoch, "seq": self.state()["seq"]}

    def check(self, owner, epoch):
        c = self.db.execute("SELECT * FROM control").fetchone()
        if (
            c["owner"] != owner
            or c["epoch"] != epoch
            or c["expires"] < time.time()
            or c["paused"]
        ):
            raise Conflict("Control lease is paused, expired or superseded.")

    def heartbeat(self, owner, epoch):
        with self.lock, self.db:
            self.check(owner, epoch)
            self.db.execute("UPDATE control SET expires=?", (time.time() + 90,))

    def pause(self):
        with self.lock, self.db:
            self.db.execute(
                "UPDATE control SET paused=1,owner=NULL,expires=0,epoch=epoch+1"
            )

    def move(self, owner, epoch, destination):
        if destination not in ("cabinet", "lounge", "noticeboard"):
            raise ValueError("Unknown room destination.")
        with self.lock, self.db:
            self.check(owner, epoch)
            current = self.db.execute("SELECT location FROM world").fetchone()[0]
            if current == destination:
                return {"location": current, "changed": False}
            if self.db.execute("SELECT remaining FROM budget").fetchone()[0] <= 0:
                raise Conflict("Turn action budget exhausted.")
            self.db.execute("UPDATE world SET location=?", (destination,))
            self.db.execute("UPDATE budget SET remaining=remaining-1")
            self.db.execute(
                "INSERT INTO world_events(destination,at) VALUES(?,?)",
                (destination, time.time()),
            )
            self.db.execute(
                "DELETE FROM world_events WHERE id <= (SELECT MAX(id)-500 FROM world_events)"
            )
            cur = self.db.execute("SELECT seq,frames FROM current").fetchone()
            self.journal.append(
                kind="room_move",
                seq=cur["seq"],
                game_id=self.game_id,
                game_frame=cur["frames"],
                payload={"from_location": current, "to_location": destination},
                location=destination,
            )
            return {"location": destination, "changed": True}

    def begin_turn(self, owner, epoch, actions):
        if not 1 <= actions <= 6:
            raise ValueError("Turn budget must be 1–6 actions.")
        with self.lock, self.db:
            self.check(owner, epoch)
            self.db.execute("UPDATE budget SET remaining=?", (actions,))
            cur = self.db.execute("SELECT seq,frames FROM current").fetchone()
            loc = self.db.execute("SELECT location FROM world").fetchone()[0]
            self.journal.append(
                kind="turn_begin",
                seq=cur["seq"],
                game_id=self.game_id,
                game_frame=cur["frames"],
                payload={"actions": actions, "epoch": epoch},
                location=loc,
            )

    def act_sequence(self, owner, epoch, plan_id, expected_seq, steps):
        if not 1 <= len(steps) <= 6 or sum(s["frames"] for s in steps) > 360:
            raise ValueError("Plan requires 1–6 steps and at most 360 frames")
        for step in steps:
            self.validate_input(step["buttons"], step["frames"])
        digest = hashlib.sha256(
            json.dumps(
                [expected_seq, steps], sort_keys=True, separators=(",", ":")
            ).encode()
        ).hexdigest()
        with self.lock, self.db:
            self.check(owner, epoch)
            existing = self.db.execute(
                "SELECT payload_hash FROM input_plans WHERE plan_id=?", (plan_id,)
            ).fetchone()
            if existing and existing[0] != digest:
                raise Conflict("Input plan ID reused with different steps")
            missing = sum(
                not self.db.execute(
                    "SELECT 1 FROM actions WHERE action_id=?", (f"plan:{plan_id}:{i}",)
                ).fetchone()
                for i in range(len(steps))
            )
            if missing > self.db.execute("SELECT remaining FROM budget").fetchone()[0]:
                raise Conflict("Plan exceeds remaining turn action budget")
            self.db.execute(
                "INSERT OR IGNORE INTO input_plans VALUES(?,?,?)",
                (plan_id, digest, time.time()),
            )
        receipts = []
        for i, step in enumerate(steps):
            try:
                receipt = self.act(
                    owner=owner,
                    epoch=epoch,
                    action_id=f"plan:{plan_id}:{i}",
                    expected_seq=expected_seq + i,
                    **step,
                )
                receipts.append(receipt)
            except (Conflict, ValueError) as error:
                return {
                    "plan_id": plan_id,
                    "completed_steps": len(receipts),
                    "interrupted": True,
                    "reason": str(error),
                    "receipts": receipts,
                }
        return {
            "plan_id": plan_id,
            "completed_steps": len(receipts),
            "interrupted": False,
            "receipts": receipts,
        }

    @staticmethod
    def validate_input(buttons, frames):
        if (
            not 1 <= frames <= 120
            or len(buttons) > 4
            or len(set(buttons)) != len(buttons)
            or not set(buttons) <= BUTTONS
        ):
            raise ValueError("Invalid bounded game action")
        if {"up", "down"} <= set(buttons) or {"left", "right"} <= set(buttons):
            raise ValueError("Opposite directions cannot be held together")

    def act(self, *, owner, epoch, action_id, expected_seq, buttons, frames):
        self.validate_input(buttons, frames)
        payload = hashlib.sha256(
            json.dumps(
                [expected_seq, sorted(buttons), frames], separators=(",", ":")
            ).encode()
        ).hexdigest()
        with self.lock:
            self.check(owner, epoch)
            if self.db.execute("SELECT location FROM world").fetchone()[0] != "cabinet":
                raise Conflict("Return to your cabinet before pressing game buttons.")
            duplicate = self.db.execute(
                "SELECT * FROM actions WHERE action_id=?", (action_id,)
            ).fetchone()
            if duplicate:
                if duplicate["payload_hash"] != payload:
                    raise Conflict("Action ID was reused for different inputs.")
                return {
                    "seq": duplicate["seq"],
                    "duplicate": True,
                    "action_id": action_id,
                }
            if self.db.execute("SELECT remaining FROM budget").fetchone()[0] <= 0:
                raise Conflict("Turn action budget exhausted; finish this turn.")
            before = self.db.execute("SELECT * FROM current").fetchone()
            if before["seq"] != expected_seq:
                raise Conflict("Frame changed; observe before acting.")
            try:
                for button in buttons:
                    self.pyboy.button_press(button)
                captured = []
                started = time.monotonic()
                elapsed = 0
                # Actual intermediate frames, bounded to 30 samples plus final release.
                while elapsed < frames:
                    step = min(4, frames - elapsed)
                    self.pyboy.tick(step, True)
                    elapsed += step
                    buffer = io.BytesIO()
                    self.pyboy.screen.image.save(buffer, format="PNG")
                    if self.realtime:
                        time.sleep(max(0, started + elapsed / 60 - time.monotonic()))
                    self.live.publish(
                        buffer.getvalue(),
                        seq=before["seq"] + 1,
                        phase="running",
                        game_frame=before["frames"] + elapsed,
                    )
                    captured.append(
                        {
                            "at_frame": elapsed,
                            "png": base64.b64encode(buffer.getvalue()).decode(),
                        }
                    )
                for button in buttons:
                    self.pyboy.button_release(button)
                # Process release events before checkpointing: no held inputs on recovery.
                self.pyboy.tick(1, True)
                saved, png = self.snapshot()
                seq = before["seq"] + 1
                captured.append(
                    {"at_frame": frames + 1, "png": base64.b64encode(png).decode()}
                )
                clip = json.dumps(
                    {
                        "seq": seq,
                        "fps": 60,
                        "duration_frames": frames + 1,
                        "frames": captured,
                    }
                )
                new_frames = before["frames"] + frames + 1
                now = time.time()
                with self.db:
                    self.db.execute(
                        "UPDATE current SET seq=?,frames=?,state=?,png=?,updated=?",
                        (seq, new_frames, saved, png, now),
                    )
                    self._write_integrity(
                        seq=seq,
                        frames=new_frames,
                        game_id=self.game_id,
                        rom_hash=self.rom_hash,
                        state_bytes=saved,
                        png_bytes=png,
                        updated=now,
                    )
                    self.db.execute(
                        "INSERT INTO clips VALUES(1,?,?) ON CONFLICT(id) DO UPDATE SET seq=excluded.seq,data=excluded.data",
                        (seq, clip),
                    )
                    self.db.execute("UPDATE budget SET remaining=remaining-1")
                    self.db.execute(
                        "INSERT INTO actions VALUES(?,?,?,?,?,?)",
                        (
                            action_id,
                            payload,
                            seq,
                            json.dumps(buttons),
                            frames,
                            now,
                        ),
                    )
                    self.journal.append(
                        kind="action_commit",
                        seq=seq,
                        game_id=self.game_id,
                        game_frame=new_frames,
                        payload={
                            "action_id": action_id,
                            "buttons": list(buttons),
                            "frames": frames,
                            "advanced_frames": frames + 1,
                        },
                        png=png,
                        at=now,
                        location="cabinet",
                    )
                self.live.publish(
                    png,
                    seq=seq,
                    phase="committed",
                    game_frame=new_frames,
                )
            except BaseException:
                self.db.rollback()
                self.pyboy.load_state(io.BytesIO(before["state"]))
                self.live.publish(
                    before["png"],
                    seq=before["seq"],
                    phase="recovered",
                    game_frame=before["frames"],
                )
                raise
            # Non-fatal checkpoint rotation runs strictly outside rollback try/except while holding self.lock.
            self._rotate_checkpoint_nonfatal(
                seq=seq,
                frames=new_frames,
                game_id=self.game_id,
                rom_hash=self.rom_hash,
                core=self.core,
                state_bytes=saved,
                png_bytes=png,
            )
            return {
                "seq": seq,
                "duplicate": False,
                "action_id": action_id,
                "advanced_frames": frames + 1,
            }

    def choose_game(self, owner, epoch, request_id, game_id):
        if game_id not in self.games:
            raise ValueError("Game is not installed")
        with self.lock:
            self.check(owner, epoch)
            prior = self.db.execute(
                "SELECT * FROM game_choices WHERE request_id=?", (request_id,)
            ).fetchone()
            if prior:
                if prior["game_id"] != game_id:
                    raise Conflict("Choice ID reused for another game")
                return json.loads(prior["receipt"])
            if self.db.execute("SELECT remaining FROM budget").fetchone()[0] <= 0:
                raise Conflict("Turn action budget exhausted")
            if game_id == self.game_id:
                self.move(owner, epoch, "cabinet")
                return {
                    "game_id": game_id,
                    "seq": self.state()["seq"],
                    "changed": False,
                }
            game = self.games[game_id]
            data = Path(game["path"]).read_bytes()
            if hashlib.sha256(data).hexdigest() != game["sha256"]:
                raise Conflict("Game binary changed")
            replacement = PyBoy(io.BytesIO(data), window="null", sound_emulated=False)
            old = self.pyboy
            old_id, old_hash = self.game_id, self.rom_hash
            try:
                parked = self.db.execute(
                    "SELECT * FROM game_saves WHERE game_id=?", (game_id,)
                ).fetchone()
                if parked:
                    if (
                        parked["rom_hash"] != game["sha256"]
                        or parked["core"] != self.core
                    ):
                        raise Conflict("Parked save version mismatch")
                    replacement.load_state(io.BytesIO(parked["state"]))
                    frames = parked["frames"]
                else:
                    replacement.tick(120, True)
                    frames = 120
                before = self.db.execute("SELECT * FROM current").fetchone()
                self.pyboy = replacement
                saved, png = self.snapshot()
                seq = before["seq"] + 1
                receipt = {
                    "game_id": game_id,
                    "seq": seq,
                    "changed": True,
                    "resumed_save": bool(parked),
                }
                now = time.time()
                with self.db:
                    self.db.execute(
                        "INSERT INTO game_saves VALUES(?,?,?,?,?,?) ON CONFLICT(game_id) DO UPDATE SET rom_hash=excluded.rom_hash,core=excluded.core,frames=excluded.frames,state=excluded.state,png=excluded.png",
                        (
                            old_id,
                            old_hash,
                            self.core,
                            before["frames"],
                            before["state"],
                            before["png"],
                        ),
                    )
                    self.db.execute(
                        "UPDATE current SET seq=?,frames=?,rom_hash=?,state=?,png=?,updated=?",
                        (seq, frames, game["sha256"], saved, png, now),
                    )
                    self._write_integrity(
                        seq=seq,
                        frames=frames,
                        game_id=game_id,
                        rom_hash=game["sha256"],
                        state_bytes=saved,
                        png_bytes=png,
                        updated=now,
                    )
                    self.db.execute(
                        "INSERT INTO meta VALUES('active_game',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (game_id,),
                    )
                    self.db.execute("UPDATE world SET location='cabinet'")
                    self.db.execute("UPDATE budget SET remaining=remaining-1")
                    self.db.execute("DELETE FROM clips")
                    self.db.execute(
                        "INSERT INTO game_choices VALUES(?,?,?)",
                        (request_id, game_id, json.dumps(receipt)),
                    )
                    self.journal.append(
                        kind="game_switch",
                        seq=seq,
                        game_id=game_id,
                        game_frame=frames,
                        payload={
                            "from_game_id": old_id,
                            "to_game_id": game_id,
                            "resumed_save": bool(parked),
                            "request_id_sha256": hashlib.sha256(
                                str(request_id).encode("utf-8")
                            ).hexdigest(),
                        },
                        png=png,
                        at=now,
                        location="cabinet",
                    )
                self.game_id, self.rom_hash = game_id, game["sha256"]
                self.live.game_id = game_id
                self.live.publish(png, seq=seq, phase="committed", game_frame=frames)
            except BaseException:
                self.pyboy = old
                replacement.stop(save=False)
                raise
            old.stop(save=False)
            # Non-fatal checkpoint rotation runs strictly outside rollback try/except while holding self.lock.
            self._rotate_checkpoint_nonfatal(
                seq=seq,
                frames=frames,
                game_id=self.game_id,
                rom_hash=self.rom_hash,
                core=self.core,
                state_bytes=saved,
                png_bytes=png,
            )
            return receipt

    def say(self, speaker, text, kind):
        with self.lock, self.db:
            now = time.time()
            cur = self.db.execute(
                "INSERT INTO messages(speaker,text,at,kind) VALUES(?,?,?,?)",
                (speaker, text, now, kind),
            )
            # Bound local transcript, including agent speech.
            self.inbox.prune()
            state_row = self.db.execute("SELECT seq,frames FROM current").fetchone()
            loc = self.db.execute("SELECT location FROM world").fetchone()[0]
            self.journal.append_message(
                kind="agent_speech",
                seq=state_row["seq"],
                game_id=self.game_id,
                game_frame=state_row["frames"],
                message_id=cur.lastrowid,
                reply_id=None,
                speaker=speaker,
                text=text,
                request_id=None,
                at=now,
                location=loc,
            )
            return {"id": cur.lastrowid, "status": "recorded"}

    def clip(self):
        with self.lock:
            row = self.db.execute("SELECT data FROM clips WHERE id=1").fetchone()
            return json.loads(row[0]) if row else None

    def receive_message(self, request_id, text, client):
        with self.lock, self.db:
            receipt = self.inbox.receive(request_id, text, client)
            if not receipt.get("duplicate"):
                state_row = self.db.execute("SELECT seq,frames FROM current").fetchone()
                loc = self.db.execute("SELECT location FROM world").fetchone()[0]
                self.journal.append_message(
                    kind="visitor_message",
                    seq=state_row["seq"],
                    game_id=self.game_id,
                    game_frame=state_row["frames"],
                    message_id=receipt["id"],
                    reply_id=None,
                    speaker="Visitor",
                    text=text,
                    request_id=request_id,
                    location=loc,
                )
            return receipt

    def pending_messages(self, owner, epoch):
        with self.lock:
            self.check(owner, epoch)
            return {
                **self.inbox.pending(),
                "actions_remaining": self.db.execute(
                    "SELECT remaining FROM budget"
                ).fetchone()[0],
            }

    def resolve_message(self, owner, epoch, message_id, text=None):
        with self.lock, self.db:
            self.check(owner, epoch)
            receipt = self.inbox.resolve(message_id, text)
            if not receipt.get("duplicate"):
                state_row = self.db.execute("SELECT seq,frames FROM current").fetchone()
                loc = self.db.execute("SELECT location FROM world").fetchone()[0]
                if text is not None:
                    self.journal.append_message(
                        kind="agent_reply",
                        seq=state_row["seq"],
                        game_id=self.game_id,
                        game_frame=state_row["frames"],
                        message_id=message_id,
                        reply_id=receipt["reply_id"],
                        speaker=self.resident_name,
                        text=text,
                        request_id=None,
                        location=loc,
                    )
                else:
                    self.journal.append(
                        kind="agent_dismiss",
                        seq=state_row["seq"],
                        game_id=self.game_id,
                        game_frame=state_row["frames"],
                        payload={"message_id": int(message_id), "reply_id": None},
                        location=loc,
                    )
                    self.journal.prune_text()
            return receipt

    def set_status(self, data):
        with self.lock, self.db:
            self.db.execute(
                "INSERT INTO meta VALUES('resident_status',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps(data),),
            )

    def close(self):
        self.clock_stop.set()
        if self.clock_thread and self.clock_thread is not threading.current_thread():
            self.clock_thread.join(5)
        with contextlib.suppress(Exception):
            self.pyboy.stop(save=False)
        with contextlib.suppress(Exception):
            self.db.close()
        with contextlib.suppress(Exception):
            fcntl.flock(self.guard, fcntl.LOCK_UN)
            self.guard.close()
