from html import escape
from html.parser import HTMLParser
from pathlib import Path
import json
import os
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "src" / "web"
JSC = Path("/System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Helpers/jsc")
ORCA = Path("/Applications/Orca.app/Contents/MacOS/Orca")
NODE = shutil.which("node") or (str(ORCA) if ORCA.is_file() else None)


class LabMarkup(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.elements = []
        self.inline_scripts = []
        self.in_inline_script = False
        self.feed(source)

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        self.elements.append((tag, attrs))
        if tag == "script":
            self.in_inline_script = "src" not in attrs

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_inline_script = False

    def handle_data(self, data):
        if self.in_inline_script:
            self.inline_scripts.append(data)

    def select(self, attribute):
        return [attrs for _, attrs in self.elements if attribute in attrs]


class V2WebLabTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = (WEB / "index.html").read_text(encoding="utf-8")
        cls.js = (WEB / "v2_governance.js").read_text(encoding="utf-8")
        cls.markup = LabMarkup(cls.html)
        cls.by_id = {attrs["id"]: attrs for attrs in cls.markup.select("id")}

    def test_four_tabs_and_query_default(self):
        tabs = self.markup.select("data-tab")
        self.assertEqual([tab["data-tab"] for tab in tabs], ["query", "eval", "metadata", "logs"])
        panels = [attrs for attrs in self.markup.select("role") if attrs["role"] == "tabpanel"]
        self.assertEqual([panel["id"] for panel in panels], [tab["aria-controls"] for tab in tabs])
        for index, (tab, panel) in enumerate(zip(tabs, panels)):
            self.assertEqual(tab["aria-selected"], "true" if index == 0 else "false")
            self.assertEqual("hidden" in panel, index != 0)
            self.assertEqual(panel["aria-labelledby"], tab["id"])
        self.assertNotIn("value", self.by_id["as-of"])
        self.assertIn("required", self.by_id["as-of"])
        self.assertIn("$('as-of').value = status.default_as_of", self.html)
        self.assertIn("/api/model-status", self.html)

    def test_eval_views_keep_development_details_and_limit_blind_metrics(self):
        views = self.markup.select("data-eval-view")
        self.assertEqual([(item["data-eval-view"], item["aria-controls"]) for item in views],
                         [("dev", "eval-content"), ("probes", "probe-content"), ("test", "blind-content")])
        for index, view in enumerate(views):
            self.assertEqual("hidden" in self.by_id[view["aria-controls"]], index != 0)
        self.assertIn(("select", self.by_id["eval-version-select"]), self.markup.elements)
        self.assertIn(("link", {"rel": "stylesheet", "href": "/trace_inspector.css"}), self.markup.elements)
        self.assertIn(("script", {"defer": None, "src": "/trace_inspector.js"}), self.markup.elements)

    def test_eval_overview_endpoint_isolates_and_merges_attribution_reports(self):
        with patch.object(sys, "path", [str(ROOT / "src"), *sys.path]):
            import app

        def overview():
            handler = app.Handler.__new__(app.Handler)
            handler.path = "/api/lab/eval-overview"
            handler.send_json = Mock()
            handler.do_GET()
            handler.send_json.assert_called_once()
            payload, *status = handler.send_json.call_args.args
            self.assertEqual(status, [])
            return payload

        with TemporaryDirectory() as directory:
            root = Path(directory)
            runs = root / "runs"
            runs.mkdir()

            def write(path, data):
                path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

            shutil.copyfile(app.EVAL_DIR / "dev_benchmark_seed.json", root / "dev_benchmark_seed.json")
            probe = {"id": "样例探针", "question": "登记问题", "intent": "探索意图",
                     "expected_findings": ["期望发现"], "must_not": ["限制"],
                     "evidence": [{"label": "参考取数", "sql": "SELECT 1", "rows": [[1]]}]}
            write(root / "dev_attribution_probes_v2.json", {"version": "定义版本", "as_of": "2027-01-15",
                                                         "probes": [probe]})
            first = {"status": "ok", "answer_text": "初次回答"}
            latest = {"status": "ok", "answer_text": "重跑回答", "rows": [[2]], "trace": []}
            other = {"status": "ok", "answer_text": "另一配置"}
            for name, flags, records in (("02", {"benchmark_version": "2.0"}, {"基线": latest, "全量": other}),
                                         ("01", {}, {"基线": first})):
                write(runs / f"attribution_probes_{name}.json", {"version": "报告版本", **flags,
                      "results": [{"id": probe["id"], "question": "报告问题", "runs": records}]})
            write(runs / "attribution_probes_03.json", {"blind_mode": True, "total": 1})
            write(runs / "v2_dev_sample.json", {"total": 1})
            write(runs / "test_sample.json", {"total": 1})

            with patch.object(app, "EVAL_DIR", root), patch.object(app, "EVAL_RUNS_DIR", runs):
                versions = overview()["versions"]
                self.assertNotIn("attribution_eval", versions["v1.0"])
                v2 = versions["v2.0"]
                self.assertEqual(list(v2["dev_eval"]["reports"]), ["v2_dev_sample"])
                self.assertEqual([item["round_id"] for item in v2["test_eval"]["runs"]], ["test_sample"])
                attribution = v2["attribution_eval"]
                self.assertEqual((attribution["version"], attribution["as_of"]), ("定义版本", "2027-01-15"))
                self.assertEqual(attribution["run_labels"], ["基线", "全量"])
                self.assertEqual(attribution["probes"], [{**probe, "runs": {"基线": latest, "全量": other}}])
                for path in runs.glob("attribution_probes_*.json"):
                    path.unlink()
                attribution = overview()["versions"]["v2.0"]["attribution_eval"]
                self.assertEqual(attribution["run_labels"], [])
                self.assertEqual(attribution["probes"], [{**probe, "runs": {}}])
                (root / "dev_attribution_probes_v2.json").unlink()
                self.assertEqual(overview()["versions"]["v2.0"]["attribution_eval"]["probes"], [])

    def run_node(self, source, *args):
        if NODE is None:
            self.skipTest("未安装 Node 或支持 Node 模式的 Orca")
        env = dict(os.environ)
        if NODE == str(ORCA):
            env["ELECTRON_RUN_AS_NODE"] = "1"
        result = subprocess.run([NODE, *args], input=source, cwd=ROOT, env=env,
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_node_syntax_for_all_frontend_scripts(self):
        for path in sorted(WEB.glob("*.js")):
            with self.subTest(script=path.name):
                self.run_node(None, "--check", str(path))
        for index, script in enumerate(self.markup.inline_scripts):
            with self.subTest(inline=index):
                self.run_node(script, "--check", "-")

    def test_trace_inspector_renders_rich_and_historical_records(self):
        self.run_node(r"""
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const vm = require('node:vm');
const sandbox = {window: {}};
vm.runInNewContext(readFileSync('src/web/trace_inspector.js', 'utf8'), sandbox);
const inspector = sandbox.window.traceInspector;

const unsafe = '<img src=x onerror="alert(1)"> & \'';
const escaped = '&lt;img src=x onerror=&quot;alert(1)&quot;&gt; &amp; &#39;';
const call = {
  call_id: unsafe, caller_layer: 'L5_agent_retry', model: '测试模型', status: 'success',
  latency_ms: 61, usage: {prompt_tokens: 120, completion_tokens: 15, total_tokens: 135},
  system_prompt: '系统内容 ' + unsafe, user_prompt: '提问内容 ' + unsafe,
  raw_response: '原始回复 ' + unsafe,
  injected_sections: [{source: 'L4_guardrails', label: '日期区间 ' + unsafe, char_count: 48}],
};
const step = (step_index, layer, label, value, extra = {}) => ({
  step_index, layer, summary: '步骤结论 ' + unsafe, stage_label: '阶段 ' + unsafe,
  matched: true, latency_ms: 3.5, llm_calls: [],
  layer_context: {title: '提供的依据 ' + unsafe, items: [{label, value}]}, ...extra,
});
const rich = {
  passed: false, status: 'blocked', route_layer: 'L5_agent_retry', answer_text: unsafe,
  generated_sql: '查询 ' + unsafe, failure_reason: '执行原因 ' + unsafe,
  security_violations: ['sensitive_column_access', unsafe], total_latency_ms: 93,
  llm_call_count: 1, total_tokens: 135,
  trace: [
    step(1, 'L5_agent_orchestrator', '路由顺序', ['L4', 'L1'], {step: 'agent_plan'}),
    step(2, 'L4_guardrails', '日期换算', '2026-01-01', {status: 'passed', layer_context: {
      items: [{label: '日期换算', value: '2026-01-01'}], injected_to_model: unsafe,
    }}),
    step(3, 'L1_metric_layer', '候选指标', {名称: unsafe}),
    step(4, 'L2_ontology_obda', '本体路径', ['授信 → 借款']),
    step(5, 'L3_hybrid_rag', '手册段落', unsafe),
    step(6, 'L0_bare_text2sql', '兜底', '执行报错', {status: 'error'}),
    step(7, 'L5_agent_retry', '反思结果', 0, {status: 'retry_success', llm_calls: [call]}),
  ],
};
const old = {
  passed: true, route_layer: 'L0_bare_text2sql', latency_sec: 1.25, generated_sql: '历史 SQL',
  trace: [{layer: 'L0_bare_text2sql', matched: true, reason: '历史步骤'}],
  citations: [{name: '历史引用'}], evidence_summary: {护栏状态: '历史证据'},
};
const question = {ground_truth_sql: '标准查询 ' + unsafe, expected_value: 0, expected_behavior: 'clarify',
  business_rationale: '业务依据 ' + unsafe};
const allRounds = [{key: 'archive', name: '历史轮', record: old},
  {key: 'latest', name: '新版 ' + unsafe, record: rich}, {key: 'missing', name: '空轮次'}];
const selections = [];
const html = inspector.renderRecordDetail({record: rich, question, allRounds, selectedRoundKey: 'latest',
  onSelectRound: key => selections.push(key)});
for (const label of ['本轮执行结论', '未通过', '最终 SQL', '失败原因', '访问敏感字段', '标准参考依据',
  '标准 SQL', '标准答案', '先澄清业务口径', '93 ms', '总 Token 135',
  'L5 执行编排', 'L4 护栏与口径校验', 'L1 指标语义层', 'L2 本体与表关系', 'L3 混合检索与手册',
  'L0 SQL 兜底', 'L5 反思重试', '放行', '重试成功', '已规划', '日期换算', '候选指标', '本体路径',
  '手册段落', '本步骤由本地规则/元数据直接判定，未调用大模型', '向后续大模型注入的信息',
  '输入 120 · 输出 15 · 总计 135 Token', '注入来源', '48 字符',
  '系统提示词', '用户提示词', '模型原始回复', '系统内容 ' + escaped, '提问内容 ' + escaped,
  '原始回复 ' + escaped, '业务依据 ' + escaped, '标准查询 ' + escaped]) {
  assert.ok(html.includes(label), label);
}
assert.ok(html.indexOf('步骤 2') < html.indexOf('步骤 3'));
assert.match(html, /data-ti-round="1" aria-pressed="true"/);
assert.match(html, /<dt>标准答案<\/dt><dd>0<\/dd>/);
assert.doesNotMatch(html, /<img|历史归档记录/);

const olderHtml = inspector.renderRecordDetail({record: {...old, trace: undefined}, question, version: 'v1.0'});
assert.match(olderHtml, /未记录逐步执行轨迹/);
assert.match(olderHtml, /未采集完整的模型提示词/);
assert.match(olderHtml, /历史 SQL/);
assert.match(olderHtml, /历史引用/);
assert.match(olderHtml, /历史证据/);

const clipboard = [];
const feedback = {};
let onClick, bindings = 0, focuses = 0;
const root = {
  innerHTML: html, dataset: {tiRoot: html.match(/data-ti-root="(\d+)"/)[1]},
  matches: () => true,
  addEventListener(type, handler) { assert.equal(type, 'click'); onClick = handler; bindings++; },
  querySelector: selector => selector === '[data-ti-feedback]' ? feedback : {focus: () => focuses++},
  ownerDocument: {defaultView: {navigator: {clipboard: {writeText: text => clipboard.push(text)}}}},
};
inspector.bind(root);
inspector.bind(root);
assert.equal(bindings, 1);
const roundClick = (index, pressed = false) => onClick({target: {
  closest: selector => selector === '[data-ti-round]' ?
    {dataset: {tiRound: String(index)}, getAttribute: () => String(pressed)} : null,
}});
const copyButton = {closest: () => ({querySelector: () => ({textContent: call.system_prompt})})};
const disclosures = [{open: false}, {open: true}];
const toggleDisclosures = action => onClick({target: {closest: selector => selector === '[data-ti-disclosures]' ?
  {dataset: {tiDisclosures: action}, closest: () => ({querySelectorAll: scope => {
    assert.equal(scope, '.ti-steps details');
    return disclosures;
  }})} : null}});

(async () => {
  await onClick({target: {closest: selector => selector === '[data-ti-copy]' ? copyButton : null}});
  assert.deepEqual(clipboard, [call.system_prompt]);
  assert.equal(copyButton.textContent, '已复制');
  assert.equal(feedback.textContent, '已复制到剪贴板。');
  const structuredCopy = {dataset: {tiCopy: '{"名称":"放款额"}'}};
  await onClick({target: {closest: selector => selector === '[data-ti-copy]' ? structuredCopy : null}});
  assert.equal(clipboard.at(-1), '{"名称":"放款额"}');
  await toggleDisclosures('open');
  assert.deepEqual(disclosures.map(item => item.open), [true, true]);
  await toggleDisclosures('close');
  assert.deepEqual(disclosures.map(item => item.open), [false, false]);
  await roundClick(0);
  assert.match(root.innerHTML, /data-ti-round="0" aria-pressed="true"/);
  assert.match(root.innerHTML, /历史步骤/);
  assert.match(root.innerHTML, /1,250 ms/);
  assert.match(root.innerHTML, /模型调用未记录/);
  assert.doesNotMatch(root.innerHTML, /系统提示词/);
  await roundClick(0, true);
  await roundClick(2);
  assert.match(root.innerHTML, /该轮报告中没有此题/);
  assert.match(root.innerHTML, /标准参考依据/);
  await roundClick(1);
  assert.match(root.innerHTML, /系统提示词/);
  assert.deepEqual(selections, ['archive', 'missing', 'latest']);
  assert.equal(focuses, 3);
})().catch(error => { console.error(error); process.exitCode = 1; });
""", "-")

    def test_trace_inspector_modes_reference_and_injected_context(self):
        self.run_node(r"""
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const vm = require('node:vm');
const sandbox = {window: {}};
vm.runInNewContext(readFileSync('src/web/trace_inspector.js', 'utf8'), sandbox);
const inspector = sandbox.window.traceInspector;
const question = {
  pitfall_tag: 'time_role', expected_behavior: 'hybrid_sql_doc',
  business_rationale: '以申请日归属月份', gold_values_all: {申请笔数: 489, 每人平均笔数: 2.224949},
  expected_value: '只供单字段评分', ground_truth_sql: 'SELECT 1',
};
const call = {
  model: '测试模型', caller_layer: 'L3_hybrid_rag', status: 'success', system_prompt: '完整系统内容',
  user_prompt: '查询示例', raw_response: '模型回复内容', usage: {prompt_tokens: 8, completion_tokens: 2, total_tokens: 10},
  injected_sections: [
    {source: 'global_context', name: '当期观测日', char_count: 19},
    {source: 'L3_hybrid_rag', label: '优先使用标签', name: '兼容名称不显示'},
    {source: 'L3_hybrid_rag', label: '', name: '空标签回退名称'},
  ],
};
const record = {status: 'ok', route_layer: 'L3_hybrid_rag', answer_text: '已执行查询',
  citations: [{title: '业务手册引用'}], trace: [
    {layer: 'global_context', layer_context: {injected_to_model: {as_of: '2027-01-15',
      relative_time: {expression: '上月', start_date: '2026-12-01'}}}},
    {layer: 'global_clock', as_of: '2027-01-16'},
    {layer: 'L1_metric_layer', matched_metric: {名称: '申请笔数'}},
    {layer: 'L2_ontology_obda', ontology_context: {relationship_paths: ['申请 → 客户']},
      layer_context: {items: [{label: '枚举规则', value: '归一化枚举'}]}},
    {layer: 'L3_hybrid_rag', retrieved_chunks: [
      {doc_id: 'M-01', title: '额度规则', source: '业务手册', score: 0.93, excerpt: '摘要 <查阅>'},
      {doc_id: 'M-02', title: '申请规则', score: 0.75, content: '片段正文'},
    ], llm_calls: [call]},
    {layer: 'L0_bare_text2sql', injected_context: '脱敏表结构\n仅允许读取公开字段'},
  ]};
const allRounds = [{key: 'a', name: '第一轮', record}, {key: 'b', name: '第二轮', record}];
const options = {question, record, allRounds, version: 'v2.0'};
const evalHtml = inspector.render({mode: 'eval', ...options});
const reference = evalHtml.match(/<section class="ti-card ti-reference">[\s\S]*?<\/section>/)[0];
assert.deepEqual([...reference.matchAll(/<dt>([^<]+)<\/dt>/g)].map(match => match[1]),
  ['考点', '期望行为', '业务口径说明', '标准答案', '申请笔数', '每人平均笔数']);
for (const label of ['时间字段选择', '同时给出数据结果与手册依据', '以申请日归属月份',
  '<dd>489</dd>', '<dd>2.224949</dd>', '<summary>标准 SQL</summary>']) assert.ok(reference.includes(label), label);
assert.doesNotMatch(reference, /只供单字段评分|hybrid_sql_doc|time_role/);
const legacy = inspector.renderRecordDetail({question: {...question, gold_values_all: {}, expected_value: 0}, record});
assert.match(legacy, /<dt>标准答案<\/dt><dd>0<\/dd>/);

const query = inspector.renderExecutionTrace(record);
for (const label of ['执行结果', '执行流水线', '业务引用', '全局运行上下文', '观测日', '2027-01-15',
  '2027-01-16', '相对时间换算', '2026-12-01', '匹配的指标', '本体上下文', '申请 → 客户',
  '归一化枚举', 'ti-chunk', '额度规则', '来源 业务手册 · M-01', '得分 0.93', '摘要 &lt;查阅&gt;',
  '复制 片段摘要', '复制 片段正文', '当期观测日', '优先使用标签', '空标签回退名称', '脱敏表结构']) {
  assert.ok(query.includes(label), label);
}
assert.doesNotMatch(query, /本轮执行结论|标准参考依据|切换评测轮次|兼容名称不显示|global_clock/);
const noContext = inspector.renderExecutionTrace(record, {showInjectedContext: false, showResult: false});
assert.match(noContext, /执行流水线/);
assert.match(noContext, /完整系统内容/);
assert.doesNotMatch(noContext, /执行结果|注入来源|当期观测日|2027-01-15|额度规则/);

const audit = inspector.renderLlmCalls([call]);
assert.match(audit, /模型调用明细/);
assert.match(audit, /输入 8 · 输出 2 · 总计 10 Token/);
assert.match(audit, /系统提示词[\s\S]*用户提示词[\s\S]*模型原始回复/);
assert.match(audit, /全局运行上下文 · 当期观测日 · 19 字符/);
assert.doesNotMatch(audit, /标准参考依据|执行流水线|业务引用|切换评测轮次/);
assert.match(inspector.render({mode: 'audit', record}), /模型回复内容/);
assert.doesNotMatch(inspector.renderLlmCalls([call], {showInjectedContext: false}), /注入来源/);
const referenceOnly = inspector.render({mode: 'query', ...options, showReference: true,
  showPipeline: false, showRounds: false, showResult: false, showCitations: false});
assert.match(referenceOnly, /标准参考依据/);
assert.doesNotMatch(referenceOnly, /执行结果|执行流水线|业务引用|切换评测轮次/);
assert.match(inspector.render({mode: 'query', record, showPipeline: false}), /业务引用/);
assert.match(inspector.render({mode: 'query', ...options, showRounds: true}), /切换评测轮次/);
""", "-")

    def run_inspector_rollout(self, test_script):
        self.run_node(r"""
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const vm = require('node:vm');
const inline = readFileSync('src/web/index.html', 'utf8').split('<script>')[1].split('</script>')[0];
const component = readFileSync('src/web/trace_inspector.js', 'utf8');

function element(props = {}) {
  return {value: '', innerHTML: '', dataset: {}, handlers: {}, attrs: {},
    addEventListener(type, handler) { this.handlers[type] = handler; },
    getAttribute(name) { return this.attrs[name]; },
    setAttribute(name, value) { this.attrs[name] = value; },
    querySelector: () => element(), querySelectorAll: () => [], matches: () => false,
    ...props};
}

function mount(respond) {
  const nodes = new Map();
  const get = id => {
    if (!nodes.has(id)) nodes.set(id, element());
    return nodes.get(id);
  };
  const document = element({getElementById: get});
  const sandbox = vm.createContext({window: {}, document, URLSearchParams,
    fetch: async (path, options) => ({ok: true, json: async () =>
      path === '/api/model-status' ? {default_as_of: '2027-01-15'} : respond(path, options)})});
  vm.runInContext(component, sandbox);
  const inspector = sandbox.window.traceInspector;
  const bound = [];
  const bind = inspector.bind;
  inspector.bind = container => { bound.push(container); bind(container); };
  vm.runInContext(inline, sandbox);
  return {get, inspector, bound, window: sandbox.window};
}
""" + test_script, "-")

    def test_query_single_and_compare_use_shared_inspector(self):
        self.run_inspector_rollout(r"""
const answered = {status: 'ok', answer_text: '已查到结果', value: 0, rows: [{金额: 0, 备注: null}],
  generated_sql: 'SELECT 0', citations: [{title: '制度引用'}], trace: [{
    layer: 'L1_metric_layer', layer_context: {injected_to_model: {口径: '实际金额'}},
    llm_calls: [{system_prompt: '完整提示词', raw_response: '完整回复'}],
  }]};
const clarified = {status: 'clarified', answer_text: '请选择统计粒度', clarification_options: ['按笔', '按户']};
const paths = [];
const ui = mount((path, options) => {
  paths.push([path, JSON.parse(options.body)]);
  return path === '/api/lab/compare' ? {left: answered, right: clarified} : answered;
});
const rendered = [];
const render = ui.inspector.renderExecutionTrace;
ui.inspector.renderExecutionTrace = record => { rendered.push(record); return render(record); };
const plugins = (name, checked) => () => [element({dataset: {plugin: name}, checked})];
ui.get('left-plugins').querySelectorAll = plugins('metric_layer', true);
ui.get('right-plugins').querySelectorAll = plugins('hybrid_rag', true);
ui.get('question').value = '示例问题';
ui.get('as-of').value = '2027-01-15';
const results = ui.get('query-results');
async function submit(mode) {
  ui.get('query-mode').value = mode;
  await ui.get('query-form').handlers.submit({preventDefault() {}});
  return results.innerHTML;
}

(async () => {
  let html = await submit('single');
  assert.deepEqual(rendered, [answered]);
  assert.deepEqual(ui.bound, [results]);
  assert.deepEqual(paths[0], ['/api/lab/query',
    {question: '示例问题', as_of: '2027-01-15', plugins: {hybrid_rag: true}}]);
  for (const label of ['单模式', '>L3</span>', '已查到结果', '原始数值', '<code>0</code>',
    '返回明细数据', '&quot;备注&quot;: null', '最终 SQL', 'SELECT 0', '业务引用', '制度引用',
    '执行流水线', '实际金额', '完整提示词', '完整回复', 'data-ti-copy',
    'data-ti-disclosures="open"', 'data-ti-disclosures="close"']) {
    assert.ok(html.includes(label), label);
  }
  html = await submit('compare');
  assert.deepEqual(rendered, [answered, answered, clarified]);
  assert.deepEqual(ui.bound, [results, results]);
  assert.deepEqual(paths[1], ['/api/lab/compare', {question: '示例问题', as_of: '2027-01-15',
    left_plugins: {metric_layer: true}, right_plugins: {hybrid_rag: true}}]);
  assert.equal((html.match(/data-ti-root=/g) ?? []).length, 2);
  assert.match(html, /A 左侧[\s\S]*>L1<\/span>[\s\S]*已查到结果[\s\S]*B 右侧[\s\S]*>L3<\/span>/);
  assert.match(html, /待确认的业务口径[\s\S]*请选择统计粒度[\s\S]*按笔[\s\S]*按户/);
  delete ui.window.traceInspector;
  html = await submit('single');
  assert.match(html, /已查到结果[\s\S]*执行显微镜暂不可用/);
  assert.deepEqual(ui.bound, [results, results]);
})().catch(error => { console.error(error); process.exitCode = 1; });
""")

    def test_audit_lazily_renders_and_binds_selected_log(self):
        self.run_inspector_rollout(r"""
const call = {call_id: 'audit-1', timestamp: '2027-01-15T00:00:00Z', caller_layer: 'L5_agent_retry',
  model: '测试模型', status: 'error', question: '示例问题', latency_ms: 23,
  usage: {prompt_tokens: 8, completion_tokens: 2, total_tokens: 10},
  injected_sections: [{source: 'L4_guardrails', name: '口径校验', char_count: 4}],
  system_prompt: '系统内容', user_prompt: '用户内容', raw_response: '原始回复', error: '示例错误'};
const other = {...call, call_id: 'audit-2', system_prompt: '另一条提示词', injected_sections: []};
const ui = mount(path => {
  assert.equal(path, '/api/lab/llm-logs?limit=100&layer=L5&status=error');
  return {logs: [call, other]};
});
const render = ui.inspector.renderLlmCalls;
const rendered = [];
ui.inspector.renderLlmCalls = (calls, options) => {
  assert.equal(calls.length, 1);
  assert.equal(options.showInjectedContext, true);
  rendered.push(calls[0]);
  return render(calls, options);
};
ui.get('log-layer').value = 'L5';
ui.get('log-status').value = 'error';
function rowControls(index) {
  const id = `log-detail-${index}`;
  const cell = element();
  const row = Object.assign(ui.get(id), {hidden: true, firstElementChild: cell});
  const button = element({attrs: {'aria-controls': id, 'aria-expanded': 'false'},
    dataset: {logIndex: String(index)}});
  return {row, cell, button, toggle: () => ui.get('log-rows').handlers.click({
    target: {closest: selector => selector === '.audit-expand' ? button : null},
  })};
}

(async () => {
  await ui.get('refresh-logs').handlers.click();
  const list = ui.get('log-rows').innerHTML;
  assert.match(list, /L5 反思重试/);
  assert.match(list, /id="log-detail-0" hidden><td colspan="8"><\/td>/);
  assert.doesNotMatch(list, /系统内容|用户内容|原始回复|示例错误|另一条提示词/);
  assert.deepEqual(rendered, []);
  assert.deepEqual(ui.bound, []);
  const first = rowControls(0);
  const second = rowControls(1);
  first.toggle();
  assert.equal(first.row.hidden, false);
  assert.equal(first.button.attrs['aria-expanded'], 'true');
  assert.equal(first.button.textContent, '收起');
  assert.equal(second.cell.innerHTML, '');
  assert.deepEqual(rendered, [call]);
  assert.deepEqual(ui.bound, [first.cell]);
  for (const label of ['2027-01-15T00:00:00Z', '测试模型', 'L5 反思重试', '执行失败', '23 ms',
    '输入 8 · 输出 2 · 总计 10 Token', 'audit-1', '注入来源', 'L4 护栏与口径校验 · 口径校验 · 4 字符',
    '系统内容', '用户内容', '原始回复', '示例错误']) {
    assert.ok(first.cell.innerHTML.includes(label), label);
  }
  assert.equal((first.cell.innerHTML.match(/data-ti-copy/g) ?? []).length, 4);
  assert.equal((first.cell.innerHTML.match(/<small>4 字符<\/small>/g) ?? []).length, 4);
  first.toggle();
  assert.equal(first.row.hidden, true);
  assert.equal(first.button.attrs['aria-expanded'], 'false');
  first.toggle();
  assert.deepEqual(rendered, [call]);
  assert.deepEqual(ui.bound, [first.cell]);
  second.toggle();
  assert.deepEqual(rendered, [call, other]);
  assert.deepEqual(ui.bound, [first.cell, second.cell]);
  assert.match(second.cell.innerHTML, /另一条提示词/);
  assert.match(second.cell.innerHTML, /未记录注入来源/);
})().catch(error => { console.error(error); process.exitCode = 1; });
""")

    def test_evaluation_versions_switch_and_only_render_blind_aggregates(self):
        self.run_node(r"""
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const vm = require('node:vm');
const json = path => JSON.parse(readFileSync(path, 'utf8'));
const js = readFileSync('src/web/index.html', 'utf8').split('<script>')[1].split('</script>')[0];
const inspectorJs = readFileSync('src/web/trace_inspector.js', 'utf8');

function element(props = {}) {
  return {value: '', hidden: false, innerHTML: '', handlers: {}, attrs: {},
    addEventListener(type, handler) { this.handlers[type] = handler; },
    getAttribute(name) { return this.attrs[name]; },
    setAttribute(name, value) { this.attrs[name] = value; },
    matches: () => false, querySelectorAll: () => [],
    ...props,
  };
}

async function mount(payload) {
  const nodes = new Map();
  const get = id => {
    if (!nodes.has(id)) nodes.set(id, element());
    return nodes.get(id);
  };
  const buttons = Object.entries({dev: 'eval-content', probes: 'probe-content', test: 'blind-content'})
    .map(([view, id]) => element({dataset: {evalView: view}, attrs: {'aria-controls': id}}));
  const tabs = element({querySelectorAll: () => buttons});
  get('panel-eval').querySelector = () => tabs;
  const document = element({getElementById: get, querySelector: () => element()});
  const sandbox = {window: {}, document, fetch: async path =>
    ({ok: true, json: async () => path === '/api/lab/eval-overview' ? payload : {}})};
  vm.createContext(sandbox);
  vm.runInContext(inspectorJs, sandbox);
  const inspector = sandbox.window.traceInspector;
  const bound = [];
  const bind = inspector.bind;
  inspector.bind = container => { bound.push(container); bind(container); };
  vm.runInContext(js, sandbox);
  await document.handlers.DOMContentLoaded();
  return {
    get, tabs, bound, buttons,
    select(version) {
      get('eval-version-select').value = version;
      get('eval-version-select').handlers.change();
    },
    show(view) { tabs.handlers.click({target: {closest: () => buttons.find(button => button.dataset.evalView === view)}}); },
    expandFirst() {
      const container = element({matches: () => false, querySelectorAll: () => []});
      Object.assign(get('eval-detail-0'), {hidden: true, firstElementChild: container});
      const button = element();
      get('question-rows').handlers.click({target: {closest: () =>
        ({dataset: {question: '0'}, querySelector: () => button})}});
      assert.equal(button.attrs['aria-expanded'], 'true');
      return container.innerHTML;
    },
  };
}

const rounds = json('eval/eval_history.json').rounds;
const benchmark = json('eval/dev_benchmark_seed.json');
const reports = Object.fromEntries(Object.entries({
  round0: 'baseline_text2sql_report', l0: 'baseline_text2sql_report_v2', l1: 'phase1_metric_layer_report',
  l2: 'phase2_l1_l2_report', l3: 'phase3_l1_l2_l3_report', l4: 'phase4_full_report',
}).map(([key, file]) => [key, json(`eval/runs/${file}.json`)]));
const archive = {rounds, benchmark, reports};
const privateText = '盲题原文与标准答案私有标记';
const runs = [
  {summary: {overall_accuracy: .6, by_category: {C1_standard_metric: {accuracy: .5}, [privateText]: .1},
    coverage: .7, over_clarification_rate: .2, error_attribution: {metric: 2},
    tokens: {total_tokens: 100, generated_sql: privateText}, latency_ms: {mean: 90}},
    records: [{question: privateText, ground_truth_sql: privateText}]},
  {accuracy: .8, category_scores: {C1_standard_metric: .75}, coverage_rate: .9, over_clarification_rate: .1,
    error_distribution: {security: {count: 3}, [privateText]: 4}, total_tokens: 120, avg_latency_ms: 110,
    question: privateText, generated_sql: privateText},
];
const probe = {
  id: '归因样例', question: '<探索业务问题>', intent: '交叉下钻',
  expected_findings: ['确认变化'], must_not: ['无证据推测'],
  evidence: [{label: '漏斗证据', sql: 'SELECT 7 AS 参考结果', rows: [[7]]}],
  runs: {
    'L0 裸跑': {answer_text: '基线回答', route_layer: 'L0_bare_text2sql'},
    '全量（L0+L1–L5）': {answer_text: '完整回答', route_layer: 'L5_attribution',
      total_latency_ms: 125, llm_call_count: 1, total_tokens: 30, citations: ['证据引用'],
      trace: [{layer: 'L5_attribution', step_goal: '核对交叉维度', generated_sql: 'SELECT 9 AS 探索结果',
        rows: [{探索结果: 9}], rows_summary: '已找到符合条件的记录',
        llm_calls: [{system_prompt: '系统提示内容', user_prompt: '用户提示内容',
          injected_sections: [{source: 'global_context', label: '观测日'}]}]}]},
  },
};
const versioned = {
  'v1.0': {has_test_eval: false, dev_eval: archive},
  'v2.0': {has_test_eval: true, dev_eval: {
    rounds: [{round_id: 'v2 首版', report_file: 'reports/dev_first.json'}],
    benchmark: {questions: [{id: 'DEV-1'}]},
    reports: {dev_first: {overall_accuracy: 1, records: [{id: 'DEV-1', question: '开发集示例',
      answer_text: '本轮作答', passed: true, trace: [{layer: 'L4_guardrails', llm_calls: []}]}]}},
    questions: [{id: 'DEV-1', category: 'C1_standard_metric', expected_value: 15,
      gold_values_all: {申请数: 15, 通过数: 12}}],
  }, test_eval: {runs, blind_mode: true, note: privateText},
    attribution_eval: {probes: [probe], probe_label: '动态样例', run_labels: Object.keys(probe.runs)}},
};

(async () => {
  let ui = await mount({dev_eval: archive, test_eval: {runs}});
  assert.equal(ui.get('eval-version-select').value, 'v1.0');
  assert.equal(ui.get('eval-version-select').disabled, false);
  assert.equal(ui.tabs.hidden, true);
  assert.equal(ui.get('blind-content').hidden, true);
  assert.doesNotMatch(ui.get('blind-content').innerHTML, /多轮稳定性/);
  assert.equal(ui.get('question-count').textContent, '展示 46 / 46 题');
  assert.equal((ui.get('eval-content').innerHTML.match(/class="accuracy"/g) ?? []).length, 6);
  assert.match(ui.get('eval-content').innerHTML, /7 大题型/);
  assert.equal((ui.expandFirst().match(/data-ti-round=/g) ?? []).length, 6);
  ui.select('v2.0');
  assert.equal(ui.tabs.hidden, false);
  assert.match(ui.get('eval-content').innerHTML, /等待接入 Claude 制定的 v2.0 开发集/);
  assert.doesNotMatch(ui.get('eval-content').innerHTML, /逐题对比/);
  ui.show('probes');
  assert.match(ui.get('probe-content').innerHTML, /暂无归因探针跑测记录/);

  ui = await mount({versions: versioned});
  assert.equal(ui.get('eval-version-select').value, 'v1.0');
  ui = await mount({versions: versioned, default_version: 'v2.0'});
  assert.equal(ui.get('eval-version-select').value, 'v2.0');
  assert.equal(ui.buttons[0].textContent, '开发集评测（1 题）');
  assert.equal(ui.buttons[1].textContent, '归因探针评测（动态样例）');
  assert.equal(ui.get('question-count').textContent, '展示 1 / 1 题');
  assert.match(ui.get('eval-content').innerHTML, /v2 首版/);
  assert.match(ui.get('eval-content').innerHTML, /100.0%/);
  assert.match(ui.get('question-rows').innerHTML, /DEV-1/);
  assert.match(ui.get('question-rows').innerHTML, /开发集示例/);
  const detail = ui.expandFirst();
  assert.match(detail, /本轮作答/);
  assert.match(detail, /<dt>标准答案<\/dt>[\s\S]*<dt>通过数<\/dt><dd>12<\/dd>/);
  ui.show('probes');
  const probeContent = ui.get('probe-content');
  assert.match(probeContent.innerHTML, /<h3>归因探针评测（动态样例）<\/h3>/);
  assert.equal(probeContent.hidden, false);
  assert.equal(ui.get('eval-content').hidden, true);
  assert.equal(ui.get('blind-content').hidden, true);
  assert.equal(ui.get('benchmark-badge').textContent, '归因探针 · 1 题');
  for (const text of ['归因样例 · &lt;探索业务问题&gt;', '交叉下钻', '期望发现要点', '确认变化', '禁踩红线',
    '无证据推测', '<details><summary>标准取数证据 SQL', 'SELECT 7 AS 参考结果', 'L0 裸跑',
    '全量（L0+L1–L5）', '基线回答']) assert.ok(probeContent.innerHTML.includes(text), text);
  assert.doesNotMatch(probeContent.innerHTML, /完整回答/);
  assert.equal(ui.bound.at(-1), probeContent);

  const choices = [0, 1].map(index => element({dataset: {probeConfig: String(index), probeIndex: '0'},
    attrs: {'aria-pressed': String(index === 0), 'aria-controls': 'probe-run-0'},
    closest: () => ({querySelectorAll: () => choices})}));
  const choose = index => probeContent.handlers.click({target: {closest: () => choices[index]}});
  const result = ui.get('probe-run-0');
  const traceRoot = element({dataset: {tiRoot: '100'}});
  result.querySelectorAll = selector => selector === '[data-ti-root]' && result.innerHTML.includes('data-ti-root') ?
    [traceRoot] : [];
  choose(1);
  assert.equal(ui.bound.at(-1), result);
  assert.equal(choices[1].attrs['aria-pressed'], 'true');
  assert.equal(choices[0].attrs['aria-pressed'], 'false');
  for (const text of ['完整回答', 'L5 多步归因探索', '耗时 125 毫秒', '模型调用 1 次', '总 Token 30', '证据引用',
    '探索目标', '核对交叉维度', 'SELECT 9 AS 探索结果', '本步结果摘要（1 行）', '已找到符合条件的记录',
    '系统提示内容', '用户提示内容', '注入来源']) assert.ok(result.innerHTML.includes(text), text);
  assert.match(result.innerHTML, /ti-layer-l5/);
  assert.doesNotMatch(result.innerHTML, /<h4>执行结果<\/h4>/);
  const stepDetails = {open: false};
  const expand = element({dataset: {tiDisclosures: 'open'},
    closest: () => ({querySelectorAll: () => [stepDetails]})});
  await traceRoot.handlers.click({target: {closest: selector => selector === '[data-ti-disclosures]' ? expand : null}});
  assert.equal(stepDetails.open, true);
  choose(0);
  assert.match(result.innerHTML, /基线回答/);
  assert.doesNotMatch(result.innerHTML, /完整回答/);
  assert.equal(choices[0].attrs['aria-pressed'], 'true');
  ui.show('test');
  assert.equal(probeContent.hidden, true);
  assert.equal(ui.get('eval-content').hidden, true);
  assert.equal(ui.get('blind-content').hidden, false);
  assert.equal(ui.get('benchmark-badge').textContent, '盲测 · 2 轮');
  const blind = ui.get('blind-content').innerHTML;
  for (const text of ['多轮稳定性', '分类得分', '覆盖率', '过度澄清率', '错误归因分布',
    '70.0%', '60.0%', '80.0%', '50.0%', 'metric 2', 'security 3', '110']) assert.ok(blind.includes(text), text);
  assert.doesNotMatch(blind, new RegExp(privateText));
  ui.show('dev');
  assert.equal(ui.get('eval-content').hidden, false);
  ui.show('probes');
  ui.select('v1.0');
  assert.equal(ui.tabs.hidden, true);
  assert.equal(ui.get('blind-content').hidden, true);
  assert.equal(probeContent.hidden, true);
  assert.equal(ui.get('eval-content').hidden, false);
  assert.equal(ui.get('benchmark-badge').textContent, '开发集 · 46 题');
})().catch(error => { console.error(error); process.exitCode = 1; });
""", "-")

    def test_v2_metadata_and_ontology_actions(self):
        items = self.markup.select("data-metadata")
        self.assertEqual([item["data-metadata"] for item in items],
                         ["physical", "metrics", "dimensions", "ontology", "knowledge", "guardrails"])
        self.assertEqual([item["data-metadata"] for item in items if item.get("aria-current") == "true"], ["metrics"])
        for removed in ("panel-assets", "tab-assets", "renderAssets", "data-metadata-version",
                        "/api/lab/assets", "/api/lab/metadata", "encodedArchive"):
            self.assertNotIn(removed, self.html + self.js)
        for key in ("v2_knowledge", "v2_guardrails", "/discover", "/validate", "/rules/preview",
                    "/classes/", "fields: {[column]", "/relations", "/rules", "'X-Lab-Request': '1'",
                    "expected_revision: revision", "turtle", "obda_json", "shacl_turtle",
                    "shacl_turtle_snippet", "sample_violations"):
            self.assertIn(key, self.js)
        for key in ("clarification_policy", "default_metric_aliases", "relative_time_anchor", "冲突口径组"):
            self.assertIn(key, self.js)
        for action in ("edit-class", "edit-field", "create-relation", "edit-relation", "delete-relation",
                       "create-rule", "toggle-rule", "edit-rule", "delete-rule", "preview-rule"):
            self.assertIn(f'="{action}"', self.js)

    @unittest.skipUnless(JSC.is_file(), "JavaScriptCore CLI unavailable")
    def test_guardrails_view_renders_three_business_cards(self):
        with patch.object(sys, "path", [str(ROOT / "src"), *sys.path]):
            from plugins.guardrails import load_guardrail_rules
            from project_paths import DEFAULT_AS_OF

        config = load_guardrail_rules()
        config = {key: value for key, value in config.items() if key not in ("catalog", "mappings")}
        data = json.dumps({"v2_guardrails": config, "default_as_of": DEFAULT_AS_OF})
        result = subprocess.run([str(JSC), "-e", f"const metadata = {data};\n" + """
const metricCatalog = JSON.parse(read('data/platform/metrics/metric_catalog_v2.json'));
const mappings = JSON.parse(read('data/platform/ontology/obda_mappings_v2.json'));
const root = {hidden: true, addEventListener() {}};
const dialog = {addEventListener() {}};
globalThis.document = {getElementById: id => id === 'v2-governance' ? root : dialog};
globalThis.window = {};
globalThis.fetch = async () => ({
  ok: true,
  json: async () => ({
    ...metadata, metric_catalog: metricCatalog,
    business_period: metricCatalog.business_period, ontology_graph: {domains: mappings.domains}
  })
});
load('src/web/v2_governance.js');
window.v2Governance.open('guardrails').then(() => print(root.innerHTML));
"""], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        html = result.stdout
        catalog = json.loads((ROOT / config["clarification_policy"]["conflict_group_source"]).read_text(encoding="utf-8"))
        card_ids = [attrs["aria-labelledby"] for tag, attrs in LabMarkup(html).elements if tag == "section"
                    and "gov-guardrail-card" in attrs.get("class", "").split()]
        self.assertEqual(card_ids, ["gov-guardrail-hard", "gov-guardrail-routing", "gov-guardrail-clarification"])
        self.assertIn(config["architecture_summary"], html)
        hard, routing, clarification = [html.split(f'aria-labelledby="{card_id}">', 1)[1].split("</section>", 1)[0]
                                        for card_id in card_ids]
        with self.subTest(card="零 Token 硬底线"):
            for label in ("零 Token 硬底线", "历史别名", "只读 SQL 防火墙红线", "SQLite 只读连接和授权器",
                          "UPDATE", "DELETE", "DROP", "INSERT",
                          *config["sensitive_columns"], *config["sensitive_column_aliases"]):
                self.assertIn(label, hard)

        with self.subTest(card="语义意图路由判定准则"):
            main, fallback = routing.split("<details ", 1)
            for label in ("语义意图路由判定准则", "规则名称", "生效方式", "拦截什么", "明确放行什么", "拒答话术"):
                self.assertIn(label, main)
            self.assertEqual(main.count("<tr>"), 1 + len(config["security_rules"]))
            for rule in config["security_rules"]:
                for key in ("name", "execution_mode", "hard_boundary_summary", "block_scope", "allow_scope"):
                    self.assertIn(escape(rule[key]), main)
                for key in ("patterns", "external_domain_patterns", "relative_period_patterns",
                            "planned_patterns", "actual_patterns"):
                    for pattern in rule.get(key, []):
                        self.assertNotIn(escape(pattern), main)
                        self.assertIn(escape(pattern), fallback)
                for pattern in rule.get("hard_patterns", []):
                    self.assertNotIn(escape(pattern), fallback)
            self.assertIn("模拟借贷数据的统计周期为 2025-01 至 2026-12", main)
            self.assertNotIn("{domains}", main)
            self.assertEqual([attrs for tag, attrs in LabMarkup(routing).elements if tag == "details"],
                             [{"class": "gov-guardrail-fallback"}])
            self.assertIn("<summary>查看离线降级兜底配置（仅无模型或接口异常时生效，正常在线不走正则）</summary>",
                          fallback)

        with self.subTest(card="元数据驱动澄清策略"):
            for label in ("元数据驱动澄清策略", f"冲突口径组（{len(catalog['conflict_groups'])}）",
                          *catalog["conflict_groups"].values(),
                          "默认口径直出清单", "平均授信额度", "授信件均",
                          "时间角色澄清来源", "obda_mappings_v2.json", "as_of",
                          DEFAULT_AS_OF):
                self.assertIn(escape(label), clarification)
            for metric in catalog["metrics"]:
                if metric["conflict_group"]:
                    self.assertIn(escape(f"{metric['name']} · {metric['department_owner']}"), clarification)

    @unittest.skipUnless(JSC.is_file(), "JavaScriptCore CLI unavailable")
    def test_javascriptcore_syntax(self):
        self.assertEqual(len(self.markup.inline_scripts), 1)
        source = (
            'new Function(read("src/web/v2_governance.js"));\n'
            'new Function(read("src/web/trace_inspector.js"));\n'
            'const html = read("src/web/index.html");\n'
            'new Function(html.split("<script>")[1].split("</script>")[0]);\n'
            'print("JS_OK");'
        )
        result = subprocess.run([str(JSC), "-e", source], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("JS_OK", result.stdout)


if __name__ == "__main__":
    unittest.main()
