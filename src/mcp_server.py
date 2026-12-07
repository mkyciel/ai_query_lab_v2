"""借贷问数实验台的 MCP stdio 入口。"""
from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import redirect_stdout
from datetime import date
from typing import BinaryIO

from project_paths import DEFAULT_AS_OF, EVAL_HISTORY_PATH, PROJECT_ROOT
from security_policy_v2 import effective_sensitive_columns, is_sensitive_column


PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18")
PLUGINS = ("metric_layer", "ontology_obda", "hybrid_rag", "guardrails", "agent_orchestrator")
RETRIEVAL_MODES = ("hybrid_rerank", "tfidf_baseline")
MAX_TEXT_LENGTH = 4000
MAX_MESSAGE_BYTES = 1024 * 1024


class InvalidParams(ValueError):
    pass


class ToolError(ValueError):
    pass


def list_metrics() -> dict:
    from plugins.metric_layer import load_registry

    return load_registry()


def describe_ontology() -> dict:
    from rdflib.exceptions import ParserError
    from validate_ontology_v2 import LEND, read_mappings, validate_ontology_v2

    try:
        mappings = read_mappings()
        report = validate_ontology_v2(mappings=mappings)
    except (OSError, ValueError, LookupError, TypeError, sqlite3.Error, ParserError) as exc:
        raise ToolError("本体或实库校验未能完成，请在本地运行 python3 src/validate_ontology_v2.py 排查。") from exc
    sensitive = effective_sensitive_columns(mappings)
    classes = {
        name: {**item, "fields": {
            column: field for column, field in item["fields"].items()
            if not is_sensitive_column(item["table"], column, sensitive=sensitive)
        }}
        for name, item in mappings["classes"].items()
    }
    return {
        "namespace": str(LEND),
        "classes": classes,
        "relationships": {entry["id"]: entry for entry in mappings["relations"]},
        "enum_aliases": {key: aliases for key, aliases in mappings["enum_aliases"].items()
                         if not is_sensitive_column(*key.split(".", 1), sensitive=sensitive)},
        "obda": report["obda"],
        "shacl": report["shacl"],
        "ok": report["ok"],
    }


def search_handbook(query: str, top_k: int = 3, mode: str = RETRIEVAL_MODES[0]) -> dict:
    from plugins.hybrid_rag import HANDBOOK_PATH, retrieve_chunks

    return {"mode": mode, "source": HANDBOOK_PATH.relative_to(PROJECT_ROOT).as_posix(),
            "chunks": retrieve_chunks(query.strip(), mode=mode, top_k=top_k)}


def query_data(question: str, as_of: str = DEFAULT_AS_OF, plugins=PLUGINS) -> dict:
    from pipeline_engine import PluginConfig, run_query
    from plugins.agent_orchestrator import evidence_summary

    result = run_query(question.strip(), PluginConfig(**dict.fromkeys(plugins, True)), as_of=as_of)
    if result["status"] == "unanswered" and not result.get("unsupported_as_of"):
        # L0 的自由文本没有可供核验的 SQL 结果。
        result["answer_text"] = "未获取可核验的查询结果。请补充业务口径或查看治理资产。"
        for step in result["trace"]:
            if step.get("status") == "unanswered":
                step["reason"] = result["answer_text"]
    if "evidence_summary" not in result:
        result["evidence_summary"] = evidence_summary(result)
    return result


def get_ablation_summary() -> dict:
    return json.loads(EVAL_HISTORY_PATH.read_text(encoding="utf-8"))


def _tool(handler, description, properties=None, *, required=()):
    definition = {
        "name": handler.__name__,
        "description": description,
        "inputSchema": {
            "type": "object", "properties": properties or {},
            "required": list(required), "additionalProperties": False,
        },
    }
    return handler.__name__, (handler, definition)


_TEXT_INPUT = {"type": "string", "minLength": 1, "maxLength": MAX_TEXT_LENGTH, "pattern": r"\S"}
TOOLS = dict((
    _tool(list_metrics, "探索治理指标目录，查看名称、别名、业务定义、公式和时间字段。"),
    _tool(describe_ontology, "探索业务类、关系基数、OBDA 映射与实库 SHACL 校验。"),
    _tool(search_handbook, "检索借贷制度手册，返回原文条款、来源与检索得分。", {
        "query": {**_TEXT_INPUT, "description": "要查找的业务术语或制度问题"},
        "top_k": {"type": "integer", "minimum": 1, "default": 3, "description": "最多返回多少条"},
        "mode": {"type": "string", "enum": list(RETRIEVAL_MODES), "default": RETRIEVAL_MODES[0]},
    }, required=("query",)),
    _tool(query_data, "用现有只读 DataAgent 管线回答业务问题，返回 SQL、引用、证据链与 Trace。", {
        "question": {**_TEXT_INPUT, "description": "自然语言问数问题"},
        "as_of": {"type": "string", "format": "date", "pattern": r"^\d{4}-\d{2}-\d{2}$",
                  "default": DEFAULT_AS_OF, "description": "业务观测日，YYYY-MM-DD"},
        "plugins": {"type": "array", "items": {"type": "string", "enum": list(PLUGINS)},
                    "uniqueItems": True, "default": list(PLUGINS),
                    "description": "启用的插件清单。空列表用于 L0 对照，基础 SQL 防火墙仍生效。"},
    }, required=("question",)),
    _tool(get_ablation_summary, "查看 Round 0 到 Round 4 的历史消融对比、核验分母与报告路径。"),
))


def _validate_arguments(arguments: dict, schema: dict) -> None:
    properties = schema["properties"]
    if arguments.keys() - properties.keys():
        raise ToolError("包含未声明的工具入参，请检查 inputSchema。")
    for name in schema["required"]:
        if name not in arguments:
            raise ToolError(f"缺少必填入参 {name}。")
    for name, value in arguments.items():
        if name in {"query", "question"}:
            if not isinstance(value, str) or not value.strip() or len(value) > MAX_TEXT_LENGTH:
                raise ToolError(f"{name} 必须是 1–{MAX_TEXT_LENGTH} 字的非空文本。")
        elif name == "as_of":
            try:
                valid = isinstance(value, str) and date.fromisoformat(value).isoformat() == value
            except ValueError:
                valid = False
            if not valid:
                raise ToolError("as_of 必须为有效的 YYYY-MM-DD 日期。")
        elif name == "plugins":
            if (not isinstance(value, list) or not all(item in PLUGINS for item in value)
                    or len(value) != len(set(value))):
                raise ToolError("plugins 必须是由已知插件名组成的无重复列表。")
        elif name == "top_k" and (type(value) is not int or value < 1):
            raise ToolError("top_k 必须是正整数。")
        elif name == "mode" and value not in RETRIEVAL_MODES:
            raise ToolError("mode 必须是 hybrid_rerank 或 tfidf_baseline。")


def _rpc_error(request_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


class MCPServer:
    def __init__(self):
        self.protocol_version = None

    def handle(self, message) -> dict | None:
        if (not isinstance(message, dict) or message.get("jsonrpc") != "2.0"
                or not isinstance(message.get("method"), str)
                or type(message.get("id")) not in (str, int, type(None))):
            return _rpc_error(None, -32600, "Invalid Request")
        # 客户端在 initialize 之后发送 notifications/initialized，无需返回 JSON-RPC 消息。
        if "id" not in message:
            return None

        request_id, method = message["id"], message["method"]
        if method not in {"initialize", "ping", "tools/list", "tools/call"}:
            return _rpc_error(request_id, -32601, "Method not found")
        params = message.get("params", {})
        if not isinstance(params, dict):
            return _rpc_error(request_id, -32602, "params 必须为对象。")
        if method.startswith("tools/") and self.protocol_version is None:
            return _rpc_error(request_id, -32002, "请先发送 initialize 请求。")
        try:
            result = self._dispatch(method, params)
        except InvalidParams as exc:
            return _rpc_error(request_id, -32602, str(exc))
        except Exception:
            # 异常详情可能包含本地配置或外部服务凭据。
            return _rpc_error(request_id, -32603, "内部错误，请检查本地依赖、数据与模型配置。")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _dispatch(self, method: str, params: dict) -> dict:
        if method == "initialize":
            version = params.get("protocolVersion")
            client = params.get("clientInfo")
            if (not isinstance(version, str) or not version or not isinstance(params.get("capabilities"), dict)
                    or not isinstance(client, dict)
                    or not all(isinstance(client.get(key), str) for key in ("name", "version"))):
                raise InvalidParams("initialize 需要 protocolVersion、capabilities 和 clientInfo（name、version）。")
            self.protocol_version = version if version in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
            return {
                "protocolVersion": self.protocol_version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "ai-query-lab", "version": "1.0.0"},
                "instructions": "先用 list_metrics 和 describe_ontology 确认指标口径及业务关系，"
                                "涉及制度时用 search_handbook 查条款，再调用 query_data 查数并引用证据。",
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            if "cursor" in params:
                raise InvalidParams("此工具列表为单页，请省略 cursor。")
            return {"tools": [definition for _, definition in TOOLS.values()]}
        return self._call_tool(params)

    @staticmethod
    def _call_tool(params: dict) -> dict:
        name, arguments = params.get("name"), params.get("arguments", {})
        if not isinstance(name, str) or not isinstance(arguments, dict):
            raise InvalidParams("tools/call 需要字符串 name 和可选的 arguments 对象。")
        if name not in TOOLS:
            raise InvalidParams("未知工具，请先调用 tools/list。")
        handler, definition = TOOLS[name]
        try:
            _validate_arguments(arguments, definition["inputSchema"])
            data = handler(**arguments)
        except ToolError as exc:
            return {"content": [{"type": "text", "text": str(exc)}], "isError": True}
        return {
            "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, allow_nan=False)}],
            "structuredContent": data,
            "isError": name == "query_data" and data["status"] in {"error", "unanswered"},
        }


def _read_frame(first_header: bytes, stream: BinaryIO) -> bytes:
    length = None
    line = first_header
    while line not in (b"\r\n", b"\n"):
        name, separator, value = line.partition(b":")
        if not separator or not name.strip():
            raise ValueError("无效的帧头")
        if name.lower() == b"content-length":
            value = value.strip()
            if length is not None or not value.isdigit() or len(value) > len(str(MAX_MESSAGE_BYTES)):
                raise ValueError("无效的 Content-Length")
            length = int(value)
        line = stream.readline(MAX_MESSAGE_BYTES + 1)
        if not line or len(line) > MAX_MESSAGE_BYTES:
            raise ValueError("帧头不完整或过长")
    if length is None or not 0 < length <= MAX_MESSAGE_BYTES:
        raise ValueError("Content-Length 超出范围")
    body = stream.read(length)
    if len(body) != length:
        raise ValueError("帧体不完整")
    return body


def _reject_constant(value):
    raise ValueError(f"非标准 JSON 数值 {value}")


def _write_response(stream: BinaryIO, response: dict, *, framed: bool):
    body = json.dumps(response, ensure_ascii=False, allow_nan=False).encode("utf-8", errors="backslashreplace")
    if framed:
        stream.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
    else:
        stream.write(body + b"\n")
    stream.flush()


def serve(input_stream: BinaryIO, output_stream: BinaryIO) -> None:
    server = MCPServer()
    while line := input_stream.readline(MAX_MESSAGE_BYTES + 1):
        framed = line.lower().startswith((b"content-length:", b"content-type:"))
        try:
            if len(line) > MAX_MESSAGE_BYTES:
                raise ValueError("消息过长")
            body = _read_frame(line, input_stream) if framed else line
        except ValueError:
            _write_response(output_stream, _rpc_error(None, -32700, "消息过长或帧不完整。"), framed=framed)
            # 帧头无效时无法定位下一条消息。
            break
        if not framed and not body.strip():
            continue
        try:
            message = json.loads(body.decode("utf-8"), parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            response = _rpc_error(None, -32700, "Parse error")
        else:
            response = server.handle(message)
        if response is not None:
            _write_response(output_stream, response, framed=framed)


if __name__ == "__main__":
    stdout = sys.stdout.buffer
    with redirect_stdout(sys.stderr):
        serve(sys.stdin.buffer, stdout)
