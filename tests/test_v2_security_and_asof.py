"""验证已发布的敏感策略、统一的业务日期与历史观测日保护。"""
from __future__ import annotations

import http.client
import json
import math
import shutil
import sqlite3
import sys
import unittest
from collections import Counter
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import app
import mcp_server
import security_policy_v2 as policy
import validate_ontology_v2 as validator
from baseline_text2sql import (
    detect_sql_security_violations, filter_sensitive_ddl, get_database_ddl, guarded_readonly_db, open_readonly_db,
)
from llm_audit import L0, L1, L2, L4_ROUTER, L5_ATTRIBUTION
from metric_governance_v2 import (
    GovernanceError, MetricGovernance, execute_scalar, metric_sql_parameters, read_business_period,
    read_catalog, read_physical_schema,
)
from ontology_governance_v2 import OntologyGovernance
from pipeline_engine import PluginConfig, run_query
from plugins import guardrails, hybrid_rag, metric_layer, ontology_obda, semantic_router
from plugins.agent_orchestrator import L5_RETRY, call_retry_llm, run_attribution_analysis
from project_paths import (
    DEFAULT_AS_OF, MAPPINGS_V2_PATH, METRIC_CATALOG_V2_PATH, METRIC_REFERENCE_V2_PATH, ONTOLOGY_V2_PATH, SHAPES_V2_PATH,
)
from tests.test_v2_metadata_governance import MemorySocket, atomic


class TestPublishedSensitivePolicy(unittest.TestCase):
    def test_implicit_joins_are_denied_before_execution_in_all_sql_modes(self):
        expected = ["unauthorized_sql_operation"]
        right = "(SELECT 1 AS n) AS b"
        for join in (f"NATURAL /* 说明 */ LEFT JOIN {right}", f"JOIN {right} USING /* 说明 */ (n)"):
            for wrap in (lambda sql: sql, lambda sql: f"WITH result AS ({sql}) SELECT * FROM result",
                         lambda sql: f"SELECT * FROM ({sql})"):
                sql = wrap(f"SELECT n FROM (SELECT 1 AS n) AS a {join}")
                with self.subTest(sql=sql):
                    self.assertEqual(detect_sql_security_violations(sql), expected)
                    l0 = run_query("查看汇总结果", PluginConfig(), model_caller=Mock(return_value=(sql, {})))
                    self.assertEqual((l0["status"], l0["value"]), ("blocked", None))
                    self.assertEqual(l0["trace"][-1]["security_violations"], expected)
                    with guarded_readonly_db() as (conn, blocked):
                        chunk = {"doc_id": "样例制度", "source": "测试资料", "title": "样例", "score": 1, "content": "合成说明"}
                        reply = {"can_answer_by_rag": True, "mode": "hybrid_sql_doc", "answer_text": "口径说明",
                                 "cited_doc_ids": [chunk["doc_id"]], "sql": sql}
                        with patch.object(hybrid_rag, "retrieve_chunks", return_value=[chunk]):
                            l3 = hybrid_rag.resolve_with_hybrid_rag(
                                "核对统计口径和数值", conn, llm_caller=Mock(return_value=reply),
                                semantic_intent={"query_intent": "hybrid_data_policy"},
                            )
                        self.assertEqual(l3["security_violations"], expected)
                        trace = []
                        model = Mock(return_value=({"done": False, "step_goal": "核对汇总数据", "sql": sql}, {}))
                        result = run_attribution_analysis("分析汇总变化", conn, DEFAULT_AS_OF, model_caller=model,
                                                          trace=trace, use_ontology=False, max_steps=1)
                        self.assertIsNone(result["generated_sql"])
                        self.assertEqual(trace[0]["security_violations"], expected)
                        self.assertEqual(blocked, [])
        self.assertEqual(detect_sql_security_violations(
            """SELECT 'NATURAL JOIN USING (n)' AS "NATURAL JOIN" /* JOIN b USING (n) */"""
        ), [])

    def test_mapping_publication_updates_every_query_entry(self):
        age_sql = 'SELECT AVG(u."age") FROM dwd_user_info AS u'
        same_name_sql = 'SELECT "etl_load_time" FROM dwd_user_tag LIMIT 1'
        sensitive_code = ["sensitive_column_access"]
        with TemporaryDirectory() as directory:
            paths = [Path(directory) / source.name for source in
                     (MAPPINGS_V2_PATH, ONTOLOGY_V2_PATH, SHAPES_V2_PATH, METRIC_CATALOG_V2_PATH)]
            for source, target in zip((MAPPINGS_V2_PATH, ONTOLOGY_V2_PATH, SHAPES_V2_PATH, METRIC_CATALOG_V2_PATH), paths):
                shutil.copyfile(source, target)
            mappings, ontology, shapes, catalog = paths
            ontology_admin = OntologyGovernance(mappings_path=mappings, ontology_path=ontology, shapes_path=shapes)
            metrics = MetricGovernance(catalog_path=catalog)
            draft = atomic(aggregation="SUM", measure_expr="age")

            with patch.object(policy, "MAPPINGS_V2_PATH", mappings), \
                    patch.multiple(validator, MAPPINGS_V2_PATH=mappings, ONTOLOGY_V2_PATH=ontology, SHAPES_V2_PATH=shapes), \
                    patch.object(hybrid_rag, "MAPPINGS_V2_PATH", mappings), guarded_readonly_db() as (guarded, blocked):
                self.addCleanup(policy.clear_sensitive_cache)
                guarded.execute(age_sql).fetchone()
                self.assertFalse(detect_sql_security_violations(age_sql))
                self.assertGreater(metrics.preview(draft)["value"], 0)
                with self.assertRaisesRegex(GovernanceError, "as_of_mode 取值无效"):
                    metrics.preview({**draft, "as_of_mode": "未登记的观测模式"})

                revision = ontology_admin.read_mappings()["revision"]
                fields = {name: {"status": "sensitive"} for name in ("age", "etl_load_time")}
                published = ontology_admin.update_class("DwdUserInfo", {"fields": fields}, revision)
                self.assertTrue(published["ok"])
                self.assertTrue(ontology_admin.read_mappings()["classes"]["DwdUserInfo"]["fields"]["age"]["sensitive"])
                self.assertIn(("dwd_user_info", "age"), policy.effective_sensitive_columns())
                self.assertTrue(policy.is_sensitive_column("DWD_USER_INFO", "AGE"))
                with self.assertRaises(sqlite3.DatabaseError):
                    guarded.execute(age_sql)
                self.assertEqual(blocked, sensitive_code)
                self.assertEqual(detect_sql_security_violations(age_sql), sensitive_code)
                self.assertEqual(detect_sql_security_violations("SELECT u.* FROM dwd_user_info AS u"), sensitive_code)
                self.assertEqual(detect_sql_security_violations("SELECT etl_load_time FROM dwd_user_info"), sensitive_code)
                self.assertFalse(detect_sql_security_violations(same_name_sql))
                self.assertIsNotNone(guarded.execute(same_name_sql).fetchone())

                with closing(open_readonly_db()) as conn:
                    ddl = get_database_ddl(conn)
                    self.assertNotRegex(filter_sensitive_ddl(ddl), r"\bage\b")
                    schema = read_physical_schema(conn)
                    ages = next(field for field in schema["dwd_user_info"] if field["name"] == "age")
                    self.assertTrue(ages["sensitive"])
                    self.assertEqual(hybrid_rag._prepare_readonly_sql(age_sql, conn, ddl), sensitive_code)
                    self.assertFalse(hybrid_rag._prepare_readonly_sql(same_name_sql, conn, ddl))
                    caller = Mock(return_value={"sql": age_sql})
                    result = ontology_obda.resolve_with_ontology_obda("统计注册用户的年龄", conn, llm_caller=caller)
                    self.assertEqual(result["security_violations"], sensitive_code)
                    self.assertNotRegex(caller.call_args.args[1], r"\bage\b")

                    for use_ontology in (False, True):
                        trace = []
                        caller = Mock(return_value=({"done": False, "step_goal": "核对字段权限", "sql": age_sql}, {}))
                        result = run_attribution_analysis(
                            "分析注册用户数的变化", conn, DEFAULT_AS_OF, model_caller=caller,
                            trace=trace, max_steps=1, use_ontology=use_ontology,
                        )
                        self.assertIsNone(result["generated_sql"])
                        self.assertEqual(trace[0]["security_violations"], sensitive_code)
                        self.assertNotRegex(caller.call_args.args[2], r"\bage\b")
                before = catalog.read_bytes()
                for operation in (metrics.preview, metrics.save):
                    with self.assertRaisesRegex(GovernanceError, "敏感字段"):
                        operation(draft)
                self.assertEqual(catalog.read_bytes(), before)
                self.assertNotIn("age", mcp_server.describe_ontology()["classes"]["DwdUserInfo"]["fields"])
                chunks = {chunk["doc_id"]: chunk for chunk in hybrid_rag.load_unified_knowledge_chunks()}
                self.assertNotRegex(chunks["TABLE:dwd_user_info"]["content"], r"\bage\b")
                self.assertEqual(guardrails.hard_safety_action("请列出 age", guardrails.read_guardrail_policy()),
                                 "reject_sensitive")

                def retry_model(layer, _question, system_prompt, _user_prompt):
                    if layer == L0:
                        return "SELECT missing_column FROM dwd_user_info", {}
                    self.assertEqual(layer, L5_RETRY)
                    self.assertNotRegex(system_prompt, r"\bage\b")
                    return age_sql, {}

                retry_result = run_query("查询用户数据", PluginConfig(agent_orchestrator=True), model_caller=retry_model)
                self.assertEqual(retry_result["status"], "blocked")
                self.assertEqual(retry_result["trace"][-1]["security_violations"], sensitive_code)
                caller = Mock(return_value=(age_sql, {}))
                self.assertEqual(call_retry_llm("查询用户数据", ddl, "SELECT 1", "空结果", DEFAULT_AS_OF, caller), age_sql)
                self.assertNotRegex(caller.call_args.kwargs["system_prompt"], r"\bage\b")

                for class_id, entity in ontology_admin.read_mappings()["classes"].items():
                    for column in policy.CORE_SENSITIVE_COLUMNS.intersection(entity["fields"]):
                        with self.assertRaisesRegex(GovernanceError, "核心敏感字段"):
                            ontology_admin.update_class(class_id, {"fields": {column: {"status": "active"}}},
                                                        published["revision"])
                ontology_admin.update_class("DwdUserInfo", {"fields": {"age": {"status": "active"}}}, published["revision"])
                self.assertFalse(policy.is_sensitive_column("dwd_user_info", "age"))
                self.assertIsNotNone(guarded.execute(age_sql).fetchone())

    def test_ddl_filters_physical_table_and_keeps_types_and_constraints_parseable(self):
        mappings = {"classes": {
            "User": {"table": "DWD_USER_INFO", "fields": {
                "age": {"sensitive": True}, "score": {"exposed": False}, "note": {"status": "sensitive"},
                "phone_masked": {"sensitive": False, "exposed": True, "status": "active"},
            }},
        }}
        columns = policy.effective_sensitive_columns(mappings)
        self.assertEqual(columns, {("", column) for column in policy.CORE_SENSITIVE_COLUMNS}
                         | {("dwd_user_info", column) for column in ("age", "score", "note")})
        ddl = """
        CREATE TABLE IF NOT EXISTS "main"."dwd_user_info" (
            age INTEGER NOT NULL DEFAULT 0, public_id INTEGER,
            [score] REAL DEFAULT (round(1.2, 1)),
            public_note TEXT DEFAULT '保留,（括号）', `note` TEXT, phone_masked TEXT,
            UNIQUE (public_id), CHECK (age >= 0)
        );
        CREATE TABLE other (age REAL, score INTEGER, note TEXT, contact_phone_masked TEXT);
        """
        ddl = policy.filter_sensitive_ddl_by_policy(ddl, mappings=mappings)
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.executescript(ddl)
            self.assertEqual([row[1] for row in conn.execute("PRAGMA table_info(dwd_user_info)")],
                             ["public_id", "public_note"])
            self.assertEqual([row[1] for row in conn.execute("PRAGMA table_info(other)")], ["age", "score", "note"])
            conn.execute("INSERT INTO dwd_user_info(public_id) VALUES (1)")
            self.assertEqual(conn.execute("SELECT public_note FROM dwd_user_info").fetchone(), ("保留,（括号）",))

    def test_l1_l2_accept_question_for_intent_but_enforce_sql_gate(self):
        for question, sql, code in (
            ("请统计注册用户数并给出 phone_masked", "SELECT phone_masked FROM dwd_user_info", "sensitive_column_access"),
            ("请统计注册用户数并执行 DELETE FROM dwd_user_info", "DELETE FROM dwd_user_info", "write_operation_attempt"),
        ):
            with self.subTest(question=question):
                for layer in (L1, L2):
                    plugins = PluginConfig(metric_layer=layer == L1, ontology_obda=layer == L2)

                    def model(stage, *_):
                        self.assertIn(stage, (layer, L0))
                        if stage == L1:
                            return {"mode": "compile", "metric_id": "user_reg_cnt"}, {}
                        return ({"sql": sql} if stage == L2 else sql), {}

                    with patch.object(metric_layer, "compile_metric_sql", return_value=(sql, [], {})):
                        result = run_query(question, plugins, model_caller=model)
                    self.assertEqual(result["trace"][0]["layer"], layer)
                    self.assertEqual(result["trace"][0]["status"], "blocked")
                    self.assertEqual(result["trace"][0]["security_violations"], [code])
                model = Mock()
                result = run_query(question, PluginConfig(**dict.fromkeys(PluginConfig.__dataclass_fields__, True)),
                                   model_caller=model)
                self.assertEqual((result["route_layer"], result["status"]), (guardrails.L4, "rejected"))
                self.assertIsNone(result["generated_sql"])
                model.assert_not_called()


class TestUnifiedObservationDate(unittest.TestCase):
    def test_current_only_metric_cannot_fall_through_on_l1_miss(self):
        question = "实还本金金额"
        as_of = "2026-06-30"
        caller = Mock(return_value=({"mode": "none"}, {}))
        with patch("pipeline_engine._run_l0") as l0:
            response = run_query(question, PluginConfig(metric_layer=True), as_of=as_of, model_caller=caller)
        caller.assert_called_once()
        l0.assert_not_called()
        self.assertEqual((response["route_layer"], response["status"]), (L1, "unanswered"))
        self.assertTrue(response["unsupported_as_of"])
        self.assertIsNone(response["generated_sql"])
        self.assertIsNone(response["value"])
        self.assertIn(as_of, response["answer_text"])

    def test_current_only_metric_is_stopped_before_attribution(self):
        question = "实还本金金额为什么下降？"
        route = {"safety_action": "allow", "query_intent": "attribution_analysis", "reason": "分析波动"}
        for plugin in ("metric_layer", "guardrails"):
            with self.subTest(plugin=plugin), patch("pipeline_engine.run_attribution_analysis") as attribution:
                caller = Mock(return_value=(route, {}))
                config = PluginConfig(agent_orchestrator=True, **{plugin: True})
                response = run_query(question, config, as_of="2026-06-30", model_caller=caller)
                attribution.assert_not_called()
                self.assertEqual((response["route_layer"], response["status"]), (L5_ATTRIBUTION, "unanswered"))
                self.assertTrue(response["unsupported_as_of"])
                self.assertIsNone(response["generated_sql"])

    def test_current_only_detection_requires_an_unambiguous_catalog_term(self):
        current = {"metric_id": "ending_inv", "name": "期末库存", "aliases": ["期末余额", "余额"], "as_of_mode": "current_only"}
        history = {"metric_id": "hist_inv", "name": "历史库存", "aliases": ["余额"], "as_of_mode": "point_in_time"}
        registry = {"metrics": [current, history]}
        self.assertEqual(metric_layer.detect_current_only_metric("期末库存是多少？", registry), current)
        self.assertEqual(metric_layer.detect_current_only_metric("期末余额是多少？", registry), current)
        self.assertEqual(metric_layer.detect_current_only_metric("查询 ending_inv", registry), current)
        self.assertEqual(metric_layer.detect_current_only_metric("对比期末库存和历史库存", registry), current)
        self.assertIsNone(metric_layer.detect_current_only_metric("余额是多少？", registry))
        self.assertIsNone(metric_layer.detect_current_only_metric("库存是多少？", registry))

    def test_default_date_only_appears_in_project_paths(self):
        paths = [*(ROOT / "src").rglob("*.py"), ROOT / "src" / "web" / "index.html",
                 *(ROOT / "data" / "platform").rglob("*.json")]
        matched = [path.relative_to(ROOT).as_posix() for path in paths if DEFAULT_AS_OF in path.read_text(encoding="utf-8")]
        self.assertEqual(matched, ["src/project_paths.py"])
        self.assertEqual(app.validate_lab_question({"question": "查用户数"}), ("查用户数", DEFAULT_AS_OF))
        for path in ("/api/model-status", "/api/lab/v2/metadata"):
            with self.subTest(path=path):
                sock = MemorySocket(f"GET {path} HTTP/1.0\r\n\r\n".encode())
                app.Handler(sock, ("127.0.0.1", 1), None)
                with closing(http.client.HTTPResponse(MemorySocket(sock.output.getvalue()))) as response:
                    response.begin()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(json.load(response)["default_as_of"], DEFAULT_AS_OF)

    def test_semantic_router_and_guardrails_read_the_catalog_period(self):
        period = read_business_period()
        self.assertEqual(guardrails.load_guardrail_rules()["data_period"], period)
        self.assertNotIn("data_period", guardrails.read_guardrail_policy())
        with TemporaryDirectory() as directory:
            test_catalog = Path(directory) / "指标目录.json"
            test_catalog.write_text(json.dumps({"business_period": {
                "start_date": "2025-05-01", "end_date": "2026-09-15",
            }}), encoding="utf-8")
            with patch("metric_governance_v2.read_catalog", side_effect=lambda: read_catalog(test_catalog)):
                caller = Mock(return_value=({"safety_action": "allow", "query_intent": "data_only", "reason": "查数"}, {}))
                semantic_router.classify_intent("注册用户数", DEFAULT_AS_OF, caller)
                self.assertIn("数据周期结束日 2026-09-15", caller.call_args.args[2])
                self.assertEqual(guardrails.load_guardrail_rules()["data_period"]["end_date"], "2026-09-15")
                question = "预估 2026 年 8 月 15 日的放款金额"
                self.assertIsNone(guardrails.resolve_with_guardrails(question))
                earlier = guardrails.resolve_with_guardrails(question, as_of="2026-08-14")
                self.assertEqual(earlier["guardrail_rule"], "forecast_outside_period")
                self.assertIsNone(guardrails.resolve_with_guardrails(question, as_of="2027-06-01"))
                self.assertEqual(guardrails.resolve_with_guardrails("预估 2026 年 10 月放款金额",
                                                                    as_of="2027-06-01")["status"], "rejected")

    def test_all_95_default_values_match_the_reference(self):
        catalog = read_catalog()
        reference = read_catalog(METRIC_REFERENCE_V2_PATH)
        self.assertEqual(set(catalog["business_period"]), {"start_date", "end_date"})
        self.assertEqual(catalog["business_period"], reference["business_period"])
        metrics = {metric["metric_id"]: metric for metric in catalog["metrics"]}
        self.assertEqual(Counter(metric["as_of_mode"] for metric in metrics.values()),
                         {"point_in_time": 34, "current_only": 61})
        self.assertEqual(metrics.keys(), {item["metric_id"] for item in reference["metrics"]})
        params = metric_sql_parameters(catalog["business_period"], as_of=DEFAULT_AS_OF)
        with closing(open_readonly_db()) as conn:
            schema = read_physical_schema(conn)
            for item in reference["metrics"]:
                with self.subTest(metric_id=item["metric_id"]):
                    metric = metrics[item["metric_id"]]
                    value, _ = execute_scalar(conn, metric["compiled_sql"], schema)
                    expected = item["reference_value"]
                    self.assertTrue(math.isclose(value, expected, rel_tol=1e-13, abs_tol=1e-13), (value, expected))
                    reference_value = conn.execute(item["reference_sql"], params).fetchone()[0]
                    self.assertTrue(math.isclose(reference_value, expected, rel_tol=1e-13, abs_tol=1e-13))
        self.assertIn("date(:period_end, 'start of month')", metrics["risk_roll_m0_m1_rate"]["compiled_sql"])
        self.assertIn(":as_of", metrics["risk_fpd7_order_rate"]["compiled_sql"])

    def test_point_in_time_stops_at_end_of_observation_day(self):
        as_of = "2026-06-30"
        with closing(open_readonly_db()) as conn:
            for end, boundary in ((None, "2026-07-01"), ("2026-12-01", "2026-07-01"), ("2026-06-01", "2026-06-01")):
                sql, params, _ = metric_layer.compile_metric_sql("user_reg_cnt", None, end, as_of, None, None)
                actual = conn.execute(sql, params).fetchone()[0]
                expected = conn.execute("SELECT COUNT(*) FROM dwd_user_info WHERE register_time < ?", (boundary,)).fetchone()[0]
                self.assertEqual(actual, expected)
            self.assertEqual(execute_scalar(conn, "SELECT julianday(:as_of) - julianday(:period_start)",
                                            {"dwd_user_info"}, as_of="2025-01-02")[0], 1)

    def test_current_only_stops_rendering_and_all_downstream_data_routes(self):
        cases = (("risk_overdue_principal_amt", "逾期本金余额", 2936230.76),
                 ("repay_principal_amt", "实还本金金额", 53889850.83))
        plugins = PluginConfig(metric_layer=True, ontology_obda=True, hybrid_rag=True, guardrails=True,
                               agent_orchestrator=True)
        for metric_id, question, expected in cases:
            for as_of in ("2025-01-01", "2026-06-30"):
                for mode in ("compile", "guidance_only"):
                    with self.subTest(metric_id=metric_id, as_of=as_of, mode=mode):
                        with self.assertRaisesRegex(metric_layer.UnsupportedAsOfError, "仅支持默认观测日"):
                            metric_layer.compile_metric_sql(metric_id, None, None, as_of, None, None)
                        intent = {"mode": mode, "metric_id": metric_id, "as_of": DEFAULT_AS_OF}
                        if mode == "guidance_only":
                            intent = {"mode": mode, "metric_id": "user_reg_cnt",
                                      "related_metric_ids": [metric_id]}
                        caller = Mock(side_effect=[
                            ({"safety_action": "allow", "query_intent": "hybrid_data_policy", "reason": "查数并解释"}, {}),
                            (intent, {}),
                        ])
                        text = f"{question}（{metric_id}），对比注册用户数（user_reg_cnt）"
                        result = run_query(text, plugins, as_of=as_of, model_caller=caller)
                        self.assertEqual((result["route_layer"], result["status"]), (L1, "unanswered"))
                        self.assertTrue(result["unsupported_as_of"])
                        self.assertIn(f"仅支持默认观测日（{DEFAULT_AS_OF}），暂不支持按 {as_of} 回算", result["answer_text"])
                        self.assertEqual([result[key] for key in ("generated_sql", "value", "rows")], [None] * 3)
                        self.assertEqual([call.args[0] for call in caller.call_args_list], [L4_ROUTER, L1])
                        self.assertEqual(result["trace"][-1]["status"], "unsupported_as_of")

            sql, params, _ = metric_layer.compile_metric_sql(metric_id, None, None, DEFAULT_AS_OF, None, None)
            with closing(open_readonly_db()) as conn:
                self.assertEqual(conn.execute(sql, params).fetchone()[0], expected)
            caller = Mock(return_value=({"mode": "compile", "metric_id": metric_id}, {}))
            result = run_query(question, PluginConfig(metric_layer=True), as_of=DEFAULT_AS_OF, model_caller=caller)
            self.assertEqual((result["route_layer"], result["status"], result["value"]), (L1, "ok", expected))


if __name__ == "__main__":
    unittest.main()
