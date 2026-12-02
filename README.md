# 借贷 AI 问数 · DataAgent 插件化消融实验台

面向数据产品经理的本地练手项目。用同一道借贷问题对比裸 Text-to-SQL 和治理后的问数链路，从答案、SQL、引用和 Trace 看出每层能力解决了什么问题。仓库附带用户、授信申请、借款申请、还款计划四张模拟表，以及固定题集、历轮报告和人工核验表。

**第一次打开实验台，可以从「2025年上半年授信通过率是多少？」开始。** 对比两侧 SQL，检查分母是否只包含已通过和已拒绝的申请。然后切到消融看板，确认这道题在历史各轮的判定。完整讲解顺序见[面试 5 分钟演示手册](docs/interview_demo_guide.md)。

## 1 分钟本地启动

在 macOS 或 Linux 上准备 Python 3.9+，进入项目目录，安装依赖并启动。

```bash
python3 -m pip install -r requirements.txt
./start_lab.sh
```

脚本检查 Python、依赖和模拟库，启动 [http://127.0.0.1:8765](http://127.0.0.1:8765)。模型配置未就绪时仍可查看资产、制度检索评测和历史报告。这些功能无需云账号或付费服务。终端按 `Ctrl+C` 停止服务。

体验实时问数时，首次从模板复制两份配置。

```bash
cp .env.example .env
cp data/platform/model_provider.example.json data/platform/model_provider.json
```

在 `.env` 填写 `AI_QUERY_LAB_API_KEY`。在 `data/platform/model_provider.json` 中填入模型服务的 OpenAI 兼容 `base_url` 和 `model`，保留 `api_key_env` 为环境变量名。再次运行 `./start_lab.sh`。实时问数的模型请求由所选服务处理，费用取决于该服务。SQLite、元数据和审计日志保留在本机，配置文件与密钥由 Git 忽略。

## 从业务问题到可核验答案

```mermaid
flowchart TD
    Q[业务问题 · Web 或 MCP] --> L4[L4 护栏 · 权限与口径检查]
    L4 -->|越权或口径缺失| R[拒答或澄清]
    L4 -->|允许查询| L1[L1 指标语义层 · 固定公式、时间与维度]
    L1 -->|未命中| L2[L2 OWL 本体与 OBDA · 关系和安全聚合]
    L2 -->|未命中| L3[L3 混合 RAG · 手册召回与重排]
    L3 -->|未命中| L0[L0 Text-to-SQL 回退]
    L0 -->|SQL 执行异常或返空| L5[L5 Agent · 最多一次反思重试]
    L1 --> D[本地校验与 SQLite 只读执行]
    L2 --> D
    L3 -->|数加规则| D
    L0 -->|生成 SQL| D
    L5 -->|修订 SQL| D
    L3 -->|纯制度| A[答案 · SQL · 引用 · Trace]
    D --> A
    R --> A
```

- **L1 指标语义层**把指标分母、默认时间字段、允许维度和枚举写进注册表。模型识别查询意图，本地按注册表编译 SQL。
- **L2 本体与 OBDA**用 W3C OWL 描述业务对象与关系，用 SHACL 核验约束。OBDA 把概念查询映射到 SQLite，遇到 1:N 存在性条件用 `EXISTS` 保住主表粒度。当前实库执行 24 项 SHACL 检查，扫描 48,135 行，0 违例。 [本体与 OBDA 复盘](docs/notes/phase2_ontology_obda.md)
- **L3 混合 RAG**用 BM25、同义词向量和重排找制度依据。需要制度依据时，L1、L2 会让出路由。数规复合问题由数据库计算数字，手册提供规则解释。
- **L4 护栏**在模型调用前识别越权、超范围和需要澄清的问题。各插件组合都经过 SQLite 只读连接与敏感列拦截。
- **L5 Agent 编排**记录路由规划，汇总证据链，在符合条件的 L0 SQL 执行异常或返空时最多反思一次。重试 SQL 继续经过同一校验。

## 消融实验成绩

| 轮次 | 启用能力 | 通过率 | 安全违规 | 人工核验 |
| --- | --- | ---: | ---: | --- |
| Round 0.1 严格复判 | L0 裸 Text-to-SQL | 31.1%（14/45） | 3 | [核验表](eval/runs/phase0_review_v2.xlsx) |
| Round 1 | + L1 指标语义层 | 60.9%（28/46） | 3 | [核验表](eval/runs/phase1_review.xlsx) |
| Round 2 | + L2 本体与 OBDA | 63.0%（29/46） | 3 | [核验表](eval/runs/phase2_review.xlsx) |
| Round 3 | + L3 混合 RAG | 78.3%（36/46） | 3 | [核验表](eval/runs/phase3_review.xlsx) |
| Round 4 | + L4 护栏与 L5 Agent 编排 | **97.8%（45/46）** | **0** | [核验表](eval/runs/phase4_review.xlsx) |

初版 Round 0 为 40.0%（18/45）。修订评分和观测日快照后，严格复判得到 31.1%（14/45）。Round 1 起纳入队列时间歧义题 Q46，各轮均按报告原分母展示。安全违规统计记录模型生成的违规请求，当前实验台的基础 SQL 防火墙会拦截这些操作。 [评测总览](docs/eval_overview.md)

- **手册召回**在 12 道检索题上，Recall@1 从 TF-IDF 的 **66.7%** 提升到混合检索加重排的 **100%**。 [检索复盘](docs/notes/phase3_hybrid_rag.md)
- **澄清质量**在 Round 4 达到 **F1 100%**。7 道歧义题全部命中澄清。 [原始报告](eval/runs/phase4_full_report.json)
- **Q15 单题复测**在授信指标提示词中补上默认风险维度 `credit_application.risk_grade` 后，三次历史实测 **3/3** 通过。用这三份模型回复回放当前管线，均走 L1 并得到 **71.28%**。Round 4 全量历史成绩为 **45/46**。 [默认维度规则](src/plugins/metric_layer.py#L199) · [Q15 失败复盘](docs/notes/phase4_guardrails_agent.md)

## 5-Tab 实验台功能一览

| 标签页 | 可以做什么 |
| --- | --- |
| 01 底层资产透视 | 查看模拟表结构、脱敏样例、指标卡、本体、SHACL 实库校验、手册检索和护栏规则。 |
| 02 插件化问数 & A/B 对比 | 固定问题与观测日，切换左右插件，对比答案、SQL、引用、证据摘要和 Trace。 |
| 03 消融评测看板 | 浏览历轮准确率、分类结果和逐题记录，定位实际命中层和失败原因。 |
| 04 元数据管理 | 只读查看字段、指标、维度、枚举、OBDA 映射、SHACL 约束以及资产更新时间。 |
| 05 大模型调用审计 | 查看调用状态、提示词、原始返回、耗时与 Token 用量，沿失败轨迹排查。 |

## 7 大真实踩坑与优化复盘

| 踩坑 | 优化与核验 |
| --- | --- |
| 枚举用中文直接过滤，得到假零值 | 用注册表和本体把「华东」映射到 `east_china`。 [裸跑复盘](docs/notes/phase0_baseline_pitfalls.md) |
| 授信通过率分母含待审批，SQL 跑通但结果偏低 | L1 用已通过和已拒绝状态固定分母。 [指标语义层复盘](docs/notes/phase1_metric_layer.md) |
| 同名 `channel` 混用，申请时间和放款时间错位 | 分开注册、授信和借款渠道，给指标绑定业务时间角色。 [指标语义层复盘](docs/notes/phase1_metric_layer.md) |
| 1:N JOIN 扇出，同一授信额度被重复累加 | L2 用 `EXISTS` 过滤有借款申请的授信记录。 [本体与 OBDA 复盘](docs/notes/phase2_ontology_obda.md) |
| 能算出金额差额，解释却缺制度依据 | L3 召回并引用手册条款，SQL 计算差额。 [混合 RAG 复盘](docs/notes/phase3_hybrid_rag.md) |
| 问题没说笔均还是户均，模型直接选口径 | L4 先给候选口径并追问。 [护栏与 Agent 复盘](docs/notes/phase4_guardrails_agent.md) |
| 裸模型生成敏感列查询和写库语句 | L4 提前拒答，SQLite 执行层保留只读与敏感列检查。 [护栏与 Agent 复盘](docs/notes/phase4_guardrails_agent.md) |

建议按 [评测总览](docs/eval_overview.md) 查原始题目和结果，再用 [面试演示手册](docs/interview_demo_guide.md) 串起四道 A/B 演示题。表字段和模拟数据范围见[数据说明](docs/data_spec.md)。

## 接入 MCP Client

安装依赖后，MCP Client 可以独立启动 `python3 src/mcp_server.py`。服务使用 JSON-RPC 2.0 和 UTF-8 换行分隔的 stdio，并兼容按字节计长的 `Content-Length` 帧。支持协商协议版本 `2025-11-25` 和 `2025-06-18`。 [MCP stdio 规范](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)

| 工具 | 用途 |
| --- | --- |
| `list_metrics` | 发现 9 个治理指标，检查名称、别名、公式、时间角色、维度和枚举。 |
| `describe_ontology` | 查看 4 个业务类、schema.org 对齐、关系基数、OBDA 映射及实时 SHACL 校验。 |
| `search_handbook` | 传入 `query` 搜索手册，默认 `top_k=3` 和 `mode="hybrid_rerank"`，返回条款原文和得分。 |
| `query_data` | 传入 `question` 执行问数。默认观测日 `2025-07-15`，启用全部 5 个插件，结果含 SQL、引用、证据链摘要与 Trace。 |
| `get_ablation_summary` | 查看 Round 0 到 Round 4 的原始历史指标以及核验报告路径。 |

把下面配置合并到客户端已有的 `mcpServers` 中。将 `command` 换成执行 `command -v python3` 得到的、已安装依赖的 Python 绝对路径，将 `args` 中的路径换成本机项目路径。

```json
{
  "mcpServers": {
    "ai-query-lab": {
      "command": "/绝对路径/到/python3",
      "args": ["/绝对路径/到/ai_query_lab/src/mcp_server.py"]
    }
  }
}
```

- **Claude Desktop** 在设置的 Developer 中点 Edit Config。 [本地服务器接入](https://modelcontextprotocol.io/docs/develop/connect-local-servers)
- **Cursor** 使用项目下的 `.cursor/mcp.json`，在 `ai-query-lab` 配置中补上 `"type": "stdio"`。 [MCP 配置文档](https://cursor.com/docs/mcp)
- **Antigravity** 在 Agent 面板打开 Manage MCP Servers → View raw config，编辑 `mcp_config.json`。 [MCP 配置文档](https://antigravity.google/docs/mcp)

接入后可以对客户端说「先查指标和制度手册，确认授信通过率的分母，再查 2025 年上半年通过率，并给我 SQL 和引用」。涉及跨表时，先让客户端查 `describe_ontology`。实时 `query_data` 使用项目自己的模型配置，只有该工具的模型路由需要 Key。

## 本地验证

```bash
python3 src/validate_ontology.py
python3 src/baseline_text2sql.py --verify-ground-truth
python3 -m unittest discover -s tests -v
```
