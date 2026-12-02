"""使用固定基准和只读 SQLite 校验 L2 编译与路由。模型计划由测试提供。"""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import app
import pipeline_engine
import run_ablation_eval
import test_phase1_5_web_lab
from baseline_text2sql import evaluate_single_item, open_readonly_db
from project_paths import BENCHMARK_PATH
from plugins import ontology_obda
from rdflib.namespace import RDFS
from validate_ontology import LEND, read_ontology, validate_all


BENCHMARK = json.loads(BENCHMARK_PATH.read_text(encoding="utf-8"))
QUESTIONS = {item["id"]: item for item in BENCHMARK["questions"]}
AS_OF = BENCHMARK["as_of"]


def measure(op, field=None, alias=None):
    item = {"op": op}
    if field is not None:
        item["field"] = field
    if alias is not None:
        item["alias"] = alias
    return item


def condition(field, value, operator="eq"):
    return {"field": field, "operator": operator, "value": value}


def period(field, start="2025-01-01", end="2025-07-01"):
    return [condition(field, start, "gte"), condition(field, end, "lt")]


def plan(owner, *measures, **options):
    return {"can_answer_by_ontology": True, "target_class": owner, "measures": list(measures), **options}


CREDIT, LOAN, PAYMENT = "CreditApplication", "LoanApplication", "RepaymentPlan"
DISBURSED = condition("loan_status", "已放款")
APPROVED = condition("credit_status", "APPROVED")
LOAN_SUM = measure("sum", "disbursed_amount", "disbursed_amount")
CREDIT_RATE = measure("credit_approval_rate")
CURRENT_OVERDUE = {"predicate": "current_overdue"}
HISTORICAL_OVERDUE = {"predicate": "historical_overdue"}
H1_APPLICATION = period("apply_time")
H1_DISBURSED = [DISBURSED, *period("disbursement_time")]

PLANS = {
    "Q01": plan(CREDIT, measure("count"), filters=H1_APPLICATION),
    "Q02": plan(CREDIT, CREDIT_RATE, filters=H1_APPLICATION),
    "Q03": plan(CREDIT, measure("avg", "approved_amount"),
                filters=[condition("credit_status", "通过"), *period("decision_time", "2025-03-01", "2025-04-01")]),
    "Q04": plan(LOAN, measure("count"), filters=H1_APPLICATION),
    "Q05": plan(LOAN, LOAN_SUM, filters=H1_DISBURSED),
    "Q06": plan(LOAN, measure("count"), filters=[DISBURSED, *period("disbursement_time", "2025-05-01", "2025-06-01")]),
    "Q07": plan(PAYMENT, measure("repayment_completion_rate")),
    "Q08": plan(PAYMENT, measure("sum", "principal_due"), filters=[CURRENT_OVERDUE]),
    "Q09": plan(LOAN, LOAN_SUM, filters=H1_DISBURSED),
    "Q10": plan(CREDIT, CREDIT_RATE, filters=period("apply_time", "2025-04-01", "2025-05-01")),
    "Q11": plan(LOAN, measure("count"), filters=H1_APPLICATION),
    "Q12": plan(LOAN, LOAN_SUM, filters=[*H1_DISBURSED, condition("User.region", "华东")]),
    "Q13": plan(CREDIT, measure("count"), filters=[*H1_APPLICATION, condition("User.city_level", "一线城市")]),
    "Q14": plan(LOAN, LOAN_SUM, filters=[*H1_DISBURSED, condition("product_type", "现金贷")]),
    "Q15": plan(CREDIT, CREDIT_RATE, filters=[*H1_APPLICATION, condition("risk_grade", "d级")]),
    "Q16": plan(LOAN, LOAN_SUM, filters=[*H1_DISBURSED, condition("LoanApplication.loan_channel", "APP")]),
    "Q17": plan(LOAN, LOAN_SUM, filters=[*H1_DISBURSED, condition("User.register_channel", "app")]),
    "Q18": plan(CREDIT, CREDIT_RATE, filters=[*H1_APPLICATION, condition("CreditApplication.credit_channel", "小程序")]),
    "Q19": plan(LOAN, LOAN_SUM, filters=[DISBURSED, *period("disbursement_time", "2025-03-01", "2025-04-01")]),
    "Q20": plan(LOAN, LOAN_SUM, filters=[DISBURSED, *period("apply_time", "2025-03-01", "2025-04-01")]),
    "Q21": plan(LOAN, LOAN_SUM, filters=H1_DISBURSED),
    "Q22": plan(LOAN, LOAN_SUM, group_by=["User.region"], filters=H1_DISBURSED),
    "Q23": plan(CREDIT, measure("two_stage_group_avg", "approved_amount", "avg_user_approved_amount"),
                group_by=["product_type"], two_stage_entity="user_id", filters=[APPROVED, *period("decision_time")]),
    "Q24": plan(CREDIT, measure("sum", "approved_amount"), filters=[APPROVED],
                exists_filters=[{"target_class": LOAN}]),
    "Q25": plan(LOAN, LOAN_SUM, filters=[DISBURSED],
                exists_filters=[{"relationship": "hasRepaymentPlan", "filters": [CURRENT_OVERDUE]}]),
    "Q26": plan(CREDIT, CREDIT_RATE, filters=[*H1_APPLICATION, condition("User.region", "华东区"),
                                            condition("User.city_level", "first")]),
    "Q27": plan(LOAN, measure("count", alias="loan_count"), LOAN_SUM,
                group_by=["LoanApplication.loan_channel"], filters=H1_DISBURSED),
    "Q28": plan(PAYMENT, measure("count_distinct", "User.user_id"), filters=[HISTORICAL_OVERDUE]),
}


class TestPhase2OntologyOBDA(unittest.TestCase):
    def test_real_database_passes_ontology_and_shacl(self):
        result = validate_all()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["obda"], {"table_count": 4, "column_count": 45, "foreign_key_count": 4})
        self.assertEqual(result["shacl"]["violation_count"], 0)
        self.assertGreaterEqual(result["shacl"]["check_count"], 6)
        self.assertGreater(result["ontology_triple_count"], 0)
        context = ontology_obda.load_ontology_context()
        self.assertTrue(context["classes"]["User"]["attributes"]["phone_masked"]["sensitive"])
        for name, alignment in (("User", "Person"), (CREDIT, "LoanOrCredit"),
                                (LOAN, "FinancialProduct"), (PAYMENT, "Schedule")):
            self.assertTrue(context["classes"][name]["schema_org"][0].endswith("/" + alignment))

    def test_validation_detects_bad_mapping_and_disjoint_subclass(self):
        graph, mappings, source = read_ontology()
        graph.add((LEND.User, RDFS.subClassOf, LEND.CreditApplication))
        result = validate_all(assets=(graph, mappings, source))
        self.assertFalse(result["ok"])
        self.assertIn("互斥和子类", result["errors"][0])
        graph.remove((LEND.User, RDFS.subClassOf, LEND.CreditApplication))
        mappings["classes"]["User"]["attributes"]["age"]["column"] = "missing_column"
        result = validate_all(assets=(graph, mappings, source))
        self.assertFalse(result["ok"])
        self.assertIn("列映射", result["errors"][0])
        result = validate_all(shapes_source="@prefix")
        self.assertFalse(result["ok"])
        self.assertTrue(result["errors"])

    def test_shacl_finds_business_rule_violations_in_memory_copy(self):
        with closing(open_readonly_db()) as original, closing(sqlite3.connect(":memory:")) as conn:
            original.backup(conn)
            conn.execute("UPDATE credit_application SET approved_amount=0 WHERE credit_apply_id = "
                         "(SELECT min(credit_apply_id) FROM credit_application WHERE credit_status='approved')")
            conn.execute("UPDATE loan_application SET disbursed_amount=0 WHERE loan_apply_id = "
                         "(SELECT min(loan_apply_id) FROM loan_application WHERE loan_status='disbursed')")
            conn.execute("UPDATE user SET region='EAST_CHINA' WHERE user_id = (SELECT min(user_id) FROM user)")
            conn.execute("UPDATE repayment_plan SET overdue_days=999, paid_date='2025-07-16' "
                         "WHERE repayment_id = (SELECT min(repayment_id) FROM repayment_plan)")
            result = validate_all(conn)
        self.assertFalse(result["ok"])
        self.assertFalse(result["errors"])
        invalid = {rule["id"]: rule["violation_count"] for rule in result["shacl"]["checks"] if rule["violation_count"]}
        self.assertEqual(invalid, {"CreditApplicationShape": 1, "LoanApplicationShape": 1,
                                   "User_region": 1, "RepaymentPaidDate": 1, "OverdueDaysAtSnapshot": 1})

    def test_mock_plans_match_c1_through_c4_ground_truth(self):
        with closing(open_readonly_db()) as conn:
            for qid, concept_plan in PLANS.items():
                with self.subTest(qid=qid):
                    question = QUESTIONS[qid]
                    caller = Mock(return_value=json.dumps(concept_plan, ensure_ascii=False))
                    result = ontology_obda.resolve_with_ontology_obda(question["question"], conn, AS_OF, caller)
                    self.assertTrue(result["matched"], result)
                    scored = evaluate_single_item(question, result["generated_sql"], conn)
                    self.assertTrue(scored["passed"], scored)
                    if "rows" in result:
                        self.assertEqual(len(result["rows"]), len(question["expected_value"]))
                    self.assertIn("关系及基数", caller.call_args.args[1])

    def test_exists_rewrite_and_multihop_paths_are_auditable(self):
        for qid, relation in (("Q24", "enablesLoan"), ("Q25", "hasRepaymentPlan")):
            with self.subTest(qid=qid):
                sql, citation = ontology_obda.compile_obda_sql(PLANS[qid])
                self.assertRegex(sql, r"EXISTS \(SELECT 1 FROM")
                self.assertNotIn("JOIN", sql.split("EXISTS", 1)[0])
                self.assertEqual(citation["fanout_guard"], "rewritten_to_exists")
                self.assertEqual(citation["relationship_paths"][0]["relationships"], [relation])
        sql, citation = ontology_obda.compile_obda_sql(PLANS["Q28"])
        self.assertIn("COUNT(DISTINCT", sql)
        self.assertEqual(citation["relationship_paths"][0]["relationships"], ["scheduledForLoan", "loanApplicant"])
        sql, citation = ontology_obda.compile_obda_sql(plan(
            "User", measure("count"), exists_filters=[{"target_class": PAYMENT, "filters": [CURRENT_OVERDUE]}]
        ))
        self.assertEqual(citation["relationship_paths"][0]["relationships"], ["hasLoanApplication", "hasRepaymentPlan"])
        with closing(open_readonly_db()) as conn:
            distinct_users = conn.execute("""
                SELECT COUNT(DISTINCT loan_application.user_id)
                FROM loan_application JOIN repayment_plan USING (loan_apply_id)
                WHERE due_date < '2025-07-15' AND (paid_date IS NULL OR paid_date > '2025-07-15')
            """).fetchone()[0]
            self.assertEqual(conn.execute(sql).fetchone()[0], distinct_users)

    def test_snapshot_boundary_and_empty_ratio_are_exact(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.execute("CREATE TABLE repayment_plan(due_date TEXT, paid_date TEXT, repayment_status TEXT)")
            conn.executemany("INSERT INTO repayment_plan VALUES (?, ?, ?)", [
                ("2025-07-14", "2025-07-15", "paid"),
                ("2025-07-14", "2025-07-16", "paid"),
                ("2025-07-15", "2025-07-15", "paid"),
            ])
            sql, _ = ontology_obda.compile_obda_sql(PLANS["Q07"])
            self.assertEqual(conn.execute(sql).fetchone()[0], 0.5)
            sql, _ = ontology_obda.compile_obda_sql(PLANS["Q07"], "2025-07-14")
            self.assertIsNone(conn.execute(sql).fetchone()[0])
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.execute("CREATE TABLE credit_application(credit_status TEXT)")
            conn.executemany("INSERT INTO credit_application VALUES (?)",
                             [(status,) for status in ("approved", "rejected", "rejected", "pending")])
            sql, _ = ontology_obda.compile_obda_sql(plan(CREDIT, CREDIT_RATE))
            self.assertAlmostEqual(conn.execute(sql).fetchone()[0], 1 / 3)

    def test_unknown_sensitive_or_fanout_plan_fields_are_rejected(self):
        invalid_plans = [
            plan("Unknown", measure("count")),
            plan("User", measure("count_distinct", "phone_masked")),
            plan(LOAN, LOAN_SUM, group_by=["User.phone_masked"]),
            plan(LOAN, LOAN_SUM, filters=[condition("loan_status", "unknown")]),
            plan("User", measure("count"), group_by=["LoanApplication.loan_status"]),
            plan(CREDIT, measure("count"), filters=[condition("unknown", "approved")]),
            plan(CREDIT, measure("count"), exists_filters=[{"target_class": "User"}]),
            plan(CREDIT, measure("count"), group_by=[{}]),
            plan(CREDIT, measure("count"), as_of="2025-02-30"),
        ]
        for concept_plan in invalid_plans:
            with self.subTest(plan=concept_plan), self.assertRaises(ValueError):
                ontology_obda.compile_obda_sql(concept_plan)

    def test_questions_outside_l2_are_declined(self):
        caller = Mock(return_value=PLANS["Q01"])
        conn = Mock()
        for question in BENCHMARK["questions"]:
            if question["category"][:2] in ("C5", "C6", "C7"):
                with self.subTest(qid=question["id"]):
                    result = ontology_obda.resolve_with_ontology_obda(question["question"], conn, AS_OF, caller)
                    self.assertFalse(result["matched"], result)
                    self.assertTrue(result["reason"])
        caller.assert_not_called()
        conn.execute.assert_not_called()
        caller.return_value = {"can_answer_by_ontology": False, "reason": "缺少用户分层字段"}
        result = ontology_obda.resolve_with_ontology_obda("统计客户价值分层", conn, AS_OF, caller)
        self.assertEqual(result, {"matched": False, "reason": "缺少用户分层字段"})
        conn.execute.assert_not_called()

    def test_pipeline_routes_l1_then_l2_then_l0(self):
        question = QUESTIONS["Q24"]["question"]
        plugins = pipeline_engine.PluginConfig(metric_layer=True, ontology_obda=True)
        with patch.object(ontology_obda, "_call_ontology_llm", return_value=PLANS["Q24"]) as llm, \
                patch.object(pipeline_engine, "_run_l0") as fallback:
            result = pipeline_engine.run_query(question, plugins, AS_OF)
            self.assertEqual(result["route_layer"], pipeline_engine.L2)
            self.assertEqual([step["layer"] for step in result["trace"]], [pipeline_engine.L1, pipeline_engine.L2])
            self.assertEqual(result["trace"][-1]["fanout_guard"], "rewritten_to_exists")
            self.assertEqual(result["value"], QUESTIONS["Q24"]["expected_value"])
            fallback.assert_not_called()
            llm.reset_mock()
            with patch("plugins.metric_layer._call_metric_llm", return_value={
                "can_answer_by_metric": True, "metric_id": "credit_application_count",
                "start": "2025-01-01", "end": "2025-07-01",
            }):
                hit = pipeline_engine.run_query(QUESTIONS["Q01"]["question"], plugins, AS_OF)
            self.assertEqual(hit["route_layer"], pipeline_engine.L1)
            llm.assert_not_called()
        with patch.object(ontology_obda, "_call_ontology_llm", return_value={"can_answer_by_ontology": False}), \
                patch.object(pipeline_engine, "_run_l0", return_value={"status": "unanswered", "answer_text": "未回答"}):
            result = pipeline_engine.run_query("统计授信", pipeline_engine.PluginConfig(ontology_obda=True))
        self.assertEqual([step["layer"] for step in result["trace"]], [pipeline_engine.L2, pipeline_engine.L0])

    def test_ablation_cli_reports_l2_exclusively_and_in_combination(self):
        for plugins, l1_hits, l2_hits in (("ontology_obda", 2, 2), ("metric_layer,ontology_obda", 1, 1)):
            with self.subTest(plugins=plugins), tempfile.TemporaryDirectory() as tmp, \
                    patch.object(ontology_obda, "_call_ontology_llm",
                                 side_effect=lambda question, _: PLANS["Q01" if "总笔数" in question else "Q02"]), \
                    patch("plugins.metric_layer._call_metric_llm", side_effect=[
                        {"can_answer_by_metric": True, "metric_id": "credit_application_count",
                         "start": "2025-01-01", "end": "2025-07-01"}, {"can_answer_by_metric": False},
                    ]):
                output = Path(tmp) / "ablation.json"
                with patch.object(sys, "argv", ["run_ablation_eval.py", "--plugins", plugins,
                                                "--limit", "2", "--out", str(output)]), patch("builtins.print"):
                    self.assertEqual(run_ablation_eval.main(), 0)
                report = json.loads(output.read_text(encoding="utf-8"))
                self.assertEqual(report["overall_accuracy"], 1.0)
                self.assertEqual(report["l2_hit_count"], l2_hits)
                self.assertEqual(report["l2_hit_rate"], l2_hits / 2)
                expected_l1 = 0 if plugins == "ontology_obda" else l1_hits
                self.assertEqual(report["l1_hit_count"], expected_l1)
                self.assertEqual(report["l1_hit_rate"], expected_l1 / 2)


class TestPhase2Web(unittest.TestCase):
    def setUp(self):
        self.http = test_phase1_5_web_lab.TestPhase15WebLab()
        self.http.server = None

    def test_assets_expose_live_ontology_and_shacl(self):
        status, payload = self.http.request("GET", "/api/lab/assets")
        self.assertEqual(status, 200)
        self.assertEqual([slot["status"] for slot in payload["plugin_slots"]], ["ready"] * 5)
        ontology = payload["l2_ontology"]
        self.assertEqual(len(ontology["classes"]), 4)
        self.assertTrue(ontology["validation"]["shacl"]["conforms"])
        self.assertIn("owl:disjointWith", ontology["turtle_source"])
        self.assertIn("sh:PropertyShape", ontology["shapes_source"])

    def test_left_and_right_accept_independent_l2_configurations(self):
        with patch.object(ontology_obda, "_call_ontology_llm", return_value=PLANS["Q24"]), \
                patch.object(pipeline_engine, "_run_l0", return_value={"status": "unanswered", "answer_text": "未回答"}):
            status, data = self.http.request("POST", "/api/lab/compare", {
                "question": QUESTIONS["Q24"]["question"], "left_plugins": ["ontology_obda"],
                "right_plugins": {"metric_layer": True, "ontology_obda": False},
            })
            query_status, query_data = self.http.request("POST", "/api/lab/query", {
                "question": QUESTIONS["Q24"]["question"], "plugins": {"ontology_obda": True},
            })
        self.assertEqual(status, 200, data)
        self.assertEqual(data["left"]["route_layer"], pipeline_engine.L2)
        self.assertEqual(data["right"]["route_layer"], pipeline_engine.L0)
        self.assertEqual(query_status, 200, query_data)
        self.assertEqual(query_data["route_layer"], pipeline_engine.L2)
        status, _ = self.http.request("POST", "/api/lab/query", {"question": "测试", "plugins": ["unknown_plugin"]})
        self.assertEqual(status, 400)

    def test_overview_loads_optional_phase2_report_by_question(self):
        phase2 = app.EVAL_RUNS_DIR / "phase2_l1_l2_report.json"
        real_exists, real_load = Path.exists, app.load_json
        report = {"total": 1, "passed": 1, "overall_accuracy": 1.0, "by_category": {},
                  "l1_hit_rate": 0.0, "l2_hit_rate": 1.0,
                  "records": [{"id": "Q24", "passed": True, "route_layer": pipeline_engine.L2}]}
        with patch.object(Path, "exists", lambda path: path == phase2 or real_exists(path)), \
                patch.object(app, "load_json", side_effect=lambda path: report if path == phase2 else real_load(path)):
            status, data = self.http.request("GET", "/api/lab/eval-overview")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["reports"]["l2"]["l2_hit_rate"], 1.0)
        phase2_round = next(item for item in data["rounds"] if Path(item["report_file"]).name == phase2.name)
        self.assertEqual(phase2_round["l2_hit_rate"], 1.0)
        self.assertEqual(next(item for item in data["questions"] if item["id"] == "Q24")["l2"]["route_layer"],
                         pipeline_engine.L2)
        self.assertIsNone(next(item for item in data["questions"] if item["id"] == "Q23")["l2"])


if __name__ == "__main__":
    unittest.main()
