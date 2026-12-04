# ai_query_lab_v2 项目协作约定

## 项目定位与目标
- 本仓库是 `ai_query_lab` 的 **v2.0 演进版**（原 v1.0 仓库冻结归档，严禁修改）。
- 目标：在更接近真实企业数仓（20 表、300+ 字段、24 个月、40+ 指标、口径冲突、拉链表与数据质量问题）和严格隔离的盲测集上，客观量化指标语义层（L1）、本体 OBDA（L2）、混合 RAG（L3）、护栏（L4）、Agent 编排（L5）各自的边际贡献与代价。
- 用户是数据产品经理（非工程师），沟通须用通俗业务语言解释关键取舍。

## 测试集隔离红线（最高优先级，Gemini 与 Codex 均须严格遵守）
- 严禁读取、列举或引用桌面交接目录 `/Users/xgz/Desktop/ai_query_lab_v2_claude_handoff/` 中的任何外部测试集文件（仅允许在 Phase A 结束时一次性向该目录写入出题方交付文档）。
- 外部测试集不得进入本仓库；评测脚本跑测试集时严禁把题目原文和标准 SQL 写入报告、Excel、`eval_history.json` 或 `logs/llm_calls/`。
- 严禁在任何代码、正则或配置中为特定考题编写题号、单题关键词或特定数值特判。
- 仅面向出题方的「埋入事件说明」严禁提交到本仓库。

## 技术栈与核心目录
- Python 3 + SQLite + 本地 Web 实验台（`src/app.py`、`src/web/index.html`）。
- `data/business/lending.db`：v1 冻结库（保留供 Phase B 基线对比与存量单测）；`data/business/lending_v2.db`：v2 24 个月仿真数仓（2025-01-01 至 2026-12-31，`as_of=2027-01-15`）。
- `data/platform/`：指标库、本体、OBDA 映射、知识手册、护栏与模型配置（`.env` 与 `model_provider.json` 严禁入库）。
- `tools/`：`generate_lending_data.py`、`generate_lending_data_v2.py`、`verify_v2_data_and_metrics.py` 等数据与校验工具。
- `docs/`：`data_dictionary_v2.md`、`business_glossary_v2.md` 等业务资产文档。

## 常用验证命令
- 本体与 SHACL 校验（v1 / v2）：`python3 src/validate_ontology.py`、`python3 src/validate_ontology_v2.py`
- v2 数据与 95 指标全量核验：`python3 tools/verify_v2_data_and_metrics.py`
- 单元测试（按模块快跑 / 全量回归）：`python3 -m unittest discover -s tests -p 'test_<模块>*.py' -v` / `python3 -m unittest discover -s tests -v`

## 高效协作约定（v2 提速规范）
- **先定契约 + 多工作树并行**：多模块需求由主控先定接口 JSON 与文件路径，再通过 `codex-worker --worktree` 并行派发互不冲突的后端模块。
- **按专长分工**：前端 HTML/CSS/SVG 页面、纯业务文档和小修补优先由主控直接完成；大块 Python 后端引擎、复杂算法、大规模测试与只读 Code Review 派发 Codex。
- **颗粒度与思考深度分级**：单次 Codex 任务聚焦 1–3 个文件；常规开发与审查默认 `--effort medium`，高复杂度算法或安全核心才开 `high`；任务书注明本机无 `node`（JS 语法检查用 `/System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Helpers/jsc` 或 Python）。
- **验收分级跑测**：开发期只跑当前模块单测；合并 `main` 前统一执行全量回归与只读审查。
