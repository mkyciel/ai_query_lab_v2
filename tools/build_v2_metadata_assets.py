"""从 v2 实库、字段字典和指标参考口径生成并验证平台资产。"""
from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
import sys
from collections import Counter
from contextlib import closing, nullcontext
from copy import deepcopy
from pathlib import Path
from tempfile import mkdtemp

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from baseline_text2sql import open_readonly_db
from metric_governance_v2 import (
    COMMON_FIELDS, export_catalog_markdown, metadata_write_lock, metric_sql_parameters,
    read_catalog, read_physical_schema, rebuild_metrics,
)
from ontology_artifacts_v2 import (
    MAINTAINED_METRIC_FIELDS, MAINTAINED_OBDA_CLASS_FIELDS, MAINTAINED_OBDA_FIELD_FIELDS,
    MAINTAINED_OBDA_RELATION_FIELDS, assert_maintained_assets_preserved, assert_rdf_semantics_equal,
    render_ontology_turtle, render_r2rml_turtle, render_shapes_turtle,
)
from ontology_governance_v2 import _asset_bytes, _ontology_source, _publish, _shapes_source
from project_paths import (
    DB_V2_PATH, DEFAULT_AS_OF, MAPPINGS_V2_PATH, METRIC_CATALOG_V2_PATH, METRIC_EXPORT_V2_PATH, METRIC_REFERENCE_V2_PATH,
    ONTOLOGY_V2_PATH, PROJECT_ROOT, SHAPES_V2_PATH,
)
from validate_ontology_v2 import EFFECTIVE_INTERVAL, read_foreign_keys, validate_ontology_v2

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
    mappings = {"version": "2.0", "business_period": period, "domains": domains, "classes": classes,
                "relations": relations, "enum_aliases": enum_aliases}
    mappings["r2rml_example"] = render_r2rml_turtle(mappings)
    return mappings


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


def build_ontology(mappings):
    return render_ontology_turtle(mappings)


def build_shapes(mappings, *, as_of=DEFAULT_AS_OF):
    return render_shapes_turtle(mappings, as_of=as_of)


def build_catalog(conn, schema, reference):
    metrics = reference["metrics"]
    period = {key: reference["business_period"][key] for key in ("start_date", "end_date")}
    params = metric_sql_parameters(period)
    domains = list(dict.fromkeys(metric["domain"] for metric in metrics))
    catalog = {"version": reference["version"], "business_period": period, "domains": domains,
               "conflict_groups": reference["conflict_groups"], "revision": 1,
               "updated_at": DEFAULT_AS_OF + "T00:00:00+00:00", "metrics": []}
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
        expected = conn.execute(source["reference_sql"], params).fetchone()[0]
        current = metric["last_preview_value"]
        if not math.isclose(current, expected, rel_tol=1e-13, abs_tol=1e-13):
            raise ValueError(f"{metric['metric_id']} 实库试算 {current} 与参考值 {expected} 不一致。")
    return catalog


def _inherit_revision(existing, candidate):
    previous, rebuilt = existing.get("revision", 1), candidate.get("revision", 1)
    candidate["revision"] = max(previous, rebuilt)
    if previous >= rebuilt and "updated_at" in existing:
        candidate["updated_at"] = existing["updated_at"]


def merge_maintained_catalog(existing, candidate, *, include_new_seeds=False):
    merged = deepcopy(candidate)
    by_id = {metric["metric_id"]: deepcopy(metric) for metric in existing["metrics"]}
    if include_new_seeds:
        for metric in merged["metrics"]:
            by_id.setdefault(metric["metric_id"], metric)
    merged["metrics"] = list(by_id.values())
    merged["domains"] = list(dict.fromkeys([*merged["domains"], *existing.get("domains", [])]))
    merged["conflict_groups"].update(deepcopy(existing.get("conflict_groups", {})))
    _inherit_revision(existing, merged)
    return merged


def _inherit_fields(existing, candidate, fields):
    candidate.update({field: deepcopy(existing[field]) for field in fields if field in existing})


def merge_maintained_mappings(existing, candidate):
    merged = deepcopy(candidate)
    for key, entry in existing["classes"].items():
        rebuilt = merged["classes"].get(key)
        if rebuilt is None:
            continue
        _inherit_fields(entry, rebuilt, MAINTAINED_OBDA_CLASS_FIELDS)
        for column, field in entry["fields"].items():
            if column in rebuilt["fields"]:
                _inherit_fields(field, rebuilt["fields"][column], MAINTAINED_OBDA_FIELD_FIELDS)
            merged["enum_aliases"].pop(f"{entry['table']}.{column}", None)
    merged["enum_aliases"].update(deepcopy(existing.get("enum_aliases", {})))
    relations = {entry["id"]: entry for entry in merged["relations"]}
    for entry in existing.get("relations", []):
        key = entry["id"]
        if not entry.get("foreign_key"):
            relations[key] = deepcopy(entry)
        elif key in relations:
            _inherit_fields(entry, relations[key], MAINTAINED_OBDA_RELATION_FIELDS)
    merged["relations"] = list(relations.values())
    rules = {rule["rule_id"]: rule for rule in merged.get("custom_rules", [])}
    rules.update({rule["rule_id"]: deepcopy(rule) for rule in existing.get("custom_rules", [])})
    merged["custom_rules"] = list(rules.values())
    _inherit_revision(existing, merged)
    return merged


def _rebuild_maintained_metrics(conn, catalog, schema):
    # 治理页当前的指标编译器拒绝尚未注册的扩展字段。编译后按原值恢复维护字段。
    maintained = {metric["metric_id"]: {key: metric[key] for key in MAINTAINED_METRIC_FIELDS if key in metric}
                  for metric in catalog["metrics"]}
    for metric in catalog["metrics"]:
        for key in maintained[metric["metric_id"]].keys() - COMMON_FIELDS:
            del metric[key]
    rebuild_metrics(conn, catalog, schema)
    for metric in catalog["metrics"]:
        metric.update(maintained[metric["metric_id"]])


def main(*, out_dir: Path | None = None, write_live: bool = False, from_seed: bool = False, include_new_seeds: bool = False,
         as_of=DEFAULT_AS_OF) -> Path:
    if write_live and out_dir is not None:
        raise ValueError("正式写回（--write-live）与指定输出目录（--out-dir）不能同时使用。")
    live_paths = (METRIC_EXPORT_V2_PATH, ONTOLOGY_V2_PATH, SHAPES_V2_PATH, METRIC_CATALOG_V2_PATH, MAPPINGS_V2_PATH)
    protected = {path.resolve() for path in (*live_paths, METRIC_REFERENCE_V2_PATH)}
    if out_dir is not None:
        out_dir = Path(out_dir).resolve()
        if any((out_dir / path.name).resolve() in protected for path in live_paths):
            raise ValueError("指定输出目录会覆盖正式资产，请另选目录或显式使用 --write-live。")

    snapshots = {}
    existing_catalog = existing_mappings = None
    if write_live or not from_seed:
        source_paths = (METRIC_CATALOG_V2_PATH, MAPPINGS_V2_PATH)
        with (metadata_write_lock() if write_live else nullcontext()):
            snapshots = {path: _asset_bytes(path) for path in (live_paths if write_live else source_paths)}
        existing_catalog, existing_mappings = (
            json.loads(original) if (original := snapshots[path]) is not None else None for path in source_paths
        )
    reference = read_catalog(METRIC_REFERENCE_V2_PATH)
    with closing(open_readonly_db(DB_V2_PATH)) as conn:
        conn.execute("BEGIN")
        schema = read_physical_schema(conn)
        catalog = build_catalog(conn, schema, reference)
        mappings = build_mappings(conn, schema, catalog["business_period"])
        if not from_seed:
            if existing_catalog is not None:
                catalog = merge_maintained_catalog(existing_catalog, catalog, include_new_seeds=include_new_seeds)
                _rebuild_maintained_metrics(conn, catalog, schema)
            if existing_mappings is not None:
                mappings = merge_maintained_mappings(existing_mappings, mappings)
        if write_live or not from_seed:
            assert_maintained_assets_preserved(
                existing_catalog=existing_catalog, candidate_catalog=catalog,
                existing_mappings=existing_mappings, candidate_mappings=mappings,
            )

        mappings["r2rml_example"] = render_r2rml_turtle(mappings)
        ontology, shapes = build_ontology(mappings), build_shapes(mappings, as_of=as_of)
        assert_rdf_semantics_equal(ontology, _ontology_source(mappings), label="OWL 本体")
        assert_rdf_semantics_equal(shapes, _shapes_source(mappings, as_of=as_of), label="SHACL 约束")
        report = validate_ontology_v2(conn, mappings=mappings, ontology_source=ontology, shapes_source=shapes,
                                      as_of=as_of)
        if not report["ok"]:
            failures = "、".join(f"{check['id']}（{check['violation_count']} 条）"
                                for check in report["shacl"]["checks"] if not check["passed"])
            raise ValueError(f"本体实库校验未通过，发现违例：{failures}。")
        if report["latency_ms"] >= 3000:
            raise ValueError(f"本体实库校验超过 3 秒，实际耗时 {report['latency_ms']} 毫秒。")

    contents = (
        export_catalog_markdown(catalog), ontology, shapes,
        json.dumps(catalog, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        json.dumps(mappings, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
    )
    if write_live:
        paths = live_paths
    else:
        out_dir = out_dir or Path(mkdtemp(prefix="v2_metadata_rebuild_"))
        paths = tuple(out_dir / path.name for path in live_paths)
    for parent in {path.parent for path in paths}:
        parent.mkdir(parents=True, exist_ok=True)
    with (metadata_write_lock() if write_live else nullcontext()):
        _publish(zip(paths, contents), expected=snapshots if write_live else None)

    counts = Counter(metric["metric_type"] for metric in catalog["metrics"])
    print(f"生成 {counts['atomic']} 个原子指标、{counts['composite']} 个复合指标。"
          f"已核验 {len(reference['metrics'])} 项种子参考口径。")
    obda, shacl = report["obda"], report["shacl"]
    print(f"本体覆盖 {obda['table_count']} 张表、{obda['field_count']} 个字段、"
          f"{obda['foreign_key_count']} 条物理外键。{shacl['check_count']} 条规则，0 条违例。")
    if write_live:
        print(f"已写回正式资产和派生产物，项目目录为 {PROJECT_ROOT}。")
        return PROJECT_ROOT
    print(f"重建产物已输出至 {out_dir}。")
    return out_dir


class _HelpFormatter(argparse.HelpFormatter):
    def add_usage(self, usage, actions, groups, prefix=None):
        super().add_usage(usage, actions, groups, prefix="用法：")


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "命令行参数无效，请用 --help 查看可用选项。\n")


def _cli():
    parser = _ArgumentParser(
        add_help=False, usage="%(prog)s [--out-dir 路径 | --write-live] [--from-seed | --include-new-seeds]",
        description="重建并校验 v2 元数据资产，默认将产物输出到临时目录。",
        formatter_class=_HelpFormatter,
    )
    options = parser.add_argument_group("选项")
    options.add_argument("-h", "--help", action="help", help="显示帮助并退出。")
    output = options.add_mutually_exclusive_group()
    output.add_argument("--out-dir", type=Path, metavar="路径", help="将重建产物输出到指定目录。")
    output.add_argument("--write-live", action="store_true", help="通过防丢失检查后写回正式资产与派生产物。")
    seed_options = options.add_mutually_exclusive_group()
    seed_options.add_argument("--from-seed", action="store_true", help="仅用种子构建候选资产，跳过正式资产合并。")
    seed_options.add_argument("--include-new-seeds", action="store_true", help="把正式目录中缺少的种子指标并入重建产物。")
    args = parser.parse_args()
    try:
        main(**vars(args))
    except (ValueError, OSError, sqlite3.Error, KeyError, TypeError) as exc:
        parser.exit(1, f"元数据重建失败：{exc}\n")


if __name__ == "__main__":
    _cli()
