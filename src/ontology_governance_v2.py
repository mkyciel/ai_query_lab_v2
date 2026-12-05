"""维护 v2 本体、OBDA 和 SHACL，提交前在只读数仓上校验。"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import sqlite3
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import perf_counter

from rdflib import BNode, Graph, Literal
from rdflib.collection import Collection
from rdflib.exceptions import ParserError
from rdflib.namespace import OWL, RDF, RDFS, SH

from baseline_text2sql import open_readonly_db
from metric_governance_v2 import (
    SENSITIVE_COLUMNS, GovernanceError, NotFoundError, RevisionConflictError,
    read_catalog, read_physical_schema, write_asset,
)
from project_paths import DB_V2_PATH, MAPPINGS_V2_PATH, ONTOLOGY_V2_PATH, SHAPES_V2_PATH
from validate_ontology_v2 import (
    BUSINESS_RULES, CARDINALITIES, FK_FIELDS, LEND, RDF_TYPES, RELATION_KINDS, RR,
    _row_counts, add_custom_shape, build_ontology_graph_v2, business_select,
    r2rml_projection, read_foreign_keys, run_custom_rule, validate_ontology_v2,
)

RELATION_ID = re.compile(r"[a-z][a-zA-Z0-9_]{1,63}", re.ASCII)
RULE_ID = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}", re.ASCII)
RULE_KINDS = {"required", "range", "enum", "sql_assertion"}
_ASSET_LOCK = Lock()
_SOURCES = ("obda_json", "turtle", "shacl_turtle")
_GUIDANCE_FIELDS = ("field_relationships", "normalization_rules")


def _require(condition, message):
    if not condition:
        raise GovernanceError(message)


def _now():
    return datetime.now(timezone.utc).isoformat()


def _text(value, name, *, limit=4000, optional=False):
    _require(isinstance(value, str) and len(value) <= limit and (optional or value.strip()),
             f"{name}须为{'' if optional else '非空'}文本，长度最多 {limit} 字。")
    try:
        value.encode("utf-8")
    except UnicodeError as exc:
        raise GovernanceError(f"{name}包含无效字符。") from exc
    return value.strip()


def _choice(value, choices, label):
    _require(isinstance(value, str) and value in choices, f"{label}无效。")
    return value


def _entry(index, key, label):
    if not isinstance(key, str) or key not in index:
        raise NotFoundError(f"{label}不存在。")
    return index[key]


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


def _relation_view(entry):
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


def _ontology_source(mappings):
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
    for entry in map(_relation_view, mappings["relations"]):
        _add(graph, LEND[entry["id"]], {
            RDF.type: OWL.ObjectProperty, RDFS.domain: LEND[entry["source"]], RDFS.range: LEND[entry["target"]],
            RDFS.label: _zh(entry["label"]), RDFS.comment: _zh(entry["description"]),
            LEND.cardinality: Literal(entry["cardinality"]), LEND.relationKind: Literal(entry["relation_kind"]),
            LEND.fanoutRisk: Literal(entry["fanout_risk"]),
            LEND.fromColumn: Literal(entry["from_column"]) if entry["from_column"] else None,
            LEND.toColumn: Literal(entry["to_column"]) if entry["to_column"] else None,
            OWL.inverseOf: LEND[entry["inverse_id"]] if "inverse_id" in entry else None,
            LEND.validInterval: Literal(entry["valid_interval"]) if "valid_interval" in entry else None,
            LEND.joinGrain: _zh(entry["join_grain"]) if "join_grain" in entry else None,
            LEND.temporalRule: Literal(entry["temporal_rule"]) if entry["temporal_rule"] else None,
        })
    return graph.serialize(format="turtle")


def _r2rml_source(mappings):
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


def _core_shapes(mappings):
    graph = _graph(sh=SH)

    def property_shape(class_id, column, suffix, constraint, value, message):
        node = LEND[f"{class_id}_{column}_{suffix}"]
        _add(graph, node, {RDF.type: SH.PropertyShape, SH.targetClass: LEND[class_id],
                           SH.path: LEND[f"{class_id}_{column}"], constraint: value, SH.message: _zh(message)})

    for class_id, entry in mappings["classes"].items():
        for column, field in entry["fields"].items():
            label = field["description"]
            if field["primary_key"]:
                property_shape(class_id, column, "Required", SH.minCount, Literal(1), f"{label}为主键组成字段，必须有值。")
            if not field["exposed"]:
                property_shape(class_id, column, "Private", SH.maxCount, Literal(0), f"{label}是敏感字段，分析映射禁止读取。")
                continue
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
                       Literal(mappings["business_period"]["as_of"]), "还款日期不能晚于快照日。")
    for rule_id, rule in BUSINESS_RULES.items():
        sparql = BNode()
        _add(graph, LEND[rule_id], {RDF.type: SH.NodeShape, SH.targetClass: LEND[rule["class_id"]],
                                   SH.message: _zh(rule["message"]), SH.sparql: sparql})
        _add(graph, sparql, {SH.select: Literal(business_select(rule)), SH.message: _zh(rule["message"])})
    return graph


def _system_rules(shapes, custom_ids, validation):
    checks = {check["id"]: check for check in validation["shacl"]["checks"]}
    rules = []
    for node in sorted(set(shapes.subjects(RDF.type, SH.PropertyShape)) |
                       set(shapes.subjects(RDF.type, SH.NodeShape))):
        rule_id = str(node).removeprefix(str(LEND))
        if rule_id in custom_ids:
            continue
        target = str(shapes.value(node, SH.targetClass)).removeprefix(str(LEND))
        path = shapes.value(node, SH.path)
        field = str(path).removeprefix(f"{LEND}{target}_") if path else None
        message = str(shapes.value(node, SH.message) or "")
        params = {}
        kind = checks.get(rule_id, {}).get("kind", "system")
        if shapes.value(node, SH.minCount) is not None:
            kind = "required"
        elif (values := shapes.value(node, SH["in"])) is not None:
            kind, params = "enum", {"allowed_values": [value.toPython() for value in shapes.items(values)]}
        elif (minimum := shapes.value(node, SH.minInclusive)) is not None:
            kind, params = "range", {"min_value": minimum.toPython()}
        elif (maximum := shapes.value(node, SH.maxInclusive)) is not None:
            kind, params = "range", {"max_value": maximum.toPython()}
        rules.append({"rule_id": rule_id, "target_class": target, "name": message, "kind": kind,
                      "field": field, "params": params, "message": message, "enabled": True, "editable": False})
    return rules


def _drift(conn, mappings, schema):
    db_columns = {(table, field["name"]) for table, fields in schema.items() for field in fields}
    entries = {entry["table"]: entry for entry in mappings["classes"].values()}
    mapped_columns = {(table, name) for table, entry in entries.items() for name in entry["fields"]}
    db_fks = read_foreign_keys(conn, schema).keys()
    mapped_fks = {tuple(relation["foreign_key"][field] for field in FK_FIELDS)
                  for relation in mappings["relations"] if "foreign_key" in relation}

    def columns(values):
        return [{"table": table, "column": column} for table, column in sorted(values)]

    differences = {
        "missing_tables": sorted(schema.keys() - entries.keys()),
        "extra_tables": sorted(entries.keys() - schema.keys()),
        "missing_columns": columns(db_columns - mapped_columns),
        "extra_columns": columns(mapped_columns - db_columns),
        "missing_fks": [dict(zip(FK_FIELDS, key)) for key in sorted(db_fks - mapped_fks)],
        "extra_fks": [dict(zip(FK_FIELDS, key)) for key in sorted(mapped_fks - db_fks)],
    }
    synced = not any(differences.values())
    return {"ok": True, "synced": synced, "db_table_count": len(schema), "mapped_table_count": len(entries),
            "db_field_count": len(db_columns), "mapped_field_count": len(mapped_columns),
            "db_fk_count": len(db_fks), "mapped_fk_count": len(mapped_fks), **differences,
            "summary": "映射与实库一致。" if synced else
            f"发现表差异 {len(differences['missing_tables']) + len(differences['extra_tables'])} 项、"
            f"字段差异 {len(db_columns ^ mapped_columns)} 项、外键差异 {len(db_fks ^ mapped_fks)} 项。"}


def _publish(assets):
    """先准备全部新旧文件，再逐个原子替换。OBDA 版本最后发布。"""
    with ExitStack() as stack:
        staged = []
        for path, content in assets:
            temporary = Path(stack.enter_context(TemporaryDirectory(prefix=".ontology-", dir=path.parent)))
            backup, candidate = temporary / "previous", temporary / "candidate"
            shutil.copy2(path, backup)
            write_asset(candidate, content)
            candidate.chmod(backup.stat().st_mode & 0o777)
            staged.append((path, backup, candidate))
        published = []
        try:
            for path, backup, candidate in staged:
                os.replace(candidate, path)
                published.append((path, backup))
        except OSError:
            for path, backup in reversed(published):
                os.replace(backup, path)
            raise


class OntologyGovernance:
    def __init__(self, db_path=DB_V2_PATH, mappings_path=MAPPINGS_V2_PATH, ontology_path=ONTOLOGY_V2_PATH,
                 shapes_path=SHAPES_V2_PATH):
        self.db_path = Path(db_path)
        self.paths = dict(zip(_SOURCES, map(Path, (mappings_path, ontology_path, shapes_path))))
        self.guidance_path = self.paths["obda_json"].with_name("ontology_mappings_v2.json")
        self._lock = _ASSET_LOCK
        self._validation_cache = None

    def _mappings(self, source=None):
        path = self.paths["obda_json"]
        mappings = json.loads(path.read_text(encoding="utf-8") if source is None else source)
        mappings.setdefault("revision", 1)
        mappings.setdefault("updated_at", datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat())
        mappings.setdefault("custom_rules", [])
        return mappings

    def read_mappings(self):
        with self._lock:
            mappings = self._mappings()
            self._apply_guidance(mappings)
            return mappings

    def _class_guidance(self):
        try:
            classes = json.loads(self.guidance_path.read_text(encoding="utf-8"))["classes"]
        except FileNotFoundError:
            return {}
        return {key: {field: entry[field] for field in _GUIDANCE_FIELDS if field in entry}
                for key, entry in classes.items()}

    def _apply_guidance(self, mappings):
        # 取数规则和 OBDA 结构独立存放。发布 OBDA 时只序列化其原始映射。
        for class_id, guidance in self._class_guidance().items():
            entry = mappings["classes"].get(class_id)
            if entry is not None:
                entry.update(guidance)

    def discover_schema_drift(self):
        with self._lock, closing(open_readonly_db(self.db_path)) as conn:
            conn.execute("BEGIN")
            return _drift(conn, self._mappings(), read_physical_schema(conn))

    def get_ontology_workspace(self, catalog=None, *, refresh=False):
        with self._lock, closing(open_readonly_db(self.db_path)) as conn:
            conn.execute("BEGIN")
            sources = {key: path.read_text(encoding="utf-8") for key, path in self.paths.items()}
            mappings = self._mappings(sources["obda_json"])
            schema = read_physical_schema(conn)
            drift = _drift(conn, mappings, schema)
            # 源文档比较原文，确保手工编辑后也会重新校验。
            stat = self.db_path.stat()
            try:
                wal_stat = Path(str(self.db_path) + "-wal").stat()
                wal_stamp = (wal_stat.st_mtime_ns, wal_stat.st_size, wal_stat.st_ino)
            except FileNotFoundError:
                wal_stamp = None
            cache_key = ((stat.st_mtime_ns, stat.st_size, stat.st_ino), wal_stamp, sources)
            if refresh or self._validation_cache is None or self._validation_cache[0] != cache_key:
                try:
                    validation = validate_ontology_v2(conn, mappings=mappings, ontology_source=sources["turtle"],
                                                      shapes_source=sources["shacl_turtle"])
                except (ValueError, KeyError, sqlite3.Error, SyntaxError, ParserError) as exc:
                    validation = {"ok": False, "structure_ok": False, "error": f"资产结构校验失败：{exc}",
                                  "validated_at": _now(), "latency_ms": 0, "obda": {},
                                  "row_counts": _row_counts(conn, schema),
                                  "shacl": {"conforms": False, "violation_count": 0, "check_count": 0,
                                            "row_count": 0, "checks": []}}
                self._validation_cache = (cache_key, validation)
            else:
                validation = self._validation_cache[1]
            self._apply_guidance(mappings)
            graph = build_ontology_graph_v2(conn, read_catalog() if catalog is None else catalog,
                                            validation=validation, mappings=mappings)
            for node in graph["nodes"]:
                entry = mappings["classes"][node["id"]]
                for field in _GUIDANCE_FIELDS:
                    if field in entry:
                        node[field] = entry[field]
            graph["edges"] = list(map(_relation_view, graph["edges"]))
            try:
                shapes = _graph().parse(data=sources["shacl_turtle"], format="turtle")
            except (SyntaxError, ParserError):
                shapes = _core_shapes(mappings)
            custom = mappings["custom_rules"]
            rules = _system_rules(shapes, {rule["rule_id"] for rule in custom}, validation)
            return {"ok": True, "revision": mappings["revision"], "updated_at": mappings["updated_at"],
                    "domains": mappings["domains"], "graph": graph, "validation": validation, "drift": drift,
                    "shacl_rules": rules + custom, "sources": sources}

    def _save(self, expected_revision, edit):
        with self._lock, closing(open_readonly_db(self.db_path)) as conn:
            conn.execute("BEGIN")
            mappings = self._mappings()
            _require(type(expected_revision) is int and expected_revision > 0, "请提供正整数 expected_revision。")
            if expected_revision != mappings["revision"]:
                raise RevisionConflictError("本体资产已更新，请刷新版本后重试。")
            changed = edit(mappings, conn)
            try:
                mappings["revision"] += 1
                mappings["updated_at"] = _now()
                mappings["enum_aliases"] = {
                    f"{entry['table']}.{column}": field["enum"] for entry in mappings["classes"].values()
                    for column, field in entry["fields"].items() if field["enum"] and field["exposed"]
                }
                mappings["r2rml_example"] = _r2rml_source(mappings)
                ontology = _ontology_source(mappings)
                shapes = _core_shapes(mappings)
                for rule in mappings["custom_rules"]:
                    _require((LEND[rule["rule_id"]], None, None) not in shapes, "规则 ID 与系统规则冲突。")
                    add_custom_shape(shapes, rule)
                shapes_source = shapes.serialize(format="turtle")
                validation = validate_ontology_v2(conn, mappings=mappings, ontology_source=ontology,
                                                  shapes_source=shapes_source)
                obda = json.dumps(mappings, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
            except (ValueError, KeyError, TypeError, OverflowError, sqlite3.Error, SyntaxError, ParserError) as exc:
                raise GovernanceError(f"本体资产未保存，结构校验失败：{exc}") from exc
            _publish(((self.paths["turtle"], ontology), (self.paths["shacl_turtle"], shapes_source),
                      (self.paths["obda_json"], obda)))
            self._validation_cache = None
            return {"ok": True, "revision": mappings["revision"], "updated_at": mappings["updated_at"],
                    "validation": validation, **changed}

    def update_class(self, class_id, payload, expected_revision):
        def edit(mappings, _conn):
            entry = _entry(mappings["classes"], class_id, "实体")
            for field, label in (("name", "实体名称"), ("description", "实体说明")):
                if field in payload:
                    entry[field] = _text(payload[field], label)
            if "domain_id" in payload:
                domains = {domain["domain_id"] for domain in mappings["domains"]}
                entry["domain_id"] = _choice(payload["domain_id"], domains, "业务域")
            fields = payload.get("fields", {})
            _require(isinstance(fields, dict), "fields 须为以字段名为键的对象。")
            for column, patch in fields.items():
                _choice(column, entry["fields"], "实体字段")
                field = entry["fields"][column]
                _require(isinstance(patch, dict), "字段语义须为对象。")
                for prop, label in (("label", "字段标签"), ("description", "字段说明")):
                    if prop in patch:
                        field[prop] = _text(patch[prop], label)
                if "status" in patch:
                    status = _choice(patch["status"], {"active", "deprecated", "sensitive"}, "字段状态")
                    _require(column.lower() not in SENSITIVE_COLUMNS or status == "sensitive",
                             f"核心敏感字段 {column} 禁止取消敏感保护。")
                    _require(status != "sensitive" or not field["primary_key"],
                             f"主键 {column} 用于 R2RML 实体标识，无法设为敏感字段。")
                    field.update(status=status, exposed=status != "sensitive", sensitive=status == "sensitive")
                if "replaced_by" in patch:
                    replacement = patch["replaced_by"]
                    _require(replacement is None or isinstance(replacement, str) and (
                        not replacement or replacement != column and replacement in entry["fields"]),
                        "替代字段须为空或指向同一实体中的其他字段。")
                    field["replaced_by"] = replacement or None
                if "enum" in patch:
                    self._update_enum(field, patch["enum"])
            return {"class": {**entry, **self._class_guidance().get(class_id, {})}}
        return self._save(expected_revision, edit)

    @staticmethod
    def _update_enum(field, options):
        _require(isinstance(options, dict), "字段枚举须为编码到别名列表的对象。")
        for code, aliases in options.items():
            _text(code, "枚举编码")
            _require(isinstance(aliases, list), "枚举别名须为文本列表。")
            for alias in aliases:
                _text(alias, "枚举别名")
            if field["type"] == "INTEGER":
                _require(re.fullmatch(r"-?(?:0|[1-9][0-9]{0,18})", code) and -(2**63) <= int(code) < 2**63,
                         "整数字段的枚举编码须为有效整数。")
        field["enum"] = options
        if not options:
            field["normalize_enum"] = False

    def _relation(self, mappings, payload, existing=None):
        original = _relation_view(existing) if existing else {}
        data = {**original, **payload}
        relation_id = data.get("relation_id")
        if not existing or relation_id != existing["id"]:
            _require(isinstance(relation_id, str) and RELATION_ID.fullmatch(relation_id), "关系 ID 格式无效。")
        if any(item is not existing and item["id"] == relation_id for item in mappings["relations"]):
            raise RevisionConflictError("关系 ID 已存在。")
        classes = mappings["classes"]
        _require(relation_id not in classes and all(
            relation_id != field["property_id"] for entry in classes.values() for field in entry["fields"].values()),
            "关系 ID 与现有 OWL 类或属性冲突。")
        source = _choice(data.get("from_class"), classes, "起点实体")
        target = _choice(data.get("to_class"), classes, "终点实体")
        columns = {}
        for key, class_id in (("from_column", source), ("to_column", target)):
            if data.get(key) is not None or not existing or original[key] is not None:
                columns[key] = _choice(data.get(key), classes[class_id]["fields"], "关系端点字段")
        cardinality = _choice(data.get("cardinality"), CARDINALITIES, "关系基数")
        kind = _choice(data.get("relation_kind"), RELATION_KINDS, "关系类型")
        fanout = data.get("fanout_risk")
        _require(type(fanout) is bool, "fanout_risk 须为布尔值。")
        if existing and original["is_physical_fk"] and any(data.get(key) != original[key] for key in (
            "relation_id", "from_class", "to_class", "from_column", "to_column", "cardinality",
            "relation_kind", "fanout_risk", "temporal_rule",
        )):
            raise RevisionConflictError("物理外键关系受数据库约束保护，仅可编辑业务释义。")
        name = _text(data.get("name"), "关系名称")
        description = _text(data.get("description"), "关系说明")
        temporal = data.get("temporal_rule")
        if temporal is not None:
            temporal = _text(temporal, "时态规则", optional=True) or None
        return {**(existing or {}), "id": relation_id, "source": source, "target": target, "label": name,
                "cardinality": cardinality, "relation_kind": kind, "fanout_risk": fanout,
                "description": description, "fanout_note": description, "temporal_rule": temporal,
                "is_physical_fk": original.get("is_physical_fk", False), **columns}

    def create_relation(self, payload, expected_revision):
        def edit(mappings, _conn):
            relation = self._relation(mappings, payload)
            mappings["relations"].append(relation)
            return {"relation": _relation_view(relation)}
        return self._save(expected_revision, edit)

    def update_relation(self, relation_id, payload, expected_revision):
        def edit(mappings, _conn):
            relations = mappings["relations"]
            current = _entry({item["id"]: item for item in relations}, relation_id, "关系")
            relation = self._relation(mappings, payload, current)
            relations[relations.index(current)] = relation
            return {"relation": _relation_view(relation)}
        return self._save(expected_revision, edit)

    def delete_relation(self, relation_id, expected_revision):
        def edit(mappings, _conn):
            relations = mappings["relations"]
            current = _entry({item["id"]: item for item in relations}, relation_id, "关系")
            if _relation_view(current)["is_physical_fk"]:
                raise RevisionConflictError("物理外键关系受数据库约束保护，不可删除，仅可编辑业务释义。")
            relations.remove(current)
            return {"relation_id": relation_id}
        return self._save(expected_revision, edit)

    def _rule(self, mappings, payload, existing=None):
        data = {**(existing or {}), **payload}
        rule_id = data.get("rule_id")
        _require(isinstance(rule_id, str) and RULE_ID.fullmatch(rule_id), "规则 ID 格式无效。")
        classes = mappings["classes"]
        target = _choice(data.get("target_class"), classes, "规则目标实体")
        kind = _choice(data.get("kind"), RULE_KINDS, "规则类型")
        name = _text(data.get("name"), "规则名称")
        message = _text(data.get("message"), "规则说明")
        enabled = data.get("enabled", True)
        _require(type(enabled) is bool, "enabled 须为布尔值。")
        params = payload.get("params", data.get("params", {}))
        _require(isinstance(params, dict), "规则 params 须为对象。")
        field = None
        if kind == "sql_assertion":
            normalized = {"sql": _text(params.get("sql"), "规则 SQL", limit=8192)}
        else:
            fields = classes[target]["fields"]
            field = _choice(data.get("field"), fields, "规则字段")
            _require(fields[field]["exposed"], "SHACL 规则禁止读取敏感字段。")
            normalized = self._rule_params(kind, params, fields[field])
        return {"rule_id": rule_id, "target_class": target, "name": name, "kind": kind,
                "field": field, "params": normalized, "message": message, "enabled": enabled, "editable": True}

    @staticmethod
    def _rule_params(kind, params, field):
        if kind == "required":
            return {}
        if kind == "range":
            _require(field["type"] in ("INTEGER", "REAL"), "范围规则仅支持数值字段。")
            bounds = {key: params[key] for key in ("min_value", "max_value") if params.get(key) is not None}
            _require(bounds and all((type(value) is int and -(2**63) <= value < 2**63)
                                    or (type(value) is float and math.isfinite(value)) for value in bounds.values()),
                     "范围规则须提供有效的数值上下界之一。")
            _require(bounds.get("min_value", -math.inf) <= bounds.get("max_value", math.inf), "范围下界不能大于上界。")
            return bounds
        values = params.get("allowed_values")
        _require(isinstance(values, list) and 0 < len(values) <= 500, "枚举规则须提供 1–500 个允许值。")
        allowed = []
        field_type = field["type"]
        for value in values:
            valid = (field_type == "TEXT" and isinstance(value, str)
                     or field_type == "INTEGER" and type(value) is int and -(2**63) <= value < 2**63
                     or field_type == "REAL" and ((type(value) is float and math.isfinite(value))
                                                  or type(value) is int and -(2**63) <= value < 2**63))
            _require(valid, "枚举允许值须与目标字段的数据类型一致。")
            if field_type == "REAL":
                value = float(value)
            if value not in allowed:
                allowed.append(value)
        return {"allowed_values": allowed}

    def preview_rule(self, payload):
        started = perf_counter()
        with self._lock, closing(open_readonly_db(self.db_path)) as conn:
            conn.execute("BEGIN")
            mappings = self._mappings()
            rule = self._rule(mappings, payload)
            table = mappings["classes"][rule["target_class"]]["table"]
            violations, samples = run_custom_rule(conn, rule, mappings)
            graph = _graph(sh=SH)
            add_custom_shape(graph, rule)
            return {"ok": True, "rule": rule, "row_count": _row_counts(conn, (table,))[table],
                    "violation_count": violations, "sample_violations": samples,
                    "shacl_turtle_snippet": graph.serialize(format="turtle"),
                    "latency_ms": round((perf_counter() - started) * 1000, 3)}

    def _edit_rule(self, operation, rule_id, payload, expected_revision):
        def edit(mappings, conn):
            rules = mappings["custom_rules"]
            by_id = {rule["rule_id"]: rule for rule in rules}
            core = _core_shapes(mappings)
            if rule_id is not None and (LEND[rule_id], None, None) in core:
                raise RevisionConflictError("系统核心规则不可编辑、停用或删除。")
            current = _entry(by_id, rule_id, "规则") if rule_id is not None else None
            if operation == "delete":
                rules.remove(current)
                return {"rule_id": rule_id}
            rule = self._rule(mappings, payload, current)
            new_id = rule["rule_id"]
            if (LEND[new_id], None, None) in core or new_id in by_id and by_id[new_id] is not current:
                raise RevisionConflictError("规则 ID 已存在。")
            # 禁用规则同样拒绝无效或越权 SQL。
            if not rule["enabled"]:
                run_custom_rule(conn, rule, mappings, samples=False)
            if current is None:
                rules.append(rule)
            else:
                rules[rules.index(current)] = rule
            return {"rule": rule}
        return self._save(expected_revision, edit)

    def create_rule(self, payload, expected_revision):
        return self._edit_rule("create", None, payload, expected_revision)

    def update_rule(self, rule_id, payload, expected_revision):
        return self._edit_rule("update", rule_id, payload, expected_revision)

    def delete_rule(self, rule_id, expected_revision):
        return self._edit_rule("delete", rule_id, {}, expected_revision)
