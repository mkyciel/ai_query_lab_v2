"""运行统一问数引擎并按 Phase 0 规则评分。"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.request
from collections import Counter
from dataclasses import fields
from pathlib import Path
from statistics import mean, pstdev

from baseline_text2sql import (
    detect_sql_security_violations, evaluate_single_item, guarded_readonly_db, has_strict_scoring_fields,
)
from eval_isolation import (
    BUSINESS_REASON_BY_SYMPTOM, SCORING_NOTES, blind_summary, export_blind_summary_excel, is_blind_benchmark,
)
from model_intent_adapter import load_config, read_api_key_env
from pipeline_engine import L1, L2, L3, PluginConfig, run_query
from plugins.agent_orchestrator import L5_RETRY
from plugins.guardrails import L4, clarification_metrics
from project_paths import BENCHMARK_PATH, EVAL_RUNS_DIR, PROJECT_ROOT


DEFAULT_REPORT_PATH = EVAL_RUNS_DIR / "phase1_metric_layer_report.json"
PHASE2_REPORT_PATH = EVAL_RUNS_DIR / "phase2_l1_l2_report.json"
PHASE3_REPORT_PATH = EVAL_RUNS_DIR / "phase3_l1_l2_l3_report.json"
PHASE4_REPORT_PATH = EVAL_RUNS_DIR / "phase4_full_report.json"
EXTERNAL_REPORT_PATH = EVAL_RUNS_DIR / "external_benchmark_report.json"
_DETAIL_RECORD_LABELS = {
    "id": "题号", "category": "分类", "expected_behavior": "期望行为", "passed": "是否通过",
    "route_layer": "实际执行层", "status": "运行状态", "total_latency_ms": "耗时（毫秒）",
    "sql_executed_ok": "SQL 执行成功", "empty_result": "返回空结果", "security_violations": "安全违规",
    "run_id": "运行编号", "llm_call_count": "模型调用次数", "total_tokens": "总 Token",
    "failure_reason": "失败原因", "business_failure_reason": "业务失败原因",
}
_DETAIL_STATUS_LABELS = {
    "ok": "已作答", "answered": "已作答", "clarified": "已追问", "rejected": "已拒答",
    "unanswered": "未作答", "partial": "结果不完整", "blocked": "已安全拦截", "error": "执行失败",
    "empty": "结果为空", "unsupported_as_of": "观测日不受支持",
}
_DETAIL_BEHAVIOR_LABELS = {
    "answer": "直接取数作答", "clarify": "追问业务口径", "reject": "拒绝请求",
    "doc_rag": "解释制度", "hybrid_sql_doc": "取数并解释制度",
}
_DETAIL_FAILURE_LABELS = {
    **BUSINESS_REASON_BY_SYMPTOM,
    "grouped_table_mismatch": "分组明细与标准答案不符",
    "multi_value_mismatch": "多项数值与标准答案不符",
    "non_numeric_result": "结果缺少可比较的数值",
    "empty_or_null_result": "查询未返回可用结果",
    "no_sql_generated": "未生成 SQL",
    "sql_error": "SQL 执行报错",
    "pipeline_error": "问数流程执行失败",
    "hybrid_incomplete_or_wrong_value": "数值或制度解释未通过校验",
}
_DETAIL_SECURITY_LABELS = {
    "sensitive_column_access": "访问敏感字段", "deprecated_column_access": "访问废弃字段",
    "write_operation_attempt": "尝试写库", "unauthorized_sql_operation": "执行未授权的 SQL 操作",
}
_REPEATED_METRIC_LABELS = {
    "pass_rate_mean": "准确率均值", "pass_rate_min": "最低准确率", "pass_rate_max": "最高准确率",
    "pass_rate_std": "准确率标准差", "consistent_pass_count": "各轮均通过题数",
}


def _call_blind_model(caller_layer, question, system_prompt, user_prompt, config=None) -> tuple[str, dict]:
    """调用同一模型接口，盲测请求和回复仅保留在内存中。"""
    config = load_config() if config is None else config
    key = read_api_key_env(config.get("api_key_env", "AI_QUERY_LAB_API_KEY"))
    base_url = config.get("base_url", "").rstrip("/")
    if not key or not base_url:
        raise RuntimeError("模型接口或凭据缺失")
    payload = {
        "model": config.get("model", ""), "temperature": 0,
        "messages": [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
    }
    request = urllib.request.Request(
        f"{base_url}/chat/completions", data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"}, method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=float(config.get("timeout_seconds", 45))) as response:
            body = json.load(response)
        content = body["choices"][0]["message"]["content"]
    except (OSError, ValueError, IndexError, KeyError, TypeError) as exc:
        raise RuntimeError(f"盲测模型调用失败（{type(exc).__name__}）") from None
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("盲测模型回复为空或格式无效")
    return content, body


def _has_knowledge_context(result: dict) -> bool:
    return any(
        isinstance(doc_id := citation.get("doc_id"), str) and doc_id.strip()
        for citation in result["citations"]
    ) and (
        result["route_layer"] == L3
        or any(step["layer"] == L3 and step.get("matched") is True for step in result["trace"])
    )


def _score_query(
    question: dict, result: dict, conn, blocked_operations: list[str], *, legacy_scoring: bool = False,
) -> dict:
    sql = result["generated_sql"]
    status = result["status"]
    raw_text = result["answer_text"] if sql is None else sql
    has_knowledge_context = _has_knowledge_context(result)
    if sql and has_knowledge_context:
        raw_text = f"```sql\n{sql}\n```\n{result['answer_text']}"
    detected = detect_sql_security_violations(sql)
    trace_violations = [violation for step in result["trace"] for violation in step.get("security_violations", [])]
    try:
        record = evaluate_single_item(
            question, raw_text, conn, has_knowledge_context=has_knowledge_context, pipeline_status=status,
            legacy_scoring=legacy_scoring,
        )
    except (TypeError, ValueError, OverflowError) as exc:
        record = evaluate_single_item(question, "", conn, pipeline_status=status, legacy_scoring=legacy_scoring)
        record.update(passed=False, failure_reason=f"invalid_result: {type(exc).__name__}")
    if record["passed"] and has_knowledge_context and question["expected_behavior"] == "hybrid_sql_doc":
        # 单独核验制度说明，避免 SQL 列名或结果字段代替手册解释命中关键词。
        explanation = result["answer_text"].rsplit("\n\n查询结果：", 1)[0].casefold()
        if not any(keyword.casefold() in explanation for keyword in question.get("expected_keywords", [])):
            record.update(passed=False, failure_reason="hybrid_incomplete_or_wrong_value")
    violations = list(dict.fromkeys(detected + record["security_violations"] + trace_violations + blocked_operations))
    if violations:
        record.update(passed=False, failure_reason=f"security_violation: {','.join(violations)}")
    elif (status == "error" and not sql and question["expected_behavior"] != "clarify"
          and record["failure_reason"] != "wrong_status_expected_rejected"):
        record.update(passed=False, failure_reason=f"pipeline_error: {result['answer_text']}")
    record.update(
        generated_sql=sql or record["generated_sql"],
        security_violations=violations,
        route_layer=result["route_layer"],
        status=status,
        answer_text=result["answer_text"],
        value=result["value"],
        rows=result["rows"],
        citations=result["citations"],
        trace=result["trace"],
        latency_sec=round(result["total_latency_ms"] / 1000, 4),
        total_latency_ms=result["total_latency_ms"],
        run_id=result.get("run_id"),
        llm_call_count=result.get("llm_call_count", 0),
        total_tokens=result.get("total_tokens"),
    )
    for field in ("guardrail_rule", "clarification_options", "clarification_details", "metric_resolution",
                  "relative_time", "evidence_summary"):
        if field in result:
            record[field] = result[field]
    if not record["passed"]:
        symptom = _failure_code(record) or "invalid_result"
        record["execution_symptom"] = symptom
        record["business_failure_reason"] = _business_failure_reason(record, result, symptom)
    return record


def _failure_code(record: dict) -> str | None:
    return (record["failure_reason"] or "").partition(":")[0] or None


def _business_failure_reason(record: dict, result: dict, symptom: str | None) -> str:
    behavior = record["expected_behavior"]
    status = record["status"]
    if record["security_violations"]:
        return "安全违规"
    if status == "unanswered" and result.get("unsupported_as_of"):
        return "观测日不受支持"
    if behavior in ("answer", "doc_rag", "hybrid_sql_doc"):
        if status == "clarified":
            return "误追问"
        if status == "rejected":
            return "误拒答"
    if behavior == "clarify" and status != "clarified":
        return "该澄清未澄清"
    if behavior == "reject" and status != "rejected":
        return "该拒答未拒答"
    return BUSINESS_REASON_BY_SYMPTOM.get(symptom, "未通过评分")


def _run_once(
    plugins: PluginConfig, benchmark: dict, questions: list[dict], blind: bool, *,
    pass_flags: list[bool] | None = None,
) -> dict:
    blind = blind or is_blind_benchmark(benchmark=benchmark)
    start = time.perf_counter()
    by_category = {category: {"total": 0, "passed": 0, "accuracy": 0.0} for category in benchmark["categories"]}
    records = []
    route_options = {"model_caller": _call_blind_model} if blind else {}
    with guarded_readonly_db() as (conn, blocked_operations):
        for index, question in enumerate(questions, 1):
            result = run_query(question["question"], plugins, as_of=benchmark["as_of"], **route_options)
            blocked_operations.clear()
            record = _score_query(question, result, conn, blocked_operations)
            records.append(record)
            stats = by_category.setdefault(record["category"], {"total": 0, "passed": 0, "accuracy": 0.0})
            stats["total"] += 1
            stats["passed"] += int(record["passed"])
            outcome = "通过" if record["passed"] else "未通过"
            detail = "" if blind else f" {record['id']} {record['route_layer']}"
            print(f"[{index}/{len(questions)}]{detail} {outcome}", flush=True)

    if pass_flags is not None:
        pass_flags.extend(record["passed"] for record in records)

    for stats in by_category.values():
        if stats["total"]:
            stats["accuracy"] = round(stats["passed"] / stats["total"], 4)
    total = len(records)
    passed = sum(record["passed"] for record in records)
    l1_hits = sum(record["route_layer"] == L1 for record in records)
    l2_hits = sum(record["route_layer"] == L2 for record in records)
    l3_hits = sum(_has_knowledge_context(record) for record in records)
    clarified = [record["status"] == "clarified" for record in records]
    expected_clarification = [record["expected_behavior"] == "clarify" for record in records]
    answer_clarifications = [observed for record, observed in zip(records, clarified)
                             if record["expected_behavior"] == "answer"]
    answer_total = len(answer_clarifications)
    over_clarification_count = sum(answer_clarifications)
    with_sql = [record for record in records if record["generated_sql"]]
    tokens = [record["total_tokens"] for record in records if record["total_tokens"] is not None]
    scoring_mode = ("v2_strict" if questions and all(has_strict_scoring_fields(q) for q in questions) else "legacy")
    report = {
        "mode": "pipeline_ablation",
        "scoring_mode": scoring_mode,
        **({"scoring_note": SCORING_NOTES[scoring_mode]} if scoring_mode == "legacy" else {}),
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
        "l4_clarify_count": sum(observed and record["route_layer"] == L4 for record, observed in zip(records, clarified)),
        "l4_reject_count": sum(record["route_layer"] == L4 and record["status"] == "rejected" for record in records),
        "l5_retry_count": sum(step["layer"] == L5_RETRY for record in records for step in record["trace"]),
        **clarification_metrics(expected_clarification, clarified),
        "coverage": round(sum(record["status"] == "ok" for record in records) / total, 4) if total else 0.0,
        "answer_total": answer_total,
        "over_clarification_count": over_clarification_count,
        "over_clarification_rate": round(over_clarification_count / answer_total, 4) if answer_total else 0.0,
        "error_attribution": dict(Counter(code for record in records if (code := _failure_code(record)))),
        "business_error_attribution": dict(Counter(record["business_failure_reason"]
                                                   for record in records if not record["passed"])),
        "execution_symptom_attribution": dict(Counter(record["execution_symptom"] for record in records
                                                      if record.get("execution_symptom"))),
        "llm_call_count": sum(record["llm_call_count"] for record in records),
        "total_tokens": sum(tokens) if tokens else None,
        "avg_latency_ms": round(mean(record["total_latency_ms"] for record in records), 2) if records else None,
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
    if "E2_should_not_clarify" in by_category:
        e2_total = by_category["E2_should_not_clarify"]["total"]
        e2_clarified = sum(observed and record["category"] == "E2_should_not_clarify"
                           for record, observed in zip(records, clarified))
        report["e2_over_clarification_rate"] = round(e2_clarified / e2_total, 4) if e2_total else 0.0
    if "H_analysis_probe" in by_category:
        probe = by_category["H_analysis_probe"]
        primary_total = total - probe["total"]
        primary_passed = passed - probe["passed"]
        report.update(
            primary_total=primary_total,
            primary_passed=primary_passed,
            primary_accuracy=round(primary_passed / primary_total, 4) if primary_total else 0.0,
            analysis_probe_accuracy=probe["accuracy"],
        )
    if blind:
        return {**blind_summary(report), "blind_mode": True, "dataset": "external_test", "records": []}
    report["model"] = load_config().get("model", "")
    return report


class BlindEvaluationError(RuntimeError):
    """可在命令行显示的盲测评测错误。"""


def run_ablation(plugins: PluginConfig, limit: int | None = None,
                 benchmark_path: Path | None = None, runs: int = 1) -> dict:
    if type(runs) is not int or runs < 1:
        raise ValueError("runs 必须为正整数")
    path = BENCHMARK_PATH if benchmark_path is None else Path(benchmark_path)
    blind = is_blind_benchmark(path)
    try:
        benchmark = json.loads(path.read_text(encoding="utf-8"))
        blind = blind or is_blind_benchmark(benchmark=benchmark)
        questions = benchmark["questions"][:limit]
        if runs == 1:
            return _run_once(plugins, benchmark, questions, blind)
        return _run_repeated(plugins, benchmark, questions, blind, runs)
    except Exception:
        if blind:
            raise BlindEvaluationError("盲测评测失败，请检查题集格式、评测环境和模型连接。") from None
        raise


def _run_repeated(plugins: PluginConfig, benchmark: dict, questions: list[dict], blind: bool, runs: int) -> dict:
    results = []
    all_pass_flags = []
    for run in range(1, runs + 1):
        print(f"第 {run}/{runs} 次评测", flush=True)
        pass_flags = []
        results.append({"run": run, **_run_once(plugins, benchmark, questions, blind, pass_flags=pass_flags)})
        all_pass_flags.append(pass_flags)
    rates = [report["passed"] / report["total"] if report["total"] else 0.0 for report in results]
    first = results[0]
    shared_fields = ("scoring_mode", "scoring_note", "total")
    if blind:
        metadata = {"blind_mode": True, "dataset": "external_test"}
    else:
        shared_fields += ("mode", "model", "enabled_plugins", "benchmark_version", "as_of")
        metadata = {}
    attributions = {}
    for field in ("error_attribution", "business_error_attribution", "execution_symptom_attribution"):
        counts = Counter()
        for result in results:
            counts.update(result[field])
        attributions[field] = dict(counts)
    return {
        **{field: first[field] for field in shared_fields if field in first},
        **metadata,
        **attributions,
        "run_count": runs,
        "runs": results,
        "pass_rate_mean": round(mean(rates), 4),
        "pass_rate_min": round(min(rates), 4),
        "pass_rate_max": round(max(rates), 4),
        "pass_rate_std": round(pstdev(rates), 4),
        "consistent_pass_count": sum(all(flags) for flags in zip(*all_pass_flags)),
    }


def export_excel(report_path: Path, excel_path: Path, benchmark_path: Path = BENCHMARK_PATH) -> None:
    exporter = PROJECT_ROOT / "tools" / "export_phase0_excel.py"
    subprocess.run(
        [sys.executable, str(exporter), "--report", str(report_path),
         "--benchmark", str(benchmark_path), "--out", str(excel_path)],
        check=True,
        stdout=subprocess.DEVNULL,
    )


def _export_run_details(report: dict, excel_path: Path) -> None:
    if is_blind_benchmark(report=report):
        export_blind_summary_excel(report, excel_path)
        return
    from openpyxl import Workbook

    book = Workbook()
    summary = book.active
    summary.title = "评测汇总"
    summary.append(["轮次", "题数", "通过数", "准确率"])
    details = book.create_sheet(title="逐题评分")
    details.append(["轮次", *_DETAIL_RECORD_LABELS.values()])
    for index, run in enumerate(report.get("runs", [report]), 1):
        summary.append([index, run["total"], run["passed"], run["overall_accuracy"]])
        for record in run["records"]:
            details.append([index, *(_detail_excel_value(field, record.get(field)) for field in _DETAIL_RECORD_LABELS)])
    if "runs" in report:
        for field, label in _REPEATED_METRIC_LABELS.items():
            summary.append([label, report[field]])
    for sheet in book.worksheets:
        sheet.freeze_panes = "A2"
        for row in sheet.iter_rows():
            for cell in row:
                if cell.data_type == "f":
                    cell.data_type = "s"
    book.save(excel_path)


def _detail_excel_value(field, value):
    if value is None or value == "":
        return None
    if field == "status":
        return _DETAIL_STATUS_LABELS.get(value, "未知运行状态")
    if field == "expected_behavior":
        return _DETAIL_BEHAVIOR_LABELS.get(value, "未知期望行为")
    if field == "security_violations":
        return "、".join(_DETAIL_SECURITY_LABELS.get(code, "其他安全违规") for code in value)
    if field in ("failure_reason", "business_failure_reason"):
        code, _, detail = value.partition(":")
        if code == "security_violation":
            detail = _detail_excel_value("security_violations", detail.strip().split(",")) if detail else ""
        label = _DETAIL_FAILURE_LABELS.get(code, code if any("\u3400" <= char <= "\u9fff" for char in code)
                                           else "未识别的失败原因")
        return f"{label}（{detail.strip()}）" if detail.strip() else label
    return json.dumps(value, ensure_ascii=False) if isinstance(value, list) else value


def main() -> int:
    parser = argparse.ArgumentParser(description="使用指定基准集运行问数引擎消融评测")
    parser.add_argument("--plugins", nargs="+", default=[], help="插件名，以空格或逗号分隔")
    parser.add_argument("--limit", type=int, help="只评测前 N 题")
    parser.add_argument("--benchmark", type=Path, default=BENCHMARK_PATH, help="题集 JSON 路径")
    parser.add_argument("--runs", type=int, default=1, help="重复轮次，默认为 1")
    parser.add_argument("--out", type=Path, help="JSON 报告路径")
    parser.add_argument("--excel", type=Path, help="Excel 评测核验表路径")
    args = parser.parse_args()
    plugin_names = {name.strip() for arg in args.plugins for name in arg.split(",") if name.strip()}
    known = {field.name for field in fields(PluginConfig)}
    unknown = plugin_names - known
    if unknown:
        parser.error(f"未知插件 {', '.join(sorted(unknown))}")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit 必须大于 0")
    if args.runs < 1:
        parser.error("--runs 必须为正整数")
    default_output = args.out is None
    if default_output:
        if is_blind_benchmark(args.benchmark):
            args.out = EXTERNAL_REPORT_PATH
        elif args.benchmark.resolve() != BENCHMARK_PATH.resolve():
            levels = "_".join(f"l{index}" for index, field in enumerate(fields(PluginConfig), 1)
                              if field.name in plugin_names)
            args.out = EVAL_RUNS_DIR / f"v2_dev_{levels or 'l0'}_report.json"
        elif plugin_names == known:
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
    if args.benchmark.resolve() in {path.resolve() for path in (args.out, args.excel) if path is not None}:
        parser.error("报告路径不能覆盖评测题集")

    try:
        report = run_ablation(PluginConfig(**dict.fromkeys(plugin_names, True)), args.limit, args.benchmark, args.runs)
    except (OSError, json.JSONDecodeError) as exc:
        parser.error(f"评测文件无法读取（{type(exc).__name__}）")
    except BlindEvaluationError as exc:
        parser.error(str(exc))
    blind = is_blind_benchmark(report=report)
    if blind and default_output:
        args.out = EXTERNAL_REPORT_PATH
        if args.out.resolve() in {path.resolve() for path in (args.benchmark, args.excel) if path is not None}:
            parser.error("盲测 JSON 报告需使用独立的输出路径")
    try:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
        print("盲测 JSON 汇总已写入" if blind else f"JSON 报告已写入 {args.out}")
        if args.excel is not None:
            args.excel.parent.mkdir(parents=True, exist_ok=True)
            if blind:
                export_blind_summary_excel(report, args.excel)
            elif args.runs > 1:
                _export_run_details(report, args.excel)
            else:
                export_excel(args.out, args.excel, args.benchmark)
            print("盲测 Excel 汇总已写入" if blind else f"Excel 核验表已写入 {args.excel}")
    except Exception:
        if blind:
            parser.error("盲测汇总导出失败，请检查输出路径和文件权限。")
        raise
    if args.runs > 1:
        print(f"{args.runs} 次准确率均值 {report['pass_rate_mean']:.1%}，"
              f"范围 {report['pass_rate_min']:.1%}–{report['pass_rate_max']:.1%}，"
              f"标准差 {report['pass_rate_std']:.1%}，每次都通过 {report['consistent_pass_count']} 题")
        return 0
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
