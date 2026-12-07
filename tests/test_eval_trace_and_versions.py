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
from baseline_text2sql import GLOBAL_CONTEXT_SOURCE, SENSITIVE_COLUMNS, guarded_readonly_db
from pipeline_engine import L0, L1, L2, L3, L4, L4_ROUTER, L5, L5_RETRY, PluginConfig, run_query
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
            context_fields = {"title", "items", "injected_to_model", "generated_sql"}
            if step["layer"] == L3 and "混合检索排名前 5 的资料" in items(step):
                context_fields.add("retrieved_chunks")
            self.assertEqual(set(step["layer_context"]), context_fields)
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
        router, guard, fallback = self.check_steps(result, [L4_ROUTER, L4, L0])
        self.assertEqual(items(router)["判定方式"], "本地兜底")
        self.assertEqual(guard["status"], "passed")
        self.assertTrue(items(guard)["是否命中默认口径"])
        self.assertEqual(items(guard)["指标口径"]["公式"], result["metric_resolution"]["calculation"])
        global_items = items(router)[GLOBAL_CONTEXT_SOURCE]
        self.assertEqual(global_items["业务观测日（as_of）"], "2026-05-10")
        translated, = global_items["相对时间换算"]
        self.assertIn("2026-04-01 至 2026-04-30", translated)
        self.assertIn(translated, prompts[-1][1])
        self.assertEqual(result["relative_time"]["as_of"], "2026-05-10")
        guidance = guard["layer_context"]["injected_to_model"]
        self.assertIn(guidance, prompts[-1][1])
        call = self.check_call(fallback, *prompts[-1], "SELECT 1", [
            (L4, "默认指标口径"), (GLOBAL_CONTEXT_SOURCE, "全局业务观测日"), (GLOBAL_CONTEXT_SOURCE, "相对时间换算"),
        ])
        sections = {(section["source"], section["name"]) for section in call["injected_sections"]}
        self.assertNotIn((L4, "相对时间换算"), sections)
        self.assertEqual((result["llm_call_count"], result["total_tokens"]), (2, None))

        result = run_query("首逾率是多少？", config, llm_caller=caller)
        _, guard = self.check_steps(result, [L4_ROUTER, L4])
        self.assertEqual(guard["status"], "clarified")
        self.assertEqual(items(guard)["指标冲突组"], result["clarification_details"]["conflict_group"])
        self.assertEqual(items(guard)["动态澄清选项"], result["clarification_options"])
        self.assertIsNone(guard["layer_context"]["injected_to_model"])
        self.assertEqual(result["llm_call_count"], 1)
        self.assertEqual(len(prompts), 3)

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

    def test_l1_guidance_flows_to_l2_and_l0(self):
        question = "2026年每个月的放款本金环比变化怎么样？"
        l1_reply = json.dumps({
            "mode": "guidance_only", "metric_id": "loan_suc_amt",
            "related_metric_ids": ["loan_suc_amt"], "reason": "含月度环比窗口计算，交下游结合口径生成 SQL",
        }, ensure_ascii=False)
        sql = "SELECT COUNT(*) FROM dwd_loan_application WHERE loan_status = 'disbursed'"

        # 1) L1 -> L2 联动：L2 系统提示词应收到 L1 下传的 loan_suc_amt 口径
        l2_prompts = []

        def caller_l1_l2(layer, _q, system_prompt, user_prompt):
            if layer == L1:
                return l1_reply, model_body(l1_reply, 12)
            l2_prompts.append((system_prompt, user_prompt))
            return f"```sql\n{sql}\n```", model_body(sql, 18)

        res_l2 = run_query(question, PluginConfig(metric_layer=True, ontology_obda=True), model_caller=caller_l1_l2)
        s_l1, s_l2 = self.check_steps(res_l2, [L1, L2])
        self.assertEqual(res_l2["route_layer"], L2)
        self.assertFalse(s_l1["matched"])
        self.assertTrue(s_l2["matched"])
        self.assertIn("loan_suc_amt", l2_prompts[0][0])
        self.assertIn("ontology_context", s_l2)

        # 2) L1 -> L0 回退（未开 L2 时）：L0 用户提示词应收到 L1 口径提示并记录注入来源
        l0_prompts = []

        def caller_l1_l0(layer, _q, system_prompt, user_prompt):
            if layer == L1:
                return l1_reply, model_body(l1_reply, 10)
            l0_prompts.append((system_prompt, user_prompt))
            return f"```sql\n{sql}\n```", model_body(sql, 15)

        res_l0 = run_query(question, PluginConfig(metric_layer=True), model_caller=caller_l1_l0)
        s1, s0 = self.check_steps(res_l0, [L1, L0])
        self.assertEqual(res_l0["route_layer"], L0)
        self.assertIn("loan_suc_amt", l0_prompts[0][1])
        self.assertIn("disbursed_amount", l0_prompts[0][1])
        sources = {(sec["source"], sec["name"]) for sec in s0["llm_calls"][0]["injected_sections"]}
        self.assertIn((L1, "L1 指标口径提示"), sources)

    def test_rag_captures_top_chunks_and_both_modes(self):
        question = "查 PTP 履约笔数，并解释部分履约怎么计入口径。"
        count_sql = ("SELECT COUNT(*) FROM dwd_coll_ptp "
                     "WHERE promise_due_date <= '2027-01-15' AND ptp_status = 'kept'")
        grouped_sql = ("SELECT ptp_status, COUNT(*) AS 笔数 FROM dwd_coll_ptp "
                       "GROUP BY ptp_status ORDER BY ptp_status")
        failed_sql = "SELECT COUNT(*) FROM missing_trace_table"
        classification = {"safety_action": "allow", "query_intent": "hybrid_data_policy", "reason": "已识别复合题。"}
        chunks = hybrid_rag.retrieve_chunks(question)
        explanation = "2026 年四季度为 10-12 月，观测日倒推七天是 2027-01-08，部分履约需单独判断。"
        reply = {"can_answer_by_rag": True, "mode": "doc_only", "sql": None, "answer_text": explanation,
                 "cited_doc_ids": [chunk["doc_id"] for chunk in chunks]}
        with guarded_readonly_db() as (conn, _):
            expected_count = conn.execute(count_sql).fetchone()[0]
            expected_rows = [{"ptp_status": status, "笔数": count} for status, count in conn.execute(grouped_sql)]

        for data_layer, data_steps, data_value, data_rows in (
            (L1, [L1], expected_count, None),
            (L2, [L1, L2], None, expected_rows),
            (L0, [L1, L2, L0, L5_RETRY], expected_count, None),
        ):
            with self.subTest(data_layer=data_layer):
                prompts = {}

                def caller(layer, _question, system_prompt, user_prompt):
                    prompts[layer] = (system_prompt, user_prompt)
                    return {
                        L4_ROUTER: classification,
                        L1: {"mode": "compile" if data_layer == L1 else "guidance_only",
                             "metric_id": "coll_ptp_kept_cnt"},
                        L2: {"sql": grouped_sql} if data_layer == L2 else {"matched": False},
                        L0: failed_sql,
                        L5_RETRY: count_sql,
                        L3: reply,
                    }[layer]

                plugins = PluginConfig(metric_layer=True, ontology_obda=True, hybrid_rag=True,
                                       agent_orchestrator=data_layer == L0)
                with patch.object(hybrid_rag, "get_database_ddl",
                                  side_effect=AssertionError("制度分支访问了数仓")):
                    result = run_query(question, plugins, model_caller=caller)
                expected_steps = [L4_ROUTER, *data_steps, L3]
                if data_layer == L0:
                    expected_steps.insert(0, L5)
                *_, data_step, policy = self.check_steps(result, expected_steps)
                self.assertEqual(list(prompts), [L4_ROUTER, *data_steps, L3])
                self.assertEqual((result["route_layer"], result["status"]), (data_layer, "ok"))
                self.assertEqual((result["value"], result["rows"]), (data_value, data_rows))
                self.assertEqual(result["generated_sql"], data_step["layer_context"]["generated_sql"])
                self.assertEqual((policy["status"], policy["mode"]), ("matched", "doc_only"))
                self.assertEqual(result["llm_call_count"], len(prompts))
                for step in result["trace"]:
                    if step["layer"] in data_steps:
                        self.assertIn("只处理原问题中的数据查询", prompts[step["layer"]][0])
                        self.assertIn("复合题查数范围",
                                      [block["name"] for block in step["llm_calls"][0]["injected_sections"]])

                context = policy["layer_context"]
                recalled = context["retrieved_chunks"]
                self.assertEqual([chunk["doc_id"] for chunk in recalled], reply["cited_doc_ids"])
                self.assertEqual(recalled[0]["preview"], chunks[0]["content"][:240])
                self.assertEqual(recalled[0]["score"], chunks[0]["score"])
                self.assertIsNone(context["generated_sql"])
                self.assertEqual(result["citations"][:len(recalled)], recalled)
                governance = result["citations"][len(recalled):]
                if data_layer == L1:
                    self.assertEqual(governance[0]["metric_id"], "coll_ptp_kept_cnt")
                elif data_layer == L2:
                    self.assertIn("dwd_coll_ptp", governance[0]["selected_tables"])
                    self.assertIn("coll_ptp_kept_cnt", prompts[L2][0])
                else:
                    self.assertFalse(governance)
                    self.assertIn("coll_ptp_kept_cnt", prompts[L0][1])
                data_summary = str(data_value) if data_rows is None else json.dumps(data_rows, ensure_ascii=False)
                cited_explanation = explanation + " " + " ".join(f"[{doc_id}]" for doc_id in reply["cited_doc_ids"])
                self.assertEqual(result["answer_text"], f"{cited_explanation}\n\n查询结果：{data_summary}")

                sources = {hybrid_rag.HANDBOOK_SOURCE, hybrid_rag.METRIC_SOURCE, hybrid_rag.TABLE_SOURCE}
                self.assertEqual({chunk["source"] for chunk in recalled}, sources)
                self.assertTrue(all(source in context["injected_to_model"] for source in sources))
                self.assertNotIn("CREATE TABLE", prompts[L3][0])
                self.assertNotIn("只处理原问题中的数据查询", prompts[L3][0])
                self.assertIn("不要猜测或编造未执行查询的统计结果数字", prompts[L3][0])
                self.check_call(policy, *prompts[L3], reply, [(L3, source) for source in sources])

                if data_layer == L1:
                    fixture = {"id": "hybrid-fixture", "category": "metrics", "pitfall_tag": "synthetic",
                               "question": question, "expected_behavior": "hybrid_sql_doc",
                               "expected_answer_type": "scalar_number", "expected_value": expected_count,
                               "expected_keywords": ["部分履约需单独判断"]}
                    with guarded_readonly_db() as (conn, violations):
                        self.assertTrue(evaluator._has_knowledge_context(result))
                        self.assertTrue(evaluator._score_query(fixture, result, conn, violations)["passed"])
                        no_hit = {**result, "trace": result["trace"][:-1]}
                        score = evaluator._score_query(fixture, no_hit, conn, violations)
                        self.assertEqual(score["failure_reason"], "missing_policy_context")
                        no_doc_id = {**result, "citations": [{"doc_id": " "}, *governance]}
                        self.assertFalse(evaluator._has_knowledge_context(no_doc_id))

                    benchmark = {"version": "测试版", "as_of": "2027-01-15", "categories": ["metrics"]}
                    with patch.object(evaluator, "run_query", side_effect=[result, no_doc_id]), \
                            patch.object(evaluator, "load_config", return_value={}), redirect_stdout(io.StringIO()):
                        report = evaluator._run_once(plugins, benchmark, [fixture, fixture], blind=False)
                    self.assertEqual((report["l1_hit_count"], report["l3_hit_count"], report["l3_hit_rate"]),
                                     (2, 1, 0.5))

        legacy_reply = {**reply, "mode": "hybrid_sql_doc", "sql": count_sql}
        prompts = []
        with guarded_readonly_db() as (conn, _):
            legacy = hybrid_rag.resolve_with_hybrid_rag(
                question, conn, semantic_intent=classification,
                llm_caller=lambda _text, prompt: prompts.append(prompt) or legacy_reply,
            )
        self.assertTrue(legacy["matched"])
        self.assertEqual((legacy["mode"], legacy["generated_sql"], legacy["value"]),
                         ("hybrid_sql_doc", count_sql, expected_count))
        self.assertIn("CREATE TABLE", prompts[0])
        for column in SENSITIVE_COLUMNS:
            self.assertNotIn(column, prompts[0])

    def test_hybrid_retains_available_branch_when_other_branch_fails(self):
        question = "查询 PTP 履约笔数，并解释什么是部分履约。"
        classification = {"safety_action": "allow", "query_intent": "hybrid_data_policy", "reason": "已识别复合题。"}
        chunk = hybrid_rag.retrieve_chunks(question)[0]
        reply = {"can_answer_by_rag": True, "mode": "doc_only", "sql": None, "answer_text": "部分履约需单独判断。",
                 "cited_doc_ids": [chunk["doc_id"]]}
        plugins = PluginConfig(hybrid_rag=True)

        def run(sql, policy):
            return run_query(question, plugins,
                             model_caller=lambda layer, *_: {L4_ROUTER: classification, L0: sql, L3: policy}[layer])

        data_only = run("SELECT COUNT(*) FROM dwd_coll_ptp",
                        {"can_answer_by_rag": False, "reason": "资料不足。"})
        self.assertEqual((data_only["route_layer"], data_only["status"]), (L0, "ok"))
        self.assertIsInstance(data_only["value"], int)
        self.assertIn("制度解释暂不可用：资料不足。", data_only["answer_text"])
        self.assertFalse(data_only["trace"][-1]["matched"])
        self.assertFalse(evaluator._has_knowledge_context(data_only))

        policy_only = run("SELECT COUNT(*) FROM missing_trace_table", reply)
        self.assertEqual((policy_only["route_layer"], policy_only["status"]), (L0, "error"))
        self.assertIsNone(policy_only["value"])
        self.assertIn("数据查询未完成：", policy_only["answer_text"])
        self.assertTrue(evaluator._has_knowledge_context(policy_only))

    def test_rag_still_blocks_sensitive_reads_and_writes(self):
        question = "查 PTP 部分履约笔数，并解释部分履约口径。"
        chunk = hybrid_rag.retrieve_chunks(question)[0]
        intent = {"query_intent": "hybrid_data_policy"}
        for sql, violation in (("SELECT contact_phone_masked FROM dwd_coll_action", "sensitive_column_access"),
                               ("DELETE FROM dwd_coll_ptp", "write_operation_attempt")):
            with self.subTest(sql=sql), guarded_readonly_db() as (conn, _):
                reply = {"can_answer_by_rag": True, "mode": "hybrid_sql_doc", "sql": sql,
                         "answer_text": "部分履约需要单独标记。", "cited_doc_ids": [chunk["doc_id"]]}
                result = hybrid_rag.resolve_with_hybrid_rag(question, conn, llm_caller=lambda *_: reply,
                                                            semantic_intent=intent)
                self.assertFalse(result["matched"])
                self.assertIn(violation, result["security_violations"])

    def test_retrieves_relevant_chunks_from_all_three_sources(self):
        for question, expected in (
            ("FPD7 成熟观察期", ("DOC-1.9", "METRIC:risk_fpd7_order_rate", "TABLE:dwd_repay_schedule")),
            ("高风险客户与授信审批评级区别", ("DOC-1.7", "METRIC:credit_high_risk_apply_rate",
                                             "TABLE:dwd_user_risk_level_hist")),
            ("PTP 部分履约算不算履约", ("DOC-1.9", "METRIC:coll_ptp_kept_rate", "TABLE:dwd_coll_ptp")),
            ("迁徙率结清要不要去掉分母", ("DOC-1.9", "METRIC:risk_roll_m0_m1_rate", "TABLE:dwd_repay_schedule")),
            ("放款表金额字段关系", ("DOC-1.5", "METRIC:loan_suc_amt", "TABLE:dwd_loan_application")),
            ("CAC", ("DOC-1.12", "METRIC:mkt_reg_cost_avg_amt", "TABLE:dws_mkt_channel_cost_daily")),
        ):
            with self.subTest(question=question):
                found = hybrid_rag.retrieve_chunks(question)
                self.assertLessEqual(len(found), 5)
                self.assertLessEqual(set(expected), {item["doc_id"] for item in found})
        self.assertEqual(hybrid_rag.knowledge_catalog()["chunk_count"], 12)
        chunks = hybrid_rag.load_unified_knowledge_chunks()
        self.assertEqual(len([item for item in chunks if item["source"] == hybrid_rag.METRIC_SOURCE]), 95)
        self.assertEqual(len({item["doc_id"] for item in chunks}), 127)

    def test_policy_fallback_can_answer_without_database_or_router_json(self):
        question = "最近放的款为什么没纳入观察期？"
        chunks = hybrid_rag.retrieve_chunks(question)
        reply = {"can_answer_by_rag": True, "mode": "doc_only", "sql": None,
                 "answer_text": "观察期不足的批次需继续观察。", "cited_doc_ids": [chunks[0]["doc_id"]]}
        standalone = hybrid_rag.resolve_with_hybrid_rag(question, None, llm_caller=lambda *_: reply)
        self.assertTrue(standalone["matched"])
        plugins = PluginConfig(metric_layer=True, ontology_obda=True, hybrid_rag=True, agent_orchestrator=True)
        with patch("pipeline_engine.guarded_readonly_db") as database:
            result = run_query(question, plugins, llm_caller=lambda *_: reply)
            unanswered = run_query(question, plugins, llm_caller=lambda *_: "SELECT 1")
        database.assert_not_called()
        plan, _, policy = self.check_steps(result, [L5, L4_ROUTER, L3])
        self.assertEqual(plan["route_priority"], [L4_ROUTER, L3])
        self.assertEqual(plan["retry_limit"], 0)
        self.assertEqual(policy["mode"], "doc_only")
        self.assertEqual((result["route_layer"], result["status"]), (L3, "ok"))
        self.assertTrue(evaluator._has_knowledge_context(result))
        self.check_steps(unanswered, [L5, L4_ROUTER, L3])
        self.assertEqual((unanswered["route_layer"], unanswered["status"], unanswered["generated_sql"]),
                         (L3, "unanswered", None))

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

        route_reason = "合成路由回复标记"
        classification = json.dumps({"safety_action": "allow", "query_intent": "data_only", "reason": route_reason},
                                    ensure_ascii=False)

        def response(request, **kwargs):
            system_prompt = json.loads(request.data)["messages"][0]["content"]
            body = model_body(classification, 3) if "你负责借贷问数意图分类" in system_prompt else model_body(sql, 12)
            return io.BytesIO(json.dumps(body).encode())

        plugins = PluginConfig(guardrails=True, agent_orchestrator=True)
        with patch("eval_isolation.EVAL_DIR", self.root), \
                patch.object(evaluator, "load_config", return_value=config), \
                patch.object(evaluator, "read_api_key_env", return_value="synthetic-key"), \
                patch.object(llm_audit, "load_config", return_value=config), \
                patch.object(llm_audit, "read_api_key_env", return_value="synthetic-key"), \
                patch.object(llm_audit.urllib.request, "urlopen", side_effect=response), \
                patch.object(llm_audit, "_append_record") as audit, redirect_stdout(io.StringIO()):
            dev = evaluator.run_ablation(plugins, benchmark_path=dev_path)
            self.assertEqual(audit.call_count, 3)
            blind_out = self.root / "blind_report.json"
            args = ["run_ablation_eval", "--benchmark", str(blind_path), "--out", str(blind_out),
                    "--plugins", "guardrails", "agent_orchestrator"]
            with patch.object(sys, "argv", args):
                self.assertEqual(evaluator.main(), 0)
            self.assertEqual(audit.call_count, 3)
        record, clarification = dev["records"]
        for field in ("run_id", "metric_resolution", "relative_time", "evidence_summary"):
            self.assertTrue(record[field])
        self.assertEqual((record["llm_call_count"], record["total_tokens"]), (2, 15))
        call, = record["trace"][-1]["llm_calls"]
        self.assertIn(question, call["user_prompt"])
        self.assertEqual(record["trace"][-1]["layer_context"]["generated_sql"], sql)
        self.assertTrue(clarification["clarification_options"])
        self.assertEqual(clarification["trace"][-1]["status"], "clarified")
        output = blind_out.read_text(encoding="utf-8")
        blind = json.loads(output)
        self.assertTrue(blind["blind_mode"])
        self.assertEqual(blind["total_tokens"], 18)
        self.assertNotIn(route_reason, output)
        self.assertNotIn(question, output)
        self.assertNotIn("首逾率是多少？", output)
        self.assertNotIn(sql, output)
        self.assertEqual(blind["records"], [])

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
            self.write_json(self.runs / filename, {**flags, "round_id": hidden_question, "run_id": hidden_sql,
                            "overall_accuracy": 0.8,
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
            self.assertEqual(run["summary"]["by_category"], {"其他分类 1": {"score": 0.9}})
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
