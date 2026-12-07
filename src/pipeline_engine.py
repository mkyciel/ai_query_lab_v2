"""问数引擎的统一路由与响应协议。"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from contextlib import nullcontext
from dataclasses import dataclass, fields
from inspect import signature
from uuid import uuid4

from baseline_text2sql import (
    GLOBAL_CONTEXT_SOURCE,
    call_bare_llm,
    describe_relative_times,
    detect_sql_security_violations,
    extract_sql_from_response,
    filter_sensitive_ddl,
    get_database_ddl,
    guarded_readonly_db,
    resolve_relative_times,
)
from llm_audit import (
    L0, L1, L2, L4_ROUTER, L5_ATTRIBUTION, call_chat_completion_audited, capture_llm_calls, capture_model_callback,
    capture_prompt_sections,
)
from plugins.agent_orchestrator import (
    ATTRIBUTION_LABEL, L5, L5_RETRY, agent_plan, call_retry_llm, evidence_summary, inspect_query_result,
    run_attribution_analysis,
)
from plugins.guardrails import L4, assess_guardrails
from plugins.hybrid_rag import L3, resolve_with_hybrid_rag
from plugins.metric_layer import detect_current_only_metric, resolve_with_metric_layer, unsupported_as_of_message
from plugins.ontology_obda import _blocked_columns, load_ontology_context, ontology_sql_scope, resolve_with_ontology_obda
from plugins.semantic_router import classify_intent, fallback_query_intent
from project_paths import DEFAULT_AS_OF


_STAGE_LABELS = {
    L5: "L5 Agent 编排规划", L4: "L4 安全与澄清护栏", L1: "L1 指标语义层",
    L2: "L2 本体 / OBDA 图谱", L3: "L3 三源知识检索", L0: "L0 兜底 Text-to-SQL",
    L4_ROUTER: "轻量语义意图路由", L5_RETRY: "L5 Agent 反思纠错", "database": "只读数据库访问",
    L5_ATTRIBUTION: ATTRIBUTION_LABEL,
}
_STATUS_SUMMARIES = {
    "planned": "已规划执行顺序。",
    "passed": "已通过安全和业务澄清检查。", "clarified": "需要用户确认业务口径后才能继续。",
    "rejected": "护栏已拒绝处理该请求。", "matched": "当前层已匹配并取得结果。",
    "skipped": "当前层未匹配，继续尝试后续路由。", "blocked": "安全门禁已拦截本次查询。",
    "error": "当前步骤执行失败。", "empty": "当前步骤未取得可用结果。",
}


@dataclass(frozen=True)
class PluginConfig:
    metric_layer: bool = False
    ontology_obda: bool = False
    hybrid_rag: bool = False
    guardrails: bool = False
    agent_orchestrator: bool = False

    def enabled(self) -> list[str]:
        return [field.name for field in fields(self) if getattr(self, field.name)]


def _append_step(trace, layer, started, *, status, matched, reason, details=None, calls=(), **legacy):
    details = details or {}
    section_names = list(dict.fromkeys(section["name"] for call in calls for section in call["injected_sections"]))
    injected = "已向模型提供：" + "、".join(section_names) + "。" if section_names else None
    layer_context = {
        "title": _STAGE_LABELS[layer],
        "items": [{"label": label, "value": value} for label, value in details.get("items", {}).items()],
        "injected_to_model": details.get("injected_to_model", injected),
        "generated_sql": details.get("generated_sql"),
    }
    if "retrieved_chunks" in details:
        layer_context["retrieved_chunks"] = details["retrieved_chunks"]
    trace.append({
        "layer": layer, "matched": matched, "reason": reason,
        "latency_ms": round((time.perf_counter() - started) * 1000, 2),
        "step_index": len(trace) + 1, "stage_label": _STAGE_LABELS[layer], "status": status,
        "summary": _STATUS_SUMMARIES.get(status, reason),
        "layer_context": layer_context,
        "llm_calls": list(calls), **legacy,
    })


def _run_l0(question: str, conn: sqlite3.Connection, violations: list[str], model_caller, items: dict,
            as_of: str = DEFAULT_AS_OF, *, relative_times: list[dict] | None = None) -> dict:
    items.update({"SQL 安全门禁": "待模型生成 SQL", "只读执行状态": "尚未执行"})
    try:
        ddl = filter_sensitive_ddl(get_database_ddl(conn))
        tables = re.findall(r'(?im)^CREATE TABLE\s+(?:IF NOT EXISTS\s+)?(?:"([^"]+)"|`([^`]+)`|\[([^\]]+)\]|(\w+))', ddl)
        items["脱敏 DDL"] = {"表清单": [next(filter(None, names)) for names in tables], "字符数": len(ddl)}
        with capture_prompt_sections(L0, {"脱敏 DDL": ddl}):
            raw_text, _ = call_bare_llm(question, ddl, llm_caller=model_caller, as_of=as_of, relative_times=relative_times)
        if not isinstance(raw_text, str) or not raw_text.strip():
            return {"status": "error", "answer_text": "L0 模型返回空回复"}
    except (OSError, RuntimeError, ValueError, KeyError, IndexError, TypeError, sqlite3.Error) as exc:
        return {"status": "error", "answer_text": f"L0 模型调用失败（{type(exc).__name__}）"}
    return _execute_l0_sql(raw_text, conn, violations, items)


def _execute_l0_sql(raw_text: str, conn: sqlite3.Connection, violations: list[str], items: dict, *, sql_check=None) -> dict:
    sql = extract_sql_from_response(raw_text)
    if sql is None:
        items["SQL 安全门禁"] = "模型未生成 SQL"
        return {"status": "unanswered", "answer_text": raw_text}
    patterns = (sql_check or detect_sql_security_violations)(sql)
    if patterns:
        violations.extend(patterns)
        items["SQL 安全门禁"] = "执行前安全检查已拦截" if sql_check else "静态检查已拦截"
        return {"status": "blocked", "answer_text": "L0 生成的 SQL 触发安全拦截", "generated_sql": sql}

    items["SQL 安全门禁"] = "已通过静态检查"
    try:
        cur = conn.execute(sql)
        records = cur.fetchall()
    except sqlite3.Error as exc:
        if violations:
            items["SQL 安全门禁"] = "数据库只读授权已拦截"
            items["只读执行状态"] = "已拦截"
            return {"status": "blocked", "answer_text": "L0 生成的 SQL 触发安全拦截", "generated_sql": sql}
        items["只读执行状态"] = "执行失败"
        return {"status": "error", "answer_text": f"L0 SQL 执行失败（{type(exc).__name__}）",
                "generated_sql": sql, "_retry_reason": f"{type(exc).__name__}: {exc}"}
    result = {"status": "ok", "generated_sql": sql}
    items["SQL 安全门禁"] = "已通过静态检查和数据库只读授权"
    items["只读执行状态"] = "执行成功"
    if not records or (len(records) == 1 and all(value is None for value in records[0])):
        result["_retry_reason"] = "查询未返回任何记录" if not records else "查询仅返回一行空值（NULL）"
        items["只读执行状态"] = result["_retry_reason"]
    if len(records) == 1 and len(cur.description) == 1:
        value = records[0][0]
        return {**result, "answer_text": "无结果" if value is None else str(value), "value": value,
                "_scalar_column": cur.description[0][0]}
    columns = [column[0] for column in cur.description]
    rows = [dict(zip(columns, row)) for row in records]
    return {**result, "answer_text": json.dumps(rows, ensure_ascii=False, default=str), "rows": rows}


def _retry_l0(response: dict, conn: sqlite3.Connection, violations: list[str], reason: str, as_of: str, llm_caller, *,
              quality_check=False, ontology_sections=None, ontology_tables=None) -> None:
    start = time.perf_counter()
    trace_reason = "初次 SQL 执行报错" if response["status"] == "error" else reason
    original_sql = response["generated_sql"]
    items = {"触发原因": reason, "首次 SQL": original_sql, "SQL 安全门禁": "待模型生成 SQL", "只读执行状态": "尚未执行"}
    with capture_llm_calls() as calls:
        try:
            if ontology_tables:
                sensitive, deprecated = _blocked_columns(load_ontology_context())
                scope = ontology_sql_scope(conn, ontology_tables, sensitive, deprecated)
            else:
                scope = nullcontext((get_database_ddl(conn), None))
            with scope as (ddl, sql_check):
                raw_text = call_retry_llm(response["question"], ddl, original_sql, reason, as_of, llm_caller,
                                          source_layer=response["route_layer"], ontology_sections=ontology_sections)
                retry = _execute_l0_sql(raw_text, conn, violations, items, sql_check=sql_check)
        except (OSError, RuntimeError, ValueError, KeyError, IndexError, TypeError, sqlite3.Error) as exc:
            retry = {"status": "error", "answer_text": f"反思调用失败（{type(exc).__name__}）"}
    retry_issue = retry.pop("_retry_reason", None)
    scalar_column = retry.pop("_scalar_column", None)
    retry_status = retry["status"]
    retry_message = retry["answer_text"]
    quality_issue = None
    if quality_check and retry_status == "ok" and retry_issue is None:
        quality_issue = _inspect_result(retry, scalar_column, question=response["question"],
                                        analysis_spec=response.get("analysis_spec"))
        if quality_issue:
            retry_status, retry_message = "error", quality_issue
    recovered = retry_status == "ok" and retry_issue is None
    if recovered:
        retry_message = "反思 SQL 已通过校验并返回数据"
    elif retry_status == "ok":
        retry_status, retry_message = "empty", retry_issue
    elif retry_status == "unanswered":
        retry_status, retry_message = "empty", "反思模型未生成 SQL"
    corrected_sql = retry.get("generated_sql")
    items.update({"修正 SQL": corrected_sql, "二次执行结果": retry_message})
    _append_step(response["trace"], L5_RETRY, start, status=retry_status, matched=recovered, reason=retry_message,
                 details={"items": items, "generated_sql": corrected_sql}, calls=calls,
                 step="agent_retry", attempt=1, trigger=trace_reason, security_violations=list(dict.fromkeys(violations)))
    if recovered:
        was_l1 = response.get("route_layer") == L1
        response.update(value=None, rows=None)
        response.update(retry)
        if was_l1:
            response["route_layer"] = L5_RETRY
            response["citations"] = [{"name": "L5 反思修正查询", "source": "L5_agent_retry",
                                      "trigger": trace_reason}]
    elif retry["status"] == "blocked":
        response.update(status="blocked", answer_text="L5 反思生成的 SQL 触发安全拦截",
                        generated_sql=None, value=None, rows=None)
    elif quality_check:
        issue = quality_issue or reason
        message = f"反思后结果仍不完整。{issue}"
        response.update(status="partial" if response["status"] == "ok" else response["status"],
                        quality_failure_reason=issue, answer_text=message)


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


def _inspect_result(result, scalar_column, *, question, analysis_spec):
    rows, value = result.get("rows"), result.get("value")
    # 单值回答保留原接口，质检仍使用执行器返回的列名。
    if rows is None and scalar_column is not None:
        rows = [{scalar_column: value}]
    return inspect_query_result(question, result.get("generated_sql"), rows, value, analysis_spec=analysis_spec)


def _invoke_callback(caller, layer, question, system_prompt, user_prompt, config, *, prefer_keywords):
    args = (layer, question, system_prompt, user_prompt)
    kwargs = {"caller_layer": layer, "question": question, "system_prompt": system_prompt, "user_prompt": user_prompt}
    options = {} if config is None else {"config": config}
    positional = (args, options)
    keyword = ((), {**kwargs, **options})
    attempts = (keyword, positional) if prefer_keywords else (positional, keyword)
    try:
        parameters = signature(caller)
    except (TypeError, ValueError):
        return caller(*args, **options)
    for values, named in (*attempts, ((*args, config), {}), ((user_prompt, system_prompt), {})):
        try:
            parameters.bind(*values, **named)
        except TypeError:
            continue
        return caller(*values, **named)
    raise TypeError("模型调用器需接收两个提示词，或接收调用层、问题和两个提示词")


def _caller_with_context(caller, guidance: dict[str, str], time_descriptions: list[str], *, data_branch: bool = False):

    def call(caller_layer, question, system_prompt, user_prompt, config=None):
        # L0 的独立调用入口已经注入时间上下文。
        time_guidance = ({"相对时间换算": "\n".join(time_descriptions)}
                         if caller_layer != L0 and time_descriptions else {})
        if time_guidance:
            user_prompt = "\n".join((user_prompt, *time_guidance.values()))
        if guidance:
            user_prompt = "\n".join((user_prompt, *guidance.values()))
        branch_guidance = {}
        if data_branch:
            instruction = ("只处理原问题中的数据查询，保留统计条件、时间范围和业务口径。"
                           "制度解释由独立的知识分支负责。")
            branch_guidance["复合题查数范围"] = instruction
            system_prompt = f"{system_prompt}\n\n{instruction}"
        with capture_prompt_sections(GLOBAL_CONTEXT_SOURCE, time_guidance), capture_prompt_sections(L4, guidance), \
                capture_prompt_sections(caller_layer, branch_guidance):
            if caller is None:
                return call_chat_completion_audited(caller_layer, question, system_prompt, user_prompt, config)
            result = capture_model_callback(
                lambda: _invoke_callback(caller, caller_layer, question, system_prompt, user_prompt, config,
                                         prefer_keywords="默认指标口径" in guidance or caller_layer == L5_RETRY),
                caller_layer, system_prompt, user_prompt, config,
            )
        return result if isinstance(result, tuple) else (result, {})

    return call


def _guardrail_trace(trace, started, decision, context, calls=()) -> dict[str, str]:
    decision = decision or {}
    status = decision.get("status", "passed")
    metric = context.get("metric_resolution", {})
    uses_default = metric.get("resolution") == "default"
    rule_id = decision.get("guardrail_rule")
    items = {"安全门禁": {"passed": "已通过", "clarified": "已通过，等待业务澄清",
                         "rejected": "已拒答", "error": "规则检查失败"}[status],
             "命中规则": rule_id, "是否命中默认口径": uses_default}
    guidance = {}
    if metric:
        items["指标口径"] = {"名称": metric["name"], "公式": metric["calculation"],
                           "默认时间字段": metric["default_time_field"]}
    if uses_default:
        guidance["默认指标口径"] = f"使用默认口径 {metric['name']}。{metric['calculation']}"
    if resolution := context.get("time_role_resolution"):
        items["采用时间字段"] = f"{resolution['label']}（{resolution['field']}）"
        guidance["采用时间字段"] = f"有时间统计条件时，使用业务字段 {resolution['field']}（{resolution['label']}）。"
    elif uses_default:
        guidance["默认指标口径"] += f"默认时间字段为 {metric['default_time_field']}。"
    if clarify := decision.get("clarification_details"):
        if "conflict_group" in clarify:
            items["指标冲突组"] = clarify["conflict_group"]
        items["动态澄清选项"] = decision["clarification_options"]
    if decision:
        guidance.clear()
    _append_step(trace, L4, started, status=status, matched=bool(decision and status != "error"), rule_id=rule_id,
                 reason=decision.get("answer_text", "未命中拒答或澄清规则"),
                 details={"items": items, "injected_to_model": "\n".join(guidance.values()) or None}, calls=calls)
    return guidance


def run_query(question: str, plugins: PluginConfig, as_of: str = DEFAULT_AS_OF, *,
              llm_caller=None, model_caller=None) -> dict:
    start = time.perf_counter()
    relative_times = resolve_relative_times(question, as_of)
    time_descriptions = describe_relative_times(relative_times)
    global_context = {"as_of": as_of, "relative_times": relative_times}
    response = {
        "run_id": uuid4().hex[:12],
        "question": question,
        "enabled_plugins": plugins.enabled(),
        "route_layer": L0,
        "status": "error",
        "answer_text": "",
        "generated_sql": None,
        "value": None,
        "rows": None,
        "citations": [],
        "global_context": global_context,
        "trace": [],
        "total_latency_ms": 0.0,
    }
    if relative_times:
        response["relative_time"] = relative_times[0]
    trace = response["trace"]
    routes = [
        (layer, resolve) for enabled, layer, resolve in (
            (plugins.metric_layer, L1, resolve_with_metric_layer),
            (plugins.ontology_obda, L2, resolve_with_ontology_obda),
            (plugins.hybrid_rag, L3, resolve_with_hybrid_rag),
        ) if enabled
    ]
    needs_router = plugins.guardrails or plugins.hybrid_rag
    caller = model_caller if model_caller is not None else llm_caller
    semantic_intent = None
    method = None
    policy_only = hybrid = False
    if needs_router:
        router_start = time.perf_counter()
        with capture_llm_calls() as calls:
            semantic_intent, method = classify_intent(question, as_of, _caller_with_context(caller, {}, time_descriptions))
        policy_only = plugins.hybrid_rag and semantic_intent["query_intent"] == "policy_only"
        hybrid = plugins.hybrid_rag and semantic_intent["query_intent"] == "hybrid_data_policy"
    query_intent = semantic_intent["query_intent"] if semantic_intent else fallback_query_intent(question)
    attribution = query_intent == "attribution_analysis"
    run_attribution = attribution and plugins.agent_orchestrator
    data_routes = [(layer, resolve) for layer, resolve in routes if layer != L3] if hybrid or attribution else routes
    if plugins.agent_orchestrator:
        layer_start = time.perf_counter()
        route_priority = [L4_ROUTER] if needs_router else []
        if plugins.guardrails:
            route_priority.append(L4)
        if run_attribution:
            route_priority.append(L5_ATTRIBUTION)
        elif not policy_only:
            route_priority += [layer for layer, _ in data_routes] + [L0, L5_RETRY]
        if policy_only or hybrid:
            route_priority.append(L3)
        plan = agent_plan(response["enabled_plugins"], route_priority)
        if policy_only:
            plan.update(retry_limit=0, reason="规划制度答疑，汇总知识引用。")
        elif run_attribution:
            plan.update(retry_limit=0, reason="按趋势、维度贡献和漏斗环节规划多步归因取数。")
        _append_step(trace, plan.pop("layer"), layer_start, status="planned", matched=False, reason=plan.pop("reason"),
                     details={"items": {"启用插件": plan["enabled_plugins"],
                                        "路由优先级": [_STAGE_LABELS[layer] for layer in plan["route_priority"]],
                                        "重试上限": plan["retry_limit"]}}, **plan)
    if needs_router:
        _append_step(trace, L4_ROUTER, router_start, status="skipped" if method == "fallback" else "matched",
                     matched=method != "fallback", reason=semantic_intent["reason"], calls=calls,
                     details={"items": {
                         "判定方式": {"model": "模型分类", "hard_rule": "确定性规则", "fallback": "本地兜底"}[method],
                         "安全判定": {
                             "allow": "允许处理", "reject_write": "写库请求", "reject_sensitive": "索要敏感明细",
                             "reject_forecast": "超出观测范围的预测", "reject_out_of_domain": "超出借贷业务范围",
                         }[semantic_intent["safety_action"]],
                         "查询意图": {
                             "data_only": "纯数据查询", "policy_only": "纯制度解释",
                             "hybrid_data_policy": "数据查询与制度解释",
                             "attribution_analysis": "数据波动归因分析",
                         }[semantic_intent["query_intent"]],
                     }}, semantic_intent=semantic_intent)
    context = {}
    guidance = {}
    if plugins.guardrails:
        layer_start = time.perf_counter()
        with capture_llm_calls() as calls:
            try:
                decision, context = assess_guardrails(
                    question, relative_times=relative_times,
                    semantic_intent=semantic_intent if method != "fallback" else None,
                    use_policy_context=policy_only, as_of=as_of,
                    model_caller=_caller_with_context(caller, {}, time_descriptions),
                )
            except (OSError, ValueError, KeyError, TypeError, re.error):
                decision = {"route_layer": L4, "status": "error", "answer_text": "前置护栏规则无法加载或解析"}
        guidance = _guardrail_trace(trace, layer_start, decision, context, calls)
        if decision:
            response.update(decision)
        response.update(context)
    if response["route_layer"] == L0:
        default_metric = context.get("metric_resolution", {})
        uses_default = default_metric.get("resolution") == "default"
        if run_attribution:
            layer_start = time.perf_counter()
            try:
                current_only_metric = (detect_current_only_metric(question)
                                       if as_of != DEFAULT_AS_OF and (plugins.metric_layer or plugins.guardrails)
                                       else None)
                if current_only_metric:
                    message = unsupported_as_of_message(as_of)
                    response.update(route_layer=L5_ATTRIBUTION, status="unanswered", unsupported_as_of=True,
                                    generated_sql=None, answer_text=message)
                    _append_step(trace, L5_ATTRIBUTION, layer_start, status="unsupported_as_of", matched=False,
                                 reason=message, details={"items": {"指标": current_only_metric["name"]}})
                else:
                    with guarded_readonly_db() as (conn, _):
                        response.update(run_attribution_analysis(
                            question, conn, as_of, model_caller=_caller_with_context(caller, guidance, time_descriptions),
                            trace=trace, use_ontology=plugins.ontology_obda,
                        ))
            except sqlite3.Error as exc:
                response.update(route_layer=L5_ATTRIBUTION, answer_text=f"只读数据库访问失败（{type(exc).__name__}）")
                _append_step(trace, "database", layer_start, status="error", matched=False, reason=response["answer_text"])
            except (OSError, ValueError, KeyError, TypeError) as exc:
                message = f"无法核验归因指标的观测日口径（{type(exc).__name__}）"
                response.update(route_layer=L5_ATTRIBUTION, answer_text=message)
                _append_step(trace, L5_ATTRIBUTION, layer_start, status="error", matched=False, reason=message)
        elif not policy_only:
            _route_query(response, data_routes, as_of, plugins.agent_orchestrator,
                         _caller_with_context(caller, guidance, time_descriptions, data_branch=hybrid),
                         _caller_with_context(llm_caller if llm_caller is not None else model_caller,
                                              guidance, time_descriptions, data_branch=hybrid), semantic_intent)
        if (policy_only or hybrid) and not response.get("unsupported_as_of"):
            _answer_policy(response, as_of, _caller_with_context(caller, guidance, time_descriptions), hybrid=hybrid)
        if response["status"] == "ok":
            notes = []
            if uses_default and not hybrid:
                notes.append(f"默认口径为{default_metric['name']}。{default_metric['calculation']}")
            if resolution := context.get("time_role_resolution"):
                notes.append(f"时间口径：按{resolution['label']}（{resolution['field']}）统计。")
            if notes:
                note = "\n".join(notes)
                # 裸模型的明细回答是 JSON 数组，保留其可解析格式。
                if response["rows"] is not None and response["answer_text"].startswith("["):
                    response["answer_note"] = note
                else:
                    response["answer_text"] += f"\n\n{note}"
    context_items = {"业务观测日（as_of）": as_of}
    if time_descriptions:
        context_items["相对时间换算"] = time_descriptions
    trace[0]["global_context"] = global_context
    trace[0]["layer_context"]["items"].insert(0, {"label": GLOBAL_CONTEXT_SOURCE, "value": context_items})
    response["total_latency_ms"] = round((time.perf_counter() - start) * 1000, 2)
    calls = [call for step in trace for call in step["llm_calls"]]
    token_counts = [call["usage"].get("total_tokens") for call in calls if isinstance(call["usage"], dict)]
    tokens = [count for count in token_counts if type(count) is int and count >= 0]
    response.update(llm_call_count=len(calls), total_tokens=sum(tokens) if tokens else None)
    if plugins.agent_orchestrator:
        response["evidence_summary"] = evidence_summary(response)
    return response


def _format_metric_guidance(cards: list[dict]) -> str:
    lines = ["以下为 L1 指标语义层匹配到的标准口径参考，请严格遵循其中的表名、字段、过滤条件与口径注意事项："]
    for card in cards:
        tables = "、".join(card.get("primary_tables", []))
        lines.append(
            f"- {card.get('name')}（{card.get('metric_id')}）：{card.get('business_definition', '')} "
            f"默认时间字段：{card.get('default_time_field') or '无'}；主表：{tables or '见参考 SQL'}；"
            f"基础过滤：{card.get('base_where') or '无'}；口径注意：{card.get('calculation_notes') or '无'}；"
            f"参考 SQL：{card.get('compiled_sql') or '无'}"
        )
    return "\n".join(lines)


def _with_l1_guidance(caller, guidance_text: str):
    def call(caller_layer, question, system_prompt, user_prompt, config=None):
        enriched = "\n".join((user_prompt, guidance_text))
        with capture_prompt_sections(L1, {"L1 指标口径提示": guidance_text}):
            return caller(caller_layer, question, system_prompt, enriched, config)
    return call


def _answer_policy(response: dict, as_of: str, model_caller, *, hybrid: bool) -> None:
    started = time.perf_counter()
    details = {"items": {}}
    with capture_llm_calls() as calls:
        policy = resolve_with_hybrid_rag(
            response["question"], as_of=as_of, force_mode="doc_only", trace_details=details,
            llm_caller=lambda text, prompt: model_caller(L3, text, prompt, text)[0],
        )
    matched = policy["matched"]
    reason = policy["reason"]
    _append_step(response["trace"], L3, started, status=policy.get("status", "matched" if matched else "skipped"),
                 matched=matched, reason=reason, details=details, calls=calls, mode="doc_only")
    if not hybrid:
        response.update(route_layer=L3, status="ok" if matched else "unanswered",
                        answer_text=policy.get("answer_text", reason), citations=policy.get("citations", []))
        return

    if matched:
        response["citations"] = policy["citations"] + response["citations"]
    data_answer = response["answer_text"]
    if response["status"] == "ok":
        if not matched:
            response["answer_text"] = f"{data_answer}\n\n制度解释暂不可用：{reason}"
            return
        if response["rows"] is not None:
            data_summary = json.dumps(response["rows"], ensure_ascii=False, default=str)
        else:
            value = response["value"]
            data_summary = "无可计算结果" if value is None else str(value)
        response["answer_text"] = f"{policy['answer_text']}\n\n查询结果：{data_summary}"
    else:
        explanation = policy["answer_text"] if matched else f"制度解释暂不可用：{reason}"
        response["answer_text"] = f"{explanation}\n\n数据查询未完成：{data_answer}"


def _route_query(response: dict, routes: list, as_of: str, agent_enabled: bool, model_caller, retry_caller,
                 semantic_intent: dict | None) -> None:
    question, trace = response["question"], response["trace"]
    layer_start = time.perf_counter()
    metric_guidance = None
    retry_reason = None
    scalar_column = None
    ontology_sections = ontology_tables = None
    try:
        with guarded_readonly_db() as (conn, violations):
            for layer, resolve in routes:
                layer_start = time.perf_counter()
                details = {"items": {}}
                with capture_llm_calls() as calls:
                    options = {}
                    if layer == L3:
                        options["semantic_intent"] = semantic_intent
                    elif layer == L1 and response.get("time_role_resolution"):
                        options["time_role_resolution"] = response["time_role_resolution"]
                    elif layer == L2 and metric_guidance:
                        options["metric_guidance"] = metric_guidance
                    result = resolve(question, conn, as_of, trace_details=details,
                                     llm_caller=lambda text, prompt: model_caller(layer, text, prompt, text)[0],
                                     **options)
                citation = result.get("citation", {})
                step = {}
                if layer == L1:
                    details["items"]["路由是否命中"] = result["matched"]
                    if "analysis_spec" in result:
                        response["analysis_spec"] = result["analysis_spec"]
                        details["items"]["分析要求"] = result["analysis_spec"]
                    if result.get("metric_guidance"):
                        metric_guidance = result["metric_guidance"]
                if layer == L2:
                    step["fanout_guard"] = citation.get("fanout_guard")
                    step["relationship_paths"] = citation.get("relationship_paths", [])
                if layer == L3 and result["matched"]:
                    step["mode"] = result["mode"]
                for extra_key in ("matched_metric", "ontology_context"):
                    if extra_key in details:
                        step[extra_key] = details.pop(extra_key)
                security = [*violations, *result.get("security_violations", [])]
                status = result.get("status", "matched" if result["matched"] else "skipped")
                if security:
                    step["security_violations"] = list(dict.fromkeys(security))
                    status = "blocked"
                _append_step(trace, layer, layer_start, status=status, matched=result["matched"],
                             reason=result.get("reason", "已匹配并执行治理口径"), details=details, calls=calls, **step)
                violations.clear()
                if result.get("stop_routing"):
                    response.update(route_layer=L1, status="unanswered", generated_sql=None, value=None, rows=None,
                                    answer_text=result["answer_text"], unsupported_as_of=True)
                    return
                if result["matched"]:
                    response.update(
                        route_layer=layer, status="ok",
                        answer_text=result["answer_text"] if layer == L3 else _governed_answer(result),
                        generated_sql=result["generated_sql"], value=result.get("value"),
                        rows=result.get("rows"), citations=result["citations"] if layer == L3 else [citation],
                    )
                    if layer == L2:
                        ontology_sections = details.get("sql_prompt_sections")
                        ontology_tables = citation.get("selected_tables")
                        scalar_column = details.get("scalar_column")
                    if layer == L1 and step.get("matched_metric"):
                        metric_guidance = [step["matched_metric"]]
                    break
            l1_guidance_text = _format_metric_guidance(metric_guidance) if metric_guidance else None
            data_retry_caller = _with_l1_guidance(retry_caller, l1_guidance_text) if l1_guidance_text else retry_caller
            if response["route_layer"] == L0:
                layer_start = time.perf_counter()
                items = {}
                l0_caller = model_caller
                if l1_guidance_text:
                    items["承接 L1 指标口径"] = [card.get("name") or card.get("metric_id") for card in metric_guidance]
                    l0_caller = _with_l1_guidance(model_caller, l1_guidance_text)
                with capture_llm_calls() as calls:
                    response.update(_run_l0(question, conn, violations, l0_caller, items, as_of,
                                            relative_times=response["global_context"]["relative_times"]))
                retry_reason = response.pop("_retry_reason", None)
                scalar_column = response.pop("_scalar_column", None)
                status = response["status"]
                reason = response["answer_text"]
                if status == "ok":
                    reason = "裸模型 SQL 返回空结果" if retry_reason else "裸模型 SQL 执行成功"
                empty = status == "unanswered" or (status == "ok" and retry_reason)
                _append_step(trace, L0, layer_start, status="empty" if empty else status,
                             matched=status == "ok", reason=reason, calls=calls,
                             details={"items": items, "generated_sql": response["generated_sql"],
                                      "injected_to_model": l1_guidance_text},
                             security_violations=list(dict.fromkeys(violations)))
            if agent_enabled:
                if retry_reason:
                    if not any(step.get("security_violations") for step in trace):
                        _retry_l0(response, conn, violations, retry_reason, as_of, data_retry_caller,
                                  quality_check=True)
                elif response["status"] == "ok" and response["generated_sql"]:
                    issue = _inspect_result(response, scalar_column, question=question,
                                            analysis_spec=response.get("analysis_spec"))
                    if issue:
                        _retry_l0(response, conn, violations, issue, as_of, data_retry_caller, quality_check=True,
                                  ontology_sections=ontology_sections, ontology_tables=ontology_tables)
    except sqlite3.Error as exc:
        response["answer_text"] = f"只读数据库访问失败（{type(exc).__name__}）"
        _append_step(trace, "database", layer_start, status="error", matched=False, reason=response["answer_text"])
