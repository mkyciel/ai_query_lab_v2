"""从 v2 实库、字段字典和指标参考口径生成并验证平台资产。"""
from __future__ import annotations

import json
import math
import re
import sys
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from rdflib import Literal

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from baseline_text2sql import open_readonly_db
from metric_governance_v2 import read_catalog, read_physical_schema, rebuild_metrics, write_asset, write_catalog
from project_paths import (
    DB_V2_PATH, MAPPINGS_V2_PATH, METRIC_CATALOG_V2_PATH, METRIC_REFERENCE_V2_PATH,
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
        "user": "用户", "user_risk_level_hist": "用户风险拉链", "user_city_level_hist": "用户城市拉链",
        "user_tag": "用户标签",
    }),
    ("product", "产品与定价", "#7C3AED", {
        "product_config": "产品配置", "pricing_tier_config": "产品定价配置",
    }),
    ("marketing", "获客与营销", "#DB2777", {
        "marketing_campaign": "营销活动", "coupon_grant": "优惠券发放", "channel_acquisition_cost": "渠道获客成本",
    }),
    ("credit", "征信与授信", "#0F766E", {
        "credit_bureau_snapshot": "征信快照", "credit_application": "授信申请",
    }),
    ("loan", "放款与还款", "#C2410C", {
        "loan_application": "借款申请", "repayment_plan": "还款计划",
        "early_settlement": "提前结清", "loan_extension": "借款展期",
    }),
    ("collection", "催收与承诺", "#B91C1C", {
        "collection_case": "催收案件", "collection_action": "催收作业", "promise_to_pay": "还款承诺",
    }),
    ("summary", "经营与风险汇总", "#475569", {
        "dws_daily_loan_summary": "T+1 经营日报", "dws_monthly_vintage_risk": "放款批次风险汇总",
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
    "user.gender": {"male": ["Male", "男"], "female": ["女"]},
    "user_tag.preferred_channel": {"app": ["APP"], "mini_program": ["小程序"]},
    "collection_action.action_type": {"phone": ["PHONE"], "sms": ["短信"], "in_app": ["IN_APP"]},
    "marketing_campaign.channel_code": {"app": ["APP"], "h5": ["H5"], "mini_program": ["MINI_PROGRAM"],
                                        "partner_api": ["PARTNER_API"]},
}

# 量值、固定筛选与业务定义来自参考口径。保留需要按分四舍五入的原始合计 SQL。
REFERENCE_ATOMICS = {
    "registered_users": ("COUNT", "*", []),
    "campaign_funded_users": ("COUNT_DISTINCT", "user_id", ["loan_status = 'disbursed'", "campaign_id IS NOT NULL"]),
    "credit_applications": ("COUNT", "*", []),
    "approved_credit_amount": ("CUSTOM_SQL", "approved_amount", ["credit_status = 'approved'"]),
    "loan_applications": ("COUNT", "*", []),
    "disbursed_count": ("COUNT", "*", ["loan_status = 'disbursed'"]),
    "disbursed_amount": ("CUSTOM_SQL", "disbursed_amount", ["loan_status = 'disbursed'"]),
    "net_arrival_amount": ("CUSTOM_SQL", "actual_transfer_amt",
                           ["loan_status = 'disbursed'", "fund_arrival_time >= '2025-01-01'",
                            "fund_arrival_time < '2027-01-01'"]),
    "first_time_borrowers": ("COUNT", "*", ["loan_status = 'disbursed'", "is_first_loan = 1"]),
    "dws_disbursed_amount": ("CUSTOM_SQL", "disbursed_amt", []),
    "overdue_principal": ("CUSTOM_SQL", "principal_due - paid_principal", ["overdue_days > 0"]),
    "principal_repaid": ("CUSTOM_SQL", "paid_principal", []),
    "early_settlement_amount": ("CUSTOM_SQL", "total_settled_amt", ["settlement_status = 'completed'"]),
    "extension_amount": ("CUSTOM_SQL", "extended_principal", ["extension_status = 'effective'"]),
    "collection_recovery_case_rate": ("AVG", "1.0 * (case_status = 'recovered' AND close_flag = 1)", []),
    "ptp_kept_rate": ("AVG", "1.0 * (ptp_status = 'kept')",
                      ["promise_due_date <= '2027-01-15'", "ptp_status IN ('kept', 'partial', 'broken')"]),
    "collection_call_connection_rate": ("AVG", "1.0 * connected_flag",
                                        ["contact_channel = 'phone'", "action_status = 'completed'"]),
}
EXTRA_ATOMICS = (
    ("ad_impressions", "投放总曝光", "channel_click_rate", "次", "SUM", "impressions", (),
     "按投放统计日加总广告曝光次数。"),
    ("ad_clicks", "投放总点击", "channel_click_rate", "次", "SUM", "clicks", (),
     "按投放统计日加总广告点击次数。"),
    ("acquisition_total_cost", "广告与渠道总花费", "registration_acquisition_cost", "元", "SUM", "total_cost", (),
     "按注册归因渠道和统计日加总广告费与渠道费。"),
    ("ad_attributed_registrations", "投放归因注册用户数", "registration_acquisition_cost", "人", "SUM",
     "registered_users", (), "按日期及注册归因渠道加总已去重的注册人数。"),
    ("coupon_redeemed_count", "核销优惠券数", "coupon_redemption_rate", "张", "COUNT", "*",
     ("coupon_status = 'redeemed'",), "按发放时间归属，统计已核销的券数。"),
    ("coupon_granted_count", "发放优惠券数", "coupon_redemption_rate", "张", "COUNT", "*", (),
     "统计所有发放记录，包括尚未领取的券。"),
    ("approved_credit_count", "获批授信笔数", "credit_approval_rate", "笔", "COUNT", "*",
     ("credit_status = 'approved'",), "按授信申请时间归属，统计审批通过的授信申请。"),
    ("decided_credit_count", "已审批授信笔数", "credit_approval_rate", "笔", "COUNT", "*",
     ("credit_status IN ('approved', 'rejected')",), "按授信申请时间归属，统计已通过或拒绝的授信申请。"),
    ("open_principal", "在贷未偿本金合计", "outstanding_principal", "元", "SUM", "principal_due - paid_principal",
     (), "在快照日按期次累计计划应还本金减实际归还本金，保留合计精度供比率计算。"),
    ("m1_overdue_principal", "M1+ 未偿逾期本金", "m1_plus_principal_rate", "元", "SUM",
     "CASE WHEN overdue_days > 30 THEN principal_due - paid_principal ELSE 0 END", (),
     "在快照日加总逾期超过 30 天的分期未偿本金。"),
    ("m3_overdue_principal", "M3+ 未偿逾期本金", "m3_plus_principal_rate", "元", "SUM",
     "CASE WHEN overdue_days > 90 THEN principal_due - paid_principal ELSE 0 END", (),
     "在快照日加总逾期超过 90 天的分期未偿本金。"),
    ("collection_entry_principal", "入催本金", "collection_recovery_principal_rate", "元", "SUM",
     "entry_principal", (), "按入催日归属，加总案件入催时未偿本金。"),
    ("collection_recovered_principal", "催回本金", "collection_recovery_principal_rate", "元", "SUM",
     "recovered_principal", (), "按案件入催日归属，加总实际催回的本金。"),
    ("redeemed_coupon_subsidy", "核销补贴金额", "coupon_subsidy_rate", "元", "SUM", "actual_subsidy_amt",
     ("coupon_status = 'redeemed'",), "仅加总已核销券的实际补贴金额。"),
    ("funded_principal_weighted_rate", "放款本金乘年化利率合计", "disbursement_weighted_annual_rate", "元", "SUM",
     "disbursed_amount * annual_interest_rate", ("loan_status = 'disbursed'",),
     "在逐笔放款上计算合同放款本金乘合同年化利率并求和。"),
    ("upfront_fee_collected", "放款实收前置费", "disbursement_weighted_annual_rate", "元", "SUM", "upfront_fee",
     ("loan_status = 'disbursed'",), "加总成功放款时实际扣收的前置费用。"),
    ("repayment_charges_collected", "还款实收利息费用及罚息", "principal_repaid", "元", "SUM",
     "paid_interest + paid_fee + paid_penalty", (), "加总快照日已收到的分期实还利息、费用与罚息。"),
    ("settlement_penalty_collected", "提前结清实收违约金", "early_settlement_amount", "元", "SUM",
     "early_settle_penalty", ("settlement_status = 'completed'",), "加总已完成提前结清记录的实收违约金。"),
)
RATIOS = {
    "channel_click_rate": ("ad_clicks", "ad_impressions"),
    "coupon_redemption_rate": ("coupon_redeemed_count", "coupon_granted_count"),
    "credit_approval_rate": ("approved_credit_count", "decided_credit_count"),
    "m1_plus_principal_rate": ("m1_overdue_principal", "open_principal"),
    "m3_plus_principal_rate": ("m3_overdue_principal", "open_principal"),
    "collection_recovery_principal_rate": ("collection_recovered_principal", "collection_entry_principal"),
    "disbursement_weighted_annual_rate": ("funded_principal_weighted_rate", "disbursed_amount"),
    "coupon_subsidy_rate": ("redeemed_coupon_subsidy", "disbursed_amount"),
}
FORMULAS = {
    "registration_acquisition_cost": "ROUND(1.0 * {v2_acquisition_total_cost} / NULLIF({v2_ad_attributed_registrations}, 0), 2)",
    "average_disbursed_ticket": "ROUND(1.0 * {v2_disbursed_amount} / NULLIF({v2_disbursed_count}, 0), 2)",
    "outstanding_principal": "ROUND({v2_open_principal}, 2)",
    "realized_all_in_charge_rate": "1.0 * ({v2_upfront_fee_collected} + {v2_repayment_charges_collected} + "
                                   "{v2_settlement_penalty_collected} - {v2_redeemed_coupon_subsidy}) "
                                   "/ NULLIF({v2_disbursed_amount}, 0)",
}
# 这些口径依赖明细粒度或特定观察窗口，不能直接用全周期标量做分子、分母。
CONTEXTUAL_DEPENDENCIES = {
    "credit_funding_conversion_users": ("approved_credit_count", "disbursed_count"),
    "credit_funding_conversion_applications": ("approved_credit_count", "disbursed_count"),
    "credit_high_risk_at_application": ("credit_applications",),
    "credit_high_risk_current": ("credit_applications",),
    "fpd7_loan_rate": ("disbursed_count",),
    "fpd30_amount_rate": ("disbursed_amount",),
    "m1_plus_loan_rate": ("open_principal", "m1_overdue_principal"),
    "m3_plus_loan_rate": ("open_principal", "m3_overdue_principal"),
    "ever_delinquent_rate": ("disbursed_count",),
    "roll_m0_to_m1": ("disbursed_count", "open_principal"),
    "roll_m1_to_m2": ("disbursed_count", "m1_overdue_principal"),
    "vintage_mob3_m1_principal_rate": ("disbursed_amount", "m1_overdue_principal"),
    "vintage_mob6_m1_principal_rate": ("disbursed_amount", "m1_overdue_principal"),
    "installment_on_time_rate": ("principal_repaid",),
    "early_settlement_loan_rate": ("disbursed_count", "early_settlement_amount"),
    "extension_loan_rate": ("disbursed_count", "extension_amount"),
    "loan_collection_entry_rate": ("disbursed_count", "collection_entry_principal"),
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
    for source, time_fields in (("CreditApplication", ("apply_time",)),
                                ("LoanApplication", ("apply_time", "disbursement_time"))):
        for time_field in time_fields:
            for target in ("UserRiskLevelHist", "UserCityLevelHist"):
                relations.append({"id": f"{source}_{target}_at_{time_field}", "source": source, "target": target,
                                  "label": f"{classes[source]['fields'][time_field]['description']}对应的{classes[target]['name']}",
                                  "cardinality": "N:1", "relation_kind": "scd2_temporal", "fanout_risk": True,
                                  "time_field": time_field, "join_columns": ["user_id"], "valid_interval": EFFECTIVE_INTERVAL,
                                  "fanout_note": "按用户编号和业务日期关联，取生效日含当天、失效日不含当天的唯一版本。"})
    for source, target, grain in (
        ("CreditApplication", "DwsDailyLoanSummary", "授信统计日、动作渠道、产品类别、大区"),
        ("LoanApplication", "DwsDailyLoanSummary", "借款统计日、动作渠道、产品类别、大区"),
        ("LoanApplication", "DwsMonthlyVintageRisk", "放款自然月、MOB、产品类别、风险等级"),
        ("RepaymentPlan", "DwsMonthlyVintageRisk", "所属借款的放款自然月、MOB、产品类别、风险等级"),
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
        ("UserRiskLevelHist", "valid_from", "valid_to", "用户风险拉链"),
        ("UserCityLevelHist", "valid_from", "valid_to", "用户城市拉链"),
        ("ProductConfig", "effective_from", "effective_to", "产品配置"),
        ("PricingTierConfig", "effective_from", "effective_to", "定价配置"),
    ):
        result.append(_property_shape(key, start, "Interval", "lessThan", f"lend:{key}_{end}",
                                      f"{description}的生效日必须早于失效日。"))
    as_of = mappings["business_period"]["as_of"]
    for column, label in (("paid_date", "实际全额归还本金日期"), ("partial_paid_date", "部分还款日期")):
        result.append(_property_shape("RepaymentPlan", column, "AsOf", "maxInclusive", Literal(as_of).n3(),
                                      f"{label}不得晚于快照观测日 {as_of}。"))
    for key, rule in BUSINESS_RULES.items():
        message = Literal(rule["message"], lang="zh").n3()
        result.append(_statement(f"lend:{key}", [
            ("a", "sh:NodeShape"), ("sh:targetClass", f'lend:{rule["class_id"]}'), ("sh:message", message),
            ("sh:sparql", f"[ sh:message {message} ; sh:select {Literal(business_select(rule)).n3()} ]"),
        ]))
    return "".join(result).rstrip() + "\n"


def _atomic(aggregation, source, measure, conditions, sql=None):
    result = {"metric_type": "atomic", "source_table": source, "aggregation": aggregation,
              "measure_expr": measure, "base_where": list(conditions)}
    if sql is not None:
        result["custom_sql"] = sql
    return result


def _seed_sql(sql):
    # 参考库保留原始口径。种子 SQL 为每个既有隐式连接显式指定左、右键。
    for join, left, right, column in (
        ("JOIN user u", "c", "u", "user_id"),
        ("JOIN repayment_plan p", "l", "p", "loan_apply_id"),
        ("JOIN product_config cfg", "l", "cfg", "product_id"),
        ("LEFT JOIN entered e", "l", "e", "loan_apply_id"),
    ):
        sql = sql.replace(f"{join} USING ({column})", f"{join} ON {left}.{column} = {right}.{column}")
    return sql


def build_catalog(conn, schema, reference):
    originals = {metric["metric_id"][3:]: metric for metric in reference["metrics"]}
    domains = list(dict.fromkeys(metric["domain"] for metric in originals.values()))
    catalog = {"version": reference["version"], "business_period": reference["business_period"], "domains": domains,
               "conflict_groups": reference["conflict_groups"], "revision": 1,
               "updated_at": reference["business_period"]["as_of"] + "T00:00:00+00:00", "metrics": []}
    for key, original in originals.items():
        metric = {name: value for name, value in original.items() if name != "reference_sql"}
        metric["aliases"] = [alias for alias in (
            metric["name"].split("（", 1)[0], metric["name"].replace(" ", "")
        ) if alias != metric["name"]]
        source = original["primary_tables"][0]
        if key in REFERENCE_ATOMICS:
            aggregation, measure, conditions = REFERENCE_ATOMICS[key]
            sql = _seed_sql(original["reference_sql"]) if aggregation == "CUSTOM_SQL" else None
            metric.update(_atomic(aggregation, source, measure, conditions, sql))
        else:
            metric["metric_type"] = "composite"
            if key in RATIOS:
                num, den = RATIOS[key]
                metric.update(compose_mode="ratio", numerator_id="v2_" + num, denominator_id="v2_" + den,
                              depends_on=["v2_" + num, "v2_" + den])
            elif key in FORMULAS:
                formula = FORMULAS[key]
                metric.update(compose_mode="formula", formula=formula, depends_on=re.findall(r"\{(\w+)\}", formula))
            else:
                metric.update(compose_mode="custom_sql", custom_sql=_seed_sql(original["reference_sql"]),
                              depends_on=["v2_" + dependency for dependency in CONTEXTUAL_DEPENDENCIES[key]])
        catalog["metrics"].append(metric)

    for key, name, parent, unit, aggregation, measure, conditions, definition in EXTRA_ATOMICS:
        original = originals[parent]
        source, *tables = original["primary_tables"]
        if key == "redeemed_coupon_subsidy":
            tables = []
        owner = {"repayment_charges_collected": "资金财务", "settlement_penalty_collected": "资金财务"}.get(
            key, original["department_owner"]
        )
        domain = "收益与定价" if key in {"repayment_charges_collected", "settlement_penalty_collected"} else original["domain"]
        catalog["metrics"].append({
            "metric_id": "v2_" + key, "name": name, "aliases": [], "domain": domain, "department_owner": owner,
            "conflict_group": None, "unit": unit, "answer_type": "scalar_number", "business_definition": definition,
            "default_time_field": original["default_time_field"], "primary_tables": [source, *tables],
            **_atomic(aggregation, source, measure, conditions),
        })
    counts = Counter(metric["metric_type"] for metric in catalog["metrics"])
    if (len(originals) != 46 or len(domains) != 8 or len(catalog["conflict_groups"]) != 5
            or not all(28 <= counts[kind] <= 35 for kind in ("atomic", "composite"))
            or not 60 <= sum(counts.values()) <= 68):
        raise ValueError(f"种子指标分层、业务域或冲突口径数量异常：{counts}")
    rebuild_metrics(conn, catalog, schema)
    for metric in catalog["metrics"]:
        reference_metric = originals.get(metric["metric_id"][3:])
        if reference_metric:
            expected = conn.execute(reference_metric["reference_sql"]).fetchone()[0]
            current = metric["last_preview_value"]
            if not math.isclose(current, expected, rel_tol=1e-13, abs_tol=1e-13):
                raise ValueError(f"{metric['metric_id']} 实库试算 {current} 与参考值 {expected} 不一致。")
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
        current = read_catalog(METRIC_CATALOG_V2_PATH) if METRIC_CATALOG_V2_PATH.exists() else None
        if current and current["revision"] > 1:
            previous = current["metrics"]
            reference_sql = {metric["metric_id"]: metric["reference_sql"] for metric in reference["metrics"]}
            current["metrics"] = [
                {**metric, "custom_sql": _seed_sql(metric["custom_sql"])}
                if "custom_sql" in metric and metric["custom_sql"] == reference_sql.get(metric["metric_id"])
                else metric
                for metric in previous
            ]
            rebuild_metrics(conn, current, schema)
            if current["metrics"] != previous:
                current["revision"] += 1
                current["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="microseconds")
                write_catalog(METRIC_CATALOG_V2_PATH, current)
                print(f"已重编现有指标目录并更新至修订 {current['revision']}。")
            else:
                print(f"已验证并保留当前指标目录修订 {current['revision']}。")
        else:
            write_catalog(METRIC_CATALOG_V2_PATH, catalog)
    write_asset(ONTOLOGY_V2_PATH, ontology)
    write_asset(MAPPINGS_V2_PATH, json.dumps(mappings, ensure_ascii=False, indent=2) + "\n")
    write_asset(SHAPES_V2_PATH, shapes)
    counts = Counter(metric["metric_type"] for metric in catalog["metrics"])
    print(f"生成并验证 {counts['atomic']} 个原子指标、{counts['composite']} 个复合指标；46 项参考口径一致。")
    print(f"本体覆盖 20 表 368 字段与 30 条物理外键；{report['shacl']['check_count']} 条规则，"
          f"0 违例，{report['latency_ms']} 毫秒。")


if __name__ == "__main__":
    main()
