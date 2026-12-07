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
    def test_period_comparison_checks_named_columns_and_null_values(self):
        for question, calc, rows, message in (
            ("跟上月比差多少", "mom", [{"month": "2026-01", "mom_rate": None}], "存在空值"),
            ("和去年同期相比", "yoy", [{"月份": "2026-01", "同比增长": "NULL"}], "存在空值"),
            ("看看增减", "mom", [{"月份": "2026-01", "放款本金": 10, "变化": 0.1}], "缺少环比列"),
        ):
            with self.subTest(question=question):
                feedback = inspect_query_result(question, None, rows, None, analysis_spec={"derived_calcs": [calc]})
                self.assertIn(message, feedback)
                self.assertIn("扩大基期时间窗口", feedback)

    def test_month_requires_year_when_requested(self):
        for month in ("01", 1, "12"):
            with self.subTest(month=month):
                self.assertIn("YYYY-MM", inspect_query_result(
                    "看下分期发放走势", None, [{"month": month, "amount": 4}], None,
                    analysis_spec={"time_grain": "month"},
                ))
        self.assertIsNone(inspect_query_result("每个月的季节性分布", None, [{"month": "01", "amount": 7}], None))

    def test_share_requires_both_measures_when_requested(self):
        spec = {"derived_calcs": ["share"], "requires_quantity": True}
        question = "分地区查件数和各自份额"
        for rows, value in (([{"地区": "华南", "件数": 4}], None), (None, 4),
                            ([{"渠道": "自营", "金额": 400, "笔数": 4}], None)):
            self.assertIn("请补充占比列", inspect_query_result(question, None, rows, value, analysis_spec=spec))
        self.assertIsNone(inspect_query_result(question, None, [{"件数": 4, "份额": 0.2}], None, analysis_spec=spec))
        self.assertIsNone(inspect_query_result(question, None, [{"件数": 4, "构成": "20%"}], None, analysis_spec=spec))
        self.assertIn("请补充非占比的数值列", inspect_query_result(
            question, None, [{"份额": 0.2, "环比": 0.1}], None, analysis_spec=spec,
        ))
        self.assertIn("全部为空", inspect_query_result(question, None, [{"份额": None}], None, analysis_spec=spec))

    def test_full_share_totals_support_both_scales_and_skip_partial_results(self):
        spec = {"derived_calcs": ["share"], "share_scope": "full"}
        for pair in ((0.4, 0.6), (0.45, 0.6), (45, 55), ("25%", "75%")):
            rows = [{"份额": cell} for cell in pair]
            self.assertIsNone(inspect_query_result("分组构成", None, rows, None, analysis_spec=spec))
        partial = [{"share": 0.25}, {"share": 0.45}]
        self.assertIn("合计应约为 100%", inspect_query_result("", None, partial, None, analysis_spec=spec))
        for overrides in ({"share_scope": "subset"}, {"derived_calcs": ["share", "top_n"]}):
            self.assertIsNone(inspect_query_result("", None, partial, None, analysis_spec={**spec, **overrides}))

    def test_top_n_requires_result_and_measure_and_no_spec_skips_checks(self):
        spec = {"derived_calcs": ["top_n"]}
        for rows in ([], [{"channel": "直销", "rank": 1}]):
            self.assertIn("缺少结果或数值列", inspect_query_result("", None, rows, None, analysis_spec=spec))
        self.assertIsNone(inspect_query_result("", None, [{"channel": "直销", "数量": 10}], None, analysis_spec=spec))
        self.assertIsNone(inspect_query_result("放款环比及份额", None, [{"mom": None}], None, analysis_spec={}))


class TestQualityRetry(unittest.TestCase):
    _MOM_INTENT = {"mode": "guidance_only", "metric_id": "loan_suc_amt",
                   "derived_calcs": ["mom"], "time_grain": "month"}

    def test_l2_quality_feedback_repairs_mom_once(self):
        first_sql = _MONTHLY.format(start="2026-01-01")
        fixed_sql = _MONTHLY.format(start="2025-12-01")
        caller = Mock(side_effect=[model_reply(self._MOM_INTENT), model_reply({"sql": first_sql}), model_reply(fixed_sql)])
        result = run_query(_MONTHLY_QUESTION, PluginConfig(metric_layer=True, ontology_obda=True, agent_orchestrator=True),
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
        self.assertEqual(caller.call_count, 3)

    def test_failed_quality_retry_preserves_original_and_does_not_retry_again(self):
        sql = _MONTHLY.format(start="2026-01-01")
        caller = Mock(side_effect=[model_reply(self._MOM_INTENT), model_reply({"sql": sql}), model_reply(sql)])
        result = run_query(_MONTHLY_QUESTION, PluginConfig(metric_layer=True, ontology_obda=True, agent_orchestrator=True),
                           model_caller=caller)
        self.assertEqual(result["generated_sql"], sql)
        self.assertIsNone(result["rows"][0]["mom"])
        self.assertEqual(result["status"], "partial")
        self.assertIn("环比列存在空值", result["quality_failure_reason"])
        self.assertIn(result["quality_failure_reason"], result["answer_text"])
        retry, = layer_steps(result, L5_RETRY)
        self.assertEqual(retry["status"], "error")
        self.assertFalse(retry["matched"])
        self.assertIn(result["quality_failure_reason"], retry["reason"])
        self.assertEqual(caller.call_count, 3)

        # 重试未产出 SQL 时也必须标为 partial，不能误报 ok。
        caller2 = Mock(side_effect=[model_reply(self._MOM_INTENT), model_reply({"sql": sql}), model_reply("无法修正")])
        result2 = run_query(_MONTHLY_QUESTION, PluginConfig(metric_layer=True, ontology_obda=True, agent_orchestrator=True),
                            model_caller=caller2)
        self.assertEqual(result2["status"], "partial")
        self.assertIn("环比列存在空值", result2["quality_failure_reason"])
        # 占比列非数值字符串必须被检出。
        from plugins.agent_orchestrator import inspect_query_result
        issue = inspect_query_result("按渠道看放款量和占比", "SELECT channel, cnt, share FROM t",
                                     [{"channel": "App", "cnt": 10, "share": "无法计算"}], None,
                                     analysis_spec={"derived_calcs": ["share"], "requires_quantity": True, "share_scope": "full"})
        self.assertIsNotNone(issue)
        self.assertIn("缺少可计算的数值或百分比", issue)

    def test_scalar_change_rate_keeps_column_name_for_quality_checks(self):
        sql = "SELECT AVG(disbursed_amount) / 100 AS mom FROM dwd_loan_application"
        for ontology in (False, True):
            with self.subTest(ontology=ontology):
                caller = Mock(side_effect=[model_reply({**self._MOM_INTENT, "time_grain": None}),
                                           model_reply({"sql": sql} if ontology else sql)])
                result = run_query("放款本金跟上月比的变化率", PluginConfig(
                    metric_layer=True, ontology_obda=ontology, agent_orchestrator=True,
                ), model_caller=caller)
                self.assertEqual((result["route_layer"], result["status"]), (L2 if ontology else L0, "ok"))
                self.assertIsNotNone(result["value"])
                self.assertIsNone(result["rows"])
                self.assertFalse(layer_steps(result, L5_RETRY))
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

    def test_l0_success_with_missing_year_is_repaired_when_l1_supplies_month_grain(self):
        first = ("SELECT strftime('%m', disbursement_time) AS month, COUNT(*) AS num FROM dwd_loan_application "
                 "WHERE disbursement_time IS NOT NULL GROUP BY 1")
        fixed = ("SELECT strftime('%Y-%m', disbursement_time) AS month, COUNT(*) AS num FROM dwd_loan_application "
                 "WHERE disbursement_time >= '2026-01-01' AND disbursement_time < '2027-01-01' GROUP BY 1;")
        caller = Mock(side_effect=[model_reply({"mode": "none", "time_grain": "month"}),
                                   model_reply(first), model_reply(fixed)])
        result = run_query("2026 年按月统计放款笔数", PluginConfig(metric_layer=True, agent_orchestrator=True),
                           model_caller=caller)
        self.assertEqual((result["route_layer"], result["generated_sql"]), (L0, fixed))
        self.assertEqual(result["rows"][0]["month"], "2026-01")
        retry, = layer_steps(result, L5_RETRY)
        self.assertIn("YYYY-MM", retry["trigger"])

    def test_l1_share_requirements_reach_l0_and_retry(self):
        first = "SELECT region, SUM(disbursed_amount) AS amount, COUNT(*) AS 笔数 FROM dwd_loan_application GROUP BY region"
        fixed = """SELECT region, SUM(disbursed_amount) AS amount,
            SUM(disbursed_amount) / SUM(SUM(disbursed_amount)) OVER () AS share
            FROM dwd_loan_application WHERE loan_status = 'disbursed' GROUP BY region;"""
        caller = Mock(side_effect=[
            model_reply({"mode": "guidance_only", "metric_id": "loan_suc_amt", "derived_calcs": ["share"],
                         "requires_quantity": True, "share_scope": "full"}),
            model_reply(first), model_reply(fixed),
        ])
        result = run_query("各大区的放款本金和各自份额是多少？",
                           PluginConfig(metric_layer=True, agent_orchestrator=True), model_caller=caller)
        self.assertEqual((result["route_layer"], result["generated_sql"]), (L0, fixed))
        self.assertEqual(result["analysis_spec"]["derived_calcs"], ["share"])
        self.assertAlmostEqual(sum(row["share"] for row in result["rows"]), 1)
        retry, = layer_steps(result, L5_RETRY)
        self.assertIn("请补充占比列", retry["trigger"])
        self.assertIn("L1 指标语义层", retry["llm_calls"][0]["user_prompt"])

    def test_quality_retry_cannot_read_out_of_scope_fields(self):
        first = _MONTHLY.format(start="2026-01-01")
        caller = Mock(side_effect=[
            model_reply(self._MOM_INTENT), model_reply({"sql": first}),
            model_reply("SELECT loan_amt FROM dwd_loan_application"),
        ])
        result = run_query(_MONTHLY_QUESTION, PluginConfig(metric_layer=True, ontology_obda=True, agent_orchestrator=True),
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
            method = prompt.split("【", 1)[0]
            self.assertNotIn("申请量、审批通过率、批后取消率和件均", method)
            self.assertNotIn("如大区×渠道", method)
            self.assertIn("引用实查探索轮次与数值", method)
            for section in ("DWD 主事实表", "废弃字段禁用清单", "合法枚举", "表内字段关系", "交叉下钻", "统一队列和分母"):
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
