from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
import sys
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import fields
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from rdflib import BNode, Graph, URIRef
from rdflib.exceptions import ParserError
from rdflib.namespace import RDF, SH

from baseline_text2sql import open_readonly_db
from llm_audit import L0, LAYERS, LOG_STATUSES, load_recent_llm_logs
from metric_governance_v2 import DependencyError, GovernanceError, METRIC_ID, MetricGovernance, compute_lineage
from model_intent_adapter import config_status
from pipeline_engine import PluginConfig, run_query
from plugins.agent_orchestrator import L5_RETRY
from plugins.guardrails import GUARDRAIL_RULES_PATH, load_guardrail_rules
from plugins.hybrid_rag import HANDBOOK_PATH, L3, knowledge_catalog
from plugins.metric_layer import load_registry
from plugins.ontology_obda import load_ontology_context
from project_paths import BENCHMARK_PATH, DB_PATH, EVAL_HISTORY_PATH, EVAL_RUNS_DIR, METRIC_REGISTRY_PATH, PROJECT_ROOT, WEB_DIR
from project_paths import MAPPINGS_V2_PATH, ONTOLOGY_V2_PATH, SHAPES_V2_PATH
from validate_ontology import LEND, MAPPINGS_PATH, ONTOLOGY_PATH, SHAPES_PATH, local_name, read_ontology, validate_all
from validate_ontology_v2 import build_ontology_graph_v2, latest_validation, read_mappings


MAX_BODY_BYTES = 65536
V2_API = "/api/lab/v2"
METRICS_V2 = f"{V2_API}/metrics"
V2_GOVERNANCE = MetricGovernance()
SENSITIVE_PLACEHOLDER = "[敏感列-防火墙受控]"
TABLE_NAMES = {
    "user": "用户", "credit_application": "授信申请",
    "loan_application": "借款申请", "repayment_plan": "还款计划",
}
# SQLite DDL 不含业务注释；以下说明对应 docs/data_spec.md 的字段口径。
COLUMN_COMMENTS = {
    "user_id": "用户唯一标识", "register_time": "用户注册时间",
    "gender": "性别：male 男、female 女、unknown 未知", "age": "年龄（岁）",
    "city_level": "城市等级：first 一线、second 二线、third 三线、other 其他",
    "region": "大区：east_china 华东、north_china 华北、south_china 华南、west_china 华西",
    "risk_level": "注册初始风险分层：A、B、C、D",
    "phone_masked": "模拟脱敏手机号；敏感列，受 SQL 防火墙控制",
    "credit_apply_id": "授信申请唯一标识（借款表中为关联授信）",
    "product_type": "产品：cash_loan 现金贷、installment 分期消费、credit_line 循环额度",
    "apply_time": "申请时间", "apply_amount": "申请授信额度（元）",
    "approved_amount": "审批通过额度（元）；拒绝时为 0",
    "credit_status": "授信状态：approved 通过、rejected 拒绝、pending 待审批",
    "risk_grade": "审批风险等级：A、B、C、D", "reject_reason": "拒绝原因；通过时为空",
    "decision_time": "审批决策时间", "loan_apply_id": "借款申请唯一标识（还款表中为关联借款）",
    "loan_amount": "申请借款金额（元）", "term_months": "借款期限（月）：3、6、9、12",
    "annual_interest_rate": "年化利率；例如 0.18 表示 18%",
    "loan_status": "借款状态：approved 通过、rejected 拒绝、cancelled 取消、disbursed 已放款",
    "disbursement_time": "实际放款时间；未放款时为空",
    "disbursed_amount": "实际放款本金（元）；不含服务费，未放款为 0",
    "service_fee": "放款服务费（元）；仅已放款时有值", "repayment_id": "还款计划唯一标识",
    "installment_no": "还款期数，从 1 开始", "due_date": "应还日期",
    "principal_due": "应还本金（元）", "interest_due": "应还利息（元）",
    "total_due": "应还总额（元）", "paid_date": "实际还款日期；未还为空",
    "paid_principal": "已还本金（元）", "paid_interest": "已还利息（元）",
    "repayment_status": "还款状态：paid 已还、unpaid 未还、overdue 逾期",
    "overdue_days": "逾期天数；未逾期为 0",
}
DIMENSION_NAMES = {
    "region": "用户大区", "city_level": "城市等级", "register_channel": "用户注册渠道",
    "risk_level": "注册风险分层", "product_type": "产品类型", "channel": "当前动作渠道",
    "action_channel": "借贷动作渠道", "credit_channel": "授信动作渠道", "risk_grade": "授信风险等级",
    "loan_channel": "借款动作渠道", "risk": "风险等级", "gender": "性别", "credit_status": "授信状态",
    "loan_status": "借款状态", "repayment_status": "还款状态", "term_months": "借款期限（月）",
}
PLUGIN_SLOTS = [
    {"id": "metric_layer", "layer": "L1", "name": "指标语义层", "status": "ready",
     "description": "锁定指标口径、枚举与时间角色，解决同名渠道混淆和分母算错。"},
    {"id": "ontology_obda", "layer": "L2", "name": "本体 OBDA", "status": "ready",
     "description": "将业务对象与表关系映射为虚拟知识图谱，解决跨表关联与 1:N 扇出重复计算。"},
    {"id": "hybrid_rag", "layer": "L3", "name": "混合 RAG", "status": "ready",
     "description": "联合检索结构化数据与制度手册，解决有数字却缺业务规则依据的问题。"},
    {"id": "guardrails", "layer": "L4", "name": "护栏与防火墙", "status": "ready",
     "description": "生成 SQL 前拒绝越权和超范围查询，按缺失的业务口径提出澄清选项。"},
    {"id": "agent_orchestrator", "layer": "L5", "name": "Agent 编排", "status": "ready",
     "description": "记录路由规划和证据链，L0 执行报错或返空时最多反思一次。"},
]


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _physical_schema(conn: sqlite3.Connection, *, include_samples: bool = False) -> dict:
    tables, relations = [], []
    conn.row_factory = sqlite3.Row
    for table, name in TABLE_NAMES.items():
        columns = []
        for column in conn.execute(f'PRAGMA table_info("{table}")'):
            comment = COLUMN_COMMENTS.get(column["name"], "业务字段")
            if column["name"] == "channel":
                comment = {"user": "用户注册渠道：organic 自然流量、app 应用、partner 合作方、telemarketing 电销",
                           "credit_application": "授信动作渠道：app 应用、h5 网页、mini_program 小程序、partner_api 合作方接口",
                           "loan_application": "借款动作渠道：app 应用、h5 网页、mini_program 小程序、partner_api 合作方接口"}[table]
            columns.append({"name": column["name"], "type": column["type"], "comment": comment,
                            "sensitive": column["name"] == "phone_masked", "primary_key": bool(column["pk"]),
                            "nullable": not bool(column["notnull"] or column["pk"]), "default": column["dflt_value"]})
        ddl = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()[0]
        item = {"table_name": table, "name": name, "ddl": ddl,
                "row_count": conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0],
                "columns": columns}
        if include_samples:
            # 敏感字段使用占位符，SQLite 查询本身不读取字段值。
            projection = ", ".join("? AS phone_masked" if c["sensitive"] else f'"{c["name"]}"' for c in columns)
            params = [SENSITIVE_PLACEHOLDER] if any(c["sensitive"] for c in columns) else []
            rows = conn.execute(f'SELECT {projection} FROM "{table}" ORDER BY rowid LIMIT 5', params)
            item["sample_rows"] = [dict(row) for row in rows]
        tables.append(item)
        for fk in conn.execute(f'PRAGMA foreign_key_list("{table}")'):
            relations.append({"from_table": fk["table"], "from_column": fk["to"],
                              "to_table": table, "to_column": fk["from"], "cardinality": "1:N"})
    return {"tables": tables, "relations": relations}


def _metric_catalog(registry: dict) -> list[dict]:
    return [
        {**metric, "allowed_dimensions": {
            key: {"column": column, "name": DIMENSION_NAMES.get(key, key),
                  "enums": registry["enums"].get(registry["dimension_enums"].get(key, key), {})}
            for key, column in metric["allowed_dimensions"].items()
        }}
        for metric in registry["metrics"]
    ]


def _dimension_catalog(registry: dict, ontology: dict) -> dict:
    dimensions = {}
    for metric in registry["metrics"]:
        for name, column in metric["allowed_dimensions"].items():
            entry = dimensions.setdefault(name, {"name": DIMENSION_NAMES.get(name, name),
                                                 "enum": registry["dimension_enums"].get(name, name),
                                                 "metric_columns": {}, "ontology_fields": []})
            entry["metric_columns"][metric["metric_id"]] = column
    for class_name, item in ontology["classes"].items():
        for name, attribute in item["attributes"].items():
            if "enum" not in attribute:
                continue
            entry = dimensions.setdefault(name, {"name": DIMENSION_NAMES.get(name, attribute["label"]),
                                                 "enum": attribute["enum"], "metric_columns": {}, "ontology_fields": []})
            entry["ontology_fields"].append(f"{class_name}.{name}")
    return dict(sorted(dimensions.items()))


def _enum_catalog(registry: dict, ontology: dict) -> dict:
    enums = {}
    for dictionary in (registry["enums"], ontology["enum_aliases"]):
        for name, values in dictionary.items():
            entry = enums.setdefault(name, {"name": DIMENSION_NAMES.get(name, name), "values": {}})
            for value, aliases in values.items():
                labels = entry["values"].setdefault(value, [])
                labels[:] = list(dict.fromkeys([*labels, *aliases]))
    return dict(sorted(enums.items()))


def _shacl_rules(source: str) -> list[dict]:
    shapes = Graph().parse(data=source, format="turtle")

    def describe(term):
        if term == RDF.nil or (term, RDF.first, None) in shapes:
            return [describe(value) for value in shapes.items(term)]
        if isinstance(term, BNode):
            return constraints(term)
        if isinstance(term, URIRef):
            return shapes.namespace_manager.normalizeUri(term)
        return str(term)

    def constraints(node, *, only=None) -> dict:
        return {shapes.namespace_manager.normalizeUri(predicate): describe(value)
                for predicate, value in shapes.predicate_objects(node)
                if predicate not in (RDF.type, SH.message) and (only is None or predicate == only)}

    rules = []
    for shape in sorted(shapes.subjects(RDF.type, SH.NodeShape)):
        target = local_name(shapes.value(shape, SH.targetClass))
        rules_by_type = [
            (node, kind, None)
            for predicate, kind in ((SH.property, "property"), (SH.sparql, "sparql"))
            for node in sorted(shapes.objects(shape, predicate))
        ]
        if (shape, SH["or"], None) in shapes:
            rules_by_type.append((shape, "node", SH["or"]))
        for node, kind, only in rules_by_type:
            rules.append({"id": local_name(node), "target_class": target, "kind": kind,
                          "message": str(shapes.value(node, SH.message) or ""),
                          "constraints": constraints(node, only=only)})
    return rules


def lab_assets() -> dict:
    with closing(sqlite3.connect(DB_PATH.as_uri() + "?mode=ro", uri=True)) as conn:
        schema = _physical_schema(conn, include_samples=True)
        ontology_assets = read_ontology()
        shapes = SHAPES_PATH.read_text(encoding="utf-8")
        ontology = {
            **load_ontology_context(assets=ontology_assets),
            "turtle_source": ontology_assets[2],
            "shapes_source": shapes,
            "validation": validate_all(conn, assets=ontology_assets, shapes_source=shapes),
        }
    status = config_status()
    model_status = {key: status.get(key) for key in ("provider", "model", "api_key_ready", "is_mock", "configured_file")}
    return {"l0_schema": schema, "l1_metrics": _metric_catalog(load_registry()), "l2_ontology": ontology,
            "l3_knowledge": knowledge_catalog(), "l4_guardrails": load_guardrail_rules(),
            "plugin_slots": PLUGIN_SLOTS, "model_status": model_status}


def lab_metadata() -> dict:
    with closing(sqlite3.connect(DB_PATH.as_uri() + "?mode=ro", uri=True)) as conn:
        schema = _physical_schema(conn)
    registry = load_registry()
    ontology_assets = read_ontology()
    ontology = load_ontology_context(assets=ontology_assets)
    shapes = SHAPES_PATH.read_text(encoding="utf-8")
    files = {
        "database": DB_PATH, "metric_registry": METRIC_REGISTRY_PATH, "ontology": ONTOLOGY_PATH,
        "obda_mappings": MAPPINGS_PATH, "shacl": SHAPES_PATH, "knowledge_handbook": HANDBOOK_PATH,
        "guardrail_rules": GUARDRAIL_RULES_PATH,
    }
    return {
        "read_only": True,
        "physical_schema": schema,
        "metrics": _metric_catalog(registry),
        "dimensions": _dimension_catalog(registry, ontology),
        "enums": _enum_catalog(registry, ontology),
        "ontology": {**ontology, "turtle_source": ontology_assets[2], "obda_mappings": ontology_assets[1],
                     "shacl": {"rules": _shacl_rules(shapes), "source": shapes}},
        "l3_knowledge": knowledge_catalog(),
        "l4_guardrails": load_guardrail_rules(),
        "files": {
            name: {"path": path.relative_to(PROJECT_ROOT).as_posix(),
                   "updated_at": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()}
            for name, path in files.items()
        },
    }


def lab_eval_overview() -> dict:
    history = load_json(EVAL_HISTORY_PATH)
    benchmark = load_json(BENCHMARK_PATH)
    reports, missing = {}, []
    route_report_files = {
        "l2": "phase2_l1_l2_report.json", "l3": "phase3_l1_l2_l3_report.json", "l4": "phase4_full_report.json",
    }
    for key, filename in (("round0", "baseline_text2sql_report.json"),
                          ("l0", "baseline_text2sql_report_v2.json"),
                          ("l1", "phase1_metric_layer_report.json"),
                          *route_report_files.items()):
        path = EVAL_RUNS_DIR / filename
        reports[key] = load_json(path) if path.exists() else None
        if reports[key] is None and key not in ("l3", "l4"):
            missing.append(filename)
        elif key in ("round0", "l0"):
            for record in reports[key]["records"]:
                record.setdefault("route_layer", L0)
    rounds = list(history["rounds"])
    for key, round_id, changes, summary, details in (
        ("l2", "Round 2 (L1 + L2)",
         "启用 L2 后，路由依次尝试 L1、L2、L0。",
         "在指标层未命中时尝试本体 OBDA，支持跨表查询与扇出控制。",
         "逐题结果保留实际路由、SQL 与本体引用。"),
        ("l3", "Round 3 (L1 + L2 + L3)",
         "启用 L3 后，路由依次尝试 L1、L2、L3、L0。",
         "加入手册混合检索，为纯制度问题和数与制度复合问题提供依据。",
         "逐题结果保留实际路由、SQL 与手册引用。"),
        ("l4", "Round 4 (L1–L5)",
         "先过 L4，再尝试 L1、L2、L3 和 L0。L5 在 L0 执行异常时最多重试一次。",
         "新增前置拒答、业务澄清和 L0 自纠错。",
         "逐题结果保留护栏命中、澄清选项、反思轨迹和证据链。"),
    ):
        report = reports[key]
        if report is None:
            continue
        path = EVAL_RUNS_DIR / route_report_files[key]
        metric_fields = ("l1_hit_rate", "l2_hit_rate", "l3_hit_rate")
        if key == "l4":
            metric_fields += ("l4_clarify_count", "l4_reject_count", "l5_retry_count",
                              "clarification_f1", "security_violation_count")
        report_metrics = {field: report[field] for field in metric_fields if field in report}
        for item in rounds:
            if Path(item.get("report_file", "")).name == path.name:
                item.update(report_metrics)
                break
        else:
            rounds.append({
                "round_id": round_id,
                "report_file": path.relative_to(PROJECT_ROOT).as_posix(),
                "total": report["total"], "passed": report["passed"],
                "overall_accuracy": report["overall_accuracy"], "by_category": report["by_category"],
                **report_metrics, "delta_summary": summary, "changes_from_prev": changes, "core_summary": details,
            })
    indexes = {key: {record["id"]: record for record in (report or {}).get("records", [])}
               for key, report in reports.items()}
    questions = [{**question, **{key: indexes[key].get(question["id"]) for key in ("l0", "l1", "l2", "l3", "l4")}}
                 for question in benchmark["questions"]]
    return {"rounds": rounds, "benchmark": benchmark, "reports": reports,
            "questions": questions, "missing_reports": missing,
            "comparison_note": "历史 L0 为 45 题，当前基准与 L1 为 46 题；未出现在报告中的题目显示为未评测。各轮按原始分母展示，复判含评分与快照修订，不等同于纯插件增益。"}


def parse_plugins(value) -> PluginConfig:
    names = {field.name for field in fields(PluginConfig)}
    if isinstance(value, list):
        if not all(isinstance(name, str) and name in names for name in value):
            raise ValueError("插件列表包含未知槽位。")
        value = dict.fromkeys(value, True)
    if not isinstance(value, dict) or any(name not in names for name in value):
        raise ValueError("plugins 必须是插件名列表或开关对象。")
    if any(type(enabled) is not bool for enabled in value.values()):
        raise ValueError("插件开关必须为布尔值。")
    ready = [slot["id"] for slot in PLUGIN_SLOTS if slot["status"] == "ready"]
    if any(enabled and name not in ready for name, enabled in value.items()):
        raise ValueError(f"该插件尚待解锁，当前支持 {'、'.join(ready)}。")
    return PluginConfig(**value)


def validate_lab_question(payload: dict) -> tuple[str, str]:
    question = payload.get("question")
    if not isinstance(question, str) or not question.strip() or len(question) > 4000:
        raise ValueError("question 必须是 1–4000 字的非空文本。")
    as_of = payload.get("as_of", "2025-07-15")
    if not isinstance(as_of, str) or len(as_of) != 10:
        raise ValueError("as_of 必须为 YYYY-MM-DD 日期。")
    try:
        if date.fromisoformat(as_of).isoformat() != as_of:
            raise ValueError("非标准日期格式")
    except ValueError:
        raise ValueError("as_of 必须为有效的 YYYY-MM-DD 日期。") from None
    return question.strip(), as_of


def lab_metrics_v2(catalog, mappings):
    lineage = compute_lineage(catalog)
    tables = [
        {"table_name": entry["table"], "name": entry["name"], "domain_id": entry["domain_id"],
         "columns": list(entry["fields"].values()), "primary_key": entry["primary_key"]}
        for entry in mappings["classes"].values()
    ]
    return {**catalog, "ok": True,
            "metrics": [{**metric, **lineage["by_metric"][metric["metric_id"]]} for metric in catalog["metrics"]],
            "lineage": lineage, "physical_tables": tables}


def lab_metadata_v2(catalog, mappings, graph, validation):
    metrics = lab_metrics_v2(catalog, mappings)
    tables = [{**table, "row_count": validation["row_counts"][table["table_name"]]}
              for table in metrics.pop("physical_tables")]
    dictionary_path = PROJECT_ROOT / "docs" / "data_dictionary_v2.md"
    paths = (V2_GOVERNANCE.db_path, V2_GOVERNANCE.catalog_path, MAPPINGS_V2_PATH, ONTOLOGY_V2_PATH,
             SHAPES_V2_PATH, dictionary_path)
    if V2_GOVERNANCE.export_path.exists():
        paths += (V2_GOVERNANCE.export_path,)
    assets = {path.name: {"filename": path.name,
                          "updated_at": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()}
              for path in paths}
    dictionary = {"filename": dictionary_path.name, "table_count": len(tables),
                  "field_count": sum(node["field_count"] for node in graph["nodes"]),
                  "field_stats": {status: sum(node["field_stats"][status] for node in graph["nodes"])
                                  for status in ("active", "deprecated", "sensitive")},
                  "tables": [{"table_name": node["table"], "name": node["name"],
                              "description": node["description"]} for node in graph["nodes"]]}
    return {"ok": True, "business_period": catalog["business_period"], "physical_tables": tables,
            "physical_relations": [edge["foreign_key"] for edge in graph["edges"]
                                   if edge["relation_kind"] == "foreign_key_1n" and edge["cardinality"] == "1:N"],
            "metric_catalog": metrics, "ontology_graph": graph, "validation": validation,
            "data_dictionary": dictionary, "asset_files": assets}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def send_json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8", errors="backslashreplace")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self._is_v2_path():
            return self._dispatch_v2("GET")
        parsed = urlparse(self.path)
        readers = {"/api/lab/assets": lab_assets, "/api/lab/eval-overview": lab_eval_overview,
                   "/api/lab/metadata": lab_metadata, "/api/model-status": config_status}
        if parsed.path in readers:
            try:
                return self.send_json(readers[parsed.path]())
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, SyntaxError):
                return self.send_json({"ok": False, "message": "本地文件读取失败，请检查文件完整性。"}, 500)
        if parsed.path == "/api/lab/llm-logs":
            params = parse_qs(parsed.query)
            layer = params.get("layer", [None])[0]
            layer = {"L3": L3, "L5": L5_RETRY}.get(layer, layer)
            status = params.get("status", [None])[0]
            try:
                limit = int(params.get("limit", ["100"])[0])
                if not 0 <= limit <= sys.maxsize or layer not in (None, "L0", "L1", "L2", *LAYERS, L3, L5_RETRY) or status not in (None, *LOG_STATUSES):
                    raise ValueError
            except ValueError:
                return self.send_json({"ok": False, "message": "请检查 limit、调用层级与状态筛选。"}, 400)
            try:
                return self.send_json({"logs": load_recent_llm_logs(limit, layer, status)})
            except OSError:
                return self.send_json({"ok": False, "message": "本地审计日志读取失败。"}, 500)
        governance_assets = {
            "/v2_governance.js": (WEB_DIR / "v2_governance.js", "text/javascript; charset=utf-8"),
            "/v2_governance.css": (WEB_DIR / "v2_governance.css", "text/css; charset=utf-8"),
        }
        if parsed.path in governance_assets and not parsed.params:
            file, content_type = governance_assets[parsed.path]
            try:
                content = file.read_bytes()
            except FileNotFoundError:
                return self.send_error(404)
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(content)
            return
        if parsed.path in ["/", "/index.html"]:
            content = (WEB_DIR / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return
        self.send_error(404)

    def do_POST(self):
        if self._is_v2_path():
            return self._dispatch_v2("POST")
        path = urlparse(self.path).path
        if path not in ("/api/lab/query", "/api/lab/compare"):
            return self.send_error(404)
        try:
            if self.headers.get("Transfer-Encoding"):
                raise ValueError("请求必须使用 Content-Length。")
            length = int(self.headers.get("Content-Length", "0"))
            if length < 1 or length > MAX_BODY_BYTES:
                raise ValueError("请求内容长度不合适。")

            def reject_constant(_value):
                raise ValueError("请求包含非法 JSON 数值。")

            payload = json.loads(self.rfile.read(length).decode("utf-8"), parse_constant=reject_constant)
            if not isinstance(payload, dict):
                raise ValueError("请求必须是 JSON 对象。")
            question, as_of = validate_lab_question(payload)
            if path.endswith("/query"):
                plugins = parse_plugins(payload.get("plugins", {}))
            else:
                left_plugins = parse_plugins(payload.get("left_plugins", {}))
                right_plugins = parse_plugins(payload.get("right_plugins", {"metric_layer": True}))
        except (ValueError, UnicodeDecodeError, RecursionError):
            return self.send_json({"ok": False, "stage": "input", "message": "请求无效：请检查 JSON、请求长度、非空 question、插件开关及日期。", "steps": []}, 400)

        try:
            if path.endswith("/query"):
                result = run_query(question, plugins, as_of)
            else:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    left = pool.submit(run_query, question, left_plugins, as_of)
                    right = pool.submit(run_query, question, right_plugins, as_of)
                    result = {"question": question, "left": left.result(), "right": right.result()}
            return self.send_json(result)
        except Exception:
            return self.send_json({"ok": False, "message": "问数执行失败，请检查本地模型配置与服务状态。"}, 500)

    def do_PUT(self):
        if self._is_v2_path():
            return self._dispatch_v2("PUT")
        self.send_error(501, "Unsupported method ('PUT')")

    def do_DELETE(self):
        if self._is_v2_path():
            return self._dispatch_v2("DELETE")
        self.send_error(501, "Unsupported method ('DELETE')")

    def _is_v2_path(self):
        path = self.path.partition("?")[0]
        return path == V2_API or path.startswith(V2_API + "/")

    def _v2_local_request(self):
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or not re.fullmatch(r"(?:127\.0\.0\.1|localhost)(?::[0-9]{1,5})?", hosts[0], re.I):
            return False
        hostname, _, port = hosts[0].lower().partition(":")
        port = int(port) if port else 80
        if not 1 <= port <= 65535 or self.headers.get_all("X-Lab-Request") != ["1"]:
            return False
        for header in ("Origin", "Referer"):
            values = self.headers.get_all(header, [])
            if not values:
                continue
            if len(values) != 1 or re.search(r"[\s\\]", values[0]):
                return False
            try:
                address = urlparse(values[0])
                if (address.scheme != "http" or address.hostname != hostname
                        or (80 if address.port is None else address.port) != port
                        or address.username is not None or address.password is not None
                        or not re.fullmatch(r"(?:127\.0\.0\.1|localhost)(?::[0-9]{1,5})?", address.netloc, re.I)
                        or header == "Origin" and (address.path or address.params or address.query or address.fragment)):
                    return False
            except ValueError:
                return False
        return True

    def _v2_body(self, optional=False):
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get_all("Transfer-Encoding") is not None or len(lengths) > 1:
            raise GovernanceError("请求必须使用单个有效的 Content-Length。")
        if optional and not lengths:
            return {}
        if not lengths or not re.fullmatch(r"[0-9]{1,6}", lengths[0]):
            raise GovernanceError("请求须提供有效的 Content-Length。")
        length = int(lengths[0])
        if optional and length == 0:
            return {}
        if not 1 <= length <= MAX_BODY_BYTES:
            raise GovernanceError("请求体长度超出允许范围。")
        if len(self.headers.get_all("Content-Type", [])) != 1 or self.headers.get_content_type() != "application/json":
            raise GovernanceError("有请求体时 Content-Type 必须为 application/json。")

        def reject_constant(_value):
            raise ValueError("非法数值")

        def parse_float(value):
            parsed = float(value)
            if not math.isfinite(parsed):
                reject_constant(value)
            return parsed

        def unique_keys(pairs):
            payload = dict(pairs)
            if len(payload) != len(pairs):
                raise ValueError("请求包含重复字段")
            return payload

        body = self.rfile.read(length)
        try:
            if len(body) != length:
                raise ValueError("请求体长度不符")
            payload = json.loads(body.decode("utf-8"), parse_constant=reject_constant,
                                 parse_float=parse_float, object_pairs_hook=unique_keys)
        except (ValueError, RecursionError) as exc:
            raise GovernanceError("请求体必须为合法的 UTF-8 JSON。") from exc
        if not isinstance(payload, dict):
            raise GovernanceError("请求体必须是 JSON 对象。")
        return payload

    def _dispatch_v2(self, method):
        path, _, query = self.path.partition("?")
        try:
            if method in ("POST", "PUT", "DELETE") and not self._v2_local_request():
                return self.send_json({"ok": False, "message": "此操作要求本机同源和 X-Lab-Request 请求头。"}, 403)
            if path == f"{METRICS_V2}/export" and method in ("GET", "POST"):
                if query or method == "POST" and self._v2_body(optional=True):
                    raise GovernanceError("导出接口无需参数。")
                return self.send_json(V2_GOVERNANCE.export(write=method == "POST"))
            if method == "GET" and path == METRICS_V2:
                return self.send_json(lab_metrics_v2(V2_GOVERNANCE.read(), read_mappings()))
            validate = method == "POST" and path == f"{V2_API}/ontology/validate"
            metadata = method == "GET" and path == f"{V2_API}/metadata"
            if validate or metadata:
                if validate and self._v2_body(optional=True):
                    raise GovernanceError("本体校验请求无需提供参数。")
                catalog = V2_GOVERNANCE.read()
                mappings = read_mappings()
                with closing(open_readonly_db(V2_GOVERNANCE.db_path)) as conn:
                    validation = latest_validation(conn, db_path=V2_GOVERNANCE.db_path, refresh=validate)
                    graph = build_ontology_graph_v2(conn, catalog, validation=validation, mappings=mappings)
                if metadata:
                    return self.send_json(lab_metadata_v2(catalog, mappings, graph, validation))
                return self.send_json({**validation, "ontology_graph": graph})
            if method == "POST" and path == f"{METRICS_V2}/preview":
                return self.send_json(V2_GOVERNANCE.preview(self._v2_body()))
            if method == "POST" and path == METRICS_V2:
                return self.send_json(V2_GOVERNANCE.save(self._v2_body()), 201)
            if method in ("PUT", "DELETE") and path.startswith(METRICS_V2 + "/"):
                metric_id = path[len(METRICS_V2) + 1:]
                if not METRIC_ID.fullmatch(metric_id):
                    raise GovernanceError("请求路径中的指标 ID 无效。")
                payload = self._v2_body()
                expected = payload.pop("expected_revision", None)
                if method == "PUT":
                    return self.send_json(V2_GOVERNANCE.save(payload, metric_id, expected_revision=expected))
                if payload:
                    raise GovernanceError("删除请求只接受 expected_revision。")
                return self.send_json(V2_GOVERNANCE.delete(metric_id, expected_revision=expected))
            return self.send_json({"ok": False, "message": "v2 接口路径不存在。"}, 404)
        except GovernanceError as exc:
            payload = {"ok": False, "message": str(exc)}
            if isinstance(exc, DependencyError):
                payload["blocked_by"] = exc.blocked_by
            return self.send_json(payload, exc.status)
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, SyntaxError, ParserError, RecursionError):
            return self.send_json({"ok": False, "message": "v2 资产读取或校验失败，请检查本地文件完整性。"}, 500)


def main(argv=None):
    parser = argparse.ArgumentParser(description="借贷 AI 问数 · DataAgent 插件化消融实验台")
    parser.add_argument("--port", type=int, default=8765, help="本地监听端口（默认 8765；0 表示临时端口）")
    parser.add_argument("--no-browser", action="store_true", help="禁用自动打开浏览器")
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("--port 必须在 0–65535 之间")
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    url = f"http://127.0.0.1:{server.server_port}"
    print(f"借贷 AI 问数实验台已启动：{url}", flush=True)
    print("按 Ctrl+C 停止")
    if not args.no_browser:
        try:
            webbrowser.open(url)
        except Exception:
            print(f"浏览器自动打开失败，请手动访问 {url}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
