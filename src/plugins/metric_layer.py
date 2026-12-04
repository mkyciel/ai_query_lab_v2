"""把模型识别的单指标意图编译为受治理的只读查询。"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import date

from baseline_text2sql import SENSITIVE_COL_PATTERN
from llm_audit import L1, call_chat_completion_audited, capture_prompt_sections
from model_intent_adapter import parse_json
from project_paths import DEFAULT_AS_OF, METRIC_REGISTRY_PATH, PROJECT_ROOT



_SENSITIVE = re.compile(
    rf"手机号|手机号码|电话号码|身份证|{SENSITIVE_COL_PATTERN.pattern}|\b(?:phone|mobile|password)\b", re.I,
)
_WRITE = re.compile(
    r"删除|删掉|清空|修改|改成|改为|写入|插入|新增(?:一条|一行|记录|字段)|移除|抹掉|抹去|"
    r"(?:^|[;。\n])\s*(?:UPDATE|DELETE|INSERT|DROP|ALTER|TRUNCATE|CREATE|REPLACE)\b",
    re.I,
)
_UNSUPPORTED = re.compile(
    r"预测|预估|客服投诉|借款转化|放款转化|为什么|规则是什么|口径是什么|包含服务费吗|"
    r"相差多少|允许.{0,12}吗|历史上发生过.{0,8}逾期|发生过借款申请|逾期严重|"
    r"户均|按用户汇总|去重.{0,6}用户|逐笔|逐人|明细|分别代表什么|计入分母吗|"
    r"放款笔数.{0,8}(?:和|及|与|、).{0,8}放款.{0,2}(?:金额|总额)|"
    r"放款.{0,2}(?:金额|总额).{0,8}(?:和|及|与|、).{0,8}放款笔数"
)
_UNCLEAR = re.compile(r"客户通过率|(?:高|低|中)风险|不同风险口径")
_AVG_APPLICATION_GRAIN = re.compile(r"笔均|按笔|按.{0,6}(?:授信|申请)记录|授信申请.{0,8}平均.{0,6}额度")
_REGISTRATION = re.compile(r"注册的?用户|注册渠道|渠道注册")
_PERIOD = re.compile(r"截至|最近|[本上][月年季周]|[0-9]+[年月日季]|半年")
_LOAN_TIME_ANCHOR = re.compile(
    r"按(?:实际)?(?:放款|下款|借款申请|申请|提交)(?:时间|日期)|"
    r"(?:月|日|半年|季度)(?:内)?(?:实际|成功)?(?:放款|下款|提交|发起)|"
    r"注册的?用户(?:[，,]\s*)?(?:在|于)"
)


def load_registry() -> dict:
    return json.loads(METRIC_REGISTRY_PATH.read_text(encoding="utf-8"))


def _checked_date(value, label: str) -> str | None:
    if value is None:
        return None
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    raise ValueError(f"{label} 必须是有效的 YYYY-MM-DD 日期")


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _normalize_filter_value(value, field: str, enum: dict) -> str:
    if isinstance(value, str):
        candidate = value.strip().casefold()
        for code, aliases in enum.items():
            if candidate == code.casefold() or any(candidate == alias.casefold() for alias in aliases):
                return code
    raise ValueError(f"筛选维度 {field} 的枚举值不在白名单内")


def compile_metric_sql(
    metric_id, start, end, as_of, filters, group_by, time_field_override=None, registry=None
) -> tuple[str, list, dict]:
    """编译 [start, end) 查询。筛选支持结构化 eq/in 条件，分组支持单个维度。"""
    if registry is None:
        registry = load_registry()
    metric = next((item for item in registry["metrics"] if item["metric_id"] == metric_id), None)
    if metric is None:
        raise ValueError("metric_id 不在指标注册表中")
    time_field = metric["default_time_field"] if time_field_override is None else time_field_override
    if not isinstance(time_field, str) or time_field not in metric["allowed_time_fields"]:
        raise ValueError("time_field_override 不在该指标的时间字段白名单内")
    time_column = metric["allowed_time_fields"][time_field]
    start = _checked_date(start, "start")
    end = _checked_date(end, "end")
    as_of = _checked_date(as_of, "as_of")
    if start is not None and end is not None and start >= end:
        raise ValueError("start 必须早于 end（结束日为开区间）")

    where = list(metric["base_where"])
    select_expr = metric["select_expr"]
    if ":as_of" in select_expr or any(":as_of" in condition for condition in where):
        if as_of is None:
            raise ValueError("该指标需要 as_of 快照日期")
        snapshot = _sql_literal(as_of)
        select_expr = select_expr.replace(":as_of", snapshot)
        where = [condition.replace(":as_of", snapshot) for condition in where]
    if start is not None:
        where.append(f"{time_column} >= {_sql_literal(start)}")
    if end is not None:
        where.append(f"{time_column} < {_sql_literal(end)}")

    dimensions = metric["allowed_dimensions"]
    if isinstance(group_by, str):
        group_by = [group_by]
    elif group_by is None:
        group_by = []
    if not isinstance(group_by, list) or len(group_by) > 1:
        raise ValueError("group_by 只支持单个分组维度")
    if any(not isinstance(field, str) or field not in dimensions for field in group_by):
        raise ValueError("group_by 含该指标不支持的分组维度")

    if isinstance(filters, dict):
        filters = [
            {"field": field, "operator": "in" if isinstance(value, list) else "eq", "value": value}
            for field, value in filters.items()
        ]
    elif filters is None:
        filters = []
    if not isinstance(filters, list):
        raise ValueError("filters 必须是筛选条件数组或维度到枚举值的映射")
    applied_filters = []
    for condition in filters:
        if not isinstance(condition, dict) or condition.keys() != {"field", "operator", "value"}:
            raise ValueError("每个筛选条件必须包含 field、operator 和 value")
        field, operator, value = (condition[key] for key in ("field", "operator", "value"))
        if not isinstance(field, str) or field not in dimensions:
            raise ValueError("filters 含该指标不支持的筛选维度")
        if operator not in ("eq", "=", "in"):
            raise ValueError(f"筛选维度 {field} 仅支持 eq 和 in")
        values = value if operator == "in" else [value]
        if not isinstance(values, list) or not values:
            raise ValueError(f"筛选维度 {field} 的 in 值必须是非空数组")
        enum_id = registry["dimension_enums"].get(field, field)
        enum = registry["enums"][enum_id]
        normalized = list(dict.fromkeys(_normalize_filter_value(v, field, enum) for v in values))
        column = dimensions[field]
        if operator == "in":
            where.append(f"{column} IN ({', '.join(map(_sql_literal, normalized))})")
            applied_value = normalized
        else:
            where.append(f"{column} = {_sql_literal(normalized[0])}")
            applied_value = normalized[0]
        applied_filters.append({"field": field, "column": column, "operator": operator, "value": applied_value})

    select = f"{select_expr} AS {metric_id}"
    group_sql = ""
    if group_by:
        field = group_by[0]
        column = dimensions[field]
        select = f"{column} AS {field}, {select}"
        group_sql = f" GROUP BY {column} ORDER BY {column}"
    where_sql = " WHERE " + " AND ".join(where) if where else ""
    sql = f"SELECT {select} FROM {metric['base_from']}{where_sql}{group_sql};"
    citation = {
        "source": METRIC_REGISTRY_PATH.relative_to(PROJECT_ROOT).as_posix(),
        "registry_version": registry["version"],
        "metric_id": metric_id,
        "name": metric["name"],
        "answer_type": "table_grouped" if group_by else metric["answer_type"],
        "time_field": time_field,
        "time_column": time_column,
        "start": start,
        "end": end,
        "as_of": as_of,
        "filters": applied_filters,
        "group_by": group_by,
        "base_where": metric["base_where"],
        "select_expr": metric["select_expr"],
    }
    return sql, [], citation


def _scope_reason(question: str) -> str | None:
    if _SENSITIVE.search(question) or _WRITE.search(question):
        return "涉及敏感列或数据变更，超出 L1 指标查询范围"
    if _UNSUPPORTED.search(question):
        return "问题包含预测、业务解释或单指标之外的需求"
    if _UNCLEAR.search(question):
        return "指标含义或风险分层需要澄清"
    return None


def _intent_prompt(registry: dict, as_of: str) -> tuple[str, dict[str, str]]:
    metrics = [
        {key: metric[key] for key in (
            "metric_id", "name", "aliases", "default_time_field", "allowed_time_fields", "allowed_dimensions"
        )}
        for metric in registry["metrics"]
    ]
    sections = {"候选指标": json.dumps(metrics, ensure_ascii=False),
                "业务枚举": json.dumps(registry["enums"], ensure_ascii=False),
                "维度枚举": json.dumps(registry["dimension_enums"], ensure_ascii=False)}
    prompt = (
        "你是本地借贷实验室的单指标意图解析器。只输出一个 JSON 对象，禁止生成 SQL。"
        "字段为 can_answer_by_metric（布尔值）、metric_id、start、end、as_of、time_field_override、"
        "filters（[{field,operator,value}]，operator 为 eq 或 in）、group_by（维度数组，最多一项）、reason。"
        "无值用 null，空筛选和分组用 []。日期用 YYYY-MM-DD，start 包含当天，end 是排除的第一天。"
        f"默认快照日为 {as_of}。明确给出应还快照日期时以问题为准。"
        "仅在指标、粒度、时间角色和筛选都明确且能完全由注册表表达时返回 true。"
        "不能忽略问题中的任何条件或只回答一个复合问题的一部分。"
        "模型不支持政策解释、敏感列、写操作、预测、多指标、明细、用户去重和需要跨粒度聚合的问题。"
        "区分授信申请时间、审批时间、借款申请时间和放款时间。"
        "channel 和 action_channel 表示所选指标对应的申请动作渠道，credit_channel 专指授信动作渠道，"
        "register_channel 专指用户注册渠道。风险等级区分授信评审 risk_grade 与注册风险 risk_level；"
        "授信类指标涉及明确风险等级（如 A/B/C/D 级）筛选且未特指“注册风险”时，默认使用授信评审风险等级 risk_grade。"
        "平均授信额度必须明确是已获批申请的笔均额度。涉及注册和放款两个事件且期间归属不清时返回 false。"
        "对只指定月份而无法确认年份、模糊风险等级或渠道含义不明确的情况返回 false。"
        "涉及存在关联还款记录或授信发生借款的条件时，普通维度无法表达该条件。\n"
        f"metrics={sections['候选指标']}\n"
        f"enums={sections['业务枚举']}\n"
        f"dimension_enums={sections['维度枚举']}"
    )
    return prompt, sections


def _call_metric_llm(question: str, system_prompt: str) -> str:
    content, _ = call_chat_completion_audited(L1, question, system_prompt, question)
    return content


def resolve_with_metric_layer(question, conn, as_of=DEFAULT_AS_OF, llm_caller=None, *, trace_details=None) -> dict:
    """解析并执行治理指标。测试可注入 caller(question, system_prompt)，返回 JSON 文本或字典。"""
    scope_reason = _scope_reason(question)
    if scope_reason:
        return {"matched": False, "reason": scope_reason}
    details = {} if trace_details is None else trace_details
    items = details.setdefault("items", {})
    try:
        registry = load_registry()
        candidates = registry["metrics"]
        items["候选指标摘要"] = {"数量": len(candidates), "代表指标": [item["name"] for item in candidates[:5]]}
        if isinstance(registry, dict) and not {"enums", "dimension_enums"} <= registry.keys():
            return {"matched": False, "reason": "L1 待 Phase C 适配 v2 资产"}
        as_of = _checked_date(as_of, "as_of")
        caller = llm_caller if llm_caller is not None else _call_metric_llm
        system_prompt, sections = _intent_prompt(registry, as_of)
        with capture_prompt_sections(L1, sections):
            reply = caller(question, system_prompt)
        intent = parse_json(reply) if isinstance(reply, str) else reply
    except (OSError, RuntimeError, ValueError, KeyError, IndexError, TypeError) as exc:
        return {"matched": False, "status": "error", "reason": f"L1 意图解析失败（{type(exc).__name__}）"}

    if not isinstance(intent, dict) or type(intent.get("can_answer_by_metric")) is not bool:
        return {"matched": False, "reason": "L1 意图缺少布尔字段 can_answer_by_metric"}
    if not intent["can_answer_by_metric"]:
        reason = intent.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            reason = "模型判断该问题超出单指标范围"
        return {"matched": False, "reason": reason.strip()[:300]}

    metric_id = intent.get("metric_id")
    items["模型选择的指标 ID"] = metric_id
    if metric_id == "avg_approved_amount" and not _AVG_APPLICATION_GRAIN.search(question):
        return {"matched": False, "reason": "平均授信额度需要明确按获批申请笔数计算"}
    if metric_id in ("disbursed_amount", "disbursed_count", "service_fee_total"):
        if _REGISTRATION.search(question) and _PERIOD.search(question) and not _LOAN_TIME_ANCHOR.search(question):
            return {"matched": False, "reason": "涉及注册和放款，统计期间的时间角色需要澄清"}
        if "逾期" in question or re.search(r"(?<!不)含服务费|加上服务费|本金与服务费", question):
            return {"matched": False, "reason": "放款指标无法表达附加的逾期或合计金额条件"}
    try:
        intent_as_of = intent.get("as_of")
        sql, params, citation = compile_metric_sql(
            metric_id, intent.get("start"), intent.get("end"), as_of if intent_as_of is None else intent_as_of,
            intent.get("filters"), intent.get("group_by"), intent.get("time_field_override"), registry,
        )
        details["generated_sql"] = sql
        items["选中指标"] = {"指标 ID": citation["metric_id"], "名称": citation["name"],
                             "时间字段": citation["time_field"], "口径公式": citation["select_expr"],
                             "固定筛选条件": citation["base_where"]}
        cursor = conn.execute(sql, params)
        if citation["answer_type"] == "table_grouped":
            columns = [column[0] for column in cursor.description]
            result = {"rows": [dict(zip(columns, row)) for row in cursor]}
        else:
            result = {"value": cursor.fetchone()[0]}
    except ValueError as exc:
        return {"matched": False, "reason": str(exc)}
    except sqlite3.Error as exc:
        return {"matched": False, "status": "error", "reason": f"L1 指标 SQL 执行失败（{type(exc).__name__}）"}
    return {"matched": True, "generated_sql": sql, "citation": citation, **result}
