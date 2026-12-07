"""把模型识别的单指标意图编译为受治理的只读查询。"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import unicodedata
from collections import Counter
from datetime import date
from functools import lru_cache

from baseline_text2sql import _sql_tokens, detect_sql_security_violations
from llm_audit import L1, call_chat_completion_audited, capture_prompt_sections
from metric_governance_v2 import (
    SQL_QUOTE_OR_COMMENT, _expression, _formula_parts, describe_identifier, metric_sql_parameters,
)
from model_intent_adapter import parse_json
from project_paths import DEFAULT_AS_OF, MAPPINGS_V2_PATH, METRIC_REGISTRY_PATH, ONTOLOGY_DIR, PROJECT_ROOT
from security_policy_v2 import effective_sensitive_columns, is_sensitive_column

# 这些表达式仅用于兼容过渡期仍引用它们的本体层。
_REGISTRATION = re.compile(r"注册的?用户|注册渠道|渠道注册")
_PERIOD = re.compile(r"截至|最近|[本上][月年季周]|[0-9]+[年月日季]|半年")
_LOAN_TIME_ANCHOR = re.compile(
    r"按(?:实际)?(?:放款|下款|借款申请|申请|提交)(?:时间|日期)|"
    r"(?:月|日|半年|季度)(?:内)?(?:实际|成功)?(?:放款|下款|提交|发起)|"
    r"注册的?用户(?:[，,]\s*)?(?:在|于)"
)


def load_registry() -> dict:
    return json.loads(METRIC_REGISTRY_PATH.read_text(encoding="utf-8"))


class UnsupportedAsOfError(ValueError):
    """指标只支持数仓的默认观测日。"""


def _check_as_of_mode(metric, as_of):
    if metric.get("as_of_mode") == "current_only" and as_of != DEFAULT_AS_OF:
        raise UnsupportedAsOfError(unsupported_as_of_message(as_of))


def unsupported_as_of_message(as_of: str) -> str:
    return f"该指标仅支持默认观测日（{DEFAULT_AS_OF}），暂不支持按 {as_of} 回算。"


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


def _compile_filters(filters, dimensions, enums):
    where = []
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
        enum = enums.get(field, {})
        normalized = list(dict.fromkeys(_normalize_filter_value(v, field, enum) for v in values))
        column = dimensions[field]
        if operator == "in":
            where.append(f"{column} IN ({', '.join(map(_sql_literal, normalized))})")
            applied_value = normalized
        else:
            where.append(f"{column} = {_sql_literal(normalized[0])}")
            applied_value = normalized[0]
        applied_filters.append({"field": field, "column": column, "operator": operator, "value": applied_value})

    return where, applied_filters


def _compile_legacy(metric, start, end, as_of, filters, group_by, time_field_override, registry):
    metric_id = metric["metric_id"]
    time_field = metric["default_time_field"] if time_field_override is None else time_field_override
    if not isinstance(time_field, str) or time_field not in metric["allowed_time_fields"]:
        raise ValueError("time_field_override 不在该指标的时间字段白名单内")
    time_column = metric["allowed_time_fields"][time_field]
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
    group_by = _group_fields(group_by)
    if any(field not in dimensions for field in group_by):
        raise ValueError("group_by 含该指标不支持的分组维度")

    enums = {field: registry["enums"].get(registry["dimension_enums"].get(field, field), {})
             for field in dimensions}
    filter_where, applied_filters = _compile_filters(filters, dimensions, enums)
    where.extend(filter_where)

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


_AGGREGATIONS = {"COUNT", "COUNT_DISTINCT", "SUM", "AVG", "MIN", "MAX"}
_IDENTIFIER = re.compile(r"[a-z_][a-z0-9_]*", re.I | re.ASCII)
_TIME_COLUMN = re.compile(r"(?:_date|_time|_month)$")
_COMPLEX_TRANSFORM = re.compile(
    r"同比|环比|同期对比|同期相比|较(?:上|去年)|排名|排行|[前后][一二三四五六七八九十\d]+(?:名|位|个)|"
    r"(?<![a-z0-9_])(?:top\s*(?:\d+|n(?![a-z0-9_]))|(?:yoy|mom)(?![a-z0-9_]))",
    re.I,
)
_SNAPSHOT = re.compile(SQL_QUOTE_OR_COMMENT.pattern + r"|:(?P<parameter>as_of|period_start|period_end)\b")
_FPD_SOURCE = re.compile(
    r"SELECT (?P<measure>.+?)\s+FROM (?P<source>dwd_loan_application l JOIN dwd_repay_schedule p "
    r"ON l.loan_apply_id = p.loan_apply_id)\s+WHERE l.loan_status = 'disbursed' AND "
    r"p.installment_no = 1 AND (?P<maturity>p.due_date < date\(:as_of, "
    r"'-(?:7|30) days'\))", re.S,
)
_FPD_METRICS = {"risk_fpd7_order_rate", "risk_fpd30_amt_rate"}
_BALANCE_METRIC = "risk_open_principal_amt"


def _retrieval_text(value):
    value = unicodedata.normalize("NFKC", value).casefold()
    return re.sub(r"(?<=[\u3400-\u9fff])\s+|\s+(?=[\u3400-\u9fff])", "", value).strip()


def _mention_pattern(term):
    # 缩写和指标 ID 使用 ASCII 边界，以兼容“查CAC”和 M1+ 这样的写法。
    prefix = r"(?<![a-z0-9_])" if re.match(r"[a-z0-9_]", term) else ""
    suffix = r"(?![a-z0-9_+])" if re.search(r"[a-z0-9_+]$", term) else ""
    return prefix + re.escape(term) + suffix


def _mentions(text, term):
    return bool(re.search(_mention_pattern(term), text))


def detect_current_only_metric(question: str, registry: dict | None = None) -> dict | None:
    """仅依据目录中的指标 ID、名称或别名，识别问句明确点名的期末指标。"""
    query = _retrieval_text(question)
    registry = load_registry() if registry is None else registry
    metrics = registry["metrics"]
    mentions = [(match.start(), match.end(), index)
                for index, metric in enumerate(metrics)
                for term in map(_retrieval_text, (metric.get("metric_id", ""), metric["name"], *metric.get("aliases", ())))
                if term for match in re.finditer(_mention_pattern(term), query)]
    # 完整指标名覆盖同一位置的短别名；对每个独立位置仅当无歧义指向单一指标时采纳。
    maximal = [(start, end, index) for start, end, index in mentions
               if not any(left <= start and end <= right and (left, right) != (start, end)
                          for left, right, _ in mentions)]
    by_span = {}
    for start, end, index in maximal:
        by_span.setdefault((start, end), set()).add(index)
    for indices in by_span.values():
        if len(indices) == 1:
            metric = metrics[next(iter(indices))]
            if metric.get("as_of_mode") == "current_only":
                return metric
    return None


def _chinese_grams(text):
    return {run[index:index + size]
            for run in re.findall(r"[\u3400-\u9fff]+", text)
            for size in (2, 3) for index in range(len(run) - size + 1)}


def retrieve_candidate_metrics(question, registry, top_k=8) -> list[dict]:
    """返回按相关度排序的指标卡片副本，每张附带本地召回得分。"""
    query = _retrieval_text(question)
    query_grams = _chinese_grams(query) - {"多少", "请问", "请查", "统计", "计算", "查询", "是否", "一共", "分别"}
    entries = []
    frequencies = Counter()
    for metric in registry["metrics"]:
        name = _retrieval_text(metric["name"])
        metric_id = _retrieval_text(metric["metric_id"])
        aliases = [_retrieval_text(alias) for alias in metric.get("aliases", [])]
        terms = [name, *aliases]
        title_grams = _chinese_grams(" ".join(terms))
        context_grams = _chinese_grams(" ".join(
            metric.get(key) or "" for key in ("domain", "business_definition", "calculation_notes")
        ))
        frequencies.update(title_grams | context_grams)
        entries.append((metric, name, metric_id, terms, title_grams, context_grams))

    candidates = []
    for metric, name, metric_id, terms, title_grams, context_grams in entries:
        exact = max((35 + min(len(term), 25) + 3 * (term == name)
                     for term in terms if term and _mentions(query, term)), default=0)
        if name.endswith("数") and len(name) >= 5 and _mentions(query, name[:-1]):
            exact = max(exact, 32 + len(name))
        short_terms = {piece for term in terms for piece in re.findall(r"[a-z]+[0-9]*\+|[a-z]{2,}[0-9]*", term)}
        if any(_mentions(query, term) for term in short_terms):
            exact = max(exact, 25)
        if _mentions(query, metric_id):
            exact = 100
        title_matches = title_grams & query_grams
        context_matches = (context_grams & query_grams) - title_matches
        title_score = sum(math.log1p(len(entries) / frequencies[gram]) * (len(gram) - 1)
                          for gram in sorted(title_matches))
        context_score = sum(math.log1p(len(entries) / frequencies[gram]) * (len(gram) - 1)
                            for gram in sorted(context_matches))
        if exact or len(title_matches) >= 2 or any(len(gram) == 3 for gram in context_matches):
            score = exact + min(title_score * 0.65, 16) + min(context_score * 0.12, 5)
            candidates.append({**metric, "score": round(score, 3)})
    candidates.sort(key=lambda item: -item["score"])
    return candidates[:max(0, top_k)]


def _v2_metadata():
    stat = MAPPINGS_V2_PATH.stat()
    return _load_v2_metadata(MAPPINGS_V2_PATH, (stat.st_mtime_ns, stat.st_size), effective_sensitive_columns())


@lru_cache(maxsize=1)
def _load_v2_metadata(path, _stamp, sensitive):
    mappings = json.loads(path.read_text(encoding="utf-8"))
    ontology = json.loads((ONTOLOGY_DIR / "ontology_mappings_v2.json").read_text(encoding="utf-8"))
    tables = {}
    for class_id, mapping in mappings["classes"].items():
        table = mapping["table"]
        normalization = {rule["field"]: rule["rule"]
                         for rule in ontology["classes"].get(class_id, {}).get("normalization_rules", [])}
        enums = {}
        times = {}
        for field, metadata in mapping["fields"].items():
            if metadata["status"] != "active" or is_sensitive_column(table, field, sensitive=sensitive):
                continue
            qualified = f"{table}.{field}"
            enum = mappings["enum_aliases"].get(qualified) or metadata.get("enum")
            if enum:
                enums[field] = enum
            if _TIME_COLUMN.search(field) and not field.endswith("load_time"):
                times[field] = metadata["description"]
        tables[table] = {"enums": enums, "times": times, "normalization": normalization}
    return tables


def _identifier(value):
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ValueError("指标配置包含无效标识符")
    return describe_identifier(value)


def _column(column, qualifier=None):
    return f"{_identifier(qualifier)}.{_identifier(column)}" if qualifier else _identifier(column)


def _dimension_expression(table, field, qualifier=None):
    column = _column(field, qualifier)
    metadata = _v2_metadata()[table]
    if field not in metadata["normalization"]:
        return column
    normalized = f"lower(trim({column}))"
    if (table, field) not in {("dwd_user_info", "gender"), ("dwd_coll_action", "action_type")}:
        # contact_channel 已保存规范值，仍统一清理大小写和两端空格。
        return normalized
    enum = metadata["enums"][field]
    cases = []
    for code, aliases in enum.items():
        values = sorted({value.casefold() for value in [code, *aliases]})
        literals = ", ".join(map(_sql_literal, values))
        cases.append(f"WHEN {normalized} IN ({literals}) THEN {_sql_literal(code)}")
    fallback = "'unknown'" if field == "gender" else normalized
    return f"CASE {' '.join(cases)} ELSE {fallback} END"


def _group_fields(group_by):
    if group_by is None:
        return []
    if isinstance(group_by, str):
        group_by = [group_by]
    if not isinstance(group_by, list) or len(group_by) > 1 or any(
        not isinstance(field, str) for field in group_by
    ):
        raise ValueError("分组仅支持一个维度或一个时间粒度")
    return group_by


def _snapshot_sql(expression, params):
    # 返回可直接执行的 SQL，供结果展示、审计和下游重试复用。
    return _SNAPSHOT.sub(lambda match: _sql_literal(params[match["parameter"]]) if match["parameter"]
                         else match[0], expression)


def _time_scope(metric, source, override, qualifier=None):
    default_table, _, default_field = metric["default_time_field"].rpartition(".")
    if default_table != source:
        raise ValueError("指标默认时间字段与事实表不一致")
    allowed = _v2_metadata()[source]["times"]
    if override is None:
        field = default_field
    elif isinstance(override, str):
        field = override.removeprefix(source + ".")
    else:
        raise ValueError("指定的时间字段必须是列名")
    if field not in allowed and field != default_field:
        raise ValueError("指定的时间字段不在事实表的业务时间白名单内")
    column = _column(field, qualifier)
    # 批次月份按月首归属，区间边界仍以完整日期比较。
    interval_column = f"({column} || '-01')" if field == "cohort_month" else column
    return f"{source}.{field}", column, interval_column


def _aggregate(metric, params):
    aggregation = metric.get("aggregation")
    if aggregation not in _AGGREGATIONS:
        raise ValueError("指标的聚合方式需要下游处理")
    measure = _snapshot_sql(_expression(metric["measure_expr"]), params)
    call = f"COUNT(DISTINCT {measure})" if aggregation == "COUNT_DISTINCT" else f"{aggregation}({measure})"
    predicates = [_snapshot_sql(_expression(item), params) for item in metric["base_where"]]
    where = " AND ".join(f"({item})" for item in predicates)
    return call, where


def _composite_expression(metric, index, source, params):
    mode = metric.get("compose_mode")
    if mode == "ratio":
        numerator, denominator = metric["numerator_id"], metric["denominator_id"]
        formula = f"1.0 * {{{numerator}}} / NULLIF({{{denominator}}}, 0)"
    elif mode == "formula":
        formula = metric["formula"]
    else:
        raise ValueError("自定义多步骤口径需要下游处理")
    tokens, dependencies = _formula_parts(formula)
    aggregates = {}
    where = []
    for key in sorted(dependencies):
        part = index.get(key, {})
        if part.get("metric_type") != "atomic" or part.get("source_table") != source:
            raise ValueError("跨表指标或多级公式需要下游处理")
        call, condition = _aggregate(part, params)
        where.append(condition)
        aggregates[key] = f"{call} FILTER (WHERE {condition})" if condition else call
    expression = " ".join(
        f"CAST({aggregates[token.group(1)]} AS REAL)" if token.group(1) else token.group()
        for token in tokens
    )
    # 过滤掉没有任何口径样本的分组，同时保留只有分母、分子为零的分组。
    group_population = " OR ".join(f"({condition})" for condition in dict.fromkeys(where)) if all(where) else ""
    return expression, group_population


def _fpd_expression(metric, params):
    parts = _FPD_SOURCE.fullmatch(metric.get("custom_sql", "").strip())
    if not parts:
        raise ValueError("首逾率公式已变更，需要下游处理")
    expression = _expression(parts["measure"])
    maturity = _snapshot_sql(parts["maturity"], params)
    as_of = params["as_of"]
    if as_of != DEFAULT_AS_OF:
        if "p.overdue_days" not in expression:
            raise ValueError("首逾率公式无法还原历史快照")
        snapshot = _sql_literal(as_of)
        due = f"(CASE WHEN p.extension_date > {snapshot} THEN p.original_due_date ELSE p.due_date END)"
        elapsed = f"(julianday(CASE WHEN p.paid_date <= {snapshot} THEN p.paid_date ELSE {snapshot} END) - julianday({due}))"
        expression = expression.replace("p.overdue_days", elapsed)
        maturity = maturity.replace("p.due_date", due)
    return expression, parts["source"], ["l.loan_status = 'disbursed'", "p.installment_no = 1", maturity]


def _compile_v2(metric, index, start, end, as_of, filters, group_by, override, registry):
    metric_id = metric["metric_id"]
    source = metric.get("source_table") or metric["default_time_field"].partition(".")[0]
    metadata = _v2_metadata()
    if source not in metadata:
        raise ValueError("指标事实表未在本体中登记")
    params = metric_sql_parameters(registry.get("business_period"), as_of=as_of)
    group_by = _group_fields(group_by)
    from_sql = _identifier(source)
    where = []
    group_population = ""
    qualifier = None
    is_first_default = metric_id in _FPD_METRICS
    is_balance = metric_id == _BALANCE_METRIC
    if (is_first_default or is_balance) and as_of > DEFAULT_AS_OF:
        raise ValueError("该指标需要指定数仓观测日或以前的日期")
    if is_first_default:
        qualifier = "l"
        expression, from_sql, where = _fpd_expression(metric, params)
    elif metric.get("metric_type") == "atomic":
        expression, condition = _aggregate(metric, params)
        if condition:
            where.append(condition)
    elif metric.get("metric_type") == "composite":
        expression, group_population = _composite_expression(metric, index, source, params)
    else:
        raise ValueError("指标类型未登记")

    time_field, time_column, interval_column = _time_scope(metric, source, override, qualifier)
    if start is not None:
        where.append(f"{interval_column} >= {_sql_literal(start)}")
    if end is not None:
        where.append(f"{interval_column} < {_sql_literal(end)}")
    if (not (is_first_default or is_balance) and as_of not in (DEFAULT_AS_OF, date.max.isoformat())
            and (end is None or end > as_of)):
        where.append(f"{interval_column} < date({_sql_literal(as_of)}, '+1 day')")

    enums = dict(metadata[source]["enums"])
    dimensions = {field: _dimension_expression(source, field, qualifier) for field in enums}
    if is_balance:
        # 每个还款分期只关联一笔借款，连接保持分期粒度。
        filter_fields = filters.keys() if isinstance(filters, dict) else [
            item.get("field") for item in filters if isinstance(item, dict)
        ] if isinstance(filters, list) else ()
        historical = as_of != DEFAULT_AS_OF
        if "product_type" in group_by or "product_type" in filter_fields or historical:
            from_sql += (' JOIN "dwd_loan_application" AS l'
                         ' ON "dwd_repay_schedule"."loan_apply_id" = l."loan_apply_id"')
            enums["product_type"] = metadata["dwd_loan_application"]["enums"]["product_type"]
            dimensions["product_type"] = _column("product_type", "l")
        if historical:
            if metric["measure_expr"] != "principal_due - paid_principal" or metric["base_where"]:
                raise ValueError("余额公式已变更，无法还原历史快照")
            snapshot = _sql_literal(as_of)
            where.append(f"l.disbursement_time < date({snapshot}, '+1 day')")
            expression = (
                "SUM(principal_due - CASE "
                f"WHEN paid_date <= {snapshot} THEN paid_principal "
                f"WHEN partial_paid_date <= {snapshot} THEN partial_paid_principal ELSE 0 END)"
            )

    filter_where, applied_filters = _compile_filters(filters, dimensions, enums)
    where.extend(filter_where)
    select = f"{expression} AS {_identifier(metric_id)}"
    group_sql = ""
    if group_by:
        field = group_by[0]
        if field == "month":
            column = f"substr({time_column}, 1, 7)"
        elif field == "quarter":
            column = (f"substr({time_column}, 1, 4) || '-Q' || "
                      f"((CAST(substr({time_column}, 6, 2) AS INTEGER) - 1) / 3 + 1)")
        elif field in dimensions:
            column = dimensions[field]
        else:
            raise ValueError("指定的分组维度不在该指标的白名单内")
        select = f"{column} AS {_identifier(field)}, {select}"
        group_sql = f" GROUP BY {column}"
        if group_population:
            group_sql += f" HAVING COUNT(*) FILTER (WHERE {group_population}) > 0"
        group_sql += " ORDER BY 1"
    where_sql = " WHERE " + " AND ".join(f"({condition})" for condition in where) if where else ""
    sql = f"SELECT {select} FROM {from_sql}{where_sql}{group_sql};"
    citation = {
        "source": METRIC_REGISTRY_PATH.relative_to(PROJECT_ROOT).as_posix(),
        "registry_version": registry["version"],
        "answer_type": "table_grouped" if group_by else metric["answer_type"],
        "time_field": time_field,
        "time_column": time_column,
        "start": start,
        "end": end,
        "as_of": as_of,
        "filters": applied_filters,
        "group_by": group_by,
        "base_where": metric.get("base_where", []),
        "select_expr": expression,
    }
    return sql, [], citation


def _metric_card(metric):
    return {key: metric.get(key, default) for key, default in {
        "metric_id": None, "name": "", "aliases": [], "department_owner": "",
        "business_definition": "", "calculation_notes": "", "default_time_field": None,
        "primary_tables": [], "conflict_group": None, "base_where": [], "as_of_mode": "point_in_time",
        "compiled_sql": metric.get("select_expr"),
    }.items()}


def compile_metric_sql(
    metric_id, start, end, as_of, filters, group_by, time_field_override=None, registry=None
) -> tuple[str, list, dict]:
    """根据指标目录与白名单编译只读查询，时间范围为左闭右开。"""
    registry = load_registry() if registry is None else registry
    index = {metric["metric_id"]: metric for metric in registry["metrics"]}
    if not isinstance(metric_id, str) or metric_id not in index:
        raise ValueError("指标未在目录中登记")
    metric = index[metric_id]
    start = _checked_date(start, "起始日期")
    end = _checked_date(end, "结束日期")
    as_of = _checked_date(as_of, "观测日") or DEFAULT_AS_OF
    _check_as_of_mode(metric, as_of)
    if start is not None and end is not None and start >= end:
        raise ValueError("起始日期必须早于结束日期，结束当天不计入")
    if "base_from" in metric:
        sql, params, citation = _compile_legacy(
            metric, start, end, as_of, filters, group_by, time_field_override, registry,
        )
    else:
        sql, params, citation = _compile_v2(
            metric, index, start, end, as_of, filters, group_by, time_field_override, registry,
        )
    citation = _metric_card(metric) | citation
    return sql, params, citation


def _intent_prompt(candidates, registry, as_of):
    cards = [_metric_card(metric) for metric in candidates]
    tables = {}
    metadata = {} if all("base_from" in metric for metric in candidates) else _v2_metadata()
    for metric, card in zip(candidates, cards):
        if "base_from" in metric:
            card["allowed_time_fields"] = metric["allowed_time_fields"]
            card["allowed_dimensions"] = metric["allowed_dimensions"]
        for table in card["primary_tables"]:
            if table in metadata and table not in tables:
                schema = metadata[table]
                tables[table] = {
                    "业务时间列": schema["times"],
                    "枚举维度及别名": schema["enums"],
                    "归一化规则": schema["normalization"],
                }
        if metric["metric_id"] == _BALANCE_METRIC:
            card["关联维度"] = {"product_type": {
                "来源表": "dwd_loan_application",
                "枚举值及别名": metadata["dwd_loan_application"]["enums"]["product_type"],
            }}
    sections = {
        "候选指标": json.dumps(cards, ensure_ascii=False),
        "业务枚举": json.dumps(tables or registry.get("enums", {}), ensure_ascii=False),
        "全局业务观测日": as_of,
    }
    if "dimension_enums" in registry:
        sections["维度枚举"] = json.dumps(registry["dimension_enums"], ensure_ascii=False)
    instructions = (
        "你是借贷指标意图解析器。只输出一个 JSON 对象，禁止生成 SQL。"
        "字段为 mode（compile、guidance_only 或 none）、metric_id（候选 ID 或 null）、"
        "related_metric_ids（相关候选 ID 数组）、start、end、time_field_override、"
        "group_by、filters、reason（一句中文）。缺省值用 null，空数组用 []。"
        "无论处理模式如何，都要根据问句填写面向结果质检的字段。"
        "derived_calcs 为字符串数组，按要求选 yoy（同比）、mom（环比）、share（占比）、top_n（取排名前若干项），没有派生计算时为 []。"
        "time_grain 为 day、week、month、quarter、year 或 null，表示输出的时间粒度。"
        "仅在同时要求返回基础量值和占比时令 requires_quantity 为 true，其余为 false。"
        "share_scope 为 full（全量拆分，占比应合计为 100%）、subset（局部、筛选或 TopN 占比）或 null。"
        "日期为 YYYY-MM-DD，start 含当天，end 是排除的第一天。"
        "仅在问题明确指定快照日时另填 as_of。默认从全局业务观测日起解析相对日期。"
        "compile 仅用于纯单一标准指标的单值或常规维度分组，不能省略期间、口径或筛选条件。"
        "time_field_override 只在用户明确指定其他业务时间列时填写，区分提交、审批、放款和到账。"
        "group_by 最多一个维度，使用事实表枚举列名、卡片明确允许的关联列名、month 或 quarter。"
        "filters 格式为 [{field,operator,value}]，operator 为 eq 或 in，只使用允许的枚举维度和值。"
        "同名字段优先使用指标事实表字段，其他关联维度只有卡片明确列出才能用于 compile。"
        "同时要求额外计算列（占比、比重、份额、同比、环比、TopN 排名等）或并列返回多个不同指标时，"
        "必须使用 guidance_only 并列出命中的标准指标，让 L2 或下游生成完整 SQL，禁止只编译单指标而漏列。"
        "历史拉链、需关联筛选或跨粒度计算也使用 guidance_only。"
        "营销活动本身的实际支出是 dim_mkt_campaign.actual_spend，属于活动属性，返回 none 交给 L2。"
        "渠道日投放总花费是 dws_mkt_channel_cost_daily.total_cost，不可代替营销活动的实际支出。"
        "存在口径冲突且无法确定具体口径时使用 guidance_only，并列出相关指标。"
        "无关问题、预测或不需要标准指标的业务解释返回 none。\n"
    )
    return instructions + "\n".join(f"{key}：{value}" for key, value in sections.items()), sections


def _call_metric_llm(question: str, system_prompt: str) -> str:
    content, _ = call_chat_completion_audited(L1, question, system_prompt, question)
    return content


def _analysis_spec(intent):
    calcs = intent.get("derived_calcs")
    valid_calcs = [calc for calc in calcs if calc in ("yoy", "mom", "share", "top_n")] if isinstance(calcs, list) else []
    grain = intent.get("time_grain")
    share_scope = intent.get("share_scope")
    return {
        "derived_calcs": list(dict.fromkeys(valid_calcs)),
        "time_grain": grain if grain in ("day", "week", "month", "quarter", "year") else None,
        "requires_quantity": intent.get("requires_quantity") is True,
        "share_scope": share_scope if share_scope in ("full", "subset") else None,
    }


def _guidance(details, cards, reason, analysis_spec):
    details["items"]["处理模式"] = "口径增强下传"
    details["injected_to_model"]["下游指标口径"] = json.dumps(cards, ensure_ascii=False)
    return {"matched": False, "mode": "guidance_only", "reason": reason, "metric_guidance": cards,
            "analysis_spec": analysis_spec}


def _answer_text(citation, result):
    name = citation["name"]
    if "rows" in result:
        if not result["rows"]:
            return f"{name}：无符合条件的分组"
        return f"{name}：{json.dumps(result['rows'], ensure_ascii=False)}"
    value = result["value"]
    if value is None:
        return f"{name}：无可计算结果"
    display = f"{value:.2%}" if citation["answer_type"] == "scalar_rate" else f"{value:,.2f}".rstrip("0").rstrip(".")
    return f"{name}：{display}"


def resolve_with_metric_layer(question, conn, as_of=DEFAULT_AS_OF, llm_caller=None, *, trace_details=None,
                              time_role_resolution=None) -> dict:
    """解析并执行治理指标。注入的 caller 可返回 JSON 文本或字典。"""
    details = {} if trace_details is None else trace_details
    items = details.setdefault("items", {})
    items["处理模式"] = "未命中"
    analysis_spec = _analysis_spec({})
    current_only_metric = None

    def no_match(reason, **extra):
        if current_only_metric:
            return unsupported(unsupported_as_of_message(as_of))
        return {"matched": False, "mode": "none", "reason": reason, "analysis_spec": analysis_spec, **extra}

    def unsupported(reason):
        items["处理模式"] = "观测日不受支持"
        return {"matched": False, "mode": "none", "reason": reason, "analysis_spec": analysis_spec,
                "status": "unsupported_as_of", "stop_routing": True, "answer_text": reason, "generated_sql": None}

    try:
        registry = load_registry()
        as_of = _checked_date(as_of, "全局业务观测日") or DEFAULT_AS_OF
        if as_of != DEFAULT_AS_OF:
            current_only_metric = detect_current_only_metric(question, registry)
        candidates = retrieve_candidate_metrics(question, registry)
        items["候选指标摘要"] = {"数量": len(candidates), "代表指标": [item["name"] for item in candidates[:5]]}
        items["候选召回指标"] = [
            {"指标 ID": item["metric_id"], "名称": item["name"], "得分": item["score"]} for item in candidates
        ]
        if not candidates:
            return no_match("本地召回未找到相关标准指标")
        caller = llm_caller if llm_caller is not None else _call_metric_llm
        system_prompt, sections = _intent_prompt(candidates, registry, as_of)
        details["injected_to_model"] = {"L1 意图模型提示词": system_prompt}
        with capture_prompt_sections(L1, sections):
            reply = caller(question, system_prompt)
        intent = parse_json(reply) if isinstance(reply, str) else reply
    except (OSError, RuntimeError, ValueError, KeyError, IndexError, TypeError) as exc:
        return no_match(f"L1 意图解析失败（{type(exc).__name__}）", status="error")

    if current_only_metric:
        return unsupported(unsupported_as_of_message(as_of))
    if not isinstance(intent, dict):
        return no_match("L1 意图必须是 JSON 对象")
    analysis_spec = _analysis_spec(intent)
    mode = intent.get("mode")
    legacy_plan = "mode" not in intent and type(intent.get("can_answer_by_metric")) is bool
    if legacy_plan:
        mode = "compile" if intent["can_answer_by_metric"] else "none"
    if mode not in ("compile", "guidance_only", "none"):
        return no_match("L1 意图缺少有效的处理模式")

    reason = intent.get("reason")
    reason = reason.strip()[:300] if isinstance(reason, str) else ""
    if mode == "none":
        return no_match(reason or "模型判断无需使用标准指标")

    index = {metric["metric_id"]: metric for metric in candidates}
    metric_id = intent.get("metric_id")
    related = intent.get("related_metric_ids", [])
    if not isinstance(related, list) or any(not isinstance(key, str) or key not in index for key in related):
        return no_match("关联指标必须来自候选列表")
    if metric_id is not None and (not isinstance(metric_id, str) or metric_id not in index):
        return no_match("选中指标必须来自候选列表")
    metric_ids = list(dict.fromkeys(([metric_id] if metric_id else []) + related))
    if not metric_ids:
        return no_match("L1 意图未选出相关标准指标")

    cards = [_metric_card(index[key]) for key in metric_ids]
    details["matched_metric"] = cards[0]
    items["选中指标"] = {"指标 ID": cards[0]["metric_id"], "名称": cards[0]["name"]}
    time_override = intent.get("time_field_override")
    if time_role_resolution:
        time_override = time_role_resolution["field"]
        if time_override == index[metric_ids[0]]["default_time_field"]:
            time_override = None
    items["解析条件"] = {
        "起始日期": intent.get("start"), "结束日期（当天不计）": intent.get("end"),
        "快照日期": intent.get("as_of"), "指定时间列": time_override,
        "筛选": intent.get("filters") or [], "分组": intent.get("group_by") or [],
    }
    try:
        # 非默认的请求观测日由调用方确定，不能被模型回填的日期覆盖。
        effective_as_of = as_of
        if as_of == DEFAULT_AS_OF:
            effective_as_of = _checked_date(intent.get("as_of"), "快照日期") or as_of
        for key in metric_ids:
            _check_as_of_mode(index[key], effective_as_of)
    except UnsupportedAsOfError as exc:
        return unsupported(str(exc))
    except ValueError as exc:
        return _guidance(details, cards, str(exc), analysis_spec)
    if (mode == "guidance_only" or metric_id is None or len(cards) > 1
            or analysis_spec["derived_calcs"] or _COMPLEX_TRANSFORM.search(question)):
        return _guidance(details, cards, reason if mode == "guidance_only" and reason else
                         "问题需要组合指标或复杂计算，已提供相关指标口径", analysis_spec)

    try:
        sql, params, citation = compile_metric_sql(
            metric_id, intent.get("start"), intent.get("end"), effective_as_of,
            intent.get("filters"), intent.get("group_by"), time_override, registry,
        )
    except (ValueError, KeyError, TypeError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) else "指标配置无法用于确定性编译"
        return _guidance(details, cards, reason, analysis_spec)

    details["generated_sql"] = sql
    violations = detect_sql_security_violations(sql)
    if any(token.strip('`"[]') == "load_extension" for kind, token in _sql_tokens(sql)
           if kind in ("word", "identifier")):
        violations.append("unauthorized_sql_operation")
    if violations:
        return no_match("指标 SQL 未通过只读安全检查", status="blocked", security_violations=violations)

    try:
        cursor = conn.execute(sql, params)
        if citation["answer_type"] == "table_grouped":
            columns = [column[0] for column in cursor.description]
            result = {"rows": [dict(zip(columns, row)) for row in cursor]}
        else:
            result = {"value": cursor.fetchone()[0]}
    except sqlite3.Error as exc:
        return no_match(f"L1 指标 SQL 执行失败（{type(exc).__name__}）", status="error")

    items["处理模式"] = "确定性编译"
    items["选中指标"].update({"时间字段": citation["time_field"], "口径公式": citation["select_expr"],
                            "固定筛选条件": citation["base_where"]})
    return {"matched": True, "mode": "compile", "generated_sql": sql, "citation": citation,
            "answer_text": _answer_text(citation, result), "analysis_spec": analysis_spec, **result}
