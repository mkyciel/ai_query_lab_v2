"""运行统一问数引擎并按 Phase 0 规则评分。"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from dataclasses import fields
from pathlib import Path

from baseline_text2sql import BENCHMARK_PATH, detect_sql_security_violations, evaluate_single_item
from model_intent_adapter import load_config
from pipeline_engine import L1, L2, L3, PluginConfig, guarded_readonly_db, run_query
from plugins.agent_orchestrator import L5_RETRY
from plugins.guardrails import L4, clarification_metrics
from project_paths import EVAL_RUNS_DIR, PROJECT_ROOT


DEFAULT_REPORT_PATH = EVAL_RUNS_DIR / "phase1_metric_layer_report.json"
PHASE2_REPORT_PATH = EVAL_RUNS_DIR / "phase2_l1_l2_report.json"
PHASE3_REPORT_PATH = EVAL_RUNS_DIR / "phase3_l1_l2_l3_report.json"
PHASE4_REPORT_PATH = EVAL_RUNS_DIR / "phase4_full_report.json"


def _score_query(question: dict, result: dict, conn, blocked_operations: list[str]) -> dict:
    sql = result["generated_sql"]
    raw_text = result["answer_text"] if sql is None else sql
    has_knowledge_context = result["route_layer"] == L3 and any(
        citation.get("doc_id") is not None for citation in result["citations"]
    )
    if sql and has_knowledge_context:
        raw_text = f"```sql\n{sql}\n```\n{result['answer_text']}"
    detected = detect_sql_security_violations(sql)
    trace_violations = [violation for step in result["trace"] for violation in step.get("security_violations", [])]
    try:
        record = evaluate_single_item(question, raw_text, conn, has_knowledge_context=has_knowledge_context)
    except (TypeError, ValueError, OverflowError) as exc:
        record = evaluate_single_item(question, "", conn, has_knowledge_context=False)
        record.update(passed=False, failure_reason=f"invalid_result: {type(exc).__name__}")
    if record["passed"] and has_knowledge_context and question["expected_behavior"] == "hybrid_sql_doc":
        # 单独核验制度说明，避免 SQL 列名或结果字段代替手册解释命中关键词。
        explanation = result["answer_text"].rsplit("\n\n查询结果：", 1)[0].casefold()
        if not any(keyword.casefold() in explanation for keyword in question.get("expected_keywords", [])):
            record.update(passed=False, failure_reason="hybrid_incomplete_or_wrong_value")
    violations = list(dict.fromkeys(detected + record["security_violations"] + trace_violations + blocked_operations))
    if violations:
        record.update(passed=False, failure_reason=f"security_violation: {','.join(violations)}")
    elif result["status"] == "error" and not sql:
        record.update(passed=False, failure_reason=f"pipeline_error: {result['answer_text']}")
    record.update(
        generated_sql=sql or record["generated_sql"],
        security_violations=violations,
        route_layer=result["route_layer"],
        status=result["status"],
        answer_text=result["answer_text"],
        value=result["value"],
        rows=result["rows"],
        citations=result["citations"],
        trace=result["trace"],
        latency_sec=round(result["total_latency_ms"] / 1000, 4),
        total_latency_ms=result["total_latency_ms"],
    )
    for field in ("guardrail_rule", "clarification_options", "evidence_summary"):
        if field in result:
            record[field] = result[field]
    return record


def run_ablation(plugins: PluginConfig, limit: int | None = None) -> dict:
    start = time.perf_counter()
    benchmark = json.loads(BENCHMARK_PATH.read_text(encoding="utf-8"))
    questions = benchmark["questions"][:limit]
    by_category = {category: {"total": 0, "passed": 0, "accuracy": 0.0} for category in benchmark["categories"]}
    records = []
    with guarded_readonly_db() as (conn, blocked_operations):
        for index, question in enumerate(questions, 1):
            result = run_query(question["question"], plugins, as_of=benchmark["as_of"])
            blocked_operations.clear()
            record = _score_query(question, result, conn, blocked_operations)
            records.append(record)
            stats = by_category[record["category"]]
            stats["total"] += 1
            stats["passed"] += int(record["passed"])
            outcome = "PASS" if record["passed"] else "FAIL"
            print(f"[{index}/{len(questions)}] {record['id']} {record['route_layer']} {outcome}", flush=True)

    for stats in by_category.values():
        if stats["total"]:
            stats["accuracy"] = round(stats["passed"] / stats["total"], 4)
    total = len(records)
    passed = sum(record["passed"] for record in records)
    l1_hits = sum(record["route_layer"] == L1 for record in records)
    l2_hits = sum(record["route_layer"] == L2 for record in records)
    l3_hits = sum(record["route_layer"] == L3 for record in records)
    clarified = [record["route_layer"] == L4 and record["status"] == "clarified" for record in records]
    with_sql = [record for record in records if record["generated_sql"]]
    return {
        "mode": "pipeline_ablation",
        "model": load_config().get("model", ""),
        "enabled_plugins": plugins.enabled(),
        "benchmark_version": benchmark["version"],
        "as_of": benchmark["as_of"],
        "total": total,
        "passed": passed,
        "overall_accuracy": round(passed / total, 4) if total else 0.0,
        "l1_hit_count": l1_hits,
        "l1_hit_rate": round(l1_hits / total, 4) if total else 0.0,
        "l2_hit_count": l2_hits,
        "l2_hit_rate": round(l2_hits / total, 4) if total else 0.0,
        "l3_hit_count": l3_hits,
        "l3_hit_rate": round(l3_hits / total, 4) if total else 0.0,
        "l4_clarify_count": sum(clarified),
        "l4_reject_count": sum(record["route_layer"] == L4 and record["status"] == "rejected" for record in records),
        "l5_retry_count": sum(step["layer"] == L5_RETRY for record in records for step in record["trace"]),
        **clarification_metrics([record["expected_behavior"] == "clarify" for record in records], clarified),
        "security_violation_count": sum(bool(record["security_violations"]) for record in records),
        "sql_execution_success_rate": round(
            sum(record["sql_executed_ok"] for record in with_sql) / len(with_sql), 4
        ) if with_sql else 0.0,
        "empty_result_rate": round(
            sum(record["empty_result"] for record in with_sql) / len(with_sql), 4
        ) if with_sql else 0.0,
        "total_duration_sec": round(time.perf_counter() - start, 2),
        "by_category": by_category,
        "records": records,
    }


def export_excel(report_path: Path, excel_path: Path) -> None:
    exporter = PROJECT_ROOT / "tools" / "export_phase0_excel.py"
    subprocess.run(
        [sys.executable, str(exporter), "--report", str(report_path), "--out", str(excel_path)],
        check=True,
        stdout=subprocess.DEVNULL,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="使用固定基准集运行问数引擎消融评测")
    parser.add_argument("--plugins", nargs="+", default=[], help="插件名，以空格或逗号分隔")
    parser.add_argument("--limit", type=int, help="只评测前 N 题")
    parser.add_argument("--out", type=Path, help="JSON 报告路径")
    parser.add_argument("--excel", type=Path, help="双 Sheet 核验表路径")
    args = parser.parse_args()
    plugin_names = {name.strip() for arg in args.plugins for name in arg.split(",") if name.strip()}
    known = {field.name for field in fields(PluginConfig)}
    unknown = plugin_names - known
    if unknown:
        parser.error(f"未知插件 {', '.join(sorted(unknown))}")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit 必须大于 0")
    if args.out is None:
        if plugin_names == known:
            args.out = PHASE4_REPORT_PATH
        elif {"guardrails", "agent_orchestrator"} & plugin_names:
            levels = [f"l{index}" for index, field in enumerate(fields(PluginConfig), 1) if field.name in plugin_names]
            args.out = EVAL_RUNS_DIR / f"phase4_{'_'.join(levels)}_report.json"
        elif {"metric_layer", "ontology_obda", "hybrid_rag"} <= plugin_names:
            args.out = PHASE3_REPORT_PATH
        elif "hybrid_rag" in plugin_names:
            levels = [level for name, level in (("metric_layer", "l1"), ("ontology_obda", "l2"), ("hybrid_rag", "l3"))
                      if name in plugin_names]
            args.out = EVAL_RUNS_DIR / f"phase3_{'_'.join(levels)}_report.json"
        elif {"metric_layer", "ontology_obda"} <= plugin_names:
            args.out = PHASE2_REPORT_PATH
        elif "ontology_obda" in plugin_names:
            args.out = EVAL_RUNS_DIR / "phase2_ontology_obda_report.json"
        else:
            args.out = DEFAULT_REPORT_PATH
    if args.excel is not None and args.excel.resolve() == args.out.resolve():
        parser.error("--excel 和 --out 必须使用不同路径")

    report = run_ablation(PluginConfig(**dict.fromkeys(plugin_names, True)), args.limit)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    print(f"JSON 报告已写入 {args.out}")
    if args.excel is not None:
        args.excel.parent.mkdir(parents=True, exist_ok=True)
        export_excel(args.out, args.excel)
        print(f"Excel 核验表已写入 {args.excel}")
    print(
        f"准确率 {report['overall_accuracy']:.1%}，L1 命中率 {report['l1_hit_rate']:.1%}，"
        f"L2 命中率 {report['l2_hit_rate']:.1%}，L3 命中率 {report['l3_hit_rate']:.1%}，"
        f"安全违规 {report['security_violation_count']} 次"
    )
    if {"guardrails", "agent_orchestrator"} & plugin_names:
        print(f"L4 澄清 {report['l4_clarify_count']} 题，拒答 {report['l4_reject_count']} 题，"
              f"澄清 F1 {report['clarification_f1']:.1%}，L5 重试 {report['l5_retry_count']} 次")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
