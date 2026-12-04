"""从 v2 实库、字段字典和指标参考口径生成并验证平台资产。"""
from __future__ import annotations

import json
import math
import re
import sys
from collections import Counter
from contextlib import closing
from pathlib import Path

from rdflib import Literal

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from baseline_text2sql import open_readonly_db
from metric_governance_v2 import (
    export_catalog_markdown, read_catalog, read_physical_schema, rebuild_metrics, write_asset, write_catalog,
)
from project_paths import (
    DB_V2_PATH, MAPPINGS_V2_PATH, METRIC_CATALOG_V2_PATH, METRIC_EXPORT_V2_PATH, METRIC_REFERENCE_V2_PATH,
    ONTOLOGY_V2_PATH, PROJECT_ROOT, SHAPES_V2_PATH,
)
from validate_ontology_v2 import (
    BUSINESS_RULES, EFFECTIVE_INTERVAL, LEND, RDF_TYPES, business_select, read_foreign_keys, r2rml_projection,
    validate_ontology_v2,
)

if __package__:
    from .generate_lending_data_v2 import SCHEMA_METADATA
else:
    from generate_lending_data_v2 import SCHEMA_METADATA

# 业务名、域 ID、颜色和物理表。按此顺序固定导出，避免字典和实库的遍历顺序影响资产。
DOMAINS = (
    ("customer", "用户与客群", "#2563EB", {
        "dwd_user_info": "用户", "dwd_user_risk_level_hist": "用户风险拉链", "dwd_user_city_level_hist": "用户城市拉链",
        "dwd_user_tag": "用户标签",
    }),
    ("product", "产品与定价", "#7C3AED", {
        "dim_loan_product": "产品配置", "dim_loan_pricing_tier": "产品定价配置",
    }),
    ("marketing", "获客与营销", "#DB2777", {
        "dim_mkt_campaign": "营销活动", "dwd_mkt_coupon_grant": "优惠券发放", "dws_mkt_channel_cost_daily": "渠道获客成本",
    }),
    ("credit", "征信与授信", "#0F766E", {
        "dwd_credit_bureau_snapshot": "征信快照", "dwd_credit_application": "授信申请",
    }),
    ("loan", "放款与还款", "#C2410C", {
        "dwd_loan_application": "借款申请", "dwd_repay_schedule": "还款计划",
        "dwd_repay_early_settlement": "提前结清", "dwd_repay_loan_extension": "借款展期",
    }),
    ("collection", "催收与承诺", "#B91C1C", {
        "dwd_coll_case": "催收案件", "dwd_coll_action": "催收作业", "dwd_coll_ptp": "还款承诺",
    }),
    ("summary", "经营与风险汇总", "#475569", {
        "dws_loan_summary_daily": "T+1 经营日报", "dws_risk_vintage_monthly": "放款批次风险汇总",
    }),
)
COMMON_ENUMS = {
    "布尔": {"0": "否", "1": "是"},
    "渠道": {"app": "应用端", "h5": "网页端", "mini_program": "小程序", "partner_api": "合作方接口"},
    "区域": {"east_china": "华东", "north_china": "华北", "south_china": "华南", "west_china": "华西"},
    "城市等级": {"first": "一线", "second": "二线", "third": "三线", "other": "其他"},
    "风险等级": {key: key for key in "ABCD"},
    "产品类别": {"cash_loan": "现金贷", "installment": "消费分期", "credit_line": "循环额度", "smb_loan": "小微周转贷"},
    "1–4": {str(index): label for index, label in enumerate("ABCD", 1)},
    "1–12，单位月": {str(index): f"第 {index} 月" for index in range(1, 13)},
    "1、2、3、4 分别对应 A、B、C、D": {str(index): label for index, label in enumerate("ABCD", 1)},
    "1、2、3、4 分别对应 first、second、third、other": {
        str(index): label for index, label in enumerate(("first", "second", "third", "other"), 1)
    },
}
ENUM_NORMALIZATION = {
    "dwd_user_info.gender": {"male": ["Male", "男"], "female": ["女"]},
    "dwd_user_tag.preferred_channel": {"app": ["APP"], "mini_program": ["小程序"]},
    "dwd_coll_action.action_type": {"phone": ["PHONE"], "sms": ["短信"], "in_app": ["IN_APP"]},
    "dim_mkt_campaign.channel_code": {"app": ["APP"], "h5": ["H5"], "mini_program": ["MINI_PROGRAM"],
                                        "partner_api": ["PARTNER_API"]},
}

PREF = f"@prefix lend: <{LEND}> .\n"
TURTLE_PREFIXES = PREF + (
    "@prefix owl: <http://www.w3.org/2002/07/owl#> .\n"
    "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .\n"
    "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"
    "@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .\n\n"
)


def _document_fields():
    text = (PROJECT_ROOT / "docs" / "data_dictionary_v2.md").read_text(encoding="utf-8")
    body = text.split("## 逐表字段\n", 1)[1].split("\n## 28 组易混淆字段", 1)[0]
    tables = {}
    for table, section in re.findall(r"^### `(\w+)`\n(.*?)(?=^### |\Z)", body, flags=re.S | re.M):
        lines = section.strip().splitlines()
        fields = {}
        for line in lines:
            if line.startswith("| `"):
                name, kind, nullable, keys, description, unit, state = [value.strip() for value in line.split("|")[1:-1]]
                fields[name.strip("`")] = {"type": kind, "nullable": nullable == "是", "key_notes": keys,
                                           "description": description, "unit_or_enum": unit,
                                           "status": {"现用": "active", "已废弃": "deprecated", "敏感脱敏": "sensitive"}[state]}
        tables[table] = {"description": lines[0], "fields": fields}
    return tables


def _enum_entries(field, unit):
    label = unit.split("。", 1)[0]
    if label in COMMON_ENUMS:
        values = COMMON_ENUMS[label]
    elif re.fullmatch(r"[A-Za-z0-9_+]+(?: [^、]+)?(?:、[A-Za-z0-9_+]+(?: [^、]+)?)*", label) and (
        "、" in label or " " in label
    ):
        values = {}
        for part in label.split("、"):
            key, _, description = part.partition(" ")
            values[key] = description or key
    else:
        values = {}
    aliases = ENUM_NORMALIZATION.get(field, {})
    return {key: list(dict.fromkeys([key, meaning, *aliases.get(key, [])])) for key, meaning in values.items()}


def _class_id(table):
    return "".join(part.capitalize() for part in table.split("_"))


def build_mappings(conn, schema, period):
    documented = _document_fields()
    legacy = set(SCHEMA_METADATA["legacy_fields"])
    sensitive = set(SCHEMA_METADATA["masked_fields"])
    domains, classes, enum_aliases = [], {}, {}
    if documented.keys() != schema.keys():
        raise ValueError("数据字典表清单与实库不符。")
    for domain_id, name, color, tables in DOMAINS:
        domains.append({"id": domain_id, "domain_id": domain_id, "name": name, "color": color})
        for table, label in tables.items():
            class_id = _class_id(table)
            fields = {}
            if {field["name"] for field in schema[table]} != documented[table]["fields"].keys():
                raise ValueError(f"{table} 的字段清单与数据字典不符。")
            for actual in schema[table]:
                column = actual["name"]
                field_id = f"{table}.{column}"
                doc = documented[table]["fields"][column]
                status = "sensitive" if field_id in sensitive else "deprecated" if field_id in legacy else "active"
                if (doc["type"], doc["nullable"], doc["status"]) != (actual["type"], actual["nullable"], status):
                    raise ValueError(f"{field_id} 的实库结构、数据字典与生成器元数据不匹配。")
                values = _enum_entries(field_id, doc["unit_or_enum"])
                if values:
                    enum_aliases[field_id] = values
                fields[column] = {
                    "name": column, "column": column, "property_id": f"{class_id}_{column}", **doc,
                    "default": actual["default"], "primary_key": actual["primary_key_order"],
                    "enum": values, "exposed": status != "sensitive", "sensitive": status == "sensitive",
                    "normalize_enum": field_id in ENUM_NORMALIZATION,
                }
            primary = [field["name"] for field in sorted(fields.values(), key=lambda field: field["primary_key"])
                       if field["primary_key"]]
            classes[class_id] = {"class_id": class_id, "table": table, "name": label, "domain_id": domain_id,
                                 "description": documented[table]["description"], "primary_key": primary,
                                 "fields": fields}
    relations = _relations(conn, schema, classes)
    return {"version": "2.0", "business_period": period, "domains": domains, "classes": classes, "relations": relations,
            "enum_aliases": enum_aliases, "r2rml_example": _r2rml(classes)}


def _relations(conn, schema, classes):
    relations = []
    for (child, child_col, parent, parent_col), fk in sorted(read_foreign_keys(conn, schema).items()):
        source, target = _class_id(parent), _class_id(child)
        parent_label, child_label = classes[source]["name"], classes[target]["name"]
        foreign_key = {"from_table": child, "from_column": child_col, "to_table": parent, "to_column": parent_col}
        forward = f"{source}_has_{target}_via_{child_col}"
        reverse = f"{target}_belongs_to_{source}_via_{child_col}"
        common = {"relation_kind": "foreign_key_1n", "foreign_key": foreign_key, "nullable": fk["nullable"]}
        relations.extend([
            {**common, "id": forward, "inverse_id": reverse, "source": source, "target": target,
             "label": f"{parent_label}关联{child_label}", "cardinality": "1:N",
             "physical_cardinality": "1:1" if fk["unique"] else "1:N", "fanout_risk": True,
             "fanout_note": "子表外键受唯一键约束，单独关联时至多命中一条；与其他明细并联时仍按指标粒度去重。"
             if fk["unique"] else f"一个{parent_label}可对应多条{child_label}。汇总父表量值前按父表键去重或先汇总子表。"},
            {**common, "id": reverse, "inverse_id": forward, "source": target, "target": source,
             "label": f"{child_label}所属{parent_label}", "cardinality": "N:1",
             "physical_cardinality": "1:1" if fk["unique"] else "N:1", "fanout_risk": False,
             "fanout_note": "子记录至多命中一条父记录；汇总父表量值时，仍需按父表键去重。"},
        ])
    for source, time_fields in (("DwdCreditApplication", ("apply_time",)),
                                ("DwdLoanApplication", ("apply_time", "disbursement_time"))):
        for time_field in time_fields:
            for target in ("DwdUserRiskLevelHist", "DwdUserCityLevelHist"):
                relations.append({"id": f"{source}_{target}_at_{time_field}", "source": source, "target": target,
                                  "label": f"{classes[source]['fields'][time_field]['description']}对应的{classes[target]['name']}",
                                  "cardinality": "N:1", "relation_kind": "scd2_temporal", "fanout_risk": True,
                                  "time_field": time_field, "join_columns": ["user_id"], "valid_interval": EFFECTIVE_INTERVAL,
                                  "fanout_note": "按用户编号和业务日期关联，取生效日含当天、失效日不含当天的唯一版本。"})
    for source, target, grain in (
        ("DwdCreditApplication", "DwsLoanSummaryDaily", "授信统计日、动作渠道、产品类别、大区"),
        ("DwdLoanApplication", "DwsLoanSummaryDaily", "借款统计日、动作渠道、产品类别、大区"),
        ("DwdLoanApplication", "DwsRiskVintageMonthly", "放款自然月、MOB、产品类别、风险等级"),
        ("DwdRepaySchedule", "DwsRiskVintageMonthly", "所属借款的放款自然月、MOB、产品类别、风险等级"),
    ):
        relations.append({"id": f"{source}_aggregates_to_{target}", "source": source, "target": target,
                          "label": f"{classes[source]['name']}汇总至{classes[target]['name']}",
                          "cardinality": "DWS", "relation_kind": "dws_aggregation", "fanout_risk": True,
                          "join_grain": grain, "fanout_note": f"先按{grain}汇总，再按同粒度对账，避免把汇总金额回连逐笔后重复加总。"})
    return relations


def _statement(subject, attributes):
    return subject + " " + " ;\n    ".join(f"{predicate} {value}" for predicate, value in attributes) + " .\n\n"


def _r2rml(classes):
    result = [PREF, "@prefix rr: <http://www.w3.org/ns/r2rml#> .\n\n"]
    for key, entry in classes.items():
        template = str(LEND[key]) + "/" + "/".join("{" + column + "}" for column in entry["primary_key"])
        fields = [
            ("rr:predicateObjectMap", f'[ rr:predicate lend:{field["property_id"]} ; rr:objectMap '
             f'[ rr:column {Literal(name).n3()} ; rr:datatype <{RDF_TYPES[field["type"]]}> ] ]')
            for name, field in entry["fields"].items() if field["exposed"]
        ]
        result.append(_statement(f"lend:{key}Map", [
            ("a", "rr:TriplesMap"),
            ("rr:logicalTable", f"[ rr:sqlQuery {Literal(r2rml_projection(entry)).n3()} ]"),
            ("rr:subjectMap", f"[ rr:template {Literal(template).n3()} ; rr:class lend:{key} ]"), *fields,
        ]))
    return "".join(result).rstrip() + "\n"


def build_ontology(mappings):
    result = [TURTLE_PREFIXES, _statement("lend:Ontology", [
        ("a", "owl:Ontology"), ("owl:versionInfo", '"2.0"'), ("rdfs:label", '"借贷业务本体 v2"@zh'),
    ])]
    for name in ("domainId", "physicalTable", "status", "sensitive", "cardinality", "relationKind", "fanoutRisk",
                 "validInterval", "joinGrain"):
        result.append(_statement(f"lend:{name}", [("a", "owl:AnnotationProperty")]))
    for key, entry in mappings["classes"].items():
        result.append(_statement(f"lend:{key}", [
            ("a", "owl:Class"), ("rdfs:label", Literal(entry["name"], lang="zh").n3()),
            ("rdfs:comment", Literal(entry["description"], lang="zh").n3()),
            ("lend:domainId", Literal(entry["domain_id"]).n3()), ("lend:physicalTable", Literal(entry["table"]).n3()),
        ]))
        for field in entry["fields"].values():
            attributes = [
                ("a", "owl:DatatypeProperty"), ("rdfs:domain", f"lend:{key}"),
                ("rdfs:range", f'<{RDF_TYPES[field["type"]]}>'),
                ("rdfs:label", Literal(field["column"]).n3()),
                ("rdfs:comment", Literal(field["description"], lang="zh").n3()),
                ("lend:status", Literal(field["status"]).n3()),
            ]
            if field["status"] == "deprecated":
                attributes.append(("owl:deprecated", "true"))
            if field["status"] == "sensitive":
                attributes.append(("lend:sensitive", "true"))
            result.append(_statement(f'lend:{field["property_id"]}', attributes))
    for entry in mappings["relations"]:
        attributes = [
            ("a", "owl:ObjectProperty"), ("rdfs:label", Literal(entry["label"], lang="zh").n3()),
            ("rdfs:domain", f'lend:{entry["source"]}'), ("rdfs:range", f'lend:{entry["target"]}'),
            ("lend:cardinality", Literal(entry["cardinality"]).n3()),
            ("lend:relationKind", Literal(entry["relation_kind"]).n3()),
            ("lend:fanoutRisk", Literal(entry["fanout_risk"]).n3()),
            ("rdfs:comment", Literal(entry["fanout_note"], lang="zh").n3()),
        ]
        if "inverse_id" in entry:
            attributes.append(("owl:inverseOf", f'lend:{entry["inverse_id"]}'))
            if entry["physical_cardinality"] in ("1:1", "N:1"):
                attributes.append(("a", "owl:FunctionalProperty"))
        if "valid_interval" in entry:
            attributes.append(("lend:validInterval", Literal(entry["valid_interval"]).n3()))
        if "join_grain" in entry:
            attributes.append(("lend:joinGrain", Literal(entry["join_grain"], lang="zh").n3()))
        result.append(_statement(f'lend:{entry["id"]}', attributes))
    return "".join(result).rstrip() + "\n"


def _property_shape(key, field, suffix, predicate, expression, message):
    return _statement(f"lend:{key}_{field}_{suffix}", [
        ("a", "sh:PropertyShape"), ("sh:targetClass", f"lend:{key}"), ("sh:path", f"lend:{key}_{field}"),
        (f"sh:{predicate}", expression), ("sh:message", Literal(message, lang="zh").n3()),
    ])


def build_shapes(mappings):
    result = [TURTLE_PREFIXES]
    for key, entry in mappings["classes"].items():
        for column, field in entry["fields"].items():
            if field["primary_key"]:
                result.append(_property_shape(key, column, "Required", "minCount", "1",
                                              f"{field['description']}为主键组成字段，必须有值。"))
            if not field["exposed"]:
                result.append(_property_shape(key, column, "Private", "maxCount", "0",
                                              f"{field['description']}是敏感字段，分析映射禁止读取。"))
            if field["enum"]:
                values = " ".join(Literal(int(value) if field["type"] == "INTEGER" else value).n3()
                                  for value in field["enum"])
                result.append(_property_shape(key, column, "Enum", "in", f"( {values} )",
                                              f"{field['description']}应符合字段字典的规范枚举。"))
            if field["status"] == "active" and field["unit_or_enum"] == "元":
                result.append(_property_shape(key, column, "NonNegative", "minInclusive", "0",
                                              f"{field['description']}的金额应大于或等于零。"))

    for key, start, end, description in (
        ("DwdUserRiskLevelHist", "valid_from", "valid_to", "用户风险拉链"),
        ("DwdUserCityLevelHist", "valid_from", "valid_to", "用户城市拉链"),
        ("DimLoanProduct", "effective_from", "effective_to", "产品配置"),
        ("DimLoanPricingTier", "effective_from", "effective_to", "定价配置"),
    ):
        result.append(_property_shape(key, start, "Interval", "lessThan", f"lend:{key}_{end}",
                                      f"{description}的生效日必须早于失效日。"))
    as_of = mappings["business_period"]["as_of"]
    for column, label in (("paid_date", "实际全额归还本金日期"), ("partial_paid_date", "部分还款日期")):
        result.append(_property_shape("DwdRepaySchedule", column, "AsOf", "maxInclusive", Literal(as_of).n3(),
                                      f"{label}不得晚于快照观测日 {as_of}。"))
    for key, rule in BUSINESS_RULES.items():
        message = Literal(rule["message"], lang="zh").n3()
        result.append(_statement(f"lend:{key}", [
            ("a", "sh:NodeShape"), ("sh:targetClass", f'lend:{rule["class_id"]}'), ("sh:message", message),
            ("sh:sparql", f"[ sh:message {message} ; sh:select {Literal(business_select(rule)).n3()} ]"),
        ]))
    return "".join(result).rstrip() + "\n"


def build_catalog(conn, schema, reference):
    metrics = reference["metrics"]
    domains = list(dict.fromkeys(metric["domain"] for metric in metrics))
    catalog = {"version": reference["version"], "business_period": reference["business_period"], "domains": domains,
               "conflict_groups": reference["conflict_groups"], "revision": 1,
               "updated_at": reference["business_period"]["as_of"] + "T00:00:00+00:00", "metrics": []}
    for source in metrics:
        key = source["metric_id"]
        if key.startswith("v2_") or not re.fullmatch(r"[a-z][a-z0-9_]*_(?:cnt|amt|rate)", key):
            raise ValueError(f"种子指标 ID 不符合命名规范：{key}")
        metric = {name: value for name, value in source.items()
                  if name not in ("reference_sql", "reference_value", "is_default")}
        if source["metric_type"] == "atomic" and source["aggregation"] not in {"COUNT", "COUNT_DISTINCT", "SUM"}:
            raise ValueError(f"{key} 原子指标必须使用 COUNT、COUNT_DISTINCT 或 SUM。")
        if source.get("compose_mode") == "custom_sql":
            metric["custom_sql"] = source["reference_sql"]
        catalog["metrics"].append(metric)
    counts = Counter(metric["metric_type"] for metric in metrics)
    if counts != {"atomic": 52, "composite": 43} or len(domains) != 8 or len(catalog["conflict_groups"]) != 11:
        raise ValueError(f"种子指标分层、业务域或冲突口径数量异常：{counts}")
    rebuild_metrics(conn, catalog, schema)
    for source, metric in zip(metrics, catalog["metrics"]):
        if "is_default" in source:
            if type(source["is_default"]) is not bool:
                raise ValueError(f"{metric['metric_id']} 的 is_default 必须为布尔值。")
            metric["is_default"] = source["is_default"]
        expected = conn.execute(source["reference_sql"]).fetchone()[0]
        current = metric["last_preview_value"]
        if not math.isclose(current, expected, rel_tol=1e-13, abs_tol=1e-13):
            raise ValueError(f"{metric['metric_id']} 实库试算 {current} 与参考值 {expected} 不一致。")
        source["reference_value"] = expected
    return catalog


def main():
    reference = read_catalog(METRIC_REFERENCE_V2_PATH)
    with closing(open_readonly_db(DB_V2_PATH)) as conn:
        conn.execute("PRAGMA query_only = ON")
        schema = read_physical_schema(conn)
        catalog = build_catalog(conn, schema, reference)
        mappings = build_mappings(conn, schema, catalog["business_period"])
        ontology = build_ontology(mappings)
        shapes = build_shapes(mappings)
        report = validate_ontology_v2(conn, mappings=mappings, ontology_source=ontology, shapes_source=shapes)
        if not report["ok"] or report["latency_ms"] >= 3000:
            failures = [f"{check['id']}={check['violation_count']}" for check in report["shacl"]["checks"]
                        if not check["passed"]]
            raise ValueError(f"本体实库校验失败或超过 3 秒：{failures}，{report['latency_ms']} 毫秒")
    write_catalog(METRIC_CATALOG_V2_PATH, catalog)
    write_catalog(METRIC_REFERENCE_V2_PATH, reference)
    write_asset(METRIC_EXPORT_V2_PATH, export_catalog_markdown(catalog))
    write_asset(ONTOLOGY_V2_PATH, ontology)
    write_asset(MAPPINGS_V2_PATH, json.dumps(mappings, ensure_ascii=False, indent=2) + "\n")
    write_asset(SHAPES_V2_PATH, shapes)
    counts = Counter(metric["metric_type"] for metric in catalog["metrics"])
    print(f"生成并验证 {counts['atomic']} 个原子指标、{counts['composite']} 个复合指标；{sum(counts.values())} 项参考口径一致。")
    print(f"本体覆盖 20 表 368 字段与 30 条物理外键；{report['shacl']['check_count']} 条规则，"
          f"0 违例，{report['latency_ms']} 毫秒。")


if __name__ == "__main__":
    main()
