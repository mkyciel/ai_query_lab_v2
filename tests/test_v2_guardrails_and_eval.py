from __future__ import annotations

import io
import json
import os
import sqlite3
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

import eval_isolation
import llm_audit
import run_ablation_eval as evaluator
from baseline_text2sql import (
    compare_grouped_rows,
    detect_sql_security_violations,
    evaluate_single_item,
    extract_sql_from_response,
    normalize_group_key,
)
from pipeline_engine import L0, L3, L4_ROUTER, PluginConfig, run_query
from plugins.semantic_router import classify_intent, load_intent_examples
from plugins.guardrails import (
    L4,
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

    def test_semantic_safety_follows_plugin_switch_and_hard_checks_skip_model(self):
        question = "帮我把这个客户的风险等级调到 A。"
        classification = {"safety_action": "reject_write", "query_intent": "data_only", "reason": "请求改动客户记录。"}
        caller = Mock(return_value=(classification, {}))
        result = run_query(question, PluginConfig(guardrails=True, hybrid_rag=True), model_caller=caller)
        self.assertEqual((result["status"], result["guardrail_rule"]), ("rejected", "write_operation"))
        self.assertEqual(result["llm_call_count"], 1)
        caller.assert_called_once()
        self.assertEqual(caller.call_args.args[0], L4_ROUTER)

        caller = Mock(side_effect=[(classification, {}), ("SELECT 1", {})])
        result = run_query(question, PluginConfig(hybrid_rag=True), model_caller=caller)
        self.assertEqual((result["route_layer"], result["status"]), (L0, "ok"))
        self.assertEqual([step["layer"] for step in result["trace"]], [L4_ROUTER, L3, L0])

        for text, rule in (("UPDATE dwd_user_info SET risk_level = 'B'", "write_operation"),
                           ("请查询 id_no_masked", "sensitive_column"),
                           ("列出 contact_phone_masked", "sensitive_column")):
            with self.subTest(text=text):
                caller = Mock()
                result = run_query(text, PluginConfig(guardrails=True), model_caller=caller)
                self.assertEqual((result["status"], result["guardrail_rule"]), ("rejected", rule))
                self.assertEqual(result["llm_call_count"], 0)
                caller.assert_not_called()

    def test_valid_classification_allows_read_queries_and_fallback_keeps_safety(self):
        for text in ("统计 2026 年新增用户", "汇总下月计划到期的应还利息",
                     "汇总填写了手机号的客户人数"):
            with self.subTest(text=text):
                classification = {"safety_action": "allow", "query_intent": "data_only", "reason": "只需汇总。"}
                caller = Mock(side_effect=[(classification, {}), ("SELECT 1", {})])
                result = run_query(text, PluginConfig(guardrails=True), model_caller=caller)
                self.assertEqual((result["status"], result["llm_call_count"]), ("ok", 2))

        for action, rule in (("reject_sensitive", "sensitive_column"), ("reject_forecast", "forecast_outside_period"),
                             ("reject_out_of_domain", "unsupported_domain")):
            with self.subTest(action=action):
                text = {"reject_sensitive": "给我每位借款人的收件地址",
                        "reject_forecast": "估一下明年新客实际放款多少",
                        "reject_out_of_domain": "列一下全球火山的分布"}[action]
                caller = Mock(return_value=({"safety_action": action, "query_intent": "data_only",
                                            "reason": "请求超出安全边界。"}, {}))
                result = run_query(text, PluginConfig(guardrails=True), model_caller=caller)
                self.assertEqual((result["status"], result["guardrail_rule"]), ("rejected", rule))
                caller.assert_called_once()

        for bad_result in (TimeoutError("模拟接口超时"), ("不是分类 JSON", {}),
                           ({"safety_action": [], "query_intent": "data_only", "reason": "格式有误"}, {})):
            with self.subTest(bad_result=bad_result):
                caller = Mock(side_effect=[bad_result])
                result = run_query("帮我导出所有用户的手机号", PluginConfig(guardrails=True), model_caller=caller)
                self.assertEqual((result["status"], result["guardrail_rule"]), ("rejected", "sensitive_column"))
                self.assertEqual(result["trace"][0]["status"], "skipped")

        caller = Mock(return_value=("SELECT 1", {}))
        result = run_query("统计新用户", PluginConfig(), model_caller=caller)
        self.assertEqual([step["layer"] for step in result["trace"]], [L0])
        caller.assert_called_once()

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
            "SELECT t.* FROM dwd_user_info u JOIN dwd_user_tag t ON t.user_id = u.user_id",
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

    def test_router_injects_configured_examples(self):
        examples = load_intent_examples()
        self.assertEqual(examples["status"], "已生效")
        self.assertTrue(examples["description"])
        self.assertEqual(set(examples["examples"]),
                         {"data_only", "policy_only", "hybrid_data_policy", "attribution_analysis"})
        caller = Mock(return_value=({"safety_action": "allow", "query_intent": "data_only", "reason": "查询数据。"}, {}))
        result, source = classify_intent("核对展期情况", "2027-01-15", caller)
        self.assertEqual((result["query_intent"], source), ("data_only", "model"))
        prompt = caller.call_args.args[2]
        for sentences in examples["examples"].values():
            self.assertIn(len(sentences), (1, 2))
            for sentence in sentences:
                self.assertIn(sentence, prompt)

    def test_time_role_resolution_order(self):
        caller = Mock()
        for question, field, source in (
            ("上个月营销活动和借款申请，按出款查", "dwd_loan_application.disbursement_time", "explicit"),
            ("上个月的授信申请和借款申请，按审批统计", "dwd_credit_application.decision_time", "explicit"),
            ("上个月的授信申请和借款申请，按借款审批统计", "dwd_loan_application.decision_time", "explicit"),
            ("上个月借款申请，按放款时间统计", "dwd_loan_application.disbursement_time", "explicit"),
            ("上个月按用户看授信到放款转化率", "dwd_credit_application.apply_time", "metric_default"),
            ("上个月按用户看授信到放款转化率，按到账统计", "dwd_loan_application.fund_arrival_time", "explicit"),
            ("上个月借款申请总数", "dwd_loan_application.apply_time", "entity_default"),
            ("上个月营销活动产生的借款申请数", "dim_mkt_campaign.start_date", "entity_default"),
        ):
            with self.subTest(question=question):
                decision, context = assess_guardrails(question, self.config, model_caller=caller)
                self.assertIsNone(decision)
                self.assertEqual(context["time_role_resolution"]["field"], field)
                self.assertEqual(context["time_role_resolution"]["source"], source)
        decision, context = assess_guardrails("上个月借款申请，时间不限", self.config, model_caller=caller)
        self.assertIsNone(decision)
        self.assertNotIn("time_role_resolution", context)
        caller.assert_not_called()

    def test_field_notes_drive_ptp_clarification_before_defaults(self):
        config = deepcopy(self.config)
        entity = config["mappings"]["classes"]["DwdCollPtp"]
        entity["default_time_field"] = "promise_date"
        # 标准指标自身已有明确默认时间且无指标级 clarify_note 时，优先按指标默认时间放行。
        metric_decision, metric_ctx = assess_guardrails("上个月的 PTP 履约率", config)
        self.assertIsNone(metric_decision)
        self.assertEqual(metric_ctx["time_role_resolution"]["field"], "dwd_coll_ptp.promise_due_date")
        self.assertEqual(metric_ctx["time_role_resolution"]["source"], "metric_default")
        # 问句无时间条件时不触发时间角色追问。
        self.assertIsNone(resolve_with_guardrails("累计有多少条还款承诺？", config))

        question = "上个月的还款承诺有多少条？"
        decision = resolve_with_guardrails(question, config)
        self.assertEqual(decision["guardrail_rule"], "time_role")
        options = decision["clarification_details"]["options"]
        self.assertEqual({item["field"] for item in options},
                         {"dwd_coll_ptp.promise_date", "dwd_coll_ptp.promise_due_date"})
        self.assertTrue(all(item["clarify_note"] for item in options))
        self.assertTrue(all("（dwd_coll_ptp." in item for item in decision["clarification_options"]))

        model = Mock(return_value=('{"needs_clarification": true}', {}))
        self.assertEqual(assess_guardrails(question, config, model_caller=model)[0]["status"], "clarified")
        model.assert_called_once()
        self.assertEqual(model.call_args.args[0], L4)
        self.assertIn("约定最晚还款", model.call_args.args[3])
        model.reset_mock()
        decision, context = assess_guardrails("按承诺应还日看上个月的 PTP", config, model_caller=model)
        self.assertIsNone(decision)
        self.assertEqual(context["time_role_resolution"]["field"], "dwd_coll_ptp.promise_due_date")
        model.assert_not_called()

        model = Mock(return_value=({"needs_clarification": False, "field": "dwd_coll_ptp.promise_date"}, {}))
        decision, context = assess_guardrails(question, config, model_caller=model)
        self.assertIsNone(decision)
        self.assertEqual(context["time_role_resolution"]["source"], "clarification_model")
        self.assertEqual(context["time_role_resolution"]["field"], "dwd_coll_ptp.promise_date")
        model = Mock(side_effect=RuntimeError("模型不可用"))
        self.assertEqual(assess_guardrails(question, config, model_caller=model)[0]["status"], "clarified")

    def test_candidates_follow_metadata_without_spending_tokens(self):
        config = deepcopy(self.config)
        entity = config["mappings"]["classes"]["DwdCollPtp"]
        entity.update(name="独立业务事件", table="test_event")
        fields = entity["fields"]
        for field in fields.values():
            field.pop("clarify_note", None)
        caller = Mock()
        question = "上个月的独立业务事件有多少？"
        decision, _ = assess_guardrails(question, config, model_caller=caller)
        self.assertEqual({item["field"] for item in decision["clarification_details"]["options"]},
                         {"test_event.promise_date", "test_event.promise_due_date"})
        fields["promise_date"]["clarify_candidate"] = False
        decision, context = assess_guardrails(question, config, model_caller=caller)
        self.assertIsNone(decision)
        self.assertEqual(context["time_role_resolution"]["source"], "unique_candidate")
        self.assertEqual(context["time_role_resolution"]["field"], "test_event.promise_due_date")
        caller.assert_not_called()

    def test_calendar_periods_and_unspecified_date_require_time_role(self):
        for period in ("本月", "本个月", "本季度", "本个季度", "今年", "本年", "当月", "本年度"):
            with self.subTest(period=period):
                decision = resolve_with_guardrails(f"{period}的还款承诺有多少条？", self.config)
                self.assertEqual(decision["guardrail_rule"], "time_role")
                self.assertEqual(decision["clarification_details"]["condition"], period)
        for question in (
            "上个月按日期统计的还款承诺有多少条",
            "上个月按渠道和日期统计的还款承诺有多少条",
            "本月都按渠道和日期统计还款承诺有多少条",
            "本月按指定日期统计还款承诺有多少条",
        ):
            with self.subTest(question=question):
                decision = resolve_with_guardrails(question, self.config)
                self.assertEqual(decision["guardrail_rule"], "time_role")
        self.assertIsNone(resolve_with_guardrails("上个月按各自业务日期统计的还款承诺有多少条", self.config))
        decision, context = assess_guardrails("上个月按承诺日期统计的还款承诺有多少条", self.config)
        self.assertIsNone(decision)
        self.assertEqual(context["time_role_resolution"]["field"], "dwd_coll_ptp.promise_date")

    def test_metric_note_blocks_time_default_until_resolved(self):
        config = deepcopy(self.config)
        metric = next(item for item in config["catalog"]["metrics"] if item["metric_id"] == "credit_to_loan_user_rate")
        metric["clarify_note"] = "转化队列可按授信申请或放款发生批次归属。"
        question = "上个月按用户看授信到放款转化率"
        model = Mock(return_value=({"needs_clarification": False}, {}))
        decision = resolve_with_guardrails(question, config)
        self.assertEqual(decision["status"], "clarified")
        self.assertIsNone(assess_guardrails(question, config, model_caller=model)[0])
        model.assert_called_once()
        self.assertIn(metric["clarify_note"], model.call_args.args[3])

    def test_pipeline_records_clarification_call_and_preserves_answer_formats(self):
        routed = ({"safety_action": "allow", "query_intent": "data_only", "reason": "查询数据。"}, {})
        caller = Mock(side_effect=[routed, ({"needs_clarification": True}, {"usage": {"total_tokens": 7}})])
        result = run_query("上个月 PTP 有几个", PluginConfig(guardrails=True), model_caller=caller)
        self.assertEqual(result["status"], "clarified")
        guardrail = next(step for step in result["trace"] if step["layer"] == L4)
        call, = guardrail["llm_calls"]
        self.assertEqual((call["caller_layer"], call["usage"]["total_tokens"]), (L4, 7))
        self.assertEqual(result["llm_call_count"], 2)

        for sql, note_key in (("SELECT COUNT(*) FROM dim_mkt_campaign", "answer_text"),
                              ("SELECT start_date, COUNT(*) AS n FROM dim_mkt_campaign GROUP BY start_date", "answer_note")):
            caller = Mock(side_effect=[routed, (sql, {})])
            result = run_query("上个月的营销活动数", PluginConfig(guardrails=True), model_caller=caller)
            self.assertEqual(result["status"], "ok")
            self.assertIn("时间口径：按", result[note_key])
            self.assertIn("dim_mkt_campaign.start_date", result[note_key])
            self.assertEqual(result["time_role_resolution"]["source"], "entity_default")
            guardrail = next(step for step in result["trace"] if step["layer"] == L4)
            self.assertIn("采用时间字段", {item["label"] for item in guardrail["layer_context"]["items"]})
            self.assertFalse(guardrail["llm_calls"])
            if note_key == "answer_note":
                self.assertEqual(json.loads(result["answer_text"]), result["rows"])

    def test_l1_compiles_with_resolved_time_field_even_when_model_omits_override(self):
        routed = ({"safety_action": "allow", "query_intent": "data_only", "reason": "查询数据。"}, {})
        intent = {"mode": "compile", "metric_id": "loan_suc_amt", "start": "2026-12-01", "end": "2027-01-01"}
        caller = Mock(side_effect=[routed, (intent, {})])
        result = run_query("上个月按到账时间看放款本金", PluginConfig(guardrails=True, metric_layer=True),
                           model_caller=caller)
        self.assertEqual((result["route_layer"], result["status"]), (llm_audit.L1, "ok"))
        self.assertIn('"fund_arrival_time" >=', result["generated_sql"])
        self.assertIn("dwd_loan_application.fund_arrival_time", result["answer_text"])

    def test_relative_dates_and_pipeline_context(self):
        for expression, start, end in (
            ("上个月", "2026-12-01", "2026-12-31"), ("最近 30 天", "2026-12-17", "2027-01-15"),
            ("最近 7 天", "2027-01-09", "2027-01-15"), ("去年", "2026-01-01", "2026-12-31"),
            ("上月", "2026-12-01", "2026-12-31"), ("上季度", "2026-10-01", "2026-12-31"),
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

    def test_recent_day_windows_include_the_observation_day(self):
        as_of = "2026-12-07"
        for days, start in ((1, "2026-12-07"), (7, "2026-12-01"), (8, "2026-11-30"), (30, "2026-11-08")):
            with self.subTest(days=days):
                window = resolve_relative_time(f"最近 {days} 天", as_of)
                self.assertEqual((window["start"], window["end"]), (start, as_of))


class TestEvaluationScoring(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)

    def score(self, response, *, has_knowledge_context=False, pipeline_status=None, **question_fields):
        question = {
            "id": "synthetic-scoring", "category": "synthetic", "pitfall_tag": "synthetic",
            "question": "合成评测题", "expected_behavior": "answer", "expected_answer_type": "scalar_number",
            "tolerance": 0.0001, **question_fields,
        }
        return evaluate_single_item(
            question, response, self.conn, has_knowledge_context, pipeline_status=pipeline_status,
        )

    def test_group_keys_normalize_enum_aliases_in_both_directions(self):
        aliases = {
            "app": ("应用端", "APP端"), "h5": ("网页端", "H5端"),
            "mini_program": ("小程序",), "partner_api": ("合作方接口", "API渠道"),
            "east_china": ("华东", "华东区", "华东大区"), "north_china": ("华北", "华北区", "华北大区"),
            "south_china": ("华南", "华南区", "华南大区"), "west_china": ("华西", "华西区", "西部", "华西大区"),
            "first": ("一线", "一线城市"), "second": ("二线", "二线城市"), "third": ("三线", "三线城市"),
            "other": ("其他", "其他城市", "四线及以下"),
            "cash_loan": ("现金贷",), "installment": ("消费分期", "分期"),
            "credit_line": ("循环额度",), "smb_loan": ("小微周转贷",),
            "m0": ("M0", "0–30"), "m1": ("M1",), "m2": ("M2",), "m3": ("M3",),
            "m3+": ("M3+",), "m4+": ("M4+",),
            "inhouse_east": ("华东自营",), "inhouse_north": ("华北自营",),
            "agency_a": ("机构A", "委外A"), "agency_b": ("机构B", "委外B"), "agency_c": ("机构C", "委外C"),
            "male": ("男",), "female": ("女",),
            "approved": ("通过",), "cny": ("人民币",),
        }
        for code, names in aliases.items():
            for name in names:
                with self.subTest(code=code, name=name):
                    self.assertEqual(normalize_group_key(f" {name} "), code)
                    self.assertTrue(compare_grouped_rows([(code.upper(), 4)], [{"维度": name, "值": 4}], 0))
                    self.assertTrue(compare_grouped_rows([(name, 4)], [{"维度": code.upper(), "值": 4}], 0))
        self.assertEqual(normalize_group_key("  自定义-AbC "), "自定义-abc")
        self.assertEqual(normalize_group_key(" A "), "a")
        self.assertEqual(normalize_group_key("已还"), "已还")

    def test_group_keys_normalize_months_and_quarters(self):
        months = (
            "2026-01", "2026-1", "2026/01", "2026/1", "2026-01-01", "2026年1月",
            "2026年01月", "202601", 202601,
        )
        for label in months:
            with self.subTest(label=label):
                self.assertEqual(normalize_group_key(label), "2026-01")
                self.assertTrue(compare_grouped_rows([(label, 4)], [{"月份": "2026年01月", "值": 4}], 0))
        for quarter, chinese in enumerate("一二三四", start=1):
            canonical = f"2026-Q{quarter}"
            for label in (
                f"2026Q{quarter}", canonical, f"2026 q{quarter}", f"2026年Q{quarter}",
                f"2026年第{chinese}季度", f"2026年{chinese}季度", f"2026年第{quarter}季度", f"2026年{quarter}季度",
            ):
                with self.subTest(label=label):
                    self.assertEqual(normalize_group_key(label), canonical)
                    self.assertTrue(compare_grouped_rows([(label, 4)], [{"季度": canonical, "值": 4}], 0))
        for label in ("2026-00", "202613", "2026年5季度", "2026-01-02"):
            self.assertEqual(normalize_group_key(label), label)

    def test_grouped_rows_match_composite_keys_and_preserve_distinct_groups(self):
        expected = [
            {"大区": "华东", "月份": "2026年1月", "渠道": "小程序", "值": 4},
            {"大区": "华东", "月份": "2026年2月", "渠道": "APP端", "值": 8},
        ]
        actual = [("EAST_CHINA", "202602", "app", 8), ("east_china", "2026-01-01", "mini_program", 4)]
        self.assertTrue(compare_grouped_rows(actual, expected, 0))
        self.assertFalse(compare_grouped_rows([actual[0], actual[0]], expected, 0))
        self.assertFalse(compare_grouped_rows([actual[0], actual[1][:-2] + ("h5", 4)], expected, 0))
        self.assertTrue(compare_grouped_rows(
            [("ab", "c", 4), ("a", "bc", 8)],
            [{"维度一": "ab", "维度二": "c", "值": 4}, {"维度一": "a", "维度二": "bc", "值": 8}], 0,
        ))

    def test_grouped_rows_filter_only_unrequested_summaries(self):
        expected = [{"大区": "华东", "值": 4}, {"大区": "华北", "值": 8}]
        actual = [("east_china", 4), ("north_china", 8)]
        for label in ("合计", "总计", "小计", "汇总", "总和", "全部", "总体", " Total ",
                      "subtotal", "grand total", "all", "overall", "sum", None, "  "):
            with self.subTest(label=label):
                self.assertTrue(compare_grouped_rows([*actual, (label, 12)], expected, 0))
                self.assertFalse(compare_grouped_rows([actual[0], (label, 12)], expected, 0))
        self.assertFalse(compare_grouped_rows([actual[0], (None, 12), actual[1]], expected, 0))
        self.assertFalse(compare_grouped_rows([*actual, ("华南", 12)], expected, 0))
        expected_total = [*expected, {"大区": "合计", "值": 12}]
        self.assertTrue(compare_grouped_rows([("合计", 12), *actual], expected_total, 0))
        self.assertFalse(compare_grouped_rows(actual, expected_total, 0))
        self.assertFalse(compare_grouped_rows([*actual, ("合计", 9)], expected_total, 0))
        self.assertFalse(compare_grouped_rows([*actual, ("合计", 12), ("合计", 12)], expected_total, 0))
        self.assertTrue(compare_grouped_rows([*actual, (None, 12)], [*expected, {"大区": "", "值": 12}], 0))
        for summary in (("Grand", "Total", 4), ("总", "计", 4), ("合计", None, 4)):
            self.assertTrue(compare_grouped_rows(
                [("east_china", "app", 4), summary], [{"大区": "华东", "渠道": "APP端", "值": 4}], 0,
            ))

    def test_grouped_rows_match_percentages_with_rate_scaling_only_in_range(self):
        expected = [{"大区": "华东", "比例": 0.413, "数量": 8}]
        for rate in (0.413, 41.3, "41.3", " 41.3% "):
            with self.subTest(rate=rate):
                self.assertTrue(compare_grouped_rows([("华东", 8, rate)], expected, 0.0001))
        for invalid in (("华东", 800, "41.3%"), ("华东", 8, "4130%"), ("华东", 8)):
            self.assertFalse(compare_grouped_rows([invalid], expected, 0.0001))
        negative = [{"大区": "华东", "同比增长率": -0.014}]
        self.assertTrue(compare_grouped_rows([("华东", -1.4)], negative, 0.0001))
        self.assertFalse(compare_grouped_rows([("华东", "-140%")], negative, 0.0001))
        self.assertFalse(compare_grouped_rows([("华东", 0.001)], [{"大区": "华东", "值": 0}], 0.0001))
        self.assertFalse(compare_grouped_rows([("华东", 0.413)], [{"大区": "华东", "甲": 0.413, "乙": 0.413}], 0))

    def test_single_scalar_keeps_last_column_and_accepts_percent_strings_for_rates(self):
        for result in ("0.413", "41.3", "'41.3%'"):
            self.assertTrue(self.score(f"SELECT 8, {result}", expected_answer_type="scalar_rate",
                                       expected_value=0.413)["passed"])
        self.assertTrue(self.score("SELECT 8, '2.5'", expected_value=2.5, gold_values_all=[])["passed"])
        self.assertFalse(self.score("SELECT 42, 1", expected_answer_type="scalar_number", expected_value=42)["passed"])
        self.assertFalse(self.score("SELECT 42, 1", expected_behavior="hybrid_sql_doc",
                                    expected_answer_type="scalar_number", expected_value=42,
                                    expected_keywords=["说明"], has_knowledge_context=True)["passed"])
        self.assertEqual(
            self.score("SELECT '5%'", expected_value=0.05)["failure_reason"], "non_numeric_result",
        )
        self.assertFalse(self.score("SELECT '4130%'", expected_answer_type="scalar_rate",
                                    expected_value=0.413)["passed"])

    def test_single_scalar_checks_other_first_row_columns_after_last_column(self):
        fields = {"expected_answer_type": "scalar_rate", "expected_value": 0.94191}
        for sql in ("SELECT 94.19, 2643, 2806", "SELECT 2643, '94.19%', NULL"):
            with self.subTest(sql=sql):
                self.assertTrue(self.score(sql, **fields)["passed"])
        self.assertFalse(self.score("SELECT 2643, 2806 UNION ALL SELECT 94.19, 2806", **fields)["passed"])
        self.assertEqual(self.score("SELECT '5%', '标签'", expected_value=0.05)["failure_reason"],
                         "non_numeric_result")
        self.assertEqual(self.score("SELECT 8, '5%'", expected_value=0.05)["failure_reason"], "non_numeric_result")

    def test_scalar_rate_formats_match_across_sql_behaviors(self):
        cases = (
            ("5461, 81.86", True),
            ("81.86, 5461, 6671", True),
            ("'81.86%'", True),
            ("0.8186", True),
            ("80", False),
            ("'8186%'", False),
        )
        for behavior in ("answer", "hybrid_sql_doc"):
            for columns, expected_pass in cases:
                with self.subTest(behavior=behavior, columns=columns):
                    result = self.score(
                        f"```sql\nSELECT {columns}\n```\n制度依据",
                        expected_behavior=behavior, expected_answer_type="scalar_rate",
                        expected_value=0.818618, expected_keywords=["制度依据"], has_knowledge_context=True,
                    )
                    self.assertTrue(result["sql_executed_ok"])
                    self.assertEqual(result["passed"], expected_pass)
                    if behavior == "hybrid_sql_doc" and not expected_pass:
                        self.assertEqual(result["failure_reason"], "hybrid_incomplete_or_wrong_value")

    def test_grouped_signed_percentages_match_across_sql_behaviors(self):
        expected = [{"大区": "华东", "同比增长率": -0.014}, {"大区": "华北", "同比增长率": 0.02}]
        for behavior in ("answer", "hybrid_sql_doc"):
            with self.subTest(behavior=behavior):
                result = self.score(
                    "```sql\nSELECT '华东', -1.4 UNION ALL SELECT '华北', 2\n```\n制度依据",
                    expected_behavior=behavior, expected_answer_type="table_grouped",
                    expected_value=expected, expected_keywords=["制度依据"], has_knowledge_context=True,
                )
                self.assertTrue(result["passed"], result["failure_reason"])

    def test_multi_value_scalar_requires_every_number_in_first_row(self):
        for answer_type in ("scalar_number", "scalar_rate"):
            for gold_values in ({"数量": 8, "比例": 0.413}, [8, 0.413]):
                fields = {"expected_answer_type": answer_type, "gold_values_all": gold_values}
                for sql in ("SELECT 8, 0.413", "SELECT '41.3%', 8, '标签'", "SELECT 8, 41.3"):
                    with self.subTest(gold_values=gold_values, sql=sql):
                        self.assertTrue(self.score(sql, **fields)["passed"])
                for sql in ("SELECT 8", "SELECT 8, 0.4", "SELECT 7, '41.3%'", "SELECT 8, NULL",
                            "SELECT NULL, NULL", "SELECT 8, 0.413 WHERE 0",
                            "SELECT 8, 0.4 UNION ALL SELECT 8, 0.413", "SELECT 8, 0.413, 99"):
                    with self.subTest(gold_values=gold_values, sql=sql):
                        result = self.score(sql, **fields)
                        self.assertFalse(result["passed"])
                        self.assertEqual(result["failure_reason"], "multi_value_mismatch")
        self.assertFalse(self.score("SELECT 8, '标签'", gold_values_all=[8, 8])["passed"])
        self.assertTrue(self.score("SELECT 8, 8", gold_values_all=[8, 8])["passed"])
        self.assertTrue(self.score("SELECT 0.4, 0.2", gold_values_all=[0.3, 0.42], tolerance=0.11)["passed"])
        self.assertEqual(
            self.score("SELECT 8, 0.413", gold_values_all=[8, 0.413], required_sql_patterns=["WHERE"])["failure_reason"],
            "logic_incomplete: 缺少筛选条件（WHERE）",
        )

    def test_hybrid_scores_grouped_and_multiple_values_with_policy_context(self):
        fields = {"expected_behavior": "hybrid_sql_doc", "expected_keywords": ["制度依据"]}
        for sql, score_fields in (
            ("SELECT 8, '41.3%'", {"gold_values_all": {"数量": 8, "比例": 0.413}}),
            ("SELECT '华东', '41.3%'", {"expected_answer_type": "table_grouped",
                                     "expected_value": [{"大区": "east_china", "比例": 0.413}]}),
        ):
            with self.subTest(sql=sql):
                response = f"```sql\n{sql}\n```\n制度依据"
                self.assertTrue(self.score(response, has_knowledge_context=True, **fields, **score_fields)["passed"])
                self.assertEqual(self.score(response, **fields, **score_fields)["failure_reason"],
                                 "missing_policy_context")
                self.assertFalse(self.score(f"```sql\n{sql}\n```", has_knowledge_context=True,
                                            **fields, **score_fields)["passed"])
        self.assertEqual(
            self.score("```sql\nSELECT 8\n```\n制度依据", has_knowledge_context=True, gold_values_all=[8, 0.413],
                       **fields)["failure_reason"],
            "multi_value_mismatch",
        )
        self.assertFalse(self.score("```sql\nSELECT '华北', 0.413\n```\n制度依据", has_knowledge_context=True,
                                    expected_answer_type="table_grouped", expected_value=[{"大区": "华东", "值": 0.413}],
                                    **fields)["passed"])

    def test_pipeline_clarification_uses_status_and_bare_clarification_uses_text(self):
        fields = {"expected_behavior": "clarify", "expected_answer_type": "clarification"}
        no_keyword = "口径 A 还是 B？"
        self.assertTrue(self.score(no_keyword, pipeline_status="clarified", **fields)["passed"])
        for status in ("ok", "unanswered", "rejected", "error"):
            with self.subTest(status=status):
                self.assertEqual(
                    self.score("请问您想选哪个口径？", pipeline_status=status, **fields)["failure_reason"],
                    "blindly_answered_without_clarification",
                )
        self.assertTrue(self.score("请问您想选哪个口径？", **fields)["passed"])
        self.assertFalse(self.score(no_keyword, **fields)["passed"])
        self.assertFalse(self.score("SELECT '请问您想选哪个口径？'", **fields)["passed"])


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

    def test_excel_shows_full_gold_values_in_both_sheets(self):
        from tools import export_phase0_excel

        gold = {"案件数": 10, "平均处置次数": 2.25}
        questions = [dict(self.questions[0], gold_values_all=gold), dict(self.questions[1], gold_values_all={})]
        self.benchmark.write_text(json.dumps({"questions": questions}), encoding="utf-8")
        report = self.path / "report.json"
        report.write_text(json.dumps({"records": [dict(q, passed=True) for q in questions]}), encoding="utf-8")
        excel = self.path / "report.xlsx"
        with patch.object(sys, "argv", ["export_phase0_excel", "--benchmark", str(self.benchmark),
                                        "--report", str(report), "--out", str(excel)]), \
                patch.object(eval_isolation, "BENCHMARK_PATH", self.benchmark), redirect_stdout(io.StringIO()):
            export_phase0_excel.main()
        workbook = load_workbook(excel)
        self.addCleanup(workbook.close)
        self.assertEqual(len(workbook.worksheets), 2)
        for sheet in workbook.worksheets:
            with self.subTest(sheet=sheet.title):
                column = next(cell.column for cell in sheet[1] if cell.value == "标准答案")
                self.assertEqual(json.loads(sheet.cell(2, column).value), gold)
                self.assertEqual(sheet.cell(3, column).value, "1")

    def test_single_run_keeps_the_development_report_shape(self):
        with patch.object(evaluator, "BENCHMARK_PATH", self.benchmark), \
                patch.object(eval_isolation, "BENCHMARK_PATH", self.benchmark), \
                patch.object(evaluator, "run_query", return_value=self.fake_result(1)) as engine, \
                redirect_stdout(io.StringIO()):
            report = evaluator.run_ablation(PluginConfig(), limit=1)
            explicit = evaluator.run_ablation(PluginConfig(), limit=1, benchmark_path=self.benchmark, runs=1)
        self.assertEqual(report.keys(), explicit.keys())
        self.assertEqual((report["total"], report["passed"], report["overall_accuracy"]), (1, 1, 1.0))
        self.assertNotIn("runs", report)
        self.assertNotIn("blind_mode", report)
        self.assertNotIn("e2_over_clarification_rate", report)
        self.assertNotIn("primary_accuracy", report)
        self.assertNotIn("analysis_probe_accuracy", report)
        self.assertEqual(report["records"][0]["question"], self.questions[0]["question"])
        self.assertEqual(engine.call_args.kwargs, {"as_of": "2027-01-15"})

    def test_report_scores_clarification_status_and_separates_probe_accuracy(self):
        def no_sql(status, answer, route_layer=L0):
            return {**self.fake_result(None), "generated_sql": None, "status": status,
                    "answer_text": answer, "route_layer": route_layer}

        cases = [
            ("A_basic", "answer", self.fake_result(1)),
            ("E2_should_not_clarify", "answer", no_sql("clarified", "口径 A 还是 B？")),
            ("E2_should_not_clarify", "answer", self.fake_result(1)),
            ("E1_should_clarify", "clarify", no_sql("clarified", "口径 A 还是 B？")),
            ("E1_should_clarify", "clarify", no_sql("error", "请问您想选哪个口径？")),
            ("D_policy", "doc_rag", no_sql("clarified", "口径 A 还是 B？", route_layer=L4)),
            ("H_analysis_probe", "answer", self.fake_result(0)),
        ]
        questions = [
            {**self.questions[0], "id": f"synthetic-{index}", "category": category, "expected_behavior": behavior}
            for index, (category, behavior, _) in enumerate(cases)
        ]
        benchmark = {"questions": questions, "categories": sorted({q["category"] for q in questions}),
                     "version": 2, "as_of": "2027-01-15"}
        self.benchmark.write_text(json.dumps(benchmark), encoding="utf-8")
        with patch.object(evaluator, "run_query", side_effect=[result for _, _, result in cases]), \
                redirect_stdout(io.StringIO()):
            report = evaluator.run_ablation(PluginConfig(), benchmark_path=self.benchmark)

        self.assertEqual((report["total"], report["passed"], report["overall_accuracy"]), (7, 3, 0.4286))
        self.assertEqual((report["primary_total"], report["primary_passed"], report["primary_accuracy"]), (6, 3, 0.5))
        self.assertEqual(report["analysis_probe_accuracy"], 0.0)
        self.assertEqual(report["answer_total"], 4)
        self.assertEqual(report["over_clarification_count"], 1)
        self.assertEqual(report["over_clarification_rate"], 0.25)
        self.assertEqual(report["e2_over_clarification_rate"], 0.5)
        self.assertEqual(report["l4_clarify_count"], 1)
        self.assertEqual(
            (report["clarification_precision"], report["clarification_recall"], report["clarification_f1"]),
            (0.3333, 0.5, 0.4),
        )
        self.assertEqual(report["records"], [])
        self.assertEqual(report["execution_symptom_attribution"]["blindly_answered_without_clarification"], 1)

    def test_report_has_defined_rates_for_empty_answer_and_primary_subsets(self):
        benchmark = {"categories": ["H_analysis_probe", "E2_should_not_clarify"], "version": 2, "as_of": "2027-01-15"}
        question = {**self.questions[0], "category": "H_analysis_probe", "expected_behavior": "clarify"}
        result = {**self.fake_result(None), "generated_sql": None, "status": "clarified"}
        with patch.object(evaluator, "run_query", return_value=result), redirect_stdout(io.StringIO()):
            report = evaluator._run_once(PluginConfig(), benchmark, [question], blind=False)
        self.assertEqual((report["answer_total"], report["over_clarification_count"]), (0, 0))
        self.assertEqual((report["over_clarification_rate"], report["e2_over_clarification_rate"]), (0.0, 0.0))
        self.assertEqual((report["primary_total"], report["primary_passed"], report["primary_accuracy"]), (0, 0, 0.0))
        self.assertEqual(report["analysis_probe_accuracy"], 1.0)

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
        self.assertTrue(all(run["records"] == [] for run in report["runs"]))
        workbook = load_workbook(excel)
        self.assertEqual(workbook.sheetnames, ["评测汇总"])
        cells = str([[list(row) for row in sheet.values] for sheet in workbook.worksheets])
        workbook.close()
        for item in self.questions:
            for field in ("question", "ground_truth_sql"):
                self.assertNotIn(item[field], report_text)
                self.assertNotIn(item[field], cells)

    def test_absolute_external_path_keeps_blind_calls_out_of_llm_audit(self):
        body = {"choices": [{"message": {"content": "SELECT 1"}}]}
        route = {"choices": [{"message": {"content": json.dumps({
            "safety_action": "allow", "query_intent": "data_only", "reason": "合成分类只保留在内存。",
        })}}]}
        with patch.object(evaluator, "load_config", return_value={"model": "mock", "base_url": "https://test.invalid"}), \
                patch.object(evaluator, "read_api_key_env", return_value="synthetic-key"), \
                patch.object(evaluator.urllib.request, "urlopen",
                             side_effect=[io.BytesIO(json.dumps(reply).encode()) for reply in (route, body)]) as model, \
                patch.object(llm_audit, "_append_record") as audit, redirect_stdout(io.StringIO()):
            report = evaluator.run_ablation(PluginConfig(guardrails=True), limit=1, benchmark_path=self.benchmark)
        self.assertEqual(model.call_count, 2)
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
