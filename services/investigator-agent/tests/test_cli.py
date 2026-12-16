import asyncio
import os

from investigator_agent.cli import format_result
from investigator_agent.config import AgentConfig
from investigator_agent.envfile import load_env_file, repository_env_file
from investigator_agent.evaluation.replay import ReplayWorld
from investigator_agent.factory import make_investigator
from investigator_agent.mas.system import MultiAgentSystem
from investigator_agent.single_agent import SingleAgent
from investigator_agent.testing import ScriptedLLM, call, respond
from investigator_agent.tools import ToolRegistry


def test_env_file_loads_only_allowed_keys_without_override(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text(
        "# comment\nLLM_MODEL='qwen'\nLLM_API_KEY=from-file\nOTHER=1\nbroken line\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.delenv("OTHER", raising=False)
    monkeypatch.setenv("LLM_API_KEY", "from-process")
    load_env_file(env, {"LLM_MODEL", "LLM_API_KEY"})
    assert os.environ["LLM_MODEL"] == "qwen"
    assert os.environ["LLM_API_KEY"] == "from-process"
    assert "OTHER" not in os.environ
    load_env_file(tmp_path / "missing", {"LLM_MODEL"})


def test_repository_env_file_points_to_repo_root():
    assert (repository_env_file().parent / "docker-compose.yml").is_file()


def test_factory_and_report_formatting():
    registry = ToolRegistry(ReplayWorld.named("healthy").backend())
    config = AgentConfig(llm_model="test")
    llm = ScriptedLLM(
        {
            "single-investigator": [
                respond(call("check_redis")),
                respond(
                    call(
                        "submit_report",
                        summary="Инцидент не обнаружен",
                        category="no_incident",
                        component="none",
                        evidence=[{"tool": "check_redis", "observation": "PING ok"}],
                        confidence=0.8,
                    )
                ),
            ]
        }
    )
    assert isinstance(make_investigator("mas", llm, registry, config), MultiAgentSystem)
    agent = make_investigator("single", llm, registry, config)
    assert isinstance(agent, SingleAgent)
    text = format_result(asyncio.run(agent.investigate("Сайт тормозит")))
    assert "инцидент не обнаружен" in text
    assert "[check_redis] PING ok" in text
    assert "single-investigator: check_redis({}) -> ok" in text


def test_llm_only_formatting_without_evidence_and_tools():
    registry = ToolRegistry(ReplayWorld.named("healthy").backend())
    llm = ScriptedLLM(
        {
            "llm-only": [
                respond(
                    call(
                        "submit_report",
                        summary="Вероятно, остановлен Redis",
                        category="component_down",
                        component="redis",
                        confidence=0.4,
                    )
                )
            ]
        }
    )
    agent = make_investigator("llm_only", llm, registry, AgentConfig(llm_model="test"))
    text = format_result(asyncio.run(agent.investigate("Сайт тормозит")))
    assert "Система: llm_only" in text
    assert "Доказательства:\n  нет" in text and "Вызовы инструментов:\n  нет" in text


def test_experimental_settings(monkeypatch, tmp_path):
    from investigator_agent.envfile import AGENT_KEYS

    flags = ["check_timeline", "cause_check", "observed_citations", "critic_evidence"]
    monkeypatch.setattr(os, "environ", {})
    assert not any(getattr(AgentConfig(), key) for key in flags)
    env = tmp_path / "test-settings"
    env.write_text("".join(f"AGENT_{key.upper()}=true\n" for key in flags))
    load_env_file(env, AGENT_KEYS)
    config = AgentConfig.from_env()
    assert all(getattr(config, key) for key in flags)


def test_format_all_causes():
    report = call(
        "submit_report",
        summary="test",
        category="component_down",
        component="redis",
        confidence=1,
        additional_causes=[dict(category="component_down", component="postgres")],
    )
    llm = ScriptedLLM({"single-investigator": [respond(report)]})
    registry = ToolRegistry(ReplayWorld.named("healthy").backend())
    text = format_result(
        asyncio.run(SingleAgent(llm, registry, AgentConfig()).investigate("test"))
    )
    assert "component=redis" in text and "component=postgres" in text


def test_compound_env_file(tmp_path, monkeypatch):
    import sys

    from investigator_agent.evaluation import compound

    env = tmp_path / "settings"
    env.write_text(
        "LLM_BASE_URL=http://localhost:1234\nLLM_MODEL=test\nAGENT_MAX_STEPS=4\nOTHER=1\n"
    )
    monkeypatch.setattr(os, "environ", {"AGENT_MAX_STEPS": "6"})
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "compound",
            "--suite",
            "hardset",
            "--out",
            str(tmp_path),
            "--env-file",
            str(env),
        ],
    )

    async def capture(llm, config, directory, **kwargs):
        assert config.llm_base_url == "http://localhost:1234"
        assert config.llm_model == "test" and config.max_steps == 6
        assert "OTHER" not in os.environ

    monkeypatch.setattr(compound, "run", capture)
    compound.main()
