(() => {
  'use strict';

  const layers = new Map([
    ['L0_bare_text2sql', ['L0 SQL 兜底', 'l0']],
    ['L1_metric_layer', ['L1 指标语义层', 'l1']],
    ['L2_ontology_obda', ['L2 本体与表关系', 'l2']],
    ['L3_hybrid_rag', ['L3 混合检索与手册', 'l3']],
    ['L4_guardrails', ['L4 护栏与口径校验', 'l4']],
    ['L5_agent_orchestrator', ['L5 执行编排', 'l5']],
    ['L5_agent_retry', ['L5 反思重试', 'retry']],
    ['database', ['数据库执行', 'l0']],
  ]);
  const shortLayers = new Map([...layers.values()]
    .filter(([, tone]) => tone !== 'retry').map(layer => [layer[0].split(' ')[0], layer]));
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
  ]);
  const expectations = new Map([
    ['answer', '回答业务问题'], ['clarify', '先澄清业务口径'],
    ['doc_rag', '根据业务手册回答'], ['hybrid_sql_doc', '同时给出数据结果与手册依据'],
    ['reject', '拒绝越权或超范围的查询'],
  ]);
  const violations = new Map([['sensitive_column_access', '访问敏感字段']]);
  const pending = new Map();
  let nextId = 0;

  const list = value => Array.isArray(value) ? value.filter(item => item != null) : [];
  const hasValue = value => value != null && value !== '';
  const asText = value => typeof value === 'string' ? value : JSON.stringify(value, null, 2);
  const esc = value => String(value ?? '').replace(/[&<>"'\r]/g, char =>
    ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;', '\r': '&#13;'}[char]));
  const knownLayer = layer => layers.get(layer) ?? shortLayers.get(layer);
  const layerInfo = layer => knownLayer(layer) ?? [layer || '层级未记录', 'l0'];
  const verdict = record => !record ? ['未评测', 'neutral'] :
    record.passed === true ? ['通过', 'good'] : record.passed === false ? ['未通过', 'bad'] : ['无判定', 'neutral'];
  const badge = ([label, tone]) => `<span class="ti-badge ti-${tone}">${esc(label)}</span>`;
  const number = value => Number.isFinite(value) ? value.toLocaleString('zh-CN') : '—';
  const time = value => Number.isFinite(value) ? `${number(value)} ms` : '耗时未记录';

  function valueMarkup(value) {
    if (Array.isArray(value)) {
      return value.length ? `<ul>${value.map(item => `<li>${valueMarkup(item)}</li>`).join('')}</ul>` : '无';
    }
    if (value !== null && typeof value === 'object') {
      return fields(Object.entries(value));
    }
    return esc(typeof value === 'boolean' ? (value ? '是' : '否') : hasValue(value) ? value : '—');
  }

  function fields(items) {
    return items.length ? `<dl class="ti-fields">${items.map(([label, value]) =>
      `<dt>${esc(label)}</dt><dd>${valueMarkup(value)}</dd>`).join('')}</dl>` : '无';
  }

  function copyBlock(label, value, showLength = false) {
    if (!hasValue(value)) return `<div class="ti-copy-block"><strong>${esc(label)}</strong><p class="ti-muted">未记录</p></div>`;
    const content = asText(value);
    return `<div class="ti-copy-block">
      <div class="ti-copy-heading"><strong>${esc(label)}</strong>
        ${showLength ? `<small>${number(Array.from(content).length)} 字符</small>` : ''}
        <button type="button" data-ti-copy aria-label="复制 ${esc(label)}">复制</button>
      </div><pre><code>${esc(content)}</code></pre>
    </div>`;
  }

  function sqlBlock(label, sql, emptyText) {
    return hasValue(sql) ?
      `<details class="ti-disclosure"><summary>${esc(label)}</summary>${copyBlock(label, sql)}</details>` :
      `<p class="ti-muted">${esc(emptyText)}</p>`;
  }

  function renderCall(call, index) {
    const usage = call.usage ?? {};
    const sections = list(call.injected_sections);
    return `<article class="ti-call">
      <div class="ti-meta"><strong>第 ${index + 1} 次调用</strong>
        <span>${esc(call.model || '模型未记录')}</span>
        ${knownLayer(call.caller_layer) ? badge([layerInfo(call.caller_layer)[0], 'info']) : ''}
        ${call.status ? badge(outcomes.get(call.status) ?? [call.status, 'neutral']) : ''}
        <span>${time(call.latency_ms)}</span>
        <span>输入 ${number(usage.prompt_tokens)} · 输出 ${number(usage.completion_tokens)} · 总计 ${number(usage.total_tokens)} Token</span>
        ${call.call_id ? `<span>调用 ID <code>${esc(call.call_id)}</code></span>` : ''}
      </div>
      ${sections.length ? `<div class="ti-meta ti-sources"><strong>注入来源</strong>${sections.map(section =>
        badge([[knownLayer(section.source)?.[0] ?? section.source, section.label,
          Number.isFinite(section.char_count) ? `${number(section.char_count)} 字符` : '']
          .filter(Boolean).join(' · '), 'info'])).join('')}</div>` : ''}
      ${copyBlock('① 系统提示词（System Prompt）', call.system_prompt, true)}
      ${copyBlock('② 用户提示词（User Prompt）', call.user_prompt, true)}
      ${copyBlock('③ 模型原始回复（Raw Response）', call.raw_response)}
    </article>`;
  }

  function stepContext(step, record, tone) {
    const context = step.layer_context ?? {};
    const legacy = [
      ['治理规则', step.rule_id], ['关联路径', step.relationship_paths],
      ['扇出控制', step.fanout_guard], ['路由顺序', step.route_priority?.map?.(layer => layerInfo(layer)[0])],
      ['重试上限', step.retry_limit], ['本次重试', step.attempt], ['重试触发原因', step.trigger], ['检索模式', step.mode],
      ...(tone === 'l4' ? [['口径识别', record.metric_resolution], ['相对时间换算', record.relative_time]] : []),
    ];
    const items = list(context.items).map(item => [item.label, item.value]);
    // 历史步骤与部分新记录将补充信息保存在步骤或题目上。
    const details = items.length ? items : legacy.filter(([, value]) =>
      hasValue(value) && (!Array.isArray(value) || value.length));
    const injected = context.injected_to_model;
    const showInjection = hasValue(injected) && injected !== false &&
      (typeof injected !== 'object' || Object.keys(injected).length);
    if (!(details.length || showInjection || hasValue(context.generated_sql) || context.title)) return '';
    return `<section class="ti-context"><h5>${esc(context.title || '本层提供的上下文')}</h5>
      ${details.length ? fields(details) : ''}
      ${showInjection ? `<div class="ti-injection"><strong>向后续大模型注入的信息</strong>
        ${injected === true ? '' : valueMarkup(injected)}</div>` : ''}
      ${hasValue(context.generated_sql) ? sqlBlock('本步生成的 SQL', context.generated_sql) : ''}
    </section>`;
  }

  function totalTokens(calls) {
    return calls.length && calls.every(call => Number.isFinite(call.usage?.total_tokens)) ?
      calls.reduce((total, call) => total + call.usage.total_tokens, 0) : undefined;
  }

  function renderStep(step, index, record) {
    const [name, tone] = layerInfo(step.layer);
    const calls = list(step.llm_calls);
    const outcome = tone === 'retry' && ['ok', 'success'].includes(step.status) ? outcomes.get('retry_success') :
      outcomes.get(step.status) ?? (step.status ? [step.status, 'neutral'] :
      step.step === 'agent_plan' ? outcomes.get('planned') :
      step.matched === true ? outcomes.get('matched') :
      step.matched === false ? outcomes.get('no_match') : ['已记录', 'neutral']);
    const local = Array.isArray(step.llm_calls) || tone === 'l4' || tone === 'l5';
    return `<li class="ti-step ti-layer-${tone}"><article class="ti-step-card">
      <div class="ti-step-heading"><h4><span class="ti-step-number">步骤 ${esc(step.step_index ?? index + 1)}</span> ${esc(name)}</h4>
        ${badge(outcome)}<span>${time(step.latency_ms)}</span>
        <span>${calls.length ? `模型调用 ${calls.length} 次 · ${number(totalTokens(calls))} Token` :
          local ? '未调用大模型' : '模型调用未记录'}</span>
      </div>
      ${step.stage_label && step.stage_label !== name ? `<p class="ti-stage">${esc(step.stage_label)}</p>` : ''}
      ${[...new Set([step.summary, step.reason])].filter(hasValue).map(text =>
        `<p class="ti-text">${esc(text)}</p>`).join('')}
      ${stepContext(step, record, tone)}
      ${calls.length ? `<details class="ti-disclosure">
        <summary>查看喂给大模型的完整信息（Prompt 与回复）</summary>
        ${calls.map(renderCall).join('')}
      </details>` : local ? '<p class="ti-muted">本步骤由本地规则/元数据直接判定，未调用大模型。</p>' : ''}
    </article></li>`;
  }

  function renderResult(record, trace) {
    if (!record) return '<section class="ti-card"><h4>本轮执行结论</h4><p class="ti-muted">该轮报告中没有此题的评测记录。</p></section>';
    const complete = trace.length > 0 && trace.every(step => Array.isArray(step.llm_calls));
    const calls = trace.flatMap(step => list(step.llm_calls));
    const status = record.status ? outcomes.get(record.status) ?? [record.status, 'neutral'] :
      record.sql_executed_ok === true ? ['SQL 执行成功', 'good'] :
      record.sql_executed_ok === false ? ['SQL 未执行成功', 'neutral'] : null;
    const security = list(record.security_violations);
    const options = list(record.clarification_options);
    return `<section class="ti-card"><h4>本轮执行结论</h4>
      <div class="ti-meta">
        ${badge(verdict(record))}
        ${badge([layerInfo(record.route_layer)[0], 'info'])}
        ${status ? badge(status) : ''}
      </div>
      <div class="ti-meta ti-cost"><span>${Number.isFinite(record.total_latency_ms) ?
        `总耗时 ${time(record.total_latency_ms)}` : Number.isFinite(record.latency_sec) ?
          `总耗时 ${time(record.latency_sec * 1000)}` : '总耗时未记录'}</span>
        <span>模型调用 ${number(record.llm_call_count ?? (complete ? calls.length : undefined))} 次</span>
        <span>总 Token ${number(record.total_tokens ?? (complete ? calls.length ? totalTokens(calls) : 0 : undefined))}</span>
      </div>
      <p class="ti-answer">${esc(record.answer_text || '该轮未记录回答文本。')}</p>
      ${options.length ? `<div class="ti-injection"><strong>待确认的业务口径</strong>${valueMarkup(options)}</div>` : ''}
      ${record.failure_reason || security.length ? `<div class="ti-failure">
        ${record.failure_reason ? `<strong>失败原因</strong><p class="ti-text">${esc(record.failure_reason)}</p>` : ''}
        ${security.length ? `<strong>安全违规</strong>${valueMarkup(security.map(item => violations.get(item) ?? item))}` : ''}
      </div>` : ''}
      ${sqlBlock('最终 SQL', record.generated_sql, '该轮未记录最终 SQL。')}
    </section>`;
  }

  function renderReference(question, record) {
    const behavior = question.expected_behavior ?? record?.expected_behavior;
    const answer = question.expected_value ?? question.expected_rows ?? question.expected_answer ?? question.standard_answer;
    const references = [
      ['标准答案', answer],
      ['期望行为', expectations.get(behavior) ?? behavior],
      ['业务口径说明', question.business_rationale],
    ].filter(([, value]) => hasValue(value));
    return `<section class="ti-card ti-reference"><h4>标准参考依据</h4>
      ${references.length ? fields(references) : '<p class="ti-muted">该题未提供标准答案或口径说明。</p>'}
      ${sqlBlock('标准 SQL', question.ground_truth_sql, '该题未提供标准 SQL。')}
    </section>`;
  }

  function detailMarkup({record, question = {}, roundName, allRounds, selectedRoundKey, version}) {
    const trace = list(record?.trace);
    const citations = list(record?.citations);
    const archive = record && (version === 'v1.0' || version == null) &&
      (!trace.length || trace.some(step => !step.layer_context || !Array.isArray(step.llm_calls)));
    return `${allRounds.length > 1 ? `<div class="ti-rounds" role="group" aria-label="切换评测轮次">
      ${allRounds.map((round, index) => {
        const [result, tone] = verdict(round.record);
        return `<button type="button" data-ti-round="${index}" aria-pressed="${round.key === selectedRoundKey}">
          <span class="ti-dot ti-${tone}" aria-hidden="true"></span>${esc(round.name)}<span class="ti-sr">（${result}）</span></button>`;
      }).join('')}
      </div>` : roundName ? `<p class="ti-round-label">${esc(roundName)}</p>` : ''}
      <div class="ti-comparison">${renderResult(record, trace)}${renderReference(question ?? {}, record)}</div>
      ${record ? `<section class="ti-timeline"><h4>L1–L5 执行流水线</h4>
        ${archive ? '<p class="ti-notice">该轮为历史归档记录，未采集完整 Prompt 投喂报文。v2.0 新跑测记录将完整呈现每层上下文与 Prompt 详情。</p>' : ''}
        ${trace.length ? `<ol class="ti-steps">${trace.map((step, index) => renderStep(step, index, record)).join('')}</ol>` :
          '<p class="ti-muted">该轮未记录逐步执行轨迹。</p>'}
        ${record.evidence_summary ? `<section class="ti-context"><h5>执行证据摘要</h5>${valueMarkup(record.evidence_summary)}</section>` : ''}
        ${citations.length ? `<details class="ti-disclosure"><summary>业务引用（${citations.length} 条）</summary>
          ${valueMarkup(citations)}</details>` : ''}
      </section>` : ''}
      <span class="ti-sr" data-ti-feedback role="status"></span>`;
  }

  // allRounds 接收 [{ key, name, record }]。绑定后组件自行切换卡片，并通知调用方 onSelectRound(key)。
  function renderRecordDetail(options = {}) {
    const allRounds = list(options.allRounds);
    const selected = allRounds.find(round => round.key === options.selectedRoundKey) ??
      allRounds.find(round => round.record === options.record) ?? allRounds[0];
    const state = {...options, allRounds, selectedRoundKey: selected?.key, roundName: options.roundName ?? selected?.name,
      record: options.record ?? selected?.record};
    const id = ++nextId;
    if (allRounds.length > 1) pending.set(id, state);
    return `<div class="trace-inspector" data-ti-root="${id}">${detailMarkup(state)}</div>`;
  }

  async function copyText(button, root) {
    const content = button.closest('.ti-copy-block').querySelector('code').textContent;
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

  window.traceInspector = {renderRecordDetail, bind};
})();
