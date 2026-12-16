"""Align log entries observed by the investigators. No simulator state or labels."""

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from investigator_agent.report import IncidentReport

LOG_SERVICES = ("order-service", "user-service", "postgres")
REFERENCE = re.compile(r"[\w-]+@\d\d:\d\d:\d\d(?:\.\d+)?")
CITATIONS = """
For this historical checkout, get the order-service, user-service and postgres
logs. Cite the dependency error for the requested ID and the last process or
health event BEFORE it for each downstream service. Include these references
in evidence[].observation with tool=get_service_logs. Use service@HH:MM:SS.mmm
(UTC, first three fractional digits of the log line's leading timestamp).
Explain what each proves or rules out. If a log is unavailable say so.
The checkout has a valid user, product and stock. Use the topology to test
each proposed repair at the time of this request, including calls that could
only happen after restoring an earlier step.
"""


def visible_results(messages: list[dict]) -> Iterable[dict]:
    """A tool call in the same model response as submit_report is too late."""
    last = max(
        (i for i, m in enumerate(messages) if m["role"] == "assistant"), default=0
    )
    for message in messages[:last]:
        if message["role"] == "tool" and message["content"].startswith("{"):
            payload, _ = json.JSONDecoder().raw_decode(message["content"])
            yield payload


@dataclass
class Timeline:
    rows: dict[str, str]
    required: list[str]
    missing: list[str]
    # Every log line the investigators received, not only the selected rows.
    seen: set[str] = field(default_factory=set)

    def context(self) -> str:
        lines = [f"{ref} {line}" for ref, line in self.rows.items()]
        return "\n".join([CITATIONS, "Timeline from observations:", *lines])

    def audit(self, report: IncidentReport, observed: bool = False) -> dict:
        """With observed, any received log line counts as verified."""
        cited = {
            ref
            for item in report.evidence
            if item.tool == "get_service_logs"
            for ref in REFERENCE.findall(item.observation)
        }
        absent = sorted(cited - (self.seen if observed else self.rows.keys()))
        uncited = sorted(set(self.required) - cited)
        scope = {"scope": "observed"} if observed else {}
        return {
            **scope,
            "missing": self.missing,
            "unverified": absent,
            "uncited": uncited,
            "complete": not (self.missing or absent or uncited),
            "entries": [
                {
                    "ref": ref,
                    "line": line,
                    "cited": ref in cited,
                    "required": ref in self.required,
                }
                for ref, line in self.rows.items()
            ],
        }


def timeline(results: Iterable[dict], request: str) -> Timeline:
    """Select the target's events and bracket them by service state changes."""
    rows = {}
    seen = set()
    states = {"user-service": {}, "postgres": {}}
    error = None
    for result in results:
        if result.get("tool") != "get_service_logs" or result.get("status") != "ok":
            continue
        data = result["data"]
        service = data.get("service")
        for line in data.get("logs", "").splitlines():
            at, _, raw = line.partition(" ")
            ref = f"{service}@{at[11:23]}"
            seen.add(ref)
            if service not in LOG_SERVICES:
                continue
            event = json.loads(raw) if raw.startswith("{") else {}
            if event.get("request_id") == request:
                rows[ref] = line
                if service == "order-service" and event["event"] in (
                    "dependency_connection_failed",
                    "dependency_response_error",
                ):
                    error = ref
            elif service == "user-service" and (
                "Finished server process" in raw
                or event.get("event") == "service_started"
                or (event.get("path") == "/health" and event.get("status_code") == 200)
            ):
                states[service][ref] = line
            elif service == "postgres" and (
                "database system is shut down" in raw
                or "database system is ready to accept connections" in raw
            ):
                states[service][ref] = line

    missing = []
    required = []
    if error is None:
        missing.append("order-service")
    else:
        required.append(error)
    for service, entries in states.items():
        ordered = sorted(entries, key=entries.get)
        if error is None:
            if not ordered:
                missing.append(service)
            continue
        before = [key for key in ordered if entries[key] < rows[error]]
        if before:
            required.append(before[-1])
            rows[before[-1]] = entries[before[-1]]
        else:
            missing.append(service)
        if len(before) < len(ordered):
            after = ordered[len(before)]
            rows[after] = entries[after]
    return Timeline(
        dict(sorted(rows.items(), key=lambda item: item[1])), required, missing, seen
    )
