# ai_query_lab 项目协作约定

## 项目定位（最高优先级）
- 本项目是面向数据产品经理的**本地借贷 AI 问数练手实验室**。
- **第一目标**：帮助用户彻底讲清楚并实操理解语义层、本体（Ontology）、虚拟知识图谱（OBDA）、RAG、Agent 与评测各自解决什么问题（可用于简历与面试）；**第二目标**才是把代码做出来，最终形成一个可对外发布或者可发布到github的作品供面试演示使用。
- **技术小白友好原则**：用户是技术小白（非工程师），凡是 Agent 能代劳的工程配置、脚本执行、环境排查和命令运行都由 Agent 主动做好；只有涉及私钥/账号等 Agent 实在无法代劳的操作，才提供零门槛、一步一步的保姆级教程。
- 每个关键设计决策都必须能用业务语言解释；重要阶段收尾时，整理简明学习笔记并提出 2–3 个面试式追问。

## 技术栈与核心目录
- Python 3 + SQLite 与本地实验台（`src/app.py`、`src/web/index.html`）。
- `data/business/lending.db`：4 张模拟借贷表（`user`、`credit_application`、`loan_application`、`repayment_plan`）。
- `data/platform/`：指标注册表、本体、OBDA 映射、SHACL 约束与模型配置。`knowledge/` 预留给 Phase 3。
- `src/`：指标语义层、OBDA、问数管线、审计、评测与 Web 服务。
- `eval/`：固定评测基准和历史索引。`eval/runs/` 存放报告与核验表。
- `logs/llm_calls/`：仅保留在本地的模型调用记录。`docs/` 存放数据口径、路线图与学习笔记。

## 业务与安全红线
- **确定性闸门**：模型负责意图理解、查询生成与解释，绝不凭空编造数字，绝不绕过本地校验/SQL 防火墙直接执行未受控 SQL。
- **数据边界**：全程仅使用本地模拟数据，不引入真实业务数据，不打印或提交 API Key / Token。
- **评测诚信**：不得为迁就规则或模型而篡改评测题集；失败用例必须如实记录原因。

## 常用验证命令
- 本体与数据库校验用 `python3 src/validate_ontology.py`。
- 基准校验用 `python3 src/baseline_text2sql.py --verify-ground-truth`。
- 评测总览更新用 `python3 tools/update_eval_overview.py`。
- 单元测试用 `python3 -m unittest discover -s tests -v`。
- 启动本地实验台用 `python3 src/app.py`。
