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

from project_paths import DB_V2_PATH, METRIC_REFERENCE_V2_PATH


TABLE_ROWS = {
    "user": (6000, 6000),
    "user_tag": (6000, 6000),
    "product_config": (6, 6),
    "pricing_tier_config": (48, 48),
    "marketing_campaign": (36, 36),
    "coupon_grant": (8500, 9500),
    "channel_acquisition_cost": (2920, 2920),
    "credit_application": (13500, 14500),
    "credit_bureau_snapshot": (13500, 14500),
    "loan_application": (11500, 12500),
    "repayment_plan": (70000, 85000),
    "early_settlement": (1000, 1400),
    "loan_extension": (500, 800),
    "collection_case": (4500, 6000),
    "collection_action": (18000, 22000),
    "promise_to_pay": (3500, 4500),
}
METRICS_BY_DOMAIN = {
    "获客营销": 6, "授信准入": 6, "放款规模": 7, "存量与资产质量": 9,
    "账龄迁徙": 4, "还款结清展期": 6, "催收作业": 5, "收益与定价": 3,
}
CONFLICT_GROUPS = {
    "delinquency_grain", "first_payment_default", "conversion_grain",
    "collection_recovery_grain", "customer_risk_asof",
}
METRIC_FIELDS = {
    "metric_id", "name", "domain", "unit", "answer_type", "department_owner",
    "conflict_group", "business_definition", "default_time_field", "primary_tables", "reference_sql",
}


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
    require(column_count >= 330, f"字段数不足 330，实际 {column_count}")
    require(15_000_000 <= database.stat().st_size <= 35_000_000, "SQLite 文件大小须为 15–35 MB")
    require(scalar(conn, "PRAGMA integrity_check") == "ok", "SQLite 完整性检查失败")
    require(conn.execute("PRAGMA foreign_key_check").fetchone() is None, "存在无效外键")

    counts = {name: scalar(conn, f"SELECT COUNT(*) FROM {name}") for name in columns}
    for name, (lower, upper) in TABLE_ROWS.items():
        require(lower <= counts[name] <= upper, f"{name} 行数 {counts[name]} 不在 {lower}–{upper} 范围")
    require(all(counts.values()), "存在空业务表")
    require(counts["credit_application"] == counts["credit_bureau_snapshot"], "授信与征信快照未一一对应")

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
        ("user_risk_level_hist", .55, .65, "risk_level"),
        ("user_city_level_hist", .30, .35, "city_level"),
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
                FROM {table} h JOIN user u USING (user_id)
            )
            SELECT COUNT(*) FROM history
            WHERE valid_to <> COALESCE(next_start, '9999-12-31')
                OR is_current <> (next_start IS NULL) OR row_count > 3
                OR (is_current AND {level} <> current_level)
                OR (prior_level IS NULL AND registered <> valid_from) OR prior_level = {level}
        """)
        require(failures == 0, f"{table} 存在 {failures} 行失效边界、空档、重叠或维度错误")
        covered = scalar(conn, f"SELECT COUNT(*) FROM {table} WHERE is_current = 1")
        require(covered == scalar(conn, "SELECT COUNT(*) FROM user"), f"{table} 缺少当前用户版本")

    require(scalar(conn, """
        SELECT COUNT(*) FROM user_risk_level_hist
        WHERE risk_level NOT IN ('A','B','C','D') OR risk_tier_code <> instr('ABCD', risk_level)
    """) == 0, "风险等级与档位编码不一致")
    require(scalar(conn, """
        SELECT AVG(1.0 * (c.risk_grade = h.risk_level))
        FROM credit_application c JOIN user_risk_level_hist h ON h.user_id = c.user_id
          AND date(c.apply_time) >= h.valid_from AND date(c.apply_time) < h.valid_to
    """) >= .83, "审批等级与申请时点拉链未保持高相关")


def verify_data_quality(conn):
    for field, pattern in SCHEMA_METADATA["masked_fields"].items():
        table, column = field.split(".")
        mask = re.compile(pattern)
        require(all(mask.fullmatch(value or "") for (value,) in conn.execute(f"SELECT {column} FROM {table}")),
                f"{field} 存在非合成脱敏值")
    invalid_contacts = scalar(conn, """
        SELECT COUNT(*) FROM collection_action a JOIN collection_case c USING(case_id) JOIN user u USING(user_id)
        WHERE a.contact_phone_masked <> u.phone_masked
    """)
    require(invalid_contacts == 0, "催收联系人掩码与关联用户不一致")

    for table, column, bounds in (
        ("user_city_level_hist", "city_code", (.03, .05)),
        ("credit_bureau_snapshot", "bureau_score", (.02, .04)),
    ):
        share = scalar(conn, f"SELECT AVG(1.0 * ({column} IS NULL)) FROM {table}")
        require(bounds[0] <= share <= bounds[1], f"{table}.{column} 空值占比异常 {share:.2%}")
    require(scalar(conn, """
        SELECT COUNT(*) FROM loan_application
        WHERE (loan_amt IS NULL) <> (apply_time >= '2025-09-01')
    """) == 0, "旧借款金额未按终止日期留空")
    for table, column, values in (
        ("user", "gender", ("Male", "女")),
        ("user_tag", "preferred_channel", ("APP", "小程序")),
        ("collection_action", "action_type", ("PHONE", "短信", "IN_APP")),
    ):
        placeholders = ", ".join("?" for _ in values)
        share = scalar(conn, f"SELECT AVG(1.0 * ({column} IN ({placeholders}))) FROM {table}", values)
        require(.008 <= share <= .022, f"{table}.{column} 脏枚举比例异常 {share:.2%}")
    require(scalar(conn, """
        SELECT COUNT(*) FROM marketing_campaign WHERE channel_code <> lower(channel_code)
    """) > 0, "活动渠道缺少大小写质量样本")
    late_rate = scalar(conn, """
        SELECT AVG(1.0 * (julianday(etl_load_time)
            - julianday(COALESCE(disbursement_time, cancel_time, decision_time)) >= 1))
        FROM loan_application
    """)
    extreme_lag = scalar(conn, """
        SELECT COUNT(*) FROM loan_application
        WHERE julianday(etl_load_time) - julianday(COALESCE(disbursement_time, cancel_time, decision_time)) >= 4
    """)
    require(.02 <= late_rate <= .04 and extreme_lag == 0, f"借款迟到比例或延迟范围异常 {late_rate:.2%}")
    return late_rate


def verify_detail(conn):
    for table, field in (
        ("user", "register_time"), ("credit_application", "apply_time"),
        ("loan_application", "apply_time"), ("loan_application", "disbursement_time"),
        ("channel_acquisition_cost", "stat_date"),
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
            SELECT stat_date FROM channel_acquisition_cost GROUP BY stat_date HAVING COUNT(*) <> 4
        )
    """) == 0, "投放事实未覆盖每天四个注册渠道")

    credit_errors = scalar(conn, """
        SELECT COUNT(*) FROM credit_application c JOIN credit_bureau_snapshot b USING (bureau_snapshot_id)
        JOIN user u ON u.user_id = c.user_id
        WHERE c.user_id <> b.user_id OR b.snapshot_time > c.apply_time OR u.register_time > c.apply_time
           OR (c.credit_status = 'approved') <> (c.approved_amount > 0) OR c.approved_amount > c.apply_amount
           OR (c.credit_status = 'pending') <> (c.decision_time IS NULL)
           OR b.hard_inquiry_cnt_3m > b.hard_inquiry_cnt_6m
    """)
    require(credit_errors == 0, f"授信和征信事实有 {credit_errors} 行不一致")
    loan_errors = scalar(conn, """
        SELECT COUNT(*) FROM loan_application l
        JOIN credit_application c USING (credit_apply_id) JOIN pricing_tier_config p ON p.pricing_id = l.pricing_id
        WHERE l.user_id <> c.user_id OR l.product_id <> c.product_id OR c.credit_status <> 'approved'
           OR l.apply_time < c.decision_time OR date(l.apply_time) > c.limit_valid_to
           OR l.product_id <> p.product_id OR l.risk_grade <> p.risk_level
           OR date(l.apply_time) < p.effective_from OR date(l.apply_time) >= p.effective_to
           OR l.annual_interest_rate <> p.annual_interest_rate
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
        SELECT COUNT(*) FROM loan_application
        WHERE substr(fund_arrival_time, 1, 7) <> substr(disbursement_time, 1, 7)
    """) > 0, "缺少跨月到账事实")
    require(scalar(conn, """
        SELECT COUNT(*) FROM (
            SELECT c.credit_apply_id FROM credit_application c JOIN loan_application l USING(credit_apply_id)
            WHERE l.loan_status IN ('approved', 'disbursed')
            GROUP BY c.credit_apply_id HAVING SUM(l.loan_amount) > MAX(c.approved_amount) + .005
        )
    """) == 0, "同一授信的累计支用超过获批额度")
    require(scalar(conn, """
        SELECT COUNT(*) FROM (
            SELECT credit_apply_id FROM loan_application WHERE loan_status = 'disbursed'
            GROUP BY credit_apply_id HAVING COUNT(*) > 1 AND COUNT(DISTINCT channel) > 1
        )
    """) > 0, "缺少授信一次多次跨渠道支用实例")
    require(scalar(conn, """
        SELECT COUNT(*) FROM (
            SELECT l.user_id FROM loan_application l JOIN user u USING (user_id)
            WHERE l.loan_status = 'disbursed' GROUP BY l.user_id
            HAVING SUM(is_first_loan) <> 1 OR MIN(disbursement_time) <> MAX(u.first_loan_time)
                OR MIN(disbursement_time) <> MAX(CASE WHEN is_first_loan = 1 THEN disbursement_time END)
        )
    """) == 0, "首贷标识与真实首贷时点不匹配")

    schedules = scalar(conn, """
        WITH plans AS (
            SELECT loan_apply_id, COUNT(*) n, MIN(installment_no) first, MAX(installment_no) last, SUM(principal_due) principal
            FROM repayment_plan GROUP BY loan_apply_id
        )
        SELECT COUNT(*) FROM loan_application l LEFT JOIN plans p USING (loan_apply_id)
        WHERE (l.loan_status = 'disbursed' AND (
                p.n IS NULL OR p.n <> l.term_months OR p.first <> 1 OR p.last <> l.term_months
                OR ABS(p.principal - l.disbursed_amount) > .005))
           OR (l.loan_status <> 'disbursed' AND p.n IS NOT NULL)
    """)
    require(schedules == 0, f"有 {schedules} 笔借款的应还期数或本金未与放款对齐")

    as_of = AS_OF.isoformat()
    repayment_errors = scalar(conn, """
        SELECT COUNT(*) FROM repayment_plan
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
    require(scalar(conn, "SELECT COUNT(DISTINCT repayment_status) FROM repayment_plan") == 5, "缺少指定还款状态")
    verify_servicing(conn, as_of)


def verify_servicing(conn, as_of):
    checks = {
        "提前结清": """
            SELECT COUNT(*) FROM early_settlement e
            JOIN loan_application l USING(loan_apply_id)
            JOIN product_config cfg ON cfg.product_id = l.product_id
            WHERE cfg.allow_early_settle <> 1 OR e.user_id <> l.user_id
               OR date(e.settlement_time) > :as_of OR e.request_time > e.settlement_time
               OR ABS(e.total_settled_amt - e.remaining_principal - e.early_settle_penalty) > .005
               OR e.remaining_installments <> (
                    SELECT COUNT(*) FROM repayment_plan p
                    WHERE p.loan_apply_id = e.loan_apply_id AND p.repayment_status = 'settled_early'
                      AND p.paid_date = date(e.settlement_time))
               OR ABS(e.remaining_principal - (
                    SELECT SUM(p.paid_principal) FROM repayment_plan p
                    WHERE p.loan_apply_id = e.loan_apply_id AND p.repayment_status = 'settled_early')) > .005
               OR EXISTS (
                    SELECT 1 FROM repayment_plan p WHERE p.loan_apply_id = e.loan_apply_id
                    AND (p.paid_date IS NULL OR p.paid_date > date(e.settlement_time)))
        """,
        "展期": """
            SELECT COUNT(*) FROM loan_extension e
            JOIN loan_application l USING(loan_apply_id)
            JOIN product_config cfg ON cfg.product_id = l.product_id
            WHERE cfg.allow_extension <> 1 OR e.user_id <> l.user_id OR date(e.effective_time) > :as_of
               OR e.request_time > e.effective_time
               OR e.orig_maturity_date >= e.new_maturity_date
               OR e.new_maturity_date <> (SELECT MAX(p.due_date) FROM repayment_plan p WHERE p.loan_apply_id = e.loan_apply_id)
               OR EXISTS (
                   SELECT 1 FROM repayment_plan p WHERE p.loan_apply_id = e.loan_apply_id
                     AND ((p.installment_no >= e.first_extended_installment) <> (p.extension_date IS NOT NULL)
                         OR (p.extension_date IS NOT NULL AND (
                             p.extension_date <> date(e.effective_time) OR p.due_date <= p.original_due_date))))
        """,
        "催收回款": """
            SELECT COUNT(*) FROM collection_case c
            JOIN repayment_plan p USING(repayment_id)
            JOIN loan_application l ON l.loan_apply_id = c.loan_apply_id
            WHERE p.loan_apply_id <> c.loan_apply_id OR c.user_id <> l.user_id OR c.region <> l.region
               OR c.entry_date > :as_of OR c.entry_dpd <> julianday(c.entry_date) - julianday(p.due_date)
               OR c.entry_dpd < 31 OR p.overdue_days < c.entry_dpd OR c.entry_principal <> p.principal_due
               OR c.recovered_principal <> p.paid_principal OR c.recovered_principal > c.entry_principal
               OR c.recovered_total_amt < c.recovered_principal OR c.recovered_date <> COALESCE(p.paid_date, p.partial_paid_date)
               OR (c.recovered_principal > 0) <> (c.recovered_date IS NOT NULL)
               OR (c.close_flag = 1) <> (c.close_date IS NOT NULL) OR c.close_date > :as_of
        """,
        "催收动作": """
            SELECT COUNT(*) FROM collection_action a JOIN collection_case c USING(case_id)
            WHERE date(a.action_time) NOT BETWEEN c.entry_date AND :as_of
               OR date(a.action_time) > c.close_date
               OR (a.connected_flag = 1 AND a.contact_channel <> 'phone')
        """,
        "承诺还款": """
            SELECT COUNT(*) FROM promise_to_pay p
            JOIN collection_case c USING (case_id) JOIN collection_action a USING (action_id)
            WHERE p.user_id <> c.user_id OR a.case_id <> c.case_id OR date(a.action_time) <> p.promise_date
               OR p.promise_date > :as_of OR p.actual_paid_date > :as_of OR p.promise_due_date < p.promise_date
               OR p.actual_paid_amount <> c.recovered_total_amt
               OR (p.ptp_status IN ('kept','partial')) <> (p.actual_paid_date IS NOT NULL)
               OR (p.ptp_status = 'broken' AND (p.promise_due_date >= :as_of OR p.actual_paid_amount > 0))
        """,
        "核销用券": """
            SELECT COUNT(*) FROM coupon_grant g
            LEFT JOIN loan_application l USING (loan_apply_id)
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
        for row in conn.execute("SELECT * FROM dws_daily_loan_summary")
    }
    expected = {}
    def entry(day, channel, product, region):
        key = (day, channel, product, region)
        if key not in expected:
            expected[key] = [0] * 12
        return expected[key]

    for row in conn.execute("""
        SELECT date(apply_time), channel, product_type, region, credit_status, apply_amount, approved_amount
        FROM credit_application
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
        FROM loan_application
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
        FROM loan_application
        WHERE booking_load_time <= datetime(date(booking_time), '+1 day', '+6 hours')
          AND (loan_status = 'disbursed' OR etl_load_time > datetime(date(booking_time), '+1 day', '+6 hours'))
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
        SELECT COUNT(*), SUM(disbursed_amount) FROM loan_application WHERE loan_status = 'disbursed'
    """).fetchone()
    summary_count, summary_amount = conn.execute("""
        SELECT SUM(disbursed_cnt), SUM(disbursed_amt) FROM dws_daily_loan_summary
    """).fetchone()
    count_gap = abs(summary_count / detail_count - 1)
    amount_gap = abs(summary_amount / detail_amount - 1)
    require(.004 <= count_gap <= .009, f"明细/日报笔数差异异常 {count_gap:.3%}")
    require(.004 <= amount_gap <= .009, f"明细/日报金额差异异常 {amount_gap:.3%}")
    require(scalar(conn, """
        SELECT COUNT(*) FROM loan_application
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
        FROM repayment_plan ORDER BY loan_apply_id, installment_no
    """):
        plans[row[0]].append(row[1:])
    expected = {}
    for loan_id, funded_at, product, grade, amount in conn.execute("""
        SELECT loan_apply_id, disbursement_time, product_type, risk_grade, disbursed_amount
        FROM loan_application WHERE loan_status = 'disbursed' ORDER BY loan_apply_id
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
    actual = {tuple(row[:4]): tuple(row[4:-1]) for row in conn.execute("SELECT * FROM dws_monthly_vintage_risk")}
    require(actual.keys() == expected.keys(), "Vintage 的 cohort/MOB/产品/风险分组不符")
    for key, values in expected.items():
        require(actual[key][0] == values[0], f"Vintage {key} 观测日期错误")
        require(all(abs(a - b) < .005 for a, b in zip(actual[key][1:], values[1:])), f"Vintage {key} 与逐笔还款重算不符")
    return len(expected)


EXPECTED_METRIC_VALUES = {
    "v2_registered_users": 6000.0,
    "v2_channel_click_rate": 0.068936,
    "v2_registration_acquisition_cost": 726.24,
    "v2_credit_funding_conversion_users": 0.938693,
    "v2_coupon_redemption_rate": 0.072667,
    "v2_campaign_funded_users": 769.0,
    "v2_credit_applications": 14040.0,
    "v2_credit_approval_rate": 0.823798,
    "v2_approved_credit_amount": 163337200.0,
    "v2_credit_funding_conversion_applications": 0.776855,
    "v2_credit_high_risk_at_application": 0.412963,
    "v2_credit_high_risk_current": 0.457764,
    "v2_loan_applications": 12000.0,
    "v2_disbursed_count": 10680.0,
    "v2_disbursed_amount": 67129300.0,
    "v2_net_arrival_amount": 66202020.91,
    "v2_average_disbursed_ticket": 6285.51,
    "v2_first_time_borrowers": 4624.0,
    "v2_dws_disbursed_amount": 66747800.0,
    "v2_fpd7_loan_rate": 0.160542,
    "v2_fpd30_amount_rate": 0.076148,
    "v2_m1_plus_principal_rate": 0.201097,
    "v2_m1_plus_loan_rate": 0.425,
    "v2_m3_plus_principal_rate": 0.164434,
    "v2_m3_plus_loan_rate": 0.361607,
    "v2_outstanding_principal": 13601316.77,
    "v2_overdue_principal": 2840974.59,
    "v2_ever_delinquent_rate": 0.599244,
    "v2_roll_m0_to_m1": 0.03916,
    "v2_roll_m1_to_m2": 0.836433,
    "v2_vintage_mob3_m1_principal_rate": 0.021379,
    "v2_vintage_mob6_m1_principal_rate": 0.041978,
    "v2_principal_repaid": 53527983.23,
    "v2_installment_on_time_rate": 0.800993,
    "v2_early_settlement_loan_rate": 0.120914,
    "v2_early_settlement_amount": 3469713.27,
    "v2_extension_loan_rate": 0.072238,
    "v2_extension_amount": 1902333.7,
    "v2_collection_recovery_principal_rate": 0.438542,
    "v2_collection_recovery_case_rate": 0.34818,
    "v2_loan_collection_entry_rate": 0.208842,
    "v2_ptp_kept_rate": 0.367372,
    "v2_collection_call_connection_rate": 0.568411,
    "v2_disbursement_weighted_annual_rate": 0.147535,
    "v2_realized_all_in_charge_rate": 0.058333,
    "v2_coupon_subsidy_rate": 0.000394,
}


def verify_metrics(conn, catalog_path=METRIC_REFERENCE_V2_PATH):
    catalog = json.loads(Path(catalog_path).read_text())
    metrics = catalog["metrics"]
    require(len(metrics) == 46, "参考指标数必须为 46")
    require(Counter(item["domain"] for item in metrics) == METRICS_BY_DOMAIN, "指标业务域覆盖不符")
    require(set(catalog["conflict_groups"]) == CONFLICT_GROUPS, "必须定义 5 组部门冲突口径")
    require(len({item["metric_id"] for item in metrics}) == 46, "指标 ID 重复")
    columns = table_columns(conn)
    fields = {f"{table}.{row[1]}" for table, info in columns.items() for row in info}
    values = {}
    conflicts = Counter()
    for item in metrics:
        label = item.get("metric_id", "unknown")
        require(METRIC_FIELDS <= item.keys(), f"{label} 缺少指标定义字段")
        require(all(item[field] for field in METRIC_FIELDS - {"conflict_group"}), f"{label} 存在空指标定义")
        require(set(item["primary_tables"]) <= set(columns), f"{label} 引用了无效业务表")
        require(item["default_time_field"] in fields, f"{label} 默认时间字段无效")
        if item["conflict_group"]:
            require(item["conflict_group"] in CONFLICT_GROUPS, f"{label} 冲突分组无效")
            conflicts[item["conflict_group"]] += 1
        result = conn.execute(item["reference_sql"]).fetchall()
        require(len(result) == 1 and len(result[0]) == 1, f"{label} 未返回单值")
        value = result[0][0]
        require(isinstance(value, (int, float)) and math.isfinite(value) and value > 0, f"{label} 返回非正数或无效数值 {value}")
        require(item["answer_type"] in ("scalar_number", "scalar_rate"), f"{label} 答案类型错误")
        if item["answer_type"] == "scalar_rate":
            require(0 < value <= 1 and item["unit"] == "%", f"{label} 比率或单位异常")
        expected = EXPECTED_METRIC_VALUES.get(label)
        require(expected is not None, f"{label} 缺少基准预期值")
        tolerance = 1e-4 if item["answer_type"] == "scalar_rate" else 0.01
        require(abs(float(value) - expected) <= tolerance, f"{label} 结果 {value} 与基准值 {expected} 偏离")
        values[label] = value
    require(set(conflicts) == CONFLICT_GROUPS and min(conflicts.values()) >= 2, "冲突分组缺少双口径")
    return values


def verify_regimes(conn):
    loan = REGIME_ADJUSTMENTS["loan_decision"]
    period = loan["month"]
    monthly = conn.execute("""
        SELECT substr(apply_time,1,7) month, COUNT(*), AVG(decision_status='approved'),
               AVG(loan_status='cancelled'), SUM(loan_status='disbursed'), SUM(disbursed_amount)
        FROM loan_application
        WHERE region=? AND channel=? AND substr(apply_time,1,7) BETWEEN
            strftime('%Y-%m', ? || '-01', '-1 month') AND strftime('%Y-%m', ? || '-01', '+1 month')
        GROUP BY month ORDER BY month
    """, (loan["region"], loan["channel"], period, period)).fetchall()
    require(len(monthly) == 3 and monthly[1][0] == period, "决策分组缺少邻月数据")
    before, adjusted, after = monthly
    count_drop = 1 - adjusted[4] / ((before[4] + after[4]) / 2)
    amount_drop = 1 - adjusted[5] / ((before[5] + after[5]) / 2)
    require(.50 <= count_drop <= .65 and .50 <= amount_drop <= .65, "决策分组放款变化幅度不符")
    require(adjusted[2] < (before[2] + after[2]) / 2 - .12, "审批通过率下降不足")
    require(adjusted[3] > 3 * (before[3] + after[3]) / 2, "借款取消率提升不足")
    credit_counts = [
        row[0] for row in conn.execute("""
            SELECT COUNT(*) FROM credit_application
            WHERE region=? AND channel=? AND substr(apply_time,1,7) BETWEEN
                strftime('%Y-%m', ? || '-01', '-1 month') AND strftime('%Y-%m', ? || '-01', '+1 month')
            GROUP BY substr(apply_time,1,7) ORDER BY substr(apply_time,1,7)
        """, (loan["region"], loan["channel"], period, period))
    ]
    credit_ratio = credit_counts[1] / ((credit_counts[0] + credit_counts[2]) / 2)
    require(.80 <= credit_ratio <= 1.20, "对应授信进件未保持平稳")
    controls = conn.execute("""
        SELECT substr(apply_time,1,7), SUM(loan_status='disbursed'), SUM(disbursed_amount)
        FROM loan_application WHERE NOT (region=? AND channel=?)
          AND substr(apply_time,1,7) BETWEEN strftime('%Y-%m', ? || '-01', '-1 month')
                                              AND strftime('%Y-%m', ? || '-01', '+1 month')
        GROUP BY substr(apply_time,1,7) ORDER BY substr(apply_time,1,7)
    """, (loan["region"], loan["channel"], period, period)).fetchall()
    require(.85 <= controls[1][1] / ((controls[0][1] + controls[2][1]) / 2) <= 1.15, "其余渠道大区放款笔数不平稳")
    require(.80 <= controls[1][2] / ((controls[0][2] + controls[2][2]) / 2) <= 1.20, "其余渠道大区放款金额不平稳")

    acquisition = REGIME_ADJUSTMENTS["acquisition"]
    rates = conn.execute("""
        WITH cohorts AS (
            SELECT l.loan_apply_id, COALESCE(l.campaign_id = :campaign, 0) adjusted,
                   cb.bureau_score, cb.hard_inquiry_cnt_3m, l.risk_grade, l.disbursed_amount,
                   date(l.disbursement_time, 'start of month', '+4 months', '-1 day') observed_date
            FROM loan_application l
            JOIN credit_application c USING(credit_apply_id)
            JOIN credit_bureau_snapshot cb USING(bureau_snapshot_id)
            JOIN user_city_level_hist h ON h.user_id=l.user_id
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
            FROM cohorts c JOIN repayment_plan p USING(loan_apply_id) GROUP BY c.loan_apply_id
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
        SELECT COUNT(*) FROM loan_application l JOIN user_city_level_hist h ON h.user_id=l.user_id
            AND date(l.disbursement_time)>=h.valid_from AND date(l.disbursement_time)<h.valid_to
        WHERE l.loan_status='disbursed' AND l.campaign_id=:campaign AND (
            date(l.disbursement_time) NOT BETWEEN :start AND :end OR l.channel<>:channel
            OR l.product_type<>:product OR l.is_first_loan<>1 OR h.city_level NOT IN ('third','other'))
    """, {"campaign": acquisition["campaign"], "channel": acquisition["channel"],
          "product": acquisition["product_type"], "start": acquisition["start"], "end": acquisition["end"]})
    require(invalid_segment == 0, "活动归因放款与定义的新客群不符")

    collection = REGIME_ADJUSTMENTS["collection"]
    recovery = conn.execute("""
        SELECT substr(entry_date,1,7)=:period adjusted, COUNT(*),
               SUM(recovered_principal)/SUM(entry_principal)
        FROM collection_case
        WHERE agency_code=:agency AND entry_bucket=:bucket
          AND entry_date >= date(:period || '-01', '-3 months')
          AND entry_date < date(:period || '-01', '+4 months')
        GROUP BY adjusted ORDER BY adjusted
    """, {"period": collection["month"], "agency": collection["agency"], "bucket": collection["bucket"]}).fetchall()
    connections = conn.execute("""
        SELECT substr(c.entry_date,1,7)=:period adjusted, AVG(a.connected_flag)
        FROM collection_case c JOIN collection_action a USING(case_id)
        WHERE c.agency_code=:agency AND c.entry_bucket=:bucket AND a.contact_channel='phone'
          AND c.entry_date >= date(:period || '-01', '-3 months')
          AND c.entry_date < date(:period || '-01', '+4 months')
        GROUP BY adjusted ORDER BY adjusted
    """, {"period": collection["month"], "agency": collection["agency"], "bucket": collection["bucket"]}).fetchall()
    promises = conn.execute("""
        SELECT substr(c.entry_date,1,7)=:period adjusted, AVG(p.ptp_status='broken')
        FROM collection_case c JOIN promise_to_pay p USING(case_id)
        WHERE c.agency_code=:agency AND c.entry_bucket=:bucket
          AND c.entry_date >= date(:period || '-01', '-3 months')
          AND c.entry_date < date(:period || '-01', '+4 months')
        GROUP BY adjusted ORDER BY adjusted
    """, {"period": collection["month"], "agency": collection["agency"], "bucket": collection["bucket"]}).fetchall()
    require(len(recovery) == len(connections) == len(promises) == 2, "催收分组缺少对比样本")
    require(.30 <= recovery[0][2] <= .46 and .15 <= recovery[1][2] <= .25, "入催批次的催回率水平不符")
    require(connections[1][1] < connections[0][1] * .55, "对应外呼接通率下降不足")
    require(promises[1][1] > promises[0][1] + .20, "对应承诺爽约率上升不足")
    region_share = scalar(conn, """
        SELECT AVG(region IN ('south_china','west_china'))
        FROM collection_case WHERE agency_code=? AND entry_bucket=?
    """, (collection["agency"], collection["bucket"]))
    require(region_share > .60, "委外机构主要承接区域不符")
    return {
        "loan_decision": {"count_decline": count_drop, "amount_decline": amount_drop, "credit_volume_ratio": credit_ratio},
        "acquisition": {"fpd7_ratio": relative[0], "fpd30_amount_ratio": relative[1], "mob3_m1_ratio": relative[2]},
        "collection": {"baseline_recovery": recovery[0][2], "period_recovery": recovery[1][2],
                       "baseline_connection": connections[0][1], "period_connection": connections[1][1],
                       "baseline_broken": promises[0][1], "period_broken": promises[1][1]},
    }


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
        gaps = verify_daily_summary(conn)
        vintage_count = verify_vintage(conn)
        metrics = verify_metrics(conn, catalog)
        regimes = verify_regimes(conn)
    reproduced = verify_reproducibility(database) if reproducibility else None
    return {"tables": len(counts), "fields": fields, "table_rows": counts, "bytes": database.stat().st_size,
            "late_rate": late_rate, "daily_summary": gaps, "vintage_groups": vintage_count,
            "metrics": len(metrics), "regime_measures": regimes, "reproduced_tables": reproduced}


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
