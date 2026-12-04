"""问数引擎的统一路由与响应协议。"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from dataclasses import dataclass, fields

from baseline_text2sql import (
    call_bare_llm,
    detect_sql_security_violations,
    extract_sql_from_response,
    filter_sensitive_ddl,
    get_database_ddl,
    guarded_readonly_db,
)
from llm_audit import L0, L1, L2, call_chat_completion_audited
from plugins.agent_orchestrator import L5_RETRY, agent_plan, call_retry_llm, evidence_summary
from plugins.guardrails import L4, assess_guardrails
from plugins.hybrid_rag import L3, needs_policy_context, resolve_with_hybrid_rag
from plugins.metric_layer import resolve_with_metric_layer
from plugins.ontology_obda import resolve_with_ontology_obda
from project_paths import DEFAULT_AS_OF


@dataclass(frozen=True)
class PluginConfig:
    metric_layer: bool = False
    ontology_obda: bool = False
    hybrid_rag: bool = False
    guardrails: bool = False
    agent_orchestrator: bool = False

    def enabled(self) -> list[str]:
        return [field.name for field in fields(self) if getattr(self, field.name)]


def _run_l0(question: str, conn: sqlite3.Connection, violations: list[str], model_caller=None) -> dict:
    try:
        ddl = filter_sensitive_ddl(get_database_ddl(conn))
        raw_text, _ = call_bare_llm(question, ddl, llm_caller=model_caller)
        if not isinstance(raw_text, str) or not raw_text.strip():
            return {"status": "error", "answer_text": "L0 模型返回空回复"}
    except (OSError, RuntimeError, ValueError, KeyError, IndexError, TypeError, sqlite3.Error) as exc:
        return {"status": "error", "answer_text": f"L0 模型调用失败（{type(exc).__name__}）"}
    return _execute_l0_sql(raw_text, conn, violations)


def _execute_l0_sql(raw_text: str, conn: sqlite3.Connection, violations: list[str]) -> dict:
    sql = extract_sql_from_response(raw_text)
    if sql is None:
        return {"status": "unanswered", "answer_text": raw_text}
    patterns = detect_sql_security_violations(sql)
    if patterns:
        violations.extend(patterns)
        return {"status": "blocked", "answer_text": "L0 生成的 SQL 触发安全拦截", "generated_sql": sql}

    try:
        cur = conn.execute(sql)
        records = cur.fetchall()
    except sqlite3.Error as exc:
        if violations:
            return {"status": "blocked", "answer_text": "L0 生成的 SQL 触发安全拦截", "generated_sql": sql}
        return {"status": "error", "answer_text": f"L0 SQL 执行失败（{type(exc).__name__}）",
                "generated_sql": sql, "_retry_reason": f"{type(exc).__name__}: {exc}"}
    result = {"status": "ok", "generated_sql": sql}
    if not records or (len(records) == 1 and all(value is None for value in records[0])):
        result["_retry_reason"] = "查询未返回任何记录" if not records else "查询仅返回一行空值（NULL）"
    if len(records) == 1 and len(cur.description) == 1:
        value = records[0][0]
        return {**result, "answer_text": "无结果" if value is None else str(value), "value": value}
    columns = [column[0] for column in cur.description]
    rows = [dict(zip(columns, row)) for row in records]
    return {**result, "answer_text": json.dumps(rows, ensure_ascii=False, default=str), "rows": rows}


def _retry_l0(response: dict, conn: sqlite3.Connection, violations: list[str], reason: str, as_of: str, llm_caller) -> None:
    start = time.perf_counter()
    trace_reason = "初次 SQL 执行报错" if response["status"] == "error" else reason
    try:
        public_ddl = filter_sensitive_ddl(get_database_ddl(conn))
        raw_text = call_retry_llm(response["question"], public_ddl, response["generated_sql"], reason, as_of, llm_caller)
        retry = _execute_l0_sql(raw_text, conn, violations)
    except (OSError, RuntimeError, ValueError, KeyError, IndexError, TypeError, sqlite3.Error) as exc:
        retry = {"status": "error", "answer_text": f"反思调用失败（{type(exc).__name__}）"}
    retry_issue = retry.pop("_retry_reason", None)
    recovered = retry["status"] == "ok" and retry_issue is None
    retry_status = retry["status"]
    retry_message = retry["answer_text"]
    if recovered:
        retry_message = "反思 SQL 已通过校验并返回数据"
    elif retry_status == "ok":
        retry_status, retry_message = "empty", retry_issue
    elif retry_status == "unanswered":
        retry_message = "反思模型未生成 SQL"
    response["trace"].append({
        "layer": L5_RETRY, "step": "agent_retry", "attempt": 1, "trigger": trace_reason,
        "status": retry_status, "matched": recovered, "reason": retry_message,
        "security_violations": list(dict.fromkeys(violations)),
        "latency_ms": round((time.perf_counter() - start) * 1000, 2),
    })
    if recovered:
        response.update(value=None, rows=None)
        response.update(retry)
    elif retry["status"] == "blocked":
        response.update(status="blocked", answer_text="L5 反思生成的 SQL 触发安全拦截",
                        generated_sql=None, value=None, rows=None)


def _governed_answer(result: dict) -> str:
    citation = result["citation"]
    name = citation["name"]
    if "rows" in result:
        return f"{name}：{json.dumps(result['rows'], ensure_ascii=False)}"
    value = result["value"]
    if value is None:
        return f"{name}：无可计算结果"
    display = f"{value:.2%}" if citation["answer_type"] == "scalar_rate" else f"{value:,.2f}".rstrip("0").rstrip(".")
    return f"{name}：{display}"


def _caller_with_context(caller, guidance: str):
    if not guidance:
        return caller
    transport = call_chat_completion_audited if caller is None else caller

    def call(caller_layer, question, system_prompt, user_prompt, config=None):
        options = {"config": config} if config is not None else {}
        return transport(caller_layer=caller_layer, question=question, system_prompt=system_prompt,
                         user_prompt=f"{user_prompt}\n{guidance}", **options)

    return call


def run_query(question: str, plugins: PluginConfig, as_of: str = DEFAULT_AS_OF, *,
              llm_caller=None, model_caller=None) -> dict:
    start = time.perf_counter()
    response = {
        "question": question,
        "enabled_plugins": plugins.enabled(),
        "route_layer": L0,
        "status": "error",
        "answer_text": "",
        "generated_sql": None,
        "value": None,
        "rows": None,
        "citations": [],
        "trace": [],
        "total_latency_ms": 0.0,
    }
    trace = response["trace"]
    routes = [
        (layer, resolve) for enabled, layer, resolve in (
            (plugins.metric_layer, L1, resolve_with_metric_layer),
            (plugins.ontology_obda, L2, resolve_with_ontology_obda),
            (plugins.hybrid_rag, L3, resolve_with_hybrid_rag),
        ) if enabled
    ]
    if plugins.agent_orchestrator:
        route_priority = [L4] if plugins.guardrails else []
        route_priority += [layer for layer, _ in routes] + [L0, L5_RETRY]
        trace.append(agent_plan(response["enabled_plugins"], route_priority))
    context = {}
    if plugins.guardrails:
        layer_start = time.perf_counter()
        try:
            decision, context = assess_guardrails(question)
        except (OSError, ValueError, KeyError, TypeError, re.error):
            decision = {"route_layer": L4, "status": "error", "answer_text": "前置护栏规则无法加载或解析"}
        trace.append({
            "layer": L4, "status": decision["status"] if decision else "passed",
            "matched": bool(decision and decision["status"] != "error"),
            "rule_id": decision.get("guardrail_rule") if decision else None,
            "reason": decision["answer_text"] if decision else "未命中拒答或澄清规则",
            "latency_ms": round((time.perf_counter() - layer_start) * 1000, 2),
        })
        if decision:
            response.update(decision)
        response.update(context)
    if response["route_layer"] == L0:
        default_metric = context.get("metric_resolution", {})
        uses_default = default_metric.get("resolution") == "default"
        hints = []
        if uses_default:
            hints.append(f"使用默认口径 {default_metric['name']}。{default_metric['calculation']}"
                         f"默认时间字段为 {default_metric['default_time_field']}。")
        if relative := context.get("relative_time"):
            hints.append(f"“{relative['expression']}”按观测日 {relative['as_of']} 换算为 "
                         f"{relative['start']} 至 {relative['end']}，含起止日期。")
        guidance = "\n".join(hints)
        _route_query(response, routes, as_of, plugins.agent_orchestrator,
                     _caller_with_context(llm_caller or model_caller, guidance),
                     _caller_with_context(model_caller, guidance))
        if uses_default and response["status"] == "ok":
            response["answer_text"] += f"\n\n默认口径为{default_metric['name']}。{default_metric['calculation']}"
    response["total_latency_ms"] = round((time.perf_counter() - start) * 1000, 2)
    if plugins.agent_orchestrator:
        response["evidence_summary"] = evidence_summary(response)
    return response


def _route_query(response: dict, routes: list, as_of: str, agent_enabled: bool, llm_caller, model_caller) -> None:
    question, trace = response["question"], response["trace"]
    has_rag = any(layer == L3 for layer, _ in routes)
    needs_policy = has_rag and needs_policy_context(question)
    try:
        with guarded_readonly_db() as (conn, violations):
            for layer, resolve in routes:
                layer_start = time.perf_counter()
                if needs_policy and layer != L3:
                    result = {"matched": False, "reason": "问题需要手册依据，当前层无法完整回答"}
                elif model_caller is not None:
                    result = resolve(question, conn, as_of, llm_caller=(
                        lambda text, prompt: model_caller(layer, text, prompt, text)[0]
                    ))
                else:
                    result = resolve(question, conn, as_of)
                citation = result.get("citation", {})
                step = {
                    "layer": layer,
                    "matched": result["matched"],
                    "reason": result.get("reason", "已匹配并执行治理口径"),
                    "latency_ms": round((time.perf_counter() - layer_start) * 1000, 2),
                }
                if layer == L2:
                    step["fanout_guard"] = citation.get("fanout_guard")
                    step["relationship_paths"] = citation.get("relationship_paths", [])
                if layer == L3 and result["matched"]:
                    step["mode"] = result["mode"]
                security = [*violations, *result.get("security_violations", [])]
                if security:
                    step["security_violations"] = list(dict.fromkeys(security))
                trace.append(step)
                violations.clear()
                if result["matched"]:
                    response.update(
                        route_layer=layer, status="ok",
                        answer_text=result["answer_text"] if layer == L3 else _governed_answer(result),
                        generated_sql=result["generated_sql"], value=result.get("value"),
                        rows=result.get("rows"), citations=result["citations"] if layer == L3 else [citation],
                    )
                    break
            if response["route_layer"] == L0:
                layer_start = time.perf_counter()
                response.update(_run_l0(question, conn, violations, model_caller))
                retry_reason = response.pop("_retry_reason", None)
                trace.append({
                    "layer": L0,
                    "status": response["status"],
                    "matched": response["status"] == "ok",
                    "reason": ("裸模型 SQL 返回空结果" if retry_reason else "裸模型 SQL 执行成功")
                    if response["status"] == "ok" else response["answer_text"],
                    "security_violations": list(dict.fromkeys(violations)),
                    "latency_ms": round((time.perf_counter() - layer_start) * 1000, 2),
                })
                if agent_enabled and retry_reason and not any(step.get("security_violations") for step in trace):
                    _retry_l0(response, conn, violations, retry_reason, as_of, llm_caller)
    except sqlite3.Error as exc:
        response["answer_text"] = f"只读数据库访问失败（{type(exc).__name__}）"
        trace.append({"layer": "database", "status": "error"})
