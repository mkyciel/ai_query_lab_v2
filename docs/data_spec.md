# 借贷业务模拟数据字段说明

## 数据范围

- 统计周期：2025-01-01 至 2025-06-30
- 用户数：5,000 左右
- 授信申请：8,000 左右
- 借款申请：4,000 左右
- 还款计划：20,000 至 30,000 行
- 数据格式：UTF-8 CSV

## 表一 user 用户表

`data/business/lending.db` 中的 `user` 表。

主键：`user_id`

| 字段 | 类型 | 说明 |
|---|---|---|
| user_id | string | 用户唯一标识，例如 U000001 |
| register_time | datetime | 注册时间 |
| gender | string | male、female、unknown |
| age | integer | 18 至 60 |
| city_level | string | first、second、third、other |
| region | string | 大区：east_china、north_china、south_china、west_china |
| channel | string | **注册渠道**：organic、app、partner、telemarketing（注意与授信/借款动作渠道区分） |
| risk_level | string | 注册初始风险分层：A、B、C、D |
| phone_masked | string | 模拟脱敏手机号（敏感列，仅用于 SQL 防火墙拦截演练） |

## 表二 credit_application 授信申请记录表

`data/business/lending.db` 中的 `credit_application` 表。

主键：`credit_apply_id`

关联键：`user_id` 关联 user.user_id

| 字段 | 类型 | 说明 |
|---|---|---|
| credit_apply_id | string | 授信申请唯一标识 |
| user_id | string | 申请用户 |
| channel | string | **授信动作渠道**：app、h5、mini_program、partner_api（表示发起授信的渠道，区别于注册渠道） |
| product_type | string | 产品类型：cash_loan（现金贷）、installment（分期消费）、credit_line（循环额度） |
| apply_time | datetime | 申请时间，不早于注册时间 |
| apply_amount | decimal | 用户申请额度 |
| approved_amount | decimal | 审批通过额度，拒绝时为 0 |
| credit_status | string | approved、rejected、pending |
| risk_grade | string | A、B、C、D |
| reject_reason | string | 拒绝原因；通过时为空 |
| decision_time | datetime | 审批决策时间，不早于申请时间 |

## 表三 loan_application 借款申请记录表

`data/business/lending.db` 中的 `loan_application` 表。

主键：`loan_apply_id`

关联键：`user_id` 关联 user.user_id；`credit_apply_id` 关联 credit_application.credit_apply_id（1 笔授信可对应 1~3 笔借款，即 1:N 关系）

| 字段 | 类型 | 说明 |
|---|---|---|
| loan_apply_id | string | 借款申请唯一标识 |
| user_id | string | 借款用户 |
| credit_apply_id | string | 对应的已通过授信申请 |
| channel | string | **借款动作渠道**：app、h5、mini_program、partner_api（表示发起借款/支用的渠道，区别于注册渠道与授信渠道） |
| product_type | string | 产品类型：cash_loan、installment、credit_line |
| apply_time | datetime | 借款申请时间 |
| loan_amount | decimal | 申请借款金额 |
| term_months | integer | 3、6、9、12 个月 |
| annual_interest_rate | decimal | 年化利率，例如 0.18 |
| loan_status | string | approved、rejected、cancelled、disbursed |
| disbursement_time | datetime | 放款时间；未放款时为空 |
| disbursed_amount | decimal | 实际放款本金，未放款时为 0（不含服务费） |
| service_fee | decimal | 放款服务费，仅已放款时有值 |

## 表四 repayment_plan 还款计划表

`data/business/lending.db` 中的 `repayment_plan` 表。

主键：`repayment_id`

关联键：`loan_apply_id` 关联 loan_application.loan_apply_id

| 字段 | 类型 | 说明 |
|---|---|---|
| repayment_id | string | 还款计划唯一标识 |
| loan_apply_id | string | 借款申请 |
| installment_no | integer | 期数，从 1 开始 |
| due_date | date | 应还日期 |
| principal_due | decimal | 应还本金 |
| interest_due | decimal | 应还利息 |
| total_due | decimal | 应还总额 |
| paid_date | date | 实际还款日期；未还为空 |
| paid_principal | decimal | 已还本金 |
| paid_interest | decimal | 已还利息 |
| repayment_status | string | paid、unpaid、overdue |
| overdue_days | integer | 逾期天数，未逾期为 0 |

## 第一批指标

| 指标 | 口径 |
|---|---|
| 授信申请数 | 统计期间 credit_application 记录数 |
| 授信通过率 | approved 授信申请数 / 授信申请总数，不含 pending |
| 平均授信额度 | approved_amount 大于 0 的授信记录平均值 |
| 借款申请数 | 统计期间 loan_application 记录数 |
| 借款转化率 | 借款申请用户数 / 授信通过用户数 |
| 放款金额 | loan_status = disbursed 的 disbursed_amount 之和 |
| 平均借款金额 | 已放款记录的 disbursed_amount 平均值 |
| 应还金额 | repayment_plan.total_due 之和 |
| 已还金额 | paid_principal + paid_interest 之和 |
| 还款完成率 | paid 期数 / 已到期还款期数 |
| 逾期率 | overdue 期数 / 已到期还款期数 |
| 逾期本金 | overdue 记录 principal_due 之和 |

## 生成后的最低检查

程序需要检查主键重复、外键孤儿记录、时间顺序、金额关系，以及授信、借款和还款记录数量。
