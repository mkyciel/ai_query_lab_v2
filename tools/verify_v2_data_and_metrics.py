"""Validate the published v2 warehouse, its metric catalog and reproducibility."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sqlite3
import sys
import tempfile
from collections import Counter
from contextlib import closing
from pathlib import Path

if __package__:
    from .generate_lending_data_v2 import AS_OF, END_DATE, REGIME_ADJUSTMENTS, SCHEMA, SCHEMA_METADATA, START_DATE, generate_database
else:
    from generate_lending_data_v2 import AS_OF, END_DATE, REGIME_ADJUSTMENTS, SCHEMA, SCHEMA_METADATA, START_DATE, generate_database

from metric_governance_v2 import metric_sql_parameters
from project_paths import DB_V2_PATH, METRIC_REFERENCE_V2_PATH


TABLE_ROWS = {
    "dwd_user_info": (6000, 6000),
    "dwd_user_tag": (6000, 6000),
    "dim_loan_product": (6, 6),
    "dim_loan_pricing_tier": (48, 48),
    "dim_mkt_campaign": (36, 36),
    "dwd_mkt_coupon_grant": (8500, 9500),
    "dws_mkt_channel_cost_daily": (2920, 2920),
    "dwd_credit_application": (13500, 15000),
    "dwd_credit_bureau_snapshot": (13500, 15000),
    "dwd_loan_application": (11500, 13000),
    "dwd_repay_schedule": (70000, 85000),
    "dwd_repay_early_settlement": (1000, 1400),
    "dwd_repay_loan_extension": (500, 800),
    "dwd_coll_case": (4500, 6000),
    "dwd_coll_action": (18000, 22000),
    "dwd_coll_ptp": (3500, 4500),
}
METRICS_BY_DOMAIN = {
    "获客营销": 12, "授信准入": 17, "放款规模": 18, "存量与资产质量": 11,
    "账龄迁徙": 8, "还款结清展期": 8, "催收作业": 13, "收益与定价": 8,
}
CONFLICT_GROUPS = {
    "delinquency_grain", "first_payment_default", "conversion_grain",
    "collection_recovery_grain", "customer_risk_asof",
    "credit_audit_grain", "credit_approval_grain", "credit_pass_grain",
    "loan_audit_grain", "loan_approval_grain", "loan_pass_grain",
}
METRIC_FIELDS = {
    "metric_id", "name", "domain", "unit", "answer_type", "department_owner",
    "conflict_group", "business_definition", "default_time_field", "primary_tables", "reference_sql",
}
METRIC_RATE_PAIRS = (
    ("loan_audit_user_rate", "loan_audit_order_rate"),
    ("credit_audit_user_rate", "credit_audit_order_rate"),
    ("credit_audit_suc_order_rate", "credit_suc_order_rate"),
)


class VerificationError(ValueError):
    """The database or catalog violates a v2 contract."""


def require(condition, message):
    if not condition:
        raise VerificationError(message)


def scalar(conn, sql, parameters=()):
    return conn.execute(sql, parameters).fetchone()[0]


def connect_readonly(path):
    connection = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    connection.execute("PRAGMA query_only = ON")
    return connection


def table_columns(conn):
    names = [
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]
    return {name: conn.execute(f"PRAGMA table_info({name})").fetchall() for name in names}


def verify_schema(conn, database):
    columns = table_columns(conn)
    column_count = sum(map(len, columns.values()))
    require(len(columns) == 20 and set(columns) == set(SCHEMA), "业务表结构与 20 张表契约不符")
    require(column_count == 368, f"字段数须为 368，实际 {column_count}")
    require(15_000_000 <= database.stat().st_size <= 36_000_000, "SQLite 文件大小须为 15–36 MB")
    require(scalar(conn, "PRAGMA integrity_check") == "ok", "SQLite 完整性检查失败")
    require(conn.execute("PRAGMA foreign_key_check").fetchone() is None, "存在无效外键")

    counts = {name: scalar(conn, f"SELECT COUNT(*) FROM {name}") for name in columns}
    for name, (lower, upper) in TABLE_ROWS.items():
        require(lower <= counts[name] <= upper, f"{name} 行数 {counts[name]} 不在 {lower}–{upper} 范围")
    require(all(counts.values()), "存在空业务表")
    require(counts["dwd_credit_application"] == counts["dwd_credit_bureau_snapshot"], "授信与征信快照未一一对应")

    known_fields = {f"{table}.{column[1]}" for table, info in columns.items() for column in info}
    groups = SCHEMA_METADATA["confusion_groups"]
    require(len({group[0] for group in groups}) == len(groups) >= 22, "混淆字段组数量不足或有重复")
    for name, *fields in groups:
        require(len(set(fields)) >= 2 and set(fields) <= known_fields, f"混淆字段组 {name} 引用了无效字段")
    require(set(SCHEMA_METADATA["legacy_fields"]) <= known_fields, "废弃字段元数据引用了无效字段")
    require(set(SCHEMA_METADATA["masked_fields"]) <= known_fields, "脱敏字段元数据引用了无效字段")
    return column_count, counts


def verify_histories(conn):
    for table, lower, upper, level in (
        ("dwd_user_risk_level_hist", .55, .65, "risk_level"),
        ("dwd_user_city_level_hist", .30, .35, "city_level"),
    ):
        change_share = scalar(conn, f"""
            SELECT AVG(1.0 * (row_count > 1))
            FROM (SELECT COUNT(*) row_count FROM {table} GROUP BY user_id)
        """)
        require(lower <= change_share <= upper, f"{table} 变更比例 {change_share:.2%} 超出范围")
        failures = scalar(conn, f"""
            WITH history AS (
                SELECT h.*, u.{level} current_level, date(u.register_time) registered,
                       LEAD(valid_from) OVER (PARTITION BY h.user_id ORDER BY valid_from) AS next_start,
                       LAG(h.{level}) OVER (PARTITION BY h.user_id ORDER BY valid_from) AS prior_level,
                       COUNT(*) OVER (PARTITION BY h.user_id) AS row_count
                FROM {table} h JOIN dwd_user_info u USING (user_id)
            )
            SELECT COUNT(*) FROM history
            WHERE valid_to <> COALESCE(next_start, '9999-12-31')
                OR is_current <> (next_start IS NULL) OR row_count > 3
                OR (is_current AND {level} <> current_level)
                OR (prior_level IS NULL AND registered <> valid_from) OR prior_level = {level}
        """)
        require(failures == 0, f"{table} 存在 {failures} 行失效边界、空档、重叠或维度错误")
        covered = scalar(conn, f"SELECT COUNT(*) FROM {table} WHERE is_current = 1")
        require(covered == scalar(conn, "SELECT COUNT(*) FROM dwd_user_info"), f"{table} 缺少当前用户版本")

    require(scalar(conn, """
        SELECT COUNT(*) FROM dwd_user_risk_level_hist
        WHERE risk_level NOT IN ('A','B','C','D') OR risk_tier_code <> instr('ABCD', risk_level)
    """) == 0, "风险等级与档位编码不一致")
    require(scalar(conn, """
        SELECT AVG(1.0 * (c.risk_grade = h.risk_level))
        FROM dwd_credit_application c JOIN dwd_user_risk_level_hist h ON h.user_id = c.user_id
          AND date(c.apply_time) >= h.valid_from AND date(c.apply_time) < h.valid_to
    """) >= .83, "审批等级与申请时点拉链未保持高相关")


def verify_data_quality(conn):
    for field, pattern in SCHEMA_METADATA["masked_fields"].items():
        table, column = field.split(".")
        mask = re.compile(pattern)
        require(all(mask.fullmatch(value or "") for (value,) in conn.execute(f"SELECT {column} FROM {table}")),
                f"{field} 存在非合成脱敏值")
    invalid_contacts = scalar(conn, """
        SELECT COUNT(*) FROM dwd_coll_action a JOIN dwd_coll_case c USING(case_id) JOIN dwd_user_info u USING(user_id)
        WHERE a.contact_phone_masked <> u.phone_masked
    """)
    require(invalid_contacts == 0, "催收联系人掩码与关联用户不一致")

    for table, column, bounds in (
        ("dwd_user_city_level_hist", "city_code", (.03, .05)),
        ("dwd_credit_bureau_snapshot", "bureau_score", (.02, .04)),
    ):
        share = scalar(conn, f"SELECT AVG(1.0 * ({column} IS NULL)) FROM {table}")
        require(bounds[0] <= share <= bounds[1], f"{table}.{column} 空值占比异常 {share:.2%}")
    require(scalar(conn, """
        SELECT COUNT(*) FROM dwd_loan_application
        WHERE (loan_amt IS NULL) <> (apply_time >= '2025-09-01')
    """) == 0, "旧借款金额未按终止日期留空")
    for table, column, values in (
        ("dwd_user_info", "gender", ("Male", "女")),
        ("dwd_user_tag", "preferred_channel", ("APP", "小程序")),
        ("dwd_coll_action", "action_type", ("PHONE", "短信", "IN_APP")),
    ):
        placeholders = ", ".join("?" for _ in values)
        share = scalar(conn, f"SELECT AVG(1.0 * ({column} IN ({placeholders}))) FROM {table}", values)
        require(.008 <= share <= .022, f"{table}.{column} 脏枚举比例异常 {share:.2%}")
    require(scalar(conn, """
        SELECT COUNT(*) FROM dim_mkt_campaign WHERE channel_code <> lower(channel_code)
    """) > 0, "活动渠道缺少大小写质量样本")
    late_rate = scalar(conn, """
        SELECT AVG(1.0 * (julianday(etl_load_time)
            - julianday(COALESCE(disbursement_time, cancel_time, decision_time, apply_time)) >= 1))
        FROM dwd_loan_application
    """)
    extreme_lag = scalar(conn, """
        SELECT COUNT(*) FROM dwd_loan_application
        WHERE julianday(etl_load_time) - julianday(COALESCE(disbursement_time, cancel_time, decision_time, apply_time)) >= 4
    """)
    require(.02 <= late_rate <= .04 and extreme_lag == 0, f"借款迟到比例或延迟范围异常 {late_rate:.2%}")
    return late_rate


def verify_detail(conn):
    for table, field in (
        ("dwd_user_info", "register_time"), ("dwd_credit_application", "apply_time"),
        ("dwd_loan_application", "apply_time"), ("dwd_loan_application", "disbursement_time"),
        ("dws_mkt_channel_cost_daily", "stat_date"),
    ):
        months, first, last = conn.execute(f"""
            SELECT COUNT(DISTINCT substr({field}, 1, 7)), MIN(date({field})), MAX(date({field}))
            FROM {table}
        """).fetchone()
        require(months == 24 and START_DATE.isoformat() <= first <= START_DATE.replace(day=31).isoformat()
                and END_DATE.replace(day=1).isoformat() <= last <= END_DATE.isoformat(),
                f"{table}.{field} 未覆盖完整 24 个月")
    require(scalar(conn, """
        SELECT COUNT(*) FROM (
            SELECT stat_date FROM dws_mkt_channel_cost_daily GROUP BY stat_date HAVING COUNT(*) <> 4
        )
    """) == 0, "投放事实未覆盖每天四个注册渠道")

    credit_errors = scalar(conn, """
        SELECT COUNT(*) FROM dwd_credit_application c JOIN dwd_credit_bureau_snapshot b USING (bureau_snapshot_id)
        JOIN dwd_user_info u ON u.user_id = c.user_id
        WHERE c.user_id <> b.user_id OR b.snapshot_time > c.apply_time OR u.register_time > c.apply_time
           OR (c.credit_status = 'approved') <> (c.approved_amount > 0) OR c.approved_amount > c.apply_amount
           OR (c.credit_status = 'pending') <> (c.decision_time IS NULL)
           OR (c.credit_status = 'pending' AND (c.approved_amount <> 0 OR c.reject_reason IS NOT NULL
               OR c.limit_valid_to IS NOT NULL))
           OR b.hard_inquiry_cnt_3m > b.hard_inquiry_cnt_6m
    """)
    require(credit_errors == 0, f"授信和征信事实有 {credit_errors} 行不一致")
    loan_errors = scalar(conn, """
        SELECT COUNT(*) FROM dwd_loan_application l
        JOIN dwd_credit_application c USING (credit_apply_id) JOIN dim_loan_pricing_tier p ON p.pricing_id = l.pricing_id
        WHERE l.user_id <> c.user_id OR l.product_id <> c.product_id OR c.credit_status <> 'approved'
           OR l.apply_time < c.decision_time OR date(l.apply_time) > c.limit_valid_to
           OR l.product_id <> p.product_id OR l.risk_grade <> p.risk_level
           OR date(l.apply_time) < p.effective_from OR date(l.apply_time) >= p.effective_to
           OR l.annual_interest_rate <> p.annual_interest_rate
           OR l.decision_status <> CASE WHEN l.loan_status IN ('pending', 'rejected') THEN l.loan_status ELSE 'approved' END
           OR (l.decision_status = 'pending') <> (l.decision_time IS NULL)
           OR (l.decision_status = 'pending' AND (l.booked_amount <> 0 OR l.booking_time IS NOT NULL
               OR l.booking_load_time IS NOT NULL OR l.service_fee <> 0 OR l.upfront_fee <> 0
               OR l.disbursed_amount <> 0 OR l.actual_transfer_amt <> 0 OR l.is_first_loan <> 0))
           OR (l.loan_status = 'disbursed') <> (l.disbursement_time IS NOT NULL)
           OR (l.loan_status = 'disbursed') <> (l.disbursed_amount > 0)
           OR (l.loan_status = 'disbursed') <> (l.fund_arrival_time IS NOT NULL)
           OR (l.loan_status = 'cancelled') <> (l.cancel_time IS NOT NULL)
           OR ABS(l.principal_amt_v2 - l.disbursed_amount + l.upfront_fee) > .005
           OR l.actual_transfer_amt <> l.principal_amt_v2 OR l.upfront_fee > l.service_fee
           OR l.fund_arrival_time < l.disbursement_time OR l.fund_arrival_time > datetime(l.disbursement_time, '+48 hours')
    """)
    require(loan_errors == 0, f"借款、到账和定价事实有 {loan_errors} 行不一致")
    require(scalar(conn, """
        SELECT COUNT(*) FROM dwd_loan_application
        WHERE substr(fund_arrival_time, 1, 7) <> substr(disbursement_time, 1, 7)
    """) > 0, "缺少跨月到账事实")
    require(scalar(conn, """
        SELECT COUNT(*) FROM (
            SELECT c.credit_apply_id FROM dwd_credit_application c JOIN dwd_loan_application l USING(credit_apply_id)
            WHERE l.loan_status IN ('approved', 'disbursed')
            GROUP BY c.credit_apply_id HAVING SUM(l.loan_amount) > MAX(c.approved_amount) + .005
        )
    """) == 0, "同一授信的累计支用超过获批额度")
    require(scalar(conn, """
        SELECT COUNT(*) FROM (
            SELECT credit_apply_id FROM dwd_loan_application WHERE loan_status = 'disbursed'
            GROUP BY credit_apply_id HAVING COUNT(*) > 1 AND COUNT(DISTINCT channel) > 1
        )
    """) > 0, "缺少授信一次多次跨渠道支用实例")
    require(scalar(conn, """
        SELECT COUNT(*) FROM (
            SELECT l.user_id FROM dwd_loan_application l JOIN dwd_user_info u USING (user_id)
            WHERE l.loan_status = 'disbursed' GROUP BY l.user_id
            HAVING SUM(is_first_loan) <> 1 OR MIN(disbursement_time) <> MAX(u.first_loan_time)
                OR MIN(disbursement_time) <> MAX(CASE WHEN is_first_loan = 1 THEN disbursement_time END)
        )
    """) == 0, "首贷标识与真实首贷时点不匹配")

    schedules = scalar(conn, """
        WITH plans AS (
            SELECT loan_apply_id, COUNT(*) n, MIN(installment_no) first, MAX(installment_no) last, SUM(principal_due) principal
            FROM dwd_repay_schedule GROUP BY loan_apply_id
        )
        SELECT COUNT(*) FROM dwd_loan_application l LEFT JOIN plans p USING (loan_apply_id)
        WHERE (l.loan_status = 'disbursed' AND (
                p.n IS NULL OR p.n <> l.term_months OR p.first <> 1 OR p.last <> l.term_months
                OR ABS(p.principal - l.disbursed_amount) > .005))
           OR (l.loan_status <> 'disbursed' AND p.n IS NOT NULL)
    """)
    require(schedules == 0, f"有 {schedules} 笔借款的应还期数或本金未与放款对齐")

    as_of = AS_OF.isoformat()
    repayment_errors = scalar(conn, """
        SELECT COUNT(*) FROM dwd_repay_schedule
        WHERE paid_date > :as_of OR partial_paid_date > :as_of OR extension_date > :as_of
           OR (repayment_status IN ('paid', 'settled_early')) <> (paid_date IS NOT NULL)
           OR repayment_status NOT IN ('paid','unpaid','overdue','settled_early','extended')
           OR (repayment_status = 'overdue') <> (paid_date IS NULL AND due_date < :as_of)
           OR (repayment_status = 'extended' AND extension_date IS NULL)
           OR (extension_date IS NULL) <> (original_due_date IS NULL)
           OR overdue_days <> MAX(0, julianday(COALESCE(paid_date, :as_of)) - julianday(due_date))
           OR delinquency_bucket <> CASE
                WHEN overdue_days > 120 THEN 'M4+' WHEN overdue_days > 90 THEN 'M3'
                WHEN overdue_days > 60 THEN 'M2' WHEN overdue_days > 30 THEN 'M1' ELSE 'M0' END
           OR ABS(total_due - principal_due - interest_due - fee_due - penalty_due) > .005
           OR (paid_date IS NOT NULL AND paid_principal <> principal_due)
           OR (paid_date IS NULL AND paid_principal <> partial_paid_principal)
           OR (partial_paid_date IS NULL) <> (partial_paid_principal = 0)
           OR paid_principal > principal_due OR paid_principal < 0
           OR (repayment_status <> 'paid' AND (paid_interest <> 0 OR paid_fee <> 0 OR paid_penalty <> 0))
    """, {"as_of": as_of})
    require(repayment_errors == 0, f"有 {repayment_errors} 期与 {as_of} 还款快照不一致")
    require(scalar(conn, "SELECT COUNT(DISTINCT repayment_status) FROM dwd_repay_schedule") == 5, "缺少指定还款状态")
    verify_servicing(conn, as_of)


def verify_pending_applications(conn):
    stats = {}
    for label, table, status, typical, upper in (
        ("credit", "dwd_credit_application", "credit_status", 585, .05),
        ("loan", "dwd_loan_application", "decision_status", 500, .055),
    ):
        monthly = conn.execute(f"""
            SELECT substr(apply_time, 1, 7), COUNT(*), SUM({status} = 'pending')
            FROM {table} GROUP BY 1 ORDER BY 1
        """).fetchall()
        pending = {month: count for month, _, count in monthly if count}
        require(set(pending) == {"2026-11", "2026-12"}, f"{label} 待审批须集中在 2026 年 11 月和 12 月")
        monthly_rates = {month: count / total for month, total, count in monthly if count}
        require(monthly_rates["2026-12"] > monthly_rates["2026-11"], f"{label} 待审批比例须在期末上升")
        ratio = sum(pending.values()) / sum(total for _, total, _ in monthly)
        require(.03 <= ratio <= upper, f"{label} 全周期待审批占比异常 {ratio:.2%}")

        totals = {month: total for month, total, _ in monthly}
        minimum, maximum = min(totals.values()), max(totals.values())
        require(len(totals) == 24 and len(set(totals.values())) >= 18
                and .85 * typical <= minimum <= .94 * typical
                and 1.06 * typical <= maximum <= 1.15 * typical,
                f"{label} 月度申请量未形成正常波动，范围 {minimum}–{maximum}")
        year_to_date = [count for month, count in totals.items() if "2026-01" <= month <= "2026-10"]
        baseline = sum(year_to_date) / len(year_to_date)
        for month in pending:
            require(.85 <= totals[month] / baseline <= 1.15,
                    f"{label} {month} 申请量偏离同年前十个月均值 {totals[month] / baseline - 1:+.2%}")
        stats[label] = {"ratio": ratio, "monthly_counts": pending, "monthly_rates": monthly_rates,
                        "monthly_totals": totals, "monthly_range": [minimum, maximum],
                        "year_to_october_mean": baseline}

    for table in ("dwd_repay_schedule", "dwd_repay_early_settlement", "dwd_repay_loan_extension", "dwd_coll_case"):
        require(scalar(conn, f"""
            SELECT COUNT(*) FROM {table} JOIN dwd_loan_application USING (loan_apply_id)
            WHERE decision_status = 'pending'
        """) == 0, f"{table} 存在待审批借款的贷后记录")
    return stats


def verify_collection_cutoff(conn):
    counts = dict(conn.execute("""
        SELECT substr(entry_date, 1, 7), COUNT(*)
        FROM dwd_coll_case WHERE entry_date BETWEEN '2026-09-01' AND ?
        GROUP BY 1 ORDER BY 1
    """, (AS_OF.isoformat(),)))
    baseline_months = ("2026-09", "2026-10", "2026-11")
    require(set(counts) == {*baseline_months, "2026-12", "2027-01"}, "期末入催缺少月份")
    baseline = sum(counts[month] for month in baseline_months) / len(baseline_months)
    require(counts["2026-12"] <= 1.35 * baseline,
            f"12 月入催量 {counts['2026-12']} 件超过前 3 月均值 {baseline:.1f} 件的 1.35 倍")
    return counts


def verify_servicing(conn, as_of):
    checks = {
        "提前结清": """
            SELECT COUNT(*) FROM dwd_repay_early_settlement e
            JOIN dwd_loan_application l USING(loan_apply_id)
            JOIN dim_loan_product cfg ON cfg.product_id = l.product_id
            WHERE cfg.allow_early_settle <> 1 OR e.user_id <> l.user_id
               OR date(e.settlement_time) > :as_of OR e.request_time > e.settlement_time
               OR ABS(e.total_settled_amt - e.remaining_principal - e.early_settle_penalty) > .005
               OR e.remaining_installments <> (
                    SELECT COUNT(*) FROM dwd_repay_schedule p
                    WHERE p.loan_apply_id = e.loan_apply_id AND p.repayment_status = 'settled_early'
                      AND p.paid_date = date(e.settlement_time))
               OR ABS(e.remaining_principal - (
                    SELECT SUM(p.paid_principal) FROM dwd_repay_schedule p
                    WHERE p.loan_apply_id = e.loan_apply_id AND p.repayment_status = 'settled_early')) > .005
               OR EXISTS (
                    SELECT 1 FROM dwd_repay_schedule p WHERE p.loan_apply_id = e.loan_apply_id
                    AND (p.paid_date IS NULL OR p.paid_date > date(e.settlement_time)))
        """,
        "展期": """
            SELECT COUNT(*) FROM dwd_repay_loan_extension e
            JOIN dwd_loan_application l USING(loan_apply_id)
            JOIN dim_loan_product cfg ON cfg.product_id = l.product_id
            WHERE cfg.allow_extension <> 1 OR e.user_id <> l.user_id OR date(e.effective_time) > :as_of
               OR e.request_time > e.effective_time
               OR e.orig_maturity_date >= e.new_maturity_date
               OR e.new_maturity_date <> (SELECT MAX(p.due_date) FROM dwd_repay_schedule p WHERE p.loan_apply_id = e.loan_apply_id)
               OR EXISTS (
                   SELECT 1 FROM dwd_repay_schedule p WHERE p.loan_apply_id = e.loan_apply_id
                     AND ((p.installment_no >= e.first_extended_installment) <> (p.extension_date IS NOT NULL)
                         OR (p.extension_date IS NOT NULL AND (
                             p.extension_date <> date(e.effective_time) OR p.due_date <= p.original_due_date))))
        """,
        "催收回款": """
            SELECT COUNT(*) FROM dwd_coll_case c
            JOIN dwd_repay_schedule p USING(repayment_id)
            JOIN dwd_loan_application l ON l.loan_apply_id = c.loan_apply_id
            WHERE p.loan_apply_id <> c.loan_apply_id OR c.user_id <> l.user_id OR c.region <> l.region
               OR c.entry_date > :as_of OR c.entry_dpd <> julianday(c.entry_date) - julianday(p.due_date)
               OR c.entry_dpd < 31 OR p.overdue_days < c.entry_dpd OR c.entry_principal <> p.principal_due
               OR c.recovered_principal <> p.paid_principal OR c.recovered_principal > c.entry_principal
               OR c.recovered_total_amt < c.recovered_principal OR c.recovered_date <> COALESCE(p.paid_date, p.partial_paid_date)
               OR (c.recovered_principal > 0) <> (c.recovered_date IS NOT NULL)
               OR (c.close_flag = 1) <> (c.close_date IS NOT NULL) OR c.close_date > :as_of
        """,
        "催收动作": """
            SELECT COUNT(*) FROM dwd_coll_action a JOIN dwd_coll_case c USING(case_id)
            WHERE date(a.action_time) NOT BETWEEN c.entry_date AND :as_of
               OR date(a.action_time) > c.close_date
               OR (a.connected_flag = 1 AND a.contact_channel <> 'phone')
        """,
        "承诺还款": """
            SELECT COUNT(*) FROM dwd_coll_ptp p
            JOIN dwd_coll_case c USING (case_id) JOIN dwd_coll_action a USING (action_id)
            WHERE p.user_id <> c.user_id OR a.case_id <> c.case_id OR date(a.action_time) <> p.promise_date
               OR p.promise_date > :as_of OR p.actual_paid_date > :as_of OR p.promise_due_date < p.promise_date
               OR p.actual_paid_amount <> c.recovered_total_amt
               OR (p.ptp_status IN ('kept','partial')) <> (p.actual_paid_date IS NOT NULL)
               OR (p.ptp_status = 'broken' AND (p.promise_due_date >= :as_of OR p.actual_paid_amount > 0))
        """,
        "核销用券": """
            SELECT COUNT(*) FROM dwd_mkt_coupon_grant g
            LEFT JOIN dwd_loan_application l USING (loan_apply_id)
            WHERE (g.coupon_status = 'redeemed') <> (g.redeem_time IS NOT NULL)
               OR (g.coupon_status = 'redeemed') <> (g.loan_apply_id IS NOT NULL)
               OR (g.coupon_status = 'redeemed') <> (g.actual_subsidy_amt > 0)
               OR (g.coupon_status = 'redeemed' AND (
                   g.user_id <> l.user_id OR g.campaign_id <> l.campaign_id OR l.loan_status <> 'disbursed'
                   OR g.redeem_time <> l.disbursement_time OR g.claim_time > g.redeem_time
                   OR g.redeem_time > g.expire_time OR g.actual_subsidy_amt > g.face_value))
        """,
    }
    for label, sql in checks.items():
        failures = scalar(conn, sql, {"as_of": as_of})
        require(failures == 0, f"{label}有 {failures} 行未与交易事实对齐")


def verify_daily_summary(conn):
    actual = {
        tuple(row[:4]): tuple(row[4:])
        for row in conn.execute("SELECT * FROM dws_loan_summary_daily")
    }
    expected = {}
    def entry(day, channel, product, region):
        key = (day, channel, product, region)
        if key not in expected:
            expected[key] = [0] * 12
        return expected[key]

    for row in conn.execute("""
        SELECT date(apply_time), channel, product_type, region, credit_status, apply_amount, approved_amount
        FROM dwd_credit_application
        WHERE etl_load_time <= datetime(date(apply_time), '+1 day', '+6 hours')
    """):
        day, channel, product, region, status, requested, approved = row
        values = entry(day, channel, product, region)
        values[0] += 1
        values[1] += int(status == "approved")
        values[2] += requested
        values[3] += approved
    for row in conn.execute("""
        SELECT date(apply_time), channel, product_type, region, decision_status, loan_status
        FROM dwd_loan_application
        WHERE etl_load_time <= datetime(date(apply_time), '+1 day', '+6 hours')
    """):
        day, channel, product, region, decision, status = row
        values = entry(day, channel, product, region)
        values[4] += 1
        values[5] += int(decision == "approved")
        values[6] += int(status == "cancelled")
    for row in conn.execute("""
        SELECT date(booking_time), channel, product_type, region, loan_status,
               booked_amount, actual_transfer_amt, service_fee, is_first_loan
        FROM dwd_loan_application
        WHERE booking_time IS NOT NULL
          AND booking_load_time <= datetime(date(booking_time), '+1 day', '+6 hours')
          AND (loan_status = 'disbursed' OR (loan_status = 'cancelled'
               AND etl_load_time > datetime(date(booking_time), '+1 day', '+6 hours')))
    """):
        day, channel, product, region, status, amount, net, fee, first = row
        values = entry(day, channel, product, region)
        values[7] += 1
        values[8] += amount
        values[9] += net if status == "disbursed" else amount
        values[10] += fee
        values[11] += first

    require(actual.keys() == expected.keys(), "日报的日期或业务分组与跑批事实不符")
    for key, values in expected.items():
        require(all(abs(a - b) < .005 for a, b in zip(actual[key][:12], values)), f"日报分组 {key} 汇总不符")
        require(actual[key][12:] == conn.execute(
                    "SELECT datetime(?, '+1 day', '+6 hours'), datetime(?, '+1 day', '+6 hours', '+15 minutes')",
                    (key[0], key[0])).fetchone(), f"日报分组 {key} 跑批截止时间错误")

    detail_count, detail_amount = conn.execute("""
        SELECT COUNT(*), SUM(disbursed_amount) FROM dwd_loan_application WHERE loan_status = 'disbursed'
    """).fetchone()
    summary_count, summary_amount = conn.execute("""
        SELECT SUM(disbursed_cnt), SUM(disbursed_amt) FROM dws_loan_summary_daily
    """).fetchone()
    count_gap = abs(summary_count / detail_count - 1)
    amount_gap = abs(summary_amount / detail_amount - 1)
    require(.004 <= count_gap <= .009, f"明细/日报笔数差异异常 {count_gap:.3%}")
    require(.004 <= amount_gap <= .009, f"明细/日报金额差异异常 {amount_gap:.3%}")
    require(scalar(conn, """
        SELECT COUNT(*) FROM dwd_loan_application
        WHERE loan_status = 'cancelled' AND booked_amount > 0
          AND etl_load_time > datetime(date(booking_time), '+1 day', '+6 hours')
    """) > 0, "未形成迟到取消的历史跑批事实")
    return {"count_gap": count_gap, "amount_gap": amount_gap}


def verify_vintage(conn):
    from calendar import monthrange
    from datetime import date
    from collections import defaultdict

    plans = defaultdict(list)
    for row in conn.execute("""
        SELECT loan_apply_id, installment_no, due_date, original_due_date, extension_date,
               principal_due, paid_date, partial_paid_date, partial_paid_principal
        FROM dwd_repay_schedule ORDER BY loan_apply_id, installment_no
    """):
        plans[row[0]].append(row[1:])
    expected = {}
    for loan_id, funded_at, product, grade, amount in conn.execute("""
        SELECT loan_apply_id, disbursement_time, product_type, risk_grade, disbursed_amount
        FROM dwd_loan_application WHERE loan_status = 'disbursed' ORDER BY loan_apply_id
    """):
        cohort = funded_at[:7]
        year, month = map(int, cohort.split("-"))
        for mob in range(1, 13):
            observed_year, observed_month = divmod(year * 12 + month - 1 + mob, 12)
            observed_month += 1
            observed_date = date(observed_year, observed_month, monthrange(observed_year, observed_month)[1])
            if observed_date > AS_OF:
                break
            observed = observed_date.isoformat()
            key = (cohort, mob, product, grade)
            values = expected.setdefault(key, [observed, 0, 0., 0., 0, 0, 0., 0., 0, 0., 0, 0., 0])
            values[1] += 1
            values[2] += amount
            fpd7_eligible = fpd7 = fpd30_eligible = fpd30 = m1 = m3 = ever = False
            outstanding_total = m1_amount = m3_amount = 0.
            for no, due, original_due, extension, principal, paid, partial_paid, partial_principal in plans[loan_id]:
                effective_due = original_due if extension and extension > observed else due
                age = (observed_date - date.fromisoformat(effective_due)).days
                paid_on = paid if paid and paid <= observed else None
                payment_age = (date.fromisoformat(paid_on) - date.fromisoformat(effective_due)).days if paid_on else age
                outstanding = 0 if paid_on else principal - partial_principal if partial_paid and partial_paid <= observed else principal
                outstanding_total += outstanding
                if no == 1:
                    fpd7_eligible, fpd7 = age > 7, payment_age > 7
                    fpd30_eligible, fpd30 = age > 30, payment_age > 30
                if outstanding > 0 and payment_age > 30:
                    m1 = True
                    m1_amount += outstanding
                if outstanding > 0 and payment_age > 90:
                    m3 = True
                    m3_amount += outstanding
                ever = ever or payment_age > 0
            additions = (
                outstanding_total, int(fpd7_eligible), int(fpd7), amount * fpd30_eligible,
                amount * fpd30, int(m1), m1_amount, int(m3), m3_amount, int(ever),
            )
            for index, value in enumerate(additions, 3):
                values[index] += value
    actual = {tuple(row[:4]): tuple(row[4:-1]) for row in conn.execute("SELECT * FROM dws_risk_vintage_monthly")}
    require(actual.keys() == expected.keys(), "Vintage 的 cohort/MOB/产品/风险分组不符")
    for key, values in expected.items():
        require(actual[key][0] == values[0], f"Vintage {key} 观测日期错误")
        require(all(abs(a - b) < .005 for a, b in zip(actual[key][1:], values[1:])), f"Vintage {key} 与逐笔还款重算不符")
    return len(expected)


EXPECTED_METRIC_IDS = {
    "user_reg_cnt",
    "mkt_ad_impression_cnt",
    "mkt_ad_click_cnt",
    "mkt_ad_click_rate",
    "mkt_acq_cost_amt",
    "mkt_ad_reg_user_cnt",
    "mkt_reg_cost_avg_amt",
    "mkt_coupon_grant_cnt",
    "mkt_coupon_redeem_cnt",
    "mkt_coupon_redeem_rate",
    "mkt_campaign_loan_suc_user_cnt",
    "credit_to_loan_user_rate",
    "credit_apply_user_cnt",
    "credit_audit_user_cnt",
    "credit_suc_user_cnt",
    "credit_audit_user_rate",
    "credit_audit_suc_user_rate",
    "credit_suc_user_rate",
    "credit_apply_order_cnt",
    "credit_audit_order_cnt",
    "credit_suc_order_cnt",
    "credit_audit_order_rate",
    "credit_audit_suc_order_rate",
    "credit_suc_order_rate",
    "credit_suc_amt",
    "credit_avg_amt",
    "credit_to_loan_order_rate",
    "credit_high_risk_apply_rate",
    "credit_high_risk_curr_rate",
    "loan_apply_user_cnt",
    "loan_audit_user_cnt",
    "loan_audit_suc_user_cnt",
    "loan_suc_user_cnt",
    "loan_audit_user_rate",
    "loan_audit_suc_user_rate",
    "loan_suc_user_rate",
    "loan_apply_order_cnt",
    "loan_audit_order_cnt",
    "loan_audit_suc_order_cnt",
    "loan_suc_order_cnt",
    "loan_audit_order_rate",
    "loan_audit_suc_order_rate",
    "loan_suc_order_rate",
    "loan_suc_amt",
    "loan_net_arrival_amt",
    "loan_avg_amt",
    "loan_first_user_cnt",
    "risk_open_principal_amt",
    "risk_overdue_principal_amt",
    "risk_m1_overdue_amt",
    "risk_m3_overdue_amt",
    "risk_m1_amt_rate",
    "risk_m1_order_rate",
    "risk_m3_amt_rate",
    "risk_m3_order_rate",
    "risk_fpd7_order_rate",
    "risk_fpd30_amt_rate",
    "risk_ever_overdue_order_rate",
    "risk_roll_m0_m1_rate",
    "risk_roll_m1_m2_rate",
    "risk_vintage_mob3_m1_amt",
    "risk_vintage_mob3_loan_amt",
    "risk_vintage_mob3_m1_rate",
    "risk_vintage_mob6_m1_amt",
    "risk_vintage_mob6_loan_amt",
    "risk_vintage_mob6_m1_rate",
    "repay_principal_amt",
    "repay_ontime_inst_cnt",
    "repay_due_inst_cnt",
    "repay_ontime_inst_rate",
    "repay_early_settle_order_rate",
    "repay_early_settle_amt",
    "repay_extension_order_rate",
    "repay_extension_amt",
    "coll_entry_principal_amt",
    "coll_recovered_principal_amt",
    "coll_recovery_amt_rate",
    "coll_recovered_case_cnt",
    "coll_entry_case_cnt",
    "coll_recovery_case_rate",
    "coll_entry_order_rate",
    "coll_ptp_kept_cnt",
    "coll_ptp_mature_cnt",
    "coll_ptp_kept_rate",
    "coll_call_connected_cnt",
    "coll_call_completed_cnt",
    "coll_call_connect_rate",
    "rev_loan_weighted_rate_amt",
    "rev_loan_weighted_annual_rate",
    "rev_upfront_fee_amt",
    "rev_repay_charge_amt",
    "rev_settle_penalty_amt",
    "rev_coupon_subsidy_amt",
    "rev_all_in_charge_rate",
    "rev_coupon_subsidy_rate",
}


def verify_metrics(conn, catalog_path=METRIC_REFERENCE_V2_PATH):
    catalog = json.loads(Path(catalog_path).read_text())
    params = metric_sql_parameters(catalog["business_period"])
    metrics = catalog["metrics"]
    require(len(metrics) == 95, "参考指标数必须为 95")
    require(Counter(item["metric_type"] for item in metrics) == {"atomic": 52, "composite": 43},
            "指标须包含 52 个原子指标和 43 个复合指标")
    require(Counter(item["domain"] for item in metrics) == METRICS_BY_DOMAIN, "指标业务域覆盖不符")
    require(set(catalog["conflict_groups"]) == CONFLICT_GROUPS, "必须定义 11 组冲突口径")
    require({item["metric_id"] for item in metrics} == EXPECTED_METRIC_IDS, "指标 ID 重复或清单不符")
    columns = table_columns(conn)
    fields = {f"{table}.{row[1]}" for table, info in columns.items() for row in info}
    values = {}
    conflicts = Counter()
    for item in metrics:
        label = item.get("metric_id", "unknown")
        require(not label.startswith("v2_") and re.fullmatch(r"[a-z][a-z0-9_]*_(?:cnt|amt|rate)", label),
                f"{label} 指标 ID 不符合命名规范")
        if item["metric_type"] == "atomic":
            require(item["aggregation"] in {"COUNT", "COUNT_DISTINCT", "SUM"}, f"{label} 原子聚合方式无效")
        require(METRIC_FIELDS <= item.keys(), f"{label} 缺少指标定义字段")
        require(all(item[field] for field in METRIC_FIELDS - {"conflict_group"}), f"{label} 存在空指标定义")
        require(set(item["primary_tables"]) <= set(columns), f"{label} 引用了无效业务表")
        require(item["default_time_field"] in fields, f"{label} 默认时间字段无效")
        if item["conflict_group"]:
            require(item["conflict_group"] in CONFLICT_GROUPS, f"{label} 冲突分组无效")
            conflicts[item["conflict_group"]] += 1
        result = conn.execute(item["reference_sql"], params).fetchall()
        require(len(result) == 1 and len(result[0]) == 1, f"{label} 未返回单值")
        value = result[0][0]
        require(isinstance(value, (int, float)) and math.isfinite(value) and value > 0, f"{label} 返回非正数或无效数值 {value}")
        require(item["answer_type"] in ("scalar_number", "scalar_rate"), f"{label} 答案类型错误")
        if item["answer_type"] == "scalar_rate":
            require(0 < value <= 1 and item["unit"] == "%", f"{label} 比率或单位异常")
        expected = item.get("reference_value")
        require(type(expected) in (int, float) and math.isfinite(expected) and expected > 0,
                f"{label} 缺少有效的实库参考值")
        require(math.isclose(value, expected, rel_tol=1e-13, abs_tol=1e-13),
                f"{label} 结果 {value} 与实库参考值 {expected} 偏离")
        values[label] = value
    require(set(conflicts) == CONFLICT_GROUPS and min(conflicts.values()) >= 2, "冲突分组缺少双口径")
    for first, second in METRIC_RATE_PAIRS:
        gap = abs(values[first] - values[second])
        require(gap > .01, f"{first} 与 {second} 只相差 {gap:.2%}，须超过 1 个百分点")
    return values


def compare_event_month(before, event, after):
    require(before > 0 and after > 0, "事件对比缺少有效邻月基准")
    baseline = (before + after) / 2
    return {"previous_month": before, "event_month": event, "next_month": after,
            "adjacent_average": baseline,
            "change_vs_previous_month": event / before - 1,
            "change_vs_adjacent_average": event / baseline - 1}


def verify_loan_decision_regime(conn):
    loan = REGIME_ADJUSTMENTS["loan_decision"]
    params = {**loan, "start": loan["month"] + "-01"}
    monthly = conn.execute("""
        SELECT substr(disbursement_time,1,7) month, COUNT(*), SUM(disbursed_amount),
               SUM(region=:region AND channel=:channel),
               SUM(CASE WHEN region=:region AND channel=:channel THEN disbursed_amount ELSE 0 END)
        FROM dwd_loan_application
        WHERE loan_status='disbursed' AND disbursement_time >= date(:start, '-1 month')
          AND disbursement_time < date(:start, '+2 months')
        GROUP BY month ORDER BY month
    """, params).fetchall()
    require(len(monthly) == 3 and monthly[1][0] == loan["month"], "放款事件缺少邻月数据")
    measures = {}
    for name, total, target in zip(("count", "amount"), (1, 2), (3, 4)):
        full = compare_event_month(*(row[total] for row in monthly))
        sliced = compare_event_month(*(row[target] for row in monthly))
        control = compare_event_month(*(row[total] - row[target] for row in monthly))
        require(full["change_vs_adjacent_average"] <= -.12, f"全量放款 {name} 下降不足 {full}")
        require(sliced["change_vs_adjacent_average"] <= -.50, f"放款目标分组 {name} 下降不足 {sliced}")
        tolerance = .15 if name == "count" else .20
        require(abs(control["change_vs_adjacent_average"]) <= tolerance,
                f"其余大区渠道放款 {name} 未保持平稳 {control}")
        require(sliced["adjacent_average"] - sliced["event_month"]
                >= .65 * (full["adjacent_average"] - full["event_month"]),
                f"放款 {name} 下滑未集中在目标大区渠道")
        measures[name] = {"full": full, "target": sliced, "control": control}

    monthly_decisions = conn.execute("""
        SELECT substr(apply_time,1,7) month, AVG(decision_status='approved'),
               1.0 * SUM(loan_status='cancelled') / NULLIF(SUM(decision_status='approved'), 0)
        FROM dwd_loan_application
        WHERE region=:region AND channel=:channel AND apply_time >= date(:start, '-1 month')
          AND apply_time < date(:start, '+2 months')
        GROUP BY month ORDER BY month
    """, params).fetchall()
    require(len(monthly_decisions) == 3 and monthly_decisions[1][0] == loan["month"],
            "审批分组缺少邻月数据")
    before, event, after = monthly_decisions
    require(event[1] < (before[1] + after[1]) / 2 - .12, "目标分组审批通过率下降不足")
    require(event[2] > 3 * (before[2] + after[2]) / 2, "目标分组批后取消率提升不足")

    credit_counts = conn.execute("""
        SELECT COUNT(*), SUM(region=:region AND channel=:channel)
        FROM dwd_credit_application
        WHERE apply_time >= date(:start, '-1 month') AND apply_time < date(:start, '+2 months')
        GROUP BY substr(apply_time,1,7) ORDER BY substr(apply_time,1,7)
    """, params).fetchall()
    require(len(credit_counts) == 3, "授信进件缺少邻月数据")
    before, event, after = credit_counts
    require(all(.90 <= event[0] / neighbor[0] <= 1.10 for neighbor in (before, after)),
            f"全量授信进件未保持平稳 {credit_counts}")
    credit_ratio = event[1] / ((before[1] + after[1]) / 2)
    require(.80 <= credit_ratio <= 1.20, "对应授信进件未保持平稳")
    return {"count_decline": -measures["count"]["target"]["change_vs_adjacent_average"],
            "amount_decline": -measures["amount"]["target"]["change_vs_adjacent_average"],
            "credit_volume_ratio": credit_ratio, "disbursements": measures,
            "credit_application_count": compare_event_month(before[0], event[0], after[0])}


def verify_acquisition_regime(conn):
    acquisition = REGIME_ADJUSTMENTS["acquisition"]
    rates = conn.execute("""
        WITH cohorts AS (
            SELECT l.loan_apply_id, COALESCE(l.campaign_id = :campaign, 0) adjusted,
                   cb.bureau_score, cb.hard_inquiry_cnt_3m, l.risk_grade, l.disbursed_amount,
                   date(l.disbursement_time, 'start of month', '+4 months', '-1 day') observed_date
            FROM dwd_loan_application l
            JOIN dwd_credit_application c USING(credit_apply_id)
            JOIN dwd_credit_bureau_snapshot cb USING(bureau_snapshot_id)
            JOIN dwd_user_city_level_hist h ON h.user_id=l.user_id
                AND date(l.disbursement_time)>=h.valid_from AND date(l.disbursement_time)<h.valid_to
            WHERE l.loan_status='disbursed' AND l.channel=:channel AND l.product_type=:product
                AND l.is_first_loan=1 AND h.city_level IN ('third','other')
                AND date(l.disbursement_time, 'start of month', '+4 months', '-1 day') <= :as_of
        ), observations AS (
            SELECT c.*, MAX(CASE WHEN p.installment_no=1 THEN p.overdue_days ELSE 0 END) first_dpd,
                   MAX(COALESCE(CASE WHEN p.extension_date > c.observed_date THEN p.original_due_date END, p.due_date)
                            < date(c.observed_date, '-30 days')
                       AND (p.paid_date IS NULL OR p.paid_date > c.observed_date)) m1_loan,
                   SUM(CASE
                       WHEN COALESCE(CASE WHEN p.extension_date > c.observed_date THEN p.original_due_date END, p.due_date)
                            < date(c.observed_date, '-30 days')
                            AND (p.paid_date IS NULL OR p.paid_date > c.observed_date)
                       THEN MAX(0.0, p.principal_due - CASE
                            WHEN p.partial_paid_date IS NOT NULL AND p.partial_paid_date <= c.observed_date
                            THEN p.partial_paid_principal ELSE 0.0 END)
                       ELSE 0.0 END) m1_unpaid_principal
            FROM cohorts c JOIN dwd_repay_schedule p USING(loan_apply_id) GROUP BY c.loan_apply_id
        )
        SELECT adjusted, COUNT(*), AVG(first_dpd>7),
               SUM((first_dpd>30)*disbursed_amount)/SUM(disbursed_amount),
               SUM(m1_unpaid_principal)/SUM(disbursed_amount),
               AVG(bureau_score<600), AVG(hard_inquiry_cnt_3m>=6), AVG(risk_grade IN ('C','D')),
               AVG(m1_loan)
        FROM observations GROUP BY adjusted ORDER BY adjusted
    """, {"campaign": acquisition["campaign"], "channel": acquisition["channel"],
          "product": acquisition["product_type"], "as_of": AS_OF.isoformat()}).fetchall()
    require(len(rates) == 2 and min(row[1] for row in rates) >= 100, "客群对比的成熟样本不足")
    baseline, adjusted = rates
    relative = [adjusted[index] / baseline[index] for index in (2, 3, 4)]
    mob3_loan_ratio = adjusted[8] / baseline[8]
    require(all(2.2 <= value <= 2.8 for value in (*relative, mob3_loan_ratio)),
            f"客群 FPD7/FPD30/MOB3 M1+ 相对水平不符 {relative}, loan_ratio={mob3_loan_ratio}")
    require(adjusted[5] > .70 and adjusted[6] > .70 and adjusted[7] > .75, "客群征信、硬查询及风险等级分布不符")
    require(all(adjusted[index] > baseline[index] + .25 for index in (5, 6, 7)), "客群风险驱动因素差异不足")
    invalid_segment = scalar(conn, """
        SELECT COUNT(*) FROM dwd_loan_application l JOIN dwd_user_city_level_hist h ON h.user_id=l.user_id
            AND date(l.disbursement_time)>=h.valid_from AND date(l.disbursement_time)<h.valid_to
        WHERE l.loan_status='disbursed' AND l.campaign_id=:campaign AND (
            date(l.disbursement_time) NOT BETWEEN :start AND :end OR l.channel<>:channel
            OR l.product_type<>:product OR l.is_first_loan<>1 OR h.city_level NOT IN ('third','other'))
    """, {"campaign": acquisition["campaign"], "channel": acquisition["channel"],
          "product": acquisition["product_type"], "start": acquisition["start"], "end": acquisition["end"]})
    require(invalid_segment == 0, "活动归因放款与定义的新客群不符")

    return {"fpd7_ratio": relative[0], "fpd30_amount_ratio": relative[1],
            "mob3_m1_ratio": relative[2], "mob3_m1_loan_ratio": mob3_loan_ratio}


def verify_collection_regime(conn):
    collection = REGIME_ADJUSTMENTS["collection"]
    # 先按案件汇总外呼与承诺，避免多次外呼重复计入案件和本金。
    rows = conn.execute("""
        WITH cases AS (
            SELECT *, substr(entry_date,1,7) month, (entry_bucket=:bucket AND agency_code=:agency) target
            FROM dwd_coll_case
            WHERE entry_date >= date(:start, '-1 month') AND entry_date < date(:start, '+2 months')
        ), calls AS (
            SELECT case_id, COUNT(*) attempts, SUM(connected_flag) connected
            FROM dwd_coll_action JOIN cases USING(case_id)
            WHERE contact_channel='phone' GROUP BY case_id
        ), promises AS (
            SELECT case_id, COUNT(*) mature, SUM(ptp_status='broken') broken
            FROM dwd_coll_ptp JOIN cases USING(case_id)
            WHERE promise_due_date <= :as_of AND ptp_status IN ('kept', 'partial', 'broken') GROUP BY case_id
        ), scopes(scope) AS (VALUES ('full'), ('target'), ('control'))
        SELECT scope, month,
               1.0 * SUM(connected) / SUM(attempts),
               SUM(recovered_principal) / SUM(entry_principal),
               AVG(case_status='recovered' AND close_flag=1),
               1.0 * SUM(broken) / SUM(mature)
        FROM cases CROSS JOIN scopes LEFT JOIN calls USING(case_id) LEFT JOIN promises USING(case_id)
        WHERE scope='full' OR (scope='target' AND target) OR (scope='control' AND NOT target)
        GROUP BY scope, month ORDER BY scope, month
    """, {**collection, "start": collection["month"] + "-01", "as_of": AS_OF.isoformat()}).fetchall()
    measures = {}
    names = ("phone_connection", "principal_recovery", "case_recovery", "ptp_broken")
    for scope in ("full", "target", "control"):
        monthly = [row for row in rows if row[0] == scope]
        require(len(monthly) == 3 and monthly[1][1] == collection["month"]
                and all(rate is not None for row in monthly for rate in row[2:]),
                f"催收 {scope} 分组缺少邻月样本或有效比率")
        measures[scope] = {name: compare_event_month(*rates)
                           for name, rates in zip(names, zip(*(row[2:] for row in monthly)))}

    for name in names[:3]:
        full = measures["full"][name]["change_vs_adjacent_average"]
        sliced = measures["target"][name]["change_vs_adjacent_average"]
        require(full <= -.10, f"全量催收 {name} 降幅不足 {full:.2%}")
        require(sliced <= -.45, f"目标催收分组 {name} 降幅不足 {sliced:.2%}")

    full_broken = measures["full"]["ptp_broken"]
    target_broken = measures["target"]["ptp_broken"]
    require(full_broken["change_vs_adjacent_average"] >= .10
            or full_broken["event_month"] - full_broken["adjacent_average"] >= .05,
            f"全量 PTP 爽约率升幅不足 {full_broken}")
    require(target_broken["event_month"] - target_broken["adjacent_average"] >= .20,
            f"目标催收分组 PTP 爽约率升幅不足 {target_broken}")
    for name, values in measures["control"].items():
        change = values["change_vs_adjacent_average"]
        require(abs(change) <= .15, f"其余账龄和机构的 {name} 未保持平稳 {change:+.2%}")
    region_share = scalar(conn, """
        SELECT AVG(region IN ('south_china','west_china'))
        FROM dwd_coll_case WHERE agency_code=? AND entry_bucket=?
    """, (collection["agency"], collection["bucket"]))
    require(region_share > .60, "委外机构主要承接区域不符")
    return measures


def verify_regimes(conn):
    return {"loan_decision": verify_loan_decision_regime(conn),
            "acquisition": verify_acquisition_regime(conn),
            "collection": verify_collection_regime(conn)}


def database_fingerprint(path):
    result = {}
    with closing(connect_readonly(path)) as conn:
        for table, columns in table_columns(conn).items():
            primary_key = [row[1] for row in sorted(columns, key=lambda row: row[5]) if row[5]]
            require(primary_key, f"{table} 缺少主键")
            key_indexes = [next(index for index, column in enumerate(columns) if column[1] == name) for name in primary_key]
            key_digest, row_digest = hashlib.sha256(), hashlib.sha256()
            sums = [0 for _ in columns]
            count = 0
            for row in conn.execute(f"SELECT * FROM {table} ORDER BY {', '.join(primary_key)}"):
                row_digest.update(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode())
                key_digest.update(json.dumps([row[index] for index in key_indexes], separators=(",", ":")).encode())
                for index, value in enumerate(row):
                    if isinstance(value, (int, float)):
                        sums[index] += value
                count += 1
            result[table] = {"rows": count, "primary_keys": key_digest.hexdigest(), "rows_sha256": row_digest.hexdigest(),
                             "numeric_sums": [round(value, 6) for value in sums]}
    return result


def verify_reproducibility(database):
    published = database_fingerprint(database)
    with tempfile.TemporaryDirectory(prefix=".v2_verify_", dir=Path(database).resolve().parent) as directory:
        first = Path(directory) / "first.db"
        second = Path(directory) / "second.db"
        generate_database(first)
        generate_database(second)
        first_fingerprint = database_fingerprint(first)
        second_fingerprint = database_fingerprint(second)
        require(first_fingerprint == second_fingerprint == published, "固定种子的表行数、主键、全行和聚合校验和不一致")
    return len(published)


def verify_database(database=DB_V2_PATH, catalog=METRIC_REFERENCE_V2_PATH, reproducibility=True):
    database = Path(database)
    with closing(connect_readonly(database)) as conn:
        fields, counts = verify_schema(conn, database)
        verify_histories(conn)
        late_rate = verify_data_quality(conn)
        verify_detail(conn)
        pending = verify_pending_applications(conn)
        gaps = verify_daily_summary(conn)
        vintage_count = verify_vintage(conn)
        metrics = verify_metrics(conn, catalog)
        regimes = verify_regimes(conn)
        collection_counts = verify_collection_cutoff(conn)
    reproduced = verify_reproducibility(database) if reproducibility else None
    return {"tables": len(counts), "fields": fields, "table_rows": counts, "bytes": database.stat().st_size,
            "late_rate": late_rate, "daily_summary": gaps, "vintage_groups": vintage_count,
            "metrics": len(metrics), "regime_measures": regimes, "reproduced_tables": reproduced,
            "pending_applications": pending, "monthly_collection_cases": collection_counts,
            "metric_rate_comparisons": [
                {first: metrics[first], second: metrics[second], "gap": abs(metrics[first] - metrics[second])}
                for first, second in METRIC_RATE_PAIRS
            ]}


def main(argv=None):
    parser = argparse.ArgumentParser(description="独立核验 v2 数据、指标 SQL 和确定性复现")
    parser.add_argument("--db", type=Path, default=DB_V2_PATH)
    parser.add_argument("--metrics", type=Path, default=METRIC_REFERENCE_V2_PATH)
    args = parser.parse_args(argv)
    try:
        result = verify_database(args.db, args.metrics)
    except (VerificationError, sqlite3.Error, OSError, KeyError, TypeError) as error:
        parser.exit(1, f"v2 核验失败 {error}\n")
    print("v2 全部核验通过")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
