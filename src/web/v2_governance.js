/* v2 元数据工作台。接口与页面资源均来自实验台本地服务。 */
(() => {
  'use strict';

  const base = '/api/lab/v2';
  const metricsUrl = base + '/metrics';
  const ontologyUrl = base + '/ontology';
  const root = document.getElementById('v2-governance');
  const dialog = document.getElementById('v2-dialog');
  const $ = (selector, scope = root) => scope.querySelector(selector);
  const esc = value => String(value ?? '').replace(/[&<>"']/g, char => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  })[char]);
  const number = new Intl.NumberFormat('zh-CN', {maximumFractionDigits: 2});
  const rate = new Intl.NumberFormat('zh-CN', {style: 'percent', minimumFractionDigits: 2, maximumFractionDigits: 2});
  const fmt = value => typeof value === 'number' && Number.isFinite(value) ? number.format(value) : '—';
  const valueOf = (metric, value = metric.last_preview_value) =>
    metric.answer_type === 'scalar_rate' && Number.isFinite(value) ? rate.format(value) : fmt(value);
  const labelUnit = metric => metric.answer_type === 'scalar_rate' ? '' : metric.unit;
  const tag = (value, tone = '') => `<span class="gov-tag ${tone}">${esc(value)}</span>`;
  const typeLabel = type => type === 'atomic' ? '原子指标' : '复合指标';
  const fieldStatus = {active: '现用', deprecated: '已废弃', sensitive: '敏感脱敏'};
  const state = {
    view: 'metrics', data: null, selected: '', notice: '', blocked: null,
    filters: {q: '', type: '', domain: '', conflict: ''},
    graph: {domain: '', relation: '', metric: '', node: '', edge: '', field: '', hover: null, box: null}
  };
  let loading = null;
  let editor = null;
  let deleteRevision = null;
  let dialogBusy = false;
  let ontologyLoading = null;
  let ontologyEditor = null;
  let ontology = null;

  function option(value, label, selected = '') {
    return `<option value="${esc(value)}"${value === selected ? ' selected' : ''}>${esc(label)}</option>`;
  }

  function table(headers, rows) {
    return `<div class="table-wrap"><table><thead><tr>${headers.map(name => `<th scope="col">${esc(name)}</th>`).join('')}</tr></thead>
      <tbody>${rows.map(row => `<tr>${row.map(cell => `<td>${cell}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;
  }

  function sqlDetails(title, value) {
    return `<details class="gov-source"><summary>${esc(title)}</summary><pre><code>${esc(value)}</code></pre></details>`;
  }

  function errorBlock(error) {
    return `<p class="gov-error" role="alert">${esc(error.message || error)}</p>`;
  }

  async function request(path, {method = 'GET', body, signal} = {}) {
    const response = await fetch(path, {method, signal, cache: 'no-store', headers: {
      ...(path.startsWith(base + '/') ? {'X-Lab-Request': '1'} : {}),
      ...(body === undefined ? {} : {'Content-Type': 'application/json'})
    }, ...(body === undefined ? {} : {body: JSON.stringify(body)})});
    const data = await response.json().catch(() => null);
    if (!response.ok || !data) {
      const error = new Error(data?.message || `本地请求失败（${response.status}）`);
      error.status = response.status;
      error.blockedBy = data?.blocked_by || [];
      throw error;
    }
    return data;
  }

  function catalog() {
    return state.data.metric_catalog;
  }

  function byMetric() {
    return new Map(catalog().metrics.map(metric => [metric.metric_id, metric]));
  }

  async function refresh() {
    if (!loading) {
      loading = request(base + '/metadata').then(data => {
        state.data = data;
        if (!byMetric().has(state.selected)) state.selected = catalog().metrics[0]?.metric_id || '';
        if (!byMetric().has(state.graph.metric)) state.graph.metric = '';
        ontology = null;
      }).finally(() => { loading = null; });
    }
    await loading;
    render();
  }

  function refreshError(error) {
    root.innerHTML = `<div class="gov-panel">${state.notice ? `<p class="gov-success" role="status">${esc(state.notice)}</p>` : ''}
      ${errorBlock(error)}<button type="button" data-gov-action="retry">重新读取 v2 元数据</button></div>`;
  }

  async function open(view) {
    const changed = state.view !== view;
    state.view = view;
    if (state.data) {
      if (changed || !root.firstElementChild || !root.querySelector('[data-gov-loaded]')) render();
      return;
    }
    root.innerHTML = '<p class="loading" role="status">正在读取 v2 指标和本体…</p>';
    try { await refresh(); } catch (error) { refreshError(error); }
  }

  const viewRenderers = {
    metrics: renderMetrics, ontology: openOntology, physical: renderPhysical,
    dimensions: renderDimensions, knowledge: renderKnowledge, guardrails: renderGuardrailsView
  };

  function render() {
    if (state.data) viewRenderers[state.view]();
  }

  function selectMetric(id, focus = false) {
    if (!byMetric().has(id)) return;
    state.selected = id;
    state.blocked = null;
    if (state.view !== 'metrics') {
      state.filters = {q: '', type: '', domain: '', conflict: ''};
      document.querySelector('[data-metadata="metrics"]').click();
    } else if (!filteredMetrics().some(metric => metric.metric_id === id)) {
      state.filters = {q: '', type: '', domain: '', conflict: ''};
      renderMetrics();
    } else {
      renderMetricSelection();
    }
    if (focus) {
      const card = [...root.querySelectorAll('[data-metric-card]')].find(item => item.dataset.selectMetric === id);
      if (card) {
        card.focus({preventScroll: true});
        card.scrollIntoView({block: 'nearest', inline: 'nearest'});
      }
    }
  }

  function filteredMetrics() {
    const {q, type, domain, conflict} = state.filters;
    const query = q.trim().toLocaleLowerCase('zh-CN');
    return catalog().metrics.filter(metric =>
      (!type || metric.metric_type === type) && (!domain || metric.domain === domain) &&
      (!conflict || (conflict === '*' ? metric.conflict_group : metric.conflict_group === conflict)) &&
      (!query || [metric.name, metric.metric_id, metric.department_owner, metric.domain, ...metric.aliases,
        metric.calculation_notes].join(' ').toLocaleLowerCase('zh-CN').includes(query))
    );
  }

  function conflictOptions(value, forEditor = false) {
    return option('', forEditor ? '无' : '全部口径', value)
      + (forEditor ? '' : option('*', '仅冲突口径', value))
      + Object.entries(catalog().conflict_groups).map(([id, description]) => option(id, description, value)).join('');
  }

  function kpi(label, value, tone = '') {
    return `<div class="gov-kpi ${tone}"><span>${esc(label)}</span><strong>${esc(value)}</strong></div>`;
  }

  function renderMetrics() {
    const {metrics, domains, conflict_groups, revision} = catalog();
    const atomics = metrics.filter(metric => metric.metric_type === 'atomic').length;
    const filters = state.filters;
    root.innerHTML = `<div class="gov-stack" data-gov-loaded>
      <div class="gov-panel gov-workspace-heading">
        <div class="gov-heading-row"><div><h3>指标管理</h3><p class="muted">在实库上核对口径，查看发布或删除会影响哪些指标。</p></div>
          <div class="gov-actions"><button type="button" data-gov-action="export">导出给 Claude（Markdown）</button><button type="button" class="gov-primary" data-gov-action="create">＋ 新建指标</button></div></div>
        <div class="gov-kpis">${kpi('全部指标', metrics.length)}${kpi('原子指标', atomics, 'gov-atomic')}
          ${kpi('复合指标', metrics.length - atomics, 'gov-composite')}${kpi('冲突口径组', Object.keys(conflict_groups).length)}
          ${kpi('Revision', revision)}</div>
      </div>
      ${state.notice ? `<p class="gov-success" role="status">${esc(state.notice)}</p>` : ''}
      <div class="gov-metric-layout">
        <section class="gov-panel gov-metric-list" aria-label="筛选与选择指标">
          <div class="gov-filters">
            <label class="gov-wide">搜索指标<input type="search" data-metric-filter="q" placeholder="名称、别名、ID 或部门" value="${esc(filters.q)}"></label>
            <label>指标类型<select data-metric-filter="type">${option('', '全部类型', filters.type)}${option('atomic', '原子指标', filters.type)}${option('composite', '复合指标', filters.type)}</select></label>
            <label>业务域<select data-metric-filter="domain">${option('', '全部业务域', filters.domain)}${domains.map(domain => option(domain, domain, filters.domain)).join('')}</select></label>
            <label class="gov-wide">冲突口径<select data-metric-filter="conflict">${conflictOptions(filters.conflict)}</select></label>
          </div>
          <p class="gov-count muted" id="v2-metric-count" role="status"></p>
          <div id="v2-metric-list" class="gov-list"></div>
        </section>
        <div id="v2-metric-detail" class="gov-stack" aria-label="指标血缘与口径"></div>
      </div>
    </div>`;
    renderMetricSelection();
  }

  function renderMetricSelection() {
    const metrics = filteredMetrics();
    const all = byMetric();
    $('#v2-metric-count').textContent = `${metrics.length} 项匹配指标`;
    const list = $('#v2-metric-list');
    const scrollY = list.scrollTop;
    list.innerHTML = metrics.map(metric => {
      const active = metric.metric_id === state.selected;
      const dependency = metric.metric_type === 'atomic' ? `被 ${metric.downstream_ids.length} 个下游指标引用`
        : `上游 ${metric.upstream_ids.filter(id => all.get(id)?.metric_type === 'atomic').length} 个原子指标`;
      return `<button type="button" class="gov-metric-item" aria-pressed="${active}" data-metric-card data-select-metric="${esc(metric.metric_id)}">
        <span class="gov-metric-item-title"><strong>${esc(metric.name)}</strong>${tag(typeLabel(metric.metric_type), 'gov-' + metric.metric_type)}</span>
        <span class="gov-metric-id">${esc(metric.metric_id)}</span>
        <span class="gov-metric-item-info"><span>${esc(metric.department_owner)} · ${esc(dependency)}</span><strong>${esc(valueOf(metric))} <small>${esc(labelUnit(metric))}</small></strong></span>
        ${metric.conflict_group ? tag('冲突口径', 'gov-warn') : ''}</button>`;
    }).join('') || '<p class="gov-empty">没有匹配的指标。</p>';
    list.scrollTop = scrollY;
    $('#v2-metric-detail').innerHTML = metricDetail(all.get(state.selected), all);
  }

  function metricLink(metric) {
    return `<button type="button" class="gov-chip" data-select-metric="${esc(metric.metric_id)}">${esc(metric.name)}</button>`;
  }

  function metricDetail(metric, all) {
    if (!metric) return '<section class="gov-panel gov-empty">选择一个指标，或新建第一个指标。</section>';
    const downstream = metric.downstream_ids.map(id => all.get(id)).filter(Boolean);
    const blocked = state.blocked?.id === metric.metric_id ? state.blocked.items : [];
    const conflict = catalog().conflict_groups[metric.conflict_group];
    return `<section class="gov-panel gov-lineage-panel">
      <div class="gov-heading-row"><div><h3>指标血缘</h3><p class="muted">物理表 → 原子指标 → 复合指标。点击指标节点查看口径。</p></div></div>
      ${renderLineage(metric, all)}
    </section>
    ${downstream.length ? `<section class="gov-impact"><strong>变更影响范围 · ${downstream.length} 个下游复合指标</strong>
      <p>修改后会联动重算并验证下列指标。删除此指标会触发血缘保护。</p>
      <div class="gov-chips">${downstream.map(metricLink).join('')}</div></section>` : ''}
    ${blocked.length ? `<section class="gov-panel gov-blocked" role="alert"><strong>血缘保护已拦截删除</strong>${blockerList(blocked)}</section>` : ''}
    <section class="gov-panel">
      <div class="gov-heading-row"><div><div class="gov-chips">${tag(typeLabel(metric.metric_type), 'gov-' + metric.metric_type)} ${tag(metric.domain)}</div>
        <h3 class="gov-detail-title">${esc(metric.name)}</h3><code class="gov-metric-id">${esc(metric.metric_id)}</code></div>
        <div class="gov-actions"><button type="button" data-gov-action="edit">编辑</button><button type="button" class="gov-danger-text" data-gov-action="delete">删除</button></div>
      </div>
      <div class="gov-value"><strong>${esc(valueOf(metric))}</strong> ${esc(labelUnit(metric))} <small>实库参考值</small></div>
      <p class="gov-definition">${esc(metric.business_definition)}</p>
      <dl class="gov-facts"><dt>负责部门</dt><dd>${esc(metric.department_owner)}</dd><dt>别名</dt><dd>${esc(metric.aliases.join('、') || '无')}</dd>
        <dt>默认时间字段</dt><dd><code>${esc(metric.default_time_field)}</code></dd>
        <dt>观测日支持</dt><dd>${metric.as_of_mode === 'current_only' ? '仅支持默认观测日（current_only）' : '支持历史观测日（point_in_time）'}</dd>
        ${metric.spans_entities ? '<dt>跨实体口径</dt><dd>是（spans_entities）</dd>' : ''}
        ${conflict ? `<dt>冲突口径</dt><dd>${esc(conflict)}</dd>` : ''}
        ${metric.metric_type === 'composite' ? `<dt>计算方式</dt><dd>${esc(compositionText(metric, all))}</dd>` : ''}</dl>
      ${metric.clarify_note ? `<h4>时间/口径澄清备注</h4><p class="gov-calculation-notes">${esc(metric.clarify_note)}</p>` : ''}
      ${metric.calculation_notes ? `<h4>口径注意事项</h4><p class="gov-calculation-notes">${esc(metric.calculation_notes)}</p>` : ''}
      ${sqlDetails('查看编译后的只读 SQL', metric.compiled_sql)}
    </section>`;
  }

  function compositionText(metric, all) {
    const name = id => all.get(id)?.name || id;
    if (metric.compose_mode === 'ratio') return `${name(metric.numerator_id)} ÷ ${name(metric.denominator_id)}`;
    if (metric.compose_mode === 'formula') return metric.formula.replace(/\{([a-z][a-z0-9_]{1,63})\}/g, (_, id) => name(id));
    return '按登记的明细 SQL 计算';
  }

  function short(text, length) {
    return text.length > length ? text.slice(0, length - 1) + '…' : text;
  }

  function marker(id, color) {
    return `<marker id="${id}" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto" markerUnits="userSpaceOnUse"><path d="M0,0 L8,4 L0,8 Z" fill="${color}"/></marker>`;
  }

  function renderLineage(metric, all) {
    const id = metric.metric_id;
    const related = new Set([id, ...metric.upstream_ids, ...metric.downstream_ids]);
    metric.downstream_ids.forEach(dependent => all.get(dependent)?.upstream_ids.forEach(parent => related.add(parent)));
    const items = [...related].map(key => all.get(key)).filter(Boolean);
    const physical = new Map(state.data.physical_tables.map(item => [item.table_name, item.name]));
    const sources = new Map();
    for (const item of items) {
      const tables = item.sql_tables || item.primary_tables;
      for (const name of tables) {
        if (!sources.has(name)) sources.set(name, {id: name, name: physical.get(name) || name});
      }
    }
    const columns = [[...sources.values()], items.filter(m => m.metric_type === 'atomic'),
      items.filter(m => m.metric_type === 'composite')];
    const start = [16, 283, 550];
    const width = 206;
    const height = Math.max(150, ...columns.map(column => column.length * 59 + 48));
    const positions = new Map();
    const nodes = columns.map((column, col) => column.map((item, row) => {
      const key = item.metric_id || item.id;
      const x = start[col];
      const y = 38 + row * 59;
      positions.set(key, {x, y, col});
      const control = col ? ` tabindex="0" role="button" aria-label="查看${esc(item.name)}" data-select-metric="${esc(key)}"` : '';
      return `<g class="gov-lnode gov-lnode-${col}${key === id ? ' is-selected' : ''}" transform="translate(${x} ${y})"${control}>
        <title>${esc(item.name)} · ${esc(key)}</title>
        <rect width="${width}" height="45" rx="7"/>
        <text x="10" y="18">${esc(short(item.name, 15))}</text><text x="10" y="33" class="gov-svg-id">${esc(short(key, 29))}</text>
      </g>`;
    }).join('')).join('');
    const lines = [];
    const line = (source, target, label, contextual = false) => {
      const from = positions.get(source);
      const to = positions.get(target);
      if (!from || !to) return;
      const same = from.col === to.col;
      const x1 = from.x + width;
      const x2 = same ? to.x + width : to.x;
      const y1 = from.y + 21;
      const y2 = to.y + 22;
      const curve = same ? x1 + 35 : x1 + (x2 - x1) / 2;
      const labelX = same ? curve + 8 : x2 - 28;
      const labelY = same ? (y1 + y2) / 2 - 5 : y2 - 6;
      lines.push(`<g class="gov-lline${contextual ? ' contextual' : ''}${source === id || target === id ? ' focused' : ''}">
        <path d="M${x1} ${y1} C${curve} ${y1},${curve} ${y2},${x2} ${y2}" marker-end="url(#gov-lineage-arrow)"/>
        ${label ? `<text x="${labelX}" y="${labelY}" text-anchor="middle">${label}</text>` : ''}</g>`);
    };
    for (const item of items) {
      const key = item.metric_id;
      if (item.metric_type === 'atomic') {
        for (const name of item.sql_tables || item.primary_tables) line(name, key, '');
      } else {
        for (const parent of new Set(item.depends_on)) {
          const label = item.compose_mode === 'formula' ? '公式' : item.compose_mode === 'custom_sql' ? '业务依赖'
            : [item.numerator_id === parent ? '分子' : '', item.denominator_id === parent ? '分母' : ''].filter(Boolean).join(' / ');
          line(parent, key, label);
        }
        if (item.compose_mode === 'custom_sql') {
          const inherited = new Set(item.depends_on.flatMap(parent => all.get(parent)?.root_tables || []));
          for (const name of item.sql_tables || item.primary_tables) {
            if (!inherited.has(name)) line(name, key, '明细', true);
          }
        }
      }
    }
    return `<div class="gov-lineage-scroll"><svg class="gov-lineage" viewBox="0 0 825 ${height}" width="825" height="${height}" role="group" aria-label="物理表、原子指标与复合指标血缘图">
      <defs>${marker('gov-lineage-arrow', '#748bb0')}</defs>
      ${['物理表', '原子指标', '复合指标'].map((title, col) => `<text x="${start[col]}" y="22" class="gov-column-label">${title}</text>`).join('')}
      ${lines.join('')}${nodes}
    </svg></div>`;
  }


  function modal(title, subtitle, content) {
    dialog.innerHTML = `<div class="gov-dialog-header"><div><h3 id="v2-dialog-title">${esc(title)}</h3>
      ${subtitle ? `<p class="muted">${esc(subtitle)}</p>` : ''}</div>
      <button type="button" data-dialog-action="close" aria-label="关闭弹窗">×</button></div>${content}`;
    if (!dialog.open) dialog.showModal();
  }

  function editorInput(label, key, value, attrs = '') {
    return `<label>${label}<input data-input="${key}" value="${esc(value)}" ${attrs}></label>`;
  }

  function editorArea(label, key, value, attrs = '', classes = '') {
    return `<label class="${classes}">${label}<textarea data-input="${key}" ${attrs}>${esc(value)}</textarea></label>`;
  }

  function editorSelect(label, key, choices, classes = '') {
    return `<label class="${classes}">${label}<select data-input="${key}" required>${choices}</select></label>`;
  }

  function openEditor(metric) {
    const source = metric?.source_table || state.data.physical_tables[0]?.table_name || '';
    editor = {id: metric?.metric_id, revision: catalog().revision, preview: null, draft: {
      metric_id: '', name: '', aliases: '', metric_type: 'atomic', domain: catalog().domains[0],
      department_owner: '', unit: '笔', answer_type: 'scalar_number', conflict_group: '', business_definition: '',
      calculation_notes: '', as_of_mode: 'point_in_time', spans_entities: false, clarify_note: '',
      source_table: source, aggregation: 'COUNT', measure_expr: '*', base_where: '', custom_sql: '',
      compose_mode: 'ratio', formula: '', numerator_id: '', denominator_id: '',
      ...metric, aliases: metric?.aliases.join('，') || '', base_where: metric?.base_where?.join('\n') || '',
      as_of_mode: metric?.as_of_mode || 'point_in_time', spans_entities: Boolean(metric?.spans_entities),
      clarify_note: metric?.clarify_note || '',
      default_time_field: metric?.default_time_field || temporalFields(source)[0]?.id || '',
      time_table: metric?.default_time_field.split('.')[0] || source,
      extra_tables: metric?.primary_tables.filter(name => name !== source && name !== metric?.default_time_field.split('.')[0]) || [],
      depends_on: metric?.depends_on?.slice() || []
    }};
    const d = editor.draft;
    modal(metric ? '编辑指标' : '新建指标', metric?.name || '填写口径后，可先试算，再保存生效。', `
      <form id="v2-editor-form">
        <div class="gov-dialog-body">
          <div class="gov-form-grid">
            ${editorSelect('指标类型', 'metric_type', option('atomic', '原子指标', d.metric_type) + option('composite', '复合指标', d.metric_type))}
            ${editorInput('指标 ID', 'metric_id', d.metric_id, 'required maxlength="64" pattern="[a-z][a-z0-9_]{1,63}" placeholder="如 loan_funded_count" ' + (editor.id ? 'readonly' : ''))}
            ${editorInput('中文名称', 'name', d.name, 'required maxlength="200"')}
            ${editorInput('别名（逗号分隔）', 'aliases', d.aliases, 'placeholder="如 放款量，放款笔数"')}
            ${editorSelect('业务域', 'domain', catalog().domains.map(domain => option(domain, domain, d.domain)).join(''))}
            ${editorInput('负责部门', 'department_owner', d.department_owner, 'required maxlength="200"')}
            ${editorInput('单位', 'unit', d.unit, 'required maxlength="32" placeholder="如 笔、元、%"')}
            ${editorSelect('答案类型', 'answer_type', option('scalar_number', '数值', d.answer_type) + option('scalar_rate', '百分比', d.answer_type))}
            ${editorSelect('观测日支持', 'as_of_mode', option('point_in_time', '支持历史观测日（point_in_time）', d.as_of_mode) + option('current_only', '仅支持默认观测日（current_only）', d.as_of_mode))}
            <label class="gov-checkbox"><span>跨实体口径（spans_entities）</span><input type="checkbox" data-input="spans_entities"${d.spans_entities ? ' checked' : ''}></label>
            <label class="gov-wide">冲突口径组<select data-input="conflict_group">${conflictOptions(d.conflict_group || '', true)}</select></label>
            ${editorArea('业务定义', 'business_definition', d.business_definition, 'required maxlength="4000" rows="3"', 'gov-wide')}
            ${editorArea('口径注意事项（选填）', 'calculation_notes', d.calculation_notes, 'maxlength="4000" rows="4"', 'gov-wide')}
            ${editorArea('时间/口径澄清备注（选填，命中时交模型决定是否追问）', 'clarify_note', d.clarify_note, 'maxlength="4000" rows="2"', 'gov-wide')}
          </div>
          <div id="v2-editor-mode"></div>
          <div id="v2-preview-result" aria-live="polite"></div>
        </div>
        <div class="gov-dialog-footer">
          <button type="button" data-dialog-action="close">取消</button>
          <button type="button" data-dialog-action="preview">试算 SQL（不保存）</button>
          <button type="submit" class="gov-primary">保存生效</button>
        </div>
      </form>`);
    renderEditorMode();
    $('[data-input="name"]', dialog).focus();
  }

  function temporalFields(tableName) {
    const table = state.data.physical_tables.find(item => item.table_name === tableName);
    return (table?.columns || []).filter(field => field.status !== 'sensitive' &&
      (field.time_role === 'business' || (!field.time_role && /^(日期|时间戳|月份)/.test(field.unit_or_enum)))).map(field => ({
      id: `${tableName}.${field.column}`, name: `${field.description}（${field.column}）`
    }));
  }

  function tableOptions(selected) {
    return state.data.physical_tables.map(item => option(item.table_name, `${item.name} · ${item.table_name}`, selected)).join('');
  }

  function measureFields(tableName) {
    const columns = state.data.physical_tables.find(item => item.table_name === tableName)?.columns || [];
    return columns.filter(field => field.status !== 'sensitive').map(field =>
      `<button type="button" class="gov-chip" data-insert="measure_expr" data-value="${esc(field.column)}" title="${esc(field.description)}">${esc(field.column)}</button>`
    ).join('');
  }

  function choicesForDependencies() {
    return catalog().metrics.filter(metric => metric.metric_id !== editor.id);
  }

  function editorTables(d) {
    const anchor = d.metric_type === 'atomic' ? d.source_table : d.time_table;
    return `<details class="gov-optional"><summary>补充涉及的物理表</summary><div class="gov-picker-list">
      ${state.data.physical_tables.filter(item => item.table_name !== anchor).map(item =>
        `<label class="gov-check"><input type="checkbox" data-extra-table="${esc(item.table_name)}" ${d.extra_tables.includes(item.table_name) ? 'checked' : ''}>${esc(item.name)}</label>`
      ).join('')}
    </div></details>`;
  }

  function renderEditorMode() {
    const d = editor.draft;
    const atomic = d.metric_type === 'atomic';
    const tableName = atomic ? d.source_table : d.time_table;
    const times = temporalFields(tableName);
    const previousColumn = state.data.physical_tables.find(item => item.table_name === tableName)?.columns
      .find(field => field.status !== 'sensitive' && tableName + '.' + field.column === d.default_time_field);
    if (previousColumn && !times.some(field => field.id === d.default_time_field)) {
      times.push({id: d.default_time_field, name: previousColumn.description + '（' + previousColumn.column + '）'});
    }
    if (!times.some(field => field.id === d.default_time_field)) d.default_time_field = times[0]?.id || '';
    const dateField = editorSelect('默认时间字段', 'default_time_field', times.length
      ? times.map(field => option(field.id, field.name, d.default_time_field)).join('') : option('', '该表没有时间字段'));
    const timeTable = atomic ? editorSelect('主事实表', 'source_table', tableOptions(tableName))
      : editorSelect('时间归属表', 'time_table', tableOptions(tableName));
    const modes = atomic ? [
      ['COUNT', '计数 COUNT'], ['COUNT_DISTINCT', '去重计数 COUNT_DISTINCT'], ['SUM', '求和 SUM'], ['AVG', '平均值 AVG'],
      ['CUSTOM_SQL', '自定义只读 SQL']
    ] : [['ratio', '比值型 · 分子 ÷ 分母'], ['formula', '公式型 · 四则运算'], ['custom_sql', '自定义只读 SQL']];
    const calc = atomic ? 'aggregation' : 'compose_mode';
    let fields;
    if (atomic) {
      fields = d.aggregation === 'CUSTOM_SQL'
        ? editorArea('自定义只读 SQL', 'custom_sql', d.custom_sql, 'required rows="5" maxlength="30000" spellcheck="false"')
        : `${editorInput('度量表达式', 'measure_expr', d.measure_expr, 'required maxlength="2000" placeholder="如 * 或 disbursed_amount"')}
           <details class="gov-optional"><summary>插入当前表的非敏感字段</summary><div class="gov-chips">${measureFields(d.source_table)}</div></details>
           ${editorArea('固定过滤条件（每行一条）', 'base_where', d.base_where, 'rows="3" placeholder="如 loan_status = \'disbursed\'"')}`;
    } else if (d.compose_mode === 'ratio') {
      const references = (selected, hint) => option('', hint, selected) + choicesForDependencies().map(metric =>
        option(metric.metric_id, `${metric.name} · ${metric.metric_id}`, selected)).join('');
      fields = `<div class="gov-form-grid">
          ${editorSelect('分子指标', 'numerator_id', references(d.numerator_id, '选择分子'))}
          ${editorSelect('分母指标', 'denominator_id', references(d.denominator_id, '选择分母'))}
        </div><p class="gov-formula-preview" id="v2-formula-preview" role="status"></p>`;
    } else if (d.compose_mode === 'formula') {
      fields = `${editorArea('指标公式', 'formula', d.formula, 'required rows="3" maxlength="4000" placeholder="{metric_id} / NULLIF({metric_id}, 0)" spellcheck="false"')}
        <details class="gov-optional" open><summary>选择原子指标插入公式</summary><div class="gov-chips">
          ${choicesForDependencies().filter(metric => metric.metric_type === 'atomic').map(metric =>
            `<button type="button" class="gov-chip" data-insert="formula" data-value="${esc(metric.metric_id)}" title="${esc(metric.metric_id)}">${esc(metric.name)}</button>`
          ).join('')}
        </div></details><p id="v2-formula-preview" class="gov-formula-preview" role="status"></p>`;
    } else {
      fields = `${editorArea('自定义只读 SQL', 'custom_sql', d.custom_sql, 'required rows="5" maxlength="30000" spellcheck="false"')}
        <details class="gov-optional" open><summary>填写业务依赖（至少一项）</summary><div class="gov-picker-list">
          ${choicesForDependencies().map(metric =>
            `<label class="gov-check"><input type="checkbox" data-dependency="${esc(metric.metric_id)}" ${d.depends_on.includes(metric.metric_id) ? 'checked' : ''}>${esc(metric.name)}</label>`
          ).join('')}</div></details>`;
    }
    $('#v2-editor-mode', dialog).innerHTML = `<div class="gov-method">
      <h4>计算口径</h4><div class="gov-form-grid">${timeTable}${dateField}
        ${editorSelect(atomic ? '聚合方式' : '组合模式', calc, modes.map(([key, title]) => option(key, title, d[calc])).join(''), 'gov-wide')}
      </div>${fields}${editorTables(d)}</div>`;
    updateFormulaPreview();
  }

  const formulaIds = formula => [...new Set([...formula.matchAll(/\{([a-z][a-z0-9_]{1,63})\}/g)].map(match => match[1]))];

  function updateFormulaPreview() {
    const output = $('#v2-formula-preview', dialog);
    if (!output) return;
    const d = editor.draft;
    if (d.compose_mode === 'ratio') {
      const index = byMetric();
      output.textContent = `${index.get(d.numerator_id)?.name || '选择分子'} ÷ ${index.get(d.denominator_id)?.name || '选择分母'}`;
    } else {
      const names = formulaIds(d.formula).map(id => byMetric().get(id)?.name || id);
      output.textContent = names.length ? `已自动记录依赖：${names.join('、')}` : '插入或输入指标引用后自动记录依赖。';
    }
  }

  function draftPayload(d, index) {
    const common = {
      metric_id: d.metric_id.trim(), name: d.name.trim(), aliases: d.aliases.split(/[,，]/).map(item => item.trim()).filter(Boolean),
      metric_type: d.metric_type, domain: d.domain, department_owner: d.department_owner.trim(), unit: d.unit.trim(),
      answer_type: d.answer_type, conflict_group: d.conflict_group || null, business_definition: d.business_definition.trim(),
      default_time_field: d.default_time_field, calculation_notes: d.calculation_notes.trim(),
      as_of_mode: d.as_of_mode || 'point_in_time', spans_entities: Boolean(d.spans_entities),
      clarify_note: (d.clarify_note || '').trim() || null
    };
    if (d.metric_type === 'atomic') {
      return {...common, primary_tables: [...new Set([d.source_table, ...d.extra_tables])], source_table: d.source_table,
        aggregation: d.aggregation, measure_expr: d.aggregation === 'CUSTOM_SQL' ? d.measure_expr.trim() || '*' : d.measure_expr.trim(),
        base_where: d.base_where.split(/\r?\n/).map(item => item.trim()).filter(Boolean),
        ...(d.aggregation === 'CUSTOM_SQL' ? {custom_sql: d.custom_sql.trim()} : {})
      };
    }
    const mode = d.compose_mode;
    const dependsOn = mode === 'ratio' ? [d.numerator_id, d.denominator_id] : mode === 'formula' ? formulaIds(d.formula) : d.depends_on;
    const inherited = dependsOn.flatMap(id => index.get(id)?.root_tables || []);
    return {...common, primary_tables: [...new Set([d.time_table, ...inherited, ...d.extra_tables])],
      compose_mode: mode, depends_on: dependsOn,
      ...(mode === 'ratio' ? {numerator_id: d.numerator_id, denominator_id: d.denominator_id}
        : mode === 'formula' ? {formula: d.formula.trim()} : {custom_sql: d.custom_sql.trim()})
    };
  }

  function formChanged(event) {
    if (!editor) return;
    const input = event.target;
    if (input.matches('[data-input]')) {
      const key = input.dataset.input;
      editor.draft[key] = input.type === 'checkbox' ? input.checked : input.value;
      if (event.type === 'change' && ['metric_type', 'source_table', 'time_table', 'aggregation', 'compose_mode'].includes(key)) {
        renderEditorMode();
        $(`[data-input="${key}"]`, dialog)?.focus({preventScroll: true});
      } else if (['formula', 'numerator_id', 'denominator_id'].includes(key)) {
        updateFormulaPreview();
      }
    } else if (input.matches('[data-dependency],[data-extra-table]')) {
      const key = input.dataset.dependency ? 'depends_on' : 'extra_tables';
      const id = input.dataset.dependency || input.dataset.extraTable;
      editor.draft[key] = input.checked ? [...new Set([...editor.draft[key], id])] : editor.draft[key].filter(value => value !== id);
    } else {
      return;
    }
    if (editor.preview) {
      editor.preview.abort();
      editor.preview = null;
      setFormBusy(false);
    }
    $('#v2-preview-result', dialog).innerHTML = '';
  }

  function setFormBusy(busy) {
    const form = $('#v2-editor-form', dialog);
    if (!form) return;
    $('[type="submit"]', form).disabled = busy;
    $('[data-dialog-action="preview"]', form).disabled = busy;
  }

  async function runPreview(form) {
    if (!form.reportValidity()) return;
    const context = editor;
    const index = byMetric();
    const draft = draftPayload(context.draft, index);
    const output = $('#v2-preview-result', dialog);
    const controller = new AbortController();
    context.preview = controller;
    setFormBusy(true);
    output.innerHTML = '<p class="loading" role="status">正在实库试算…</p>';
    try {
      const result = await request(metricsUrl + '/preview', {method: 'POST', body: draft, signal: controller.signal});
      if (controller.signal.aborted) return;
      output.innerHTML = `<div class="gov-preview"><strong>实库试算 ${esc(result.formatted_value)} ${esc(labelUnit(draft))}</strong>
        <span>${fmt(result.latency_ms)} 毫秒 · 草稿</span>${sqlDetails('查看编译后的 SQL', result.compiled_sql)}
        <div id="v2-preview-downstream"></div></div>`;
      const rows = result.affected_downstream_values;
      if (rows.length) {
        $('#v2-preview-downstream', dialog).innerHTML = `<h4>下游指标重算对比 · ${rows.length} 项</h4>${table(['指标', '当前值', '重算值'], rows.map(row => [
          `${esc(row.name)}<br><code class="gov-metric-id">${esc(row.metric_id)}</code>`,
          esc(row.before_formatted_value), `<strong>${esc(row.formatted_value)}</strong>`
        ]))}`;
      }
    } catch (error) {
      if (!controller.signal.aborted) output.innerHTML = errorBlock(error);
    } finally {
      if (editor === context && context.preview === controller) {
        context.preview = null;
        setFormBusy(false);
      }
    }
  }

  async function saveEditor() {
    const context = editor;
    const draft = draftPayload(context.draft, byMetric());
    const output = $('#v2-preview-result', dialog);
    dialogBusy = true;
    const controls = [...dialog.querySelectorAll('button,input,select,textarea')].filter(control => !control.disabled);
    controls.forEach(control => { control.disabled = true; });
    output.innerHTML = '<p role="status" class="muted">正在验证并保存指标…</p>';
    try {
      const result = await request(context.id ? `${metricsUrl}/${encodeURIComponent(context.id)}` : metricsUrl,
        {method: context.id ? 'PUT' : 'POST', body: context.id ? {...draft, expected_revision: context.revision} : draft});
      state.selected = result.metric.metric_id;
      state.blocked = null;
      state.filters = {q: '', type: '', domain: '', conflict: ''};
      state.notice = `已保存「${result.metric.name}」${result.affected_downstream.length ? `，并重算 ${result.affected_downstream.length} 个下游指标` : ''}。`;
      await refreshAfterWrite(true);
    } catch (error) {
      output.innerHTML = writeError(error);
    } finally {
      dialogBusy = false;
      controls.forEach(control => { control.disabled = false; });
    }
  }

  function writeError(error) {
    return errorBlock(error) + (error.status === 409
      ? '<button type="button" data-dialog-action="refresh">刷新指标库</button>' : '');
  }

  async function refreshAfterWrite(focusMetric = false) {
    try {
      await refresh();
      dialog.close();
      if (focusMetric && state.view === 'metrics') selectMetric(state.selected, true);
    } catch (error) {
      dialog.close();
      refreshError(error);
    }
  }

  function blockerList(items) {
    return `<ul class="gov-blocker-list">${items.map(item => `<li>${esc(item.name)} <code>${esc(item.metric_id)}</code></li>`).join('')}</ul>`;
  }

  function openDelete(metric) {
    deleteRevision = catalog().revision;
    modal('删除指标', '', `<div class="gov-dialog-body"><p>确定删除 <strong>${esc(metric.name)}</strong>（<code>${esc(metric.metric_id)}</code>）吗？</p>
      <p class="muted">存在下游引用时，系统会拦截删除并列出引用指标。</p><div id="v2-delete-result" aria-live="polite"></div></div>
      <div class="gov-dialog-footer"><button type="button" data-dialog-action="close">取消</button>
      <button type="button" class="gov-danger" data-dialog-action="confirm-delete" data-id="${esc(metric.metric_id)}">确认删除</button></div>`);
  }

  async function confirmDelete(button) {
    const id = button.dataset.id;
    const name = byMetric().get(id)?.name || id;
    const output = $('#v2-delete-result', dialog);
    button.disabled = true;
    dialogBusy = true;
    try {
      await request(`${metricsUrl}/${encodeURIComponent(id)}`, {method: 'DELETE', body: {expected_revision: deleteRevision}});
      state.blocked = null;
      state.notice = `已删除「${name}」。`;
      await refreshAfterWrite();
    } catch (error) {
      if (error.status === 409 && error.blockedBy.length) {
        state.blocked = {id, items: error.blockedBy};
        renderMetricSelection();
        output.innerHTML = `<div class="gov-blocked" role="alert"><strong>${esc(error.message)}</strong>${blockerList(error.blockedBy)}</div>`;
      } else {
        output.innerHTML = writeError(error);
        button.disabled = false;
      }
      return;
    } finally {
      dialogBusy = false;
    }
  }


  function markdownHtml(markdown) {
    const inline = text => esc(text).replace(/`([^`]+)`/g, '<code>$1</code>').replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
    const parts = [];
    let block = [];
    let fence = '';
    let paragraph = [];
    let list = [];
    const flush = () => {
      if (paragraph.length) parts.push(`<p>${inline(paragraph.join(' '))}</p>`);
      if (list.length) parts.push(`<ul>${list.map(item => `<li>${inline(item)}</li>`).join('')}</ul>`);
      paragraph = [];
      list = [];
    };
    for (const line of markdown.split('\n')) {
      const delimiter = line.match(/^(`{3,}|~{3,})(\w*)\s*$/);
      if (fence) {
        if (delimiter && delimiter[1] === fence) {
          parts.push(sqlDetails('展开参考代码', block.join('\n')));
          block = [];
          fence = '';
        } else {
          block.push(line);
        }
      } else if (delimiter) {
        flush();
        fence = delimiter[1];
      } else if (/^#{1,6} /.test(line)) {
        flush();
        const match = line.match(/^(#+) (.*)/);
        const level = Math.min(6, match[1].length + 2);
        parts.push(`<h${level}>${inline(match[2])}</h${level}>`);
      } else if (/^[-*] /.test(line)) {
        if (paragraph.length) flush();
        list.push(line.slice(2));
      } else if (line.trim()) {
        if (list.length) flush();
        paragraph.push(line.trim());
      } else {
        flush();
      }
    }
    flush();
    if (block.length) parts.push(sqlDetails('展开参考代码', block.join('\n')));
    return parts.join('');
  }

  async function openExport() {
    modal('导出给 Claude', '正在生成最新的业务指标手册…', '<div class="loading" role="status">读取目录版本与实库参考值</div>');
    const pending = dialog.querySelector('.loading');
    try {
      const data = await request(metricsUrl + '/export');
      if (!dialog.open || !pending.isConnected) return;
      modal('导出给 Claude', `${data.metric_count} 项指标 · Revision ${data.revision}`, `
        <div class="gov-dialog-body"><p>下载后，将 Markdown 放入桌面交接文件夹，即可交给 Claude 出题。</p>
          <article class="gov-document" aria-label="Markdown 文档预览">${markdownHtml(data.markdown)}</article>
          <p id="v2-copy-status" role="status"></p></div>
        <div class="gov-dialog-footer"><button type="button" data-dialog-action="close">关闭</button>
          <button type="button" id="v2-sync-markdown">同步到仓库</button>
          <button type="button" id="v2-copy-markdown">复制全文</button><button type="button" class="gov-primary" id="v2-download-markdown">一键下载 .md 文件</button></div>`);
      $('#v2-download-markdown', dialog).addEventListener('click', () => {
        const url = URL.createObjectURL(new Blob([data.markdown], {type: 'text/markdown;charset=utf-8'}));
        const link = document.createElement('a');
        link.href = url;
        link.download = data.filename;
        link.click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
      });
      $('#v2-copy-markdown', dialog).addEventListener('click', () => copyMarkdown(data.markdown));
      const sync = $('#v2-sync-markdown', dialog);
      const status = $('#v2-copy-status', dialog);
      sync.addEventListener('click', async () => {
        sync.disabled = true;
        try {
          const written = await request(metricsUrl + '/export', {method: 'POST'});
          status.textContent = `已同步 Revision ${written.revision} 到仓库。`;
        } catch (error) {
          status.textContent = error.message;
        } finally {
          sync.disabled = false;
        }
      });
    } catch (error) {
      if (dialog.open && pending.isConnected) pending.outerHTML = errorBlock(error);
    }
  }

  async function copyMarkdown(markdown) {
    const status = $('#v2-copy-status', dialog);
    try {
      await navigator.clipboard.writeText(markdown);
      status.textContent = '已复制完整 Markdown。';
    } catch (_) {
      const fallback = document.createElement('textarea');
      fallback.value = markdown;
      fallback.readOnly = true;
      fallback.className = 'gov-copy-fallback';
      status.replaceChildren(fallback);
      fallback.select();
      if (document.execCommand?.('copy')) {
        status.textContent = '已复制完整 Markdown。';
      } else {
        fallback.className = '';
        fallback.setAttribute('aria-label', '完整 Markdown，可手动复制');
        status.prepend('请复制已选中的全文。');
      }
    }
  }

  const relationStyles = {
    foreign_key_1n: {color: '#a94a30', short: 'FK', name: '外键关系'},
    semantic_link: {color: '#067467', short: '语义', name: '语义关系'},
    scd2_temporal: {color: '#7544a6', short: 'SCD2', name: 'SCD2 拉链'},
    dws_aggregation: {color: '#4f6d87', short: 'DWS', name: 'DWS 汇总'}
  };

  function graphData() {
    const graph = ontology.graph;
    const {domain, relation} = state.graph;
    const focal = new Set(graph.nodes.filter(node => !domain || node.domain_id === domain).map(node => node.id));
    // 每条物理外键只占一个视觉位置，详情可切换到同一关系的 N:1 方向。
    const edges = graph.edges.filter(edge => (!edge.inverse_id || edge.cardinality !== 'N:1') &&
      (!relation || edge.relation_kind === relation) && (focal.has(edge.source) || focal.has(edge.target)));
    const visible = new Set([...focal, ...edges.flatMap(edge => [edge.source, edge.target])]);
    return {focal, edges, nodes: graph.nodes.filter(node => visible.has(node.id)), domains: graph.domains};
  }

  function graphLayout(data) {
    const groups = data.domains.map(domain => ({...domain, nodes: data.nodes.filter(node => node.domain_id === domain.domain_id)}))
      .filter(group => group.nodes.length);
    const cols = Math.min(4, groups.length || 1);
    const width = 242;
    const height = 58;
    const positions = new Map();
    let y = 14;
    let zones = '';
    for (let i = 0; i < groups.length; i += cols) {
      const row = groups.slice(i, i + cols);
      const rowHeight = Math.max(...row.map(group => group.nodes.length)) * (height + 9) + 40;
      row.forEach((group, col) => {
        const x = 14 + col * (width + 14);
        const color = /^#[0-9a-f]{6}$/i.test(group.color) ? group.color : '#54748a';
        zones += `<rect class="gov-zone" x="${x}" y="${y}" width="${width}" height="${rowHeight}" rx="12" style="--domain:${color}"/>
          <text class="gov-zone-title" x="${x + 12}" y="${y + 22}" style="--domain:${color}">${esc(group.name)}</text>`;
        group.nodes.forEach((node, index) => positions.set(node.id, {
          x: x + 12, y: y + 33 + index * (height + 9), width: width - 28, height, color
        }));
      });
      y += rowHeight + 15;
    }
    return {positions, zones, width: cols * (width + 14) + 14, height: y};
  }

  function edgePath(edge, positions, offset) {
    const from = positions.get(edge.source);
    const to = positions.get(edge.target);
    if (from === to) {
      const x = from.x + from.width;
      const y = from.y + from.height / 2;
      const bend = 28 + Math.max(0, offset);
      return {path: `M${x} ${y - 9} C${x + bend} ${y - 16},${x + bend} ${y + 16},${x} ${y + 9}`, x: x + bend, y};
    }
    const dx = to.x - from.x;
    const sameColumn = dx === 0;
    const fromRight = dx >= 0;
    const targetRight = sameColumn || dx < 0;
    const startX = from.x + (fromRight ? from.width : 0);
    const endX = to.x + (targetRight ? to.width : 0);
    const startY = from.y + from.height / 2 + offset;
    const endY = to.y + to.height / 2 + offset;
    const control = sameColumn ? 25 + offset : Math.max(17, Math.abs(endX - startX) * .52);
    const a = startX + (fromRight ? control : -control);
    const b = endX + (targetRight ? control : -control);
    return {
      path: `M${startX} ${startY} C${a} ${startY},${b} ${endY},${endX} ${endY}`,
      x: (startX + endX + 3 * (a + b)) / 8, y: (startY + endY) / 2 - 5
    };
  }

  function ontologySvg(data, layout) {
    const {positions, zones} = layout;
    const labels = new Map(data.nodes.map(node => [node.id, node.name]));
    const pairs = new Map();
    const occupied = [];
    const lines = data.edges.map(edge => {
      const kind = relationStyles[edge.relation_kind];
      const key = [edge.source, edge.target].sort().join('|');
      const lane = pairs.get(key) || 0;
      pairs.set(key, lane + 1);
      const offset = lane * 6 - 5;
      const {path, x, y} = edgePath(edge, positions, offset);
      const crowded = occupied.some(point => Math.abs(point.x - x) < 35 && Math.abs(point.y - y) < 16);
      if (!crowded) occupied.push({x, y});
      const description = `${labels.get(edge.source)} → ${labels.get(edge.target)} · ${kind.name}`;
      return `<g class="gov-oedge ${edge.relation_kind}${crowded ? ' label-crowded' : ''}" data-graph-edge="${esc(edge.id)}"
        role="button" tabindex="0" aria-label="${esc(description)}" style="--edge:${kind.color}">
        <title>${esc(edge.label)} · ${esc(kind.name)}</title><path d="${path}" class="gov-edge-hit"/>
        <path d="${path}" class="gov-edge-line" marker-end="url(#gov-arrow-${edge.relation_kind})"/>
        <text x="${x}" y="${y}" class="gov-edge-label" text-anchor="middle">${kind.short}</text></g>`;
    }).join('');
    const cards = data.nodes.map(node => {
      const {x, y, width, height, color} = positions.get(node.id);
      return `<g class="gov-onode${data.focal.has(node.id) ? '' : ' neighbor-domain'}" data-graph-node="${esc(node.id)}" transform="translate(${x} ${y})"
        style="--domain:${color}" tabindex="0" role="button" aria-label="${esc(node.name)}，${fmt(node.row_count)} 行，${node.shacl_passed ? '校验通过' : '存在违例'}">
        <title>${esc(node.name)} · ${esc(node.table)} · ${fmt(node.row_count)} 行</title>
        <rect class="gov-onode-body" width="${width}" height="${height}" rx="8"/>
        <path d="M2 9 V${height - 9}" stroke="${color}" stroke-width="4" stroke-linecap="round"/>
        <text x="12" y="19" class="gov-onode-name">${esc(short(node.name, 11))}</text>
        <text x="12" y="36" class="gov-svg-id">${esc(short(node.table, 27))}</text>
        <text x="12" y="51" class="gov-onode-rows">${fmt(node.row_count)} 行</text>
        <rect x="${width - 47}" y="8" width="39" height="17" rx="5" class="gov-svg-check ${node.shacl_passed ? 'pass' : 'fail'}"/>
        <text x="${width - 27}" y="20" text-anchor="middle" class="gov-svg-check-text ${node.shacl_passed ? 'pass' : 'fail'}">${node.shacl_passed ? '通过' : '违例'}</text>
      </g>`;
    }).join('');
    return `<svg id="v2-ontology-svg" viewBox="0 0 ${layout.width} ${layout.height}" role="group" aria-label="借贷数仓的交互式本体关系图">
      <defs>${Object.entries(relationStyles).map(([kind, style]) => marker('gov-arrow-' + kind, style.color)).join('')}</defs>
      <g class="gov-zone-layer">${zones}</g><g class="gov-edge-layer">${lines}</g><g class="gov-node-layer">${cards}</g>
    </svg>`;
  }

  function renderOntology() {
    const {nodes, domains, edges, validation_summary: summary} = ontology.graph;
    const filters = state.graph;
    const stats = Object.keys(fieldStatus).map(status =>
      tag(`${fieldStatus[status]} ${nodes.reduce((sum, node) => sum + node.field_stats[status], 0)}`, status)
    ).join(' ');
    const selectedMetric = filters.metric && byMetric().get(filters.metric);
    const metricOptions = option('', '选择指标', filters.metric) + catalog().metrics.map(metric =>
      option(metric.metric_id, `${metric.name} · ${metric.metric_id}`, filters.metric)).join('');
    const data = graphData();
    const layout = graphLayout(data);
    root.innerHTML = `<div class="gov-stack" data-gov-loaded>
      <section class="gov-panel gov-workspace-heading">
        <div class="gov-heading-row"><div><h3>本体与关系图谱</h3><p class="muted">扫描 SQLite 中的表、字段与外键可核对 OBDA 映射。在图谱中选择实体或关系即可维护业务语义。</p></div>
          ${tag(`Rev #${ontology.revision}`, 'gov-pass')}</div>
        <div class="gov-actions gov-ontology-toolbar" role="group" aria-label="本体维护操作">
          <button type="button" data-gov-action="discover">扫描物理表同步发现</button>
          <button type="button" data-gov-action="create-relation">＋ 新增语义关系</button>
          <button type="button" data-gov-action="create-rule">＋ 新增 SHACL 规则</button>
          <button type="button" class="gov-primary" data-gov-action="validate">现场运行全库 SHACL 校验</button>
        </div>
        <div class="gov-kpis gov-graph-kpis">${kpi('本体业务类', nodes.length)}${kpi('映射字段', nodes.reduce((sum, node) => sum + node.field_count, 0))}
          ${kpi('物理外键', ontology.drift.mapped_fk_count)}${kpi('语义关系', edges.filter(edge => !edge.is_physical_fk).length)}
          ${kpi('SHACL 规则', summary.check_count)}
          ${kpi('实库校验', summary.ok ? '通过' : `${summary.violation_count} 条违例`, summary.ok ? 'gov-pass' : 'gov-fail')}</div>
        <div class="gov-graph-status"><span class="gov-chips">${stats}</span>
          <span class="muted">上次用时 ${fmt(summary.latency_ms)} 毫秒</span></div>
        <div id="v2-validation-status" aria-live="polite">${ontology.validation?.error ? errorBlock(ontology.validation.error) : ''}${filters.validationNotice ? `<p class="${summary.ok ? 'gov-success' : 'gov-error'}">${esc(filters.validationNotice)}</p>` : ''}</div>
      </section>
      <section class="gov-panel gov-relationship-panel">
        <div class="gov-graph-filters gov-filters">
          <label>业务域聚焦<select data-graph-filter="domain">${option('', '全部业务域', filters.domain)}${domains.map(domain => option(domain.domain_id, domain.name, filters.domain)).join('')}</select></label>
          <label>关系类型<select data-graph-filter="relation">${option('', '全部关系', filters.relation)}${Object.entries(relationStyles).map(([id, kind]) =>
              option(id, kind.name, filters.relation)).join('')}</select></label>
          <label>关联指标高亮<select data-graph-filter="metric">${metricOptions}</select></label>
        </div>
        <div class="gov-graph-meta"><div class="gov-legend">${Object.entries(relationStyles).map(([kind, style]) =>
          `<span class="${kind}" style="--edge:${style.color}"><i></i>${style.name}</span>`).join('')}</div>
          ${selectedMetric ? `<span class="muted">${esc(selectedMetric.name)}涉及 ${nodes.filter(node => node.metric_ids.includes(filters.metric)).length} 个业务类</span>` : ''}</div>
        <div class="gov-graph-layout">
          <div class="gov-canvas">
            <div class="gov-canvas-tools" role="group" aria-label="图谱视角">
              <button type="button" aria-label="放大图谱" data-gov-action="zoom-in">＋</button>
              <button type="button" aria-label="缩小图谱" data-gov-action="zoom-out">−</button>
              <button type="button" data-gov-action="reset-view">重置视角</button></div>
            ${ontologySvg(data, layout)}
            <p class="gov-pan-hint">拖动空白平移 · 滚轮缩放</p>
          </div>
          <div class="gov-graph-detail" id="v2-graph-detail" aria-label="本体关系详情"></div>
        </div>
      </section>
      <details id="v2-ontology-sources" class="gov-panel gov-advanced"${$('#v2-ontology-sources')?.open ? ' open' : ''}>
        <summary>查看当前修订的 OWL、OBDA 和 SHACL 源码</summary>
        ${[['turtle', 'OWL Turtle'], ['obda_json', 'OBDA JSON'], ['shacl_turtle', 'SHACL Turtle']].map(([key, label]) => {
          const source = ontology.sources?.[key];
          const contents = typeof source === 'string' ? source : JSON.stringify(source, null, 2);
          return `<details id="v2-source-${key}"${$(`#v2-source-${key}`)?.open ? ' open' : ''}>
            <summary>${label}</summary><pre><code>${esc(contents ?? '接口未返回源码。')}</code></pre></details>`;
        }).join('')}
      </details></div>`;
    const svg = $('#v2-ontology-svg');
    filters.initialBox = {x: 0, y: 0, w: layout.width, h: layout.height};
    if (filters.box) setViewBox(svg, filters.box);
    bindCanvas(svg);
    renderGraphDetail();
    applyGraphFocus();
  }

  function timeMetaSummary(field) {
    if (!field.time_role && !field.clarify_note) return '';
    const bits = [];
    if (field.time_role) {
      bits.push(field.time_role === 'business' ? '业务时间' : '技术时间');
    }
    if (field.time_grain) bits.push(field.time_grain);
    if (field.clarify_candidate) bits.push('可追问');
    const aliases = field.time_aliases?.length ? `<div>别名：${esc(field.time_aliases.join('、'))}</div>` : '';
    const note = field.clarify_note ? `<div>澄清备注：${esc(field.clarify_note)}</div>` : '';
    return `<div class="muted">${bits.map(item => tag(item)).join(' ')}${aliases}${note}</div>`;
  }

  function fieldRows(fields, maintain = false) {
    return table(['字段', '业务说明', '类型', '状态', ...(maintain ? ['操作'] : [])], fields.map(field => [
      `<code>${esc(field.column)}</code>`, esc(field.description) + timeMetaSummary(field), esc(field.type),
      tag(fieldStatus[field.status], field.status) +
        (field.replaced_by ? `<div>替代字段 <code>${esc(field.replaced_by)}</code></div>` : ''),
      ...(maintain ? [`<button type="button" class="gov-chip" data-gov-action="edit-field" data-id="${esc(field.column)}">维护</button>`] : [])
    ]));
  }

  function fieldGuidance(node) {
    const {field_relationships: relationships = [], normalization_rules: rules = []} = node;
    if (!relationships.length && !rules.length) return '';
    return `<div class="gov-field-guidance">
      ${relationships.length ? `<section><h4>字段关系与取数注意事项</h4><ul>
        ${relationships.map(item => `<li><strong>${esc(item.title)}</strong>
          <p>${item.fields.map(field => `<code>${esc(field)}</code>`).join('、')}</p>
          <p>${esc(item.rule || item.description)}</p></li>`).join('')}
      </ul></section>` : ''}
      ${rules.length ? `<section><h4>脏枚举清洗规则</h4><ul>
        ${rules.map(item => `<li><strong><code>${esc(item.field)}</code></strong>
          <p>${esc(item.rule)}</p><p>原始值示例 ${item.dirty_examples.map(value => `<code>${esc(value)}</code>`).join('、')}</p>
          <p>${esc(item.note)}</p></li>`).join('')}
      </ul></section>` : ''}
    </div>`;
  }

  function renderGraphDetail() {
    const host = $('#v2-graph-detail');
    const graph = ontology.graph;
    const selection = state.graph;
    const edge = graph.edges.find(item => item.id === selection.edge);
    const node = graph.nodes.find(item => item.id === selection.node);
    if (edge) {
      const kind = relationStyles[edge.relation_kind];
      const getNode = id => graph.nodes.find(item => item.id === id);
      const source = getNode(edge.source);
      const target = getNode(edge.target);
      const fk = edge.foreign_key;
      host.innerHTML = `<h4>关联口径</h4><strong class="gov-edge-title">${esc(source.name)} → ${esc(target.name)}</strong>
        <div class="gov-chips">${tag(fk ? '物理外键' : kind.name)}${tag(edge.cardinality, edge.fanout_risk ? 'gov-warn' : '')}</div>
        <dl class="gov-facts"><dt>关联标签</dt><dd>${esc(edge.label)}</dd>
          ${edge.from_column && edge.to_column ? `<dt>关联字段</dt><dd><code>${esc(edge.from_column)} ＝ ${esc(edge.to_column)}</code></dd>` : ''}
          ${fk ? `<dt>外键连接</dt><dd><code>${esc(fk.from_table)}.${esc(fk.from_column)}</code><br>＝ <code>${esc(fk.to_table)}.${esc(fk.to_column)}</code></dd>
            <dt>实库基数</dt><dd>${esc(edge.physical_cardinality)}${edge.nullable ? '（外键可空）' : ''}</dd>` : ''}
          ${edge.temporal_rule ? `<dt>有效区间</dt><dd><code>${esc(edge.temporal_rule)}</code>
            ${edge.time_field ? `<br>业务日期取自 <code>${esc(edge.time_field)}</code>` : ''}</dd>` : ''}
          <dt>扇出风险</dt><dd>${edge.fanout_risk ? '有' : '无'}</dd>
          ${edge.join_grain ? `<dt>汇总粒度</dt><dd>${esc(edge.join_grain)}</dd>` : ''}</dl>
        <p class="gov-edge-note">${esc(edge.description || edge.fanout_note)}</p>
        <div class="gov-chips gov-maintenance-actions">
          <button type="button" class="gov-chip" data-gov-action="edit-relation">编辑关系说明</button>
          <button type="button" class="gov-chip gov-danger-text" data-gov-action="delete-relation">删除关系</button>
        </div>
        ${edge.inverse_id ? `<button type="button" class="gov-chip" data-gov-action="inverse-edge" data-id="${esc(edge.inverse_id)}">查看反向关系（${edge.cardinality === '1:N' ? 'N:1' : '1:N'}）</button>` : ''}`;
    } else if (node) {
      const fields = node.fields.filter(field => !selection.field || field.status === selection.field);
      const index = byMetric();
      const linked = node.metric_ids.map(id => index.get(id)).filter(Boolean);
      host.innerHTML = `<div class="gov-heading-row"><div><h4>${esc(node.name)}</h4><code>${esc(node.table)}</code></div>
          ${tag(node.shacl_passed ? '校验通过' : '存在违例', node.shacl_passed ? 'gov-pass' : 'gov-fail')}</div>
        <p>${esc(node.description)}</p><p class="muted">${fmt(node.row_count)} 行 · ${node.field_count} 字段 · 默认业务时间 ${node.default_time_field ? `<code>${esc(node.default_time_field)}</code>` : '无（需点名或按备注澄清）'}</p>
        <button type="button" class="gov-chip" data-gov-action="edit-class">编辑实体语义</button>
        ${fieldGuidance(node)}
        <div class="gov-chips gov-field-filter" role="group" aria-label="字段状态">
          ${Object.entries({'': '全部', ...fieldStatus}).map(([status, label]) =>
            `<button type="button" class="gov-chip" data-gov-action="field-filter" data-id="${status}" aria-pressed="${selection.field === status}">${label}</button>`).join('')}
        </div>${fields.length ? fieldRows(fields, true) : '<p class="gov-empty">没有此状态的字段。</p>'}
        <details class="gov-node-rules" open><summary>SHACL 校验规则 · ${rulesFor(node).length} 项</summary>
          <ul>${rulesFor(node).map(renderRule).join('')}</ul></details>
        <h4>关联指标</h4><div class="gov-chips">${linked.map(metricLink).join('') || '<span class="muted">暂无关联指标</span>'}</div>`;
    } else {
      host.innerHTML = '<div class="gov-graph-empty"><h4>业务对象与关系详情</h4><p>点击图谱上的表，查看业务释义、字段和校验规则。点击连线，核对关联方式。</p></div>';
    }
  }

  function applyGraphFocus() {
    const svg = $('#v2-ontology-svg');
    if (!svg) return;
    const {hover, edge, node, metric} = state.graph;
    const graph = ontology.graph;
    const active = hover || (edge ? {edge} : node ? {node} : null);
    const litNodes = new Set();
    const litEdges = new Set();
    const visibleEdges = new Set([...svg.querySelectorAll('[data-graph-edge]')].map(item => item.dataset.graphEdge));
    if (active?.node) {
      litNodes.add(active.node);
      for (const link of graph.edges) {
        if (visibleEdges.has(link.id) && (link.source === active.node || link.target === active.node)) {
          litNodes.add(link.source);
          litNodes.add(link.target);
          litEdges.add(link.id);
        }
      }
    } else if (active?.edge) {
      const link = graph.edges.find(item => item.id === active.edge);
      if (link) {
        litNodes.add(link.source);
        litNodes.add(link.target);
        litEdges.add(link.inverse_id && link.cardinality === 'N:1' ? link.inverse_id : link.id);
      }
    }
    const metricNodes = new Set(graph.nodes.filter(item => metric && item.metric_ids.includes(metric)).map(item => item.id));
    svg.querySelectorAll('[data-graph-node]').forEach(item => {
      const id = item.dataset.graphNode;
      item.classList.toggle('is-dim', active ? !litNodes.has(id) : Boolean(metric && !metricNodes.has(id)));
      item.classList.toggle('is-linked', litNodes.has(id));
      item.classList.toggle('is-metric', metricNodes.has(id));
      item.classList.toggle('is-selected', id === node);
    });
    const links = new Map(graph.edges.map(link => [link.id, link]));
    svg.querySelectorAll('[data-graph-edge]').forEach(item => {
      const id = item.dataset.graphEdge;
      const link = links.get(id);
      const matched = metricNodes.has(link.source) && metricNodes.has(link.target);
      item.classList.toggle('is-dim', active ? !litEdges.has(id) : Boolean(metric && !matched));
      item.classList.toggle('is-linked', litEdges.has(id));
      item.classList.toggle('is-metric', matched);
    });
  }

  function selectGraph(kind, id) {
    state.graph.node = kind === 'node' ? id : '';
    state.graph.edge = kind === 'edge' ? id : '';
    state.graph.field = '';
    state.graph.hover = null;
    renderGraphDetail();
    applyGraphFocus();
  }

  function setViewBox(svg, box) {
    state.graph.box = box;
    svg.setAttribute('viewBox', `${box.x} ${box.y} ${box.w} ${box.h}`);
  }

  function zoomCanvas(factor, event) {
    const svg = $('#v2-ontology-svg');
    if (!svg) return;
    const origin = state.graph.initialBox;
    const box = state.graph.box || origin;
    const width = Math.max(origin.w / 3.2, Math.min(origin.w * 1.7, box.w * factor));
    const scale = width / box.w;
    const point = event && svg.getScreenCTM() ?
      new DOMPoint(event.clientX, event.clientY).matrixTransform(svg.getScreenCTM().inverse())
      : {x: box.x + box.w / 2, y: box.y + box.h / 2};
    setViewBox(svg, {x: point.x + (box.x - point.x) * scale, y: point.y + (box.y - point.y) * scale,
      w: width, h: box.h * scale});
  }

  function bindCanvas(svg) {
    svg.addEventListener('wheel', event => {
      event.preventDefault();
      zoomCanvas(event.deltaY < 0 ? .88 : 1.14, event);
    }, {passive: false});
    let drag = null;
    svg.addEventListener('pointerdown', event => {
      if (event.button !== 0 || event.target.closest('[data-graph-node],[data-graph-edge]') || !svg.getScreenCTM()) return;
      const box = state.graph.box || state.graph.initialBox;
      drag = {id: event.pointerId, x: event.clientX, y: event.clientY, box, scale: svg.getScreenCTM().a};
      svg.setPointerCapture(event.pointerId);
      svg.classList.add('is-dragging');
    });
    svg.addEventListener('pointermove', event => {
      if (drag?.id !== event.pointerId) return;
      setViewBox(svg, {...drag.box, x: drag.box.x - (event.clientX - drag.x) / drag.scale,
        y: drag.box.y - (event.clientY - drag.y) / drag.scale});
    });
    svg.addEventListener('lostpointercapture', () => {
      drag = null;
      svg.classList.remove('is-dragging');
    });
    const interactive = '[data-graph-node],[data-graph-edge]';
    function highlight(target) {
      state.graph.hover = target?.dataset.graphNode ? {node: target.dataset.graphNode}
        : target?.dataset.graphEdge ? {edge: target.dataset.graphEdge} : null;
      applyGraphFocus();
    }
    svg.addEventListener('pointerover', event => {
      const target = event.target.closest(interactive);
      if (target !== event.relatedTarget?.closest?.(interactive)) highlight(target);
    });
    svg.addEventListener('pointerleave', () => highlight(null));
    svg.addEventListener('focusin', event => highlight(event.target.closest(interactive)));
    svg.addEventListener('focusout', () => highlight(null));
  }

  async function loadOntology() {
    const result = await request(ontologyUrl);
    if (!result.graph || result.revision == null) throw new Error('本体接口未返回图谱或修订版本。');
    ontology = result;
    state.data.ontology_graph = result.graph;
  }

  async function openOntology() {
    if (ontology) {
      renderOntology();
      return;
    }
    root.innerHTML = '<p class="loading" role="status">正在读取本体与修订版本…</p>';
    ontologyLoading ||= loadOntology().finally(() => { ontologyLoading = null; });
    try {
      await ontologyLoading;
      if (state.view === 'ontology') renderOntology();
    } catch (error) {
      if (state.view === 'ontology') root.innerHTML = `<div class="gov-panel">${errorBlock(error)}
        <button type="button" data-gov-action="reload-ontology">重新读取本体</button></div>`;
    }
  }

  function ontologyWrite(path, method, revision, payload = {}) {
    return request(ontologyUrl + path, {method, body: {...payload, expected_revision: revision}});
  }

  function showOntologyResult(title, subtitle, contents) {
    ontologyEditor = null;
    modal(title, subtitle, `<div class="gov-dialog-body gov-ontology-result" aria-live="polite">${contents}</div>
      <div class="gov-dialog-footer"><button type="button" data-dialog-action="close">关闭</button></div>`);
  }

  async function runOntologyCheck(discover) {
    const title = discover ? '扫描物理表同步发现' : '现场运行全库 SHACL 校验';
    showOntologyResult(title, `lending_v2.db · Rev #${ontology.revision}`, '<p class="loading">正在扫描实库…</p>');
    const output = $('.gov-ontology-result', dialog);
    dialogBusy = true;
    try {
      const result = await request(ontologyUrl + (discover ? '/discover' : '/validate'), {method: 'POST', body: {}});
      if (discover) {
        output.innerHTML = renderDiscovery(result);
      } else {
        const report = result;
        const shacl = report.shacl;
        const checks = shacl.checks ?? [];
        const violations = checks.filter(rule => rule.violation_count > 0);
        state.graph.validationNotice = report.structure_ok === false ? '本体资产存在结构错误。' :
          `校验完成 · ${fmt(shacl.check_count)} 项规则 · ${fmt(shacl.violation_count)} 条违例 · ${fmt(report.latency_ms)} 毫秒`;
        await loadOntology();
        if (state.view === 'ontology') renderOntology();
        output.innerHTML = `<p>${esc(state.graph.validationNotice)}</p>${report.error ? errorBlock(report.error) : ''}${violations.length ?
          table(['规则', '业务类', '违例数'], violations.map(rule => [esc(rule.message), esc(rule.class_id), fmt(rule.violation_count)])) : ''}`;
      }
    } catch (error) {
      output.innerHTML = ontologyError(error);
    } finally {
      dialogBusy = false;
    }
  }

  function renderDiscovery(result) {
    const fieldName = field => `${field.table}.${field.column}`;
    const foreignKey = key => `${key.from_table}.${key.from_column} → ${key.to_table}.${key.to_column}`;
    const display = (list, format = value => value) => list.map(item => `<code>${esc(format(item))}</code>`).join('<br>') || '—';
    return `<p>逐项比对 SQLite 物理结构与当前 OBDA 映射。</p>
      ${table(['资产', '实库数量', '已同步', '映射数量', '仅实库存在', '仅映射存在'], [
        ['表', result.db_table_count, result.db_table_count - result.missing_tables.length, result.mapped_table_count,
          display(result.missing_tables), display(result.extra_tables)],
        ['字段', result.db_field_count, result.db_field_count - result.missing_columns.length, result.mapped_field_count,
          display(result.missing_columns, fieldName), display(result.extra_columns, fieldName)],
        ['外键', result.db_fk_count, result.db_fk_count - result.missing_fks.length, result.mapped_fk_count,
          display(result.missing_fks, foreignKey), display(result.extra_fks, foreignKey)]
      ])}<p class="${result.synced ? 'gov-success' : 'gov-error'}">${esc(result.summary)}</p>`;
  }

  const ruleTypes = {required: '必填非空', range: '数值范围', enum: '枚举白名单', sql_assertion: '自定义异常行 SQL'};

  function rulesFor(node) {
    const checks = new Map(node.shacl_rules.map(check => [check.id, check]));
    return ontology.shacl_rules.filter(rule => rule.target_class === node.id).map(rule =>
      ({...checks.get(rule.rule_id), ...rule}));
  }

  function renderRule(rule) {
    const id = esc(rule.rule_id);
    const enabled = rule.enabled !== false;
    const controls = rule.editable === true ? `
      <button type="button" class="gov-chip" data-gov-action="toggle-rule" data-id="${id}" role="switch"
        aria-checked="${enabled}" aria-label="启用 ${esc(rule.name || rule.message)}">${enabled ? '停用' : '启用'}</button>
      <button type="button" class="gov-chip" data-gov-action="edit-rule" data-id="${id}">编辑</button>
      <button type="button" class="gov-chip gov-danger-text" data-gov-action="delete-rule" data-id="${id}">删除</button>` : tag('系统核心');
    return `<li><strong>${esc(rule.name ?? rule.message ?? rule.rule_id)}</strong>
      <div><small>扫描 ${fmt(rule.scanned_rows)} 行</small>
        ${enabled ? tag(`${fmt(rule.violation_count)} 条违例`, rule.passed ? 'gov-pass' : 'gov-fail') : tag('已停用')}</div>
      <div class="gov-maintenance-actions">${controls}</div></li>`;
  }

  const classPath = id => `/classes/${encodeURIComponent(id)}`;
  const relationPath = id => `/relations/${encodeURIComponent(id)}`;
  const rulePath = id => `/rules/${encodeURIComponent(id)}`;
  const selectedNode = () => ontology.graph.nodes.find(node => node.id === state.graph.node);
  const selectedEdge = () => ontology.graph.edges.find(edge => edge.id === state.graph.edge);
  const listOptions = (list, selected) => Object.entries(list).map(([id, label]) => option(id, label, selected)).join('');
  const classOptions = selected => option('', '请选择业务类', selected) +
    ontology.graph.nodes.map(node => option(node.id, `${node.name} · ${node.table}`, selected)).join('');
  const fieldOptions = (classId, selected, placeholder = '请选择字段') => option('', placeholder, selected) +
    (ontology.graph.nodes.find(node => node.id === classId)?.fields ?? []).map(field =>
      option(field.column, `${field.column} · ${field.description}`, selected)).join('');

  function openOntologyEditor(title, {path, method, draft = {}, fields, payload = value => value, preview, afterSave, message}) {
    ontologyEditor = {path, method, draft: {...draft}, fields, payload, preview, afterSave, revision: ontology.revision};
    modal(title, `本体修订 Rev #${ontology.revision}`, `<form id="v2-ontology-form">
      <div class="gov-dialog-body">
        ${message ? `<p class="gov-confirm-note">${esc(message)}</p>` : ''}
        <div class="gov-form-grid gov-ontology-form-grid"></div>
        <div id="v2-ontology-output" class="gov-ontology-result" aria-live="polite"></div>
      </div>
      <div class="gov-dialog-footer">
        <button type="button" data-dialog-action="close">取消</button>
        ${preview ? '<button type="button" data-dialog-action="preview-rule">实库试跑验证</button>' : ''}
        <button class="${method === 'DELETE' ? 'gov-danger' : 'gov-primary'}" type="submit">
          ${method === 'DELETE' ? '确认删除' : preview ? '保存并生成 SHACL' : '保存'}
        </button>
      </div></form>`);
    renderOntologyForm();
  }

  function renderOntologyForm(focusKey) {
    const form = $('#v2-ontology-form', dialog);
    const {fields, draft} = ontologyEditor;
    $('.gov-form-grid', form).innerHTML = fields?.(draft) ?? '';
    if (focusKey) $(`[data-input="${focusKey}"]`, form)?.focus({preventScroll: true});
  }

  function openClassEditor() {
    const node = selectedNode();
    const businessTimes = (node.fields ?? []).filter(field => field.status === 'active' && !field.sensitive && field.time_role === 'business');
    openOntologyEditor('编辑实体语义', {
      path: classPath(node.id), method: 'PUT',
      draft: {name: node.name, domain_id: node.domain_id, description: node.description, default_time_field: node.default_time_field ?? ''},
      fields: draft => editorInput('实体中文名', 'name', draft.name, 'required') +
        editorSelect('所属业务域', 'domain_id', ontology.graph.domains.map(domain =>
          option(domain.domain_id, domain.name, draft.domain_id)).join('')) +
        `<label class="gov-wide">默认业务时间字段（留空表示不设默认）<select data-input="default_time_field">${option('', '无默认时间（需点名或按备注澄清）', draft.default_time_field) +
          businessTimes.map(field => option(field.column, `${field.column} · ${field.description}`, draft.default_time_field)).join('')}</select></label>` +
        editorArea('业务释义', 'description', draft.description, 'required', 'gov-wide'),
      payload: ({name, domain_id, description, default_time_field}) => ({
        name, domain_id, description, default_time_field: default_time_field || null
      })
    });
  }

  function openFieldEditor(column) {
    const node = selectedNode();
    const field = node.fields.find(item => item.column === column);
    const isTemporal = Boolean(field.time_role || /^(日期|时间戳|月份)/.test(field.unit_or_enum || ''));
    openOntologyEditor(`维护字段 · ${node.table}.${column}`, {
      path: classPath(node.id), method: 'PUT',
      draft: {
        description: field.description, status: field.status, replaced_by: field.replaced_by ?? '',
        time_role: field.time_role ?? '', time_grain: field.time_grain ?? '',
        time_aliases: (field.time_aliases ?? []).join('，'),
        clarify_candidate: Boolean(field.clarify_candidate),
        clarify_note: field.clarify_note ?? ''
      },
      fields: draft => editorSelect('字段状态', 'status', listOptions(fieldStatus, draft.status)) +
        (draft.status === 'deprecated' ? editorSelect('替代字段', 'replaced_by',
          option('', '请选择替代字段') + node.fields.filter(item => item.column !== column).map(item =>
            option(item.column, item.column, draft.replaced_by)).join('')) : '') +
        (isTemporal ? `<label>时间角色<select data-input="time_role">${option('', '非时间字段', draft.time_role) +
            option('business', '业务时间（business）', draft.time_role) + option('technical', '技术时间（technical）', draft.time_role)}</select></label>` +
          `<label>时间粒度<select data-input="time_grain">${option('', '未指定', draft.time_grain) +
            option('timestamp', '时间戳（timestamp）', draft.time_grain) + option('date', '日期（date）', draft.time_grain) + option('month', '月份（month）', draft.time_grain)}</select></label>` +
          editorInput('时间别名（逗号分隔）', 'time_aliases', draft.time_aliases, 'placeholder="如 发起，申请，提交"') +
          `<label class="gov-checkbox"><span>参与时间追问候选</span><input type="checkbox" data-input="clarify_candidate"${draft.clarify_candidate ? ' checked' : ''}></label>` +
          editorArea('时间歧义澄清备注（选填）', 'clarify_note', draft.clarify_note, 'maxlength="4000" rows="2"', 'gov-wide') : '') +
        editorArea('字段中文说明', 'description', draft.description, 'required', 'gov-wide'),
      payload: ({description, status, replaced_by, time_role, time_grain, time_aliases, clarify_candidate, clarify_note}) => ({
        fields: {[column]: {
          description, status, replaced_by: status === 'deprecated' ? replaced_by : null,
          ...(isTemporal ? {
            time_role: time_role || null,
            time_grain: time_grain || null,
            time_aliases: time_aliases.split(/[,，]/).map(item => item.trim()).filter(Boolean),
            clarify_candidate: time_role === 'business' && Boolean(clarify_candidate),
            clarify_note: clarify_note.trim() || null
          } : {})
        }}
      })
    });
  }

  function newOntologyId(prefix) {
    const bytes = crypto.getRandomValues(new Uint8Array(12));
    return prefix + Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
  }

  function openRelationEditor(edge) {
    const draft = {
      name: edge?.name ?? '', from_class: edge?.from_class ?? state.graph.node, to_class: edge?.to_class ?? '',
      from_column: edge?.from_column ?? '', to_column: edge?.to_column ?? '',
      cardinality: edge?.cardinality ?? '1:N', relation_kind: edge?.relation_kind ?? 'semantic_link',
      fanout_risk: edge?.fanout_risk ?? false, temporal_rule: edge?.temporal_rule ?? '',
      description: edge?.description ?? ''
    };
    const id = edge?.relation_id ?? newOntologyId('relation_');
    openOntologyEditor(edge ? '编辑关系说明' : '新增语义关系', {
      path: edge ? relationPath(id) : '/relations', method: edge ? 'PUT' : 'POST', draft,
      fields: value => editorInput('关系名称', 'name', value.name, 'required maxlength="4000"') +
        (edge ? '' : `
          ${editorSelect('源类', 'from_class', classOptions(value.from_class))}
          ${editorSelect('目标类', 'to_class', classOptions(value.to_class))}
          ${editorSelect('源字段', 'from_column', fieldOptions(value.from_class, value.from_column))}
          ${editorSelect('目标字段', 'to_column', fieldOptions(value.to_class, value.to_column))}
          ${editorSelect('基数', 'cardinality', ['1:N', 'N:1', '1:1', 'DWS'].map(kind =>
            option(kind, kind, value.cardinality)).join(''))}
          ${editorSelect('关系类型', 'relation_kind', listOptions(Object.fromEntries(
            Object.entries(relationStyles).map(([key, style]) => [key, style.name])), value.relation_kind))}
          <label class="gov-checkbox"><span>含扇出风险</span><input type="checkbox" data-input="fanout_risk"${value.fanout_risk ? ' checked' : ''}></label>
          ${value.relation_kind === 'scd2_temporal' ? editorArea('拉链区间规则', 'temporal_rule', value.temporal_rule,
            'required maxlength="4000"', 'gov-wide') : ''}
        `) + editorArea('业务说明', 'description', value.description, 'required maxlength="4000"', 'gov-wide'),
      payload: ({name, description, temporal_rule, ...relation}) => ({
        name, description,
        ...(edge ? {} : {relation_id: id, ...relation, temporal_rule: relation.relation_kind === 'scd2_temporal' ? temporal_rule : null})
      }),
      afterSave: result => {
        if (edge) return;
        Object.assign(state.graph, {domain: '', relation: '', field: '', node: '', edge: result.relation.relation_id, box: null});
      }
    });
  }

  function ruleFields(classId, kind) {
    const node = ontology.graph.nodes.find(item => item.id === classId);
    return (node?.fields ?? []).filter(field => field.exposed &&
      (kind === 'required' || ['INTEGER', 'REAL'].includes(field.type) || (kind === 'enum' && field.type === 'TEXT')));
  }

  function openRuleEditor(rule) {
    const params = rule?.params ?? {};
    const id = rule?.rule_id ?? newOntologyId('rule_');
    const draft = {
      target_class: rule?.target_class ?? state.graph.node, kind: rule?.kind ?? 'required',
      field: rule?.field ?? '', name: rule?.name ?? '', message: rule?.message ?? '',
      min_value: params.min_value ?? '', max_value: params.max_value ?? '',
      allowed_values: (params.allowed_values ?? []).join('\n'), sql: params.sql ?? '',
      enabled: rule?.enabled !== false
    };
    openOntologyEditor(rule ? '编辑 SHACL 规则' : '新增 SHACL 规则', {
      path: rule ? rulePath(id) : '/rules', method: rule ? 'PUT' : 'POST', draft, preview: true,
      fields: value => editorSelect('目标本体类', 'target_class', classOptions(value.target_class)) +
        editorSelect('规则类型', 'kind', listOptions(ruleTypes, value.kind)) +
        editorInput('规则中文名', 'name', value.name, 'required maxlength="4000"') +
        (value.kind === 'sql_assertion' ? '' : editorSelect('校验字段', 'field',
          option('', '请选择字段') + ruleFields(value.target_class, value.kind).map(field =>
            option(field.column, `${field.column} · ${field.description}`, value.field)).join(''))) +
        (value.kind === 'range' ? editorInput('最小值（可空）', 'min_value', value.min_value, 'type="number" step="any"') +
          editorInput('最大值（可空）', 'max_value', value.max_value, 'type="number" step="any"') : '') +
        (value.kind === 'enum' ? editorArea('允许值（每行一个）', 'allowed_values', value.allowed_values, 'required', 'gov-wide') : '') +
        (value.kind === 'sql_assertion' ? editorArea('只读 SELECT（返回异常行）', 'sql', value.sql, 'required maxlength="8192"', 'gov-wide') : '') +
        editorArea('业务说明', 'message', value.message, 'required maxlength="4000"', 'gov-wide'),
      payload: ({target_class, kind, field, name, message, min_value, max_value, allowed_values, sql, enabled}) => {
        let params = {};
        if (kind === 'range') {
          if (min_value === '' && max_value === '') throw new Error('范围规则至少需要一个数值上下界。');
          if (min_value !== '') params.min_value = Number(min_value);
          if (max_value !== '') params.max_value = Number(max_value);
        } else if (kind === 'enum') {
          const type = ruleFields(target_class, kind).find(item => item.column === field)?.type;
          const values = allowed_values.split('\n').map(value => value.trim()).filter(Boolean);
          params.allowed_values = type === 'TEXT' ? values : values.map(value => Number(value));
          if (params.allowed_values.some(value => typeof value === 'number' &&
              (!Number.isFinite(value) || (type === 'INTEGER' && !Number.isSafeInteger(value))))) {
            throw new Error(type === 'INTEGER' ? '请填写可精确表示的整数，每行一个。' : '请输入有效数值，每行一个。');
          }
        } else if (kind === 'sql_assertion') {
          params.sql = sql;
        }
        return {rule_id: id, target_class, kind, field, name, message, params, enabled};
      },
      afterSave: result => {
        if (state.graph.node !== result.rule.target_class) {
          Object.assign(state.graph, {node: result.rule.target_class, edge: '', domain: '', relation: '', field: '', box: null});
        }
      }
    });
  }

  function updateOntologyDraft(event) {
    const key = event.target.dataset.input;
    if (!key) return;
    const {draft} = ontologyEditor;
    const value = event.target.type === 'checkbox' ? event.target.checked : event.target.value;
    const changed = draft[key] !== value;
    draft[key] = value;
    if (changed) $('#v2-ontology-output', dialog).innerHTML = '';
    if (event.type !== 'change') return;
    const dependent = {from_class: ['from_column'], to_class: ['to_column'], target_class: ['field'], kind: ['field']};
    if (dependent[key]) dependent[key].forEach(field => { draft[field] = ''; });
    if (dependent[key] || ['relation_kind', 'status'].includes(key)) renderOntologyForm(key);
  }

  function ontologyError(error, reload = true) {
    return errorBlock(error) + (reload && error.status === 409 ?
      '<button type="button" data-dialog-action="reload-ontology">读取最新本体修订</button>' : '');
  }

  async function submitOntology(preview = false) {
    const form = $('#v2-ontology-form', dialog);
    if (dialogBusy || !form.reportValidity()) return;
    const context = ontologyEditor;
    const output = $('#v2-ontology-output', dialog);
    const controls = [...form.elements].filter(control => !control.disabled);
    controls.forEach(control => { control.disabled = true; });
    output.textContent = preview ? '正在实库试跑…' : '正在保存本体修订…';
    dialogBusy = true;
    let saved = false;
    try {
      const result = await ontologyWrite(preview ? '/rules/preview' : context.path,
        preview ? 'POST' : context.method, context.revision, context.payload(context.draft));
      if (preview) {
        output.innerHTML = `<h4>实库试跑结果</h4><p>扫描 ${fmt(result.row_count)} 行 · ${fmt(result.violation_count)} 条违例</p>
          ${sqlDetails('违例样例', JSON.stringify(result.sample_violations, null, 2))}
          ${sqlDetails('生成的 SHACL Turtle', result.shacl_turtle_snippet)}`;
        return;
      }
      saved = true;
      context.afterSave?.(result);
      await loadOntology();
      state.graph.validationNotice = `维护已生效 · Rev #${ontology.revision}`;
      dialog.close();
      if (state.view === 'ontology') renderOntology();
    } catch (error) {
      if (saved) {
        ontology = null;
        dialog.close();
        if (state.view === 'ontology') root.innerHTML = `<div class="gov-panel"><p>修订已保存，读取最新图谱失败。</p>
          ${errorBlock(error)}<button type="button" data-gov-action="reload-ontology">重新读取本体</button></div>`;
      } else {
        output.innerHTML = ontologyError(error);
      }
    } finally {
      dialogBusy = false;
      controls.forEach(control => { control.disabled = false; });
    }
  }

  function viewPanel(title, note, content) {
    root.innerHTML = `<section class="gov-panel gov-overview" data-gov-loaded><div class="gov-heading-row"><div>
      <h3>${title}</h3><p class="muted">${note}</p></div>${tag('只读')}</div>${content}</section>`;
  }

  function renderPhysical() {
    const data = state.data;
    const period = data.business_period;
    viewPanel('v2 物理表与字段', `业务周期 ${esc(period.start_date)} 至 ${esc(period.end_date)} · 观测日 ${esc(data.default_as_of)}`,
      `<div class="gov-kpis">${kpi('物理表', data.physical_tables.length)}${kpi('字段', data.data_dictionary.field_count)}
        ${kpi('物理外键', data.physical_relations.length)}</div>
      <div class="gov-overview-list">${data.ontology_graph.nodes.map(node => `<details><summary><strong>${esc(node.name)}</strong>
        <code>${esc(node.table)}</code><span>${fmt(node.row_count)} 行 · ${node.field_count} 字段</span></summary>
        <p>${esc(node.description)}</p><button type="button" class="gov-chip" data-gov-action="show-class" data-id="${esc(node.id)}">在图谱查看</button>
        ${fieldGuidance(node)}${fieldRows(node.fields)}</details>`).join('')}</div>
      <details class="gov-optional"><summary>资产文件与更新时间</summary>${table(['文件', '更新时间'], Object.values(data.asset_files).map(file =>
        [esc(file.filename), esc(new Date(file.updated_at).toLocaleString('zh-CN', {hour12: false}))]))}</details>`);
  }

  function renderDimensions() {
    const tables = state.data.physical_tables.filter(item => item.columns.some(column => Object.keys(column.enum).length));
    viewPanel('v2 维度与枚举字典', '按字段查看存储编码、中文含义和别名。', `<div class="gov-overview-list">${tables.map(item => {
      const fields = item.columns.filter(field => Object.keys(field.enum).length);
      return `<details><summary><strong>${esc(item.name)}</strong><code>${esc(item.table_name)}</code><span>${fields.length} 个枚举字段</span></summary>
        ${table(['字段', '中文说明', '编码与别名'], fields.map(field => [
          `<code>${esc(field.column)}</code>`, esc(field.description), Object.entries(field.enum).map(([key, aliases]) =>
            `<div><strong>${esc(key)}</strong> ${esc(aliases.filter(alias => alias !== key).join(' / '))}</div>`).join('')
        ]))}</details>`;
    }).join('')}</div>`);
  }

  function renderKnowledge() {
    const knowledge = state.data.v2_knowledge;
    const handbook = typeof knowledge === 'string' ? knowledge : knowledge?.handbook_markdown ?? knowledge?.markdown ?? knowledge?.handbook;
    const [intro, ...chapters] = typeof handbook === 'string' ? handbook.split(/\n(?=## )/) : [''];
    viewPanel('业务制度与黑话库', '查阅跨流程总则、风控与催收方法。', `
      <section class="gov-source-roles"><h4>三层单一事实源</h4><dl>
        <dt>指标管理</dt><dd>指标名称、别名、公式、默认时间字段、冲突组和口径注意事项。</dd>
        <dt>数仓与本体管理</dt><dd>物理表、字段含义、关联规则和脏枚举清洗。</dd>
        <dt>业务制度与黑话库</dt><dd>跨表业务总则、分析方法与借贷术语。</dd>
      </dl></section>
      ${!chapters.length ? '<p class="gov-empty">暂无业务制度手册。</p>' : `<div class="gov-document gov-handbook">${markdownHtml(intro)}
      <label>查找手册章节<input id="v2-handbook-search" type="search" placeholder="如 授信审批、观察期"></label>
      <div class="gov-overview-list">${chapters.map(chapter => {
        const [title, ...lines] = chapter.split('\n');
        return `<details data-handbook-chapter><summary>${esc(title.slice(3))}</summary>${markdownHtml(lines.join('\n'))}</details>`;
      }).join('')}</div><p id="v2-handbook-empty" class="gov-empty" hidden>没有匹配的章节。</p></div>`}`);
  }

  function renderGuardrailsView() {
    const rules = state.data.v2_guardrails;
    if (!rules) {
      viewPanel('v2 护栏与澄清规则', '', '<p class="gov-empty">暂无 v2 护栏配置。</p>');
      return;
    }
    const period = rules.data_period ?? {};
    const policy = rules.clarification_policy ?? {};
    const securityRules = rules.security_rules ?? [];
    const sensitiveColumns = rules.sensitive_columns ?? [];
    const aliases = (rules.sensitive_column_aliases ?? []).filter(name => !sensitiveColumns.includes(name));
    const metrics = catalog();
    const conflicts = Object.entries(metrics.conflict_groups ?? {});
    const metricsById = byMetric();
    const domains = (state.data.ontology_graph?.domains ?? []).map(domain => domain.name).filter(Boolean).join('、')
      || (metrics.domains ?? []).join('、');
    const asOf = state.data.default_as_of ?? '—';
    const routerExamples = state.data.v2_router_examples;
    const intentLabels = {
      data_only: '纯查数（data_only）', policy_only: '纯制度解释（policy_only）',
      hybrid_data_policy: '数加制度复合（hybrid_data_policy）', attribution_analysis: '波动归因分析（attribution_analysis）'
    };
    const waiverPatterns = policy.time_role_waiver_patterns ?? [];
    const fallbackFields = {
      patterns: '问句特征', external_domain_patterns: '外部业务特征', relative_period_patterns: '相对时间特征',
      planned_patterns: '计划数据特征', actual_patterns: '实际经营结果特征'
    };
    const hardBoundary = kind => esc(securityRules.find(rule => rule.kind === kind)?.hard_boundary_summary);
    viewPanel('v2 护栏与澄清规则', esc(rules.architecture_summary), `
      <div class="gov-guardrails">
        <section class="gov-panel gov-guardrail-card gov-guardrail-hard" aria-labelledby="gov-guardrail-hard">
          <h4 id="gov-guardrail-hard">零 Token 硬底线</h4>
          <p class="muted">命中即拦截，无需调用模型。</p>
          <div class="gov-guardrail-subsection">
            <h5>受控敏感物理列（核心底线 ∪ 已发布本体敏感字段，实时同步）</h5>
            <p>${hardBoundary('sensitive_column')}</p>
            <div class="gov-chips">${sensitiveColumns.map(name => tag(name, 'sensitive')).join('')}</div>
            ${aliases.length ? `<div class="gov-chips gov-guardrail-aliases"><span>历史别名</span>
              ${aliases.map(name => tag(name, 'sensitive')).join('')}</div>` : ''}
          </div>
          <div class="gov-guardrail-subsection">
            <h5>只读 SQL 防火墙红线</h5>
            <p>${hardBoundary('write_operation')}</p>
            <p>禁止执行 <code>UPDATE</code>、<code>DELETE</code>、<code>DROP</code>、<code>INSERT</code> 等写库语句，
              禁止读取受控敏感列。执行时由 SQLite 只读连接和授权器强制检查。</p>
          </div>
        </section>
        <section class="gov-panel gov-guardrail-card gov-guardrail-routing" aria-labelledby="gov-guardrail-routing">
          <h4 id="gov-guardrail-routing">语义意图路由判定准则</h4>
          <p class="muted">通过硬底线后，在线由模型按问题的业务意图判定。</p>
          ${table(['规则名称', '生效方式', '拦截什么', '明确放行什么', '拒答话术'], securityRules.map(rule => [
            `<strong>${esc(rule.name)}</strong>`,
            `${tag(rule.execution_mode, 'gov-guardrail-mode')}
              <small class="gov-guardrail-boundary">${esc(rule.hard_boundary_summary)}</small>`,
            esc(rule.block_scope), esc(rule.allow_scope),
            esc(rule.answer_text?.replace('{start}', period.start ?? '').replace('{end}', period.end ?? '')
              .replace('{domains}', domains))
          ]))}
            ${routerExamples?.examples ? `<div class="gov-guardrail-subsection">
              <h5>意图分类参考例句 ${tag(routerExamples.status || '已生效', 'gov-pass')}</h5>
              <p class="muted">${esc(routerExamples.description || '来自 router/intent_examples.json，实时注入语义路由提示词。')}</p>
              ${table(['意图类别', '参考例句'], Object.entries(routerExamples.examples).map(([intent, items]) => [
                esc(intentLabels[intent] || intent),
                (items ?? []).map(item => esc(item)).join('<br>')
              ]))}
            </div>` : ''}
          <details class="gov-guardrail-fallback">
            <summary>查看离线降级兜底配置（仅无模型或接口异常时生效，正常在线不走正则）</summary>
            ${securityRules.map(rule => `<div class="gov-guardrail-subsection">
              <h5>${esc(rule.name)}</h5>
              <dl>${Object.entries(fallbackFields).filter(([key]) => rule[key]?.length).map(([key, label]) =>
                `<dt>${esc(label)}</dt><dd><pre><code>${esc(rule[key].join('\n'))}</code></pre></dd>`
              ).join('')}</dl>
            </div>`).join('')}
          </details>
        </section>
        <section class="gov-panel gov-guardrail-card gov-guardrail-clarification" aria-labelledby="gov-guardrail-clarification">
          <h4 id="gov-guardrail-clarification">元数据驱动澄清策略</h4>
          <div class="gov-guardrail-subsection">
            <h5>冲突口径组（${conflicts.length}）</h5>
            <p>候选口径来自当前指标目录。当同一指标叫法对应多种口径，且问题未明确部门或统计粒度时，系统按目录列出候选项。</p>
            ${table(['口径差异', '候选指标与部门'], conflicts.map(([id, description]) => [
              esc(description),
              metrics.metrics.filter(metric => metric.conflict_group === id)
                .map(metric => `${esc(metric.name)} · ${esc(metric.department_owner)}`).join('<br>')
            ]))}
          </div>
          <div class="gov-guardrail-subsection">
            <h5>默认口径直出清单</h5>
            <p>问题未另行指定统计粒度时，以下叫法直接按默认口径回答。</p>
            ${table(['问题中的叫法', '默认指标', '计算口径', '默认时间字段'],
              Object.entries(policy.default_metric_aliases ?? {}).map(([alias, id]) => {
                const metric = metricsById.get(id);
                return [esc(alias), esc(metric?.name ?? id), esc(metric?.business_definition),
                  `<code>${esc(metric?.default_time_field)}</code>`];
              }))}
          </div>
          <div class="gov-guardrail-subsection">
            <h5>时间角色澄清来源</h5>
            <p>业务日期与时间字段来自本体映射 <code>${esc(policy.time_role_source?.split('/').pop() ?? '—')}</code>。
              当时间条件可对应多个业务日期且无法确定归属时，系统给出候选时间角色。</p>
            <p>“上月”等相对时间按问数时选定的观测日（<code>${esc(policy.relative_time_anchor)}</code>）换算。
              当前数据观测日为 <strong>${esc(asOf)}</strong>。</p>
            ${waiverPatterns.length ? `<details class="gov-guardrail-fallback"><summary>查看时间角色免追问短语（${waiverPatterns.length} 条）</summary>
              <pre><code>${esc(waiverPatterns.join('\n'))}</code></pre></details>` : ''}
          </div>
        </section>
      </div>`);
  }

  function handleAction(action, button) {
    const getSelected = () => byMetric().get(state.selected);
    switch (action) {
      case 'retry': refresh().catch(refreshError); break;
      case 'create': openEditor(); break;
      case 'edit': openEditor(getSelected()); break;
      case 'delete': openDelete(getSelected()); break;
      case 'export': openExport(); break;
      case 'reload-ontology': ontology = null; openOntology(); break;
      case 'discover': runOntologyCheck(true); break;
      case 'validate': runOntologyCheck(false); break;
      case 'edit-class': openClassEditor(); break;
      case 'edit-field': openFieldEditor(button.dataset.id); break;
      case 'create-relation': openRelationEditor(); break;
      case 'edit-relation': openRelationEditor(selectedEdge()); break;
      case 'delete-relation': {
        const edge = selectedEdge();
        openOntologyEditor('删除关系', {
          method: 'DELETE', path: relationPath(edge.id),
          message: edge.is_physical_fk ? '此关系来自物理外键，服务端会检查删除权限。' : `确认删除「${edge.label}」？`,
          afterSave: () => { state.graph.edge = ''; }
        });
        break;
      }
      case 'create-rule': openRuleEditor(); break;
      case 'edit-rule':
      case 'toggle-rule':
      case 'delete-rule': {
        const rule = rulesFor(selectedNode()).find(item => item.rule_id === button.dataset.id);
        if (!rule?.editable) break;
        if (action === 'edit-rule') {
          openRuleEditor(rule);
          break;
        }
        const deleting = action === 'delete-rule';
        const title = deleting ? '删除 SHACL 规则' : rule.enabled === false ? '启用 SHACL 规则' : '停用 SHACL 规则';
        openOntologyEditor(title, {
          method: deleting ? 'DELETE' : 'PUT', path: rulePath(rule.rule_id),
          message: `${title}「${rule.name || rule.message}」${deleting ? '？' : ''}`,
          draft: deleting ? {} : {enabled: rule.enabled === false}
        });
        if (!deleting) submitOntology();
        break;
      }
      case 'zoom-in': zoomCanvas(.8); break;
      case 'zoom-out': zoomCanvas(1.25); break;
      case 'reset-view': setViewBox($('#v2-ontology-svg'), state.graph.initialBox); break;
      case 'inverse-edge': selectGraph('edge', button.dataset.id); break;
      case 'field-filter':
        state.graph.field = button.dataset.id;
        renderGraphDetail();
        [...root.querySelectorAll('[data-gov-action="field-filter"]')].find(item => item.dataset.id === state.graph.field)?.focus();
        break;
      case 'show-class':
        Object.assign(state.graph, {node: button.dataset.id, edge: '', domain: '', relation: '', metric: '', field: '', box: null});
        document.querySelector('[data-metadata="ontology"]').click();
        break;
    }
  }

  root.addEventListener('click', event => {
    const action = event.target.closest('[data-gov-action]');
    if (action) return handleAction(action.dataset.govAction, action);
    const item = event.target.closest('[data-select-metric],[data-graph-node],[data-graph-edge]');
    if (!item) return;
    if (item.dataset.selectMetric) selectMetric(item.dataset.selectMetric, true);
    else if (item.dataset.graphNode) selectGraph('node', item.dataset.graphNode);
    else selectGraph('edge', item.dataset.graphEdge);
  });

  root.addEventListener('keydown', event => {
    if (event.target.namespaceURI === 'http://www.w3.org/2000/svg' &&
        event.target.matches('[role="button"]') && ['Enter', ' '].includes(event.key)) {
      event.preventDefault();
      event.target.dispatchEvent(new MouseEvent('click', {bubbles: true}));
    }
  });

  function updateMetricFilter(control) {
    state.filters[control.dataset.metricFilter] = control.value;
    const candidates = filteredMetrics();
    if (!candidates.some(metric => metric.metric_id === state.selected)) {
      state.selected = candidates[0]?.metric_id || '';
      state.blocked = null;
    }
    renderMetricSelection();
  }

  root.addEventListener('input', event => {
    if (event.target.dataset.metricFilter === 'q') {
      updateMetricFilter(event.target);
    } else if (event.target.id === 'v2-handbook-search') {
      const query = event.target.value.trim().toLowerCase();
      let shown = 0;
      root.querySelectorAll('[data-handbook-chapter]').forEach(chapter => {
        chapter.hidden = !chapter.textContent.toLowerCase().includes(query);
        if (!chapter.hidden) shown += 1;
      });
      $('#v2-handbook-empty').hidden = shown > 0;
    }
  });

  root.addEventListener('change', event => {
    const {metricFilter, graphFilter} = event.target.dataset;
    if (metricFilter && metricFilter !== 'q') {
      updateMetricFilter(event.target);
    } else if (graphFilter) {
      state.graph[graphFilter] = event.target.value;
      state.graph.hover = null;
      if (graphFilter === 'metric') {
        Object.assign(state.graph, {node: '', edge: ''});
      } else {
        Object.assign(state.graph, {node: '', edge: '', field: '', box: null});
      }
      renderOntology();
      $(`[data-graph-filter="${graphFilter}"]`)?.focus({preventScroll: true});
    }
  });

  for (const type of ['input', 'change']) {
    dialog.addEventListener(type, event => {
      if (ontologyEditor) updateOntologyDraft(event);
      else formChanged(event);
    });
  }
  dialog.addEventListener('cancel', event => {
    if (dialogBusy) event.preventDefault();
  });
  dialog.addEventListener('close', () => {
    if (dialog.open) return;
    editor?.preview?.abort();
    editor = null;
    ontologyEditor = null;
  });
  dialog.addEventListener('submit', event => {
    event.preventDefault();
    if (ontologyEditor) submitOntology();
    else if (!dialogBusy && !editor?.preview && editor) saveEditor();
  });
  dialog.addEventListener('click', event => {
    const button = event.target.closest('[data-dialog-action],[data-insert]');
    if (!button || dialogBusy) return;
    if (button.dataset.dialogAction === 'close') dialog.close();
    if (button.dataset.dialogAction === 'refresh') {
      dialog.close();
      refresh().catch(refreshError);
    }
    if (button.dataset.dialogAction === 'preview') runPreview($('#v2-editor-form', dialog));
    if (button.dataset.dialogAction === 'preview-rule') submitOntology(true);
    if (button.dataset.dialogAction === 'reload-ontology') {
      dialog.close();
      ontology = null;
      openOntology();
    }
    if (button.dataset.dialogAction === 'confirm-delete') confirmDelete(button);
    if (!button.dataset.insert || !editor) return;
    const key = button.dataset.insert;
    const input = $(`[data-input="${key}"]`, dialog);
    const {value} = button.dataset;
    if (key === 'measure_expr' && input.value.trim() === '*') input.value = value;
    else input.setRangeText(key === 'formula' ? `{${value}}` : value, input.selectionStart, input.selectionEnd, 'end');
    input.dispatchEvent(new Event('input', {bubbles: true}));
    input.focus();
  });

  window.v2Governance = {open};
  if (!root.hidden && !document.getElementById('panel-metadata').hidden) {
    open(document.querySelector('#metadata-nav [aria-current="true"]')?.dataset.metadata || 'metrics');
  }


})();
