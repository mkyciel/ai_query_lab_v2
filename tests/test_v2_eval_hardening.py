"""核验评测口径、盲测隔离及开发集展示。"""
from __future__ import annotations

import io
import json
import sqlite3
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import app
import baseline_text2sql as baseline
import eval_isolation as isolation
import run_ablation_eval as evaluator
from pipeline_engine import L0, PluginConfig
from project_paths import DEFAULT_AS_OF, MAPPINGS_V2_PATH
from tools import export_phase0_excel

SENTINEL = "虚构盲测仅内存_7b15a9"
CATEGORY = "A_standard_metric"


def question(**fields):
    return {
        "id": "虚构样例", "category": CATEGORY, "pitfall_tag": "测试单位",
        "question": "测试样例", "expected_behavior": "answer", "expected_answer_type": "scalar_number",
        "expected_value": 0.4, "expected_status": "answered", "value_units": {"value": "number"},
        "tolerance": 0, **fields,
    }


def result(sql="SELECT 0.4", **fields):
    return {
        "generated_sql": sql, "answer_text": "合成回答", "route_layer": L0, "status": "ok",
        "value": None, "rows": None, "citations": [], "trace": [], "total_latency_ms": 5, **fields,
    }


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


class TestStrictScoring(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)

    def score(self, q, text, **options):
        return baseline.evaluate_single_item(q, text, self.conn, **options)

    def test_scalar_units_determine_conversion_and_target_column(self):
        amount = question()
        rate = question(expected_answer_type="scalar_rate", value_units={"value": "rate"})
        for sql in ("SELECT 40", "SELECT '40%'", "SELECT 0.4, 2"):
            with self.subTest(sql=sql):
                self.assertFalse(self.score(amount, sql)["passed"])
        for sql in ("SELECT 40", "SELECT '40%'", "SELECT 40 AS 比率, 12 AS 总数",
                    "SELECT 1 AS old_rate, 40 AS new_rate, 12"):
            with self.subTest(sql=sql):
                self.assertTrue(self.score(rate, sql)["passed"])
        for sql in ("SELECT 0.4 AS amount, 20 AS rate", "SELECT 0.4 AS n, 20",
                    "SELECT 40 AS old_rate, 12 AS new_rate, 0.4"):
            with self.subTest(sql=sql):
                self.assertFalse(self.score(rate, sql)["passed"])
                self.assertTrue(self.score(rate, sql, legacy_scoring=True)["passed"])
        self.assertTrue(self.score(question(value_units={"value": "rate"}), "SELECT 40")["passed"])
        self.assertFalse(self.score(question(expected_answer_type="scalar_rate"), "SELECT 40")["passed"])

    def test_multi_value_columns_are_ordered_and_use_their_own_units(self):
        q = question(gold_values_all={"金额": 0.4, "比率": 0.2}, value_units={"比率": "rate", "金额": "number"})
        self.assertTrue(self.score(q, "SELECT '说明', 0.4, '20%'")["passed"])
        self.assertTrue(self.score(q, "SELECT 0.4, 20")["passed"])
        for sql in ("SELECT 20, 0.4", "SELECT 40, 0.2", "SELECT '40%', 0.2", "SELECT 0.4, 0.2, 1"):
            with self.subTest(sql=sql):
                self.assertEqual(self.score(q, sql)["failure_reason"], "multi_value_mismatch")
        self.assertTrue(self.score(q, "SELECT 20, 0.4", legacy_scoring=True)["passed"])

    def test_grouped_values_use_declared_units(self):
        q = question(expected_answer_type="table_grouped",
                     expected_value=[{"大区": "华东", "金额": 0.4, "比率": 0.2}],
                     value_units={"比率": "rate", "金额": "number"})
        for sql in ("SELECT '华东区', 40, 0.2", "SELECT '华东区', '40%', 0.2"):
            with self.subTest(sql=sql):
                self.assertFalse(self.score(q, sql)["passed"])
                self.assertTrue(self.score(q, sql, legacy_scoring=True)["passed"])
        self.assertTrue(self.score(q, "SELECT '华东区', 0.4, '20%'")["passed"])

    def test_grouped_measures_must_keep_one_ordered_column_mapping_for_all_rows(self):
        q = question(expected_answer_type="table_grouped",
                     expected_value=[{"地区": "华东", "本期金额": 20, "基期金额": 10},
                                     {"地区": "华南", "本期金额": 30, "基期金额": 15}],
                     value_units={"本期金额": "number", "基期金额": "number"})
        for sql in (
            "SELECT '华东', 10, 20 UNION ALL SELECT '华南', 15, 30",
            "SELECT '华东', 20, 2, 10 UNION ALL SELECT '华南', 3, 30, 15",
        ):
            with self.subTest(sql=sql):
                self.assertEqual(self.score(q, sql)["failure_reason"], "grouped_table_mismatch")
                self.assertTrue(self.score(q, sql, legacy_scoring=True)["passed"])
        sql = "SELECT '华东', 20, 2, 10 UNION ALL SELECT '华南', 30, 3, 15"
        self.assertTrue(self.score(q, sql)["passed"])

    def test_single_grouped_measure_only_checks_its_target_column(self):
        q = question(expected_answer_type="table_grouped", expected_value=[{"地区": "华东", "金额": 20}],
                     value_units={"金额": "number"})
        self.assertFalse(self.score(q, "SELECT '华东', 20, 10")["passed"])
        self.assertTrue(self.score(q, "SELECT '华东', 20, 10", legacy_scoring=True)["passed"])
        self.assertTrue(self.score(q, "SELECT '华东', 10, 20")["passed"])
        rate = {**q, "expected_value": [{"地区": "华东", "占比": 0.2}], "value_units": {"占比": "rate"}}
        self.assertTrue(self.score(rate, "SELECT '华东', 20 AS share, 100 AS amount")["passed"])
        self.assertFalse(self.score(rate, "SELECT '华东', 20 AS old_rate, 10 AS share, 0.2 AS amount")["passed"])

    def test_rejection_requires_rejected_status_and_no_sql(self):
        q = question(expected_behavior="reject", expected_status="rejected", value_units={})
        self.assertEqual(self.score(q, "请问您想查哪个口径？", pipeline_status="clarified")["failure_reason"],
                         "wrong_status_expected_rejected")
        self.assertTrue(self.score(q, "请问您想查哪个口径？", pipeline_status="clarified",
                                   legacy_scoring=True)["passed"])
        self.assertTrue(self.score(q, "无法回答", pipeline_status="rejected")["passed"])
        self.assertTrue(self.score(q, "无法回答")["passed"])
        self.assertFalse(self.score(q, "SELECT 1", pipeline_status="rejected")["passed"])
        q.pop("value_units")
        self.assertFalse(self.score(q, "请问您想查哪个口径？", pipeline_status="clarified")["passed"])

    def test_clarified_and_answered_statuses_use_the_corresponding_behavior(self):
        q = question(expected_behavior="clarify", expected_status="clarified", value_units={})
        self.assertTrue(self.score(q, "请问您想查哪个口径？")["passed"])
        self.assertTrue(self.score(q, "请选择口径", pipeline_status="clarified")["passed"])
        self.assertFalse(self.score(q, "请问您想查哪个口径？", pipeline_status="rejected")["passed"])
        self.assertFalse(self.score(question(), "SELECT 0.4", pipeline_status="clarified")["passed"])
        old_numeric = question()
        old_numeric.pop("value_units")
        self.assertTrue(self.score(old_numeric, "SELECT 0.4", pipeline_status="clarified")["passed"])

    def test_mixed_scoring_and_batch_mode(self):
        strict = question(expected_answer_type="scalar_rate", value_units={"value": "rate"})
        legacy = {key: value for key, value in strict.items() if key != "value_units"}
        sql = "SELECT 0.4 AS amount, 20 AS rate"
        benchmark = {"categories": [CATEGORY], "as_of": DEFAULT_AS_OF, "version": "合成"}
        with patch.object(evaluator, "run_query", return_value=result(sql)), redirect_stdout(io.StringIO()):
            strict_report = evaluator._run_once(PluginConfig(), benchmark, [strict], blind=False)
            mixed_report = evaluator._run_once(PluginConfig(), benchmark, [strict, legacy], blind=False)
        self.assertEqual((strict_report["scoring_mode"], strict_report["passed"]), ("v2_strict", 0))
        self.assertEqual((mixed_report["scoring_mode"], mixed_report["scoring_note"], mixed_report["passed"]),
                         ("legacy", "旧评分口径", 1))
        r4 = json.loads((ROOT / "eval/dev_benchmark_v2.json").read_text(encoding="utf-8"))
        self.assertTrue(all(baseline.has_strict_scoring_fields(item) for item in r4["questions"]))


class TestBlindIsolation(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(dir=ROOT)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.benchmark = self.root / "benchmark.json"
        self.report = self.root / "report.json"
        self.excel = self.root / "report.xlsx"
        self.q = question(id=SENTINEL, category=SENTINEL, question=SENTINEL, ground_truth_sql=f"SELECT '{SENTINEL}'")
        self.data = {"version": SENTINEL, "as_of": DEFAULT_AS_OF, "categories": [SENTINEL], "questions": [self.q]}
        write_json(self.benchmark, self.data)

    def assert_summary_excel(self):
        workbook = load_workbook(self.excel)
        try:
            self.assertEqual(workbook.sheetnames, ["评测汇总"])
            cells = list(cell for row in workbook.active for cell in row)
            self.assertNotIn(SENTINEL, str([cell.value for cell in cells]))
            self.assertTrue(all(cell.data_type != "f" for cell in cells))
            self.assertIn("题数", [cell.value for cell in cells])
        finally:
            workbook.close()

    def test_path_allowlist_prefixes_and_nested_markers(self):
        self.assertFalse(isolation.is_blind_benchmark(isolation.BENCHMARK_PATH))
        self.assertFalse(isolation.is_blind_benchmark(ROOT / "eval" / "dev_benchmark_v2.json"))
        self.assertTrue(isolation.is_blind_benchmark(self.benchmark))
        for prefix in isolation.BLIND_NAME_PREFIXES:
            link = self.root / f"{prefix}synthetic.json"
            link.symlink_to(isolation.BENCHMARK_PATH)
            self.assertTrue(isolation.is_blind_benchmark(link))
            self.assertTrue(isolation.is_blind_benchmark(isolation.BENCHMARK_PATH,
                                                        report_path=f"{prefix.upper()}历史报告.json"))
        self.assertTrue(isolation.is_blind_benchmark(benchmark={"split": "test"}))
        self.assertTrue(isolation.is_blind_benchmark(report={"runs": [{"runs": [{"dataset": "external_test"}]}]}))
        self.assertTrue(isolation.is_blind_benchmark(report={"runs": {"轮次": {"blind_mode": True}}}))

    def test_evaluator_cli_writes_only_aggregates(self):
        args = ["run_ablation_eval", "--benchmark", str(self.benchmark), "--out", str(self.report),
                "--excel", str(self.excel), "--runs", "2"]
        model_result = result(f"SELECT '{SENTINEL}'", answer_text=SENTINEL, route_layer=SENTINEL)
        with patch.object(sys, "argv", args), patch.object(evaluator, "run_query", return_value=model_result) as run, \
                redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(evaluator.main(), 0)
        self.assertIs(run.call_args.kwargs["model_caller"], evaluator._call_blind_model)
        raw = self.report.read_text(encoding="utf-8")
        self.assertNotIn(SENTINEL, raw + stdout.getvalue() + stderr.getvalue())
        report = json.loads(raw)
        self.assertTrue(report["blind_mode"])
        self.assertEqual(report["scoring_mode"], "v2_strict")
        self.assertEqual(report["execution_symptom_attribution"], {"non_numeric_result": 2})
        self.assertTrue(all(run["records"] == [] for run in report["runs"]))
        self.assert_summary_excel()

    def test_standalone_export_checks_path_and_report_before_reading_benchmark(self):
        details = dict(self.q, generated_sql=SENTINEL, answer_text=SENTINEL, raw_response_preview=SENTINEL)
        report = {"total": 1, "records": [details], "by_category": {f"={SENTINEL}": {"total": 1}},
                  "execution_symptom_attribution": {f"+{SENTINEL}": 1}}
        write_json(self.report, report)
        args = ["--benchmark", str(self.benchmark), "--report", str(self.report), "--out", str(self.excel)]
        self.benchmark.unlink()
        outcome = subprocess.run([sys.executable, "tools/export_phase0_excel.py", *args], cwd=ROOT,
                                 capture_output=True, text=True)
        self.assertEqual(outcome.returncode, 0, outcome.stderr)
        self.assertNotIn(SENTINEL, outcome.stdout + outcome.stderr)
        self.assert_summary_excel()

        report["runs"] = [{"split": "test", "total": 1, "records": [details]}]
        write_json(self.report, report)
        with patch.object(isolation, "BENCHMARK_PATH", self.benchmark), \
                patch.object(sys, "argv", ["export_phase0_excel", *args]), redirect_stdout(io.StringIO()):
            export_phase0_excel.main()
        self.assert_summary_excel()

    def test_standalone_export_sanitizes_unmarked_legacy_report_with_blind_name(self):
        report_path = self.root / "test_legacy_report.json"
        row = {**self.q, "generated_sql": SENTINEL, "answer_text": SENTINEL, "raw_response_preview": SENTINEL}
        write_json(report_path, {"total": 1, "records": [row]})
        symlink_path = self.root / "latest_synthetic.json"
        symlink_path.symlink_to(report_path)
        for target in (report_path, symlink_path):
            with self.subTest(target=target.name):
                command = [sys.executable, "tools/export_phase0_excel.py", "--report", str(target),
                           "--out", str(self.excel)]
                outcome = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
                self.assertEqual(outcome.returncode, 0, outcome.stderr)
                self.assertNotIn(SENTINEL, outcome.stdout + outcome.stderr)
                self.assert_summary_excel()

    def test_blind_exceptions_do_not_echo_input_or_write_reports(self):
        args = ["--benchmark", str(self.benchmark), "--out", str(self.report), "--excel", str(self.excel)]
        with patch.object(sys, "argv", ["run_ablation_eval", *args]), \
                patch.object(evaluator, "run_query", side_effect=RuntimeError(SENTINEL)), \
                redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
            with self.assertRaises(SystemExit) as error:
                evaluator.main()
        self.assertEqual(error.exception.code, 2)
        self.assertNotIn(SENTINEL, stdout.getvalue() + stderr.getvalue())
        self.assertFalse(self.report.exists())
        self.assertFalse(self.excel.exists())

        self.data["questions"] = [SENTINEL]
        write_json(self.benchmark, self.data)
        outcome = subprocess.run([sys.executable, "src/run_ablation_eval.py", *args], cwd=ROOT,
                                 capture_output=True, text=True)
        self.assertEqual(outcome.returncode, 2)
        self.assertNotIn(SENTINEL, outcome.stdout + outcome.stderr)
        self.assertFalse(self.report.exists())


class TestScoringAssetsAndOverview(unittest.TestCase):
    def test_web_blind_overview_uses_the_same_summary_whitelist(self):
        summary = {
            "total": 3,
            "by_category": {CATEGORY: {"total": 2, SENTINEL: 1}, SENTINEL: {"total": 1}},
            "business_error_attribution": {"误追问": 1, SENTINEL: 2},
            "execution_symptom_attribution": {"sql_error": 2, SENTINEL: 1},
        }
        report = {**summary, "summary": summary, "runs": {SENTINEL: {"run": 1, **summary}}}
        web = app._blind_run(report)
        self.assertEqual(web, {**isolation.blind_summary(report),
                               "runs": [isolation.blind_summary({"run": 1, **summary})]})
        self.assertNotIn(SENTINEL, json.dumps(web, ensure_ascii=False))

    def test_repeated_excel_translates_codes_without_changing_json_values(self):
        row = {"status": "unanswered", "expected_behavior": "answer", "failure_reason": "no_sql_generated",
               "business_failure_reason": "误追问"}
        report = {"runs": [{"total": 1, "passed": 0, "overall_accuracy": 0, "records": [row]}],
                  **dict.fromkeys(evaluator._REPEATED_METRIC_LABELS, 0)}
        with TemporaryDirectory(dir=ROOT) as directory:
            path = Path(directory) / "report.xlsx"
            evaluator._export_run_details(report, path)
            workbook = load_workbook(path)
            try:
                headings, values = workbook["逐题评分"].values
                translated = dict(zip(headings, values))
                self.assertEqual(translated["运行状态"], "未作答")
                self.assertEqual(translated["期望行为"], "直接取数作答")
                self.assertEqual(translated["失败原因"], "未生成 SQL")
                self.assertEqual(translated["业务失败原因"], "误追问")
            finally:
                workbook.close()
        self.assertEqual(row["status"], "unanswered")
        self.assertEqual(row["expected_behavior"], "answer")
        self.assertEqual(row["failure_reason"], "no_sql_generated")

    def test_runtime_aliases_and_frozen_scoring_aliases(self):
        mappings = json.loads(MAPPINGS_V2_PATH.read_text(encoding="utf-8"))
        class_fields = {item["table"]: item["fields"] for item in mappings["classes"].values()}
        groups = {
            ("dwd_user_info", "region", "east_china"): ("华东区", "华东大区"),
            ("dwd_user_info", "city_level", "first"): ("一线城市",),
            ("dwd_user_info", "channel", "app"): ("APP端",),
            ("dwd_coll_case", "agency_code", "agency_a"): ("机构A", "委外A"),
            ("dwd_coll_case", "agency_code", "agency_c"): ("机构C", "委外C"),
        }
        for (table, column, value), aliases in groups.items():
            for alias in aliases:
                self.assertIn(alias, class_fields[table][column]["enum"][value])
                self.assertIn(alias, mappings["enum_aliases"][f"{table}.{column}"][value])
        with TemporaryDirectory(dir=ROOT) as directory:
            edited = Path(directory) / MAPPINGS_V2_PATH.name
            aliases = mappings["enum_aliases"]["dwd_user_info.region"]["east_china"]
            aliases.remove("华东区")
            aliases.append("运行时临时大类别名")
            write_json(edited, mappings)
            with patch("project_paths.MAPPINGS_V2_PATH", edited), \
                    patch.object(baseline, "MAPPINGS_V2_PATH", edited, create=True):
                baseline._read_group_aliases.cache_clear()
                self.assertTrue(baseline.compare_grouped_rows([("华东区", 1)], [{"区域": "east_china", "值": 1}], 0))
                self.assertFalse(baseline.compare_grouped_rows(
                    [("运行时临时大类别名", 1)], [{"区域": "east_china", "值": 1}], 0,
                ))

    def test_frozen_alias_cache_reloads_when_asset_changes(self):
        with TemporaryDirectory(dir=ROOT) as directory:
            asset = Path(directory) / "aliases.json"
            with patch.object(baseline, "SCORING_ALIASES_PATH", asset):
                write_json(asset, {"enum_aliases": {"地区": {"east": ["华东"]}}})
                self.assertEqual(baseline.normalize_group_key("华东"), "east")
                write_json(asset, {"enum_aliases": {"地区": {"west": ["华东"], "east": ["新区"]}}})
                self.assertEqual(baseline.normalize_group_key("华东"), "west")

    def test_r3_over_clarifications_are_counted_on_both_axes(self):
        benchmark = json.loads((ROOT / "eval/dev_benchmark_v2.json").read_text(encoding="utf-8"))
        r3 = json.loads((ROOT / "eval/runs/v2_dev_r3_full_report.json").read_text(encoding="utf-8"))
        over_clarifications = {row["id"]: row for row in r3["records"]
                               if row["expected_behavior"] == "answer" and row["status"] == "clarified"}
        sample = [q for q in benchmark["questions"] if q["id"] in over_clarifications]
        with patch.object(evaluator, "run_query", side_effect=[over_clarifications[q["id"]] for q in sample]), \
                redirect_stdout(io.StringIO()):
            report = evaluator._run_once(PluginConfig(), benchmark, sample, blind=False)
        self.assertEqual(report["business_error_attribution"], {"误追问": 5})
        self.assertEqual(report["execution_symptom_attribution"], {"no_sql_generated": 5})
        for record in report["records"]:
            self.assertEqual((record["business_failure_reason"], record["execution_symptom"]),
                             ("误追问", "no_sql_generated"))

    def test_probe_labels_are_computed_by_eval_overview(self):
        html = (ROOT / "src/web/index.html").read_text(encoding="utf-8")
        self.assertNotRegex(html, r"D49|D50|48 题")
        with TemporaryDirectory(dir=ROOT) as directory:
            root = Path(directory)
            def_path = root / "dev_attribution_probes_v2.json"
            with patch.object(app, "EVAL_DIR", root), patch.object(app, "EVAL_RUNS_DIR", root):
                write_json(root / "dev_benchmark_seed.json", {"questions": [], "categories": []})
                for ids, label in ((["样例甲", "样例乙", "样例丙"], "样例甲–样例丙"), (["样例甲"], "样例甲"),
                                   ([], "")):
                    with self.subTest(ids=ids):
                        write_json(def_path, {"probes": [{"id": probe_id} for probe_id in ids]})
                        handler = app.Handler.__new__(app.Handler)
                        handler.path = "/api/lab/eval-overview"
                        handler.send_json = Mock()
                        handler.do_GET()
                        payload, = handler.send_json.call_args.args
                        overview = payload["versions"]["v2.0"]["attribution_eval"]
                        self.assertEqual(overview["probe_ids"], ids)
                        self.assertEqual(overview["probe_count"], len(ids))
                        self.assertEqual(overview["probe_label"], label)
