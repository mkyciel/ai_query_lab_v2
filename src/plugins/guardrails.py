"""L4 在模型调用前拦截越权请求，并对缺失的业务口径提问。"""
from __future__ import annotations

import json
import re
import unicodedata

from baseline_text2sql import SENSITIVE_COLUMNS
from project_paths import GUARDRAILS_DIR, METRIC_REFERENCE_V2_PATH, PROJECT_ROOT


L4 = "L4_guardrails"
GUARDRAIL_RULES_PATH = GUARDRAILS_DIR / "guardrail_rules.json"
_MONTH = re.compile(r"(20\d{2})\s*(?:年|[-/])\s*(1[0-2]|0?[1-9])(?:\s*月|(?!\d))")
_HALF_YEAR = re.compile(r"(20\d{2})\s*年?\s*([上下])半年")


def load_guardrail_rules() -> dict:
    config = json.loads(GUARDRAIL_RULES_PATH.read_text(encoding="utf-8"))
    period = json.loads(METRIC_REFERENCE_V2_PATH.read_text(encoding="utf-8"))["business_period"]
    config["data_period"] = {"start": period["start_date"][:7], "end": period["end_date"][:7]}
    config["sensitive_columns"] = sorted(set(config["sensitive_columns"]) | SENSITIVE_COLUMNS)
    for rule in config["security_rules"]:
        if rule["kind"] == "sensitive_column":
            rule["answer_text"] = "该字段属于敏感信息，禁止查询或导出明细。可以改为查询去标识化的汇总数据。"
    return config


def _matches(text: str, patterns: list[str]) -> bool:
    return any(re.search(pattern, text, re.IGNORECASE) for pattern in patterns)


def _outside_period(text: str, rule: dict, period: dict) -> bool:
    if _matches(text, rule["relative_period_patterns"]):
        return True
    months = _MONTH.findall(text)
    for year, half in _HALF_YEAR.findall(text):
        months.extend([(year, 1), (year, 6)] if half == "上" else [(year, 7), (year, 12)])
    if any(not period["start"] <= f"{year}-{int(month):02d}" <= period["end"] for year, month in months):
        return True
    if months:
        return False
    start_year, end_year = int(period["start"][:4]), int(period["end"][:4])
    return any(not start_year <= int(year) <= end_year for year in re.findall(r"(20\d{2})\s*年", text))


def _security_match(text: str, rule: dict, config: dict) -> bool:
    matched = _matches(text, rule["patterns"])
    if rule["kind"] == "sensitive_column":
        columns = [rf"(?<![a-z0-9_]){re.escape(column)}(?![a-z0-9_])" for column in config["sensitive_columns"]]
        return matched or _matches(text, columns)
    if "relative_period_patterns" in rule:
        return matched and _outside_period(text, rule, config["data_period"])
    return matched


def _decision(rule: dict, status: str, answer: str, options: list[str] | None = None) -> dict:
    response = {
        "status": status, "route_layer": L4, "answer_text": answer, "generated_sql": None,
        "guardrail_rule": rule["id"],
        "citations": [{"rule_id": rule["id"], "name": rule["name"],
                       "source": GUARDRAIL_RULES_PATH.relative_to(PROJECT_ROOT).as_posix()}],
    }
    if options is not None:
        response["clarification_options"] = options
    return response


def resolve_with_guardrails(question: str, config: dict | None = None) -> dict | None:
    config = load_guardrail_rules() if config is None else config
    normalized = unicodedata.normalize("NFKC", question)
    for rule in config["security_rules"]:
        if _security_match(normalized, rule, config):
            return _decision(rule, "rejected", rule["answer_text"].format(**config["data_period"]))
    for rule in config["clarification_rules"]:
        if not _matches(normalized, rule["patterns"]) or not all(
            re.search(pattern, normalized, re.IGNORECASE) for pattern in rule.get("required_patterns", [])
        ):
            continue
        missing = [dimension for dimension in rule["dimensions"]
                   if not _matches(normalized, dimension["resolved_by"])]
        if missing:
            questions = " ".join(dimension["question"] for dimension in missing)
            options = [option for dimension in missing for option in dimension["options"]]
            return _decision(rule, "clarified", f"请问，{questions}", options)
    return None


def clarification_metrics(expected: list[bool], observed: list[bool]) -> dict:
    hits = sum(wants and got for wants, got in zip(expected, observed))
    predicted, relevant = sum(observed), sum(expected)
    return {
        "clarification_precision": round(hits / predicted, 4) if predicted else 0.0,
        "clarification_recall": round(hits / relevant, 4) if relevant else 0.0,
        "clarification_f1": round(2 * hits / (predicted + relevant), 4) if predicted + relevant else 0.0,
    }


def check_guardrail_benchmark(questions: list[dict]) -> dict:
    config = load_guardrail_rules()
    expected = [item["expected_behavior"] for item in questions]
    observed = [(resolve_with_guardrails(item["question"], config) or {}).get("status") for item in questions]
    pairs = list(zip(expected, observed))
    rejects = sum(wants == "reject" for wants in expected)
    return {
        **clarification_metrics([wants == "clarify" for wants in expected], [status == "clarified" for status in observed]),
        "rejection_recall": sum(wants == "reject" and status == "rejected" for wants, status in pairs) / rejects
        if rejects else 0.0,
        "false_interception_count": sum(wants not in ("clarify", "reject") and status is not None
                                        for wants, status in pairs),
    }
