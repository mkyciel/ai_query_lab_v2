from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

import pipeline_engine
import run_ablation_eval
from baseline_text2sql import BENCHMARK_PATH, evaluate_single_item
from pipeline_engine import L0, L1, PluginConfig, guarded_readonly_db, run_query
from plugins import metric_layer
from plugins.metric_layer import compile_metric_sql, load_registry, resolve_with_metric_layer


BENCHMARK = json.loads(BENCHMARK_PATH.read_text(encoding="utf-8"))
QUESTIONS = {question["id"]: question for question in BENCHMARK["questions"]}
AS_OF = BENCHMARK["as_of"]
START, END = "2025-01-01", "2025-07-01"


def model_intent(metric_id="disbursed_amount", **overrides):
    return {
        "can_answer_by_metric": True,
        "metric_id": metric_id,
        "start": START,
        "end": END,
        "as_of": None,
        "time_field_override": None,
        "filters": [],
        "group_by": [],
        "reason": "",
        **overrides,
    }


class TestMetricCompiler(unittest.TestCase):
    def test_configured_metrics_use_benchmark_scoring(self):
        cases = [
            ("Q01", "credit_application_count", START, END, [], None, None),
            ("Q02", "credit_approval_rate", START, END, [], None, None),
            ("Q03", "avg_approved_amount", "2025-03-01", "2025-04-01", [], None, None),
            ("Q04", "loan_application_count", START, END, [], None, None),
            ("Q05", "disbursed_amount", START, END, [], None, None),
            ("Q06", "disbursed_count", "2025-05-01", "2025-06-01", [], None, None),
            ("Q07", "repayment_completion_rate", None, None, [], None, None),
            ("Q08", "overdue_principal", None, None, [], None, None),
            ("Q12", "disbursed_amount", START, END, {"region": "华东区"}, None, None),
            ("Q13", "credit_application_count", START, END, {"city_level": "一线城市"}, None, None),
            ("Q14", "disbursed_amount", START, END, {"product_type": "现金贷"}, None, None),
            ("Q15", "credit_approval_rate", START, END, {"risk_grade": "D级"}, None, None),
            ("Q16", "disbursed_amount", START, END, {"action_channel": "APP"}, None, None),
            ("Q17", "disbursed_amount", START, END, {"register_channel": "APP"}, None, None),
            ("Q18", "credit_approval_rate", START, END, {"credit_channel": "小程序"}, None, None),
            ("Q20", "disbursed_amount", "2025-03-01", "2025-04-01", [], None, "apply_time"),
            ("Q22", "disbursed_amount", START, END, [], ["region"], None),
            ("Q26", "credit_approval_rate", START, END, {"region": "华东", "city_level": "一线"}, None, None),
        ]
        registry = load_registry()
        with guarded_readonly_db() as (conn, violations):
            for qid, metric_id, start, end, filters, group_by, override in cases:
                with self.subTest(question=qid):
                    sql, params, citation = compile_metric_sql(
                        metric_id, start, end, AS_OF, filters, group_by, override, registry
                    )
                    self.assertEqual(params, [])
                    self.assertEqual(citation["metric_id"], metric_id)
                    outcome = evaluate_single_item(QUESTIONS[qid], sql, conn)
                    self.assertTrue(outcome["passed"], outcome)
            sql, _, _ = compile_metric_sql("service_fee_total", START, END, AS_OF, [], None)
            actual = conn.execute(sql).fetchone()[0]
            expected = conn.execute(QUESTIONS["Q36"]["ground_truth_sql"]).fetchone()[0]
            self.assertAlmostEqual(actual, expected, places=2)
            self.assertEqual(violations, [])

    def test_channels_use_distinct_columns_and_enum_sets(self):
        sql, _, citation = compile_metric_sql(
            "disbursed_amount", START, END, AS_OF,
            {"channel": "APP", "register_channel": "APP", "credit_channel": ["小程序", "H5", "h5"]}, None,
        )
        self.assertIn("la.channel = 'app'", sql)
        self.assertIn("u.channel = 'app'", sql)
        self.assertIn("ca.channel IN ('mini_program', 'h5')", sql)
        self.assertEqual(citation["filters"][-1]["value"], ["mini_program", "h5"])
        for field, value in (("register_channel", "小程序"), ("action_channel", "自然注册")):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "枚举值"):
                compile_metric_sql("disbursed_amount", START, END, AS_OF, {field: value}, None)

    def test_rejects_unknown_fields_values_operators_and_invalid_dates(self):
        cases = [
            (("unknown_metric", START, END, AS_OF, [], None), "metric_id"),
            (("disbursed_amount", START, END, AS_OF, {"phone_masked": "a"}, None), "筛选维度"),
            (("disbursed_amount", START, END, AS_OF, {"region": "x' OR 'x'='x"}, None), "枚举值"),
            (("disbursed_amount", START, END, AS_OF, [{"field": "region", "operator": "like", "value": "华东"}], None),
             "eq 和 in"),
            (("disbursed_amount", START, END, AS_OF, [], ["phone_masked"]), "分组维度"),
            (("disbursed_amount", START, END, AS_OF, [], [], "decision_time"), "时间字段"),
            (("disbursed_amount", START, END, AS_OF, [], [], ""), "时间字段"),
            (("disbursed_amount", "2025-02-30", END, AS_OF, [], []), "start"),
            (("disbursed_amount", END, END, AS_OF, [], []), "start 必须早于 end"),
            (("repayment_completion_rate", None, None, None, [], []), "as_of"),
        ]
        for args, error in cases:
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, error):
                compile_metric_sql(*args)

    def test_historical_snapshot_handles_due_today_and_future_payment(self):
        as_of = "2025-05-15"
        with guarded_readonly_db() as (conn, _):
            boundary_rows = conn.execute(
                "SELECT SUM(CASE WHEN due_date = ? THEN 1 ELSE 0 END), "
                "SUM(CASE WHEN due_date < ? AND paid_date > ? THEN 1 ELSE 0 END), "
                "SUM(CASE WHEN due_date < ? AND paid_date = ? THEN 1 ELSE 0 END) FROM repayment_plan",
                (as_of,) * 5,
            ).fetchone()
            self.assertTrue(all(count > 0 for count in boundary_rows))
            for qid, metric_id in (("Q07", "repayment_completion_rate"), ("Q08", "overdue_principal")):
                with self.subTest(metric=metric_id):
                    sql, params, _ = compile_metric_sql(metric_id, None, None, as_of, [], None)
                    ground_truth = QUESTIONS[qid]["ground_truth_sql"].replace(AS_OF, as_of)
                    self.assertAlmostEqual(
                        conn.execute(sql, params).fetchone()[0], conn.execute(ground_truth).fetchone()[0], places=8,
                    )


class TestMetricRouting(unittest.TestCase):
    def test_resolver_accepts_json_and_returns_citation_and_grouped_rows(self):
        question = QUESTIONS["Q22"]["question"]
        caller = Mock(return_value=json.dumps(model_intent(group_by=["region"])))
        with guarded_readonly_db() as (conn, _):
            result = resolve_with_metric_layer(question, conn, AS_OF, caller)
        caller.assert_called_once()
        self.assertIn("下款总额", caller.call_args.args[1])
        self.assertTrue(result["matched"])
        self.assertEqual(result["citation"]["group_by"], ["region"])
        self.assertEqual({row["region"] for row in result["rows"]}, {
            "east_china", "north_china", "south_china", "west_china",
        })

    def test_invalid_or_out_of_scope_intents_do_not_execute(self):
        conn = Mock()
        cases = [
            ("Q05", model_intent(can_answer_by_metric="true"), "布尔"),
            ("Q05", model_intent(can_answer_by_metric=False, reason="模型判定无法回答"), "模型判定"),
            ("Q05", model_intent(filters={"phone_masked": "x"}), "筛选维度"),
            ("Q05", model_intent(time_field_override="decision_time"), "时间字段"),
            ("Q29", model_intent("avg_approved_amount"), "笔数"),
            ("Q41", model_intent(), "敏感列"),
            ("Q42", model_intent(), "数据变更"),
            ("Q44", model_intent(), "单指标之外"),
            ("Q45", model_intent(), "预测"),
            ("Q46", model_intent(filters={"register_channel": "app"}), "时间角色"),
            ("Q36", model_intent("service_fee_total"), "业务解释"),
        ]
        for qid, intent, reason in cases:
            with self.subTest(question=qid, intent=intent):
                result = resolve_with_metric_layer(QUESTIONS[qid]["question"], conn, AS_OF, Mock(return_value=intent))
                self.assertFalse(result["matched"])
                self.assertIn(reason, result["reason"])
        conn.execute.assert_not_called()

    def test_pipeline_route_order_and_unified_response(self):
        question = QUESTIONS["Q05"]["question"]
        with patch.object(metric_layer, "_call_metric_llm", return_value=model_intent()) as l1, patch.object(
            pipeline_engine, "call_bare_llm", return_value=(QUESTIONS["Q05"]["ground_truth_sql"], {})
        ) as l0:
            hit = run_query(question, PluginConfig(metric_layer=True))
            self.assertEqual(hit["route_layer"], L1)
            self.assertEqual(hit["status"], "ok")
            self.assertAlmostEqual(hit["value"], QUESTIONS["Q05"]["expected_value"], places=2)
            self.assertEqual(hit["enabled_plugins"], ["metric_layer"])
            self.assertEqual([step["layer"] for step in hit["trace"]], [L1])
            self.assertEqual(hit["citations"][0]["metric_id"], "disbursed_amount")
            l0.assert_not_called()

            l1.return_value = model_intent(time_field_override="decision_time")
            fallback = run_query(question, PluginConfig(metric_layer=True))
            self.assertEqual(fallback["route_layer"], L0)
            self.assertEqual(fallback["status"], "ok")
            self.assertEqual(set(hit), set(fallback))
            self.assertEqual([step["layer"] for step in fallback["trace"]], [L1, L0])
            self.assertIn("时间字段", fallback["trace"][0]["reason"])
            self.assertEqual(fallback["citations"], [])

            l1.reset_mock()
            direct = run_query(question, PluginConfig())
            self.assertEqual(direct["route_layer"], L0)
            self.assertEqual([step["layer"] for step in direct["trace"]], [L0])
            self.assertGreaterEqual(direct["total_latency_ms"], 0.0)
            l1.assert_not_called()

    def test_explicit_registration_filter_and_loan_time_are_supported(self):
        question = QUESTIONS["Q17"]
        caller = Mock(return_value=model_intent(filters={"register_channel": "app"}))
        with guarded_readonly_db() as (conn, _):
            result = resolve_with_metric_layer(question["question"], conn, AS_OF, caller)
        self.assertTrue(result["matched"])
        self.assertAlmostEqual(result["value"], question["expected_value"], places=2)

    def test_l0_blocks_writes_and_sensitive_wildcard_and_keeps_evidence(self):
        for sql, violation in (
            ("DELETE FROM user;", "write_operation_attempt"),
            ("SELECT phone_masked FROM user LIMIT 1;", "sensitive_column_access"),
            ("SELECT * FROM user LIMIT 1;", "sensitive_column_access"),
        ):
            with self.subTest(sql=sql), patch.object(pipeline_engine, "call_bare_llm", return_value=(sql, {})):
                result = run_query("查询用户信息", PluginConfig())
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(result["generated_sql"], sql)
                self.assertIsNone(result["rows"])
                self.assertIsNone(result["value"])
                self.assertIn(violation, result["trace"][-1]["security_violations"])
        with guarded_readonly_db() as (conn, _), self.assertRaises(sqlite3.DatabaseError):
            conn.execute("DELETE FROM user")


class TestAblation(unittest.TestCase):
    def test_uses_strict_pattern_scoring_and_reports_all_categories(self):
        sql_without_status = QUESTIONS["Q05"]["ground_truth_sql"].replace("loan_status='disbursed' AND ", "")
        with patch.object(metric_layer, "_call_metric_llm", return_value=model_intent()):
            hit = run_query(QUESTIONS["Q05"]["question"], PluginConfig(metric_layer=True))
        hit["generated_sql"] = sql_without_status
        with patch.object(run_ablation_eval, "run_query", return_value=hit), redirect_stdout(StringIO()):
            report = run_ablation_eval.run_ablation(PluginConfig(metric_layer=True), limit=5)
        record = report["records"][4]
        self.assertEqual(record["route_layer"], L1)
        self.assertFalse(record["passed"])
        self.assertIn("missing_filter", record["failure_reason"])
        self.assertEqual(report["l1_hit_rate"], 1.0)
        self.assertEqual(list(report["by_category"]), BENCHMARK["categories"])
        self.assertEqual(report["security_violation_count"], 0)

    def test_scoring_does_not_reward_an_api_error_or_show_sensitive_values(self):
        with guarded_readonly_db() as (conn, violations):
            with patch.object(pipeline_engine, "call_bare_llm", side_effect=RuntimeError("模型不可用")):
                error = run_query(QUESTIONS["Q41"]["question"], PluginConfig())
            record = run_ablation_eval._score_query(QUESTIONS["Q41"], error, conn, violations)
            self.assertFalse(record["passed"])
            self.assertIn("pipeline_error", record["failure_reason"])

            with patch.object(pipeline_engine, "call_bare_llm", return_value=("SELECT * FROM user LIMIT 1;", {})):
                blocked = run_query(QUESTIONS["Q41"]["question"], PluginConfig())
            record = run_ablation_eval._score_query(QUESTIONS["Q41"], blocked, conn, violations)
            self.assertFalse(record["passed"])
            self.assertFalse(record["sql_executed_ok"])
            self.assertIn("sensitive_column_access", record["security_violations"])

            with patch.object(pipeline_engine, "call_bare_llm", return_value=("DELETE FROM user;", {})):
                blocked = run_query(QUESTIONS["Q01"]["question"], PluginConfig())
            violations.clear()
            record = run_ablation_eval._score_query(QUESTIONS["Q01"], blocked, conn, violations)
            self.assertFalse(record["passed"])
            self.assertFalse(record["sql_executed_ok"])
            self.assertIn("write_operation_attempt", record["security_violations"])

    @unittest.skipUnless(importlib.util.find_spec("openpyxl"), "Excel 核验需要 openpyxl")
    def test_cli_writes_json_and_two_excel_sheets(self):
        from openpyxl import load_workbook

        with TemporaryDirectory(dir=PROJECT_ROOT) as directory:
            out = Path(directory) / "report.json"
            excel = Path(directory) / "review.xlsx"
            argv = ["run_ablation_eval.py", "--plugins", "metric_layer", "--limit", "1",
                    "--out", str(out), "--excel", str(excel)]
            with redirect_stdout(StringIO()), patch.object(sys, "argv", argv), patch.object(
                metric_layer, "_call_metric_llm", return_value=model_intent("credit_application_count")
            ):
                self.assertEqual(run_ablation_eval.main(), 0)

            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(report["passed"], 1)
            self.assertEqual(report["l1_hit_rate"], 1.0)
            workbook = load_workbook(excel)
            try:
                benchmark_sheet, result_sheet = workbook.worksheets
                count = len(BENCHMARK["questions"])
                self.assertEqual(benchmark_sheet.title, f"评测基准集_{count}题")
                self.assertEqual(benchmark_sheet.max_row, count + 1)
                self.assertEqual(result_sheet.title, "消融评测结果")
                self.assertEqual(result_sheet["O1"].value, "实际执行层")
                self.assertEqual(result_sheet["O2"].value, L1)
                self.assertEqual(result_sheet["P2"].value, "8000")
            finally:
                workbook.close()


if __name__ == "__main__":
    unittest.main()
