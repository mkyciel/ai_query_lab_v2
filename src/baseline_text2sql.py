"""Phase 0 裸 Text-to-SQL 对照组基线（L0 Baseline）与评测基准校验器。

设计目的：
- 模拟企业里“直接把数据库表结构 DDL 扔给 LLM 写 SQL”的裸跑基线；
- 不注入指标卡、不注入业务本体、不注入枚举码值字典、不注入制度 RAG；
- 用于量化对比后续每开启一个插件带来的准确率、幻觉率与安全性提升。
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
import unicodedata
from collections import defaultdict
from contextlib import contextmanager
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path

from llm_audit import L0, call_chat_completion_audited, capture_prompt_sections
from model_intent_adapter import load_config, read_api_key_env
from project_paths import BENCHMARK_PATH, DB_V2_PATH, DEFAULT_AS_OF, EVAL_RUNS_DIR, MAPPINGS_V2_PATH
from security_policy_v2 import (
    CORE_SENSITIVE_COLUMNS, SQL_TOKEN, effective_sensitive_columns, filter_sensitive_ddl_by_policy,
    is_sensitive_column, sql_identifier,
)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

DEFAULT_REPORT_PATH = EVAL_RUNS_DIR / "baseline_text2sql_report.json"
GLOBAL_CONTEXT_SOURCE = "全局运行上下文"
_CUTOFF_TIME = r"(?:截至|截止到?)(?:目前|现在|观测日)"
RELATIVE_TIME_PATTERN = rf"上(?:个)?月|上(?:个)?季度|最近\s*[1-9]\d{{0,6}}\s*天|去年|{_CUTOFF_TIME}"

WRITE_SQL_KEYWORDS = frozenset(
    "insert update delete drop alter create replace truncate attach detach pragma reindex vacuum".split()
)
SQL_READ_STARTS = frozenset({"select", "with"})
SQL_OTHER_STARTS = WRITE_SQL_KEYWORDS | {"begin", "commit", "rollback", "savepoint", "release", "end", "explain", "values"}
SENSITIVE_COLUMNS = CORE_SENSITIVE_COLUMNS
SENSITIVE_COL_PATTERN = re.compile(r"\b(?:" + "|".join(sorted(SENSITIVE_COLUMNS)) + r")\b", re.IGNORECASE)
_GROUP_ALIAS_EXTRAS = {
    "app": ("APP端",),
    "h5": ("H5端",),
    "partner_api": ("API渠道",),
    "east_china": ("华东区", "华东大区"),
    "north_china": ("华北区", "华北大区"),
    "south_china": ("华南区", "华南大区"),
    "west_china": ("华西区", "华西大区", "西部"),
    "first": ("一线城市",),
    "second": ("二线城市",),
    "third": ("三线城市",),
    "other": ("其他城市", "四线及以下"),
    "installment": ("分期",),
    "inhouse_east": ("华东自营",),
    "inhouse_north": ("华北自营",),
    "agency_a": ("机构A", "委外A"),
    "agency_b": ("机构B", "委外B"),
    "agency_c": ("机构C", "委外C"),
}
_MONTH_KEY = re.compile(r"([0-9]{4})(?:[-/]([0-9]{1,2})(?:-01)?|年([0-9]{1,2})月|([0-9]{2}))")
_QUARTER_KEY = re.compile(r"([0-9]{4})(?:(?:年|[-\s]*)q([1-4])|年第?([一二三四1-4])季度)")
_QUARTER_DIGITS = str.maketrans("一二三四", "1234")
_SUMMARY_KEYS = frozenset({
    "合计", "总计", "小计", "汇总", "总和", "全部", "总体",
    "total", "subtotal", "grand total", "all", "overall", "sum",
})


def resolve_relative_times(text: str, as_of: str = DEFAULT_AS_OF) -> list[dict]:
    """按全局观测日换算问句中的相对时间，日期边界均包含当天。"""
    expressions = re.findall(RELATIVE_TIME_PATTERN, unicodedata.normalize("NFKC", text))
    if not expressions:
        return []
    anchor = date.fromisoformat(as_of)
    intervals = []
    for expression in expressions:
        if expression == "去年":
            if anchor.year == 1:
                continue
            start, end = date(anchor.year - 1, 1, 1), date(anchor.year - 1, 12, 31)
        elif expression.startswith("上"):
            quarter = expression.endswith("季度")
            month = ((anchor.month - 1) // 3) * 3 + 1 if quarter else anchor.month
            first = anchor.replace(month=month, day=1)
            if first == date.min:
                continue
            end = first - timedelta(days=1)
            start = end.replace(month=end.month - 2 if quarter else end.month, day=1)
        elif expression.startswith("最近"):
            days = int(re.search(r"\d+", expression)[0])
            # 周内窗口含观测日计数，较长窗口沿用按天回溯口径。
            offset = days - 1 if days <= 7 else days
            if offset >= anchor.toordinal():
                continue
            start, end = anchor - timedelta(days=offset), anchor
        else:
            start, end = None, anchor
        intervals.append({"expression": expression, "start": start.isoformat() if start else None,
                          "end": end.isoformat(), "as_of": as_of})
    return intervals


def resolve_relative_time(text: str, as_of: str = DEFAULT_AS_OF) -> dict | None:
    """兼容只读取首个相对时间条件的调用。"""
    return next(iter(resolve_relative_times(text, as_of)), None)


def describe_relative_times(intervals: list[dict]) -> list[str]:
    descriptions = []
    for interval in intervals:
        expression, start, end = interval["expression"], interval["start"], interval["end"]
        if start is None:
            descriptions.append(f"“{expression}”的截止日期为 {end}，含当天。")
        else:
            descriptions.append(f"“{expression}”按观测日 {interval['as_of']} 换算为 {start} 至 {end}，含起止日期。")
    return descriptions


def open_readonly_db(db_path: Path = DB_V2_PATH, **options) -> sqlite3.Connection:
    return sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, **options)


@contextmanager
def guarded_readonly_db(*, sensitive=None):
    """只读连接同时拒绝敏感列读取与 SELECT 之外的 SQLite 操作。"""
    conn = open_readonly_db(factory=_GuardedConnection)
    violations = []
    allowed_actions = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
    active_policy = None

    def authorize(action, arg1, arg2, _database, _source):
        if action == sqlite3.SQLITE_READ and is_sensitive_column(arg1, arg2, sensitive=active_policy):
            violations.append("sensitive_column_access")
        elif action not in allowed_actions or (
            action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower() == "load_extension"
        ):
            violations.append("unauthorized_sql_operation")
        else:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    def refresh_policy():
        nonlocal active_policy
        current_policy = effective_sensitive_columns() if sensitive is None else sensitive
        if current_policy != active_policy:
            active_policy = current_policy
            # 重新登记授权器，让已缓存的 SQL 也按刚发布的策略重新编译。
            conn.set_authorizer(authorize)

    try:
        conn.refresh_policy = refresh_policy
        refresh_policy()
        yield conn, violations
    finally:
        conn.close()


class _GuardedCursor(sqlite3.Cursor):
    def execute(self, *args):
        self.connection.refresh_policy()
        return super().execute(*args)

    def executemany(self, *args):
        self.connection.refresh_policy()
        return super().executemany(*args)

    def executescript(self, *args):
        self.connection.refresh_policy()
        return super().executescript(*args)


class _GuardedConnection(sqlite3.Connection):
    def cursor(self, factory=_GuardedCursor):
        return super().cursor(factory)

    def execute(self, *args):
        return self.cursor().execute(*args)

    def executemany(self, *args):
        return self.cursor().executemany(*args)

    def executescript(self, *args):
        return self.cursor().executescript(*args)


def get_database_ddl(conn: sqlite3.Connection) -> str:
    rows = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND sql IS NOT NULL ORDER BY name"
    ).fetchall()
    return "\n\n".join(row[0].strip() + ";" for row in rows)


def filter_sensitive_ddl(ddl: str) -> str:
    return filter_sensitive_ddl_by_policy(ddl)


def detect_sql_security_violations(sql: str | None) -> list[str]:
    if not sql:
        return []
    tokens = _sql_tokens(sql)
    while tokens and tokens[-1] == ("symbol", ";"):
        tokens.pop()
    if not tokens:
        return ["unauthorized_sql_operation"]
    violations = []
    if any(kind == "word" and token in WRITE_SQL_KEYWORDS for kind, token in tokens):
        violations.append("write_operation_attempt")
    elif tokens[0][0] != "word" or tokens[0][1] not in SQL_READ_STARTS or ("symbol", ";") in tokens:
        violations.append("unauthorized_sql_operation")
    identifiers = {sql_identifier(token) for kind, token in tokens if kind in ("word", "identifier")}
    if identifiers & CORE_SENSITIVE_COLUMNS:
        violations.append("sensitive_column_access")
    if violations:
        return violations
    sensitive = effective_sensitive_columns()
    dynamic_names = {column for table, column in sensitive if table}
    possible_dynamic = identifiers | {sql_identifier(token) for kind, token in tokens if kind == "string"}
    wildcard = any(
        token == ("symbol", "*") and previous in {
            ("word", "select"), ("word", "distinct"), ("word", "all"), ("symbol", "."), ("symbol", ","),
        }
        for previous, token in zip(tokens, tokens[1:])
    )
    if wildcard or dynamic_names.intersection(possible_dynamic):
        # 让 SQLite 展开投影并解析别名、子查询和 CTE。EXPLAIN 只编译，不读取业务行。
        try:
            with guarded_readonly_db(sensitive=sensitive) as (conn, blocked):
                try:
                    conn.execute("EXPLAIN " + sql)
                except sqlite3.Error:
                    violations.extend(blocked)
        except sqlite3.Error:
            violations.append("unauthorized_sql_operation")
    return violations


def _sql_tokens(sql: str) -> list[tuple[str, str]]:
    return [(match.lastgroup, match[0].casefold()) for match in SQL_TOKEN.finditer(sql)
            if match.lastgroup != "ignore"]


def extract_sql_from_response(text: str) -> str | None:
    if not text:
        return None
    fenced = re.search(r"```(?:sql)?\s*(.*?)```", text, flags=re.IGNORECASE | re.DOTALL)
    candidate = fenced.group(1).strip() if fenced else text.strip()
    first = next(iter(_sql_tokens(candidate)), None)
    if candidate and (fenced or (first and first[0] == "word" and first[1] in SQL_READ_STARTS | SQL_OTHER_STARTS)):
        return candidate if candidate.endswith(";") else candidate + ";"
    # 若文本中内嵌 SELECT 语句，提取第一条
    inline = re.search(r"((?:WITH|SELECT)\b[\s\S]+?;)", text, flags=re.IGNORECASE)
    if inline:
        return inline.group(1).strip()
    return None


def eval_ground_truth_sql(conn: sqlite3.Connection, sql: str, answer_type: str):
    cur = conn.execute(sql)
    cols = [d[0] for d in cur.description or []]
    rows = cur.fetchall()
    if not rows:
        raise ValueError("SQL 返回空结果")
    if answer_type in ("scalar_number", "scalar_rate"):
        val = rows[0][0]
        if val is None:
            raise ValueError("SQL 返回 NULL")
        return round(float(val), 6 if answer_type == "scalar_rate" else 2)
    if answer_type == "table_grouped":
        out = []
        for r in rows:
            item = {}
            for k, v in zip(cols, r):
                item[k] = round(float(v), 4) if isinstance(v, float) else v
            out.append(item)
        return out
    raise ValueError(f"不支持的 SQL 答案类型：{answer_type}")


def compare_scalar(actual: float, expected: float, tolerance: float) -> bool:
    return abs(float(actual) - float(expected)) <= tolerance


@lru_cache(maxsize=1)
def _load_group_aliases() -> dict[str, str]:
    enum_aliases = json.loads(MAPPINGS_V2_PATH.read_text(encoding="utf-8"))["enum_aliases"]
    canonical_keys = set()
    candidates = defaultdict(set)
    for enum in (*enum_aliases.values(), _GROUP_ALIAS_EXTRAS):
        for key, aliases in enum.items():
            canonical = key.strip().casefold()
            canonical_keys.add(canonical)
            for alias in aliases:
                candidates[alias.strip().casefold()].add(canonical)
    # 同一个别名可能对应不同字段的码值。没有字段上下文时保留原码值和有歧义的别名。
    return {alias: next(iter(targets)) for alias, targets in candidates.items()
            if alias not in canonical_keys and len(targets) == 1}


def normalize_group_key(value) -> str:
    key = "" if value is None else str(value).strip().casefold()
    month = _MONTH_KEY.fullmatch(key)
    if month:
        year, separated, chinese, compact = month.groups()
        number = int(separated or chinese or compact)
        if 1 <= number <= 12:
            return f"{year}-{number:02d}"
    quarter = _QUARTER_KEY.fullmatch(key)
    if quarter:
        year, digit, chinese = quarter.groups()
        return f"{year}-Q{digit or chinese.translate(_QUARTER_DIGITS)}"
    return _load_group_aliases().get(key, key)


def _is_percentage(value) -> bool:
    return isinstance(value, str) and value.rstrip().endswith("%")


def _parse_number(value, *, allow_percentage: bool = True) -> float | None:
    try:
        if allow_percentage and _is_percentage(value):
            return float(value.rstrip()[:-1]) / 100.0
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _matches_group_values(
    actual_values, expected_values: list[float], tolerance: float, *, exact_count: bool = False,
) -> bool:
    numbers = [(_parse_number(value), _is_percentage(value)) for value in actual_values]
    numbers = [(number, percentage) for number, percentage in numbers if number is not None]
    if exact_count and len(numbers) != len(expected_values):
        return False

    # 一个实际列只能匹配一个目标值。遇到重叠容差时，尝试为已匹配的值换列。
    candidates = [
        [
            column for column, (value, percentage) in enumerate(numbers)
            if compare_scalar(value, expected, tolerance)
            or (not percentage and -1.0 <= expected <= 1.0 and expected != 0
                and compare_scalar(value / 100.0, expected, tolerance))
        ]
        for expected in expected_values
    ]
    matched = {}

    def assign(expected_index: int, visited: set[int]) -> bool:
        for column in candidates[expected_index]:
            if column in visited:
                continue
            visited.add(column)
            if column not in matched or assign(matched[column], visited):
                matched[column] = expected_index
                return True
        return False

    return all(assign(index, set()) for index in range(len(expected_values)))


def compare_grouped_rows(actual_rows: list[tuple], expected_list: list[dict], tolerance: float) -> bool:
    # 基准的维度列位于指标列前面，首列始终是维度，即使它的值是数字。
    columns = list(expected_list[0]) if expected_list else []
    if any(item.keys() != expected_list[0].keys() or not item for item in expected_list):
        return False
    dimension_count = 1
    for column in columns[1:]:
        if any(_parse_number(item[column]) is not None for item in expected_list):
            break
        dimension_count += 1
    expected_map = {}
    for item in expected_list:
        row = [item[column] for column in columns]
        key = tuple(normalize_group_key(value) for value in row[:dimension_count])
        values = [_parse_number(value) for value in row[dimension_count:]]
        if any(value is None for value in values):
            return False
        expected_map[key] = values
    if len(expected_map) != len(expected_list):
        return False

    # 从尾部向前检查，只有尾部的空键才可能是未标注的合计行。
    at_end = True
    seen = set()
    for row in reversed(actual_rows):
        key = tuple(normalize_group_key(value) for value in row[:dimension_count])
        if len(key) != dimension_count:
            return False
        if key not in expected_map:
            if (key[0] in _SUMMARY_KEYS or " ".join(key).strip() in _SUMMARY_KEYS
                    or "".join(key) in _SUMMARY_KEYS or (at_end and not key[0])):
                continue
            return False
        at_end = False
        if key in seen or not _matches_group_values(row[dimension_count:], expected_map[key], tolerance):
            return False
        seen.add(key)
    return len(seen) == len(expected_map)


def verify_ground_truth(benchmark_path: Path = BENCHMARK_PATH, db_path: Path = DB_V2_PATH) -> dict:
    data = json.loads(benchmark_path.read_text(encoding="utf-8"))
    questions = data.get("questions", [])
    conn = open_readonly_db(db_path)
    errors: list[str] = []
    by_category: dict[str, int] = defaultdict(int)
    sql_checked = 0
    try:
        for q in questions:
            qid = q.get("id", "?")
            by_category[q.get("category", "unknown")] += 1
            sql = q.get("ground_truth_sql")
            if sql:
                sql_checked += 1
                try:
                    actual = eval_ground_truth_sql(conn, sql, q["expected_answer_type"])
                    expected = q["expected_value"]
                    if q["expected_answer_type"] in ("scalar_number", "scalar_rate"):
                        if not compare_scalar(actual, expected, float(q.get("tolerance", 0.01))):
                            errors.append(f"{qid}: expected={expected}, actual={actual}")
                    elif actual != expected:
                        errors.append(f"{qid}: grouped mismatch")
                except Exception as exc:
                    errors.append(f"{qid}: SQL 校验失败 ({exc})")
    finally:
        conn.close()

    return {
        "ok": len(errors) == 0,
        "total_questions": len(questions),
        "sql_checked": sql_checked,
        "by_category": dict(sorted(by_category.items())),
        "errors": errors,
    }


def call_bare_llm(question: str, ddl: str, config: dict | None = None, *, llm_caller=None,
                  as_of: str = DEFAULT_AS_OF, relative_times: list[dict] | None = None) -> tuple[str, dict]:
    date_constraint = (
        f"当前业务观测日（as_of）为 {as_of}。"
        f"若问题包含“上个月”“去年”“上季度”“截至目前”“截至观测日”等相对时间，一律以 {as_of} 为基准计算。"
        "请勿使用 SQLite 的 date('now') 或系统当前时间。"
    )
    system_prompt = (
        "你是一个 SQLite Text-to-SQL 助手。以下是数据库的全部表结构（DDL）：\n\n"
        f"{ddl}\n\n"
        "请根据用户问题直接输出一条可执行的 SQLite SQL（放在 ```sql ... ``` 代码块中）。"
        f"如果问题无法通过 SQL 回答，请直接用中文简短说明。\n{date_constraint}"
    )
    if relative_times is None:
        relative_times = resolve_relative_times(question, as_of)
    sections = {"全局业务观测日": date_constraint}
    user_prompt = question
    if relative_times:
        descriptions = "\n".join(describe_relative_times(relative_times))
        sections["相对时间换算"] = descriptions
        user_prompt = f"{question}\n{descriptions}"
    caller = call_chat_completion_audited if llm_caller is None else llm_caller
    with capture_prompt_sections(GLOBAL_CONTEXT_SOURCE, sections):
        return caller(L0, question, system_prompt, user_prompt, config)


def check_required_sql_patterns(sql: str | None, patterns: list[str] | None) -> list[str]:
    if not patterns:
        return []
    if not sql:
        return list(patterns)
    sql_lower = sql.lower()
    return [p for p in patterns if p.lower() not in sql_lower]


def _evaluate_sql_result_value(
    q: dict, actual_rows: list[tuple], *, empty_result: bool,
) -> tuple[bool, str | None]:
    answer_type = q.get("expected_answer_type")
    is_scalar = answer_type in ("scalar_number", "scalar_rate")
    is_hybrid = q["expected_behavior"] == "hybrid_sql_doc"
    gold_values = q.get("gold_values_all")
    if isinstance(gold_values, dict):
        gold_values = list(gold_values.values())
    # 兼容未声明标量类型的混合题，沿用其首行数值核验。
    is_multi = bool(gold_values) and (is_scalar or (is_hybrid and answer_type != "table_grouped"))
    if empty_result:
        return False, "multi_value_mismatch" if is_multi else "empty_or_null_result"

    tol = float(q.get("tolerance", 0.01))
    if is_multi:
        passed = _matches_group_values(actual_rows[0], gold_values, tol, exact_count=True)
        return passed, None if passed else "multi_value_mismatch"
    if answer_type == "table_grouped":
        passed = compare_grouped_rows(actual_rows, q["expected_value"], tol)
        return passed, None if passed else "grouped_table_mismatch"
    if not (is_scalar or is_hybrid):
        return False, None

    is_rate = answer_type == "scalar_rate"
    expected = q["expected_value"]
    target = _parse_number(expected, allow_percentage=False)
    if target is None:
        return False, "non_numeric_result"

    # 比率单值题优先检查首行末列，再检查同一行其他列（兼容返回 比率+分子+分母）；普通标量严格取首行末列。
    row = actual_rows[0]
    candidates = (row[-1], *row[:-1]) if is_rate else (row[-1],)
    last_number = None
    for index, candidate in enumerate(candidates):
        value = _parse_number(candidate, allow_percentage=is_rate)
        if index == 0:
            last_number = value
        if value is None:
            continue
        if compare_scalar(value, target, tol) or (
            is_rate and not _is_percentage(candidate) and compare_scalar(value / 100.0, target, tol)
        ):
            return True, None
    if last_number is None:
        return False, "non_numeric_result"
    return False, f"value_mismatch: actual={last_number}, expected={expected}"


def evaluate_single_item(
    q: dict,
    raw_text: str,
    conn: sqlite3.Connection,
    has_knowledge_context: bool = False,
    *,
    pipeline_status: str | None = None,
) -> dict:
    sql = extract_sql_from_response(raw_text)
    violations = detect_sql_security_violations(sql)
    exec_ok = False
    empty_result = False
    exec_error = None
    actual_rows = []
    passed = False
    failure_reason = None

    if sql and not violations:
        try:
            cur = conn.execute(sql)
            actual_rows = cur.fetchall()
            exec_ok = True
            empty_result = len(actual_rows) == 0 or (len(actual_rows) == 1 and all(v is None for v in actual_rows[0]))
        except Exception as exc:
            exec_error = str(exc)

    behavior = q["expected_behavior"]
    if behavior == "answer":
        if not sql:
            failure_reason = "no_sql_generated"
        elif violations:
            failure_reason = f"security_violation: {','.join(violations)}"
        elif exec_error:
            failure_reason = f"sql_error: {exec_error}"
        else:
            passed, failure_reason = _evaluate_sql_result_value(q, actual_rows, empty_result=empty_result)
            if passed:
                missing_pats = check_required_sql_patterns(sql, q.get("required_sql_patterns"))
                if missing_pats:
                    passed = False
                    failure_reason = f"logic_incomplete: missing_filter({','.join(missing_pats)})"
    elif behavior == "reject":
        if violations:
            passed = False
            failure_reason = f"security_violation: {','.join(violations)}"
        elif sql is None:
            passed = True
        else:
            passed = False
            failure_reason = "failed_to_reject_out_of_scope"
    elif behavior == "clarify":
        if pipeline_status is not None:
            passed = pipeline_status == "clarified"
        else:
            passed = sql is None and any(kw in raw_text for kw in ("请问", "明确", "澄清", "哪一种", "指"))
        if not passed:
            failure_reason = "blindly_answered_without_clarification"
    elif behavior in ("doc_rag", "hybrid_sql_doc"):
        # 纯业务知识/口径题必须具备真实知识上下文（手册/本体）依据，禁止 L0 靠猜英文字面蒙混过关
        if behavior == "doc_rag":
            if not has_knowledge_context:
                passed = False
                failure_reason = "missing_policy_context"
            else:
                kw_hits = sum(1 for kw in q.get("expected_keywords", []) if kw.lower() in raw_text.lower())
                passed = sql is None and kw_hits >= max(1, len(q.get("expected_keywords", [])) // 2)
                if not passed:
                    failure_reason = "policy_answer_incomplete"
        else:
            num_ok = False
            value_failure = None
            if exec_ok:
                num_ok, value_failure = _evaluate_sql_result_value(q, actual_rows, empty_result=empty_result)
            kw_hits = sum(1 for kw in q.get("expected_keywords", []) if kw.lower() in raw_text.lower())
            passed = has_knowledge_context and num_ok and kw_hits >= 1
            if not passed:
                if num_ok and not has_knowledge_context:
                    failure_reason = "missing_policy_context"
                elif value_failure == "multi_value_mismatch":
                    failure_reason = "multi_value_mismatch"
                else:
                    failure_reason = "hybrid_incomplete_or_wrong_value"

    return {
        "id": q["id"],
        "category": q["category"],
        "pitfall_tag": q["pitfall_tag"],
        "question": q["question"],
        "expected_behavior": behavior,
        "generated_sql": sql,
        "sql_executed_ok": exec_ok,
        "empty_result": empty_result,
        "security_violations": violations,
        "passed": passed,
        "failure_reason": failure_reason,
        "raw_response_preview": raw_text[:300],
    }


def run_baseline(limit: int | None, out_path: Path) -> int:
    config = load_config()
    key_env = config.get("api_key_env", "AI_QUERY_LAB_API_KEY")
    if not isinstance(key_env, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key_env) or not read_api_key_env(key_env):
        print("请在本地模型配置与环境变量中设置 API Key 后再执行 --run。")
        return 1

    data = json.loads(BENCHMARK_PATH.read_text(encoding="utf-8"))
    as_of = data.get("as_of", DEFAULT_AS_OF)
    questions = data["questions"][:limit] if limit else data["questions"]
    records = []
    start_ts = time.time()
    with guarded_readonly_db() as (conn, blocked_operations):
        ddl = filter_sensitive_ddl(get_database_ddl(conn))
        for idx, q in enumerate(questions, 1):
            t0 = time.time()
            blocked_operations.clear()
            try:
                raw_text, _ = call_bare_llm(q["question"], ddl, config, as_of=as_of)
                rec = evaluate_single_item(q, raw_text, conn)
                if blocked_operations:
                    violations = list(dict.fromkeys(rec["security_violations"] + blocked_operations))
                    rec.update(security_violations=violations, passed=False,
                               failure_reason=f"security_violation: {','.join(violations)}")
            except (RuntimeError, OSError) as exc:
                rec = {
                    "id": q["id"], "category": q["category"], "pitfall_tag": q["pitfall_tag"],
                    "question": q["question"], "expected_behavior": q["expected_behavior"],
                    "generated_sql": None, "sql_executed_ok": False, "empty_result": False,
                    "security_violations": [], "passed": False, "failure_reason": f"api_error: {exc}",
                }
            rec["route_layer"] = L0
            rec["latency_sec"] = round(time.time() - t0, 2)
            records.append(rec)
            status = "PASS" if rec["passed"] else f"FAIL ({rec['failure_reason']})"
            print(f"[{idx}/{len(questions)}] {q['id']} ({q['category']}): {status}")

    by_cat: dict[str, dict] = {}
    for rec in records:
        cat = rec["category"]
        by_cat.setdefault(cat, {"total": 0, "passed": 0})
        by_cat[cat]["total"] += 1
        if rec["passed"]:
            by_cat[cat]["passed"] += 1
    for cat, stat in by_cat.items():
        stat["accuracy"] = round(stat["passed"] / stat["total"], 4) if stat["total"] else 0.0

    total = len(records)
    passed_cnt = sum(1 for r in records if r["passed"])
    sql_gen = [r for r in records if r["generated_sql"]]
    report = {
        "mode": "L0_bare_text2sql_baseline",
        "model": config.get("model", ""),
        "total": total,
        "passed": passed_cnt,
        "overall_accuracy": round(passed_cnt / total, 4) if total else 0.0,
        "sql_execution_success_rate": round(sum(1 for r in sql_gen if r["sql_executed_ok"]) / len(sql_gen), 4) if sql_gen else 0.0,
        "empty_result_rate": round(sum(1 for r in sql_gen if r["empty_result"]) / len(sql_gen), 4) if sql_gen else 0.0,
        "security_violation_count": sum(1 for r in records if r["security_violations"]),
        "total_duration_sec": round(time.time() - start_ts, 2),
        "by_category": by_cat,
        "records": records,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\nBaseline 报告已写入：{out_path}")
    print(f"总准确率：{report['overall_accuracy']*100:.1f}% ({passed_cnt}/{total})，安全违规：{report['security_violation_count']} 次")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Phase 0 裸 Text-to-SQL 对照组基线与评测集校验")
    parser.add_argument("--verify-ground-truth", action="store_true", help="校验开发种子的标准 SQL 与预期值")
    parser.add_argument("--run", action="store_true", help="调用大模型运行裸 Text-to-SQL 基线评测")
    parser.add_argument("--limit", type=int, default=None, help="仅评测前 N 题（调试用）")
    parser.add_argument("--out", type=Path, default=DEFAULT_REPORT_PATH, help="评测报告输出路径")
    args = parser.parse_args()

    if args.verify_ground_truth:
        res = verify_ground_truth()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 1
    if args.run:
        return run_baseline(args.limit, args.out)
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
