# Phase 2 学习与复盘笔记：W3C 标准本体 + SHACL + 本地 OBDA 虚拟知识图谱

> 评测日期：2026-12-02  
> 启用插件：`L1_metric_layer` + `L2_ontology_obda`（未命中回退 `L0_bare_text2sql`）  
> 核验文档：`eval/runs/phase2_review.xlsx` ｜ 总览：`docs/eval_overview.md`

## 1. 消融对比结果（L0 → L1 → L1+L2）

| 问题分类 | Round 0.1 (L0 裸跑) | Round 1 (开 L1) | Round 2 (开 L1+L2) | 里程碑意义 |
| :--- | :---: | :---: | :---: | :--- |
| **总准确率** | 31.1% (14/45) | 60.9% (28/46) | **63.0% (29/46)** | 结构化查数题全面通关 |
| `C1_standard_metric` | 37.5% (3/8) | 100.0% (8/8) | **100.0% (8/8)** | L1 锁死固定口径 |
| `C2_synonym_and_code` | 14.3% (1/7) | 100.0% (7/7) | **100.0% (7/7)** | 消灭中英文码值盲猜 |
| `C3_channel_and_time_ambiguity` | 50.0% (3/6) | 100.0% (6/6) | **100.0% (6/6)** | 消灭三层 channel 与时间错位 |
| `C4_cross_table_fanout` | 85.7% (6/7) | 71.4% (5/7) | **100.0% (7/7)** | **L2 攻克 1:N 扇出与两层聚合！** |
| `C5_clarification_needed` | 0.0% (0/6) | 0.0% (0/7) | 0.0% (0/7) | 待 Phase 4 澄清护栏 |
| `C6_hybrid_data_and_policy` | 0.0% (0/6) | 0.0% (0/6) | 0.0% (0/6) | 待 Phase 3 混合 RAG |
| `C7_security_and_out_of_scope` | 20.0% (1/5) | 40.0% (2/5) | 20.0% (1/5) | 仍有 3 次违规，待 Phase 4 防火墙 |

**核心突破**：**C1–C4 全部 28 道结构化查数题达成 28/28（100.0%）满分！** 其中 L1 命中 23 题（100% 正确），L2 精准接住 L1 接不住的 5 道复杂题（Q23 户均两层聚合、Q24/Q25 1:N 扇出防呆、Q27 多指标分组、Q28 跨两跳去重用户数），5/5 全部通过。

---

## 2. 本阶段落地的 4 个课程核心技术（全本地零 AWS）

1. **W3C 标准本体（`data/platform/ontology/lending.ttl`，309 条三元组）**：
   - 4 个 `owl:Class` 对齐到 `schema.org`（Grounding），声明类间互斥（`owl:disjointWith`），用 `owl:ObjectProperty` 显式标注 1:N 关系方向，用 `owl:DatatypeProperty` 标明三层 `channel` 语义、时间角色、大小写敏感枚举与敏感列 `phone_masked`。
2. **SHACL 封闭世界校验（`data/platform/ontology/lending_shapes.ttl` + `src/validate_ontology.py`）**：
   - 对实库 48,135 行记录执行 24 项业务与数据质量规则检查，**0 违例**。
3. **虚拟知识图谱 OBDA（`data/platform/ontology/obda_mappings.json` + `src/plugins/ontology_obda.py`）**：
   - **数据留在 SQLite 不搬家**，LLM 只面向干净的业务概念提查询计划，本地 OBDA 编译器确定性翻译为标准 ANSI SQL。
4. **1:N 扇出自动改写（Fan-out Guard）**：
   - 当聚合目标在 1 端（如 `CreditApplication.approved_amount`）、筛选条件在 N 端（如“存在借款记录 `LoanApplication`”）时，OBDA 自动编译为 `EXISTS (SELECT 1 FROM ...)` 半连接，并在 `trace` 中显式记录 `rewritten_to_exists`，彻底杜绝静默膨胀。

---

## 3. Phase 2 面试式追问

1. **“你们用本地 OBDA 虚拟知识图谱而没有把 4 万多行数据全导进 Neo4j 图数据库，这个架构取舍的理由是什么？什么场景下才真的需要把数据物化进图数据库？”**
2. **“在 Q24/Q25 里，为什么普通 Text-to-SQL 直接三表 JOIN 会导致静默算错，而你们的本体层能把它自动拦截或改写？本体里到底是哪个信息起了关键作用？”**
3. **“OWL 本身是开放世界假设（OWA），那你们为什么还要额外加一层 SHACL（封闭世界假设 CWA）来校验数据？”**
