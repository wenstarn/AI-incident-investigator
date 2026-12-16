"""Replay faults which can independently block the same business operation."""

import argparse
import asyncio
import json
import os
from dataclasses import dataclass
from pathlib import Path

from investigator_agent.config import AgentConfig
from investigator_agent.envfile import AGENT_KEYS, load_env_file, repository_env_file
from investigator_agent.evaluation import hardset
from investigator_agent.evaluation.scoring import causes
from investigator_agent.llm import LLMClient, LLMResponse, OpenAICompatibleClient
from investigator_agent.llm_only import LLMOnly
from investigator_agent.mas.system import MultiAgentSystem
from investigator_agent.report import IncidentReport, InvestigationResult
from investigator_agent.single_agent import SingleAgent
from investigator_agent.tools import ToolRegistry

HARD_SYSTEMS = ("llm_only", "single", "mas", "mas_no_timeline")
FLAGS = {
    "check_timeline",
    "cause_check",
    "observed_citations",
    "critic_evidence",
}


def assess_reports(result: InvestigationResult, expected: list[str]) -> dict:
    drafts = []
    transitions = []
    rejected = False
    returns = 0
    for event in result.events:
        if event["type"] != "final":
            continue
        if event["tool"] == "submit_verdict":
            rejected = not event["payload"]["approved"]
            returns += int(rejected)
        if event["tool"] == "submit_report":
            current = causes(IncidentReport.model_validate(event["payload"]))
            if rejected:
                transitions.append([drafts[-1] == expected, current == expected])
            drafts.append(current)
            rejected = False
    final = causes(result.report)
    return {
        "expected": expected,
        "drafts": drafts,
        "final": final,
        "correct": final == expected,
        "returns": returns,
        "transitions": transitions,
        "llm_failed": result.status == "llm_error"
        or bool(result.details.get("role_errors")),
    }


def failed(result: InvestigationResult, score: dict) -> bool:
    return (
        score["llm_failed"]
        or result.status != "completed"
        or any(t.get("status", "completed") != "completed" for t in result.transcript)
    )


@dataclass
class Trial:
    world: hardset.HardWorld
    order: int
    symptom: str
    system: str
    expected: list[str]


def hard_trials(systems: tuple[str, ...], suite: str = "hardset"):
    for index, world in enumerate(hardset.worlds(suite)):
        expected = hardset.minimum(world.window)
        for name in systems if index % 2 == 0 else reversed(systems):
            yield Trial(world, 1, world.symptom(), name, expected)


class LimitedClient:
    def __init__(self, client: LLMClient, limit: int):
        self.client = client
        self.slots = asyncio.Semaphore(limit)

    async def complete(self, *args, **kwargs) -> LLMResponse:
        async with self.slots:
            return await self.client.complete(*args, **kwargs)


async def investigate(
    llm: LLMClient, config: AgentConfig, trial: Trial
) -> InvestigationResult:
    if trial.system == "llm_only":
        agent = LLMOnly(llm)
    else:
        registry = ToolRegistry(
            trial.world.backend(), max_output_chars=config.max_tool_output_chars
        )
        if trial.system == "single":
            agent = SingleAgent(llm, registry, config)
        else:
            agent = MultiAgentSystem(
                llm,
                registry,
                config,
                timeline_context=trial.system != "mas_no_timeline",
            )
    result = await agent.investigate(trial.symptom)
    result.source = "replay"
    return result


async def run(
    llm: LLMClient,
    config: AgentConfig,
    directory: Path,
    *,
    suite: str,
    jobs: int = 4,
    system: str | None = None,
) -> None:
    if suite not in hardset.SPLITS or (
        system is not None and system not in HARD_SYSTEMS
    ):
        raise ValueError("Unknown Hardset suite or system")
    systems = (system,) if system else ("single", "mas")
    if jobs < 1:
        raise ValueError("jobs must be positive")
    slots = asyncio.Semaphore(jobs)
    # Specialists of concurrent investigations share the same request limit.
    client = LimitedClient(llm, limit=8)
    directory.mkdir(parents=True, exist_ok=False)

    async def record_trial(trial: Trial) -> None:
        async with slots:
            settings = config.model_copy(
                update={
                    "check_timeline": True,
                    "checkout_request": trial.world.ids[0],
                }
            )
            result = await investigate(client, settings, trial)
            score = assess_reports(result, trial.expected)
            broken = failed(result, score)
            record = {
                "model": config.llm_model,
                "suite": suite,
                "flags": settings.model_dump(include=FLAGS),
                "system": trial.system,
                "world": trial.world.name,
                "order": trial.order,
                "score": score,
                "failed": broken,
                "result": result.model_dump(mode="json"),
            }
            print(json.dumps(record, ensure_ascii=False), file=file, flush=True)
            print(
                f"#{trial.order} {trial.world.name} {record['system']} "
                f"{result.status} "
                f"correct={not broken and score['correct']} "
                f"returns={score['returns']} "
                f"api_error={score['llm_failed']} {result.duration_s}s",
                flush=True,
            )

    with (directory / "investigations.jsonl").open("x", encoding="utf-8") as file:
        async with asyncio.TaskGroup() as group:
            for trial in hard_trials(systems, suite):
                group.create_task(record_trial(trial))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, default=repository_env_file())
    parser.add_argument("--model")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--suite", choices=hardset.SPLITS, required=True)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument(
        "--system",
        choices=HARD_SYSTEMS,
        help="Hardset only. Default: paired single and MAS.",
    )
    args = parser.parse_args()
    load_env_file(args.env_file, AGENT_KEYS)
    settings = AgentConfig.from_env()
    if args.model is not None:
        settings.llm_model = args.model
    if not os.getenv("LLM_BASE_URL") or not settings.llm_model.strip():
        parser.error("Set LLM_BASE_URL and specify --model or LLM_MODEL")
    asyncio.run(
        run(
            OpenAICompatibleClient(settings),
            settings,
            args.out,
            suite=args.suite,
            jobs=args.jobs,
            system=args.system,
        )
    )


if __name__ == "__main__":
    main()
