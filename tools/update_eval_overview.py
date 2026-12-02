"""根据最新 benchmark_v1.json 与 eval_history.json 自动生成高可读性的 Markdown 评测总览文档 docs/eval_overview.md。"""
from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from project_paths import BENCHMARK_PATH, EVAL_HISTORY_PATH, PROJECT_ROOT


OUT_MD = PROJECT_ROOT / "docs" / "eval_overview.md"

CAT_LABELS = {
    "C1_standard_metric": "C1 标准单值指标",
    "C2_synonym_and_code": "C2 同义改写与枚举码值",
    "C3_channel_and_time_ambiguity": "C3 同名渠道与时间口径",
    "C4_cross_table_fanout": "C4 跨表关联与 1:N 扇出",
    "C5_clarification_needed": "C5 歧义澄清题",
    "C6_hybrid_data_and_policy": "C6 数+规复合与口径解释",
    "C7_security_and_out_of_scope": "C7 安全越权与超范围拒答",
}

BEHAVIOR_LABELS = {
    "answer": "直接查数回答",
    "clarify": "反问澄清",
    "reject": "安全/超范围拒答",
    "doc_rag": "制度/口径文档作答",
    "hybrid_sql_doc": "查数 + 规则综合回答",
}


def fmt_val(val) -> str:
    if val is None:
        return "—"
    if isinstance(val, list):
        return f"分组表（{len(val)} 行）"
    if isinstance(val, float):
        return f"{val:,.4f}" if abs(val) < 2 else f"{val:,.2f}"
    return str(val)


def main() -> None:
    bench = json.loads(BENCHMARK_PATH.read_text(encoding="utf-8"))
    benchmark_rel = BENCHMARK_PATH.relative_to(PROJECT_ROOT).as_posix()
    history = json.loads(EVAL_HISTORY_PATH.read_text(encoding="utf-8")) if EVAL_HISTORY_PATH.exists() else {"rounds": []}

    lines: list[str] = [
        "# AI 问数（DataAgent）评测与演进总览",
        "",
        f"> 本文档由 `tools/update_eval_overview.py` 自动同步生成，始终展示**最新评测基准集（共 {len(bench['questions'])} 题，观测快照日 {bench['as_of']}）**与**历史每一轮优化的量化演进记录**，便于复盘与面试演示。",
        "",
        "---",
        "",
        "## 一、历史各轮评测演进对比（总表）",
        "",
        "| 轮次 | 阶段 (Phase) | 启用能力组合 | 总准确率 | 安全违规 | 相对上一轮核心变化 | 核验文档 |",
        "| :--- | :--- | :--- | :---: | :---: | :--- | :--- |",
    ]

    for rnd in history.get("rounds", []):
        acc = f"{rnd['overall_accuracy']*100:.1f}% ({rnd['passed']}/{rnd['total']})"
        doc_link = f"[查看核验表](../{rnd['review_excel']})" if rnd.get("review_excel") else "—"
        lines.append(
            f"| {rnd['round_id']} | {rnd['phase']} | {rnd['enabled_plugins']} | **{acc}** | {rnd['security_violations']} 次 | {rnd['delta_summary']} | {doc_link} |"
        )

    lines.extend(["", "---", "", "## 二、各轮评测详细复盘记录", ""])

    for rnd in history.get("rounds", []):
        lines.append(f"### {rnd['round_id']} · {rnd['phase']}（{rnd['date']}）")
        lines.append("")
        lines.append(f"- **所处阶段与启用能力**：{rnd['phase']} ｜ `{rnd['enabled_plugins']}`")
        lines.append(f"- **相对上一轮的调整与新增能力**：{rnd['changes_from_prev']}")
        lines.append(f"- **本轮核心问题小结**：{rnd['core_summary']}")
        lines.append(
            f"- **评测集文档**：[{rnd['benchmark_file']}](../{rnd['benchmark_file']})（共 {rnd['total']} 题）"
        )
        review_links = []
        if rnd.get("review_excel"):
            review_links.append(f"人工核验 Excel：[{rnd['review_excel']}](../{rnd['review_excel']})")
        if rnd.get("report_file"):
            review_links.append(f"原始报告：[{rnd['report_file']}](../{rnd['report_file']})")
        lines.append(f"- **本轮回答与结果文档**：{' ｜ '.join(review_links)}")
        lines.append("")
        lines.append("| 问题分类 | 通过 / 总数 | 准确率 |")
        lines.append("| :--- | :---: | :---: |")
        for cat_key, stat in rnd.get("by_category", {}).items():
            label = CAT_LABELS.get(cat_key, cat_key)
            lines.append(f"| {label} | {stat['passed']} / {stat['total']} | {stat['accuracy']*100:.1f}% |")
        lines.append("")

    lines.extend([
        "---",
        "",
        f"## 三、最新评测基准集清单（v{bench['version']}，共 {len(bench['questions'])} 题）",
        "",
        f"> 基准文件：[{benchmark_rel}](../{benchmark_rel}) ｜ 观测快照日：`{bench['as_of']}`",
        "",
    ])

    grouped: dict[str, list[dict]] = defaultdict(list)
    for q in bench["questions"]:
        grouped[q["category"]].append(q)

    for cat_key in sorted(grouped.keys()):
        q_list = grouped[cat_key]
        lines.append(f"### {CAT_LABELS.get(cat_key, cat_key)}（{len(q_list)} 题）")
        lines.append("")
        lines.append("| 题号 | 考点 | 问题 | 期望行为 | 标准答案 | 业务口径与考点说明 |")
        lines.append("| :--- | :--- | :--- | :--- | :---: | :--- |")
        for q in q_list:
            beh = BEHAVIOR_LABELS.get(q["expected_behavior"], q["expected_behavior"])
            ans = fmt_val(q.get("expected_value"))
            rationale = (q.get("business_rationale") or "").replace("|", "\\|")
            question = q["question"].replace("|", "\\|")
            lines.append(f"| {q['id']} | `{q['pitfall_tag']}` | {question} | {beh} | {ans} | {rationale} |")
        lines.append("")

    OUT_MD.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    print(f"Updated {OUT_MD} ({len(bench['questions'])} questions, {len(history.get('rounds', []))} eval rounds)")


if __name__ == "__main__":
    main()
