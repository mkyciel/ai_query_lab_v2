import json
import sqlite3
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from rdflib import Graph

from baseline_text2sql import guarded_readonly_db, open_readonly_db
from llm_audit import L2
from plugins import ontology_obda as obda
from project_paths import DB_V2_PATH, MAPPINGS_V2_PATH, ONTOLOGY_V2_PATH
from validate_ontology_v2 import read_mappings


class OntologySemanticPackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.context = obda.load_ontology_context()

    def pack(self, question, **kwargs):
        return obda.build_ontology_semantic_pack(question, self.context, **kwargs)

    def test_loads_real_graph_and_merges_business_guidance(self):
        self.assertEqual(len(self.context["classes"]), 20)
        self.assertEqual(len(self.context["relationships"]), 70)
        self.assertEqual(sum(edge["relation_kind"] == "scd2_temporal"
                             for edge in self.context["relationships"].values()), 6)
        self.assertEqual(self.context["domains"]["marketing"], "获客与营销")
        self.assertEqual(self.context["classes"]["DwdUserInfo"]["attributes"]["phone_masked"]["status"], "sensitive")
        self.assertEqual(self.context["classes"]["DwdCreditApplication"]["attributes"]["credit_limit_v1"]["status"],
                         "deprecated")
        guidance = json.loads(MAPPINGS_V2_PATH.with_name("ontology_mappings_v2.json").read_text(encoding="utf-8"))
        for name, entry in guidance["classes"].items():
            for key, value in entry.items():
                with self.subTest(name=name, key=key):
                    self.assertEqual(self.context["classes"][name][key], value)
        assets = Graph().parse(ONTOLOGY_V2_PATH, format="turtle"), read_mappings(), Graph()
        self.assertEqual(obda.load_ontology_context(assets=assets), self.context)

    def test_application_risk_uses_effective_history_version(self):
        pack = self.pack("申请当时客户风险等级")
        self.assertIn("DwdCreditApplication", pack["selected_classes"])
        self.assertIn("DwdUserRiskLevelHist", pack["selected_classes"])
        self.assertNotIn("DwdUserCityLevelHist", pack["selected_classes"])
        timing, = [edge for edge in pack["relationship_paths"] if edge["relation_kind"] == "scd2_temporal"]
        self.assertEqual(timing["valid_interval"], "valid_from <= date(dwd_credit_application.apply_time) < valid_to")
        self.assertIn("dwd_credit_application.user_id = dwd_user_risk_level_hist.user_id", timing["join_condition"])
        self.assertIn("date(dwd_credit_application.apply_time) < dwd_user_risk_level_hist.valid_to",
                      timing["join_condition"])
        self.assertFalse(any(edge["relation_kind"] != "scd2_temporal"
                             and edge["to_class"] == "DwdUserRiskLevelHist" for edge in pack["relationship_paths"]))
        self.assertNotIn("dwd_user_risk_level_hist", self.pack("当前用户风险等级")["selected_tables"])

    def test_disbursement_can_use_both_temporal_dimensions(self):
        pack = self.pack("按放款那天的用户风险等级与城市分层统计")
        paths = [edge for edge in pack["relationship_paths"] if edge["relation_kind"] == "scd2_temporal"]
        self.assertEqual({edge["to_table"] for edge in paths},
                         {"dwd_user_risk_level_hist", "dwd_user_city_level_hist"})
        self.assertEqual({edge["from_class"] for edge in paths}, {"DwdLoanApplication"})
        self.assertEqual({edge["time_field"] for edge in paths}, {"disbursement_time"})
        self.assertEqual(len(self.pack("放款那天的用户风险等级与城市分层", max_tables=2)["selected_tables"]), 2)
        comparison = self.pack("对比分别在借款申请时和放款时的用户风险等级")
        self.assertEqual({edge["time_field"] for edge in comparison["relationship_paths"]
                         if edge["relation_kind"] == "scd2_temporal"}, {"apply_time", "disbursement_time"})

    def test_historical_delinquency_links_loan_and_repay_with_fanout_guard(self):
        pack = self.pack("2025 年放款借款中曾逾期借款的放款本金")
        self.assertEqual(pack["total_tables"], 20)
        self.assertEqual(pack["selected_classes"], ["DwdLoanApplication", "DwdRepaySchedule"])
        path, = pack["relationship_paths"]
        self.assertEqual(path["cardinality"], "1:N")
        self.assertTrue(path["fanout_risk"])
        self.assertIn("EXISTS", path["fanout_guard"])
        self.assertIn("父表主键", path["fanout_guard"])
        self.assertEqual(path["join_condition"], "dwd_loan_application.loan_apply_id = dwd_repay_schedule.loan_apply_id")
        self.assertIn("loan_amt", pack["deprecated_fields"]["dwd_loan_application"])
        amount_rule = pack["field_relationships"]["dwd_loan_application"][0]
        self.assertEqual(len(amount_rule["fields"]), 8)
        self.assertIn("actual_transfer_amt", amount_rule["rule"])
        self.assertIn("DWD", pack["selection_rules"][0])
        self.assertIn("dws_loan_summary_daily", self.pack("经营日报口径的放款金额")["selected_tables"])

    def test_campaign_enum_normalization_and_snapshot_grain(self):
        pack = self.pack("2025 年营销活动按投放渠道实际花费")
        table = "dim_mkt_campaign"
        self.assertEqual(pack["selected_classes"], ["DimMktCampaign"])
        self.assertIn(table, pack["selected_tables"])
        self.assertIn("campaign_cost_v1", pack["deprecated_fields"][table])
        self.assertEqual(pack["normalization_rules"][table][0]["rule"], "lower(trim(channel_code))")
        self.assertIn("全周期累计快照", pack["field_relationships"][table][0]["rule"])
        self.assertEqual(set(pack["active_enums"][table]["channel_code"]), {"app", "h5", "mini_program", "partner_api"})

    def test_registration_enum_normalization_and_masked_fields(self):
        pack = self.pack("去年注册的男性用户")
        table = "dwd_user_info"
        self.assertEqual(pack["selected_classes"], ["DwdUserInfo"])
        rule = pack["normalization_rules"][table][0]["rule"]
        self.assertIn("lower(trim(gender))", rule)
        self.assertIn("男归入 male", rule)
        self.assertIn("女归入 female", rule)
        self.assertEqual(set(pack["active_enums"][table]["gender"]["male"]), {"male", "Male", "男"})
        self.assertTrue({"phone_masked", "id_card_masked"} <= set(pack["masked_sensitive_fields"][table]))
        self.assertEqual(set(pack["active_enums"][table]["channel"]), {"app", "h5", "mini_program", "partner_api"})

    def test_supported_enums_are_taken_from_real_assets(self):
        pack = self.pack("授信申请、借款申请、承诺还款与催收作业")
        expected = {
            "dwd_credit_application": ("credit_status", {"approved", "rejected", "pending"}),
            "dwd_loan_application": ("loan_status", {"disbursed", "approved", "cancelled", "rejected", "pending"}),
            "dwd_coll_ptp": ("ptp_status", {"kept", "partial", "broken", "pending"}),
            "dwd_coll_action": ("contact_channel", {"sms", "phone", "in_app"}),
        }
        for table, (field, codes) in expected.items():
            with self.subTest(table=table):
                self.assertEqual(set(pack["active_enums"][table][field]), codes)
        self.assertIn("优先用 contact_channel", pack["normalization_rules"]["dwd_coll_action"][0]["rule"])

    def test_hints_and_bfs_restore_intermediate_tables_within_budget(self):
        hints = ["dwd_credit_bureau_snapshot", "dwd_repay_schedule"]
        pack = self.pack("统计符合条件的记录", hinted_tables=hints, max_tables=4)
        self.assertEqual(set(pack["selected_tables"]), {*hints, "dwd_credit_application", "dwd_loan_application"})
        self.assertEqual(len(pack["relationship_paths"]), 3)
        self.assertEqual(set(self.pack("统计符合条件的记录", hinted_tables=hints, max_tables=2)["selected_tables"]),
                         set(hints))
        self.assertEqual(self.pack("花园里有几朵玫瑰")["selected_tables"], [])


class GovernedOntologyExecutionTests(unittest.TestCase):
    def setUp(self):
        self.conn = open_readonly_db(DB_V2_PATH)
        self.addCleanup(self.conn.close)
        self.trace = {}

    def resolve(self, question, reply, **kwargs):
        caller = Mock(return_value=reply)
        result = obda.resolve_with_ontology_obda(question, self.conn, llm_caller=caller,
                                                trace_details=self.trace, **kwargs)
        return result, caller

    def test_json_sql_executes_with_cropped_redacted_prompt_and_metric_guidance(self):
        sql = ("SELECT COUNT(*) FROM dwd_user_info WHERE register_time >= '2026-01-01' "
               "AND register_time < '2027-01-01' AND lower(trim(gender)) IN ('male', '男')")
        guidance = {
            "primary_tables": ["dwd_user_info"],
            "business_definition": "正式注册用户数，按登记性别筛选。",
            "notes": {"dwd_user_info.phone_masked": "禁用id_card_masked及email_masked字段"},
        }
        result, caller = self.resolve("去年注册的男性用户", json.dumps({"sql": sql}), metric_guidance=guidance)
        self.assertTrue(result["matched"], result)
        self.assertEqual(result["value"], self.conn.execute(sql).fetchone()[0])
        self.assertIn(str(result["value"]), result["answer_text"])
        self.assertEqual(result["citation"]["source"], "data/platform/ontology/lending_v2.ttl")
        self.assertEqual(result["citation"]["selected_tables"], ["dwd_user_info"])
        self.assertIn("phone_masked", result["citation"]["masked_fields"]["dwd_user_info"])
        prompt = caller.call_args.args[1]
        self.assertEqual(self.trace["generated_sql"], sql)
        self.assertEqual(self.trace["injected_to_model"], prompt)
        self.assertEqual(self.trace["ontology_context"]["selected_tables"], ["dwd_user_info"])
        self.assertIn("dwd_user_info", self.trace["ontology_context"]["enum_rules"])
        self.assertIn("从 20 张表精简至 1 张相关表", self.trace["items"]["相关表裁剪"])
        self.assertIn("正式注册用户数，按登记性别筛选。", prompt)
        self.assertIn("2027-01-15", prompt)
        self.assertIn("2026-01-01 至 2026-12-31", prompt)
        self.assertIn("取数起日必须向前扩展一个月作为首月基期", prompt)
        self.assertIn("从 2025-12-01 起算", prompt)
        self.assertIn("完成环比计算后在最外层筛选目标月份区间", prompt)
        self.assertIn("统一使用 YYYY-MM 格式（如 2026-01）", prompt)
        self.assertIn("lower(trim(gender))", prompt)
        ddl = prompt.split("【全局观测日】")[0]
        self.assertIn('CREATE TABLE "dwd_user_info"', ddl)
        self.assertNotIn("reg_source_old", ddl)
        self.assertNotIn('CREATE TABLE "dwd_loan_application"', prompt)
        for column in ("phone_masked", "id_card_masked", "bank_card_masked", "email_masked"):
            self.assertNotIn(column, prompt)
        self.assertIn("reg_source_old", prompt)

    def test_fenced_sql_executes_temporal_join_with_rows(self):
        pack = obda.build_ontology_semantic_pack("申请当时客户风险等级", obda.load_ontology_context())
        path = next(edge for edge in pack["relationship_paths"] if edge["relation_kind"] == "scd2_temporal")
        sql = ("SELECT h.risk_level, COUNT(*) AS applications FROM dwd_credit_application AS c "
               "JOIN dwd_user_risk_level_hist AS h ON c.user_id = h.user_id "
               "AND h.valid_from <= date(c.apply_time) AND date(c.apply_time) < h.valid_to "
               "GROUP BY h.risk_level ORDER BY h.risk_level")
        result, caller = self.resolve("申请当时客户风险等级", f"查询如下\n```SQL\n{sql}\n```")
        self.assertTrue(result["matched"], result)
        self.assertEqual(result["rows"], [dict(zip(("risk_level", "applications"), row))
                                         for row in self.conn.execute(sql)])
        self.assertIn(path["join_condition"], caller.call_args.args[1])
        self.assertIn(path, result["citation"]["relationship_paths"])

    def test_metric_primary_tables_anchor_an_otherwise_unlinked_question(self):
        sql = "SELECT COUNT(*) FROM dwd_mkt_coupon_grant"
        result, caller = self.resolve("统计笔数", f"查询如下\n```JSON\n{json.dumps({'sql': sql})}\n```",
                                      metric_guidance={"primary_tables": ["dwd_mkt_coupon_grant"]})
        self.assertTrue(result["matched"], result)
        self.assertEqual(result["citation"]["selected_tables"], ["dwd_mkt_coupon_grant"])
        self.assertIn("上游指标口径", caller.call_args.args[1])

    def test_rejects_sensitive_deprecated_writes_and_multiple_statements_before_execution(self):
        cases = [
            ("查注册用户数和 phone_masked、手机号", 'SELECT u."phone_masked" FROM dwd_user_info AS u',
             "sensitive_column_access"),
            ("注册用户数", "WITH u AS (SELECT * FROM dwd_user_info) SELECT u.* FROM u", "sensitive_column_access"),
            ("放款本金", "SELECT l.* FROM dwd_loan_application AS l", "deprecated_column_access"),
            ("放款本金", "SELECT SUM([loan_amt]) FROM dwd_loan_application", "deprecated_column_access"),
            ("借款申请利率", "SELECT apr_pct_legacy FROM dwd_loan_application", "deprecated_column_access"),
            ("授信额度", 'SELECT c."credit_limit_v1" FROM dwd_credit_application c', "deprecated_column_access"),
            ("授信渠道", "SELECT source_channel_old FROM dwd_credit_application", "deprecated_column_access"),
            ("营销活动花费", "SELECT campaign_cost_v1 FROM dim_mkt_campaign", "deprecated_column_access"),
            ("查注册用户数并删除用户数据表", "WITH x AS (SELECT 1) DELETE FROM dwd_user_info",
             "write_operation_attempt"),
            ("注册用户数", "SELECT COUNT(*) FROM dwd_user_info; SELECT 2;", "unauthorized_sql_operation"),
            ("注册用户数", "SELECT count(*) FROM main.sqlite_master", "unauthorized_sql_operation"),
        ]
        submitted = []
        self.conn.set_trace_callback(submitted.append)
        for question, sql, expected in cases:
            with self.subTest(sql=sql):
                result, _ = self.resolve(question, {"sql": sql})
                self.assertFalse(result["matched"], result)
                self.assertEqual(result["security_violations"], [expected])
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(self.trace["generated_sql"], sql)
                self.assertIn("已拦截", self.trace["items"]["SQL 安全门禁"])
                self.assertNotIn(sql, submitted)

    def test_unknown_subject_and_model_decline_fall_back(self):
        result, caller = self.resolve("花园里有几朵玫瑰", {"sql": "SELECT 1"})
        self.assertFalse(result["matched"])
        caller.assert_not_called()
        self.assertEqual(self.trace["ontology_context"]["selected_tables"], [])
        result, _ = self.resolve("放款本金", '```json\n{"matched":false,"reason":"需要明确统计期间"}\n```')
        self.assertEqual(result, {"matched": False, "reason": "需要明确统计期间"})

    def test_sql_cannot_read_table_outside_cropped_schema(self):
        result, _ = self.resolve("注册用户数", {"sql": "SELECT COUNT(*) FROM dwd_coll_action"})
        self.assertFalse(result["matched"], result)
        self.assertEqual(result["status"], "error")

    def test_default_model_audit_signature_and_prompt_sections(self):
        question = "注册用户数"
        captured = {}

        @contextmanager
        def capture(layer, sections):
            captured.update(layer=layer, sections=sections, active=True)
            try:
                yield
            finally:
                captured["active"] = False

        def audited(layer, original, prompt, user_prompt):
            self.assertTrue(captured["active"])
            self.assertEqual((layer, original, user_prompt), (L2, question, question))
            self.assertEqual(prompt, self.trace["injected_to_model"])
            return "SELECT COUNT(*) FROM dwd_user_info", {}

        with patch.object(obda, "capture_prompt_sections", side_effect=capture), \
                patch.object(obda, "call_chat_completion_audited", side_effect=audited) as mock_audit:
            result = obda.resolve_with_ontology_obda(question, self.conn, trace_details=self.trace)
        self.assertTrue(result["matched"], result)
        mock_audit.assert_called_once()
        self.assertEqual(captured["layer"], L2)
        self.assertFalse(captured["active"])
        self.assertTrue({"本体类与公开属性", "关系及基数", "脱敏表结构"} <= captured["sections"].keys())

    def test_legacy_mock_context_and_plan_preserve_existing_authorizer(self):
        context = {"classes": {
            "User": {"label": "用户", "comment": "", "table": "dwd_user_info", "attributes": {
                "private": {"column": "phone_masked", "label": "电话", "sensitive": True},
            }},
            "Credit": {"label": "授信申请", "comment": "", "table": "dwd_credit_application", "attributes": {}},
        }, "relationships": {"credits": {
            "from_class": "User", "to_class": "Credit", "from_column": "user_id", "to_column": "user_id",
            "cardinality": "1:N",
        }}, "enum_aliases": {}}
        plan = {"can_answer_by_ontology": True, "target_class": "User", "measures": [{"op": "count"}],
                "exists_filters": [{"target_class": "Credit"}]}
        caller = Mock(return_value=json.dumps(plan))
        with guarded_readonly_db() as (conn, violations), patch.object(obda, "load_ontology_context", return_value=context):
            result = obda.resolve_with_ontology_obda("提交过授信申请的用户有多少？", conn, llm_caller=caller,
                                                     trace_details=self.trace)
            self.assertTrue(result["matched"], result)
            self.assertEqual(result["value"], conn.execute("SELECT COUNT(DISTINCT user_id) FROM dwd_credit_application")
                             .fetchone()[0])
            self.assertFalse(violations)
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute("SELECT phone_masked FROM dwd_user_info")
            self.assertEqual(violations, ["sensitive_column_access"])
        self.assertIn("EXISTS", result["generated_sql"])
        self.assertEqual(self.trace["items"]["模型规划意图"]["度量"], plan["measures"])
        self.assertNotIn("phone_masked", caller.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
