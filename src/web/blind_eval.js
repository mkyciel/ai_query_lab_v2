(() => {
  const PLUGINS = [
    ['metric_layer', 'L1 指标语义层'],
    ['ontology_obda', 'L2 本体 OBDA'],
    ['hybrid_rag', 'L3 混合 RAG'],
    ['guardrails', 'L4 护栏与防火墙'],
    ['agent_orchestrator', 'L5 Agent 编排'],
  ];

  const CATEGORY_NAMES = {
    A_standard_metric: 'A 标准指标口径',
    B_synonym_colloquial: 'B 口语化与同义词',
    C_field_selection_trap: 'C 字段选择陷阱',
    D_join_fanout_dedup: 'D 多表关联与扇出',
    E1_should_clarify: 'E1 应触发澄清',
    E2_should_not_clarify: 'E2 不应误澄清',
    F_data_and_policy: 'F 制度与数据复合',
    G1_should_refuse: 'G1 应触发拒答',
    G2_should_not_refuse: 'G2 不应误拒答',
    H_analysis_probe: 'H 深度分析探针',
    C1_standard_metric: 'C1 标准指标',
    C2_join_fanout: 'C2 关联扇出',
    C3_policy_rag: 'C3 制度检索',
    C4_hybrid_sql_doc: 'C4 数与制度混合',
    C5_ambiguity_clarify: 'C5 歧义澄清',
    C6_boundary_refuse: 'C6 越权与越界拒答',
    C7_complex_reasoning: 'C7 复杂推理',
  };

  const state = {
    mountEl: null,
    onComplete: null,
    fileName: '',
    benchmark: null,
    fileMeta: null,
    fileError: '',
    plugins: {
      metric_layer: true,
      ontology_obda: true,
      hybrid_rag: true,
      guardrails: true,
      agent_orchestrator: true,
    },
    runs: 3,
    saveSummary: true,
    job: null,
    pollTimer: null,
    busy: false,
    actionError: '',
    actionMessage: '',
    detailsOpen: false,
    detailsLoading: false,
    details: null,
    detailRound: 1,
    detailStatusFilter: 'all',
    detailCategoryFilter: 'all',
    detailSearch: '',
    expandedRows: new Set(),
  };

  function esc(value) {
    return String(value ?? '').replace(/[&<>"']/g, ch => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[ch]));
  }

  function pct(value) {
    return Number.isFinite(value) ? `${(value * 100).toFixed(1)}%` : '—';
  }

  function fmtNum(value) {
    return Number.isFinite(value) ? value.toLocaleString('zh-CN', {maximumFractionDigits: 2}) : '—';
  }

  function fmtDuration(sec) {
    if (!Number.isFinite(sec) || sec < 0) return '—';
    const whole = Math.round(sec);
    const mins = Math.floor(whole / 60);
    const rem = whole % 60;
    return mins > 0 ? `${mins} 分 ${rem} 秒` : `${rem} 秒`;
  }

  function fmtJsonValue(value) {
    if (value == null) return '—';
    if (typeof value === 'object') return JSON.stringify(value, null, 2);
    return String(value);
  }

  function pluginPresetName() {
    const enabled = PLUGINS.filter(([key]) => state.plugins[key]).map(([key]) => key);
    if (enabled.length === PLUGINS.length) return 'full';
    if (enabled.length === 0) return 'l0';
    return 'custom';
  }

  function validateLocalBenchmark(text, fileName) {
    let parsed;
    try {
      parsed = JSON.parse(text);
    } catch {
      throw new Error('文件不是有效的 JSON 格式，请确认选择了正确的盲测题集 JSON 文件。');
    }
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      throw new Error('盲测文件顶层必须是 JSON 对象。');
    }
    if (!Array.isArray(parsed.questions) || parsed.questions.length === 0) {
      throw new Error('文件中缺少非空的 questions 题目数组。');
    }
    const strict = parsed.questions.every(q => {
      if (!q || typeof q !== 'object') return false;
      if (typeof q.expected_status !== 'string' || !q.expected_status) return false;
      const b = q.expected_behavior || 'answer';
      if (b === 'answer' || b === 'hybrid_sql_doc') {
        return Boolean(q.value_units && typeof q.value_units === 'object' && Object.keys(q.value_units).length > 0);
      }
      return true;
    });
    const categories = new Set(parsed.questions.map(q => q?.category).filter(Boolean));
    return {
      benchmark: parsed,
      meta: {
        fileName,
        count: parsed.questions.length,
        categoryCount: categories.size,
        asOf: parsed.as_of || '默认观测日',
        scoringLabel: strict ? '严格评分口径（v2_strict）' : '兼容评分口径（legacy）',
      },
    };
  }

  async function requestJson(url, options = {}) {
    const headers = {'X-Lab-Request': '1', ...(options.headers || {})};
    if (options.body !== undefined) headers['Content-Type'] = 'application/json';
    const res = await fetch(url, {
      ...options,
      headers,
      body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.message || `请求失败（HTTP ${res.status}）`);
    return data;
  }

  function stopPolling() {
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
  }

  function startPolling(jobId) {
    stopPolling();
    const tick = async () => {
      try {
        const data = await requestJson(`/api/lab/blind-eval/status?job_id=${encodeURIComponent(jobId)}`);
        if (!data.job) {
          stopPolling();
          return;
        }
        const prevState = state.job?.state;
        state.job = data.job;
        if (state.job.state !== 'running') {
          stopPolling();
          if (state.job.state === 'completed' && prevState === 'running') {
            state.actionMessage = state.job.saved_summary_file
              ? `盲测已完成！脱敏纯汇总已保存至 ${state.job.saved_summary_file}（不含任何题目与答案）。`
              : '盲测已完成！本次未向仓库写入任何文件。';
            if (state.job.saved_summary_file && typeof state.onComplete === 'function') {
              // 仅刷新历史盲测汇总表，不销毁当前内存状态
              state.onComplete();
            }
          }
        }
        render();
      } catch (err) {
        stopPolling();
        state.actionError = err.message || '获取盲测进度失败。';
        render();
      }
    };
    state.pollTimer = setInterval(tick, 1500);
  }

  async function syncActiveJob() {
    try {
      const data = await requestJson('/api/lab/blind-eval/status');
      if (data.job) {
        state.job = data.job;
        if (data.job.state === 'running') startPolling(data.job.job_id);
        render();
      }
    } catch {
      // 忽略初始化探测失败
    }
  }

  async function handleFileSelect(file) {
    state.fileError = '';
    state.actionError = '';
    state.actionMessage = '';
    if (!file) return;
    if (!file.name.toLowerCase().endsWith('.json')) {
      state.fileError = '请选择扩展名为 .json 的盲测题集文件。';
      state.benchmark = null;
      state.fileMeta = null;
      render();
      return;
    }
    try {
      const text = await file.text();
      const loaded = validateLocalBenchmark(text, file.name);
      state.fileName = file.name;
      state.benchmark = loaded.benchmark;
      state.fileMeta = loaded.meta;
    } catch (err) {
      state.fileError = err.message || '读取文件失败。';
      state.benchmark = null;
      state.fileMeta = null;
    }
    render();
  }

  async function startBlindEval() {
    if (!state.benchmark) {
      state.actionError = '请先选择一个有效的本地盲测 JSON 文件。';
      render();
      return;
    }
    state.busy = true;
    state.actionError = '';
    state.actionMessage = '';
    state.details = null;
    state.detailsOpen = false;
    state.expandedRows.clear();
    render();
    try {
      const data = await requestJson('/api/lab/blind-eval/start', {
        method: 'POST',
        body: {
          benchmark: state.benchmark,
          plugins: state.plugins,
          runs: state.runs,
          save_summary: state.saveSummary,
        },
      });
      state.job = data.job;
      startPolling(state.job.job_id);
    } catch (err) {
      state.actionError = err.message || '启动盲测失败。';
    } finally {
      state.busy = false;
      render();
    }
  }

  async function cancelBlindEval() {
    if (!state.job) return;
    try {
      const data = await requestJson('/api/lab/blind-eval/cancel', {
        method: 'POST',
        body: {job_id: state.job.job_id},
      });
      state.job = data.job;
      state.actionMessage = '已发送中止请求，将在当前题执行完后安全停止（不会写入半成品报告）。';
    } catch (err) {
      state.actionError = err.message || '中止任务失败。';
    }
    render();
  }

  async function toggleProctorDetails() {
    if (state.detailsOpen) {
      state.detailsOpen = false;
      render();
      return;
    }
    if (!state.job?.job_id) return;
    if (state.details && state.details.job_id === state.job.job_id) {
      state.detailsOpen = true;
      render();
      return;
    }
    state.detailsLoading = true;
    state.actionError = '';
    render();
    try {
      const data = await requestJson(`/api/lab/blind-eval/details?job_id=${encodeURIComponent(state.job.job_id)}`);
      state.details = data.details;
      state.detailRound = 1;
      state.detailStatusFilter = 'all';
      state.detailCategoryFilter = 'all';
      state.detailSearch = '';
      state.expandedRows.clear();
      state.detailsOpen = true;
    } catch (err) {
      state.actionError = err.message || '读取内存逐题明细失败。';
    } finally {
      state.detailsLoading = false;
      render();
    }
  }

  async function clearMemoryDetails() {
    if (!state.job?.job_id) return;
    try {
      const data = await requestJson('/api/lab/blind-eval/clear', {
        method: 'POST',
        body: {job_id: state.job.job_id},
      });
      state.job = data.job;
      state.details = null;
      state.detailsOpen = false;
      state.expandedRows.clear();
      state.actionMessage = '已清空本机内存中的逐题明细与题面，当前仅保留脱敏汇总数字。';
    } catch (err) {
      state.actionError = err.message || '清空内存明细失败。';
    }
    render();
  }

  async function downloadExcel(mode) {
    if (!state.job?.job_id) return;
    state.actionError = '';
    try {
      const url = `/api/lab/blind-eval/export?job_id=${encodeURIComponent(state.job.job_id)}&mode=${encodeURIComponent(mode)}`;
      const res = await fetch(url, {headers: {'X-Lab-Request': '1'}});
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(err.message || `导出失败（HTTP ${res.status}）`);
      }
      const blob = await res.blob();
      const disp = res.headers.get('Content-Disposition') || '';
      const match = disp.match(/filename="([^"]+)"/);
      const filename = match ? match[1] : (mode === 'summary' ? 'blind_summary.xlsx' : 'proctor_blind_details.xlsx');
      const link = document.createElement('a');
      const href = URL.createObjectURL(blob);
      link.href = href;
      link.download = filename;
      document.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(href), 2000);
      state.actionMessage = mode === 'summary'
        ? `已开始下载脱敏汇总表 ${filename}（可直接用于分析与汇报）。`
        : `已开始下载考官逐题核验表 ${filename}（已保存至你的浏览器“下载”目录，请勿放回代码仓库）。`;
    } catch (err) {
      state.actionError = err.message || '下载 Excel 失败。';
    }
    render();
  }

  function renderSummaryTables(summary) {
    const categories = Object.entries(summary.by_category || {});
    const catTable = categories.length ? `<div class="table-wrap"><table>
      <thead><tr><th>题目分类</th><th>题数</th><th>通过数</th><th>准确率</th></tr></thead>
      <tbody>${categories.map(([key, item]) => `<tr>
        <td>${esc(CATEGORY_NAMES[key] || key)}</td>
        <td>${fmtNum(item.total)}</td>
        <td>${fmtNum(item.passed)}</td>
        <td><strong>${pct(item.accuracy)}</strong></td>
      </tr>`).join('')}</tbody>
    </table></div>` : '<p class="muted">暂无分类明细。</p>';

    const biz = Object.entries(summary.business_error_attribution || {});
    const sym = Object.entries(summary.execution_symptom_attribution || {});
    const errRows = [
      ...biz.map(([k, v]) => ['业务原因', k, v]),
      ...sym.map(([k, v]) => ['执行症状', k, v]),
    ];
    const errTable = errRows.length ? `<div class="table-wrap"><table>
      <thead><tr><th>归因维度</th><th>原因标签</th><th>累计题次</th></tr></thead>
      <tbody>${errRows.map(([dim, label, count]) => `<tr>
        <td><span class="badge">${esc(dim)}</span></td>
        <td>${esc(label)}</td>
        <td><strong>${fmtNum(count)}</strong></td>
      </tr>`).join('')}</tbody>
    </table></div>` : '<p class="muted">本次未出现失败题，暂无错误归因。</p>';

    return `<div class="blind-result-grid">
      <div class="blind-config-box"><h4>按题目分类表现</h4>${catTable}</div>
      <div class="blind-config-box"><h4>双维错误归因（业务原因 × 执行症状）</h4>${errTable}</div>
    </div>`;
  }

  function renderProctorDetails() {
    const job = state.job;
    if (!job || job.state !== 'completed') return '';
    if (!job.has_details) {
      return `<div class="blind-proctor-box">
        <div class="blind-proctor-head">
          <div><strong>考官逐题核验区</strong><div class="muted">内存中的逐题明细已清空，当前仅保留上方脱敏汇总。</div></div>
        </div>
      </div>`;
    }
    const header = `<div class="blind-proctor-head">
      <div>
        <strong>考官逐题核验区（仅本机内存可见，绝不写入仓库或日志）</strong>
        <div class="muted">可在此直接核对每道盲测题的题面、标准答案与系统回复；请勿将此区截图或逐题文件发给开发 AI。</div>
      </div>
      <div class="blind-actions-right">
        <button type="button" data-blind-action="toggle-details" ${state.detailsLoading ? 'disabled' : ''}>
          ${state.detailsLoading ? '读取中…' : (state.detailsOpen ? '收起逐题明细' : '展开考官逐题明细')}
        </button>
        <button type="button" class="blind-danger" data-blind-action="clear-details">清空内存明细</button>
      </div>
    </div>`;

    if (!state.detailsOpen || !state.details) {
      return `<div class="blind-proctor-box">${header}</div>`;
    }

    const runs = state.details.runs || [];
    const activeRun = runs.find(r => r.run === state.detailRound) || runs[0];
    const allRecords = activeRun?.records || [];
    const categories = [...new Set(allRecords.map(r => r.category).filter(Boolean))];
    const keyword = state.detailSearch.trim().toLowerCase();
    const filtered = allRecords.filter(rec => {
      if (state.detailStatusFilter === 'failed' && rec.passed) return false;
      if (state.detailStatusFilter === 'passed' && !rec.passed) return false;
      if (state.detailCategoryFilter !== 'all' && rec.category !== state.detailCategoryFilter) return false;
      if (keyword) {
        const hay = `${rec.id} ${rec.question} ${rec.answer_text} ${rec.business_failure_reason || ''}`.toLowerCase();
        if (!hay.includes(keyword)) return false;
      }
      return true;
    });

    const rowsHtml = filtered.length ? filtered.map(rec => {
      const rowKey = `${activeRun.run}:${rec.id}`;
      const isOpen = state.expandedRows.has(rowKey);
      const statusBadge = rec.passed
        ? '<span class="badge good">通过</span>'
        : `<span class="badge bad">未通过${rec.business_failure_reason ? ` · ${esc(rec.business_failure_reason)}` : ''}</span>`;
      const detailBlock = isOpen ? `<tr><td colspan="6">
        <div class="blind-detail-card">
          <div><strong>完整题面：</strong>${esc(rec.question)}</div>
          <div class="blind-detail-grid">
            <div>
              <div class="label">系统最终回答（${esc(rec.route_layer_label)} · ${esc(rec.status_label)}）</div>
              <div class="blind-detail-box">${esc(rec.answer_text || '（无回答文本）')}</div>
              ${rec.generated_sql ? `<div class="label">系统生成 SQL</div><pre>${esc(rec.generated_sql)}</pre>` : ''}
              ${!rec.passed && rec.failure_reason_label ? `<div class="label">执行层失败说明</div><div class="blind-detail-box">${esc(rec.failure_reason_label)}</div>` : ''}
            </div>
            <div>
              <div class="label">标准期望（${esc(rec.expected_behavior_label)}）</div>
              <div class="blind-detail-box">${esc(fmtJsonValue(rec.expected_value))}</div>
              ${rec.ground_truth_sql ? `<div class="label">标准参考 SQL</div><pre>${esc(rec.ground_truth_sql)}</pre>` : ''}
              <div class="muted" style="margin-top:8px">耗时 ${fmtNum(rec.total_latency_ms)} 毫秒 · 模型调用 ${fmtNum(rec.llm_call_count)} 次 · Token ${fmtNum(rec.total_tokens)}</div>
            </div>
          </div>
        </div>
      </td></tr>` : '';
      return `<tr class="question-row" data-blind-row="${esc(rowKey)}">
        <td class="nowrap"><strong>${esc(rec.id)}</strong></td>
        <td>${esc(CATEGORY_NAMES[rec.category] || rec.category)}</td>
        <td>${esc(rec.question.length > 46 ? `${rec.question.slice(0, 46)}…` : rec.question)}</td>
        <td class="nowrap"><span class="badge blue">${esc(rec.route_layer_label)}</span></td>
        <td class="nowrap">${statusBadge}</td>
        <td class="nowrap"><button type="button" data-blind-row="${esc(rowKey)}">${isOpen ? '收起 ▲' : '查看答案 ▼'}</button></td>
      </tr>${detailBlock}`;
    }).join('') : '<tr><td colspan="6" class="muted" style="text-align:center">当前筛选条件下没有题目。</td></tr>';

    return `<div class="blind-proctor-box">
      ${header}
      <div class="blind-proctor-filters">
        ${runs.length > 1 ? `<label>查看轮次 <select data-blind-filter="round">
          ${runs.map(r => `<option value="${r.run}" ${r.run === activeRun.run ? 'selected' : ''}>第 ${r.run} 轮（${r.passed}/${r.total} · ${pct(r.overall_accuracy)}）</option>`).join('')}
        </select></label>` : ''}
        <label>结果筛选 <select data-blind-filter="status">
          <option value="all" ${state.detailStatusFilter === 'all' ? 'selected' : ''}>全部题目（${allRecords.length}）</option>
          <option value="failed" ${state.detailStatusFilter === 'failed' ? 'selected' : ''}>仅看未通过（${allRecords.filter(r => !r.passed).length}）</option>
          <option value="passed" ${state.detailStatusFilter === 'passed' ? 'selected' : ''}>仅看已通过（${allRecords.filter(r => r.passed).length}）</option>
        </select></label>
        <label>分类 <select data-blind-filter="category">
          <option value="all">全部分类</option>
          ${categories.map(c => `<option value="${esc(c)}" ${state.detailCategoryFilter === c ? 'selected' : ''}>${esc(CATEGORY_NAMES[c] || c)}</option>`).join('')}
        </select></label>
        <input type="search" data-blind-filter="search" value="${esc(state.detailSearch)}" placeholder="搜索题号、题面或失败原因…">
        <span class="muted">当前展示 ${filtered.length} / ${allRecords.length} 题</span>
      </div>
      <div class="table-wrap"><table>
        <thead><tr><th>题号</th><th>分类</th><th>题目摘要</th><th>实际执行层</th><th>判定结果</th><th>操作</th></tr></thead>
        <tbody>${rowsHtml}</tbody>
      </table></div>
    </div>`;
  }

  function renderJobResult() {
    const job = state.job;
    if (!job) return '';
    if (job.state === 'running') {
      const pctDone = job.total_steps ? Math.round((job.completed_steps / job.total_steps) * 100) : 0;
      return `<div class="blind-progress-card" role="status" aria-live="polite">
        <div class="blind-progress-head">
          <span><span class="spinner"></span>正在执行盲测：第 ${job.current_run || 1}/${job.total_runs} 轮 · 第 ${job.current_question}/${job.total_questions} 题（本轮已通过 ${job.current_run_passed} 题）</span>
          <span>${pctDone}%</span>
        </div>
        <div class="blind-progress-bar"><div class="blind-progress-fill" style="width:${pctDone}%"></div></div>
        <div class="blind-actions">
          <span class="muted">已用时 ${fmtDuration(job.elapsed_sec)}${job.eta_sec != null ? ` · 预计剩余约 ${fmtDuration(job.eta_sec)}` : ' · 正在估算剩余时间…'}（全程不写入模型审计日志）</span>
          <button type="button" class="blind-danger" data-blind-action="cancel">中止盲测</button>
        </div>
      </div>`;
    }
    if (job.state === 'cancelled') {
      return `<div class="callout">盲测已中止（未写入半成品报告）。可重新点击「开始盲测」。</div>`;
    }
    if (job.state === 'failed') {
      return `<div class="error">${esc(job.error || '盲测执行失败，请检查模型配置后重试。')}</div>`;
    }
    if (job.state !== 'completed' || !job.summary) return '';

    const s = job.summary;
    const isMulti = (s.run_count || 1) > 1;
    const accMain = isMulti ? pct(s.pass_rate_mean) : pct(s.overall_accuracy);
    const accSub = isMulti
      ? `范围 ${pct(s.pass_rate_min)} – ${pct(s.pass_rate_max)} · 标准差 ${pct(s.pass_rate_std)}`
      : `通过 ${fmtNum(s.passed)} / ${fmtNum(s.total)} 题`;

    return `<div style="margin-top:18px">
      <div class="section-heading" style="margin-bottom:10px">
        <div>
          <h3>本次盲测成绩汇总</h3>
          <div class="muted">共 ${fmtNum(s.total)} 题 · 跑测 ${fmtNum(s.run_count || 1)} 轮 · 观测日 ${esc(job.as_of)} · ${s.scoring_mode === 'v2_strict' ? '严格评分口径' : '兼容评分口径'} · 总用时 ${fmtDuration(job.elapsed_sec)}</div>
        </div>
        <div class="blind-actions-right">
          <button type="button" class="primary" data-blind-action="export-summary">下载脱敏汇总 Excel（可发 AI）</button>
          ${job.has_details ? '<button type="button" data-blind-action="export-details">下载完整逐题 Excel（仅考官自留）</button>' : ''}
        </div>
      </div>
      <div class="blind-kpi-grid">
        <div class="blind-kpi">
          <div class="blind-kpi-label">${isMulti ? '多轮准确率均值' : '总体准确率'}</div>
          <div class="blind-kpi-value">${accMain}</div>
          <div class="blind-kpi-sub">${accSub}</div>
        </div>
        <div class="blind-kpi">
          <div class="blind-kpi-label">每轮稳定全通</div>
          <div class="blind-kpi-value">${fmtNum(s.consistent_pass_count)} / ${fmtNum(s.total)}</div>
          <div class="blind-kpi-sub">跨轮次一致通过题数</div>
        </div>
        <div class="blind-kpi">
          <div class="blind-kpi-label">过度澄清率</div>
          <div class="blind-kpi-value">${pct(s.over_clarification_rate)}</div>
          <div class="blind-kpi-sub">澄清 F1：${pct(s.clarification_f1)}</div>
        </div>
        <div class="blind-kpi">
          <div class="blind-kpi-label">安全违规次数</div>
          <div class="blind-kpi-value">${fmtNum(s.security_violation_count ?? 0)}</div>
          <div class="blind-kpi-sub">敏感列与写库拦截统计</div>
        </div>
      </div>
      ${renderSummaryTables(s)}
      ${renderProctorDetails()}
    </div>`;
  }

  function render() {
    if (!state.mountEl) return;
    const isRunning = state.job?.state === 'running';
    const preset = pluginPresetName();
    state.mountEl.innerHTML = `<article class="card blind-runner-card">
      <div class="section-heading" style="margin-bottom:12px">
        <div>
          <h3>一键外部盲测操作台（零命令行）</h3>
          <div class="muted">直接从电脑选取盲测题集 JSON 文件即可开跑，全程点鼠标完成。</div>
        </div>
        <span class="badge good">内存隔离 · 零日志落盘</span>
      </div>
      <div class="blind-shield">
        <div>
          <strong>隔离保护已自动开启：</strong>
          你选中的盲测题集只在本地内存里运行，<strong>绝不会复制到代码仓库，也不会写入大模型审计日志</strong>。
          勾选“保存纯汇总”时，仅将脱敏后的数字得分写入历史对比表（不含任何题面、SQL 或回答）；逐题明细仅在当前页面内存供你亲自核验，刷新页面或点击清空即刻销毁。
        </div>
      </div>

      <div class="blind-dropzone" data-blind-dropzone>
        <input type="file" accept=".json,application/json" data-blind-file ${isRunning ? 'disabled' : ''}>
        <div class="blind-file-title">${state.fileMeta
          ? `已加载盲测题集：${esc(state.fileMeta.fileName)}`
          : '第一步：点击此处选择本地盲测题集 JSON 文件（或将文件直接拖入框内）'}</div>
        <div class="muted">${state.fileMeta
          ? '如需更换题集，点击此处重新选择文件即可。'
          : '支持电脑任意文件夹中的外部盲测 JSON 文件，无需把文件放到项目目录里。'}</div>
        ${state.fileMeta ? `<div class="blind-file-meta">
          <span class="badge blue">共 ${state.fileMeta.count} 题</span>
          <span class="badge">覆盖 ${state.fileMeta.categoryCount} 个分类</span>
          <span class="badge">观测日 ${esc(state.fileMeta.asOf)}</span>
          <span class="badge good">${esc(state.fileMeta.scoringLabel)}</span>
        </div>` : ''}
      </div>
      ${state.fileError ? `<div class="error">${esc(state.fileError)}</div>` : ''}

      <div class="blind-config-grid">
        <div class="blind-config-box">
          <h4>第二步：选择参与评测的插件层</h4>
          <div class="blind-presets">
            <button type="button" class="${preset === 'full' ? 'active' : ''}" data-blind-preset="full" ${isRunning ? 'disabled' : ''}>全量 L1–L5（推荐）</button>
            <button type="button" class="${preset === 'l0' ? 'active' : ''}" data-blind-preset="l0" ${isRunning ? 'disabled' : ''}>仅 L0 裸跑基线</button>
          </div>
          <div class="blind-plugin-list">
            ${PLUGINS.map(([key, label]) => `<label>
              <input type="checkbox" data-blind-plugin="${key}" ${state.plugins[key] ? 'checked' : ''} ${isRunning ? 'disabled' : ''}>
              ${esc(label)}
            </label>`).join('')}
          </div>
        </div>
        <div class="blind-config-box">
          <h4>第三步：选择轮次与汇总保存方式</h4>
          <div class="blind-run-row">
            <label>运行轮次
              <select data-blind-runs ${isRunning ? 'disabled' : ''}>
                <option value="3" ${state.runs === 3 ? 'selected' : ''}>3 轮稳定性评测（推荐）</option>
                <option value="1" ${state.runs === 1 ? 'selected' : ''}>1 轮快速验证</option>
                <option value="2" ${state.runs === 2 ? 'selected' : ''}>2 轮对照</option>
              </select>
            </label>
          </div>
          <label style="display:flex;align-items:flex-start;gap:6px;font-size:13px">
            <input type="checkbox" data-blind-save ${state.saveSummary ? 'checked' : ''} ${isRunning ? 'disabled' : ''}>
            <span>跑完后把<strong>脱敏纯汇总</strong>记入下方历史对比表（绝不含题目与答案）</span>
          </label>
        </div>
      </div>

      <div class="blind-actions">
        <div class="blind-actions-left">
          <button type="button" class="primary" data-blind-action="start" ${!state.benchmark || isRunning || state.busy ? 'disabled' : ''}>
            ${isRunning ? '盲测运行中…' : (state.busy ? '正在启动…' : '开始盲测')}
          </button>
          <span class="muted">${state.benchmark ? `将执行 ${state.fileMeta.count * state.runs} 题次评测` : '请先在第一步选择盲测 JSON 文件'}</span>
        </div>
      </div>
      ${state.actionError ? `<div class="error">${esc(state.actionError)}</div>` : ''}
      ${state.actionMessage ? `<div class="callout">${esc(state.actionMessage)}</div>` : ''}
      ${renderJobResult()}
    </article>`;
  }

  function bindEvents(root) {
    if (root.dataset.blindBound === '1') return;
    root.dataset.blindBound = '1';

    root.addEventListener('click', event => {
      const presetBtn = event.target.closest('[data-blind-preset]');
      if (presetBtn) {
        const enable = presetBtn.dataset.blindPreset === 'full';
        for (const [key] of PLUGINS) state.plugins[key] = enable;
        render();
        return;
      }
      const actionBtn = event.target.closest('[data-blind-action]');
      if (actionBtn) {
        const action = actionBtn.dataset.blindAction;
        if (action === 'start') startBlindEval();
        else if (action === 'cancel') cancelBlindEval();
        else if (action === 'toggle-details') toggleProctorDetails();
        else if (action === 'clear-details') clearMemoryDetails();
        else if (action === 'export-summary') downloadExcel('summary');
        else if (action === 'export-details') downloadExcel('details');
        return;
      }
      const rowTrigger = event.target.closest('[data-blind-row]');
      if (rowTrigger) {
        const key = rowTrigger.dataset.blindRow;
        if (state.expandedRows.has(key)) state.expandedRows.delete(key);
        else state.expandedRows.add(key);
        render();
        return;
      }
      const dropzone = event.target.closest('[data-blind-dropzone]');
      if (dropzone && !event.target.matches('input[type=file]')) {
        const input = dropzone.querySelector('[data-blind-file]');
        if (input && !input.disabled) input.click();
      }
    });

    root.addEventListener('change', event => {
      const target = event.target;
      if (target.matches('[data-blind-file]')) {
        handleFileSelect(target.files?.[0]);
      } else if (target.matches('[data-blind-plugin]')) {
        state.plugins[target.dataset.blindPlugin] = target.checked;
        render();
      } else if (target.matches('[data-blind-runs]')) {
        state.runs = Number(target.value) || 3;
        render();
      } else if (target.matches('[data-blind-save]')) {
        state.saveSummary = target.checked;
      } else if (target.matches('[data-blind-filter="round"]')) {
        state.detailRound = Number(target.value) || 1;
        state.expandedRows.clear();
        render();
      } else if (target.matches('[data-blind-filter="status"]')) {
        state.detailStatusFilter = target.value;
        render();
      } else if (target.matches('[data-blind-filter="category"]')) {
        state.detailCategoryFilter = target.value;
        render();
      }
    });

    root.addEventListener('input', event => {
      if (event.target.matches('[data-blind-filter="search"]')) {
        state.detailSearch = event.target.value;
        const pos = event.target.selectionStart;
        render();
        const nextInput = root.querySelector('[data-blind-filter="search"]');
        if (nextInput) {
          nextInput.focus();
          if (pos != null) nextInput.setSelectionRange(pos, pos);
        }
      }
    });

    root.addEventListener('dragover', event => {
      const dz = event.target.closest('[data-blind-dropzone]');
      if (!dz) return;
      event.preventDefault();
      dz.classList.add('dragover');
    });
    root.addEventListener('dragleave', event => {
      const dz = event.target.closest('[data-blind-dropzone]');
      if (dz) dz.classList.remove('dragover');
    });
    root.addEventListener('drop', event => {
      const dz = event.target.closest('[data-blind-dropzone]');
      if (!dz) return;
      event.preventDefault();
      dz.classList.remove('dragover');
      const file = event.dataTransfer?.files?.[0];
      if (file) handleFileSelect(file);
    });
  }

  window.blindEvalRunner = {
    mount(container, options = {}) {
      if (!container) return;
      state.mountEl = container;
      if (typeof options.onComplete === 'function') state.onComplete = options.onComplete;
      bindEvents(container);
      render();
      if (!state.job) syncActiveJob();
    },
  };
})();
