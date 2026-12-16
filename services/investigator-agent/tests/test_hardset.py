import asyncio
import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import datetime

import pytest
from investigator_agent.config import AgentConfig
from investigator_agent.evaluation import hardset as h
from investigator_agent.evaluation.compound import run
from investigator_agent.evaluation.compound_report import build_report, read_checkouts
from investigator_agent.evaluation.hardset_rules import evaluate, log_event
from investigator_agent.testing import ScriptedLLM, call, respond
from investigator_agent.timeline import LOG_SERVICES, timeline
from investigator_agent.tools import ToolRegistry


@pytest.mark.parametrize("suite", ["hardset", "hardset2"])
def test_frozen_split_and_unique_least_repair(suite):
    cases = h.worlds(suite)
    ids = {w.ids[0] for w in cases}
    assert len(cases) == len(ids) == len({w.seed for w in cases}) == 24
    assert Counter(w.mechanism for w in cases) == dict.fromkeys(h.HELD_OUT, 6)
    assert Counter(len(h.minimum(w.window)) for w in cases) == {1: 8, 2: 8, 3: 8}
    hashes = {
        "hardset": "33ac57e8ae8c186c2bbc92512670dc1f12af7dd4bf1d1cf885e2e740d6d272c7",
        "hardset2": "8c28f97495fb31d0fa6d75c3b271472432f2f1342b616ed6b04ca960e3cb6bae",
    }
    split = [[w.ids[0], asdict(w.window), h.minimum(w.window)] for w in cases]
    data = json.dumps(split, sort_keys=True, separators=(",", ":")).encode()
    assert hashlib.sha256(data).hexdigest() == hashes[suite]
    for w, again in zip(cases, h.worlds(suite), strict=True):
        assert (w.ids, w.logs) == (again.ids, again.logs)
        assert all(
            len(
                {
                    log_event(line).get("request_id")
                    for line in lines
                    if "http_request" in line
                }
            )
            == sum("http_request" in line for line in lines)
            for lines in w.logs.values()
        )
        assert f"вернул {w.status}, request_id={w.ids[0]}" in w.symptom()
        table = h.repair_table(w.window)
        assert len(table) == len({tuple(row["fix"]) for row in table}) == 64
        expected = set(h.minimum(w.window))
        assert h.CACHE not in expected
        for row in table:
            assert (row["outcome"] == "created") == (expected <= set(row["fix"]))


def signature(lines, at, request):
    # Keep every field and relative timestamp. Replace only IDs and the epoch.
    others = {}

    def normalize(line):
        ts, _, text = line.partition(" ")
        delta = datetime.fromisoformat(ts) - datetime.fromisoformat(at)
        event_id = log_event(line).get("request_id", "-")
        if event_id not in ("-", request):
            alias = others.setdefault(event_id, f"other{len(others)}")
            text = text.replace(event_id, alias)
        return delta, text.replace(ts, "time").replace(request, "target")

    return tuple(map(normalize, lines))


@pytest.mark.parametrize(
    "suite,best,ambiguous",
    [("hardset", [7, 7, 7], [24, 24, 24]), ("hardset2", [7, 9, 9], [24, 22, 22])],
)
def test_observations_and_shortcuts(suite, best, ambiguous):
    rows = asyncio.run(evaluate(suite))
    names = ("first", "three", "current", "full")
    assert [sum(r[k] == r["expected"] for r in rows) for k in names] == [4, 3, 1, 24]
    groups = defaultdict(Counter)
    selections = defaultdict(Counter)
    literal = [defaultdict(Counter) for _ in range(2)]
    for w in h.worlds(suite):
        request = w.ids[0]
        registry = ToolRegistry(w.backend())
        logs = []
        for service in LOG_SERVICES:
            _, call_result = asyncio.run(
                registry.execute("get_service_logs", {"service": service}, "test")
            )
            data = call_result.result["data"]
            assert not data["truncated"] and not data.get("truncated_by_agent")
            assert data["logs"].splitlines() == w.logs[service]
            logs.append(call_result.result)
        events = timeline(logs, request)
        assert not events.missing and len(events.required) == 3
        at = next(
            log_event(line)["timestamp"]
            for line in w.logs[h.ORDER]
            if log_event(line).get("request_id") == request
        )
        answer = tuple(h.minimum(w.window))
        three = [events.rows[r] for r in events.required]
        groups[signature(three, at, request)][answer] += 1
        selections[signature(events.rows.values(), at, request)][answer] += 1
        for table, cutoff in zip(literal, (at, three[0].split()[0]), strict=True):
            raw = [three[0]] + [
                max(line for line in w.logs[s] if line < cutoff) for s in (h.USER, h.PG)
            ]
            table[signature(raw, at, request)][answer] += 1
    assert sorted(g.total() for g in groups.values()) == [2, 6, 16]
    tables = (groups, *literal)
    assert [sum(max(g.values()) for g in t.values()) for t in tables] == best
    assert [
        sum(g.total() for g in t.values() if len(g) > 1) for t in tables
    ] == ambiguous
    assert sum(g.total() for g in selections.values() if len(g) > 1) == 22


def draft(labels):
    def diagnosis(label):
        category, tail = label.split("/")
        component, _, dep = tail.partition("->")
        return dict(category=category, component=component, dependency=dep or "none")

    # The report schema requires one diagnosis even for an empty prediction.
    main, *extra = [diagnosis(k) for k in labels or ["unknown/none"]]
    return respond(
        call(
            "submit_report",
            **main,
            additional_causes=extra,
            summary="test",
            confidence=1,
        )
    )


def simulated_llm(key, suite="hardset"):
    scripts = defaultdict(list)
    for row in asyncio.run(evaluate(suite)):
        logs = respond(*(call("get_service_logs", service=s) for s in LOG_SERVICES))
        report = draft(row[key])
        scripts["llm-only"].append(report)
        scripts["single-investigator"].extend([logs, report])
        scripts["coordinator-triage"].append(
            respond(
                call(
                    "dispatch",
                    hypotheses=[],
                    tasks=[dict(specialist="infrastructure", task="logs")],
                )
            )
        )
        scripts["specialist-infrastructure"].extend(
            [
                logs,
                respond(
                    call(
                        "submit_findings",
                        observations=[],
                        interpretation="test",
                        confidence=1,
                    )
                ),
            ]
        )
        scripts["coordinator-synthesis"].append(report)
        scripts["critic"].append(respond(call("submit_verdict", approved=True)))
    return ScriptedLLM(scripts)


@pytest.mark.parametrize(
    "key,correct,system",
    [
        ("expected", 24, None),
        ("three", 3, None),
        ("expected", 24, "mas_no_timeline"),
        ("expected", 24, "llm_only"),
    ],
)
def test_end_to_end(tmp_path, key, correct, system):
    directory = tmp_path / "hardset"
    llm = simulated_llm(key)
    asyncio.run(
        run(
            llm,
            AgentConfig(llm_model="test"),
            directory,
            suite="hardset",
            jobs=1,
            system=system,
        )
    )
    records = read_checkouts(directory, "hardset")
    text = build_report(directory, "hardset")
    expected = [system] if system else ["single", "mas"]
    assert Counter(r["system"] for r in records) == dict.fromkeys(expected, 24)
    assert not any(r["failed"] for r in records)
    lookup = {r["request"]: r[key] or ["unknown/none"] for r in asyncio.run(evaluate())}
    assert all(r["score"]["final"] == lookup[r["request"]] for r in records)
    for name in expected:
        assert f"| {name} | {correct}/24 |" in text
    critic = 24 if system in (None, "mas_no_timeline") else 0
    assert sum(c["role"] == "critic" for c in llm.calls) == critic
    for c in llm.calls:
        text = json.dumps(c["messages"])
        if c["role"] in ("coordinator-synthesis", "critic"):
            assert ("Timeline from observations:" in text) == (
                system != "mas_no_timeline"
            )
        if c["role"] == "critic":
            assert ("Citation check" in text) == (system != "mas_no_timeline")
    if system == "llm_only":
        assert all(c["tools"] == ["submit_report"] for c in llm.calls)
    else:
        assert all(not r["audit"]["missing"] for r in records)
    path = directory / "investigations.jsonl"
    lines = path.read_text().splitlines()
    bad = json.loads(lines[0])
    bad["score"]["correct"] = not bad["score"]["correct"]
    path.write_text(json.dumps(bad) + "\n")
    with pytest.raises(ValueError, match="Inconsistent investigation"):
        read_checkouts(directory, "hardset")


def test_second_split_with_cause_check(tmp_path):
    from investigator_agent.prompts import CAUSE_CHECK, CAUSE_TIMING

    second = h.worlds("hardset2")
    assert {w.ids[0] for w in h.worlds()}.isdisjoint(w.ids[0] for w in second)
    assert Counter(w.mechanism for w in second) == dict.fromkeys(h.HELD_OUT, 6)
    llm = simulated_llm("expected", "hardset2")
    config = AgentConfig(llm_model="test", cause_check=True, observed_citations=True)
    directory = tmp_path / "hardset2"
    asyncio.run(run(llm, config, directory, suite="hardset2", jobs=1))
    text = build_report(directory, "hardset2")
    records = read_checkouts(directory, "hardset2")
    assert all(r["audit"]["scope"] == "observed" for r in records)
    assert "# Hardset v2" in text
    assert "| single | 24/24 |" in text and "| mas | 24/24 |" in text
    for c in llm.calls:
        rules = CAUSE_TIMING if c["role"].startswith("specialist") else CAUSE_CHECK
        prompt = c["messages"][0]["content"]
        assert (rules in prompt) == (c["role"] != "coordinator-triage")


def test_failed_role_and_missing_results_count_as_errors(tmp_path):
    directory = tmp_path / "test"
    llm = simulated_llm("expected")
    asyncio.run(
        run(llm, AgentConfig(), directory, suite="hardset", system="mas", jobs=1)
    )
    path = directory / "investigations.jsonl"
    first, second, *_ = path.read_text().splitlines()
    row = json.loads(first)
    assert row["result"]["status"] == "completed" and row["score"]["correct"]
    row["result"]["details"]["role_errors"] = ["critic: timeout"]
    row["score"]["llm_failed"] = True
    path.write_text(json.dumps(row) + "\n")
    assert "| mas | 0/24 | 0/24 | 0 | 1 | 23 |" in build_report(directory, "hardset")
    path.write_text(first + "\n" + first)
    with pytest.raises(ValueError, match="Duplicate"):
        read_checkouts(directory, "hardset")
    other = json.loads(second)
    other["model"] = "different"
    path.write_text(first + "\n" + json.dumps(other))
    with pytest.raises(ValueError, match="one model"):
        read_checkouts(directory, "hardset")
    other = json.loads(second)
    other["flags"]["cause_check"] = True
    path.write_text(first + "\n" + json.dumps(other))
    with pytest.raises(ValueError, match="Inconsistent"):
        read_checkouts(directory, "hardset")


def test_role_step_limit_counts_as_failure(tmp_path, capsys):
    directory = tmp_path / "test"
    llm = simulated_llm("expected")
    llm._scripts["coordinator-triage"][:0] = [respond(content="...")] * 4
    asyncio.run(
        run(llm, AgentConfig(), directory, suite="hardset", system="mas", jobs=1)
    )
    row = json.loads((directory / "investigations.jsonl").read_text().splitlines()[0])
    assert row["result"]["status"] == "completed" and row["score"]["correct"]
    assert row["failed"] and "correct=False" in capsys.readouterr().out
    assert "| mas | 23/24 | 23/24 | 23 | 1 | 0 |" in build_report(directory, "hardset")


def test_unknown_repair_invalidates_otherwise_sufficient_set(tmp_path):
    scripts = []
    for world in h.worlds():
        causes = h.minimum(world.window)
        if world.ids[0] == "4be336":
            assert causes == [h.PORT]
            causes.append("dependency_slow/user-service->postgres")
        scripts.append(draft(causes))
    llm = ScriptedLLM({"single-investigator": scripts})
    directory = tmp_path / "hardset"
    asyncio.run(
        run(llm, AgentConfig(), directory, suite="hardset", system="single", jobs=1)
    )
    records = read_checkouts(directory, "hardset")
    assert [r["request"] for r in records if not r["sufficient"]] == ["4be336"]
