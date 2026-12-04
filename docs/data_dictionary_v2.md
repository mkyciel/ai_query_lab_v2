# 借贷数仓数据字典 v2

业务周期为 **2025-01-01 至 2026-12-31（24 个月）**，快照观测日 **`as_of = 2027-01-15`**。数仓包含 **20 张表、368 个字段**。注册、申请、放款和投放归属各自业务日。贷后实绩可延续至观测日，计划到期日可以晚于观测日。

| 层级 | 表 | 每行代表 |
| --- | --- | --- |
| DIM 配置与维度 | `dim_loan_product`、`dim_loan_pricing_tier`、`dim_mkt_campaign` | 产品、产品定价有效版本、营销活动 |
| DWD 用户明细及拉链 | `dwd_user_info`、`dwd_user_tag`、`dwd_user_risk_level_hist`、`dwd_user_city_level_hist` | 用户、用户标签快照、风险或城市分层有效版本 |
| DWD 交易与作业明细 | `dwd_mkt_coupon_grant`、`dwd_credit_bureau_snapshot`、`dwd_credit_application`、`dwd_loan_application`、`dwd_repay_schedule`、`dwd_repay_early_settlement`、`dwd_repay_loan_extension`、`dwd_coll_case`、`dwd_coll_action`、`dwd_coll_ptp` | 业务记录，粒度见逐表说明 |
| DWS 汇总 | `dws_mkt_channel_cost_daily`、`dws_loan_summary_daily`、`dws_risk_vintage_monthly` | 渠道投放日事实、经营日报分组、放款月批次观察分组 |

库内没有真实个人身份信息（PII）。以下 5 列均为合成脱敏值，按敏感列管理，不用于分析、示例、导出或关联。

- `dwd_user_info.phone_masked`
- `dwd_user_info.id_card_masked`
- `dwd_user_info.bank_card_masked`
- `dwd_user_info.email_masked`
- `dwd_coll_action.contact_phone_masked`

## 表间关系

下表按明细表外键列出所有物理关系。一个父表记录可对应多条子表记录，唯一关系与可空关联见逐表说明及表后说明。

| 子表字段 | 对应父表字段 |
| --- | --- |
| `dwd_user_risk_level_hist.user_id` | `dwd_user_info.user_id` |
| `dwd_user_city_level_hist.user_id` | `dwd_user_info.user_id` |
| `dwd_user_tag.user_id` | `dwd_user_info.user_id` |
| `dim_loan_pricing_tier.product_id` | `dim_loan_product.product_id` |
| `dim_mkt_campaign.product_id` | `dim_loan_product.product_id` |
| `dwd_mkt_coupon_grant.loan_apply_id` | `dwd_loan_application.loan_apply_id` |
| `dwd_mkt_coupon_grant.user_id` | `dwd_user_info.user_id` |
| `dwd_mkt_coupon_grant.campaign_id` | `dim_mkt_campaign.campaign_id` |
| `dwd_credit_bureau_snapshot.user_id` | `dwd_user_info.user_id` |
| `dwd_credit_application.bureau_snapshot_id` | `dwd_credit_bureau_snapshot.bureau_snapshot_id` |
| `dwd_credit_application.campaign_id` | `dim_mkt_campaign.campaign_id` |
| `dwd_credit_application.product_id` | `dim_loan_product.product_id` |
| `dwd_credit_application.user_id` | `dwd_user_info.user_id` |
| `dwd_loan_application.pricing_id` | `dim_loan_pricing_tier.pricing_id` |
| `dwd_loan_application.campaign_id` | `dim_mkt_campaign.campaign_id` |
| `dwd_loan_application.product_id` | `dim_loan_product.product_id` |
| `dwd_loan_application.credit_apply_id` | `dwd_credit_application.credit_apply_id` |
| `dwd_loan_application.user_id` | `dwd_user_info.user_id` |
| `dwd_repay_schedule.loan_apply_id` | `dwd_loan_application.loan_apply_id` |
| `dwd_repay_early_settlement.user_id` | `dwd_user_info.user_id` |
| `dwd_repay_early_settlement.loan_apply_id` | `dwd_loan_application.loan_apply_id` |
| `dwd_repay_loan_extension.user_id` | `dwd_user_info.user_id` |
| `dwd_repay_loan_extension.loan_apply_id` | `dwd_loan_application.loan_apply_id` |
| `dwd_coll_case.user_id` | `dwd_user_info.user_id` |
| `dwd_coll_case.repayment_id` | `dwd_repay_schedule.repayment_id` |
| `dwd_coll_case.loan_apply_id` | `dwd_loan_application.loan_apply_id` |
| `dwd_coll_action.case_id` | `dwd_coll_case.case_id` |
| `dwd_coll_ptp.user_id` | `dwd_user_info.user_id` |
| `dwd_coll_ptp.action_id` | `dwd_coll_action.action_id` |
| `dwd_coll_ptp.case_id` | `dwd_coll_case.case_id` |

- 用户可有多版风险和城市记录，标签表按用户一对一。授信与征信快照按编号一对一。获批授信可对应多笔借款支用，已放款借款可对应多期还款。用借款筛选授信额度时，先按授信 ID 去重，避免重复加总。
- 一笔借款在提前结清或展期表中各至多一条记录。一个还款期次至多对应一个催收案件。一个案件可有多次作业，至多对应一笔还款承诺，承诺还可追溯至对应动作。
- 活动到授信或借款的关联可为空。优惠券必须关联发放活动和用户，核销后才关联对应借款。活动表中的归因人数在活动内去重，跨活动仍可能重复。
- 投放日事实按 `stat_date` 与注册归因渠道 `channel` 对齐注册及用户首次授信、首贷日期，属于业务归因关系。经营日报汇总授信和借款，按统计日、业务动作渠道、产品类别及大区对账。Vintage 汇总放款和还款，按放款月、MOB、产品、风险等级对账。两张 DWS 表均为汇总粒度，用各自组合键比较口径，不能直接并入逐笔交易后再加总。

### SCD2 拉链使用

查发生申请、放款或其他业务动作时的用户等级，按 `user_id` 关联拉链表，取满足 `valid_from <= 业务日期 < valid_to` 的一行。业务时间戳先取日期。起始日属于新版，结束日归下一版。同一用户有效期连续。查当前等级时取 `is_current = 1`，开放结束日为 `9999-12-31`。用户表中的 `risk_level`、`city_level` 与 `region` 也是最新值。授信审批评级和贷款定价评级各自是交易字段，可能与同日的用户维度等级有差别。

## 逐表字段

字段类型为 SQLite 声明类型。主键业务上均必填（含 SQLite 的整数主键）。日期、时间戳、月份分别采用 `YYYY-MM-DD`、`YYYY-MM-DD HH:MM:SS`、`YYYY-MM`。金额以人民币元计，小数比例按 0–1 存储（例如 0.12 表示 12%），百分数数值按 0–100 存储。布尔均为 0 否、1 是。

| 公共枚举 | 有效值 |
| --- | --- |
| 渠道 | `app` 应用端、`h5` 网页端、`mini_program` 小程序、`partner_api` 合作方接口。相同枚举用于不同业务动作时，依字段所在表确定含义。 |
| 区域 | `east_china` 华东、`north_china` 华北、`south_china` 华南、`west_china` 华西 |
| 城市等级 | `first` 一线、`second` 二线、`third` 三线、`other` 其他 |
| 风险等级 | `A`、`B`、`C`、`D`，风险由低到高 |
| 产品类别 | `cash_loan` 现金贷、`installment` 消费分期、`credit_line` 循环额度、`smb_loan` 小微周转贷 |

### `dwd_user_info`

用户维度。每行是一位注册用户，风险和地域字段反映最新维度。

| 字段名 | 类型 | 可空 | 主外键 | 业务含义 | 枚举／单位 | 状态 |
| --- | --- | --- | --- | --- | --- | --- |
| `user_id` | INTEGER | 否 | PK | 用户唯一编号 | 用户 ID | 现用 |
| `register_time` | TEXT | 否 | — | 正式注册时间 | 时间戳 | 现用 |
| `gender` | TEXT | 否 | — | 登记性别，报表前需规范化 | male 男、female 女、unknown 未知。脏值见质量章节 | 现用 |
| `age` | INTEGER | 否 | — | 用户年龄 | 岁 | 现用 |
| `city_level` | TEXT | 否 | — | 当前城市级别 | 城市等级 | 现用 |
| `region` | TEXT | 否 | — | 当前所属大区 | 区域 | 现用 |
| `channel` | TEXT | 否 | — | 注册归因入口 | 渠道 | 现用 |
| `risk_level` | TEXT | 否 | — | 当前用户风险级别 | 风险等级 | 现用 |
| `phone_masked` | TEXT | 否 | — | 用户的合成手机号掩码 | 脱敏文本 | 敏感脱敏 |
| `id_card_masked` | TEXT | 否 | — | 用户的合成证件号掩码 | 脱敏文本 | 敏感脱敏 |
| `bank_card_masked` | TEXT | 否 | — | 用户的合成银行卡号掩码 | 脱敏文本 | 敏感脱敏 |
| `email_masked` | TEXT | 否 | — | 用户的合成邮箱掩码 | 脱敏文本 | 敏感脱敏 |
| `reg_dt_legacy` | TEXT | 是 | — | 旧版注册日期 | 日期 | 已废弃 |
| `reg_source_old` | TEXT | 是 | — | 旧版注册来源 | 历史渠道文本 | 已废弃 |
| `init_risk_tier_v1` | INTEGER | 是 | — | 旧版初始用户风险档位 | 1–4 | 已废弃 |
| `user_status` | TEXT | 否 | — | 用户账户状态 | active 正常、closed 已关闭 | 现用 |
| `register_device` | TEXT | 否 | — | 注册终端类型 | ios、android、web | 现用 |
| `register_city_code` | TEXT | 是 | — | 注册时的城市编码 | 城市代码 | 现用 |
| `first_credit_time` | TEXT | 是 | — | 首次提交授信申请的时间 | 时间戳 | 现用 |
| `first_loan_time` | TEXT | 是 | — | 首次成功放款的时间 | 时间戳 | 现用 |
| `etl_load_time` | TEXT | 否 | — | 用户记录入仓时间 | 时间戳 | 现用 |

### `dwd_user_risk_level_hist`

SCD2 风险维度。每行是一段连续有效的用户风险版本。

| 字段名 | 类型 | 可空 | 主外键 | 业务含义 | 枚举／单位 | 状态 |
| --- | --- | --- | --- | --- | --- | --- |
| `user_id` | INTEGER | 否 | PK 1、FK → `dwd_user_info.user_id` | 所属用户 | 用户 ID | 现用 |
| `valid_from` | TEXT | 否 | PK 2 | 风险版本生效日期，包含当天 | 日期 | 现用 |
| `valid_to` | TEXT | 否 | — | 风险版本失效日期，不包含当天 | 日期。9999-12-31 表示开放结束 | 现用 |
| `is_current` | INTEGER | 否 | — | 是否为最新有效版本 | 布尔 | 现用 |
| `risk_level` | TEXT | 否 | — | 本有效期内的用户风险级别 | 风险等级 | 现用 |
| `risk_tier_code` | INTEGER | 否 | — | 风险等级的数字档位 | 1、2、3、4 分别对应 A、B、C、D | 现用 |
| `risk_score` | INTEGER | 否 | — | 该版本的风险模型分数 | 分 | 现用 |
| `model_score_v1` | INTEGER | 是 | — | 旧版模型分数 | 分 | 已废弃 |
| `eval_source` | TEXT | 否 | — | 风险评估来源 | onboarding 准入、periodic 定期评估、behavioral 行为评估 | 现用 |
| `change_reason` | TEXT | 否 | — | 本版本形成原因 | initial 初始、usage_update 使用情况更新、payment_history 还款历史、bureau_refresh 征信更新 | 现用 |
| `model_version` | TEXT | 否 | — | 所用风险模型版本 | 模型版本代码 | 现用 |
| `decision_version` | INTEGER | 否 | — | 同一用户的风险版本顺序号 | 序号 | 现用 |
| `review_channel` | TEXT | 是 | — | 评估所记录的来源渠道 | 渠道 | 现用 |
| `review_date` | TEXT | 否 | — | 本版本风险评估日期 | 日期 | 现用 |
| `etl_load_time` | TEXT | 否 | — | 风险版本入仓时间 | 时间戳 | 现用 |

### `dwd_user_city_level_hist`

SCD2 城市维度。每行是一段连续有效的用户城市级别及地区版本。

| 字段名 | 类型 | 可空 | 主外键 | 业务含义 | 枚举／单位 | 状态 |
| --- | --- | --- | --- | --- | --- | --- |
| `user_id` | INTEGER | 否 | PK 1、FK → `dwd_user_info.user_id` | 所属用户 | 用户 ID | 现用 |
| `valid_from` | TEXT | 否 | PK 2 | 城市版本生效日期，包含当天 | 日期 | 现用 |
| `valid_to` | TEXT | 否 | — | 城市版本失效日期，不包含当天 | 日期。9999-12-31 表示开放结束 | 现用 |
| `is_current` | INTEGER | 否 | — | 是否为最新有效版本 | 布尔 | 现用 |
| `city_level` | TEXT | 否 | — | 当期城市等级 | 城市等级 | 现用 |
| `city_tier_old` | INTEGER | 是 | — | 旧版城市数字档位 | 1、2、3、4 分别对应 first、second、third、other | 已废弃 |
| `city_code` | TEXT | 是 | — | 城市编码，空值表示缺失 | 城市代码 | 现用 |
| `city_name` | TEXT | 否 | — | 城市名称 | 文本 | 现用 |
| `province_name` | TEXT | 否 | — | 省或直辖市名称 | 文本 | 现用 |
| `region` | TEXT | 否 | — | 当期所属的业务大区 | 区域 | 现用 |
| `location_source` | TEXT | 否 | — | 地址信息来源类型 | registration 注册、address_review 地址复核 | 现用 |
| `change_reason` | TEXT | 否 | — | 本版本形成原因 | initial 初始、relocation 迁居、tier_review 分级调整 | 现用 |
| `geo_version` | TEXT | 否 | — | 地域分类版本 | 版本代码 | 现用 |
| `etl_load_time` | TEXT | 否 | — | 城市版本入仓时间 | 时间戳 | 现用 |

### `dwd_user_tag`

用户标签快照。每位用户一行。

| 字段名 | 类型 | 可空 | 主外键 | 业务含义 | 枚举／单位 | 状态 |
| --- | --- | --- | --- | --- | --- | --- |
| `user_id` | INTEGER | 否 | PK、FK → `dwd_user_info.user_id` | 所属用户 | 用户 ID | 现用 |
| `lifecycle_stage` | TEXT | 否 | — | 用户业务生命周期阶段 | registered 注册用户、borrower 首借用户、repeat 复借用户 | 现用 |
| `credit_intent_tag` | TEXT | 否 | — | 信用需求意向标签 | high 高、low 低 | 现用 |
| `preferred_channel` | TEXT | 否 | — | 当前偏好渠道，原值可能需要清洗 | 渠道。脏值见质量章节 | 现用 |
| `is_repeat_borrower` | INTEGER | 否 | — | 是否有复借 | 布尔 | 现用 |
| `repeat_loan_cnt` | INTEGER | 否 | — | 首次成功放款以外的成功放款笔数 | 笔 | 现用 |
| `high_value_flag` | INTEGER | 否 | — | 是否为高价值客群 | 布尔 | 现用 |
| `price_sensitive_flag` | INTEGER | 否 | — | 是否有价格敏感标签 | 布尔 | 现用 |
| `coupon_responder_flag` | INTEGER | 否 | — | 是否有优惠券核销记录 | 布尔 | 现用 |
| `risk_warning_flag` | INTEGER | 否 | — | 是否带当前风险预警标签 | 布尔 | 现用 |
| `marketing_opt_in` | INTEGER | 否 | — | 是否允许营销触达 | 布尔 | 现用 |
| `app_active_days_30d` | INTEGER | 否 | — | 近 30 天 App 活跃天数 | 天 | 现用 |
| `last_login_time` | TEXT | 否 | — | 最近登录时间 | 时间戳 | 现用 |
| `rfm_segment` | TEXT | 否 | — | 用户经营价值分层 | high_value 高价值、engaged 已借款普通用户、developing 培育客群 | 现用 |
| `tag_version` | TEXT | 否 | — | 标签口径版本 | 版本代码 | 现用 |
| `legacy_segment_code` | TEXT | 是 | — | 旧客群分层代码 | HV、STD | 已废弃 |
| `snapshot_date` | TEXT | 否 | — | 标签的快照日期 | 日期 | 现用 |
| `etl_load_time` | TEXT | 否 | — | 标签快照入仓时间 | 时间戳 | 现用 |

### `dim_loan_product`

产品配置。每行是一项可识别的产品。

| 字段名 | 类型 | 可空 | 主外键 | 业务含义 | 枚举／单位 | 状态 |
| --- | --- | --- | --- | --- | --- | --- |
| `product_id` | TEXT | 否 | PK | 产品唯一编号 | 产品 ID | 现用 |
| `product_name` | TEXT | 否 | — | 产品的显示名称 | 文本 | 现用 |
| `product_type` | TEXT | 否 | — | 产品所属类别 | 产品类别 | 现用 |
| `interest_method` | TEXT | 否 | — | 合同计息方式 | simple_annual 简单年利率 | 现用 |
| `repayment_method` | TEXT | 否 | — | 计划还款方式 | equal_principal 等额本金 | 现用 |
| `min_term_months` | INTEGER | 否 | — | 允许的最短期限 | 月 | 现用 |
| `max_term_months` | INTEGER | 否 | — | 允许的最长期限 | 月 | 现用 |
| `min_amount` | REAL | 否 | — | 配置的最低借款金额 | 元 | 现用 |
| `max_amount` | REAL | 否 | — | 配置的最高借款金额 | 元 | 现用 |
| `base_annual_interest_rate` | REAL | 否 | — | 产品基础年利率 | 小数比例 | 现用 |
| `allow_early_settle` | INTEGER | 否 | — | 产品是否支持提前结清 | 布尔 | 现用 |
| `allow_extension` | INTEGER | 否 | — | 产品是否支持展期 | 布尔 | 现用 |
| `legacy_prod_flag` | INTEGER | 是 | — | 旧产品分类标记 | 0、1 | 已废弃 |
| `effective_from` | TEXT | 否 | — | 产品配置生效日期 | 日期 | 现用 |
| `effective_to` | TEXT | 否 | — | 产品配置结束边界 | 日期 | 现用 |
| `currency` | TEXT | 否 | — | 产品币种 | CNY 人民币 | 现用 |
| `product_status` | TEXT | 否 | — | 产品运营状态 | active 有效 | 现用 |
| `upfront_fee_share` | REAL | 否 | — | 服务费中先行从放款扣除的比例 | 小数比例 | 现用 |

### `dim_loan_pricing_tier`

定价配置。每行对应产品、风险等级和生效期的一版费率。

| 字段名 | 类型 | 可空 | 主外键 | 业务含义 | 枚举／单位 | 状态 |
| --- | --- | --- | --- | --- | --- | --- |
| `pricing_id` | INTEGER | 否 | PK | 定价配置唯一编号 | 定价 ID | 现用 |
| `product_id` | TEXT | 否 | FK → `dim_loan_product.product_id` | 所配置的产品 | 产品 ID | 现用 |
| `risk_level` | TEXT | 否 | — | 本配置适用的风险级别 | 风险等级 | 现用 |
| `effective_from` | TEXT | 否 | — | 本版本定价生效日期，包含当天 | 日期 | 现用 |
| `effective_to` | TEXT | 否 | — | 本版本定价结束日期，不包含当天 | 日期。9999-12-31 表示开放结束 | 现用 |
| `annual_interest_rate` | REAL | 否 | — | 适用合同年利率 | 小数比例 | 现用 |
| `apr_pct_legacy` | REAL | 是 | — | 旧版年利率百分数 | 百分数数值 | 已废弃 |
| `service_fee_rate` | REAL | 否 | — | 合同服务费占放款本金的比例 | 小数比例 | 现用 |
| `penalty_daily_rate` | REAL | 否 | — | 逾期罚息日费率 | 小数比例／日 | 现用 |
| `early_settle_fee_rate` | REAL | 否 | — | 提前结清费用费率 | 小数比例 | 现用 |
| `extension_fee_rate` | REAL | 否 | — | 展期费用费率 | 小数比例 | 现用 |
| `min_amount` | REAL | 否 | — | 适用配置的金额下限 | 元 | 现用 |
| `max_amount` | REAL | 否 | — | 适用配置的金额上限 | 元 | 现用 |
| `fee_rounding_rule` | TEXT | 否 | — | 报价的金额舍入规则标签 | cent_half_up 保留至分 | 现用 |
| `config_version` | TEXT | 否 | — | 定价配置版本 | 版本代码 | 现用 |
| `approval_date` | TEXT | 否 | — | 定价配置获批准日期 | 日期 | 现用 |
| `etl_load_time` | TEXT | 否 | — | 配置入仓时间 | 时间戳 | 现用 |

### `dim_mkt_campaign`

营销活动明细。每行是一项活动。

| 字段名 | 类型 | 可空 | 主外键 | 业务含义 | 枚举／单位 | 状态 |
| --- | --- | --- | --- | --- | --- | --- |
| `campaign_id` | TEXT | 否 | PK | 活动唯一编号 | 活动 ID | 现用 |
| `campaign_name` | TEXT | 否 | — | 活动显示名称 | 文本 | 现用 |
| `channel_code` | TEXT | 否 | — | 活动投放渠道，统计前统一大小写 | 渠道。脏值见质量章节 | 现用 |
| `campaign_type` | TEXT | 否 | — | 活动类型 | acquisition 获客、retention 留存 | 现用 |
| `start_date` | TEXT | 否 | — | 活动开始日期 | 日期 | 现用 |
| `end_date` | TEXT | 否 | — | 活动结束日期 | 日期 | 现用 |
| `product_id` | TEXT | 是 | FK → `dim_loan_product.product_id` | 指定推广产品。空值时未指定单一产品 | 产品 ID | 现用 |
| `target_region` | TEXT | 是 | — | 活动指定大区。空值表示未设区域限制 | 区域 | 现用 |
| `target_segment` | TEXT | 否 | — | 活动目标客群 | eligible 符合条件用户、new_borrower 新借款用户 | 现用 |
| `budget_amount` | REAL | 否 | — | 活动计划预算 | 元 | 现用 |
| `actual_spend` | REAL | 否 | — | 活动实际发生的支出 | 元 | 现用 |
| `campaign_cost_v1` | REAL | 是 | — | 旧活动成本列 | 元 | 已废弃 |
| `reached_users` | INTEGER | 否 | — | 活动触达用户数 | 人 | 现用 |
| `clicked_users` | INTEGER | 否 | — | 活动点击用户数 | 人 | 现用 |
| `attributed_credit_users` | INTEGER | 否 | — | 活动归因授信申请去重用户数 | 人 | 现用 |
| `attributed_loan_users` | INTEGER | 否 | — | 活动归因成功放款去重用户数 | 人 | 现用 |
| `campaign_status` | TEXT | 否 | — | 活动阶段状态 | completed 已完成 | 现用 |
| `etl_load_time` | TEXT | 否 | — | 活动记录入仓时间 | 时间戳 | 现用 |

### `dwd_mkt_coupon_grant`

优惠券明细。每行对应一张已发放的券。

| 字段名 | 类型 | 可空 | 主外键 | 业务含义 | 枚举／单位 | 状态 |
| --- | --- | --- | --- | --- | --- | --- |
| `coupon_id` | INTEGER | 否 | PK | 优惠券发放记录编号 | 券 ID | 现用 |
| `campaign_id` | TEXT | 否 | FK → `dim_mkt_campaign.campaign_id` | 发放券的营销活动 | 活动 ID | 现用 |
| `user_id` | INTEGER | 否 | FK → `dwd_user_info.user_id` | 获发券的用户 | 用户 ID | 现用 |
| `loan_apply_id` | INTEGER | 是 | FK → `dwd_loan_application.loan_apply_id` | 核销关联的借款，未核销时为空 | 借款 ID | 现用 |
| `coupon_type` | TEXT | 否 | — | 券的用途 | fee_discount 服务费抵扣 | 现用 |
| `grant_time` | TEXT | 否 | — | 发放时间 | 时间戳 | 现用 |
| `claim_time` | TEXT | 是 | — | 领取时间，未领取时为空 | 时间戳 | 现用 |
| `redeem_time` | TEXT | 是 | — | 实际核销时间，未核销时为空 | 时间戳 | 现用 |
| `expire_time` | TEXT | 否 | — | 券的有效截止时间 | 时间戳 | 现用 |
| `coupon_status` | TEXT | 否 | — | 快照日券的状态 | granted 已发放、claimed 已领取、redeemed 已核销、expired 已过期 | 现用 |
| `face_value` | REAL | 否 | — | 券面额度 | 元 | 现用 |
| `min_loan_amount` | REAL | 否 | — | 用券最低借款金额 | 元 | 现用 |
| `actual_subsidy_amt` | REAL | 否 | — | 核销时实际发生的补贴 | 元 | 现用 |
| `subsidy_amt_est` | REAL | 是 | — | 旧版预计补贴金额 | 元 | 已废弃 |
| `subsidy_bearer` | TEXT | 否 | — | 补贴承担方类型 | platform 平台、joint 共同承担 | 现用 |
| `issue_channel` | TEXT | 否 | — | 券的发放渠道 | 渠道 | 现用 |
| `etl_load_time` | TEXT | 否 | — | 券记录入仓时间 | 时间戳 | 现用 |

### `dws_mkt_channel_cost_daily`

渠道投放日事实。每行是一个统计日与注册归因渠道的组合。

| 字段名 | 类型 | 可空 | 主外键 | 业务含义 | 枚举／单位 | 状态 |
| --- | --- | --- | --- | --- | --- | --- |
| `stat_date` | TEXT | 否 | PK 1 | 渠道投放统计日 | 日期 | 现用 |
| `channel` | TEXT | 否 | PK 2 | 注册归因渠道 | 渠道 | 现用 |
| `impressions` | INTEGER | 否 | — | 广告曝光次数 | 次 | 现用 |
| `clicks` | INTEGER | 否 | — | 广告点击次数 | 次 | 现用 |
| `installs` | INTEGER | 否 | — | 归因安装数量 | 次 | 现用 |
| `registered_users` | INTEGER | 否 | — | 当日进入平台的去重注册用户数 | 人 | 现用 |
| `first_credit_users` | INTEGER | 否 | — | 首次提交授信的用户数，按注册渠道归因 | 人 | 现用 |
| `first_loan_users` | INTEGER | 否 | — | 首次成功放款的用户数，按注册渠道归因 | 人 | 现用 |
| `ad_spend` | REAL | 否 | — | 实际广告投放费用 | 元 | 现用 |
| `channel_fee` | REAL | 否 | — | 渠道费用 | 元 | 现用 |
| `total_cost` | REAL | 否 | — | 广告费与渠道费合计 | 元 | 现用 |
| `est_cost_legacy` | REAL | 是 | — | 旧版估算成本 | 元 | 已废弃 |
| `attributed_campaigns` | INTEGER | 否 | — | 当日渠道活动数量 | 个 | 现用 |
| `currency` | TEXT | 否 | — | 费用币种 | CNY 人民币 | 现用 |
| `etl_load_time` | TEXT | 否 | — | 渠道日事实入仓时间 | 时间戳 | 现用 |

### `dwd_credit_bureau_snapshot`

征信快照。每次授信申请配一条征信记录。

| 字段名 | 类型 | 可空 | 主外键 | 业务含义 | 枚举／单位 | 状态 |
| --- | --- | --- | --- | --- | --- | --- |
| `bureau_snapshot_id` | INTEGER | 否 | PK | 征信快照编号 | 快照 ID | 现用 |
| `user_id` | INTEGER | 否 | FK → `dwd_user_info.user_id` | 征信所属用户 | 用户 ID | 现用 |
| `snapshot_time` | TEXT | 否 | — | 本次征信记录所对应的观察时点 | 时间戳 | 现用 |
| `bureau_score` | INTEGER | 是 | — | 当前口径的征信分数，空值表示分数缺失 | 分 | 现用 |
| `score_v1_legacy` | INTEGER | 是 | — | 旧版征信评分 | 分 | 已废弃 |
| `bureau_risk_tier` | TEXT | 否 | — | 征信报告风险分层 | low 低、medium 中、high 高 | 现用 |
| `hard_inquiry_cnt_3m` | INTEGER | 否 | — | 过去三个月硬查询次数 | 次 | 现用 |
| `hard_inquiry_cnt_6m` | INTEGER | 否 | — | 过去六个月硬查询次数 | 次 | 现用 |
| `external_debt_balance` | REAL | 否 | — | 征信观察到的外部债务余额 | 元 | 现用 |
| `max_overdue_days_24m` | INTEGER | 否 | — | 过去 24 个月最长逾期天数 | 天 | 现用 |
| `blacklist_hit_flag` | INTEGER | 否 | — | 是否命中黑名单 | 布尔 | 现用 |
| `fraud_hit_flag` | INTEGER | 否 | — | 是否命中欺诈标识 | 布尔 | 现用 |
| `open_loan_count` | INTEGER | 否 | — | 征信中尚未结清的借款数 | 笔 | 现用 |
| `credit_card_utilization` | REAL | 否 | — | 信用卡额度使用比例 | 小数比例 | 现用 |
| `total_credit_limit` | REAL | 否 | — | 征信载明的总授信额度 | 元 | 现用 |
| `report_vendor` | TEXT | 否 | — | 征信报告的数据供应方 | bureau_sim_a、bureau_sim_b | 现用 |
| `report_version` | TEXT | 否 | — | 征信报告版本 | 版本代码 | 现用 |
| `resume_flag` | INTEGER | 否 | — | 有近期查询记录的标记 | 布尔 | 现用 |
| `etl_load_time` | TEXT | 否 | — | 征信记录入仓时间 | 时间戳 | 现用 |

### `dwd_credit_application`

授信申请明细。每行是一笔授信进件。

| 字段名 | 类型 | 可空 | 主外键 | 业务含义 | 枚举／单位 | 状态 |
| --- | --- | --- | --- | --- | --- | --- |
| `credit_apply_id` | INTEGER | 否 | PK | 授信申请唯一编号 | 授信 ID | 现用 |
| `user_id` | INTEGER | 否 | FK → `dwd_user_info.user_id` | 申请用户 | 用户 ID | 现用 |
| `channel` | TEXT | 否 | — | 授信动作渠道 | 渠道 | 现用 |
| `product_type` | TEXT | 否 | — | 申请的产品类别 | 产品类别 | 现用 |
| `product_id` | TEXT | 否 | FK → `dim_loan_product.product_id` | 所申请的产品 | 产品 ID | 现用 |
| `campaign_id` | TEXT | 是 | FK → `dim_mkt_campaign.campaign_id` | 授信归因活动，未归因时为空 | 活动 ID | 现用 |
| `bureau_snapshot_id` | INTEGER | 否 | FK → `dwd_credit_bureau_snapshot.bureau_snapshot_id` | 本次授信对应的征信快照，唯一 | 快照 ID | 现用 |
| `apply_time` | TEXT | 否 | — | 授信申请业务时间 | 时间戳 | 现用 |
| `apply_amount` | REAL | 否 | — | 申请的授信额度 | 元 | 现用 |
| `approved_amount` | REAL | 否 | — | 审批批准的额度，未获批为零 | 元 | 现用 |
| `credit_status` | TEXT | 否 | — | 授信审批结果 | approved 通过、rejected 拒绝、pending 待审 | 现用 |
| `risk_grade` | TEXT | 否 | — | 本次授信审批采用的风险等级 | 风险等级 | 现用 |
| `reject_reason` | TEXT | 是 | — | 拒绝原因，非拒绝时为空 | bureau_flag 征信标识、score_policy 评分策略、income_verification 收入验证、exposure_limit 风险敞口限制、incomplete_profile 资料不完整 | 现用 |
| `decision_time` | TEXT | 是 | — | 完成审批的时间，待审时为空 | 时间戳 | 现用 |
| `region` | TEXT | 否 | — | 授信申请归属大区 | 区域 | 现用 |
| `source_channel_old` | TEXT | 是 | — | 旧授信来源渠道 | 历史渠道文本 | 已废弃 |
| `submit_ts` | TEXT | 是 | — | 旧授信提交时间戳 | 时间戳 | 已废弃 |
| `credit_amt_legacy` | REAL | 是 | — | 旧授信申请金额 | 元 | 已废弃 |
| `credit_limit_v1` | REAL | 是 | — | 旧授信额度 | 元 | 已废弃 |
| `approve_time_legacy` | TEXT | 是 | — | 旧授信审批时间戳 | 时间戳 | 已废弃 |
| `etl_load_time` | TEXT | 否 | — | 授信记录入仓时间 | 时间戳 | 现用 |
| `decision_mode` | TEXT | 否 | — | 审批方式 | auto 自动、manual 人工 | 现用 |
| `limit_valid_to` | TEXT | 是 | — | 额度的使用截止日期，待审时为空 | 日期 | 现用 |

### `dwd_loan_application`

借款和放款明细。每行是一笔支用申请。

| 字段名 | 类型 | 可空 | 主外键 | 业务含义 | 枚举／单位 | 状态 |
| --- | --- | --- | --- | --- | --- | --- |
| `loan_apply_id` | INTEGER | 否 | PK | 借款申请唯一编号 | 借款 ID | 现用 |
| `user_id` | INTEGER | 否 | FK → `dwd_user_info.user_id` | 借款用户 | 用户 ID | 现用 |
| `credit_apply_id` | INTEGER | 否 | FK → `dwd_credit_application.credit_apply_id` | 支用所依据的授信 | 授信 ID | 现用 |
| `channel` | TEXT | 否 | — | 发起借款的动作渠道 | 渠道 | 现用 |
| `product_type` | TEXT | 否 | — | 支用产品类别 | 产品类别 | 现用 |
| `product_id` | TEXT | 否 | FK → `dim_loan_product.product_id` | 支用产品编号 | 产品 ID | 现用 |
| `campaign_id` | TEXT | 是 | FK → `dim_mkt_campaign.campaign_id` | 放款端归因活动，未归因时为空 | 活动 ID | 现用 |
| `pricing_id` | INTEGER | 否 | FK → `dim_loan_pricing_tier.pricing_id` | 该笔借款采用的定价配置编号 | 定价 ID | 现用 |
| `apply_time` | TEXT | 否 | — | 提交借款申请的业务时间 | 时间戳 | 现用 |
| `loan_amount` | REAL | 否 | — | 实际申请的合同借款本金 | 元 | 现用 |
| `term_months` | INTEGER | 否 | — | 合同约定借款期限 | 月 | 现用 |
| `annual_interest_rate` | REAL | 否 | — | 合同采用的年利率 | 小数比例 | 现用 |
| `loan_status` | TEXT | 否 | — | 借款业务进度 | disbursed 已放款、approved 已批待放、rejected 拒绝、cancelled 取消、pending 待审 | 现用 |
| `decision_status` | TEXT | 否 | — | 借款审批状态 | approved 通过、rejected 拒绝、pending 待审 | 现用 |
| `decision_time` | TEXT | 是 | — | 作出借款审批结论的时间，待审时为空 | 时间戳 | 现用 |
| `disbursement_time` | TEXT | 是 | — | 成功放款的业务时间 | 时间戳 | 现用 |
| `disbursed_amount` | REAL | 否 | — | 成功放款的合同本金，未放款为零 | 元 | 现用 |
| `service_fee` | REAL | 否 | — | 本笔放款对应的服务费总额 | 元 | 现用 |
| `upfront_fee` | REAL | 否 | — | 放款时先行扣除的服务费部分 | 元 | 现用 |
| `principal_amt_v2` | REAL | 否 | — | 合同放款本金扣前置费用后的净到账本金 | 元 | 现用 |
| `actual_transfer_amt` | REAL | 否 | — | 划款交易的实际净到账金额 | 元 | 现用 |
| `fund_arrival_time` | TEXT | 是 | — | 资金实际到账的时间，可能与放款跨月 | 时间戳 | 现用 |
| `loan_amt` | REAL | 是 | — | 含试算服务费的旧版借款申请额 | 元 | 已废弃 |
| `source_channel_old` | TEXT | 是 | — | 旧系统留存渠道 | 历史渠道文本 | 已废弃 |
| `apr_pct_legacy` | REAL | 是 | — | 旧贷款年利率百分数 | 百分数数值 | 已废弃 |
| `risk_grade` | TEXT | 否 | — | 本笔贷款沿用的授信审批评级并用于定价 | 风险等级 | 现用 |
| `orig_risk_grade_old` | TEXT | 是 | — | 旧版留存风险评级 | 风险等级 | 已废弃 |
| `region` | TEXT | 否 | — | 借款归属的业务大区 | 区域 | 现用 |
| `etl_load_time` | TEXT | 否 | — | 当前借款业务记录入仓时间 | 时间戳 | 现用 |
| `is_first_loan` | INTEGER | 否 | — | 是否为同一用户首次成功放款 | 布尔 | 现用 |
| `booking_time` | TEXT | 是 | — | 信贷账务登记时间，可能存在暂记后取消 | 时间戳 | 现用 |
| `booking_load_time` | TEXT | 是 | — | 账务登记进入数仓的时间 | 时间戳 | 现用 |
| `booked_amount` | REAL | 否 | — | 登记的放款或暂记金额 | 元 | 现用 |
| `cancel_time` | TEXT | 是 | — | 借款取消的业务发生时间 | 时间戳 | 现用 |

### `dwd_repay_schedule`

分期还款计划及实还快照。每行是某笔已放款借款的一期。

| 字段名 | 类型 | 可空 | 主外键 | 业务含义 | 枚举／单位 | 状态 |
| --- | --- | --- | --- | --- | --- | --- |
| `repayment_id` | INTEGER | 否 | PK | 还款期次记录唯一编号 | 期次 ID | 现用 |
| `loan_apply_id` | INTEGER | 否 | FK → `dwd_loan_application.loan_apply_id` | 所属借款 | 借款 ID | 现用 |
| `installment_no` | INTEGER | 否 | — | 借款内的分期序号，1 为首期 | 序号 | 现用 |
| `original_due_date` | TEXT | 是 | — | 已展期分期在调整前的应还日。未调整时为空 | 日期 | 现用 |
| `due_date` | TEXT | 否 | — | 本期当前有效应还日 | 日期 | 现用 |
| `principal_due` | REAL | 否 | — | 本期计划应还本金 | 元 | 现用 |
| `principal_amt` | REAL | 是 | — | 旧版分期本金 | 元 | 已废弃 |
| `interest_due` | REAL | 否 | — | 本期计划利息 | 元 | 现用 |
| `fee_due` | REAL | 否 | — | 本期应还费用，受展期时可含展期费 | 元 | 现用 |
| `penalty_due` | REAL | 否 | — | 截至观测日或全额还款日计得的本期罚息 | 元 | 现用 |
| `total_due` | REAL | 否 | — | 本期本金、利息、费用与罚息之和 | 元 | 现用 |
| `paid_date` | TEXT | 是 | — | 本期实际全额归还本金的日期，含提前结清 | 日期 | 现用 |
| `paid_principal` | REAL | 否 | — | 截至快照日实还本金，含部分还款与提前结清 | 元 | 现用 |
| `paid_interest` | REAL | 否 | — | 截至快照日实收利息 | 元 | 现用 |
| `paid_fee` | REAL | 否 | — | 截至快照日实收分期费用 | 元 | 现用 |
| `paid_penalty` | REAL | 否 | — | 截至快照日实收罚息 | 元 | 现用 |
| `repayment_status` | TEXT | 否 | — | 本期快照状态 | paid 已还、unpaid 未还、overdue 逾期、settled_early 提前结清、extended 已展期且未到新的应还日 | 现用 |
| `pay_status_v1` | TEXT | 是 | — | 旧版还款状态 | Y 已还、S 提前结清、N 其他未还 | 已废弃 |
| `overdue_days` | INTEGER | 否 | — | 本期相对实际全额还款日或观测日的逾期天数 | 天 | 现用 |
| `delinquency_bucket` | TEXT | 否 | — | 本期按逾期天数划入的快照账龄 | M0 0–30、M1 31–60、M2 61–90、M3 91–120、M4+ ≥121 天 | 现用 |
| `etl_load_time` | TEXT | 否 | — | 分期记录入仓时间 | 时间戳 | 现用 |
| `partial_paid_date` | TEXT | 是 | — | 发生部分还款的日期 | 日期 | 现用 |
| `partial_paid_principal` | REAL | 否 | — | 部分归还的本金，已计入 paid_principal | 元 | 现用 |
| `extension_date` | TEXT | 是 | — | 本期展期生效日期 | 日期 | 现用 |

### `dwd_repay_early_settlement`

提前结清明细。每行是一笔借款的实际提前结清。

| 字段名 | 类型 | 可空 | 主外键 | 业务含义 | 枚举／单位 | 状态 |
| --- | --- | --- | --- | --- | --- | --- |
| `settlement_id` | INTEGER | 否 | PK | 结清记录唯一编号 | 结清 ID | 现用 |
| `loan_apply_id` | INTEGER | 否 | FK → `dwd_loan_application.loan_apply_id` | 被结清的借款，唯一 | 借款 ID | 现用 |
| `user_id` | INTEGER | 否 | FK → `dwd_user_info.user_id` | 办理结清的借款用户 | 用户 ID | 现用 |
| `request_time` | TEXT | 否 | — | 提交提前结清申请时间 | 时间戳 | 现用 |
| `settlement_time` | TEXT | 否 | — | 实际完成结清时间 | 时间戳 | 现用 |
| `remaining_principal` | REAL | 否 | — | 提前结清当次偿还的剩余本金 | 元 | 现用 |
| `early_settle_penalty` | REAL | 否 | — | 实际收取的提前结清费 | 元 | 现用 |
| `waived_interest` | REAL | 否 | — | 提前结清免收的计划利息 | 元 | 现用 |
| `waived_fee` | REAL | 否 | — | 提前结清免收的计划费用 | 元 | 现用 |
| `total_settled_amt` | REAL | 否 | — | 当次实际结清的剩余本金与提前结清费合计 | 元 | 现用 |
| `settle_amt_raw` | REAL | 是 | — | 含豁免前成分的旧版结清原额 | 元 | 已废弃 |
| `settle_channel` | TEXT | 否 | — | 结清办理渠道 | 渠道 | 现用 |
| `settlement_status` | TEXT | 否 | — | 结清结果 | completed 已完成 | 现用 |
| `remaining_installments` | INTEGER | 否 | — | 此次提前清偿覆盖的剩余期数 | 期 | 现用 |
| `etl_load_time` | TEXT | 否 | — | 结清记录入仓时间 | 时间戳 | 现用 |

### `dwd_repay_loan_extension`

展期明细。每行是一笔借款的有效展期。

| 字段名 | 类型 | 可空 | 主外键 | 业务含义 | 枚举／单位 | 状态 |
| --- | --- | --- | --- | --- | --- | --- |
| `extension_id` | INTEGER | 否 | PK | 展期记录唯一编号 | 展期 ID | 现用 |
| `loan_apply_id` | INTEGER | 否 | FK → `dwd_loan_application.loan_apply_id` | 被展期的借款，唯一 | 借款 ID | 现用 |
| `user_id` | INTEGER | 否 | FK → `dwd_user_info.user_id` | 展期借款所属用户 | 用户 ID | 现用 |
| `request_time` | TEXT | 否 | — | 提交展期请求的时间 | 时间戳 | 现用 |
| `effective_time` | TEXT | 否 | — | 展期生效时间 | 时间戳 | 现用 |
| `orig_maturity_date` | TEXT | 否 | — | 展期前合同最终到期日 | 日期 | 现用 |
| `new_maturity_date` | TEXT | 否 | — | 展期后合同最终到期日 | 日期 | 现用 |
| `extended_months` | INTEGER | 否 | — | 延期时长 | 月 | 现用 |
| `extended_principal` | REAL | 否 | — | 生效时被重排的未到期本金 | 元 | 现用 |
| `extension_fee` | REAL | 否 | — | 该次展期产生的费用 | 元 | 现用 |
| `extension_status` | TEXT | 否 | — | 该次展期状态 | effective 已生效 | 现用 |
| `first_extended_installment` | INTEGER | 否 | — | 第一期受到展期调整的分期序号 | 序号 | 现用 |
| `extension_channel` | TEXT | 否 | — | 办理展期的渠道 | 渠道 | 现用 |
| `etl_load_time` | TEXT | 否 | — | 展期记录入仓时间 | 时间戳 | 现用 |

### `dwd_coll_case`

催收案件明细。每案对应一笔借款中的一个入催分期。

| 字段名 | 类型 | 可空 | 主外键 | 业务含义 | 枚举／单位 | 状态 |
| --- | --- | --- | --- | --- | --- | --- |
| `case_id` | INTEGER | 否 | PK | 催收案件唯一编号 | 案件 ID | 现用 |
| `loan_apply_id` | INTEGER | 否 | FK → `dwd_loan_application.loan_apply_id` | 案件关联的借款 | 借款 ID | 现用 |
| `repayment_id` | INTEGER | 否 | FK → `dwd_repay_schedule.repayment_id` | 案件关联的分期，唯一 | 期次 ID | 现用 |
| `user_id` | INTEGER | 否 | FK → `dwd_user_info.user_id` | 案件所属借款用户 | 用户 ID | 现用 |
| `entry_date` | TEXT | 否 | — | 正式进入催收队列的日期 | 日期 | 现用 |
| `entry_dpd` | INTEGER | 否 | — | 案件入催当天的逾期天数 | 天 | 现用 |
| `entry_bucket` | TEXT | 否 | — | 入催当时的账龄组 | M1、M2、M3+ | 现用 |
| `entry_principal` | REAL | 否 | — | 入催时该分期的本金敞口 | 元 | 现用 |
| `entry_total_amt` | REAL | 否 | — | 入催时该分期本金、利息、费用和罚息合计 | 元 | 现用 |
| `overdue_amt_legacy` | REAL | 是 | — | 旧版逾期金额列 | 元 | 已废弃 |
| `queue_type` | TEXT | 否 | — | 催收方式 | in_house 自营、outsource 委外 | 现用 |
| `agency_code` | TEXT | 否 | — | 承办团队或委外机构编码 | inhouse_east、inhouse_north、agency_a、agency_b、agency_c | 现用 |
| `region` | TEXT | 否 | — | 案件的借款归属大区 | 区域 | 现用 |
| `case_status` | TEXT | 否 | — | 观测日案件进度 | open 在办、recovered 全额催回、partial_recovered 部分催回、written_off 核销、recalled 撤回 | 现用 |
| `close_flag` | INTEGER | 否 | — | 案件是否已经结案 | 布尔 | 现用 |
| `close_date` | TEXT | 是 | — | 正式结案日期，未结案时为空 | 日期 | 现用 |
| `recovered_principal` | REAL | 否 | — | 该案截至观测日实收本金 | 元 | 现用 |
| `recovered_total_amt` | REAL | 否 | — | 该案截至观测日实收本金、利息和费用等合计 | 元 | 现用 |
| `recovered_date` | TEXT | 是 | — | 发生实际催回的日期 | 日期 | 现用 |
| `etl_load_time` | TEXT | 否 | — | 案件记录入仓时间 | 时间戳 | 现用 |

### `dwd_coll_action`

催收动作明细。每行是一次触达作业。

| 字段名 | 类型 | 可空 | 主外键 | 业务含义 | 枚举／单位 | 状态 |
| --- | --- | --- | --- | --- | --- | --- |
| `action_id` | INTEGER | 否 | PK | 催收动作唯一编号 | 动作 ID | 现用 |
| `case_id` | INTEGER | 否 | FK → `dwd_coll_case.case_id` | 动作所属催收案件 | 案件 ID | 现用 |
| `action_time` | TEXT | 否 | — | 动作发生时间 | 时间戳 | 现用 |
| `action_type` | TEXT | 否 | — | 原始动作类型，报表前统一文字及大小写 | phone、sms、in_app。脏值见质量章节 | 现用 |
| `contact_phone_masked` | TEXT | 否 | — | 合成催收联系电话掩码 | 脱敏文本 | 敏感脱敏 |
| `connected_flag` | INTEGER | 否 | — | 外呼是否成功接通，非电话记零 | 布尔 | 现用 |
| `call_duration_sec` | INTEGER | 否 | — | 电话动作时长 | 秒 | 现用 |
| `action_result` | TEXT | 否 | — | 动作处理结果 | contacted 已接通、unreachable 未接通、delivered 已送达 | 现用 |
| `contact_role` | TEXT | 否 | — | 联系对象角色 | borrower 借款人 | 现用 |
| `action_sequence` | INTEGER | 否 | — | 同一案件的动作顺序号 | 序号 | 现用 |
| `action_status` | TEXT | 否 | — | 动作执行状态 | completed 已执行 | 现用 |
| `contact_channel` | TEXT | 否 | — | 规范的触达渠道，用于外呼分母 | phone 电话、sms 短信、in_app 站内 | 现用 |
| `worker_code` | TEXT | 否 | — | 作业人员的业务编码 | 合成编码 | 现用 |
| `follow_up_date` | TEXT | 是 | — | 计划的后续跟进日期 | 日期 | 现用 |
| `etl_load_time` | TEXT | 否 | — | 动作记录入仓时间 | 时间戳 | 现用 |

### `dwd_coll_ptp`

承诺还款明细。每案至多一条记录，关联承诺来源作业。

| 字段名 | 类型 | 可空 | 主外键 | 业务含义 | 枚举／单位 | 状态 |
| --- | --- | --- | --- | --- | --- | --- |
| `ptp_id` | INTEGER | 否 | PK | 承诺记录唯一编号 | 承诺 ID | 现用 |
| `case_id` | INTEGER | 否 | FK → `dwd_coll_case.case_id` | 所对应催收案件，唯一 | 案件 ID | 现用 |
| `action_id` | INTEGER | 否 | FK → `dwd_coll_action.action_id` | 关联的催收动作 | 动作 ID | 现用 |
| `user_id` | INTEGER | 否 | FK → `dwd_user_info.user_id` | 作出承诺的借款用户 | 用户 ID | 现用 |
| `promise_date` | TEXT | 否 | — | 作出承诺的日期 | 日期 | 现用 |
| `promise_due_date` | TEXT | 否 | — | 约定的最晚还款日期 | 日期 | 现用 |
| `promised_amount` | REAL | 否 | — | 承诺偿还的总金额 | 元 | 现用 |
| `actual_paid_date` | TEXT | 是 | — | 针对该承诺实际发生还款的日期 | 日期 | 现用 |
| `actual_paid_amount` | REAL | 否 | — | 实际偿还的总金额 | 元 | 现用 |
| `ptp_status` | TEXT | 否 | — | 截至观测日的承诺结果 | kept 履约、partial 部分履约、broken 爽约、pending 尚待完成 | 现用 |
| `ptp_channel` | TEXT | 否 | — | 承诺登记渠道 | phone 电话、self_service 自助 | 现用 |
| `currency` | TEXT | 否 | — | 承诺款项的币种 | CNY 人民币 | 现用 |
| `promised_principal` | REAL | 否 | — | 承诺偿还中的本金部分 | 元 | 现用 |
| `promise_source` | TEXT | 否 | — | 承诺的业务来源 | collection 催收 | 现用 |
| `etl_load_time` | TEXT | 否 | — | 承诺记录入仓时间 | 时间戳 | 现用 |

### `dws_loan_summary_daily`

T+1 经营日报。每行按统计日、动作渠道、产品类别和大区汇总。

| 字段名 | 类型 | 可空 | 主外键 | 业务含义 | 枚举／单位 | 状态 |
| --- | --- | --- | --- | --- | --- | --- |
| `stat_date` | TEXT | 否 | PK 1 | 信贷业务统计日 | 日期 | 现用 |
| `biz_channel` | TEXT | 否 | PK 2 | 授信或借款动作渠道，随统计事实而定 | 渠道 | 现用 |
| `product_type` | TEXT | 否 | PK 3 | 汇总所用产品类别 | 产品类别 | 现用 |
| `region` | TEXT | 否 | PK 4 | 业务归属大区 | 区域 | 现用 |
| `credit_application_cnt` | INTEGER | 否 | — | 日报接收的授信进件数 | 笔 | 现用 |
| `credit_approved_cnt` | INTEGER | 否 | — | 日报接收的获批授信进件数 | 笔 | 现用 |
| `credit_apply_amt` | REAL | 否 | — | 日报接收的授信申请额度合计 | 元 | 现用 |
| `credit_approved_amt` | REAL | 否 | — | 日报接收的获批授信额度合计 | 元 | 现用 |
| `loan_application_cnt` | INTEGER | 否 | — | 日报接收的借款申请数 | 笔 | 现用 |
| `loan_approved_cnt` | INTEGER | 否 | — | 日报接收的借款审批通过数 | 笔 | 现用 |
| `loan_cancelled_cnt` | INTEGER | 否 | — | 日报已识别的借款取消数 | 笔 | 现用 |
| `disbursed_cnt` | INTEGER | 否 | — | 日报跑批认定的放款笔数 | 笔 | 现用 |
| `disbursed_amt` | REAL | 否 | — | 日报跑批认定的放款本金 | 元 | 现用 |
| `net_arrival_amt` | REAL | 否 | — | 日报放款口径下的净划款金额（含 T+1 截止时未回刷的迟到取消暂记额；精确实际到账见 `dwd_loan_application.actual_transfer_amt`） | 元 | 现用 |
| `service_fee_amt` | REAL | 否 | — | 日报放款口径下的服务费合计 | 元 | 现用 |
| `new_borrower_cnt` | INTEGER | 否 | — | 日报入账的首借人数 | 人 | 现用 |
| `run_cutoff_time` | TEXT | 否 | — | 本日报数据接收截止时间 | 时间戳 | 现用 |
| `etl_load_time` | TEXT | 否 | — | 日报结果入仓时间 | 时间戳 | 现用 |

### `dws_risk_vintage_monthly`

放款批次表现汇总。每行是放款月、MOB、产品类别及风险等级组合。

| 字段名 | 类型 | 可空 | 主外键 | 业务含义 | 枚举／单位 | 状态 |
| --- | --- | --- | --- | --- | --- | --- |
| `cohort_month` | TEXT | 否 | PK 1 | 借款实际放款所属的自然月 | 月份 | 现用 |
| `mob` | INTEGER | 否 | PK 2 | 放款月后第几个自然月 | 1–12，单位月 | 现用 |
| `product_type` | TEXT | 否 | PK 3 | 批次的产品类别 | 产品类别 | 现用 |
| `risk_grade` | TEXT | 否 | PK 4 | 放款借款所采用的风险等级 | 风险等级 | 现用 |
| `observed_date` | TEXT | 否 | — | 此 MOB 对应的月末观察日期 | 日期 | 现用 |
| `loan_cnt` | INTEGER | 否 | — | 批次成功放款笔数 | 笔 | 现用 |
| `disbursed_amt` | REAL | 否 | — | 批次原始合同放款本金 | 元 | 现用 |
| `outstanding_principal` | REAL | 否 | — | 观察日剩余未偿本金 | 元 | 现用 |
| `fpd7_eligible_cnt` | INTEGER | 否 | — | 首期已可观察超过 7 天的借款笔数 | 笔 | 现用 |
| `fpd7_cnt` | INTEGER | 否 | — | 首期实际逾期超过 7 天的借款笔数 | 笔 | 现用 |
| `fpd30_eligible_amt` | REAL | 否 | — | 首期已可观察超过 30 天借款的原放款本金 | 元 | 现用 |
| `fpd30_amt` | REAL | 否 | — | 首期实际逾期超过 30 天借款的原放款本金 | 元 | 现用 |
| `m1_plus_cnt` | INTEGER | 否 | — | 观察日仍有逾期超过 30 天未偿期次的借款笔数 | 笔 | 现用 |
| `m1_plus_principal` | REAL | 否 | — | 观察日逾期超过 30 天的未偿分期本金 | 元 | 现用 |
| `m3_plus_cnt` | INTEGER | 否 | — | 观察日仍有逾期超过 90 天未偿期次的借款笔数 | 笔 | 现用 |
| `m3_plus_principal` | REAL | 否 | — | 观察日逾期超过 90 天的未偿分期本金 | 元 | 现用 |
| `ever_overdue_cnt` | INTEGER | 否 | — | 观察日及以前曾出现逾期的借款笔数 | 笔 | 现用 |
| `etl_load_time` | TEXT | 否 | — | 批次观察结果入仓时间 | 时间戳 | 现用 |

## 28 组易混淆字段

| 业务概念 | 易混淆字段 | 选用规则 |
| --- | --- | --- |
| 注册时间 | `dwd_user_info.register_time`、`dwd_user_info.reg_dt_legacy` | 以正式注册时间确定归属日、月及窗口。 |
| 注册与动作渠道 | `dwd_user_info.channel`、`dwd_user_info.reg_source_old`、`dwd_credit_application.channel`、`dwd_loan_application.channel` | 按注册入口、授信动作或借款动作选表。同一用户可跨渠道。 |
| 不同时点的用户风险 | `dwd_user_risk_level_hist.risk_level`、`dwd_user_info.risk_level`、`dwd_user_info.init_risk_tier_v1`、`dwd_loan_application.orig_risk_grade_old` | 历史分层用拉链，当前分层用最新值，贷款定价评级用借款表的现行 `risk_grade`。 |
| 风险模型评分 | `dwd_user_risk_level_hist.risk_score`、`dwd_user_risk_level_hist.model_score_v1` | 当前口径取相应有效期内的 `risk_score`。 |
| 城市等级 | `dwd_user_city_level_hist.city_level`、`dwd_user_city_level_hist.city_tier_old` | 按业务日取拉链的 `city_level`。 |
| 客群分层 | `dwd_user_tag.rfm_segment`、`dwd_user_tag.legacy_segment_code` | 当前经营分层取 `rfm_segment`。 |
| 产品可用性 | `dim_loan_product.product_status`、`dim_loan_product.legacy_prod_flag` | 用产品状态和有效期判断可用性，产品类别另看 `product_type`。 |
| 配置年利率 | `dim_loan_pricing_tier.annual_interest_rate`、`dim_loan_pricing_tier.apr_pct_legacy` | 用对应产品、风险级别和有效期的现行小数利率。 |
| 活动支出 | `dim_mkt_campaign.actual_spend`、`dim_mkt_campaign.campaign_cost_v1`、`dim_mkt_campaign.budget_amount` | 实际花费用 `actual_spend`，预算用 `budget_amount`。 |
| 优惠券补贴 | `dwd_mkt_coupon_grant.actual_subsidy_amt`、`dwd_mkt_coupon_grant.subsidy_amt_est`、`dwd_mkt_coupon_grant.face_value` | 核销实付用 `actual_subsidy_amt`，券面额度用 `face_value`。 |
| 渠道获客支出 | `dws_mkt_channel_cost_daily.total_cost`、`dws_mkt_channel_cost_daily.est_cost_legacy`、`dws_mkt_channel_cost_daily.ad_spend` | 全成本含广告费和渠道费，只问广告时取 `ad_spend`。 |
| 征信分数 | `dwd_credit_bureau_snapshot.bureau_score`、`dwd_credit_bureau_snapshot.score_v1_legacy` | 用本次进件关联快照的 `bureau_score`，保留缺失。 |
| 授信申请额 | `dwd_credit_application.apply_amount`、`dwd_credit_application.credit_amt_legacy` | 正式申请金额用 `apply_amount`。 |
| 获批授信额度 | `dwd_credit_application.approved_amount`、`dwd_credit_application.credit_limit_v1` | 审批额度用 `approved_amount`，只计获批进件。 |
| 授信提交与入仓 | `dwd_credit_application.apply_time`、`dwd_credit_application.submit_ts`、`dwd_credit_application.etl_load_time` | 进件归属用 `apply_time`，入仓字段用于时效核查。 |
| 授信审批时间 | `dwd_credit_application.decision_time`、`dwd_credit_application.approve_time_legacy` | 按实际审批时间取 `decision_time`。 |
| 授信来源 | `dwd_credit_application.channel`、`dwd_credit_application.source_channel_old` | 授信动作使用标准渠道 `channel`。 |
| 借款申请额 | `dwd_loan_application.loan_amount`、`dwd_loan_application.loan_amt` | 合同申请本金用 `loan_amount`，旧列含试算费用。 |
| 借款来源 | `dwd_loan_application.channel`、`dwd_loan_application.source_channel_old` | 借款动作使用标准渠道 `channel`。 |
| 借款合同利率 | `dwd_loan_application.annual_interest_rate`、`dwd_loan_application.apr_pct_legacy` | 合同年利率取现行小数比例。 |
| 放款本金与到账额 | `dwd_loan_application.disbursed_amount`、`dwd_loan_application.principal_amt_v2`、`dwd_loan_application.actual_transfer_amt`、`dwd_loan_application.booked_amount` | 分别对应合同本金、扣费后的净本金、实际净划款、账务登记。用实放或实到账字段核对交易。 |
| 放款与到账时间 | `dwd_loan_application.disbursement_time`、`dwd_loan_application.fund_arrival_time`、`dwd_loan_application.etl_load_time` | 分别对应放款日、资金实际到账日、入仓时间，选择与统计对象一致的日期。 |
| 分期本金 | `dwd_repay_schedule.principal_due`、`dwd_repay_schedule.principal_amt`、`dwd_repay_schedule.paid_principal` | 应还用 `principal_due`，实还用 `paid_principal`，两者之差为剩余本金。 |
| 分期状态 | `dwd_repay_schedule.repayment_status`、`dwd_repay_schedule.pay_status_v1` | 使用现行状态。历史观察日结合应还与实还日期判断。 |
| 分期日期 | `dwd_repay_schedule.due_date`、`dwd_repay_schedule.original_due_date`、`dwd_repay_schedule.paid_date` | 当前用有效应还日。展期生效前观察用原应还日。全额偿还用实还日。 |
| 提前结清款 | `dwd_repay_early_settlement.total_settled_amt`、`dwd_repay_early_settlement.settle_amt_raw` | 实际结清额用 `total_settled_amt`，豁免金额另列。 |
| 入催敞口 | `dwd_coll_case.entry_total_amt`、`dwd_coll_case.overdue_amt_legacy`、`dwd_coll_case.entry_principal` | 本金率的分母用 `entry_principal`。核对全部应收时用 `entry_total_amt`。 |
| 催回金额 | `dwd_coll_case.recovered_total_amt`、`dwd_coll_case.recovered_principal` | 回款总额含利息及费用等。本金催回率只用催回本金。 |

## 25 个已废弃字段及替代口径

| 已废弃字段 | 停用说明 | 正确替代 |
| --- | --- | --- |
| `dwd_user_info.reg_dt_legacy` | 旧版按日字段，缺少时间粒度。 | `dwd_user_info.register_time` |
| `dwd_user_info.reg_source_old` | 旧渠道编码，仅用于历史对照。 | `dwd_user_info.channel` |
| `dwd_user_info.init_risk_tier_v1` | 只反映旧版初始档位。 | 历史用 `dwd_user_risk_level_hist.risk_level` 或 `risk_tier_code`，当前用 `dwd_user_info.risk_level`。 |
| `dwd_user_risk_level_hist.model_score_v1` | 旧风险模型分数，评分口径有别。 | `dwd_user_risk_level_hist.risk_score` |
| `dwd_user_city_level_hist.city_tier_old` | 旧数字档位仅供对照。 | `dwd_user_city_level_hist.city_level` |
| `dwd_user_tag.legacy_segment_code` | 旧版客群代码已退出经营分层。 | `dwd_user_tag.rfm_segment` |
| `dim_loan_product.legacy_prod_flag` | 旧版产品标记无法判断生效状态。 | 可用性取 `dim_loan_product.product_status` 和有效期，分类取 `dim_loan_product.product_type`。 |
| `dim_loan_pricing_tier.apr_pct_legacy` | 旧列按百分数存储，量纲不同。 | `dim_loan_pricing_tier.annual_interest_rate` |
| `dim_mkt_campaign.campaign_cost_v1` | 旧成本口径，不能用于核算实支。 | `dim_mkt_campaign.actual_spend` |
| `dwd_mkt_coupon_grant.subsidy_amt_est` | 估算补贴，未体现实际核销。 | `dwd_mkt_coupon_grant.actual_subsidy_amt` |
| `dws_mkt_channel_cost_daily.est_cost_legacy` | 旧估算口径，不能用于全成本归因。 | `dws_mkt_channel_cost_daily.total_cost` |
| `dwd_credit_bureau_snapshot.score_v1_legacy` | 旧版征信评分，不能拿来补现行征信缺失。 | `dwd_credit_bureau_snapshot.bureau_score` |
| `dwd_credit_application.source_channel_old` | 历史大写渠道编码，2026 年起留空。 | `dwd_credit_application.channel` |
| `dwd_credit_application.submit_ts` | 旧提交时戳，2026 年起留空。 | `dwd_credit_application.apply_time` |
| `dwd_credit_application.credit_amt_legacy` | 旧版非正式申请金额，2026 年起留空。 | `dwd_credit_application.apply_amount` |
| `dwd_credit_application.credit_limit_v1` | 旧版额度，2026 年起留空。 | `dwd_credit_application.approved_amount` |
| `dwd_credit_application.approve_time_legacy` | 旧版仅获批记录有值，2026 年起留空。 | `dwd_credit_application.decision_time` |
| `dwd_loan_application.loan_amt` | 旧申请金额含试算服务费，自 2025-09-01 起留空。 | `dwd_loan_application.loan_amount` |
| `dwd_loan_application.source_channel_old` | 旧版留存来源可能沿用授信渠道，不能代表借款动作。 | `dwd_loan_application.channel` |
| `dwd_loan_application.apr_pct_legacy` | 旧版按百分数存储。 | `dwd_loan_application.annual_interest_rate` |
| `dwd_loan_application.orig_risk_grade_old` | 旧版风险快照副本，不能用于还原用户历史等级。 | 合同评级取 `dwd_loan_application.risk_grade`。用户时点分层取 `dwd_user_risk_level_hist.risk_level`。 |
| `dwd_repay_schedule.principal_amt` | 旧版分期本金与正确应还额有差别，2026 年放款批次起留空。 | `dwd_repay_schedule.principal_due` |
| `dwd_repay_schedule.pay_status_v1` | 旧三态无法区分逾期、未还及展期。 | `dwd_repay_schedule.repayment_status` |
| `dwd_repay_early_settlement.settle_amt_raw` | 旧原额带有部分豁免金额。 | `dwd_repay_early_settlement.total_settled_amt` |
| `dwd_coll_case.overdue_amt_legacy` | 旧逾期金额与入催敞口有差别。 | 本金用 `dwd_coll_case.entry_principal`，总额用 `dwd_coll_case.entry_total_amt`。 |

## 已知数据质量问题与标准处理方式

### 空值

`dwd_user_city_level_hist.city_code` 约 4% 缺失，按城市等级或大区分析仍可使用同一拉链行的 `city_level` 和 `region`。按城市代码统计时单列「编码缺失」。`dwd_user_info.register_city_code` 也可能缺失，不能把这类用户归为 `other`。`dwd_credit_bureau_snapshot.bureau_score` 约 3% 缺失。计算低分用户占比时，以有现行征信分的记录作分母并同时披露缺失比例，避免填零或使用旧分数。

空值还可表示业务尚未发生，例如待审申请没有 `decision_time`，未放款没有 `disbursement_time`，未核销的券没有 `redeem_time`。废弃字段的停填按上表解释。

### 脏枚举

`dwd_user_info.gender`、`dwd_user_tag.preferred_channel`、`dwd_coll_action.action_type` 各有约 1.5% 的大小写或中英混写。活动渠道也有少量大小写差异。查询时使用以下只读 SQL 表达式。超出合法枚举的值单列为未知，保留原值用于核对。

```sql
CASE lower(trim(gender))
  WHEN '男' THEN 'male'
  WHEN '女' THEN 'female'
  ELSE lower(trim(gender))
END

CASE lower(trim(preferred_channel))
  WHEN '小程序' THEN 'mini_program'
  ELSE lower(trim(preferred_channel))
END

CASE lower(trim(action_type))
  WHEN '短信' THEN 'sms'
  ELSE lower(trim(action_type))
END

lower(trim(channel_code))
```

清洗后，`Male` 归 `male`，`APP` 归 `app`，`PHONE` 归 `phone`，`IN_APP` 归 `in_app`。外呼接通率可直接使用规范字段 `dwd_coll_action.contact_channel` 筛选电话动作。

### 迟到数据

部分借款记录约占 3%，`etl_load_time` 比对应业务动作迟 1–3 天。业务归属用申请、审批、放款、到账或取消时间。若要复盘报表当时可见的记录，再使用 `etl_load_time` 与跑批截止时点比较。评估实际到账时滞时比较 `fund_arrival_time` 与 `disbursement_time`。

### DWD 与 DWS 汇总差异

`dws_loan_summary_daily` 反映 T+1 跑批截止时可用的放款登记和状态。待审批借款只计入借款申请量。迟到的放款可能未进入当日汇总，迟到的取消也可能使日报保留暂记金额。整体放款笔数和金额相对明细差约 0.5%–0.6%。逐日或细分组的差异可能不同。

重算实际放款、核对具体交易、做用户去重或按到账月分析时，使用 `dwd_loan_application` 明细。复原当时发布的经营日报、按日报已有维度做同源对比时，使用 DWS，并标注日报口径。对账时先统一日期、状态、产品与动作渠道，再比较两边。
