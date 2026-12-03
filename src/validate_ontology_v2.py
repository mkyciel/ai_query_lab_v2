"""校验 v2 OWL、OBDA 和 SHACL，并按业务类返回图谱数据。"""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from threading import Lock
from time import perf_counter

from rdflib import Graph, Literal, Namespace
from rdflib.namespace import OWL, RDF, RDFS, SH, XSD

from baseline_text2sql import open_readonly_db
from metric_governance_v2 import (
    SENSITIVE_COLUMNS, allowed_sql_read, compute_lineage, describe_identifier, read_physical_schema,
)
from project_paths import DB_V2_PATH, MAPPINGS_V2_PATH, ONTOLOGY_V2_PATH, SHAPES_V2_PATH

LEND = Namespace("https://example.org/lending/v2#")
RR = Namespace("http://www.w3.org/ns/r2rml#")
RDF_TYPES = {"INTEGER": XSD.integer, "REAL": XSD.double, "TEXT": XSD.string}
EFFECTIVE_INTERVAL = "valid_from <= biz_date < valid_to"

# SPARQL 与 SQLite 谓词使用同一组规则。SQLite 在虚拟映射层执行，避免逐行物化 RDF。
BUSINESS_RULES = {
    "LoanApplicationFunding": {
        "class_id": "LoanApplication",
        "message": "已放款记录须有正数实放本金与放款时间，其他状态实放本金为零且无放款时间。",
        "predicate": "(loan_status = 'disbursed' AND (disbursed_amount <= 0 OR disbursement_time IS NULL)) "
                     "OR (loan_status <> 'disbursed' AND (disbursed_amount <> 0 OR disbursement_time IS NOT NULL))",
        "sparql": """
$this lend:LoanApplication_loan_status ?status ;
      lend:LoanApplication_disbursed_amount ?amount .
OPTIONAL { $this lend:LoanApplication_disbursement_time ?funded . }
FILTER ((?status = 'disbursed' && (?amount <= 0 || !BOUND(?funded))) ||
        (?status != 'disbursed' && (?amount != 0 || BOUND(?funded))))
""",
    },
    "CreditApplicationApproval": {
        "class_id": "CreditApplication",
        "message": "授信通过须有正数获批额度，拒绝及待审批的获批额度为零。",
        "predicate": "(credit_status = 'approved' AND approved_amount <= 0) "
                     "OR (credit_status <> 'approved' AND approved_amount <> 0)",
        "sparql": """
$this lend:CreditApplication_credit_status ?status ;
      lend:CreditApplication_approved_amount ?amount .
FILTER ((?status = 'approved' && ?amount <= 0) || (?status != 'approved' && ?amount != 0))
""",
    },
    "CouponGrantRedemption": {
        "class_id": "CouponGrant",
        "message": "已核销的券须有核销时间及关联借款，其他状态没有核销时间和关联借款。",
        "predicate": "(coupon_status = 'redeemed' AND (redeem_time IS NULL OR loan_apply_id IS NULL)) "
                     "OR (coupon_status <> 'redeemed' AND (redeem_time IS NOT NULL OR loan_apply_id IS NOT NULL))",
        "sparql": """
$this lend:CouponGrant_coupon_status ?status .
OPTIONAL { $this lend:CouponGrant_redeem_time ?redeemed . }
OPTIONAL { $this lend:CouponGrant_loan_apply_id ?loan . }
FILTER ((?status = 'redeemed' && (!BOUND(?redeemed) || !BOUND(?loan))) ||
        (?status != 'redeemed' && (BOUND(?redeemed) || BOUND(?loan))))
""",
    },
}


def _scd2_continuity(class_id, table, level, label):
    prop = "lend:" + class_id + "_"
    return {
        "class_id": class_id,
        "message": f"{label}相邻版本须连续且无重叠，末版须为当前版本并与用户表一致。",
        "sql": f"""
            WITH history AS (
                SELECT h.valid_to, h.is_current, h.{level}, u.{level} AS user_level,
                       LEAD(h.valid_from) OVER (PARTITION BY h.user_id ORDER BY h.valid_from) AS next_start
                FROM {table} AS h JOIN user AS u ON u.user_id = h.user_id
            )
            SELECT COUNT(*) FROM history
            WHERE valid_to <> COALESCE(next_start, '9999-12-31')
               OR is_current <> (next_start IS NULL)
               OR (is_current = 1 AND {level} <> user_level)
        """,
        "sparql": f"""
$this {prop}user_id ?userId ; {prop}valid_from ?start ; {prop}valid_to ?end ;
      {prop}is_current ?current ; {prop}{level} ?level .
?user a lend:User ; lend:User_user_id ?userId ; lend:User_{level} ?userLevel .
FILTER (
    EXISTS {{
        ?next a lend:{class_id} ; {prop}user_id ?userId ; {prop}valid_from ?nextStart .
        FILTER (?nextStart > ?start && (?end != ?nextStart || ?current != 0))
        FILTER NOT EXISTS {{
            ?middle a lend:{class_id} ; {prop}user_id ?userId ; {prop}valid_from ?middleStart .
            FILTER (?start < ?middleStart && ?middleStart < ?nextStart)
        }}
    }}
    || (
        NOT EXISTS {{
            ?later a lend:{class_id} ; {prop}user_id ?userId ; {prop}valid_from ?laterStart .
            FILTER (?laterStart > ?start)
        }}
        && (?end != '9999-12-31' || ?current != 1 || ?level != ?userLevel)
    )
)
""",
    }


for _class_id, _table, _level, _label in (
    ("UserRiskLevelHist", "user_risk_level_hist", "risk_level", "用户风险拉链"),
    ("UserCityLevelHist", "user_city_level_hist", "city_level", "用户城市拉链"),
):
    BUSINESS_RULES[_class_id + "Continuity"] = _scd2_continuity(_class_id, _table, _level, _label)

BUSINESS_RULES["UserCurrentHistory"] = {
    "class_id": "User",
    "message": "每个用户须同时存在当前风险和城市版本，且等级与用户表一致。",
    "predicate": """
        NOT EXISTS (SELECT 1 FROM user_risk_level_hist h
                    WHERE h.user_id = user.user_id AND h.is_current = 1 AND h.risk_level = user.risk_level)
        OR NOT EXISTS (SELECT 1 FROM user_city_level_hist h
                       WHERE h.user_id = user.user_id AND h.is_current = 1 AND h.city_level = user.city_level)
    """,
    "sparql": """
$this lend:User_user_id ?userId ; lend:User_risk_level ?risk ; lend:User_city_level ?city .
FILTER (
    NOT EXISTS { ?r a lend:UserRiskLevelHist ; lend:UserRiskLevelHist_user_id ?userId ;
                    lend:UserRiskLevelHist_is_current ?riskCurrent ; lend:UserRiskLevelHist_risk_level ?risk .
                 FILTER (?riskCurrent = 1) }
    || NOT EXISTS { ?c a lend:UserCityLevelHist ; lend:UserCityLevelHist_user_id ?userId ;
                       lend:UserCityLevelHist_is_current ?cityCurrent ; lend:UserCityLevelHist_city_level ?city .
                    FILTER (?cityCurrent = 1) }
)
""",
}


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def read_foreign_keys(conn, schema):
    """返回 SQLite 外键字段对，附上子键唯一性和可空信息。"""
    keys = {}
    for table, fields in schema.items():
        primary = [field["name"] for field in sorted(fields, key=lambda field: field["primary_key_order"])
                   if field["primary_key"]]
        unique_keys = {tuple(primary)}
        for _, index, unique, _, partial in conn.execute("SELECT * FROM pragma_index_list(?)", (table,)):
            if unique and not partial:
                unique_keys.add(tuple(row[2] for row in conn.execute("SELECT * FROM pragma_index_info(?)", (index,))))
        by_column = {field["name"]: field for field in fields}
        for row in conn.execute("SELECT * FROM pragma_foreign_key_list(?)", (table,)):
            _, order, target, source_col, target_col, *_ = row
            if target_col is None:
                target_col = next(field["name"] for field in schema[target]
                                  if field["primary_key_order"] == order + 1)
            key = (table, source_col, target, target_col)
            keys[key] = {"unique": (source_col,) in unique_keys, "nullable": by_column[source_col]["nullable"]}
    return keys


def _single(graph, subject, predicate):
    values = list(graph.objects(subject, predicate))
    _require(len(values) == 1, f"{subject} 的 {predicate} 必须恰好有一个值。")
    return values[0]


def _local(uri):
    value = str(uri)
    _require(value.startswith(str(LEND)), f"本体标识 {value} 超出 v2 命名空间。")
    return value[len(str(LEND)):]


def _validate_mappings(conn, ontology, mappings, schema):
    classes = mappings["classes"]
    by_table = {entry["table"]: key for key, entry in classes.items()}
    domain_ids = {entry["domain_id"] for entry in mappings["domains"]}
    _require(len(domain_ids) == len(mappings["domains"]) == 7, "OBDA 必须包含 7 个不重复的业务域。")
    _require(len(classes) == len(by_table) == len(schema) == 20 and by_table.keys() == schema.keys(),
             "OWL/OBDA 必须与实库 20 张表逐一对应。")
    _require(set(ontology.subjects(RDF.type, OWL.Class)) == {LEND[key] for key in classes},
             "OWL 的业务类与 OBDA 映射不一致。")
    datatype_properties = set()
    for key, entry in classes.items():
        table = entry["table"]
        fields = {field["name"]: field for field in schema[table]}
        _require(entry["domain_id"] in domain_ids and bool(entry["name"]) and bool(entry["description"])
                 and (LEND[key], RDFS.label, Literal(entry["name"], lang="zh")) in ontology
                 and ontology.value(LEND[key], LEND.domainId) == Literal(entry["domain_id"])
                 and ontology.value(LEND[key], LEND.physicalTable) == Literal(table),
                 f"{key} 的业务域、表或说明缺失或不一致。")
        _require(entry["fields"].keys() == fields.keys(), f"{key} 的字段映射与实库不一致。")
        _require(entry["primary_key"] == [field["name"] for field in sorted(
            fields.values(), key=lambda field: field["primary_key_order"]
        ) if field["primary_key"]], f"{key} 的主键映射有误。")
        for column, field in entry["fields"].items():
            actual = fields[column]
            expected_property = f"{key}_{column}"
            prop = LEND[expected_property]
            datatype_properties.add(prop)
            _require(field["property_id"] == expected_property and field["column"] == column
                     and field["type"] == actual["type"] and field["nullable"] == actual["nullable"]
                     and field["primary_key"] == actual["primary_key_order"]
                     and field["status"] in ("active", "deprecated", "sensitive") and bool(field["description"]),
                     f"{table}.{column} 的映射元数据有误。")
            _require(field["exposed"] == (not actual["sensitive"])
                     and (field["status"] == "sensitive") == actual["sensitive"],
                     f"{table}.{column} 的敏感字段标注或暴露配置有误。")
            _require((prop, RDFS.domain, LEND[key]) in ontology
                     and (prop, RDFS.range, RDF_TYPES[field["type"]]) in ontology
                     and (prop, RDFS.comment, Literal(field["description"], lang="zh")) in ontology
                     and (prop, LEND.status, Literal(field["status"])) in ontology
                     and ontology.value(prop, OWL.deprecated) == (Literal(True) if field["status"] == "deprecated" else None)
                     and ontology.value(prop, LEND.sensitive) == (Literal(True) if actual["sensitive"] else None),
                     f"{table}.{column} 的 OWL 属性定义有误。")
    _require(len(datatype_properties) == 368 and set(ontology.subjects(RDF.type, OWL.DatatypeProperty))
             == datatype_properties, "OWL/OBDA 必须与实库 368 个字段逐一对应。")

    sqlite_fks = read_foreign_keys(conn, schema)
    relations = {entry["id"]: entry for entry in mappings["relations"]}
    seen_fks = []
    _require(len(relations) == len(mappings["relations"]) and set(ontology.subjects(RDF.type, OWL.ObjectProperty))
             == {LEND[key] for key in relations}, "OWL 对象关系与 OBDA 映射不一致。")
    for key, entry in relations.items():
        source, target = entry["source"], entry["target"]
        _require(source in classes and target in classes, f"关系 {key} 存在未知的业务类。")
        rel_kind = entry["relation_kind"]
        prop = LEND[key]
        _require((prop, RDFS.domain, LEND[source]) in ontology and (prop, RDFS.range, LEND[target]) in ontology
                 and (prop, LEND.relationKind, Literal(rel_kind)) in ontology
                 and (prop, LEND.cardinality, Literal(entry["cardinality"])) in ontology
                 and (prop, LEND.fanoutRisk, Literal(entry["fanout_risk"])) in ontology,
                 f"关系 {key} 的 OWL 端点、类型或基数有误。")
        if rel_kind == "foreign_key_1n":
            fk = entry["foreign_key"]
            physical = (fk["from_table"], fk["from_column"], fk["to_table"], fk["to_column"])
            inverse = relations.get(entry["inverse_id"], {})
            _require(physical in sqlite_fks and inverse.get("inverse_id") == key
                     and inverse.get("foreign_key") == fk and inverse.get("relation_kind") == rel_kind
                     and inverse.get("source") == target and inverse.get("target") == source
                     and (prop, OWL.inverseOf, LEND[entry["inverse_id"]]) in ontology,
                     f"关系 {key} 未按实库外键双向映射。")
            physical_meta = sqlite_fks[physical]
            child_to_parent = (by_table[physical[0]], by_table[physical[2]])
            _require(entry["physical_cardinality"] == ("1:1" if physical_meta["unique"] else entry["cardinality"])
                     and entry["nullable"] == physical_meta["nullable"], f"关系 {key} 的物理基数有误。")
            if entry["cardinality"] == "1:N":
                _require((target, source) == child_to_parent and inverse["cardinality"] == "N:1"
                         and entry["fanout_risk"] and bool(entry["fanout_note"]),
                         f"关系 {key} 的方向或防扇出说明有误。")
                seen_fks.append(physical)
            else:
                _require(entry["cardinality"] == "N:1" and (source, target) == child_to_parent,
                         f"关系 {key} 的方向有误。")
        elif rel_kind == "scd2_temporal":
            _require(entry["valid_interval"] == EFFECTIVE_INTERVAL and entry["time_field"]
                     in classes[source]["fields"] and {"valid_from", "valid_to", "user_id"}
                     <= classes[target]["fields"].keys(), f"关系 {key} 缺少拉链关联规则。")
        else:
            _require(rel_kind == "dws_aggregation" and entry["cardinality"] == "DWS"
                     and classes[target]["table"].startswith("dws_") and bool(entry["join_grain"]),
                     f"关系 {key} 缺少汇总口径。")
    _require(len(seen_fks) == len(sqlite_fks) == 30 and set(seen_fks) == sqlite_fks.keys(),
             "外键双向关系必须覆盖实库全部 30 条物理关系。")
    _require(conn.execute("PRAGMA foreign_key_check").fetchone() is None, "实库存在无效外键记录。")

    r2rml = Graph().parse(data=mappings["r2rml_example"], format="turtle")
    _require(set(r2rml.subjects(RDF.type, RR.TriplesMap)) == {LEND[f"{key}Map"] for key in classes},
             "R2RML 示例须覆盖全部业务类。")
    for key, entry in classes.items():
        triples_map = LEND[f"{key}Map"]
        subject_map = _single(r2rml, triples_map, RR.subjectMap)
        template = _single(r2rml, subject_map, RR.template)
        placeholders = set(re.findall(r"\\.|\{([^{}\\]+)\}", str(template))) - {""}
        _require(isinstance(template, Literal) and set(entry["primary_key"]) <= placeholders,
                 f"{key} 的 R2RML 主体模板必须包含全部主键列占位符。")
        logical_table = _single(r2rml, triples_map, RR.logicalTable)
        allowed = {field["property_id"]: name for name, field in entry["fields"].items() if field["exposed"]}
        columns = []
        for predicate_map in r2rml.objects(triples_map, RR.predicateObjectMap):
            predicate = _local(_single(r2rml, predicate_map, RR.predicate))
            obj = _single(r2rml, predicate_map, RR.objectMap)
            column = str(_single(r2rml, obj, RR.column))
            _require(allowed.get(predicate) == column, f"{key} 的 R2RML 投影含未授权或错误的列。")
            columns.append(column)
        _require(len(columns) == len(allowed) and set(columns) == set(allowed.values())
                 and r2rml.value(subject_map, RR["class"]) == LEND[key]
                 and str(_single(r2rml, logical_table, RR.sqlQuery)) == r2rml_projection(entry),
                 f"{key} 的 R2RML 投影不完整或未保护敏感字段。")
    return {"class_count": len(classes), "table_count": len(schema), "field_count": len(datatype_properties),
            "foreign_key_count": len(seen_fks), "relation_count": len(relations),
            "r2rml_triple_count": len(r2rml)}


def _enum_projection(field):
    column = describe_identifier(field["column"])
    options = field["enum"]
    if not field.get("normalize_enum"):
        return column, []
    case = "CASE lower(trim(" + column + "))"
    params = []
    for canonical, aliases in options.items():
        for alias in aliases:
            case += " WHEN ? THEN ?"
            params.extend((alias.lower(), canonical))
    return case + f" ELSE lower(trim({column})) END", params


def r2rml_projection(entry):
    projections = []
    for name, field in entry["fields"].items():
        if field["exposed"]:
            expression, params = _enum_projection(field)
            parts = expression.split("?")
            values = ["'" + value.replace("'", "''") + "'" for value in params]
            sql_expr = parts[0] + "".join(value + suffix for value, suffix in zip(values, parts[1:]))
            projections.append(f"{sql_expr} AS {describe_identifier(name)}" if params else sql_expr)
    return f'SELECT {", ".join(projections)} FROM {describe_identifier(entry["table"])}'


def _privacy_violations(conn, table, field, tables):
    blocked = False

    def authorize(action, arg1, arg2, database, _source):
        nonlocal blocked
        if action == sqlite3.SQLITE_READ and not allowed_sql_read(arg1, arg2, database, tables):
            blocked = arg1 == table and arg2 == field["column"] and arg2 in SENSITIVE_COLUMNS
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    conn.set_authorizer(authorize)
    try:
        conn.execute(f'SELECT {describe_identifier(field["column"])} FROM {describe_identifier(table)} LIMIT 0')
    except sqlite3.DatabaseError:
        if blocked:
            return 0
        raise
    finally:
        conn.set_authorizer(lambda *_: sqlite3.SQLITE_OK)
    return 1


def _core_rule(shapes, rule, class_id, fields, as_of):
    prefix = class_id + "_"
    prop = _local(_single(shapes, rule, SH.path))
    _require(prop.startswith(prefix) and prop[len(prefix):] in fields, f"规则 {rule} 的属性路径无法映射。")
    name = prop[len(prefix):]
    field = fields[name]
    column = describe_identifier(name)
    supported = {SH.minCount, SH.maxCount, SH.minInclusive, SH.maxInclusive, SH["in"], SH.lessThan}
    predicates = set(shapes.predicates(rule)) - {RDF.type, SH.targetClass, SH.path, SH.message}
    _require(len(predicates) == 1 and predicates <= supported, f"规则 {rule} 含不支持的 SHACL 约束。")
    kind = next(iter(predicates))
    limit = _single(shapes, rule, kind)
    if kind == SH.minCount and limit == Literal(1) and field["primary_key"]:
        return f"{column} IS NULL", [], "primary_key", name
    if kind == SH.maxCount and limit == Literal(0) and field["status"] == "sensitive":
        return None, [], "privacy", name
    _require(field["exposed"], f"规则 {rule} 不允许扫描敏感字段值。")
    if kind == SH.minInclusive:
        _require(limit == Literal(0) and field["type"] in ("INTEGER", "REAL"), f"规则 {rule} 的金额下限无效。")
        return f"{column} < ?", [limit.toPython()], "minimum", name
    if kind == SH.maxInclusive:
        _require(limit == Literal(as_of) and class_id == "RepaymentPlan" and name in ("paid_date", "partial_paid_date"),
                 f"规则 {rule} 的快照日期上限无效。")
        return f"{column} > ?", [limit.toPython()], "maximum", name
    if kind == SH.lessThan:
        target = _local(limit)
        _require(target.startswith(prefix) and target[len(prefix):] in fields
                 and fields[target[len(prefix):]]["exposed"], f"规则 {rule} 的比较字段无法映射。")
        _require((name, target[len(prefix):]) in (("valid_from", "valid_to"), ("effective_from", "effective_to")),
                 f"规则 {rule} 的有效期字段不匹配。")
        return f"{column} >= {describe_identifier(target[len(prefix):])}", [], "interval", name
    if kind == SH["in"]:
        values = [term.toPython() for term in shapes.items(limit)]
        expected = [int(key) if field["type"] == "INTEGER" else key for key in field["enum"]]
        _require(values and set(values) == set(expected), f"规则 {rule} 的枚举与 OBDA 不一致。")
        projection, params = _enum_projection(field)
        placeholders = ", ".join("?" for _ in values)
        return f"{projection} NOT IN ({placeholders})", params + values, "enum", name
    raise ValueError(f"规则 {rule} 的 SHACL 参数无法执行。")


def _validate_shacl(conn, shapes, mappings, schema, row_counts):
    classes = mappings["classes"]
    as_of = mappings["business_period"]["as_of"]
    covered = set()
    checks = []
    for rule in sorted(set(shapes.subjects(RDF.type, SH.PropertyShape)) |
                       set(shapes.subjects(RDF.type, SH.NodeShape))):
        start = perf_counter()
        rule_id = _local(rule)
        class_id = _local(_single(shapes, rule, SH.targetClass))
        fields = classes[class_id]["fields"]
        table = classes[class_id]["table"]
        message = str(_single(shapes, rule, SH.message))
        sql = None
        if (rule, RDF.type, SH.PropertyShape) in shapes:
            predicate, params, kind, column = _core_rule(shapes, rule, class_id, fields, as_of)
        else:
            business = BUSINESS_RULES[rule_id]
            sparql = _single(shapes, rule, SH.sparql)
            expected = business_select(business)
            _require(business["class_id"] == class_id and str(_single(shapes, sparql, SH.select)) == expected
                     and set(shapes.predicates(rule)) == {RDF.type, SH.targetClass, SH.message, SH.sparql}
                     and set(shapes.predicates(sparql)) == {SH.select, SH.message},
                     f"规则 {rule_id} 的 SHACL-SPARQL 定义与实库规则不一致。")
            sql = business.get("sql")
            predicate, params, kind, column = business.get("predicate"), [], "business", None
        covered.add((class_id, kind, column))
        if kind == "privacy":
            violations = _privacy_violations(conn, table, fields[column], schema)
            scanned = 0  # 校验字段授权策略，查询在 SQLite 编译期被拒绝。
        else:
            violations = conn.execute(
                sql or f"SELECT COUNT(*) FROM {describe_identifier(table)} WHERE {predicate}", params
            ).fetchone()[0]
            scanned = row_counts[table]
        checks.append({"id": rule_id, "class_id": class_id, "class": class_id, "table": table,
                       "message": message, "kind": kind, "column": column, "scanned_rows": scanned,
                       "violation_count": violations, "passed": violations == 0,
                       "latency_ms": round((perf_counter() - start) * 1000, 3)})
    for class_id, entry in classes.items():
        for name, field in entry["fields"].items():
            required = []
            if field["primary_key"]:
                required.append("primary_key")
            if not field["exposed"]:
                required.append("privacy")
            elif field["enum"]:
                required.append("enum")
            if field["status"] == "active" and field["unit_or_enum"] == "元":
                required.append("minimum")
            _require(all((class_id, kind, name) in covered for kind in required),
                     f"{class_id}.{name} 缺少核心 SHACL 约束。")
    _require({(item["class_id"], "business", None) for item in BUSINESS_RULES.values()} <= covered
             and {rule_id for rule_id in BUSINESS_RULES} <= {item["id"] for item in checks}
             and {(key, "interval", "valid_from") for key in ("UserRiskLevelHist", "UserCityLevelHist")} <= covered
             and {("RepaymentPlan", "maximum", name) for name in ("paid_date", "partial_paid_date")} <= covered,
             "SHACL 缺少借贷业务规则。")
    violations = sum(check["violation_count"] for check in checks)
    return {"conforms": violations == 0, "violation_count": violations, "check_count": len(checks),
            "row_count": sum(row_counts.values()), "checks": checks}


def business_select(rule):
    return f"PREFIX lend: <{LEND}>\nSELECT $this WHERE {{\n{rule['sparql'].strip()}\n}}"


def read_mappings():
    return json.loads(MAPPINGS_V2_PATH.read_text(encoding="utf-8"))


def _row_counts(conn, tables):
    return {table: conn.execute(f"SELECT COUNT(*) FROM {describe_identifier(table)}").fetchone()[0] for table in tables}


def validate_ontology_v2(conn=None, *, mappings=None, ontology_source=None, shapes_source=None):
    started = perf_counter()
    if conn is None:
        with closing(open_readonly_db(DB_V2_PATH)) as database:
            return validate_ontology_v2(database, mappings=mappings, ontology_source=ontology_source,
                                        shapes_source=shapes_source)
    mappings = read_mappings() if mappings is None else mappings
    ontology_source = ONTOLOGY_V2_PATH.read_text(encoding="utf-8") if ontology_source is None else ontology_source
    shapes_source = SHAPES_V2_PATH.read_text(encoding="utf-8") if shapes_source is None else shapes_source
    ontology = Graph().parse(data=ontology_source, format="turtle")
    shapes = Graph().parse(data=shapes_source, format="turtle")
    schema = read_physical_schema(conn)
    obda = _validate_mappings(conn, ontology, mappings, schema)
    row_counts = _row_counts(conn, schema)
    shacl = _validate_shacl(conn, shapes, mappings, schema, row_counts)
    return {"ok": shacl["conforms"], "validated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "latency_ms": round((perf_counter() - started) * 1000, 2),
            "ontology_triple_count": len(ontology), "shapes_triple_count": len(shapes),
            "obda": obda, "shacl": shacl, "row_counts": row_counts}


_validation_lock = Lock()
_last_validation = None


def latest_validation(conn, *, db_path=DB_V2_PATH, refresh=False):
    global _last_validation
    with _validation_lock:
        stamps = tuple((path, path.stat().st_mtime_ns) for path in (db_path, MAPPINGS_V2_PATH, ONTOLOGY_V2_PATH, SHAPES_V2_PATH))
        if refresh or _last_validation is None or _last_validation[0] != stamps:
            _last_validation = (stamps, validate_ontology_v2(conn))
        return _last_validation[1]


def build_ontology_graph_v2(conn, catalog, *, validation=None, mappings=None):
    mappings = read_mappings() if mappings is None else mappings
    validation = validate_ontology_v2(conn, mappings=mappings) if validation is None else validation
    lineage = compute_lineage(catalog)["by_metric"]
    nodes = []
    for key, entry in mappings["classes"].items():
        table = entry["table"]
        fields = list(entry["fields"].values())
        counts = {status: sum(field["status"] == status for field in fields)
                  for status in ("active", "deprecated", "sensitive")}
        checks = [item for item in validation["shacl"]["checks"] if item["class_id"] == key]
        nodes.append({"id": key, "class_id": key, "name": entry["name"], "table": table,
                      "physical_table": table, "description": entry["description"],
                      "domain_id": entry["domain_id"], "row_count": validation["row_counts"][table],
                      "field_count": len(fields), "field_stats": counts, "fields": fields,
                      "shacl_rules": checks, "shacl_passed": all(check["passed"] for check in checks),
                      "metric_ids": [item["metric_id"] for item in catalog["metrics"] if table in
                                     set(item["primary_tables"]) | set(lineage[item["metric_id"]]["root_tables"])]})
    shacl = validation["shacl"]
    return {"domains": mappings["domains"], "nodes": nodes, "edges": mappings["relations"],
            "validation_summary": {key: validation[key] for key in ("ok", "validated_at", "latency_ms", "obda")}
            | {key: shacl[key] for key in ("conforms", "violation_count", "check_count", "row_count")}}


if __name__ == "__main__":
    report = validate_ontology_v2()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    raise SystemExit(0 if report["ok"] else 1)
