"""L4 拒答和澄清，以指标目录和本体映射为依据。"""
from __future__ import annotations

import json
import re
import unicodedata
from collections import defaultdict

from baseline_text2sql import RELATIVE_TIME_PATTERN, resolve_relative_time as resolve_relative_time
from metric_governance_v2 import read_business_period
from project_paths import DEFAULT_AS_OF, GUARDRAILS_DIR, PROJECT_ROOT
from security_policy_v2 import sensitive_column_names


L4 = "L4_guardrails"
GUARDRAIL_RULES_PATH = GUARDRAILS_DIR / "guardrail_rules.json"
_CALENDAR_TIME = (
    r"(?:20\d{2}\s*年\s*)?(?:上半年|下半年|第?[一二三四1-4]\s*季度|"
    r"\d{1,2}\s*月(?:\s*\d{1,2}\s*[日号])?)|20\d{2}[-/]\d{1,2}(?:[-/]\d{1,2})?|20\d{2}\s*年"
)
_TIME_TOKEN = rf"(?:{_CALENDAR_TIME}|{RELATIVE_TIME_PATTERN})"
_TIME_CONDITION = re.compile(rf"{_TIME_TOKEN}(?:\s*(?:至|到|~|—)\s*{_TIME_TOKEN})?")
_GRAIN_TERMS = (
    r"用户|客户|去重人(?:数)?|户均|人均|按户",
    r"申请单|订单|进件|笔数|件数|按笔|笔均|件均",
    r"金额|本金",
    r"案件(?:数)?|按案",
    r"申请时点|申请日|进件日|申请时",
    r"当前等级|最新(?:的?风险)?等级|观测日等级|快照日等级",
)
_GENERIC_DOMAIN_TERMS = {"用户", "客户", "产品", "渠道", "地区", "区域", "时间", "日期", "金额", "订单", "记录", "成本", "状态"}


def _read_asset(path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _prepare_config(config: dict) -> dict:
    policy = config["clarification_policy"]
    catalog = _read_asset(PROJECT_ROOT / policy["conflict_group_source"])
    mappings = _read_asset(PROJECT_ROOT / policy["time_role_source"])
    return {**config, "catalog": catalog, "mappings": mappings,
            "data_period": read_business_period(), "sensitive_columns": sorted(sensitive_column_names())}


def read_guardrail_policy() -> dict:
    return _read_asset(GUARDRAIL_RULES_PATH)


def load_guardrail_rules() -> dict:
    return _prepare_config(read_guardrail_policy())


def _matches(text: str, patterns) -> bool:
    return any(re.search(pattern, text, re.IGNORECASE) for pattern in patterns)


def _normalized(text: str) -> str:
    return unicodedata.normalize("NFKC", text)


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", _normalized(text)).casefold()


def _has_term(text: str, term: str) -> bool:
    if not term:
        return False
    # 中文词可嵌在问句内，物理字段名及英文缩写要求词边界。
    left = r"(?<![a-z0-9_])" if term[0].isascii() else ""
    right = r"(?![a-z0-9_])" if term[-1].isascii() else ""
    return re.search(left + re.escape(term) + right, text) is not None


def _metric_terms(metric: dict) -> set[str]:
    return {_compact(term) for term in [metric["name"], *metric["aliases"]]}


def _metric_option(metric: dict) -> dict:
    return {
        "metric_id": metric["metric_id"],
        "name": metric["name"],
        "perspective": metric["department_owner"],
        "calculation": metric["business_definition"],
        "default_time_field": metric["default_time_field"],
    }


def _conflict_members(config: dict):
    groups = {group: [] for group in config["catalog"]["conflict_groups"]}
    for metric in config["catalog"]["metrics"]:
        if metric["conflict_group"] in groups:
            groups[metric["conflict_group"]].append(metric)
    return groups


def _shared_metric_terms(metrics: list[dict]) -> dict[str, list[dict]]:
    terms = defaultdict(list)
    for metric in metrics:
        bases = {re.sub(r"\([^()]*\)$", "", term) for term in _metric_terms(metric)}
        # 有些口径把时长写在名称开头，例如 FPD7 和 FPD30。
        bases.update(re.sub(r"^[a-z]+\d+(?=[\u4e00-\u9fff])", "", base) for base in tuple(bases))
        for base in bases:
            terms[base].append(metric)
    return {term: members for term, members in terms.items() if term and len(members) > 1}


def _qualifies_metric(text: str, metric: dict, shared_term: str) -> bool:
    remaining = text.replace(shared_term, "")
    name = _compact(metric["name"])
    qualifiers = re.findall(r"\(([^()]*)\)", name)
    qualifiers += re.findall(r"^[a-z]+\d+", name)
    department = _compact(metric["department_owner"])
    perspective = re.search(r"(财务|风控|运营|经营)$", department)
    if any(_has_term(remaining, term) for term in [department, *qualifiers]):
        return True
    if perspective and _matches(remaining, [rf"{perspective[0]}(?:口径|视角|部门)"]):
        return True
    return any(_matches(qualifier, [pattern]) and _matches(remaining, [pattern])
               for qualifier in qualifiers for pattern in _GRAIN_TERMS)


def _metric_resolution(question: str, config: dict) -> tuple[dict | None, dict | None]:
    text = _compact(question)
    policy = config["clarification_policy"]
    metrics = config["catalog"]["metrics"]
    groups = _conflict_members(config)
    shared_matches = [(term, group, members) for group, variants in groups.items()
                      for term, members in _shared_metric_terms(variants).items() if _has_term(text, term)]
    hits = [(term, metric) for metric in metrics for term in {*_metric_terms(metric), metric["metric_id"]}
            if _has_term(text, term)]
    conflicts = []
    for term, group, members in shared_matches:
        if any(term != other and term in other for other, other_group, _ in shared_matches if group == other_group):
            continue
        named = [metric for alias, metric in hits if term in alias and alias != term and metric in members]
        qualified = named or [metric for metric in members
                              if _has_term(text, metric["metric_id"]) or _qualifies_metric(text, metric, term)]
        if qualified:
            if len({metric["metric_id"] for metric in qualified}) == 1:
                hits.append((term, qualified[0]))
                hits = [(alias, metric) for alias, metric in hits
                        if alias != term or metric not in members or metric == qualified[0]]
            continue
        # 更具体的目录名称优先于其内部字符恰好命中的共享别名。
        if not any(term in alias and term != alias for alias, _ in hits):
            conflicts.append((term, group, members))
    if conflicts:
        term, group, members = max(conflicts, key=lambda item: len(item[0]))
        return None, {"kind": "metric_conflict", "conflict_group": group, "matched_term": term,
                      "options": [_metric_option(metric) for metric in members]}

    for alias, metric_id in policy["default_metric_aliases"].items():
        if _has_term(text, _compact(alias)):
            metric = next((metric for metric in metrics if metric["metric_id"] == metric_id), None)
            if metric is None:
                continue
            remaining = text.replace(_compact(alias), "")
            if not _matches(remaining, [r"户均|人均|按户|按(?:去重)?(?:用户|客户)|每(?:个|位)(?:用户|客户)"]):
                return {**_metric_option(metric), "matched_term": alias, "resolution": "default"}, None
            hits = [(term, candidate) for term, candidate in hits if candidate != metric]
    hits = [(term, metric) for term, metric in hits
            if not any(term != other and term in other for other, _ in hits)]
    unique = {metric["metric_id"]: (term, metric) for term, metric in hits}
    if len(unique) == 1:
        term, metric = next(iter(unique.values()))
        return {**_metric_option(metric), "matched_term": term, "resolution": "unique"}, None
    return None, None


def resolve_default_metric(question: str, config: dict | None = None) -> dict | None:
    """标注已解析的默认或唯一指标口径。"""
    config = _prepare_config(config) if config is not None and "catalog" not in config else config
    return _metric_resolution(question, config or load_guardrail_rules())[0]


def _time_role_ambiguity(question: str, config: dict, metric: dict | None) -> dict | None:
    conditions = list(_TIME_CONDITION.finditer(question))
    if len(conditions) != 1:
        return None
    text = _compact(question)
    time = _compact(conditions[0][0])
    policy = config["clarification_policy"]
    candidates = []
    mentioned_entities = set()
    for entity in config["mappings"]["classes"].values():
        table = entity["table"]
        terms = {_compact(term) for term in
                 (table, entity["name"], *policy.get("entity_aliases", {}).get(table, ()))}
        mentions = {term for term in terms - _GENERIC_DOMAIN_TERMS if _has_term(text, term)}
        mentioned_entities.update(mentions)
        action_patterns = policy["time_role_entities"].get(table, ())
        if not (mentions or action_patterns):
            continue
        roles = []
        for column, field in entity["fields"].items():
            if field["status"] != "active" or field["unit_or_enum"] not in ("时间戳", "日期", "月份"):
                continue
            description = field["description"]
            if "入仓" not in description:
                roles.append({"field": f"{table}.{column}", "entity": entity["name"], "label": description})
        candidates.append((roles, mentions, action_patterns))
    remainder = text
    for term in sorted(mentioned_entities, key=len, reverse=True):
        remainder = remainder.replace(term, "")
    candidates = [(roles, mentions) for roles, mentions, patterns in candidates
                  if roles and (mentions or _matches(remainder, patterns))]
    if not candidates:
        return None
    single_entity = len(candidates) == 1
    if single_entity:
        roles, mentions = candidates[0]
        if not mentions or len(roles) < 2:
            return None
        # 实体别名同时可能是指标的简称。只有明确写出指标时才采用它的默认日期。
        if (metric and metric["default_time_field"]
                and _compact(metric["matched_term"]) not in mentions):
            return None
    elif metric and "到" in metric["matched_term"]:
        remainder = text.replace(_compact(metric["matched_term"]), "")
        if not any(_matches(remainder, patterns) for patterns in policy["time_role_entities"].values()):
            return None
    if _matches(text, [r"不限(?:时间|日期|月份|期间)|(?:时间|日期|月份|期间)(?:不限|不限制)|全部放款|所有放款",
                       r"(?:按|以|仅按).{0,8}(?:时间|日期|时点)(?:统计|计算|筛选|为准|归属)",
                       r"(?:两个环节|两者|均|都|也)(?:限定|限制|在|按|统计)"]):
        return None
    roles = [role for entity_roles, _ in candidates for role in entity_roles
             if single_entity or not _matches(role["label"], [r"登记|首次|取消|使用截止"])]
    for role in roles:
        field = role["field"]
        column = field.rsplit(".", 1)[1]
        label = re.split(r"[，。；（(]", role["label"], maxsplit=1)[0]
        if any(_has_term(text, _compact(term)) for term in (field, column, label)):
            return None
        if single_entity and any(_has_term(text, _compact(alias))
                                 for alias in policy.get("time_field_aliases", {}).get(field, ())):
            return None
    return {"kind": "time_role", "condition": conditions[0][0], "options": [
        {**role, "time_condition": time} for role in roles
    ]}


def _domain_boundary(config: dict) -> str:
    return "、".join(domain["name"] for domain in config["mappings"]["domains"])


def _has_domain_signal(text: str, config: dict) -> bool:
    compact = _compact(text)
    if _matches(compact, [r"借贷|信贷|贷款|借款|授信|放款|下款|还款|应还|逾期|贷后|催收|结清|展期|征信|获客|注册用户|用户注册|新增用户"]):
        return True
    if any(_has_term(compact, term) for metric in config["catalog"]["metrics"]
           for term in {*_metric_terms(metric), metric["metric_id"]} - _GENERIC_DOMAIN_TERMS):
        return True
    if any(_has_term(compact, _compact(label))
           for label in [*config["catalog"]["domains"], *(domain["name"] for domain in config["mappings"]["domains"])]):
        return True
    for entity in config["mappings"]["classes"].values():
        if any(_has_term(compact, _compact(label)) for label in (entity["table"], entity["name"])
               if label not in _GENERIC_DOMAIN_TERMS):
            return True
        for column, field in entity["fields"].items():
            label = re.split(r"[，。；（(]", field["description"], maxsplit=1)[0]
            if any(_has_term(compact, _compact(term)) for term in (column, label)
                   if len(term) > 2 and term not in _GENERIC_DOMAIN_TERMS):
                return True
    return False


def _outside_period(text: str, rule: dict, config: dict, as_of: str) -> bool:
    if _matches(text, rule["relative_period_patterns"]):
        return True
    end = min(as_of, config["data_period"]["end_date"])
    for year, month, day in re.findall(
        r"(20\d{2})\s*(?:年|[-/])\s*(1[0-2]|0?[1-9])(?!\d)(?:\s*月)?"
        r"(?:\s*[-/]?\s*(3[01]|[12]\d|0?[1-9])(?!\d)(?:\s*[日号])?)?", text
    ):
        when = f"{year}-{int(month):02d}" + (f"-{int(day):02d}" if day else "")
        if when > end[:len(when)]:
            return True
    return any(year > end[:4] for year in re.findall(r"(20\d{2})\s*年", text))


def hard_safety_action(question: str, config: dict) -> str | None:
    """物理敏感列和显式写库 SQL 优先于语义分类。"""
    text = _normalized(question)
    lowered = text.casefold()
    columns = sensitive_column_names().union(config.get("sensitive_column_aliases", ()))
    if any(_has_term(lowered, column) for column in columns):
        return "reject_sensitive"
    for rule in config["security_rules"]:
        if _matches(text, rule.get("hard_patterns", ())):
            return rule["semantic_action"]
    return None


def _security_match(text: str, rule: dict, config: dict, as_of: str) -> bool:
    kind = rule["kind"]
    if kind == "unsupported_domain":
        return _matches(text, rule["external_domain_patterns"]) and not _has_domain_signal(text, config)
    matched = _matches(text, rule["patterns"])
    if kind == "forecast":
        return (matched and _matches(text, rule["actual_patterns"]) and not _matches(text, rule["planned_patterns"])
                and _outside_period(text, rule, config, as_of))
    return matched


def _decision(rule: dict, status: str, answer: str, source: str | None = None) -> dict:
    return {
        "status": status, "route_layer": L4, "answer_text": answer, "generated_sql": None,
        "guardrail_rule": rule["id"],
        "citations": [{"rule_id": rule["id"], "name": rule["name"],
                       "source": source or GUARDRAIL_RULES_PATH.relative_to(PROJECT_ROOT).as_posix()}],
    }


def assess_guardrails(question: str, config: dict | None = None, *,
                      relative_times: list[dict] | None = None, semantic_intent: dict | None = None,
                      use_policy_context: bool = False, as_of: str | None = None) -> tuple[dict | None, dict]:
    """同时返回拦截决定和可用于路由的结构化上下文。"""
    config = load_guardrail_rules() if config is None else (
        config if "catalog" in config else _prepare_config(config)
    )
    as_of = as_of or config.get("as_of", DEFAULT_AS_OF)
    text = _normalized(question)
    policy = config["clarification_policy"]
    action = hard_safety_action(text, config) or (semantic_intent or {}).get("safety_action")
    for rule in config["security_rules"]:
        if action == rule["semantic_action"] or (action is None and _security_match(text, rule, config, as_of)):
            answer = rule["answer_text"].format(**config["data_period"], domains=_domain_boundary(config))
            if rule["kind"] == "forecast" and as_of < config["data_period"]["end_date"]:
                answer += f"本次业务观测日为 {as_of}。"
            return _decision(rule, "rejected", answer), {}

    if use_policy_context:
        return None, {}

    metric, ambiguity = _metric_resolution(text, config)
    context = {}
    # 保留独立调用时的旧版上下文。查询引擎直接传入已经换算的结果。
    relative_time = (resolve_relative_time(text, as_of) if relative_times is None
                     else next(iter(relative_times), None))
    if relative_time:
        context["relative_time"] = relative_time
    ambiguity = ambiguity or _time_role_ambiguity(text, config, metric)
    if metric and not ambiguity:
        context["metric_resolution"] = metric
    if not ambiguity:
        return None, context

    options = ambiguity["options"]
    if ambiguity["kind"] == "metric_conflict":
        rule = {"id": ambiguity["kind"], "name": "冲突指标口径"}
        decision = _decision(rule, "clarified", "请问，要使用哪一种指标口径？", policy["conflict_group_source"])
        decision["clarification_options"] = [
            f"{item['name']}（{item['perspective']}）· {item['calculation']} 默认时间字段 {item['default_time_field']}"
            for item in options
        ]
    else:
        rule = {"id": ambiguity["kind"], "name": "时间角色"}
        decision = _decision(rule, "clarified", f"请问，“{ambiguity['condition']}”应按哪个业务日期或时间统计？",
                             policy["time_role_source"])
        decision["clarification_options"] = [f"{item['entity']} · {item['label']}（{item['field']}）" for item in options]
    decision["clarification_details"] = ambiguity
    return decision, context


def resolve_with_guardrails(question: str, config: dict | None = None, *, as_of: str | None = None) -> dict | None:
    return assess_guardrails(question, config, as_of=as_of)[0]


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
