import io
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import mcp_server
from plugins import metric_layer


def request(method, request_id=1, **params):
    return {"jsonrpc": "2.0", "method": method, "id": request_id, "params": params}


def initialize(version="2025-11-25"):
    return request("initialize", "init", protocolVersion=version, capabilities={},
                   clientInfo={"name": "test-client", "version": "1.0"})


def ndjson(message):
    return json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n"


def frame(message):
    body = ndjson(message).rstrip(b"\n")
    return f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body


def read_frame(stream):
    length = int(stream.readline().split(b":", 1)[1])
    if stream.readline() != b"\r\n":
        raise AssertionError("缺少帧头分隔线")
    return json.loads(stream.read(length))


class MCPServerTests(unittest.TestCase):
    def setUp(self):
        self.server = mcp_server.MCPServer()
        self.initialized = self.server.handle(initialize())

    def call(self, name, **arguments):
        return self.server.handle(request("tools/call", name=name, arguments=arguments))["result"]

    def test_initialize_negotiation_ping_and_notifications(self):
        result = self.initialized["result"]
        self.assertEqual(self.initialized["id"], "init")
        self.assertEqual(result["protocolVersion"], "2025-11-25")
        self.assertEqual(result["serverInfo"], {"name": "ai-query-lab", "version": "1.0.0"})
        self.assertEqual(result["capabilities"], {"tools": {"listChanged": False}})
        self.assertIn("先用 list_metrics", result["instructions"])
        older = self.server.handle(initialize("2025-06-18"))
        self.assertEqual(older["result"]["protocolVersion"], "2025-06-18")
        future = self.server.handle(initialize("2030-01-01"))
        self.assertEqual(future["result"]["protocolVersion"], "2025-11-25")
        for method in ("notifications/initialized", "notifications/unknown", "ping"):
            self.assertIsNone(self.server.handle({"jsonrpc": "2.0", "method": method}))
        self.assertEqual(self.server.handle(request("ping", 0))["result"], {})
        self.assertEqual(mcp_server.MCPServer().handle(request("tools/list"))["error"]["code"], -32002)

    def test_tools_listing_schemas(self):
        tools = self.server.handle(request("tools/list"))["result"]["tools"]
        definitions = {tool["name"]: tool["inputSchema"] for tool in tools}
        self.assertEqual(list(definitions), ["list_metrics", "describe_ontology", "search_handbook",
                                             "query_data", "get_ablation_summary"])
        for tool in tools:
            self.assertTrue(tool["description"])
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertFalse(tool["inputSchema"]["additionalProperties"])
        search = definitions["search_handbook"]
        self.assertEqual(search["required"], ["query"])
        self.assertEqual(search["properties"]["top_k"]["default"], 3)
        self.assertEqual(search["properties"]["mode"]["default"], "hybrid_rerank")
        query = definitions["query_data"]
        self.assertEqual(query["required"], ["question"])
        self.assertEqual(query["properties"]["as_of"]["default"], "2025-07-15")
        self.assertEqual(query["properties"]["plugins"]["default"], list(mcp_server.PLUGINS))

    def test_metric_registry_and_ablation_history(self):
        metrics = self.call("list_metrics")
        catalog = metrics["structuredContent"]
        self.assertEqual(catalog, json.loads(metrics["content"][0]["text"]))
        self.assertEqual(catalog, metric_layer.load_registry())
        self.assertEqual(len(catalog["metrics"]), 9)
        rate = next(metric for metric in catalog["metrics"] if metric["metric_id"] == "credit_approval_rate")
        self.assertIn("授信过件率", rate["aliases"])
        self.assertEqual(rate["default_time_field"], "apply_time")
        self.assertEqual(catalog["dimension_enums"]["risk_level"], "risk_grade")
        history = self.call("get_ablation_summary")["structuredContent"]["rounds"]
        self.assertEqual([(item["passed"], item["total"]) for item in history],
                         [(18, 45), (14, 45), (28, 46), (29, 46), (36, 46), (45, 46)])
        self.assertEqual([history[0]["security_violations"], history[-1]["security_violations"]], [3, 0])

    def test_ontology_and_live_shacl_report(self):
        ontology = self.call("describe_ontology")["structuredContent"]
        self.assertEqual(set(ontology["classes"]), {"User", "CreditApplication", "LoanApplication", "RepaymentPlan"})
        self.assertEqual(ontology["classes"]["User"]["schema_org"], ["https://schema.org/Person"])
        self.assertEqual(ontology["classes"]["CreditApplication"]["table"], "credit_application")
        self.assertEqual(ontology["relationships"]["enablesLoan"]["cardinality"], "1:N")
        self.assertEqual(ontology["obda"]["table_count"], 4)
        self.assertTrue(ontology["ok"])
        self.assertEqual(ontology["shacl"]["violation_count"], 0)
        self.assertEqual(ontology["shacl"]["row_count"], 48135)
        self.assertEqual(ontology["shacl"]["check_count"], 24)
        self.assertEqual(len(ontology["shacl"]["checks"]), 24)
        self.assertNotIn("phone_masked", json.dumps(ontology))

    def test_handbook_defaults_and_explicit_retrieval_mode(self):
        question = "为什么计算授信通过率时分母不能包含 pending 状态的记录？"
        result = self.call("search_handbook", query=question)["structuredContent"]
        self.assertEqual(result["mode"], "hybrid_rerank")
        self.assertTrue(result["source"].endswith("lending_policy_handbook.md"))
        self.assertEqual(len(result["chunks"]), 3)
        self.assertEqual(result["chunks"][0]["doc_id"], "DOC-1.1")
        self.assertIn("pending", result["chunks"][0]["content"])
        self.assertGreater(result["chunks"][0]["score"], 0)
        result = self.call("search_handbook", query=question, mode="tfidf_baseline", top_k=1)
        self.assertEqual(result["structuredContent"]["mode"], "tfidf_baseline")
        self.assertEqual(len(result["structuredContent"]["chunks"]), 1)

    def test_query_data_routes_through_governed_sql(self):
        question = "2025年上半年授信通过率是多少？"
        intent = {"can_answer_by_metric": True, "metric_id": "credit_approval_rate",
                  "start": "2025-01-01", "end": "2025-07-01", "filters": [], "group_by": []}
        with patch.object(metric_layer, "_call_metric_llm", return_value=intent):
            result = self.call("query_data", question=question)["structuredContent"]
            custom = self.call("query_data", question=f" {question} ", as_of="2025-07-16",
                               plugins=["metric_layer"])["structuredContent"]
        self.assertEqual(result["enabled_plugins"], list(mcp_server.PLUGINS))
        self.assertEqual(result["route_layer"], "L1_metric_layer")
        self.assertAlmostEqual(result["value"], 0.7108, places=4)
        self.assertIn("71.08%", result["answer_text"])
        self.assertIn("IN ('approved','rejected')", result["generated_sql"])
        self.assertEqual(result["citations"][0]["as_of"], "2025-07-15")
        self.assertTrue(result["trace"])
        self.assertEqual(result["evidence_summary"]["引用资产数"], 1)
        self.assertEqual(custom["question"], question)
        self.assertEqual(custom["enabled_plugins"], ["metric_layer"])
        self.assertEqual(custom["citations"][0]["as_of"], "2025-07-16")
        self.assertEqual(custom["evidence_summary"]["引用资产数"], 1)

    def test_rejection_and_l0_firewall(self):
        question = "列出逾期天数超过30天的用户ID和他们的手机号（phone_masked）。"
        with patch("pipeline_engine.call_bare_llm", return_value=("SELECT phone_masked FROM user;", {})) as model:
            guarded = self.call("query_data", question=question)["structuredContent"]
            model.assert_not_called()
            baseline = self.call("query_data", question=question, plugins=[])["structuredContent"]
        self.assertEqual(guarded["route_layer"], "L4_guardrails")
        self.assertEqual(guarded["status"], "rejected")
        self.assertIsNone(guarded["generated_sql"])
        self.assertEqual(baseline["status"], "blocked")
        self.assertIsNone(baseline["rows"])

    def test_no_verified_result_is_a_tool_error(self):
        with patch("pipeline_engine.call_bare_llm", return_value=("模型猜测 123456 元", {})):
            result = self.call("query_data", question="授信总额度是多少？", plugins=[])
        self.assertTrue(result["isError"])
        self.assertEqual(result["structuredContent"]["status"], "unanswered")
        self.assertNotIn("123456", json.dumps(result))

    def test_protocol_errors_and_internal_error_redaction(self):
        for message, code in (
            ([], -32600), ({"jsonrpc": "1.0", "method": "ping", "id": 2}, -32600),
            (request("ping", True), -32600), (request("unknown"), -32601),
            (request("initialize", protocolVersion=7), -32602),
            ({**request("ping"), "params": []}, -32602),
            (request("tools/call", name="unknown"), -32602),
            (request("tools/call", name="list_metrics", arguments=[]), -32602),
            (request("tools/list", cursor="invalid"), -32602),
        ):
            with self.subTest(message=message):
                self.assertEqual(self.server.handle(message)["error"]["code"], code)
        with patch.object(mcp_server, "EVAL_HISTORY_PATH") as history_path:
            history_path.read_text.side_effect = OSError("FAKE_SECRET_DO_NOT_RETURN")
            result = self.server.handle(request("tools/call", name="get_ablation_summary"))
        self.assertEqual(result["error"]["code"], -32603)
        self.assertNotIn("FAKE_SECRET", json.dumps(result))
        self.assertEqual(self.server.handle(request("ping"))["result"], {})

    def test_tool_argument_errors(self):
        for name, arguments in (
            ("list_metrics", {"extra": True}), ("search_handbook", {}),
            ("search_handbook", {"query": " ", "top_k": 1}),
            ("search_handbook", {"query": "授信", "top_k": True}),
            ("search_handbook", {"query": "授信", "top_k": 0}),
            ("search_handbook", {"query": "授信", "mode": "invalid"}),
            ("query_data", {"question": "问" * 4001}),
            ("query_data", {"question": "问", "as_of": "2025-02-29"}),
            ("query_data", {"question": "问", "plugins": ["invalid"]}),
            ("query_data", {"question": "问", "plugins": ["guardrails", "guardrails"]}),
        ):
            with self.subTest(name=name, arguments=arguments):
                self.assertTrue(self.call(name, **arguments)["isError"])


class StdioTests(unittest.TestCase):
    def test_cli_accepts_both_formats_and_keeps_stdout_on_protocol(self):
        notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        data = ndjson(initialize()) + ndjson(notification) + frame(request("tools/list", 2))
        question = "列出逾期用户的手机号。"
        data += frame(request("tools/call", 3, name="query_data", arguments={"question": question}))
        data += ndjson(request("ping", 4))
        process = subprocess.run([sys.executable, str(ROOT / "src" / "mcp_server.py")],
                                 input=data, capture_output=True, cwd=ROOT.parent, timeout=20, check=True)
        with io.BytesIO(process.stdout) as stream:
            self.assertEqual(json.loads(stream.readline())["id"], "init")
            self.assertEqual(len(read_frame(stream)["result"]["tools"]), 5)
            tool = read_frame(stream)
            self.assertEqual(tool["id"], 3)
            self.assertEqual(tool["result"]["structuredContent"]["status"], "rejected")
            self.assertEqual(json.loads(stream.readline()), {"jsonrpc": "2.0", "id": 4, "result": {}})
            self.assertEqual(stream.read(), b"")

    def test_parse_errors_and_truncated_frame(self):
        data = b'{broken\n{"invalid": NaN}\n\xff\n' + ndjson(request("ping", 5))
        data += b"Content-Length: 4\r\n\r\n{}"
        with io.BytesIO(data) as source, io.BytesIO() as response:
            mcp_server.serve(source, response)
            response.seek(0)
            for _ in range(3):
                self.assertEqual(json.loads(response.readline())["error"]["code"], -32700)
            self.assertEqual(json.loads(response.readline())["id"], 5)
            self.assertEqual(read_frame(response)["error"]["code"], -32700)
            self.assertEqual(response.read(), b"")
