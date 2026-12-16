"""Offline controls. Only the scorer receives the simulation state."""

import argparse
import asyncio
import json
from datetime import datetime, timedelta

from investigator_agent.evaluation.hardset import (
    CACHE,
    CLIENT_MS,
    DATABASE,
    DOWN,
    ORDER,
    PG,
    POOL,
    PORT,
    REPAIRS,
    SPLITS,
    SQL,
    USER,
    minimum,
    worlds,
)
from investigator_agent.evaluation.replay import USER_SERVICE_PORT
from investigator_agent.timeline import LOG_SERVICES, timeline
from investigator_agent.tools import ToolRegistry


def log_event(line: str) -> dict:
    # Docker prefixes each JSON event with a timestamp.
    _, _, payload = line.partition(" ")
    try:
        return json.loads(payload)
    except ValueError:
        return {}


def full_logs(request: str, logs: list[dict]) -> list[str]:
    """Infer a historical diagnosis from the unabridged tool responses."""
    lines = {r["data"]["service"]: r["data"]["logs"].splitlines() for r in logs}
    orders = [log_event(line) for line in lines[ORDER]]
    start, error, _ = [e for e in orders if e["request_id"] == request]
    at = start["timestamp"]
    deadline = datetime.fromisoformat(at) + timedelta(milliseconds=CLIENT_MS)
    result = []
    if error["target"] != f"user-service:{USER_SERVICE_PORT}":
        result.append(PORT)
    lifecycle = [
        s
        for s in lines[USER]
        if s < at and ("Shutting down" in s or "service_started" in s)
    ]
    if "Shutting down" in lifecycle[-1]:
        result.append(DOWN)
    # Independent probes in Order Service do not use the User Service pool.
    probes = [
        e
        for e in orders
        if e.get("path") == "/health/db" and e["event"] == "http_response"
    ]
    before = max(e["timestamp"] for e in probes if e["timestamp"] < at)
    after = min(e["timestamp"] for e in probes if e["timestamp"] > at)
    status = {e["status_code"] for e in probes if e["timestamp"] in (before, after)}
    if status == {503} and any(s > at and "ready to accept" in s for s in lines[PG]):
        result.append(DATABASE)
    elif status != {200}:
        raise ValueError("No matching DB probes around checkout")
    events = [log_event(line) for line in lines[USER]]
    started = {
        e["request_id"]: e["timestamp"]
        for e in events
        if e.get("event") == "http_request"
    }
    for e in events:
        if e.get("event") == "db_pool_timeout":
            if e["request_id"] == request or (
                started[e["request_id"]] <= at
                and datetime.fromisoformat(e["timestamp"]) > deadline
            ):
                result.append(POOL)
        if e.get("event") == "db_query_slow" and e["request_id"] == request:
            if e["duration_ms"] > CLIENT_MS:
                result.append(SQL)
    return sorted(set(result))


def short_rules(request: str, logs: list[dict]) -> tuple[list[str], list[str]]:
    """Original checkout rules, literally including their ConnectError fallback."""
    events = timeline(logs, request)
    order, user, db = (events.rows[ref] for ref in events.required)
    error = log_event(order)
    wrong_port = error["target"] != f"user-service:{USER_SERVICE_PORT}"
    first = (
        PORT if wrong_port else DATABASE if error.get("status_code") == 503 else DOWN
    )
    three = [PORT] if wrong_port else []
    if "Finished server process" in user:
        three.append(DOWN)
    if "database system is shut down" in db:
        three.append(DATABASE)
    return [first], sorted(three)


async def controls(request: str, registry: ToolRegistry) -> dict[str, list[str]]:
    async def get(tool, **args):
        _, call = await registry.execute(tool, args, "offline")
        if call.status == "error" or call.result["data"].get("truncated_by_agent"):
            raise ValueError(f"Incomplete observation: {tool}")
        return call.result

    logs = [await get("get_service_logs", service=s) for s in LOG_SERVICES]
    first, three = short_rules(request, logs)
    current = []
    config = await get("get_dependency_config", service=ORDER, dependency=USER)
    if config["data"]["port"] != USER_SERVICE_PORT:
        current.append(PORT)
    if (await get("get_service_status", service=USER))["status"] != "ok":
        current.append(DOWN)
    if (await get("check_postgres"))["status"] != "ok":
        current.append(DATABASE)
    if (await get("check_redis"))["status"] != "ok":
        current.append(CACHE)
    if DOWN not in current and DATABASE not in current:
        lookup = await get("check_http_endpoint", service=USER, path="/users/0")
        # User Service permits 5 pooled and 5 overflow connections.
        pool = (await get("get_service_metrics", service=USER))["data"]["metrics"][
            "database_pool"
        ]
        if lookup["data"]["latency_ms"] > config["data"]["timeout_seconds"] * 1000:
            current.append(POOL if pool["checked_out"] >= 10 else SQL)
    return dict(
        first=first, three=three, current=sorted(current), full=full_logs(request, logs)
    )


async def evaluate(suite: str = "hardset") -> list[dict]:
    rows = []
    for world in worlds(suite):
        request = world.ids[0]
        answers = await controls(request, ToolRegistry(world.backend()))
        rows.append(
            dict(
                request=request,
                seed=world.seed,
                mechanism=world.mechanism,
                expected=minimum(world.window),
                **answers,
            )
        )
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=SPLITS, required=True)
    args = parser.parse_args()
    codes = dict(zip(REPAIRS, "PUDRSQ", strict=True))
    rows = asyncio.run(evaluate(args.suite))
    names = ("first", "three", "current", "full")
    print("seed id mechanism n expected", *names)
    for row in rows:
        print(
            row["seed"],
            row["request"],
            row["mechanism"],
            len(row["expected"]),
            *(
                "".join(codes[c] for c in REPAIRS if c in row[k]) or "-"
                for k in ("expected", *names)
            ),
        )
    for k in names:
        print(k, sum(r[k] == r["expected"] for r in rows), "/", len(rows))
