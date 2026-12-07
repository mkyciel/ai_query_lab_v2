"""生成 v2 本体派生产物，并检查离线重建是否丢失人工维护数据。"""
from __future__ import annotations

from rdflib import BNode, Graph, Literal
from rdflib.collection import Collection
from rdflib.compare import isomorphic
from rdflib.exceptions import ParserError
from rdflib.namespace import OWL, RDF, RDFS, SH

from project_paths import DEFAULT_AS_OF
from validate_ontology_v2 import (
    BUSINESS_RULES, LEND, RDF_TYPES, RR, add_custom_shape, business_select, r2rml_projection,
)

SEED_ASSETS = ("metric_reference_v2.json", "docs/data_dictionary_v2.md")
MAINTAINED_ASSETS = (
    "metric_catalog_v2.json", "obda_mappings_v2.json", "ontology_mappings_v2.json",
    "guardrail_rules.json", "lending_policy_handbook_v2.md",
)
DERIVED_ASSETS = ("lending_v2.ttl", "lending_shapes_v2.ttl", "docs/metric_catalog_v2_export.md")

MAINTAINED_METRIC_FIELDS = (
    "calculation_notes", "aliases", "is_default", "as_of_mode", "joinable_dimensions",
    "disambiguation_terms", "default_aliases", "unless_terms", "spans_entities", "clarify_note",
    "time_semantics", "decomposition", "attribution_dimensions",
)
MAINTAINED_OBDA_CLASS_FIELDS = (
    "name", "description", "domain_id", "default_time_field", "synonyms", "usage_scope",
    "field_relationships", "normalization_rules",
)
MAINTAINED_OBDA_FIELD_FIELDS = (
    "label", "description", "status", "exposed", "sensitive", "replaced_by", "enum", "normalize_enum",
    "time_role", "time_grain", "time_aliases", "clarify_candidate", "clarify_note", "unknown_code",
)
MAINTAINED_OBDA_RELATION_FIELDS = (
    "label", "description", "fanout_note", "temporal_rule", "trigger_terms", "target_terms",
    "anchor_terms", "is_default_anchor",
)


def _graph(**namespaces):
    graph = Graph()
    graph.bind("lend", LEND)
    for prefix, namespace in namespaces.items():
        graph.bind(prefix, namespace)
    return graph


def _add(graph, subject, properties):
    for predicate, value in properties.items():
        if value is not None:
            graph.add((subject, predicate, value))


def _zh(value):
    return Literal(value, lang="zh")


def relation_view(entry: dict) -> dict:
    from_column, to_column = entry.get("from_column"), entry.get("to_column")
    fk = entry.get("foreign_key")
    if fk:
        child, parent = fk["from_column"], fk["to_column"]
        from_column, to_column = (parent, child) if entry["cardinality"] == "1:N" else (child, parent)
    elif entry.get("join_columns"):
        from_column = from_column or entry["join_columns"][0]
        to_column = to_column or entry["join_columns"][0]
    return {**entry, "relation_id": entry["id"], "name": entry["label"],
            "from_class": entry["source"], "to_class": entry["target"],
            "from_column": from_column, "to_column": to_column, "is_physical_fk": bool(fk),
            "description": entry.get("description", entry.get("fanout_note", "")),
            "temporal_rule": entry.get("temporal_rule", entry.get("valid_interval"))}


def render_ontology_turtle(mappings: dict) -> str:
    graph = _graph(owl=OWL, rdfs=RDFS)
    _add(graph, LEND.Ontology, {RDF.type: OWL.Ontology, OWL.versionInfo: Literal(mappings["version"]),
                                RDFS.label: _zh("借贷业务本体 v2")})
    for annotation in ("domainId", "physicalTable", "status", "sensitive", "isSensitive", "replacedBy",
                       "cardinality", "relationKind", "fanoutRisk", "validInterval", "joinGrain",
                       "fromColumn", "toColumn", "temporalRule"):
        graph.add((LEND[annotation], RDF.type, OWL.AnnotationProperty))
    for class_id, entry in mappings["classes"].items():
        _add(graph, LEND[class_id], {RDF.type: OWL.Class, RDFS.label: _zh(entry["name"]),
                                    RDFS.comment: _zh(entry["description"]), LEND.domainId: Literal(entry["domain_id"]),
                                    LEND.physicalTable: Literal(entry["table"])})
        for column, field in entry["fields"].items():
            sensitive = field["status"] == "sensitive"
            replacement = field.get("replaced_by")
            _add(graph, LEND[field["property_id"]], {
                RDF.type: OWL.DatatypeProperty, RDFS.domain: LEND[class_id], RDFS.range: RDF_TYPES[field["type"]],
                RDFS.label: Literal(field.get("label", column)), RDFS.comment: _zh(field["description"]),
                LEND.status: Literal(field["status"]),
                OWL.deprecated: Literal(True) if field["status"] == "deprecated" else None,
                LEND.sensitive: Literal(True) if sensitive else None,
                LEND.isSensitive: Literal(True) if sensitive else None,
                LEND.replacedBy: LEND[f"{class_id}_{replacement}"] if replacement else None,
            })
    for entry in map(relation_view, mappings["relations"]):
        _add(graph, LEND[entry["id"]], {
            RDF.type: OWL.ObjectProperty, RDFS.domain: LEND[entry["source"]], RDFS.range: LEND[entry["target"]],
            RDFS.label: _zh(entry["label"]), RDFS.comment: _zh(entry["description"]),
            LEND.cardinality: Literal(entry["cardinality"]), LEND.relationKind: Literal(entry["relation_kind"]),
            LEND.fanoutRisk: Literal(entry["fanout_risk"]),
            LEND.fromColumn: Literal(entry["from_column"]) if entry["from_column"] else None,
            LEND.toColumn: Literal(entry["to_column"]) if entry["to_column"] else None,
            OWL.inverseOf: LEND[entry["inverse_id"]] if entry.get("inverse_id") else None,
            LEND.validInterval: Literal(entry["valid_interval"]) if "valid_interval" in entry else None,
            LEND.joinGrain: _zh(entry["join_grain"]) if "join_grain" in entry else None,
            LEND.temporalRule: Literal(entry["temporal_rule"]) if entry["temporal_rule"] else None,
        })
        if entry.get("inverse_id") and entry.get("physical_cardinality") in ("1:1", "N:1"):
            graph.add((LEND[entry["id"]], RDF.type, OWL.FunctionalProperty))
    return graph.serialize(format="turtle")


def render_r2rml_turtle(mappings: dict) -> str:
    graph = _graph(rr=RR)
    for class_id, entry in mappings["classes"].items():
        node = LEND[f"{class_id}Map"]
        logical, subject = BNode(), BNode()
        _add(graph, node, {RDF.type: RR.TriplesMap, RR.logicalTable: logical, RR.subjectMap: subject})
        graph.add((logical, RR.sqlQuery, Literal(r2rml_projection(entry))))
        template = str(LEND[class_id]) + "/" + "/".join("{" + key + "}" for key in entry["primary_key"])
        _add(graph, subject, {RR.template: Literal(template), RR["class"]: LEND[class_id]})
        for column, field in entry["fields"].items():
            if field["exposed"]:
                predicate, obj = BNode(), BNode()
                graph.add((node, RR.predicateObjectMap, predicate))
                _add(graph, predicate, {RR.predicate: LEND[field["property_id"]], RR.objectMap: obj})
                _add(graph, obj, {RR.column: Literal(column), RR.datatype: RDF_TYPES[field["type"]]})
    return graph.serialize(format="turtle")


def build_core_shapes_graph(mappings: dict, *, as_of: str | None = None) -> Graph:
    as_of = as_of or mappings.get("business_period", {}).get("as_of") or DEFAULT_AS_OF
    graph = _graph(sh=SH)

    def property_shape(class_id, column, suffix, constraint, value, message):
        node = LEND[f"{class_id}_{column}_{suffix}"]
        _add(graph, node, {RDF.type: SH.PropertyShape, SH.targetClass: LEND[class_id],
                           SH.path: LEND[f"{class_id}_{column}"], constraint: value, SH.message: _zh(message)})

    for class_id, entry in mappings["classes"].items():
        for column, field in entry["fields"].items():
            label = field["description"]
            if not field["exposed"]:
                property_shape(class_id, column, "Private", SH.maxCount, Literal(0), f"{label}是敏感字段，分析映射禁止读取。")
                continue
            if field["primary_key"]:
                property_shape(class_id, column, "Required", SH.minCount, Literal(1), f"{label}为主键组成字段，必须有值。")
            if field["enum"]:
                values = BNode()
                Collection(graph, values, [Literal(int(key) if field["type"] == "INTEGER" else key)
                                           for key in field["enum"]])
                property_shape(class_id, column, "Enum", SH["in"], values, f"{label}应符合字段字典的规范枚举。")
            if field["status"] == "active" and field["unit_or_enum"] == "元":
                property_shape(class_id, column, "NonNegative", SH.minInclusive, Literal(0), f"{label}不能为负数。")
    for class_id, start, end in (
        ("DwdUserRiskLevelHist", "valid_from", "valid_to"), ("DwdUserCityLevelHist", "valid_from", "valid_to"),
        ("DimLoanProduct", "effective_from", "effective_to"), ("DimLoanPricingTier", "effective_from", "effective_to"),
    ):
        property_shape(class_id, start, "Interval", SH.lessThan, LEND[f"{class_id}_{end}"], "生效日期须早于失效日期。")
    for column in ("paid_date", "partial_paid_date"):
        property_shape("DwdRepaySchedule", column, "AsOf", SH.maxInclusive,
                       Literal(as_of), "还款日期不能晚于快照日。")
    for rule_id, rule in BUSINESS_RULES.items():
        sparql = BNode()
        _add(graph, LEND[rule_id], {RDF.type: SH.NodeShape, SH.targetClass: LEND[rule["class_id"]],
                                   SH.message: _zh(rule["message"]), SH.sparql: sparql})
        _add(graph, sparql, {SH.select: Literal(business_select(rule)), SH.message: _zh(rule["message"])})
    return graph


def render_shapes_turtle(
    mappings: dict, *, custom_rules: list[dict] | None = None, as_of: str | None = None,
) -> str:
    graph = build_core_shapes_graph(mappings, as_of=as_of)
    if custom_rules is None:
        custom_rules = mappings.get("custom_rules", [])
    for rule in custom_rules:
        rule_id = rule["rule_id"]
        if (LEND[rule_id], None, None) in graph:
            raise ValueError(f"规则 ID {rule_id} 重复或与系统规则冲突。")
        add_custom_shape(graph, rule)
    return graph.serialize(format="turtle")


def assert_rdf_semantics_equal(turtle_a: str, turtle_b: str, *, label: str = "RDF") -> None:
    try:
        graph_a = Graph().parse(data=turtle_a, format="turtle")
        graph_b = Graph().parse(data=turtle_b, format="turtle")
    except (SyntaxError, ParserError, ValueError) as exc:
        raise ValueError(f"{label}的 Turtle 内容无法解析：{exc}") from exc
    if not isomorphic(graph_a, graph_b):
        raise ValueError(f"{label}的 RDF 语义不一致。")


def _has_content(value):
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (dict, list)):
        return bool(value)
    return value is not None


def _check_value(issues, label, existing, candidate):
    if isinstance(existing, dict) and isinstance(candidate, dict):
        for key, value in existing.items():
            if key not in candidate:
                issues.append(f"{label} 丢失键 {key}。")
            else:
                _check_value(issues, f"{label}.{key}", value, candidate[key])
    elif isinstance(existing, list) and isinstance(candidate, list):
        missing = [item for item in existing if item not in candidate]
        if missing:
            issues.append(f"{label} 丢失条目 {missing!r}。")
    elif isinstance(existing, bool) and candidate is not existing:
        issues.append(f"{label} 原为 {existing}，候选资产丢失了该标注。")
    elif isinstance(existing, (dict, list)) or not isinstance(candidate, type(existing)) or not _has_content(candidate):
        if _has_content(existing):
            issues.append(f"{label} 丢失或被清空。")


def _check_fields(issues, label, fields, existing, candidate):
    for field in fields:
        value = existing.get(field)
        if _has_content(value):
            _check_value(issues, f"{label} 的 {field}", value, candidate.get(field))


def _check_revision(issues, label, existing, candidate):
    original, rebuilt = existing.get("revision", 1), candidate.get("revision", 1)
    if rebuilt < original:
        issues.append(f"{label}修订号（revision）从 {original} 回退到 {rebuilt}。")


def check_catalog_preservation(existing: dict, candidate: dict) -> list[str]:
    issues = []
    _check_revision(issues, "指标库", existing, candidate)
    by_id = {metric["metric_id"]: metric for metric in candidate.get("metrics", [])}
    for metric in existing.get("metrics", []):
        key = metric["metric_id"]
        if key not in by_id:
            issues.append(f"指标 {key} 丢失。")
            continue
        fields = MAINTAINED_METRIC_FIELDS
        if not metric.get("is_default"):
            fields = tuple(field for field in fields if field != "is_default")
        _check_fields(issues, f"指标 {key}", fields, metric, by_id[key])
    return issues


def check_mappings_preservation(existing: dict, candidate: dict) -> list[str]:
    issues = []
    _check_revision(issues, "OBDA 映射", existing, candidate)
    rule_ids = {rule["rule_id"] for rule in candidate.get("custom_rules", [])}
    for rule in existing.get("custom_rules", []):
        if rule["rule_id"] not in rule_ids:
            issues.append(f"自定义规则 {rule['rule_id']} 丢失。")

    relations = {relation["id"]: relation for relation in candidate.get("relations", [])}
    for relation in existing.get("relations", []):
        key = relation["id"]
        rebuilt = relations.get(key)
        if not relation.get("foreign_key") and (
            rebuilt is None or rebuilt.get("relation_kind") != relation.get("relation_kind")
        ):
            issues.append(f"非物理外键关系 {key} 丢失。")
        elif rebuilt is None:
            _check_fields(issues, f"关系 {key}", MAINTAINED_OBDA_RELATION_FIELDS, relation, {})
        else:
            _check_fields(issues, f"关系 {key}", MAINTAINED_OBDA_RELATION_FIELDS, relation, rebuilt)

    classes = candidate.get("classes", {})
    for key, entry in existing.get("classes", {}).items():
        if key not in classes:
            issues.append(f"实体 {key} 丢失。")
            continue
        rebuilt = classes[key]
        _check_fields(issues, f"实体 {key}", MAINTAINED_OBDA_CLASS_FIELDS, entry, rebuilt)
        fields = rebuilt.get("fields", {})
        for column, field in entry.get("fields", {}).items():
            label = f"字段 {key}.{column}"
            if column not in fields:
                issues.append(f"{label} 丢失。")
                continue
            updated = fields[column]
            _check_fields(issues, label, MAINTAINED_OBDA_FIELD_FIELDS, field, updated)
            if field.get("status") in ("deprecated", "sensitive") and updated.get("status") not in (
                field["status"], None, "",
            ):
                issues.append(f"{label} 丢失原有状态（status）{field['status']}。")

    _check_value(issues, "枚举别名（enum_aliases）", existing.get("enum_aliases", {}),
                 candidate.get("enum_aliases", {}))
    return issues


def assert_maintained_assets_preserved(
    *, existing_catalog=None, candidate_catalog=None, existing_mappings=None, candidate_mappings=None,
) -> None:
    issues = []
    if existing_catalog is not None:
        issues.extend(check_catalog_preservation(existing_catalog, candidate_catalog or {}))
    if existing_mappings is not None:
        issues.extend(check_mappings_preservation(existing_mappings, candidate_mappings or {}))
    if issues:
        raise ValueError("人工维护资产校验失败，已拒绝写回：\n- " + "\n- ".join(issues))
