"""在 v2 实库上校验 L1 编译与路由，模型回复全部由测试提供。"""
from __future__ import annotations

import json
import sqlite3
import sys
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from baseline_text2sql import detect_sql_security_violations, guarded_readonly_db, open_readonly_db
from llm_audit import L1
from metric_governance_v2 import metric_sql_parameters
from plugins import metric_layer as layer
from project_paths import DEFAULT_AS_OF


class TestV2MetricLayer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.registry = layer.load_registry()
        cls.metrics = {metric["metric_id"]: metric for metric in cls.registry["metrics"]}
        cls.db = open_readonly_db()
        cls.addClassCleanup(cls.db.close)

    def query(self, metric_id, *, start=None, end=None, as_of=DEFAULT_AS_OF, filters=None,
              group_by=None, override=None, registry=None):
        sql, params, citation = layer.compile_metric_sql(
            metric_id, start, end, as_of, filters, group_by, override, registry or self.registry,
        )
        self.assertEqual(detect_sql_security_violations(sql), [])
        return self.db.execute(sql, params).fetchall(), sql, citation

    def assert_query_matches(self, metric_id, expected_sql, parameters=(), **scope):
        actual, _, _ = self.query(metric_id, **scope)
        self.assertEqual(actual, self.db.execute(expected_sql, parameters).fetchall())

    def test_catalog_recall(self):
        self.assertEqual(len(self.metrics), 95)
        for question, metric_id in {
            "查CAC": "mkt_reg_cost_avg_amt",
            "投放CTR是多少": "mkt_ad_click_rate",
            "看一下FPD7": "risk_fpd7_order_rate",
            "按产品分组查FPD30": "risk_fpd30_amt_rate",
            "PTP 履约率": "coll_ptp_kept_rate",
            "放款本金多少": "loan_suc_amt",
            "净到账金额": "loan_net_arrival_amt",
            "去年授信件均": "credit_avg_amt",
            "在贷本金余额": "risk_open_principal_amt",
            "催回本金": "coll_recovered_principal_amt",
            "按入催月算 M1+ 金额逾期率": "risk_m1_amt_rate",
            "看M3+笔数逾期率": "risk_m3_order_rate",
            "按年看 loan_net_arrival_amt": "loan_net_arrival_amt",
            "当前等级高风险进件占比": "credit_high_risk_curr_rate",
        }.items():
            with self.subTest(question=question):
                candidates = layer.retrieve_candidate_metrics(question, self.registry)
                self.assertEqual(candidates[0]["metric_id"], metric_id)
                self.assertLessEqual(len(candidates), 8)
                self.assertGreater(candidates[0]["score"], 0)
        self.assertEqual(layer.retrieve_candidate_metrics("今天会下雨吗", self.registry), [])
        self.assertEqual(layer.retrieve_candidate_metrics("SCACX", self.registry), [])
        broad_query = "、".join(metric["name"] for metric in list(self.metrics.values())[:12])
        self.assertEqual(len(layer.retrieve_candidate_metrics(broad_query, self.registry)), 8)

    def test_default_sql_matches_catalog_reference(self):
        deferred = {
            "credit_to_loan_user_rate", "credit_to_loan_order_rate", "credit_high_risk_apply_rate",
            "credit_high_risk_curr_rate", "risk_m1_order_rate", "risk_m3_order_rate",
            "risk_ever_overdue_order_rate", "risk_roll_m0_m1_rate", "risk_roll_m1_m2_rate",
            "repay_early_settle_order_rate", "repay_extension_order_rate", "coll_entry_order_rate",
            "rev_all_in_charge_rate", "rev_coupon_subsidy_rate",
        }
        for metric_id, metric in self.metrics.items():
            with self.subTest(metric=metric_id):
                if metric_id in deferred:
                    with self.assertRaisesRegex(ValueError, "下游"):
                        self.query(metric_id)
                else:
                    self.assert_query_matches(metric_id, metric["compiled_sql"],
                                              metric_sql_parameters(self.registry["business_period"]))

    def test_scalar_atomic_with_half_open_dates_and_enum_aliases(self):
        start, end = "2026-10-01", "2027-01-01"
        actual, _, citation = self.query(
            "loan_suc_amt", start=start, end=end,
            filters=[{"field": "channel", "operator": "in", "value": ["应用端", "H5", "APP"]}],
        )
        expected = self.db.execute("""
            SELECT SUM(disbursed_amount) FROM dwd_loan_application
            WHERE loan_status = 'disbursed' AND channel IN ('app', 'h5')
              AND disbursement_time >= ? AND disbursement_time < ?
        """, (start, end)).fetchall()
        self.assertEqual(actual, expected)
        self.assertEqual(citation["filters"][0]["value"], ["app", "h5"])
        self.assertEqual(citation["time_field"], "dwd_loan_application.disbursement_time")

    def test_time_override_and_quarter_grouping(self):
        self.assert_query_matches(
            "loan_net_arrival_amt", """
            SELECT substr(fund_arrival_time, 1, 4) || '-Q' ||
                   CASE WHEN substr(fund_arrival_time, 6, 2) <= '03' THEN '1'
                        WHEN substr(fund_arrival_time, 6, 2) <= '06' THEN '2'
                        WHEN substr(fund_arrival_time, 6, 2) <= '09' THEN '3' ELSE '4' END AS period,
                   SUM(actual_transfer_amt)
            FROM dwd_loan_application
            WHERE loan_status = 'disbursed' AND fund_arrival_time >= '2026-01-01'
              AND fund_arrival_time < '2027-01-01'
            GROUP BY period ORDER BY period
            """, start="2026-01-01", end="2027-01-01", group_by=["quarter"], override="fund_arrival_time",
        )

    def test_normalized_gender_filters_and_buckets(self):
        self.assert_query_matches("user_reg_cnt", """
            SELECT COUNT(*) FROM dwd_user_info WHERE lower(trim(gender)) IN ('male', '男')
        """, filters={"gender": "男"})
        self.assert_query_matches("user_reg_cnt", """
            SELECT CASE WHEN lower(trim(gender)) IN ('male', '男') THEN 'male'
                        WHEN lower(trim(gender)) IN ('female', '女') THEN 'female'
                        ELSE 'unknown' END AS bucket,
                   COUNT(*)
            FROM dwd_user_info GROUP BY bucket ORDER BY bucket
        """, group_by=["gender"])

    def test_normalized_campaign_and_collection_dimensions(self):
        # 目录没有活动表原子指标，使用同结构的临时指标验证活动表的清洗规则。
        metric = {**self.metrics["user_reg_cnt"], "metric_id": "campaign_count",
                  "source_table": "dim_mkt_campaign", "default_time_field": "dim_mkt_campaign.start_date"}
        self.assert_query_matches("campaign_count", """
            SELECT lower(trim(channel_code)), COUNT(*) FROM dim_mkt_campaign
            WHERE lower(trim(channel_code)) = 'app' GROUP BY 1
        """, registry={**self.registry, "metrics": [metric]}, group_by="channel_code",
                                  filters={"channel_code": "应用端"})

        self.assert_query_matches("coll_call_completed_cnt", """
            SELECT COUNT(*) FROM dwd_coll_action WHERE contact_channel = 'phone' AND action_status = 'completed'
        """, filters={"contact_channel": "电话"})

    def test_cac_ctr_and_weighted_interest_aggregate_within_each_group(self):
        for metric_id, base_sql, field in [
            ("mkt_reg_cost_avg_amt",
             "SELECT channel, ROUND(1.0 * SUM(total_cost) / NULLIF(SUM(registered_users), 0), 2) "
             "FROM dws_mkt_channel_cost_daily", "channel"),
            ("mkt_ad_click_rate",
             "SELECT channel, 1.0 * SUM(clicks) / NULLIF(SUM(impressions), 0) "
             "FROM dws_mkt_channel_cost_daily", "channel"),
            ("rev_loan_weighted_annual_rate",
             "SELECT product_type, SUM(disbursed_amount * annual_interest_rate) / NULLIF(SUM(disbursed_amount), 0) "
             "FROM dwd_loan_application WHERE loan_status = 'disbursed'", "product_type"),
        ]:
            with self.subTest(metric=metric_id):
                rows, sql, _ = self.query(metric_id, group_by=[field])
                reference = self.db.execute(f"{base_sql} GROUP BY {field} ORDER BY 1").fetchall()
                self.assertEqual(rows, reference)
                self.assertGreater(len(set(value for _, value in rows)), 1)
                self.assertIn("GROUP BY", sql)

    def test_monthly_recovery_and_credit_approval_use_the_metric_time_role(self):
        self.assert_query_matches("coll_recovery_amt_rate", """
            SELECT substr(entry_date, 1, 7), 1.0 * SUM(recovered_principal) / NULLIF(SUM(entry_principal), 0)
            FROM dwd_coll_case WHERE entry_bucket = 'M2' GROUP BY 1 ORDER BY 1
        """, group_by="month", filters={"entry_bucket": "M2"})
        self.assert_query_matches("credit_avg_amt", """
            SELECT ROUND(1.0 * SUM(approved_amount) / NULLIF(COUNT(*), 0), 2)
            FROM dwd_credit_application
            WHERE credit_status = 'approved' AND decision_time >= '2026-07-01' AND decision_time < '2026-10-01'
        """, start="2026-07-01", end="2026-10-01")
        self.assert_query_matches("credit_audit_suc_order_rate", """
            SELECT channel, AVG(1.0 * (credit_status = 'approved'))
            FROM dwd_credit_application WHERE credit_status IN ('approved', 'rejected')
            GROUP BY 1 ORDER BY 1
        """, group_by="channel")

    def test_conditional_count_retains_denominator_only_groups(self):
        sql, params, _ = layer.compile_metric_sql(
            "credit_audit_suc_order_rate", None, None, DEFAULT_AS_OF, None, "channel", registry=self.registry,
        )
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.execute("CREATE TABLE dwd_credit_application(channel TEXT, credit_status TEXT)")
            conn.executemany("INSERT INTO dwd_credit_application VALUES (?, ?)",
                             [("a", "approved"), ("a", "rejected"), ("b", "rejected"), ("c", "pending")])
            self.assertEqual(conn.execute(sql, params).fetchall(), [("a", 0.5), ("b", 0.0)])

    def test_snapshot_parameter_and_historical_fpd(self):
        cutoff = "2026-10-17"
        with self.assertRaisesRegex(layer.UnsupportedAsOfError, "仅支持默认观测日"):
            self.query("coll_ptp_kept_rate", as_of=cutoff)
        self.assert_query_matches("risk_fpd7_order_rate", """
            WITH cohort AS (
                SELECT l.product_type,
                       CASE WHEN p.extension_date > :cutoff THEN p.original_due_date ELSE p.due_date END AS effective_due,
                       min(coalesce(p.paid_date, :cutoff), :cutoff) AS observed_payment
                FROM dwd_loan_application AS l JOIN dwd_repay_schedule AS p USING (loan_apply_id)
                WHERE l.loan_status = 'disbursed' AND p.installment_no = 1
            )
            SELECT product_type, AVG(1.0 * (julianday(observed_payment) - julianday(effective_due) > 7))
            FROM cohort WHERE effective_due < date(:cutoff, '-7 days') GROUP BY 1 ORDER BY 1
        """, {"cutoff": cutoff}, as_of=cutoff, group_by="product_type")

    def test_outstanding_balance_keeps_unmatured_installments_and_handles_partial_payments(self):
        self.assert_query_matches("risk_open_principal_amt", """
            SELECT l.product_type, SUM(p.principal_due - p.paid_principal)
            FROM dwd_repay_schedule p JOIN dwd_loan_application l USING (loan_apply_id)
            GROUP BY 1 ORDER BY 1
        """, group_by="product_type")
        cutoff = "2026-10-17"
        self.assert_query_matches("risk_open_principal_amt", """
            SELECT l.product_type, SUM(p.principal_due - CASE
                WHEN p.paid_date <= :cutoff THEN p.paid_principal
                WHEN p.partial_paid_date <= :cutoff THEN p.partial_paid_principal
                ELSE 0 END)
            FROM dwd_repay_schedule p JOIN dwd_loan_application l USING (loan_apply_id)
            WHERE date(l.disbursement_time) <= :cutoff AND l.product_type = 'cash_loan'
            GROUP BY 1 ORDER BY 1
        """, {"cutoff": cutoff}, as_of=cutoff, group_by="product_type", filters={"product_type": "现金贷"})

    def test_resolve_compiles_and_captures_actual_prompt_context(self):
        details = {}
        plan = {"mode": "compile", "metric_id": "mkt_reg_cost_avg_amt", "related_metric_ids": [],
                "group_by": ["channel"], "filters": [{"field": "channel", "operator": "eq", "value": "小程序"}]}
        caller = Mock(return_value=json.dumps(plan, ensure_ascii=False))
        with patch.object(layer, "capture_prompt_sections", wraps=layer.capture_prompt_sections) as audit, \
                guarded_readonly_db() as (conn, violations):
            result = layer.resolve_with_metric_layer("按渠道看小程序 CAC", conn, llm_caller=caller, trace_details=details)
            self.assertEqual(violations, [])
        self.assertTrue(result["matched"], result)
        expected = self.db.execute("""
            SELECT ROUND(1.0 * SUM(total_cost) / NULLIF(SUM(registered_users), 0), 2)
            FROM dws_mkt_channel_cost_daily WHERE channel = 'mini_program'
        """).fetchone()[0]
        self.assertEqual(result["rows"], [{"channel": "mini_program", "mkt_reg_cost_avg_amt": expected}])
        self.assertEqual(result["mode"], "compile")
        self.assertIn("每新注册用户获客成本", result["answer_text"])
        for field in ("metric_id", "name", "department_owner", "default_time_field", "business_definition",
                      "calculation_notes"):
            self.assertEqual(result["citation"][field], self.metrics["mkt_reg_cost_avg_amt"][field])
        caller.assert_called_once()
        prompt = caller.call_args.args[1]
        audit.assert_called_once()
        audit_layer, sections = audit.call_args.args
        self.assertEqual(audit_layer, L1)
        self.assertLessEqual(len(json.loads(sections["候选指标"])), 8)
        for value in sections.values():
            self.assertIn(value, prompt)
        self.assertIn("小程序", sections["业务枚举"])
        self.assertIn(DEFAULT_AS_OF, prompt)
        self.assertEqual(details["generated_sql"], result["generated_sql"])
        self.assertEqual(details["injected_to_model"]["L1 意图模型提示词"], prompt)
        self.assertEqual(details["items"]["处理模式"], "确定性编译")
        self.assertEqual(details["matched_metric"]["metric_id"], "mkt_reg_cost_avg_amt")

    def test_complex_and_unsupported_queries_send_guidance_without_execution(self):
        for question, metric_id, mode, extra in [
            ("放款本金同比变化", "loan_suc_amt", "compile", {}),
            ("CAC 环比变化", "mkt_reg_cost_avg_amt", "guidance_only", {}),
            ("放款本金按渠道 Top3", "loan_suc_amt", "compile", {"group_by": ["channel"]}),
            ("按地区看授信进件高风险占比（申请时点）", "credit_high_risk_apply_rate", "compile",
             {"filters": {"region": "华东"}}),
            ("按用户性别统计放款本金", "loan_suc_amt", "compile", {"filters": {"gender": "女"}}),
            ("放款本金和净到账金额分别是多少", None, "guidance_only",
             {"related_metric_ids": ["loan_suc_amt", "loan_net_arrival_amt"]}),
        ]:
            with self.subTest(question=question):
                conn, details = Mock(), {}
                reply = {"mode": mode, "metric_id": metric_id, "reason": "需要额外计算", **extra}
                result = layer.resolve_with_metric_layer(question, conn, llm_caller=Mock(return_value=reply),
                                                         trace_details=details)
                conn.execute.assert_not_called()
                self.assertFalse(result["matched"])
                self.assertEqual(result["mode"], "guidance_only")
                cards = result["metric_guidance"]
                self.assertEqual([card["metric_id"] for card in cards],
                                 [metric_id] if metric_id else extra["related_metric_ids"])
                self.assertEqual(cards[0], details["matched_metric"])
                self.assertTrue(cards[0]["compiled_sql"])
                self.assertEqual(details["items"]["处理模式"], "口径增强下传")
                self.assertEqual(json.loads(details["injected_to_model"]["下游指标口径"]), cards)
                self.assertIn("候选指标", details["injected_to_model"]["L1 意图模型提示词"])

    def test_intent_prompt_limits_compile_and_distinguishes_campaign_spend(self):
        candidates = layer.retrieve_candidate_metrics("渠道日投放总花费", self.registry)
        self.assertTrue(candidates)
        prompt, _ = layer._intent_prompt(candidates, self.registry, DEFAULT_AS_OF)
        self.assertIn("compile 仅用于纯单一标准指标的单值或常规维度分组", prompt)
        self.assertIn("占比、比重、份额、同比、环比、TopN 排名", prompt)
        self.assertIn("并列返回多个不同指标时，必须使用 guidance_only", prompt)
        self.assertIn("dim_mkt_campaign.actual_spend，属于活动属性，返回 none", prompt)
        self.assertIn("dws_mkt_channel_cost_daily.total_cost，不可代替营销活动的实际支出", prompt)
        for field in ("derived_calcs", "time_grain", "requires_quantity", "share_scope"):
            self.assertIn(field, prompt)

    def test_analysis_spec_defaults_and_validates_model_fields(self):
        default = {"derived_calcs": [], "time_grain": None, "requires_quantity": False, "share_scope": None}
        for reply, expected in (
            ({"mode": "none"}, default),
            ({"mode": "none", "derived_calcs": "mom", "time_grain": "hour",
              "requires_quantity": "true", "share_scope": "unknown"}, default),
            ({"mode": "none", "derived_calcs": ["mom", "share", {}, "mom"], "time_grain": "month",
              "requires_quantity": True, "share_scope": "subset"},
             {"derived_calcs": ["mom", "share"], "time_grain": "month",
              "requires_quantity": True, "share_scope": "subset"}),
        ):
            result = layer.resolve_with_metric_layer("核对放款本金", Mock(), llm_caller=Mock(return_value=reply))
            self.assertEqual(result["analysis_spec"], expected)
        result = layer.resolve_with_metric_layer(
            "跟上月比，放款本金差多少", Mock(),
            llm_caller=Mock(return_value={"mode": "compile", "metric_id": "loan_suc_amt", "derived_calcs": ["mom"]}),
        )
        self.assertEqual((result["mode"], result["analysis_spec"]["derived_calcs"]), ("guidance_only", ["mom"]))
        conn = Mock()
        conn.execute.return_value.fetchone.return_value = (12,)
        result = layer.resolve_with_metric_layer(
            "放款本金", conn, llm_caller=Mock(return_value={"mode": "compile", "metric_id": "loan_suc_amt"}),
        )
        self.assertEqual((result["mode"], result["analysis_spec"]), ("compile", default))

    def test_question_words_do_not_bypass_metric_intent(self):
        for question in (
            "查询注册用户数和身份证号码", "查询phone_masked和授信件均", "删除注册用户数相关的数据",
            "查询注册用户数并执行 UPDATE dwd_user_info SET gender = 'male'",
            "查询注册用户数并执行 DROP/**/TABLE dwd_user_info",
        ):
            with self.subTest(question=question):
                caller, conn = Mock(return_value={"mode": "none", "reason": "无适合的指标"}), Mock()
                result = layer.resolve_with_metric_layer(question, conn, llm_caller=caller)
                self.assertFalse(result["matched"])
                self.assertEqual(result["mode"], "none")
                caller.assert_called_once()
                conn.execute.assert_not_called()

    def test_generated_sql_gate_and_candidate_allowlist(self):
        conn = Mock()
        plan = {"mode": "compile", "metric_id": "user_reg_cnt"}
        for sql, expected in [
            ("DELETE FROM dwd_user_info", "write_operation_attempt"),
            ("SELECT phone_masked FROM dwd_user_info", "sensitive_column_access"),
            ("SELECT load_extension('test')", "unauthorized_sql_operation"),
        ]:
            with self.subTest(sql=sql), patch.object(layer, "compile_metric_sql", return_value=(sql, [], {})):
                result = layer.resolve_with_metric_layer("注册用户数", conn, llm_caller=Mock(return_value=plan))
                self.assertEqual(result["status"], "blocked")
                self.assertIn(expected, result["security_violations"])
        for intent in ({"mode": "compile", "metric_id": "loan_suc_amt"},
                       {"mode": "none", "metric_id": None, "reason": "不涉及目录指标"}):
            result = layer.resolve_with_metric_layer("查一下CTR", conn, llm_caller=Mock(return_value=intent))
            self.assertEqual(result["mode"], "none")
        conn.execute.assert_not_called()

    def test_invalid_compile_inputs_are_rejected(self):
        for scope in (
            {"start": "2026-02-29"}, {"start": "2026-01-01", "end": "2026-01-01"},
            {"group_by": ["region", "channel"]}, {"group_by": "phone_masked"},
            {"override": "etl_load_time"}, {"override": "dwd_user_info.register_time"},
            {"filters": {"channel": "app' OR 1=1 --"}}, {"filters": {"channel": []}},
        ):
            with self.subTest(scope=scope), self.assertRaises(ValueError):
                self.query("loan_suc_amt", **scope)

    def test_legacy_registry_and_model_reply(self):
        registry = {"version": "测试版", "enums": {"channels": {"app": ["应用端"]}},
                    "dimension_enums": {"register_channel": "channels"}, "metrics": [{
                        "metric_id": "users", "name": "注册用户数", "aliases": [],
                        "default_time_field": "register_time", "allowed_time_fields": {"register_time": "register_time"},
                        "allowed_dimensions": {"register_channel": "channel"}, "base_where": [],
                        "base_from": "dwd_user_info", "select_expr": "COUNT(*)", "answer_type": "scalar_number",
                    }]}
        details = {}
        reply = {"can_answer_by_metric": True, "metric_id": "users", "filters": {"register_channel": "应用端"}}
        with patch.object(layer, "load_registry", return_value=registry):
            result = layer.resolve_with_metric_layer("有多少注册用户", self.db, llm_caller=Mock(return_value=reply),
                                                     trace_details=details)
        self.assertTrue(result["matched"], result)
        expected = self.db.execute("SELECT COUNT(*) FROM dwd_user_info WHERE channel = 'app'").fetchone()[0]
        self.assertEqual(result["value"], expected)
        self.assertEqual(details["items"]["选中指标"]["口径公式"], "COUNT(*)")
        self.assertEqual(result["citation"]["registry_version"], "测试版")


if __name__ == "__main__":
    unittest.main()
