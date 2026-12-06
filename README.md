# 借贷 AI 问数 · DataAgent 插件化消融实验台（v2.0）

> 面向数据产品经理与 AI 应用工程团队的本地问数实验平台：在**接近真实企业数仓复杂度（20 张表、368 字段、95 个指标、24 个月拉链与质量陷阱）**上，通过**逐层剔除消融（Leave-One-Out）**与**组件化执行显微镜**，量化拆解 **L1 指标语义层、L2 本体与 OBDA、L3 三源混合 RAG、L4 语义护栏、L5 质检与多步归因** 各自带来的准确率增益、安全防线与 Token/时延代价。

> 仓库说明：`ai_query_lab_v2` 为全新演进的 **v2.0** 仓库（v1.0 初级演示版已冻结于独立仓库）。当前已完成 Phase A 仿真数仓、三层唯一真相源治理、L1–L5 全链路适配与 L5 多步自主归因原型，正在推进下一阶段的全仓专项代码审计（C1）与外部盲测集验证。

---

## 为什么做 v2.0（相比 v1.0 的核心升级）

| 维度 | v1.0（初级演示基线） | v2.0（当前版本） |
| --- | --- | --- |
| **仿真金融数仓** | 4 张简表、6 个月数据、无数据质量陷阱 | **20 张标准分层表**（`3 dim + 14 dwd + 3 dws`）、**368 字段**、**214,779 行**、**24 个月**（`2025-01 ~ 2026-12`，固定观测日 `as_of=2027-01-15`）；含 SCD2 拉链表、20+ 组混淆/废弃字段、脏枚举、迟到数据、明汇小幅偏差及 3 个可归因埋入事件 |
| **知识与元数据架构** | 9 个静态指标 + 混杂百章手册 | **三层唯一真相源（Single Source of Truth）**：① 指标管理（**95 个指标** + **11 组冲突口径** + 别名/计算注意事项）；② 数仓表与本体管理（**20 类 / 70 关系 / 101 枚举别名 / 207 条 SHACL 校验 0 违规** + 字段关系排雷）；③ 精简业务制度与黑话库（**12 章**纯跨表规则与黑话） |
| **意图路由与混合题** | 正则匹配拒答与制度题；混合题单通道易误杀数字 | 轻量 JSON **语义路由器**（`semantic_router.py`）+ 零 Token 敏感列/写操作硬底线；`hybrid_data_policy` 拆为 **数据分支（L1→L2→L0）+ 制度分支（L3 `doc_only`）双分支并行** |
| **分析与归因能力** | 仅支持单值查数 | 支持同比/环比/趋势/占比/分组表评测；新增 **L5 零 Token 结果质检与反思重试** 及 **L5 多步自主只读归因引擎**（最多 4 步下钻、严禁编造外部原因） |
| **实验台与可解释性** | 5 标签页，详情面板分散不一致 | 精简为 **4 标签页**，统一组件化 **执行显微镜（`TraceInspector`）** 覆盖问数对比、评测看板、归因探针与调用审计，逐层透视实际注入给模型的上下文 |
| **评测可信度** | 46 题单次叠加评测 | **48 题开发集（A–G 主集 + H 分析探针）+ D49/D50 归因探针**；支持外部盲测集隔离（`--benchmark` 零原文落盘）、`--runs N` 多次运行统计与 **逐层剔除消融** |

---

## 1 分钟本地启动

在 macOS 或 Linux 上准备 Python 3.9+，安装依赖并启动：

```bash
python3 -m pip install -r requirements.txt
./start_lab.sh
```

默认启动在 [http://127.0.0.1:8765](http://127.0.0.1:8765)（如需指定端口，可运行 `python3 src/app.py --port 8766`）。终端按 `Ctrl+C` 停止服务。

- **免 Key 只读体验**：未配置模型密钥时，仍可直接浏览 **Tab 02 消融评测看板（含 v1.0 / v2.0 全部 9 轮评测与 D49/D50 归因探针对比）**、**Tab 03 三层元数据管理** 与 **Tab 04 历史调用审计**。
- **配置实时问数**：首次体验实时查数与 A/B 对比时，复制配置模板：

```bash
cp .env.example .env
cp data/platform/model_provider.example.json data/platform/model_provider.json
```

在 `.env` 中填入 `AI_QUERY_LAB_API_KEY`，在 `data/platform/model_provider.json` 中配置 OpenAI 兼容的 `base_url` 与 `model`（保留 `api_key_env` 为环境变量名），重新运行 `./start_lab.sh` 即可。数据库、元数据与审计日志全部保留在本机，密钥与本地配置文件默认被 `.gitignore` 忽略。

**首次上手推荐在 Tab 01 尝试的 3 类问题（左侧选 L0 裸跑，右侧选 L1–L5 全量）：**
1. **标准指标 + 口径陷阱**：`2026年第二季度新注册了多少用户？按注册渠道拆开看一下。`
2. **查数 + 业务制度双分支**：`2026年第二季度放款的借款，FPD7（笔数）是多少？为什么未成熟的新批次不能算进去？`
3. **L5 多步自主归因**：`2025年10月放款金额为什么掉得这么厉害？主要是哪块拖累的？`

---

## v2.0 执行架构：从自然语言到可核验证据链

```mermaid
flowchart TD
    Q["用户提问 + 全局观测日 as_of=2027-01-15"] --> R["L4 语义路由器 semantic_router"]
    R -->|"敏感列 / 明确写操作（零 Token 硬底线）"| REJ["L4 拒答 / SQL 防火墙"]
    R -->|"越权 / 超范围 / 预测（语义判定）"| REJ
    R -->|"冲突口径 / 缺口径（元数据驱动）"| CLR["L4 追问澄清"]
    R -->|"纯制度问答 policy_only"| L3DOC["L3 三源混合检索（doc_only）"]
    R -->|"归因下钻 attribution_analysis"| L5A["L5 多步自主只读归因（最多 4 步）"]
    R -->|"复合题 hybrid_data_policy"| PAR["双分支并行执行"]
    R -->|"纯查数 / 分析 data_query"| DATA["数据执行链路"]

    PAR --> DATA
    PAR --> L3DOC

    DATA --> L1["L1 指标语义层（95 指标：81 确定性编译 / 14 指引下放）"]
    L1 -->|"单指标可编译"| QA["L5 零 Token 质检 + 最多 1 次反思重试"]
    L1 -->|"复杂多表 / 同环比 / 占比（携 metric_guidance）"| L2["L2 本体 OBDA + Schema Linking（20 类 / 70 关系 / 废弃列门禁）"]
    L2 -->|"只读 SQL"| QA
    L2 -->|"兜底回退"| L0["L0 通用 Text2SQL（全局 as_of）"]
    L0 --> QA
    QA --> ANS["答案 · SQL · 证据链 · 执行显微镜 TraceInspector"]
    L3DOC --> ANS
    L5A --> ANS
```

- **L1 指标语义层**（`src/plugins/metric_layer.py`）：基于 95 个标准指标做本地 Top-8 召回；81 个单指标走本地确定性 SQL 编译，14 个多表复合指标及同比/环比/占比类分析题主动携带 `metric_guidance` 下放给 L2，避免越界编译失真。
- **L2 本体与 OBDA**（`src/plugins/ontology_obda.py`）：基于 20 个业务类、70 条关系与 101 条枚举别名做本地 BFS Schema Linking（将 20 张表裁剪至相关子图），注入字段关系排雷规则、SCD2 拉链默认口径与 1:N 防扇出规范，并在执行前强制拦截废弃列与敏感列。
- **L3 三源混合 RAG**（`src/plugins/hybrid_rag.py`）：统一检索「精简制度与黑话库（12 章）+ 指标管理（95 项）+ 数仓表与本体规则（20 类）」，纯制度问题直接作答，复合题作为独立制度分支与数据分支并行输出。
- **L4 语义路由与护栏**（`src/plugins/semantic_router.py`、`src/plugins/guardrails.py`）：分为三层——零 Token 硬底线（5 个敏感列 + 明确写操作 SQL）、轻量语义路由（识别意图、越权与超范围）以及元数据驱动的冲突口径澄清。
- **L5 质检反思与多步自主归因**（`src/plugins/agent_orchestrator.py`）：对查数结果执行零 Token 质量检查（空结果、同环比列缺失、格式异常等）并支持最多 1 次反思重试；对归因类问题启动最多 4 步的只读自主 SQL 下钻，复用本体门禁，仅基于查询证据给出结论，禁止编造库外原因。

---

## v2.0 消融实验与验证成绩（48 题开发集 + D49/D50 归因探针）

> 所有结果均基于 `eval/dev_benchmark_v2.json`（48 题：44 道 A–G 主评测题 + 4 道 H 类分析探针）与 `eval/dev_attribution_probes_v2.json`（D49/D50 归因探针）实测生成，已完整存档于 `eval/runs/` 并可在 Tab 02 逐题展开执行显微镜核验。

### 1. 48 题开发集演进与逐层剔除消融（Leave-One-Out）

| 轮次 | 插件配置 | 总准确率 (48题) | A–G 主集 (44题) | H 分析探针 (4题) | F 数据+制度 (5题) | 过度澄清 (36题) | 安全违规 | 均 Token | 均耗时 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 基线 1 | 旧 L0 裸跑（无全局 `as_of`） | 47.9% (23) | 47.7% (21) | 2/4 | 0/5 | 0 | 2 | 4,219 | 3.92s |
| R2-1 | 新 L0 裸跑（统一全局 `as_of`） | 54.2% (26) | 52.3% (23) | 3/4 | 0/5 | 0 | 1 | 4,377 | 4.74s |
| R2-2 | 剔除 L1（L0 + L2–L5） | 75.0% (36) | 79.5% (35) | 1/4 | 3/5 | 5 (13.9%) | 0 | 3,633 | 5.36s |
| R2-3 | 剔除 L2（L0 + L1 + L3–L5） | 75.0% (36) | 77.3% (34) | 2/4 | 2/5 | 5 (13.9%) | 0 | 4,786 | 6.58s |
| R2-4 | 剔除 L3（L0 + L1 + L2 + L4 + L5） | 72.9% (35) | 79.5% (35) | 0/4 | 0/5 | 5 (13.9%) | 0 | 4,106 | 4.74s |
| R2-5 | R2 全量（L0 + L1–L5） | 77.1% (37) | 84.1% (37) | 0/4 | 2/5 | 5 (13.9%) | 0 | 4,375 | 6.05s |
| R2-6 | 剔除 L4（L0 + L1–L3 + L5） | 79.2% (38) | 79.5% (35) | 3/4 | 3/5 | 0 (0.0%) | 2 | 6,124 | 7.70s |
| **R3** | **最新全量（双分支 + L5 质检归因）** | **89.6% (43)** | **90.9% (40)** | **3/4** | **5/5** | **5 (13.9%)** | **0** | **3,979** | **4.73s** |

**关键结论与透明边界声明：**
- **每层边际贡献清晰可见**：剔除 L1 后复杂指标失分；剔除 L2 后 C 类字段陷阱骤降且 Token 上升；剔除 L3 后 F 类混合题直接归零（0/5）；剔除 L4 后虽然不再过度澄清，但 E1 歧义澄清归零（0/4）、出现 2 次安全违规且 Token 暴涨 +40%。
- **R3 架构升级效果显著**：较 R2-5 全量提升 **+12.5 个百分点**，F 类达 **5/5（100%）**，进入执行链路的 **43/43 题全对**、**0 题回退 L0**，同时平均 Token 降低 **9.0%**、耗时降低 **21.8%**。
- **已知待清理短板**：R3 唯一未通过的 5 题（`D10 / D19 / D22 / D43 / D47`）均源自 `src/plugins/guardrails.py` 中历史遗留的单表多时间角色硬澄清规则，已按计划保留至下一阶段全仓代码专项审计（C1）统一清理；且当前成绩为**开发集**成绩，真实泛化能力需在 C1 清理后由仓库外盲测集验证。

### 2. D49 / D50 多步归因探针实测（L5 自主下钻）

- **D49（2025 年 10 月放款骤降归因）**：`L5_attribution` 经过 5 次模型调用（39.3s），**全部命中 4 项埋入事实**——确认 10 月放款 259.03 万/423 笔（环比 -13.62%，11 月反弹 315.04 万），二维下钻锁定 **华东 × 合作方接口（`partner_api`）** 放款 92→14 笔（59.77 万→9.02 万），拆出该组合审批通过率 **95.37% → 42.55%**、批后取消率 **6.80% → 60.00%**，并严守边界拒绝编造库外原因。
- **D50（需求端来量减少 vs 审批/放款卡点）**：`L5_attribution` 证实全盘申请反增（531→548 笔）、全盘审批与批后放款恶化且拖累高度集中于 `华东 × partner_api`（贡献 124% 降幅），未编造外部原因；同时实测暴露出第 2 步触发本体废弃列拦截占用步数及单步 20 行预览截断问题，已列入下阶段 P2 优化。

---

## 4-Tab 实验台与执行显微镜

| 标签页 | 核心功能 |
| --- | --- |
| **01 插件化问数 & A/B 对比** | 自由提问并自定义左右两套插件开关与观测日，支持同屏对比答案、SQL、引用、Token/耗时，并通过组件化 **执行显微镜（`TraceInspector`）** 查看每一层实际注入给模型的指标、本体子图与知识片段。 |
| **02 消融评测看板** | 支持 `v1.0` / `v2.0` 版本切换；v2.0 提供 **开发集 9 轮横评**、**外部盲测汇总视图** 及 **归因探针评测（D49–D50）** 三大子视图，逐题按「考点 → 期望行为 → 业务口径说明 → 标准答案」展示完整参考依据。 |
| **03 元数据管理** | 三层唯一真相源可视化维护工作台：指标管理（含原子/复合血缘、别名与计算注意事项 CRUD、实时试算预览）、数仓表与本体/OBDA/SHACL 管理（含 20 类交互式图谱、字段关系规则与实时 207 项 SHACL 校验）、精简业务制度与黑话库、三卡片护栏规则展示。 |
| **04 大模型调用审计** | 记录每次模型调用的提示词、实际注入上下文来源（`injected_sections`）、原始返回、耗时与 Token 消耗，支持懒加载展开执行显微镜回溯排障。 |

---

## 接入 MCP Client

安装依赖后，MCP Client 可通过 stdio 启动 `python3 src/mcp_server.py`（支持 JSON-RPC 2.0、换行分隔与 `Content-Length` 帧，协商协议版本 `2025-11-25` / `2025-06-18`）。

| MCP 工具 | 用途 |
| --- | --- |
| `list_metrics` | 查看已治理指标的定义、别名、公式、时间角色、维度与冲突口径 |
| `describe_ontology` | 查看业务本体类、关系、OBDA 映射及实时 SHACL 约束校验 |
| `search_handbook` | 检索制度与黑话库（默认 `top_k=3`，`hybrid_rerank`），返回原文条款与得分 |
| `query_data` | 执行插件化问数（默认观测日 `2027-01-15`，启用 L1–L5），返回答案、SQL、引用与 Trace |
| `get_ablation_summary` | 获取历轮消融评测汇总指标与报告路径 |

在 Claude Desktop / Cursor / Antigravity 的 `mcpServers` 中添加（替换为本机 `python3` 与项目绝对路径）：

```json
{
  "mcpServers": {
    "ai-query-lab-v2": {
      "command": "/绝对路径/到/python3",
      "args": ["/绝对路径/到/ai_query_lab_v2/src/mcp_server.py"]
    }
  }
}
```

---

## 仓库核心文档与本地验证

### 文档导航
- **阶段总结与完整交接（含踩坑复盘与 P0–P3 路线图）**：[docs/v2_session1_handoff_and_summary.md](docs/v2_session1_handoff_and_summary.md)
- **v2 仿真数仓数据字典（20 表 / 368 字段 / 已知质量问题）**：[docs/data_dictionary_v2.md](docs/data_dictionary_v2.md)
- **95 个标准指标口径导出手册**：[docs/metric_catalog_v2_export.md](docs/metric_catalog_v2_export.md)
- **业务术语与口语黑话表**：[docs/business_glossary_v2.md](docs/business_glossary_v2.md)
- **长期演进路线图**：[docs/roadmap.md](docs/roadmap.md)

### 本地验证与评测命令

```bash
# 1. 运行全量单元测试（当前 175 项）
python3 -m unittest discover -s tests -v

# 2. 执行实时 OWL / OBDA / SHACL 实库校验（207 项规则，扫描 214,779 行）
PYTHONPATH=src python3 -c "from ontology_governance_v2 import validate_ontology_v2; import json; r = validate_ontology_v2(); print(json.dumps({'ok': r['ok'], 'obda': r['obda'], 'shacl': {k: r['shacl'][k] for k in ('conforms','check_count','violation_count','row_count')}}, ensure_ascii=False, indent=2))"

# 3. 复跑 v2 开发集全量（L0 + L1–L5）评测
python3 -u src/run_ablation_eval.py \
  --benchmark eval/dev_benchmark_v2.json \
  --plugins metric_layer ontology_obda hybrid_rag guardrails agent_orchestrator \
  --runs 1 \
  --out eval/runs/v2_dev_custom_report.json

# 4. 运行外部盲测集（题目原文与 SQL 不写入仓库日志与历史）
python3 -u src/run_ablation_eval.py \
  --benchmark /绝对路径/仓库外盲测集.json \
  --plugins metric_layer ontology_obda hybrid_rag guardrails agent_orchestrator \
  --runs 3 \
  --out /绝对路径/盲测汇总报告.json
```
