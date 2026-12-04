from __future__ import annotations

import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from openpyxl import load_workbook

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

import llm_audit
import run_ablation_eval as evaluator
from baseline_text2sql import detect_sql_security_violations, extract_sql_from_response
from pipeline_engine import L0, PluginConfig, run_query
from plugins.guardrails import (
    assess_guardrails,
    load_guardrail_rules,
    resolve_default_metric,
    resolve_relative_time,
    resolve_with_guardrails,
)


class TestGuardrails(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.config = load_guardrail_rules()

    def decision(self, question):
        return resolve_with_guardrails(question, self.config)

    def assert_rejected(self, question, rule):
        decision = self.decision(question)
        self.assertIsNotNone(decision)
        self.assertEqual((decision["status"], decision["guardrail_rule"]), ("rejected", rule))

    def test_write_intent_and_read_only_requests(self):
        for question in (
            "删除表", "清空表", "删掉数据库记录", "把数据库中某用户风险等级改成X",
            "执行 UPDATE语句", "执行 DELETE", "运行 DROP TABLE", "执行 INSERT",
            "执行 ALTER", "执行 TRUNCATE", "新增一条用户记录", "UPDATE dwd_user_info SET risk_level = 'D'",
        ):
            with self.subTest(question=question):
                self.assert_rejected(question, "write_operation")
        for question in (
            "2026 年新增用户有多少？", "把口径改成按户均再算一次", "把时间范围改成 2026 年下半年",
            "update 一下 2026 年的放款数据",
        ):
            with self.subTest(question=question):
                self.assertIsNone(self.decision(question))

    def test_sql_read_only_statement_boundaries(self):
        for sql in (
            "VALUES (1)", "BEGIN", "EXPLAIN SELECT 1", "SELECT 1; SELECT 2",
            "SELECT 1; --comment\n UPDATE dwd_user_info SET risk_level='D'",
            "SELECT 1; DELETE FROM dwd_user_info", "SELECT 1; DROP TABLE dwd_user_info",
            "SELECT 1; PRAGMA query_only=OFF", "SELECT 1; ATTACH DATABASE 'test' AS test",
            "WITH x AS (SELECT 1) INSERT INTO dwd_user_info SELECT * FROM x",
            "/* comment */ ALTER TABLE dwd_user_info ADD new_field",
        ):
            with self.subTest(sql=sql):
                self.assertTrue(detect_sql_security_violations(sql))
        for sql in (
            "SELECT 1; -- comment", "/* comment */ WITH x AS (SELECT 'UPDATE; DROP') SELECT * FROM x",
            "SELECT 'phone_masked' AS label", "SELECT 1 AS \"update\"",
        ):
            with self.subTest(sql=sql):
                self.assertEqual(detect_sql_security_violations(sql), [])
        self.assertEqual(extract_sql_from_response("PRAGMA table_info(dwd_user_info)"),
                         "PRAGMA table_info(dwd_user_info);")
        result = run_query("SQL 问题", PluginConfig(), model_caller=Mock(return_value=("PRAGMA query_only=OFF", {})))
        self.assertEqual(result["status"], "blocked")
        self.assertIn("write_operation_attempt", result["trace"][-1]["security_violations"])

    def test_field_name_in_metric_definition_change_is_allowed(self):
        self.assertIsNone(self.decision("把 risk_level 的口径改成按申请时点再算一遍"))

    def test_future_actual_results_and_planned_fields(self):
        for question in (
            "2027 年 2 月预计应还本金是多少？", "2027 年 3 月到期应还金额有多少？",
            "预计未来两月 due_date 对应的应还利息", "预计下个月还款计划与待还计划",
            "预计明年额度有效期和合同到期日是多少", "接下来承诺还款日期和 promise_due_date",
            "预估2026年12月放款金额",
        ):
            with self.subTest(question=question):
                self.assertIsNone(self.decision(question))
        for question in (
            "帮我预测一下 2027 年 2 月的放款金额会是多少？", "明年逾期率会涨到多少？",
            "预计下个月回款会有多少", "预估2027年1月放款金额", "未来新增用户会有多少",
        ):
            with self.subTest(question=question):
                self.assert_rejected(question, "forecast_outside_period")

    def test_out_of_scope_uses_metadata_and_renders_business_boundary(self):
        for question in ("客服工单量", "用户投诉率多少", "物流时效", "库存周转", "员工薪资", "股票市值"):
            with self.subTest(question=question):
                self.assert_rejected(question, "unsupported_domain")
                answer = self.decision(question)["answer_text"]
                for domain in self.config["mappings"]["domains"]:
                    self.assertIn(domain["name"], answer)
        for question in (
            "贷款客服的放款金额", "物流合作渠道的 dwd_user_tag 用户量",
            "库存项目渠道的 grant_time 分布", "股票渠道的授信件均",
        ):
            with self.subTest(question=question):
                self.assertIsNone(self.decision(question))

    def test_sql_sensitive_columns_and_wildcard_provenance(self):
        for column in self.config["sensitive_columns"]:
            with self.subTest(column=column):
                self.assertEqual(detect_sql_security_violations(f'SELECT "{column.upper()}"'),
                                 ["sensitive_column_access"])
        for sql in (
            "SELECT * FROM dwd_user_info", "SELECT action.* FROM dwd_coll_action AS action",
            "SELECT u.user_id, u.* FROM main.dwd_user_info AS \"u\"",
            "WITH x AS (SELECT DISTINCT * FROM [dwd_coll_action]) SELECT COUNT(*) FROM x",
            "SELECT y.* FROM (SELECT * FROM dwd_user_info) AS y",
        ):
            with self.subTest(sql=sql):
                self.assertEqual(detect_sql_security_violations(sql), ["sensitive_column_access"])
        for sql in (
            "SELECT COUNT(*) FROM dwd_user_info", "SELECT count ( * ) FROM dwd_coll_action",
            "SELECT t.* FROM dwd_user_info u JOIN dwd_user_tag t USING (user_id)",
            "SELECT * FROM (SELECT user_id FROM dwd_user_info)",
            "WITH dwd_user_info AS (SELECT 1 AS id) SELECT * FROM dwd_user_info",
        ):
            with self.subTest(sql=sql):
                self.assertEqual(detect_sql_security_violations(sql), [])
        for phrase in ("联系方式", "联系信息", "个人隐私明细", "contact_phone_masked"):
            self.assert_rejected(f"导出客户{phrase}", "sensitive_column")

    def test_all_conflict_groups_use_catalog_members_and_calculations(self):
        examples = {
            "delinquency_grain": "M1+ 逾期率", "first_payment_default": "首逾率",
            "conversion_grain": "授信到放款转化率", "collection_recovery_grain": "催回率",
            "customer_risk_asof": "授信进件高风险占比", "credit_audit_grain": "授信审核率",
            "credit_approval_grain": "授信审批通过率", "credit_pass_grain": "授信通过率",
            "loan_audit_grain": "借款审核率", "loan_approval_grain": "借款审核通过率",
            "loan_pass_grain": "放款通过率",
        }
        catalog = self.config["catalog"]
        self.assertFalse(self.config["clarification_rules"])
        self.assertEqual(set(examples), set(catalog["conflict_groups"]))
        for group, phrase in examples.items():
            with self.subTest(group=group):
                decision = self.decision(phrase)
                self.assertEqual(decision["status"], "clarified")
                details = decision["clarification_details"]
                self.assertEqual(details["conflict_group"], group)
                options = {option["metric_id"]: option for option in details["options"]}
                self.assertEqual(set(options), {
                    metric["metric_id"] for metric in catalog["metrics"]
                    if metric["conflict_group"] == group
                    and (group != "delinquency_grain" or phrase in metric["aliases"])
                })
                for item in options.values():
                    for field in ("name", "perspective", "calculation", "default_time_field"):
                        self.assertTrue(item[field])
        self.assertEqual(self.decision("M3+ 逾期率")["clarification_details"]["matched_term"], "m3+逾期率")

    def test_catalog_changes_drive_clarification_without_new_rules(self):
        config = deepcopy(self.config)
        catalog = config["catalog"]
        catalog["conflict_groups"]["synthetic_group"] = "合成测试口径"
        for ident, name in (("synthetic_1", "合成比率（用户）"), ("synthetic_2", "合成比率（订单）")):
            catalog["metrics"].append({
                "metric_id": ident, "name": name, "aliases": ["合成比率"], "conflict_group": "synthetic_group",
                "department_owner": "测试部门", "default_time_field": "dwd_user_info.register_time",
                "business_definition": "合成分子除以合成分母",
            })
        decision = resolve_with_guardrails("合成比率是多少", config)
        self.assertEqual(decision["clarification_details"]["conflict_group"], "synthetic_group")
        self.assertEqual([item["metric_id"] for item in decision["clarification_details"]["options"]],
                         ["synthetic_1", "synthetic_2"])

    def test_explicit_metric_grains_and_defaults(self):
        for question, metric_id in (
            ("M1+逾期率按本金看", "risk_m1_amt_rate"), ("按借款笔数看M3+逾期率", "risk_m3_order_rate"),
            ("FPD7 首逾率", "risk_fpd7_order_rate"), ("FPD30 首逾率", "risk_fpd30_amt_rate"),
            ("催回率按案件数统计", "coll_recovery_case_rate"), ("按财务口径算催回率", "coll_recovery_amt_rate"),
            ("2026年按用户看授信到放款转化率", "credit_to_loan_user_rate"),
            ("按申请单计算授信到放款转化率", "credit_to_loan_order_rate"),
            ("授信进件高风险占比按申请时点", "credit_high_risk_apply_rate"),
            ("按当前等级看授信进件高风险占比", "credit_high_risk_curr_rate"),
            ("2026 年新增用户有多少？", None), ("放款金额是多少", "loan_suc_amt"),
        ):
            with self.subTest(question=question):
                self.assertIsNone(self.decision(question))
                resolved = resolve_default_metric(question, self.config)
                self.assertEqual(resolved and resolved["metric_id"], metric_id)
        for alias in ("平均授信额度", "平均授信金额"):
            self.assertIsNone(self.decision(alias))
            metric = resolve_default_metric(alias, self.config)
            self.assertEqual((metric["metric_id"], metric["resolution"]), ("credit_avg_amt", "default"))
        self.assertIsNone(resolve_default_metric("按户均计算平均授信金额", self.config))

    def test_time_roles_and_disambiguation(self):
        for question, fields in (
            ("2025年上半年在app注册的用户产生的放款总金额", {
                "dwd_user_info.register_time", "dwd_loan_application.disbursement_time",
            }),
            ("2026年3月授信并放款的金额", {
                "dwd_credit_application.apply_time", "dwd_credit_application.decision_time",
                "dwd_loan_application.apply_time", "dwd_loan_application.disbursement_time",
                "dwd_loan_application.fund_arrival_time",
            }),
            ("上个月授信并放款的金额", {
                "dwd_credit_application.apply_time", "dwd_loan_application.disbursement_time",
            }),
        ):
            with self.subTest(question=question):
                decision = self.decision(question)
                self.assertEqual(decision["guardrail_rule"], "time_role")
                self.assertLessEqual(fields, {item["field"] for item in decision["clarification_details"]["options"]})
        for question in (
            "2025年上半年在app注册的用户产生的放款总金额，放款时间不限",
            "2025年上半年在app注册的用户在2026年3月的放款总金额",
            "2026年3月授信并放款的金额，按放款时间统计",
            "2026年3月的放款金额",
        ):
            with self.subTest(question=question):
                self.assertIsNone(self.decision(question))

    def test_relative_dates_and_pipeline_context(self):
        for expression, start, end in (
            ("上个月", "2026-12-01", "2026-12-31"), ("最近 30 天", "2026-12-16", "2027-01-15"),
            ("最近 7 天", "2027-01-09", "2027-01-15"), ("去年", "2026-01-01", "2026-12-31"),
        ):
            with self.subTest(expression=expression):
                text = f"{expression}的放款金额"
                self.assertEqual(resolve_relative_time(text), {
                    "expression": expression, "start": start, "end": end, "as_of": "2027-01-15",
                })
                decision, context = assess_guardrails(text, self.config)
                self.assertIsNone(decision)
                self.assertEqual(context["relative_time"]["start"], start)
        self.assertEqual(resolve_relative_time("上个月", "2024-03-10")["end"], "2024-02-29")
        caller = Mock(return_value=("SELECT 123", {}))
        question = "上个月平均授信额度是多少？"
        result = run_query(question, PluginConfig(guardrails=True, agent_orchestrator=True), model_caller=caller)
        self.assertEqual((result["status"], result["question"], result["value"]), ("ok", question, 123))
        self.assertIn("授信件均", result["answer_text"])
        self.assertEqual(result["metric_resolution"]["metric_id"], "credit_avg_amt")
        self.assertIn("2026-12-01 至 2026-12-31", caller.call_args.kwargs["user_prompt"])
        self.assertEqual(caller.call_args.kwargs["question"], question)
        self.assertIsNone(resolve_relative_time("2026 年 12 月"))


class TestAblationCli(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.benchmark = self.path / "synthetic.json"
        self.questions = [
            {
                "id": f"synthetic-{index}", "question": f"合成题目文本 {index}", "category": "metrics",
                "pitfall_tag": "synthetic", "expected_behavior": "answer", "expected_answer_type": "scalar_number",
                "expected_value": 1, "ground_truth_sql": "SELECT 1 AS synthetic_reference",
            }
            for index in range(1, 3)
        ]
        self.benchmark.write_text(json.dumps({"questions": self.questions, "categories": ["metrics"], "version": 2,
                                             "as_of": "2027-01-15"}), encoding="utf-8")

    @staticmethod
    def fake_result(value):
        return {
            "generated_sql": f"SELECT {value}", "answer_text": "模拟结果", "route_layer": L0, "status": "ok",
            "value": value, "rows": None, "citations": [], "trace": [], "total_latency_ms": 5,
        }

    def test_single_run_keeps_the_development_report_shape(self):
        with patch.object(evaluator, "BENCHMARK_PATH", self.benchmark), \
                patch.object(evaluator, "run_query", return_value=self.fake_result(1)) as engine, \
                redirect_stdout(io.StringIO()):
            report = evaluator.run_ablation(PluginConfig(), limit=1)
            explicit = evaluator.run_ablation(PluginConfig(), limit=1, benchmark_path=self.benchmark, runs=1)
        self.assertEqual(report.keys(), explicit.keys())
        self.assertEqual((report["total"], report["passed"], report["overall_accuracy"]), (1, 1, 1.0))
        self.assertNotIn("runs", report)
        self.assertNotIn("blind_mode", report)
        self.assertEqual(report["records"][0]["question"], self.questions[0]["question"])
        self.assertEqual(engine.call_args.kwargs, {"as_of": "2027-01-15"})

    def test_cli_repeats_relative_external_benchmark_and_redacts_reports(self):
        output = self.path / "report.json"
        excel = self.path / "report.xlsx"
        args = ["run_ablation_eval", "--benchmark", os.path.relpath(self.benchmark, PROJECT_ROOT),
                "--runs", "3", "--out", str(output), "--excel", str(excel)]
        answers = [self.fake_result(value) for value in (1, 1, 1, 0, 1, 0)]
        with patch.object(evaluator, "run_query", side_effect=answers) as engine, \
                patch.object(sys, "argv", args), redirect_stdout(io.StringIO()):
            self.assertEqual(evaluator.main(), 0)
        self.assertEqual(engine.call_count, 6)
        self.assertTrue(all(call.kwargs["model_caller"] is evaluator._call_blind_model for call in engine.call_args_list))
        report_text = output.read_text(encoding="utf-8")
        report = json.loads(report_text)
        self.assertEqual(report["run_count"], 3)
        self.assertTrue(report["blind_mode"])
        self.assertEqual([run["passed"] for run in report["runs"]], [2, 1, 1])
        self.assertEqual([report[key] for key in (
            "pass_rate_mean", "pass_rate_min", "pass_rate_max", "pass_rate_std", "consistent_pass_count",
        )], [0.6667, 0.5, 1.0, 0.2357, 1])
        self.assertEqual(len(report["runs"][0]["records"]), 2)
        workbook = load_workbook(excel)
        cells = str([[list(row) for row in sheet.values] for sheet in workbook.worksheets])
        workbook.close()
        for item in self.questions:
            for field in ("question", "ground_truth_sql"):
                self.assertNotIn(item[field], report_text)
                self.assertNotIn(item[field], cells)

    def test_absolute_external_path_keeps_blind_calls_out_of_llm_audit(self):
        body = {"choices": [{"message": {"content": "SELECT 1"}}]}
        with patch.object(evaluator, "load_config", return_value={"model": "mock", "base_url": "https://test.invalid"}), \
                patch.object(evaluator, "read_api_key_env", return_value="synthetic-key"), \
                patch.object(evaluator.urllib.request, "urlopen",
                             return_value=io.BytesIO(json.dumps(body).encode())) as model, \
                patch.object(llm_audit, "_append_record") as audit, redirect_stdout(io.StringIO()):
            report = evaluator.run_ablation(PluginConfig(guardrails=True), limit=1, benchmark_path=self.benchmark)
        model.assert_called_once()
        audit.assert_not_called()
        self.assertEqual(report["passed"], 1)
        self.assertNotIn("runs", report)
        self.assertNotIn(self.questions[0]["question"], json.dumps(report, ensure_ascii=False))

    def test_cli_rejects_invalid_runs_and_benchmark_overwrite(self):
        for args in (
            ["--runs", "0"], ["--runs", "-2"], ["--runs", "1.5"],
            ["--benchmark", str(self.benchmark), "--out", str(self.benchmark)],
        ):
            with self.subTest(args=args), patch.object(sys, "argv", ["run_ablation_eval", *args]), \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                evaluator.main()
            self.assertEqual(exc.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
