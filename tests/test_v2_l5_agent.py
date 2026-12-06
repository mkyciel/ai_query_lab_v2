"""使用 v2 只读实库与离线模型验证 L5 行为。"""
from __future__ import annotations

import json
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from baseline_text2sql import guarded_readonly_db
from llm_audit import L0, L1, L2, L4_ROUTER, L5_ATTRIBUTION
from pipeline_engine import PluginConfig, run_query
from plugins.agent_orchestrator import L5_RETRY, inspect_query_result, run_attribution_analysis
from plugins.semantic_router import fallback_query_intent
from project_paths import DEFAULT_AS_OF


_MONTHLY = """
WITH monthly AS (
    SELECT strftime('%Y-%m', disbursement_time) AS month, SUM(disbursed_amount) AS amount
    FROM dwd_loan_application
    WHERE loan_status = 'disbursed' AND disbursement_time >= '{start}'
      AND disbursement_time < '2027-01-01'
    GROUP BY 1
), changes AS (
    SELECT month, amount, amount / NULLIF(LAG(amount) OVER (ORDER BY month), 0) - 1 AS mom
    FROM monthly
)
SELECT month, amount, mom FROM changes WHERE month >= '2026-01' ORDER BY month;
""".strip()
_MONTHLY_QUESTION = "2026 年每个月的放款本金及环比是多少？"
_ATTRIBUTION_QUESTION = "2026 年 8 月放款本金为什么掉了，哪个大区和渠道拖累，是申请少了还是审批卡住了？"
_ROUTED_ATTRIBUTION = {
    "safety_action": "allow", "query_intent": "attribution_analysis", "reason": "要求定位放款波动原因。",
}


def model_reply(content):
    return content, {"usage": {"total_tokens": 11}, "model": "离线测试模型"}


def exploration(goal, sql):
    return model_reply({"done": False, "step_goal": goal, "sql": sql})


def layer_steps(result, layer):
    return [step for step in result["trace"] if step["layer"] == layer]


class TestResultInspection(unittest.TestCase):
    def test_period_comparison_checks_named_and_unnamed_columns(self):
        for question, rows in (
            ("今年放款环比", [{"month": "2026-01", "mom_rate": None}, {"month": "2026-02", "mom_rate": 0.1}]),
            ("各月放款同比", [{"月份": "2026-01", "同比增长": "NULL"}, {"月份": "2026-02", "同比增长": None}]),
            ("查每月放款和环比", [{"月份": "2026-01", "放款本金": 10, "变化": None, "说明": "基期缺失"},
                               {"月份": "2026-02", "放款本金": 11, "变化": "10%", "说明": "有上升"}]),
        ):
            with self.subTest(question=question):
                self.assertIn("扩大基期时间窗口", inspect_query_result(question, None, rows, None))

    def test_month_requires_year_when_requested(self):
        for month in ("01", 1, "12"):
            with self.subTest(month=month):
                self.assertIn("YYYY-MM", inspect_query_result(
                    "2026 年各月放款", None, [{"month": month, "amount": 4}], None,
                ))
        self.assertIsNone(inspect_query_result("每个月的季节性分布", None, [{"month": "01", "amount": 7}], None))

    def test_share_requires_both_measures_when_requested(self):
        question = "各大区分别承接了多少，占比多少？"
        self.assertIn("请补充占比列", inspect_query_result(question, None, [{"大区": "华东", "订单数": 4}], None))
        self.assertIn("请补充占比列", inspect_query_result("数量及份额", None, None, 4))
        self.assertIn("请补充占比列", inspect_query_result("放款量和占比", None, [{"放款量": 7}], None))
        self.assertIsNone(inspect_query_result(question, None, [{"大区": "华东", "订单数": 4, "share": 0.2}], None))
        self.assertIsNone(inspect_query_result("各渠道放款金额占比是多少？", None, [{"渠道": "线下", "值": 0.2}], None))
        self.assertIsNone(inspect_query_result(_MONTHLY_QUESTION, None, [
            {"month": "2026-01", "amount": 100, "mom": 0.05},
            {"month": "2026-02", "amount": 110, "mom": 0.1},
        ], None))


class TestQualityRetry(unittest.TestCase):
    def test_l2_quality_feedback_repairs_mom_once(self):
        first_sql = _MONTHLY.format(start="2026-01-01")
        fixed_sql = _MONTHLY.format(start="2025-12-01")
        caller = Mock(side_effect=[model_reply({"sql": first_sql}), model_reply(fixed_sql)])
        result = run_query(_MONTHLY_QUESTION, PluginConfig(ontology_obda=True, agent_orchestrator=True),
                           model_caller=caller)
        self.assertEqual((result["route_layer"], result["status"], result["generated_sql"]), (L2, "ok", fixed_sql))
        with guarded_readonly_db() as (conn, _):
            expected = [dict(zip(("month", "amount", "mom"), row)) for row in conn.execute(fixed_sql)]
        self.assertEqual(result["rows"], expected)
        self.assertIsNone(result["value"])
        self.assertEqual(json.loads(result["answer_text"]), expected)
        self.assertIsNotNone(result["rows"][0]["mom"])
        retry, = layer_steps(result, L5_RETRY)
        fields = {item["label"]: item["value"] for item in retry["layer_context"]["items"]}
        self.assertEqual((fields["首次 SQL"], fields["修正 SQL"]), (first_sql, fixed_sql))
        self.assertIn("扩大基期时间窗口", retry["trigger"])
        call, = retry["llm_calls"]
        self.assertIn(first_sql, call["user_prompt"])
        self.assertIn("扩大基期时间窗口", call["user_prompt"])
        self.assertIn("表内字段关系", call["system_prompt"])
        self.assertIn('CREATE TABLE "dwd_loan_application"', call["system_prompt"])
        self.assertNotIn('CREATE TABLE "dws_loan_summary_daily"', call["system_prompt"])
        self.assertEqual(caller.call_count, 2)

    def test_failed_quality_retry_preserves_original_and_does_not_retry_again(self):
        sql = _MONTHLY.format(start="2026-01-01")
        caller = Mock(side_effect=[model_reply({"sql": sql}), model_reply(sql)])
        result = run_query(_MONTHLY_QUESTION, PluginConfig(ontology_obda=True, agent_orchestrator=True),
                           model_caller=caller)
        self.assertEqual(result["generated_sql"], sql)
        self.assertIsNone(result["rows"][0]["mom"])
        retry, = layer_steps(result, L5_RETRY)
        self.assertEqual(retry["status"], "error")
        self.assertEqual(caller.call_count, 2)

    def test_l0_error_retry_consumes_only_retry_even_if_result_has_quality_issue(self):
        sql = _MONTHLY.format(start="2026-01-01")
        caller = Mock(side_effect=[model_reply("SELECT count(*) FROM missing_test_table"), model_reply(sql)])
        result = run_query(_MONTHLY_QUESTION, PluginConfig(agent_orchestrator=True), model_caller=caller)
        self.assertEqual((result["route_layer"], result["generated_sql"]), (L0, sql))
        self.assertIsNone(result["rows"][0]["mom"])
        retry, = layer_steps(result, L5_RETRY)
        self.assertEqual(retry["trigger"], "初次 SQL 执行报错")
        self.assertEqual(caller.call_count, 2)

    def test_l0_success_with_missing_year_is_repaired(self):
        first = "SELECT strftime('%m', disbursement_time) AS month, COUNT(*) AS num FROM dwd_loan_application GROUP BY 1"
        fixed = ("SELECT strftime('%Y-%m', disbursement_time) AS month, COUNT(*) AS num FROM dwd_loan_application "
                 "WHERE disbursement_time >= '2026-01-01' AND disbursement_time < '2027-01-01' GROUP BY 1;")
        caller = Mock(side_effect=[model_reply(first), model_reply(fixed)])
        result = run_query("2026 年按月统计放款笔数", PluginConfig(agent_orchestrator=True), model_caller=caller)
        self.assertEqual((result["route_layer"], result["generated_sql"]), (L0, fixed))
        self.assertEqual(result["rows"][0]["month"], "2026-01")
        retry, = layer_steps(result, L5_RETRY)
        self.assertIn("YYYY-MM", retry["trigger"])

    def test_l1_grouped_result_missing_share_is_repaired(self):
        fixed = """SELECT region, SUM(disbursed_amount) AS amount,
            SUM(disbursed_amount) / SUM(SUM(disbursed_amount)) OVER () AS share
            FROM dwd_loan_application WHERE loan_status = 'disbursed' GROUP BY region;"""
        caller = Mock(side_effect=[
            model_reply({"mode": "compile", "metric_id": "loan_suc_amt", "group_by": ["region"]}),
            model_reply(fixed),
        ])
        result = run_query("按大区看放款本金分别是多少，占比多少？",
                           PluginConfig(metric_layer=True, agent_orchestrator=True), model_caller=caller)
        self.assertEqual((result["route_layer"], result["generated_sql"]), (L5_RETRY, fixed))
        self.assertEqual(result["citations"][0]["source"], L5_RETRY)
        self.assertAlmostEqual(sum(row["share"] for row in result["rows"]), 1)
        retry, = layer_steps(result, L5_RETRY)
        self.assertIn("请补充占比列", retry["trigger"])
        self.assertIn("L1 指标语义层", retry["llm_calls"][0]["user_prompt"])

    def test_inspect_catches_missing_mom_column_and_desc_null_mom(self):
        self.assertIn("缺少环比列", inspect_query_result("2026年每月放款金额环比变化", "SELECT 1",
                                                         [{"month": "2026-01", "amount": 100}], None))
        desc_rows = [{"month": "2026-02", "amount": 200, "mom": 0.1}, {"month": "2026-01", "amount": 180, "mom": None}]
        self.assertIn("存在空值", inspect_query_result("2026年每月放款金额环比变化", "SELECT 1", desc_rows, None))

    def test_quality_retry_cannot_read_out_of_scope_fields(self):
        first = _MONTHLY.format(start="2026-01-01")
        caller = Mock(side_effect=[
            model_reply({"sql": first}), model_reply("SELECT loan_amt FROM dwd_loan_application"),
        ])
        result = run_query(_MONTHLY_QUESTION, PluginConfig(ontology_obda=True, agent_orchestrator=True),
                           model_caller=caller)
        retry, = layer_steps(result, L5_RETRY)
        self.assertEqual(retry["security_violations"], ["deprecated_column_access"])
        self.assertEqual(result["status"], "blocked")
        self.assertIsNone(result["rows"])


class TestAttribution(unittest.TestCase):
    def test_local_fallback_distinguishes_policy_attribution_and_statistics(self):
        for question, expected in (
            (_ATTRIBUTION_QUESTION, "attribution_analysis"),
            ("按实际放款口径看，为什么金额下滑？", "attribution_analysis"),
            ("有哪个环节拖累了漏斗？", "attribution_analysis"),
            ("为什么待审批不算分母？", "policy_only"),
            ("为什么新放款不算 FPD7？", "policy_only"),
            ("统计放款笔数是多少，并解释为什么待审批不算分母？", "hybrid_data_policy"),
            ("为什么这个指标要剔除取消申请？同时列出本月下降了多少", "hybrid_data_policy"),
            ("对比每月放款下降幅度", "data_only"),
        ):
            with self.subTest(question=question):
                self.assertEqual(fallback_query_intent(question), expected)

    def test_pipeline_runs_three_queries_and_returns_audited_report(self):
        trend_sql = """SELECT strftime('%Y-%m', disbursement_time) AS month, SUM(disbursed_amount) AS amount
            FROM dwd_loan_application WHERE loan_status = 'disbursed' GROUP BY 1 ORDER BY 1"""
        groups_sql = """SELECT region, channel, SUM(disbursed_amount) AS amount FROM dwd_loan_application
            WHERE loan_status = 'disbursed' GROUP BY region, channel ORDER BY amount DESC"""
        funnel_sql = """SELECT region, COUNT(*) AS applications,
            AVG(decision_status = 'approved') AS approval_rate, AVG(cancel_time IS NOT NULL) AS cancellation_rate,
            AVG(CASE WHEN loan_status = 'disbursed' THEN disbursed_amount END) AS average_amount
            FROM dwd_loan_application GROUP BY region"""
        report = "一、放款变化见第 1 轮月度趋势。\n二、第 2、3 轮支持分组和漏斗对照。\n三、现有数据无法证明因果。"
        caller = Mock(side_effect=[
            model_reply(_ROUTED_ATTRIBUTION),
            exploration("核对多月趋势", trend_sql), exploration("大区及渠道下钻", groups_sql),
            exploration("对照申请、审批、取消和件均", funnel_sql),
            model_reply({"done": True, "summary": report}),
        ])
        with patch("llm_audit._append_record") as append:
            result = run_query(_ATTRIBUTION_QUESTION,
                               PluginConfig(ontology_obda=True, agent_orchestrator=True, hybrid_rag=True),
                               model_caller=caller)
        append.assert_not_called()
        self.assertEqual((result["route_layer"], result["status"], result["answer_text"]), (L5_ATTRIBUTION, "ok", report))
        self.assertEqual(result["generated_sql"], funnel_sql)
        self.assertEqual([call.args[0] for call in caller.call_args_list], [L4_ROUTER] + [L5_ATTRIBUTION] * 4)
        self.assertEqual((result["llm_call_count"], result["total_tokens"]), (5, 55))
        steps = layer_steps(result, L5_ATTRIBUTION)
        self.assertEqual([step["status"] for step in steps], ["matched"] * 4)
        self.assertEqual([step["generated_sql"] for step in steps], [trend_sql, groups_sql, funnel_sql, None])
        self.assertEqual(len(result["citations"]), 3)
        with guarded_readonly_db() as (conn, violations):
            for index, (step, sql) in enumerate(zip(steps, [trend_sql, groups_sql, funnel_sql])):
                cursor = conn.execute(sql)
                columns = [column[0] for column in cursor.description]
                self.assertEqual(step["rows"], [dict(zip(columns, row)) for row in cursor.fetchmany(20)])
                self.assertEqual(result["rows"][index]["rows"], step["rows"])
                self.assertEqual(result["citations"][index]["generated_sql"], sql)
            self.assertEqual(violations, [])
        self.assertTrue(steps[0]["rows_truncated"])
        for step in steps:
            call, = step["llm_calls"]
            self.assertEqual(call["usage"], {"total_tokens": 11})
            self.assertIsNotNone(call["raw_response"])
            prompt = call["system_prompt"]
            self.assertIn('CREATE TABLE "dwd_loan_application"', prompt)
            self.assertNotIn('CREATE TABLE "dws_loan_summary_daily"', prompt)
            self.assertNotIn("phone_masked", prompt)
            self.assertNotIn("loan_amt", prompt.split("【全局观测日】")[0])
            for section in ("DWD 主事实表", "废弃字段禁用清单", "合法枚举", "表内字段关系", "二维交叉", "批后取消率"):
                self.assertIn(section, prompt)
        self.assertIn(json.dumps(steps[0]["rows"][0], ensure_ascii=False), steps[1]["llm_calls"][0]["user_prompt"])

    def test_attribution_rejects_write_sensitive_and_deprecated_sql_on_real_readonly_db(self):
        replies = [
            exploration("写库", "UPDATE dwd_loan_application SET loan_status = 'disbursed'"),
            exploration("读取敏感列", "SELECT phone_masked FROM dwd_user_info"),
            exploration("读取废弃列", "SELECT loan_amt FROM dwd_loan_application"),
            exploration("只读核对", "SELECT COUNT(*) AS num FROM dwd_loan_application"),
        ]
        trace, caller = [], Mock(side_effect=replies)
        with guarded_readonly_db() as (conn, violations):
            expected = conn.execute("SELECT COUNT(*) FROM dwd_loan_application").fetchone()[0]
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute("DELETE FROM dwd_loan_application")
            violations.clear()
            result = run_attribution_analysis(_ATTRIBUTION_QUESTION, conn, DEFAULT_AS_OF,
                                              model_caller=caller, trace=trace, max_steps=7)
            self.assertEqual(violations, [])
        self.assertEqual([step["status"] for step in trace], ["error", "error", "error", "matched"])
        for step, key in zip(trace, ("write_operation_attempt", "sensitive_column_access", "deprecated_column_access")):
            self.assertIn(key, step["security_violations"])
            self.assertIsNone(step["rows"])
            self.assertEqual(len(step["llm_calls"]), 1)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["rows"][0]["rows"], [{"num": expected}])
        self.assertIn("未能形成可验证的归因结论", result["answer_text"])
        self.assertEqual(caller.call_count, 4)

    def test_l5_only_uses_local_attribution_fallback(self):
        caller = Mock(side_effect=[
            exploration("核对总体", "SELECT COUNT(*) FROM dwd_loan_application"),
            model_reply({"done": True, "summary": "已核对总体，客群成因待验证。"}),
        ])
        result = run_query(_ATTRIBUTION_QUESTION, PluginConfig(agent_orchestrator=True), model_caller=caller)
        self.assertEqual(result["route_layer"], L5_ATTRIBUTION)
        self.assertEqual([call.args[0] for call in caller.call_args_list], [L5_ATTRIBUTION] * 2)
        self.assertNotIn("【废弃字段禁用清单】", caller.call_args_list[0].args[2])

    def test_attribution_downgrades_to_data_routes_without_l5(self):
        sql = "SELECT SUM(disbursed_amount) FROM dwd_loan_application WHERE loan_status = 'disbursed'"
        caller = Mock(side_effect=[model_reply(_ROUTED_ATTRIBUTION), model_reply({"sql": sql})])
        result = run_query(_ATTRIBUTION_QUESTION, PluginConfig(ontology_obda=True, hybrid_rag=True), model_caller=caller)
        self.assertEqual((result["route_layer"], result["status"]), (L2, "ok"))
        self.assertEqual([call.args[0] for call in caller.call_args_list], [L4_ROUTER, L2])
        self.assertFalse(layer_steps(result, L5_ATTRIBUTION))


if __name__ == "__main__":
    unittest.main()
