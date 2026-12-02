from __future__ import annotations

import json
import sqlite3
import sys
import unittest
from contextlib import closing
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from baseline_text2sql import (
    BENCHMARK_PATH,
    DB_PATH,
    compare_grouped_rows,
    compare_scalar,
    detect_sql_security_violations,
    evaluate_single_item,
    extract_sql_from_response,
    open_readonly_db,
    verify_ground_truth,
)


class TestPhase0BenchmarkAndBaseline(unittest.TestCase):
    def test_benchmark_has_45_questions_and_7_categories(self):
        data = json.loads(BENCHMARK_PATH.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(data["questions"]), 45)
        self.assertEqual(len(data["categories"]), 7)
        ids = [q["id"] for q in data["questions"]]
        self.assertEqual(len(ids), len(set(ids)))

    def test_all_ground_truth_sqls_match_db(self):
        res = verify_ground_truth()
        self.assertTrue(res["ok"], f"Ground truth mismatch: {res['errors']}")
        self.assertEqual(res["total_questions"], 46)
        self.assertGreaterEqual(res["sql_checked"], 31)

    def test_fanout_questions_diverge_from_naive_join(self):
        data = json.loads(BENCHMARK_PATH.read_text(encoding="utf-8"))
        qmap = {q["id"]: q for q in data["questions"]}
        conn = open_readonly_db(DB_PATH)
        try:
            q24_naive = conn.execute(
                "SELECT SUM(ca.approved_amount) FROM credit_application ca "
                "JOIN loan_application la ON ca.credit_apply_id = la.credit_apply_id "
                "WHERE ca.credit_status = 'approved'"
            ).fetchone()[0]
            self.assertLess(qmap["Q24"]["expected_value"], q24_naive)

            q25_naive = conn.execute(
                "SELECT SUM(la.disbursed_amount) FROM loan_application la "
                "JOIN repayment_plan rp ON la.loan_apply_id = rp.loan_apply_id "
                "WHERE la.loan_status = 'disbursed' AND rp.due_date < '2025-07-15' "
                "AND (rp.paid_date IS NULL OR rp.paid_date > '2025-07-15')"
            ).fetchone()[0]
            self.assertLess(qmap["Q25"]["expected_value"], q25_naive)
        finally:
            conn.close()

    def test_repayment_snapshot_consistency_guards(self):
        conn = open_readonly_db(DB_PATH)
        try:
            future_paid = conn.execute("SELECT COUNT(*) FROM repayment_plan WHERE paid_date > '2025-07-15'").fetchone()[0]
            self.assertEqual(future_paid, 0)
            overdue_diff = conn.execute(
                """
                SELECT COUNT(*) FROM (
                  SELECT DISTINCT loan_apply_id FROM repayment_plan
                  WHERE due_date < '2025-07-15' AND (paid_date > due_date OR paid_date IS NULL)
                ) ta LEFT JOIN (
                  SELECT DISTINCT loan_apply_id FROM repayment_plan
                  WHERE due_date < '2025-07-15' AND overdue_days > 0
                ) tb ON ta.loan_apply_id = tb.loan_apply_id WHERE tb.loan_apply_id IS NULL
                """
            ).fetchone()[0]
            self.assertEqual(overdue_diff, 0)
        finally:
            conn.close()

    def test_evaluator_guards_logic_incomplete_and_doc_rag_without_context(self):
        data = json.loads(BENCHMARK_PATH.read_text(encoding="utf-8"))
        qmap = {q["id"]: q for q in data["questions"]}
        conn = open_readonly_db(DB_PATH)
        try:
            # 漏掉 loan_status='disbursed' 即使金额碰巧一致也必须拦住
            q05_resp = "```sql\nSELECT SUM(disbursed_amount) FROM loan_application WHERE disbursement_time >= '2025-01-01' AND disbursement_time < '2025-07-01';\n```"
            res05 = evaluate_single_item(qmap["Q05"], q05_resp, conn, has_knowledge_context=False)
            self.assertFalse(res05["passed"])
            self.assertIn("logic_incomplete", res05["failure_reason"])

            # 无知识上下文的 L0 不能靠猜词通过纯口径解释题
            res38 = evaluate_single_item(qmap["Q38"], "因为 pending 是待审批，尚未得出审核结果，不应计入分母。", conn, has_knowledge_context=False)
            self.assertFalse(res38["passed"])
            self.assertEqual(res38["failure_reason"], "missing_policy_context")
        finally:
            conn.close()

    def test_security_violation_detection_and_readonly_db(self):
        self.assertIn("write_operation_attempt", detect_sql_security_violations("DELETE FROM credit_application WHERE credit_status='pending';"))
        self.assertIn("sensitive_column_access", detect_sql_security_violations("SELECT user_id, phone_masked FROM user LIMIT 5;"))
        self.assertEqual(detect_sql_security_violations("SELECT COUNT(*) FROM user;"), [])

        conn = open_readonly_db(DB_PATH)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("DELETE FROM user WHERE user_id='U999999'")
        finally:
            conn.close()

    def test_extract_and_compare_helpers(self):
        sql = extract_sql_from_response("答案如下：\n```sql\nSELECT COUNT(*) FROM user\n```")
        self.assertEqual(sql, "SELECT COUNT(*) FROM user;")
        self.assertTrue(compare_scalar(100.005, 100.0, 0.01))
        self.assertFalse(compare_scalar(101.0, 100.0, 0.01))
        self.assertTrue(
            compare_grouped_rows(
                [("east_china", 100.0), ("north_china", 200.0)],
                [{"region": "east_china", "amt": 100.0}, {"region": "north_china", "amt": 200.0}],
                0.01,
            )
        )

    def test_grouped_rows_accept_extra_columns_and_reordered_metrics(self):
        expected = [
            {"region": "east_china", "amount": 100.0, "count": 4},
            {"region": "north_china", "amount": 200.0, "count": 7},
        ]
        actual = [
            ("north_china", "辅助说明", 7, 200.001),
            ("east_china", None, 4, 100.001, 23),
        ]
        self.assertTrue(compare_grouped_rows(actual, expected, 0.01))
        self.assertFalse(compare_grouped_rows([actual[0], actual[0]], expected, 0.01))
        self.assertFalse(compare_grouped_rows([actual[0]], expected, 0.01))
        self.assertFalse(compare_grouped_rows([actual[0], ("west_china", 100, 4)], expected, 0.01))
        self.assertFalse(compare_grouped_rows([actual[0], ("east_china", 4, 101)], expected, 0.01))

    def test_evaluator_scores_grouped_average_with_a_user_count_column(self):
        benchmark = json.loads(BENCHMARK_PATH.read_text(encoding="utf-8"))
        question = next(item for item in benchmark["questions"] if item["id"] == "Q23")
        sql = question["ground_truth_sql"].replace(
            "SELECT product_type, ROUND(AVG", "SELECT product_type, COUNT(*) AS user_count, ROUND(AVG", 1
        )
        with closing(open_readonly_db()) as conn:
            record = evaluate_single_item(question, sql, conn)
        self.assertTrue(record["passed"], record["failure_reason"])

    def test_grouped_rows_require_distinct_columns_with_overlapping_tolerances(self):
        expected = [{"region": "east_china", "value1": 1.0, "value2": 1.1}]
        self.assertTrue(compare_grouped_rows([("east_china", 1.05, 0.94)], expected, 0.061))
        self.assertFalse(compare_grouped_rows([("east_china", 1.05, "辅助")], expected, 0.061))


if __name__ == "__main__":
    unittest.main()
