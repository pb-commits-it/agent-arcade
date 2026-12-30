#!/usr/bin/env python3
"""Deterministic offline loopback soak & throughput benchmark harness for After Hours."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import socket
import struct
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")

import httpx  # noqa: E402
import uvicorn  # noqa: E402
import websockets  # noqa: E402

from arcade.checkpoints import PNG_MAGIC  # noqa: E402
from arcade.journal import verify_chain  # noqa: E402
from arcade.public import create_public_app  # noqa: E402
from arcade.server import create_app  # noqa: E402

RESIDENTS = ("moss", "june", "kit")

WORKLOADS: dict[str, dict[str, int]] = {
    "smoke": {
        "journal_writes": 50,
        "edge_viewers": 12,
        "engine_viewers": 0,
        "frames": 18,
        "replay_requests": 24,
    },
    "quick": {
        "journal_writes": 250,
        "edge_viewers": 12,
        "engine_viewers": 9,
        "frames": 45,
        "replay_requests": 48,
    },
    "full": {
        "journal_writes": 2000,
        "edge_viewers": 12,
        "engine_viewers": 18,
        "frames": 300,
        "replay_requests": 120,
    },
}

DEFAULT_BUDGETS: dict[str, float] = {
    "max_fanout_p50_ms": 150.0,
    "max_fanout_p95_ms": 250.0,
    "max_fanout_p99_ms": 400.0,
    "min_journal_write_eps": 40.0,
    "max_journal_write_p99_ms": 150.0,
    "min_journal_verify_eps": 2000.0,
    "max_replay_p95_ms": 150.0,
}


def percentile(samples: Sequence[float], p: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(float(x) for x in samples)
    if len(ordered) == 1:
        return ordered[0]
    rank = (float(p) / 100.0) * (len(ordered) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (rank - lo)


def evaluate_budgets(
    metrics: dict[str, Any],
    *,
    budgets: dict[str, float] | None = None,
    enforce_budgets: bool = True,
) -> tuple[bool, list[str]]:
    """Evaluate always-on functional gates plus optional strict performance budgets."""
    limits = {**DEFAULT_BUDGETS, **(budgets or {})}
    failures: list[str] = []

    # Always-on functional/integrity gates (fail closed in smoke, quick, and full modes)
    if int(metrics.get("frame_errors", 0)) != 0:
        failures.append(f"frame_errors={metrics.get('frame_errors')} != 0")
    if int(metrics.get("monotonicity_errors", 0)) != 0:
        failures.append(f"monotonicity_errors={metrics.get('monotonicity_errors')} != 0")
    if int(metrics.get("replay_http_5xx", 0)) != 0:
        failures.append(f"replay_http_5xx={metrics.get('replay_http_5xx')} != 0")
    if int(metrics.get("cap_rejection_status", 0)) != 403:
        failures.append(
            f"cap_rejection_status={metrics.get('cap_rejection_status')} != 403"
        )
    if not bool(metrics.get("chain_verified", False)):
        failures.append("chain_verified is False")

    if enforce_budgets:
        if float(metrics.get("fanout_p50_ms", 0.0)) > limits["max_fanout_p50_ms"]:
            failures.append(
                f"fanout_p50_ms={metrics['fanout_p50_ms']:.2f} > {limits['max_fanout_p50_ms']}"
            )
        if float(metrics.get("fanout_p95_ms", 0.0)) > limits["max_fanout_p95_ms"]:
            failures.append(
                f"fanout_p95_ms={metrics['fanout_p95_ms']:.2f} > {limits['max_fanout_p95_ms']}"
            )
        if float(metrics.get("fanout_p99_ms", 0.0)) > limits["max_fanout_p99_ms"]:
            failures.append(
                f"fanout_p99_ms={metrics['fanout_p99_ms']:.2f} > {limits['max_fanout_p99_ms']}"
            )
        if float(metrics.get("journal_write_eps", 0.0)) < limits["min_journal_write_eps"]:
            failures.append(
                f"journal_write_eps={metrics['journal_write_eps']:.2f} < {limits['min_journal_write_eps']}"
            )
        if float(metrics.get("journal_write_p99_ms", 0.0)) > limits["max_journal_write_p99_ms"]:
            failures.append(
                f"journal_write_p99_ms={metrics['journal_write_p99_ms']:.2f} > {limits['max_journal_write_p99_ms']}"
            )
        if float(metrics.get("journal_verify_eps", 0.0)) < limits["min_journal_verify_eps"]:
            failures.append(
                f"journal_verify_eps={metrics['journal_verify_eps']:.2f} < {limits['min_journal_verify_eps']}"
            )
        if float(metrics.get("replay_p95_ms", 0.0)) > limits["max_replay_p95_ms"]:
            failures.append(
                f"replay_p95_ms={metrics['replay_p95_ms']:.2f} > {limits['max_replay_p95_ms']}"
            )

    return len(failures) == 0, failures


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _LoopbackServer:
    def __init__(self, app: Any, port: int):
        self.config = uvicorn.Config(
            app, host="127.0.0.1", port=port, log_level="error", access_log=False
        )
        self.server = uvicorn.Server(self.config)
        self.server.install_signal_handlers = lambda: None
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self) -> None:
        self.thread.start()
        deadline = time.monotonic() + 15.0
        while not self.server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        if not self.server.started:
            raise RuntimeError("Loopback server failed to start")

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10.0)


def _decode_packet(packet: bytes) -> tuple[dict[str, Any], bytes]:
    if len(packet) < 5:
        raise ValueError("Packet too short")
    hdr_len = struct.unpack("!I", packet[:4])[0]
    if hdr_len < 2 or 4 + hdr_len > len(packet):
        raise ValueError("Invalid header length")
    meta = json.loads(packet[4 : 4 + hdr_len].decode("utf-8"))
    png = packet[4 + hdr_len :]
    if not png.startswith(PNG_MAGIC):
        raise ValueError("Invalid PNG magic")
    return meta, png


async def _run_fanout_and_replay_workload(
    *,
    engine_app: Any,
    engine_port: int,
    edge_port: int,
    cfg: dict[str, int],
) -> dict[str, Any]:
    engine_origin = f"http://127.0.0.1:{engine_port}"
    edge_origin = f"http://127.0.0.1:{edge_port}"
    edge_ws_base = f"ws://127.0.0.1:{edge_port}"
    engine_ws_base = f"ws://127.0.0.1:{engine_port}"

    edge_sockets = []
    engine_sockets = []
    fanout_latencies_ms: list[float] = []
    frame_errors = 0
    monotonicity_errors = 0
    received_frames = 0
    cap_rejection_status = 0

    stop_readers = asyncio.Event()
    warmed_events: list[asyncio.Event] = []
    reader_tasks: list[asyncio.Task] = []

    async def reader_loop(ws, *, measure_fanout: bool, warmed: asyncio.Event):
        nonlocal frame_errors, monotonicity_errors, received_frames
        last_frame_id = -1
        got_initial = False
        try:
            while not stop_readers.is_set():
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=0.2)
                except asyncio.TimeoutError:
                    continue
                except websockets.exceptions.ConnectionClosed:
                    break
                if not isinstance(raw, bytes):
                    frame_errors += 1
                    continue
                try:
                    meta, _ = _decode_packet(raw)
                except Exception:
                    frame_errors += 1
                    continue
                fid = int(meta.get("frame_id", -1))
                if fid <= last_frame_id:
                    monotonicity_errors += 1
                last_frame_id = fid
                if not got_initial:
                    got_initial = True
                    warmed.set()
                    continue
                received_frames += 1
                if measure_fanout and "published_at" in meta:
                    lat = max(0.0, (time.time() - float(meta["published_at"])) * 1000.0)
                    fanout_latencies_ms.append(lat)
        except asyncio.CancelledError:
            pass

    try:
        # Connect 12 edge live spectators (4 per resident)
        for i in range(cfg["edge_viewers"]):
            resident = RESIDENTS[i % len(RESIDENTS)]
            ws = await websockets.connect(
                f"{edge_ws_base}/arcade/api/live/{resident}",
                origin=edge_origin,
            )
            edge_sockets.append(ws)
            ev = asyncio.Event()
            warmed_events.append(ev)
            reader_tasks.append(
                asyncio.create_task(reader_loop(ws, measure_fanout=True, warmed=ev))
            )

        # Connect direct engine spectators in quick/full modes
        for i in range(cfg["engine_viewers"]):
            resident = RESIDENTS[i % len(RESIDENTS)]
            ws = await websockets.connect(
                f"{engine_ws_base}/api/live/{resident}",
                origin=engine_origin,
            )
            engine_sockets.append(ws)
            ev = asyncio.Event()
            warmed_events.append(ev)
            reader_tasks.append(
                asyncio.create_task(reader_loop(ws, measure_fanout=False, warmed=ev))
            )

        # Wait for all spectators to receive initial committed frame
        await asyncio.wait_for(
            asyncio.gather(*(ev.wait() for ev in warmed_events)), timeout=10.0
        )

        # Verify 13th same-IP edge connection receives pre-accept HTTP 403 rejection
        try:
            extra = await websockets.connect(
                f"{edge_ws_base}/arcade/api/live/moss",
                origin=edge_origin,
            )
            await extra.close()
            cap_rejection_status = 200
        except websockets.exceptions.InvalidStatus as exc:
            cap_rejection_status = int(exc.response.status_code)

        # Capture real 160x144 PNG per resident from engine
        sample_pngs = {
            r: engine_app.state.engines[r].frame()[1] for r in RESIDENTS
        }

        replay_latencies_ms: list[float] = []
        replay_http_5xx = 0
        replay_http_200 = 0
        replay_http_429 = 0

        async def run_replay_load():
            nonlocal replay_http_5xx, replay_http_200, replay_http_429
            routes = (
                "/arcade/api/replays/timeline?resident=moss&buckets=20",
                "/arcade/api/replays/snapshot?resident=moss&event_id=1",
                "/arcade/api/replays/frame?resident=moss&event_id=1",
                "/arcade/api/replays?resident=moss&limit=10",
            )
            async with httpx.AsyncClient(base_url=edge_origin, timeout=5.0) as client:
                remaining = cfg["replay_requests"]
                batch_idx = 0
                while remaining > 0:
                    batch_n = min(4, remaining)
                    remaining -= batch_n

                    async def one_req(idx: int):
                        nonlocal replay_http_5xx, replay_http_200, replay_http_429
                        path = routes[idx % len(routes)]
                        t0 = time.perf_counter()
                        resp = await client.get(path)
                        dt_ms = (time.perf_counter() - t0) * 1000.0
                        replay_latencies_ms.append(dt_ms)
                        if resp.status_code >= 500:
                            replay_http_5xx += 1
                        elif resp.status_code == 200:
                            replay_http_200 += 1
                        elif resp.status_code == 429:
                            replay_http_429 += 1

                    await asyncio.gather(
                        *(one_req(batch_idx * 4 + j) for j in range(batch_n))
                    )
                    batch_idx += 1
                    if remaining > 0:
                        await asyncio.sleep(0.05)

        async def publish_frames():
            rounds = max(1, cfg["frames"] // len(RESIDENTS))
            for r_idx in range(rounds):
                for resident in RESIDENTS:
                    eng = engine_app.state.engines[resident]
                    eng.live.publish(
                        sample_pngs[resident],
                        seq=r_idx + 1,
                        phase="committed",
                        game_frame=120 + (r_idx + 1) * 4,
                    )
                await asyncio.sleep(0.15)
            # Allow final frame wave to arrive across both hops
            await asyncio.sleep(0.25)

        await asyncio.gather(publish_frames(), run_replay_load())

        return {
            "fanout_samples": len(fanout_latencies_ms),
            "fanout_p50_ms": round(percentile(fanout_latencies_ms, 50), 3),
            "fanout_p95_ms": round(percentile(fanout_latencies_ms, 95), 3),
            "fanout_p99_ms": round(percentile(fanout_latencies_ms, 99), 3),
            "received_frames": received_frames,
            "frame_errors": frame_errors,
            "monotonicity_errors": monotonicity_errors,
            "cap_rejection_status": cap_rejection_status,
            "replay_requests": len(replay_latencies_ms),
            "replay_http_200": replay_http_200,
            "replay_http_429": replay_http_429,
            "replay_http_5xx": replay_http_5xx,
            "replay_p50_ms": round(percentile(replay_latencies_ms, 50), 3),
            "replay_p95_ms": round(percentile(replay_latencies_ms, 95), 3),
            "replay_p99_ms": round(percentile(replay_latencies_ms, 99), 3),
        }
    finally:
        stop_readers.set()
        for task in reader_tasks:
            task.cancel()
        await asyncio.gather(*reader_tasks, return_exceptions=True)
        for ws in edge_sockets + engine_sockets:
            try:
                await ws.close()
            except Exception:
                pass


def _run_journal_workload(engine: Any, count: int) -> dict[str, Any]:
    write_latencies_ms: list[float] = []
    t_start = time.perf_counter()
    for i in range(count):
        t0 = time.perf_counter()
        with engine.lock, engine.db:
            engine.journal.append(
                kind="turn_begin",
                seq=i,
                game_id=engine.game_id,
                game_frame=120 + i,
                payload={"actions": 1, "epoch": 1},
                location="cabinet",
            )
        write_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
    write_elapsed = max(1e-6, time.perf_counter() - t_start)
    write_eps = count / write_elapsed

    v_start = time.perf_counter()
    with engine.lock:
        v_res = verify_chain(engine.journal)
    v_elapsed = max(1e-6, time.perf_counter() - v_start)
    verify_eps = v_res.event_count / v_elapsed

    return {
        "journal_writes": count,
        "journal_total_events": v_res.event_count,
        "journal_write_eps": round(write_eps, 2),
        "journal_write_p50_ms": round(percentile(write_latencies_ms, 50), 3),
        "journal_write_p95_ms": round(percentile(write_latencies_ms, 95), 3),
        "journal_write_p99_ms": round(percentile(write_latencies_ms, 99), 3),
        "journal_verify_eps": round(verify_eps, 2),
        "chain_verified": bool(v_res.ok),
    }


def run_benchmark(
    *,
    mode: str = "smoke",
    enforce_budgets: bool = False,
    budget_override: dict[str, float] | None = None,
) -> dict[str, Any]:
    if mode not in WORKLOADS:
        raise ValueError(f"Unknown mode {mode!r}; expected one of {sorted(WORKLOADS)}")
    cfg = WORKLOADS[mode]
    engine_port = _free_port()
    edge_port = _free_port()
    engine_origin = f"http://127.0.0.1:{engine_port}"
    edge_origin = f"http://127.0.0.1:{edge_port}"

    with tempfile.TemporaryDirectory(prefix="arcade-soak-") as tmp:
        state_dir = Path(tmp) / "state"
        engine_app = create_app(state_dir, continuous=False)
        engine_srv = _LoopbackServer(engine_app, engine_port)
        edge_srv: _LoopbackServer | None = None
        try:
            engine_srv.start()
            ingress_token = (state_dir / "ingress-token").read_text().strip()
            edge_app = create_public_app(
                upstream=engine_origin,
                public_origin=edge_origin,
                token=ingress_token,
                start_streams=True,
            )
            edge_srv = _LoopbackServer(edge_app, edge_port)
            edge_srv.start()

            journal_metrics = _run_journal_workload(
                engine_app.state.engines["moss"], cfg["journal_writes"]
            )
            fanout_metrics = asyncio.run(
                _run_fanout_and_replay_workload(
                    engine_app=engine_app,
                    engine_port=engine_port,
                    edge_port=edge_port,
                    cfg=cfg,
                )
            )
        finally:
            if edge_srv is not None:
                edge_srv.stop()
            engine_srv.stop()

    metrics = {**journal_metrics, **fanout_metrics}
    ok, failures = evaluate_budgets(
        metrics, budgets=budget_override, enforce_budgets=enforce_budgets
    )
    return {
        "mode": mode,
        "enforce_budgets": enforce_budgets,
        "ok": ok,
        "failures": failures,
        "metrics": metrics,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Offline loopback soak & throughput benchmark harness for After Hours."
    )
    parser.add_argument(
        "--mode",
        choices=("smoke", "quick", "full"),
        default="smoke",
        help="Workload profile (default: smoke)",
    )
    gate_group = parser.add_mutually_exclusive_group()
    gate_group.add_argument(
        "--enforce-budgets",
        action="store_true",
        help="Fail closed (exit 1) if any latency or throughput budget is exceeded.",
    )
    gate_group.add_argument(
        "--report-only",
        action="store_true",
        help="Report latency/throughput metrics while still failing closed on functional/integrity defects.",
    )
    parser.add_argument(
        "--json-out",
        help="Optional output path to write the JSON benchmark summary.",
    )
    parser.add_argument(
        "--budget-override",
        help="Optional JSON dict overriding DEFAULT_BUDGETS thresholds.",
    )
    args = parser.parse_args(argv)
    enforce = bool(args.enforce_budgets) and not bool(args.report_only)
    override = json.loads(args.budget_override) if args.budget_override else None

    summary = run_benchmark(
        mode=args.mode,
        enforce_budgets=enforce,
        budget_override=override,
    )
    encoded = json.dumps(summary, sort_keys=True)
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(encoded + "\n", encoding="utf-8")
    print(encoded)
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
