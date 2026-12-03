/* v2 元数据工作台。接口与页面资源均来自实验台本地服务。 */
(() => {
  'use strict';

  const base = '/api/lab/v2';
  const metricsUrl = base + '/metrics';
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
  let archivePromise = null;
  let guardrailsPromise = null;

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
        document.getElementById('v2-version-count').textContent =
          `${data.physical_tables.length} 表 · ${catalog().metrics.length} 指标 · 可增删改`;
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
    metrics: renderMetrics, ontology: renderOntology, physical: renderPhysical,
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
      (!query || [metric.name, metric.metric_id, metric.department_owner, ...metric.aliases].join(' ').toLocaleLowerCase('zh-CN').includes(query))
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
        ${conflict ? `<dt>冲突口径</dt><dd>${esc(conflict)}</dd>` : ''}
        ${metric.metric_type === 'composite' ? `<dt>计算方式</dt><dd>${esc(compositionText(metric, all))}</dd>` : ''}</dl>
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
      source_table: source, aggregation: 'COUNT', measure_expr: '*', base_where: '', custom_sql: '',
      compose_mode: 'ratio', formula: '', numerator_id: '', denominator_id: '',
      ...metric, aliases: metric?.aliases.join('，') || '', base_where: metric?.base_where?.join('\n') || '',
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
            <label class="gov-wide">冲突口径组<select data-input="conflict_group">${conflictOptions(d.conflict_group || '', true)}</select></label>
            ${editorArea('业务定义', 'business_definition', d.business_definition, 'required maxlength="4000" rows="3"', 'gov-wide')}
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
      /^(日期|时间戳|月份)/.test(field.unit_or_enum)).map(field => ({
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
      default_time_field: d.default_time_field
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
      editor.draft[key] = input.value;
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
    foreign_key_1n: {color: '#a94a30', short: '1:N', name: '物理外键 · 1:N'},
    scd2_temporal: {color: '#7544a6', short: 'SCD2', name: 'SCD2 拉链'},
    dws_aggregation: {color: '#4f6d87', short: 'DWS', name: 'DWS 汇总'}
  };

  function graphData() {
    const graph = state.data.ontology_graph;
    const {domain, relation} = state.graph;
    const focal = new Set(graph.nodes.filter(node => !domain || node.domain_id === domain).map(node => node.id));
    // 每条物理外键只占一个视觉位置，详情可切换到同一关系的 N:1 方向。
    const edges = graph.edges.filter(edge => (edge.relation_kind !== 'foreign_key_1n' || edge.cardinality === '1:N') &&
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
    const {nodes, domains, validation_summary: summary} = state.data.ontology_graph;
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
        <div class="gov-heading-row"><div><h3>本体与关系图谱</h3><p class="muted">点击业务对象看字段与校验，点击连线核对关联口径。</p></div>
          <button type="button" class="gov-primary" data-gov-action="validate">现场运行 SHACL 实库校验</button></div>
        <div class="gov-kpis gov-graph-kpis">${kpi('本体业务类', nodes.length)}${kpi('映射字段', summary.obda.field_count)}
          ${kpi('物理外键', summary.obda.foreign_key_count)}${kpi('SHACL 规则', summary.check_count)}
          ${kpi('实库校验', `${summary.violation_count} 条违例`, summary.ok ? 'gov-pass' : 'gov-fail')}</div>
        <div class="gov-graph-status"><span class="gov-chips">${stats}</span>
          <span class="muted">上次用时 ${fmt(summary.latency_ms)} 毫秒</span></div>
        <div id="v2-validation-status" aria-live="polite">${filters.validationNotice ? `<p class="${summary.ok ? 'gov-success' : 'gov-error'}">${esc(filters.validationNotice)}</p>` : ''}</div>
      </section>
      <section class="gov-panel gov-relationship-panel">
        <div class="gov-graph-filters gov-filters">
          <label>业务域聚焦<select data-graph-filter="domain">${option('', '全部业务域', filters.domain)}${domains.map(domain => option(domain.domain_id, domain.name, filters.domain)).join('')}</select></label>
          <label>关系类型<select data-graph-filter="relation">${option('', '全部关系', filters.relation)}${Object.entries(relationStyles).map(([id, kind]) =>
              option(id, id === 'foreign_key_1n' ? '1:N 扇出风险' : kind.name, filters.relation)).join('')}</select></label>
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
      <details class="gov-panel gov-advanced"><summary>高级：查看原始 OWL Turtle / OBDA JSON / SHACL Turtle</summary>
        <p class="muted">以下为随工作台打包的资产源码。</p>
        ${[['owl', 'OWL Turtle'], ['obda', 'OBDA JSON'], ['shacl', 'SHACL Turtle']].map(([id, name]) =>
          `<details data-asset-source="${id}"><summary>查看 ${name}</summary><pre><code></code></pre></details>`).join('')}
      </details></div>`;
    const svg = $('#v2-ontology-svg');
    filters.initialBox = {x: 0, y: 0, w: layout.width, h: layout.height};
    if (filters.box) setViewBox(svg, filters.box);
    bindCanvas(svg);
    renderGraphDetail();
    applyGraphFocus();
  }

  function fieldRows(fields) {
    return table(['字段', '业务说明', '类型', '状态'], fields.map(field => [
      `<code>${esc(field.column)}</code>`, esc(field.description), esc(field.type), tag(fieldStatus[field.status], field.status)
    ]));
  }

  function renderGraphDetail() {
    const host = $('#v2-graph-detail');
    const graph = state.data.ontology_graph;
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
          ${fk ? `<dt>外键连接</dt><dd><code>${esc(fk.from_table)}.${esc(fk.from_column)}</code><br>＝ <code>${esc(fk.to_table)}.${esc(fk.to_column)}</code></dd>
            <dt>实库基数</dt><dd>${esc(edge.physical_cardinality)}${edge.nullable ? '（外键可空）' : ''}</dd>` : ''}
          ${edge.valid_interval ? `<dt>有效区间</dt><dd><code>${esc(edge.valid_interval)}</code><br>业务日期取自 <code>${esc(edge.time_field)}</code></dd>` : ''}
          ${edge.join_grain ? `<dt>汇总粒度</dt><dd>${esc(edge.join_grain)}</dd>` : ''}</dl>
        <p class="gov-edge-note">${esc(edge.fanout_note)}</p>
        ${edge.inverse_id ? `<button type="button" class="gov-chip" data-gov-action="inverse-edge" data-id="${esc(edge.inverse_id)}">查看反向关系（${edge.cardinality === '1:N' ? 'N:1' : '1:N'}）</button>` : ''}`;
    } else if (node) {
      const fields = node.fields.filter(field => !selection.field || field.status === selection.field);
      const index = byMetric();
      const linked = node.metric_ids.map(id => index.get(id)).filter(Boolean);
      host.innerHTML = `<div class="gov-heading-row"><div><h4>${esc(node.name)}</h4><code>${esc(node.table)}</code></div>
          ${tag(node.shacl_passed ? '校验通过' : '存在违例', node.shacl_passed ? 'gov-pass' : 'gov-fail')}</div>
        <p>${esc(node.description)}</p><p class="muted">${fmt(node.row_count)} 行 · ${node.field_count} 字段</p>
        <div class="gov-chips gov-field-filter" role="group" aria-label="字段状态">
          ${Object.entries({'': '全部', ...fieldStatus}).map(([status, label]) =>
            `<button type="button" class="gov-chip" data-gov-action="field-filter" data-id="${status}" aria-pressed="${selection.field === status}">${label}</button>`).join('')}
        </div>${fields.length ? fieldRows(fields) : '<p class="gov-empty">没有此状态的字段。</p>'}
        <details class="gov-node-rules" open><summary>SHACL 校验规则 · ${node.shacl_rules.length} 项</summary>
          <ul>${node.shacl_rules.map(rule => `<li><span>${esc(rule.message)}</span>
            <div><small>${rule.kind === 'privacy' ? '授权策略检查 · 扫描 0 行' : `扫描 ${fmt(rule.scanned_rows)} 行`}</small>
            ${tag(`${rule.violation_count} 条违例`, rule.passed ? 'gov-pass' : 'gov-fail')}</div></li>`).join('')}</ul></details>
        <h4>关联指标</h4><div class="gov-chips">${linked.map(metricLink).join('') || '<span class="muted">暂无关联指标</span>'}</div>`;
    } else {
      host.innerHTML = '<div class="gov-graph-empty"><h4>业务对象与关系详情</h4><p>点击图谱上的表，查看业务释义、字段和校验规则。点击连线，核对关联方式。</p></div>';
    }
  }

  function applyGraphFocus() {
    const svg = $('#v2-ontology-svg');
    if (!svg) return;
    const {hover, edge, node, metric} = state.graph;
    const graph = state.data.ontology_graph;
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
        litEdges.add(link.cardinality === 'N:1' ? link.inverse_id : link.id);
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

  async function validateOntology(button) {
    const output = $('#v2-validation-status');
    button.disabled = true;
    output.textContent = '正在实库扫描 20 张表…';
    try {
      const result = await request(base + '/ontology/validate', {method: 'POST'});
      state.data.ontology_graph = result.ontology_graph;
      state.data.validation = {...result};
      delete state.data.validation.ontology_graph;
      state.graph.validationNotice = `校验完成 · ${result.shacl.check_count} 项规则 · ${result.shacl.violation_count} 条违例 · ${fmt(result.latency_ms)} 毫秒`;
      if (state.view === 'ontology') renderOntology();
    } catch (error) {
      output.innerHTML = errorBlock(error);
    } finally {
      button.disabled = false;
    }
  }


  function viewPanel(title, note, content) {
    root.innerHTML = `<section class="gov-panel gov-overview" data-gov-loaded><div class="gov-heading-row"><div>
      <h3>${title}</h3><p class="muted">${note}</p></div>${tag('只读')}</div>${content}</section>`;
  }

  function renderPhysical() {
    const data = state.data;
    const period = data.business_period;
    viewPanel('v2 物理表与字段', `业务周期 ${esc(period.start_date)} 至 ${esc(period.end_date)} · 观测日 ${esc(period.as_of)}`,
      `<div class="gov-kpis">${kpi('物理表', data.physical_tables.length)}${kpi('字段', data.data_dictionary.field_count)}
        ${kpi('物理外键', data.physical_relations.length)}</div>
      <div class="gov-overview-list">${data.ontology_graph.nodes.map(node => `<details><summary><strong>${esc(node.name)}</strong>
        <code>${esc(node.table)}</code><span>${fmt(node.row_count)} 行 · ${node.field_count} 字段</span></summary>
        <p>${esc(node.description)}</p><button type="button" class="gov-chip" data-gov-action="show-class" data-id="${esc(node.id)}">在图谱查看</button>
        ${fieldRows(node.fields)}</details>`).join('')}</div>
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

  function archive() {
    if (!archivePromise) {
      archivePromise = (async () => {
        if (typeof DecompressionStream !== 'function') throw new Error('当前浏览器无法读取打包的原始资产。');
        const bytes = Uint8Array.from(atob(encodedArchive.join('')), char => char.charCodeAt(0));
        return new Response(new Blob([bytes]).stream().pipeThrough(new DecompressionStream('gzip'))).json();
      })().catch(error => {
        archivePromise = null;
        throw error;
      });
    }
    return archivePromise;
  }

  async function renderKnowledge() {
    viewPanel('v2 知识库手册', '查阅借贷风控规则和指标口径。', '<p class="loading" role="status">正在读取 v2 手册…</p>');
    const placeholder = $('.loading');
    try {
      const {handbook} = await archive();
      if (!placeholder.isConnected) return;
      const [intro, ...chapters] = handbook.split(/\n(?=## )/);
      placeholder.outerHTML = `<div class="gov-document gov-handbook">${markdownHtml(intro)}
        <label>查找手册章节<input id="v2-handbook-search" type="search" placeholder="如 授信审批、催回率"></label>
        <div class="gov-overview-list">${chapters.map(chapter => {
          const newline = chapter.indexOf('\n');
          const title = chapter.slice(3, newline);
          return `<details data-handbook-chapter><summary>${esc(title)}</summary>${markdownHtml(chapter.slice(newline + 1))}</details>`;
        }).join('')}</div><p id="v2-handbook-empty" class="gov-empty" hidden>没有匹配的章节。</p></div>`;
    } catch (error) {
      if (placeholder.isConnected) placeholder.outerHTML = errorBlock(error);
    }
  }

  async function renderGuardrailsView() {
    const sensitive = state.data.physical_tables.flatMap(item =>
      item.columns.filter(column => column.status === 'sensitive').map(column => `${item.table_name}.${column.column}`));
    viewPanel('v2 护栏与澄清规则', '查阅 v2 指标试算约束和实验台已有的问数澄清规则。', `
      <h4>指标试算</h4><p>在 v2 实库上执行只读 SQL，结果必须是一行一列的有限数值。以下字段禁止读取。</p>
      <div class="gov-chips">${sensitive.map(name => tag(name, 'sensitive')).join('')}</div>
      <div id="v2-shared-guardrails" aria-live="polite"><p class="loading">正在读取问数护栏…</p></div>`);
    const output = $('#v2-shared-guardrails');
    guardrailsPromise ||= request('/api/lab/metadata').then(data => data.l4_guardrails).catch(error => {
      guardrailsPromise = null;
      throw error;
    });
    try {
      const rules = await guardrailsPromise;
      output.innerHTML = `<h4>实验台问数规则</h4>
        ${table(['前置规则', '提示'], rules.security_rules.map(rule => [esc(rule.name),
          esc(rule.answer_text.replace('{start}', rules.data_period.start).replace('{end}', rules.data_period.end))
        ]))}<h4>需要用户澄清的业务口径</h4>
        ${table(['歧义', '澄清问题'], rules.clarification_rules.map(rule => [
          esc(rule.name), rule.dimensions.map(dimension => esc(dimension.question)).join('<br>')
        ]))}`;
    } catch (error) { output.innerHTML = errorBlock(error); }
  }

  function handleAction(action, button) {
    const getSelected = () => byMetric().get(state.selected);
    switch (action) {
      case 'retry': refresh().catch(refreshError); break;
      case 'create': openEditor(); break;
      case 'edit': openEditor(getSelected()); break;
      case 'delete': openDelete(getSelected()); break;
      case 'export': openExport(); break;
      case 'validate': validateOntology(button); break;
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

  root.addEventListener('toggle', async event => {
    const details = event.target;
    if (!details.matches('[data-asset-source]') || !details.open || details.dataset.loaded) return;
    const output = $('code', details);
    output.textContent = '正在解包源码…';
    try {
      output.textContent = (await archive())[details.dataset.assetSource];
      details.dataset.loaded = 'true';
    } catch (error) { output.textContent = error.message; }
  }, true);

  dialog.addEventListener('input', formChanged);
  dialog.addEventListener('change', formChanged);
  dialog.addEventListener('cancel', event => {
    if (dialogBusy) event.preventDefault();
  });
  dialog.addEventListener('close', () => {
    if (dialog.open) return;
    editor?.preview?.abort();
    editor = null;
  });
  dialog.addEventListener('submit', event => {
    event.preventDefault();
    if (!dialogBusy && !editor?.preview && editor) saveEditor();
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


  // Gzip + Base64 原始资产快照。仅在打开高级面板或 v2 手册时解包。
  const encodedArchive = [
    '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',
  ];
})();
