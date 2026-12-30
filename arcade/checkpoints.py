"""SHA-256 checkpoint manifest verifier, atomic save-slot ring, and offline recovery CLI."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import sqlite3
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence

from .engine_errors import Conflict
from .journal import SessionJournal

MANIFEST_SCHEMA_VERSION = 1
DEFAULT_MAX_SLOTS = 5
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
SLOT_FILE_RE = re.compile(r"^slot-[0-9]{6}\.(state|png)$")
TEMP_PREFIX = "."
TEMP_MARKER = ".tmp."


class CheckpointCorruptionError(Exception):
    """Raised when current save state is corrupt and no verified checkpoint can be restored."""


class CheckpointSealMismatchError(Exception):
    """Raised when current save state is ahead of a stale current_integrity seal."""


@dataclass(frozen=True)
class SlotRecord:
    generation: int
    seq: int
    frames: int
    game_id: str | None
    rom_hash: str
    core: str
    state_file: str
    state_bytes: int
    state_sha256: str
    png_file: str
    png_bytes: int
    png_sha256: str
    created_at: float


@dataclass(frozen=True)
class VerificationReport:
    ok: bool
    resident_id: str
    manifest_source: str | None
    active_generation: int
    valid_slots: int
    total_slots: int
    errors: tuple[str, ...]


@dataclass(frozen=True)
class RecoveryReport:
    resident_id: str
    generation: int
    seq: int
    frames: int
    game_id: str | None
    manifest_source: str
    quarantine_state_path: str | None
    quarantine_meta_path: str | None
    reason: str


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _is_hex64(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in "0123456789abcdef" for ch in value)
    )


def _fsync_dir(directory: Path) -> None:
    dir_fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def write_atomic(dest: Path | str, data: bytes, *, mode: int = 0o600) -> Path:
    """Write bytes atomically with mode 0o600, file fsync, os.replace, and directory fsync."""
    dest_path = Path(dest)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest_path.parent / (
        f".{dest_path.name}{TEMP_MARKER}{os.getpid()}.{secrets.token_hex(6)}"
    )
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, dest_path)
        _fsync_dir(dest_path.parent)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    return dest_path


def _parse_max_slots(max_slots: int | None) -> int:
    raw = (
        os.environ.get("ARCADE_MAX_CHECKPOINTS", str(DEFAULT_MAX_SLOTS))
        if max_slots is None
        else max_slots
    )
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("ARCADE_MAX_CHECKPOINTS must be an integer >= 1") from exc
    if val < 1:
        raise ValueError(f"ARCADE_MAX_CHECKPOINTS must be >= 1, got {val}")
    return val


class CheckpointStore:
    """Manages an atomic, SHA-256-sealed ring of PyBoy save-state + PNG checkpoints."""

    def __init__(
        self,
        directory: Path | str,
        *,
        resident_id: str,
        max_slots: int | None = None,
    ):
        self.dir = Path(directory)
        self.resident_id = str(resident_id).strip().lower()
        if not self.resident_id:
            raise ValueError("resident_id must be non-empty")
        self.max_slots = _parse_max_slots(max_slots)
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.dir, 0o700)

    @property
    def manifest_path(self) -> Path:
        return self.dir / "manifest.json"

    @property
    def prev_manifest_path(self) -> Path:
        return self.dir / "manifest.prev.json"

    def _safe_slot_path(self, filename: str, expected_ext: str) -> Path:
        if not isinstance(filename, str) or not SLOT_FILE_RE.match(filename):
            raise ValueError(f"Invalid checkpoint filename: {filename!r}")
        if not filename.endswith("." + expected_ext):
            raise ValueError(f"Unexpected extension for checkpoint file: {filename!r}")
        candidate = self.dir / filename
        if candidate.is_symlink():
            raise ValueError(f"Symlink not permitted in checkpoints: {filename!r}")
        resolved_dir = self.dir.resolve()
        resolved_file = candidate.resolve()
        if resolved_file.parent != resolved_dir:
            raise ValueError(f"Checkpoint path escapes directory: {filename!r}")
        return candidate

    def _parse_manifest_file(self, path: Path) -> tuple[dict[str, Any] | None, list[str]]:
        if not path.is_file():
            return None, [f"{path.name} does not exist"]
        try:
            raw = path.read_text("utf-8")
            doc = json.loads(raw)
        except Exception as exc:
            return None, [f"{path.name}: malformed JSON ({exc})"]
        if not isinstance(doc, dict):
            return None, [f"{path.name}: root is not an object"]
        expected_hash = doc.get("manifest_sha256")
        if not _is_hex64(expected_hash):
            return None, [f"{path.name}: missing or invalid manifest_sha256"]
        body = {k: v for k, v in doc.items() if k != "manifest_sha256"}
        recomputed = hashlib.sha256(_canonical_json(body).encode("utf-8")).hexdigest()
        if recomputed != expected_hash:
            return None, [f"{path.name}: manifest_sha256 mismatch"]
        if body.get("schema_version") != MANIFEST_SCHEMA_VERSION:
            return None, [f"{path.name}: unsupported schema_version {body.get('schema_version')!r}"]
        if not isinstance(body.get("active_generation"), int) or body["active_generation"] < 0:
            return None, [f"{path.name}: invalid active_generation"]
        slots = body.get("slots")
        if not isinstance(slots, list):
            return None, [f"{path.name}: slots must be a list"]
        return body, []

    def _validate_slot_entry(
        self, entry: Any
    ) -> tuple[SlotRecord | None, bytes | None, bytes | None, list[str]]:
        if not isinstance(entry, dict):
            return None, None, None, ["Slot entry is not an object"]
        try:
            rec = SlotRecord(
                generation=int(entry["generation"]),
                seq=int(entry["seq"]),
                frames=int(entry["frames"]),
                game_id=entry.get("game_id"),
                rom_hash=str(entry["rom_hash"]),
                core=str(entry["core"]),
                state_file=str(entry["state_file"]),
                state_bytes=int(entry["state_bytes"]),
                state_sha256=str(entry["state_sha256"]),
                png_file=str(entry["png_file"]),
                png_bytes=int(entry["png_bytes"]),
                png_sha256=str(entry["png_sha256"]),
                created_at=round(float(entry["created_at"]), 6),
            )
        except Exception as exc:
            return None, None, None, [f"Malformed slot metadata: {exc}"]

        if rec.generation < 1 or rec.seq < 0 or rec.frames < 0:
            return None, None, None, [f"Slot {rec.generation}: invalid counters"]
        if not _is_hex64(rec.state_sha256) or not _is_hex64(rec.png_sha256):
            return None, None, None, [f"Slot {rec.generation}: invalid SHA-256 metadata"]

        try:
            state_path = self._safe_slot_path(rec.state_file, "state")
            png_path = self._safe_slot_path(rec.png_file, "png")
        except ValueError as exc:
            return None, None, None, [str(exc)]

        if not state_path.is_file():
            return None, None, None, [f"Missing state file: {rec.state_file}"]
        if not png_path.is_file():
            return None, None, None, [f"Missing PNG file: {rec.png_file}"]

        state_data = state_path.read_bytes()
        png_data = png_path.read_bytes()
        if len(state_data) != rec.state_bytes:
            return None, None, None, [f"Slot {rec.generation}: state size mismatch"]
        if hashlib.sha256(state_data).hexdigest() != rec.state_sha256:
            return None, None, None, [f"Slot {rec.generation}: state SHA-256 mismatch"]
        if len(png_data) != rec.png_bytes:
            return None, None, None, [f"Slot {rec.generation}: PNG size mismatch"]
        if not png_data.startswith(PNG_MAGIC):
            return None, None, None, [f"Slot {rec.generation}: invalid PNG magic"]
        if hashlib.sha256(png_data).hexdigest() != rec.png_sha256:
            return None, None, None, [f"Slot {rec.generation}: PNG SHA-256 mismatch"]

        return rec, state_data, png_data, []

    def _load_latest_manifest_body(self) -> tuple[dict[str, Any] | None, str | None]:
        for path in (self.manifest_path, self.prev_manifest_path):
            body, errs = self._parse_manifest_file(path)
            if body is not None and not errs:
                return body, path.name
        return None, None

    def rotate(
        self,
        *,
        seq: int,
        frames: int,
        game_id: str | None,
        rom_hash: str,
        core: str,
        state_bytes: bytes,
        png_bytes: bytes,
        created_at: float | None = None,
    ) -> SlotRecord:
        """Atomically persist a new checkpoint slot and rotate manifest.json."""
        if not isinstance(state_bytes, (bytes, bytearray)) or not state_bytes:
            raise ValueError("state_bytes must be non-empty bytes")
        if not isinstance(png_bytes, (bytes, bytearray)) or not bytes(png_bytes).startswith(PNG_MAGIC):
            raise ValueError("png_bytes must be a valid PNG payload")
        state_raw = bytes(state_bytes)
        png_raw = bytes(png_bytes)
        now = round(float(time.time() if created_at is None else created_at), 6)

        prior_body, prior_source = self._load_latest_manifest_body()
        prior_slots: list[dict[str, Any]] = []
        last_gen = 0
        if prior_body is not None:
            last_gen = int(prior_body.get("active_generation", 0))
            for entry in prior_body.get("slots", []):
                if isinstance(entry, dict) and isinstance(entry.get("generation"), int):
                    last_gen = max(last_gen, int(entry["generation"]))
                    prior_slots.append(entry)

        generation = last_gen + 1
        state_file = f"slot-{generation:06d}.state"
        png_file = f"slot-{generation:06d}.png"
        state_sha256 = hashlib.sha256(state_raw).hexdigest()
        png_sha256 = hashlib.sha256(png_raw).hexdigest()

        # Step 1 & 2: Write slot state and PNG atomically (0o600 + fsync + replace)
        write_atomic(self.dir / state_file, state_raw)
        write_atomic(self.dir / png_file, png_raw)

        # Step 3: Preserve existing valid manifest.json into manifest.prev.json
        if prior_source == "manifest.json" and self.manifest_path.is_file():
            write_atomic(self.prev_manifest_path, self.manifest_path.read_bytes())

        record = SlotRecord(
            generation=generation,
            seq=int(seq),
            frames=int(frames),
            game_id=game_id,
            rom_hash=str(rom_hash),
            core=str(core),
            state_file=state_file,
            state_bytes=len(state_raw),
            state_sha256=state_sha256,
            png_file=png_file,
            png_bytes=len(png_raw),
            png_sha256=png_sha256,
            created_at=now,
        )

        # Step 4 & 5: Build canonical self-hashed manifest and replace manifest.json
        kept_slots = [asdict(record)] + prior_slots[: max(0, self.max_slots - 1)]
        body = {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "resident_id": self.resident_id,
            "active_generation": generation,
            "slots": kept_slots,
        }
        manifest_sha256 = hashlib.sha256(_canonical_json(body).encode("utf-8")).hexdigest()
        manifest_doc = {**body, "manifest_sha256": manifest_sha256}
        write_atomic(
            self.manifest_path,
            (_canonical_json(manifest_doc) + "\n").encode("utf-8"),
        )

        # Step 6: Ensure directory fsync after manifest commit
        _fsync_dir(self.dir)

        # Step 7: Post-commit prune obsolete slot-* files and stale temp files
        retained_files: set[str] = set()
        for entry in kept_slots:
            if isinstance(entry.get("state_file"), str):
                retained_files.add(entry["state_file"])
            if isinstance(entry.get("png_file"), str):
                retained_files.add(entry["png_file"])
        for child in list(self.dir.iterdir()):
            name = child.name
            if name.startswith(TEMP_PREFIX) and TEMP_MARKER in name:
                with contextlib.suppress(OSError):
                    child.unlink()
            elif SLOT_FILE_RE.match(name) and name not in retained_files:
                with contextlib.suppress(OSError):
                    child.unlink()

        return record

    def iter_verified_slots(
        self,
        *,
        rom_hash: str | None = None,
        core: str | None = None,
    ) -> Iterator[tuple[SlotRecord, str, bytes, bytes]]:
        """Yield verified (SlotRecord, manifest_source, state_bytes, png_bytes) newest-first."""
        seen_generations: set[int] = set()
        for path in (self.manifest_path, self.prev_manifest_path):
            body, errs = self._parse_manifest_file(path)
            if body is None or errs:
                continue
            entries = sorted(
                body.get("slots", []),
                key=lambda item: int(item.get("generation", -1)) if isinstance(item, dict) else -1,
                reverse=True,
            )
            for entry in entries:
                rec, state_data, png_data, slot_errs = self._validate_slot_entry(entry)
                if rec is None or state_data is None or png_data is None or slot_errs:
                    continue
                if rec.generation in seen_generations:
                    continue
                if rom_hash is not None and rec.rom_hash != rom_hash:
                    continue
                if core is not None and rec.core != core:
                    continue
                seen_generations.add(rec.generation)
                yield rec, path.name, state_data, png_data

    def newest_verified_state_sha256(
        self, *, rom_hash: str | None = None, core: str | None = None
    ) -> str | None:
        for rec, _, _, _ in self.iter_verified_slots(rom_hash=rom_hash, core=core):
            return rec.state_sha256
        return None

    def verify(self) -> VerificationReport:
        """Verify manifest.json (strict) and every referenced checkpoint slot."""
        body, errs = self._parse_manifest_file(self.manifest_path)
        if body is None or errs:
            return VerificationReport(
                ok=False,
                resident_id=self.resident_id,
                manifest_source=None,
                active_generation=0,
                valid_slots=0,
                total_slots=0,
                errors=tuple(errs),
            )
        slots = body.get("slots", [])
        slot_errors: list[str] = []
        valid_slots = 0
        for entry in slots:
            rec, _, _, s_errs = self._validate_slot_entry(entry)
            if rec is not None and not s_errs:
                valid_slots += 1
            else:
                slot_errors.extend(s_errs)
        return VerificationReport(
            ok=not slot_errors and valid_slots == len(slots) and len(slots) > 0,
            resident_id=str(body.get("resident_id", self.resident_id)),
            manifest_source="manifest.json",
            active_generation=int(body.get("active_generation", 0)),
            valid_slots=valid_slots,
            total_slots=len(slots),
            errors=tuple(slot_errors if slot_errors else ([] if slots else ["Manifest has zero slots"])),
        )

    def quarantine_current(
        self, row: sqlite3.Row | dict[str, Any], *, reason: str
    ) -> tuple[Path, Path]:
        """Copy a replaced current row aside (0o600 + fsync) before overwriting SQLite current."""
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        nonce = secrets.token_hex(4)
        base = f"quarantine-current-{stamp}-{nonce}"
        state_path = self.dir / f"{base}.state"
        meta_path = self.dir / f"{base}.json"
        state_bytes = bytes(row["state"])
        png_bytes = bytes(row["png"])
        write_atomic(state_path, state_bytes)
        meta = {
            "resident_id": self.resident_id,
            "quarantined_at": stamp,
            "reason": str(reason),
            "seq": int(row["seq"]),
            "frames": int(row["frames"]),
            "rom_hash": str(row["rom_hash"]),
            "core": str(row["core"]),
            "updated": float(row["updated"]),
            "state_file": state_path.name,
            "state_bytes": len(state_bytes),
            "state_sha256": hashlib.sha256(state_bytes).hexdigest(),
            "png_bytes": len(png_bytes),
            "png_sha256": hashlib.sha256(png_bytes).hexdigest(),
        }
        write_atomic(meta_path, (_canonical_json(meta) + "\n").encode("utf-8"))
        return state_path, meta_path


def _ensure_integrity_table(db: sqlite3.Connection) -> None:
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS current_integrity(
            id INTEGER PRIMARY KEY CHECK(id=1),
            seq INTEGER NOT NULL,
            frames INTEGER NOT NULL,
            game_id TEXT,
            rom_hash TEXT NOT NULL,
            core TEXT NOT NULL,
            state_sha256 TEXT NOT NULL,
            png_sha256 TEXT NOT NULL,
            updated REAL NOT NULL
        )
        """
    )


def _acquire_engine_lock_nonblocking(state_dir: Path):
    lock_path = state_dir / "engine.lock"
    handle = lock_path.open("a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        raise Conflict(
            "An engine process currently owns engine.lock; stop the engine before running reseal or restore-latest."
        ) from exc
    return handle


def _infer_resident_id(state_dir: Path, db: sqlite3.Connection) -> str:
    # Prefer existing journal or manifest resident_id, else folder name / 'moss'
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_journal'"
    ).fetchone()
    if row is not None:
        r = db.execute("SELECT resident_id FROM session_journal LIMIT 1").fetchone()
        if r and r[0]:
            return str(r[0]).strip().lower()
    manifest = state_dir / "checkpoints" / "manifest.json"
    if manifest.is_file():
        with contextlib.suppress(Exception):
            doc = json.loads(manifest.read_text("utf-8"))
            if doc.get("resident_id"):
                return str(doc["resident_id"]).strip().lower()
    if state_dir.parent.name == "players" and state_dir.name:
        return state_dir.name.strip().lower()
    return "moss"


def verify_state_dir(state_dir: Path | str) -> dict[str, Any]:
    """Read-only verification of current_integrity seal and checkpoints manifest."""
    root = Path(state_dir)
    db_path = root / "world.sqlite"
    errors: list[str] = []
    if not db_path.is_file():
        return {"ok": False, "errors": [f"world.sqlite not found in {root}"]}
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only=ON")
        resident_id = _infer_resident_id(root, conn)
        row = conn.execute("SELECT * FROM current WHERE id=1").fetchone()
        if row is None:
            errors.append("current table is empty")
        seal_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='current_integrity'"
        ).fetchone()
        seal = (
            conn.execute("SELECT * FROM current_integrity WHERE id=1").fetchone()
            if seal_table
            else None
        )
        if row is not None:
            state_sha = hashlib.sha256(bytes(row["state"])).hexdigest()
            png_sha = hashlib.sha256(bytes(row["png"])).hexdigest()
            if not bytes(row["png"]).startswith(PNG_MAGIC):
                errors.append("current.png fails PNG magic check")
            if seal is None:
                errors.append("current_integrity seal is missing")
            else:
                if int(row["seq"]) != int(seal["seq"]) or int(row["frames"]) != int(seal["frames"]):
                    errors.append(
                        f"current (seq={row['seq']}, frames={row['frames']}) does not match seal (seq={seal['seq']}, frames={seal['frames']})"
                    )
                if state_sha != seal["state_sha256"]:
                    errors.append("current.state SHA-256 does not match current_integrity")
                if png_sha != seal["png_sha256"]:
                    errors.append("current.png SHA-256 does not match current_integrity")
    finally:
        conn.close()

    cp_dir = root / "checkpoints"
    if cp_dir.is_dir():
        store = CheckpointStore(cp_dir, resident_id=resident_id)
        cp_report = store.verify()
        if not cp_report.ok:
            errors.extend(cp_report.errors)
        cp_dict = asdict(cp_report)
        cp_dict["errors"] = list(cp_report.errors)
    else:
        cp_dict = None
        errors.append("checkpoints directory does not exist")

    return {
        "ok": not errors,
        "resident_id": resident_id,
        "checkpoints": cp_dict,
        "errors": errors,
    }


def reseal_state_dir(state_dir: Path | str) -> dict[str, Any]:
    """Offline operator command: acquire engine.lock, verify quick_check, and reseal current_integrity."""
    root = Path(state_dir)
    guard = _acquire_engine_lock_nonblocking(root)
    try:
        db_path = root / "world.sqlite"
        if not db_path.is_file():
            raise CheckpointCorruptionError(f"world.sqlite not found in {root}")
        conn = sqlite3.connect(db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            qc = conn.execute("PRAGMA quick_check").fetchone()
            if not qc or qc[0] != "ok":
                raise CheckpointCorruptionError(f"SQLite PRAGMA quick_check failed: {qc}")
            _ensure_integrity_table(conn)
            row = conn.execute("SELECT * FROM current WHERE id=1").fetchone()
            if row is None:
                raise CheckpointCorruptionError("current table has no row to reseal")
            state_bytes = bytes(row["state"])
            png_bytes = bytes(row["png"])
            if not png_bytes.startswith(PNG_MAGIC):
                raise CheckpointCorruptionError("current.png fails PNG magic check")
            active = conn.execute(
                "SELECT value FROM meta WHERE key='active_game'"
            ).fetchone()
            game_id = active[0] if active else None
            resident_id = _infer_resident_id(root, conn)
            state_sha = hashlib.sha256(state_bytes).hexdigest()
            png_sha = hashlib.sha256(png_bytes).hexdigest()
            now = time.time()
            with conn:
                conn.execute(
                    "INSERT INTO current_integrity VALUES(1,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET seq=excluded.seq,frames=excluded.frames,"
                    "game_id=excluded.game_id,rom_hash=excluded.rom_hash,core=excluded.core,"
                    "state_sha256=excluded.state_sha256,png_sha256=excluded.png_sha256,updated=excluded.updated",
                    (
                        int(row["seq"]),
                        int(row["frames"]),
                        game_id,
                        str(row["rom_hash"]),
                        str(row["core"]),
                        state_sha,
                        png_sha,
                        now,
                    ),
                )
            store = CheckpointStore(root / "checkpoints", resident_id=resident_id)
            rotated = False
            if store.newest_verified_state_sha256(
                rom_hash=str(row["rom_hash"]), core=str(row["core"])
            ) != state_sha:
                store.rotate(
                    seq=int(row["seq"]),
                    frames=int(row["frames"]),
                    game_id=game_id,
                    rom_hash=str(row["rom_hash"]),
                    core=str(row["core"]),
                    state_bytes=state_bytes,
                    png_bytes=png_bytes,
                    created_at=now,
                )
                rotated = True
            return {
                "ok": True,
                "resident_id": resident_id,
                "seq": int(row["seq"]),
                "frames": int(row["frames"]),
                "game_id": game_id,
                "state_sha256": state_sha,
                "png_sha256": png_sha,
                "rotated": rotated,
            }
        finally:
            conn.close()
    finally:
        with contextlib.suppress(Exception):
            fcntl.flock(guard, fcntl.LOCK_UN)
            guard.close()


def restore_latest_state_dir(state_dir: Path | str) -> RecoveryReport:
    """Offline operator command: acquire engine.lock, copy-aside current, restore newest verified slot."""
    root = Path(state_dir)
    guard = _acquire_engine_lock_nonblocking(root)
    try:
        db_path = root / "world.sqlite"
        if not db_path.is_file():
            raise CheckpointCorruptionError(f"world.sqlite not found in {root}")
        conn = sqlite3.connect(db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            _ensure_integrity_table(conn)
            resident_id = _infer_resident_id(root, conn)
            store = CheckpointStore(root / "checkpoints", resident_id=resident_id)
            chosen = next(store.iter_verified_slots(), None)
            if chosen is None:
                raise CheckpointCorruptionError(
                    "No verified checkpoint slot available to restore."
                )
            slot, source_name, state_bytes, png_bytes = chosen
            existing = conn.execute("SELECT * FROM current WHERE id=1").fetchone()
            q_state: Path | None = None
            q_meta: Path | None = None
            if existing is not None:
                q_state, q_meta = store.quarantine_current(
                    existing, reason="operator_restore_latest"
                )
            now = time.time()
            journal = SessionJournal(conn, resident_id=resident_id)
            loc_row = conn.execute("SELECT location FROM world WHERE id=1").fetchone()
            loc = str(loc_row[0]) if loc_row else "cabinet"
            with conn:
                conn.execute(
                    "INSERT INTO current VALUES(1,?,?,?,?,?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET seq=excluded.seq,frames=excluded.frames,"
                    "rom_hash=excluded.rom_hash,core=excluded.core,state=excluded.state,"
                    "png=excluded.png,updated=excluded.updated",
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
                conn.execute(
                    "INSERT INTO current_integrity VALUES(1,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET seq=excluded.seq,frames=excluded.frames,"
                    "game_id=excluded.game_id,rom_hash=excluded.rom_hash,core=excluded.core,"
                    "state_sha256=excluded.state_sha256,png_sha256=excluded.png_sha256,updated=excluded.updated",
                    (
                        slot.seq,
                        slot.frames,
                        slot.game_id,
                        slot.rom_hash,
                        slot.core,
                        slot.state_sha256,
                        slot.png_sha256,
                        now,
                    ),
                )
                if slot.game_id is not None:
                    conn.execute(
                        "INSERT INTO meta VALUES('active_game',?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (slot.game_id,),
                    )
                journal.append(
                    kind="checkpoint_recovered",
                    seq=slot.seq,
                    game_id=slot.game_id,
                    game_frame=slot.frames,
                    payload={
                        "generation": slot.generation,
                        "source": source_name,
                        "reason": "operator_restore_latest",
                    },
                    png=png_bytes,
                    at=now,
                    location=loc,
                )
            return RecoveryReport(
                resident_id=resident_id,
                generation=slot.generation,
                seq=slot.seq,
                frames=slot.frames,
                game_id=slot.game_id,
                manifest_source=source_name,
                quarantine_state_path=str(q_state) if q_state else None,
                quarantine_meta_path=str(q_meta) if q_meta else None,
                reason="operator_restore_latest",
            )
        finally:
            conn.close()
    finally:
        with contextlib.suppress(Exception):
            fcntl.flock(guard, fcntl.LOCK_UN)
            guard.close()


def _cli(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m arcade.checkpoints",
        description="Verify, reseal, or restore resident save-state checkpoints.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("verify", "Verify current_integrity seal and checkpoint manifest/slots."),
        ("reseal", "Accept advanced current row and update current_integrity (engine must be stopped)."),
        ("restore-latest", "Copy-aside current and restore newest verified checkpoint slot (engine must be stopped)."),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--state-dir", required=True, help="Resident state directory")

    args = parser.parse_args(argv)
    try:
        if args.command == "verify":
            res = verify_state_dir(args.state_dir)
            print(json.dumps(res, sort_keys=True))
            return 0 if res["ok"] else 1
        if args.command == "reseal":
            res = reseal_state_dir(args.state_dir)
            print(json.dumps(res, sort_keys=True))
            return 0
        if args.command == "restore-latest":
            rec = restore_latest_state_dir(args.state_dir)
            print(json.dumps(asdict(rec), sort_keys=True))
            return 0
    except (Conflict, CheckpointCorruptionError, CheckpointSealMismatchError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True), file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(_cli())
