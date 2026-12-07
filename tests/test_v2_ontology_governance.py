"""本体治理引擎、可回滚资产写入及 HTTP 契约回归。"""
from __future__ import annotations

import json
import shutil
import sqlite3
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from rdflib import Graph, Literal
from rdflib.namespace import OWL, RDF, RDFS, SH

from tests import test_v2_metadata_governance as metadata_tests

import app
import ontology_governance_v2
from metric_governance_v2 import GovernanceError, RevisionConflictError
from ontology_governance_v2 import OntologyGovernance
from project_paths import DB_V2_PATH, MAPPINGS_V2_PATH, ONTOLOGY_V2_PATH, SHAPES_V2_PATH
from validate_ontology_v2 import LEND


def relation(**updates):
    return {"relation_id": "user_credit_link", "name": "客户授信关联", "from_class": "DwdUserInfo",
            "from_column": "user_id", "to_class": "DwdCreditApplication", "to_column": "user_id",
            "cardinality": "1:N", "relation_kind": "semantic_link", "fanout_risk": True,
            "description": "按用户编号匹配申请记录。", **updates}


def rule(kind="required", field="first_loan_time", params=None, **updates):
    return {"rule_id": "trial_rule", "target_class": "DwdUserInfo", "name": "用户字段校验",
            "message": "请检查异常记录。", "kind": kind, "field": field,
            "params": {} if params is None else params, **updates}


class TestOntologyGovernance(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        original_paths = (MAPPINGS_V2_PATH, ONTOLOGY_V2_PATH, SHAPES_V2_PATH)
        self.paths = tuple(Path(shutil.copy2(path, self.directory)) for path in original_paths)
        self.engine = OntologyGovernance(DB_V2_PATH, *self.paths)

    def snapshot(self):
        return tuple(path.read_bytes() for path in self.paths)

    def test_workspace_and_drift_scan(self):
        workspace = self.engine.get_ontology_workspace()
        self.assertEqual(workspace["revision"], 1)
        self.assertTrue(workspace["validation"]["ok"])
        self.assertEqual(len(workspace["domains"]), 7)
        self.assertEqual(workspace["sources"]["turtle"], self.paths[1].read_text())
        self.assertTrue(all(not rule_["editable"] for rule_ in workspace["shacl_rules"]))
        drift = workspace["drift"]
        self.assertTrue(drift["synced"])
        self.assertEqual((drift["db_table_count"], drift["db_field_count"], drift["db_fk_count"]), (20, 368, 30))
        db_path = Path(shutil.copy2(DB_V2_PATH, self.directory))
        self.engine.db_path = db_path
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("ALTER TABLE dwd_user_info ADD COLUMN drift_column TEXT")
            conn.execute("CREATE TABLE drift_table (id INTEGER PRIMARY KEY, user_id REFERENCES dwd_user_info(user_id))")
        drift = self.engine.discover_schema_drift()
        self.assertFalse(drift["synced"])
        self.assertEqual(drift["missing_tables"], ["drift_table"])
        self.assertIn({"table": "dwd_user_info", "column": "drift_column"}, drift["missing_columns"])
        self.assertEqual(drift["missing_fks"], [{"from_table": "drift_table", "from_column": "user_id",
                                                "to_table": "dwd_user_info", "to_column": "user_id"}])
        self.assertFalse(self.engine.get_ontology_workspace()["validation"]["structure_ok"])
        original = self.snapshot()
        with self.assertRaisesRegex(GovernanceError, "结构校验失败"):
            self.engine.update_class("DwdUserInfo", {"name": "新名称"}, 1)
        self.assertEqual(self.snapshot(), original)

    def test_class_edit_updates_rdf_r2rml_and_privacy(self):
        result = self.engine.update_class("DwdUserInfo", {
            "name": "注册用户", "domain_id": "credit", "description": "用户实体",
            "fields": {"age": {"label": "年龄", "status": "sensitive", "description": "年龄限制"},
                       "reg_dt_legacy": {"status": "deprecated", "replaced_by": "register_time"},
                       "register_device": {"enum": {"custom": ["示例"]}}},
        }, 1)
        self.assertEqual(result["revision"], 2)
        self.assertTrue(result["validation"]["structure_ok"])
        rdf = Graph().parse(self.paths[1])
        self.assertIn((LEND.DwdUserInfo, RDFS.label, Literal("注册用户", lang="zh")), rdf)
        self.assertIn((LEND.DwdUserInfo_age, LEND.isSensitive, Literal(True)), rdf)
        self.assertIn((LEND.DwdUserInfo_reg_dt_legacy, LEND.replacedBy, LEND.DwdUserInfo_register_time), rdf)
        mappings = json.loads(self.paths[0].read_text())
        self.assertFalse(mappings["classes"]["DwdUserInfo"]["fields"]["age"]["exposed"])
        self.assertNotIn("lend:DwdUserInfo_age", mappings["r2rml_example"])
        self.assertFalse(result["validation"]["shacl"]["conforms"])
        before = self.snapshot()
        with self.assertRaisesRegex(GovernanceError, "核心敏感字段"):
            self.engine.update_class("DwdUserInfo", {"fields": {"phone_masked": {"status": "active"}}}, 2)
        with self.assertRaisesRegex(GovernanceError, "敏感字段"):
            self.engine.preview_rule(rule("sql_assertion", params={"sql": "SELECT user_id, age FROM dwd_user_info"}))
        self.assertEqual(self.snapshot(), before)

    def test_class_metadata_survives_publication_and_is_exposed_in_graph(self):
        class_id = "DwdUserInfo"
        props = ("field_relationships", "normalization_rules")
        shutil.copy2(MAPPINGS_V2_PATH.with_name("ontology_mappings_v2.json"), self.engine.guidance_path)
        guidance = self.engine.guidance_path.read_bytes()
        before = self.engine.read_mappings()["classes"][class_id]
        expected = {prop: before[prop] for prop in props}
        self.assertTrue(all(expected.values()))
        original = json.loads(self.paths[0].read_text())
        embedded = {"title": "在途借款", "fields": ["loan_status"], "rule": "取借款当前状态。"}
        original["classes"]["DwdLoanApplication"]["field_relationships"] = [embedded]
        self.paths[0].write_text(json.dumps(original, ensure_ascii=False), encoding="utf-8")
        result = self.engine.update_class(class_id, {"fields": {"gender": {"label": "用户性别"}}}, 1)
        workspace = self.engine.get_ontology_workspace()
        self.assertEqual(workspace["revision"], 2)
        node = next(node for node in workspace["graph"]["nodes"] if node["id"] == class_id)
        published = json.loads(workspace["sources"]["obda_json"])["classes"]
        self.assertEqual(self.engine.guidance_path.read_bytes(), guidance)
        self.assertEqual(published["DwdLoanApplication"]["field_relationships"], [embedded])
        for prop in props:
            self.assertEqual(result["class"][prop], expected[prop])
            self.assertEqual(self.engine.read_mappings()["classes"][class_id][prop], expected[prop])
            self.assertNotIn(prop, published[class_id])
            self.assertEqual(node[prop], expected[prop])

    def test_time_metadata_edit_and_validation(self):
        class_id = "DwdLoanApplication"
        result = self.engine.update_class(class_id, {
            "default_time_field": "fund_arrival_time",
            "fields": {"fund_arrival_time": {
                "time_role": "business", "time_grain": "timestamp", "time_aliases": ["资金入账", "资金入账"],
                "clarify_candidate": True, "clarify_note": "确认是否按资金到账统计。",
            }},
        }, 1)
        self.assertEqual(result["class"]["default_time_field"], "fund_arrival_time")
        fields = self.engine.read_mappings()["classes"][class_id]["fields"]
        self.assertEqual(fields["fund_arrival_time"]["time_aliases"], ["资金入账"])
        self.assertEqual(fields["fund_arrival_time"]["clarify_note"], "确认是否按资金到账统计。")
        before = self.snapshot()
        for payload in (
            {"default_time_field": "etl_load_time"},
            {"default_time_field": "missing_column"},
            {"fields": {"fund_arrival_time": {"status": "sensitive"}}},
            {"fields": {"apply_time": {"time_role": "申请"}}},
            {"fields": {"apply_time": {"time_grain": "month"}}},
            {"fields": {"etl_load_time": {"clarify_candidate": True}}},
            {"fields": {"apply_time": {"time_aliases": "提交"}}},
            {"fields": {"apply_time": {"clarify_note": {"reason": "确认日期"}}}},
        ):
            with self.subTest(payload=payload), self.assertRaises(GovernanceError):
                self.engine.update_class(class_id, payload, 2)
        self.assertEqual(self.snapshot(), before)

    def test_relationship_crud_and_physical_fk_protection(self):
        physical = next(edge for edge in self.engine.get_ontology_workspace()["graph"]["edges"]
                        if edge["is_physical_fk"])
        with self.assertRaisesRegex(RevisionConflictError, "不可删除"):
            self.engine.delete_relation(physical["relation_id"], 1)
        changed = self.engine.update_relation(physical["relation_id"], {"description": "补充业务说明"}, 1)
        self.assertEqual(changed["relation"]["description"], "补充业务说明")
        with self.assertRaisesRegex(RevisionConflictError, "仅可编辑"):
            self.engine.update_relation(physical["relation_id"], {"fanout_risk": not physical["fanout_risk"]}, 2)
        created = self.engine.create_relation(relation(), 2)
        self.assertFalse(created["relation"]["is_physical_fk"])
        with self.assertRaises(RevisionConflictError):
            self.engine.create_relation(relation(), 3)
        self.engine.update_relation("user_credit_link", {"name": "用户授信", "temporal_rule": "按申请时间"}, 3)
        graph = self.engine.get_ontology_workspace()["graph"]
        self.assertTrue(any(edge["id"] == "user_credit_link" and edge["name"] == "用户授信" for edge in graph["edges"]))
        self.assertIn((LEND.user_credit_link, RDF.type, OWL.ObjectProperty), Graph().parse(self.paths[1]))
        self.engine.delete_relation("user_credit_link", 4)
        self.assertNotIn((LEND.user_credit_link, None, None), Graph().parse(self.paths[1]))
        self.assertTrue(self.engine.discover_schema_drift()["synced"])

    def test_preview_all_rule_kinds_and_firewall(self):
        original = self.snapshot()
        trials = (rule(), rule("range", "age", {"min_value": 90}),
                  rule("enum", "gender", {"allowed_values": ["unlisted"]}),
                  rule("sql_assertion", params={"sql": "SELECT user_id FROM dwd_user_info WHERE age < 40"}))
        for payload in trials:
            with self.subTest(kind=payload["kind"]):
                preview = self.engine.preview_rule(payload)
                self.assertEqual(preview["row_count"], 6000)
                self.assertGreater(preview["violation_count"], 5)
                self.assertEqual(len(preview["sample_violations"]), 5)
                for example in preview["sample_violations"]:
                    self.assertRegex(example["primary_key"], r"^pk_[a-f0-9]{24}$")
                Graph().parse(data=preview["shacl_turtle_snippet"], format="turtle")
        invalid = {
            "SELECT user_id FROM dwd_user_info WHERE phone_masked IS NOT NULL": "敏感字段",
            "SELECT user_id FROM dwd_user_info NATURAL JOIN dwd_credit_application": "禁止",
            "SELECT dwd_user_info.user_id FROM dwd_user_info JOIN dwd_credit_application USING (user_id)": "禁止",
            "UPDATE dwd_user_info SET age = 20": "只允许",
            "SELECT 1; SELECT 2": "无法执行",
            "SELECT age FROM dwd_user_info": "主键",
        }
        for sql, error in invalid.items():
            with self.subTest(sql=sql), self.assertRaisesRegex(GovernanceError, error):
                self.engine.preview_rule(rule("sql_assertion", params={"sql": sql}))
        self.assertEqual(self.snapshot(), original)

    def test_rule_crud_disabled_and_core_protection(self):
        for action in (self.engine.delete_rule, lambda rule_id, revision:
                       self.engine.update_rule(rule_id, {"enabled": False}, revision)):
            with self.assertRaisesRegex(RevisionConflictError, "系统核心规则"):
                action("DwdUserInfo_user_id_Required", 1)
        preview = self.engine.preview_rule(rule())
        saved = self.engine.create_rule(rule(), 1)
        validation = saved["validation"]
        self.assertEqual(saved["revision"], 2)
        self.assertFalse(validation["ok"])
        self.assertEqual(validation["shacl"]["violation_count"], preview["violation_count"])
        self.assertFalse(self.engine.get_ontology_workspace()["graph"]["nodes"][0]["shacl_passed"])
        disabled = self.engine.update_rule("trial_rule", {"enabled": False}, 2)
        self.assertTrue(disabled["validation"]["ok"])
        self.assertIn((LEND.trial_rule, SH.deactivated, Literal(True)), Graph().parse(self.paths[2]))
        self.engine.delete_rule("trial_rule", 3)
        self.assertNotIn((LEND.trial_rule, None, None), Graph().parse(self.paths[2]))
        self.assertEqual(json.loads(self.paths[0].read_text())["custom_rules"], [])

    def test_failed_publish_restores_all_assets(self):
        replace = ontology_governance_v2.os.replace
        snapshot = self.snapshot()

        def fail_on_commit(source, target):
            if target == self.paths[0] and Path(source).name == "candidate":
                raise OSError("模拟 OBDA 写入错误")
            return replace(source, target)

        with patch.object(ontology_governance_v2.os, "replace", side_effect=fail_on_commit), self.assertRaises(OSError):
            self.engine.update_class("DwdUserInfo", {"name": "待保存"}, 1)
        self.assertEqual(self.snapshot(), snapshot)
        self.assertEqual(set(self.directory.iterdir()), set(self.paths))

    def test_concurrent_edit_rejects_stale_revision(self):
        barrier = threading.Barrier(2)

        def save(name):
            engine = OntologyGovernance(DB_V2_PATH, *self.paths)
            barrier.wait(timeout=5)
            try:
                return engine.update_class("DwdUserInfo", {"name": name}, 1)["revision"]
            except RevisionConflictError as exc:
                return exc.status

        with ThreadPoolExecutor(2) as pool:
            revisions = list(pool.map(save, ("业务用户", "注册用户")))
        self.assertEqual(sorted(revisions), [2, 409])

    def test_http_routes_use_revision_and_local_write_guard(self):
        base = "/api/lab/v2/ontology"
        request = metadata_tests.TestV2Http.request
        with patch.object(app, "V2_ONTOLOGY", self.engine):
            status, workspace = request(self, "GET", base)
            self.assertEqual(status, 200)
            self.assertEqual(workspace["revision"], 1)
            status, drift = request(self, "POST", base + "/discover")
            self.assertEqual(status, 200)
            self.assertTrue(drift["synced"])
            self.assertEqual(request(self, "PUT", base + "/classes/DwdUserInfo",
                                     {"expected_revision": 1, "name": "用户信息"})[0], 200)
            status, result = request(self, "POST", base + "/relations", relation(expected_revision=1))
            self.assertEqual(status, 409)
            self.assertFalse(result["ok"])
            self.assertEqual(request(self, "POST", base + "/relations", relation(expected_revision=2))[0], 201)
            self.assertEqual(request(self, "PUT", base + "/relations/user_credit_link",
                                     {"expected_revision": 3, "name": "用户关联授信"})[0], 200)
            self.assertEqual(request(self, "DELETE", base + "/relations/user_credit_link",
                                     {"expected_revision": 4})[0], 200)
            self.assertEqual(request(self, "POST", base + "/rules/preview", rule(),
                                     headers=[("Host", "example.test"), ("X-Lab-Request", "1")])[0], 403)
            self.assertEqual(request(self, "POST", base + "/rules/preview", rule())[0], 200)
            self.assertEqual(request(self, "POST", base + "/rules", rule(expected_revision=5))[0], 201)
            self.assertEqual(request(self, "PUT", base + "/rules/trial_rule",
                                     {"expected_revision": 6, "enabled": False})[0], 200)
            self.assertEqual(request(self, "DELETE", base + "/rules/trial_rule",
                                     {"expected_revision": 7})[0], 200)
            self.assertEqual(request(self, "GET", base)[1]["revision"], 8)
