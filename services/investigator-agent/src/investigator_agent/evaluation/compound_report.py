"""Recompute exact diagnoses, repair outcomes and references for Hardset."""

import argparse
import asyncio
import json
from pathlib import Path

from investigator_agent.evaluation import hardset
from investigator_agent.evaluation.compound import (
    FLAGS,
    HARD_SYSTEMS,
    assess_reports,
    failed,
    hard_trials,
)
from investigator_agent.evaluation.hardset_rules import evaluate
from investigator_agent.report import InvestigationResult
from investigator_agent.timeline import timeline, visible_results


def load_rows(path: Path, fields: tuple[str, ...]) -> dict:
    rows = {}
    with path.open(encoding="utf-8") as file:
        for line in file:
            item = json.loads(line)
            key = tuple(item[field] for field in fields)
            if key in rows:
                raise ValueError(f"Duplicate case: {key}")
            rows[key] = item
    if len({item["model"] for item in rows.values()}) != 1:
        raise ValueError("Expected results from one model")
    return rows


def read_checkouts(directory: Path, suite: str) -> list[dict]:
    rows = load_rows(directory / "investigations.jsonl", ("world", "order", "system"))
    records = []
    flags = {}
    for trial in hard_trials(HARD_SYSTEMS, suite):
        key = (trial.world.name, trial.order, trial.system)
        row = rows.pop(key, None)
        if row is None:
            continue
        result = InvestigationResult.model_validate(row["result"])
        score = assess_reports(result, trial.expected)
        variant = trial.system
        system = "mas" if variant == "mas_no_timeline" else variant
        settings = row["flags"]
        flags.setdefault(variant, settings)
        if (
            row["suite"] != suite
            or settings.keys() != FLAGS
            or settings != flags[variant]
            or not settings["check_timeline"]
            or result.symptom != trial.symptom
            or result.system != system
            or score != row["score"]
            or result.source != "replay"
        ):
            raise ValueError(f"Inconsistent investigation: {key}")
        request = trial.world.ids[trial.order - 1]
        audit = next(
            (e for e in reversed(result.events) if e["type"] == "citation_check"), None
        )
        if result.system == "single":
            available = visible_results(result.transcript[0]["messages"])
        else:
            available = (call.result for call in result.tool_calls)
        broken = failed(result, score)
        if trial.system == "llm_only":
            if audit or any(call.status == "ok" for call in result.tool_calls):
                raise ValueError(f"Unexpected observations: {key}")
        elif not broken:
            observed = settings["observed_citations"]
            check = timeline(available, request).audit(result.report, observed)
            if (
                not audit
                or ("scope" in audit) != observed
                or any(audit.get(k) != v for k, v in check.items())
            ):
                raise ValueError(f"Inconsistent references: {key}")
        fixes = tuple(score["final"])
        sufficient = (
            all(fix in hardset.REPAIRS for fix in fixes)
            and hardset.retry(trial.world.window, fixes) == "created"
        )
        records.append(
            dict(
                request=request,
                system=variant,
                failed=broken,
                score=score,
                audit=audit,
                sufficient=sufficient,
            )
        )
    if rows:
        raise ValueError("Unexpected investigations")
    return records


def hard_report(records: list[dict], suite: str = "hardset") -> str:
    planned = len(hardset.worlds(suite))
    lines = [
        "# Hardset v2 (held-out)" if suite == "hardset2" else "# Hardset v1 (held-out)",
        "",
        "Точность по всем заказам. Пропуски и сбои засчитаны как ошибки.",
        "Достаточно означает, что после исправлений заказ проходит.",
        "",
        "| Система | Точно | Достаточно | Завершено | Сбоев | Пропущено |",
        "|---|---|---|---|---|---|",
    ]
    for name in HARD_SYSTEMS:
        group = [r for r in records if r["system"] == name]
        if not group:
            continue
        valid = [r for r in group if not r["failed"]]
        exact = sum(r["score"]["correct"] for r in valid)
        enough = sum(r["sufficient"] for r in valid)
        lines.append(
            f"| {name} | {exact}/{planned} | {enough}/{planned} | "
            f"{len(valid)} | {len(group) - len(valid)} | {planned - len(group)} |"
        )
    controls = asyncio.run(evaluate(suite))
    lines += ["", "Без модели, точный набор причин", ""]
    for key, label in (
        ("first", "Первая ошибка"),
        ("three", "Три строки"),
        ("current", "Текущее состояние"),
        ("full", "Полные логи"),
    ):
        exact = sum(r[key] == r["expected"] for r in controls)
        lines.append(f"- {label} {exact}/{planned}")
    lines += ["", "| Запрос | Система | Точно | Ответ |", "|---|---|---|---|"]
    for row in records:
        status = (
            "сбой" if row["failed"] else ("да" if row["score"]["correct"] else "нет")
        )
        answer = ", ".join(row["score"]["final"])
        lines.append(f"| {row['request']} | {row['system']} | {status} | {answer} |")
    return "\n".join(lines) + "\n"


def build_report(directory: Path, suite: str) -> str:
    return hard_report(read_checkouts(directory, suite), suite)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=hardset.SPLITS, required=True)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    text = build_report(args.directory, args.suite)
    (args.directory / "summary.md").write_text(text, encoding="utf-8")
