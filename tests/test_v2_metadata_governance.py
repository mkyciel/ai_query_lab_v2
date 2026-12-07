"""v2 治理、资产与真实 HTTP 请求解析的回归测试。"""
from __future__ import annotations

import base64
import copy
import gzip
import http.client
import io
import json
import math
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import app
from baseline_text2sql import open_readonly_db
from metric_governance_v2 import (
    DependencyError, GovernanceError, MetricGovernance, compute_lineage, execute_scalar, metric_sql_parameters,
    read_catalog, read_physical_schema,
)
from project_paths import DB_V2_PATH, METRIC_CATALOG_V2_PATH, METRIC_REFERENCE_V2_PATH, SHAPES_V2_PATH
from validate_ontology_v2 import build_ontology_graph_v2, read_mappings, validate_ontology_v2


METRICS = "/api/lab/v2/metrics"
METADATA = "/api/lab/v2/metadata"
VALIDATE = "/api/lab/v2/ontology/validate"


def atomic(metric_id="test_users", **overrides):
    return {
        "metric_id": metric_id, "name": "测试注册人数", "metric_type": "atomic", "aliases": ["注册人数"],
        "domain": "获客营销", "department_owner": "增长运营", "conflict_group": None,
        "unit": "人", "answer_type": "scalar_number", "business_definition": "统计测试范围内的注册用户数。",
        "default_time_field": "dwd_user_info.register_time", "primary_tables": ["dwd_user_info"], "source_table": "dwd_user_info",
        "aggregation": "COUNT", "measure_expr": "*", "base_where": [], **overrides,
    }


def composite(metric_id, **overrides):
    draft = atomic(metric_id)
    for field in ("source_table", "aggregation", "measure_expr", "base_where"):
        del draft[field]
    return {**draft, "name": metric_id, "metric_type": "composite", **overrides}


class MemorySocket:
    def __init__(self, content):
        self.input = io.BytesIO(content)
        self.output = io.BytesIO()

    def makefile(self, *_args, **_kwargs):
        return self.input

    def sendall(self, content):
        self.output.write(content)


class TestV2Assets(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = read_catalog(METRIC_CATALOG_V2_PATH)
        cls.mappings = read_mappings()

    def test_95_reference_results_and_governance_assets(self):
        reference = read_catalog(METRIC_REFERENCE_V2_PATH)
        metrics = {metric["metric_id"]: metric for metric in self.catalog["metrics"]}
        self.assertEqual(self.catalog["business_period"], reference["business_period"])
        self.assertEqual(self.catalog["conflict_groups"], reference["conflict_groups"])
        self.assertEqual(len(self.catalog["domains"]), 8)
        self.assertEqual(len(metrics), len(self.catalog["metrics"]))
        self.assertEqual(metrics.keys(), {metric["metric_id"] for metric in reference["metrics"]})
        average = metrics["credit_avg_amt"]
        self.assertIs(average["is_default"], True)
        self.assertEqual(set(average["aliases"]), {"平均授信金额", "平均授信额度"})
        self.assertIn("按笔平均", average["business_definition"])
        counts = Counter(metric["metric_type"] for metric in metrics.values())
        self.assertEqual(counts, {"atomic": 52, "composite": 43})
        for key, metric in metrics.items():
            self.assertFalse(key.startswith("v2_"))
            self.assertRegex(key, r"_(?:cnt|amt|rate)$")
            if metric["metric_type"] == "atomic":
                self.assertIn(metric["aggregation"], {"COUNT", "COUNT_DISTINCT", "SUM"})
        params = metric_sql_parameters(reference["business_period"])
        with closing(open_readonly_db(DB_V2_PATH)) as conn:
            schema = read_physical_schema(conn)
            for key, metric in metrics.items():
                with self.subTest(metric_id=key):
                    current, tables = execute_scalar(conn, metric["compiled_sql"], schema)
                    self.assertEqual(current, metric["last_preview_value"])
                    self.assertEqual(tables, metric["sql_tables"])
                    if metric["metric_type"] == "composite":
                        self.assertTrue(metric["depends_on"])
            for original in reference["metrics"]:
                with self.subTest(reference=original["metric_id"]):
                    expected = conn.execute(original["reference_sql"], params).fetchone()[0]
                    current = metrics[original["metric_id"]]["last_preview_value"]
                    self.assertTrue(math.isclose(current, expected, rel_tol=1e-13, abs_tol=1e-13))
        lineage = compute_lineage(self.catalog)
        self.assertIn("risk_m1_overdue_amt", lineage["by_metric"]["risk_m1_amt_rate"]["upstream_ids"])
        self.assertIn("risk_roll_m0_m1_rate", lineage["by_metric"]["loan_suc_order_cnt"]["downstream_ids"])

    def test_real_ontology_graph_shacl_and_privacy(self):
        with closing(open_readonly_db(DB_V2_PATH)) as conn:
            report = validate_ontology_v2(conn)
            graph = build_ontology_graph_v2(conn, self.catalog, validation=report)
        self.assertTrue(report["ok"])
        self.assertLess(report["latency_ms"], 3000)
        self.assertEqual(report["obda"]["foreign_key_count"], 30)
        self.assertEqual(report["shacl"]["violation_count"], 0)
        self.assertEqual(len(graph["domains"]), 7)
        self.assertEqual(len(graph["nodes"]), 20)
        self.assertEqual(sum(node["field_count"] for node in graph["nodes"]), 368)
        self.assertTrue(all(node["shacl_rules"] and node["shacl_passed"] for node in graph["nodes"]))
        self.assertEqual(sum(node["field_stats"]["deprecated"] for node in graph["nodes"]), 25)
        self.assertEqual(sum(node["field_stats"]["sensitive"] for node in graph["nodes"]), 5)
        self.assertTrue(all(not field["exposed"] for node in graph["nodes"] for field in node["fields"]
                            if field["status"] == "sensitive"))
        user = next(node for node in graph["nodes"] if node["id"] == "DwdUserInfo")
        gender = next(field for field in user["fields"] if field["column"] == "gender")
        self.assertEqual(gender["description"], "登记性别，报表前需规范化")
        self.assertIn("女", gender["enum"]["female"])
        self.assertIn("user_reg_cnt", user["metric_ids"])
        physical = [edge for edge in graph["edges"] if edge["relation_kind"] == "foreign_key_1n"]
        self.assertEqual(len(physical), 60)
        self.assertTrue(any(edge["physical_cardinality"] == "1:1" for edge in physical))
        self.assertTrue(all(edge["fanout_risk"] and edge["fanout_note"]
                            for edge in physical if edge["cardinality"] == "1:N"))
        self.assertEqual({edge["relation_kind"] for edge in graph["edges"]},
                         {"foreign_key_1n", "scd2_temporal", "dws_aggregation"})
        self.assertTrue(all(rule["scanned_rows"] == report["row_counts"][rule["table"]]
                            for rule in report["shacl"]["checks"] if rule["kind"] != "privacy"))
        privacy = [rule for rule in report["shacl"]["checks"] if rule["kind"] == "privacy"]
        self.assertEqual(len(privacy), 5)
        self.assertTrue(all(rule["scanned_rows"] == 0 for rule in privacy))

    def test_shacl_detects_bad_rows_and_graph_marks_the_affected_class(self):
        with closing(open_readonly_db(DB_V2_PATH)) as source, closing(sqlite3.connect(":memory:")) as conn:
            source.backup(conn)
            conn.execute("UPDATE dwd_repay_schedule SET paid_date = '2027-01-16' WHERE repayment_id = 1")
            conn.execute("UPDATE dwd_user_info SET gender = 'invalid' WHERE user_id = 1")
            deferred = conn.execute("SELECT loan_apply_id FROM dwd_loan_application WHERE loan_status = 'disbursed' LIMIT 1").fetchone()
            conn.execute("UPDATE dwd_loan_application SET disbursed_amount = 0 WHERE loan_apply_id = ?", deferred)
            report = validate_ontology_v2(conn)
            graph = build_ontology_graph_v2(conn, self.catalog, validation=report)
        self.assertFalse(report["ok"])
        failures = {rule["id"]: rule["violation_count"] for rule in report["shacl"]["checks"] if not rule["passed"]}
        self.assertEqual(failures, {"DwdRepaySchedule_paid_date_AsOf": 1, "DwdUserInfo_gender_Enum": 1, "DwdLoanApplicationFunding": 1})
        self.assertFalse(next(node for node in graph["nodes"] if node["id"] == "DwdRepaySchedule")["shacl_passed"])

    def test_shacl_detects_pending_applications_with_decision_or_booking_fields(self):
        with closing(open_readonly_db(DB_V2_PATH)) as source, closing(sqlite3.connect(":memory:")) as conn:
            source.backup(conn)
            conn.execute("""
                UPDATE dwd_credit_application SET limit_valid_to = '2027-01-15'
                WHERE credit_apply_id = (SELECT MIN(credit_apply_id) FROM dwd_credit_application WHERE credit_status = 'pending')
            """)
            conn.execute("""
                UPDATE dwd_loan_application SET booking_time = apply_time
                WHERE loan_apply_id = (SELECT MIN(loan_apply_id) FROM dwd_loan_application WHERE decision_status = 'pending')
            """)
            report = validate_ontology_v2(conn)
        failures = {rule["id"]: rule["violation_count"] for rule in report["shacl"]["checks"] if not rule["passed"]}
        self.assertEqual(failures, {"DwdCreditApplicationDecision": 1, "DwdLoanApplicationDecision": 1})

    def test_validator_rejects_wrong_physical_mapping_and_snapshot_rule(self):
        mappings = copy.deepcopy(self.mappings)
        mappings["classes"]["DwdUserInfo"]["fields"]["phone_masked"]["exposed"] = True
        with closing(open_readonly_db(DB_V2_PATH)) as conn:
            with self.assertRaisesRegex(ValueError, "敏感字段"):
                validate_ontology_v2(conn, mappings=mappings)
            shapes = SHAPES_V2_PATH.read_text(encoding="utf-8").replace('sh:maxInclusive "2027-01-15"',
                                                                         'sh:maxInclusive "2028-01-15"', 1)
            with self.assertRaisesRegex(ValueError, "快照日期"):
                validate_ontology_v2(conn, shapes_source=shapes)

    def test_scd2_detects_overlap_gap_and_current_mismatch(self):
        with closing(open_readonly_db(DB_V2_PATH)) as source, closing(sqlite3.connect(":memory:")) as conn:
            source.backup(conn)
            for table, shift in (("dwd_user_risk_level_hist", "+1 day"), ("dwd_user_city_level_hist", "-1 day")):
                key = conn.execute(f"SELECT user_id, valid_from FROM {table} WHERE is_current = 0 "
                                   "AND julianday(valid_to) - julianday(valid_from) > 2 LIMIT 1").fetchone()
                conn.execute(f"UPDATE {table} SET valid_to = date(valid_to, ?) WHERE user_id = ? AND valid_from = ?",
                             (shift, *key))
            conn.execute("UPDATE dwd_user_info SET risk_level = CASE risk_level WHEN 'A' THEN 'B' ELSE 'A' END WHERE user_id = 1")
            report = validate_ontology_v2(conn)
        failures = {check["id"]: check["violation_count"] for check in report["shacl"]["checks"] if not check["passed"]}
        self.assertFalse(report["ok"])
        self.assertEqual(failures, {"DwdUserRiskLevelHistContinuity": 2, "DwdUserCityLevelHistContinuity": 1,
                                    "DwdUserInfoCurrentHistory": 1})

    def test_r2rml_subject_template_requires_every_primary_key(self):
        cases = (
            ("DwdUserInfo/{user_id}", "DwdUserInfo/constant", "DwdUserInfo"),
            ("DwdUserRiskLevelHist/{user_id}/{valid_from}", "DwdUserRiskLevelHist/{user_id}", "DwdUserRiskLevelHist"),
            ("DwdUserInfo/{user_id}", r"DwdUserInfo/\\{user_id\\}", "DwdUserInfo"),
        )
        with closing(open_readonly_db(DB_V2_PATH)) as conn:
            for old, replacement, class_id in cases:
                with self.subTest(replacement=replacement):
                    mappings = copy.deepcopy(self.mappings)
                    self.assertIn(old, mappings["r2rml_example"])
                    mappings["r2rml_example"] = mappings["r2rml_example"].replace(old, replacement, 1)
                    with self.assertRaisesRegex(ValueError, f"{class_id}.*主键列占位符"):
                        validate_ontology_v2(conn, mappings=mappings)


class GovernanceTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.catalog_path = Path(self.temp.name) / "metric_catalog_v2.json"
        self.catalog_path.write_bytes(METRIC_CATALOG_V2_PATH.read_bytes())
        self.export_path = Path(self.temp.name) / "metric_catalog_v2_export.md"
        self.engine = MetricGovernance(self.catalog_path, DB_V2_PATH, self.export_path)

    def current(self, key):
        return next(metric for metric in self.engine.read()["metrics"] if metric["metric_id"] == key)


class TestV2Engine(GovernanceTestCase):
    def test_implicit_joins_are_rejected_and_explicit_join_tracks_both_tables(self):
        def query(sql):
            return atomic(aggregation="CUSTOM_SQL", custom_sql=sql, primary_tables=["dwd_user_info", "dwd_credit_application"])

        for sql in ("SELECT COUNT(*) FROM dwd_user_info u JOIN dwd_credit_application c USING /* join */ (user_id)",
                    "SELECT COUNT(*) FROM dwd_user_info NATURAL LEFT OUTER JOIN dwd_credit_application"):
            with self.subTest(sql=sql), self.assertRaisesRegex(GovernanceError, "显式连接条件 ON"):
                self.engine.preview(query(sql))
        with self.assertRaisesRegex(GovernanceError, "敏感字段"):
            self.engine.preview(query("SELECT COUNT(*) FROM dwd_user_info u JOIN dwd_user_info v ON u.phone_masked = v.phone_masked"))
        saved = self.engine.save(query("SELECT COUNT(*) FROM dwd_user_info u JOIN dwd_credit_application c "
                                       "ON u.user_id = c.user_id WHERE 'USING (x)' <> ''"))
        self.assertEqual(saved["lineage"]["by_metric"]["test_users"]["root_tables"], ["dwd_credit_application", "dwd_user_info"])

    def test_formula_division_and_downstream_values_are_computed_by_server(self):
        self.engine.save(atomic(base_where=["user_id <= 3000"]))
        result = self.engine.save(composite("test_share", compose_mode="formula", answer_type="scalar_rate",
                                            formula="{test_users} / {user_reg_cnt}",
                                            depends_on=["test_users", "user_reg_cnt"]))
        self.assertIn("CAST((SELECT val FROM _ref_0) AS REAL)", result["metric"]["compiled_sql"])
        self.assertEqual(result["metric"]["last_preview_value"], .5)
        draft = {"metric_id": "test_users", "base_where": ["user_id <= 1500"]}
        preview = self.engine.preview(draft)
        self.assertEqual(self.current("test_share")["last_preview_value"], .5)
        committed = self.engine.save(draft, "test_users", expected_revision=result["revision"])
        self.assertEqual(preview["affected_downstream_values"], committed["affected_downstream_values"])
        self.assertEqual(preview["affected_downstream_values"], [
            {"metric_id": "test_share", "name": "test_share", "before_value": .5, "value": .25,
             "before_formatted_value": "50.00%", "formatted_value": "25.00%"},
        ])

    def test_preview_compiles_aggregate_and_never_writes(self):
        before = self.catalog_path.read_bytes()
        draft = atomic(aggregation="COUNT_DISTINCT", measure_expr="user_id", base_where=["first_loan_time IS NOT NULL"])
        result = self.engine.preview(draft)
        self.assertGreater(result["value"], 0)
        self.assertIn('COUNT(DISTINCT user_id)', result["compiled_sql"])
        self.assertIn("first_loan_time IS NOT NULL", result["compiled_sql"])
        self.assertEqual(result["affected_downstream"], [])
        self.assertEqual(self.catalog_path.read_bytes(), before)

    def test_transitive_lineage_and_transaction_rollback_for_downstream_failure(self):
        self.engine.save(atomic())
        self.engine.save(composite("test_ratio", compose_mode="ratio", answer_type="scalar_rate",
                                   numerator_id="user_reg_cnt", denominator_id="test_users"))
        self.engine.save(composite("test_formula", compose_mode="formula", formula="ROUND({test_ratio} + ABS(-2), 2)",
                                   depends_on=["test_ratio"]))
        response = self.engine.save({"base_where": ["user_id <= 3000"]}, "test_users",
                                    expected_revision=self.engine.read()["revision"])
        self.assertEqual(response["affected_downstream"], ["test_ratio", "test_formula"])
        self.assertEqual(self.current("test_ratio")["last_preview_value"], 2)
        self.assertEqual(self.current("test_formula")["last_preview_value"], 4)
        self.assertIn("user_id <= 3000", self.current("test_formula")["compiled_sql"])
        self.assertEqual(response["lineage"]["by_metric"]["test_formula"]["root_tables"], ["dwd_user_info"])
        self.assertEqual(self.current("test_ratio")["depends_on"], ["user_reg_cnt", "test_users"])
        before = self.catalog_path.read_bytes()
        for operation in (self.engine.preview, lambda draft: self.engine.save(draft, "test_users", expected_revision=self.engine.read()["revision"])):
            with self.assertRaisesRegex(GovernanceError, "下游指标.*test_ratio.*有限数值"):
                operation({"metric_id": "test_users", "base_where": ["0"]})
        self.assertEqual(self.catalog_path.read_bytes(), before)

    def test_cycle_missing_dependency_and_delete_blockers(self):
        self.engine.save(atomic())
        self.engine.save(composite("test_composite", compose_mode="custom_sql",
                                   depends_on=["test_users"], custom_sql="SELECT COUNT(*) FROM dwd_user_info;"))
        before = self.catalog_path.read_bytes()
        with self.assertRaisesRegex(GovernanceError, "循环"):
            self.engine.save({"metric_type": "composite", "compose_mode": "formula",
                              "formula": "{test_composite}", "depends_on": ["test_composite"]}, "test_users", expected_revision=self.engine.read()["revision"])
        with self.assertRaisesRegex(GovernanceError, "不存在的上游"):
            self.engine.save({"depends_on": ["test_missing"]}, "test_composite", expected_revision=self.engine.read()["revision"])
        with self.assertRaises(DependencyError) as blocked:
            self.engine.delete("test_users", expected_revision=self.engine.read()["revision"])
        self.assertEqual(blocked.exception.blocked_by, [{"metric_id": "test_composite", "name": "test_composite"}])
        self.assertEqual(self.catalog_path.read_bytes(), before)
        self.engine.delete("test_composite", expected_revision=self.engine.read()["revision"])
        self.engine.delete("test_users", expected_revision=self.engine.read()["revision"])
        with self.assertRaisesRegex(GovernanceError, "不存在"):
            self.engine.delete("test_users", expected_revision=self.engine.read()["revision"])

    def test_formula_and_atomic_fields_cannot_change_sql_structure(self):
        for formula in ("{user_reg_cnt}; SELECT 9", "{user_reg_cnt} + random()", "{user_reg_cnt} -- 2",
                        "{user_reg_cnt} + {loan_suc_order_cnt}", "{user_reg_cnt} / 0"):
            with self.subTest(formula=formula), self.assertRaises(GovernanceError):
                self.engine.preview(composite("test_formula", compose_mode="formula", formula=formula,
                                              depends_on=["user_reg_cnt"]))
        for edits in ({"measure_expr": "* FROM dwd_user_info"}, {"base_where": ["0) OR (1"]},
                      {"base_where": ["1 -- 注释"]}, {"source_table": "sqlite_schema"},
                      {"default_time_field": "dwd_user_info.phone_masked"}, {"aggregation": []}, {"conflict_group": False}):
            with self.subTest(edits=edits), self.assertRaises(GovernanceError):
                self.engine.preview(atomic(**edits))

    def test_readonly_firewall_rejects_all_sensitive_columns_and_invalid_shapes(self):
        invalid = {
            "SELECT COUNT(phone_masked) FROM dwd_user_info": "敏感字段",
            'SELECT COUNT("ID_CARD_MASKED") FROM dwd_user_info': "敏感字段",
            "WITH x AS (SELECT bank_card_masked FROM dwd_user_info) SELECT COUNT(bank_card_masked) FROM x": "敏感字段",
            "SELECT COUNT(email_masked) FROM dwd_user_info": "敏感字段",
            "SELECT COUNT(contact_phone_masked) FROM dwd_coll_action": "敏感字段",
            "SELECT COUNT(*) FROM sqlite_schema": "业务表",
            "PRAGMA query_only = OFF": "SELECT 或 WITH",
            "WITH x AS (SELECT 1) DELETE FROM dwd_user_info": "只读",
            "SELECT load_extension('test')": "只读|试算失败",
            "SELECT 1; SELECT 2": "试算失败",
            "SELECT 1, 2": "一行一列",
            "SELECT 1 UNION ALL SELECT 2": "一行一列",
            "SELECT 1 WHERE 0": "一行一列",
            "SELECT '1'": "有限数值",
            "SELECT NULL": "有限数值",
            "SELECT 1e999": "有限数值",
            "SELECT 1e999 - 1e999": "有限数值",
        }
        for sql, message in invalid.items():
            with self.subTest(sql=sql), self.assertRaisesRegex(GovernanceError, message):
                self.engine.preview(atomic(aggregation="CUSTOM_SQL", custom_sql=sql))
        valid = "/* 用户计数 */ WITH x AS (SELECT user_id FROM dwd_user_info) SELECT COUNT(*) FROM x; -- 完毕"
        self.assertEqual(self.engine.preview(atomic(aggregation="CUSTOM_SQL", custom_sql=valid))["value"], 6000)

    def test_concurrent_saves_are_serialized_and_increase_revision(self):
        revision = self.engine.read()["revision"]
        barrier = threading.Barrier(4)

        def save(index):
            barrier.wait(timeout=5)
            return self.engine.save(atomic(f"thread_test_{index}"))["revision"]

        with ThreadPoolExecutor(4) as pool:
            revisions = list(pool.map(save, range(4)))
        self.assertEqual(sorted(revisions), list(range(revision + 1, revision + 5)))
        self.assertEqual(len(list(self.catalog_path.parent.iterdir())), 1)


class TestV2Http(GovernanceTestCase):
    def setUp(self):
        super().setUp()
        service = patch.object(app, "V2_GOVERNANCE", self.engine)
        service.start()
        self.addCleanup(service.stop)

    def request(self, method, path, payload=None, *, raw=None, headers=None, include_headers=False):
        body = raw if raw is not None else json.dumps(payload).encode() if payload is not None else b""
        if headers is None:
            headers = [("Host", "127.0.0.1:8765"), ("X-Lab-Request", "1"),
                       ("Content-Type", "application/json"), ("Content-Length", str(len(body)))]
        head = f"{method} {path} HTTP/1.0\r\n" + "".join(f"{name}: {value}\r\n" for name, value in headers) + "\r\n"
        sock = MemorySocket(head.encode("ascii") + body)
        app.Handler(sock, ("127.0.0.1", 1), None)
        response = http.client.HTTPResponse(MemorySocket(sock.output.getvalue()))
        response.begin()
        content = response.read()
        if include_headers:
            return response.status, dict(response.getheaders()), content
        result = json.loads(content) if "json" in response.getheader("Content-Type", "") else None
        return response.status, result

    def test_metrics_metadata_and_latest_validation_routes(self):
        status, metrics = self.request("GET", METRICS)
        self.assertEqual(status, 200)
        self.assertEqual(len(metrics["physical_tables"]), 20)
        self.assertEqual(len(metrics["lineage"]["nodes"]), len(metrics["metrics"]))
        status, validated = self.request("POST", VALIDATE)
        self.assertEqual(status, 200)
        self.assertTrue(validated["ok"])
        self.assertEqual(validated["shacl"]["violation_count"], 0)
        self.assertEqual(validated["ontology_graph"]["validation_summary"]["validated_at"], validated["validated_at"])
        status, metadata = self.request("GET", METADATA)
        self.assertEqual(status, 200)
        self.assertEqual(metadata["validation"], {key: value for key, value in validated.items() if key != "ontology_graph"})
        self.assertEqual(metadata["data_dictionary"]["field_count"], 368)
        self.assertEqual(len(metadata["physical_relations"]), 30)
        self.assertIn(self.catalog_path.name, metadata["asset_files"])
        self.assertEqual(self.request("GET", "/api/lab/metadata")[0], 404)
        self.assertEqual(self.request("GET", "/api/lab/assets")[0], 404)
        self.assertEqual(metadata["ontology_revision"], 1)
        self.assertTrue(metadata["ontology_drift"]["synced"])
        self.assertTrue(metadata["shacl_rules"])
        self.assertEqual(set(metadata["ontology_sources"]), {"turtle", "obda_json", "shacl_turtle"})
        self.assertEqual(metadata["v2_knowledge"]["sections"][0]["id"], "DOC-1.1")
        self.assertIn("bank_card_masked", metadata["v2_guardrails"]["sensitive_columns"])
        self.assertEqual(metadata["v2_router_examples"], app.load_intent_examples())
        self.assertIn("intent_examples.json", metadata["asset_files"])

    def test_eval_overview_preserves_dev_history_and_blind_test_area(self):
        status, result = self.request("GET", "/api/lab/eval-overview")
        self.assertEqual(status, 200)
        for key in ("rounds", "benchmark", "reports", "questions", "missing_reports", "comparison_note"):
            self.assertEqual(result[key], result["dev_eval"][key])
        self.assertEqual(len(result["dev_eval"]["reports"]), 6)
        self.assertEqual(len(result["dev_eval"]["questions"]), 46)
        self.assertTrue(result["test_eval"]["blind_mode"])
        self.assertEqual(result["test_eval"]["runs"], [])

    def test_writes_require_local_origin_json_and_explicit_header(self):
        local = [("Host", "localhost:8765"), ("X-Lab-Request", "1")]
        revision = self.engine.read()["revision"]
        for extra in ([("Origin", "http://example.test")], [("Origin", "http://localhost:8766")],
                      [("Origin", "http://127.0.0.1:8765")], [("Referer", "http://localhost.evil:8765/path")],
                      [("Origin", "null")], [("Origin", "http://localhost:8765"), ("Origin", "http://localhost:8765")]):
            with self.subTest(headers=extra):
                self.assertEqual(self.request("POST", METRICS + "/export", headers=local + extra)[0], 403)
        for method, path in (("POST", METRICS), ("POST", VALIDATE), ("POST", METRICS + "/preview"),
                             ("PUT", METRICS + "/user_reg_cnt"), ("DELETE", METRICS + "/user_reg_cnt")):
            self.assertEqual(self.request(method, path, headers=local[:1])[0], 403)
            self.assertEqual(self.request(method, path, headers=[("Host", "example.test"), local[1]])[0], 403)
        self.assertEqual(self.request("POST", METRICS, raw=b"{}", headers=local + [
            ("Content-Length", "2"), ("Content-Type", "text/plain")])[0], 400)
        self.assertEqual(self.request("GET", METRICS + "/export")[0], 200)
        self.assertEqual(self.request("GET", METRICS + "/export?write=1")[0], 400)
        self.assertFalse(self.export_path.exists())
        self.assertEqual(self.engine.read()["revision"], revision)
        self.assertEqual(self.request("POST", METRICS + "/export", headers=local + [
            ("Origin", "http://localhost:8765"), ("Referer", "http://localhost:8765/index.html")])[0], 200)
        self.assertTrue(self.export_path.exists())

    def test_stale_revision_cannot_update_or_delete(self):
        _, created = self.request("POST", METRICS, atomic())
        path = METRICS + "/test_users"
        revision = created["revision"]
        self.assertEqual(self.request("PUT", path, {"name": "漏填版本"})[0], 400)
        self.assertEqual(self.request("DELETE", path, {"expected_revision": True})[0], 400)
        status, changed = self.request("PUT", path, {"name": "最新口径", "expected_revision": revision})
        self.assertEqual(status, 200)
        before = self.catalog_path.read_bytes()
        for method, payload in (("PUT", {"name": "旧口径"}), ("DELETE", {})):
            status, conflict = self.request(method, path, {**payload, "expected_revision": revision})
            self.assertEqual(status, 409)
            self.assertIn("指标库已被其他页面更新，请刷新后重试", conflict["message"])
        self.assertEqual(self.catalog_path.read_bytes(), before)
        self.assertEqual(self.request("DELETE", path, {"expected_revision": changed["revision"]})[0], 200)

    def test_http_preview_create_edit_delete_and_export(self):
        revision = self.engine.read()["revision"]
        status, preview = self.request("POST", METRICS + "/preview", atomic())
        self.assertEqual(status, 200)
        self.assertEqual(preview["value"], 6000)
        self.assertEqual(preview["formatted_value"], "6,000")
        self.assertEqual(self.engine.read()["revision"], revision)
        status, created = self.request("POST", METRICS, atomic())
        self.assertEqual(status, 201)
        self.assertEqual(created["revision"], revision + 1)
        self.assertIn("test_users", created["lineage"]["by_metric"])
        self.assertEqual(self.request("POST", METRICS, atomic())[0], 409)
        status, _ = self.request("POST", METRICS, composite("test_rate", compose_mode="ratio", unit="%",
                                                            answer_type="scalar_rate",
                                                            numerator_id="test_users", denominator_id="user_reg_cnt"))
        self.assertEqual(status, 201)
        status, edited = self.request("PUT", METRICS + "/test_users", {"base_where": ["user_id <= 1500"], "expected_revision": revision + 2})
        self.assertEqual(status, 200)
        self.assertEqual(edited["affected_downstream"], ["test_rate"])
        self.assertEqual(self.current("test_rate")["last_preview_value"], .25)
        status, blocked = self.request("DELETE", METRICS + "/test_users", {"expected_revision": edited["revision"]})
        self.assertEqual(status, 409)
        self.assertEqual(blocked["blocked_by"], [{"metric_id": "test_rate", "name": "test_rate"}])
        status, exported = self.request("GET", METRICS + "/export")
        self.assertEqual(status, 200)
        self.assertFalse(self.export_path.exists())
        self.assertEqual(exported["filename"], self.export_path.name)
        for piece in ("原子指标清单", "复合指标、公式与血缘", "冲突口径", "25.00%", "参考 SQL", "user_reg_cnt"):
            self.assertIn(piece, exported["markdown"])
        self.assertNotIn("phone_masked", exported["markdown"])
        status, written = self.request("POST", METRICS + "/export")
        self.assertEqual(status, 200)
        self.assertEqual(written, exported)
        self.assertEqual(self.export_path.read_text(encoding="utf-8"), written["markdown"])
        self.assertEqual(self.request("DELETE", METRICS + "/test_rate", {"expected_revision": self.engine.read()["revision"]})[0], 200)
        self.assertEqual(self.request("DELETE", METRICS + "/test_users", {"expected_revision": self.engine.read()["revision"]})[0], 200)
        self.assertEqual(self.request("DELETE", METRICS + "/test_users", {"expected_revision": self.engine.read()["revision"]})[0], 404)

    def test_metric_clarification_metadata_round_trip(self):
        status, created = self.request("POST", METRICS, atomic(spans_entities=True, clarify_note="确认统计队列。"))
        self.assertEqual(status, 201)
        self.assertIs(self.current("test_users")["spans_entities"], True)
        self.assertEqual(created["metric"]["clarify_note"], "确认统计队列。")
        for payload in ({"spans_entities": "true"}, {"clarify_note": ["确认"]}):
            status, _ = self.request("PUT", METRICS + "/test_users", {"expected_revision": created["revision"], **payload})
            self.assertEqual(status, 400)
        revision = created["revision"]
        for note in (None, "", "  "):
            with self.subTest(note=note):
                status, saved = self.request("PUT", METRICS + "/test_users",
                                             {"expected_revision": revision, "clarify_note": note})
                self.assertEqual(status, 200)
                self.assertNotIn("clarify_note", saved["metric"])
                self.assertNotIn("clarify_note", self.current("test_users"))
                revision = saved["revision"]

    def test_calculation_notes_round_trip_validation_and_clear(self):
        path = METRICS + "/test_users"
        status, created = self.request("POST", METRICS, atomic())
        self.assertEqual(status, 201)
        self.assertNotIn("calculation_notes", created["metric"])
        before = self.current("test_users")
        notes = "以注册批次核对。\n重复登录另行统计。"
        status, saved = self.request("PUT", path, {
            "expected_revision": created["revision"], "calculation_notes": notes,
        })
        self.assertEqual(status, 200)
        self.assertEqual(saved["metric"]["calculation_notes"], notes)
        self.assertEqual(self.current("test_users"), {**before, "calculation_notes": notes})
        status, exported = self.request("GET", METRICS + "/export")
        self.assertEqual(status, 200)
        self.assertIn(" ".join(notes.split()), exported["markdown"])
        revision = saved["revision"]
        for invalid in (None, ["不是纯文本"], "字" * 4001, "\x00"):
            with self.subTest(invalid=type(invalid)):
                status, error = self.request("PUT", path, {
                    "expected_revision": revision, "calculation_notes": invalid,
                })
                self.assertEqual(status, 400)
                self.assertIn("calculation_notes", error["message"])
                self.assertEqual(self.engine.read()["revision"], revision)
        status, saved = self.request("PUT", path, {"name": "改名后保留说明", "expected_revision": revision})
        self.assertEqual(status, 200)
        self.assertEqual(saved["metric"]["calculation_notes"], notes)
        status, cleared = self.request("PUT", path, {
            "expected_revision": saved["revision"], "calculation_notes": "",
        })
        self.assertEqual(status, 200)
        self.assertNotIn("calculation_notes", cleared["metric"])
        self.assertNotIn("calculation_notes", self.current("test_users"))

    def test_v2_rejects_malformed_lengths_json_and_path_ids(self):
        for raw in (b"", b"[]", b'{"name": NaN}', b'{"a": 1e1000}', b'{"a":1,"a":2}', b"\xff", b"{"):
            with self.subTest(raw=raw):
                self.assertEqual(self.request("POST", METRICS, raw=raw)[0], 400)
        for headers in ([("Content-Length", "65537")], [("Content-Length", "2"), ("Content-Length", "2")],
                        [("Content-Length", "+2")], [("Content-Length", "3")],
                        [("Content-Length", "2"), ("Transfer-Encoding", "chunked")]):
            with self.subTest(headers=headers):
                self.assertEqual(self.request("PUT", METRICS + "/user_reg_cnt", raw=b"{}", headers=[("Host", "localhost"), ("X-Lab-Request", "1"), *headers])[0], 400)
        for suffix in ("/invalid/id", "/%2F", "/a", "/test_users;", "/TEST"):
            self.assertEqual(self.request("DELETE", METRICS + suffix)[0], 400)
        self.assertEqual(self.request("PUT", METRICS + "/user_reg_cnt", {"metric_id": "changed_id", "expected_revision": self.engine.read()["revision"]})[0], 400)
        self.assertEqual(self.request("PUT", METRICS + "/missing_id", {"name": "更名", "expected_revision": self.engine.read()["revision"]})[0], 404)
        self.assertEqual(self.request("GET", METRICS + "/export?write=1&write=0")[0], 400)
        self.assertEqual(self.request("POST", VALIDATE, {"unused": True})[0], 400)
        self.assertEqual(self.request("PUT", "/api/lab/query")[0], 501)


    def test_frontend_static_resources_preserve_navigation_and_bundle_source_assets(self):
        class WorkspaceHTML(HTMLParser):
            def __init__(self):
                super().__init__()
                self.tabs = []
                self.sections = []
                self.versions = {}
                self.assets = []

            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if attrs.get("role") == "tab":
                    self.tabs.append(attrs["id"])
                if "data-metadata" in attrs:
                    self.sections.append(attrs["data-metadata"])
                if "data-metadata-version" in attrs:
                    self.versions[attrs["data-metadata-version"]] = attrs["aria-pressed"]
                if tag == "script" and "src" in attrs:
                    self.assets.append(attrs["src"])
                if tag == "link" and attrs.get("rel") == "stylesheet":
                    self.assets.append(attrs["href"])

        status, _, content = self.request("GET", "/", include_headers=True)
        self.assertEqual(status, 200)
        parsed = WorkspaceHTML()
        parsed.feed(content.decode("utf-8"))
        self.assertEqual(parsed.tabs, ["tab-query", "tab-eval", "tab-metadata", "tab-logs"])
        self.assertEqual(parsed.sections, ["physical", "metrics", "dimensions", "ontology", "knowledge", "guardrails"])
        self.assertEqual(parsed.versions, {})
        self.assertEqual(set(parsed.assets), {
            "/v2_governance.js", "/v2_governance.css", "/trace_inspector.js", "/trace_inspector.css",
        })
        for route, kind in (
            ("/v2_governance.js", "text/javascript"), ("/v2_governance.css", "text/css"),
            ("/trace_inspector.js", "text/javascript"), ("/trace_inspector.css", "text/css"),
        ):
            status, headers, data = self.request("GET", route, include_headers=True)
            self.assertEqual(status, 200)
            self.assertEqual(headers["Content-Type"], kind + "; charset=utf-8")
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(int(headers["Content-Length"]), len(data))
            self.assertEqual(data, (ROOT / "src" / "web" / route[1:]).read_bytes())
            self.assertEqual(self.request("POST", route)[0], 404)
        for route in ("/src/web/v2_governance.js", "/v2_governance.js/../index.html", "/v2_governance.js;extra"):
            self.assertEqual(self.request("GET", route)[0], 404)

    def test_frontend_actions_against_real_http_handlers(self):
        # 用本机 JavaScript 运行时触发页面事件，通过真实 HTTP 解析器访问隔离的目录。
        # DOM 替身用于观察渲染输出及焦点事件，端口监听不属于本测试的前置条件。
        runtime = shutil.which("node")
        if not runtime:
            jsc = Path("/System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Helpers/jsc")
            if not jsc.is_file():
                self.skipTest("本机没有 Node 或 JavaScriptCore 命令行运行时。")
            runtime = str(jsc)

        html = (ROOT / "src/web/index.html").read_text(encoding="utf-8")
        inline_script = re.search(r"<script>(.*?)</script>", html, re.S).group(1)
        javascript = (ROOT / "src/web/v2_governance.js").read_text(encoding="utf-8")
        browser = r"""
const emit = typeof print === 'function' ? print : text => console.log(text);
let pendingInput = '';
const read = typeof readline === 'function' ? readline : () => {
  const fs = require('fs');
  while (!pendingInput.includes('\n')) {
    const buffer = Buffer.alloc(16384);
    const size = fs.readSync(0, buffer, 0, buffer.length, null);
    if (!size) throw new Error('HTTP test bridge closed');
    pendingInput += buffer.toString('ascii', 0, size);
  }
  const end = pendingInput.indexOf('\n');
  const line = pendingInput.slice(0, end);
  pendingInput = pendingInput.slice(end + 1);
  return line;
};
globalThis.fetch = (path, options) => {
  emit(JSON.stringify({type: 'http', method: options.method, path, body: options.body, headers: options.headers}));
  const result = JSON.parse(read());
  return Promise.resolve({ok: result.status < 400, status: result.status, json: () => Promise.resolve(result.payload)});
};
if (!globalThis.AbortController) {
  globalThis.AbortController = class {
    constructor() { this.signal = {aborted: false}; }
    abort() { this.signal.aborted = true; }
  };
}
class Element {
  constructor(dataset = {}) {
    this.dataset = dataset;
    this.innerHTML = '';
    this.textContent = '';
    this.value = '';
    this.hidden = false;
    this.open = false;
    this.checked = false;
    this.isConnected = true;
    this.scrollTop = 0;
    this.children = new Map();
    this.events = new Map();
    this.attrs = {};
    this.classList = {add() {}, remove() {}, toggle() {}};
  }
  get firstElementChild() { return this.innerHTML ? {} : null; }
  matches(selector) {
    return selector.split(',').some(piece => {
      const attr = piece.match(/^\[data-([a-z-]+)\]$/)?.[1];
      return attr !== undefined && Object.hasOwn(this.dataset, attr.replace(/-([a-z])/g, (_, c) => c.toUpperCase()));
    });
  }
  closest(selector) { return this.matches(selector) ? this : null; }
  querySelector(selector) {
    if (!this.children.has(selector)) this.children.set(selector, new Element());
    return this.children.get(selector);
  }
  querySelectorAll() { return []; }
  addEventListener(type, callback) { this.events.set(type, callback); }
  fire(type, target = this) {
    this.events.get(type)?.({target, type, preventDefault() {}});
  }
  dispatchEvent(event) { this.fire(event.type); }
  setRangeText(text) { this.value += text; }
  get selectionStart() { return this.value.length; }
  get selectionEnd() { return this.value.length; }
  setAttribute(key, value) { this.attrs[key] = value; }
  focus() {}
  scrollIntoView() {}
  reportValidity() { return true; }
  showModal() { this.open = true; }
  close() { this.open = false; this.fire('close'); }
}
const fragments = new Map();
globalThis.document = {
  getElementById(id) {
    if (!fragments.has(id)) fragments.set(id, new Element());
    return fragments.get(id);
  },
  querySelector(selector) {
    const view = selector.match(/^\[data-metadata="([a-z]+)"\]$/)?.[1];
    return view ? {click() { window.v2Governance.open(view); }} : null;
  }
};
globalThis.window = {};
let copied = '';
let downloaded = '';
let downloadBody = '';
Object.defineProperty(globalThis, 'navigator', {configurable: true, value: {clipboard: {
  writeText(value) { copied = value; return Promise.resolve(); }
}}});
globalThis.Blob = class { constructor(parts) { this.parts = parts; } };
globalThis.URL = {
  createObjectURL(blob) { downloadBody = blob.parts.join(''); return 'blob:test'; },
  revokeObjectURL() {}
};
globalThis.setTimeout = fn => fn();
globalThis.Event = class { constructor(type) { this.type = type; } };
document.createElement = () => ({click() { downloaded = this.download; }});
const root = document.getElementById('v2-governance');
const dialog = document.getElementById('v2-dialog');
document.getElementById('panel-metadata').hidden = true;
function requireText(element, text) {
  if (!(element.innerHTML + element.textContent).includes(text)) throw new Error('页面缺少 ' + text);
}
async function waitFor(test, message) {
  for (let i = 0; i < 90; i++) {
    if (test()) return;
    await Promise.resolve();
  }
  throw new Error(message);
}
const action = (value, id) => root.fire('click', new Element({govAction: value, id}));
const dialogAction = (value, id) => dialog.fire('click', new Element({dialogAction: value, id}));
const pick = id => root.fire('click', new Element({selectMetric: id}));
const edit = (key, value, type = 'input') => {
  const input = new Element({input: key});
  input.value = value;
  dialog.fire(type, input);
};
const graphFilter = (key, value) => {
  const selector = new Element({graphFilter: key});
  selector.value = value;
  root.fire('change', selector);
};
const submit = async name => {
  dialog.fire('submit');
  await waitFor(() => !dialog.open && root.innerHTML.includes('已保存「' + name + '」'), '保存或刷新失败：' + name);
};
const remove = async id => {
  pick(id);
  action('delete');
  dialogAction('confirm-delete', id);
  await waitFor(() => !dialog.open && root.innerHTML.includes('已删除'), '删除失败：' + id);
};
"""
        walkthrough = r"""
(async () => {
  await window.v2Governance.open('metrics');
  requireText(root, '＋ 新建指标');
  requireText(root.querySelector('#v2-metric-detail'), '物理表、原子指标与复合指标血缘图');
  const search = new Element({metricFilter: 'q'});
  search.value = '注册';
  root.fire('input', search);
  requireText(root.querySelector('#v2-metric-list'), 'user_reg_cnt');
  action('create');
  requireText(dialog, '试算 SQL（不保存）');
  edit('source_table', 'dwd_loan_application', 'change');
  requireText(dialog.querySelector('#v2-editor-mode'), 'dwd_loan_application.disbursement_time');
  edit('source_table', 'dwd_user_info', 'change');
  edit('metric_id', 'ui_registered_count');
  edit('name', '界面注册数');
  edit('department_owner', '增长运营');
  edit('business_definition', '统计目标用户的注册数。');
  edit('calculation_notes', '只计首次注册，排除重复登录。');
  edit('base_where', 'user_id <= 3000');
  dialogAction('preview');
  const preview = dialog.querySelector('#v2-preview-result');
  await waitFor(() => preview.innerHTML.includes('3,000'), '原子试算失败');
  await submit('界面注册数');
  requireText(root.querySelector('#v2-metric-list'), 'aria-pressed="true" data-metric-card data-select-metric="ui_registered_count"');
  requireText(root.querySelector('#v2-metric-detail'), '只计首次注册，排除重复登录。');

  action('create');
  edit('metric_type', 'composite', 'change');
  edit('metric_id', 'ui_registered_rate');
  edit('name', '界面注册占比');
  edit('unit', '%');
  edit('answer_type', 'scalar_rate');
  edit('department_owner', '增长运营');
  edit('business_definition', '目标注册人数除以全部注册人数。');
  edit('numerator_id', 'ui_registered_count');
  edit('denominator_id', 'user_reg_cnt');
  requireText(dialog.querySelector('#v2-formula-preview'), '界面注册数 ÷ 注册用户数');
  await submit('界面注册占比');

  action('create');
  edit('metric_type', 'composite', 'change');
  edit('compose_mode', 'formula', 'change');
  edit('metric_id', 'ui_registered_formula');
  edit('name', '界面指标公式');
  edit('department_owner', '增长运营');
  edit('business_definition', '按目标注册人数计算。');
  const formula = dialog.querySelector('[data-input="formula"]');
  formula.dataset.input = 'formula';
  formula.addEventListener('input', event => dialog.fire('input', event.target));
  dialog.fire('click', new Element({insert: 'formula', value: 'ui_registered_count'}));
  if (formula.value !== '{ui_registered_count}') throw new Error('未插入公式引用');
  edit('formula', formula.value + ' * 2');
  requireText(dialog.querySelector('#v2-formula-preview'), '已自动记录依赖：界面注册数');
  await submit('界面指标公式');

  pick('ui_registered_count');
  requireText(root.querySelector('#v2-metric-detail'), '变更影响范围 · 2');
  action('edit');
  requireText(dialog, 'readonly');
  requireText(dialog, '只计首次注册，排除重复登录。');
  edit('base_where', 'user_id <= 1500');
  dialogAction('preview');
  const compare = dialog.querySelector('#v2-preview-downstream');
  await waitFor(() => compare.innerHTML.includes('25.00%'), '下游重算未返回 25.00%');
  for (const text of ['50.00%', '6,000', '3,000', '下游指标重算对比 · 2 项']) requireText(compare, text);
  await submit('界面注册数');

  action('delete');
  requireText(dialog, '确认删除');
  dialogAction('confirm-delete', 'ui_registered_count');
  const blocker = dialog.querySelector('#v2-delete-result');
  await waitFor(() => blocker.innerHTML.includes('ui_registered_rate'), '未显示 409 依赖拦截结果');
  requireText(blocker, 'ui_registered_formula');
  dialogAction('close');

  await window.v2Governance.open('knowledge');
  requireText(root, '三层单一事实源');
  requireText(root, 'DOC-1.12');
  await window.v2Governance.open('physical');
  requireText(root, '字段关系与取数注意事项');
  requireText(root, 'lower(trim(channel_code))');

  await window.v2Governance.open('ontology');
  await waitFor(() => root.innerHTML.includes('现场运行全库 SHACL 校验'), '本体图谱未加载');
  if ((root.innerHTML.match(/data-graph-node=/g) || []).length !== 20) throw new Error('图谱节点数错误');
  if ((root.innerHTML.match(/data-graph-edge=/g) || []).length !== 40) throw new Error('图谱关系数错误');
  const edgeId = root.innerHTML.match(/data-graph-edge="([^"]+)"/)[1];
  root.fire('click', new Element({graphEdge: edgeId}));
  const detail = root.querySelector('#v2-graph-detail');
  requireText(detail, '查看反向关系（N:1）');
  requireText(detail, '外键连接');
  graphFilter('metric', 'ui_registered_count');
  requireText(root, '涉及 1 个业务类');
  root.fire('click', new Element({graphNode: 'DwdUserInfo'}));
  requireText(detail, '关联指标');
  requireText(detail, 'ui_registered_count');
  requireText(detail, '脏枚举清洗规则');
  requireText(detail, 'Male');
  action('field-filter', 'sensitive');
  requireText(detail, 'id_card_masked');
  action('zoom-in');
  if (!root.querySelector('#v2-ontology-svg').attrs.viewBox) throw new Error('缩放未更新 SVG viewBox');
  action('validate');
  await waitFor(() => /校验完成 · \d+ 项规则 · 0 条违例/.test(root.innerHTML), 'SHACL 校验未刷新');
  pick('ui_registered_count');
  requireText(root.querySelector('#v2-metric-detail'), '界面注册数');

  action('export');
  await waitFor(() => dialog.innerHTML.includes('一键下载 .md 文件'), '导出弹窗未加载');
  requireText(dialog, '界面注册占比');
  requireText(dialog, '复制全文');
  dialog.querySelector('#v2-copy-markdown').fire('click');
  await waitFor(() => copied.includes('界面注册占比'), '复制全文失败');
  dialog.querySelector('#v2-download-markdown').fire('click');
  if (downloaded !== 'metric_catalog_v2_export.md' || downloadBody !== copied) throw new Error('下载和复制内容不一致');
  dialog.querySelector('#v2-sync-markdown').fire('click');
  await waitFor(() => dialog.querySelector('#v2-copy-status').textContent.includes('已同步 Revision'), '同步到仓库失败');
  dialogAction('close');
  await remove('ui_registered_formula');
  await remove('ui_registered_rate');
  await remove('ui_registered_count');
  emit(JSON.stringify({type: 'done'}));
})().catch(error => emit(JSON.stringify({type: 'error', message: String(error) + '\n' + (error.stack || '')})));
"""
        script = Path(self.temp.name) / "v2_frontend_test.js"
        script.write_text("new Function(" + json.dumps(inline_script) + ");\n" + browser + javascript + walkthrough,
                          encoding="utf-8")
        revision = self.engine.read()["revision"]
        seen = []
        with subprocess.Popen([runtime, str(script)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, encoding="utf-8", bufsize=1) as process:
            try:
                for line in process.stdout:
                    message = json.loads(line)
                    if message["type"] == "done":
                        break
                    if message["type"] == "error":
                        self.fail(message["message"])
                    payload = json.loads(message["body"]) if "body" in message else None
                    headers = [("Host", "127.0.0.1:8765"), *message["headers"].items()]
                    if message["path"].startswith("/api/lab/v2/"):
                        self.assertIn(("X-Lab-Request", "1"), headers)
                    raw = message.get("body", "").encode("utf-8")
                    headers.append(("Content-Length", str(len(raw))))
                    status, response = self.request(message["method"], message["path"], raw=raw, headers=headers)
                    seen.append((message["method"], message["path"], status))
                    process.stdin.write(json.dumps({"status": status, "payload": response}) + "\n")
                    process.stdin.flush()
                else:
                    self.fail("JavaScript 流程提前结束：" + process.stderr.read())
                self.assertEqual(process.wait(timeout=10), 0)
            finally:
                if process.poll() is None:
                    process.kill()
        self.assertIn(("DELETE", METRICS + "/ui_registered_count", 409), seen)
        self.assertIn(("GET", METRICS + "/export", 200), seen)
        self.assertIn(("POST", METRICS + "/export", 200), seen)
        self.assertIn(("POST", VALIDATE, 200), seen)
        self.assertTrue(self.export_path.exists())
        self.assertEqual(self.engine.read()["revision"], revision + 7)
        self.assertFalse(any(metric["metric_id"].startswith("ui_registered_") for metric in self.engine.read()["metrics"]))


if __name__ == "__main__":
    unittest.main()
