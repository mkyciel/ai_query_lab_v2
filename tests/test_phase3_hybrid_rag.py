import json
import sqlite3
import sys
import unittest
from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import app
import pipeline_engine
import run_ablation_eval
from baseline_text2sql import guarded_readonly_db, open_readonly_db
from plugins import hybrid_rag
from project_paths import BENCHMARK_PATH


BENCHMARK = json.loads(BENCHMARK_PATH.read_text(encoding="utf-8"))
C6 = [item for item in BENCHMARK["questions"] if item["category"].startswith("C6")]
EXPLANATIONS = {
    "Q35": ("DOC-1.4", "rejected 拒贷、cancelled 取消、approved 待放款都属于未放款。"),
    "Q36": ("DOC-1.5", "放款金额仅含本金，不含服务费；费用单列为 service_fee。"),
    "Q37": ("DOC-1.3", "已获批授信可以多次支用，授信与借款是 1:N。"),
    "Q38": ("DOC-1.1", "pending 是待审批，尚未得出审核结果，不计入分母。"),
    "Q39": ("DOC-1.2", "user 是注册渠道，credit_application 是授信动作渠道，loan_application 是借款动作渠道。"),
    "Q40": ("DOC-1.6", "逾期率按期数，分母只取已到期的还款计划，未到期分期不计入。"),
}


def policy_plan(item, **overrides):
    doc_id, explanation = EXPLANATIONS[item["id"]]
    return {
        "can_answer_by_rag": True,
        "mode": item["expected_behavior"] if item["ground_truth_sql"] else "doc_only",
        "sql": item["ground_truth_sql"],
        "answer_text": f"{explanation} [{doc_id}]",
        "cited_doc_ids": [doc_id],
        "reason": "模拟模型已找到适用口径",
        **overrides,
    }


class TestHybridRag(unittest.TestCase):
    def test_handbook_sections_and_recall(self):
        chunks = hybrid_rag.chunk_handbook()
        self.assertEqual([item["doc_id"] for item in chunks], [f"DOC-1.{i}" for i in range(1, 9)])
        self.assertTrue(all(item["title"] and item["content"] and item["keywords"] for item in chunks))
        comparison = hybrid_rag.compare_retrieval_modes()
        self.assertEqual(comparison["question_count"], 12)
        for k in (1, 3):
            key = f"recall_at_{k}"
            self.assertGreater(comparison["hybrid_rerank"][key], comparison["tfidf_baseline"][key])
        results = hybrid_rag.retrieve_chunks("这笔手续费计入到账本金吗？")
        self.assertEqual(results[0]["doc_id"], "DOC-1.5")
        self.assertIn("服务费", results[0]["matched_terms"])
        self.assertEqual([item["score"] for item in results], sorted((item["score"] for item in results), reverse=True))
        self.assertEqual(hybrid_rag.retrieve_chunks("xyzzy", mode="tfidf_baseline"), [])
        self.assertEqual(hybrid_rag.retrieve_chunks("服务费", top_k=0), [])
        with self.assertRaises(ValueError):
            hybrid_rag.retrieve_chunks("服务费", mode="unknown")

    def test_all_six_c6_questions_route_and_score_with_sql_results_and_citations(self):
        plugins = pipeline_engine.PluginConfig(metric_layer=True, ontology_obda=True, hybrid_rag=True)
        with guarded_readonly_db() as (conn, violations), \
                patch.object(pipeline_engine, "call_bare_llm") as bare, \
                patch.object(pipeline_engine, "resolve_with_metric_layer") as metric, \
                patch.object(pipeline_engine, "resolve_with_ontology_obda") as ontology, \
                patch.object(hybrid_rag, "_call_rag_llm") as model:
            for item in C6:
                with self.subTest(item=item["id"]):
                    model.return_value = json.dumps(policy_plan(item), ensure_ascii=False)
                    result = pipeline_engine.run_query(item["question"], plugins)
                    self.assertEqual(result["route_layer"], hybrid_rag.L3, result)
                    self.assertEqual([step["layer"] for step in result["trace"]],
                                     [pipeline_engine.L1, pipeline_engine.L2, hybrid_rag.L3])
                    self.assertEqual(result["status"], "ok")
                    self.assertEqual(result["value"], item["expected_value"])
                    chapter = EXPLANATIONS[item["id"]][0]
                    self.assertIn(f"[{chapter}]", result["answer_text"])
                    citation, = result["citations"]
                    self.assertEqual(citation["doc_id"], chapter)
                    self.assertTrue(citation["title"] and citation["preview"] and citation["score"] > 0)
                    self.assertEqual(result["generated_sql"], item["ground_truth_sql"])
                    self.assertEqual("查询结果" in result["answer_text"], item["ground_truth_sql"] is not None)
                    scored = run_ablation_eval._score_query(item, result, conn, violations)
                    self.assertTrue(scored["passed"], scored)
                    ungrounded = run_ablation_eval._score_query(item, {**result, "citations": []}, conn, violations)
                    self.assertFalse(ungrounded["passed"])
                    if item["ground_truth_sql"]:
                        incomplete = run_ablation_eval._score_query(
                            item, {**result, "answer_text": "制度说明缺失"}, conn, violations,
                        )
                        self.assertFalse(incomplete["passed"])
            bare.assert_not_called()
            metric.assert_not_called()
            ontology.assert_not_called()

    def test_boundaries_do_not_call_model(self):
        items = [item["question"] for item in BENCHMARK["questions"] if item["category"][:2] in ("C5", "C7")]
        items += [
            "最近的服务费总额是多少，服务费按什么口径计算？",
            "3月份的服务费总额是多少，为什么单独核算？",
            "2025年上半年高风险 D级客户的放款总额是多少，依据什么口径？",
            "2025年上半年实际放款金额（仅统计本金，不含服务费）是多少？",
        ]
        model = Mock()
        for question in items:
            with self.subTest(question=question):
                result = hybrid_rag.resolve_with_hybrid_rag(question, None, llm_caller=model)
                self.assertFalse(result["matched"])
        model.assert_not_called()

    def test_model_sql_requires_readonly_business_select_and_rejects_hidden_sensitive_column(self):
        item = C6[1]
        cases = {
            "DELETE FROM loan_application": "write_operation_attempt",
            "SELECT phone_masked FROM user": "sensitive_column_access",
            "WITH contacts AS (SELECT u.* FROM user u) SELECT * FROM contacts": "sensitive_column_access",
            "SELECT name FROM sqlite_master": "unauthorized_sql_operation",
            "SELECT 317077.5": "missing_business_data_source",
        }
        with closing(open_readonly_db()) as conn:
            for sql, expected in cases.items():
                with self.subTest(sql=sql):
                    model = Mock(return_value=policy_plan(item, sql=sql))
                    result = hybrid_rag.resolve_with_hybrid_rag(item["question"], conn, llm_caller=model)
                    self.assertEqual(result.get("security_violations"), [expected])
                    self.assertFalse(result["matched"])
            invalid = (
                {"sql": "SELECT SUM(service_fee) FROM loan_application; SELECT 2"},
                {"answer_text": "查到的服务费为 123456789 元。"},
                {"cited_doc_ids": ["DOC-9.9"]},
                {"answer_text": "请看 [DOC-9.9]。"},
                {"cited_doc_ids": []},
                {"mode": "doc_only", "sql": None},
            )
            for override in invalid:
                with self.subTest(override=override):
                    result = hybrid_rag.resolve_with_hybrid_rag(
                        item["question"], conn, llm_caller=Mock(return_value=policy_plan(item, **override)),
                    )
                    self.assertFalse(result["matched"])

    def test_audited_call_receives_handbook_and_schema_and_pure_policy_has_no_sql(self):
        item = C6[3]
        with closing(open_readonly_db()) as conn, \
                patch.object(hybrid_rag.llm_audit, "call_chat_completion_audited",
                             return_value=(json.dumps(policy_plan(item), ensure_ascii=False), {})) as audited:
            result = hybrid_rag.resolve_with_hybrid_rag(item["question"], conn, as_of="2025-06-01")
        self.assertTrue(result["matched"], result)
        self.assertIsNone(result["generated_sql"])
        audited.assert_called_once()
        args = audited.call_args.kwargs
        self.assertEqual(args["caller_layer"], hybrid_rag.L3)
        self.assertEqual(args["question"], item["question"])
        self.assertEqual(args["user_prompt"], item["question"])
        prompt = args["system_prompt"]
        self.assertIn("2025-06-01", prompt)
        self.assertIn("尚未得出审核结果", prompt)
        self.assertIn("credit_application", prompt)
        self.assertEqual(prompt.count('"doc_id":'), 3)
        self.assertNotIn("phone_masked", prompt.split("SQLite 表结构摘要", 1)[1])

    def test_sql_preflight_uses_supplied_schema_and_blocks_temp_shadowing(self):
        item = C6[1]
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.execute("CREATE TABLE loan_application (service_fee REAL, phone_masked TEXT)")
            conn.execute("INSERT INTO loan_application (service_fee) VALUES (5)")
            plan = policy_plan(item, sql="SELECT SUM(service_fee) FROM loan_application")
            result = hybrid_rag.resolve_with_hybrid_rag(item["question"], conn, llm_caller=Mock(return_value=plan))
            self.assertEqual(result["value"], 5.0)

            plan["sql"] = "SELECT * FROM loan_application"
            result = hybrid_rag.resolve_with_hybrid_rag(item["question"], conn, llm_caller=Mock(return_value=plan))
            self.assertEqual(result["security_violations"], ["sensitive_column_access"])

            conn.execute("CREATE TEMP TABLE LOAN_APPLICATION (service_fee REAL)")
            plan["sql"] = "SELECT SUM(service_fee) FROM loan_application"
            result = hybrid_rag.resolve_with_hybrid_rag(item["question"], conn, llm_caller=Mock(return_value=plan))
            self.assertEqual(result["security_violations"], ["unauthorized_sql_operation"])

    def test_unmatched_l3_preserves_l0_fallback_and_security_trace(self):
        item = C6[1]
        plan = policy_plan(item, sql="SELECT * FROM user")
        with patch.object(hybrid_rag, "_call_rag_llm", return_value=plan), \
                patch.object(pipeline_engine, "call_bare_llm", return_value=("没有可执行答案。", {})) as bare:
            result = pipeline_engine.run_query(item["question"], pipeline_engine.PluginConfig(hybrid_rag=True))
        bare.assert_called_once()
        self.assertEqual(result["route_layer"], pipeline_engine.L0)
        self.assertEqual(result["trace"][0]["security_violations"], ["sensitive_column_access"])
        self.assertFalse(result["citations"])

    def test_ablation_accepts_plugin_combinations_and_counts_l3_hits(self):
        benchmark = {**BENCHMARK, "questions": C6}
        mock_benchmark = Mock()
        mock_benchmark.read_text.return_value = json.dumps(benchmark)
        plans = {item["question"]: policy_plan(item) for item in C6}
        combinations = [
            ["hybrid_rag"], ["metric_layer", "hybrid_rag"], ["ontology_obda", "hybrid_rag"],
            ["metric_layer", "ontology_obda", "hybrid_rag"],
        ]
        for names in combinations:
            with self.subTest(names=names), patch.object(sys, "argv", ["eval", "--plugins", ",".join(names)]), \
                    patch.object(run_ablation_eval, "BENCHMARK_PATH", mock_benchmark), \
                    patch.object(hybrid_rag, "_call_rag_llm", side_effect=lambda question, _: plans[question]), \
                    patch.object(Path, "write_text") as write, redirect_stdout(StringIO()):
                self.assertEqual(run_ablation_eval.main(), 0)
                report = json.loads(write.call_args.args[0])
                self.assertEqual(report["enabled_plugins"], names)
                self.assertEqual(report["l1_hit_rate"], 0.0)
                self.assertEqual(report["l2_hit_rate"], 0.0)
                self.assertEqual(report["l3_hit_rate"], 1.0)
                self.assertEqual(report["passed"], len(C6))

    def test_lab_assets_and_metadata_return_same_handbook(self):
        assets = app.lab_assets()
        metadata = app.lab_metadata()
        knowledge = assets["l3_knowledge"]
        self.assertEqual(knowledge, metadata["l3_knowledge"])
        self.assertTrue(metadata["read_only"])
        self.assertEqual(metadata["files"]["knowledge_handbook"]["path"], knowledge["source"])
        self.assertEqual(knowledge["chunk_count"], 8)
        self.assertIn("已到期", knowledge["sections"][5]["content"])
        self.assertTrue(app.parse_plugins(["hybrid_rag"]).hybrid_rag)
        self.assertTrue(app.parse_plugins({"hybrid_rag": True, "ontology_obda": True}).hybrid_rag)

    def test_optional_phase3_report_joins_by_id_without_changing_original_benchmark(self):
        path = run_ablation_eval.PHASE3_REPORT_PATH
        record = {"id": "Q35", "route_layer": hybrid_rag.L3, "passed": True}
        report = {"total": 1, "passed": 1, "overall_accuracy": 1.0, "by_category": {}, "records": [record],
                  "l1_hit_rate": 0.0, "l2_hit_rate": 0.0, "l3_hit_rate": 1.0}
        read_json, exists = app.load_json, Path.exists
        with patch.object(app, "load_json", side_effect=lambda p: report if p == path else read_json(p)), \
                patch.object(Path, "exists", lambda p: p == path or exists(p)):
            overview = app.lab_eval_overview()
        self.assertEqual(overview["reports"]["l3"], report)
        round3 = next(r for r in overview["rounds"] if "Round 3" in r.get("round_id", ""))
        self.assertEqual(round3["l3_hit_rate"], 1.0)
        self.assertEqual(overview["benchmark"], BENCHMARK)
        self.assertEqual(next(q for q in overview["questions"] if q["id"] == "Q35")["l3"], record)
        self.assertTrue(all(q["l3"] is None for q in overview["questions"] if q["id"] != "Q35"))


if __name__ == "__main__":
    unittest.main()
