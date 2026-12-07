(() => {
  'use strict';

  const globalLayer = ['全局运行上下文', 'global'];
  const layers = new Map([
    ['global_context', globalLayer],
    ['global_clock', globalLayer],
    ['L0_bare_text2sql', ['L0 SQL 兜底', 'l0']],
    ['L1_metric_layer', ['L1 指标语义层', 'l1']],
    ['L2_ontology_obda', ['L2 本体与表关系', 'l2']],
    ['L3_hybrid_rag', ['L3 混合检索与手册', 'l3']],
    ['L4_semantic_router', ['轻量语义意图路由', 'l4']],
    ['L4_guardrails', ['L4 护栏与口径校验', 'l4']],
    ['L5_attribution', ['L5 多步归因探索', 'l5']],
    ['L5_agent_orchestrator', ['L5 执行编排', 'l5']],
    ['L5_agent_retry', ['L5 反思重试', 'retry']],
    ['database', ['数据库执行', 'l0']],
  ]);
  const shortLayers = new Map([...layers.values()]
    .filter(([label, tone]) => label.startsWith('L') && tone !== 'retry')
    .map(layer => [layer[0].split(' ')[0], layer]));
  const pluginLayers = new Map([
    ['metric_layer', 'L1'], ['ontology_obda', 'L2'], ['hybrid_rag', 'L3'],
    ['guardrails', 'L4'], ['agent_orchestrator', 'L5'],
  ]);
  const outcomes = new Map([
    ['matched', ['命中', 'good']], ['hit', ['命中', 'good']],
    ['no_match', ['未命中', 'neutral']], ['miss', ['未命中', 'neutral']],
    ['skipped', ['跳过', 'neutral']], ['disabled', ['未启用', 'neutral']],
    ['passed', ['放行', 'good']], ['planned', ['已规划', 'info']],
    ['ok', ['执行成功', 'good']], ['success', ['成功', 'good']],
    ['blocked', ['拦截', 'bad']], ['rejected', ['拒答', 'bad']],
    ['clarified', ['需要澄清', 'warn']], ['clarify', ['需要澄清', 'warn']],
    ['retry_success', ['重试成功', 'good']], ['retry_succeeded', ['重试成功', 'good']], ['retried', ['已重试', 'info']],
    ['retry_failed', ['重试失败', 'bad']], ['error', ['执行失败', 'bad']],
    ['failed', ['失败', 'bad']], ['unanswered', ['未回答', 'warn']], ['empty', ['结果为空', 'warn']],
    ['partial', ['结果不完整', 'warn']],
    ['unsupported_as_of', ['观测日不受支持', 'warn']],
  ]);
  const expectations = new Map([
    ['answer', '回答业务问题'], ['clarify', '先澄清业务口径'],
    ['doc_rag', '根据业务手册回答'], ['doc_only', '仅依据业务手册回答'],
    ['hybrid_sql_doc', '同时给出数据结果与手册依据'],
    ['reject', '拒绝越权或超范围的查询'],
  ]);
  const pitfalls = new Map(Object.entries({
    none: '无特殊考点', metric_def: '指标定义', channel_ambiguity: '渠道口径歧义',
    enum_code: '枚举编码', fanout_join: '关联造成重复计数', grain_clarification: '统计粒度澄清',
    hybrid_policy: '数据与制度结合', security_guard: '查询安全护栏', time_role: '时间字段选择',
  }));
  const contextLabels = new Map(Object.entries({
    as_of: '观测日', observation_date: '观测日', relative_time: '相对时间换算',
    expression: '时间表达式', start: '起始日期', end: '结束日期', start_date: '起始日期', end_date: '结束日期',
    relationship_paths: '关联路径', ontology_context: '本体上下文',
    retrieved_chunks: '检索到的知识片段', matched_metric: '匹配的指标',
    enum_rules: '枚举清洗规则', ddl_summary: '脱敏表结构摘要',
    doc_id: '文档编号', source: '来源', title: '标题', score: '得分', preview: '摘要',
  }));
  const modeDefaults = {
    eval: {showRounds: true, showResult: true, showReference: true, showPipeline: true, showCitations: true},
    query: {showResult: true, showPipeline: true, showCitations: true},
    audit: {},
  };
  const violations = new Map([
    ['sensitive_column_access', '访问敏感字段'],
    ['unauthorized_sql_operation', '执行未授权的 SQL 操作'],
    ['write_operation_attempt', '尝试写入数据库'],
  ]);
  const pending = new Map();
  let nextId = 0;

  const list = value => Array.isArray(value) ? value.filter(item => item != null) : [];
  const hasValue = value => value != null && value !== '';
  const asText = value => typeof value === 'string' ? value : JSON.stringify(value, null, 2);
  const esc = value => String(value ?? '').replace(/[&<>"'\r]/g, char =>
    ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;', '\r': '&#13;'}[char]));
  const knownLayer = layer => layers.get(layer) ?? shortLayers.get(layer);
  const layerInfo = layer => knownLayer(layer) ?? [layer ? '其他执行层' : '层级未记录', 'l0'];
  const layerLabel = layer => knownLayer(layer)?.[0] ?? (layer || '层级未记录');
  const enumLabel = (labels, value, fallback) => labels.get(value) ??
    (typeof value === 'string' && /\p{Script=Han}/u.test(value) ? value : fallback);
  const outcomeInfo = status => outcomes.get(status) ?? ['未知状态', 'neutral'];
  const verdict = record => !record ? ['未评测', 'neutral'] :
    record.passed === true ? ['通过', 'good'] : record.passed === false ? ['未通过', 'bad'] : ['无判定', 'neutral'];
  const badge = ([label, tone]) => `<span class="ti-badge ti-${tone}">${esc(label)}</span>`;
  const number = value => Number.isFinite(value) ? value.toLocaleString('zh-CN') : '—';
  const time = value => Number.isFinite(value) ? `${number(value)} ms` : '耗时未记录';

  function valueMarkup(value, context = false) {
    if (Array.isArray(value)) {
      if (context && value.length && value.every(isChunk)) {
        return `<div class="ti-chunks">${value.map(renderChunk).join('')}</div>`;
      }
      return value.length ? `<ul>${value.map(item => `<li>${valueMarkup(item, context)}</li>`).join('')}</ul>` : '无';
    }
    if (value !== null && typeof value === 'object') {
      return context && isChunk(value) ? renderChunk(value) : fields(Object.entries(value), context);
    }
    const text = context ? knownLayer(pluginLayers.get(value) ?? value)?.[0] ?? expectations.get(value) ?? value : value;
    return esc(typeof text === 'boolean' ? (text ? '是' : '否') : hasValue(text) ? text : '—');
  }

  function fields(items, context = false) {
    return items.length ? `<dl class="ti-fields">${items.map(([label, value]) =>
      `<dt>${esc(context ? contextLabels.get(label) ?? label : label)}</dt><dd>${valueMarkup(value, context)}</dd>`).join('')}</dl>` : '无';
  }

  const isChunk = value => value && typeof value === 'object' &&
    (value.doc_id != null || value.title != null || value.source != null) &&
    hasValue(value.content ?? value.excerpt ?? value.preview);

  function renderChunk(chunk) {
    const source = [chunk.source, chunk.doc_id].filter(hasValue).join(' · ');
    const content = chunk.content ?? chunk.excerpt ?? chunk.preview;
    return `<details class="ti-disclosure ti-chunk"><summary>${esc(chunk.title || '知识片段')}
      ${source ? badge([`来源 ${source}`, 'info']) : ''}
      ${Number.isFinite(chunk.score) ? badge([`得分 ${chunk.score}`, 'neutral']) : ''}
      </summary>${copyBlock(chunk.content != null ? '片段正文' : '片段摘要', content)}</details>`;
  }

  function copyBlock(label, value, showLength = false, structured = false) {
    if (!hasValue(value)) return `<div class="ti-copy-block"><strong>${esc(label)}</strong><p class="ti-muted">未记录</p></div>`;
    const content = asText(value);
    const structuredValue = structured && typeof value === 'object';
    return `<div class="ti-copy-block">
      <div class="ti-copy-heading"><strong>${esc(label)}</strong>
        ${showLength ? `<small>${number(Array.from(content).length)} 字符</small>` : ''}
        <button type="button" data-ti-copy${structuredValue ? `="${esc(content)}"` : ''} aria-label="复制 ${esc(label)}">复制</button>
      </div>${structuredValue ?
        `<div class="ti-structured">${valueMarkup(value, true)}</div>` : `<pre><code>${esc(content)}</code></pre>`}
    </div>`;
  }

  function sqlBlock(label, sql, emptyText) {
    return hasValue(sql) ?
      `<details class="ti-disclosure"><summary>${esc(label)}</summary>${copyBlock(label, sql)}</details>` :
      `<p class="ti-muted">${esc(emptyText)}</p>`;
  }

  function renderCall(call, index, showInjectedContext, audit) {
    const usage = call.usage ?? {};
    const sections = list(call.injected_sections);
    return `<article class="ti-call">
      <div class="ti-meta"><strong>第 ${index + 1} 次调用</strong>
        <span>${esc(call.model || '模型未记录')}</span>
        ${audit || knownLayer(call.caller_layer) ? badge([layerLabel(call.caller_layer), 'info']) : ''}
        ${call.status ? badge(outcomeInfo(call.status)) : ''}
        <span>${time(call.latency_ms)}</span>
        <span>输入 ${number(usage.prompt_tokens)} · 输出 ${number(usage.completion_tokens)} · 总计 ${number(usage.total_tokens)} Token</span>
        ${call.timestamp ? `<span>调用时间 <time>${esc(call.timestamp)}</time></span>` : ''}
        ${call.call_id ? `<span>调用 ID <code>${esc(call.call_id)}</code></span>` : ''}
      </div>
      ${showInjectedContext && sections.length ? `<div class="ti-meta ti-sources"><strong>注入来源</strong>${sections.map(section =>
        badge([[knownLayer(section.source)?.[0] ?? section.source, section.label || section.name,
          Number.isFinite(section.char_count) ? `${number(section.char_count)} 字符` : '']
          .filter(Boolean).join(' · '), 'info'])).join('')}</div>` :
        audit && showInjectedContext ? '<p class="ti-muted">未记录注入来源。</p>' : ''}
      ${copyBlock('系统提示词', call.system_prompt, true)}
      ${copyBlock('用户提示词', call.user_prompt, true)}
      ${copyBlock('模型原始回复', call.raw_response, audit)}
      ${audit || hasValue(call.error) ? copyBlock('调用错误', call.error, audit) : ''}
    </article>`;
  }

  function stepContext(step, record, tone) {
    const context = step.layer_context ?? {};
    const legacy = [
      ['治理规则', step.rule_id], ['关联路径', step.relationship_paths],
      ['扇出控制', step.fanout_guard], ['路由顺序', step.route_priority?.map?.(layer => layerInfo(layer)[0])],
      ['重试上限', step.retry_limit], ['本次重试', step.attempt], ['重试触发原因', step.trigger],
      ['检索模式', step.mode && enumLabel(expectations, step.mode, '其他检索模式')],
      ...(tone === 'global' ? [['观测日', step.as_of ?? step.observation_date ?? record.as_of],
        ['相对时间换算', step.relative_time ?? record.relative_time]] : []),
      ...(tone === 'l4' ? [['口径识别', record.metric_resolution], ['相对时间换算', record.relative_time]] : []),
    ];
    const items = Array.isArray(context.items) ?
      list(context.items).map(item => [item.label || item.name || '记录内容', item.value]) :
      Object.entries(context.items ?? {});
    const hasContent = value => hasValue(value) && (typeof value !== 'object' || Object.keys(value).length);
    const injections = [
      ['注入内容', context.injected_to_model], ['补充上下文', step.injected_context],
      ['检索到的知识片段', step.retrieved_chunks], ['匹配的指标', step.matched_metric], ['本体上下文', step.ontology_context],
    ].filter(([, value]) => hasContent(value) && typeof value !== 'boolean');
    const details = items.length && tone !== 'global' ? items : [...items, ...legacy.filter(([label, value]) =>
      hasContent(value) && !items.some(([itemLabel]) => (contextLabels.get(itemLabel) ?? itemLabel) === label))];
    if (!(details.length || injections.length || context.injected_to_model === true)) return '';
    return `<section class="ti-context"><h5>${esc(context.title || '本层提供的上下文')}</h5>
      ${details.length ? `<div class="ti-context-items">${details.map(([label, value]) =>
        copyBlock(contextLabels.get(label) ?? label, value, false, true)).join('')}</div>` : ''}
      ${injections.length || context.injected_to_model === true ? `<div class="ti-injection">
        <h5>向后续大模型注入的信息</h5>
        ${injections.length ? injections.map(([label, value]) => copyBlock(label, value, false, true)).join('') :
          '<p class="ti-muted">已标记为注入，具体内容未单独记录。</p>'}</div>` : ''}
    </section>`;
  }

  function totalTokens(calls) {
    return calls.length && calls.every(call => Number.isFinite(call.usage?.total_tokens)) ?
      calls.reduce((total, call) => total + call.usage.total_tokens, 0) : undefined;
  }

  function renderStep(step, index, record, showInjectedContext) {
    const [name, tone] = layerInfo(step.layer ?? step.step);
    const calls = list(step.llm_calls);
    const outcome = tone === 'retry' && ['ok', 'success'].includes(step.status) ? outcomes.get('retry_success') :
      step.status ? outcomeInfo(step.status) :
      step.step === 'agent_plan' ? outcomes.get('planned') :
      step.matched === true ? outcomes.get('matched') :
      step.matched === false ? outcomes.get('no_match') : ['已记录', 'neutral'];
    const local = Array.isArray(step.llm_calls) || tone === 'l4' || tone === 'l5';
    const context = showInjectedContext ? stepContext(step, record, tone) : '';
    const sql = step.generated_sql ?? step.layer_context?.generated_sql;
    const rows = step.rows ?? step.layer_context?.rows;
    const rowsSummary = step.rows_summary ?? step.row_summary;
    const rowCount = step.row_count ?? (Array.isArray(rows) ? rows.length : null);
    const preview = Array.isArray(rows) ? rows.slice(0, 5) : rows;
    const details = `
      ${step.stage_label && step.stage_label !== name ? `<p class="ti-stage">${esc(step.stage_label)}</p>` : ''}
      ${hasValue(step.step_goal) ? `<p class="ti-step-goal"><strong>探索目标</strong> ${esc(step.step_goal)}</p>` : ''}
      ${[...new Set([step.summary, step.reason])].filter(hasValue).map(text =>
        `<p class="ti-text">${esc(text)}</p>`).join('')}
      ${context}
      ${hasValue(sql) ? sqlBlock('本步生成的 SQL', sql) : ''}
      ${hasValue(rowsSummary) || rows != null || rowCount != null ? `<details class="ti-disclosure">
        <summary>本步结果摘要${rowCount != null ? `（${number(rowCount)} 行）` : ''}</summary>
        ${hasValue(rowsSummary) ? copyBlock('结果摘要', rowsSummary) : ''}
        ${rows != null ? copyBlock(Array.isArray(rows) && rows.length > 5 ? '前 5 行结果' : '结果数据', preview) : ''}
      </details>` : ''}
      ${calls.length ? `<details class="ti-disclosure">
        <summary>查看模型的完整提示词与回复</summary>
        ${callsMarkup(calls, showInjectedContext)}
      </details>` : ''}
      ${!calls.length && local && step.layer !== 'L5_attribution' ?
        '<p class="ti-muted">本步骤由本地规则/元数据直接判定，未调用大模型。</p>' : ''}`;
    return `<li class="ti-step ti-layer-${tone}"><article class="ti-step-card">
      <div class="ti-step-heading"><h4><span class="ti-step-number">步骤 ${esc(step.step_index ?? index + 1)}</span> ${esc(name)}</h4>
        ${badge(outcome)}<span>${time(step.latency_ms)}</span>
        <span>${calls.length ? `模型调用 ${calls.length} 次 · ${number(totalTokens(calls))} Token` :
          local ? '未调用大模型' : '模型调用未记录'}</span>
      </div>
      ${details.trim() ? `<details class="ti-disclosure" open><summary>步骤详情</summary>${details}</details>` : ''}
    </article></li>`;
  }

  function renderResult(record, trace, mode) {
    const evaluation = mode === 'eval';
    const title = evaluation ? '本轮执行结论' : '执行结果';
    if (!record) return `<section class="ti-card"><h4>${title}</h4><p class="ti-muted">${evaluation ?
      '该轮报告中没有此题的评测记录。' : '未记录执行结果。'}</p></section>`;
    const complete = trace.length > 0 && trace.every(step => Array.isArray(step.llm_calls));
    const calls = trace.flatMap(step => list(step.llm_calls));
    const status = record.status ? outcomeInfo(record.status) :
      record.sql_executed_ok === true ? ['SQL 执行成功', 'good'] :
      record.sql_executed_ok === false ? ['SQL 未执行成功', 'neutral'] : null;
    const security = list(record.security_violations);
    const options = list(record.clarification_options);
    const answer = `<p class="ti-answer">${esc(record.answer_text || '未记录回答文本。')}</p>` +
      (record.answer_note ? `<p class="ti-answer">${esc(record.answer_note)}</p>` : '');
    const needsClarification = mode === 'query' && record.status === 'clarified';
    const clarification = needsClarification || options.length ?
      `<div class="ti-injection"><strong>待确认的业务口径</strong>
        ${needsClarification ? answer : ''}${options.length ? valueMarkup(options) : ''}</div>` : '';
    return `<section class="ti-card"><h4>${title}</h4>
      <div class="ti-meta">
        ${evaluation ? badge(verdict(record)) : ''}
        ${badge([layerInfo(record.route_layer)[0], 'info'])}
        ${status ? badge(status) : ''}
      </div>
      <div class="ti-meta ti-cost"><span>${Number.isFinite(record.total_latency_ms) ?
        `总耗时 ${time(record.total_latency_ms)}` : Number.isFinite(record.latency_sec) ?
          `总耗时 ${time(record.latency_sec * 1000)}` : '总耗时未记录'}</span>
        <span>模型调用 ${number(record.llm_call_count ?? (complete ? calls.length : undefined))} 次</span>
        <span>总 Token ${number(record.total_tokens ?? (complete ? calls.length ? totalTokens(calls) : 0 : undefined))}</span>
      </div>
      ${needsClarification ? '' : answer}
      ${clarification}
      ${record.failure_reason || security.length ? `<div class="ti-failure">
        ${record.failure_reason ? `<strong>失败原因</strong><p class="ti-text">${esc(record.failure_reason)}</p>` : ''}
        ${security.length ? `<strong>安全违规</strong>${valueMarkup(security.map(item => enumLabel(violations, item, '其他安全违规')))}` : ''}
      </div>` : ''}
      ${mode === 'query' && record.value != null ? copyBlock('原始数值', record.value) : ''}
      ${mode === 'query' && record.rows != null ? `<details class="ti-disclosure" open><summary>返回明细数据</summary>
        ${copyBlock('明细数据', record.rows)}</details>` : ''}
      ${sqlBlock('最终 SQL', record.generated_sql, '未记录最终 SQL。')}
    </section>`;
  }

  function renderReference(question, record) {
    const behavior = question.expected_behavior ?? record?.expected_behavior;
    const gold = question.gold_values_all;
    const answer = gold && Object.keys(gold).length ? gold :
      [question.expected_value, question.expected_rows, question.expected_answer, question.standard_answer].find(hasValue);
    const pitfall = question.pitfall_tag ?? record?.pitfall_tag;
    const references = [
      ['考点', hasValue(pitfall) ? enumLabel(pitfalls, pitfall, '其他考点') : null],
      ['期望行为', hasValue(behavior) ? enumLabel(expectations, behavior, '其他期望行为') : null],
      ['业务口径说明', question.business_rationale],
      ['标准答案', answer],
    ].filter(([, value]) => hasValue(value));
    return `<section class="ti-card ti-reference"><h4>标准参考依据</h4>
      ${references.length ? fields(references) : '<p class="ti-muted">该题未提供标准答案或口径说明。</p>'}
      ${sqlBlock('标准 SQL', question.ground_truth_sql, '该题未提供标准 SQL。')}
    </section>`;
  }

  function callsMarkup(calls, showInjectedContext, audit = false) {
    return calls.map((call, index) => renderCall(call, index, showInjectedContext, audit)).join('');
  }

  function pipelineMarkup(record, trace, {mode, version, showInjectedContext}) {
    const archive = mode === 'eval' && (version === 'v1.0' || version == null) &&
      (!trace.length || trace.some(step => !step.layer_context || !Array.isArray(step.llm_calls)));
    return `<section class="ti-timeline">
      <div class="ti-timeline-heading"><h4>执行流水线</h4>
        ${trace.length ? `<div class="ti-step-actions">
          <button type="button" data-ti-disclosures="open">展开全部步骤详情</button>
          <button type="button" data-ti-disclosures="close">收起全部步骤详情</button>
        </div>` : ''}
      </div>
      ${archive ? '<p class="ti-notice">该轮为历史归档记录，未采集完整的模型提示词。v2.0 新跑测记录会展示每层上下文与提示词详情。</p>' : ''}
      ${trace.length ? `<ol class="ti-steps">${trace.map((step, index) =>
        renderStep(step, index, record, showInjectedContext)).join('')}</ol>` :
        '<p class="ti-muted">未记录逐步执行轨迹。</p>'}
      ${record.evidence_summary ? `<section class="ti-context"><h5>执行证据摘要</h5>
        ${valueMarkup(record.evidence_summary, true)}</section>` : ''}
    </section>`;
  }

  function detailMarkup(state) {
    const {record, question, roundName, allRounds, selectedRoundKey, mode,
      showRounds, showResult, showReference, showPipeline, showCitations, showInjectedContext} = state;
    const trace = list(record?.trace);
    const citations = list(record?.citations);
    const calls = mode === 'audit' ? list(state.calls ?? record?.llm_calls ?? trace.flatMap(step => list(step.llm_calls))) : [];
    return `${showRounds && allRounds.length > 1 ? `<div class="ti-rounds" role="group" aria-label="切换评测轮次">
      ${allRounds.map((round, index) => {
        const [result, tone] = verdict(round.record);
        return `<button type="button" data-ti-round="${index}" aria-pressed="${round.key === selectedRoundKey}">
          <span class="ti-dot ti-${tone}" aria-hidden="true"></span>${esc(round.name)}<span class="ti-sr">（${result}）</span></button>`;
      }).join('')}
      </div>` : showRounds && roundName ? `<p class="ti-round-label">${esc(roundName)}</p>` : ''}
      ${showResult || showReference ? `<div class="ti-comparison">
        ${showResult ? renderResult(record, trace, mode) : ''}
        ${showReference ? renderReference(question ?? {}, record) : ''}</div>` : ''}
      ${showPipeline && record ? pipelineMarkup(record, trace, state) : ''}
      ${showCitations && citations.length ? `<details class="ti-disclosure"><summary>业务引用（${citations.length} 条）</summary>
        ${valueMarkup(citations, true)}</details>` : ''}
      ${mode === 'audit' ? `<section class="ti-audit"><h4>模型调用明细</h4>
        ${calls.length ? callsMarkup(calls, showInjectedContext, true) : '<p class="ti-muted">未记录模型调用。</p>'}</section>` : ''}
      <span class="ti-sr" data-ti-feedback role="status"></span>`;
  }

  // 接收 record、question 和可选的 calls。显式展示开关覆盖场景默认值。
  // allRounds 接收 [{ key, name, record }]，切换后通知 onSelectRound(key)。
  function render(options = {}) {
    const mode = Object.hasOwn(modeDefaults, options.mode) ? options.mode : 'eval';
    const allRounds = list(options.allRounds);
    const selected = allRounds.find(round => round.key === options.selectedRoundKey) ??
      allRounds.find(round => round.record === options.record) ?? allRounds[0];
    const state = {showInjectedContext: true, ...modeDefaults[mode], ...options, mode,
      allRounds, selectedRoundKey: selected?.key, roundName: options.roundName ?? selected?.name,
      record: options.record ?? selected?.record};
    const id = ++nextId;
    if (state.showRounds && allRounds.length > 1) pending.set(id, state);
    return `<div class="trace-inspector" data-ti-root="${id}">${detailMarkup(state)}</div>`;
  }

  function renderRecordDetail(options = {}) {
    return render(options);
  }

  function renderExecutionTrace(record, options = {}) {
    return render({mode: 'query', ...options, record});
  }

  function renderLlmCalls(calls, options = {}) {
    return render({mode: 'audit', ...options, calls});
  }

  async function copyText(button, root) {
    const content = button.dataset?.tiCopy || button.closest('.ti-copy-block').querySelector('code').textContent;
    const doc = root.ownerDocument;
    try {
      await doc.defaultView.navigator.clipboard.writeText(content);
    } catch {
      const input = doc.createElement('textarea');
      input.value = content;
      input.readOnly = true;
      input.className = 'ti-sr';
      root.appendChild(input);
      try {
        input.select();
        if (!doc.execCommand('copy')) throw new Error('剪贴板不可用');
      } finally {
        input.remove();
        button.focus();
      }
    }
  }

  const bound = new WeakSet();
  function bind(container) {
    const roots = container.matches('[data-ti-root]') ? [container] : container.querySelectorAll('[data-ti-root]');
    for (const root of roots) {
      if (bound.has(root)) continue;
      bound.add(root);
      const id = Number(root.dataset.tiRoot);
      const state = pending.get(id);
      pending.delete(id);
      root.addEventListener('click', async event => {
        const roundButton = event.target.closest('[data-ti-round]');
        if (roundButton && state && roundButton.getAttribute('aria-pressed') !== 'true') {
          const round = state.allRounds[Number(roundButton.dataset.tiRound)];
          if (!round) return;
          Object.assign(state, {record: round.record, roundName: round.name, selectedRoundKey: round.key});
          root.innerHTML = detailMarkup(state);
          root.querySelector('[data-ti-round][aria-pressed="true"]').focus();
          state.onSelectRound?.(round.key);
          return;
        }
        const disclosureButton = event.target.closest('[data-ti-disclosures]');
        if (disclosureButton) {
          const open = disclosureButton.dataset.tiDisclosures === 'open';
          for (const disclosure of disclosureButton.closest('.ti-timeline').querySelectorAll('.ti-steps details')) {
            disclosure.open = open;
          }
          return;
        }
        const copy = event.target.closest('[data-ti-copy]');
        if (!copy) return;
        const feedback = root.querySelector('[data-ti-feedback]');
        try {
          await copyText(copy, root);
          copy.textContent = '已复制';
          feedback.textContent = '已复制到剪贴板。';
        } catch {
          copy.textContent = '复制失败';
          feedback.textContent = '无法访问剪贴板，请手动选择文本复制。';
        }
      });
    }
  }

  window.traceInspector = {render, renderRecordDetail, renderExecutionTrace, renderLlmCalls, bind, layerLabel};
})();
