"""验证 OWL 本体、SQLite 映射和本项目使用的 SHACL 约束。"""
from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from itertools import combinations

from rdflib import Graph, Literal, Namespace
from rdflib.namespace import OWL, RDF, RDFS, SH, XSD
from rdflib.exceptions import ParserError
from pyparsing import ParseBaseException

from project_paths import DB_PATH, ONTOLOGY_DIR


ONTOLOGY_PATH = ONTOLOGY_DIR / "lending.ttl"
MAPPINGS_PATH = ONTOLOGY_DIR / "obda_mappings.json"
SHAPES_PATH = ONTOLOGY_DIR / "lending_shapes.ttl"
LEND = Namespace("https://example.org/ai-query-lab/lending#")


def read_ontology() -> tuple[Graph, dict, str]:
    source = ONTOLOGY_PATH.read_text(encoding="utf-8")
    graph = Graph().parse(data=source, format="turtle")
    mappings = json.loads(MAPPINGS_PATH.read_text(encoding="utf-8"))
    return graph, mappings, source


def local_name(term, namespace=LEND) -> str:
    name = str(term)
    if not name.startswith(str(namespace)) or len(name) == len(namespace):
        raise ValueError("资产包含无法映射的 IRI")
    return name[len(namespace):]


def identifier(name: str) -> str:
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name):
        raise ValueError("资产或查询计划包含非法标识符")
    return f'"{name}"'


def _property_domains(graph, prop):
    domains = set()
    for domain in graph.objects(prop, RDFS.domain):
        members = graph.value(domain, OWL.unionOf)
        domains.update(graph.items(members) if members else [domain])
    return domains


def _check_ontology(graph, mappings):
    classes = set(graph.subjects(RDF.type, OWL.Class)) & {LEND[name] for name in mappings["classes"]}
    declared = {node for node in graph.subjects(RDF.type, OWL.Class) if str(node).startswith(str(LEND))}
    if len(classes) != 4 or declared != classes or mappings["namespace"] != str(LEND):
        raise ValueError("OWL 本体与 OBDA 的业务类不一致")
    for left, right in combinations(sorted(classes), 2):
        if (left, OWL.disjointWith, right) not in graph and (right, OWL.disjointWith, left) not in graph:
            raise ValueError("四个业务类必须两两互斥")
    for left, right in graph.subject_objects(OWL.disjointWith):
        if left == right or right in graph.transitive_objects(left, RDFS.subClassOf) or left in graph.transitive_objects(right, RDFS.subClassOf):
            raise ValueError(f"本体存在同时为互斥和子类的关系（{left} / {right}）")

    object_properties = set(graph.subjects(RDF.type, OWL.ObjectProperty))
    if object_properties != {LEND[name] for name in mappings["relationships"]}:
        raise ValueError("OWL 对象属性与 OBDA 关系列表不一致")
    for name, relation in mappings["relationships"].items():
        prop = LEND[name]
        cardinality = relation["cardinality"]
        inverse = mappings["relationships"][relation["inverse"]]
        if (
            cardinality not in {"1:N", "N:1"}
            or graph.value(prop, RDFS.domain) != LEND[relation["from_class"]]
            or graph.value(prop, RDFS.range) != LEND[relation["to_class"]]
            or graph.value(prop, OWL.inverseOf) != LEND[relation["inverse"]]
            or str(graph.value(prop, LEND.cardinality)) != cardinality
            or inverse["inverse"] != name
            or inverse["cardinality"] != cardinality[::-1]
            or any(inverse[f"{other}_{key}"] != relation[f"{side}_{key}"]
                   for side, other in (("from", "to"), ("to", "from")) for key in ("class", "column"))
        ):
            raise ValueError(f"{name} 的域、值域、逆关系或基数不一致")

    data_properties = set(graph.subjects(RDF.type, OWL.DatatypeProperty))
    mapped = Counter()
    for owner, mapping in mappings["classes"].items():
        for name, attr in mapping["attributes"].items():
            prop = LEND[name]
            if prop not in data_properties or LEND[owner] not in _property_domains(graph, prop):
                raise ValueError(f"{owner}.{name} 缺少对应的数据属性声明")
            if graph.value(prop, RDFS.range) not in {XSD.string, XSD.date, XSD.dateTime, XSD.decimal, XSD.integer}:
                raise ValueError(f"{owner}.{name} 的值类型不受支持")
            if attr["column"] == "phone_masked" and graph.value(prop, LEND.isSensitive) != Literal(True):
                raise ValueError("手机号属性必须标记为敏感")
            if "enum" in attr and not mappings["enum_aliases"].get(attr["enum"]):
                raise ValueError(f"{owner}.{name} 缺少枚举值")
            mapped[prop] += 1
    if set(mapped) != data_properties or any(mapped[prop] != len(_property_domains(graph, prop)) for prop in mapped):
        raise ValueError("OWL 数据属性及其定义域必须全部映射")

    r2rml = Graph().parse(data=mappings["r2rml_example"], format="turtle")
    return len(r2rml)


def _check_mappings(conn, mappings):
    classes = mappings["classes"]
    physical_fks, mapped_fks = set(), set()
    for owner, mapping in classes.items():
        table = mapping["table"]
        table_sql = identifier(table)
        ddl = {row[1]: row[5] for row in conn.execute(f"PRAGMA table_info({table_sql})")}
        if not ddl or [column for column, pk in ddl.items() if pk] != [mapping["primary_key"]]:
            raise ValueError(f"{owner} 的 SQLite 表或主键不一致")
        columns = [attr["column"] for attr in mapping["attributes"].values()]
        if len(columns) != len(ddl) or set(columns) != set(ddl):
            raise ValueError(f"{table} 的属性列映射不完整或包含未知列")
        physical_fks.update((table, row[3], row[2], row[4])
                            for row in conn.execute(f"PRAGMA foreign_key_list({table_sql})"))
    for relation in mappings["relationships"].values():
        if relation["cardinality"] == "N:1":
            parent = classes[relation["to_class"]]
            if relation["to_column"] != parent["primary_key"]:
                raise ValueError("N:1 关系必须指向被引用表的主键")
            mapped_fks.add((classes[relation["from_class"]]["table"], relation["from_column"],
                            parent["table"], relation["to_column"]))
    if mapped_fks != physical_fks:
        raise ValueError("OBDA 关系与 SQLite 外键不一致")
    orphan = conn.execute("PRAGMA foreign_key_check").fetchone()
    if orphan:
        raise ValueError(f"SQLite 表 {orphan[0]} 存在孤立外键")
    return {
        "table_count": len(classes),
        "column_count": sum(len(mapping["attributes"]) for mapping in classes.values()),
        "foreign_key_count": len(physical_fks),
    }


_PROPERTY_CONSTRAINTS = {
    SH.minCount: lambda values, limit: len(values) >= int(limit),
    SH.maxCount: lambda values, limit: len(values) <= int(limit),
    SH.minLength: lambda values, limit: all(len(str(value)) >= int(limit) for value in values),
    SH.datatype: lambda values, datatype: all(value.datatype == datatype and not value.ill_typed for value in values),
    SH.minExclusive: lambda values, limit: all(value.toPython() > limit.toPython() for value in values),
    SH.minInclusive: lambda values, limit: all(value.toPython() >= limit.toPython() for value in values),
    SH.maxInclusive: lambda values, limit: all(value.toPython() <= limit.toPython() for value in values),
    SH["in"]: lambda values, options: all(value in options for value in values),
    SH.hasValue: lambda values, expected: expected in values,
}


def _compile_core_shape(graph, shape, paths: set, *, skip_properties=False):
    """编译本项目使用的 SHACL Core 子集。新增约束需有对应执行器。"""
    checks = []
    path = graph.value(shape, SH.path)
    if path is not None:
        paths.add(path)
    for predicate, operand in graph.predicate_objects(shape):
        if predicate in (RDF.type, SH.path, SH.targetClass, SH.message, SH.sparql):
            continue
        if predicate == SH["or"]:
            alternatives = [_compile_core_shape(graph, item, paths) for item in graph.items(operand)]
            checks.append(lambda row, alternatives=alternatives: any(check(row) for check in alternatives))
        elif predicate == SH["not"]:
            check = _compile_core_shape(graph, operand, paths)
            checks.append(lambda row, check=check: not check(row))
        elif predicate == SH.property:
            if not skip_properties:
                checks.append(_compile_core_shape(graph, operand, paths))
        elif path is not None and predicate in _PROPERTY_CONSTRAINTS:
            check = _PROPERTY_CONSTRAINTS[predicate]
            expected = frozenset(graph.items(operand)) if predicate == SH["in"] else operand

            def check_property(row, check=check, expected=expected):
                try:
                    return check(row.get(path, ()), expected)
                except (TypeError, ValueError):
                    return False

            checks.append(check_property)
        else:
            raise ValueError(f"本地 SHACL 执行器暂不支持 {predicate}")
    return lambda row: all(check(row) for check in checks)


def _rdf_value(value, datatype):
    if value is None:
        return None
    # SHACL sh:in 对字符串枚举使用简单字面量，SQLite 日期时间用空格分隔时转换成 XSD 表记。
    if datatype == XSD.dateTime:
        value = value.replace(" ", "T")
    return Literal(value, datatype=None if datatype == XSD.string else datatype)


def _validate_shacl(conn, ontology, mappings, shapes):
    results = []
    row_count = 0
    node_shapes = [(shape, shapes.value(shape, SH.targetClass))
                   for shape in sorted(shapes.subjects(RDF.type, SH.NodeShape))]
    if Counter(target for _, target in node_shapes) != Counter(LEND[owner] for owner in mappings["classes"]):
        raise ValueError("每个业务类必须有一个 SHACL 目标形状")
    for shape, target in node_shapes:
        owner = local_name(target)
        mapping = mappings["classes"][owner]
        paths = set()
        core_shapes = list(shapes.objects(shape, SH.property))
        sparql_shapes = list(shapes.objects(shape, SH.sparql))
        core = [(rule, _compile_core_shape(shapes, rule, paths)) for rule in core_shapes]
        node_check = _compile_core_shape(shapes, shape, paths, skip_properties=True)
        if shapes.value(shape, SH["or"]) is not None:
            core_shapes.append(shape)
            core.append((shape, node_check))
        projections = {
            rule: list(shapes.items(shapes.value(rule, LEND.rowLocalPaths))) for rule in sparql_shapes
        }
        if any(not projection for projection in projections.values()):
            raise ValueError("本地 SHACL-SPARQL 需要声明逐行校验用到的属性")
        for projection in projections.values():
            paths.update(projection)
        paths = sorted(paths)
        columns = [mapping["attributes"][local_name(path)]["column"] for path in paths]
        if any(column == "phone_masked" or ontology.value(path, LEND.isSensitive) == Literal(True)
               for column, path in zip(columns, paths)):
            raise ValueError("SHACL 实库检查不可读取敏感属性")
        datatypes = [ontology.value(path, RDFS.range) for path in paths]
        for name, attr in mapping["attributes"].items():
            if "enum" not in attr:
                continue
            path = LEND[name]
            dtype = ontology.value(path, RDFS.range)
            expected = {_rdf_value(int(code) if dtype == XSD.integer else code, dtype)
                        for code in mappings["enum_aliases"][attr["enum"]]}
            if not any(shapes.value(rule, SH.path) == path and
                       set(shapes.items(shapes.value(rule, SH["in"]))) == expected for rule in core_shapes):
                raise ValueError(f"{owner}.{name} 的 SHACL 枚举与查询映射不一致")
        group_counts = {rule: Counter() for rule in sparql_shapes}
        counts = Counter()
        sql = f"SELECT {', '.join(map(identifier, columns))} FROM {identifier(mapping['table'])}"
        for values in conn.execute(sql):
            row_count += 1
            terms = {path: (term,) for path, value, dtype in zip(paths, values, datatypes)
                     if (term := _rdf_value(value, dtype)) is not None}
            for rule, check in core:
                if not check(terms):
                    counts[rule] += 1
            for rule, projection in projections.items():
                group_counts[rule][tuple(terms.get(path, ()) for path in projection)] += 1

        for rule, groups in group_counts.items():
            # 这些 SHACL-SPARQL 查询仅查看当前焦点节点的属性。相同取值只执行一次，再按记录数计入结果。
            data = Graph()
            occurrences = {}
            for index, (values, count) in enumerate(groups.items()):
                node = LEND[f"validationRow{index}"]
                data.add((node, RDF.type, target))
                occurrences[node] = count
                for path, terms in zip(projections[rule], values):
                    for term in terms:
                        data.add((node, path, term))
            query = str(shapes.value(rule, SH.select))
            focus_nodes = {row["this"] for row in data.query(query)}
            counts[rule] = sum(occurrences[node] for node in focus_nodes)
        for rule in sorted([*core_shapes, *sparql_shapes]):
            results.append({"id": local_name(rule), "class": owner,
                            "message": str(shapes.value(rule, SH.message)),
                            "violation_count": counts[rule]})
    violations = sum(rule["violation_count"] for rule in results)
    return {"conforms": bool(results) and violations == 0, "violation_count": violations,
            "check_count": len(results), "row_count": row_count, "checks": results}


def validate_all(conn=None, *, assets=None, shapes_source: str | None = None) -> dict:
    """返回结构化校验结果。CLI 自行打开只读库，API 可复用已有只读连接。"""
    result = {"ok": False, "errors": []}
    try:
        ontology, mappings, _ = read_ontology() if assets is None else assets
        if shapes_source is None:
            shapes_source = SHAPES_PATH.read_text(encoding="utf-8")
        shapes = Graph().parse(data=shapes_source, format="turtle")
        result.update(ontology_triple_count=len(ontology), shapes_triple_count=len(shapes))
        result["r2rml_triple_count"] = _check_ontology(ontology, mappings)
        if conn is None:
            with closing(sqlite3.connect(DB_PATH.as_uri() + "?mode=ro", uri=True)) as database:
                result["obda"] = _check_mappings(database, mappings)
                result["shacl"] = _validate_shacl(database, ontology, mappings, shapes)
        else:
            result["obda"] = _check_mappings(conn, mappings)
            result["shacl"] = _validate_shacl(conn, ontology, mappings, shapes)
        result["ok"] = result["shacl"]["conforms"]
    except (OSError, ValueError, LookupError, TypeError, SyntaxError, sqlite3.Error, ParserError, ParseBaseException) as exc:
        result["errors"].append(f"{type(exc).__name__}: {exc}")
    return result


if __name__ == "__main__":
    report = validate_all()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    raise SystemExit(0 if report["ok"] else 1)
