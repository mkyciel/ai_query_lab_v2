from __future__ import annotations

import io
import json
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import app
import llm_audit
import run_ablation_eval as evaluator
from baseline_text2sql import GLOBAL_CONTEXT_SOURCE
from pipeline_engine import L0, L1, L2, L3, L4, L5, L5_RETRY, PluginConfig, run_query
from plugins import hybrid_rag, metric_layer, ontology_obda


def items(step):
    return {entry["label"]: entry["value"] for entry in step["layer_context"]["items"]}


def model_body(content, tokens):
    return {"model": "测试模型", "usage": {"total_tokens": tokens},
            "choices": [{"message": {"content": content}}]}


class EvalTraceTests(unittest.TestCase):
    def check_steps(self, result, expected_layers):
        self.assertRegex(result["run_id"], r"^[0-9a-f]{12}$")
        steps = result["trace"]
        self.assertEqual([step["layer"] for step in steps], expected_layers)
        self.assertEqual([step["step_index"] for step in steps], list(range(1, len(steps) + 1)))
        for step in steps:
            self.assertTrue(step["stage_label"])
            self.assertTrue(step["summary"])
            self.assertIsInstance(step["matched"], bool)
            self.assertIn("reason", step)
            self.assertGreaterEqual(step["latency_ms"], 0)
            self.assertEqual(set(step["layer_context"]), {"title", "items", "injected_to_model", "generated_sql"})
            self.assertIsInstance(step["llm_calls"], list)
        return steps

    def check_call(self, step, system_prompt, user_prompt, raw_response, blocks, *, status="success"):
        call, = step["llm_calls"]
        self.assertTrue(call["call_id"])
        self.assertTrue(call["model"])
        self.assertEqual(call["caller_layer"], step["layer"])
        self.assertEqual(call["status"], status)
        self.assertGreaterEqual(call["latency_ms"], 0)
        self.assertEqual(call["system_prompt"], system_prompt)
        self.assertEqual(call["user_prompt"], user_prompt)
        self.assertEqual(call["raw_response"], raw_response)
        self.assertEqual(call["usage"], raw_response.get("usage") if isinstance(raw_response, dict) else None)
        sections = {(block["source"], block["name"]): block["char_count"] for block in call["injected_sections"]}
        for key in blocks:
            self.assertGreater(sections[key], 0)
        return call

    def test_guardrails_default_time_and_conflict(self):
        prompts = []

        def caller(user_prompt, system_prompt):
            prompts.append((system_prompt, user_prompt))
            return "SELECT 1"

        config = PluginConfig(guardrails=True)
        result = run_query("上个月平均授信额度是多少？", config, as_of="2026-05-10", llm_caller=caller)
        guard, fallback = self.check_steps(result, [L4, L0])
        self.assertEqual(guard["status"], "passed")
        self.assertTrue(items(guard)["是否命中默认口径"])
        self.assertEqual(items(guard)["指标口径"]["公式"], result["metric_resolution"]["calculation"])
        global_items = items(guard)[GLOBAL_CONTEXT_SOURCE]
        self.assertEqual(global_items["业务观测日（as_of）"], "2026-05-10")
        translated, = global_items["相对时间换算"]
        self.assertIn("2026-04-01 至 2026-04-30", translated)
        self.assertIn(translated, prompts[0][1])
        self.assertEqual(result["relative_time"]["as_of"], "2026-05-10")
        guidance = guard["layer_context"]["injected_to_model"]
        self.assertIn(guidance, prompts[0][1])
        call = self.check_call(fallback, *prompts[0], "SELECT 1", [
            (L4, "默认指标口径"), (GLOBAL_CONTEXT_SOURCE, "全局业务观测日"), (GLOBAL_CONTEXT_SOURCE, "相对时间换算"),
        ])
        sections = {(section["source"], section["name"]) for section in call["injected_sections"]}
        self.assertNotIn((L4, "相对时间换算"), sections)
        self.assertEqual((result["llm_call_count"], result["total_tokens"]), (1, None))

        result = run_query("首逾率是多少？", config, llm_caller=caller)
        guard, = self.check_steps(result, [L4])
        self.assertEqual(guard["status"], "clarified")
        self.assertEqual(items(guard)["指标冲突组"], result["clarification_details"]["conflict_group"])
        self.assertEqual(items(guard)["动态澄清选项"], result["clarification_options"])
        self.assertIsNone(guard["layer_context"]["injected_to_model"])
        self.assertEqual(result["llm_call_count"], 0)
        self.assertEqual(len(prompts), 1)

    def test_metric_layer_captures_candidate_and_compiled_formula(self):
        registry = {"version": "测试版", "enums": {}, "dimension_enums": {}, "metrics": [{
            "metric_id": "users", "name": "注册用户数", "aliases": [], "default_time_field": "register_time",
            "allowed_time_fields": {"register_time": "register_time"}, "allowed_dimensions": {},
            "base_where": [], "base_from": "dwd_user_info", "select_expr": "COUNT(*)", "answer_type": "scalar_number",
        }]}
        question = "上季度有多少注册用户？"
        reply = {"can_answer_by_metric": True, "metric_id": "users"}
        prompts = []

        def caller(user_prompt, system_prompt):
            prompts.append((system_prompt, user_prompt))
            return reply

        with patch.object(metric_layer, "load_registry", return_value=registry):
            result = run_query(question, PluginConfig(metric_layer=True), llm_caller=caller)
        step, = self.check_steps(result, [L1])
        self.assertEqual(step["status"], "matched")
        self.assertEqual(items(step)["候选指标摘要"], {"数量": 1, "代表指标": ["注册用户数"]})
        self.assertTrue(items(step)["路由是否命中"])
        self.assertEqual(items(step)["选中指标"]["口径公式"], "COUNT(*)")
        self.assertEqual(items(step)["选中指标"]["时间字段"], "register_time")
        self.assertEqual(step["layer_context"]["generated_sql"], result["generated_sql"])
        self.assertIn("2026-10-01 至 2026-12-31", prompts[0][1])
        self.check_call(step, *prompts[0], reply, [(L1, "候选指标"), (GLOBAL_CONTEXT_SOURCE, "相对时间换算")])

    def test_ontology_captures_intent_paths_masking_and_fanout_guard(self):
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
        content = json.dumps(plan)
        body = model_body(content, 24)
        prompts = []

        def caller(layer, question, system_prompt, user_prompt):
            self.assertEqual(layer, L2)
            prompts.append((system_prompt, user_prompt))
            return content, body

        with patch.object(ontology_obda, "load_ontology_context", return_value=context):
            result = run_query("提交过授信申请的用户有多少？", PluginConfig(ontology_obda=True), model_caller=caller)
        step, = self.check_steps(result, [L2])
        self.assertEqual(step["status"], "matched")
        self.assertEqual(items(step)["参与的本体类"], ["User", "Credit"])
        self.assertEqual(items(step)["已屏蔽敏感列数"], 1)
        self.assertEqual(items(step)["模型规划意图"]["度量"], plan["measures"])
        self.assertEqual(items(step)["外键与 SCD2 关系路径"][0]["relationships"], ["credits"])
        self.assertIn("EXISTS", items(step)["防扇出守卫"])
        self.assertIn("EXISTS", step["layer_context"]["generated_sql"])
        self.assertNotIn("phone_masked", prompts[0][0])
        self.check_call(step, *prompts[0], body, [(L2, "本体类与公开属性"), (L2, "关系及基数")])
        self.assertEqual((result["llm_call_count"], result["total_tokens"]), (1, 24))

    def test_rag_captures_top_chunks_and_both_modes(self):
        for mode, question, sql in (
            ("doc_only", "授信通过率的分母是什么？", None),
            ("hybrid_sql_doc", "注册用户有多少？授信通过率的分母是什么？", "SELECT COUNT(*) FROM dwd_user_info"),
        ):
            with self.subTest(mode=mode):
                prompts = []
                chunks = hybrid_rag.retrieve_chunks(question, top_k=3)
                reply = {"can_answer_by_rag": True, "mode": mode, "sql": sql,
                         "answer_text": "以手册规定的有效申请为准。", "cited_doc_ids": [chunks[0]["doc_id"]]}

                def caller(user_prompt, system_prompt):
                    prompts.append((system_prompt, user_prompt))
                    return reply

                result = run_query(question, PluginConfig(metric_layer=True, hybrid_rag=True), llm_caller=caller)
                skipped, step = self.check_steps(result, [L1, L3])
                self.assertEqual((skipped["status"], skipped["llm_calls"]), ("skipped", []))
                self.assertEqual((step["status"], step["mode"]), ("matched", mode))
                recalled = items(step)["混合检索排名前 3 的手册段落"]
                self.assertEqual([chunk["doc_id"] for chunk in recalled], [chunk["doc_id"] for chunk in chunks])
                self.assertEqual(recalled[0]["preview"], chunks[0]["content"][:240])
                self.assertEqual(recalled[0]["score"], chunks[0]["score"])
                self.assertEqual(step["layer_context"]["generated_sql"], sql)
                self.check_call(step, *prompts[0], reply, [(L3, "手册章节"), (L3, "脱敏表结构")])

    def test_l0_and_retry_keep_both_prompts_sql_and_token_counts(self):
        question = "去年注册用户数是多少？"
        first_sql = "SELECT COUNT(*) FROM missing_trace_table;"
        fixed_sql = "SELECT COUNT(*) FROM dwd_user_info;"
        prompts = {}
        replies = {L0: model_body(first_sql, 20), L5_RETRY: model_body(fixed_sql, 34)}

        def caller(caller_layer, question, system_prompt, user_prompt):
            prompts[caller_layer] = (system_prompt, user_prompt)
            body = replies[caller_layer]
            return body["choices"][0]["message"]["content"], body

        result = run_query(question, PluginConfig(agent_orchestrator=True), model_caller=caller)
        plan, first, retry = self.check_steps(result, [L5, L0, L5_RETRY])
        self.assertEqual(plan["status"], "planned")
        self.assertEqual(items(plan)["重试上限"], 1)
        self.assertEqual(first["status"], "error")
        self.assertIn("dwd_user_info", items(first)["脱敏 DDL"]["表清单"])
        self.assertEqual(items(first)["只读执行状态"], "执行失败")
        first_call = self.check_call(first, *prompts[L0], replies[L0], [(L0, "脱敏 DDL")])
        self.assertNotIn("phone_masked", first_call["system_prompt"])
        self.assertEqual(first_call["injected_sections"][0]["char_count"], items(first)["脱敏 DDL"]["字符数"])
        self.assertEqual(items(retry)["首次 SQL"], first_sql)
        self.assertEqual(items(retry)["修正 SQL"], fixed_sql)
        self.assertEqual(items(retry)["只读执行状态"], "执行成功")
        self.assertTrue(result["evidence_summary"]["是否触发重试"])
        self.assertIn("2026-01-01 至 2026-12-31", prompts[L5_RETRY][1])
        self.check_call(retry, *prompts[L5_RETRY], replies[L5_RETRY], [
            (L0, "首次执行反馈"), (L2, "本体枚举及同义词"), (GLOBAL_CONTEXT_SOURCE, "相对时间换算"),
        ])
        self.assertEqual((result["llm_call_count"], result["total_tokens"]), (2, 54))

    def test_audited_and_failed_mock_calls_are_captured_and_redacted(self):
        key = "synthetic-credential-for-trace"
        body = model_body(f"SELECT 1 /* {key} */", 0)
        config = {"base_url": "https://example.invalid", "model": "测试模型"}

        def response(*args, **kwargs):
            return io.BytesIO(json.dumps(body).encode())

        def run(index):
            question = f"合成问题 {index} {key}"
            with llm_audit.capture_llm_calls() as outer:
                result = run_query(question, PluginConfig(), model_caller=llm_audit.call_chat_completion_audited)
            return result, outer

        with patch.object(llm_audit, "load_config", return_value=config), \
                patch.object(llm_audit, "read_api_key_env", return_value=key), \
                patch.object(llm_audit.urllib.request, "urlopen", side_effect=response), \
                patch.object(llm_audit, "_append_record") as audit, ThreadPoolExecutor() as executor:
            results = list(executor.map(run, range(4)))
        self.assertEqual(audit.call_count, 4)
        self.assertEqual(len({outer[0]["call_id"] for _, outer in results}), 4)
        for index, (result, outer) in enumerate(results):
            self.assertEqual(result["trace"][0]["llm_calls"], outer)
            self.assertEqual((result["llm_call_count"], result["total_tokens"]), (1, 0))
            self.assertIn(f"合成问题 {index}", outer[0]["user_prompt"])
            self.assertNotIn(key, json.dumps(outer, ensure_ascii=False))

        def fail(user_prompt, system_prompt):
            raise RuntimeError(key)

        with patch.object(llm_audit, "read_api_key_env", return_value=key):
            result = run_query(f"合成问题 {key}", PluginConfig(), llm_caller=fail)
        call, = result["trace"][0]["llm_calls"]
        self.assertEqual((call["status"], call["raw_response"], result["llm_call_count"]), ("error", None, 1))
        self.assertNotIn(key, json.dumps(call, ensure_ascii=False))


class EvalVersionTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.runs = self.root / "runs"
        self.runs.mkdir()

    def write_json(self, path, data):
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def test_ablation_keeps_development_trace_and_blind_payload_stays_in_memory(self):
        sql = "SELECT 1 AS synthetic_standard_sql;"
        question = "上个月平均授信额度是多少？合成问句标记"
        benchmark = {"version": "2.0", "as_of": "2027-01-15", "categories": ["metrics"], "questions": [{
            "id": "dev-fixture", "question": question, "category": "metrics", "pitfall_tag": "synthetic",
            "expected_behavior": "answer", "expected_answer_type": "scalar_number", "expected_value": 1,
            "ground_truth_sql": sql,
        }, {
            "id": "clarify-fixture", "question": "首逾率是多少？", "category": "metrics", "pitfall_tag": "synthetic",
            "expected_behavior": "clarify",
        }]}
        dev_path = self.root / "dev_benchmark_v2.json"
        blind_path = self.root / "synthetic_blind.json"
        self.write_json(dev_path, benchmark)
        self.write_json(blind_path, {**benchmark, "blind_mode": True})
        config = {"base_url": "https://example.invalid", "model": "测试模型"}

        def response(*args, **kwargs):
            return io.BytesIO(json.dumps(model_body(sql, 12)).encode())

        plugins = PluginConfig(guardrails=True, agent_orchestrator=True)
        with patch.object(evaluator, "V2_DEV_BENCHMARK_PATH", dev_path), \
                patch.object(evaluator, "load_config", return_value=config), \
                patch.object(evaluator, "read_api_key_env", return_value="synthetic-key"), \
                patch.object(llm_audit, "load_config", return_value=config), \
                patch.object(llm_audit, "read_api_key_env", return_value="synthetic-key"), \
                patch.object(llm_audit.urllib.request, "urlopen", side_effect=response), \
                patch.object(llm_audit, "_append_record") as audit, redirect_stdout(io.StringIO()):
            dev = evaluator.run_ablation(plugins, benchmark_path=dev_path)
            self.assertEqual(audit.call_count, 1)
            blind_out = self.root / "blind_report.json"
            args = ["run_ablation_eval", "--benchmark", str(blind_path), "--out", str(blind_out),
                    "--plugins", "guardrails", "agent_orchestrator"]
            with patch.object(sys, "argv", args):
                self.assertEqual(evaluator.main(), 0)
            self.assertEqual(audit.call_count, 1)
        record, clarification = dev["records"]
        for field in ("run_id", "metric_resolution", "relative_time", "evidence_summary"):
            self.assertTrue(record[field])
        self.assertEqual((record["llm_call_count"], record["total_tokens"]), (1, 12))
        call, = record["trace"][-1]["llm_calls"]
        self.assertIn(question, call["user_prompt"])
        self.assertEqual(record["trace"][-1]["layer_context"]["generated_sql"], sql)
        self.assertTrue(clarification["clarification_options"])
        self.assertEqual(clarification["trace"][-1]["status"], "clarified")
        output = blind_out.read_text(encoding="utf-8")
        blind = json.loads(output)
        self.assertTrue(blind["blind_mode"])
        self.assertEqual(blind["total_tokens"], 12)
        self.assertNotIn(question, output)
        self.assertNotIn("首逾率是多少？", output)
        self.assertNotIn(sql, output)
        self.assertNotIn("trace", blind["records"][0])

    def test_overview_classifies_runs_reconstructs_questions_and_projects_blind_metrics(self):
        def overview():
            with patch.object(app, "EVAL_RUNS_DIR", self.runs), patch.object(app, "EVAL_DIR", self.root):
                return app.lab_eval_overview()

        # 使用归档题集和轮次，报告目录使用隔离的临时目录。
        seed = app.EVAL_DIR / "dev_benchmark_seed.json"
        (self.root / seed.name).write_bytes(seed.read_bytes())
        result = overview()
        v1, v2 = (result["versions"][version] for version in ("v1.0", "v2.0"))
        self.assertEqual(result["default_version"], "v1.0")
        self.assertEqual(result["dev_eval"], v1["dev_eval"])
        self.assertEqual(len(result["rounds"]), 6)
        self.assertFalse(v1["has_test_eval"])
        self.assertTrue(v2["has_test_eval"])
        self.assertEqual(v2["dev_eval"]["rounds"], [])
        self.assertIsNone(v2["dev_eval"]["benchmark"])

        hidden_question = "盲测合成原文"
        hidden_sql = "SELECT 42 AS private_reference"
        record = {"id": "dev-1", "question": "开发集合成原文", "category": "metrics", "trace": [{"step_index": 1}]}
        self.write_json(self.runs / "dev_v2_sample.json", {"records": [record], "overall_accuracy": 1.0})
        self.write_json(self.runs / "regular_report.json", {"benchmark_version": 2, "run_count": 2,
                        "runs": [{"records": [record]}, {"records": [record]}]})
        for filename, flags in (("test_sample.json", {}), ("v2_test_sample.json", {"benchmark_version": "2.0"}),
                                ("generic_report.json", {"blind_mode": True}),
                                ("v2_dev_external.json", {"dataset": "external_test"})):
            self.write_json(self.runs / filename, {**flags, "round_id": filename, "overall_accuracy": 0.8,
                            "question": hidden_question, "ground_truth_sql": hidden_sql,
                            "records": [{"question": hidden_question}], "internal_notes": hidden_sql,
                            "summary": {"by_category": {"metrics": {"score": 0.9, "records": [123],
                                                                    "question": hidden_question}}},
                            "runs": [{"run": 1, "total_tokens": 30, "ground_truth_sql": hidden_sql}]})
        result = overview()
        self.assertEqual(result["default_version"], "v2.0")
        v2 = result["versions"]["v2.0"]
        self.assertEqual(set(v2["dev_eval"]["reports"]), {"dev_v2_sample", "regular_report"})
        self.assertEqual([item["id"] for item in v2["dev_eval"]["questions"]], ["dev-1"])
        self.assertEqual(v2["dev_eval"]["questions"][0]["regular_report"], record)
        self.assertNotIn("dev_v2_sample", result["reports"])
        self.assertEqual(len(v2["test_eval"]["runs"]), 4)
        for run in v2["test_eval"]["runs"]:
            self.assertEqual(run["summary"]["by_category"], {"metrics": {"score": 0.9}})
            self.assertEqual(run["runs"], [{"run": 1, "total_tokens": 30}])
        payload = json.dumps(result, ensure_ascii=False)
        self.assertNotIn(hidden_question, payload)
        self.assertNotIn(hidden_sql, payload)

        benchmark = {"version": "2.0", "categories": ["metrics"],
                     "questions": [{"id": "dev-1", "question": "以登记题集为准"}]}
        self.write_json(self.root / "dev_benchmark_v2.json", benchmark)
        dev = overview()["versions"]["v2.0"]["dev_eval"]
        self.assertEqual(dev["benchmark"], benchmark)
        self.assertEqual(dev["questions"][0]["question"], "以登记题集为准")


if __name__ == "__main__":
    unittest.main()
