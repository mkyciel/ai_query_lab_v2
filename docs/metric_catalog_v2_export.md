# 借贷业务指标手册 v2

业务周期 2025-01-01 至 2026-12-31，观测日 2027-01-15。
目录修订号 1，共 95 项指标。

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

### 授信审核率按完成审批的用户数或订单数除以授信申请规模

- 授信审核率（用户）（授信风控）。衡量提交授信申请后完成审核的比例。分子和分母分别按用户去重。
- 授信审核率（订单）（授信风控）。衡量提交授信申请后完成审核的比例。分子和分母均按申请单计数。

### 授信审批通过率按获批用户数或订单数除以已审批规模

- 授信审批通过率（用户）（授信风控）。衡量风控审批本身的通过率。分子和分母分别按用户去重。
- 授信审批通过率（订单）（授信风控）。衡量风控审批本身的通过率。分子和分母均按申请单计数。

### 授信通过率按获批用户数或订单数除以授信申请规模

- 授信通过率（用户）（授信风控）。衡量从提交申请到获批的完整流程转化。分子和分母分别按用户去重。
- 授信通过率（订单）（授信风控）。衡量从提交申请到获批的完整流程转化。分子和分母均按申请单计数。

### 借款审核率按完成审批的用户数或订单数除以借款申请规模

- 借款审核率（用户）（资产风控）。衡量提交借款申请后完成审核的比例。分子和分母分别按用户去重。
- 借款审核率（订单）（资产风控）。衡量提交借款申请后完成审核的比例。分子和分母均按申请单计数。

### 借款审核通过率按审批通过的用户数或订单数除以已审批规模

- 借款审核通过率（用户）（资产风控）。衡量风控审批本身的通过率。分子和分母分别按用户去重。
- 借款审核通过率（订单）（资产风控）。衡量风控审批本身的通过率。分子和分母均按申请单计数。

### 借款或放款通过率按放款成功的用户数或订单数除以借款申请规模

- 借款通过率（用户）（资产风控）。衡量借款申请到实际放款的完整流程转化。分子和分母分别按用户去重。
- 放款通过率（订单）（信贷经营）。衡量借款申请到实际放款的完整流程转化。分子和分母均按申请单计数。

## 原子指标清单

### 获客营销

#### 注册用户数（`user_reg_cnt`）

以注册时间归属，一位用户计一次。

负责部门为 增长运营。实库参考值为 **6,000 人**。
默认时间字段为 `dwd_user_info.register_time`。

参考 SQL

```sql
SELECT COUNT(*) AS val FROM "dwd_user_info"
```

#### 投放总曝光（`mkt_ad_impression_cnt`）

按投放统计日加总广告曝光次数。

负责部门为 增长运营。实库参考值为 **4,060,521 次**。
默认时间字段为 `dws_mkt_channel_cost_daily.stat_date`。

参考 SQL

```sql
SELECT SUM(impressions) AS val FROM "dws_mkt_channel_cost_daily"
```

#### 投放总点击（`mkt_ad_click_cnt`）

按投放统计日加总广告点击次数。

负责部门为 增长运营。实库参考值为 **279,917 次**。
默认时间字段为 `dws_mkt_channel_cost_daily.stat_date`。

参考 SQL

```sql
SELECT SUM(clicks) AS val FROM "dws_mkt_channel_cost_daily"
```

#### 广告与渠道总花费（`mkt_acq_cost_amt`）

按注册归因渠道和统计日加总广告费与渠道费。

负责部门为 增长运营。实库参考值为 **4,357,425.17 元**。
默认时间字段为 `dws_mkt_channel_cost_daily.stat_date`。

参考 SQL

```sql
SELECT SUM(total_cost) AS val FROM "dws_mkt_channel_cost_daily"
```

#### 投放归因注册用户数（`mkt_ad_reg_user_cnt`）

按日期及注册归因渠道加总已去重的注册人数。

负责部门为 增长运营。实库参考值为 **6,000 人**。
默认时间字段为 `dws_mkt_channel_cost_daily.stat_date`。

参考 SQL

```sql
SELECT SUM(registered_users) AS val FROM "dws_mkt_channel_cost_daily"
```

#### 发放优惠券数（`mkt_coupon_grant_cnt`）

统计所有发放记录，包括尚未领取的券。

负责部门为 增长运营。实库参考值为 **9,000 张**。
默认时间字段为 `dwd_mkt_coupon_grant.grant_time`。

参考 SQL

```sql
SELECT COUNT(*) AS val FROM "dwd_mkt_coupon_grant"
```

#### 核销优惠券数（`mkt_coupon_redeem_cnt`）

按发放时间归属，统计已核销的券数。

负责部门为 增长运营。实库参考值为 **654 张**。
默认时间字段为 `dwd_mkt_coupon_grant.grant_time`。

参考 SQL

```sql
SELECT COUNT(*) AS val FROM "dwd_mkt_coupon_grant" WHERE (coupon_status = 'redeemed')
```

#### 活动归因放款用户数（`mkt_campaign_loan_suc_user_cnt`）

计成功放款且有活动归因的去重用户，同一用户跨活动仅计一次。

负责部门为 增长运营。实库参考值为 **769 人**。
默认时间字段为 `dwd_loan_application.disbursement_time`。

参考 SQL

```sql
SELECT COUNT(DISTINCT user_id) AS val FROM "dwd_loan_application" WHERE (loan_status = 'disbursed') AND (campaign_id IS NOT NULL)
```

### 授信准入

#### 申请授信用户数（`credit_apply_user_cnt`）

按申请时间统计有授信申请的去重用户。

负责部门为 授信风控。实库参考值为 **5,267 人**。
默认时间字段为 `dwd_credit_application.apply_time`。

参考 SQL

```sql
SELECT COUNT(DISTINCT user_id) AS val FROM "dwd_credit_application"
```

#### 授信审批用户数（`credit_audit_user_cnt`）

按申请时间统计至少一笔授信完成审批的去重用户。

负责部门为 授信风控。实库参考值为 **5,131 人**。
默认时间字段为 `dwd_credit_application.apply_time`。

参考 SQL

```sql
SELECT COUNT(DISTINCT user_id) AS val FROM "dwd_credit_application" WHERE (credit_status IN ('approved', 'rejected'))
```

#### 授信通过用户数（`credit_suc_user_cnt`）

按申请时间统计至少一笔授信获批的去重用户。

负责部门为 授信风控。实库参考值为 **4,926 人**。
默认时间字段为 `dwd_credit_application.apply_time`。

参考 SQL

```sql
SELECT COUNT(DISTINCT user_id) AS val FROM "dwd_credit_application" WHERE (credit_status = 'approved')
```

#### 授信申请量（`credit_apply_order_cnt`）

按授信申请时间统计所有进件，含待审批进件。

负责部门为 授信风控。实库参考值为 **14,692 笔**。
默认时间字段为 `dwd_credit_application.apply_time`。

参考 SQL

```sql
SELECT COUNT(*) AS val FROM "dwd_credit_application"
```

#### 已审批授信笔数（`credit_audit_order_cnt`）

按授信申请时间归属，统计已通过或拒绝的授信申请。

负责部门为 授信风控。实库参考值为 **14,035 笔**。
默认时间字段为 `dwd_credit_application.apply_time`。

参考 SQL

```sql
SELECT COUNT(*) AS val FROM "dwd_credit_application" WHERE (credit_status IN ('approved', 'rejected'))
```

#### 获批授信笔数（`credit_suc_order_cnt`）

按授信申请时间归属，统计审批通过的授信申请。

负责部门为 授信风控。实库参考值为 **11,562 笔**。
默认时间字段为 `dwd_credit_application.apply_time`。

参考 SQL

```sql
SELECT COUNT(*) AS val FROM "dwd_credit_application" WHERE (credit_status = 'approved')
```

#### 授信通过金额（`credit_suc_amt`）

加总获批授信的最终批准额度。

负责部门为 授信风控。实库参考值为 **163,337,200.00 元**。
业务别名为 获批授信额度。
默认时间字段为 `dwd_credit_application.decision_time`。

参考 SQL

```sql
SELECT SUM(approved_amount) AS val FROM "dwd_credit_application" WHERE (credit_status = 'approved')
```

### 放款规模

#### 申请借款用户数（`loan_apply_user_cnt`）

按申请时间统计有借款申请的去重用户。

负责部门为 资产风控。实库参考值为 **4,777 人**。
默认时间字段为 `dwd_loan_application.apply_time`。

参考 SQL

```sql
SELECT COUNT(DISTINCT user_id) AS val FROM "dwd_loan_application"
```

#### 借款审批用户数（`loan_audit_user_cnt`）

按申请时间统计至少一笔借款完成审批的去重用户。

负责部门为 资产风控。实库参考值为 **4,755 人**。
默认时间字段为 `dwd_loan_application.apply_time`。

参考 SQL

```sql
SELECT COUNT(DISTINCT user_id) AS val FROM "dwd_loan_application" WHERE (decision_status IN ('approved', 'rejected'))
```

#### 借款审批通过用户数（`loan_audit_suc_user_cnt`）

按申请时间统计至少一笔借款审批通过的去重用户。

负责部门为 资产风控。实库参考值为 **4,710 人**。
默认时间字段为 `dwd_loan_application.apply_time`。

参考 SQL

```sql
SELECT COUNT(DISTINCT user_id) AS val FROM "dwd_loan_application" WHERE (decision_status = 'approved')
```

#### 放款成功用户数（`loan_suc_user_cnt`）

按放款时间统计至少一笔实际放款成功的去重用户。

负责部门为 资产风控。实库参考值为 **4,624 人**。
默认时间字段为 `dwd_loan_application.disbursement_time`。

参考 SQL

```sql
SELECT COUNT(DISTINCT user_id) AS val FROM "dwd_loan_application" WHERE (loan_status = 'disbursed')
```

#### 借款申请量（`loan_apply_order_cnt`）

按借款申请时间统计全部支用申请，含获批、拒绝和取消。

负责部门为 信贷经营。实库参考值为 **12,606 笔**。
默认时间字段为 `dwd_loan_application.apply_time`。

参考 SQL

```sql
SELECT COUNT(*) AS val FROM "dwd_loan_application"
```

#### 借款审批订单数（`loan_audit_order_cnt`）

按申请时间统计已审批通过或拒绝的借款申请。

负责部门为 资产风控。实库参考值为 **12,000 笔**。
默认时间字段为 `dwd_loan_application.apply_time`。

参考 SQL

```sql
SELECT COUNT(*) AS val FROM "dwd_loan_application" WHERE (decision_status IN ('approved', 'rejected'))
```

#### 借款审批通过订单数（`loan_audit_suc_order_cnt`）

按申请时间统计审批通过的借款申请。

负责部门为 资产风控。实库参考值为 **11,505 笔**。
默认时间字段为 `dwd_loan_application.apply_time`。

参考 SQL

```sql
SELECT COUNT(*) AS val FROM "dwd_loan_application" WHERE (decision_status = 'approved')
```

#### 成功放款笔数（`loan_suc_order_cnt`）

按放款时间统计已成功放款的借款明细笔数。

负责部门为 信贷经营。实库参考值为 **10,680 笔**。
默认时间字段为 `dwd_loan_application.disbursement_time`。

参考 SQL

```sql
SELECT COUNT(*) AS val FROM "dwd_loan_application" WHERE (loan_status = 'disbursed')
```

#### 放款本金（`loan_suc_amt`）

以放款时间归属，加总成功放款合同本金，采用扣除前置费用前的金额。

负责部门为 信贷经营。实库参考值为 **67,129,300.00 元**。
业务别名为 放款金额。
默认时间字段为 `dwd_loan_application.disbursement_time`。

参考 SQL

```sql
SELECT SUM(disbursed_amount) AS val FROM "dwd_loan_application" WHERE (loan_status = 'disbursed')
```

#### 净到账金额（`loan_net_arrival_amt`）

按资金到账时间归属，加总成功放款记录的实际转账金额。

负责部门为 资金财务。实库参考值为 **66,564,330.77 元**。
默认时间字段为 `dwd_loan_application.fund_arrival_time`。

参考 SQL

```sql
SELECT SUM(actual_transfer_amt) AS val FROM "dwd_loan_application" WHERE (loan_status = 'disbursed')
```

#### 首借用户数（`loan_first_user_cnt`）

按用户首次实际放款时间归属，每个用户最多计一次。

负责部门为 信贷经营。实库参考值为 **4,624 人**。
默认时间字段为 `dwd_loan_application.disbursement_time`。

参考 SQL

```sql
SELECT COUNT(*) AS val FROM "dwd_loan_application" WHERE (loan_status = 'disbursed') AND (is_first_loan = 1)
```

### 存量与资产质量

#### 在贷本金余额（`risk_open_principal_amt`）

在观测日按分期加总应还本金减实还本金。

负责部门为 资金财务。实库参考值为 **13,601,316.77 元**。
业务别名为 在贷未偿本金合计。
默认时间字段为 `dwd_repay_schedule.due_date`。

参考 SQL

```sql
SELECT SUM(principal_due - paid_principal) AS val FROM "dwd_repay_schedule"
```

#### 逾期本金余额（`risk_overdue_principal_amt`）

快照日应还日已过且尚未偿还的分期本金合计。

负责部门为 资产风控。实库参考值为 **2,840,974.59 元**。
默认时间字段为 `dwd_repay_schedule.due_date`。

参考 SQL

```sql
SELECT SUM(principal_due - paid_principal) AS val FROM "dwd_repay_schedule" WHERE (overdue_days > 0)
```

#### M1+ 未偿逾期本金（`risk_m1_overdue_amt`）

在快照日加总逾期超过 30 天的分期未偿本金。

负责部门为 资金财务。实库参考值为 **2,735,188.51 元**。
默认时间字段为 `dwd_repay_schedule.due_date`。

参考 SQL

```sql
SELECT SUM(CASE WHEN overdue_days > 30 THEN principal_due - paid_principal ELSE 0 END) AS val FROM "dwd_repay_schedule"
```

#### M3+ 未偿逾期本金（`risk_m3_overdue_amt`）

在快照日加总逾期超过 90 天的分期未偿本金。

负责部门为 资金财务。实库参考值为 **2,236,512.55 元**。
默认时间字段为 `dwd_repay_schedule.due_date`。

参考 SQL

```sql
SELECT SUM(CASE WHEN overdue_days > 90 THEN principal_due - paid_principal ELSE 0 END) AS val FROM "dwd_repay_schedule"
```

### 账龄迁徙

#### MOB3 M1+ 逾期本金（`risk_vintage_mob3_m1_amt`）

按放款批次月归属，取账龄第 3 月，计入逾期超过 30 天的未偿本金。

负责部门为 资产风控。实库参考值为 **1,253,997.29 元**。
默认时间字段为 `dws_risk_vintage_monthly.cohort_month`。

参考 SQL

```sql
SELECT SUM(m1_plus_principal) AS val FROM "dws_risk_vintage_monthly" WHERE (mob = 3)
```

#### MOB3 放款本金（`risk_vintage_mob3_loan_amt`）

按放款批次月归属，取账龄第 3 月，计入该批次原始放款本金。

负责部门为 资产风控。实库参考值为 **58,656,100.00 元**。
默认时间字段为 `dws_risk_vintage_monthly.cohort_month`。

参考 SQL

```sql
SELECT SUM(disbursed_amt) AS val FROM "dws_risk_vintage_monthly" WHERE (mob = 3)
```

#### MOB6 M1+ 逾期本金（`risk_vintage_mob6_m1_amt`）

按放款批次月归属，取账龄第 6 月，计入逾期超过 30 天的未偿本金。

负责部门为 资产风控。实库参考值为 **2,125,787.44 元**。
默认时间字段为 `dws_risk_vintage_monthly.cohort_month`。

参考 SQL

```sql
SELECT SUM(m1_plus_principal) AS val FROM "dws_risk_vintage_monthly" WHERE (mob = 6)
```

#### MOB6 放款本金（`risk_vintage_mob6_loan_amt`）

按放款批次月归属，取账龄第 6 月，计入该批次原始放款本金。

负责部门为 资产风控。实库参考值为 **50,640,300.00 元**。
默认时间字段为 `dws_risk_vintage_monthly.cohort_month`。

参考 SQL

```sql
SELECT SUM(disbursed_amt) AS val FROM "dws_risk_vintage_monthly" WHERE (mob = 6)
```

### 还款结清展期

#### 已收回本金（`repay_principal_amt`）

截至快照日实际偿还的分期本金，含部分还款和由提前结清清偿的本金。

负责部门为 贷后运营。实库参考值为 **53,527,983.23 元**。
默认时间字段为 `dwd_repay_schedule.paid_date`。

参考 SQL

```sql
SELECT SUM(paid_principal) AS val FROM "dwd_repay_schedule"
```

#### 按时还清分期数（`repay_ontime_inst_cnt`）

统计截至观测日已到期且最晚在到期日还清的分期。

负责部门为 贷后运营。实库参考值为 **52,771 期**。
默认时间字段为 `dwd_repay_schedule.due_date`。

参考 SQL

```sql
SELECT COUNT(*) AS val FROM "dwd_repay_schedule" WHERE (due_date <= '2027-01-15') AND (paid_date <= due_date)
```

#### 已到期分期总数（`repay_due_inst_cnt`）

统计截至观测日已到期的分期。

负责部门为 贷后运营。实库参考值为 **65,882 期**。
默认时间字段为 `dwd_repay_schedule.due_date`。

参考 SQL

```sql
SELECT COUNT(*) AS val FROM "dwd_repay_schedule" WHERE (due_date <= '2027-01-15')
```

#### 提前结清金额（`repay_early_settle_amt`）

按结清时间归属。加总实际提前结清款，含剩余本金与提前结清费用。

负责部门为 贷后运营。实库参考值为 **3,469,713.27 元**。
默认时间字段为 `dwd_repay_early_settlement.settlement_time`。

参考 SQL

```sql
SELECT SUM(total_settled_amt) AS val FROM "dwd_repay_early_settlement" WHERE (settlement_status = 'completed')
```

#### 展期金额（`repay_extension_amt`）

按展期生效时间归属。加总发生有效展期时重排的未到期本金。

负责部门为 贷后运营。实库参考值为 **1,902,333.70 元**。
默认时间字段为 `dwd_repay_loan_extension.effective_time`。

参考 SQL

```sql
SELECT SUM(extended_principal) AS val FROM "dwd_repay_loan_extension" WHERE (extension_status = 'effective')
```

### 催收作业

#### 入催本金（`coll_entry_principal_amt`）

按入催日归属，加总案件入催时未偿本金。

负责部门为 资金财务。实库参考值为 **4,871,581.25 元**。
默认时间字段为 `dwd_coll_case.entry_date`。

参考 SQL

```sql
SELECT SUM(entry_principal) AS val FROM "dwd_coll_case"
```

#### 催回本金（`coll_recovered_principal_amt`）

按案件入催日归属，加总实际催回的本金。

负责部门为 资金财务。实库参考值为 **2,136,392.74 元**。
默认时间字段为 `dwd_coll_case.entry_date`。

参考 SQL

```sql
SELECT SUM(recovered_principal) AS val FROM "dwd_coll_case"
```

#### 全额催回结案数（`coll_recovered_case_cnt`）

统计已全额催回且结案的案件。

负责部门为 催收运营。实库参考值为 **1,923 件**。
默认时间字段为 `dwd_coll_case.entry_date`。

参考 SQL

```sql
SELECT COUNT(*) AS val FROM "dwd_coll_case" WHERE (case_status = 'recovered') AND (close_flag = 1)
```

#### 入催总案件数（`coll_entry_case_cnt`）

统计全部入催案件，含尚未结案的案件。

负责部门为 催收运营。实库参考值为 **5,523 件**。
默认时间字段为 `dwd_coll_case.entry_date`。

参考 SQL

```sql
SELECT COUNT(*) AS val FROM "dwd_coll_case"
```

#### 足额履约 PTP 数（`coll_ptp_kept_cnt`）

统计已到期且足额履约的还款承诺。

负责部门为 催收运营。实库参考值为 **1,493 次**。
默认时间字段为 `dwd_coll_ptp.promise_due_date`。

参考 SQL

```sql
SELECT COUNT(*) AS val FROM "dwd_coll_ptp" WHERE (promise_due_date <= '2027-01-15') AND (ptp_status = 'kept')
```

#### 到期已定果 PTP 总数（`coll_ptp_mature_cnt`）

统计已到期且结果为足额、部分履约或违约的还款承诺。

负责部门为 催收运营。实库参考值为 **4,064 次**。
默认时间字段为 `dwd_coll_ptp.promise_due_date`。

参考 SQL

```sql
SELECT COUNT(*) AS val FROM "dwd_coll_ptp" WHERE (promise_due_date <= '2027-01-15') AND (ptp_status IN ('kept', 'partial', 'broken'))
```

#### 电话外呼接通次数（`coll_call_connected_cnt`）

统计已执行且接通的电话外呼。

负责部门为 催收运营。实库参考值为 **10,037 次**。
默认时间字段为 `dwd_coll_action.action_time`。

参考 SQL

```sql
SELECT COUNT(*) AS val FROM "dwd_coll_action" WHERE (contact_channel = 'phone') AND (action_status = 'completed') AND (connected_flag = 1)
```

#### 已执行电话外呼总次数（`coll_call_completed_cnt`）

统计全部已执行的电话外呼。

负责部门为 催收运营。实库参考值为 **17,658 次**。
默认时间字段为 `dwd_coll_action.action_time`。

参考 SQL

```sql
SELECT COUNT(*) AS val FROM "dwd_coll_action" WHERE (contact_channel = 'phone') AND (action_status = 'completed')
```

### 收益与定价

#### 放款本金乘年化利率合计（`rev_loan_weighted_rate_amt`）

在逐笔放款上计算合同放款本金乘合同年化利率并求和。

负责部门为 资金财务。实库参考值为 **9,903,931.80 元·率**。
默认时间字段为 `dwd_loan_application.disbursement_time`。

参考 SQL

```sql
SELECT SUM(disbursed_amount * annual_interest_rate) AS val FROM "dwd_loan_application" WHERE (loan_status = 'disbursed')
```

#### 放款实收前置费（`rev_upfront_fee_amt`）

加总成功放款时实际扣收的前置费用。

负责部门为 资金财务。实库参考值为 **564,969.23 元**。
默认时间字段为 `dwd_loan_application.disbursement_time`。

参考 SQL

```sql
SELECT SUM(upfront_fee) AS val FROM "dwd_loan_application" WHERE (loan_status = 'disbursed')
```

#### 还款实收利息费用及罚息（`rev_repay_charge_amt`）

加总快照日已收到的分期实还利息、费用与罚息。

负责部门为 资金财务。实库参考值为 **3,332,090.25 元**。
默认时间字段为 `dwd_repay_schedule.paid_date`。

参考 SQL

```sql
SELECT SUM(paid_interest + paid_fee + paid_penalty) AS val FROM "dwd_repay_schedule"
```

#### 提前结清实收违约金（`rev_settle_penalty_amt`）

加总已完成提前结清记录的实收违约金。

负责部门为 资金财务。实库参考值为 **45,294.30 元**。
默认时间字段为 `dwd_repay_early_settlement.settlement_time`。

参考 SQL

```sql
SELECT SUM(early_settle_penalty) AS val FROM "dwd_repay_early_settlement" WHERE (settlement_status = 'completed')
```

#### 核销补贴金额（`rev_coupon_subsidy_amt`）

仅加总已核销券的实际补贴金额。

负责部门为 增长运营。实库参考值为 **26,475.83 元**。
默认时间字段为 `dwd_mkt_coupon_grant.redeem_time`。

参考 SQL

```sql
SELECT SUM(actual_subsidy_amt) AS val FROM "dwd_mkt_coupon_grant" WHERE (coupon_status = 'redeemed')
```

## 复合指标、公式与血缘

### 获客营销

#### 投放点击率（`mkt_ad_click_rate`）

按日和注册渠道加总投放点击数，再除以总曝光数。

负责部门为 增长运营。实库参考值为 **6.89%**。
默认时间字段为 `dws_mkt_channel_cost_daily.stat_date`。
计算公式为 投放总点击 ÷ 投放总曝光。
关联原子指标为 投放总点击（`mkt_ad_click_cnt`）、投放总曝光（`mkt_ad_impression_cnt`）。
直接上游为 `mkt_ad_click_cnt`、`mkt_ad_impression_cnt`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT SUM(clicks) AS val FROM "dws_mkt_channel_cost_daily"
), _den(val) AS (
SELECT SUM(impressions) AS val FROM "dws_mkt_channel_cost_daily"
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

#### 每新注册用户获客成本（`mkt_reg_cost_avg_amt`）

广告费和渠道费合计除以去重注册用户数，按注册归因渠道统计。

负责部门为 增长运营。实库参考值为 **726.24 元/人**。
默认时间字段为 `dws_mkt_channel_cost_daily.stat_date`。
计算公式为 `ROUND(1.0 * {mkt_acq_cost_amt} / NULLIF({mkt_ad_reg_user_cnt}, 0), 2)`。
关联原子指标为 广告与渠道总花费（`mkt_acq_cost_amt`）、投放归因注册用户数（`mkt_ad_reg_user_cnt`）。
直接上游为 `mkt_acq_cost_amt`、`mkt_ad_reg_user_cnt`。

参考 SQL

```sql
WITH _ref_0(val) AS (
SELECT SUM(total_cost) AS val FROM "dws_mkt_channel_cost_daily"
), _ref_1(val) AS (
SELECT SUM(registered_users) AS val FROM "dws_mkt_channel_cost_daily"
)
SELECT ROUND ( 1.0 * CAST((SELECT val FROM _ref_0) AS REAL) / NULLIF ( CAST((SELECT val FROM _ref_1) AS REAL) , 0 ) , 2 ) AS val
```

#### 优惠券核销率（`mkt_coupon_redeem_rate`）

按优惠券发放时间归属。已核销券数除以全部已发放券数，含未领取券。

负责部门为 增长运营。实库参考值为 **7.27%**。
默认时间字段为 `dwd_mkt_coupon_grant.grant_time`。
计算公式为 核销优惠券数 ÷ 发放优惠券数。
关联原子指标为 发放优惠券数（`mkt_coupon_grant_cnt`）、核销优惠券数（`mkt_coupon_redeem_cnt`）。
直接上游为 `mkt_coupon_redeem_cnt`、`mkt_coupon_grant_cnt`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT COUNT(*) AS val FROM "dwd_mkt_coupon_grant" WHERE (coupon_status = 'redeemed')
), _den(val) AS (
SELECT COUNT(*) AS val FROM "dwd_mkt_coupon_grant"
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

#### 授信到放款转化率（用户口径）（`credit_to_loan_user_rate`）

以获批授信的申请时间归属。至少一笔获批授信发生成交放款的去重用户数，除以有获批授信的去重用户数。

负责部门为 增长运营。实库参考值为 **93.87%**。
业务别名为 授信到放款转化率。
默认时间字段为 `dwd_credit_application.apply_time`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 授信通过用户数（`credit_suc_user_cnt`）、放款成功用户数（`loan_suc_user_cnt`）。
直接上游为 `credit_suc_user_cnt`、`loan_suc_user_cnt`。

参考 SQL

```sql
SELECT 1.0 * COUNT(DISTINCT l.user_id) / NULLIF(COUNT(DISTINCT c.user_id), 0)
FROM dwd_credit_application c
LEFT JOIN dwd_loan_application l ON l.credit_apply_id = c.credit_apply_id AND l.loan_status = 'disbursed'
WHERE c.credit_status = 'approved'
```

### 授信准入

#### 授信审核率（用户）（`credit_audit_user_rate`）

衡量提交授信申请后完成审核的比例。分子和分母分别按用户去重。

负责部门为 授信风控。实库参考值为 **97.42%**。
业务别名为 授信审核率。
默认时间字段为 `dwd_credit_application.apply_time`。
计算公式为 授信审批用户数 ÷ 申请授信用户数。
关联原子指标为 申请授信用户数（`credit_apply_user_cnt`）、授信审批用户数（`credit_audit_user_cnt`）。
直接上游为 `credit_audit_user_cnt`、`credit_apply_user_cnt`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT COUNT(DISTINCT user_id) AS val FROM "dwd_credit_application" WHERE (credit_status IN ('approved', 'rejected'))
), _den(val) AS (
SELECT COUNT(DISTINCT user_id) AS val FROM "dwd_credit_application"
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

#### 授信审批通过率（用户）（`credit_audit_suc_user_rate`）

衡量风控审批本身的通过率。分子和分母分别按用户去重。

负责部门为 授信风控。实库参考值为 **96.00%**。
业务别名为 授信审批通过率。
默认时间字段为 `dwd_credit_application.apply_time`。
计算公式为 授信通过用户数 ÷ 授信审批用户数。
关联原子指标为 授信审批用户数（`credit_audit_user_cnt`）、授信通过用户数（`credit_suc_user_cnt`）。
直接上游为 `credit_suc_user_cnt`、`credit_audit_user_cnt`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT COUNT(DISTINCT user_id) AS val FROM "dwd_credit_application" WHERE (credit_status = 'approved')
), _den(val) AS (
SELECT COUNT(DISTINCT user_id) AS val FROM "dwd_credit_application" WHERE (credit_status IN ('approved', 'rejected'))
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

#### 授信通过率（用户）（`credit_suc_user_rate`）

衡量从提交申请到获批的完整流程转化。分子和分母分别按用户去重。

负责部门为 授信风控。实库参考值为 **93.53%**。
业务别名为 授信通过率。
默认时间字段为 `dwd_credit_application.apply_time`。
计算公式为 授信通过用户数 ÷ 申请授信用户数。
关联原子指标为 申请授信用户数（`credit_apply_user_cnt`）、授信通过用户数（`credit_suc_user_cnt`）。
直接上游为 `credit_suc_user_cnt`、`credit_apply_user_cnt`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT COUNT(DISTINCT user_id) AS val FROM "dwd_credit_application" WHERE (credit_status = 'approved')
), _den(val) AS (
SELECT COUNT(DISTINCT user_id) AS val FROM "dwd_credit_application"
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

#### 授信审核率（订单）（`credit_audit_order_rate`）

衡量提交授信申请后完成审核的比例。分子和分母均按申请单计数。

负责部门为 授信风控。实库参考值为 **95.53%**。
业务别名为 授信审核率。
默认时间字段为 `dwd_credit_application.apply_time`。
计算公式为 已审批授信笔数 ÷ 授信申请量。
关联原子指标为 授信申请量（`credit_apply_order_cnt`）、已审批授信笔数（`credit_audit_order_cnt`）。
直接上游为 `credit_audit_order_cnt`、`credit_apply_order_cnt`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT COUNT(*) AS val FROM "dwd_credit_application" WHERE (credit_status IN ('approved', 'rejected'))
), _den(val) AS (
SELECT COUNT(*) AS val FROM "dwd_credit_application"
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

#### 授信审批通过率（订单）（`credit_audit_suc_order_rate`）

衡量风控审批本身的通过率。分子和分母均按申请单计数。

负责部门为 授信风控。实库参考值为 **82.38%**。
业务别名为 授信审批通过率。
默认时间字段为 `dwd_credit_application.apply_time`。
计算公式为 获批授信笔数 ÷ 已审批授信笔数。
关联原子指标为 已审批授信笔数（`credit_audit_order_cnt`）、获批授信笔数（`credit_suc_order_cnt`）。
直接上游为 `credit_suc_order_cnt`、`credit_audit_order_cnt`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT COUNT(*) AS val FROM "dwd_credit_application" WHERE (credit_status = 'approved')
), _den(val) AS (
SELECT COUNT(*) AS val FROM "dwd_credit_application" WHERE (credit_status IN ('approved', 'rejected'))
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

#### 授信通过率（订单）（`credit_suc_order_rate`）

衡量从提交申请到获批的完整流程转化。分子和分母均按申请单计数。

负责部门为 授信风控。实库参考值为 **78.70%**。
业务别名为 授信通过率。
默认时间字段为 `dwd_credit_application.apply_time`。
计算公式为 获批授信笔数 ÷ 授信申请量。
关联原子指标为 授信申请量（`credit_apply_order_cnt`）、获批授信笔数（`credit_suc_order_cnt`）。
直接上游为 `credit_suc_order_cnt`、`credit_apply_order_cnt`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT COUNT(*) AS val FROM "dwd_credit_application" WHERE (credit_status = 'approved')
), _den(val) AS (
SELECT COUNT(*) AS val FROM "dwd_credit_application"
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

#### 授信件均（`credit_avg_amt`）

以授信审批时间归属，获批金额合计除以获批授信笔数，四舍五入到分。问“平均授信额度”或“平均授信金额”时，默认按授信件均（按笔平均）直接回答，无需澄清。

负责部门为 授信风控。实库参考值为 **14,127.07 元/笔**。
业务别名为 平均授信金额、平均授信额度。
默认时间字段为 `dwd_credit_application.decision_time`。
计算公式为 `ROUND(1.0 * {credit_suc_amt} / NULLIF({credit_suc_order_cnt}, 0), 2)`。
关联原子指标为 授信通过金额（`credit_suc_amt`）、获批授信笔数（`credit_suc_order_cnt`）。
直接上游为 `credit_suc_amt`、`credit_suc_order_cnt`。

参考 SQL

```sql
WITH _ref_0(val) AS (
SELECT SUM(approved_amount) AS val FROM "dwd_credit_application" WHERE (credit_status = 'approved')
), _ref_1(val) AS (
SELECT COUNT(*) AS val FROM "dwd_credit_application" WHERE (credit_status = 'approved')
)
SELECT ROUND ( 1.0 * CAST((SELECT val FROM _ref_0) AS REAL) / NULLIF ( CAST((SELECT val FROM _ref_1) AS REAL) , 0 ) , 2 ) AS val
```

#### 授信到放款转化率（进件口径）（`credit_to_loan_order_rate`）

以获批授信的申请时间归属。至少有一笔成功支用的获批授信进件数除以获批授信进件总数，多次支用仍计一笔授信进件。

负责部门为 授信风控。实库参考值为 **77.69%**。
业务别名为 授信到放款转化率。
默认时间字段为 `dwd_credit_application.apply_time`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 获批授信笔数（`credit_suc_order_cnt`）、成功放款笔数（`loan_suc_order_cnt`）。
直接上游为 `credit_suc_order_cnt`、`loan_suc_order_cnt`。

参考 SQL

```sql
SELECT AVG(1.0 * EXISTS (
    SELECT 1 FROM dwd_loan_application l
    WHERE l.credit_apply_id = c.credit_apply_id AND l.loan_status = 'disbursed'
))
FROM dwd_credit_application c WHERE c.credit_status = 'approved'
```

#### 授信进件高风险占比（申请时点）（`credit_high_risk_apply_rate`）

以进件日落入的用户风险拉链区间为准，统计 C/D 等级进件占全部进件的比例。

负责部门为 授信风控。实库参考值为 **41.51%**。
业务别名为 授信进件高风险占比。
默认时间字段为 `dwd_credit_application.apply_time`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 授信申请量（`credit_apply_order_cnt`）。
直接上游为 `credit_apply_order_cnt`。

参考 SQL

```sql
SELECT AVG(1.0 * (h.risk_level IN ('C', 'D')))
FROM dwd_credit_application c
JOIN dwd_user_risk_level_hist h ON h.user_id = c.user_id
  AND date(c.apply_time) >= h.valid_from AND date(c.apply_time) < h.valid_to
```

#### 授信进件高风险占比（当前等级）（`credit_high_risk_curr_rate`）

用观测日用户最新风险等级回标所有授信进件，统计当前 C/D 等级对应的进件比例。

负责部门为 客户运营。实库参考值为 **45.84%**。
业务别名为 授信进件高风险占比。
默认时间字段为 `dwd_credit_application.apply_time`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 授信申请量（`credit_apply_order_cnt`）。
直接上游为 `credit_apply_order_cnt`。

参考 SQL

```sql
SELECT AVG(1.0 * (u.risk_level IN ('C', 'D')))
FROM dwd_credit_application c JOIN dwd_user_info u ON c.user_id = u.user_id
```

### 放款规模

#### 借款审核率（用户）（`loan_audit_user_rate`）

衡量提交借款申请后完成审核的比例。分子和分母分别按用户去重。

负责部门为 资产风控。实库参考值为 **99.54%**。
业务别名为 借款审核率。
默认时间字段为 `dwd_loan_application.apply_time`。
计算公式为 借款审批用户数 ÷ 申请借款用户数。
关联原子指标为 申请借款用户数（`loan_apply_user_cnt`）、借款审批用户数（`loan_audit_user_cnt`）。
直接上游为 `loan_audit_user_cnt`、`loan_apply_user_cnt`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT COUNT(DISTINCT user_id) AS val FROM "dwd_loan_application" WHERE (decision_status IN ('approved', 'rejected'))
), _den(val) AS (
SELECT COUNT(DISTINCT user_id) AS val FROM "dwd_loan_application"
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

#### 借款审核通过率（用户）（`loan_audit_suc_user_rate`）

衡量风控审批本身的通过率。分子和分母分别按用户去重。

负责部门为 资产风控。实库参考值为 **99.05%**。
业务别名为 借款审核通过率。
默认时间字段为 `dwd_loan_application.apply_time`。
计算公式为 借款审批通过用户数 ÷ 借款审批用户数。
关联原子指标为 借款审批通过用户数（`loan_audit_suc_user_cnt`）、借款审批用户数（`loan_audit_user_cnt`）。
直接上游为 `loan_audit_suc_user_cnt`、`loan_audit_user_cnt`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT COUNT(DISTINCT user_id) AS val FROM "dwd_loan_application" WHERE (decision_status = 'approved')
), _den(val) AS (
SELECT COUNT(DISTINCT user_id) AS val FROM "dwd_loan_application" WHERE (decision_status IN ('approved', 'rejected'))
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

#### 借款通过率（用户）（`loan_suc_user_rate`）

衡量借款申请到实际放款的完整流程转化。分子和分母分别按用户去重。

负责部门为 资产风控。实库参考值为 **96.80%**。
业务别名为 借款通过率、放款通过率。
默认时间字段为 `dwd_loan_application.apply_time`。
计算公式为 放款成功用户数 ÷ 申请借款用户数。
关联原子指标为 申请借款用户数（`loan_apply_user_cnt`）、放款成功用户数（`loan_suc_user_cnt`）。
直接上游为 `loan_suc_user_cnt`、`loan_apply_user_cnt`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT COUNT(DISTINCT user_id) AS val FROM "dwd_loan_application" WHERE (loan_status = 'disbursed')
), _den(val) AS (
SELECT COUNT(DISTINCT user_id) AS val FROM "dwd_loan_application"
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

#### 借款审核率（订单）（`loan_audit_order_rate`）

衡量提交借款申请后完成审核的比例。分子和分母均按申请单计数。

负责部门为 资产风控。实库参考值为 **95.19%**。
业务别名为 借款审核率。
默认时间字段为 `dwd_loan_application.apply_time`。
计算公式为 借款审批订单数 ÷ 借款申请量。
关联原子指标为 借款申请量（`loan_apply_order_cnt`）、借款审批订单数（`loan_audit_order_cnt`）。
直接上游为 `loan_audit_order_cnt`、`loan_apply_order_cnt`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT COUNT(*) AS val FROM "dwd_loan_application" WHERE (decision_status IN ('approved', 'rejected'))
), _den(val) AS (
SELECT COUNT(*) AS val FROM "dwd_loan_application"
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

#### 借款审核通过率（订单）（`loan_audit_suc_order_rate`）

衡量风控审批本身的通过率。分子和分母均按申请单计数。

负责部门为 资产风控。实库参考值为 **95.88%**。
业务别名为 借款审核通过率。
默认时间字段为 `dwd_loan_application.apply_time`。
计算公式为 借款审批通过订单数 ÷ 借款审批订单数。
关联原子指标为 借款审批订单数（`loan_audit_order_cnt`）、借款审批通过订单数（`loan_audit_suc_order_cnt`）。
直接上游为 `loan_audit_suc_order_cnt`、`loan_audit_order_cnt`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT COUNT(*) AS val FROM "dwd_loan_application" WHERE (decision_status = 'approved')
), _den(val) AS (
SELECT COUNT(*) AS val FROM "dwd_loan_application" WHERE (decision_status IN ('approved', 'rejected'))
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

#### 放款通过率（订单）（`loan_suc_order_rate`）

衡量借款申请到实际放款的完整流程转化。分子和分母均按申请单计数。

负责部门为 信贷经营。实库参考值为 **84.72%**。
业务别名为 放款通过率、借款通过率。
默认时间字段为 `dwd_loan_application.apply_time`。
计算公式为 成功放款笔数 ÷ 借款申请量。
关联原子指标为 借款申请量（`loan_apply_order_cnt`）、成功放款笔数（`loan_suc_order_cnt`）。
直接上游为 `loan_suc_order_cnt`、`loan_apply_order_cnt`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT COUNT(*) AS val FROM "dwd_loan_application" WHERE (loan_status = 'disbursed')
), _den(val) AS (
SELECT COUNT(*) AS val FROM "dwd_loan_application"
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

#### 平均单笔放款本金（`loan_avg_amt`）

成功放款合同本金合计除以成功放款笔数。

负责部门为 信贷经营。实库参考值为 **6,285.51 元/笔**。
业务别名为 放款件均。
默认时间字段为 `dwd_loan_application.disbursement_time`。
计算公式为 `ROUND(1.0 * {loan_suc_amt} / NULLIF({loan_suc_order_cnt}, 0), 2)`。
关联原子指标为 放款本金（`loan_suc_amt`）、成功放款笔数（`loan_suc_order_cnt`）。
直接上游为 `loan_suc_amt`、`loan_suc_order_cnt`。

参考 SQL

```sql
WITH _ref_0(val) AS (
SELECT SUM(disbursed_amount) AS val FROM "dwd_loan_application" WHERE (loan_status = 'disbursed')
), _ref_1(val) AS (
SELECT COUNT(*) AS val FROM "dwd_loan_application" WHERE (loan_status = 'disbursed')
)
SELECT ROUND ( 1.0 * CAST((SELECT val FROM _ref_0) AS REAL) / NULLIF ( CAST((SELECT val FROM _ref_1) AS REAL) , 0 ) , 2 ) AS val
```

### 存量与资产质量

#### M1+ 逾期率（金额）（`risk_m1_amt_rate`）

快照日实际超过 30 天的未偿逾期分期本金，除以在贷未偿本金（含未到期）。部分还款从本金扣除。

负责部门为 资金财务。实库参考值为 **20.11%**。
业务别名为 M1+ 逾期率、M1+逾期率（金额）。
默认时间字段为 `dwd_repay_schedule.due_date`。
计算公式为 M1+ 未偿逾期本金 ÷ 在贷本金余额。
关联原子指标为 M1+ 未偿逾期本金（`risk_m1_overdue_amt`）、在贷本金余额（`risk_open_principal_amt`）。
直接上游为 `risk_m1_overdue_amt`、`risk_open_principal_amt`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT SUM(CASE WHEN overdue_days > 30 THEN principal_due - paid_principal ELSE 0 END) AS val FROM "dwd_repay_schedule"
), _den(val) AS (
SELECT SUM(principal_due - paid_principal) AS val FROM "dwd_repay_schedule"
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

#### M1+ 逾期率（借款笔数）（`risk_m1_order_rate`）

快照日在贷借款中，存在至少一期超 30 天且仍欠本金的借款占比，每笔借款只计一次。

负责部门为 资产风控。实库参考值为 **42.50%**。
业务别名为 M1+ 逾期率、M1+逾期率（借款笔数）。
默认时间字段为 `dwd_repay_schedule.due_date`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 M1+ 未偿逾期本金（`risk_m1_overdue_amt`）、在贷本金余额（`risk_open_principal_amt`）。
直接上游为 `risk_open_principal_amt`、`risk_m1_overdue_amt`。

参考 SQL

```sql
WITH open_loan AS (
    SELECT loan_apply_id, MAX(overdue_days) AS max_dpd
    FROM dwd_repay_schedule WHERE principal_due - paid_principal > 0
    GROUP BY loan_apply_id
)
SELECT AVG(1.0 * (max_dpd > 30)) FROM open_loan
```

#### M3+ 逾期率（金额）（`risk_m3_amt_rate`）

快照日实际超过 90 天的未偿逾期分期本金，除以在贷未偿本金（含未到期）。部分还款从本金扣除。

负责部门为 资金财务。实库参考值为 **16.44%**。
业务别名为 M3+ 逾期率、M3+逾期率（金额）。
默认时间字段为 `dwd_repay_schedule.due_date`。
计算公式为 M3+ 未偿逾期本金 ÷ 在贷本金余额。
关联原子指标为 M3+ 未偿逾期本金（`risk_m3_overdue_amt`）、在贷本金余额（`risk_open_principal_amt`）。
直接上游为 `risk_m3_overdue_amt`、`risk_open_principal_amt`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT SUM(CASE WHEN overdue_days > 90 THEN principal_due - paid_principal ELSE 0 END) AS val FROM "dwd_repay_schedule"
), _den(val) AS (
SELECT SUM(principal_due - paid_principal) AS val FROM "dwd_repay_schedule"
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

#### M3+ 逾期率（借款笔数）（`risk_m3_order_rate`）

快照日在贷借款中，存在至少一期超 90 天且仍欠本金的借款占比，每笔借款只计一次。

负责部门为 资产风控。实库参考值为 **36.16%**。
业务别名为 M3+ 逾期率、M3+逾期率（借款笔数）。
默认时间字段为 `dwd_repay_schedule.due_date`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 M3+ 未偿逾期本金（`risk_m3_overdue_amt`）、在贷本金余额（`risk_open_principal_amt`）。
直接上游为 `risk_open_principal_amt`、`risk_m3_overdue_amt`。

参考 SQL

```sql
WITH open_loan AS (
    SELECT loan_apply_id, MAX(overdue_days) AS max_dpd
    FROM dwd_repay_schedule WHERE principal_due - paid_principal > 0
    GROUP BY loan_apply_id
)
SELECT AVG(1.0 * (max_dpd > 90)) FROM open_loan
```

#### FPD7 首逾率（笔数）（`risk_fpd7_order_rate`）

首期应还日距观测日已超过 7 天的借款中，首期在还清前逾期超过 7 天的借款笔数占比。

负责部门为 资产风控。实库参考值为 **16.05%**。
业务别名为 FPD7 首逾率、FPD7首逾率（笔数）。
默认时间字段为 `dwd_loan_application.disbursement_time`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 成功放款笔数（`loan_suc_order_cnt`）。
直接上游为 `loan_suc_order_cnt`。

参考 SQL

```sql
SELECT AVG(1.0 * (p.overdue_days > 7))
FROM dwd_loan_application l JOIN dwd_repay_schedule p ON l.loan_apply_id = p.loan_apply_id
WHERE l.loan_status = 'disbursed' AND p.installment_no = 1 AND p.due_date < date('2027-01-15', '-7 days')
```

#### FPD30 首逾率（放款金额）（`risk_fpd30_amt_rate`）

首期应还日距观测日已超过 30 天的借款中，首期逾期超过 30 天的合同放款本金除以这些可观测借款的合同放款本金。

负责部门为 资金财务。实库参考值为 **7.61%**。
业务别名为 FPD30 首逾率、FPD30首逾率（放款金额）。
默认时间字段为 `dwd_loan_application.disbursement_time`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 放款本金（`loan_suc_amt`）。
直接上游为 `loan_suc_amt`。

参考 SQL

```sql
SELECT SUM(CASE WHEN p.overdue_days > 30 THEN l.disbursed_amount ELSE 0 END) / NULLIF(SUM(l.disbursed_amount), 0)
FROM dwd_loan_application l JOIN dwd_repay_schedule p ON l.loan_apply_id = p.loan_apply_id
WHERE l.loan_status = 'disbursed' AND p.installment_no = 1 AND p.due_date < date('2027-01-15', '-30 days')
```

#### 历史曾逾期率（`risk_ever_overdue_order_rate`）

首期应还日已过的借款中，截至快照日曾有任何一期晚还或仍逾期的借款占比。

负责部门为 资产风控。实库参考值为 **59.92%**。
默认时间字段为 `dwd_loan_application.disbursement_time`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 成功放款笔数（`loan_suc_order_cnt`）。
直接上游为 `loan_suc_order_cnt`。

参考 SQL

```sql
WITH loan_history AS (
    SELECT l.loan_apply_id, MIN(p.due_date) first_due, MAX(p.overdue_days) max_dpd
    FROM dwd_loan_application l JOIN dwd_repay_schedule p ON l.loan_apply_id = p.loan_apply_id
    WHERE l.loan_status = 'disbursed' GROUP BY l.loan_apply_id
)
SELECT AVG(1.0 * (max_dpd > 0)) FROM loan_history WHERE first_due < '2027-01-15'
```

### 账龄迁徙

#### M0 → M1 月度迁徙率（`risk_roll_m0_m1_rate`）

用相邻完整月末构造借款观察对。起始月末在贷且最大未偿期数逾期天数归属 M0 的观察对中，次月末进入 M1 的比例，结清计入分母。

负责部门为 资产风控。实库参考值为 **3.92%**。
业务别名为 M0→M1月度迁徙率。
默认时间字段为 `dwd_repay_schedule.due_date`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 成功放款笔数（`loan_suc_order_cnt`）、在贷本金余额（`risk_open_principal_amt`）。
直接上游为 `loan_suc_order_cnt`、`risk_open_principal_amt`。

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
    JOIN dwd_loan_application l ON l.disbursement_time < date(c.observed, '+1 day')
    JOIN dwd_repay_schedule p ON l.loan_apply_id = p.loan_apply_id
    WHERE (p.paid_date IS NULL OR p.paid_date > c.observed)
    GROUP BY c.observed, l.loan_apply_id
)
SELECT AVG(CASE WHEN next.age BETWEEN 31 AND 60 THEN 1.0 ELSE 0.0 END)
FROM open_loans prev
LEFT JOIN open_loans next ON next.loan_apply_id = prev.loan_apply_id
 AND next.observed = date(prev.observed, 'start of month', '+2 months', '-1 day')
WHERE prev.observed < '2026-12-31' AND prev.age BETWEEN 0 AND 30
```

#### M1 → M2 月度迁徙率（`risk_roll_m1_m2_rate`）

用相邻完整月末构造借款观察对。起始月末在贷且最大未偿期数逾期天数归属 M1 的观察对中，次月末进入 M2 的比例，结清计入分母。

负责部门为 资产风控。实库参考值为 **83.64%**。
业务别名为 M1→M2月度迁徙率。
默认时间字段为 `dwd_repay_schedule.due_date`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 成功放款笔数（`loan_suc_order_cnt`）、M1+ 未偿逾期本金（`risk_m1_overdue_amt`）。
直接上游为 `loan_suc_order_cnt`、`risk_m1_overdue_amt`。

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
    JOIN dwd_loan_application l ON l.disbursement_time < date(c.observed, '+1 day')
    JOIN dwd_repay_schedule p ON l.loan_apply_id = p.loan_apply_id
    WHERE (p.paid_date IS NULL OR p.paid_date > c.observed)
    GROUP BY c.observed, l.loan_apply_id
)
SELECT AVG(CASE WHEN next.age BETWEEN 61 AND 90 THEN 1.0 ELSE 0.0 END)
FROM open_loans prev
LEFT JOIN open_loans next ON next.loan_apply_id = prev.loan_apply_id
 AND next.observed = date(prev.observed, 'start of month', '+2 months', '-1 day')
WHERE prev.observed < '2026-12-31' AND prev.age BETWEEN 31 AND 60
```

#### Vintage MOB3 M1+ 本金率（`risk_vintage_mob3_m1_rate`）

对放款月后第 3 个自然月末已可观测的放款批次，M1+ 未偿分期本金除以该批次原放款本金。

负责部门为 资产风控。实库参考值为 **2.14%**。
业务别名为 VintageMOB3M1+本金率。
默认时间字段为 `dws_risk_vintage_monthly.cohort_month`。
计算公式为 MOB3 M1+ 逾期本金 ÷ MOB3 放款本金。
关联原子指标为 MOB3 放款本金（`risk_vintage_mob3_loan_amt`）、MOB3 M1+ 逾期本金（`risk_vintage_mob3_m1_amt`）。
直接上游为 `risk_vintage_mob3_m1_amt`、`risk_vintage_mob3_loan_amt`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT SUM(m1_plus_principal) AS val FROM "dws_risk_vintage_monthly" WHERE (mob = 3)
), _den(val) AS (
SELECT SUM(disbursed_amt) AS val FROM "dws_risk_vintage_monthly" WHERE (mob = 3)
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

#### Vintage MOB6 M1+ 本金率（`risk_vintage_mob6_m1_rate`）

对放款月后第 6 个自然月末已可观测的放款批次，M1+ 未偿分期本金除以该批次原放款本金。

负责部门为 资产风控。实库参考值为 **4.20%**。
业务别名为 VintageMOB6M1+本金率。
默认时间字段为 `dws_risk_vintage_monthly.cohort_month`。
计算公式为 MOB6 M1+ 逾期本金 ÷ MOB6 放款本金。
关联原子指标为 MOB6 放款本金（`risk_vintage_mob6_loan_amt`）、MOB6 M1+ 逾期本金（`risk_vintage_mob6_m1_amt`）。
直接上游为 `risk_vintage_mob6_m1_amt`、`risk_vintage_mob6_loan_amt`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT SUM(m1_plus_principal) AS val FROM "dws_risk_vintage_monthly" WHERE (mob = 6)
), _den(val) AS (
SELECT SUM(disbursed_amt) AS val FROM "dws_risk_vintage_monthly" WHERE (mob = 6)
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

### 还款结清展期

#### 到期分期按时还清率（`repay_ontime_inst_rate`）

快照日已到期分期中，在应还日或之前还清本金的期数占比，提前结清按实际结清日判断。

负责部门为 贷后运营。实库参考值为 **80.10%**。
默认时间字段为 `dwd_repay_schedule.due_date`。
计算公式为 按时还清分期数 ÷ 已到期分期总数。
关联原子指标为 已到期分期总数（`repay_due_inst_cnt`）、按时还清分期数（`repay_ontime_inst_cnt`）。
直接上游为 `repay_ontime_inst_cnt`、`repay_due_inst_cnt`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT COUNT(*) AS val FROM "dwd_repay_schedule" WHERE (due_date <= '2027-01-15') AND (paid_date <= due_date)
), _den(val) AS (
SELECT COUNT(*) AS val FROM "dwd_repay_schedule" WHERE (due_date <= '2027-01-15')
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

#### 提前结清率（`repay_early_settle_order_rate`）

首期已到期且产品支持提前结清的已放款借款中，完成提前结清的借款占比。

负责部门为 贷后运营。实库参考值为 **12.09%**。
默认时间字段为 `dwd_loan_application.disbursement_time`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 成功放款笔数（`loan_suc_order_cnt`）、提前结清金额（`repay_early_settle_amt`）。
直接上游为 `loan_suc_order_cnt`、`repay_early_settle_amt`。

参考 SQL

```sql
SELECT AVG(1.0 * (e.loan_apply_id IS NOT NULL))
FROM dwd_loan_application l JOIN dim_loan_product cfg ON l.product_id = cfg.product_id
JOIN dwd_repay_schedule p ON p.loan_apply_id = l.loan_apply_id AND p.installment_no = 1
LEFT JOIN dwd_repay_early_settlement e ON e.loan_apply_id = l.loan_apply_id AND e.settlement_status = 'completed'
WHERE l.loan_status = 'disbursed' AND cfg.allow_early_settle = 1 AND p.due_date <= '2027-01-15'
```

#### 展期率（`repay_extension_order_rate`）

首期已到期且产品支持展期的已放款借款中，完成展期的借款占比。

负责部门为 贷后运营。实库参考值为 **7.22%**。
默认时间字段为 `dwd_loan_application.disbursement_time`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 成功放款笔数（`loan_suc_order_cnt`）、展期金额（`repay_extension_amt`）。
直接上游为 `loan_suc_order_cnt`、`repay_extension_amt`。

参考 SQL

```sql
SELECT AVG(1.0 * (e.loan_apply_id IS NOT NULL))
FROM dwd_loan_application l JOIN dim_loan_product cfg ON l.product_id = cfg.product_id
JOIN dwd_repay_schedule p ON p.loan_apply_id = l.loan_apply_id AND p.installment_no = 1
LEFT JOIN dwd_repay_loan_extension e ON e.loan_apply_id = l.loan_apply_id AND e.extension_status = 'effective'
WHERE l.loan_status = 'disbursed' AND cfg.allow_extension = 1 AND p.due_date <= '2027-01-15'
```

### 催收作业

#### 催回率（金额）（`coll_recovery_amt_rate`）

按案件入催日期归属，归因给入催案件的实收本金除以案件入催本金，含部分催回。

负责部门为 资金财务。实库参考值为 **43.85%**。
业务别名为 催回率。
默认时间字段为 `dwd_coll_case.entry_date`。
计算公式为 催回本金 ÷ 入催本金。
关联原子指标为 入催本金（`coll_entry_principal_amt`）、催回本金（`coll_recovered_principal_amt`）。
直接上游为 `coll_recovered_principal_amt`、`coll_entry_principal_amt`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT SUM(recovered_principal) AS val FROM "dwd_coll_case"
), _den(val) AS (
SELECT SUM(entry_principal) AS val FROM "dwd_coll_case"
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

#### 催回率（案件数）（`coll_recovery_case_rate`）

完全收回且已结案的催收案件数除以入催案件总数。

负责部门为 催收运营。实库参考值为 **34.82%**。
业务别名为 催回率。
默认时间字段为 `dwd_coll_case.entry_date`。
计算公式为 全额催回结案数 ÷ 入催总案件数。
关联原子指标为 入催总案件数（`coll_entry_case_cnt`）、全额催回结案数（`coll_recovered_case_cnt`）。
直接上游为 `coll_recovered_case_cnt`、`coll_entry_case_cnt`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT COUNT(*) AS val FROM "dwd_coll_case" WHERE (case_status = 'recovered') AND (close_flag = 1)
), _den(val) AS (
SELECT COUNT(*) AS val FROM "dwd_coll_case"
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

#### 借款入催率（`coll_entry_order_rate`）

首期账龄在快照日已可达到 M1 的借款中，至少有一个分期入催案件的借款占比。

负责部门为 催收运营。实库参考值为 **20.88%**。
默认时间字段为 `dwd_loan_application.disbursement_time`。
按业务口径对齐记录后计算，具体条件见参考 SQL。
关联原子指标为 入催本金（`coll_entry_principal_amt`）、成功放款笔数（`loan_suc_order_cnt`）。
直接上游为 `loan_suc_order_cnt`、`coll_entry_principal_amt`。

参考 SQL

```sql
WITH entered AS (SELECT DISTINCT loan_apply_id FROM dwd_coll_case)
SELECT AVG(1.0 * (e.loan_apply_id IS NOT NULL))
FROM dwd_loan_application l JOIN dwd_repay_schedule p ON l.loan_apply_id = p.loan_apply_id
LEFT JOIN entered e ON l.loan_apply_id = e.loan_apply_id
WHERE l.loan_status = 'disbursed' AND p.installment_no = 1 AND p.due_date < date('2027-01-15', '-30 days')
```

#### PTP 履约率（`coll_ptp_kept_rate`）

承诺应还日已到且履约结果已确定的记录中，按承诺足额还款的占比。

负责部门为 催收运营。实库参考值为 **36.74%**。
业务别名为 PTP履约率。
默认时间字段为 `dwd_coll_ptp.promise_due_date`。
计算公式为 足额履约 PTP 数 ÷ 到期已定果 PTP 总数。
关联原子指标为 足额履约 PTP 数（`coll_ptp_kept_cnt`）、到期已定果 PTP 总数（`coll_ptp_mature_cnt`）。
直接上游为 `coll_ptp_kept_cnt`、`coll_ptp_mature_cnt`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT COUNT(*) AS val FROM "dwd_coll_ptp" WHERE (promise_due_date <= '2027-01-15') AND (ptp_status = 'kept')
), _den(val) AS (
SELECT COUNT(*) AS val FROM "dwd_coll_ptp" WHERE (promise_due_date <= '2027-01-15') AND (ptp_status IN ('kept', 'partial', 'broken'))
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

#### 催收外呼接通率（`coll_call_connect_rate`）

按作业时间统计已执行电话动作的接通比例，动作以规范作业渠道识别。

负责部门为 催收运营。实库参考值为 **56.84%**。
默认时间字段为 `dwd_coll_action.action_time`。
计算公式为 电话外呼接通次数 ÷ 已执行电话外呼总次数。
关联原子指标为 已执行电话外呼总次数（`coll_call_completed_cnt`）、电话外呼接通次数（`coll_call_connected_cnt`）。
直接上游为 `coll_call_connected_cnt`、`coll_call_completed_cnt`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT COUNT(*) AS val FROM "dwd_coll_action" WHERE (contact_channel = 'phone') AND (action_status = 'completed') AND (connected_flag = 1)
), _den(val) AS (
SELECT COUNT(*) AS val FROM "dwd_coll_action" WHERE (contact_channel = 'phone') AND (action_status = 'completed')
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

### 收益与定价

#### 放款加权平均年化利率（`rev_loan_weighted_annual_rate`）

按放款日归属，以每笔放款合同本金加权的实际定价年化利率。

负责部门为 资金财务。实库参考值为 **14.75%**。
默认时间字段为 `dwd_loan_application.disbursement_time`。
计算公式为 放款本金乘年化利率合计 ÷ 放款本金。
关联原子指标为 放款本金（`loan_suc_amt`）、放款本金乘年化利率合计（`rev_loan_weighted_rate_amt`）。
直接上游为 `rev_loan_weighted_rate_amt`、`loan_suc_amt`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT SUM(disbursed_amount * annual_interest_rate) AS val FROM "dwd_loan_application" WHERE (loan_status = 'disbursed')
), _den(val) AS (
SELECT SUM(disbursed_amount) AS val FROM "dwd_loan_application" WHERE (loan_status = 'disbursed')
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```

#### 综合费率（实收）（`rev_all_in_charge_rate`）

放款批次截至快照日实收的前置服务费、利息、分期费用、逾期罚息和提前结清费合计，扣除已核销费用补贴，再除以放款本金。

负责部门为 资金财务。实库参考值为 **5.83%**。
业务别名为 综合费率。
默认时间字段为 `dwd_loan_application.disbursement_time`。
计算公式为 `1.0 * ({rev_upfront_fee_amt} + {rev_repay_charge_amt} + {rev_settle_penalty_amt} - {rev_coupon_subsidy_amt}) / NULLIF({loan_suc_amt}, 0)`。
关联原子指标为 放款本金（`loan_suc_amt`）、核销补贴金额（`rev_coupon_subsidy_amt`）、还款实收利息费用及罚息（`rev_repay_charge_amt`）、提前结清实收违约金（`rev_settle_penalty_amt`）、放款实收前置费（`rev_upfront_fee_amt`）。
直接上游为 `rev_upfront_fee_amt`、`rev_repay_charge_amt`、`rev_settle_penalty_amt`、`rev_coupon_subsidy_amt`、`loan_suc_amt`。

参考 SQL

```sql
WITH _ref_0(val) AS (
SELECT SUM(upfront_fee) AS val FROM "dwd_loan_application" WHERE (loan_status = 'disbursed')
), _ref_1(val) AS (
SELECT SUM(paid_interest + paid_fee + paid_penalty) AS val FROM "dwd_repay_schedule"
), _ref_2(val) AS (
SELECT SUM(early_settle_penalty) AS val FROM "dwd_repay_early_settlement" WHERE (settlement_status = 'completed')
), _ref_3(val) AS (
SELECT SUM(actual_subsidy_amt) AS val FROM "dwd_mkt_coupon_grant" WHERE (coupon_status = 'redeemed')
), _ref_4(val) AS (
SELECT SUM(disbursed_amount) AS val FROM "dwd_loan_application" WHERE (loan_status = 'disbursed')
)
SELECT 1.0 * ( CAST((SELECT val FROM _ref_0) AS REAL) + CAST((SELECT val FROM _ref_1) AS REAL) + CAST((SELECT val FROM _ref_2) AS REAL) - CAST((SELECT val FROM _ref_3) AS REAL) ) / NULLIF ( CAST((SELECT val FROM _ref_4) AS REAL) , 0 ) AS val
```

#### 优惠券补贴率（`rev_coupon_subsidy_rate`）

以核销时间统计实际优惠券补贴金额，除以同一观测范围内成功放款的合同本金。

负责部门为 增长运营。实库参考值为 **0.04%**。
默认时间字段为 `dwd_mkt_coupon_grant.redeem_time`。
计算公式为 核销补贴金额 ÷ 放款本金。
关联原子指标为 放款本金（`loan_suc_amt`）、核销补贴金额（`rev_coupon_subsidy_amt`）。
直接上游为 `rev_coupon_subsidy_amt`、`loan_suc_amt`。

参考 SQL

```sql
WITH _num(val) AS (
SELECT SUM(actual_subsidy_amt) AS val FROM "dwd_mkt_coupon_grant" WHERE (coupon_status = 'redeemed')
), _den(val) AS (
SELECT SUM(disbursed_amount) AS val FROM "dwd_loan_application" WHERE (loan_status = 'disbursed')
)
SELECT 1.0 * (SELECT val FROM _num) / NULLIF((SELECT val FROM _den), 0) AS val
```
