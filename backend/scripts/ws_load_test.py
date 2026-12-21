"""
Versioned load test of ``/ws/market`` (L-06, T-1.2.7, D4).

Starts the API in a separate process (never on the clients' event loop), takes the market lock
itself and publishes one synthetic snapshot per second through the production Lua script, then
measures the broadcast latency ``PUBLISH -> subscriber -> fan-out -> socket`` on N clients and
the server's RSS over three waves.

    python scripts/ws_load_test.py --redis-url redis://127.0.0.1:6380/15 --clients 100 --duration 60 [--workers 2]

The Redis database is flushed at the start and at the end: use a throwaway one. Nothing reads
``.env``: the server and this runner work from a temporary directory with a per-run random JWT
secret that is never printed. Output is one JSON document on stdout.

Exit codes: 0 pass, 1 fail, 2 invalid (the client's own event loop lagged, so the run measured
the runner instead of the server).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INVALID = 2

P95_LIMIT_MS = 50.0
LOOP_LAG_LIMIT_MS = 5.0
RSS_GROWTH_LIMIT_MIB = 2.0
CONNECTIONS_PER_USER = 5
TOO_MANY_CONNECTIONS = 4429
SNAPSHOT_TICKERS = 26

BACKEND_DIR = Path(__file__).resolve().parent.parent
MIB = 1024 * 1024


# ---------------------------------------------------------------------------------------------
# Pure evaluation (unit tested)
# ---------------------------------------------------------------------------------------------


def percentile(values: list[float], q: float) -> float | None:
    """Nearest-rank percentile; None for an empty sample."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(q / 100 * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


@dataclass(frozen=True, slots=True)
class LoadResult:
    clients_requested: int
    clients_connected: int
    unexpected_disconnects: int
    delivered: int
    expected: int
    latencies_ms: list[float]
    loop_lag_p95_ms: float
    rss_baseline_mib: float
    rss_1_mib: float
    rss_2_mib: float
    rss_3_mib: float
    leaked_registrations: int
    limit_check_code: int | None
    workers: int = 1


def evaluate(result: LoadResult) -> tuple[int, list[str]]:
    """Exit code and the reasons behind it; an invalid run is never judged on its latency."""
    if result.loop_lag_p95_ms > LOOP_LAG_LIMIT_MS:
        return EXIT_INVALID, [
            f"client loop lag p95 {result.loop_lag_p95_ms:.2f} ms > {LOOP_LAG_LIMIT_MS} ms"
        ]
    reasons: list[str] = []
    p95 = percentile(result.latencies_ms, 95)
    if p95 is None or p95 >= P95_LIMIT_MS:
        reasons.append(f"p95 {p95} ms is not < {P95_LIMIT_MS} ms")
    if result.clients_connected != result.clients_requested:
        reasons.append(
            f"connected {result.clients_connected} of {result.clients_requested} clients"
        )
    if result.unexpected_disconnects:
        reasons.append(f"{result.unexpected_disconnects} unexpected disconnects")
    if result.delivered != result.expected:
        reasons.append(f"delivered {result.delivered} of {result.expected} frames")
    # The RSS is summed over every worker and each one is an independent heap whose native
    # allocator moves by up to ~2 MiB between waves: the budget is per worker.
    rss_limit = RSS_GROWTH_LIMIT_MIB * max(1, result.workers)
    for label, before, after in (
        ("rss_2 - rss_1", result.rss_1_mib, result.rss_2_mib),
        ("rss_3 - rss_2", result.rss_2_mib, result.rss_3_mib),
    ):
        if after - before >= rss_limit:
            reasons.append(f"{label} = {after - before:.2f} MiB >= {rss_limit} MiB")
    if result.leaked_registrations:
        reasons.append(f"{result.leaked_registrations} leaked registrations")
    if result.limit_check_code != TOO_MANY_CONNECTIONS:
        reasons.append(
            f"extra socket closed with {result.limit_check_code}, expected {TOO_MANY_CONNECTIONS}"
        )
    return (EXIT_FAIL if reasons else EXIT_PASS), reasons


# ---------------------------------------------------------------------------------------------
# Server process
# ---------------------------------------------------------------------------------------------

# Injected only into the server process started by this runner (never shipped with the app):
# each interpreter runs a full gc.collect() when the runner asks, between waves. uvicorn's and
# websockets' protocol objects form reference cycles (holding zlib contexts), so without a
# collection the RSS would measure when the collector last ran instead of retained memory.
_GC_PROBE = """
import gc, os, threading, time

def _serve(probe_dir):
    request = os.path.join(probe_dir, "gc.request")
    done = os.path.join(probe_dir, "gc.done.%d" % os.getpid())
    seen = None
    while True:
        time.sleep(0.05)
        try:
            with open(request) as fh:
                seq = fh.read().strip()
        except OSError:
            continue
        if seq and seq != seen:
            gc.collect()
            seen = seq
            with open(done, "w") as fh:
                fh.write(seq)

_dir = os.environ.get("INVESTAI_WS_LOAD_PROBE_DIR")
if _dir:
    threading.Thread(target=_serve, args=(_dir,), daemon=True).start()
"""


class GcProbe:
    def __init__(self, workdir: Path) -> None:
        self.dir = workdir / "gc_probe"
        self.dir.mkdir()
        (self.dir / "sitecustomize.py").write_text(_GC_PROBE, encoding="utf-8")
        self._seq = 0

    def collect(self, timeout: float = 5.0) -> int:
        """Ask every server interpreter for a full collection; returns how many answered."""
        self._seq += 1
        seq = str(self._seq)
        (self.dir / "gc.request").write_text(seq, encoding="utf-8")
        deadline = time.monotonic() + timeout
        time.sleep(0.5)  # every interpreter polls every 50 ms
        while True:
            done = list(self.dir.glob("gc.done.*"))
            answered = sum(1 for f in done if f.read_text(encoding="utf-8").strip() == seq)
            if done and answered == len(done):
                return answered
            if time.monotonic() > deadline:
                if not answered:
                    raise RuntimeError("the server did not answer the GC probe")
                return answered
            time.sleep(0.1)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# Only what the interpreter and the OS need; nothing application-specific is inherited.
_INHERITED_ENV = frozenset(
    {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "TEMP",
        "TMP",
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
    }
)


def _server_env(redis_url: str, database_url: str, jwt_secret: str, workers: int) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key.upper() in _INHERITED_ENV}
    env.update(
        {
            "PYTHONPATH": str(BACKEND_DIR),
            "TESTING": "1",
            "ENVIRONMENT": "development",
            "MARKET_STATE_BACKEND": "redis",
            "REDIS_URL": redis_url,
            "DATABASE_URL": database_url,
            "JWT_SECRET_KEY": jwt_secret,
            "WEB_CONCURRENCY": str(workers),
            "RATE_LIMITING_ENABLED": "false",
        }
    )
    return env


def _start_server(
    port: int, workers: int, env: dict[str, str], workdir: Path, log_path: Path
) -> subprocess.Popen[bytes]:
    # Same socket flags as every production launch: a 4 KiB inbound cap and no per-message
    # deflate (per-socket zlib contexts would compress the same snapshot once per client).
    command = [
        sys.executable,
        "-m",
        "uvicorn",
        "app.main:app",
        "--app-dir",
        str(BACKEND_DIR),
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--ws-max-size",
        "4096",
        "--no-access-log",
        "--ws-per-message-deflate",
        "false",
    ]

    if workers > 1:
        command += ["--workers", str(workers)]
    log = log_path.open("wb")
    return subprocess.Popen(command, cwd=workdir, env=env, stdout=log, stderr=subprocess.STDOUT)  # noqa: S603


def _wait_ready(port: int, proc: subprocess.Popen[bytes], timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    url = f"http://127.0.0.1:{port}/health/readiness"
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"server exited with code {proc.returncode}")
        try:
            with urllib.request.urlopen(url, timeout=2) as response:  # noqa: S310 - loopback only
                if response.status == 200:
                    return
        except OSError:
            pass
        time.sleep(0.5)
    raise RuntimeError("server did not become ready")


def _server_rss_mib(pid: int) -> float:
    import psutil

    parent = psutil.Process(pid)
    total = parent.memory_info().rss
    for child in parent.children(recursive=True):
        try:
            total += child.memory_info().rss
        except psutil.NoSuchProcess:
            continue
    return total / MIB


def _stop_server(proc: subprocess.Popen[bytes]) -> None:
    """Windows has no process groups for uvicorn's workers: stop the children explicitly."""
    import psutil

    try:
        parent = psutil.Process(proc.pid)
        processes = [*parent.children(recursive=True), parent]
    except psutil.NoSuchProcess:
        return
    for process in processes:
        try:
            process.terminate()
        except psutil.NoSuchProcess:
            continue
    _, alive = psutil.wait_procs(processes, timeout=10)
    for process in alive:
        try:
            process.kill()
        except psutil.NoSuchProcess:
            continue


# ---------------------------------------------------------------------------------------------
# Data: schema, users, tokens and snapshots
# ---------------------------------------------------------------------------------------------


def _migrate(database_url: str) -> None:
    """Migrate once before the server starts, so two workers never migrate the same file."""
    from alembic import command
    from app.core.database import build_alembic_config

    cfg = build_alembic_config()
    cfg.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    command.upgrade(cfg, "head")


def _seed_users(sync_url: str, count: int) -> list[str]:
    import app.models  # noqa: F401 - registers every table
    from app.models.user import UserModel
    from app.schemas.user import UserRole
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    engine = create_engine(sync_url)
    ids = []
    try:
        with Session(engine) as session:
            for index in range(count):
                user = UserModel(
                    email=f"ws-load-{index}@investai.internal",
                    hashed_password="not-a-real-hash",  # noqa: S106 - never used to log in
                    full_name=f"WS load {index}",
                    role=UserRole.TRADER,
                    is_active=True,
                )
                session.add(user)
                session.flush()
                ids.append(str(user.id))
            session.commit()
    finally:
        engine.dispose()
    return ids


def _tokens(user_ids: list[str]) -> list[str]:
    from app.core.security import create_access_token
    from app.schemas.user import UserRole

    return [
        create_access_token(user_id, UserRole.TRADER, expires_delta=timedelta(minutes=30))
        for user_id in user_ids
    ]


def _synthetic_snapshot(generated_at: datetime, round_index: int) -> Any:
    """Deterministic snapshot of ~26 tickers, close to the production payload size."""
    from app.domain.ports.market_state_store import MarketSnapshot

    real_prices: dict[str, dict[str, Any]] = {}
    quotes: dict[str, dict[str, Any]] = {}
    observed = generated_at.isoformat()
    for index in range(SNAPSHOT_TICKERS):
        ticker = f"LOAD{index:02d}"
        price = round(1000.0 + index * 37.5 + (round_index % 10) * 0.25, 2)
        real_prices[ticker] = {
            "price": price,
            "previous_close": round(price * 0.99, 2),
            "source": "YAHOO_LIVE",
            "observed_at": observed,
        }
        quotes[ticker] = {
            "name": f"Synthetic load instrument {index:02d}",
            "asset_type": "STOCK",
            "currency": "ARS",
            "base_price": price,
            "open_price": round(price * 0.995, 2),
            "previous_close": round(price * 0.99, 2),
        }
    return MarketSnapshot(
        generated_at=generated_at,
        last_external_sync_at=generated_at,
        real_prices=real_prices,
        quotes=quotes,
        session_open={ticker: q["open_price"] for ticker, q in quotes.items()},
        fx=(1700.5, 1650.25),
        fx_last_update_at=generated_at,
        last_real_update_at=generated_at,
    )


# ---------------------------------------------------------------------------------------------
# Measurement
# ---------------------------------------------------------------------------------------------

_GENERATED_AT_MARKER = '"generated_at":"'
_SNAPSHOT_PREFIX = '{"v":1,"type":"market.snapshot"'
_PING_PREFIX = '{"v":1,"type":"ping"'


def _generated_at_of(frame: str) -> str | None:
    """Cheap parse: the runner must not become the bottleneck it measures."""
    start = frame.find(_GENERATED_AT_MARKER)
    if start < 0:
        return None
    start += len(_GENERATED_AT_MARKER)
    end = frame.find('"', start)
    return frame[start:end] if end > start else None


@dataclass
class WaveStats:
    connected: int = 0
    unexpected_disconnects: int = 0
    latencies_ms: list[float] = field(default_factory=list)
    delivered: int = 0
    measured_rounds: int = 0


class Publisher:
    """Holds the market lock and publishes through the production Lua script."""

    def __init__(self, store: Any) -> None:
        self._store = store
        self._token = secrets.token_hex(16)
        self._last: datetime | None = None
        self._round = 0
        self.published_at: dict[str, float] = {}

    async def publish_once(self) -> str:
        generated_at = datetime.now(UTC)
        if self._last is not None and generated_at <= self._last:
            generated_at = self._last + timedelta(microseconds=1)
        self._last = generated_at
        self._round += 1
        snapshot = _synthetic_snapshot(generated_at, self._round)
        if not await self._store.try_lead(self._token):
            raise RuntimeError("the runner could not take the market lock")
        key = generated_at.astimezone(UTC).isoformat()
        self.published_at[key] = time.time()
        if not await self._store.publish_if_owner(self._token, snapshot):
            raise RuntimeError("publish_if_owner refused the runner's snapshot")
        return key

    async def release(self) -> None:
        await self._store.release(self._token)


class LoopLagSampler:
    """
    How long a callback waits in the client's ready queue, sampled every ``interval``.

    A ``sleep(interval)`` overshoot would measure the OS timer instead: on Windows it has a
    ~15.6 ms granularity, so an idle loop would already look 5 ms late. The ``call_soon`` probe
    measures exactly the backlog that would delay the next ``recv()`` timestamp.
    """

    def __init__(self, interval: float = 0.01) -> None:
        self._interval = interval
        self.samples_ms: list[float] = []
        self._task: asyncio.Task[None] | None = None

    async def _probe(self) -> float:
        loop = asyncio.get_running_loop()
        done = loop.create_future()
        started = time.perf_counter()
        loop.call_soon(done.set_result, None)
        await done
        return (time.perf_counter() - started) * 1000

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self._interval)
            self.samples_ms.append(await self._probe())

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)


async def _client(
    uri: str,
    token: str,
    measured: set[str],
    publisher: Publisher,
    stats: WaveStats,
    ready: asyncio.Event,
    ready_count: list[int],
    total: int,
    stop: asyncio.Event,
) -> None:
    from websockets.asyncio.client import connect
    from websockets.exceptions import ConnectionClosed

    async with connect(uri, max_size=2**20, ping_interval=None) as ws:
        await ws.send(json.dumps({"type": "auth", "token": token}))
        auth = json.loads(await ws.recv())
        if auth.get("type") != "auth.ok":
            raise RuntimeError(f"auth refused: {auth.get('data')}")
        stats.connected += 1
        ready_count[0] += 1
        if ready_count[0] == total:
            ready.set()
        recv_task: asyncio.Task[Any] | None = None
        stop_task = asyncio.create_task(stop.wait())
        try:
            while True:
                recv_task = asyncio.create_task(ws.recv())
                done, _ = await asyncio.wait(
                    {recv_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
                )
                if recv_task not in done:
                    return
                frame = recv_task.result()
                t_recv = time.time()
                if frame.startswith(_SNAPSHOT_PREFIX):
                    key = _generated_at_of(frame)
                    if key in measured:
                        stats.delivered += 1
                        stats.latencies_ms.append((t_recv - publisher.published_at[key]) * 1000)
                elif frame.startswith(_PING_PREFIX):
                    await ws.send('{"type":"pong"}')
        except ConnectionClosed:
            if not stop.is_set():
                stats.unexpected_disconnects += 1
        finally:
            for task in (recv_task, stop_task):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(
                *(t for t in (recv_task, stop_task) if t is not None), return_exceptions=True
            )


async def _run_wave(
    uri: str,
    tokens: list[str],
    clients: int,
    seconds: float,
    publisher: Publisher,
    on_ready: Any = None,
) -> WaveStats:
    """
    Connect ``clients`` sockets, publish once per second for ``seconds``, then close them.
    ``on_ready`` (a coroutine function) runs once every client is registered.
    """
    stats = WaveStats()
    measured: set[str] = set()
    ready = asyncio.Event()
    ready_count = [0]
    stop = asyncio.Event()
    tasks = [
        asyncio.create_task(
            _client(
                uri,
                tokens[index // CONNECTIONS_PER_USER],
                measured,
                publisher,
                stats,
                ready,
                ready_count,
                clients,
                stop,
            )
        )
        for index in range(clients)
    ]
    try:
        await asyncio.wait_for(ready.wait(), timeout=30)
    except TimeoutError:
        pass
    if on_ready is not None:
        await on_ready()
    # Rounds published before every client is registered are not measured.
    rounds = int(seconds)
    for _ in range(rounds):
        started = time.monotonic()
        key = await publisher.publish_once()
        measured.add(key)
        await asyncio.sleep(max(0.0, 1.0 - (time.monotonic() - started)))
    await asyncio.sleep(1.0)
    stop.set()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    stats.unexpected_disconnects += sum(1 for r in results if isinstance(r, BaseException))
    stats.measured_rounds = rounds
    return stats


async def _limit_check(uri: str, token: str) -> int | None:
    """One socket beyond the per-user limit must be closed with 4429, whatever the worker."""
    from websockets.asyncio.client import connect
    from websockets.exceptions import ConnectionClosed

    async with connect(uri, ping_interval=None) as ws:
        await ws.send(json.dumps({"type": "auth", "token": token}))
        try:
            while True:
                await asyncio.wait_for(ws.recv(), timeout=5)
        except ConnectionClosed as exc:
            return exc.rcvd.code if exc.rcvd is not None else None
        except TimeoutError:
            return None


async def _leaked_registrations(client: Any) -> int:
    total = 0
    async for key in client.scan_iter(match="investai:ws:conns:*"):
        total += await client.zcard(key)
    return total


async def _settle_rss(pid: int, probe: GcProbe, seconds: float = 3.0) -> float:
    await asyncio.sleep(seconds)
    await asyncio.to_thread(probe.collect)
    return _server_rss_mib(pid)


async def _measure(
    args: argparse.Namespace, port: int, pid: int, tokens: list[str], probe: GcProbe
) -> dict:
    from app.infrastructure.cache.redis_market_state import (
        RedisMarketStateStore,
        build_redis_client,
    )

    redis_client = build_redis_client(args.redis_url)
    store = RedisMarketStateStore(redis_client)
    publisher = Publisher(store)
    sampler = LoopLagSampler()
    uri = f"ws://127.0.0.1:{port}/ws/market"
    leaked: list[int] = []
    try:
        await _run_wave(uri, tokens, min(20, args.clients), 5, publisher)
        rss_baseline = await _settle_rss(pid, probe)

        limit_codes: list[int | None] = []

        async def when_ready() -> None:
            # The 101st socket of user 0 must get 4429 from whichever worker accepts it.
            limit_codes.append(await _limit_check(uri, tokens[0]))
            sampler.start()

        stats = await _run_wave(uri, tokens, args.clients, args.duration, publisher, when_ready)
        await sampler.stop()
        limit_code = limit_codes[0] if limit_codes else None
        rss_1 = await _settle_rss(pid, probe)
        leaked.append(await _leaked_registrations(redis_client))

        rss_waves = []
        for _ in range(2):
            await _run_wave(uri, tokens, args.clients, args.wave_seconds, publisher)
            rss_waves.append(await _settle_rss(pid, probe))
            leaked.append(await _leaked_registrations(redis_client))
    finally:
        await publisher.release()
        await redis_client.aclose()

    latencies = stats.latencies_ms
    result = LoadResult(
        clients_requested=args.clients,
        clients_connected=stats.connected,
        unexpected_disconnects=stats.unexpected_disconnects,
        delivered=stats.delivered,
        expected=stats.measured_rounds * args.clients,
        latencies_ms=latencies,
        loop_lag_p95_ms=percentile(sampler.samples_ms, 95) or 0.0,
        rss_baseline_mib=rss_baseline,
        rss_1_mib=rss_1,
        rss_2_mib=rss_waves[0],
        rss_3_mib=rss_waves[1],
        leaked_registrations=sum(leaked),
        limit_check_code=limit_code,
        workers=args.workers,
    )
    code, reasons = evaluate(result)
    return {
        "verdict": {EXIT_PASS: "pass", EXIT_FAIL: "fail", EXIT_INVALID: "invalid"}[code],
        "exit_code": code,
        "reasons": reasons,
        "workers": args.workers,
        "clients": args.clients,
        "duration_s": args.duration,
        "clients_connected": result.clients_connected,
        "unexpected_disconnects": result.unexpected_disconnects,
        "delivered": result.delivered,
        "expected": result.expected,
        "p50_ms": _round(percentile(latencies, 50)),
        "p95_ms": _round(percentile(latencies, 95)),
        "p99_ms": _round(percentile(latencies, 99)),
        "max_ms": _round(max(latencies) if latencies else None),
        "loop_lag_p95_ms": _round(result.loop_lag_p95_ms),
        "rss_baseline_mib": _round(rss_baseline),
        "rss_1_mib": _round(rss_1),
        "rss_2_mib": _round(rss_waves[0]),
        "rss_3_mib": _round(rss_waves[1]),
        "rss_1_minus_baseline_mib": _round(rss_1 - rss_baseline),
        "rss_growth_limit_mib": RSS_GROWTH_LIMIT_MIB * args.workers,
        "leaked_registrations": result.leaked_registrations,
        "limit_check_code": limit_code,
    }


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 2)


async def _flush(redis_url: str) -> None:
    from redis.asyncio import Redis

    client = Redis.from_url(redis_url)
    try:
        await client.flushdb()
    finally:
        await client.aclose()


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--redis-url", required=True, help="throwaway Redis database")
    parser.add_argument("--clients", type=int, default=100)
    parser.add_argument("--duration", type=int, default=60, help="wave 1 seconds")
    parser.add_argument("--wave-seconds", type=int, default=10, help="waves 2 and 3 seconds")
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args(argv)
    if args.clients < 1 or args.duration < 1 or args.wave_seconds < 1 or args.workers < 1:
        parser.error("--clients, --duration, --wave-seconds and --workers must be >= 1")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="investai-ws-load-") as tmp:
        workdir = Path(tmp)
        db_path = workdir / "ws_load.db"
        async_url = f"sqlite+aiosqlite:///{db_path.as_posix()}"
        sync_url = f"sqlite:///{db_path.as_posix()}"
        jwt_secret = secrets.token_urlsafe(48)
        # Before importing app modules: settings come from this environment, never from a
        # .env file (the working directory is the empty temporary one).
        os.chdir(workdir)
        env = _server_env(args.redis_url, async_url, jwt_secret, args.workers)
        os.environ.update(env)
        sys.path.insert(0, str(BACKEND_DIR))

        asyncio.run(_flush(args.redis_url))
        _migrate(async_url)
        port = _free_port()
        probe = GcProbe(workdir)
        server_env = env | {
            "PYTHONPATH": os.pathsep.join([str(probe.dir), env["PYTHONPATH"]]),
            "INVESTAI_WS_LOAD_PROBE_DIR": str(probe.dir),
        }
        proc = _start_server(port, args.workers, server_env, workdir, workdir / "server.log")
        try:
            _wait_ready(port, proc)
            users = -(-args.clients // CONNECTIONS_PER_USER)
            tokens = _tokens(_seed_users(sync_url, users))
            report = asyncio.run(_measure(args, port, proc.pid, tokens, probe))
        except Exception:
            sys.stderr.write((workdir / "server.log").read_text(errors="replace")[-4000:])
            raise
        finally:
            _stop_server(proc)
            asyncio.run(_flush(args.redis_url))
            os.chdir(BACKEND_DIR)
    print(json.dumps(report, indent=2))
    return int(report["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
