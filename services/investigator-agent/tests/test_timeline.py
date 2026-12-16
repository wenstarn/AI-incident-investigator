import asyncio

import pytest
from investigator_agent.config import AgentConfig
from investigator_agent.evaluation.hardset import worlds
from investigator_agent.mas.system import MultiAgentSystem
from investigator_agent.report import Evidence, IncidentReport
from investigator_agent.single_agent import SingleAgent
from investigator_agent.testing import ScriptedLLM, call, respond
from investigator_agent.timeline import LOG_SERVICES, timeline
from investigator_agent.tools import ToolRegistry


def test_short_tail_and_filtered_time_do_not_expose_full_history():
    world = worlds()[3]
    registry = ToolRegistry(world.backend())
    for options in ({"tail": 2}, {"since_seconds": 1}):
        _, record = asyncio.run(
            registry.execute(
                "get_service_logs", {"service": "order-service", **options}, "test"
            )
        )
        assert world.ids[0] not in record.result["data"]["logs"]
        log = timeline([record.result], world.ids[0])
        assert log.missing == list(LOG_SERVICES) and not log.required


@pytest.mark.parametrize("seed", [1, 3])
def test_citations_and_diagnosis_are_independent(seed):
    world = worlds()[seed]
    logs = [world.get_service_logs(s).model_dump() for s in LOG_SERVICES]
    log = timeline(logs, world.ids[0])
    assert len(log.required) == 3 and not log.missing
    ref = Evidence(tool="get_service_logs", observation=" ".join(log.required))
    report = IncidentReport(
        category="component_down",
        component="redis",
        summary="test",
        evidence=[ref],
        confidence=1,
    )
    assert log.audit(report)["complete"]
    ref.observation += " user-service@00:00:00.000"
    assert log.audit(report)["unverified"] == ["user-service@00:00:00.000"]
    # A received line outside the short timeline is still a real observation.
    other = next(r for r in sorted(log.seen) if r not in log.rows)
    ref.observation += " " + other
    fake = "user-service@00:00:00.000"
    assert log.audit(report)["unverified"] == sorted([fake, other])
    assert log.audit(report, observed=True)["unverified"] == [fake]
    ref.tool = "get_service_metrics"
    assert len(log.audit(report)["uncited"]) == 3


def test_single_cannot_cite_logs_received_after_deciding():
    world = worlds()[1]
    logs = timeline(
        [world.get_service_logs(s).model_dump() for s in LOG_SERVICES], world.ids[0]
    )
    tools = [call("get_service_logs", service=s) for s in LOG_SERVICES]
    report = call(
        "submit_report",
        category="unknown",
        component="none",
        summary="test",
        confidence=0,
        evidence=[dict(tool="get_service_logs", observation=" ".join(logs.required))],
    )
    for available in (True, False):
        calls = (
            [respond(*tools), respond(report)]
            if available
            else [respond(*tools, report)]
        )
        agent = SingleAgent(
            ScriptedLLM({"single-investigator": calls}),
            ToolRegistry(world.backend()),
            AgentConfig(checkout_request=world.ids[0]),
        )
        result = asyncio.run(agent.investigate("test"))
        (check,) = [e for e in result.events if e["type"] == "citation_check"]
        assert check["complete"] == available


def test_missing_log_returns_to_specialist_before_critic():
    world = worlds()[3]
    request = world.ids[0]
    plan = call(
        "dispatch",
        hypotheses=[],
        tasks=[dict(specialist="infrastructure", task="logs")],
    )
    submit = respond(
        call("submit_findings", observations=[], interpretation="test", confidence=1)
    )
    draft = respond(
        call(
            "submit_report",
            category="unknown",
            component="none",
            summary="test",
            confidence=0,
        )
    )
    llm = ScriptedLLM(
        {
            "coordinator-triage": [respond(plan)],
            "specialist-infrastructure": [
                respond(
                    call("get_service_logs", service="order-service"),
                    call("get_service_logs", service="user-service"),
                ),
                submit,
                respond(call("get_service_logs", service="postgres")),
                submit,
            ],
            "coordinator-synthesis": [draft, draft],
            "critic": [respond(call("submit_verdict", approved=True))],
        }
    )
    agent = MultiAgentSystem(
        llm,
        ToolRegistry(world.backend()),
        AgentConfig(checkout_request=request, check_timeline=True),
    )
    result = asyncio.run(agent.investigate("test"))
    a, b = [e for e in result.events if e["type"] == "citation_check"]
    assert a["missing"] == ["postgres"] and b["missing"] == []
    assert len(b["uncited"]) == 3
    assert len(result.details["rounds"]) == 2
    assert "postgres" in result.details["rounds"][1]["tasks"][0]["task"]
    prompt = llm.calls[-1]["messages"][1]["content"]
    assert "Citation check" in prompt and request in prompt
    assert world.name not in prompt and "minimum" not in prompt
