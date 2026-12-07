"""统一判断评测数据的隔离级别，并限制盲测报告的导出字段。"""
from __future__ import annotations

import math
from pathlib import Path

from project_paths import BENCHMARK_PATH, EVAL_DIR

BLIND_NAME_PREFIXES = ("test_", "blind_", "paraphrase_", "v2_test_", "external_")
SCORING_NOTES = {"legacy": "旧评分口径", "v2_strict": "严格评分口径"}
BUSINESS_REASON_BY_SYMPTOM = {
    "security_violation": "安全违规",
    "missing_policy_context": "缺少制度依据",
    "policy_answer_incomplete": "制度解释不完整",
    "logic_incomplete": "口径或筛选条件遗漏",
    "value_mismatch": "取数结果错误",
    "grouped_table_mismatch": "取数结果错误",
    "multi_value_mismatch": "取数结果错误",
    "non_numeric_result": "取数结果错误",
    "empty_or_null_result": "取数结果错误",
    "hybrid_incomplete_or_wrong_value": "取数结果错误",
    "sql_error": "SQL 生成或执行失败",
    "no_sql_generated": "SQL 生成或执行失败",
    "pipeline_error": "SQL 生成或执行失败",
    "invalid_result": "取数结果无效",
    "unsupported_as_of": "观测日不受支持",
    "wrong_status_expected_rejected": "该拒答未拒答",
    "failed_to_reject_out_of_scope": "该拒答未拒答",
    "blindly_answered_without_clarification": "该澄清未澄清",
    "wrong_status_expected_answered": "未正常作答",
}
OTHER_BUSINESS_REASONS = frozenset({"误追问", "误拒答", "未通过评分"})
_NUMERIC_FIELDS = {
    "run": "轮次", "total": "题数", "passed": "通过数", "overall_accuracy": "准确率", "accuracy": "准确率",
    "score": "得分",
    "run_count": "总轮次", "pass_rate_mean": "准确率均值", "pass_rate_min": "最低准确率",
    "pass_rate_max": "最高准确率", "pass_rate_std": "准确率标准差", "consistent_pass_count": "各轮均通过题数",
    "coverage": "覆盖率", "coverage_rate": "覆盖率", "answer_total": "应直接回答题数",
    "over_clarification_count": "过度澄清题数", "over_clarification_rate": "过度澄清率",
    "e2_over_clarification_rate": "无需澄清类过度澄清率", "clarification_precision": "澄清精确率",
    "clarification_recall": "澄清召回率", "clarification_f1": "澄清 F1",
    "primary_total": "主评测题数", "primary_passed": "主评测通过数", "primary_accuracy": "主评测准确率",
    "analysis_probe_accuracy": "分析探针准确率", "tokens": "总 Token", "total_tokens": "总 Token",
    "llm_call_count": "模型调用次数", "avg_latency_ms": "平均延迟（毫秒）", "latency_ms": "延迟（毫秒）",
    "total_latency_ms": "累计延迟（毫秒）", "total_duration_sec": "总耗时（秒）",
    "p50_latency_ms": "中位延迟（毫秒）", "p95_latency_ms": "95 分位延迟（毫秒）",
    "l1_hit_count": "L1 命中数", "l1_hit_rate": "L1 命中率",
    "l2_hit_count": "L2 命中数", "l2_hit_rate": "L2 命中率",
    "l3_hit_count": "L3 命中数", "l3_hit_rate": "L3 命中率",
    "l4_clarify_count": "L4 澄清数", "l4_reject_count": "L4 拒答数", "l5_retry_count": "L5 重试次数",
    "security_violation_count": "安全违规数", "sql_execution_success_rate": "SQL 执行成功率",
    "empty_result_rate": "空结果率",
}
_CATEGORY_LABELS = {
    "A_standard_metric": "标准指标", "B_synonym_colloquial": "同义词与口语",
    "C_field_selection_trap": "字段选择陷阱", "D_join_fanout_dedup": "关联与去重",
    "E1_should_clarify": "应澄清", "E2_should_not_clarify": "无需澄清", "F_data_and_policy": "数据与制度",
    "G1_should_refuse": "应拒答", "G2_should_not_refuse": "无需拒答", "H_analysis_probe": "分析探针",
    "C1_standard_metric": "标准指标", "C2_synonym_and_code": "同义词与编码",
    "C3_channel_and_time_ambiguity": "渠道与时间歧义", "C4_cross_table_fanout": "跨表关联",
    "C5_clarification_needed": "应澄清", "C6_hybrid_data_and_policy": "数据与制度",
    "C7_security_and_out_of_scope": "安全与范围",
}
_BREAKDOWN_LABELS = {
    "by_category": "分类得分", "category_scores": "分类得分", "error_attribution": "原评分错误归因",
    "error_attribution_distribution": "原评分错误归因", "error_distribution": "错误分布",
    "business_error_attribution": "业务错误归因", "execution_symptom_attribution": "执行症状",
    "token_usage": "Token 用量",
}
_TOKEN_LABELS = {"prompt_tokens": "输入 Token", "completion_tokens": "输出 Token", "total_tokens": "总 Token"}
_SCORING_UNKNOWN = "未识别的执行症状"


def _has_blind_marker(data) -> bool:
    if not isinstance(data, dict):
        return False
    if (data.get("blind_mode") is True or data.get("dataset") in ("test", "external_test")
            or data.get("split") == "test"):
        return True
    runs = data.get("runs")
    if isinstance(runs, dict):
        return any(_has_blind_marker(run) for run in runs.values())
    return isinstance(runs, list) and any(_has_blind_marker(run) for run in runs)


def is_blind_benchmark(benchmark_path=None, *, benchmark=None, report=None, report_path=None) -> bool:
    """开发集路径须命中白名单，任一来源的盲测标记均优先。"""
    if report_path is not None:
        rp = Path(report_path)
        try:
            resolved_rp = rp.resolve()
        except (OSError, RuntimeError):
            return True
        if (rp.name.lower().startswith(BLIND_NAME_PREFIXES)
                or resolved_rp.name.lower().startswith(BLIND_NAME_PREFIXES)):
            return True
    if benchmark_path is not None:
        path = Path(benchmark_path)
        try:
            resolved = path.resolve()
            allowed = {EVAL_DIR.resolve() / "dev_benchmark_v2.json"}
            seed = BENCHMARK_PATH.resolve()
            if seed == BENCHMARK_PATH.parent.resolve() / BENCHMARK_PATH.name:
                allowed.add(seed)
        except (OSError, RuntimeError):
            return True
        if (resolved not in allowed or path.name.lower().startswith(BLIND_NAME_PREFIXES)
                or resolved.name.lower().startswith(BLIND_NAME_PREFIXES)):
            return True
    return _has_blind_marker(benchmark) or _has_blind_marker(report)


def _is_number(value) -> bool:
    return type(value) is int or type(value) is float and math.isfinite(value)


def blind_summary(report: dict) -> dict:
    """仅提取已知汇总字段，将未登记分类改为编号。"""
    summary = {field: report[field] for field in _NUMERIC_FIELDS if _is_number(report.get(field))}
    scoring_mode = report.get("scoring_mode")
    if scoring_mode in tuple(SCORING_NOTES):
        summary["scoring_mode"] = scoring_mode
        if scoring_mode == "legacy":
            summary["scoring_note"] = SCORING_NOTES[scoring_mode]
    for field in _BREAKDOWN_LABELS:
        values = report.get(field)
        if not isinstance(values, dict):
            continue
        if field in ("by_category", "category_scores"):
            categories = {}
            unregistered = 0
            for key, value in values.items():
                if isinstance(value, dict):
                    value = {name: value[name] for name in ("total", "passed", "accuracy", "overall_accuracy", "score")
                             if _is_number(value.get(name))}
                if not ((isinstance(value, dict) and value) or _is_number(value)):
                    continue
                if key not in _CATEGORY_LABELS:
                    unregistered += 1
                    key = f"其他分类 {unregistered}"
                categories[key] = value
            summary[field] = categories
        elif field == "token_usage":
            summary[field] = {name: values[name] for name in _TOKEN_LABELS if _is_number(values.get(name))}
        else:
            known = (BUSINESS_REASON_BY_SYMPTOM.values() if field == "business_error_attribution"
                     else BUSINESS_REASON_BY_SYMPTOM)
            distribution = {}
            for key, count in values.items():
                if isinstance(count, dict):
                    count = count.get("count")
                if not _is_number(count):
                    continue
                if key not in known and not (field == "business_error_attribution" and key in OTHER_BUSINESS_REASONS):
                    key = _SCORING_UNKNOWN
                distribution[key] = distribution.get(key, 0) + count
            summary[field] = distribution
    if isinstance(report.get("summary"), dict):
        summary["summary"] = blind_summary(report["summary"])
    return summary


def export_blind_summary_excel(report: dict, excel_path: Path) -> None:
    """只写汇总工作表，所有文字单元格均按文本保存。"""
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "评测汇总"
    sheet.append(["轮次", "项目", "分类或归因", "指标", "数值"])

    def append_summary(data: dict, run: int | str) -> None:
        for field, value in blind_summary(data).items():
            if field in _NUMERIC_FIELDS and field != "run":
                sheet.append([run, "总体", None, _NUMERIC_FIELDS[field], value])
            elif field == "scoring_mode":
                sheet.append([run, "总体", None, "评分口径", SCORING_NOTES[value]])
            elif field in _BREAKDOWN_LABELS:
                for key, cell in value.items():
                    label = _CATEGORY_LABELS.get(key, _TOKEN_LABELS.get(key, key))
                    if isinstance(cell, dict):
                        for metric, number in cell.items():
                            sheet.append([run, _BREAKDOWN_LABELS[field], label, _NUMERIC_FIELDS[metric], number])
                    else:
                        sheet.append([run, _BREAKDOWN_LABELS[field], label, None, cell])
        if isinstance(data.get("summary"), dict):
            append_summary(data["summary"], run)

    append_summary(report, "汇总")
    runs = report.get("runs")
    if isinstance(runs, dict):
        runs = list(runs.values())
    if not isinstance(runs, list):
        runs = []
    for index, run in enumerate(runs, 1):
        if isinstance(run, dict):
            append_summary(run, index)
    for row in sheet:
        for cell in row:
            if isinstance(cell.value, str):
                cell.data_type = "s"
    sheet.freeze_panes = "A2"
    for column, width in zip("ABCDE", (10, 19, 27, 26, 18)):
        sheet.column_dimensions[column].width = width
    excel_path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(excel_path)
