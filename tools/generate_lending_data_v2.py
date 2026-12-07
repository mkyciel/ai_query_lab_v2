"""Generate the v2 synthetic lending warehouse with a fixed observation date."""

from __future__ import annotations

import argparse
import calendar
import os
import random
import sqlite3
import sys
import tempfile
from bisect import bisect_right
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime, time, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from project_paths import DB_V2_PATH, DEFAULT_AS_OF

SEED = 20261203
START_DATE = date(2025, 1, 1)
END_DATE = date(2026, 12, 31)
PENDING_START = END_DATE.replace(month=11, day=1)
AS_OF = date.fromisoformat(DEFAULT_AS_OF)
OPEN_END = date(9999, 12, 31)
CHANNELS = ("app", "h5", "mini_program", "partner_api")
CHANNEL_WEIGHTS = (26, 19, 12, 43)
REGIONS = ("east_china", "north_china", "south_china", "west_china")
RISK_LEVELS = ("A", "B", "C", "D")
CITY_LEVELS = ("first", "second", "third", "other")

REGIME_ADJUSTMENTS = {
    "loan_decision": {
        "month": "2025-10", "region": "east_china", "channel": "partner_api",
        "approval_probability": 0.52, "cancellation_probability": 0.49,
    },
    "acquisition": {
        "start": "2026-03-01", "end": "2026-04-30", "campaign": "CMP202603_SPRING_H5",
        "channel": "h5", "product_type": "installment", "city_levels": ("third", "other"),
        "monthly_applications": 168, "delinquency_multiplier": 2.68, "first_delinquency_multiplier": 2.24,
    },
    "collection": {
        "month": "2026-08", "bucket": "M2", "agency": "agency_b",
        "connection_probability": 0.12,
        "recovery_multiplier": 0.78,
    },
}

SCHEMA = {
    "dwd_user_info": """
        user_id INTEGER PRIMARY KEY, register_time TEXT NOT NULL, gender TEXT NOT NULL, age INTEGER NOT NULL,
        city_level TEXT NOT NULL, region TEXT NOT NULL, channel TEXT NOT NULL, risk_level TEXT NOT NULL,
        phone_masked TEXT NOT NULL, id_card_masked TEXT NOT NULL, bank_card_masked TEXT NOT NULL,
        email_masked TEXT NOT NULL, reg_dt_legacy TEXT, reg_source_old TEXT, init_risk_tier_v1 INTEGER,
        user_status TEXT NOT NULL, register_device TEXT NOT NULL, register_city_code TEXT,
        first_credit_time TEXT, first_loan_time TEXT, etl_load_time TEXT NOT NULL
    """,
    "dwd_user_risk_level_hist": """
        user_id INTEGER NOT NULL REFERENCES dwd_user_info, valid_from TEXT NOT NULL, valid_to TEXT NOT NULL,
        is_current INTEGER NOT NULL CHECK (is_current IN (0,1)), risk_level TEXT NOT NULL,
        risk_tier_code INTEGER NOT NULL, risk_score INTEGER NOT NULL, model_score_v1 INTEGER,
        eval_source TEXT NOT NULL, change_reason TEXT NOT NULL, model_version TEXT NOT NULL,
        decision_version INTEGER NOT NULL, review_channel TEXT, review_date TEXT NOT NULL,
        etl_load_time TEXT NOT NULL, PRIMARY KEY (user_id, valid_from), CHECK (valid_from < valid_to)
    """,
    "dwd_user_city_level_hist": """
        user_id INTEGER NOT NULL REFERENCES dwd_user_info, valid_from TEXT NOT NULL, valid_to TEXT NOT NULL,
        is_current INTEGER NOT NULL CHECK (is_current IN (0,1)), city_level TEXT NOT NULL,
        city_tier_old INTEGER, city_code TEXT, city_name TEXT NOT NULL, province_name TEXT NOT NULL,
        region TEXT NOT NULL, location_source TEXT NOT NULL, change_reason TEXT NOT NULL,
        geo_version TEXT NOT NULL, etl_load_time TEXT NOT NULL,
        PRIMARY KEY (user_id, valid_from), CHECK (valid_from < valid_to)
    """,
    "dwd_user_tag": """
        user_id INTEGER PRIMARY KEY REFERENCES dwd_user_info, lifecycle_stage TEXT NOT NULL, credit_intent_tag TEXT NOT NULL,
        preferred_channel TEXT NOT NULL, is_repeat_borrower INTEGER NOT NULL, repeat_loan_cnt INTEGER NOT NULL,
        high_value_flag INTEGER NOT NULL, price_sensitive_flag INTEGER NOT NULL, coupon_responder_flag INTEGER NOT NULL,
        risk_warning_flag INTEGER NOT NULL, marketing_opt_in INTEGER NOT NULL, app_active_days_30d INTEGER NOT NULL,
        last_login_time TEXT NOT NULL, rfm_segment TEXT NOT NULL, tag_version TEXT NOT NULL, legacy_segment_code TEXT,
        snapshot_date TEXT NOT NULL, etl_load_time TEXT NOT NULL
    """,
    "dim_loan_product": """
        product_id TEXT PRIMARY KEY, product_name TEXT NOT NULL, product_type TEXT NOT NULL,
        interest_method TEXT NOT NULL, repayment_method TEXT NOT NULL, min_term_months INTEGER NOT NULL,
        max_term_months INTEGER NOT NULL, min_amount REAL NOT NULL, max_amount REAL NOT NULL,
        base_annual_interest_rate REAL NOT NULL, allow_early_settle INTEGER NOT NULL, allow_extension INTEGER NOT NULL,
        legacy_prod_flag INTEGER, effective_from TEXT NOT NULL, effective_to TEXT NOT NULL,
        currency TEXT NOT NULL, product_status TEXT NOT NULL, upfront_fee_share REAL NOT NULL
    """,
    "dim_loan_pricing_tier": """
        pricing_id INTEGER PRIMARY KEY, product_id TEXT NOT NULL REFERENCES dim_loan_product,
        risk_level TEXT NOT NULL, effective_from TEXT NOT NULL, effective_to TEXT NOT NULL,
        annual_interest_rate REAL NOT NULL, apr_pct_legacy REAL, service_fee_rate REAL NOT NULL,
        penalty_daily_rate REAL NOT NULL, early_settle_fee_rate REAL NOT NULL, extension_fee_rate REAL NOT NULL,
        min_amount REAL NOT NULL, max_amount REAL NOT NULL, fee_rounding_rule TEXT NOT NULL,
        config_version TEXT NOT NULL, approval_date TEXT NOT NULL, etl_load_time TEXT NOT NULL,
        UNIQUE (product_id, risk_level, effective_from)
    """,
    "dim_mkt_campaign": """
        campaign_id TEXT PRIMARY KEY, campaign_name TEXT NOT NULL, channel_code TEXT NOT NULL,
        campaign_type TEXT NOT NULL, start_date TEXT NOT NULL, end_date TEXT NOT NULL,
        product_id TEXT REFERENCES dim_loan_product, target_region TEXT, target_segment TEXT NOT NULL,
        budget_amount REAL NOT NULL, actual_spend REAL NOT NULL, campaign_cost_v1 REAL,
        reached_users INTEGER NOT NULL, clicked_users INTEGER NOT NULL, attributed_credit_users INTEGER NOT NULL,
        attributed_loan_users INTEGER NOT NULL, campaign_status TEXT NOT NULL, etl_load_time TEXT NOT NULL
    """,
    "dwd_mkt_coupon_grant": """
        coupon_id INTEGER PRIMARY KEY, campaign_id TEXT NOT NULL REFERENCES dim_mkt_campaign,
        user_id INTEGER NOT NULL REFERENCES dwd_user_info, loan_apply_id INTEGER REFERENCES dwd_loan_application,
        coupon_type TEXT NOT NULL, grant_time TEXT NOT NULL, claim_time TEXT, redeem_time TEXT, expire_time TEXT NOT NULL,
        coupon_status TEXT NOT NULL, face_value REAL NOT NULL, min_loan_amount REAL NOT NULL,
        actual_subsidy_amt REAL NOT NULL, subsidy_amt_est REAL, subsidy_bearer TEXT NOT NULL,
        issue_channel TEXT NOT NULL, etl_load_time TEXT NOT NULL
    """,
    "dws_mkt_channel_cost_daily": """
        stat_date TEXT NOT NULL, channel TEXT NOT NULL, impressions INTEGER NOT NULL, clicks INTEGER NOT NULL,
        installs INTEGER NOT NULL, registered_users INTEGER NOT NULL, first_credit_users INTEGER NOT NULL,
        first_loan_users INTEGER NOT NULL, ad_spend REAL NOT NULL, channel_fee REAL NOT NULL,
        total_cost REAL NOT NULL, est_cost_legacy REAL, attributed_campaigns INTEGER NOT NULL,
        currency TEXT NOT NULL, etl_load_time TEXT NOT NULL, PRIMARY KEY (stat_date, channel)
    """,
    "dwd_credit_bureau_snapshot": """
        bureau_snapshot_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES dwd_user_info,
        snapshot_time TEXT NOT NULL, bureau_score INTEGER, score_v1_legacy INTEGER, bureau_risk_tier TEXT NOT NULL,
        hard_inquiry_cnt_3m INTEGER NOT NULL, hard_inquiry_cnt_6m INTEGER NOT NULL, external_debt_balance REAL NOT NULL,
        max_overdue_days_24m INTEGER NOT NULL, blacklist_hit_flag INTEGER NOT NULL, fraud_hit_flag INTEGER NOT NULL,
        open_loan_count INTEGER NOT NULL, credit_card_utilization REAL NOT NULL, total_credit_limit REAL NOT NULL,
        report_vendor TEXT NOT NULL, report_version TEXT NOT NULL, resume_flag INTEGER NOT NULL, etl_load_time TEXT NOT NULL
    """,
    "dwd_credit_application": """
        credit_apply_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES dwd_user_info,
        channel TEXT NOT NULL, product_type TEXT NOT NULL, product_id TEXT NOT NULL REFERENCES dim_loan_product,
        campaign_id TEXT REFERENCES dim_mkt_campaign, bureau_snapshot_id INTEGER NOT NULL UNIQUE REFERENCES dwd_credit_bureau_snapshot,
        apply_time TEXT NOT NULL, apply_amount REAL NOT NULL, approved_amount REAL NOT NULL,
        credit_status TEXT NOT NULL, risk_grade TEXT NOT NULL, reject_reason TEXT, decision_time TEXT,
        region TEXT NOT NULL, source_channel_old TEXT, submit_ts TEXT, credit_amt_legacy REAL,
        credit_limit_v1 REAL, approve_time_legacy TEXT, etl_load_time TEXT NOT NULL,
        decision_mode TEXT NOT NULL, limit_valid_to TEXT
    """,
    "dwd_loan_application": """
        loan_apply_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES dwd_user_info,
        credit_apply_id INTEGER NOT NULL REFERENCES dwd_credit_application, channel TEXT NOT NULL,
        product_type TEXT NOT NULL, product_id TEXT NOT NULL REFERENCES dim_loan_product,
        campaign_id TEXT REFERENCES dim_mkt_campaign, pricing_id INTEGER NOT NULL REFERENCES dim_loan_pricing_tier,
        apply_time TEXT NOT NULL, loan_amount REAL NOT NULL, term_months INTEGER NOT NULL,
        annual_interest_rate REAL NOT NULL, loan_status TEXT NOT NULL, decision_status TEXT NOT NULL,
        decision_time TEXT, disbursement_time TEXT, disbursed_amount REAL NOT NULL, service_fee REAL NOT NULL,
        upfront_fee REAL NOT NULL, principal_amt_v2 REAL NOT NULL, actual_transfer_amt REAL NOT NULL,
        fund_arrival_time TEXT, loan_amt REAL, source_channel_old TEXT, apr_pct_legacy REAL,
        risk_grade TEXT NOT NULL, orig_risk_grade_old TEXT, region TEXT NOT NULL, etl_load_time TEXT NOT NULL,
        is_first_loan INTEGER NOT NULL, booking_time TEXT, booking_load_time TEXT,
        booked_amount REAL NOT NULL, cancel_time TEXT
    """,
    "dwd_repay_schedule": """
        repayment_id INTEGER PRIMARY KEY, loan_apply_id INTEGER NOT NULL REFERENCES dwd_loan_application,
        installment_no INTEGER NOT NULL, original_due_date TEXT, due_date TEXT NOT NULL,
        principal_due REAL NOT NULL, principal_amt REAL, interest_due REAL NOT NULL, fee_due REAL NOT NULL,
        penalty_due REAL NOT NULL, total_due REAL NOT NULL, paid_date TEXT, paid_principal REAL NOT NULL,
        paid_interest REAL NOT NULL, paid_fee REAL NOT NULL, paid_penalty REAL NOT NULL, repayment_status TEXT NOT NULL,
        pay_status_v1 TEXT, overdue_days INTEGER NOT NULL, delinquency_bucket TEXT NOT NULL, etl_load_time TEXT NOT NULL,
        partial_paid_date TEXT, partial_paid_principal REAL NOT NULL, extension_date TEXT,
        UNIQUE (loan_apply_id, installment_no)
    """,
    "dwd_repay_early_settlement": """
        settlement_id INTEGER PRIMARY KEY, loan_apply_id INTEGER NOT NULL UNIQUE REFERENCES dwd_loan_application,
        user_id INTEGER NOT NULL REFERENCES dwd_user_info, request_time TEXT NOT NULL, settlement_time TEXT NOT NULL,
        remaining_principal REAL NOT NULL, early_settle_penalty REAL NOT NULL, waived_interest REAL NOT NULL,
        waived_fee REAL NOT NULL, total_settled_amt REAL NOT NULL, settle_amt_raw REAL,
        settle_channel TEXT NOT NULL, settlement_status TEXT NOT NULL, remaining_installments INTEGER NOT NULL,
        etl_load_time TEXT NOT NULL
    """,
    "dwd_repay_loan_extension": """
        extension_id INTEGER PRIMARY KEY, loan_apply_id INTEGER NOT NULL UNIQUE REFERENCES dwd_loan_application,
        user_id INTEGER NOT NULL REFERENCES dwd_user_info, request_time TEXT NOT NULL, effective_time TEXT NOT NULL,
        orig_maturity_date TEXT NOT NULL, new_maturity_date TEXT NOT NULL, extended_months INTEGER NOT NULL,
        extended_principal REAL NOT NULL, extension_fee REAL NOT NULL, extension_status TEXT NOT NULL,
        first_extended_installment INTEGER NOT NULL, extension_channel TEXT NOT NULL, etl_load_time TEXT NOT NULL
    """,
    "dwd_coll_case": """
        case_id INTEGER PRIMARY KEY, loan_apply_id INTEGER NOT NULL REFERENCES dwd_loan_application,
        repayment_id INTEGER NOT NULL UNIQUE REFERENCES dwd_repay_schedule, user_id INTEGER NOT NULL REFERENCES dwd_user_info,
        entry_date TEXT NOT NULL, entry_dpd INTEGER NOT NULL, entry_bucket TEXT NOT NULL,
        entry_principal REAL NOT NULL, entry_total_amt REAL NOT NULL, overdue_amt_legacy REAL,
        queue_type TEXT NOT NULL, agency_code TEXT NOT NULL, region TEXT NOT NULL, case_status TEXT NOT NULL,
        close_flag INTEGER NOT NULL, close_date TEXT, recovered_principal REAL NOT NULL,
        recovered_total_amt REAL NOT NULL, recovered_date TEXT, etl_load_time TEXT NOT NULL
    """,
    "dwd_coll_action": """
        action_id INTEGER PRIMARY KEY, case_id INTEGER NOT NULL REFERENCES dwd_coll_case,
        action_time TEXT NOT NULL, action_type TEXT NOT NULL, contact_phone_masked TEXT NOT NULL,
        connected_flag INTEGER NOT NULL, call_duration_sec INTEGER NOT NULL, action_result TEXT NOT NULL,
        contact_role TEXT NOT NULL, action_sequence INTEGER NOT NULL, action_status TEXT NOT NULL,
        contact_channel TEXT NOT NULL, worker_code TEXT NOT NULL, follow_up_date TEXT, etl_load_time TEXT NOT NULL
    """,
    "dwd_coll_ptp": """
        ptp_id INTEGER PRIMARY KEY, case_id INTEGER NOT NULL UNIQUE REFERENCES dwd_coll_case,
        action_id INTEGER NOT NULL REFERENCES dwd_coll_action, user_id INTEGER NOT NULL REFERENCES dwd_user_info,
        promise_date TEXT NOT NULL, promise_due_date TEXT NOT NULL, promised_amount REAL NOT NULL,
        actual_paid_date TEXT, actual_paid_amount REAL NOT NULL, ptp_status TEXT NOT NULL,
        ptp_channel TEXT NOT NULL, currency TEXT NOT NULL, promised_principal REAL NOT NULL,
        promise_source TEXT NOT NULL, etl_load_time TEXT NOT NULL
    """,
    "dws_loan_summary_daily": """
        stat_date TEXT NOT NULL, biz_channel TEXT NOT NULL, product_type TEXT NOT NULL, region TEXT NOT NULL,
        credit_application_cnt INTEGER NOT NULL, credit_approved_cnt INTEGER NOT NULL,
        credit_apply_amt REAL NOT NULL, credit_approved_amt REAL NOT NULL, loan_application_cnt INTEGER NOT NULL,
        loan_approved_cnt INTEGER NOT NULL, loan_cancelled_cnt INTEGER NOT NULL, disbursed_cnt INTEGER NOT NULL,
        disbursed_amt REAL NOT NULL, net_arrival_amt REAL NOT NULL, service_fee_amt REAL NOT NULL,
        new_borrower_cnt INTEGER NOT NULL, run_cutoff_time TEXT NOT NULL, etl_load_time TEXT NOT NULL,
        PRIMARY KEY (stat_date, biz_channel, product_type, region)
    """,
    "dws_risk_vintage_monthly": """
        cohort_month TEXT NOT NULL, mob INTEGER NOT NULL CHECK (mob BETWEEN 1 AND 12),
        product_type TEXT NOT NULL, risk_grade TEXT NOT NULL, observed_date TEXT NOT NULL,
        loan_cnt INTEGER NOT NULL, disbursed_amt REAL NOT NULL, outstanding_principal REAL NOT NULL,
        fpd7_eligible_cnt INTEGER NOT NULL, fpd7_cnt INTEGER NOT NULL,
        fpd30_eligible_amt REAL NOT NULL, fpd30_amt REAL NOT NULL, m1_plus_cnt INTEGER NOT NULL,
        m1_plus_principal REAL NOT NULL, m3_plus_cnt INTEGER NOT NULL, m3_plus_principal REAL NOT NULL,
        ever_overdue_cnt INTEGER NOT NULL, etl_load_time TEXT NOT NULL,
        PRIMARY KEY (cohort_month, mob, product_type, risk_grade)
    """,
}

# The first field in each group is the current business field.
SCHEMA_METADATA = {
    "confusion_groups": (
        ("registration_time", "dwd_user_info.register_time", "dwd_user_info.reg_dt_legacy"),
        ("registration_channel", "dwd_user_info.channel", "dwd_user_info.reg_source_old", "dwd_credit_application.channel", "dwd_loan_application.channel"),
        ("risk_at_different_times", "dwd_user_risk_level_hist.risk_level", "dwd_user_info.risk_level", "dwd_user_info.init_risk_tier_v1", "dwd_loan_application.orig_risk_grade_old"),
        ("risk_model_score", "dwd_user_risk_level_hist.risk_score", "dwd_user_risk_level_hist.model_score_v1"),
        ("city_tier", "dwd_user_city_level_hist.city_level", "dwd_user_city_level_hist.city_tier_old"),
        ("user_segment", "dwd_user_tag.rfm_segment", "dwd_user_tag.legacy_segment_code"),
        ("product_availability", "dim_loan_product.product_status", "dim_loan_product.legacy_prod_flag"),
        ("pricing_annual_rate", "dim_loan_pricing_tier.annual_interest_rate", "dim_loan_pricing_tier.apr_pct_legacy"),
        ("campaign_spend", "dim_mkt_campaign.actual_spend", "dim_mkt_campaign.campaign_cost_v1", "dim_mkt_campaign.budget_amount"),
        ("subsidy", "dwd_mkt_coupon_grant.actual_subsidy_amt", "dwd_mkt_coupon_grant.subsidy_amt_est", "dwd_mkt_coupon_grant.face_value"),
        ("acquisition_cost", "dws_mkt_channel_cost_daily.total_cost", "dws_mkt_channel_cost_daily.est_cost_legacy", "dws_mkt_channel_cost_daily.ad_spend"),
        ("bureau_score", "dwd_credit_bureau_snapshot.bureau_score", "dwd_credit_bureau_snapshot.score_v1_legacy"),
        ("credit_request_amount", "dwd_credit_application.apply_amount", "dwd_credit_application.credit_amt_legacy"),
        ("credit_limit", "dwd_credit_application.approved_amount", "dwd_credit_application.credit_limit_v1"),
        ("credit_application_time", "dwd_credit_application.apply_time", "dwd_credit_application.submit_ts", "dwd_credit_application.etl_load_time"),
        ("credit_decision_time", "dwd_credit_application.decision_time", "dwd_credit_application.approve_time_legacy"),
        ("credit_source", "dwd_credit_application.channel", "dwd_credit_application.source_channel_old"),
        ("loan_request_amount", "dwd_loan_application.loan_amount", "dwd_loan_application.loan_amt"),
        ("loan_source", "dwd_loan_application.channel", "dwd_loan_application.source_channel_old"),
        ("loan_annual_rate", "dwd_loan_application.annual_interest_rate", "dwd_loan_application.apr_pct_legacy"),
        ("funded_and_arrival_amount", "dwd_loan_application.disbursed_amount", "dwd_loan_application.principal_amt_v2", "dwd_loan_application.actual_transfer_amt", "dwd_loan_application.booked_amount"),
        ("funded_and_arrival_time", "dwd_loan_application.disbursement_time", "dwd_loan_application.fund_arrival_time", "dwd_loan_application.etl_load_time"),
        ("installment_principal", "dwd_repay_schedule.principal_due", "dwd_repay_schedule.principal_amt", "dwd_repay_schedule.paid_principal"),
        ("installment_status", "dwd_repay_schedule.repayment_status", "dwd_repay_schedule.pay_status_v1"),
        ("installment_dates", "dwd_repay_schedule.due_date", "dwd_repay_schedule.original_due_date", "dwd_repay_schedule.paid_date"),
        ("settlement_amount", "dwd_repay_early_settlement.total_settled_amt", "dwd_repay_early_settlement.settle_amt_raw"),
        ("collection_entry_exposure", "dwd_coll_case.entry_total_amt", "dwd_coll_case.overdue_amt_legacy", "dwd_coll_case.entry_principal"),
        ("collection_recovery_amount", "dwd_coll_case.recovered_total_amt", "dwd_coll_case.recovered_principal"),
    ),
    "legacy_fields": (
        "dwd_user_info.reg_dt_legacy", "dwd_user_info.reg_source_old", "dwd_user_info.init_risk_tier_v1", "dwd_user_risk_level_hist.model_score_v1",
        "dwd_user_city_level_hist.city_tier_old", "dwd_user_tag.legacy_segment_code", "dim_loan_product.legacy_prod_flag",
        "dim_loan_pricing_tier.apr_pct_legacy", "dim_mkt_campaign.campaign_cost_v1", "dwd_mkt_coupon_grant.subsidy_amt_est",
        "dws_mkt_channel_cost_daily.est_cost_legacy", "dwd_credit_bureau_snapshot.score_v1_legacy",
        "dwd_credit_application.source_channel_old", "dwd_credit_application.submit_ts", "dwd_credit_application.credit_amt_legacy",
        "dwd_credit_application.credit_limit_v1", "dwd_credit_application.approve_time_legacy", "dwd_loan_application.loan_amt",
        "dwd_loan_application.source_channel_old", "dwd_loan_application.apr_pct_legacy", "dwd_loan_application.orig_risk_grade_old",
        "dwd_repay_schedule.principal_amt", "dwd_repay_schedule.pay_status_v1", "dwd_repay_early_settlement.settle_amt_raw",
        "dwd_coll_case.overdue_amt_legacy",
    ),
    "masked_fields": {
        "dwd_user_info.phone_masked": r"SIM-PH-\*{6}[0-9]{6}",
        "dwd_user_info.id_card_masked": r"SIM-ID-\*{12}[0-9]{6}",
        "dwd_user_info.bank_card_masked": r"SIM-BC-\*{14}[0-9]{6}",
        "dwd_user_info.email_masked": r"s\*{6}[0-9]{6}@masked\.invalid",
        "dwd_coll_action.contact_phone_masked": r"SIM-PH-\*{6}[0-9]{6}",
    },
}

PRODUCTS = (
    ("P01", "标准现金贷", "cash_loan", 3, 12, 1000, 50000, .126, 1, 1, .65),
    ("P02", "灵活现金贷", "cash_loan", 6, 12, 800, 35000, .138, 1, 1, .75),
    ("P03", "消费分期", "installment", 6, 12, 500, 24000, .108, 1, 1, .35),
    ("P04", "长周期分期", "installment", 9, 15, 1000, 40000, .112, 1, 1, .30),
    ("P05", "循环额度", "credit_line", 6, 12, 1000, 60000, .118, 1, 0, .45),
    ("P06", "小微周转贷", "smb_loan", 9, 18, 3000, 100000, .102, 0, 1, .25),
)
PRODUCT_WEIGHTS = (25, 17, 25, 14, 14, 5)
LOCATIONS = {
    "east_china": (("上海", "上海"), ("杭州", "浙江"), ("绍兴", "浙江"), ("丽水", "浙江")),
    "north_china": (("北京", "北京"), ("天津", "天津"), ("保定", "河北"), ("张家口", "河北")),
    "south_china": (("广州", "广东"), ("厦门", "福建"), ("汕头", "广东"), ("河源", "广东")),
    "west_china": (("成都", "四川"), ("西安", "陕西"), ("绵阳", "四川"), ("雅安", "四川")),
}


def weighted(rng, values, weights):
    return rng.choices(values, weights=weights, k=1)[0]


def add_months(day, months):
    year, month = divmod(day.year * 12 + day.month - 1 + months, 12)
    return date(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))


def month_end(day):
    return add_months(day.replace(day=1), 1) - timedelta(days=1)


def stamp(day, hour=0, minute=0, second=0):
    return datetime.combine(day, time(hour, minute, second))


def timestamp(value):
    return value.isoformat(sep=" ", timespec="seconds")


def days(start, end):
    return (start + timedelta(days=offset) for offset in range((end - start).days + 1))


def random_day(rng, start, end):
    return start + timedelta(days=rng.randint(0, (end - start).days))


def load_time(rng, event, late_probability=.0):
    if rng.random() < late_probability:
        return timestamp(event + timedelta(days=rng.randint(1, 3), minutes=rng.randint(0, 59)))
    return timestamp(event + timedelta(minutes=rng.randint(5, 90)))


def bucket(dpd):
    if dpd >= 121:
        return "M4+"
    return f"M{max(0, (dpd - 1) // 30)}"


def history_dates(rng, first_day, change_probability, max_changes):
    available_days = (END_DATE - first_day).days
    if not available_days or rng.random() >= change_probability:
        return [first_day]
    count = min(available_days, 2 if max_changes == 2 and rng.random() < .42 else 1)
    offsets = sorted(rng.sample(range(1, available_days + 1), count))
    return [first_day] + [first_day + timedelta(days=offset) for offset in offsets]


def history_at(history, day):
    for row in reversed(history):
        if row["valid_from"] <= day:
            return row
    raise ValueError(f"日期早于维度生效日 {day}")


def location(region, level, rng):
    index = CITY_LEVELS.index(level)
    city, province = LOCATIONS[region][index]
    return {
        "city_code": None if rng.random() < .04 else f"SIM{REGIONS.index(region) + 1}{index + 1:02}",
        "city_name": city, "province_name": province, "region": region,
    }


def generate_users(rng, tables):
    registrations = sorted(
        [random_day(rng, START_DATE, month_end(START_DATE)) for _ in range(950)]
        + [random_day(rng, date(2025, 2, 1), END_DATE) for _ in range(5050)]
    )
    risk_by_user, city_by_user = {}, {}
    for user_id, register_day in enumerate(registrations, 1):
        uid = f"{user_id:06}"
        register_time = stamp(register_day, rng.randint(0, 7), rng.randrange(60))
        gender = weighted(rng, ("male", "female", "unknown"), (48, 48, 4))
        if rng.random() < .015:
            gender = rng.choice(("Male", "女"))
        channel = weighted(rng, CHANNELS, CHANNEL_WEIGHTS)
        risk_dates = history_dates(rng, register_day, .60, 2)
        initial_risk = weighted(rng, RISK_LEVELS, (22, 38, 29, 11))
        risk_level = initial_risk
        risk_rows = []
        for index, (start, end) in enumerate(zip(risk_dates, risk_dates[1:] + [OPEN_END])):
            if index:
                neighbors = [level for level in RISK_LEVELS if level != risk_level]
                risk_level = weighted(
                    rng, neighbors,
                    [4 if abs(RISK_LEVELS.index(level) - RISK_LEVELS.index(risk_level)) == 1 else 1 for level in neighbors],
                )
            tier = RISK_LEVELS.index(risk_level) + 1
            score = rng.randint(725 - tier * 55, 790 - tier * 55)
            risk_rows.append(dict(
                user_id=user_id, valid_from=start.isoformat(), valid_to=end.isoformat(), is_current=int(end == OPEN_END),
                risk_level=risk_level, risk_tier_code=tier, risk_score=score, model_score_v1=score + rng.randint(-20, 25),
                eval_source="onboarding" if index == 0 else rng.choice(("periodic", "behavioral")),
                change_reason="initial" if index == 0 else rng.choice(("usage_update", "payment_history", "bureau_refresh")),
                model_version="risk_2_0" if start.year == 2025 else "risk_2_1", decision_version=index + 1,
                review_channel=channel if index == 0 else None, review_date=start.isoformat(),
                etl_load_time=load_time(rng, stamp(start, 8)),
            ))
        tables["dwd_user_risk_level_hist"].extend(risk_rows)
        risk_by_user[user_id] = risk_rows

        city_dates = history_dates(rng, register_day, .325, 2)
        level = weighted(rng, CITY_LEVELS, (17, 30, 34, 19))
        region = weighted(rng, REGIONS, (53, 15, 19, 13))
        city_rows = []
        for index, (start, end) in enumerate(zip(city_dates, city_dates[1:] + [OPEN_END])):
            reason = "initial"
            if index:
                if rng.random() < .62:
                    region = rng.choice([other for other in REGIONS if other != region])
                    reason = "relocation"
                else:
                    reason = "tier_review"
                level = rng.choice([other for other in CITY_LEVELS if other != level])
            city_rows.append(dict(
                user_id=user_id, valid_from=start.isoformat(), valid_to=end.isoformat(),
                is_current=int(end == OPEN_END), city_level=level, city_tier_old=CITY_LEVELS.index(level) + 1,
                **location(region, level, rng), location_source=rng.choice(("registration", "address_review")),
                change_reason=reason, geo_version=f"geo_{start.year}", etl_load_time=load_time(rng, stamp(start, 8)),
            ))
        tables["dwd_user_city_level_hist"].extend(city_rows)
        city_by_user[user_id] = city_rows
        tables["dwd_user_info"].append(dict(
            user_id=user_id, register_time=timestamp(register_time), gender=gender, age=rng.randint(19, 66),
            city_level=level, region=region, channel=channel, risk_level=risk_level,
            phone_masked=f"SIM-PH-******{uid}", id_card_masked=f"SIM-ID-************{uid}",
            bank_card_masked=f"SIM-BC-**************{uid}", email_masked=f"s******{uid}@masked.invalid",
            reg_dt_legacy=register_day.isoformat(), reg_source_old=channel.upper(),
            init_risk_tier_v1=RISK_LEVELS.index(initial_risk) + 1, user_status="closed" if rng.random() < .025 else "active",
            register_device=rng.choice(("ios", "android", "web")), register_city_code=city_rows[0]["city_code"],
            first_credit_time=None, first_loan_time=None, etl_load_time=load_time(rng, register_time),
        ))
    return registrations, risk_by_user, city_by_user


def generate_products(tables):
    products, prices = {}, {}
    for product_id, name, kind, min_term, max_term, min_amt, max_amt, base, settle, extend, upfront in PRODUCTS:
        products[product_id] = dict(
            product_id=product_id, product_name=name, product_type=kind, interest_method="simple_annual",
            repayment_method="equal_principal", min_term_months=min_term, max_term_months=max_term,
            min_amount=min_amt, max_amount=max_amt, base_annual_interest_rate=base, allow_early_settle=settle,
            allow_extension=extend, legacy_prod_flag=int(kind == "cash_loan"), effective_from=START_DATE.isoformat(),
            effective_to=OPEN_END.isoformat(), currency="CNY", product_status="active", upfront_fee_share=upfront,
        )
        for tier, grade in enumerate(RISK_LEVELS):
            for version, start, end in (
                (1, START_DATE, date(2026, 1, 1)), (2, date(2026, 1, 1), OPEN_END),
            ):
                annual = round(base + tier * .028 - (version - 1) * .004, 5)
                prices[(product_id, grade, version)] = dict(
                    pricing_id=len(prices) + 1, product_id=product_id, risk_level=grade,
                    effective_from=start.isoformat(), effective_to=end.isoformat(), annual_interest_rate=annual,
                    apr_pct_legacy=round(annual * 100, 2), service_fee_rate=round(.013 + tier * .004, 5),
                    penalty_daily_rate=round(.00022 + tier * .00006, 5), early_settle_fee_rate=.011 + tier * .002,
                    extension_fee_rate=.009 + tier * .003, min_amount=min_amt, max_amount=max_amt,
                    fee_rounding_rule="cent_half_up", config_version=f"pricing_{version}",
                    approval_date=(start - timedelta(days=7)).isoformat(), etl_load_time=timestamp(stamp(start, 6)),
                )
    tables["dim_loan_product"].extend(products.values())
    tables["dim_loan_pricing_tier"].extend(prices.values())
    return products, prices


def generate_campaigns(rng, tables):
    adjustment = REGIME_ADJUSTMENTS["acquisition"]
    campaigns = []
    for index in range(35):
        month_start = add_months(START_DATE, index * 24 // 35)
        start = month_start + timedelta(days=rng.randint(0, 9))
        end = min(END_DATE, start + timedelta(days=rng.randint(18, 34)))
        channel = CHANNELS[index % len(CHANNELS)]
        product_id = PRODUCTS[index % len(PRODUCTS)][0] if index % 3 else None
        campaign_id = f"CMP{start:%Y%m}_{index + 1:02}"
        campaigns.append((campaign_id, start, end, channel, product_id, rng.randint(35000, 240000)))
    campaigns.append((
        adjustment["campaign"], date.fromisoformat(adjustment["start"]), date.fromisoformat(adjustment["end"]),
        adjustment["channel"], "P03", 320000,
    ))
    for index, (campaign_id, start, end, channel, product_id, budget) in enumerate(campaigns):
        reached = rng.randint(12000, 100000)
        tables["dim_mkt_campaign"].append(dict(
            campaign_id=campaign_id, campaign_name="春季分期活动" if campaign_id == adjustment["campaign"] else f"渠道活动 {index + 1:02}",
            channel_code=channel.upper() if index in (8, 21) else channel, campaign_type="acquisition" if index % 3 else "retention",
            start_date=start.isoformat(), end_date=end.isoformat(), product_id=product_id, target_region=None,
            target_segment="new_borrower" if campaign_id == adjustment["campaign"] else "eligible",
            budget_amount=budget, actual_spend=round(budget * rng.uniform(.72, 1.03), 2),
            campaign_cost_v1=round(budget * .85, 2), reached_users=reached,
            clicked_users=round(reached * rng.uniform(.04, .16)), attributed_credit_users=0,
            attributed_loan_users=0, campaign_status="completed", etl_load_time=load_time(rng, stamp(end, 20)),
        ))
    by_day_channel = defaultdict(list)
    for campaign_id, start, end, channel, product_id, _ in campaigns[:-1]:
        for day in days(start, end):
            by_day_channel[(day, channel)].append((campaign_id, product_id))
    return by_day_channel


def generate_credit(rng, tables, user, apply_day, risk, city, products, campaigns, entry_route=None, *, pending=False):
    user_id = user["user_id"]
    application_id = len(tables["dwd_credit_application"]) + 1
    channel = user["channel"] if rng.random() < .64 else weighted(rng, CHANNELS, CHANNEL_WEIGHTS)
    product_id = weighted(rng, tuple(products), PRODUCT_WEIGHTS)
    campaign_id = None
    if entry_route:
        channel, product_id = "h5", "P03"
    acquisition = entry_route == "campaign"
    if acquisition:
        campaign_id = REGIME_ADJUSTMENTS["acquisition"]["campaign"]
    elif rng.random() < .40:
        eligible_campaigns = campaigns[(apply_day, channel)]
        if entry_route:
            eligible_campaigns = [item for item in eligible_campaigns if item[1] in (None, product_id)]
        if eligible_campaigns:
            campaign_id, campaign_product = rng.choice(eligible_campaigns)
            product_id = campaign_product or product_id
    application_time = stamp(apply_day, rng.randint(8, 12), rng.randrange(60), rng.randrange(60))
    decision_time = application_time + timedelta(minutes=rng.randint(10, 160))
    start_grade = history_at(risk[user_id], apply_day.isoformat())["risk_level"]
    grade = start_grade
    if acquisition:
        grade = weighted(rng, RISK_LEVELS, (2, 12, 52, 34))
    elif rng.random() < .12:
        neighbors = [choice for choice in RISK_LEVELS if abs(RISK_LEVELS.index(choice) - RISK_LEVELS.index(grade)) == 1]
        grade = rng.choice(neighbors)
    severity = RISK_LEVELS.index(grade)
    score = rng.randint(530, 613) if acquisition else round(rng.gauss(729 - severity * 42, 38))
    score = max(350, min(850, score))
    inquiry = rng.randint(6, 12) if acquisition and rng.random() < .78 else rng.randint(0, 4 + severity)
    bureau_risk = "low" if score >= 680 else "medium" if score >= 600 else "high"
    debt = rng.randrange(severity * 2000, 26000 + severity * 10000, 50)
    blacklist_hit = int(rng.random() < .008 + severity * .007)
    fraud_hit = int(rng.random() < .006)
    tables["dwd_credit_bureau_snapshot"].append(dict(
        bureau_snapshot_id=application_id, user_id=user_id, snapshot_time=timestamp(application_time),
        bureau_score=None if rng.random() < .03 else score, score_v1_legacy=score + rng.randint(-18, 28),
        bureau_risk_tier=bureau_risk, hard_inquiry_cnt_3m=inquiry, hard_inquiry_cnt_6m=inquiry + rng.randint(0, 8),
        external_debt_balance=debt, max_overdue_days_24m=weighted(rng, (0, 10, 29, 47, 78), (60-severity*8, 23, 13, 4+severity*5, 1+severity*3)),
        blacklist_hit_flag=blacklist_hit, fraud_hit_flag=fraud_hit, open_loan_count=rng.randint(0, 2 + severity),
        credit_card_utilization=round(rng.uniform(.05, .99), 4), total_credit_limit=debt + rng.randrange(5000, 65000, 100),
        report_vendor=rng.choice(("bureau_sim_a", "bureau_sim_b")), report_version="2.0", resume_flag=int(inquiry > 0),
        etl_load_time=load_time(rng, application_time),
    ))
    approval = .87 if acquisition else (.93, .87, .81, .70)[severity]
    outcome = rng.random()
    if pending:
        status = "pending"
    elif blacklist_hit or fraud_hit:
        status = "rejected"
    elif outcome < approval:
        status = "approved"
    else:
        status = "rejected"
    product = products[product_id]
    limit_ceiling = min(product["max_amount"], (36000, 30000, 24000, 18500)[severity])
    requested = rng.randrange(max(product["min_amount"] * 3, limit_ceiling // 3 // 100 * 100), limit_ceiling + 1, 100)
    approved = round(requested * rng.uniform(.60, .97), -2) if status == "approved" else 0
    reason = None
    if status == "rejected":
        reason = "bureau_flag" if blacklist_hit or fraud_hit else weighted(
            rng, ("score_policy", "income_verification", "exposure_limit", "incomplete_profile"), (45, 20, 25, 10),
        )
    legacy_credit = apply_day.year == 2025
    submit_ts = timestamp(application_time - timedelta(minutes=rng.randint(0, 7)))
    row = dict(
        credit_apply_id=application_id, user_id=user_id, channel=channel, product_type=product["product_type"],
        product_id=product_id, campaign_id=campaign_id, bureau_snapshot_id=application_id,
        apply_time=timestamp(application_time), apply_amount=requested, approved_amount=approved,
        credit_status=status, risk_grade=grade, reject_reason=reason,
        decision_time=None if status == "pending" else timestamp(decision_time),
        region=history_at(city[user_id], apply_day.isoformat())["region"],
        source_channel_old=channel.upper() if legacy_credit else None, submit_ts=submit_ts if legacy_credit else None,
        credit_amt_legacy=round(requested * 1.025, 2) if legacy_credit else None,
        credit_limit_v1=round(approved * .93, -2) if legacy_credit else None,
        approve_time_legacy=timestamp(decision_time + timedelta(minutes=12)) if legacy_credit and status == "approved" else None,
        etl_load_time=load_time(rng, application_time if status == "pending" else decision_time, .012),
        decision_mode=weighted(rng, ("auto", "manual"), (88, 12)),
        limit_valid_to=None if status == "pending" else (apply_day + timedelta(days=100)).isoformat(),
    )
    tables["dwd_credit_application"].append(row)
    if user["first_credit_time"] is None or user["first_credit_time"] > row["apply_time"]:
        user["first_credit_time"] = row["apply_time"]
    return row


def action_channel(rng, channel):
    if rng.random() < .68:
        return channel
    weights = [0 if other == channel else weight for other, weight in zip(CHANNELS, CHANNEL_WEIGHTS)]
    return weighted(rng, CHANNELS, weights)


def generate_loan(rng, tables, credit, loan_day, city, products, prices, remaining, campaign_ends, direct=False, *, pending=False):
    user_id = credit["user_id"]
    product_id = credit["product_id"]
    product = products[product_id]
    grade = credit["risk_grade"]
    price = prices[(product_id, grade, 1 if loan_day.year == 2025 else 2)]
    channel = credit["channel"] if direct else action_channel(rng, credit["channel"])
    region = history_at(city[user_id], loan_day.isoformat())["region"]
    apply_time = stamp(loan_day, rng.randint(16, 17), rng.randrange(60), rng.randrange(60))
    decision_time = apply_time + timedelta(minutes=rng.randint(3, 40))
    business_time = decision_time + timedelta(minutes=rng.randint(8, 100))
    decision_regime = REGIME_ADJUSTMENTS["loan_decision"]
    adjusted = (loan_day.strftime("%Y-%m"), region, channel) == (
        decision_regime["month"], decision_regime["region"], decision_regime["channel"],
    )
    approval = decision_regime["approval_probability"] if adjusted else .958
    cancellation = decision_regime["cancellation_probability"] if adjusted else .044
    if pending:
        status = "pending"
    elif rng.random() >= approval:
        status = "rejected"
    else:
        status = "cancelled" if rng.random() < cancellation else "approved" if rng.random() < .027 else "disbursed"

    amount = min(remaining, max(product["min_amount"], round(credit["approved_amount"] * rng.uniform(.25, .65), -2)))
    term_choices = [term for term in (6, 9, 12, 15) if product["min_term_months"] <= term <= product["max_term_months"]]
    term = weighted(rng, term_choices, [{6: 70, 9: 24, 12: 7, 15: 1}[term] for term in term_choices])
    funded = status == "disbursed"
    funded_amount = amount if funded else 0
    fee = round(funded_amount * price["service_fee_rate"], 2)
    upfront = round(fee * product["upfront_fee_share"], 2)
    net = round(funded_amount - upfront, 2)
    arrival_time = business_time + timedelta(minutes=rng.randint(0, 48 * 60)) if funded else None
    etl = load_time(rng, apply_time) if status == "pending" else load_time(rng, business_time, .0078 if funded else .255)
    booked = funded or (status == "cancelled" and rng.random() < .10)
    booking_time = (business_time if funded else decision_time) if booked else None
    campaign_id = credit["campaign_id"]
    if campaign_id and (channel != credit["channel"] or loan_day.isoformat() > campaign_ends[campaign_id]):
        campaign_id = None
    row = dict(
        loan_apply_id=len(tables["dwd_loan_application"]) + 1, user_id=user_id, credit_apply_id=credit["credit_apply_id"],
        channel=channel, product_type=product["product_type"], product_id=product_id, campaign_id=campaign_id,
        pricing_id=price["pricing_id"], apply_time=timestamp(apply_time), loan_amount=amount, term_months=term,
        annual_interest_rate=price["annual_interest_rate"], loan_status=status,
        decision_status=status if status in ("pending", "rejected") else "approved",
        decision_time=None if status == "pending" else timestamp(decision_time),
        disbursement_time=timestamp(business_time) if funded else None, disbursed_amount=funded_amount, service_fee=fee,
        upfront_fee=upfront, principal_amt_v2=net, actual_transfer_amt=net,
        fund_arrival_time=timestamp(arrival_time) if funded else None,
        loan_amt=round(amount * (1 + price["service_fee_rate"]), 2) if loan_day < date(2025, 9, 1) else None,
        source_channel_old=credit["channel"].upper(), apr_pct_legacy=price["apr_pct_legacy"],
        risk_grade=grade, orig_risk_grade_old=grade, region=region, etl_load_time=etl,
        is_first_loan=0, booking_time=timestamp(booking_time) if booking_time else None,
        booking_load_time=(etl if funded else load_time(rng, booking_time)) if booked else None,
        booked_amount=amount if booked else 0, cancel_time=timestamp(business_time) if status == "cancelled" else None,
    )
    tables["dwd_loan_application"].append(row)
    return row


def is_pending_application(rng, day):
    if day < PENDING_START:
        return False
    # 在每月既定进件中标记待审，越接近期末待审概率越高。
    progress = (day - PENDING_START).days / (END_DATE - PENDING_START).days
    return rng.random() < .30 + .44 * progress


def monthly_application_targets():
    rng = random.Random(f"{SEED}:application_volumes")
    seasonal = {1: -.025, 2: -.025, 11: .015, 12: .025}
    targets = {}
    for offset in range(24):
        month = add_months(START_DATE, offset)
        adjustment = seasonal.get(month.month, 0)
        targets[month] = tuple(round(base * (1 + adjustment + rng.uniform(-.125, .125)))
                               for base in (585, 500))
    # 保持审批事件前后的进件规模接近，便于观察拒件及取消的影响。
    event_month = date.fromisoformat(REGIME_ADJUSTMENTS["loan_decision"]["month"] + "-01")
    previous_targets = targets[add_months(event_month, -1)]
    next_targets = targets[add_months(event_month, 1)]
    targets[event_month] = tuple(round((before + after) / 2 * rng.uniform(.98, 1.02))
                                 for before, after in zip(previous_targets, next_targets))
    return targets


def credit_applicant(rng, users, registrations, apply_day):
    active_count = bisect_right(registrations, apply_day)
    recent_start = bisect_right(registrations, apply_day - timedelta(days=75))
    low = recent_start if recent_start < active_count and rng.random() < .39 else 0
    return users[rng.randrange(low, active_count)]


def generate_applications(rng, tables, registrations, risk, city, products, prices, campaigns):
    adjustment = REGIME_ADJUSTMENTS["acquisition"]
    users = tables["dwd_user_info"]
    active_credits, available_limits, funded_by_user = [], {}, defaultdict(list)
    campaign_ends = {row["campaign_id"]: row["end_date"] for row in tables["dim_mkt_campaign"]}
    credit_queue_rng = random.Random(f"{SEED}:credit_queue")
    loan_queue_rng = random.Random(f"{SEED}:loan_queue")

    for start, (credit_target, loan_target) in monthly_application_targets().items():
        end = month_end(start)
        active_credits = [row for row in active_credits if row["limit_valid_to"] >= start.isoformat()]
        month_first = len(tables["dwd_loan_application"])
        reserved_users = set()
        dedicated_credits = []

        direct_routes = [("standard", 54)]
        if adjustment["start"] <= start.isoformat() <= adjustment["end"]:
            direct_routes.append(("campaign", adjustment["monthly_applications"]))
        population = list(range(1, bisect_right(registrations, end) + 1))
        rng.shuffle(population)
        candidates = iter(population)
        for route, volume in direct_routes:
            route_end = len(dedicated_credits) + volume
            for user_id in candidates:
                if funded_by_user.get(user_id):
                    continue
                apply_day = random_day(rng, max(start, registrations[user_id - 1]), end)
                if history_at(city[user_id], apply_day.isoformat())["city_level"] not in adjustment["city_levels"]:
                    continue
                reserved_users.add(user_id)
                dedicated_credits.append(generate_credit(
                    rng, tables, users[user_id - 1], apply_day, risk, city, products, campaigns, entry_route=route,
                    pending=is_pending_application(credit_queue_rng, apply_day),
                ))
                if len(dedicated_credits) == route_end:
                    break

        month_credits = []
        for _ in range(credit_target - len(dedicated_credits)):
            apply_day = random_day(rng, start, end)
            user = credit_applicant(rng, users, registrations, apply_day)
            month_credits.append(generate_credit(
                rng, tables, user, apply_day, risk, city, products, campaigns,
                pending=is_pending_application(credit_queue_rng, apply_day),
            ))

        def draw(credit, direct=False):
            credit_id = credit["credit_apply_id"]
            user_id = credit["user_id"]
            start_day = max(start, date.fromisoformat(credit["decision_time"][:10]))
            end_day = min(end, date.fromisoformat(credit["limit_valid_to"]))
            loan_day = random_day(rng, start_day, end_day)
            if direct and history_at(city[user_id], loan_day.isoformat())["city_level"] not in adjustment["city_levels"]:
                loan_day = start_day
            row = generate_loan(
                rng, tables, credit, loan_day, city, products, prices,
                available_limits[credit_id], campaign_ends, direct, pending=is_pending_application(loan_queue_rng, loan_day),
            )
            if row["loan_status"] in ("disbursed", "approved"):
                available_limits[credit_id] -= row["loan_amount"]
            if row["loan_status"] == "disbursed":
                funded_by_user[user_id].append(row)

        for credit in dedicated_credits:
            if credit["credit_status"] == "approved":
                available_limits[credit["credit_apply_id"]] = credit["approved_amount"]
                draw(credit, direct=True)
        # First draws use recent decisions; subsequent draws may reuse an unexpired limit.
        fresh = [row for row in month_credits if row["credit_status"] == "approved" and row["user_id"] not in reserved_users]
        rng.shuffle(fresh)
        for credit in fresh:
            available_limits[credit["credit_apply_id"]] = credit["approved_amount"]
        active_credits.extend(fresh)
        target_fresh = round((loan_target - (len(tables["dwd_loan_application"]) - month_first)) * .76)
        for credit in fresh[:target_fresh]:
            draw(credit)
        reusable = [row for row in active_credits if row["user_id"] not in reserved_users]
        while len(tables["dwd_loan_application"]) - month_first < loan_target:
            index = rng.randrange(len(reusable))
            credit = reusable[index]
            if available_limits[credit["credit_apply_id"]] < products[credit["product_id"]]["min_amount"]:
                reusable[index] = reusable[-1]
                reusable.pop()
            else:
                draw(credit)

    for user_id, loans in funded_by_user.items():
        first = min(loans, key=lambda row: (row["disbursement_time"], row["loan_apply_id"]))
        first["is_first_loan"] = 1
        users[user_id - 1]["first_loan_time"] = first["disbursement_time"]
    return funded_by_user


def split_amount(amount, count):
    cents = round(amount * 100)
    regular, extra = divmod(cents, count)
    return [(regular + int(index < extra)) / 100 for index in range(count)]


def servicing_choices(rng, loans, products):
    settlement_candidates, extension_candidates = [], []
    for loan in loans:
        funding_day = date.fromisoformat(loan["disbursement_time"][:10])
        term = loan["term_months"]
        product = products[loan["product_id"]]
        if product["allow_early_settle"] and add_months(funding_day, 2) + timedelta(days=10) <= AS_OF:
            settlement_candidates.append(loan["loan_apply_id"])
        if product["allow_extension"] and term >= 6 and add_months(funding_day, 3) <= AS_OF:
            extension_candidates.append(loan["loan_apply_id"])
    settlements = set(rng.sample(settlement_candidates, 1180))
    extensions = set(rng.sample([loan_id for loan_id in extension_candidates if loan_id not in settlements], 650))
    return settlements, extensions


def servicing_schedule(rng, tables, loan, price, schedule, principal, interest, fees, settlements, extensions):
    loan_id = loan["loan_apply_id"]
    changed_due_dates = schedule.copy()
    settled_on, extended_on, first_changed = None, None, len(schedule)
    if loan_id in settlements:
        eligible = [
            index for index in range(2, len(schedule))
            if schedule[index - 1] + timedelta(days=10) <= AS_OF
        ]
        first_changed = rng.choice(eligible)
        earliest = schedule[first_changed - 1] + timedelta(days=8)
        latest = min(schedule[first_changed] - timedelta(days=1), AS_OF)
        settled_on = random_day(rng, earliest, latest)
        remaining = round(sum(principal[first_changed:]), 2)
        penalty = round(remaining * price["early_settle_fee_rate"], 2)
        waived_interest = round(sum(interest[first_changed:]), 2)
        waived_fee = round(sum(fees[first_changed:]), 2)
        settled_total = round(remaining + penalty, 2)
        tables["dwd_repay_early_settlement"].append(dict(
            settlement_id=len(tables["dwd_repay_early_settlement"]) + 1, loan_apply_id=loan_id, user_id=loan["user_id"],
            request_time=timestamp(stamp(settled_on - timedelta(days=2), 11)),
            settlement_time=timestamp(stamp(settled_on, 13)), remaining_principal=remaining,
            early_settle_penalty=penalty, waived_interest=waived_interest, waived_fee=waived_fee,
            total_settled_amt=settled_total, settle_amt_raw=round(settled_total + waived_interest, 2),
            settle_channel=loan["channel"], settlement_status="completed", remaining_installments=len(schedule) - first_changed,
            etl_load_time=load_time(rng, stamp(settled_on, 13)),
        ))
    elif loan_id in extensions:
        eligible = [index for index in range(2, len(schedule)) if schedule[index] <= AS_OF]
        first_changed = rng.choice(eligible)
        extended_on = schedule[first_changed] - timedelta(days=rng.randint(0, 5))
        months = weighted(rng, (1, 2, 3), (48, 33, 19))
        funding_day = date.fromisoformat(loan["disbursement_time"][:10])
        for index in range(first_changed, len(schedule)):
            changed_due_dates[index] = add_months(funding_day, index + 1 + months)
        remaining = round(sum(principal[first_changed:]), 2)
        extension_fee = round(remaining * price["extension_fee_rate"], 2)
        fees[first_changed] = round(fees[first_changed] + extension_fee, 2)
        tables["dwd_repay_loan_extension"].append(dict(
            extension_id=len(tables["dwd_repay_loan_extension"]) + 1, loan_apply_id=loan_id, user_id=loan["user_id"],
            request_time=timestamp(stamp(extended_on - timedelta(days=2), 10)), effective_time=timestamp(stamp(extended_on, 15)),
            orig_maturity_date=schedule[-1].isoformat(), new_maturity_date=changed_due_dates[-1].isoformat(),
            extended_months=months, extended_principal=remaining, extension_fee=extension_fee, extension_status="effective",
            first_extended_installment=first_changed + 1, extension_channel=loan["channel"],
            etl_load_time=load_time(rng, stamp(extended_on, 15)),
        ))
    return changed_due_dates, settled_on, extended_on, first_changed


def delinquency_profile(rng, loan, due_dates, last_eligible_index):
    acquisition = REGIME_ADJUSTMENTS["acquisition"]
    acquired = loan["campaign_id"] == acquisition["campaign"]
    multiplier = acquisition["delinquency_multiplier"] if acquired else 1
    first_multiplier = acquisition["first_delinquency_multiplier"] if acquired else 1
    grade = RISK_LEVELS.index(loan["risk_grade"])
    # 按风险等级设定逾期概率，活动客群分别校准首期长逾期和全账期逾期。
    ever_probability = (.201, .223, .244, .270)[grade] * multiplier
    first_long_probability = (.069, .077, .085, .094)[grade] * first_multiplier
    first_short_probability = .083 * multiplier
    draws = rng.random()
    long_indexes = []
    if draws < ever_probability:
        if draws < first_long_probability and due_dates[0] + timedelta(days=31) <= AS_OF:
            long_indexes.append(0)
        later = [
            index for index in range(1, last_eligible_index)
            if due_dates[index] + timedelta(days=31) <= AS_OF
        ]
        count = min(len(later), weighted(rng, (1, 2, 3, 4), (10, 46, 37, 7)))
        long_indexes.extend(rng.sample(later, count))
    # The extra FPD7 band excludes the FPD30 band, even when the latter is immature.
    first_delay = rng.randint(8, 27) if first_long_probability <= draws < first_long_probability + first_short_probability else 0
    if 0 in long_indexes:
        first_delay = 0
    return long_indexes, first_delay


def collection_payment(rng, tables, loan, repayment_id, due, principal, interest, fee, daily_penalty):
    entry_dpd = weighted(rng, (31, 61, 91), (36, 52, 12))
    entry = due + timedelta(days=entry_dpd)
    if entry > AS_OF:
        return None, 0, False
    age = (AS_OF - due).days
    region = loan["region"]
    entry_bucket = bucket(entry_dpd) if entry_dpd < 91 else "M3+"
    if entry_bucket == "M2":
        weights = (6, 5, 8, 74, 7) if region in ("south_china", "west_china") else (22, 17, 26, 20, 15)
    else:
        weights = (21, 13, 22, 31, 13) if region in ("south_china", "west_china") else (31, 22, 18, 13, 16)
    agency = weighted(rng, ("inhouse_east", "inhouse_north", "agency_a", "agency_b", "agency_c"), weights)
    regime = REGIME_ADJUSTMENTS["collection"]
    adjusted = (entry.strftime("%Y-%m"), entry_bucket, agency) == (regime["month"], regime["bucket"], regime["agency"])
    connection_probability = regime["connection_probability"] if adjusted else .57
    case_id = len(tables["dwd_coll_case"]) + 1
    max_action_day = min(8, (AS_OF - entry).days)
    actions, phone_contacts, phone_attempts = [], 0, 0
    count = weighted(rng, (3, 4, 5), (22, 60, 18))
    for index in range(count):
        day = entry + timedelta(days=index * max_action_day // (count - 1))
        action_time = stamp(day, 9 + index * 2, rng.randrange(60))
        channel = weighted(rng, ("phone", "sms", "in_app"), (81, 14, 5))
        action_type = channel if rng.random() >= .015 else "PHONE" if channel == "phone" else "短信" if channel == "sms" else "IN_APP"
        connected = int(channel == "phone" and rng.random() < connection_probability)
        phone_contacts += connected
        phone_attempts += int(channel == "phone")
        action = dict(
            action_id=len(tables["dwd_coll_action"]) + 1, case_id=case_id,
            action_time=timestamp(action_time), action_type=action_type,
            contact_phone_masked=f"SIM-PH-******{loan['user_id']:06}", connected_flag=connected,
            call_duration_sec=rng.randint(28, 420) if connected else rng.randint(0, 12) if channel == "phone" else 0,
            action_result="contacted" if connected else "unreachable" if channel == "phone" else "delivered",
            contact_role="borrower", action_sequence=index + 1, action_status="completed", contact_channel=channel,
            worker_code=f"SIM_{agency[-1]}{rng.randint(1, 24):02}",
            follow_up_date=(day + timedelta(days=rng.randint(1, 7))).isoformat(),
            etl_load_time=load_time(rng, action_time),
        )
        actions.append(action)
        tables["dwd_coll_action"].append(action)
    contact_fraction = phone_contacts / max(1, phone_attempts)
    contact = next((action for action in actions if action["connected_flag"]), actions[0])
    promise_date = date.fromisoformat(contact["action_time"][:10])
    promise_due = entry + timedelta(days=rng.randint(11, 23))
    recovered_date = max(entry + timedelta(days=9), promise_due - timedelta(days=rng.randint(0, 4)))
    recovery_probability = .135 + .76 * contact_fraction
    if adjusted:
        recovery_probability *= regime["recovery_multiplier"]
    recovered = recovered_date <= AS_OF and rng.random() < recovery_probability
    is_full = recovered and rng.random() < .64
    paid_principal = principal if is_full else round(principal * rng.uniform(.27, .64), 2) if recovered else 0
    penalty = round(principal * daily_penalty * (recovered_date - due).days, 2) if is_full else 0
    recovered_total = round(paid_principal + (interest + fee + penalty if is_full else 0), 2)
    close_on = recovered_date if is_full else None
    if is_full:
        case_status = "recovered"
    elif recovered:
        case_status = "partial_recovered"
    elif age >= 180 and rng.random() < .14:
        case_status, close_on = "written_off", due + timedelta(days=180)
    elif age >= 120 and rng.random() < .08:
        case_status, close_on = "recalled", due + timedelta(days=120)
    else:
        case_status = "open"
    entry_total = round(principal + interest + fee + principal * daily_penalty * entry_dpd, 2)
    last_case_event = close_on or (recovered_date if recovered else entry)
    tables["dwd_coll_case"].append(dict(
        case_id=case_id, loan_apply_id=loan["loan_apply_id"], repayment_id=repayment_id, user_id=loan["user_id"],
        entry_date=entry.isoformat(), entry_dpd=entry_dpd, entry_bucket=entry_bucket,
        entry_principal=principal, entry_total_amt=entry_total, overdue_amt_legacy=round(entry_total * 1.06, 2),
        queue_type="outsource" if agency.startswith("agency_") else "in_house", agency_code=agency, region=region,
        case_status=case_status, close_flag=int(close_on is not None), close_date=close_on.isoformat() if close_on else None,
        recovered_principal=paid_principal, recovered_total_amt=recovered_total,
        recovered_date=recovered_date.isoformat() if recovered else None,
        etl_load_time=load_time(rng, stamp(last_case_event, 18)),
    ))
    if rng.random() < .785:
        promised = round(principal + interest + fee, 2)
        status = "kept" if is_full else "partial" if recovered else "broken" if promise_due < AS_OF else "pending"
        tables["dwd_coll_ptp"].append(dict(
            ptp_id=len(tables["dwd_coll_ptp"]) + 1, case_id=case_id, action_id=contact["action_id"], user_id=loan["user_id"],
            promise_date=promise_date.isoformat(), promise_due_date=promise_due.isoformat(), promised_amount=promised,
            actual_paid_date=recovered_date.isoformat() if recovered else None, actual_paid_amount=recovered_total,
            ptp_status=status, ptp_channel="phone" if contact["connected_flag"] else "self_service",
            currency="CNY", promised_principal=principal, promise_source="collection",
            etl_load_time=load_time(rng, stamp(min(AS_OF, max(promise_date, last_case_event)), 20)),
        ))
    return (recovered_date if recovered else None), paid_principal, is_full


def generate_servicing(rng, tables, products, prices):
    funded = [row for row in tables["dwd_loan_application"] if row["loan_status"] == "disbursed"]
    settlements, extensions = servicing_choices(rng, funded, products)
    price_by_id = {row["pricing_id"]: row for row in prices.values()}
    for loan in funded:
        loan_id = loan["loan_apply_id"]
        funding_day = date.fromisoformat(loan["disbursement_time"][:10])
        term = loan["term_months"]
        schedule = [add_months(funding_day, index + 1) for index in range(term)]
        price = price_by_id[loan["pricing_id"]]
        principal = split_amount(loan["disbursed_amount"], term)
        balance = loan["disbursed_amount"]
        interest = []
        for installment in principal:
            interest.append(round(balance * loan["annual_interest_rate"] / 12, 2))
            balance = round(balance - installment, 2)
        fees = split_amount(round(loan["service_fee"] - loan["upfront_fee"], 2), term)
        due_dates, settled_on, extended_on, first_changed = servicing_schedule(
            rng, tables, loan, price, schedule, principal, interest, fees, settlements, extensions,
        )
        long_indexes, first_delay = delinquency_profile(
            rng, loan, due_dates, first_changed if settled_on else term,
        )
        if settled_on:
            long_indexes = []
        for index, due in enumerate(due_dates):
            repayment_id = len(tables["dwd_repay_schedule"]) + 1
            due_principal, due_interest, fee = principal[index], interest[index], fees[index]
            paid_date = partial_date = None
            paid_principal = paid_interest = paid_fee = paid_penalty = partial_principal = 0
            extension_date = extended_on if extended_on and index >= first_changed else None
            if settled_on and index >= first_changed:
                status, paid_date, paid_principal = "settled_early", settled_on, due_principal
            elif index in long_indexes:
                recovery_date, paid_principal, is_full = collection_payment(
                    rng, tables, loan, repayment_id, due, due_principal, due_interest, fee, price["penalty_daily_rate"],
                )
                if is_full:
                    status, paid_date = "paid", recovery_date
                else:
                    status, partial_date, partial_principal = "overdue", recovery_date, paid_principal
            else:
                delay = first_delay if index == 0 else rng.randint(1, 26) if rng.random() < .14 else -rng.randint(0, 3)
                candidate = due + timedelta(days=delay)
                if settled_on:
                    candidate = min(candidate, settled_on - timedelta(days=1))
                if candidate <= AS_OF:
                    status, paid_date, paid_principal = "paid", candidate, due_principal
                elif due < AS_OF:
                    status = "overdue"
                else:
                    status = "extended" if extension_date else "unpaid"

            dpd = max(0, ((paid_date or AS_OF) - due).days)
            penalty = round(due_principal * price["penalty_daily_rate"] * dpd, 2)
            if status == "paid":
                paid_interest, paid_fee, paid_penalty = due_interest, fee, penalty
            load_event = paid_date or partial_date or min(due, AS_OF)
            tables["dwd_repay_schedule"].append(dict(
                repayment_id=repayment_id, loan_apply_id=loan_id, installment_no=index + 1,
                original_due_date=schedule[index].isoformat() if extension_date else None, due_date=due.isoformat(),
                principal_due=due_principal, principal_amt=round(due_principal * 1.008, 2) if funding_day.year == 2025 else None,
                interest_due=due_interest, fee_due=fee, penalty_due=penalty,
                total_due=round(due_principal + due_interest + fee + penalty, 2), paid_date=paid_date.isoformat() if paid_date else None,
                paid_principal=paid_principal, paid_interest=paid_interest, paid_fee=paid_fee, paid_penalty=paid_penalty,
                repayment_status=status, pay_status_v1={"paid": "Y", "settled_early": "S"}.get(status, "N"),
                overdue_days=dpd, delinquency_bucket=bucket(dpd), etl_load_time=load_time(rng, stamp(load_event, 11)),
                partial_paid_date=partial_date.isoformat() if partial_date else None, partial_paid_principal=partial_principal,
                extension_date=extension_date.isoformat() if extension_date else None,
            ))


def generate_marketing_facts(rng, tables, registrations):
    campaign_credits = defaultdict(set)
    campaign_loans = defaultdict(list)
    for row in tables["dwd_credit_application"]:
        if row["campaign_id"]:
            campaign_credits[row["campaign_id"]].add(row["user_id"])
    for row in tables["dwd_loan_application"]:
        if row["campaign_id"] and row["loan_status"] == "disbursed":
            campaign_loans[row["campaign_id"]].append(row)
    for campaign in tables["dim_mkt_campaign"]:
        campaign_id = campaign["campaign_id"]
        start, end = (date.fromisoformat(campaign[key]) for key in ("start_date", "end_date"))
        loans = campaign_loans[campaign_id]
        campaign["attributed_credit_users"] = len(campaign_credits[campaign_id])
        campaign["attributed_loan_users"] = len({loan["user_id"] for loan in loans})
        redeemed = [loan for loan in loans if rng.random() < .79]
        for index in range(max(250, len(redeemed))):
            loan = redeemed[index] if index < len(redeemed) else None
            if loan:
                user_id = loan["user_id"]
                fund_day = date.fromisoformat(loan["disbursement_time"][:10])
                grant_day = random_day(rng, max(start, registrations[user_id - 1]), fund_day)
                redeem_time = loan["disbursement_time"]
            else:
                grant_day = random_day(rng, start, end)
                user_id = rng.randint(1, bisect_right(registrations, grant_day))
                redeem_time = None
            expiry = max(grant_day + timedelta(days=rng.randint(8, 28)), end)
            grant_time = stamp(grant_day, 8, rng.randrange(60))
            claimed = bool(loan) or rng.random() < .51
            if claimed:
                claim_day = grant_day if loan else random_day(rng, grant_day, min(expiry, AS_OF))
                claim_time = timestamp(stamp(claim_day, 13))
            else:
                claim_time = None
            face = rng.choice((15, 25, 40, 50, 80, 120))
            value = min(face, round(loan["service_fee"] * .55, 2)) if loan else 0
            coupon_status = "redeemed" if loan else "expired" if expiry < AS_OF else "claimed" if claimed else "granted"
            event_day = fund_day if loan else min(expiry, AS_OF) if coupon_status == "expired" else grant_day
            tables["dwd_mkt_coupon_grant"].append(dict(
                coupon_id=len(tables["dwd_mkt_coupon_grant"]) + 1, campaign_id=campaign_id, user_id=user_id,
                loan_apply_id=loan["loan_apply_id"] if loan else None, coupon_type="fee_discount",
                grant_time=timestamp(grant_time), claim_time=claim_time, redeem_time=redeem_time,
                expire_time=timestamp(stamp(expiry, 23, 59, 59)), coupon_status=coupon_status, face_value=face,
                min_loan_amount=min(loan["disbursed_amount"], 1000) if loan else 1000, actual_subsidy_amt=value,
                subsidy_amt_est=round(face * .72, 2), subsidy_bearer=weighted(rng, ("platform", "joint"), (82, 18)),
                issue_channel=campaign["channel_code"].lower(), etl_load_time=load_time(rng, stamp(event_day, 20)),
            ))

    registrations_by_channel, credits_by_channel, loans_by_channel = Counter(), Counter(), Counter()
    for user in tables["dwd_user_info"]:
        channel = user["channel"]
        registrations_by_channel[(user["register_time"][:10], channel)] += 1
        if user["first_credit_time"]:
            credits_by_channel[(user["first_credit_time"][:10], channel)] += 1
        if user["first_loan_time"]:
            loans_by_channel[(user["first_loan_time"][:10], channel)] += 1

    campaign_costs = defaultdict(float)
    active_campaigns = Counter()
    for campaign in tables["dim_mkt_campaign"]:
        start, end = (date.fromisoformat(campaign[key]) for key in ("start_date", "end_date"))
        cost_per_day = campaign["actual_spend"] / ((end - start).days + 1)
        for day in days(start, end):
            key = (day.isoformat(), campaign["channel_code"].lower())
            campaign_costs[key] += cost_per_day
            active_campaigns[key] += 1
    for day in days(START_DATE, END_DATE):
        for channel in CHANNELS:
            key = (day.isoformat(), channel)
            registered = registrations_by_channel[key]
            installs = registered + rng.randint(1, 18) if channel == "app" else 0
            clicks = max(installs, registered) + rng.randint(15, 155) + 16 * active_campaigns[key]
            impressions = round(clicks / rng.uniform(.035, .12))
            spend = round(impressions * rng.uniform(.013, .075) + campaign_costs[key], 2)
            fee = round(registered * (12 if channel == "partner_api" else 3.8), 2)
            tables["dws_mkt_channel_cost_daily"].append(dict(
                stat_date=key[0], channel=channel, impressions=impressions, clicks=clicks, installs=installs,
                registered_users=registered, first_credit_users=credits_by_channel[key], first_loan_users=loans_by_channel[key],
                ad_spend=spend, channel_fee=fee, total_cost=round(spend + fee, 2), est_cost_legacy=round(spend * 1.08, 2),
                attributed_campaigns=active_campaigns[key], currency="CNY",
                etl_load_time=timestamp(stamp(day + timedelta(days=1), 5)),
            ))


def generate_tags(rng, tables, funded_by_user):
    redeemed_users = {row["user_id"] for row in tables["dwd_mkt_coupon_grant"] if row["coupon_status"] == "redeemed"}
    for user in tables["dwd_user_info"]:
        user_id = user["user_id"]
        funded = funded_by_user.get(user_id, [])
        count = len(funded)
        total = sum(row["disbursed_amount"] for row in funded)
        recent = rng.randint(0, 75)
        last_login = max(date.fromisoformat(user["register_time"][:10]), AS_OF - timedelta(days=recent))
        latest = max(funded, key=lambda row: (row["disbursement_time"], row["loan_apply_id"]), default=None)
        channel = latest["channel"] if latest else user["channel"]
        if rng.random() < .015:
            channel = rng.choice(("APP", "小程序"))
        tables["dwd_user_tag"].append(dict(
            user_id=user_id, lifecycle_stage="repeat" if count > 1 else "borrower" if count else "registered",
            credit_intent_tag="high" if count or user["first_credit_time"] else "low", preferred_channel=channel,
            is_repeat_borrower=int(count > 1), repeat_loan_cnt=max(0, count - 1), high_value_flag=int(total >= 25000),
            price_sensitive_flag=int(rng.random() < .32), coupon_responder_flag=int(user_id in redeemed_users),
            risk_warning_flag=int(user["risk_level"] == "D"), marketing_opt_in=int(rng.random() < .82),
            app_active_days_30d=rng.randint(1, 21) if recent < 30 else 0, last_login_time=timestamp(stamp(last_login, 19)),
            rfm_segment="high_value" if total >= 25000 else "engaged" if count else "developing",
            tag_version="2.1", legacy_segment_code="HV" if total >= 25000 else "STD", snapshot_date=AS_OF.isoformat(),
            etl_load_time=timestamp(stamp(AS_OF, 23)),
        ))


DAILY_SUMMARY_SQL = """
    INSERT INTO dws_loan_summary_daily
    WITH facts AS (
        SELECT date(apply_time) stat_date, channel, product_type, region,
               1 credit_cnt, (credit_status = 'approved') credit_approved_cnt,
               apply_amount credit_apply_amt, approved_amount credit_approved_amt,
               0 loan_cnt, 0 loan_approved_cnt, 0 loan_cancelled_cnt, 0 funded_cnt,
               0 funded_amt, 0 net_amt, 0 service_fee_amt, 0 new_borrower_cnt
        FROM dwd_credit_application
        WHERE etl_load_time <= datetime(date(apply_time), '+1 day', '+6 hours')

        UNION ALL

        SELECT date(apply_time), channel, product_type, region,
               0, 0, 0, 0, 1, (decision_status = 'approved'), (loan_status = 'cancelled'),
               0, 0, 0, 0, 0
        FROM dwd_loan_application
        WHERE etl_load_time <= datetime(date(apply_time), '+1 day', '+6 hours')

        UNION ALL

        SELECT date(booking_time), channel, product_type, region,
               0, 0, 0, 0, 0, 0, 0, 1, booked_amount,
               CASE WHEN loan_status = 'disbursed' THEN actual_transfer_amt ELSE booked_amount END,
               service_fee, is_first_loan
        FROM dwd_loan_application
        WHERE booking_time IS NOT NULL
          AND booking_load_time <= datetime(date(booking_time), '+1 day', '+6 hours')
          AND (loan_status = 'disbursed' OR (loan_status = 'cancelled'
               AND etl_load_time > datetime(date(booking_time), '+1 day', '+6 hours')))
    )
    SELECT stat_date, channel, product_type, region,
           SUM(credit_cnt), SUM(credit_approved_cnt), ROUND(SUM(credit_apply_amt), 2), ROUND(SUM(credit_approved_amt), 2),
           SUM(loan_cnt), SUM(loan_approved_cnt), SUM(loan_cancelled_cnt), SUM(funded_cnt), ROUND(SUM(funded_amt), 2),
           ROUND(SUM(net_amt), 2), ROUND(SUM(service_fee_amt), 2), SUM(new_borrower_cnt),
           datetime(stat_date, '+1 day', '+6 hours'), datetime(stat_date, '+1 day', '+6 hours', '+15 minutes')
    FROM facts
    GROUP BY stat_date, channel, product_type, region
    ORDER BY stat_date, channel, product_type, region
"""

VINTAGE_SQL = """
    INSERT INTO dws_risk_vintage_monthly
    WITH RECURSIVE months(mob) AS (
        VALUES(1) UNION ALL SELECT mob + 1 FROM months WHERE mob < 12
    ), observations AS (
        SELECT l.loan_apply_id, l.disbursed_amount, substr(l.disbursement_time, 1, 7) cohort_month,
               l.product_type, l.risk_grade, months.mob,
               date(l.disbursement_time, 'start of month', '+' || (months.mob + 1) || ' months', '-1 day') observed_date
        FROM dwd_loan_application l, months
        WHERE l.loan_status = 'disbursed'
    ), installment_state AS (
        SELECT o.*, r.installment_no,
               CASE WHEN r.extension_date > o.observed_date THEN r.original_due_date ELSE r.due_date END due_date,
               CASE WHEN r.paid_date <= o.observed_date THEN r.paid_date END paid_date,
               CASE WHEN r.paid_date <= o.observed_date THEN 0
                    WHEN r.partial_paid_date <= o.observed_date THEN r.principal_due - r.partial_paid_principal
                    ELSE r.principal_due END outstanding
        FROM observations o JOIN dwd_repay_schedule r USING (loan_apply_id)
        WHERE o.observed_date <= ?
    ), ages AS (
        SELECT *, CAST(julianday(COALESCE(paid_date, observed_date)) - julianday(due_date) AS INTEGER) dpd,
               CAST(julianday(observed_date) - julianday(due_date) AS INTEGER) scheduled_age
        FROM installment_state
    ), loan_state AS (
        SELECT cohort_month, mob, product_type, risk_grade, observed_date, loan_apply_id, disbursed_amount,
               SUM(outstanding) outstanding,
               MAX(installment_no = 1 AND scheduled_age > 7) fpd7_eligible,
               MAX(installment_no = 1 AND dpd > 7) fpd7,
               MAX(installment_no = 1 AND scheduled_age > 30) fpd30_eligible,
               MAX(installment_no = 1 AND dpd > 30) fpd30,
               MAX(outstanding > 0 AND dpd > 30) m1,
               SUM(CASE WHEN dpd > 30 THEN outstanding ELSE 0 END) m1_principal,
               MAX(outstanding > 0 AND dpd > 90) m3,
               SUM(CASE WHEN dpd > 90 THEN outstanding ELSE 0 END) m3_principal,
               MAX(dpd > 0) ever_overdue
        FROM ages
        GROUP BY cohort_month, mob, product_type, risk_grade, observed_date, loan_apply_id, disbursed_amount
    )
    SELECT cohort_month, mob, product_type, risk_grade, observed_date, COUNT(*), ROUND(SUM(disbursed_amount),2),
           ROUND(SUM(outstanding),2), SUM(fpd7_eligible), SUM(fpd7),
           ROUND(SUM(fpd30_eligible * disbursed_amount),2), ROUND(SUM(fpd30 * disbursed_amount),2),
           SUM(m1), ROUND(SUM(m1_principal),2), SUM(m3), ROUND(SUM(m3_principal),2),
           SUM(ever_overdue), datetime(observed_date, '+1 day', '+8 hours')
    FROM loan_state
    GROUP BY cohort_month, mob, product_type, risk_grade, observed_date
    ORDER BY cohort_month, mob, product_type, risk_grade
"""

INDEXES = (
    "CREATE INDEX idx_credit_user_time ON dwd_credit_application(user_id, apply_time)",
    "CREATE INDEX idx_loan_funding ON dwd_loan_application(disbursement_time, channel, region)",
    "CREATE INDEX idx_loan_credit_time ON dwd_loan_application(credit_apply_id, apply_time)",
    "CREATE INDEX idx_collection_entry ON dwd_coll_case(entry_date, entry_bucket, agency_code)",
    "CREATE INDEX idx_collection_action_case ON dwd_coll_action(case_id, action_time)",
)

WITHOUT_ROWID = (
    "dwd_user_risk_level_hist", "dwd_user_city_level_hist", "dws_mkt_channel_cost_daily",
    "dws_loan_summary_daily", "dws_risk_vintage_monthly",
)


def _is_v2_database(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                )
            }
    except sqlite3.Error:
        return False
    return tables == set(SCHEMA)


def generate_database(path: Path, overwrite: bool = False) -> dict[str, int]:
    path = Path(path)
    if path.exists():
        if not overwrite:
            raise FileExistsError(path)
        if not _is_v2_database(path):
            raise ValueError("目标文件不是现有 v2 仿真数仓，禁止使用 --overwrite 覆盖")
    path.parent.mkdir(parents=True, exist_ok=True)

    rng = random.Random(SEED)
    tables = {name: [] for name in SCHEMA}
    registrations, risk, city = generate_users(rng, tables)
    products, prices = generate_products(tables)
    campaigns = generate_campaigns(rng, tables)
    funded = generate_applications(rng, tables, registrations, risk, city, products, prices, campaigns)
    generate_servicing(rng, tables, products, prices)
    generate_marketing_facts(rng, tables, registrations)
    generate_tags(rng, tables, funded)

    with tempfile.TemporaryDirectory(prefix=".lending_v2_", dir=path.parent) as directory:
        temporary_db = Path(directory) / "lending_v2.db"
        with closing(sqlite3.connect(temporary_db)) as conn:
            with conn:
                conn.execute("PRAGMA foreign_keys = ON")
                conn.execute("BEGIN")
                conn.execute("PRAGMA defer_foreign_keys = ON")
                for table, ddl in SCHEMA.items():
                    suffix = " WITHOUT ROWID" if table in WITHOUT_ROWID else ""
                    conn.execute(f"CREATE TABLE {table} ({ddl}){suffix}")
                for table, rows in tables.items():
                    if rows:
                        columns = tuple(rows[0])
                        placeholders = ", ".join("?" for _ in columns)
                        conn.executemany(
                            f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders})",
                            (tuple(row[column] for column in columns) for row in rows),
                        )
                for index in INDEXES:
                    conn.execute(index)
                conn.execute(DAILY_SUMMARY_SQL)
                conn.execute(VINTAGE_SQL, (AS_OF.isoformat(),))
            conn.execute("VACUUM")
            counts = {table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in SCHEMA}
        if overwrite:
            temporary_db.replace(path)
        else:
            os.link(temporary_db, path)
    return counts


def main(argv=None):
    parser = argparse.ArgumentParser(description="生成固定随机种子的 v2 借贷仿真数仓")
    parser.add_argument("--out", type=Path, help="输出路径。省略时重建仓库的默认 v2 数据库")
    parser.add_argument("--overwrite", action="store_true", help="覆盖 --out 指定的已有 v2 输出")
    args = parser.parse_args(argv)
    path = DB_V2_PATH if args.out is None else args.out
    try:
        counts = generate_database(path, overwrite=args.out is None or args.overwrite)
    except FileExistsError:
        parser.error("数据库已存在，请指定其他 --out 或使用 --overwrite。")
    except ValueError as error:
        parser.error(str(error))
    print(f"v2 数据库已生成 {path}  seed={SEED}  as_of={AS_OF}")
    for table, count in counts.items():
        print(f"  {table:28} {count:>7,}")


if __name__ == "__main__":
    main()
