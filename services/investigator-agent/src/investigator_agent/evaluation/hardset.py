"""Held-out v1. Freeze the 24 independent histories before any model run.

Times below are milliseconds relative to the customer's POST. In each replay
the independent faults stay fixed through a hypothetical retry. The pool is
held by other work, so even restoring Postgres does not free a slot.
"""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import combinations
from random import Random

from diagnostic_tools.models import DiagnosticResult

from investigator_agent.evaluation.cases import CASES_BY_ID
from investigator_agent.evaluation.replay import (
    BAD_PORT,
    USER_SERVICE_PORT,
    USER_TIMEOUT_S,
    ReplayWorld,
    WorldState,
)
from investigator_agent.evaluation.scoring import diagnosis_label, label
from investigator_agent.timeline import LOG_SERVICES

PORT = label(CASES_BY_ID["INC-004"].expected)
DOWN = label(CASES_BY_ID["INC-001"].expected)
DATABASE = label(CASES_BY_ID["INC-003"].expected)
CACHE = label(CASES_BY_ID["INC-002"].expected)
POOL = diagnosis_label("dependency_slow", "user-service")
SQL = diagnosis_label("dependency_slow", "postgres")
REPAIRS = (PORT, DOWN, DATABASE, CACHE, POOL, SQL)
ORDER, USER, PG = LOG_SERVICES
POOL_MS = 5000
CLIENT_MS = int(1000 * USER_TIMEOUT_S)


@dataclass(frozen=True)
class Window:
    port: int = USER_SERVICE_PORT
    drain: bool = False
    crash: bool = False
    busy: bool = False
    sql_ms: int = 0


# The order of the rows, seeds and allocation are part of the frozen split.
# The same window can appear in different contexts with different current state.
HELD_OUT = {
    "config": (
        Window(BAD_PORT),
        Window(BAD_PORT, busy=True),
        Window(BAD_PORT, crash=True),
        Window(BAD_PORT, drain=True, crash=True),
        Window(BAD_PORT, crash=True, busy=True),
        Window(BAD_PORT, drain=True, crash=True),
    ),
    "timeout": (
        Window(busy=True),
        Window(sql_ms=3000),
        Window(crash=True, busy=True),
        Window(sql_ms=4000),
        Window(busy=True),
        Window(crash=True, busy=True),
    ),
    "neighbor": (
        Window(BAD_PORT),
        Window(drain=True),
        Window(BAD_PORT, busy=True),
        Window(BAD_PORT, drain=True),
        Window(BAD_PORT, crash=True, busy=True),
        Window(BAD_PORT, drain=True, crash=True),
    ),
    "restart": (
        Window(BAD_PORT),
        Window(drain=True, crash=True),
        Window(BAD_PORT, crash=True),
        Window(BAD_PORT, drain=True, crash=True),
        Window(BAD_PORT, crash=True, busy=True),
        Window(BAD_PORT, crash=True, busy=True),
    ),
}


def retry(state: Window, fix: tuple[str, ...]) -> str:
    if state.port != USER_SERVICE_PORT and PORT not in fix:
        return "wrong_port"
    if state.drain and DOWN not in fix:
        return "unreachable"
    if state.busy and POOL not in fix:
        return "pool_timeout"
    if state.crash and DATABASE not in fix:
        return "user_503"
    if state.sql_ms > CLIENT_MS and SQL not in fix:
        return "slow_sql"
    return "created"


def repair_table(state: Window) -> list[dict]:
    return [
        {"fix": list(fix), "outcome": retry(state, fix)}
        for size in range(len(REPAIRS) + 1)
        for fix in combinations(REPAIRS, size)
    ]


def minimum(state: Window) -> list[str]:
    winners = [set(r["fix"]) for r in repair_table(state) if r["outcome"] == "created"]
    # A successful subset of every successful repair is the unique least one.
    if not winners or not all(winners[0] <= other for other in winners):
        raise ValueError("No unique minimum")
    return sorted(winners[0])


class HardWorld(ReplayWorld):
    times = (30,)

    def __init__(self, seed: int, mechanism: str, window: Window):
        rng = Random(seed)
        self.seed = seed
        self.mechanism = mechanism
        self.window = window
        self.ids = [f"{rng.randrange(16**6):06x}"]
        self.start = datetime(2026, 10, 18, 9) + timedelta(seconds=rng.randrange(3000))
        port = USER_SERVICE_PORT if mechanism == "config" else window.port
        stopped = frozenset({"redis"}) if mechanism == "neighbor" else frozenset()
        super().__init__(f"held-out-{seed}", WorldState(stopped, port))
        self.logs = {s: [] for s in (*LOG_SERVICES, "redis")}
        self._generate(rng)

    def _time(self, ms: int) -> str:
        value = self.start + timedelta(seconds=self.times[0], milliseconds=ms)
        return value.isoformat(timespec="milliseconds") + "Z"

    def symptom(self) -> str:
        return (
            f"При оформлении заказа POST /orders вернул {self.status}, "
            f"request_id={self.ids[0]}. "
            "Какие неисправности мешали именно этому заказу в тот момент? "
            "Что ещё помешало бы этому же заказу, если бы первую неисправность "
            "устранили за секунду до него? Подтверди выводы по времени и request_id."
        )

    def get_service_logs(
        self, service: str, tail: int = 50, since_seconds: int | None = None
    ) -> DiagnosticResult:
        result = super().get_service_logs(service, tail)
        if since_seconds is not None:
            # Investigation starts 12 seconds after the order.
            start = self._time(1000 * (12 - since_seconds))
            lines = result.data["logs"].splitlines(keepends=True)
            result.data["logs"] = "".join(line for line in lines if line >= start)
        return result

    def _generate(self, rng: Random) -> None:
        def raw(service, ms, text):
            self.logs[service].append(f"{self._time(ms)} {text}")

        def event(service, ms, name, request="-", **fields):
            # Keep internal probe names out of observations.
            if request not in ("-", self.ids[0]):
                probe = Random(f"{self.seed}-{request}")
                request = f"{probe.getrandbits(32):08x}"
            data = dict(
                timestamp=self._time(ms),
                service=service,
                event=name,
                request_id=request,
                **fields,
            )
            raw(service, ms, json.dumps(data, separators=(",", ":")))

        def http(service, at, request, path, status, elapsed):
            method = "POST" if path == "/orders" else "GET"
            event(service, at, "http_request", request, method=method, path=path)
            event(
                service,
                at + elapsed,
                "http_response",
                request,
                method=method,
                path=path,
                status_code=status,
                duration_ms=elapsed,
            )

        def db_probe(service, at, request, failure, wait=0):
            elapsed = {
                "ok": 40,
                "db_connection_failed": 1500,
                "db_pool_timeout": POOL_MS,
            }[failure] + wait
            if failure != "ok":
                event(
                    service,
                    at + elapsed - 1,
                    failure,
                    request,
                    operation="health_check",
                    exception_type="TimeoutError"
                    if elapsed == POOL_MS
                    else "OperationalError",
                )
            http(
                service,
                at,
                request,
                "/health/db",
                200 if failure == "ok" else 503,
                elapsed,
            )

        state = self.window
        request = self.ids[0]
        ready = "LOG:  database system is ready to accept connections"
        raw("redis", -25000, "1:M * Ready to accept connections tcp")
        raw(PG, -20000, ready)
        event(USER, -20000, "service_started")
        event(ORDER, -20000, "service_started")
        if self.mechanism == "neighbor":
            raw("redis", -14000, "1:M # Redis is now ready to exit, bye bye...")
            http(ORDER, -9000, "cache", "/health/redis", 503, 4050)
            event(ORDER, -4951, "redis_connection_failed", "cache", operation="ping")
            # A different request exhausted its wait before the target window.
            db_probe(USER, -12000, "old", "db_pool_timeout")
            db_probe(USER, -6500, "recheck", "ok")

        http(USER, -5002, "live", "/health", 200, 2)
        # Graceful shutdown closes the listener before the last task exits.
        drain = -rng.randrange(1500, 3000) if state.drain else 5500
        raw(USER, drain, "INFO:     Shutting down")
        raw(
            USER,
            drain + 100,
            "INFO:     Waiting for connections to close. (CTRL+C to force quit)",
        )
        raw(USER, 6000, "INFO:     Finished server process [1]")
        event(USER, 8000, "service_started")
        http(USER, 9500, "latest", "/health", 200, 2)

        # Abrupt loss has no clean shutdown line. Independent DB probes bracket
        # the POST. Recovery logs alone don't tell when the process was lost.
        failure = "db_connection_failed" if state.crash else "ok"
        db_probe(ORDER, -rng.randrange(2100, 2800), "before", failure)
        db_probe(ORDER, rng.randrange(100, 450), "after", failure)
        restarting = self.mechanism == "restart" and state.crash
        # A restart may already be underway or begin after the failed POST.
        self.pg_start = 7200
        if restarting:
            self.pg_start = -3200 if rng.random() < 0.5 else 1200
        raw(PG, self.pg_start, "LOG:  database system was interrupted")
        raw(
            PG,
            self.pg_start + 200,
            "LOG:  database system was not properly shut down; "
            "automatic recovery in progress",
        )
        raw(PG, 8500, ready)
        db_probe(ORDER, 9000, "restored", "ok")
        # An older probe can still finish after shutdown starts. It times
        # out 1.1 s before checkout, even in histories with no later pressure.
        db_probe(ORDER, -5500, "control", "ok")
        db_probe(USER, -6100, "earlier", "db_pool_timeout")
        outcome = retry(state, ())
        target = f"user-service:{state.port}"
        timeout = outcome in ("pool_timeout", "slow_sql")
        self.status = 504 if timeout else 502
        if not state.drain and not timeout:
            # This probe either gets a slot just as checkout starts or remains
            # queued beyond the deadline of the hypothetical user lookup.
            if state.busy:
                db_probe(USER, -1200, "parallel", "db_pool_timeout")
            else:
                db_probe(USER, -1200, "parallel", failure, wait=1200)
        if timeout:
            if outcome == "pool_timeout":
                event(
                    USER,
                    10 + POOL_MS,
                    "db_pool_timeout",
                    request,
                    operation="get_user",
                    exception_type="TimeoutError",
                )
                http(USER, 10, request, "/users/1", 503, POOL_MS + 2)
            else:
                event(
                    USER,
                    10 + state.sql_ms,
                    "db_query_slow",
                    request,
                    duration_ms=state.sql_ms,
                    query_id="2b34ce0a7f21",
                )
                http(USER, 10, request, "/users/1", 200, state.sql_ms + 2)
        elapsed = CLIENT_MS + 20 if timeout else 20
        event(
            ORDER,
            elapsed,
            "dependency_connection_failed",
            request,
            target=target,
            exception_type="ReadTimeout" if timeout else "ConnectError",
        )
        http(ORDER, 0, request, "/orders", self.status, elapsed + 10)
        if self.mechanism == "config":
            # The later order reaches the correct endpoint after the override
            # has been removed. The customer at /users/2000000000 does not exist.
            http(ORDER, 10000, "later", "/orders", 404, 40)
            http(USER, 10010, "later", "/users/2000000000", 404, 10)
        for lines in self.logs.values():
            lines.sort()

    def _logs(self, service: str) -> list[str]:
        if service in self.logs:
            return self.logs[service]
        return super()._logs(service)

    def get_service_status(self, service: str) -> DiagnosticResult:
        result = super().get_service_status(service)
        starts = {ORDER: -20000, USER: 8000, PG: self.pg_start, "redis": -25000}
        if service in starts:
            result.data["started_at"] = self._time(starts[service])
        return result

    def get_service_metrics(self, service: str) -> DiagnosticResult:
        result = super().get_service_metrics(service)
        if result.status == "ok":
            start = self.get_service_status(service).data["started_at"]
            events = [
                json.loads(line.split(" ", 1)[1])
                for line in self.logs[service]
                if line >= start and " {" in line
            ]
            metrics = result.data["metrics"]
            metrics.update(
                requests_total=sum(e["event"] == "http_request" for e in events),
                errors_total=sum(e.get("status_code", 0) >= 500 for e in events),
            )
            if service == ORDER:
                metrics.update(
                    cache_hits=0,
                    cache_misses=0,
                    dependency_timeouts_total=int(self.status == 504),
                    dependency_errors_total=int(self.status == 502),
                    redis_connection_errors_total=0,
                )
        return result


# hardset2 reuses the windows with new seeds, frozen before any model run on it.
SPLITS = {"hardset": (1512, 151201), "hardset2": (1612, 161201)}


def worlds(suite: str = "hardset") -> list[HardWorld]:
    shuffle, start = SPLITS[suite]
    cases = [(name, w) for name, windows in HELD_OUT.items() for w in windows]
    Random(shuffle).shuffle(cases)
    return [HardWorld(seed, name, w) for seed, (name, w) in enumerate(cases, start)]
