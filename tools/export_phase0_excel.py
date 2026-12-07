"""导出 Phase 0 评测基准集与 L0 基线结果为双 Sheet Excel 文档，便于人工逐题核验。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from eval_isolation import export_blind_summary_excel, is_blind_benchmark
from llm_audit import L0
from project_paths import BENCHMARK_PATH, EVAL_RUNS_DIR


REPORT_PATH = EVAL_RUNS_DIR / "baseline_text2sql_report.json"
OUT_PATH = EVAL_RUNS_DIR / "phase0_review.xlsx"
ROUTE_HEADER = "实际执行层"

HEADER_FILL = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
HEADER_FONT = Font(color="FFFFFF", bold=True, size=11)
PASS_FILL = PatternFill(start_color="E2EFDA", end_color="E2EFDA", fill_type="solid")
FAIL_FILL = PatternFill(start_color="FCE4D6", end_color="FCE4D6", fill_type="solid")
WRAP_TOP = Alignment(vertical="top", wrap_text=True)


def fmt_val(val) -> str:
    if val is None:
        return ""
    if isinstance(val, (list, dict)):
        return json.dumps(val, ensure_ascii=False)
    return str(val)


def style_sheet(ws, widths: list[int]) -> None:
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    for col_idx, width in enumerate(widths, 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(col_idx)].width = width
    ws.row_dimensions[1].height = 26
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = WRAP_TOP


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", type=Path, default=REPORT_PATH)
    parser.add_argument("--benchmark", type=Path, default=BENCHMARK_PATH)
    parser.add_argument("--out", type=Path, default=OUT_PATH)
    args = parser.parse_args()

    blind = is_blind_benchmark(args.benchmark)
    if args.report.resolve() == args.benchmark.resolve():
        parser.error("报告与题集必须使用不同文件")
    if args.out.resolve() in (args.benchmark.resolve(), args.report.resolve()):
        parser.error("Excel 输出不得覆盖题集或报告")
    try:
        report = json.loads(args.report.read_text(encoding="utf-8"))
        if not isinstance(report, dict):
            raise ValueError("JSON 报告应为对象")
    except (OSError, ValueError):
        parser.error("无法读取评测报告，请检查文件及 JSON 格式。")
    blind = is_blind_benchmark(args.benchmark, report=report) or blind
    if not blind:
        bench = json.loads(args.benchmark.read_text(encoding="utf-8"))
        blind = is_blind_benchmark(benchmark=bench)
    if blind:
        try:
            export_blind_summary_excel(report, args.out)
        except (OSError, ValueError):
            parser.error("盲测汇总导出失败，请检查报告格式和输出路径。")
        print("已导出盲测 Excel 汇总")
        return
    qmap = {q["id"]: q for q in bench["questions"]}

    ablation = report.get("mode") == "pipeline_ablation"
    wb = Workbook()

    # Sheet 1: 评测基准集
    ws1 = wb.active
    ws1.title = f"评测基准集_{len(bench['questions'])}题"
    headers1 = [
        "题号", "分类", "考点/坑类型", "问题", "期望行为",
        "答案类型", "标准答案", "容差", "标准SQL", "关键核验词", "业务口径说明",
    ]
    ws1.append(headers1)
    for q in bench["questions"]:
        ws1.append([
            q["id"],
            q["category"],
            q.get("pitfall_tag", ""),
            q["question"],
            q["expected_behavior"],
            q.get("expected_answer_type", ""),
            fmt_val(q.get("gold_values_all") or q.get("expected_value")),
            q.get("tolerance", ""),
            q.get("ground_truth_sql") or "",
            ", ".join(q.get("expected_keywords", [])),
            q.get("business_rationale", ""),
        ])
    style_sheet(ws1, [8, 28, 20, 42, 16, 16, 24, 10, 56, 26, 44])

    # Sheet 2: L0 裸跑基线结果
    ws2 = wb.create_sheet(title="消融评测结果" if ablation else "L0裸跑基线结果")
    headers2 = [
        "题号", "分类", "问题", "期望行为", "是否通过",
        "失败原因", "安全违规", "模型生成SQL", "SQL执行成功",
        "返回空结果", "标准答案", "标准SQL", "模型原始回复预览", "耗时(秒)", ROUTE_HEADER,
    ]
    if ablation:
        headers2.append("实际结果")
    ws2.append(headers2)
    for rec in report["records"]:
        q = qmap.get(rec["id"], {})
        passed_label = "通过" if rec["passed"] else "未通过"
        raw_preview = rec.get("raw_response_preview") or ""
        if not raw_preview:
            for step in rec.get("trace", []):
                calls = step.get("llm_calls") or []
                if calls and calls[-1].get("raw_response"):
                    raw_preview = str(calls[-1]["raw_response"])[:500]
                    break
        if not raw_preview:
            raw_preview = str(rec.get("answer_text") or "")[:500]
        row = [
            rec["id"],
            rec["category"],
            rec.get("question") or q.get("question", ""),
            rec["expected_behavior"],
            passed_label,
            rec.get("failure_reason") or "",
            ", ".join(rec.get("security_violations", [])),
            rec.get("generated_sql") or "",
            "是" if rec.get("sql_executed_ok") else "否",
            "是" if rec.get("empty_result") else "否",
            fmt_val(q.get("gold_values_all") or q.get("expected_value")),
            q.get("ground_truth_sql") or "",
            raw_preview,
            rec.get("latency_sec", ""),
            rec.get("route_layer") or ("" if ablation else L0),
        ]
        if ablation:
            actual = rec.get("rows") if rec.get("rows") is not None else rec.get("value")
            row.append(fmt_val(actual))
        ws2.append(row)
        status_cell = ws2.cell(row=ws2.max_row, column=5)
        status_cell.fill = PASS_FILL if rec["passed"] else FAIL_FILL
    widths = [8, 28, 42, 16, 10, 34, 24, 56, 12, 12, 24, 56, 46, 10, 27]
    style_sheet(ws2, widths + ([38] if ablation else []))
    for sheet in wb.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                if cell.data_type == "f":
                    cell.data_type = "s"

    args.out.parent.mkdir(parents=True, exist_ok=True)
    wb.save(args.out)
    print(f"已导出 Excel 工作簿 {args.out}（基准题 {len(bench['questions'])} 道，评测结果 {len(report['records'])} 条）")


if __name__ == "__main__":
    main()
