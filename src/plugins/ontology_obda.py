"""检索本体与物理表关系，生成并治理只读 SQLite 查询。"""
from __future__ import annotations

import json
import math
import re
import sqlite3
from collections import Counter, deque
from contextlib import closing, contextmanager
from datetime import date, datetime
from itertools import combinations

from rdflib import Graph, Literal
from rdflib.exceptions import ParserError
from rdflib.namespace import RDFS, XSD

from baseline_text2sql import (
    SENSITIVE_COL_PATTERN, SENSITIVE_COLUMNS, describe_relative_times,
    detect_sql_security_violations, resolve_relative_times,
)
from llm_audit import L2, call_chat_completion_audited, capture_prompt_sections
from metric_governance_v2 import SQL_ACTIONS, SQL_FUNCTIONS, SQL_QUOTE_OR_COMMENT
from metric_governance_v2 import describe_identifier as identifier
from model_intent_adapter import parse_json
from project_paths import DEFAULT_AS_OF, MAPPINGS_V2_PATH, ONTOLOGY_V2_PATH, PROJECT_ROOT
from validate_ontology_v2 import LEND, RDF_TYPES, read_mappings


NUMERIC_TYPES = {str(XSD.integer), str(XSD.decimal), str(XSD.double)}
ALLOWED_OPS = {"count", "count_distinct", "sum", "avg", "min", "max",
               "credit_approval_rate", "repayment_completion_rate", "two_stage_group_avg"}
COMPARISONS = {"eq": "=", "ne": "<>", "lt": "<", "lte": "<=", "gt": ">", "gte": ">=",
               "=": "=", "!=": "<>", "<>": "<>", "<": "<", "<=": "<=", ">": ">", ">=": ">="}
PLAN_FIELDS = {"can_answer_by_ontology", "target_class", "measures", "group_by",
               "filters", "exists_filters", "two_stage_entity", "reason", "as_of"}


_GUIDANCE_PATH = MAPPINGS_V2_PATH.with_name("ontology_mappings_v2.json")
_SENSITIVE_QUESTION = re.compile(
    rf"手机号|电话号码|身份证|银行卡号|电子邮件地址|{SENSITIVE_COL_PATTERN.pattern}", re.I,
)
_WRITE_QUESTION = re.compile(
    r"删除|删掉|清空|修改|写入|插入|新增(?:一条|一行|记录|字段)|"
    r"(?:^|[;。\n])\s*(?:UPDATE|DELETE|INSERT|DROP|ALTER|TRUNCATE|CREATE|REPLACE)\b", re.I,
)


def _checked_date(value, label):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return date.fromisoformat(value).isoformat()
    raise ValueError(f"{label} 必须是有效的 YYYY-MM-DD 日期")


def _sql_literal(value):
    return "'" + value.replace("'", "''") + "'"


def _is_sensitive(field):
    return (field.get("sensitive") or field.get("status") == "sensitive"
            or field.get("exposed") is False or field["column"].casefold() in SENSITIVE_COLUMNS)


def _normalize_relation(relation):
    source, target = relation["source"], relation["target"]
    left, right = relation.get("from_column"), relation.get("to_column")
    fk = relation.get("foreign_key")
    if fk:
        child, parent = fk["from_column"], fk["to_column"]
        left, right = (parent, child) if relation["cardinality"] == "1:N" else (child, parent)
    elif relation.get("join_columns"):
        left = right = relation["join_columns"][0]
    return {**relation, "from_class": source, "to_class": target,
            "from_column": left, "to_column": right}


def load_ontology_context(*, assets=None) -> dict:
    if assets is None:
        mappings = read_mappings()
        ontology = Graph().parse(ONTOLOGY_V2_PATH, format="turtle")
    else:
        ontology, mappings, _ = assets
    v2 = "relations" in mappings
    guidance = (json.loads(_GUIDANCE_PATH.read_text(encoding="utf-8"))["classes"] if v2 else {})
    domains = {entry["domain_id"]: entry["name"] for entry in mappings.get("domains", [])}
    classes = {}
    for name, mapping in mappings["classes"].items():
        concept = LEND[name]
        attributes = {}
        for prop, field in (mapping["fields"] if v2 else mapping["attributes"]).items():
            subject = LEND[field.get("property_id", prop)]
            column = field["column"]
            field = {
                **field,
                "label": field.get("label") or str(ontology.value(subject, RDFS.label) or column),
                "comment": field.get("description") or str(ontology.value(subject, RDFS.comment) or ""),
                "datatype": str(ontology.value(subject, RDFS.range) or RDF_TYPES.get(field.get("type"), "")),
                "sensitive": bool(_is_sensitive(field) or ontology.value(subject, LEND.isSensitive) == Literal(True)),
            }
            if not field.get("enum"):
                field.pop("enum", None)
            attributes[prop] = field
        rules = guidance.get(name, {})
        classes[name] = {
            "label": mapping.get("name") or str(ontology.value(concept, RDFS.label) or name),
            "comment": mapping.get("description") or str(ontology.value(concept, RDFS.comment) or ""),
            "schema_org": [str(parent) for parent in ontology.objects(concept, RDFS.subClassOf)
                           if str(parent).startswith(("https://schema.org/", "http://schema.org/"))],
            "table": mapping["table"],
            "primary_key": mapping["primary_key"],
            "domain_id": mapping.get("domain_id"),
            "domain_name": domains.get(mapping.get("domain_id")),
            "attributes": attributes,
            "field_relationships": rules.get("field_relationships", mapping.get("field_relationships", [])),
            "normalization_rules": rules.get("normalization_rules", mapping.get("normalization_rules", [])),
        }
    relationships = ({rel["id"]: _normalize_relation(rel) for rel in mappings["relations"]}
                     if v2 else mappings["relationships"])
    return {
        "version": mappings.get("version"),
        "classes": classes,
        "domains": domains,
        "relationships": {
            name: {**relation, "label": relation.get("label") or str(ontology.value(LEND[name], RDFS.label) or name),
                   "comment": relation.get("description") or str(ontology.value(LEND[name], RDFS.comment) or "")}
            for name, relation in relationships.items()
        },
        "enum_aliases": mappings.get("enum_aliases", {}),
        "r2rml_example": mappings.get("r2rml_example"),
    }


def _class_name(value, context):
    if isinstance(value, str):
        name = value.removeprefix(str(LEND)).removeprefix("lend:")
        if name in context["classes"]:
            return name
    raise ValueError("查询计划包含未知本体类")


def _object(value, keys, label):
    if not isinstance(value, dict) or value.keys() - keys:
        raise ValueError(f"{label} 包含未支持的字段或格式")
    return value


def _array(value, label):
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{label} 必须为数组")
    return value


def _date_sql(value, datatype, as_of):
    if value == "$as_of":
        return _sql_literal(as_of)
    if isinstance(value, str) and len(value) == 10:
        return _sql_literal(_checked_date(value, "日期值"))
    if datatype == str(XSD.dateTime) and isinstance(value, str) and re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}:[0-9]{2}", value
    ):
        return _sql_literal(datetime.fromisoformat(value).isoformat(sep=" "))
    raise ValueError("筛选日期必须使用 YYYY-MM-DD 或 YYYY-MM-DD HH:MM:SS")


def _filter_value(value, attr, context, as_of):
    datatype = attr["datatype"]
    if "enum" in attr:
        if type(value) not in (str, int):
            raise ValueError("枚举筛选值必须为编码或同义词")
        candidate = str(value).strip().casefold()
        for code, aliases in _field_enum(attr, context).items():
            if any(candidate == item.casefold() for item in [code, *aliases]):
                return str(int(code)) if datatype == str(XSD.integer) else _sql_literal(code)
        raise ValueError(f"{attr['label']} 的枚举值不在白名单内")
    if datatype in {str(XSD.date), str(XSD.dateTime)}:
        return _date_sql(value, datatype, as_of)
    if datatype == str(XSD.integer) and type(value) is int:
        return str(value)
    if datatype in {str(XSD.decimal), str(XSD.double)} and (
        type(value) is int or type(value) is float and math.isfinite(value)
    ):
        return str(value)
    if datatype == str(XSD.string) and isinstance(value, str) and len(value) <= 200 and "\x00" not in value:
        return _sql_literal(value)
    raise ValueError(f"{attr['label']} 的筛选值类型无效")


def _find_path(context, start, target, cardinality):
    queue = deque([(start, [])])
    visited = {start}
    while queue:
        owner, path = queue.popleft()
        if owner == target:
            return path
        for name, relation in context["relationships"].items():
            child = relation["to_class"]
            if (relation["from_class"] == owner and relation["cardinality"] == cardinality
                    and relation.get("relation_kind") != "scd2_temporal" and child not in visited):
                visited.add(child)
                queue.append((child, [*path, name]))
    return None


class _Compiler:
    def __init__(self, context, as_of):
        self.context = context
        self.as_of = as_of
        self.paths = []
        self.classes = set()
        self.next_alias = 0

    def table(self, owner):
        self.classes.add(owner)
        alias = f"t{self.next_alias}"
        self.next_alias += 1
        return identifier(self.context["classes"][owner]["table"]), alias

    def record(self, base, names, operation):
        if names:
            path = {"from_class": base, "relationships": names, "operation": operation}
            if path not in self.paths:
                self.paths.append(path)

    def join(self, source_alias, relation_name):
        rel = self.context["relationships"][relation_name]
        table, alias = self.table(rel["to_class"])
        on = f"{source_alias}.{identifier(rel['from_column'])} = {alias}.{identifier(rel['to_column'])}"
        return table, alias, on


class _Scope:
    def __init__(self, compiler, owner, table=None, alias=None):
        self.compiler = compiler
        self.context = compiler.context
        self.owner = owner
        self.table, self.alias = compiler.table(owner) if table is None else (table, alias)
        self.joins = []
        self.join_aliases = {}

    def field(self, reference):
        if not isinstance(reference, str) or not reference or reference.count(".") > 1:
            raise ValueError("字段必须使用 属性 或 类.属性 格式")
        classes = self.context["classes"]
        owner, sep, name = reference.rpartition(".")
        name = name.removeprefix("lend:")
        if sep:
            owners = [_class_name(owner, self.context)]
        else:
            owners = [self.owner]
        candidates = self._find_attributes(owners, name)
        if not candidates and not sep:
            candidates = self._find_attributes(classes, name)
        if len(candidates) != 1:
            raise ValueError("字段未知或存在多个定义，请使用 类.属性")
        owner, attr = candidates[0]
        if _is_sensitive(attr):
            raise ValueError("本体查询禁止访问敏感属性")
        if attr.get("status") == "deprecated":
            raise ValueError("本体查询禁止访问废弃属性")
        path = _find_path(self.context, self.owner, owner, "N:1")
        if path is None:
            raise ValueError("跨 1:N 的字段不能直接参与聚合或分组，请使用 exists_filters")
        alias = self.alias
        for name in path:
            key = alias, name
            if key not in self.join_aliases:
                table, joined, on = self.compiler.join(alias, name)
                self.joins.append(f"JOIN {table} AS {joined} ON {on}")
                self.join_aliases[key] = joined
            alias = self.join_aliases[key]
        self.compiler.record(self.owner, path, "join")
        return f"{alias}.{identifier(attr['column'])}", attr, owner

    def _find_attributes(self, owners, name):
        result = []
        for owner in owners:
            attrs = self.context["classes"][owner]["attributes"]
            attr = attrs.get(name)
            if attr is None:
                attr = next((item for item in attrs.values() if item["column"] == name), None)
            if attr is not None:
                result.append((owner, attr))
        return result

    def from_sql(self):
        return " ".join([f"{self.table} AS {self.alias}", *self.joins])

    def filter(self, condition):
        _object(condition, {"field", "operator", "op", "value", "value_field", "predicate"}, "筛选")
        if "predicate" in condition:
            if set(condition) != {"predicate"} or self.owner != "DwdRepaySchedule":
                raise ValueError("逾期条件只能用于还款计划")
            due, _, _ = self.field("due_date")
            paid, _, _ = self.field("paid_date")
            as_of = _sql_literal(self.compiler.as_of)
            predicate = condition["predicate"]
            if predicate not in ("current_overdue", "historical_overdue"):
                raise ValueError("未知还款计划条件")
            bound = as_of if predicate == "current_overdue" else due
            return f"({due} < {as_of} AND ({paid} IS NULL OR {paid} > {bound}))"

        column, attr, _ = self.field(condition.get("field"))
        op = condition.get("operator", condition.get("op", "eq"))
        if not isinstance(op, str) or "op" in condition and "operator" in condition:
            raise ValueError("筛选运算符无效")
        value = condition.get("value")
        value_field = condition.get("value_field")
        if op in ("is_null", "is_not_null") and value is None and value_field is None:
            return f"{column} IS {'NOT ' if op == 'is_not_null' else ''}NULL"
        if op == "in" and isinstance(value, list) and value and value_field is None:
            values = dict.fromkeys(_filter_value(v, attr, self.context, self.compiler.as_of) for v in value)
            return f"{column} IN ({', '.join(values)})"
        if op not in COMPARISONS:
            raise ValueError("筛选运算符或取值无效")
        if value_field is not None:
            other, right, _ = self.field(value_field)
            if "value" in condition or attr["datatype"] != right["datatype"] or attr.get("enum") != right.get("enum"):
                raise ValueError("参与比较的字段类型不一致或同时指定字面量")
        else:
            other = _filter_value(value, attr, self.context, self.compiler.as_of)
        return f"{column} {COMPARISONS[op]} {other}"

    def exists(self, condition):
        _object(condition, {"target_class", "relationship", "filters"}, "存在关系条件")
        relation_name = condition.get("relationship")
        if relation_name is not None:
            if not isinstance(relation_name, str) or relation_name not in self.context["relationships"]:
                raise ValueError("存在关系条件包含未知关系")
            relation = self.context["relationships"][relation_name]
            owner = relation["to_class"]
            if relation["from_class"] != self.owner or relation["cardinality"] != "1:N":
                raise ValueError("存在关系条件需要从目标类出发的 1:N 关系")
            if "target_class" in condition and owner != _class_name(condition["target_class"], self.context):
                raise ValueError("存在关系与子查询目标类不一致")
            path = [relation_name]
        else:
            owner = _class_name(condition.get("target_class"), self.context)
            path = _find_path(self.context, self.owner, owner, "1:N")
            if not path:
                raise ValueError("存在关系条件未找到通往目标类的 1:N 路径")

        table, alias, on = self.compiler.join(self.alias, path[0])
        first_alias = alias
        tail_table = table
        joins = []
        for hop in path[1:]:
            tail_table, alias, key = self.compiler.join(alias, hop)
            joins.append(f"JOIN {tail_table} AS {alias} ON {key}")
        child = _Scope(self.compiler, owner, tail_table, alias)
        child_filters = [child.filter(item) for item in _array(condition.get("filters"), "存在关系筛选")]
        where = " AND ".join([on, *child_filters])
        self.compiler.record(self.owner, path, "exists")
        relations = " ".join([f"{table} AS {first_alias}", *joins, *child.joins])
        return f"EXISTS (SELECT 1 FROM {relations} WHERE {where})"

    def measure(self, operation, field):
        if operation == "credit_approval_rate":
            if self.owner != "DwdCreditApplication" or field is not None:
                raise ValueError("授信通过率以授信申请为统计对象")
            status, _, _ = self.field("credit_status")
            return (
                f"1.0 * COUNT(CASE WHEN {status} = 'approved' THEN 1 END) / "
                f"NULLIF(COUNT(CASE WHEN {status} IN ('approved', 'rejected') THEN 1 END), 0)"
            )
        if operation == "repayment_completion_rate":
            if self.owner != "DwdRepaySchedule" or field is not None:
                raise ValueError("还款完成率以还款计划为统计对象")
            due, _, _ = self.field("due_date")
            paid, _, _ = self.field("paid_date")
            status, _, _ = self.field("repayment_status")
            snapshot = _sql_literal(self.compiler.as_of)
            eligible = f"{due} < {snapshot}"
            return (
                f"1.0 * COUNT(CASE WHEN {eligible} AND {status} = 'paid' AND {paid} <= {snapshot} THEN 1 END) / "
                f"NULLIF(COUNT(CASE WHEN {eligible} THEN 1 END), 0)"
            )
        if operation == "count" and field in (None, "*"):
            return "COUNT(*)"
        column, attr, _ = self.field(field)
        if operation == "count_distinct":
            return f"COUNT(DISTINCT {column})"
        if operation in ("sum", "avg", "two_stage_group_avg") and attr["datatype"] not in NUMERIC_TYPES:
            raise ValueError("求和或平均值必须使用数值属性")
        function = "SUM" if operation == "two_stage_group_avg" else operation.upper()
        return f"{function}({column})"

    def entity_key(self, reference):
        column, attr, owner = self.field(reference)
        name = attr["column"]
        primary_key = self.context["classes"][owner]["primary_key"]
        primary_keys = [primary_key] if isinstance(primary_key, str) else primary_key
        if name not in primary_keys and not any(
            rel["from_class"] == owner and rel["cardinality"] == "N:1" and rel["from_column"] == name
            for rel in self.context["relationships"].values()
        ):
            raise ValueError("两层聚合的实体键必须是主键或外键")
        return column


def compile_obda_sql(plan: dict, as_of: str = DEFAULT_AS_OF, context: dict | None = None) -> tuple[str, dict]:
    """编译概念计划。字段使用类限定名，所有标识符和字面量由资产与白名单约束。"""
    _object(plan, PLAN_FIELDS, "概念查询计划")
    if plan.get("can_answer_by_ontology", True) is not True:
        raise ValueError("查询计划超出本体范围")
    context = load_ontology_context() if context is None else context
    as_of = _checked_date(plan.get("as_of") if plan.get("as_of") is not None else as_of, "as_of")
    compiler = _Compiler(context, as_of)
    owner = _class_name(plan.get("target_class"), context)
    scope = _Scope(compiler, owner)
    groups = plan.get("group_by")
    groups = [groups] if isinstance(groups, str) else _array(groups, "group_by")
    group_fields, group_labels = [], []
    for reference in groups:
        column, attr, _ = scope.field(reference)
        group_fields.append(column)
        group_labels.append(identifier(attr["column"]))
    columns = [f"{column} AS {label}" for column, label in zip(group_fields, group_labels)]
    measures = _array(plan.get("measures"), "measures")
    if not measures:
        raise ValueError("至少需要一个聚合指标")
    selections, labels, operations = [], [], []
    for measure in measures:
        _object(measure, {"op", "aggregation", "field", "alias"}, "聚合指标")
        operation = measure.get("op", measure.get("aggregation"))
        if not isinstance(operation, str) or operation not in ALLOWED_OPS or {"op", "aggregation"} <= measure.keys():
            raise ValueError("聚合类型不受支持")
        field = measure.get("field")
        alias = identifier(measure.get("alias", operation))
        selections.append(scope.measure(operation, field))
        labels.append(alias)
        operations.append(operation)
    if len({label.casefold() for label in [*labels, *group_labels]}) != len(labels) + len(group_labels):
        raise ValueError("查询结果列名重复")

    filters = [scope.filter(item) for item in _array(plan.get("filters"), "filters")]
    exists = [scope.exists(item) for item in _array(plan.get("exists_filters"), "exists_filters")]
    where = " WHERE " + " AND ".join([*filters, *exists]) if filters or exists else ""
    group_sql = " GROUP BY " + ", ".join(group_fields) if groups else ""
    order_sql = " ORDER BY " + ", ".join(group_labels) if groups else ""
    entity = plan.get("two_stage_entity")
    if "two_stage_group_avg" in operations:
        if len(measures) != 1 or not groups or entity is None:
            raise ValueError("两层聚合需要一个求和指标、至少一个分组和实体键")
        key = scope.entity_key(entity)
        # 先合并同组同户的多笔记录，再让每户以相同权重参与组均值。
        group_refs = [f"g{index}" for index in range(len(groups))]
        first_select = ", ".join(f"{column} AS {ref}" for column, ref in zip(group_fields, group_refs))
        inner = (
            f"SELECT {first_select}, {selections[0]} AS entity_total FROM {scope.from_sql()}{where}"
            f"{group_sql}, {key}"
        )
        outer = ", ".join(f"{ref} AS {label}" for ref, label in zip(group_refs, group_labels))
        sql = (
            f"SELECT {outer}, AVG(entity_total) AS {labels[0]} FROM ({inner}) AS entity_totals "
            f"GROUP BY {', '.join(group_refs)}{order_sql};"
        )
    else:
        if entity is not None:
            raise ValueError("two_stage_entity 仅用于两层聚合")
        projection = ", ".join([*columns, *(f"{expr} AS {label}" for expr, label in zip(selections, labels))])
        sql = f"SELECT {projection} FROM {scope.from_sql()}{where}{group_sql}{order_sql};"

    answer_type = "table_grouped" if groups or len(measures) > 1 else (
        "scalar_rate" if operations[0].endswith("_rate") else "scalar_number"
    )
    citation = {
        "source": ONTOLOGY_V2_PATH.relative_to(PROJECT_ROOT).as_posix(),
        "mapping_source": MAPPINGS_V2_PATH.relative_to(PROJECT_ROOT).as_posix(),
        "name": f"{context['classes'][owner]['label']} · 本体查询",
        "target_class": owner,
        "ontology_classes": [owner, *sorted(compiler.classes - {owner})],
        "relationship_paths": compiler.paths,
        "fanout_guard": "rewritten_to_exists" if exists else None,
        "as_of": as_of,
        "answer_type": answer_type,
    }
    return sql, citation


# 业务简称补充资产里的正式类名，供表级定位使用。
_BUSINESS_TERMS = {
    "dwd_user_info": ("注册", "客户", "性别", "男性", "女性"),
    "dwd_user_tag": ("客群分层", "客户标签"),
    "dwd_credit_application": ("授信", "进件", "授信审批", "获批额度"),
    "dwd_loan_application": ("借款", "支用", "放款", "下款", "到卡", "放款本金", "实际到账"),
    "dwd_repay_schedule": ("还款", "分期", "逾期", "应还", "实还"),
    "dwd_repay_early_settlement": ("提前结清",),
    "dwd_repay_loan_extension": ("展期",),
    "dim_mkt_campaign": ("营销活动", "活动花费", "投放渠道", "活动预算"),
    "dws_mkt_channel_cost_daily": ("投放成本", "获客成本", "投放日"),
    "dwd_coll_case": ("入催", "催收案件", "入催本金"),
    "dwd_coll_action": ("外呼", "触达", "催收动作", "接通"),
    "dwd_coll_ptp": ("ptp", "承诺还款", "履约"),
}
_DWD_FACTS = ("DwdLoanApplication", "DwdCreditApplication")
_DAILY_CLASS = "DwsLoanSummaryDaily"
_DAILY_REQUEST = re.compile(r"经营日报|t\s*\+\s*1|dws_loan_summary_daily", re.I)
_TEMPORAL_REQUEST = re.compile(
    r"当时|时点|发生时|历史(?:风险|城市|地区|分层)|(?:申请|进件|授信|放款|下款|借款)(?:时|日|当天|那天)"
)
_TEMPORAL_TARGETS = {
    "DwdUserRiskLevelHist": re.compile(r"风险(?:等级|级别|分层|档位|层级)?"),
    "DwdUserCityLevelHist": re.compile(r"城市|城级|地区|大区|地域"),
}
_FANOUT_GUIDANCE = "筛选下游记录时使用 EXISTS，或先按父表主键汇总、去重，避免重复加总父表指标。"


def _field_enum(field, context, table=None):
    options = field.get("enum")
    if isinstance(options, dict):
        return options
    aliases = context.get("enum_aliases", {})
    return aliases.get(options or f"{table}.{field['column']}", {})


def _has_term(question, term):
    term = term.casefold().strip()
    if not term:
        return False
    if term.isascii():
        return re.search(rf"(?<![a-z0-9_]){re.escape(term)}(?![a-z0-9_])", question) is not None
    return term in question


def _field_terms(entry):
    terms = set()
    for field in entry.get("attributes", {}).values():
        if _is_sensitive(field) or field.get("status") == "deprecated":
            continue
        terms.update((field["column"], field.get("label", "")))
        # 说明通常是完整句子，保留可用于匹配的中文短语。
        for phrase in re.findall(r"[\u4e00-\u9fff]+", field.get("comment", field.get("description", ""))):
            terms.update(phrase[start:start + size] for size in (3, 4, 5)
                         for start in range(len(phrase) - size + 1))
    return terms - {""}


def _score_classes(question, context, hinted_tables):
    classes = context["classes"]
    terms_by_class = {name: _field_terms(entry) for name, entry in classes.items()}
    frequency = Counter(term for terms in terms_by_class.values() for term in terms)
    scores = {}
    for name, entry in classes.items():
        table = entry["table"]
        weight = 30 if table.casefold() in hinted_tables else 0
        if _has_term(question, table) or _has_term(question, name):
            weight += 30
        label = entry.get("label", name)
        if len(label) >= 2 and _has_term(question, label):
            weight += 6 + min(len(label), 6)
        weight += max((4 + min(len(term), 5) for term in _BUSINESS_TERMS.get(table, ())
                       if _has_term(question, term)), default=0)
        weight += max((min(6, len(term)) / frequency[term] for term in terms_by_class[name]
                       if _has_term(question, term)), default=0)
        if any(len(str(alias)) >= 2 and _has_term(question, str(alias))
               for field in entry.get("attributes", {}).values()
               if not _is_sensitive(field) and field.get("status") != "deprecated"
               for code, aliases in _field_enum(field, context, table).items() for alias in [code, *aliases]):
            weight += 3
        domain = entry.get("domain_name") or ""
        if domain and _has_term(question, domain):
            weight += 4
        elif any(_has_term(question, term) for term in domain.split("与")):
            weight += 2
        scores[name] = weight
    return scores


def _temporal_relations(question, context, scores):
    if not _TEMPORAL_REQUEST.search(question):
        return []
    targets = {name for name, pattern in _TEMPORAL_TARGETS.items() if pattern.search(question)}
    disbursement_point = re.search(r"(?:放款|下款)(?:当时|时点|时|日|当天|那天)", question)
    application_point = re.search(r"(?:申请|进件|授信|支用)(?:当时|时点|时|日|当天|那天)", question)
    temporal_edges = [
        (key, edge) for key, edge in context["relationships"].items()
        if edge.get("relation_kind") == "scd2_temporal" and edge["to_class"] in targets
    ]
    disbursement_paths = [key for key, edge in temporal_edges if edge.get("time_field") == "disbursement_time"]
    if disbursement_point and not application_point:
        return disbursement_paths
    candidates = [(key, edge) for key, edge in temporal_edges if edge.get("time_field") == "apply_time"]
    sources = dict.fromkeys(edge["from_class"] for _, edge in candidates)
    if not sources:
        return disbursement_paths if disbursement_point else []
    if re.search(r"授信|进件", question) and "DwdCreditApplication" in sources:
        source = "DwdCreditApplication"
    elif re.search(r"借款|支用", question) and "DwdLoanApplication" in sources:
        source = "DwdLoanApplication"
    else:
        # 泛指申请时点时按授信进件解释。表提示和明确的类名可改变这个默认选择。
        source = max(sources, key=lambda name: (scores[name], name == "DwdCreditApplication"))
    application_paths = [key for key, edge in candidates if edge["from_class"] == source]
    return application_paths + disbursement_paths if disbursement_point else application_paths


def _shortest_path(graph, start, target, max_hops=3):
    queue = deque([(start, [start])])
    visited = {start}
    while queue:
        owner, path = queue.popleft()
        if owner == target:
            return path
        if len(path) > max_hops:
            continue
        for neighbor in graph[owner]:
            if neighbor not in visited:
                visited.add(neighbor)
                queue.append((neighbor, [*path, neighbor]))
    return []


def _selected_classes(question, context, hints, max_tables):
    scores = _score_classes(question, context, hints)
    relationships = context["relationships"]
    temporal = _temporal_relations(question, context, scores)
    selected = {}

    def add_path(path):
        if path and len(selected.keys() | set(path)) <= max_tables:
            selected.update(dict.fromkeys(path))

    for key in temporal:
        edge = relationships[key]
        add_path([edge["from_class"]])
        add_path([edge["to_class"]])

    # 日报是独立口径，只有明确提及才允许从核心明细问题链接到日报。
    if _DAILY_REQUEST.search(question):
        if _DAILY_CLASS in scores:
            scores[_DAILY_CLASS] += 30
    elif any(scores.get(name, 0) >= 6 for name in _DWD_FACTS):
        scores.pop(_DAILY_CLASS, None)

    excluded_history = set(_TEMPORAL_TARGETS) - selected.keys()
    ranked = sorted(scores, key=scores.get, reverse=True)
    if not ranked:
        return list(selected), temporal
    threshold = max(5 if temporal else 4, min(7, scores[ranked[0]] * 0.45))
    anchors = [
        name for name in ranked
        if scores[name] >= threshold and (name not in excluded_history or
            _has_term(question, context["classes"][name]["table"]) or
            _has_term(question, context["classes"][name]["label"]) or
            context["classes"][name]["table"].casefold() in hints)
    ][:4]

    graph = {name: {} for name in scores}
    for key, edge in relationships.items():
        source, target = edge["from_class"], edge["to_class"]
        kind = edge.get("relation_kind")
        if (source in graph and target in graph and kind != "dws_aggregation"
                and (kind != "scd2_temporal" or key in temporal)):
            graph[source][target] = graph[target][source] = None

    # 先保证核心表，再用剩余名额补齐锚点间最短连接路径。
    for name in anchors:
        add_path([name])
    for start, target in combinations(list(selected), 2):
        add_path(_shortest_path(graph, start, target))
    return list(selected), temporal


def _relationship_paths(context, selected, temporal):
    classes = context["classes"]
    edges = context["relationships"]
    seen = set()
    paths = []
    temporal_targets = {edges[name]["to_class"] for name in temporal}
    # 双向外键只展示一次，优先标出父表至子表的 1:N 风险。
    for name, edge in sorted(edges.items(), key=lambda item: item[1]["cardinality"] != "1:N"):
        source, target = edge["from_class"], edge["to_class"]
        kind = edge.get("relation_kind", "foreign_key_1n")
        if source not in selected or target not in selected or name in seen:
            continue
        if kind == "scd2_temporal" and name not in temporal:
            continue
        if kind == "foreign_key_1n" and {source, target} & temporal_targets:
            # 用户键外键描述所有历史版本。时点问题只提供带有效期的关联。
            continue
        seen.add(edge.get("inverse_id"))
        left, right = classes[source]["table"], classes[target]["table"]
        left_key, right_key = edge.get("from_column"), edge.get("to_column")
        path = {
            "relationships": [name], "label": edge.get("label", f"{left} → {right}"),
            "from_class": source, "to_class": target, "from_table": left, "to_table": right,
            "relation_kind": kind, "cardinality": edge["cardinality"],
            "fanout_risk": bool(edge.get("fanout_risk") or edge["cardinality"] == "1:N"),
        }
        if kind == "scd2_temporal":
            timestamp = f"date({left}.{edge['time_field']})"
            path["time_field"] = edge["time_field"]
            path["valid_interval"] = f"valid_from <= {timestamp} < valid_to"
            keys = [f"{left}.{key} = {right}.{key}" for key in edge.get("join_columns", [left_key])]
            path["join_condition"] = " AND ".join([*keys, f"{right}.valid_from <= {timestamp}",
                                                  f"{timestamp} < {right}.valid_to"])
            path["fanout_guard"] = edge.get("fanout_note", "关联后每条业务记录只保留一个有效版本。")
        elif kind == "dws_aggregation":
            path["join_grain"] = edge.get("join_grain")
            path["fanout_guard"] = edge.get("fanout_note")
        elif left_key and right_key:
            path["join_condition"] = f"{left}.{left_key} = {right}.{right_key}"
            if path["fanout_risk"]:
                path["fanout_guard"] = _FANOUT_GUIDANCE
        paths.append(path)
    return paths


def build_ontology_semantic_pack(question, context, *, hinted_tables=None, max_tables=6) -> dict:
    """按词汇证据定位核心类，并用本体图补齐关联所需的表。"""
    hints = [hinted_tables] if isinstance(hinted_tables, str) else hinted_tables or ()
    selected, temporal = _selected_classes(question.casefold(), context, {hint.casefold() for hint in hints}, max_tables)
    pack = {
        "total_tables": len({entry["table"] for entry in context["classes"].values()}),
        "selected_classes": selected,
        "selected_tables": [],
        "relationship_paths": _relationship_paths(context, selected, temporal),
        "deprecated_fields": {},
        "masked_sensitive_fields": {},
        "active_enums": {},
        "normalization_rules": {},
        "field_relationships": {},
        "selection_rules": [],
    }
    for name in selected:
        entry = context["classes"][name]
        table = entry["table"]
        if table not in pack["selected_tables"]:
            pack["selected_tables"].append(table)
        for field in entry.get("attributes", {}).values():
            column = field["column"]
            if _is_sensitive(field):
                pack["masked_sensitive_fields"].setdefault(table, []).append(column)
            elif field.get("status") == "deprecated":
                pack["deprecated_fields"].setdefault(table, []).append(column)
            elif options := _field_enum(field, context, table):
                pack["active_enums"].setdefault(table, {})[column] = options
        for key in ("normalization_rules", "field_relationships"):
            if entry.get(key):
                pack[key][table] = entry[key]
    if any(name in selected for name in _DWD_FACTS) and not _DAILY_REQUEST.search(question):
        pack["selection_rules"].append(
            "授信、借款和实际放款优先使用对应的 DWD 逐笔事实表。仅在明确要求经营日报口径时使用 DWS 经营日报。"
        )
    return pack


def _blocked_columns(context):
    sensitive = {("", name) for name in SENSITIVE_COLUMNS}
    deprecated = set()
    for entry in context["classes"].values():
        table = entry["table"].casefold()
        for field in entry.get("attributes", {}).values():
            key = table, field["column"].casefold()
            if _is_sensitive(field):
                sensitive.add(key)
            elif field.get("status") == "deprecated":
                deprecated.add(key)
    return sensitive, deprecated


def _physical_schema(conn, tables):
    placeholders = ", ".join("?" for _ in tables)
    definitions = dict(conn.execute(
        f"SELECT name, sql FROM main.sqlite_master WHERE type = 'table' AND name IN ({placeholders})", tables,
    ))
    if definitions.keys() != set(tables):
        raise ValueError("本体选中的表与当前数仓结构不一致")
    if any(name in definitions for name, in conn.execute("SELECT lower(name) FROM temp.sqlite_master")):
        raise ValueError("临时对象与本体业务表重名，已停止执行")
    return definitions


def _public_ddl(schema, tables, sensitive, deprecated):
    ddl = []
    for table in tables:
        columns, keys = [], []
        for _, name, kind, required, _, pk, hidden in schema.execute(f"PRAGMA table_xinfo({identifier(table)})"):
            key = table.casefold(), name.casefold()
            if hidden or key in sensitive or ("", key[1]) in sensitive or key in deprecated:
                continue
            columns.append(f"  {identifier(name)} {kind or 'BLOB'}" + (" NOT NULL" if required else ""))
            if pk:
                keys.append((pk, identifier(name)))
        if keys:
            columns.append("  PRIMARY KEY (" + ", ".join(name for _, name in sorted(keys)) + ")")
        if columns:
            body = ",\n".join(columns)
            ddl.append(f"CREATE TABLE {identifier(table)} (\n{body}\n);")
    return "\n\n".join(ddl)


def _redact_semantics(value, sensitive_names):
    """清理指标卡片和本体规则中可能夹带的敏感列名。"""
    if isinstance(value, dict):
        return {_redact_semantics(key, sensitive_names): _redact_semantics(entry, sensitive_names)
                for key, entry in value.items()
                if str(key).casefold() not in sensitive_names}
    if isinstance(value, (list, tuple)):
        return [_redact_semantics(entry, sensitive_names) for entry in value]
    if isinstance(value, str):
        return re.sub(r"[A-Za-z0-9_$]+", lambda match: (
            "已屏蔽字段" if match[0].casefold() in sensitive_names else match[0]
        ), value)
    return value


def _trace_pack(details, pack):
    details["ontology_context"] = {**pack, "enum_rules": pack["active_enums"]}
    items = details["items"]
    items.update({
        "相关表裁剪": f"从 {pack['total_tables']} 张表精简至 {len(pack['selected_tables'])} 张相关表",
        "参与的本体类": pack["selected_classes"],
        "选中的物理表": pack["selected_tables"],
        "外键与 SCD2 关系路径": pack["relationship_paths"],
        "防扇出守卫": [path["fanout_guard"] for path in pack["relationship_paths"] if path.get("fanout_guard")],
        "已屏蔽敏感列数": sum(map(len, pack["masked_sensitive_fields"].values())),
        "已屏蔽敏感字段": pack["masked_sensitive_fields"],
        "已禁用废弃字段": pack["deprecated_fields"],
        "合法枚举字典": pack["active_enums"],
        "枚举清洗规则": pack["normalization_rules"],
        "表内字段关系": pack["field_relationships"],
        "选表边界": pack["selection_rules"],
    })


def ontology_prompt_sections(question, context, pack, ddl, as_of, metric_guidance, sensitive):
    concepts = {}
    for name in pack["selected_classes"]:
        entry = context["classes"][name]
        concepts[name] = {
            "名称": entry["label"], "说明": entry.get("comment", ""), "物理表": entry["table"],
            "字段说明": {
                field["column"]: field.get("comment") or field.get("label", field["column"])
                for field in entry.get("attributes", {}).values()
                if not _is_sensitive(field) and field.get("status") != "deprecated"
            },
        }
    data = {
        "本体类与公开属性": concepts,
        "关系及基数": pack["relationship_paths"],
        "废弃字段禁用清单": pack["deprecated_fields"],
        "合法枚举及同义词": pack["active_enums"],
        "枚举清洗规则": pack["normalization_rules"],
        "表内字段关系": pack["field_relationships"],
        "选表边界": pack["selection_rules"],
    }
    if metric_guidance:
        data["上游指标口径"] = metric_guidance
    names = {column for _, column in sensitive}
    sections = {"脱敏表结构": ddl, "全局观测日": as_of, **{
        label: json.dumps(_redact_semantics(value, names), ensure_ascii=False, indent=2)
        for label, value in data.items() if value
    }}
    if "关系及基数" not in sections:
        sections["关系及基数"] = "[]"
    times = describe_relative_times(resolve_relative_times(question, as_of))
    if times:
        sections["相对时间换算"] = "\n".join(times)
    return sections


def _intent_prompt(question, context, pack, ddl, as_of, metric_guidance, sensitive):
    sections = ontology_prompt_sections(question, context, pack, ddl, as_of, metric_guidance, sensitive)
    instructions = (
        "你是借贷数仓的查询助手。根据问句和以下本体取数上下文生成一条只读 SQLite SQL。"
        '仅输出 {"sql":"..."} 或一个 SQL 代码块。无法完整回答时输出 {"matched":false,"reason":"中文原因"}。'
        "只读取表结构中列出的字段，禁止访问敏感字段和禁用的废弃字段。禁止使用 SELECT *，允许 COUNT(*)。"
        "关联条件使用显式 ON。按所需业务粒度使用 EXISTS、去重或预聚合。"
        "时点拉链条件拆成两个以 AND 连接的比较，保留生效日含当天、失效日不含当天的边界。"
        "遵循指标口径和合法枚举，无法确定口径时说明缺少的条件。"
        "计算连续月度环比（MoM）时，取数起日必须向前扩展一个月作为首月基期。"
        "例如查询 2026 年每月环比时从 2025-12-01 起算，完成环比计算后在最外层筛选目标月份区间，避免首月环比为 NULL。"
        "按月分组和输出月份列时统一使用 YYYY-MM 格式（如 2026-01），禁止只输出无年份的两位月份（如 01）。"
    )
    return instructions + "\n\n" + "\n\n".join(f"【{label}】\n{content}" for label, content in sections.items()), sections


def _call_ontology_llm(question: str, system_prompt: str) -> str:
    content, _ = call_chat_completion_audited(L2, question, system_prompt, question)
    return content


def _parse_reply(reply):
    if isinstance(reply, dict):
        return reply
    if not isinstance(reply, str) or not reply.strip():
        raise ValueError("模型未返回查询结果")
    if reply.lstrip().startswith("{"):
        return parse_json(reply)
    blocks = re.findall(r"```(?:(sql|json)\b)?\s*(.*?)```", reply, re.I | re.S)
    if len(blocks) > 1:
        raise ValueError("模型返回了多个 SQL 代码块")
    language, content = blocks[0] if blocks else ("", reply)
    if language.casefold() == "json" or content.lstrip().startswith("{"):
        return parse_json(content)
    return {"sql": content.strip()}


def _check_sql(schema, sql, tables, sensitive, deprecated):
    violations = detect_sql_security_violations(sql)
    if violations:
        return violations
    # 隐式关联可能读取列却不触发 SQLite 的逐列授权，统一要求使用显式条件。
    tokens = SQL_QUOTE_OR_COMMENT.sub(" ", sql)
    if re.search(r"\b(?:USING\s*\(|NATURAL(?:\s+(?:LEFT|RIGHT|FULL|OUTER|INNER|CROSS))*\s+JOIN\b)", tokens, re.I):
        return ["unauthorized_sql_operation"]

    allowed_tables = {name.casefold() for name in tables}
    read_tables = set()

    def authorize(action, arg1, arg2, database, _source):
        column = (arg2 or "").casefold()
        if action == sqlite3.SQLITE_READ:
            table = (arg1 or "").casefold()
            if (table, column) in sensitive or ("", column) in sensitive:
                violations.append("sensitive_column_access")
            elif (table, column) in deprecated:
                violations.append("deprecated_column_access")
            elif table in allowed_tables and database in (None, "main"):
                read_tables.add(table)
                return sqlite3.SQLITE_OK
            else:
                violations.append("unauthorized_sql_operation")
        elif action in SQL_ACTIONS and (action != sqlite3.SQLITE_FUNCTION or column in SQL_FUNCTIONS):
            return sqlite3.SQLITE_OK
        else:
            violations.append("unauthorized_sql_operation")
        return sqlite3.SQLITE_DENY

    # SQLite 按真实结构解析字段、别名、子查询及通配符。内存库不含业务数据。
    schema.set_authorizer(authorize)
    try:
        schema.execute("EXPLAIN " + sql).close()
    except sqlite3.Error:
        if not violations:
            raise
    if not violations and not read_tables:
        violations.append("missing_business_data_source")
    return violations


@contextmanager
def ontology_sql_scope(conn, tables, sensitive, deprecated):
    """共用本体表结构、脱敏 DDL 和 SQL 执行前校验，保留调用方连接的授权器。"""
    definitions = _physical_schema(conn, tables)
    with closing(sqlite3.connect(":memory:")) as schema:
        for definition in definitions.values():
            schema.execute(definition)

        def check_sql(sql):
            # 上轮 EXPLAIN 的授权器只允许业务查询，生成 DDL 在此函数外完成。
            violations = _check_sql(schema, sql, tables, sensitive, deprecated)
            if not violations and _physical_schema(conn, tables) != definitions:
                raise ValueError("模型生成 SQL 期间数仓表结构发生变化")
            return violations

        yield _public_ddl(schema, tables, sensitive, deprecated), check_sql


def _legacy_plan(reply, context, as_of, items):
    sql, citation = compile_obda_sql(reply, as_of, context)
    items["模型规划意图"] = {label: reply.get(field) for label, field in (
        ("目标类", "target_class"), ("度量", "measures"), ("分组", "group_by"),
        ("筛选", "filters"), ("关联存在筛选", "exists_filters"),
    )}
    items["参与的本体类"] = citation["ontology_classes"]
    items["外键与 SCD2 关系路径"] = citation["relationship_paths"]
    if citation["fanout_guard"]:
        items["防扇出守卫"] = "下游关联通过 EXISTS 筛选，避免一对多关联重复计算。"
    return sql, citation


_SECURITY_MESSAGES = {
    "sensitive_column_access": "SQL 引用了敏感字段，已拦截。",
    "deprecated_column_access": "SQL 引用了废弃字段，已拦截。",
    "write_operation_attempt": "SQL 包含写入操作，已拦截。",
    "unauthorized_sql_operation": "SQL 包含未授权的操作，已拦截。",
    "missing_business_data_source": "SQL 缺少本体相关的业务表，已拦截。",
}


def resolve_with_ontology_obda(question: str, conn, as_of: str = DEFAULT_AS_OF, llm_caller=None, *,
                               trace_details=None, metric_guidance=None) -> dict:
    details = {} if trace_details is None else trace_details
    items = details.setdefault("items", {})
    if _SENSITIVE_QUESTION.search(question) or _WRITE_QUESTION.search(question):
        return {"matched": False, "reason": "请求涉及敏感字段或数据变更，超出 L2 查询范围"}
    try:
        as_of = _checked_date(as_of, "观测日")
        context = load_ontology_context()
        hinted_tables = []
        if isinstance(metric_guidance, dict):
            hinted_tables = list(metric_guidance.get("primary_tables") or [])
        elif isinstance(metric_guidance, list):
            hinted_tables = list(dict.fromkeys(
                table for card in metric_guidance if isinstance(card, dict)
                for table in (card.get("primary_tables") or [])
            ))
        pack = build_ontology_semantic_pack(question, context, hinted_tables=hinted_tables or None)
        _trace_pack(details, pack)
        tables = pack["selected_tables"]
        if not tables:
            return {"matched": False, "reason": "本体图谱未找到相关业务表"}
        if conn is None:
            return {"matched": False, "reason": "L2 查询需要只读数仓连接"}
        sensitive, deprecated = _blocked_columns(context)
        if any(_has_term(question.casefold(), column) for _, column in sensitive):
            return {"matched": False, "reason": "请求引用了已屏蔽字段，超出 L2 查询范围"}
        with ontology_sql_scope(conn, tables, sensitive, deprecated) as (ddl, check_sql):
            system_prompt, sections = _intent_prompt(question, context, pack, ddl, as_of, metric_guidance, sensitive)
            details["injected_to_model"] = system_prompt
            details["sql_prompt_sections"] = sections
            caller = _call_ontology_llm if llm_caller is None else llm_caller
            with capture_prompt_sections(L2, sections):
                reply = _parse_reply(caller(question, system_prompt))
            if reply.get("matched") is False or reply.get("can_answer_by_ontology") is False:
                reason = reply.get("reason")
                return {"matched": False, "reason": reason.strip()[:300] if isinstance(reason, str) and reason.strip()
                        else "问题需要澄清或超出 L2 查询范围"}

            sql = reply.get("sql", reply.get("generated_sql"))
            legacy_citation = {}
            if sql is None and not context.get("version") and "target_class" in reply:
                sql, legacy_citation = _legacy_plan(reply, context, as_of, items)
            if not isinstance(sql, str) or not sql.strip():
                return {"matched": False, "reason": "模型未提供可执行的查询语句"}
            sql = sql.strip()
            details["generated_sql"] = sql
            violations = check_sql(sql)
        if violations:
            reason = " ".join(_SECURITY_MESSAGES[code] for code in violations)
            items["SQL 安全门禁"] = reason
            return {"matched": False, "status": "blocked", "reason": reason, "security_violations": violations}

        items["SQL 安全门禁"] = "已通过只读、业务表及字段权限校验"
        with closing(conn.execute(sql)) as cursor:
            columns = [column[0] for column in cursor.description]
            if len(set(columns)) != len(columns):
                raise ValueError("查询结果列名重复，请为结果列设置唯一别名")
            rows = cursor.fetchall()
    except (OSError, RuntimeError, ValueError, LookupError, TypeError, SyntaxError, ParserError, sqlite3.Error) as exc:
        items["执行状态"] = f"本体查询失败（{type(exc).__name__}）"
        return {"matched": False, "status": "error", "reason": items["执行状态"]}

    name = "、".join(context["classes"][owner]["label"] for owner in pack["selected_classes"]) + " · 本体查询"
    citation = {
        "source": ONTOLOGY_V2_PATH.relative_to(PROJECT_ROOT).as_posix(),
        "mapping_source": MAPPINGS_V2_PATH.relative_to(PROJECT_ROOT).as_posix(),
        "name": name,
        "selected_classes": pack["selected_classes"], "ontology_classes": pack["selected_classes"],
        "selected_tables": tables, "relationship_paths": pack["relationship_paths"],
        "fanout_guard": items["防扇出守卫"], "masked_fields": pack["masked_sensitive_fields"],
        "as_of": as_of,
        **legacy_citation,
    }
    answer_type = legacy_citation.get("answer_type", reply.get("answer_type"))
    scalar = (answer_type != "table_grouped" and len(columns) == len(rows) == 1
              and (rows[0][0] is None or isinstance(rows[0][0], (int, float))))
    if scalar:
        value = rows[0][0]
        citation["answer_type"] = "scalar_rate" if answer_type == "scalar_rate" else "scalar_number"
        display = ("无可计算结果" if value is None else
                   format(value, ".2%") if citation["answer_type"] == "scalar_rate" else str(value))
        result = {"value": value}
    else:
        result = {"rows": [dict(zip(columns, row)) for row in rows]}
        citation["answer_type"] = "table_grouped"
        display = json.dumps(result["rows"], ensure_ascii=False, default=str) if rows else "未查到符合条件的记录"
    items["执行状态"] = "已在只读数仓执行"
    return {"matched": True, "generated_sql": sql, "citation": citation, "answer_text": f"{name}：{display}",
            "reason": "本体 SQL 通过字段与只读校验并执行成功", **result}
