#!/usr/bin/env python3
"""
Sustained-load benchmark comparing legacy unbatched per-viewer SSE (baseline)
against multiplexed ViewerHub v2 across configurable batch intervals.

Spins up an ephemeral local redis-server + Hypercorn (uvloop) worker so results
are self-contained and reproducible without external services.

Usage:
  backend/.venv/bin/python stress/bench_viewer_sse.py
  backend/.venv/bin/python stress/bench_viewer_sse.py --duration 8 --intervals 500 1000 2000 3000 4000 5000
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import socket
import statistics
import subprocess
import sys
import time
from pathlib import Path

import httpx
import redis.asyncio as aioredis

STRESS_DIR = Path(__file__).resolve().parent
REPO_ROOT = STRESS_DIR.parent
BACKEND_DIR = REPO_ROOT / "backend"
HYPERCORN_BIN = str(Path(sys.executable).parent / "hypercorn")
REDIS_BIN = shutil.which("redis-server") or "/usr/bin/redis-server"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def wait_tcp(port: int, proc: subprocess.Popen, name: str, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            _, err = proc.communicate()
            raise RuntimeError(f"{name} exited early: {err}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.05)
    raise TimeoutError(f"Timed out waiting for {name} on :{port}")


async def run_profile(
    mode: str,
    interval_ms: int,
    num_docs: int,
    viewers_per_doc: int,
    sync_rate_per_doc: float,
    awareness_rate_per_doc: float,
    duration_s: float = 8.0,
) -> dict:
    redis_port = free_port()
    http_port = free_port()

    redis_proc = subprocess.Popen(
        [
            REDIS_BIN,
            "--bind", "127.0.0.1",
            "--port", str(redis_port),
            "--save", "",
            "--appendonly", "no",
            "--loglevel", "warning",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    wait_tcp(redis_port, redis_proc, "redis-server")

    env = os.environ.copy()
    env["PYTHONPATH"] = f"{BACKEND_DIR}:{STRESS_DIR}"
    env["REDIS_URL"] = f"redis://127.0.0.1:{redis_port}/0"
    env["VIEWER_BATCH_INTERVAL_MS"] = str(interval_ms)
    env["VIEWER_KEEPALIVE_INTERVAL_SECONDS"] = "30"

    hc_proc = subprocess.Popen(
        [
            HYPERCORN_BIN,
            "bench_viewer_sse_app:app",
            "--bind", f"127.0.0.1:{http_port}",
            "--worker-class", "uvloop",
            "--log-level", "warning",
        ],
        cwd=str(BACKEND_DIR),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    wait_tcp(http_port, hc_proc, "hypercorn")

    r_client = aioredis.from_url(f"redis://127.0.0.1:{redis_port}/0")

    endpoint = "baseline" if mode == "baseline" else "v2"
    doc_keys = [f"doc-{i}" for i in range(num_docs)]
    total_viewers = num_docs * viewers_per_doc

    stop_publishing = asyncio.Event()
    stop_viewers = asyncio.Event()
    connected_count = 0
    all_connected = asyncio.Event()

    frames_received = 0
    bytes_received = 0
    deltas_received = 0
    errors = 0
    latencies_ms: list[float] = []
    published_sync_per_doc = {k: 0 for k in doc_keys}

    limits = httpx.Limits(
        max_connections=total_viewers + 50,
        max_keepalive_connections=total_viewers + 50,
    )

    async def viewer_task(client: httpx.AsyncClient, edit_key: str, idx: int) -> None:
        nonlocal connected_count, frames_received, bytes_received, deltas_received, errors
        url = f"http://127.0.0.1:{http_port}/bench/{endpoint}/{edit_key}"
        try:
            async with client.stream("GET", url, timeout=None) as resp:
                if resp.status_code != 200:
                    errors += 1
                    return
                first = True
                async for line in resp.aiter_lines():
                    if stop_viewers.is_set():
                        break
                    if not line:
                        continue
                    bytes_received += len(line) + 2
                    if not line.startswith("data: "):
                        continue
                    payload = json.loads(line[6:])
                    if first:
                        first = False
                        connected_count += 1
                        if connected_count >= total_viewers:
                            all_connected.set()
                        continue
                    now_ms = time.monotonic() * 1000.0
                    frames_received += 1
                    t = payload.get("type")
                    if t == "sync_update":
                        deltas_received += 1
                        if idx % 10 == 0:
                            parts = str(payload.get("data", "")).split(":")
                            if len(parts) == 3:
                                latencies_ms.append(now_ms - float(parts[2]))
                    elif t == "sync_batch":
                        ups = payload.get("updates") or []
                        deltas_received += len(ups)
                        if idx % 10 == 0 and ups:
                            for sample in (ups[0], ups[-1]):
                                parts = str(sample).split(":")
                                if len(parts) == 3:
                                    latencies_ms.append(now_ms - float(parts[2]))
        except asyncio.CancelledError:
            pass
        except Exception:
            if not stop_viewers.is_set():
                errors += 1

    async def publisher_task(edit_key: str) -> None:
        sync_interval = 1.0 / sync_rate_per_doc
        aw_interval = 1.0 / awareness_rate_per_doc
        next_sync = time.monotonic()
        next_aw = time.monotonic()
        seq = 0
        aw_payload = json.dumps({
            "type": "awareness_batch",
            "cursors": [{"data": "Y3Vyc29y", "_sid": "ed-1"}],
        }).encode()
        while not stop_publishing.is_set():
            now = time.monotonic()
            if now >= next_sync:
                seq += 1
                msg = json.dumps({
                    "type": "sync_update",
                    "data": f"{edit_key}:{seq}:{now * 1000.0:.2f}",
                    "_sid": "ed-1",
                }).encode()
                await r_client.publish(f"channel:{edit_key}", msg)
                published_sync_per_doc[edit_key] += 1
                next_sync += sync_interval
            if now >= next_aw:
                await r_client.publish(f"channel:{edit_key}", aw_payload)
                next_aw += aw_interval
            sleep_for = min(next_sync, next_aw) - time.monotonic()
            if sleep_for > 0:
                await asyncio.sleep(min(sleep_for, 0.02))

    try:
        async with httpx.AsyncClient(limits=limits) as client:
            v_tasks = [
                asyncio.create_task(viewer_task(client, dk, i))
                for dk in doc_keys
                for i in range(viewers_per_doc)
            ]
            await asyncio.wait_for(all_connected.wait(), timeout=20.0)
            await asyncio.sleep(0.5)

            await client.post(f"http://127.0.0.1:{http_port}/bench/reset_lag")
            r_info_start = await r_client.info("cpu")
            r_cpu_start = r_info_start["used_cpu_user"] + r_info_start["used_cpu_sys"]
            t_start = time.monotonic()

            pub_tasks = [asyncio.create_task(publisher_task(dk)) for dk in doc_keys]

            await asyncio.sleep(duration_s / 2.0)
            r_clients_info = await r_client.info("clients")
            r_stats_info = await r_client.info("stats")
            peak_redis_clients = r_clients_info["connected_clients"]
            pubsub_channels = r_stats_info.get("pubsub_channels", 0)

            await asyncio.sleep(duration_s / 2.0)
            stop_publishing.set()
            await asyncio.gather(*pub_tasks)

            drain_s = (interval_ms / 1000.0) + 0.4 if mode == "v2" else 0.4
            await asyncio.sleep(drain_s)

            wall_s = time.monotonic() - t_start
            r_info_end = await r_client.info("cpu")
            r_cpu_end = r_info_end["used_cpu_user"] + r_info_end["used_cpu_sys"]
            lag = (await client.get(f"http://127.0.0.1:{http_port}/bench/lag")).json()

            stop_viewers.set()
            for t in v_tasks:
                t.cancel()
            await asyncio.gather(*v_tasks, return_exceptions=True)

            expected_deltas = sum(published_sync_per_doc.values()) * viewers_per_doc
            lat_sorted = sorted(latencies_ms)
            p50_lat = statistics.median(lat_sorted) if lat_sorted else 0.0
            p95_lat = (
                lat_sorted[min(len(lat_sorted) - 1, int(len(lat_sorted) * 0.95))]
                if lat_sorted
                else 0.0
            )

            return {
                "mode": "baseline" if mode == "baseline" else f"v2_{interval_ms}ms",
                "interval_ms": interval_ms,
                "redis_clients": peak_redis_clients,
                "pubsub_channels": pubsub_channels,
                "redis_cpu_pct": round(((r_cpu_end - r_cpu_start) / wall_s) * 100.0, 1),
                "loop_lag_p50_ms": lag["p50_ms"],
                "loop_lag_p95_ms": lag["p95_ms"],
                "loop_lag_max_ms": lag["max_ms"],
                "sse_frames_per_s": round(frames_received / duration_s, 1),
                "sse_kb_per_s": round((bytes_received / 1024.0) / duration_s, 1),
                "deltas_delivered": deltas_received,
                "deltas_expected": expected_deltas,
                "completeness_pct": round(
                    (deltas_received / max(1, expected_deltas)) * 100.0, 2
                ),
                "lat_p50_ms": round(p50_lat, 1),
                "lat_p95_ms": round(p95_lat, 1),
                "errors": errors,
            }
    finally:
        await r_client.aclose()
        hc_proc.terminate()
        redis_proc.terminate()
        try:
            hc_proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            hc_proc.kill()
        try:
            redis_proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            redis_proc.kill()


async def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark legacy vs v2 Viewer SSE.")
    parser.add_argument(
        "--duration",
        type=float,
        default=8.0,
        help="Sustained publish duration in seconds per configuration (default: 8.0).",
    )
    parser.add_argument(
        "--intervals",
        type=int,
        nargs="+",
        default=[500, 1000, 2000, 3000, 4000, 5000],
        help="VIEWER_BATCH_INTERVAL_MS values to sweep for v2.",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="Optional path to write full JSON results.",
    )
    args = parser.parse_args()

    configs = [("baseline", 0)] + [("v2", ms) for ms in args.intervals]
    profiles = [
        (
            "Profile A: 10 docs x 40 viewers (400 viewers, 200 sync/s + 400 aw/s)",
            10,
            40,
            20.0,
            40.0,
        ),
        (
            "Profile B: 1 hot doc x 300 viewers (300 viewers, 40 sync/s + 40 aw/s)",
            1,
            300,
            40.0,
            40.0,
        ),
    ]

    all_results = {}
    for name, n_docs, v_per_doc, s_rate, a_rate in profiles:
        print(f"\n=== {name} ===", flush=True)
        rows = []
        for mode, interval_ms in configs:
            res = await run_profile(
                mode, interval_ms, n_docs, v_per_doc, s_rate, a_rate, duration_s=args.duration
            )
            rows.append(res)
            print(
                f"{res['mode']:<10} | redis_conn={res['redis_clients']:>3} | "
                f"redis_cpu={res['redis_cpu_pct']:>5.1f}% | lag_p95={res['loop_lag_p95_ms']:>5.1f}ms | "
                f"sse/s={res['sse_frames_per_s']:>8.1f} | KB/s={res['sse_kb_per_s']:>7.1f} | "
                f"ok={res['completeness_pct']:>6.2f}% | lat_p95={res['lat_p95_ms']:>6.1f}ms | err={res['errors']}",
                flush=True,
            )
        all_results[name] = rows

    if args.json_out:
        args.json_out.write_text(json.dumps(all_results, indent=2))
        print(f"\nSaved JSON to {args.json_out}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
