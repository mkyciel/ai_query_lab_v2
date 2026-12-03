# 借贷业务指标手册 v2

业务周期 2025-01-01 至 2026-12-31，观测日 2027-01-15。
目录修订号 1，共 64 项指标。

## 业务域

- 获客营销
- 授信准入
- 放款规模
- 存量与资产质量
- 账龄迁徙
- 还款结清展期
- 催收作业
- 收益与定价

## 冲突口径

### 资金财务按未偿分期本金，资产风控按在贷借款笔数

- M1+ 逾期率（金额）（资金财务）。快照日实际超过 30 天的未偿逾期分期本金，除以在贷未偿本金（含未到期）。部分还款从本金扣除。
- M1+ 逾期率（借款笔数）（资产风控）。快照日在贷借款中，存在至少一期超 30 天且仍欠本金的借款占比，每笔借款只计一次。
- M3+ 逾期率（金额）（资金财务）。快照日实际超过 90 天的未偿逾期分期本金，除以在贷未偿本金（含未到期）。部分还款从本金扣除。
- M3+ 逾期率（借款笔数）（资产风控）。快照日在贷借款中，存在至少一期超 90 天且仍欠本金的借款占比，每笔借款只计一次。

### 资金财务按 FPD30 放款金额，资产风控按 FPD7 借款笔数

- FPD7 首逾率（笔数）（资产风控）。首期应还日距观测日已超过 7 天的借款中，首期在还清前逾期超过 7 天的借款笔数占比。
- FPD30 首逾率（放款金额）（资金财务）。首期应还日距观测日已超过 30 天的借款中，首期逾期超过 30 天的合同放款本金除以这些可观测借款的合同放款本金。

### 增长运营按用户去重，授信风控按获批授信申请笔数

- 授信到放款转化率（用户口径）（增长运营）。以获批授信的申请时间归属。至少一笔获批授信发生成交放款的去重用户数，除以有获批授信的去重用户数。
- 授信到放款转化率（进件口径）（授信风控）。以获批授信的申请时间归属。至少有一笔成功支用的获批授信进件数除以获批授信进件总数，多次支用仍计一笔授信进件。

### 资金财务按催回本金，催收运营按全额催回案件数

- 催回率（金额）（资金财务）。按案件入催日期归属，归因给入催案件的实收本金除以案件入催本金，含部分催回。
- 催回率（案件数）（催收运营）。完全收回且已结案的催收案件数除以入催案件总数。

### 授信风控按申请日风险拉链，客户运营按快照日最新等级

- 授信进件高风险占比（申请时点）（授信风控）。以进件日落入的用户风险拉链区间为准，统计 C/D 等级进件占全部进件的比例。
- 授信进件高风险占比（当前等级）（客户运营）。用观测日用户最新风险等级回标所有授信进件，统计当前 C/D 等级对应的进件比例。

## 原子指标清单

### 获客营销

#### 注册用户数（`v2_registered_users`）

以注册时间归属，一位用户计一次。

负责部门为 增长运营。实库参考值为 **6,000 人**。
默认时间字段为 `user.register_time`。

参考 SQL

```sql
SELECT COUNT(*) AS val FROM "user"
```

#### 活动归因放款用户数（`v2_campaign_funded_users`）

计成功放款且有活动归因的去重用户，同一用户跨活动仅计一次。

负责部门为 增长运营。实库参考值为 **769 人**。
默认时间字段为 `loan_application.disbursement_time`。

参考 SQL

```sql
SELECT COUNT(DISTINCT user_id) AS val FROM "loan_application" WHERE (loan_status = 'disbursed') AND (campaign_id IS NOT NULL)
```

#### 投放总曝光（`v2_ad_impressions`）

按投放统计日加总广告曝光次数。

负责部门为 增长运营。实库参考值为 **4,060,521 次**。
默认时间字段为 `channel_acquisition_cost.stat_date`。

参考 SQL

```sql
SELECT SUM(impressions) AS val FROM "channel_acquisition_cost"
```

#### 投放总点击（`v2_ad_clicks`）

按投放统计日加总广告点击次数。

负责部门为 增长运营。实库参考值为 **279,917 次**。
默认时间字段为 `channel_acquisition_cost.stat_date`。

参考 SQL

```sql
SELECT SUM(clicks) AS val FROM "channel_acquisition_cost"
```

#### 广告与渠道总花费（`v2_acquisition_total_cost`）

按注册归因渠道和统计日加总广告费与渠道费。

负责部门为 增长运营。实库参考值为 **4,357,425.17 元**。
默认时间字段为 `channel_acquisition_cost.stat_date`。

参考 SQL

```sql
SELECT SUM(total_cost) AS val FROM "channel_acquisition_cost"
```

#### 投放归因注册用户数（`v2_ad_attributed_registrations`）

按日期及注册归因渠道加总已去重的注册人数。

负责部门为 增长运营。实库参考值为 **6,000 人**。
默认时间字段为 `channel_acquisition_cost.stat_date`。

参考 SQL

```sql
SELECT SUM(registered_users) AS val FROM "channel_acquisition_cost"
```

#### 核销优惠券数（`v2_coupon_redeemed_count`）

按发放时间归属，统计已核销的券数。

负责部门为 增长运营。实库参考值为 **654 张**。
默认时间字段为 `coupon_grant.grant_time`。

参考 SQL

```sql
SELECT COUNT(*) AS val FROM "coupon_grant" WHERE (coupon_status = 'redeemed')
```

#### 发放优惠券数（`v2_coupon_granted_count`）

统计所有发放记录，包括尚未领取的券。

负责部门为 增长运营。实库参考值为 **9,000 张**。
默认时间字段为 `coupon_grant.grant_time`。

参考 SQL

```sql
SELECT COUNT(*) AS val FROM "coupon_grant"
```

### 授信准入

#### 授信申请量（`v2_credit_applications`）

按授信申请时间统计所有进件，含待审批进件。

负责部门为 授信风控。实库参考值为 **14,040 笔**。
默认时间字段为 `credit_application.apply_time`。

参考 SQL

```sql
SELECT COUNT(*) AS val FROM "credit_application"
```

#### 获批授信额度（`v2_approved_credit_amount`）

加总获批授信的最终批准额度。

负责部门为 授信风控。实库参考值为 **163,337,200.00 元**。
默认时间字段为 `credit_application.decision_time`。

参考 SQL

```sql
SELECT ROUND(SUM(approved_amount), 2) FROM credit_application
WHERE credit_status = 'approved'
```

#### 获批授信笔数（`v2_approved_credit_count`）

按授信申请时间归属，统计审批通过的授信申请。

负责部门为 授信风控。实库参考值为 **11,562 笔**。
默认时间字段为 `credit_application.apply_time`。

参考 SQL

```sql
SELECT COUNT(*) AS val FROM "credit_application" WHERE (credit_status = 'approved')
```

#### 已审批授信笔数（`v2_decided_credit_count`）

按授信申请时间归属，统计已通过或拒绝的授信申请。

负责部门为 授信风控。实库参考值为 **14,035 笔**。
默认时间字段为 `credit_application.apply_time`。

参考 SQL

```sql
SELECT COUNT(*) AS val FROM "credit_application" WHERE (credit_status IN ('approved', 'rejected'))
```

### 放款规模

#### 借款申请量（`v2_loan_applications`）

按借款申请时间统计全部支用申请，含获批、拒绝和取消。

负责部门为 信贷经营。实库参考值为 **12,000 笔**。
默认时间字段为 `loan_application.apply_time`。

参考 SQL

```sql
SELECT COUNT(*) AS val FROM "loan_application"
```

#### 成功放款笔数（`v2_disbursed_count`）

按放款时间统计已成功放款的借款明细笔数。

负责部门为 信贷经营。实库参考值为 **10,680 笔**。
默认时间字段为 `loan_application.disbursement_time`。

参考 SQL

```sql
SELECT COUNT(*) AS val FROM "loan_application" WHERE (loan_status = 'disbursed')
```

#### 放款本金（交易明细）（`v2_disbursed_amount`）

以放款时间归属，加总成功放款合同本金，采用扣除前置费用前的金额。

负责部门为 信贷经营。实库参考值为 **67,129,300.00 元**。
业务别名为 放款本金。
默认时间字段为 `loan_application.disbursement_time`。

参考 SQL

```sql
SELECT ROUND(SUM(disbursed_amount), 2) FROM loan_application WHERE loan_status = 'disbursed'
```

#### 净到账金额（`v2_net_arrival_amount`）

按实际到账时间统计 2025 至 2026 年的净划款金额，金额已扣除前置费用。

负责部门为 资金财务。实库参考值为 **66,202,020.91 元**。
默认时间字段为 `loan_application.fund_arrival_time`。

参考 SQL

```sql
SELECT ROUND(SUM(actual_transfer_amt), 2) FROM loan_application
WHERE loan_status = 'disbursed' AND fund_arrival_time >= '2025-01-01' AND fund_arrival_time < '2027-01-01'
```

#### 首借用户数（`v2_first_time_borrowers`）

按用户首次实际放款时间归属，每个用户最多计一次。

负责部门为 信贷经营。实库参考值为 **4,624 人**。
默认时间字段为 `loan_application.disbursement_time`。

参考 SQL

```sql
SELECT COUNT(*) AS val FROM "loan_application" WHERE (loan_status = 'disbursed') AND (is_first_loan = 1)
```

#### 放款本金（T+1日报）（`v2_dws_disbursed_amount`）

加总经营日报在 T+1 跑批截止时已纳入口径的放款本金。

负责部门为 信贷经营。实库参考值为 **66,747,800.00 元**。
业务别名为 放款本金。
默认时间字段为 `dws_daily_loan_summary.stat_date`。

参考 SQL

```sql
SELECT ROUND(SUM(disbursed_amt), 2) FROM dws_daily_loan_summary
```

### 存量与资产质量

#### 逾期本金余额（`v2_overdue_principal`）

快照日应还日已过且尚未偿还的分期本金合计。

负责部门为 资产风控。实库参考值为 **2,840,974.59 元**。
默认时间字段为 `repayment_plan.due_date`。

参考 SQL

```sql
SELECT ROUND(SUM(principal_due - paid_principal), 2)
FROM repayment_plan WHERE overdue_days > 0
```

#### 在贷未偿本金合计（`v2_open_principal`）

在快照日按期次累计计划应还本金减实际归还本金，保留合计精度供比率计算。

负责部门为 资金财务。实库参考值为 **13,601,316.77 元**。
默认时间字段为 `repayment_plan.due_date`。

参考 SQL

```sql
SELECT SUM(principal_due - paid_principal) AS val FROM "repayment_plan"
```

#### M1+ 未偿逾期本金（`v2_m1_overdue_principal`）

在快照日加总逾期超过 30 天的分期未偿本金。

负责部门为 资金财务。实库参考值为 **2,735,188.51 元**。
默认时间字段为 `repayment_plan.due_date`。

参考 SQL

```sql
SELECT SUM(CASE WHEN overdue_days > 30 THEN principal_due - paid_principal ELSE 0 END) AS val FROM "repayment_plan"
```

#### M3+ 未偿逾期本金（`v2_m3_overdue_principal`）

在快照日加总逾期超过 90 天的分期未偿本金。

负责部门为 资金财务。实库参考值为 **2,236,512.55 元**。
默认时间字段为 `repayment_plan.due_date`。

参考 SQL

```sql
SELECT SUM(CASE WHEN overdue_days > 90 THEN principal_due - paid_principal ELSE 0 END) AS val FROM "repayment_plan"
```

### 账龄迁徙

### 还款结清展期

#### 已收回本金（`v2_principal_repaid`）

截至快照日实际偿还的分期本金，含部分还款和由提前结清清偿的本金。

负责部门为 贷后运营。实库参考值为 **53,527,983.23 元**。
默认时间字段为 `repayment_plan.paid_date`。

参考 SQL

```sql
SELECT ROUND(SUM(paid_principal), 2) FROM repayment_plan
```

#### 提前结清金额（`v2_early_settlement_amount`）

按结清时间归属。加总实际提前结清款，含剩余本金与提前结清费用。

负责部门为 贷后运营。实库参考值为 **3,469,713.27 元**。
默认时间字段为 `early_settlement.settlement_time`。

参考 SQL

```sql
SELECT ROUND(SUM(total_settled_amt), 2) FROM early_settlement WHERE settlement_status = 'completed'
```

#### 展期金额（`v2_extension_amount`）

按展期生效时间归属。加总发生有效展期时重排的未到期本金。

负责部门为 贷后运营。实库参考值为 **1,902,333.70 元**。
默认时间字段为 `loan_extension.effective_time`。

参考 SQL

```sql
SELECT ROUND(SUM(extended_principal), 2) FROM loan_extension WHERE extension_status = 'effective'
```

### 催收作业

#### 催回率（案件数）（`v2_collection_recovery_case_rate`）

完全收回且已结案的催收案件数除以入催案件总数。

负责部门为 催收运营。实库参考值为 **34.82%**。
业务别名为 催回率。
默认时间字段为 `collection_case.entry_date`。

参考 SQL

```sql
SELECT AVG(1.0 * (case_status = 'recovered' AND close_flag = 1)) AS val FROM "collection_case"
```

#### PTP 履约率（`v2_ptp_kept_rate`）

承诺应还日已到且履约结果已确定的记录中，按承诺足额还款的占比。

负责部门为 催收运营。实库参考值为 **36.74%**。
业务别名为 PTP履约率。
默认时间字段为 `promise_to_pay.promise_due_date`。

参考 SQL

```sql
SELECT AVG(1.0 * (ptp_status = 'kept')) AS val FROM "promise_to_pay" WHERE (promise_due_date <= '2027-01-15') AND (ptp_status IN ('kept', 'partial', 'broken'))
```

#### 催收外呼接通率（`v2_collection_call_connection_rate`）

按作业时间统计已执行电话动作的接通比例，动作以规范作业渠道识别。

负责部门为 催收运营。实库参考值为 **56.84%**。
默认时间字段为 `collection_action.action_time`。

参考 SQL

```sql
SELECT AVG(1.0 * connected_flag) AS val FROM "collection_action" WHERE (contact_channel = 'phone') AND (action_status = 'completed')
```

#### 入催本金（`v2_collection_entry_principal`）

按入催日归属，加总案件入催时未偿本金。

负责部门为 资金财务。实库参考值为 **4,871,581.25 元**。
默认时间字段为 `collection_case.entry_date`。

参考 SQL

```sql
SELECT SUM(entry_principal) AS val FROM "collection_case"
```

#### 催回本金（`v2_collection_recovered_principal`）

按案件入催日归属，加总实际催回的本金。

负责部门为 资金财务。实库参考值为 **2,136,392.74 元**。
默认时间字段为 `collection_case.entry_date`。

参考 SQL

```sql
SELECT SUM(recovered_principal) AS val FROM "collection_case"
```

### 收益与定价

#### 核销补贴金额（`v2_redeemed_coupon_subsidy`）

仅加总已核销券的实际补贴金额。

负责部门为 增长运营。实库参考值为 **26,475.83 元**。
默认时间字段为 `coupon_grant.redeem_time`。

参考 SQL

```sql
SELECT SUM(actual_subsidy_amt) AS val FROM "coupon_grant" WHERE (coupon_status = 'redeemed')
```

#### 放款本金乘年化利率合计（`v2_funded_principal_weighted_rate`）

在逐笔放款上计算合同放款本金乘合同年化利率并求和。

负责部门为 资金财务。实库参考值为 **9,903,931.80 元**。
默认时间字段为 `loan_application.disbursement_time`。

参考 SQL

```sql
SELECT SUM(disbursed_amount * annual_interest_rate) AS val FROM "loan_application" WHERE (loan_status = 'disbursed')
```

#### 放款实收前置费（`v2_upfront_fee_collected`）

加总成功放款时实际扣收的前置费用。

负责部门为 资金财务。实库参考值为 **564,969.23 元**。
默认时间字段为 `loan_application.disbursement_time`。

参考 SQL

```sql
SELECT SUM(upfront_fee) AS val FROM "loan_application" WHERE (loan_status = 'disbursed')
```

#### 还款实收利息费用及罚息（`v2_repayment_charges_collected`）

加总快照日已收到的分期实还利息、费用与罚息。

负责部门为 资金财务。实库参考值为 **3,332,090.25 元**。
默认时间字段为 `repayment_plan.paid_date`。

参考 SQL

```sql
SELECT SUM(paid_interest + paid_fee + paid_penalty) AS val FROM "repayment_plan"
```

#### 提前结清实收违约金（`v2_settlement_penalty_collected`）

加总已完成提前结清记录的实收违约金。

负责部门为 资金财务。实库参考值为 **45,294.30 元**。
默认时间字段为 `early_settlement.settlement_time`。

参考 SQL

```sql
SELECT SUM(early_settle_penalty) AS val FROM "early_settlement" WHERE (settlement_status = 'completed')
```

## 复合指标、公式与血缘

### 获客营销

#### 投放点击率（`v2_channel_click_rate`）

按日和注册渠道加总投放点击数，再除以总曝光数。

负责部门为 增长运营。实库参考值为 **6.89%**。
默认时间字段为 `channel_acquisition_cost.stat_date`。
计算公式为 投放总点击 ÷ 投放总曝光。
关联原子指标为 投放总点击（`v2_ad_clicks`）、投放总曝光（`v2_ad_impressions`）。
直接上游为 `v2_ad_clicks`、`v2_ad_impressions`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT SUM(clicks) AS val FROM "channel_acquisition_cost"
), _den(val) AS (
SELECT SUM(impressions) AS val FROM "channel_acquisition_cost"
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

#### 每新注册用户获客成本（`v2_registration_acquisition_cost`）

广告费和渠道费合计除以去重注册用户数，按注册归因渠道统计。

负责部门为 增长运营。实库参考值为 **726.24 元/人**。
默认时间字段为 `channel_acquisition_cost.stat_date`。
计算公式为 `ROUND(1.0 * {v2_acquisition_total_cost} / NULLIF({v2_ad_attributed_registrations}, 0), 2)`。
关联原子指标为 广告与渠道总花费（`v2_acquisition_total_cost`）、投放归因注册用户数（`v2_ad_attributed_registrations`）。
直接上游为 `v2_acquisition_total_cost`、`v2_ad_attributed_registrations`。

参考 SQL

```sql
SELECT ROUND ( 1.0 * (
SELECT SUM(total_cost) AS val FROM "channel_acquisition_cost"
) / NULLIF ( (
SELECT SUM(registered_users) AS val FROM "channel_acquisition_cost"
) , 0 ) , 2 ) AS val
```

#### 授信到放款转化率（用户口径）（`v2_credit_funding_conversion_users`）

以获批授信的申请时间归属。至少一笔获批授信发生成交放款的去重用户数，除以有获批授信的去重用户数。

负责部门为 增长运营。实库参考值为 **93.87%**。
业务别名为 授信到放款转化率。
默认时间字段为 `credit_application.apply_time`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 获批授信笔数（`v2_approved_credit_count`）、成功放款笔数（`v2_disbursed_count`）。
直接上游为 `v2_approved_credit_count`、`v2_disbursed_count`。

参考 SQL

```sql
SELECT 1.0 * COUNT(DISTINCT l.user_id) / NULLIF(COUNT(DISTINCT c.user_id), 0)
FROM credit_application c
LEFT JOIN loan_application l ON l.credit_apply_id = c.credit_apply_id AND l.loan_status = 'disbursed'
WHERE c.credit_status = 'approved'
```

#### 优惠券核销率（`v2_coupon_redemption_rate`）

按优惠券发放时间归属。已核销券数除以全部已发放券数，含未领取券。

负责部门为 增长运营。实库参考值为 **7.27%**。
默认时间字段为 `coupon_grant.grant_time`。
计算公式为 核销优惠券数 ÷ 发放优惠券数。
关联原子指标为 发放优惠券数（`v2_coupon_granted_count`）、核销优惠券数（`v2_coupon_redeemed_count`）。
直接上游为 `v2_coupon_redeemed_count`、`v2_coupon_granted_count`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT COUNT(*) AS val FROM "coupon_grant" WHERE (coupon_status = 'redeemed')
), _den(val) AS (
SELECT COUNT(*) AS val FROM "coupon_grant"
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

### 授信准入

#### 授信审批通过率（`v2_credit_approval_rate`）

获批授信进件笔数除以已完成审批的进件笔数，按申请时间归属。

负责部门为 授信风控。实库参考值为 **82.38%**。
默认时间字段为 `credit_application.apply_time`。
计算公式为 获批授信笔数 ÷ 已审批授信笔数。
关联原子指标为 获批授信笔数（`v2_approved_credit_count`）、已审批授信笔数（`v2_decided_credit_count`）。
直接上游为 `v2_approved_credit_count`、`v2_decided_credit_count`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT COUNT(*) AS val FROM "credit_application" WHERE (credit_status = 'approved')
), _den(val) AS (
SELECT COUNT(*) AS val FROM "credit_application" WHERE (credit_status IN ('approved', 'rejected'))
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

#### 授信到放款转化率（进件口径）（`v2_credit_funding_conversion_applications`）

以获批授信的申请时间归属。至少有一笔成功支用的获批授信进件数除以获批授信进件总数，多次支用仍计一笔授信进件。

负责部门为 授信风控。实库参考值为 **77.69%**。
业务别名为 授信到放款转化率。
默认时间字段为 `credit_application.apply_time`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 获批授信笔数（`v2_approved_credit_count`）、成功放款笔数（`v2_disbursed_count`）。
直接上游为 `v2_approved_credit_count`、`v2_disbursed_count`。

参考 SQL

```sql
SELECT AVG(1.0 * EXISTS (
    SELECT 1 FROM loan_application l
    WHERE l.credit_apply_id = c.credit_apply_id AND l.loan_status = 'disbursed'
))
FROM credit_application c WHERE c.credit_status = 'approved'
```

#### 授信进件高风险占比（申请时点）（`v2_credit_high_risk_at_application`）

以进件日落入的用户风险拉链区间为准，统计 C/D 等级进件占全部进件的比例。

负责部门为 授信风控。实库参考值为 **41.30%**。
业务别名为 授信进件高风险占比。
默认时间字段为 `credit_application.apply_time`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 授信申请量（`v2_credit_applications`）。
直接上游为 `v2_credit_applications`。

参考 SQL

```sql
SELECT AVG(1.0 * (h.risk_level IN ('C', 'D')))
FROM credit_application c
JOIN user_risk_level_hist h ON h.user_id = c.user_id
  AND date(c.apply_time) >= h.valid_from AND date(c.apply_time) < h.valid_to
```

#### 授信进件高风险占比（当前等级）（`v2_credit_high_risk_current`）

用观测日用户最新风险等级回标所有授信进件，统计当前 C/D 等级对应的进件比例。

负责部门为 客户运营。实库参考值为 **45.78%**。
业务别名为 授信进件高风险占比。
默认时间字段为 `credit_application.apply_time`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 授信申请量（`v2_credit_applications`）。
直接上游为 `v2_credit_applications`。

参考 SQL

```sql
SELECT AVG(1.0 * (u.risk_level IN ('C', 'D')))
FROM credit_application c JOIN user u USING (user_id)
```

### 放款规模

#### 平均单笔放款本金（`v2_average_disbursed_ticket`）

成功放款合同本金合计除以成功放款笔数。

负责部门为 信贷经营。实库参考值为 **6,285.51 元/笔**。
默认时间字段为 `loan_application.disbursement_time`。
计算公式为 `ROUND(1.0 * {v2_disbursed_amount} / NULLIF({v2_disbursed_count}, 0), 2)`。
关联原子指标为 放款本金（交易明细）（`v2_disbursed_amount`）、成功放款笔数（`v2_disbursed_count`）。
直接上游为 `v2_disbursed_amount`、`v2_disbursed_count`。

参考 SQL

```sql
SELECT ROUND ( 1.0 * (
SELECT ROUND(SUM(disbursed_amount), 2) FROM loan_application WHERE loan_status = 'disbursed'
) / NULLIF ( (
SELECT COUNT(*) AS val FROM "loan_application" WHERE (loan_status = 'disbursed')
) , 0 ) , 2 ) AS val
```

### 存量与资产质量

#### FPD7 首逾率（笔数）（`v2_fpd7_loan_rate`）

首期应还日距观测日已超过 7 天的借款中，首期在还清前逾期超过 7 天的借款笔数占比。

负责部门为 资产风控。实库参考值为 **16.05%**。
业务别名为 FPD7 首逾率、FPD7首逾率（笔数）。
默认时间字段为 `loan_application.disbursement_time`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 成功放款笔数（`v2_disbursed_count`）。
直接上游为 `v2_disbursed_count`。

参考 SQL

```sql
SELECT AVG(1.0 * (p.overdue_days > 7))
FROM loan_application l JOIN repayment_plan p USING (loan_apply_id)
WHERE l.loan_status = 'disbursed' AND p.installment_no = 1 AND p.due_date < date('2027-01-15', '-7 days')
```

#### FPD30 首逾率（放款金额）（`v2_fpd30_amount_rate`）

首期应还日距观测日已超过 30 天的借款中，首期逾期超过 30 天的合同放款本金除以这些可观测借款的合同放款本金。

负责部门为 资金财务。实库参考值为 **7.61%**。
业务别名为 FPD30 首逾率、FPD30首逾率（放款金额）。
默认时间字段为 `loan_application.disbursement_time`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 放款本金（交易明细）（`v2_disbursed_amount`）。
直接上游为 `v2_disbursed_amount`。

参考 SQL

```sql
SELECT SUM(CASE WHEN p.overdue_days > 30 THEN l.disbursed_amount ELSE 0 END) / NULLIF(SUM(l.disbursed_amount), 0)
FROM loan_application l JOIN repayment_plan p USING (loan_apply_id)
WHERE l.loan_status = 'disbursed' AND p.installment_no = 1 AND p.due_date < date('2027-01-15', '-30 days')
```

#### M1+ 逾期率（金额）（`v2_m1_plus_principal_rate`）

快照日实际超过 30 天的未偿逾期分期本金，除以在贷未偿本金（含未到期）。部分还款从本金扣除。

负责部门为 资金财务。实库参考值为 **20.11%**。
业务别名为 M1+ 逾期率、M1+逾期率（金额）。
默认时间字段为 `repayment_plan.due_date`。
计算公式为 M1+ 未偿逾期本金 ÷ 在贷未偿本金合计。
关联原子指标为 M1+ 未偿逾期本金（`v2_m1_overdue_principal`）、在贷未偿本金合计（`v2_open_principal`）。
直接上游为 `v2_m1_overdue_principal`、`v2_open_principal`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT SUM(CASE WHEN overdue_days > 30 THEN principal_due - paid_principal ELSE 0 END) AS val FROM "repayment_plan"
), _den(val) AS (
SELECT SUM(principal_due - paid_principal) AS val FROM "repayment_plan"
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

#### M1+ 逾期率（借款笔数）（`v2_m1_plus_loan_rate`）

快照日在贷借款中，存在至少一期超 30 天且仍欠本金的借款占比，每笔借款只计一次。

负责部门为 资产风控。实库参考值为 **42.50%**。
业务别名为 M1+ 逾期率、M1+逾期率（借款笔数）。
默认时间字段为 `repayment_plan.due_date`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 M1+ 未偿逾期本金（`v2_m1_overdue_principal`）、在贷未偿本金合计（`v2_open_principal`）。
直接上游为 `v2_open_principal`、`v2_m1_overdue_principal`。

参考 SQL

```sql
WITH open_loan AS (
    SELECT loan_apply_id, MAX(overdue_days) AS max_dpd
    FROM repayment_plan WHERE principal_due - paid_principal > 0
    GROUP BY loan_apply_id
)
SELECT AVG(1.0 * (max_dpd > 30)) FROM open_loan
```

#### M3+ 逾期率（金额）（`v2_m3_plus_principal_rate`）

快照日实际超过 90 天的未偿逾期分期本金，除以在贷未偿本金（含未到期）。部分还款从本金扣除。

负责部门为 资金财务。实库参考值为 **16.44%**。
业务别名为 M3+ 逾期率、M3+逾期率（金额）。
默认时间字段为 `repayment_plan.due_date`。
计算公式为 M3+ 未偿逾期本金 ÷ 在贷未偿本金合计。
关联原子指标为 M3+ 未偿逾期本金（`v2_m3_overdue_principal`）、在贷未偿本金合计（`v2_open_principal`）。
直接上游为 `v2_m3_overdue_principal`、`v2_open_principal`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT SUM(CASE WHEN overdue_days > 90 THEN principal_due - paid_principal ELSE 0 END) AS val FROM "repayment_plan"
), _den(val) AS (
SELECT SUM(principal_due - paid_principal) AS val FROM "repayment_plan"
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

#### M3+ 逾期率（借款笔数）（`v2_m3_plus_loan_rate`）

快照日在贷借款中，存在至少一期超 90 天且仍欠本金的借款占比，每笔借款只计一次。

负责部门为 资产风控。实库参考值为 **36.16%**。
业务别名为 M3+ 逾期率、M3+逾期率（借款笔数）。
默认时间字段为 `repayment_plan.due_date`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 M3+ 未偿逾期本金（`v2_m3_overdue_principal`）、在贷未偿本金合计（`v2_open_principal`）。
直接上游为 `v2_open_principal`、`v2_m3_overdue_principal`。

参考 SQL

```sql
WITH open_loan AS (
    SELECT loan_apply_id, MAX(overdue_days) AS max_dpd
    FROM repayment_plan WHERE principal_due - paid_principal > 0
    GROUP BY loan_apply_id
)
SELECT AVG(1.0 * (max_dpd > 90)) FROM open_loan
```

#### 在贷本金余额（`v2_outstanding_principal`）

观测日全部还款计划的未偿本金合计，覆盖未到期和逾期本金，已还本金含提前结清和部分回款。

负责部门为 资金财务。实库参考值为 **13,601,316.77 元**。
默认时间字段为 `repayment_plan.due_date`。
计算公式为 `ROUND({v2_open_principal}, 2)`。
关联原子指标为 在贷未偿本金合计（`v2_open_principal`）。
直接上游为 `v2_open_principal`。

参考 SQL

```sql
SELECT ROUND ( (
SELECT SUM(principal_due - paid_principal) AS val FROM "repayment_plan"
) , 2 ) AS val
```

#### 历史曾逾期率（`v2_ever_delinquent_rate`）

首期应还日已过的借款中，截至快照日曾有任何一期晚还或仍逾期的借款占比。

负责部门为 资产风控。实库参考值为 **59.92%**。
默认时间字段为 `loan_application.disbursement_time`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 成功放款笔数（`v2_disbursed_count`）。
直接上游为 `v2_disbursed_count`。

参考 SQL

```sql
WITH loan_history AS (
    SELECT l.loan_apply_id, MIN(p.due_date) first_due, MAX(p.overdue_days) max_dpd
    FROM loan_application l JOIN repayment_plan p USING (loan_apply_id)
    WHERE l.loan_status = 'disbursed' GROUP BY l.loan_apply_id
)
SELECT AVG(1.0 * (max_dpd > 0)) FROM loan_history WHERE first_due < '2027-01-15'
```

### 账龄迁徙

#### M0 → M1 月度迁徙率（`v2_roll_m0_to_m1`）

用相邻完整月末构造借款观察对。起始月末在贷且最大未偿期数逾期天数归属 M0 的观察对中，次月末进入 M1 的比例，结清计入分母。

负责部门为 资产风控。实库参考值为 **3.92%**。
业务别名为 M0→M1月度迁徙率。
默认时间字段为 `repayment_plan.due_date`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 成功放款笔数（`v2_disbursed_count`）、在贷未偿本金合计（`v2_open_principal`）。
直接上游为 `v2_disbursed_count`、`v2_open_principal`。

参考 SQL

```sql
WITH RECURSIVE months(month_start) AS (
    VALUES ('2025-01-01') UNION ALL
    SELECT date(month_start, '+1 month') FROM months WHERE month_start < '2026-12-01'
), cuts AS (
    SELECT date(month_start, '+1 month', '-1 day') AS observed FROM months
), open_loans AS (
    SELECT c.observed, l.loan_apply_id,
           MAX(0, MAX(julianday(c.observed) - julianday(CASE
               WHEN p.extension_date > c.observed THEN p.original_due_date ELSE p.due_date END))) AS age
    FROM cuts c
    JOIN loan_application l ON l.disbursement_time < date(c.observed, '+1 day')
    JOIN repayment_plan p USING (loan_apply_id)
    WHERE (p.paid_date IS NULL OR p.paid_date > c.observed)
    GROUP BY c.observed, l.loan_apply_id
)
SELECT AVG(CASE WHEN next.age BETWEEN 31 AND 60 THEN 1.0 ELSE 0.0 END)
FROM open_loans prev
LEFT JOIN open_loans next ON next.loan_apply_id = prev.loan_apply_id
 AND next.observed = date(prev.observed, 'start of month', '+2 months', '-1 day')
WHERE prev.observed < '2026-12-31' AND prev.age BETWEEN 0 AND 30
```

#### M1 → M2 月度迁徙率（`v2_roll_m1_to_m2`）

用相邻完整月末构造借款观察对。起始月末在贷且最大未偿期数逾期天数归属 M1 的观察对中，次月末进入 M2 的比例，结清计入分母。

负责部门为 资产风控。实库参考值为 **83.64%**。
业务别名为 M1→M2月度迁徙率。
默认时间字段为 `repayment_plan.due_date`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 成功放款笔数（`v2_disbursed_count`）、M1+ 未偿逾期本金（`v2_m1_overdue_principal`）。
直接上游为 `v2_disbursed_count`、`v2_m1_overdue_principal`。

参考 SQL

```sql
WITH RECURSIVE months(month_start) AS (
    VALUES ('2025-01-01') UNION ALL
    SELECT date(month_start, '+1 month') FROM months WHERE month_start < '2026-12-01'
), cuts AS (
    SELECT date(month_start, '+1 month', '-1 day') AS observed FROM months
), open_loans AS (
    SELECT c.observed, l.loan_apply_id,
           MAX(0, MAX(julianday(c.observed) - julianday(CASE
               WHEN p.extension_date > c.observed THEN p.original_due_date ELSE p.due_date END))) AS age
    FROM cuts c
    JOIN loan_application l ON l.disbursement_time < date(c.observed, '+1 day')
    JOIN repayment_plan p USING (loan_apply_id)
    WHERE (p.paid_date IS NULL OR p.paid_date > c.observed)
    GROUP BY c.observed, l.loan_apply_id
)
SELECT AVG(CASE WHEN next.age BETWEEN 61 AND 90 THEN 1.0 ELSE 0.0 END)
FROM open_loans prev
LEFT JOIN open_loans next ON next.loan_apply_id = prev.loan_apply_id
 AND next.observed = date(prev.observed, 'start of month', '+2 months', '-1 day')
WHERE prev.observed < '2026-12-31' AND prev.age BETWEEN 31 AND 60
```

#### Vintage MOB3 M1+ 本金率（`v2_vintage_mob3_m1_principal_rate`）

对放款月后第 3 个自然月末已可观测的放款批次，M1+ 未偿分期本金除以该批次原放款本金。

负责部门为 资产风控。实库参考值为 **2.14%**。
业务别名为 VintageMOB3M1+本金率。
默认时间字段为 `dws_monthly_vintage_risk.cohort_month`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 放款本金（交易明细）（`v2_disbursed_amount`）、M1+ 未偿逾期本金（`v2_m1_overdue_principal`）。
直接上游为 `v2_disbursed_amount`、`v2_m1_overdue_principal`。

参考 SQL

```sql
SELECT SUM(m1_plus_principal) / NULLIF(SUM(disbursed_amt), 0)
FROM dws_monthly_vintage_risk WHERE mob = 3
```

#### Vintage MOB6 M1+ 本金率（`v2_vintage_mob6_m1_principal_rate`）

对放款月后第 6 个自然月末已可观测的放款批次，M1+ 未偿分期本金除以该批次原放款本金。

负责部门为 资产风控。实库参考值为 **4.20%**。
业务别名为 VintageMOB6M1+本金率。
默认时间字段为 `dws_monthly_vintage_risk.cohort_month`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 放款本金（交易明细）（`v2_disbursed_amount`）、M1+ 未偿逾期本金（`v2_m1_overdue_principal`）。
直接上游为 `v2_disbursed_amount`、`v2_m1_overdue_principal`。

参考 SQL

```sql
SELECT SUM(m1_plus_principal) / NULLIF(SUM(disbursed_amt), 0)
FROM dws_monthly_vintage_risk WHERE mob = 6
```

### 还款结清展期

#### 到期分期按时还清率（`v2_installment_on_time_rate`）

快照日已到期分期中，在应还日或之前还清本金的期数占比，提前结清按实际结清日判断。

负责部门为 贷后运营。实库参考值为 **80.10%**。
默认时间字段为 `repayment_plan.due_date`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 已收回本金（`v2_principal_repaid`）。
直接上游为 `v2_principal_repaid`。

参考 SQL

```sql
SELECT AVG(CASE WHEN paid_date <= due_date THEN 1.0 ELSE 0.0 END)
FROM repayment_plan WHERE due_date <= '2027-01-15'
```

#### 提前结清率（`v2_early_settlement_loan_rate`）

首期已到期且产品支持提前结清的已放款借款中，完成提前结清的借款占比。

负责部门为 贷后运营。实库参考值为 **12.09%**。
默认时间字段为 `loan_application.disbursement_time`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 成功放款笔数（`v2_disbursed_count`）、提前结清金额（`v2_early_settlement_amount`）。
直接上游为 `v2_disbursed_count`、`v2_early_settlement_amount`。

参考 SQL

```sql
SELECT AVG(1.0 * (e.loan_apply_id IS NOT NULL))
FROM loan_application l JOIN product_config cfg USING (product_id)
JOIN repayment_plan p ON p.loan_apply_id = l.loan_apply_id AND p.installment_no = 1
LEFT JOIN early_settlement e ON e.loan_apply_id = l.loan_apply_id AND e.settlement_status = 'completed'
WHERE l.loan_status = 'disbursed' AND cfg.allow_early_settle = 1 AND p.due_date <= '2027-01-15'
```

#### 展期率（`v2_extension_loan_rate`）

首期已到期且产品支持展期的已放款借款中，完成展期的借款占比。

负责部门为 贷后运营。实库参考值为 **7.22%**。
默认时间字段为 `loan_application.disbursement_time`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 成功放款笔数（`v2_disbursed_count`）、展期金额（`v2_extension_amount`）。
直接上游为 `v2_disbursed_count`、`v2_extension_amount`。

参考 SQL

```sql
SELECT AVG(1.0 * (e.loan_apply_id IS NOT NULL))
FROM loan_application l JOIN product_config cfg USING (product_id)
JOIN repayment_plan p ON p.loan_apply_id = l.loan_apply_id AND p.installment_no = 1
LEFT JOIN loan_extension e ON e.loan_apply_id = l.loan_apply_id AND e.extension_status = 'effective'
WHERE l.loan_status = 'disbursed' AND cfg.allow_extension = 1 AND p.due_date <= '2027-01-15'
```

### 催收作业

#### 催回率（金额）（`v2_collection_recovery_principal_rate`）

按案件入催日期归属，归因给入催案件的实收本金除以案件入催本金，含部分催回。

负责部门为 资金财务。实库参考值为 **43.85%**。
业务别名为 催回率。
默认时间字段为 `collection_case.entry_date`。
计算公式为 催回本金 ÷ 入催本金。
关联原子指标为 入催本金（`v2_collection_entry_principal`）、催回本金（`v2_collection_recovered_principal`）。
直接上游为 `v2_collection_recovered_principal`、`v2_collection_entry_principal`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT SUM(recovered_principal) AS val FROM "collection_case"
), _den(val) AS (
SELECT SUM(entry_principal) AS val FROM "collection_case"
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

#### 借款入催率（`v2_loan_collection_entry_rate`）

首期账龄在快照日已可达到 M1 的借款中，至少有一个分期入催案件的借款占比。

负责部门为 催收运营。实库参考值为 **20.88%**。
默认时间字段为 `loan_application.disbursement_time`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 入催本金（`v2_collection_entry_principal`）、成功放款笔数（`v2_disbursed_count`）。
直接上游为 `v2_disbursed_count`、`v2_collection_entry_principal`。

参考 SQL

```sql
WITH entered AS (SELECT DISTINCT loan_apply_id FROM collection_case)
SELECT AVG(1.0 * (e.loan_apply_id IS NOT NULL))
FROM loan_application l JOIN repayment_plan p USING (loan_apply_id)
LEFT JOIN entered e USING (loan_apply_id)
WHERE l.loan_status = 'disbursed' AND p.installment_no = 1 AND p.due_date < date('2027-01-15', '-30 days')
```

### 收益与定价

#### 放款加权平均年化利率（`v2_disbursement_weighted_annual_rate`）

按放款日归属，以每笔放款合同本金加权的实际定价年化利率。

负责部门为 资金财务。实库参考值为 **14.75%**。
默认时间字段为 `loan_application.disbursement_time`。
计算公式为 放款本金乘年化利率合计 ÷ 放款本金（交易明细）。
关联原子指标为 放款本金（交易明细）（`v2_disbursed_amount`）、放款本金乘年化利率合计（`v2_funded_principal_weighted_rate`）。
直接上游为 `v2_funded_principal_weighted_rate`、`v2_disbursed_amount`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT SUM(disbursed_amount * annual_interest_rate) AS val FROM "loan_application" WHERE (loan_status = 'disbursed')
), _den(val) AS (
SELECT ROUND(SUM(disbursed_amount), 2) FROM loan_application WHERE loan_status = 'disbursed'
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

#### 综合费率（实收）（`v2_realized_all_in_charge_rate`）

放款批次截至快照日实收的前置服务费、利息、分期费用、逾期罚息和提前结清费合计，扣除已核销费用补贴，再除以放款本金。

负责部门为 资金财务。实库参考值为 **5.83%**。
业务别名为 综合费率。
默认时间字段为 `loan_application.disbursement_time`。
计算公式为 `1.0 * ({v2_upfront_fee_collected} + {v2_repayment_charges_collected} + {v2_settlement_penalty_collected} - {v2_redeemed_coupon_subsidy}) / NULLIF({v2_disbursed_amount}, 0)`。
关联原子指标为 放款本金（交易明细）（`v2_disbursed_amount`）、核销补贴金额（`v2_redeemed_coupon_subsidy`）、还款实收利息费用及罚息（`v2_repayment_charges_collected`）、提前结清实收违约金（`v2_settlement_penalty_collected`）、放款实收前置费（`v2_upfront_fee_collected`）。
直接上游为 `v2_upfront_fee_collected`、`v2_repayment_charges_collected`、`v2_settlement_penalty_collected`、`v2_redeemed_coupon_subsidy`、`v2_disbursed_amount`。

参考 SQL

```sql
SELECT 1.0 * ( (
SELECT SUM(upfront_fee) AS val FROM "loan_application" WHERE (loan_status = 'disbursed')
) + (
SELECT SUM(paid_interest + paid_fee + paid_penalty) AS val FROM "repayment_plan"
) + (
SELECT SUM(early_settle_penalty) AS val FROM "early_settlement" WHERE (settlement_status = 'completed')
) - (
SELECT SUM(actual_subsidy_amt) AS val FROM "coupon_grant" WHERE (coupon_status = 'redeemed')
) ) / NULLIF ( (
SELECT ROUND(SUM(disbursed_amount), 2) FROM loan_application WHERE loan_status = 'disbursed'
) , 0 ) AS val
```

#### 优惠券补贴率（`v2_coupon_subsidy_rate`）

以核销时间统计实际优惠券补贴金额，除以同一观测范围内成功放款的合同本金。

负责部门为 增长运营。实库参考值为 **0.04%**。
默认时间字段为 `coupon_grant.redeem_time`。
计算公式为 核销补贴金额 ÷ 放款本金（交易明细）。
关联原子指标为 放款本金（交易明细）（`v2_disbursed_amount`）、核销补贴金额（`v2_redeemed_coupon_subsidy`）。
直接上游为 `v2_redeemed_coupon_subsidy`、`v2_disbursed_amount`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT SUM(actual_subsidy_amt) AS val FROM "coupon_grant" WHERE (coupon_status = 'redeemed')
), _den(val) AS (
SELECT ROUND(SUM(disbursed_amount), 2) FROM loan_application WHERE loan_status = 'disbursed'
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```
