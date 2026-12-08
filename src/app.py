from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
import sys
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from dataclasses import fields
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from rdflib.exceptions import ParserError

from blind_eval_runner import BLIND_EVAL_MANAGER, BlindRunnerError, MAX_BLIND_BODY_BYTES
from eval_isolation import blind_summary, is_blind_benchmark
from llm_audit import L0, LAYERS, LOG_STATUSES, load_recent_llm_logs
from metric_governance_v2 import DependencyError, GovernanceError, METRIC_ID, MetricGovernance, compute_lineage
from model_intent_adapter import config_status, save_model_config, test_model_connection
from ontology_governance_v2 import OntologyGovernance
from plugins.semantic_router import load_intent_examples
from project_paths import (
    DB_V2_PATH, DEFAULT_AS_OF, EVAL_DIR, EVAL_HISTORY_PATH, EVAL_RUNS_DIR, GUARDRAILS_DIR, KNOWLEDGE_DIR,
    INTENT_EXAMPLES_PATH, MAPPINGS_V2_PATH, ONTOLOGY_V2_PATH, PROJECT_ROOT, SHAPES_V2_PATH, WEB_DIR,
)
from security_policy_v2 import sensitive_column_names

MAX_BODY_BYTES = 65536
V2_API = "/api/lab/v2"
METRICS_V2 = f"{V2_API}/metrics"
V2_GOVERNANCE = MetricGovernance()
ONTOLOGY_V2 = f"{V2_API}/ontology"
V2_ONTOLOGY = OntologyGovernance()
HANDBOOK_V2_PATH = KNOWLEDGE_DIR / "lending_policy_handbook_v2.md"
GUARDRAIL_RULES_PATH = GUARDRAILS_DIR / "guardrail_rules.json"
LOG_LAYER_ALIASES = {"L3": "L3_hybrid_rag", "L5": "L5_agent_retry"}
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


_ATTRIBUTION_RUNS_GLOB = "attribution_probes_*.json"
_DEV_AGGREGATES = (
    "total", "passed", "overall_accuracy", "accuracy", "by_category", "category_scores",
    "run_count", "pass_rate_mean", "pass_rate_min", "pass_rate_max", "pass_rate_std", "consistent_pass_count",
    "stability", "multi_run_stability", "coverage", "coverage_rate", "over_clarification_rate",
    "error_attribution", "error_attribution_distribution", "error_distribution",
    "business_error_attribution", "execution_symptom_attribution", "scoring_mode",
    "tokens", "total_tokens", "token_usage", "llm_call_count", "latency_ms", "avg_latency_ms", "p50_latency_ms",
    "p95_latency_ms", "total_latency_ms", "total_duration_sec",
)
_DEV_ROUTE_METRICS = ("l1_hit_rate", "l2_hit_rate", "l3_hit_rate", "l4_clarify_count", "l4_reject_count",
                      "l5_retry_count", "clarification_f1", "security_violation_count")


def _v2_report_kind(path: Path, report: dict) -> str | None:
    if is_blind_benchmark(report=report, report_path=path):
        return "test"
    if str(report.get("benchmark_version", "")).lower().startswith(("2", "v2")) or path.name.startswith(("v2_dev_", "dev_v2_")):
        return "dev"
    return None


def _read_eval_report(path: Path, *, directory: Path | None = None) -> dict | None:
    if not path.resolve().is_relative_to((directory or EVAL_RUNS_DIR).resolve()):
        return None
    try:
        report = load_json(path)
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    return report if isinstance(report, dict) else None


_SAFE_BLIND_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?$")
_SAFE_BLIND_VERSION = re.compile(r"^[A-Za-z0-9._-]{1,32}$")


def _blind_run(report: dict, *, round_id: str | None = None) -> dict:
    run = {"round_id": round_id} if round_id is not None else {}
    if type(report.get("run")) is int:
        run["run"] = report["run"]
    for key in ("date", "as_of"):
        value = report.get(key)
        if isinstance(value, str) and _SAFE_BLIND_DATE.fullmatch(value.strip()):
            run[key] = value.strip()
    version = report.get("benchmark_version")
    if type(version) is int:
        run["benchmark_version"] = version
    elif isinstance(version, str) and _SAFE_BLIND_VERSION.fullmatch(version.strip()):
        run["benchmark_version"] = version.strip()
    run.update(blind_summary(report))
    runs = report.get("runs")
    if isinstance(runs, dict):
        runs = list(runs.values())
    if isinstance(runs, list):
        run["runs"] = [_blind_run(item) for item in runs if isinstance(item, dict)]
    return run


def _dev_record_index(report: dict) -> dict:
    by_id = {}
    for run in [report, *report.get("runs", [])]:
        for record in run.get("records", []):
            if "id" in record:
                by_id.setdefault(record["id"], record)
    return by_id


def _v2_eval_overview(reports: dict, test_runs: list) -> tuple[dict, dict]:
    registered = EVAL_DIR / "dev_benchmark_v2.json"
    benchmark = (load_json(registered) if registered.is_file()
                 and registered.resolve() == EVAL_DIR.resolve() / registered.name else None)
    indexes = {key: _dev_record_index(report) for key, report in reports.items()}
    if benchmark is None and reports:
        questions_by_id = {}
        categories = {}
        for records in indexes.values():
            for question_id, record in records.items():
                if "category" in record:
                    categories[record["category"]] = None
                if "question" not in record:
                    continue
                questions_by_id.setdefault(question_id, {field: record[field] for field in (
                    "id", "question", "category", "pitfall_tag", "expected_behavior", "expected_answer_type",
                    "expected_value", "ground_truth_sql",
                ) if field in record})
        first_report = next(iter(reports.values()))
        benchmark = {"version": first_report.get("benchmark_version", "2.0"), "as_of": first_report.get("as_of"),
                     "categories": list(categories), "questions": list(questions_by_id.values())}
    rounds = []
    for key, report in reports.items():
        rounds.append({"round_id": report.get("round_id", key), "report_key": key,
                       "report_file": f"eval/runs/{key}.json",
                       **{field: report[field] for field in (*_DEV_AGGREGATES, "date", "enabled_plugins", "changes_from_prev",
                                                           "delta_summary", "core_summary", *_DEV_ROUTE_METRICS)
                          if field in report}})
    questions = [{**question, **{key: index.get(question["id"]) for key, index in indexes.items()}}
                 for question in (benchmark or {}).get("questions", [])]
    dev = {"rounds": rounds, "benchmark": benchmark, "reports": reports, "questions": questions, "missing_reports": [],
           "comparison_note": "按 v2.0 各轮评测展示实际路由与评分。" if reports
           else "等待接入 Claude 制定的 v2.0 开发集并运行首版评测。"}
    test_eval = {"runs": test_runs, "blind_mode": True,
                 "note": "外部测试集盲测结果区仅展示汇总得分、覆盖率、错误归因及 Token 与时延。"}
    return dev, test_eval


def _attribution_eval_overview() -> dict:
    path = EVAL_DIR / "dev_attribution_probes_v2.json"
    definition = (_read_eval_report(path, directory=EVAL_DIR)
                  if path.resolve() == EVAL_DIR.resolve() / path.name else None) or {}
    metadata = {key: definition.get(key) for key in ("version", "as_of")}
    probes, labels = {}, {}
    probe_fields = ("question", "intent", "expected_findings", "must_not", "evidence")

    def merge_probe(item):
        probe_id = item.get("id") if isinstance(item, dict) else None
        if not isinstance(probe_id, str) or not probe_id:
            return None
        probe = probes.setdefault(probe_id, {"id": probe_id, "runs": {}})
        for key in probe_fields:
            if key in item:
                probe.setdefault(key, item[key])
        return probe

    registered_probes = definition.get("probes")
    allowed_ids = None
    if isinstance(registered_probes, list):
        for item in registered_probes:
            merge_probe(item)
        allowed_ids = set(probes)
    for path in sorted(EVAL_RUNS_DIR.glob(_ATTRIBUTION_RUNS_GLOB)):
        report = _read_eval_report(path)
        if (report is None or not isinstance(report.get("results"), list)
                or _v2_report_kind(path, report) == "test"):
            continue
        for key, value in metadata.items():
            if value is None:
                metadata[key] = report.get(key)
        for item in report["results"]:
            if not isinstance(item, dict):
                continue
            if allowed_ids is not None and item.get("id") not in allowed_ids:
                continue
            probe = merge_probe(item)
            if probe is None or not isinstance(item.get("runs"), dict):
                continue
            for label, run in item["runs"].items():
                if isinstance(run, dict) and not is_blind_benchmark(report=run):
                    labels[label] = None
                    probe["runs"][label] = run
    probe_ids = list(probes)
    probe_label = f"{probe_ids[0]}–{probe_ids[-1]}" if len(probe_ids) > 1 else next(iter(probes), "")
    return {**metadata, "probes": list(probes.values()), "run_labels": list(labels),
            "probe_ids": probe_ids, "probe_count": len(probe_ids), "probe_label": probe_label,
            "note": "按期望发现要点与禁踩红线逐题定性验收。"}


def lab_eval_overview() -> dict:
    history = load_json(EVAL_HISTORY_PATH)
    seed = EVAL_DIR / "dev_benchmark_seed.json"
    benchmark = load_json(seed if seed.exists() else EVAL_DIR / "benchmark_v1.json")
    reports, missing = {}, []
    route_report_files = {
        "l2": "phase2_l1_l2_report.json", "l3": "phase3_l1_l2_l3_report.json", "l4": "phase4_full_report.json",
    }
    for key, filename in (("round0", "baseline_text2sql_report.json"),
                          ("l0", "baseline_text2sql_report_v2.json"),
                          ("l1", "phase1_metric_layer_report.json"),
                          *route_report_files.items()):
        path = EVAL_RUNS_DIR / filename
        report = _read_eval_report(path)
        reports[key] = report if report and _v2_report_kind(path, report) != "test" else None
        if reports[key] is None and key not in ("l3", "l4"):
            missing.append(filename)
        elif key in ("round0", "l0"):
            for record in reports[key]["records"]:
                record.setdefault("route_layer", L0)
    rounds = [round_ for round_ in history["rounds"]
              if not Path(round_.get("report_file") or "").match(_ATTRIBUTION_RUNS_GLOB)]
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
        metric_fields = _DEV_ROUTE_METRICS if key == "l4" else _DEV_ROUTE_METRICS[:3]
        report_metrics = {field: report[field] for field in metric_fields if field in report}
        for item in rounds:
            if Path(item.get("report_file", "")).name == path.name:
                item.update(report_metrics)
                break
        else:
            rounds.append({
                "round_id": round_id,
                "report_file": f"eval/runs/{path.name}",
                "total": report["total"], "passed": report["passed"],
                "overall_accuracy": report["overall_accuracy"], "by_category": report["by_category"],
                **report_metrics, "delta_summary": summary, "changes_from_prev": changes, "core_summary": details,
            })
    known_reports = {"baseline_text2sql_report.json", "baseline_text2sql_report_v2.json",
                     "phase1_metric_layer_report.json", *route_report_files.values()}
    # 兼容历史引用和旧开发集命名，v2 报告单独归类。
    referenced = {Path(round_["report_file"]).name for round_ in rounds if round_.get("report_file")}
    v2_reports, test_runs = {}, []
    for path in sorted(EVAL_RUNS_DIR.glob("*.json")):
        if path.name in known_reports or path.match(_ATTRIBUTION_RUNS_GLOB):
            continue
        report = _read_eval_report(path)
        if report is None:
            continue
        kind = _v2_report_kind(path, report)
        if kind == "test":
            run = _blind_run(report, round_id=path.stem)
            run["report_file"] = f"eval/runs/{path.name}"
            test_runs.append(run)
        elif kind == "dev":
            v2_reports[path.stem] = report
        elif path.name in referenced or path.name.startswith("dev_"):
            reports[path.stem] = report
            if path.name not in referenced:
                rounds.append({"round_id": report.get("round_id", path.stem),
                               "report_file": f"eval/runs/{path.name}",
                               **{field: report[field] for field in ("total", "passed", "overall_accuracy", "by_category")
                                  if field in report}})
    missing.extend(filename for filename in sorted(referenced - known_reports)
                   if filename.endswith(".json") and not (EVAL_RUNS_DIR / filename).exists())
    indexes = {key: {record["id"]: record for record in (report or {}).get("records", [])}
               for key, report in reports.items()}
    questions = [{**question, **{key: indexes[key].get(question["id"]) for key in ("l0", "l1", "l2", "l3", "l4")}}
                 for question in benchmark["questions"]]
    dev_eval = {"rounds": rounds, "benchmark": benchmark, "reports": reports,
                "questions": questions, "missing_reports": missing,
                "comparison_note": "历史 L0 为 45 题，当前基准与 L1 为 46 题；未出现在报告中的题目显示为未评测。"
                                   "各轮按原始分母展示，复判含评分与快照修订，不等同于纯插件增益。"}
    v2_dev, test_eval = _v2_eval_overview(v2_reports, test_runs)
    return {**dev_eval, "dev_eval": dev_eval, "test_eval": test_eval,
            "default_version": "v2.0" if v2_dev["rounds"] or test_runs else "v1.0",
            "versions": {"v1.0": {"label": "v1.0（历史归档）", "has_test_eval": False, "dev_eval": dev_eval},
                         "v2.0": {"label": "v2.0（当前演进）", "has_test_eval": True,
                                  "dev_eval": v2_dev, "test_eval": test_eval,
                                  "attribution_eval": _attribution_eval_overview()}}}


def parse_plugins(value):
    from pipeline_engine import PluginConfig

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
    as_of = payload.get("as_of", DEFAULT_AS_OF)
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


def _knowledge_v2():
    source = HANDBOOK_V2_PATH.read_text(encoding="utf-8")
    introduction, *blocks = re.split(r"(?m)^## ", source)
    sections = []
    keywords = re.compile(r"(?m)^- 检索关键词[：:]([^\n]*)$")
    for block in blocks:
        heading, _, body = block.partition("\n")
        match = re.fullmatch(r"\[([^\]]+)\]\s+(.+)", heading.strip())
        section_id, title = match.groups() if match else (heading.strip(), heading.strip())
        match_keywords = keywords.search(body)
        sections.append({"id": section_id, "doc_id": section_id, "title": title,
                         "heading": heading.strip(), "content": keywords.sub("", body).strip(),
                         "keywords": re.split(r"\s*[、，,]\s*", match_keywords[1].strip()) if match_keywords else []})
    return {"title": source.splitlines()[0].removeprefix("# "), "intro": introduction.strip(),
            "source": HANDBOOK_V2_PATH.relative_to(PROJECT_ROOT).as_posix(), "markdown": source,
            "sections": sections, "chapters": sections, "chunk_count": len(sections)}


def lab_metadata_v2(catalog, workspace):
    graph, validation = workspace["graph"], workspace["validation"]
    mappings = json.loads(workspace["sources"]["obda_json"])
    metrics = lab_metrics_v2(catalog, mappings)
    tables = [{**table, "row_count": validation["row_counts"].get(table["table_name"], 0)}
              for table in metrics.pop("physical_tables")]
    dictionary_path = PROJECT_ROOT / "docs" / "data_dictionary_v2.md"
    paths = (DB_V2_PATH, V2_GOVERNANCE.catalog_path, MAPPINGS_V2_PATH, ONTOLOGY_V2_PATH,
             SHAPES_V2_PATH, dictionary_path, HANDBOOK_V2_PATH, GUARDRAIL_RULES_PATH, INTENT_EXAMPLES_PATH)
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
    guardrails = load_json(GUARDRAIL_RULES_PATH)
    guardrails["sensitive_columns"] = sorted(sensitive_column_names(mappings))
    guardrails["data_period"] = {key: catalog["business_period"][f"{key}_date"][:7] for key in ("start", "end")}
    return {"ok": True, "default_as_of": DEFAULT_AS_OF, "business_period": catalog["business_period"],
            "physical_tables": tables,
            "physical_relations": [edge["foreign_key"] for edge in graph["edges"]
                                   if edge["is_physical_fk"] and edge["cardinality"] == "1:N"],
            "metric_catalog": metrics, "ontology_graph": graph, "validation": validation,
            "data_dictionary": dictionary, "asset_files": assets,
            "ontology_revision": workspace["revision"], "ontology_drift": workspace["drift"],
            "shacl_rules": workspace["shacl_rules"], "ontology_sources": workspace["sources"],
            "v2_knowledge": _knowledge_v2(), "v2_guardrails": guardrails,
            "v2_router_examples": load_intent_examples()}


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
        readers = {"/api/lab/eval-overview": lab_eval_overview, "/api/model-status": config_status}
        if parsed.path in readers:
            try:
                result = readers[parsed.path]()
                if parsed.path == "/api/model-status":
                    result["default_as_of"] = DEFAULT_AS_OF
                return self.send_json(result)
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, SyntaxError):
                return self.send_json({"ok": False, "message": "本地文件读取失败，请检查文件完整性。"}, 500)
        if parsed.path == "/api/lab/llm-logs":
            params = parse_qs(parsed.query)
            layer = params.get("layer", [None])[0]
            layer = LOG_LAYER_ALIASES.get(layer, layer)
            status = params.get("status", [None])[0]
            try:
                limit = int(params.get("limit", ["100"])[0])
                if not 0 <= limit <= sys.maxsize or layer not in (None, "L0", "L1", "L2", *LAYERS, *LOG_LAYER_ALIASES.values()) or status not in (None, *LOG_STATUSES):
                    raise ValueError
            except ValueError:
                return self.send_json({"ok": False, "message": "请检查 limit、调用层级与状态筛选。"}, 400)
            try:
                return self.send_json({"logs": load_recent_llm_logs(limit, layer, status)})
            except OSError:
                return self.send_json({"ok": False, "message": "本地审计日志读取失败。"}, 500)
        if parsed.path == "/api/lab/blind-eval/status":
            job_id = parse_qs(parsed.query).get("job_id", [None])[0]
            return self.send_json({"ok": True, "job": BLIND_EVAL_MANAGER.get_status(job_id)})
        if parsed.path == "/api/lab/blind-eval/details":
            if not self._check_v2_write_request():
                return self.send_json({"ok": False, "message": "此操作要求本机同源和 X-Lab-Request 请求头。"}, 403)
            job_id = parse_qs(parsed.query).get("job_id", [None])[0]
            try:
                return self.send_json({"ok": True, "details": BLIND_EVAL_MANAGER.get_details(job_id)})
            except BlindRunnerError as exc:
                return self.send_json({"ok": False, "message": str(exc)}, 404)
        if parsed.path == "/api/lab/blind-eval/export":
            if not self._check_v2_write_request():
                return self.send_json({"ok": False, "message": "此操作要求本机同源和 X-Lab-Request 请求头。"}, 403)
            params = parse_qs(parsed.query)
            job_id = params.get("job_id", [None])[0]
            mode = params.get("mode", ["summary"])[0]
            try:
                content, filename = BLIND_EVAL_MANAGER.export_excel_bytes(job_id, mode)
            except BlindRunnerError as exc:
                return self.send_json({"ok": False, "message": str(exc)}, 400)
            except Exception:
                return self.send_json({"ok": False, "message": "Excel 生成失败，请确认已安装 openpyxl。"}, 500)
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return
        governance_assets = {
            "/v2_governance.js": (WEB_DIR / "v2_governance.js", "text/javascript; charset=utf-8"),
            "/v2_governance.css": (WEB_DIR / "v2_governance.css", "text/css; charset=utf-8"),
            "/trace_inspector.js": (WEB_DIR / "trace_inspector.js", "text/javascript; charset=utf-8"),
            "/trace_inspector.css": (WEB_DIR / "trace_inspector.css", "text/css; charset=utf-8"),
            "/blind_eval.js": (WEB_DIR / "blind_eval.js", "text/javascript; charset=utf-8"),
            "/blind_eval.css": (WEB_DIR / "blind_eval.css", "text/css; charset=utf-8"),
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
        if path in ("/api/model-config", "/api/model-config/test"):
            if not self._check_v2_write_request():
                return self.send_json({"ok": False, "message": "此操作要求本机同源和 X-Lab-Request 请求头。"}, 403)
            try:
                payload = self._v2_body(optional=path.endswith("/test"))
                if path.endswith("/test"):
                    result = test_model_connection(payload or None)
                    return self.send_json(result, 200 if result.get("ok") else 400)
                status = save_model_config(payload)
                status["default_as_of"] = DEFAULT_AS_OF
                return self.send_json({"ok": True, **status})
            except (GovernanceError, ValueError) as exc:
                return self.send_json({"ok": False, "message": str(exc)}, 400)
            except OSError:
                return self.send_json({"ok": False, "message": "本地模型配置文件写入失败，请检查文件权限。"}, 500)
        if path in ("/api/lab/blind-eval/start", "/api/lab/blind-eval/cancel", "/api/lab/blind-eval/clear"):
            if not self._check_v2_write_request():
                return self.send_json({"ok": False, "message": "此操作要求本机同源和 X-Lab-Request 请求头。"}, 403)
            try:
                if path.endswith("/start"):
                    payload = self._v2_body(max_bytes=MAX_BLIND_BODY_BYTES)
                    plugins = parse_plugins(payload.get("plugins", {
                        "metric_layer": True, "ontology_obda": True, "hybrid_rag": True,
                        "guardrails": True, "agent_orchestrator": True,
                    }))
                    runs = payload.get("runs", 3)
                    save_summary = payload.get("save_summary", True)
                    if type(save_summary) is not bool:
                        raise BlindRunnerError("save_summary 必须为布尔值。")
                    job = BLIND_EVAL_MANAGER.start_job(payload.get("benchmark"), plugins, runs, save_summary=save_summary)
                    return self.send_json({"ok": True, "job": job})
                payload = self._v2_body(optional=True)
                job_id = payload.get("job_id")
                if job_id is not None and not isinstance(job_id, str):
                    raise BlindRunnerError("job_id 格式不正确。")
                if path.endswith("/cancel"):
                    return self.send_json({"ok": True, "job": BLIND_EVAL_MANAGER.cancel_job(job_id)})
                return self.send_json({"ok": True, "job": BLIND_EVAL_MANAGER.clear_details(job_id)})
            except (BlindRunnerError, GovernanceError, ValueError) as exc:
                return self.send_json({"ok": False, "message": str(exc)}, 400)
            except Exception:
                return self.send_json({"ok": False, "message": "盲测任务请求处理失败，请检查题集与服务状态。"}, 500)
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
        except ImportError:
            return self.send_json({"ok": False, "message": "v2 问数引擎尚未就绪。"}, 503)
        except (ValueError, UnicodeDecodeError, RecursionError):
            return self.send_json({"ok": False, "stage": "input", "message": "请求无效：请检查 JSON、请求长度、非空 question、插件开关及日期。", "steps": []}, 400)

        try:
            from pipeline_engine import run_query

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

    def _check_v2_write_request(self):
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

    def _v2_body(self, optional=False, *, max_bytes=MAX_BODY_BYTES):
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get_all("Transfer-Encoding") is not None or len(lengths) > 1:
            raise GovernanceError("请求必须使用单个有效的 Content-Length。")
        if optional and not lengths:
            return {}
        if not lengths or not re.fullmatch(r"[0-9]{1,9}", lengths[0]):
            raise GovernanceError("请求须提供有效的 Content-Length。")
        length = int(lengths[0])
        if optional and length == 0:
            return {}
        if not 1 <= length <= max_bytes:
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

    def _dispatch_ontology(self, method, path):
        service = V2_ONTOLOGY
        if method == "GET" and path == "":
            return self.send_json(service.get_ontology_workspace(V2_GOVERNANCE.read()))
        if method == "POST" and path in ("/discover", "/validate"):
            if self._v2_body(optional=True):
                raise GovernanceError("此接口无需参数。")
            if path == "/discover":
                return self.send_json(service.discover_schema_drift())
            workspace = service.get_ontology_workspace(V2_GOVERNANCE.read(), refresh=True)
            return self.send_json({**workspace["validation"], "ontology_graph": workspace["graph"]})
        if method == "POST" and path == "/rules/preview":
            return self.send_json(service.preview_rule(self._v2_body()))
        if method == "POST" and path in ("/relations", "/rules"):
            payload = self._v2_body()
            expected = payload.pop("expected_revision", None)
            create = service.create_relation if path == "/relations" else service.create_rule
            return self.send_json(create(payload, expected), 201)
        endpoints = {
            ("PUT", "classes"): service.update_class,
            ("PUT", "relations"): service.update_relation,
            ("DELETE", "relations"): service.delete_relation,
            ("PUT", "rules"): service.update_rule,
            ("DELETE", "rules"): service.delete_rule,
        }
        resource, _, identifier = path[1:].partition("/")
        handler = endpoints.get((method, resource))
        if handler and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,127}", identifier):
            payload = self._v2_body()
            expected = payload.pop("expected_revision", None)
            if method == "PUT":
                return self.send_json(handler(identifier, payload, expected))
            if payload:
                raise GovernanceError("删除请求只接受 expected_revision。")
            return self.send_json(handler(identifier, expected))
        return self.send_json({"ok": False, "message": "本体治理接口路径不存在。"}, 404)

    def _dispatch_v2(self, method):
        path, _, query = self.path.partition("?")
        try:
            if method in ("POST", "PUT", "DELETE") and not self._check_v2_write_request():
                return self.send_json({"ok": False, "message": "此操作要求本机同源和 X-Lab-Request 请求头。"}, 403)
            if path == f"{METRICS_V2}/export" and method in ("GET", "POST"):
                if query or method == "POST" and self._v2_body(optional=True):
                    raise GovernanceError("导出接口无需参数。")
                return self.send_json(V2_GOVERNANCE.export(write=method == "POST"))
            if method == "GET" and path == METRICS_V2:
                return self.send_json(lab_metrics_v2(V2_GOVERNANCE.read(), V2_ONTOLOGY.read_mappings()))
            if method == "GET" and path == f"{V2_API}/metadata":
                catalog = V2_GOVERNANCE.read()
                return self.send_json(lab_metadata_v2(catalog, V2_ONTOLOGY.get_ontology_workspace(catalog)))
            if path == ONTOLOGY_V2 or path.startswith(ONTOLOGY_V2 + "/"):
                return self._dispatch_ontology(method, path[len(ONTOLOGY_V2):])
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
