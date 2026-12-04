"""从本体概念计划和外键映射编译只读 SQLite 查询。"""
from __future__ import annotations

import json
import math
import re
import sqlite3
from collections import deque
from datetime import datetime

from rdflib import Graph, Literal
from rdflib.exceptions import ParserError
from rdflib.namespace import RDFS, XSD

from baseline_text2sql import SENSITIVE_COLUMNS
from llm_audit import L2, call_chat_completion_audited, capture_prompt_sections
from metric_governance_v2 import describe_identifier as identifier
from model_intent_adapter import parse_json
from plugins.metric_layer import (
    _LOAN_TIME_ANCHOR,
    _PERIOD,
    _REGISTRATION,
    _SENSITIVE,
    _WRITE,
    _checked_date,
    _sql_literal,
)
from project_paths import DEFAULT_AS_OF, MAPPINGS_V2_PATH, ONTOLOGY_V2_PATH, PROJECT_ROOT
from validate_ontology_v2 import LEND, read_mappings


NUMERIC_TYPES = {str(XSD.integer), str(XSD.decimal)}
ALLOWED_OPS = {"count", "count_distinct", "sum", "avg", "min", "max",
               "credit_approval_rate", "repayment_completion_rate", "two_stage_group_avg"}
COMPARISONS = {"eq": "=", "ne": "<>", "lt": "<", "lte": "<=", "gt": ">", "gte": ">=",
               "=": "=", "!=": "<>", "<>": "<>", "<": "<", "<=": "<=", ">": ">", ">=": ">="}
PLAN_FIELDS = {"can_answer_by_ontology", "target_class", "measures", "group_by",
               "filters", "exists_filters", "two_stage_entity", "reason", "as_of"}


class UnsupportedObdaMapping(ValueError):
    def __init__(self, message, available_scd2_paths=()):
        super().__init__(message)
        self.available_scd2_paths = available_scd2_paths


def load_ontology_context(*, assets=None) -> dict:
    if assets is None:
        mappings = read_mappings()
    else:
        ontology, mappings, _ = assets
    if "relations" in mappings or any("fields" in entry for entry in mappings["classes"].values()):
        fields = ("id", "label", "source", "target", "time_field", "valid_interval")
        raise UnsupportedObdaMapping(
            "L2 待 Phase C 适配 v2 资产",
            [{key: relation.get(key) for key in fields} for relation in mappings.get("relations", [])
             if relation.get("relation_kind") == "scd2_temporal"],
        )
    if assets is None:
        ontology = Graph().parse(ONTOLOGY_V2_PATH, format="turtle")
    classes = {}
    for name, mapping in mappings["classes"].items():
        concept = LEND[name]
        classes[name] = {
            "label": str(ontology.value(concept, RDFS.label) or name),
            "comment": str(ontology.value(concept, RDFS.comment) or ""),
            "schema_org": [str(parent) for parent in ontology.objects(concept, RDFS.subClassOf)
                           if str(parent).startswith(("https://schema.org/", "http://schema.org/"))],
            "table": mapping["table"],
            "primary_key": mapping["primary_key"],
            "attributes": {
                prop: {
                    **attr,
                    "label": str(ontology.value(LEND[prop], RDFS.label) or prop),
                    "comment": str(ontology.value(LEND[prop], RDFS.comment) or ""),
                    "datatype": str(ontology.value(LEND[prop], RDFS.range) or ""),
                    "sensitive": (ontology.value(LEND[prop], LEND.isSensitive) == Literal(True)
                                  or attr["column"].lower() in SENSITIVE_COLUMNS),
                }
                for prop, attr in mapping["attributes"].items()
            },
        }
    return {
        "classes": classes,
        "relationships": {
            name: {**relation, "label": str(ontology.value(LEND[name], RDFS.label) or name),
                   "comment": str(ontology.value(LEND[name], RDFS.comment) or "")}
            for name, relation in mappings["relationships"].items()
        },
        "enum_aliases": mappings["enum_aliases"],
        "r2rml_example": mappings["r2rml_example"],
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
        for code, aliases in context["enum_aliases"][attr["enum"]].items():
            if any(candidate == item.casefold() for item in [code, *aliases]):
                return str(int(code)) if datatype == str(XSD.integer) else _sql_literal(code)
        raise ValueError(f"{attr['label']} 的枚举值不在白名单内")
    if datatype in {str(XSD.date), str(XSD.dateTime)}:
        return _date_sql(value, datatype, as_of)
    if datatype == str(XSD.integer) and type(value) is int:
        return str(value)
    if datatype == str(XSD.decimal) and (type(value) is int or type(value) is float and math.isfinite(value)):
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
            if relation["from_class"] == owner and relation["cardinality"] == cardinality and child not in visited:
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
        if attr["sensitive"] or attr["column"].lower() in SENSITIVE_COLUMNS:
            raise ValueError("本体查询禁止访问敏感属性")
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
        if name != self.context["classes"][owner]["primary_key"] and not any(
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
    if as_of is None:
        raise ValueError("本体查询需要快照日期")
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


def _scope_reason(question):
    if _SENSITIVE.search(question) or _WRITE.search(question):
        return "涉及敏感列或数据变更，超出 L2 查询范围"
    if re.search(r"为什么|什么含义|分别代表什么|包含服务费吗|计入分母吗|规则是什么|口径是什么|允许.{0,12}吗", question):
        return "需要制度或指标口径解释"
    if re.search(r"预测|预估|客服投诉|借款转化|放款转化|客户通过率|逾期严重", question):
        return "查询超出本体可计算范围或需要明确指标口径"
    if re.search(r"(?:高|低|中)风险", question) and not re.search(r"[ABCD][级档]", question, re.I):
        return "风险等级的来源和范围需要明确"
    if "平均授信额度" in question and not re.search(r"笔均|户均|按笔|按.{0,4}用户|每(?:笔|户)", question):
        return "平均授信额度需要明确按笔还是按户"
    if _REGISTRATION.search(question) and _PERIOD.search(question) and "放款" in question and not (
        _LOAN_TIME_ANCHOR.search(question) or re.search(r"不限制放款时间|所有时间的放款|历史全部放款", question)
    ):
        return "注册队列的放款统计期间需要明确"
    if "渠道" in question and not re.search(
        r"(?:注册|授信(?:动作|申请)?|借款(?:动作|申请)?|支用(?:动作|申请)?)(?:时的|的)?\s*渠道|"
        r"渠道.{0,10}(?:注册|发起授信|提交授信|发起借款|提交借款|发起支用)|"
        r"(?:register|credit|loan)_channel",
        question, re.I,
    ):
        return "需要明确是注册、授信动作还是借款动作渠道"
    return None


def _intent_prompt(context, as_of):
    concepts = {
        name: {
            "name": item["label"], "definition": item["comment"],
            "fields": {prop: {"label": attr["label"], "definition": attr["comment"], "enum": attr.get("enum")}
                       for prop, attr in item["attributes"].items() if not attr["sensitive"]},
        } for name, item in context["classes"].items()
    }
    relationships = {
        name: [rel["from_class"], rel["to_class"], rel["cardinality"]]
        for name, rel in context["relationships"].items()
    }
    sections = {"本体类与公开属性": json.dumps(concepts, ensure_ascii=False),
                "关系及基数": json.dumps(relationships, ensure_ascii=False),
                "枚举及同义词": json.dumps(context["enum_aliases"], ensure_ascii=False)}
    prompt = (
        "你是借贷数据本体查询规划器。只输出一个 JSON 对象，禁止生成 SQL 或答案数字。必须包含布尔字段 can_answer_by_ontology。"
        "若能完整回答，填写 target_class（统计粒度）、measures、group_by、filters、exists_filters、two_stage_entity、reason。"
        "空数组用 []，无实体键用 null。字段使用 Class.property。聚合计划格式如下：\n"
        '{"target_class":"DwdLoanApplication","measures":[{"op":"sum","field":"DwdLoanApplication.disbursed_amount","alias":"disbursed_amount"}],'
        '"group_by":["DwdUserInfo.region"],"filters":[{"field":"DwdLoanApplication.loan_status","operator":"eq","value":"disbursed"}],'
        '"exists_filters":[],"two_stage_entity":null}\n'
        "measures 支持 count（可省略 field）、count_distinct、sum、avg、min、max、credit_approval_rate、"
        "repayment_completion_rate、two_stage_group_avg。多个指标各有唯一的英文 alias。"
        "授信通过率以 DwdCreditApplication 为基类，无 field，自动排除 pending，默认按授信申请时间筛选。"
        "还款完成率以 DwdRepaySchedule 为基类，无 field，分母自动取应还日早于 as_of，分子取已还且 paid_date 不晚于 as_of。"
        "实际放款必须筛 loan_status=disbursed，实际放款金额用 disbursed_amount，实际放款笔数用 count。"
        "除非明确限定借款申请队列，实际放款按 disbursement_time。获批额度必须筛 credit_status=approved，审批发生期用 decision_time。"
        "户均授信总额用 two_stage_group_avg 聚合 approved_amount，two_stage_entity 为 DwdCreditApplication.user_id，"
        "先在每个分组中按用户加总再求组均值。使用 count_distinct + DwdUserInfo.user_id 可沿 N:1 外键对借款用户去重。"
        "仅对 N:1 上游字段使用普通 filters / group_by；如需当前对象名下存在下游对象，"
        '用 exists_filters:[{"target_class":"下游类","filters":[]}]，允许附加该下游对象的筛选。'
        '还款计划筛选可用 {"predicate":"current_overdue"} 表示已到期且截至快照未还，'
        '{"predicate":"historical_overdue"} 表示已到期且曾迟还或仍未还。'
        "跨表受逾期筛选汇总放款金额时以借款为粒度，从借款向下使用 exists_filters。"
        "当前逾期用实际还款日期重算，不能直接使用逾期天数或状态代表任意历史快照。"
        "筛选 operator 为 eq、ne、in、lt、lte、gt、gte、is_null、is_not_null。字段对比用 value_field 代替 value。"
        "日期为 YYYY-MM-DD，时间段按开始日包含、结束日排除。2025 年上半年用 [2025-01-01, 2025-07-01)。"
        f"默认快照日 {as_of}，问题明确给出其他快照日时输出 as_of，条件可用 value=\"$as_of\" 引用快照日。"
        "渠道区分注册渠道 DwdUserInfo.channel、授信动作渠道 DwdCreditApplication.channel、借款动作渠道 DwdLoanApplication.channel。"
        "未明确笔均还是户均、渠道所属业务环节、高风险的来源和范围、注册队列的放款统计期间时返回 false。"
        "纯口径解释、数与制度混合、写操作、敏感列、预测以及本体范围外问题均返回 false。"
        "不可忽略原问题的任何条件，无法表达的计算返回 false 并写 reason。\n"
        f"本体类与属性={sections['本体类与公开属性']}\n"
        f"关系及基数={sections['关系及基数']}\n"
        f"枚举及同义词={sections['枚举及同义词']}"
    )
    return prompt, sections


def _call_ontology_llm(question: str, system_prompt: str) -> str:
    content, _ = call_chat_completion_audited(L2, question, system_prompt, question)
    return content


def resolve_with_ontology_obda(question: str, conn, as_of: str = DEFAULT_AS_OF, llm_caller=None, *,
                               trace_details=None) -> dict:
    reason = _scope_reason(question)
    if reason:
        return {"matched": False, "reason": reason}
    details = {} if trace_details is None else trace_details
    items = details.setdefault("items", {})
    try:
        context = load_ontology_context()
        items["已屏蔽敏感列数"] = len({(entry["table"], attr["column"])
                                       for entry in context["classes"].values()
                                       for attr in entry["attributes"].values() if attr["sensitive"]})
        caller = _call_ontology_llm if llm_caller is None else llm_caller
        system_prompt, sections = _intent_prompt(context, as_of)
        with capture_prompt_sections(L2, sections):
            reply = caller(question, system_prompt)
        plan = parse_json(reply) if isinstance(reply, str) else reply
    except UnsupportedObdaMapping as exc:
        items["资产定义的 SCD2 关系（待适配）"] = list(exc.available_scd2_paths)
        return {"matched": False, "reason": str(exc)}
    except (OSError, RuntimeError, ValueError, LookupError, TypeError, SyntaxError, ParserError) as exc:
        return {"matched": False, "status": "error", "reason": f"L2 本体或意图解析失败（{type(exc).__name__}）"}

    if not isinstance(plan, dict) or type(plan.get("can_answer_by_ontology")) is not bool:
        return {"matched": False, "reason": "L2 意图缺少布尔字段 can_answer_by_ontology"}
    items["模型规划意图"] = {label: plan.get(field) for label, field in (
        ("目标类", "target_class"), ("度量", "measures"), ("分组", "group_by"),
        ("筛选", "filters"), ("关联存在筛选", "exists_filters"),
    )}
    if not plan["can_answer_by_ontology"]:
        reason = plan.get("reason")
        return {"matched": False, "reason": reason.strip()[:300] if isinstance(reason, str) and reason.strip()
                else "问题需要澄清或超出 L2 查询范围"}
    try:
        sql, citation = compile_obda_sql(plan, as_of, context)
        details["generated_sql"] = sql
        items["参与的本体类"] = citation["ontology_classes"]
        items["外键与 SCD2 关系路径"] = [
            {**path, "关系类型": ["SCD2 时态关系" if context["relationships"][name].get("relation_kind") == "scd2_temporal"
                                  else "外键关系" for name in path["relationships"]]}
            for path in citation["relationship_paths"]
        ]
        items["防扇出守卫"] = ("下游关联通过 EXISTS 筛选，避免一对多关联重复计算。"
                              if citation["fanout_guard"] else "仅允许不放大统计粒度的关联路径。")
        cursor = conn.execute(sql)
        if citation["answer_type"] == "table_grouped":
            columns = [column[0] for column in cursor.description]
            result = {"rows": [dict(zip(columns, row)) for row in cursor]}
        else:
            result = {"value": cursor.fetchone()[0]}
    except ValueError as exc:
        return {"matched": False, "reason": str(exc)}
    except (LookupError, TypeError) as exc:
        return {"matched": False, "reason": f"L2 映射定义不完整（{type(exc).__name__}）"}
    except sqlite3.Error as exc:
        return {"matched": False, "status": "error", "reason": f"L2 本体 SQL 执行失败（{type(exc).__name__}）"}
    return {"matched": True, "generated_sql": sql, "citation": citation,
            "reason": "本体计划通过属性与关系校验并执行成功", **result}
