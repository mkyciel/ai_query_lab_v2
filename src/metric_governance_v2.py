"""v2 指标目录、依赖关系与只读实库试算。"""
from __future__ import annotations

import fcntl
import json
import math
import os
import re
import sqlite3
import tempfile
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from threading import Lock
from time import perf_counter

from baseline_text2sql import open_readonly_db
from project_paths import DB_V2_PATH, DEFAULT_AS_OF, METRIC_CATALOG_V2_PATH, METRIC_EXPORT_V2_PATH, PLATFORM_DATA_DIR
from security_policy_v2 import effective_sensitive_columns, is_sensitive_column

METRIC_ID = re.compile(r"[a-z][a-z0-9_]{1,63}", re.ASCII)
AGGREGATIONS = {"COUNT", "COUNT_DISTINCT", "SUM", "AVG", "CUSTOM_SQL"}
COMPOSE_MODES = {"ratio", "formula", "custom_sql"}
COMPUTED_FIELDS = {"compiled_sql", "last_preview_value", "sql_tables", "upstream_ids",
                   "downstream_ids", "root_tables", "formatted_value"}
COMMON_FIELDS = {"metric_id", "name", "aliases", "metric_type", "domain", "department_owner",
                 "conflict_group", "unit", "answer_type", "business_definition", "calculation_notes",
                 "default_time_field", "primary_tables", "is_default", "as_of_mode", "spans_entities", "clarify_note"}
ATOMIC_FIELDS = {"source_table", "aggregation", "measure_expr", "base_where", "custom_sql"}
COMPOSITE_FIELDS = {"compose_mode", "numerator_id", "denominator_id", "formula", "depends_on", "custom_sql"}
SQL_QUOTE_OR_COMMENT = re.compile(r"""'(?:''|[^'])*'|"(?:["]["]|[^"])*"|`(?:``|[^`])*`|\[[^\]]*\]|--[^\r\n]*|/\*[\s\S]*?(?:\*/|$)""")
SQL_CLAUSE = re.compile(
    r"\b(?:SELECT|WITH|FROM|WHERE|GROUP|HAVING|ORDER|LIMIT|OFFSET|UNION|INTERSECT|EXCEPT|JOIN|"
    r"INSERT|REPLACE|UPDATE|DELETE|CREATE|DROP|ALTER|ATTACH|DETACH|PRAGMA|RETURNING|WINDOW)\b", re.I,
)
FORMULA_TOKEN = re.compile(
    r"\{([a-z][a-z0-9_]{1,63})\}|(?:\d+(?:\.\d*)?|\.\d+)|"
    r"(?:NULLIF|COALESCE|ROUND|ABS)\b|[+*/(),-]|[ \t\r\n]+", re.ASCII,
)
SQL_ACTIONS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
SQL_FUNCTIONS = frozenset("""
    abs avg ceil ceiling char coalesce concat concat_ws count cume_dist date datetime dense_rank
    floor format glob group_concat hex ifnull iif instr json json_array json_array_length json_extract
    json_object json_type julianday lag last_value lead length like likelihood likely lower ltrim max min
    mod nth_value ntile nullif percent_rank printf rank replace round row_number rtrim sign strftime
    substr substring sum time total trim typeof unicode unixepoch unlikely upper first_value
""".split())
SQL_TIMEOUT_SECONDS = 12


class GovernanceError(ValueError):
    status = 400


class NotFoundError(GovernanceError):
    status = 404


class DuplicateMetricError(GovernanceError):
    status = 409


class RevisionConflictError(GovernanceError):
    status = 409


class DependencyError(GovernanceError):
    status = 409

    def __init__(self, metric_id, blocked_by):
        super().__init__(f"指标 {metric_id} 仍被其他指标引用，无法删除。")
        self.blocked_by = blocked_by


def read_catalog(path: Path = METRIC_CATALOG_V2_PATH) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def read_business_period() -> dict[str, str]:
    period = read_catalog()["business_period"]
    start, end = period["start_date"], period["end_date"]
    return {"start_date": start, "end_date": end, "start": start[:7], "end": end[:7]}


def metric_sql_parameters(period=None, *, as_of=None):
    period = read_business_period() if period is None else period
    return {"as_of": as_of or DEFAULT_AS_OF, "period_start": period["start_date"], "period_end": period["end_date"]}


def read_physical_schema(conn: sqlite3.Connection) -> dict[str, list[dict]]:
    sensitive = effective_sensitive_columns()
    tables = conn.execute(
        "SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT GLOB 'sqlite_*' ORDER BY name"
    )
    return {
        name: [
            {"name": col, "type": kind, "nullable": not (required or pk),
             "primary_key": bool(pk), "primary_key_order": pk, "default": default,
             "sensitive": is_sensitive_column(name, col, sensitive=sensitive)}
            for _, col, kind, required, default, pk in conn.execute(
                "SELECT * FROM pragma_table_info(?)", (name,)
            )
        ]
        for (name,) in tables
    }


def describe_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def allowed_sql_read(table, column, database, tables, *, sensitive=None):
    return ((table or "").lower() in tables and database in (None, "main")
            and not is_sensitive_column(table, column, sensitive=sensitive))


def execute_scalar(conn: sqlite3.Connection, sql: str, tables, *,
                   as_of=None, period=None) -> tuple[int | float, list[str]]:
    """校验单条 SQL 并返回严格数值标量及 SQLite 实际读取的表。"""
    if not re.match(r"^(?:SELECT|WITH)\b", sql, re.I):
        raise GovernanceError("SQL 必须以 SELECT 或 WITH 开始。")
    tokens = SQL_QUOTE_OR_COMMENT.sub(" ", sql)
    if re.search(r"\b(?:USING\s*\(|NATURAL(?:\s+(?:LEFT|RIGHT|FULL|OUTER|INNER|CROSS))*\s+JOIN\b)", tokens, re.I):
        raise GovernanceError("SQL 必须使用显式连接条件 ON t1.col = t2.col，禁止隐式 USING 或 NATURAL JOIN。")
    denied = None
    timed_out = False
    read_tables = set()
    sensitive = effective_sensitive_columns()
    params = metric_sql_parameters(period, as_of=as_of)
    deadline = perf_counter() + SQL_TIMEOUT_SECONDS

    def authorize(action, arg1, arg2, database, _source):
        nonlocal denied
        if action == sqlite3.SQLITE_READ:
            if is_sensitive_column(arg1, arg2, sensitive=sensitive):
                denied = "试算不允许读取敏感字段。"
            elif allowed_sql_read(arg1, arg2, database, tables, sensitive=sensitive):
                read_tables.add(arg1.lower())
                return sqlite3.SQLITE_OK
            else:
                denied = "试算只允许读取 v2 业务表。"
        elif action not in SQL_ACTIONS or (
            action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower() not in SQL_FUNCTIONS
        ):
            denied = "试算只允许执行只读查询及支持的 SQLite 函数。"
        else:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    def check_deadline():
        nonlocal timed_out
        timed_out = perf_counter() >= deadline
        return timed_out

    conn.set_authorizer(authorize)
    conn.set_progress_handler(check_deadline, 10_000)
    try:
        with closing(conn.execute(sql, params)) as cursor:
            row = cursor.fetchone()
            if len(cursor.description or ()) != 1 or row is None or cursor.fetchone() is not None:
                raise GovernanceError("试算 SQL 必须恰好返回一行一列。")
            value = row[0]
            if not isinstance(value, (int, float)) or not math.isfinite(value):
                raise GovernanceError("试算 SQL 必须返回有限数值，不能返回空值、文本、NaN 或无穷大。")
            return value, sorted(read_tables)
    except (sqlite3.Error, sqlite3.Warning, OverflowError, UnicodeError) as exc:
        if denied:
            raise GovernanceError(denied) from exc
        if timed_out:
            raise GovernanceError("SQL 试算超时，请缩小查询范围或简化关联。") from exc
        raise GovernanceError(f"SQL 试算失败（{exc}）。") from exc
    finally:
        conn.set_progress_handler(None, 0)
        # Python 3.9 的 sqlite3 不能用 None 恢复默认 authorizer。
        conn.set_authorizer(lambda *_: sqlite3.SQLITE_OK)


def _text(metric, field, limit=4000, *, optional=False):
    value = metric.get(field)
    if (not isinstance(value, str) or (not optional and not value.strip()) or len(value) > limit
            or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]", value)):
        raise GovernanceError(f"{field} 必须是有效的{'非空' if not optional else ''}文本，长度不超过 {limit}。")
    return value.strip()


def _list(metric, field, *, required=False):
    value = metric.get(field, [])
    if not isinstance(value, list) or len(value) > 100 or required and not value:
        raise GovernanceError(f"{field} 必须是有效的{'非空' if required else ''}数组。")
    return list(dict.fromkeys(_text({field: item}, field, 200) for item in value))


def _choice(metric, field, choices):
    value = metric.get(field)
    if not isinstance(value, str) or value not in choices:
        raise GovernanceError(f"{field} 取值无效。")
    return value


def _formula_parts(formula):
    if any(marker in formula for marker in ("--", "/*", "*/")):
        raise GovernanceError("公式不能包含 SQL 注释。")
    parts = []
    ids = []
    position = 0
    while position < len(formula):
        token = FORMULA_TOKEN.match(formula, position)
        if token is None:
            raise GovernanceError("公式只能包含指标引用、数字、四则运算、括号及 NULLIF、COALESCE、ROUND、ABS。")
        if token.group(1):
            ids.append(token.group(1))
        if not token.group().isspace():
            parts.append(token)
        position = token.end()
    return parts, set(ids)


def _normalize_metric(source, catalog, schema):
    metric_type = _choice(source, "metric_type", ("atomic", "composite"))
    type_fields = ATOMIC_FIELDS if metric_type == "atomic" else COMPOSITE_FIELDS
    unknown = set(source) - COMMON_FIELDS - ATOMIC_FIELDS - COMPOSITE_FIELDS - COMPUTED_FIELDS
    if unknown:
        raise GovernanceError(f"指标包含未知字段：{'、'.join(sorted(unknown))}。")
    metric = {key: _text(source, key) for key in
              ("metric_id", "name", "department_owner", "unit", "business_definition", "default_time_field")}
    if "calculation_notes" in source:
        notes = _text(source, "calculation_notes", optional=True)
        if notes:
            metric["calculation_notes"] = notes
    if source.get("clarify_note") is not None:
        note = _text(source, "clarify_note", optional=True)
        if note:
            metric["clarify_note"] = note
    if "spans_entities" in source:
        if type(source["spans_entities"]) is not bool:
            raise GovernanceError("spans_entities 必须为布尔值。")
        metric["spans_entities"] = source["spans_entities"]
    if not METRIC_ID.fullmatch(metric["metric_id"]):
        raise GovernanceError("metric_id 必须为 2–64 位小写英文字母、数字或下划线，并以字母开头。")
    metric.update(metric_type=metric_type,
                  as_of_mode=_choice({"as_of_mode": source.get("as_of_mode", "point_in_time")},
                                     "as_of_mode", ("current_only", "point_in_time")),
                  aliases=_list(source, "aliases"),
                  domain=_choice(source, "domain", catalog["domains"]),
                  answer_type=_choice(source, "answer_type", ("scalar_number", "scalar_rate")),
                  primary_tables=_list(source, "primary_tables", required=True))
    if set(metric["primary_tables"]) - schema.keys():
        raise GovernanceError("primary_tables 包含不存在的 v2 业务表。")
    table, _, column = metric["default_time_field"].partition(".")
    if column not in {item["name"] for item in schema.get(table, []) if not item["sensitive"]}:
        raise GovernanceError("default_time_field 必须是有效的非敏感表字段（表名.字段名）。")
    group = source.get("conflict_group")
    metric["conflict_group"] = None if group == "" else group
    if metric["conflict_group"] is not None:
        _choice(metric, "conflict_group", catalog["conflict_groups"])
    if "is_default" in source and source["is_default"] is not None:
        if not isinstance(source["is_default"], bool):
            raise GovernanceError("is_default 必须为布尔值。")
        if source["is_default"]:
            metric["is_default"] = True
    metric.update({key: source[key] for key in sorted(type_fields) if key in source})

    if metric_type == "atomic":
        table = _choice(metric, "source_table", schema)
        if table not in metric["primary_tables"]:
            raise GovernanceError("source_table 必须包含在 primary_tables 中。")
        aggregation = _choice(metric, "aggregation", AGGREGATIONS)
        metric["measure_expr"] = _text(metric, "measure_expr", 2000)
        metric["base_where"] = _list(metric, "base_where")
        if aggregation != "CUSTOM_SQL":
            metric.pop("custom_sql", None)
    else:
        mode = _choice(metric, "compose_mode", COMPOSE_MODES)
        if mode == "ratio":
            for key in ("numerator_id", "denominator_id"):
                metric[key] = _text(metric, key, 64)
            metric["depends_on"] = [metric["numerator_id"], metric["denominator_id"]]
        else:
            metric["depends_on"] = _list(metric, "depends_on", required=True)
            metric.pop("numerator_id", None)
            metric.pop("denominator_id", None)
        if mode == "formula":
            metric["formula"] = _text(metric, "formula")
            _, ids = _formula_parts(metric["formula"])
            if ids != set(metric["depends_on"]):
                raise GovernanceError("公式中的指标引用必须与 depends_on 完全一致。")
        else:
            metric.pop("formula", None)
        if mode != "custom_sql":
            metric.pop("custom_sql", None)

    if metric.get("aggregation") == "CUSTOM_SQL" or metric.get("compose_mode") == "custom_sql":
        metric["custom_sql"] = _text(metric, "custom_sql", 30_000)
    return metric


def direct_dependencies(metric):
    if metric["metric_type"] != "composite":
        return []
    return list(dict.fromkeys([
        *metric.get("depends_on", []),
        *(metric[key] for key in ("numerator_id", "denominator_id") if metric.get(key)),
    ]))


def _dependency_order(metrics):
    upstream = {key: direct_dependencies(metric) for key, metric in metrics.items()}
    order, active, done = [], set(), set()
    for metric_id in metrics:
        if metric_id in done:
            continue
        # 使用显式栈，指标链长度不受 Python 递归深度影响。
        stack = [(metric_id, iter(upstream[metric_id]))]
        active.add(metric_id)
        while stack:
            current, parents = stack[-1]
            parent = next(parents, None)
            if parent is None:
                stack.pop()
                active.remove(current)
                done.add(current)
                order.append(current)
            elif parent not in upstream:
                raise GovernanceError(f"指标 {current} 引用了不存在的上游指标 {parent}。")
            elif parent in active:
                raise GovernanceError(f"指标依赖存在循环：{' → '.join([key for key, _ in stack] + [parent])}。")
            elif parent not in done:
                active.add(parent)
                stack.append((parent, iter(upstream[parent])))
    return upstream, order


def _metric_index(catalog):
    metrics = {metric["metric_id"]: metric for metric in catalog["metrics"]}
    if len(metrics) != len(catalog["metrics"]):
        raise GovernanceError("指标目录包含重复的 metric_id。")
    return metrics


def compute_lineage(catalog: dict) -> dict:
    metrics = _metric_index(catalog)
    parents, order = _dependency_order(metrics)
    upstream, downstream = {}, {key: set() for key in metrics}
    tables = {}
    for key in order:
        upstream[key] = set(parents[key]).union(*(upstream[parent] for parent in parents[key]))
        metric = metrics[key]
        tables[key] = set(metric.get("sql_tables", metric["primary_tables"])).union(
            *(tables[parent] for parent in parents[key])
        )
        for parent in upstream[key]:
            downstream[parent].add(key)
    by_metric = {
        key: {"upstream_ids": sorted(upstream[key]), "downstream_ids": sorted(downstream[key]),
              "root_tables": sorted(tables[key])}
        for key in metrics
    }
    return {
        "by_metric": by_metric,
        "nodes": [{"id": key, "metric_id": key, "name": value["name"], "domain": value["domain"],
                   "metric_type": value["metric_type"], **by_metric[key]} for key, value in metrics.items()],
        "edges": [{"source": parent, "target": key} for key in metrics for parent in parents[key]],
    }


def _sql_without_comments(sql):
    return SQL_QUOTE_OR_COMMENT.sub(
        lambda match: " " if match.group().startswith(("--", "/*")) else match.group(), sql
    ).strip()


def _expression(value):
    clean = SQL_QUOTE_OR_COMMENT.sub(lambda match: " " if not match.group().startswith(("--", "/*")) else "\0",
                                     value)
    depth = 0
    for char in clean:
        depth += (char == "(") - (char == ")")
        if depth < 0:
            break
    if depth or "\0" in clean or ";" in clean or SQL_CLAUSE.search(clean):
        raise GovernanceError("原子指标的取值表达式和过滤条件须为同一事实表上的 SQL 表达式。")
    return value


def compile_metric(metric, compiled):
    if metric.get("aggregation") == "CUSTOM_SQL" or metric.get("compose_mode") == "custom_sql":
        return _sql_without_comments(metric["custom_sql"]).removesuffix(";").rstrip()
    if metric["metric_type"] == "atomic":
        aggregation = metric["aggregation"]
        measure = _expression(metric["measure_expr"])
        where = " AND ".join(f"({_expression(item)})" for item in metric["base_where"])
        call = f"COUNT(DISTINCT {measure})" if aggregation == "COUNT_DISTINCT" else f"{aggregation}({measure})"
        return f'SELECT {call} AS val FROM {describe_identifier(metric["source_table"])}' + (
            f" WHERE {where}" if where else ""
        )
    if metric["compose_mode"] == "ratio":
        num = compiled[metric["numerator_id"]]["compiled_sql"]
        den = compiled[metric["denominator_id"]]["compiled_sql"]
        return (f"WITH _num(val) AS (\n{num}\n), _den(val) AS (\n{den}\n)\n"
                "SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val")
    return compile_formula(metric["formula"], compiled)


def compile_formula(formula, compiled):
    tokens, _ = _formula_parts(formula)
    ids = dict.fromkeys(token.group(1) for token in tokens if token.group(1))
    references = {key: f"_ref_{index}" for index, key in enumerate(ids)}
    ctes = [f'{alias}(val) AS (\n{compiled[key]["compiled_sql"]}\n)'
            for key, alias in references.items()]
    expression = " ".join(
        f"CAST((SELECT val FROM {references[token.group(1)]}) AS REAL)" if token.group(1) else token.group()
        for token in tokens
    )
    return f"WITH {', '.join(ctes)}\nSELECT {expression} AS val"


def rebuild_metrics(conn, catalog, schema, changed_id=None, *, as_of=None):
    metrics = _metric_index(catalog)
    parents, order = _dependency_order(metrics)
    compiled = {}
    affected = set() if changed_id is None else {changed_id}
    for key in order:
        if changed_id is None or key in affected or affected.intersection(parents[key]):
            affected.add(key)
            try:
                metric = _normalize_metric(metrics[key], catalog, schema)
                sql = compile_metric(metric, compiled)
                value, tables = execute_scalar(conn, sql, schema, as_of=as_of, period=catalog["business_period"])
                compiled[key] = {**metric, "compiled_sql": sql, "last_preview_value": value,
                                 "sql_tables": tables}
            except GovernanceError as exc:
                kind = "受影响的下游指标" if changed_id and key != changed_id else "指标"
                raise GovernanceError(f"{kind} {metrics[key]['name']}（{key}）：{exc}") from exc
        else:
            compiled[key] = metrics[key]
    catalog["metrics"] = [compiled[key] for key in metrics]
    return [key for key in order if key in affected and key != changed_id]


def _formatted(metric):
    value = metric["last_preview_value"]
    if metric["answer_type"] == "scalar_rate":
        return f"{Decimal(str(value)):.2%}"
    return f"{value:,}" if isinstance(value, int) else f"{value:,.2f}"


def _check_revision(catalog, expected_revision):
    if type(expected_revision) is not int or expected_revision < 1:
        raise GovernanceError("expected_revision 必须为当前指标库的正整数版本号。")
    if expected_revision != catalog["revision"]:
        raise RevisionConflictError("指标库已被其他页面更新，请刷新后重试。")


def write_asset(path: Path, content: str):
    filename = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False
        ) as handle:
            filename = handle.name
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if path.exists():
            os.chmod(filename, path.stat().st_mode & 0o777)
        else:
            os.chmod(filename, 0o644)
        os.replace(filename, path)
    finally:
        if filename is not None:
            Path(filename).unlink(missing_ok=True)


def write_catalog(path, catalog):
    write_asset(path, json.dumps(catalog, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def _markdown_text(value):
    value = " ".join(value.split())
    return re.sub(r"([\\`*_{}\[\]<>#|!])", r"\\\1", value)


def export_catalog_markdown(catalog: dict) -> str:
    index = _metric_index(catalog)
    lineage = compute_lineage(catalog)["by_metric"]
    period = catalog["business_period"]
    lines = ["# 借贷业务指标手册 v2", "",
             f"业务周期 {period['start_date']} 至 {period['end_date']}，观测日 {DEFAULT_AS_OF}。",
             f"目录修订号 {catalog['revision']}，共 {len(index)} 项指标。", "",
             "## 业务域", "", *[f"- {_markdown_text(domain)}" for domain in catalog["domains"]], "",
             "## 冲突口径", ""]
    for group, description in catalog["conflict_groups"].items():
        lines.extend([f"### {_markdown_text(description)}", ""])
        for metric in index.values():
            if metric["conflict_group"] == group:
                lines.append(f"- {_markdown_text(metric['name'])}（{_markdown_text(metric['department_owner'])}）"
                             f"。{_markdown_text(metric['business_definition'])}")
        lines.append("")

    for metric_type, heading in (("atomic", "原子指标清单"), ("composite", "复合指标、公式与血缘")):
        lines.extend([f"## {heading}", ""])
        for domain in catalog["domains"]:
            lines.extend([f"### {_markdown_text(domain)}", ""])
            for key, metric in index.items():
                if (metric["metric_type"], metric["domain"]) != (metric_type, domain):
                    continue
                owner = _markdown_text(metric["department_owner"])
                value = _formatted(metric) + (" " + _markdown_text(metric["unit"])
                                              if metric["answer_type"] == "scalar_number" else "")
                lines.extend([f"#### {_markdown_text(metric['name'])}（`{key}`）", "",
                              _markdown_text(metric["business_definition"]), "",
                              f"负责部门为 {owner}。实库参考值为 **{value}**。"])
                if metric["aliases"]:
                    lines.append("业务别名为 " + "、".join(map(_markdown_text, metric["aliases"])) + "。")
                if metric.get("calculation_notes"):
                    lines.extend(["", "**口径注意事项**", "", _markdown_text(metric["calculation_notes"]), ""])
                lines.append(f"默认时间字段为 `{metric['default_time_field']}`。")
                if metric_type == "composite":
                    mode = metric["compose_mode"]
                    if mode == "ratio":
                        num, den = (_markdown_text(index[metric[field]]["name"])
                                    for field in ("numerator_id", "denominator_id"))
                        lines.append(f"计算公式为 {num} ÷ {den}。")
                    elif mode == "formula":
                        lines.append(f"计算公式为 `{metric['formula'].replace(chr(10), ' ')}`。")
                    else:
                        lines.append("按业务口径对齐记录后计算，具体条件见参考 SQL。")
                    roots = [f"{_markdown_text(index[item]['name'])}（`{item}`）"
                             for item in lineage[key]["upstream_ids"] if index[item]["metric_type"] == "atomic"]
                    if roots:
                        lines.append("关联原子指标为 " + "、".join(roots) + "。")
                    lines.append("直接上游为 " + "、".join(f"`{item}`" for item in metric["depends_on"]) + "。")
                sql = metric["compiled_sql"]
                fence = "`" * max(3, 1 + max(map(len, re.findall(r"`+", sql)), default=0))
                lines.extend(["", "参考 SQL", "", f"{fence}sql", sql, fence, ""])
    return "\n".join(lines)


_WRITE_LOCK = Lock()
_METADATA_LOCK_PATH = PLATFORM_DATA_DIR / ".metadata_write.lock"


@contextmanager
def metadata_write_lock():
    """所有正式元数据发布共用同一把进程内线程锁与跨进程文件锁。"""
    _METADATA_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _WRITE_LOCK, _METADATA_LOCK_PATH.open("a", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


class MetricGovernance:
    def __init__(self, catalog_path=METRIC_CATALOG_V2_PATH, db_path=DB_V2_PATH, export_path=METRIC_EXPORT_V2_PATH):
        self.catalog_path = catalog_path
        self.db_path = db_path
        self.export_path = export_path

    def read(self):
        return read_catalog(self.catalog_path)

    def _evaluate(self, catalog, draft, metric_id=None):
        metrics = _metric_index(catalog)
        if metric_id is not None:
            if metric_id not in metrics:
                raise NotFoundError(f"指标 {metric_id} 不存在。")
            if draft.get("metric_id", metric_id) != metric_id:
                raise GovernanceError("修改时 URL 与请求体的 metric_id 必须一致。")
            draft = {**metrics[metric_id], **draft}
        with closing(open_readonly_db(self.db_path)) as conn:
            conn.execute("PRAGMA query_only = ON")
            schema = read_physical_schema(conn)
            metric = _normalize_metric(draft, catalog, schema)
            key = metric["metric_id"]
            if metric_id is None and key in metrics:
                raise DuplicateMetricError(f"指标 {key} 已存在。")
            metrics[key] = metric
            catalog["metrics"] = list(metrics.values())
            affected = rebuild_metrics(conn, catalog, schema, key)
        updated = _metric_index(catalog)
        changes = [{"metric_id": item, "name": updated[item]["name"],
                    "before_value": metrics[item]["last_preview_value"],
                    "value": updated[item]["last_preview_value"],
                    "before_formatted_value": _formatted(metrics[item]),
                    "formatted_value": _formatted(updated[item])} for item in affected]
        return updated[key], changes

    def preview(self, draft):
        started = perf_counter()
        catalog = self.read()
        key = draft.get("metric_id")
        existing = {metric["metric_id"] for metric in catalog["metrics"]}
        metric, affected = self._evaluate(catalog, draft, key if isinstance(key, str) and key in existing else None)
        return {"ok": True, "compiled_sql": metric["compiled_sql"], "value": metric["last_preview_value"],
                "formatted_value": _formatted(metric), "latency_ms": round((perf_counter() - started) * 1000, 2),
                "affected_downstream": [item["metric_id"] for item in affected],
                "affected_downstream_values": affected}

    def save(self, draft, metric_id=None, *, expected_revision=None):
        with metadata_write_lock():
            catalog = self.read()
            if metric_id is not None:
                _check_revision(catalog, expected_revision)
            metric, affected = self._evaluate(catalog, draft, metric_id)
            lineage = compute_lineage(catalog)
            self._commit(catalog)
            return {"ok": True, "metric": metric, "lineage": lineage,
                    "affected_downstream": [item["metric_id"] for item in affected],
                    "affected_downstream_values": affected, "revision": catalog["revision"]}

    def delete(self, metric_id, *, expected_revision=None):
        with metadata_write_lock():
            catalog = self.read()
            _check_revision(catalog, expected_revision)
            metrics = _metric_index(catalog)
            if metric_id not in metrics:
                raise NotFoundError(f"指标 {metric_id} 不存在。")
            blocked_by = [{"metric_id": key, "name": metric["name"]} for key, metric in metrics.items()
                          if metric_id in direct_dependencies(metric)]
            if blocked_by:
                raise DependencyError(metric_id, blocked_by)
            del metrics[metric_id]
            catalog["metrics"] = list(metrics.values())
            lineage = compute_lineage(catalog)
            self._commit(catalog)
            return {"ok": True, "deleted_metric_id": metric_id, "lineage": lineage,
                    "revision": catalog["revision"]}

    def _commit(self, catalog):
        catalog["revision"] += 1
        catalog["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        write_catalog(self.catalog_path, catalog)

    def export(self, *, write=False):
        with (metadata_write_lock() if write else nullcontext()):
            catalog = self.read()
            markdown = export_catalog_markdown(catalog)
            if write:
                write_asset(self.export_path, markdown)
            return {"filename": self.export_path.name, "markdown": markdown,
                    "metric_count": len(catalog["metrics"]), "revision": catalog["revision"]}
