"""从已发布的本体映射统一读取敏感字段策略。"""
from __future__ import annotations

import json
import re
from pathlib import Path
from threading import Lock

from project_paths import MAPPINGS_V2_PATH


CORE_SENSITIVE_COLUMNS = frozenset({
    "phone_masked", "id_card_masked", "bank_card_masked", "email_masked", "contact_phone_masked",
})
_CORE_POLICY = frozenset(("", column) for column in CORE_SENSITIVE_COLUMNS)
_CACHE = {}
_CACHE_LOCK = Lock()
SQL_TOKEN = re.compile(
    r"(?P<ignore>\s+|--[^\r\n]*|/\*[\s\S]*?(?:\*/|\Z))|"
    r"(?P<string>'(?:''|[^'])*')|(?P<identifier>\"(?:\"\"|[^\"])*\"|`(?:``|[^`])*`|\[[^\]]*\])|"
    r"(?P<word>[\w$]+)|(?P<symbol>.)"
)
_TABLE_CONSTRAINTS = {"constraint", "primary", "unique", "check", "foreign"}


def _mapping_policy(mappings):
    return _CORE_POLICY.union(
        (entry["table"].lower(), field.get("column", name).lower())
        for entry in mappings["classes"].values()
        for name, field in entry.get("fields", entry.get("attributes", {})).items()
        if field.get("sensitive") is True or field.get("exposed") is False or field.get("status") == "sensitive"
    )


def effective_sensitive_columns(mappings: dict | None = None, *,
                                mappings_path: Path | None = None) -> frozenset[tuple[str, str]]:
    if mappings is not None:
        return _mapping_policy(mappings)
    path = Path(mappings_path or MAPPINGS_V2_PATH)
    with _CACHE_LOCK:
        stat = path.stat()
        stamp = stat.st_mtime_ns, stat.st_size
        cached = _CACHE.get(path)
        if cached is None or cached[0] != stamp:
            with path.open(encoding="utf-8") as source:
                policy = _mapping_policy(json.load(source))
            cached = _CACHE[path] = (stamp, policy)
        return cached[1]


def clear_sensitive_cache():
    with _CACHE_LOCK:
        _CACHE.clear()


def is_sensitive_column(table: str | None, column: str | None, *, sensitive=None, mappings=None) -> bool:
    table, column = (table or "").lower(), (column or "").lower()
    if column in CORE_SENSITIVE_COLUMNS:
        return True
    sensitive = effective_sensitive_columns(mappings) if sensitive is None else sensitive
    return (table, column) in sensitive or ("", column) in sensitive


def sensitive_column_names(mappings=None) -> frozenset[str]:
    return frozenset(column for _, column in effective_sensitive_columns(mappings))


def sql_identifier(token: str) -> str:
    if token[0] == "[":
        return token[1:-1]
    if token[0] in "\"'`":
        return token[1:-1].replace(token[0] * 2, token[0])
    return token


def _table_definitions(tokens, opening):
    """按括号深度定位列定义，保留默认值、表达式和约束内的逗号。"""
    depth, first = 0, opening + 1
    parts = []
    for index in range(first, len(tokens)):
        token = tokens[index][0]
        if depth == 0 and token in (",", ")"):
            parts.append((tokens[first:index], tokens[first - 1].end(), tokens[index].start()))
            first = index + 1
            if token == ")":
                return parts, tokens[index]
        depth += (token == "(") - (token == ")")
    return [], None


def _public_table_body(ddl, parts, table, sensitive):
    kept = []
    has_column = False
    for tokens, start, end in parts:
        if not tokens:
            continue
        first = tokens[0]
        if first.lastgroup == "word" and first[0].lower() in _TABLE_CONSTRAINTS:
            # 表级约束依赖已屏蔽字段时一并省略，避免留下无效的字段引用。
            if any(is_sensitive_column(table, sql_identifier(token[0]), sensitive=sensitive)
                   for token in tokens[1:] if token.lastgroup in ("word", "identifier")):
                continue
        else:
            if is_sensitive_column(table, sql_identifier(first[0]), sensitive=sensitive):
                continue
            has_column = True
        kept.append(ddl[start:end])
    return ",".join(kept) if has_column else None


def filter_sensitive_ddl_by_policy(ddl: str, *, sensitive=None, mappings=None) -> str:
    sensitive = effective_sensitive_columns(mappings) if sensitive is None else sensitive
    tokens = [match for match in SQL_TOKEN.finditer(ddl) if match.lastgroup != "ignore"]
    words = [token[0].lower() for token in tokens]
    chunks, cursor, index = [], 0, 0
    while index < len(tokens):
        first = index
        index += 1
        if words[first] != "create":
            continue
        if words[index:index + 1] in (["temp"], ["temporary"]):
            index += 1
        if words[index:index + 1] != ["table"]:
            continue
        index += 1
        if words[index:index + 3] == ["if", "not", "exists"]:
            index += 3
        if words[index + 1:index + 2] == ["."]:
            index += 2
        if words[index + 1:index + 2] != ["("]:
            continue
        table = sql_identifier(tokens[index][0])
        opening = index + 1
        parts, closing = _table_definitions(tokens, opening)
        if closing is None:
            break
        index = opening + sum(len(part) + 1 for part, _, _ in parts) + 1
        body = _public_table_body(ddl, parts, table, sensitive)
        if body is None:
            # 只有敏感列的表没有可展示的定义，连同语句结尾一起省略。
            chunks.append(ddl[cursor:tokens[first].start()])
            while index < len(tokens) and words[index] != ";":
                index += 1
            cursor = tokens[index].end() if index < len(tokens) else len(ddl)
        else:
            chunks.extend((ddl[cursor:tokens[opening].end()], body))
            cursor = closing.start()
    chunks.append(ddl[cursor:])
    return "".join(chunks)
