"""L5 记录规划，准备一次 SQL 反思调用，并汇总执行证据。"""
from __future__ import annotations

import json

from baseline_text2sql import filter_sensitive_ddl
from llm_audit import L0, L2, call_chat_completion_audited, capture_prompt_sections
from plugins.guardrails import L4
from validate_ontology_v2 import read_mappings


L5 = "L5_agent_orchestrator"
L5_RETRY = "L5_agent_retry"


def agent_plan(enabled_plugins: list[str], route_priority: list[str]) -> dict:
    return {
        "layer": L5,
        "step": "agent_plan",
        "enabled_plugins": enabled_plugins,
        "route_priority": route_priority,
        "retry_limit": 1,
        "reason": "规划路由，校验执行结果，汇总证据。L0 执行异常时最多反思一次。",
    }


def call_retry_llm(question: str, ddl: str, sql: str, reason: str, as_of: str, llm_caller=None) -> str:
    enum_summary = json.dumps(read_mappings()["enum_aliases"], ensure_ascii=False)
    public_ddl = filter_sensitive_ddl(ddl)
    system_prompt = (
        "你负责修正一条查询失败或异常返空的 SQLite SQL。根据表结构、枚举和错误定位原因，"
        "保留原问题的业务口径和筛选条件。只有能合理修正时才输出一条只读 SQL（使用 SQL 代码块）；"
        "禁止写库或查询敏感列。证据不足时简短说明原因，不得编造数字。\n"
        f"观测日：{as_of}\n表结构：\n{public_ddl}\n本体枚举及同义词：{enum_summary}"
    )
    user_prompt = f"原问题：{question}\n上一次 SQL：\n{sql}\n执行反馈：{reason}"
    caller = call_chat_completion_audited if llm_caller is None else llm_caller
    with capture_prompt_sections(L0, {"首次 SQL": sql, "首次执行反馈": reason}), \
            capture_prompt_sections(L2, {"本体枚举及同义词": enum_summary}), \
            capture_prompt_sections(L5_RETRY, {"脱敏表结构": public_ddl, "观测日": as_of}):
        raw_text, _ = caller(caller_layer=L5_RETRY, question=question, system_prompt=system_prompt,
                             user_prompt=user_prompt)
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise ValueError("反思模型返回空回复")
    return raw_text


def evidence_summary(response: dict) -> dict:
    trace = response["trace"]
    guardrail_status = next((step["status"] for step in trace if step["layer"] == L4), None)
    if any(step.get("security_violations") for step in trace):
        guardrail_status = "blocked"
    labels = {
        None: "L4 未启用，基础 SQL 防火墙生效", "passed": "已通过前置护栏",
        "clarified": "等待业务口径澄清", "rejected": "已拒答",
        "blocked": "已拦截越权 SQL", "error": "护栏规则读取失败",
    }
    return {
        "路由层": response["route_layer"],
        "引用资产数": len(response["citations"]),
        "护栏状态": labels[guardrail_status],
        "是否触发重试": any(step["layer"] == L5_RETRY for step in trace),
        "总耗时毫秒": response["total_latency_ms"],
    }
