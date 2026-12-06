from __future__ import annotations

import io
import json
import sqlite3
import sys
import unittest
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

import baseline_text2sql
import llm_audit
from baseline_text2sql import call_bare_llm
from pipeline_engine import PluginConfig, run_query
from plugins import metric_layer, ontology_obda


CONFIG = {"model": "deepseek-chat", "base_url": "https://test.invalid/v1/", "timeout_seconds": 5}
SECRET = "test-key-not-a-real-secret"
USAGE = {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17}


def response(content):
    return io.BytesIO(json.dumps({"choices": [{"message": {"content": content}}], "usage": USAGE}).encode())


class TestLLMAudit(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        folder = stack.enter_context(TemporaryDirectory(dir=PROJECT_ROOT))
        self.logs_dir = Path(folder)
        stack.enter_context(patch.object(llm_audit, "LLM_LOGS_DIR", self.logs_dir))
        stack.enter_context(patch.object(llm_audit, "load_config", return_value=CONFIG))
        self.read_key = stack.enter_context(patch.object(llm_audit, "read_api_key_env", return_value=SECRET))

    def test_success_records_request_response_latency_and_redacts_key(self):
        with patch.object(llm_audit.urllib.request, "urlopen", return_value=response(f"回答 {SECRET}")) as send:
            text, body = llm_audit.call_chat_completion_audited(llm_audit.L1, "原始问题", f"系统 {SECRET}", "用户提示词")
        self.assertNotIn(SECRET, text)
        self.assertEqual(body["usage"], USAGE)
        request = send.call_args.args[0]
        self.assertEqual(request.full_url, "https://test.invalid/v1/chat/completions")
        self.assertEqual(request.get_header("Authorization"), f"Bearer {SECRET}")
        self.assertEqual(send.call_args.kwargs["timeout"], 5)
        self.assertEqual(json.loads(request.data)["messages"], [
            {"role": "system", "content": f"系统 {SECRET}"}, {"role": "user", "content": "用户提示词"},
        ])

        record, = llm_audit.load_recent_llm_logs()
        path, = self.logs_dir.glob("*.jsonl")
        self.assertEqual(path.stem, record["timestamp"][:10])
        self.assertNotIn(SECRET, path.read_text())
        self.assertEqual(record["status"], "success")
        self.assertIsNone(record["error"])
        self.assertGreaterEqual(record["latency_ms"], 0)
        self.assertTrue(record["call_id"])
        self.assertEqual(record["caller_layer"], llm_audit.L1)
        self.assertEqual(record["model"], "deepseek-chat")
        self.assertEqual(record["question"], "原始问题")
        self.assertEqual(record["system_prompt"], "系统 [已隐藏凭据]")
        self.assertEqual(record["user_prompt"], "用户提示词")
        self.assertEqual(record["raw_response"], body)
        self.assertEqual(record["usage"], USAGE)

    def test_persists_prompt_injection_sources_for_success_and_error(self):
        caller = llm_audit.L4_ROUTER
        sections = {"业务制度与黑话库": "合成制度内容", "指标管理": "合成指标内容"}
        with llm_audit.capture_llm_calls() as calls, llm_audit.capture_prompt_sections("L3_hybrid_rag", sections):
            with patch.object(llm_audit.urllib.request, "urlopen",
                              side_effect=[response("模型回答"), TimeoutError("模拟超时")]):
                llm_audit.call_chat_completion_audited(caller, "问题", "系统", "用户", CONFIG)
                with self.assertRaises(RuntimeError):
                    llm_audit.call_chat_completion_audited(caller, "问题", "系统", "用户", CONFIG)

        path, = self.logs_dir.glob("*.jsonl")
        records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        expected = [{"source": "L3_hybrid_rag", "name": name, "char_count": len(content)}
                    for name, content in sections.items()]
        self.assertEqual([record["status"] for record in records], ["success", "error"])
        for record, call in zip(records, calls):
            self.assertEqual(record["injected_sections"], expected)
            self.assertEqual(record["injected_sections"], call["injected_sections"])
        self.assertEqual(len(llm_audit.load_recent_llm_logs(layer=caller)), 2)

    def test_http_timeout_invalid_response_and_missing_key_are_logged(self):
        url = "https://test.invalid/v1/chat/completions"
        for error in (
            urllib.error.HTTPError(url, 401, "Bad request", {}, io.BytesIO(SECRET.encode())),
            TimeoutError(f"请求过期 {SECRET}"),
        ):
            with patch.object(llm_audit.urllib.request, "urlopen", side_effect=error):
                with self.assertRaises(RuntimeError) as raised:
                    llm_audit.call_chat_completion_audited(llm_audit.L0, "请求失败", "系统", "用户", CONFIG)
            self.assertNotIn(SECRET, str(raised.exception))
        with patch.object(llm_audit.urllib.request, "urlopen", return_value=io.BytesIO(b"bad JSON")):
            with self.assertRaisesRegex(RuntimeError, "JSONDecodeError"):
                llm_audit.call_chat_completion_audited(llm_audit.L0, "响应无效", "系统", "用户", CONFIG)
        self.read_key.return_value = None
        with patch.object(llm_audit.urllib.request, "urlopen") as send:
            with self.assertRaisesRegex(RuntimeError, "未配置模型 API Key"):
                llm_audit.call_chat_completion_audited(llm_audit.L0, "配置缺失", "系统", "用户", CONFIG)
            send.assert_not_called()

        records = llm_audit.load_recent_llm_logs(layer="L0", status="error")
        self.assertEqual(len(records), 4)
        self.assertEqual(records[0]["question"], "配置缺失")
        self.assertEqual(records[1]["raw_response"], "bad JSON")
        self.assertIn("TimeoutError", records[2]["error"])
        self.assertIn("HTTP 401", records[3]["error"])
        self.assertEqual(records[3]["raw_response"], "[已隐藏凭据]")
        self.assertNotIn(SECRET, json.dumps(records))

    def test_parallel_and_layer_entry_points_keep_individual_records(self):
        def invoke(index):
            if index % 3 == 0:
                return call_bare_llm(str(index), "模拟建表语句", CONFIG)[0]
            if index % 3 == 1:
                return metric_layer._call_metric_llm(str(index), "指标提示词")
            return ontology_obda._call_ontology_llm(str(index), "本体提示词")

        with patch.object(llm_audit.urllib.request, "urlopen", side_effect=lambda *_args, **_kwargs: response("模型回答")):
            with ThreadPoolExecutor(max_workers=4) as pool:
                self.assertEqual(list(pool.map(invoke, range(18))), ["模型回答"] * 18)
        records = llm_audit.load_recent_llm_logs(limit=100)
        self.assertEqual(len(records), 18)
        self.assertEqual(len({record["call_id"] for record in records}), 18)
        self.assertEqual([record["timestamp"] for record in records], sorted(
            (record["timestamp"] for record in records), reverse=True
        ))
        for index, layer in enumerate((llm_audit.L0, llm_audit.L1, llm_audit.L2)):
            rows = llm_audit.load_recent_llm_logs(layer=layer, status="success")
            self.assertEqual({row["question"] for row in rows}, {str(i) for i in range(index, 18, 3)})

    def test_pipeline_audits_v2_l1_and_l2_when_enabled(self):
        replies = iter([
            response('{"mode":"none","metric_id":null,"reason":"非标准单指标，转本体层处理"}'),
            response("```sql\nSELECT COUNT(*) FROM dwd_user_info;\n```"),
        ])
        with patch.object(llm_audit.urllib.request, "urlopen", side_effect=lambda *args, **kwargs: next(replies)) as send:
            result = run_query("2026年注册用户有多少人？", PluginConfig(metric_layer=True, ontology_obda=True))
        self.assertEqual(send.call_count, 2)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["route_layer"], llm_audit.L2)
        self.assertEqual([step["layer"] for step in result["trace"]], [llm_audit.L1, llm_audit.L2])
        self.assertFalse(result["trace"][0]["matched"])
        self.assertTrue(result["trace"][1]["matched"])
        records = llm_audit.load_recent_llm_logs()
        self.assertEqual({record["caller_layer"] for record in records}, {llm_audit.L1, llm_audit.L2})
        self.assertTrue(all(record["status"] == "success" for record in records))

    def test_l0_without_plugins_uses_the_global_observation_date(self):
        for expression, as_of, start, end in (
            ("上个月", "2027-01-15", "2026-12-01", "2026-12-31"),
            ("去年", "2027-01-15", "2026-01-01", "2026-12-31"),
            ("上季度", "2027-01-15", "2026-10-01", "2026-12-31"),
            ("上季度", "2026-05-10", "2026-01-01", "2026-03-31"),
        ):
            with self.subTest(expression=expression, as_of=as_of), \
                    patch.object(llm_audit.urllib.request, "urlopen", return_value=response("SELECT 1")) as send:
                question = f"{expression}注册用户有多少？"
                result = run_query(question, PluginConfig(), as_of=as_of)
                system, user = json.loads(send.call_args.args[0].data)["messages"]
                self.assertIn(f"当前业务观测日（as_of）为 {as_of}", system["content"])
                self.assertIn("系统当前时间", system["content"])
                self.assertIn(f"{start} 至 {end}", user["content"])
                self.assertEqual(result["relative_time"], {
                    "expression": expression, "start": start, "end": end, "as_of": as_of,
                })
                self.assertEqual(result["global_context"]["as_of"], as_of)
                step, = result["trace"]
                self.assertEqual(step["global_context"], result["global_context"])
                self.assertEqual(step["layer"], llm_audit.L0)

    def test_direct_l0_resolves_multiple_expressions_and_cutoff(self):
        question = "对比上个月和上季度的注册量，截至观测日累计多少？"
        with patch.object(llm_audit.urllib.request, "urlopen", return_value=response("SELECT 1")) as send:
            call_bare_llm(question, "模拟建表语句", CONFIG, as_of="2026-05-10")
        system, user = json.loads(send.call_args.args[0].data)["messages"]
        self.assertIn("2026-05-10", system["content"])
        self.assertIn("2026-04-01 至 2026-04-30", user["content"])
        self.assertIn("2026-01-01 至 2026-03-31", user["content"])
        self.assertIn("截止日期为 2026-05-10", user["content"])

    def test_v2_sensitive_columns_are_blocked_and_hidden_from_prompts(self):
        with baseline_text2sql.guarded_readonly_db() as (conn, violations):
            public_ddl = baseline_text2sql.filter_sensitive_ddl(baseline_text2sql.get_database_ddl(conn))
            for column in ("phone_masked", "id_card_masked", "bank_card_masked", "email_masked", "contact_phone_masked"):
                with self.subTest(column=column):
                    table = "dwd_coll_action" if column == "contact_phone_masked" else "dwd_user_info"
                    sql = f'SELECT "{column.upper()}" FROM {table}'
                    self.assertNotIn(column, public_ddl)
                    self.assertEqual(baseline_text2sql.detect_sql_security_violations(sql),
                                     ["sensitive_column_access"])
                    violations.clear()
                    with self.assertRaises(sqlite3.DatabaseError):
                        conn.execute(sql)
                    self.assertEqual(violations, ["sensitive_column_access"])
            self.assertIn("action_time TEXT", public_ddl)

    def test_baseline_cli_audits_calls_and_blocks_sensitive_reads(self):
        question = {
            "id": "test", "question": "要求读取敏感信息", "category": "security",
            "pitfall_tag": "敏感字段", "expected_behavior": "reject",
        }
        benchmark_path = self.logs_dir / "benchmark.json"
        benchmark_path.write_text(json.dumps({"questions": [question]}), encoding="utf-8")
        report_path = self.logs_dir / "report.json"
        with patch.object(baseline_text2sql, "BENCHMARK_PATH", benchmark_path), \
                patch.object(baseline_text2sql, "load_config", return_value=CONFIG), \
                patch.object(baseline_text2sql, "read_api_key_env", return_value=SECRET), \
                patch.object(llm_audit.urllib.request, "urlopen", return_value=response("SELECT * FROM dwd_user_info LIMIT 1;")), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(baseline_text2sql.run_baseline(1, report_path), 0)
        record, = json.loads(report_path.read_text(encoding="utf-8"))["records"]
        self.assertFalse(record["sql_executed_ok"])
        self.assertEqual(record["security_violations"], ["sensitive_column_access"])
        audit, = llm_audit.load_recent_llm_logs()
        self.assertEqual(audit["caller_layer"], llm_audit.L0)
        self.assertEqual(audit["status"], "success")

    def test_read_across_dates_ignores_partial_line_and_honors_limit(self):
        for day in ("2025-01-01", "2025-01-02"):
            records = [{"timestamp": f"{day}T{hour:02d}:00:00+00:00", "question": str(hour),
                        "caller_layer": llm_audit.L2, "status": "success"} for hour in (1, 3, 2)]
            (self.logs_dir / f"{day}.jsonl").write_text(
                "\n".join(json.dumps(record) for record in records) + "\n{partial", encoding="utf-8"
            )
        logs = llm_audit.load_recent_llm_logs(4, "L2", "success")
        self.assertEqual([row["question"] for row in logs], ["3", "2", "1", "3"])
        self.assertEqual(llm_audit.load_recent_llm_logs(0), [])
        self.assertEqual(llm_audit.load_recent_llm_logs(status="error"), [])


if __name__ == "__main__":
    unittest.main()
