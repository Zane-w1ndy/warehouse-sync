const state = {
  parts: [],
  summary: null,
  audit: { items: [], total: 0, has_more: false, offset: 0 },
  version: 0,
  epoch: '',
  polling: false,
  token: localStorage.getItem('warehouse_auth_token') || '',
  authRequired: false,
  authenticated: false,
  about: null,
  movement: { partId: null, kind: 'inbound', version: null },
  adjustSnapshot: null,
  external: null,
  locations: [],
  alerts: null,
  reportDays: 7,
  reportRequestId: 0,
  dashboardRequestId: 0,
  utilizationRequestId: 0,
  traceRequestId: 0,
  slowMovingRequestId: 0,
  stockFlowRequestId: 0,
  slowMovingReport: null,
  slowMovingQuery: null,
  stockFlowQuery: null,
  downloadRequestIds: {},
  agingRequestId: 0,
  outstandingRequestId: 0,
  agingQuery: null,
  outstandingQuery: null,
  varianceRequestId: 0,
  provisionRequestId: 0,
  varianceQuery: null,
  provisionQuery: null,
  replenishmentRequestId: 0,
  replenishmentQuery: null,
  transferAdviceRequestId: 0,
  transferAdviceQuery: null,
  forecastRequestId: 0,
  forecastQuery: null,
  cyclePlanRequestId: 0,
  cyclePlanQuery: null,
  stockoutRequestId: 0,
  stockoutQuery: null,
  scorecardRequestId: 0,
  scorecardQuery: null,
  lastAnalysisQueries: {},
  analysisReloadId: 0,
  fefoRequestId: 0,
};
const SYNC_INTERVAL_MS = 2000;
const $ = (selector) => document.querySelector(selector);
const esc = (value) => String(value ?? '').replace(/[&<>'"]/g, (char) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;' }[char]));
const number = (value) => typeof value === 'string' && /^-?[0-9]+$/.test(value)
  ? BigInt(value).toLocaleString('zh-CN') : Number(value || 0).toLocaleString('zh-CN');
const money = (value) => '¥' + Number(value || 0).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const ACTION_LABELS = { create: '新增零部件', update: '更新零部件', delete: '删除零部件', movement: '登记库存变更', adjust: '盘点调整', needs_recount: '盘点快照失效', restore: '恢复备份', import: '导入 CSV', external_sync: '外部数据库导入', transfer: '库存调拨', reverse: '盘点冲销', inbound: '批量入库', loan: '借出登记', return: '归还登记', adjustment: '盘点调整单', template: '属性模板', expire: '效期状态刷新', reconcile: '库存对账修复', release: '隔离放行/状态转换' };
const KIND_LABELS = { inbound: '入库', outbound: '出库', loss: '损耗' };
const REASONS = {
  inbound: ['采购入库', '退货入库', '其他'],
  outbound: ['领用出库', '销售出库', '其他'],
  loss: ['损坏', '丢失', '过期', '其他'],
};

async function api(path, options = {}) {
  const headers = { 'Content-Type': 'application/json', ...(options.headers || {}) };
  if (state.token) headers['X-Auth-Token'] = state.token;
  const response = await fetch(path, { ...options, headers });
  let data = {};
  try { data = await response.json(); } catch (error) { data = { error: '服务返回了无效数据' }; }
  if (!response.ok) {
    if (response.status === 401 && !path.startsWith('/api/auth/')) openAuthModal();
    const error = new Error(data.error || `请求失败 ${response.status}`);
    error.status = response.status;
    throw error;
  }
  return data;
}

function showToast(message, error = false) {
  const toast = $('#toast');
  toast.textContent = message;
  toast.style.background = error ? '#c84f59' : '#142033';
  toast.classList.remove('hidden');
  clearTimeout(showToast.timer);
  showToast.timer = setTimeout(() => toast.classList.add('hidden'), 3200);
}

/* ---------------- 认证 ---------------- */
async function refreshAuthStatus() {
  const result = await api('/api/auth/status');
  state.authRequired = result.required;
  state.authenticated = result.authenticated;
  renderAuthButton();
}
function renderAuthButton() {
  const button = $('#auth-button');
  button.classList.toggle('is-open', !state.authRequired);
  button.classList.toggle('is-locked', state.authRequired && !state.authenticated);
  button.textContent = !state.authRequired ? '🔓 未设口令' : (state.authenticated ? '🔓 已解锁' : '🔒 解锁管理');
}
function openAuthModal() {
  $('#auth-error').textContent = '';
  $('#auth-password').value = '';
  $('#auth-modal').classList.remove('hidden');
  setTimeout(() => $('#auth-password').focus(), 60);
}
async function submitAuth(event) {
  event.preventDefault();
  try {
    const result = await api('/api/auth/login', { method: 'POST', body: JSON.stringify({ password: $('#auth-password').value }) });
    state.token = result.token;
    localStorage.setItem('warehouse_auth_token', result.token);
    state.authenticated = true;
    $('#auth-modal').classList.add('hidden');
    renderAuthButton();
    showToast('已解锁管理权限');
  } catch (error) {
    $('#auth-error').textContent = error.message;
  }
}
async function handleAuthButton() {
  if (!state.authRequired) { showToast('当前未设置管理员口令；启动时加 --password 即可启用'); return; }
  if (state.authenticated) {
    if (!confirm('锁定管理权限？锁定后修改数据需要重新输入口令。')) return;
    state.token = '';
    localStorage.removeItem('warehouse_auth_token');
    state.authenticated = false;
    renderAuthButton();
    showToast('已锁定管理权限');
    return;
  }
  openAuthModal();
}

/* ---------------- 仪表盘 ---------------- */
async function loadDashboard() {
  const requestId = ++state.dashboardRequestId;
  const data = await api('/api/dashboard?audit_limit=6');
  // 手动刷新和自动同步共用序号，迟到响应不能写状态或触发附属看板刷新。
  if (requestId !== state.dashboardRequestId) return;
  const dataChanged = state.version !== data.version || state.epoch !== (data.epoch || '');
  if (dataChanged && typeof invalidateInventoryPanels === 'function') invalidateInventoryPanels();
  const summary = data.summary;
  state.summary = summary;
  state.parts = data.parts;
  state.version = data.version;
  state.epoch = data.epoch || '';
  $('#part-count').textContent = number(summary.part_count);
  $('#total-stock').textContent = number(summary.total_stock);
  $('#total-value').textContent = money(summary.total_value);
  $('#low-count').textContent = number(summary.low_count);
  $('#total-loss').textContent = number(summary.total_loss);
  $('#version-label').textContent = `v${summary.version}`;
  $('#connection-label').textContent = '局域网同步正常';
  $('#footer-status').textContent = `最后同步 ${new Date().toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })}`;
  $('#onboarding').classList.toggle('hidden', summary.part_count > 0);
  renderWarehouse(summary.warehouses);
  renderLoss(summary.loss_reasons);
  renderParts();
  renderAudit((data.audit.items || []).slice(0, 5));
  updateWarehouses(summary.warehouses);
  updateFefoParts(dataChanged);
  await Promise.all([loadLocations(), loadAlerts(), loadReports(state.reportDays), loadOverdueLoans(), loadExpiryAlerts()]);
  if (dataChanged) scheduleAnalysisReload();
}

function renderLoadError(selector, message) {
  const node = $(selector);
  if (node) node.innerHTML = `<div class="load-error">加载失败：${esc(message)}<button class="button button-ghost" data-retry="${esc(selector)}">重试</button></div>`;
}
async function loadLocations() {
  try {
    const data = await api('/api/locations');
    state.locations = data.items || [];
    $('#location-list').innerHTML = state.locations.length ? state.locations.map((item) => `<div class="data-row"><div><b>${esc(item.name)}</b><small>${esc(item.code)} · ${esc(item.location_type)}</small></div><code>LOC:${esc(item.code)}</code></div>`).join('') : '<div class="empty-state">暂无库位</div>';
    const stock = await api('/api/stock');
    $('#stock-list').innerHTML = stock.items?.length ? stock.items.map((item) => `<div class="data-row"><div><b>${esc(item.part_name)} <small>${esc(item.part_code)}</small></b><small>${esc(item.location_code)} · 批次 ${esc(item.batch || '—')} · ${esc(item.status)}</small></div><strong>${number(item.quantity)}</strong></div>`).join('') : '<div class="empty-state">暂无库存单元</div>';
    const options = state.locations.map((item) => `<option value="${esc(item.code)}">${esc(item.name)}（${esc(item.code)}）</option>`).join('');
    $('#transfer-source').innerHTML = '<option value="">源库位</option>' + options;
    $('#transfer-target').innerHTML = '<option value="">目标库位</option>' + options;
    $('#transfer-part').innerHTML = '<option value="">选择零部件</option>' + state.parts.map((part) => `<option value="${part.id}">${esc(part.code)} · ${esc(part.name)}</option>`).join('');
  } catch (error) { renderLoadError('#location-list', error.message); renderLoadError('#stock-list', error.message); }
}
async function loadAlerts() {
  try {
    state.alerts = await api('/api/alerts');
    const count = state.alerts.count || 0;
    $('#alert-badge').textContent = count;
    $('#alert-badge').classList.toggle('hidden', count === 0);
    $('#top-alert-count').textContent = `预警 ${count}`;
    $('#top-alert-count').classList.toggle('hidden', count === 0);
    $('#low-alert-list').innerHTML = state.alerts.low_stock?.length ? state.alerts.low_stock.map((item) => `<div class="data-row"><div><b>${esc(item.name)}</b><small>${esc(item.code)} · 最低 ${number(item.min_stock)}</small></div><strong class="danger-text">缺 ${number(item.shortage)}</strong></div>`).join('') : '<div class="empty-state">暂无低库存预警</div>';
    $('#expiry-alert-list').innerHTML = state.alerts.expiring?.length ? state.alerts.expiring.map((item) => `<div class="data-row"><div><b>${esc(item.name)}</b><small>${esc(item.code)} · ${esc(item.location_code)} · ${esc(item.status)}</small></div><strong class="danger-text">${esc(item.expiry_date)}</strong></div>`).join('') : '<div class="empty-state">暂无效期预警</div>';
    const exceptions = [
      ...(state.alerts.inactive_stock || []).map(item => [item, '停用零件有库存']),
      ...(state.alerts.zero_cost_review || []).map(item => [item, '零成本待核实']),
    ];
    $('#stock-exceptions').innerHTML = exceptions.length ? exceptions.map(([item, title]) =>
      `<div class="data-row"><div><b>${esc(title)} · ${esc(item.code)}</b><small>${esc(item.location_code)} · 批次 ${esc(item.batch || '—')} · ${esc(item.status)}</small></div><strong>${number(item.quantity)}</strong></div>`
    ).join('') : '<div class="empty-state">暂无异常库存</div>';
    $('#watch-alert-list').innerHTML = state.alerts.watch_list?.length ? state.alerts.watch_list.map((item) => `<div class="data-row"><div><b>${esc(item.name)}</b><small>${esc(item.code)} · 可用 ${number(item.stock)}</small></div><button class="button button-ghost" data-unwatch="${item.id}">移除</button></div>`).join('') : '<div class="empty-state">暂无关注零部件</div>';
  } catch (error) { renderLoadError('#low-alert-list', error.message); renderLoadError('#expiry-alert-list', error.message); renderLoadError('#stock-exceptions', error.message); }
}
async function loadTransfers() {
  try {
    const data = await api('/api/transfers');
    $('#transfer-list').innerHTML = data.items?.length ? data.items.map((item) => {
      const describe = row => `批次 ${esc(row.batch || '—')}${row.serial_no ? ' · 序列 ' + esc(row.serial_no) : ''}${row.expiry_date ? ' · 效期 ' + esc(row.expiry_date) : ''}`;
      const details = item.items?.length > 1
        ? `<details><summary>${new Set(item.items.map(row => row.batch)).size > 1 ? '多批次' : describe(item)} · ${item.items.length} 条明细</summary>${item.items.map(row =>
          `<small>${describe(row)} · ${esc(row.status)} × ${number(row.quantity)}</small>`).join('')}</details>`
        : `<small>${describe(item)}</small>`;
      return `<div class="data-row"><div><b>${esc(item.code)} · ${esc(item.name)}</b><small>${esc(item.source_location_code)} → ${esc(item.target_location_code)}</small>${details}</div><strong>${number(item.quantity)}</strong></div>`;
    }).join('') : '<div class="empty-state">暂无调拨记录</div>';
  } catch (error) { renderLoadError('#transfer-list', error.message); }
}
async function loadCounts() {
  try {
    const data = await api('/api/counts');
    const labels = { draft: '草稿', needs_recount: '需重新盘点', posted: '已过账', reversed: '已冲销' };
    $('#count-list').innerHTML = data.items?.length ? data.items.map((item) => {
      const action = item.status === 'draft' ? `<button class="button button-primary" data-count-post="${item.id}">录入并过账</button>`
        : item.status === 'posted' ? `<button class="button button-ghost" data-count-reverse="${item.id}">冲销</button>`
        : esc(item.posted_at || item.snapshot_at);
      return `<div class="data-row"><div><b>${esc(item.ref_no)}</b><small>${esc(item.scope)} · ${esc(labels[item.status] || item.status)} · 快照版本 ${item.snapshot_version}</small></div><span>${action}</span></div>`;
    }).join('') : '<div class="empty-state">暂无盘点单</div>';
  } catch (error) { renderLoadError('#count-list', error.message); }
}
function renderInventoryAnalytics({ abc, inventory_concentration: concentration, health_score: health }) {
  const percent = (value) => Number(value).toLocaleString('zh-CN', { style: 'percent', maximumFractionDigits: 2 });
  const row = (title, note, value) => `<div class="data-row"><div><b>${esc(title)}</b><small>${esc(note)}</small></div><strong>${esc(value)}</strong></div>`;
  const details = (title, text) => `<details><summary>${esc(title)}</summary>${esc(text)}</details>`;
  const classes = ['A', 'B', 'C'].map((key) => {
    const group = abc.classes[key];
    return row(`${key} 类 · ${number(group.sku_count)} 个 SKU`, `可用量 ${number(group.quantity)} · 占比 ${percent(group.share)}`, money(group.amount));
  }).join('');
  const locations = concentration.by_location.map((item) =>
    row(item.location, `金额占比 ${percent(item.share)}`, money(item.amount))).join('');
  const factors = health.factors.map((item) =>
    row(item.label, `${item.unit === '分' ? '金额' : item.unit}占比 ${percent(item.share)} · 权重 ${number(item.weight)} 分`,
      `扣 ${number(item.deduction)} 分`)).join('');
  const risks = health.risks.map((item) =>
    row(item.code, `${item.reason} · ${money(item.amount)}`, `扣 ${number(item.deduction)} 分`)).join('');

  $('#inventory-analytics').innerHTML = `
    <article class="panel">
      <div class="panel-heading"><div><h2>ABC 库存分类</h2><p>${number(abc.totals.sku_count)} 个 SKU · 按可用库存金额分类</p></div>
        <span class="mini-label">${money(abc.totals.amount)}</span></div>
      ${abc.totals.sku_count ? classes : '<div class="empty-state">暂无零件</div>'}
      ${details('分类规则', abc.formula)}
    </article>
    <article class="panel">
      <div class="panel-heading"><div><h2>库存集中度</h2><p>按可用库存金额计算，HHI 越接近 1 越集中</p></div></div>
      ${concentration.empty ? '<div class="empty-state">可用库存金额为零，暂无集中度</div>' : `
        ${row('Top 5 SKU', '金额占比', percent(concentration.top5_share))}
        ${row('Top 10 SKU', '金额占比', percent(concentration.top10_share))}
        ${row('SKU 集中度 HHI', `库位 HHI ${Number(concentration.location_hhi).toFixed(4)}`, Number(concentration.hhi).toFixed(4))}
        <details><summary>库位金额分布（${number(concentration.by_location.length)}）</summary>${locations}</details>`}
    </article>
    <article class="panel report-wide">
      <div class="panel-heading"><h2>库存健康评分</h2>
        <span class="mini-label">${health.score == null ? esc(health.status) : `${number(health.score)} / 100 分`}</span></div>
      ${health.score == null ? '<div class="empty-state">暂无实物库存，无法评分</div>' : `
        <div class="page-grid">
          <div><p class="muted">评分明细</p>${factors}</div>
          <div><p class="muted">主要风险 · 按扣分排序</p>${risks || '<div class="empty-state">暂无扣分项</div>'}</div>
        </div>
        ${details('评分规则', health.formula)}`}
    </article>`;
}

// 两个日期看板独立保存已提交的条件。自动同步时不提交用户还在编辑的筛选值。
function bindDateReport(prefix, path, filename, render) {
  const form = $(`#${prefix}-filter`);
  const download = $(`#export-${prefix}`);
  let query = null;
  let latest = 0;
  function currentQuery() {
    const params = new URLSearchParams({ days: $(`#${prefix}-days`).value });
    const date = $(`#${prefix}-date`).value;
    if (date) params.set('as_of', date);
    return params.toString();
  }
  async function load() {
    const requestId = ++latest;
    if (query === null) query = currentQuery();
    download.disabled = true;
    try {
      const report = await api(`${path}?${query}`);
      if (requestId !== latest) return;
      render(report);
      // 将“今天”固定成服务端返回的日期，避免跨日导出与看板条件不同。
      download.dataset.query = new URLSearchParams({ days: report.days, as_of: report.as_of }).toString();
      download.disabled = !report.items.length || currentQuery() !== query;
    } catch (error) {
      if (requestId === latest) renderLoadError(`#${prefix}-content`, error.message);
    }
  }
  form.addEventListener('submit', event => {
    event.preventDefault();
    query = currentQuery();
    load();
  });
  form.addEventListener('input', () => { download.disabled = true; });
  download.addEventListener('click', () => exportCsv(`/api/export/${filename}?${download.dataset.query}`, filename));
  return load;
}

const EXPIRY_LABELS = { expired: '已过期', d0_30: '0–30 天', d31_60: '31–60 天', d61_90: '61–90 天', ok: '其他' };

function batchTable(title, columns, rows) {
  return `<div class="batch-scroll" tabindex="0"><table aria-label="${esc(title)}">
    <thead><tr>${columns.map(label => `<th scope="col">${esc(label)}</th>`).join('')}</tr></thead>
    <tbody>${rows.join('')}</tbody></table></div>`;
}

function batchCells(item) {
  return `<td>${esc(item.location_code)}<small>${esc(item.location_name)}</small></td>
    <td>${esc(item.batch || '—')}</td><td>${esc(item.serial_no || '—')}</td>
    <td>${esc(item.expiry_date || '未填')}${item.invalid_expiry ? '<small class="expiry-risk">日期无效，请核对</small>' : ''}</td>`;
}

function renderExpiryAlerts({ as_of, days, items, buckets, totals, by_part, by_location, formula }) {
  const cards = Object.entries(EXPIRY_LABELS).map(([key, label]) => `
    <div class="${key}">${label}<strong>${number(buckets[key].count)} 条</strong>数量 ${number(buckets[key].quantity)}</div>`);
  const summary = (title, groups, byPart) => `<details><summary>${title}（${number(groups.length)}）</summary>
    ${batchTable(title, [byPart ? '零部件' : '库位', '最早效期', '明细条数', '数量合计', '预警条数', '预警数量'],
      groups.map(g => `<tr><td>${esc(byPart ? g.code : g.location_code)}<small>${esc(byPart ? g.name : g.location_name)}</small></td>
        <td>${esc(g.earliest_expiry)}</td><td>${number(g.count)}</td><td>${number(g.quantity)}</td>
        <td>${number(g.alert_count)}</td><td>${number(g.alert_quantity)}</td></tr>`))}</details>`;
  const details = items.length ? batchTable('批次效期明细',
    ['零部件 / 规格', '库位', '批次', '序列号', '效期', '数量', '剩余天数', '分级', '出库建议'],
    items.map(item => `<tr><td><b>${esc(item.code)}</b><small>${esc(item.name)} · ${esc(item.spec || '—')}</small></td>
      ${batchCells(item)}<td>${number(item.quantity)} ${esc(item.unit)}</td><td>${number(item.days_remaining)}</td>
      <td class="${item.alert ? 'expiry-risk' : ''}">${esc(EXPIRY_LABELS[item.bucket])}${item.alert && item.bucket === 'ok' ? ' · 窗口内' : ''}</td>
      <td><button type="button" class="button button-ghost" data-fefo="${esc(item.part_id)}">FEFO</button></td></tr>`))
    : '<div class="empty-state">暂无有效期可统计的可用库存</div>';
  $('#expiry-content').innerHTML = `
    <div class="expiry-metrics">${cards.join('')}</div>
    <p class="muted">基准日 ${esc(as_of)} · 窗口 ${number(days)} 天 · 共 ${number(totals.count)} 条，数量 ${number(totals.quantity)}
      · <b>预警 ${number(totals.alert_count)} 条，数量 ${number(totals.alert_quantity)}</b></p>
    ${details}<p class="muted">${esc(formula)}</p>
    ${items.length ? summary('按零部件汇总', by_part, true) + summary('按库位汇总', by_location, false) : ''}`;
}

function clearFefo() {
  ++state.fefoRequestId;
  $('#fefo-content').innerHTML = '';
}

function updateFefoParts(dataChanged = false) {
  const select = $('#fefo-part');
  const previous = select.value;
  const parts = state.parts.filter(part => part.active !== 0 && part.active !== false);
  select.innerHTML = '<option value="">选择零部件</option>' + parts.map(part =>
    `<option value="${esc(part.id)}">${esc(part.code)} · ${esc(part.name)}</option>`).join('');
  select.value = parts.some(part => String(part.id) === previous) ? previous : '';
  // 同版本重复刷新保留建议和在途查询，数据变化或所选零件失效时才作废。
  if (dataChanged || select.value !== previous) clearFefo();
  updateTraceParts(dataChanged);
}

function updateTraceParts(dataChanged = false) {
  const select = $('#trace-part');
  const previous = select.value;
  select.innerHTML = '<option value="">选择零部件</option>' + state.parts.map(part =>
    '<option value="' + esc(part.id) + '">' + esc(part.code) + ' · ' + esc(part.name) + '</option>').join('');
  select.value = state.parts.some(part => String(part.id) === previous) ? previous : '';
  if (dataChanged || select.value !== previous) clearTrace();
}

function clearTrace() {
  ++state.traceRequestId;
  $('#trace-content').innerHTML = '';
}

async function loadLocationUtilization() {
  const requestId = ++state.utilizationRequestId;
  const download = $('#export-utilization');
  download.disabled = true;
  try {
    const report = await api('/api/analytics/location-utilization');
    if (requestId !== state.utilizationRequestId) return;
    const select = $('#capacity-location');
    const previous = select.value;
    select.innerHTML = '<option value="">选择库位</option>' + report.items.filter(item => item.active).map(item =>
      '<option value="' + esc(item.id) + '">' + esc(item.code) + ' · ' + esc(item.name) + '</option>').join('');
    select.value = previous;
    const rows = report.items.map(item => '<tr><td>' + esc(item.code) + '<small>' + esc(item.name) + '</small></td>' +
      '<td>' + (item.capacity === null ? '不限制' : number(item.capacity)) + '</td><td>' + number(item.quantity) + '</td><td>' +
      (item.utilization_pct === null ? '未设置容量' : '<progress max="100" value="' + Math.max(0, Math.min(100, Number(item.utilization_pct))) +
      '" aria-label="库位利用率"></progress> ' + number(item.utilization_pct) + '%') + '</td><td>' +
      (item.over_capacity ? '<b class="capacity-risk">超容</b>' : item.near_capacity ? '接近满载' : '正常') + '</td></tr>');
    $('#utilization-content').innerHTML = '<p class="muted">库位 ' + number(report.totals.location_count) +
      ' · 超容 ' + number(report.totals.over_capacity_count) + ' · 无容量限制 ' + number(report.totals.unlimited_count) + '</p>' +
      (rows.length ? batchTable('库位利用率', ['库位', '容量', '当前在库量', '利用率', '状态'], rows) : '<div class="empty-state">暂无库位</div>');
    download.disabled = !rows.length;
  } catch (error) {
    if (requestId === state.utilizationRequestId) renderLoadError('#utilization-content', error.message);
  }
}

async function loadTrace() {
  const requestId = ++state.traceRequestId;
  const part = $('#trace-part').value;
  const key = $('#trace-kind').value;
  const value = $('#trace-value').value.trim();
  if (!part || !value || !['batch', 'serial'].includes(key)) {
    renderLoadError('#trace-content', '请选择零部件并填写批次或序列号');
    return;
  }
  $('#trace-content').innerHTML = '<div class="loading-state">正在查询追溯记录…</div>';
  try {
    const report = await api('/api/parts/' + encodeURIComponent(part) + '/trace?' + new URLSearchParams({[key]: value}));
    if (requestId !== state.traceRequestId) return;
    const labels = {inbound: '入库', outbound: '出库', loss: '损耗', transfer: '调拨', adjustment: '盘点调整',
      reversal: '盘点冲销', loan: '借出', return: '归还', release: '状态转换', expire: '转为过期', quarantine: '隔离',
      initial_stock: '期初库存', opening_balance: '历史结转（推导）'};
    const rows = report.items.map(item => {
      const loc = item.location ? item.location.code : '—';
      const route = item.source_location && item.target_location ? item.source_location.code + ' → ' + item.target_location.code : loc;
      return '<tr><td>' + esc(item.created_at) + '</td><td>' + esc(item.ref_no || '—') + '<small>' + esc(labels[item.kind] || item.kind) +
        '</small></td><td>' + esc(item.direction) + '</td><td>' + esc(route) + '</td><td>' + esc(item.batch) + '<small>' + esc(item.serial_no) +
        '</small></td><td>' + number(item.delta) + '</td><td>' + number(item.balance) + '</td><td>' +
        (item.unit_cost === null ? '—' : money(item.unit_cost)) + '</td></tr>';
    });
    $('#trace-content').innerHTML = '<p class="muted">' + esc(report.code) + ' ' + esc(report.name) + ' · 当前在库 ' +
      number(report.current_quantity) + ' ' + esc(report.unit) + '</p>' +
      (!report.history_complete ? '<p class="capacity-risk">历史记录不完整，结转数量按当前库存与已记流水差额推导。</p>' : '') +
      (rows.length ? batchTable('批次序列号追溯时间线', ['时间', '单号 / 类型', '方向', '库位', '批次 / 序列号', '数量变化', '结余', '单位成本'], rows)
      : '<div class="empty-state">暂无追溯记录</div>');
  } catch (error) {
    if (requestId === state.traceRequestId) renderLoadError('#trace-content', error.message);
  }
}

function clearAnalysis(kind) {
  const slow = kind === 'slow';
  ++state[slow ? 'slowMovingRequestId' : 'stockFlowRequestId'];
  state[slow ? 'slowMovingQuery' : 'stockFlowQuery'] = null;
  if (slow) state.slowMovingReport = null;
  $(slow ? '#export-slow' : '#export-flow').disabled = true;
  $(slow ? '#slow-content' : '#flow-content').innerHTML = '<div class="empty-state">参数已更改，请重新查询</div>';
}

function invalidateInventoryPanels() {
  ++state.utilizationRequestId;
  clearAnalysis('slow');
  clearAnalysis('flow');
  const content = $('#utilization-content');
  if (content) content.innerHTML = '<div class="empty-state">库存已变化，请刷新库位利用率</div>';
  const download = $('#export-utilization');
  if (download) download.disabled = true;
  if (typeof clearV510Analysis === 'function') {
    for (const kind of Object.keys(V510_ANALYSIS)) clearV510Analysis(kind);
  }
}

function renderSlowMoving() {
  const report = state.slowMovingReport;
  if (!report) return;
  const labels = {dead: '呆滞', slow: '缓慢', overstock: '超储', normal: '正常', unresolved: '历史不完整'};
  const category = $('#slow-category').value;
  const rows = report.items.filter(item => !category || item.category === category).map(item =>
    '<tr><td>' + esc(item.code) + '<small>' + esc(item.name) + '</small></td><td>' + esc(item.batch || '—') +
    '</td><td>' + esc(labels[item.category] || item.category) + '</td><td>' + (item.idle_days === null ? '未知' : number(item.idle_days)) +
    '</td><td>' + esc(item.last_outbound_date || '—') + '<small>' + esc(item.basis) + '</small></td><td>' + number(item.quantity) +
    '</td><td>' + (item.reasonable_quantity === null ? '—' : number(item.reasonable_quantity)) + '</td><td>' +
    (item.excess_quantity === null ? '—' : number(item.excess_quantity)) + '</td></tr>');
  $('#slow-content').innerHTML = '<p class="muted">截至 ' + esc(report.as_of) + ' · 批次 ' + number(report.totals.count) +
    (report.totals.unresolved ? ' · 历史不完整 ' + number(report.totals.unresolved) : '') +
    ' · 超储量 ' + number(report.totals.excess_quantity) + '</p>' + (rows.length ?
    batchTable('呆滞与超储分析', ['零部件', '批次', '分类', '滞留天数', '最近出库 / 来源', '当前结余', '合理持有量', '超储量'], rows) :
    '<div class="empty-state">暂无符合条件的库存</div>');
}

async function loadSlowMoving(savedQuery = null) {
  const requestId = ++state.slowMovingRequestId;
  $('#export-slow').disabled = true;
  state.slowMovingQuery = null;
  state.slowMovingReport = null;
  try {
    const saved = new URLSearchParams(savedQuery || '');
    const days = savedQuery ? saved.get('days') : $('#slow-days').value.trim(), cover_days = savedQuery ? saved.get('cover_days') : $('#slow-cover-days').value.trim();
    if (![days, cover_days].every(value => /^[1-9][0-9]*$/.test(value) && Number(value) <= 3650)) throw new Error('天数必须为 1 至 3650 的整数');
    const query = new URLSearchParams({days, cover_days}).toString();
    $('#slow-content').innerHTML = '<div class="loading-state">正在分析呆滞与超储…</div>';
    const report = await api('/api/analytics/slow-moving?' + query);
    if (requestId !== state.slowMovingRequestId) return;
    state.slowMovingReport = report;
    state.slowMovingQuery = query;
    state.lastAnalysisQueries.slow = query;
    renderSlowMoving();
    $('#export-slow').disabled = !report.items.length;
  } catch (error) {
    if (requestId === state.slowMovingRequestId) renderLoadError('#slow-content', error.message);
  }
}

async function loadStockFlow(savedQuery = null) {
  const requestId = ++state.stockFlowRequestId;
  $('#export-flow').disabled = true;
  state.stockFlowQuery = null;
  try {
    const months = savedQuery ? new URLSearchParams(savedQuery).get('months') : $('#flow-months').value.trim();
    if (!/^[1-9][0-9]*$/.test(months) || Number(months) > 24) throw new Error('月份必须为 1 至 24 的整数');
    const query = new URLSearchParams({months}).toString();
    $('#flow-content').innerHTML = '<div class="loading-state">正在分析流转趋势…</div>';
    const report = await api('/api/analytics/stock-flow?' + query);
    if (requestId !== state.stockFlowRequestId) return;
    const rows = report.items.map(item => '<tr><td>' + esc(item.month) + '<small>' + (item.has_data ? '有活动' : '无活动') +
      '</small></td><td>' + number(item.inbound_quantity) + '</td><td>' + number(item.outbound_quantity) + '</td><td>' +
      number(item.other_net_quantity) + '<small>' + esc((item.unknown_kinds || []).join('、')) + '</small></td><td>' +
      number(item.net_change) + '</td><td>' + number(item.closing_quantity) + '</td><td>' +
      (item.average_inventory === null ? '数据不足' : number(item.average_inventory)) + '</td><td>' +
      (item.turnover_days === null ? '—' : number(item.turnover_days)) + '</td></tr>');
    $('#flow-content').innerHTML = '<p class="muted">截至 ' + esc(report.as_of) + ' · 当前全部状态在库 ' + number(report.current_quantity) + '</p>' +
      (!report.history_complete ? '<p class="capacity-risk">历史不完整，月均库存和周转天数不作估算。未解析数量 ' + number(report.unresolved_quantity) + '</p>' : '') +
      (rows.length ? batchTable('库存流转趋势', ['自然月', '入库', '出库', '其他净变化', '净变动', '期末结余', '月均库存', '周转天数'], rows) :
      '<div class="empty-state">暂无流转数据</div>');
    state.stockFlowQuery = query;
    state.lastAnalysisQueries.flow = query;
    $('#export-flow').disabled = !rows.length;
  } catch (error) {
    if (requestId === state.stockFlowRequestId) renderLoadError('#flow-content', error.message);
  }
}

const V510_ANALYSIS = {
  stockout: {path: 'stockout-risk', optional: ['location_id'], fields: {
    days: '#stockout-days', alpha: '#stockout-alpha', min_history: '#stockout-min',
    lead_days: '#stockout-lead', review_days: '#stockout-review', safety_days: '#stockout-safety',
    location_id: '#stockout-location'}},
  scorecard: {path: 'supplier-scorecard', optional: ['top_n'], fields: {
    days: '#scorecard-days', top_n: '#scorecard-top', min_sku: '#scorecard-min'}},
  forecast: {path: 'demand-forecast', optional: ['location_id'], fields: {
    days: '#forecast-days', horizon: '#forecast-horizon', alpha: '#forecast-alpha',
    min_history: '#forecast-min', location_id: '#forecast-location'}},
  cyclePlan: {path: 'cycle-count-plan', optional: ['as_of', 'location_id'], fields: {
    a_days: '#cyclePlan-a', b_days: '#cyclePlan-b', c_days: '#cyclePlan-c',
    lookback_days: '#cyclePlan-lookback', horizon_days: '#cyclePlan-horizon',
    include_never_counted: '#cyclePlan-include', location_id: '#cyclePlan-location', as_of: '#cyclePlan-as-of'}},
  aging: {path: 'aging', fields: {buckets: '#aging-buckets', location_id: '#aging-location', part_id: '#aging-part', group_by: '#aging-group'}},
  outstanding: {path: 'loans-outstanding', fields: {overdue_days: '#outstanding-days', limit: '#outstanding-limit', offset: '#outstanding-offset'}},
  variance: {path: 'count-variance', fields: {from: '#variance-from', to: '#variance-to', location_id: '#variance-location', part_id: '#variance-part'}},
  provision: {path: 'inventory-provision', fields: {location_id: '#provision-location', part_id: '#provision-part', as_of: '#provision-as-of', model: '#provision-model'}},
  replenishment: {path: 'replenishment', fields: {days: '#replenishment-days', lead_time_days: '#replenishment-lead', coverage_days: '#replenishment-coverage', service_z: '#replenishment-z', order_cost: '#replenishment-order', holding_rate: '#replenishment-holding'}},
  transferAdvice: {path: 'transfer-suggestions', fields: {days: '#transferAdvice-days', lead_time_days: '#transferAdvice-lead', service_z: '#transferAdvice-z', max_suggestions: '#transferAdvice-max'}},
};

function clearV510Analysis(kind) {
  ++state[kind + 'RequestId'];
  state[kind + 'Query'] = null;
  $('#' + kind + '-content').innerHTML = '<div class="empty-state">数据或参数已变化，请重新查询</div>';
  $('#export-' + kind).disabled = true;
}

function renderV510Analysis(kind, report) {
  if (['forecast', 'cyclePlan', 'stockout', 'scorecard'].includes(kind)) return renderPlanning(kind, report);
  if (kind === 'replenishment' || kind === 'transferAdvice') return renderV512Analysis(kind, report);
  if (kind === 'variance' || kind === 'provision') return renderV511Analysis(kind, report);
  const missing = value => value === null ? '未知' : number(value);
  if (kind === 'aging') {
    const rows = report.items.map(item => '<tr><td>' + esc(item.code) + '<small>' + esc(item.name) +
      '</small><small>' + esc(item.location_code || '') + '</small></td>' + item.buckets.map(bucket =>
        '<td>' + number(bucket.quantity) + '<small>' + (bucket.amount === null ? '成本缺失' : money(bucket.amount)) + '</small></td>').join('') +
      '<td>' + number(item.quantity) + '</td><td>' + (item.amount === null ? '成本缺失' : money(item.amount)) +
      '</td><td>' + number(item.unknown_age_quantity) + '<small>' + money(item.unknown_age_amount) + ' · 缺成本 ' + number(item.unknown_age_missing_cost_quantity) + '</small></td><td>' + missing(item.average_age_days) + '</td></tr>');
    return '<p class="muted">截至 ' + esc(report.as_of) + ' · 总数量 ' + number(report.totals.quantity) +
      ' · 未知库龄数量 ' + number(report.totals.unknown_age_quantity) + ' · 未知库龄金额 ' + money(report.totals.unknown_age_amount) + ' · 未来日期异常数量 ' + number(report.totals.future_received_quantity) + ' · 已知成本金额 ' + money(report.totals.amount) + ' · 成本缺失数量 ' + number(report.totals.missing_cost_quantity) + '</p>' +
      (rows.length ? batchTable('库龄分析', ['零部件', ...report.buckets.map(esc), '总数量', '金额', '未知库龄 / 金额', '加权平均库龄'], rows) :
        '<div class="empty-state">暂无在库批次</div>');
  }
  const labels = {not_overdue: '未超期', '1-30': '超期1-30天', '31-60': '超期31-60天', '60+': '超期60天以上', unknown: '日期未知'};
  const rows = report.items.map(item => '<tr' + (item.overdue ? ' class="capacity-risk"' : '') + '><td>' + esc(item.loan_id) +
    '<small>' + esc(item.ref_no) + '</small></td><td>' + esc(item.code) + '<small>' + esc(item.name) + '</small></td><td>' +
    number(item.quantity) + '</td><td>' + esc(item.borrower) + '</td><td>' + esc(item.loan_date || '未知') + '</td><td>' +
    missing(item.days_outstanding) + '</td><td>' + missing(item.overdue_days) + '</td><td>' + esc(labels[item.bucket] || item.bucket) + '</td></tr>');
  const bucketRows = (report.by_bucket || []).map(item => '<tr><td>' + esc(labels[item.bucket] || item.bucket) +
    '</td><td>' + number(item.quantity) + '</td><td>' + money(item.amount) + '</td><td>' + number(item.overdue_quantity) +
    '</td><td>' + money(item.overdue_amount) + '</td><td>' + number(item.missing_cost_quantity) + '</td></tr>');
  return '<p class="muted">未还 ' + number(report.totals.count) + ' 笔 · 数量 ' + number(report.totals.quantity) + ' · 超期 ' +
    number(report.totals.overdue_count) + ' 笔 · 超期数量 ' + number(report.summary?.overdue_quantity) + ' · 超期已知金额 ' + money(report.summary?.overdue_amount) + ' · 缺成本数量 ' + number(report.summary?.missing_cost_quantity) + ' · 未知状态数量 ' + number(report.summary?.unknown_status_quantity) + '</p>' + (rows.length ? batchTable('借出未还与超期',
      ['借出单', '零部件', '未还量', '借用人', '借出日期', '借出天数', '超期天数', '分档'], rows) : '<div class="empty-state">暂无未归还借出</div>') +
      (bucketRows.length ? batchTable('借出数量与金额分档', ['分档', '未还量', '已知金额', '超期数量', '超期已知金额', '缺成本数量'], bucketRows) : '');
}

async function loadV510Analysis(kind, savedQuery = null) {
  const requestId = ++state[kind + 'RequestId'];
  const config = V510_ANALYSIS[kind];
  state[kind + 'Query'] = null;
  $('#export-' + kind).disabled = true;
  if (savedQuery !== null) {
    const saved = new URLSearchParams(savedQuery);
    for (const [key, selector] of Object.entries(config.fields)) $(selector).value = saved.get(key) ?? '';
  }
  const parameters = new URLSearchParams(savedQuery ?? new URLSearchParams(Object.fromEntries(Object.entries(config.fields).map(([key, selector]) => [key, $(selector).value.trim() || (kind === 'outstanding' && key === 'limit' ? '100' : kind === 'outstanding' && key === 'offset' ? '0' : kind === 'provision' && key === 'model' ? 'nrv' : '')]))).toString());
  if (kind === 'provision' && !parameters.get('as_of')) parameters.delete('as_of');
  for (const key of config.optional || []) if (!parameters.get(key)) parameters.delete(key);
  let query = parameters.toString();
  const version = state.version, epoch = state.epoch;
  $('#' + kind + '-content').innerHTML = '<div class="loading-state">正在查询分析…</div>';
  try {
    const report = await api('/api/analytics/' + config.path + '?' + query);
    if (requestId !== state[kind + 'RequestId'] || version !== state.version || epoch !== state.epoch) return;
    if (kind === 'provision' || kind === 'cyclePlan') {
      const asOf = kind === 'cyclePlan' ? report.summary.as_of : report.as_of;
      parameters.set('as_of', asOf);
      $(config.fields.as_of).value = asOf;
      query = parameters.toString();
    }
    const conditions = Array.from(parameters, ([key, value]) => key + '=' + value).join(' · ');
    $('#' + kind + '-content').innerHTML = '<p class="muted analysis-effective">生效条件：' + esc(conditions) + '</p>' + renderV510Analysis(kind, report);
    state[kind + 'Query'] = query;
    state.lastAnalysisQueries[kind] = query;
    $('#export-' + kind).disabled = !(report.items ?? report.rows).length;
  } catch (error) {
    if (requestId === state[kind + 'RequestId'] && version === state.version && epoch === state.epoch) renderLoadError('#' + kind + '-content', error.message);
  }
}

async function loadFefo() {
  const requestId = ++state.fefoRequestId;
  const part = $('#fefo-part').value;
  const params = new URLSearchParams({ quantity: $('#fefo-quantity').value });
  const content = $('#fefo-content');
  content.innerHTML = '<div class="loading-state">正在计算批次建议…</div>';
  try {
    const plan = await api(`/api/parts/${encodeURIComponent(part)}/fefo?${params}`);
    if (requestId !== state.fefoRequestId) return;
    const result = plan.ok ? '需求可满足' : `<b class="expiry-risk">库存不足，缺口 ${number(plan.shortfall)} ${esc(plan.unit)}</b>`;
    const rows = plan.items.map(item => `<tr>${batchCells(item)}<td>${number(item.available_quantity)}</td>
      <td><b>${number(item.suggested_quantity)}</b></td></tr>`);
    content.innerHTML = `<p class="muted">${esc(plan.as_of)} · ${esc(plan.code)} ${esc(plan.name)} · 需求 ${number(plan.requested_quantity)}
      · 可用 ${number(plan.available_quantity)} · 建议出库 ${number(plan.suggested_quantity)} ${esc(plan.unit)} · ${result}</p>
      ${rows.length ? batchTable('FEFO 出库建议', ['库位', '批次', '序列号', '效期', '可用量', '建议出库量'], rows)
        : '<div class="empty-state">暂无可用批次</div>'}`;
  } catch (error) {
    if (requestId === state.fefoRequestId) renderLoadError('#fefo-content', error.message);
  }
}

function renderOverdueLoans({ as_of, days, items, by_borrower, totals, formula }) {
  const groups = new Map(by_borrower.map(group => [group.borrower, []]));
  for (const loan of items) groups.get(loan.borrower).push(loan);
  const metric = (label, value) => `<div>${label}<strong>${number(value)}</strong></div>`;
  const loanRow = (loan) => {
    const slices = loan.items.map(item => [
      item.location_code, item.batch && `批次 ${item.batch}`, item.serial_no && `序列号 ${item.serial_no}`,
      item.expiry_date && `效期 ${item.expiry_date}`, `未还 ${number(item.remaining)} ${loan.unit}`,
    ].filter(Boolean).join(' · ')).join('；');
    return `<div class="data-row">
      <div><b>${esc(loan.code)} · ${esc(loan.name)}</b>
        <small>${esc(loan.ref_no)} · ${esc(loan.due_date)} 到期 · ${loan.status === 'partial' ? '部分归还' : '未归还'}</small>
        <small>借出 ${number(loan.quantity)} · 已还 ${number(loan.returned_quantity)} · ${esc(slices || `${loan.location_code || '未分配库位'} · 旧单无明细`)}</small>
      </div>
      <div class="overdue-amount"><b>未还 ${number(loan.remaining)} ${esc(loan.unit)}</b>
        <small>${loan.days_overdue ? `逾期 ${number(loan.days_overdue)} 天` : '当日到期'}</small></div>
    </div>`;
  };
  const reminders = by_borrower.map((group, index) => `
    <details${index === 0 ? ' open' : ''}>
      <summary><b>${esc(group.borrower)}</b> · ${number(group.loan_count)} 单 · 未还 ${number(group.remaining)}
        · ${group.max_days_overdue ? `最长逾期 ${number(group.max_days_overdue)} 天` : '当日到期'}</summary>
      ${groups.get(group.borrower).map(loanRow).join('')}
    </details>`).join('');
  $('#overdue-content').innerHTML = `
    <div class="overdue-metrics">
      ${metric('待催还单数', totals.loan_count)}${metric('借用人数', totals.borrower_count)}
      ${metric('未还数量', totals.remaining)}${metric('最长逾期（天）', totals.max_days_overdue)}
    </div>
    <h3>催还清单</h3>
    <p class="muted">基准日 ${esc(as_of)} · 至少 ${number(days)} 天 · 按最早到期日排序</p>
    ${reminders || '<div class="empty-state">当前条件下暂无待催还借出单</div>'}
    <p class="muted overdue-formula">${esc(formula)}</p>`;
}

async function loadInventoryAnalytics(days, requestId) {
  try {
    const analytics = await api(`/api/analytics?days=${days}`);
    if (requestId === state.reportRequestId) renderInventoryAnalytics(analytics);
  } catch (error) {
    if (requestId === state.reportRequestId) renderLoadError('#inventory-analytics', error.message);
  }
}

async function loadReports(days = 7) {
  state.reportDays = days;
  // 切回同一天数或连续刷新时，也只显示最后一轮请求的结果。
  const requestId = ++state.reportRequestId;
  await Promise.all([loadInventoryAnalytics(days, requestId), loadReportContent(days, requestId)]);
}

async function loadReportContent(days, requestId) {
  try {
    const report = await api(`/api/reports?days=${days}`);
    if (requestId !== state.reportRequestId) return;
    const top = report.outbound_top || [];
    $('#report-content').innerHTML = `<div class="report-grid"><article class="panel"><h2>出库 Top</h2><div class="data-list">${top.length ? top.map((item, index) => `<div class="data-row"><div><b>${index + 1}. ${esc(item.name)}</b><small>${esc(item.code)}</small></div><strong>${number(item.quantity)}</strong></div>`).join('') : '<div class="empty-state">窗口内暂无出库</div>'}</div></article><article class="panel"><h2>呆滞清单</h2><div class="data-list">${report.slow_moving?.length ? report.slow_moving.map((item) => `<div class="data-row"><div><b>${esc(item.name)}</b><small>${esc(item.code)} · 剩余库存最早入库 ${esc(item.earliest_inbound_at || '未知')}</small></div><strong>${number(item.stock)}</strong></div>`).join('') : '<div class="empty-state">暂无呆滞库存</div>'}</div></article><article class="panel report-wide"><h2>每日出入库快照</h2><div class="snapshot-list">${(report.daily || []).map((item) => `<div><span>${esc(item.date.slice(5))}</span><i style="width:${Math.min(100, item.inbound * 4)}%"></i><b>入 ${number(item.inbound)} · 出 ${number(item.outbound)}</b></div>`).join('')}</div></article></div>`;
  } catch (error) {
    if (requestId === state.reportRequestId) renderLoadError('#report-content', error.message);
  }
}

async function pollForChanges() {
  if (state.polling || document.visibilityState === 'hidden') return;
  state.polling = true;
  try {
    const previousVersion = state.version;
    const previousEpoch = state.epoch;
    const result = await api(`/api/sync?since_version=${encodeURIComponent(previousVersion)}`);
    if (result.epoch !== previousEpoch || result.current_version < previousVersion) {
      await loadDashboard();
      showToast('检测到服务端数据已重置或从备份恢复，已全部刷新');
    } else if (result.current_version > state.version && result.changes?.length) {
      await loadDashboard();
      showToast('已同步其他设备的最新变更');
    }
  } catch (error) {
    $('#connection-label').textContent = '同步重试中';
  } finally {
    state.polling = false;
  }
}

function renderWarehouse(items) {
  const max = Math.max(...items.map((item) => item.stock), 1);
  $('#warehouse-chart').innerHTML = items.length
    ? items.map((item) => `<div class="bar-item"><b>${number(item.stock)}</b><div class="bar" style="height:${Math.max(5, item.stock / max * 100)}%"></div><small>${esc(item.warehouse)}</small></div>`).join('')
    : '<div class="empty-state">暂无仓库数据</div>';
}
function renderLoss(items) {
  const max = Math.max(...items.map((item) => item.quantity), 1);
  $('#loss-list').innerHTML = items.length
    ? items.map((item) => `<div class="loss-row"><span>${esc(item.reason)}</span><div class="loss-track"><i style="width:${item.quantity / max * 100}%"></i></div><b>${number(item.quantity)}</b></div>`).join('')
    : '<div class="empty-state">暂无损耗记录</div>';
}
function updateWarehouses(items) {
  const select = $('#warehouse-filter');
  const current = select.value;
  select.innerHTML = '<option value="">全部仓库</option>' + items.map((item) => `<option value="${esc(item.warehouse)}">${esc(item.warehouse)}</option>`).join('');
  select.value = current;
}
function filteredParts() {
  const search = $('#search-input').value.trim().toLowerCase();
  const status = $('#status-filter').value;
  const warehouse = $('#warehouse-filter').value;
  return state.parts.filter((part) => {
    const haystack = [part.code, part.name, part.spec, part.supplier, part.location, part.batch, part.note].join(' ').toLowerCase();
    return (!search || haystack.includes(search)) && (!warehouse || part.warehouse === warehouse) && (!status || part.stock < (part.min_stock ?? part.safe_stock));
  });
}
function renderParts() {
  const rows = filteredParts();
  $('#empty-state').classList.toggle('hidden', rows.length > 0);
  $('#parts-body').innerHTML = rows.map((part) => {
    const low = part.stock < (part.min_stock ?? part.safe_stock);
    const supplier = part.supplier ? ` · 供应商 ${esc(part.supplier)}` : '';
    return `<tr>
      <td><div class="part-title">${esc(part.name)}</div><div class="part-code">${esc(part.code)} · ${esc(part.spec || '未填写规格')}${supplier}</div></td>
      <td>${esc(part.warehouse)}<div class="part-code">批次 ${esc(part.batch || '—')} · 库位 ${esc(part.location || '—')}</div></td>
      <td><span class="stock-number ${low ? 'low' : ''}">${number(part.stock)}</span> <small class="unit">${esc(part.unit || '件')}</small><div class="stock-sub">${part.inventory_read_only ? '历史库存异常：仅可只读核对' : low ? '需要补货' : '库存正常'}</div></td>
      <td>${number(part.min_stock ?? part.safe_stock)}</td>
      <td>${money(part.avg_cost ?? part.unit_price)}</td>
      <td>${part.loss ? `<span class="badge low">${number(part.loss)} 件</span>` : '<span class="badge ok">无损耗</span>'}</td>
      <td>${esc(String(part.updated_at || '').replace('T', ' ').replace('Z', ''))}<div class="part-code">${esc(part.updated_by)}</div></td>
      <td><div class="row-actions">
        <button class="icon-button" title="登记入库 / 出库 / 损耗" data-movement="${part.id}">↕</button>
        <button class="icon-button" title="编辑资料" data-edit="${part.id}">✎</button>
        <button class="icon-button" title="加入关注清单" data-watch="${part.id}">☆</button>
        <button class="icon-button icon-danger" title="删除" data-delete="${part.id}">🗑</button>
      </div></td>
    </tr>`;
  }).join('');
}
function renderAudit(items) {
  $('#activity-list').innerHTML = items.length
    ? items.slice(0, 5).map((item) => {
        const detail = summarizeAudit(item);
        return `<div class="activity-row"><i class="activity-dot"></i><div class="activity-main"><b>${esc(ACTION_LABELS[item.action] || item.action)}</b><small>${esc(detail)} · ${esc(item.operator)}</small></div><time>${esc(String(item.created_at || '').replace('T', ' ').replace('Z', ''))}</time></div>`;
      }).join('')
    : '<div class="empty-state">暂无变更记录</div>';
}
function summarizeAudit(item) {
  const payload = item.payload || {};
  if (item.action === 'movement') {
    const note = payload.note ? `，备注：${payload.note}` : '';
    return `${KIND_LABELS[payload.kind] || payload.kind} ${payload.quantity} 件${payload.reason ? '（' + payload.reason + '）' : ''}${note}`;
  }
  if (item.action === 'adjust') return `库存 ${payload.before} → ${payload.after}（${payload.reason || '盘点'}）`;
  if (item.action === 'needs_recount') return payload.reason || '请重新创建盘点单';
  if (item.action === 'create') return `${payload.code || ''} ${payload.name || ''}`.trim() || `#${item.entity_id || ''}`;
  if (item.action === 'update') return `${payload.name || payload.code || ''}`.trim() || `零件 #${item.entity_id || ''}`;
  if (item.action === 'delete') return `${payload.code || ''} ${payload.name || ''}`.trim();
  if (item.action === 'restore') return `从备份恢复（${payload.size || 0} 字节）`;
  return JSON.stringify(payload).slice(0, 80);
}

/* ---------------- 手机访问 / 二维码 ---------------- */
function renderAccess() {
  const about = state.about;
  if (!about) return;
  const urls = about.urls || [];
  const lanUrl = urls.find((url) => !/127\.0\.0\.1|localhost/.test(url)) || urls[0] || location.origin + '/';
  state.lanUrl = lanUrl;
  $('#access-url').textContent = lanUrl;
  $('#qr-img').src = '/api/qr.svg?text=' + encodeURIComponent(lanUrl);
  $('#access-all').innerHTML = urls.map((url) => `<div class="access-all-row"><code>${esc(url)}</code><button class="button button-ghost" data-copy-url="${esc(url)}">复制</button></div>`).join('');
}
async function copyText(text) {
  try {
    if (navigator.clipboard?.writeText) { await navigator.clipboard.writeText(text); showToast('地址已复制'); return; }
  } catch (error) { /* 回退 */ }
  const area = document.createElement('textarea');
  area.value = text;
  document.body.appendChild(area);
  area.select();
  try { document.execCommand('copy'); showToast('地址已复制'); } catch (error) { showToast('复制失败，请手动抄写上面的地址', true); }
  area.remove();
}

/* ---------------- 新增 / 编辑 ---------------- */
function openModal(part = null) {
  const form = $('#part-form');
  form.reset();
  form.id.value = part?.id || '';
  form.version.value = part?.version ?? '';
  form.code.value = part?.code || '';
  form.name.value = part?.name || '';
  form.spec.value = part?.spec || '';
  form.warehouse.value = part?.warehouse || '主仓';
  form.batch.value = part?.batch || '';
  form.unit.value = part?.unit || '件';
  form.safe_stock.value = part?.safe_stock ?? 0;
  form.min_stock.value = part?.min_stock ?? part?.safe_stock ?? 0;
  form.unit_price.value = part?.unit_price ?? 0;
  form.avg_cost.value = part?.avg_cost ?? part?.unit_price ?? 0;
  form.supplier.value = part?.supplier || '';
  form.location.value = part?.location || '';
  form.note.value = part?.note || '';
  form.stock.value = part?.stock ?? 0;
  const stockInput = $('#stock-input');
  stockInput.readOnly = Boolean(part);
  stockInput.classList.toggle('readonly', Boolean(part));
  $('#stock-hint').textContent = part ? '库存只能通过 入库 / 出库 / 损耗 / 盘点调整 变更' : '初始库存，可填 0';
  $('#adjust-link').classList.toggle('hidden', !part);
  $('#modal-title').textContent = part ? '编辑零部件' : '新增零部件';
  $('#form-error').textContent = '';
  $('#part-modal').classList.remove('hidden');
  setTimeout(() => form.code.focus(), 60);
}
function closeModal(modal) { modal.classList.add('hidden'); }
async function submitPart(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const data = Object.fromEntries(new FormData(form));
  const isEdit = Boolean(data.id);
  ['safe_stock', 'min_stock', 'unit_price', 'avg_cost', 'version'].forEach((key) => { if (data[key] !== '') data[key] = Number(data[key]); });
  try {
    let result;
    if (isEdit) {
      const id = data.id;
      delete data.id;
      delete data.stock;
      result = await api(`/api/parts/${id}`, { method: 'PUT', body: JSON.stringify(data) });
    } else {
      if (data.stock !== '') data.stock = Number(data.stock);
      result = await api('/api/parts', { method: 'POST', body: JSON.stringify(data) });
    }
    closeModal($('#part-modal'));
    showToast(isEdit ? '零部件已更新' : `已创建「${result.name}」`);
    await loadDashboard();
    await Promise.all([loadTransfers(), loadCounts()]);
  } catch (error) {
    $('#form-error').textContent = error.message;
  }
}
async function deletePart(id) {
  const part = state.parts.find((item) => item.id === id);
  if (!part) return;
  if (part.stock > 0) return showToast('该零件仍有库存，请先处理库存', true);
  if (!confirm('确定删除「' + part.name + '」（' + part.code + '）吗？审计记录会保留。')) return;
  try {
    await api(`/api/parts/${id}?require_empty=1&version=${encodeURIComponent(part.version)}`, { method: 'DELETE' });
    showToast('零部件已删除');
    await loadDashboard();
  } catch (error) {
    showToast(error.message, true);
    if (/其他设备|版本|已被/.test(error.message)) { try { await loadDashboard(); } catch (e) { /* ignore */ } }
  }
}
/* ---------------- 入库 / 出库 / 损耗 ---------------- */
function updateReasonOptions() {
  const kind = state.movement.kind;
  const select = $('#movement-reason');
  select.innerHTML = (REASONS[kind] || []).map((reason) => `<option value="${esc(reason)}">${esc(reason)}</option>`).join('');
}
function openMovement(id) {
  if (state.parts.find(part => String(part.id) === String(id))?.inventory_read_only) { showToast('历史库存异常，仅可只读核对', true); return; }
  const part = state.parts.find((item) => item.id === id);
  if (!part) return;
  state.movement = { partId: id, kind: 'inbound', version: part.version };
  $('#movement-title').textContent = '登记库存变更';
  $('#movement-part').textContent = `${part.name}（${part.code}） · 当前库存 ${part.stock} ${part.unit || '件'}`;
  document.querySelectorAll('#kind-buttons .kind-button').forEach((button) => button.classList.toggle('active', button.dataset.kind === 'inbound'));
  updateReasonOptions();
  $('#movement-quantity').value = 1;
  $('#movement-note').value = '';
  $('#movement-error').textContent = '';
  $('#movement-modal').classList.remove('hidden');
  setTimeout(() => $('#movement-quantity').focus(), 60);
}
function selectKind(kind) {
  state.movement.kind = kind;
  document.querySelectorAll('#kind-buttons .kind-button').forEach((button) => button.classList.toggle('active', button.dataset.kind === kind));
  updateReasonOptions();
  $('#movement-error').textContent = '';
}
async function submitMovement() {
  const part = state.parts.find((item) => item.id === state.movement.partId);
  if (!part) { $('#movement-error').textContent = '零部件不存在，请刷新页面'; return; }
  const quantity = Number($('#movement-quantity').value);
  if (!Number.isInteger(quantity) || quantity < 1) { $('#movement-error').textContent = '数量必须是大于 0 的整数'; return; }
  const reason = $('#movement-reason').value;
  const note = $('#movement-note').value.trim();
  try {
    await api(`/api/parts/${part.id}/movements`, {
      method: 'POST',
      body: JSON.stringify({ kind: state.movement.kind, quantity, reason, note, version: state.movement.version, request_id: `web-${Date.now()}-${part.id}` }),
    });
    closeModal($('#movement-modal'));
    showToast(`${KIND_LABELS[state.movement.kind]} ${quantity} ${part.unit || '件'} 已记录`);
    await loadDashboard();
  } catch (error) {
    $('#movement-error').textContent = error.message;
    if (/其他设备|版本|已被/.test(error.message)) {
      try {
        await loadDashboard();
        $('#movement-error').textContent = error.message + '（已刷新最新库存，请关闭后重新登记）';
      } catch (e) { /* ignore */ }
    }
  }
}

/* ---------------- 盘点调整 ---------------- */
function openAdjust(id) {
  if (state.parts.find(part => String(part.id) === String(id))?.inventory_read_only) { showToast('历史库存异常，仅可只读核对', true); return; }
  const part = state.parts.find((item) => item.id === id);
  if (!part) return;
  state.adjustSnapshot = { id: part.id, version: part.version, stock: part.stock, name: part.name, code: part.code, unit: part.unit || '件' };
  $('#adjust-part').textContent = `${part.name}（${part.code}） · 当前账面库存 ${part.stock} ${part.unit || '件'}`;
  $('#adjust-stock').value = part.stock;
  $('#adjust-reason').value = '';
  $('#adjust-error').textContent = '';
  closeModal($('#part-modal'));
  $('#adjust-modal').classList.remove('hidden');
  setTimeout(() => $('#adjust-stock').focus(), 60);
}
async function submitAdjust() {
  const snap = state.adjustSnapshot;
  if (!snap) { $('#adjust-error').textContent = '请关闭后重新打开盘点窗口'; return; }
  const raw = $('#adjust-stock').value.trim();
  if (raw === '') { $('#adjust-error').textContent = '请输入盘点后的实际库存'; return; }
  if (!/^\d+$/.test(raw)) { $('#adjust-error').textContent = '盘点数量必须是非负整数'; return; }
  const stock = Number(raw);
  if (!Number.isSafeInteger(stock) || stock < 0) { $('#adjust-error').textContent = '盘点数量必须是非负整数'; return; }
  if (stock === snap.stock) { $('#adjust-error').textContent = `盘点数量与账面库存（${snap.stock} ${snap.unit}）一致，无需调整`; return; }
  if (stock === 0 && snap.stock > 0 && !confirm(`确定把「${snap.name}」的库存从 ${snap.stock} ${snap.unit} 调整为 0 吗？`)) return;
  try {
    await api(`/api/parts/${snap.id}/adjust`, {
      method: 'POST',
      body: JSON.stringify({ stock, reason: $('#adjust-reason').value.trim(), version: snap.version }),
    });
    closeModal($('#adjust-modal'));
    showToast(`盘点调整完成：${snap.stock} → ${stock}`);
    state.adjustSnapshot = null;
    await loadDashboard();
  } catch (error) {
    $('#adjust-error').textContent = error.message;
    if (/其他设备|版本|已被/.test(error.message)) {
      try {
        await loadDashboard();
        $('#adjust-error').textContent = error.message + '（已刷新最新库存，请关闭后重新打开盘点）';
      } catch (e) { /* ignore */ }
    }
  }
}

/* ---------------- 审计日志 ---------------- */
async function loadAudit(reset) {
  const filter = $('#audit-filter').value;
  if (reset) state.audit = { items: [], total: 0, has_more: true, offset: 0 };
  try {
    const params = new URLSearchParams({ limit: '20', offset: String(state.audit.offset), action: filter });
    const result = await api('/api/audit?' + params.toString());
    state.audit.items = reset ? result.items : state.audit.items.concat(result.items);
    state.audit.total = result.total;
    state.audit.has_more = result.has_more;
    state.audit.offset = state.audit.items.length;
    renderAuditList();
  } catch (error) {
    showToast(error.message, true);
  }
}
function renderAuditList() {
  const items = state.audit.items;
  $('#audit-count').textContent = `共 ${state.audit.total} 条`;
  $('#audit-list').innerHTML = items.length
    ? items.map((item) => `<div class="audit-row"><div class="audit-meta"><b>${esc(ACTION_LABELS[item.action] || item.action)}</b><span>${esc(String(item.created_at || '').replace('T', ' ').replace('Z', ''))} · ${esc(item.operator)}</span></div><div class="audit-detail">${esc(summarizeAudit(item))}</div></div>`).join('')
    : '<div class="empty-state">暂无符合条件的记录</div>';
  $('#audit-more').classList.toggle('hidden', !state.audit.has_more);
}
function openAudit() {
  $('#audit-filter').value = '';
  $('#audit-modal').classList.remove('hidden');
  loadAudit(true);
}

/* ---------------- 导出 / 导入 / 备份 ---------------- */
async function downloadFile(path, fallbackName) {
  const id = state.downloadRequestIds[fallbackName] = (state.downloadRequestIds[fallbackName] || 0) + 1;
  const owner = {'slow-moving.csv': 'slowMovingRequestId', 'stock-flow.csv': 'stockFlowRequestId',
    'location-utilization.csv': 'utilizationRequestId', 'aging.csv': 'agingRequestId', 'loans-outstanding.csv': 'outstandingRequestId',
    'count-variance.csv': 'varianceRequestId', 'inventory-provision.csv': 'provisionRequestId',
    'replenishment.csv': 'replenishmentRequestId', 'transfer-suggestions.csv': 'transferAdviceRequestId',
    'stockout-risk.csv': 'stockoutRequestId', 'supplier-scorecard.csv': 'scorecardRequestId',
    'demand-forecast.csv': 'forecastRequestId', 'cycle-count-plan.csv': 'cyclePlanRequestId'}[fallbackName];
  const snapshot = [state.version, state.epoch, owner ? state[owner] : ''].join('|');
  const current = () => state.downloadRequestIds[fallbackName] === id && snapshot ===
    [state.version, state.epoch, owner ? state[owner] : ''].join('|');
  const headers = {};
  if (state.token) headers['X-Auth-Token'] = state.token;
  let response;
  try { response = await fetch(path, { headers }); }
  catch (error) { if (!current()) return false; throw error; }
  if (!current()) return false;
  if (!response.ok) {
    let message = `下载失败（${response.status}）`;
    try { message = (await response.json()).error || message; } catch (error) { /* ignore */ }
    if (!current()) return false;
    if (response.status === 401) openAuthModal();
    throw new Error(message);
  }
  let blob;
  try { blob = await response.blob(); }
  catch (error) { if (!current()) return false; throw error; }
  if (!current()) return false;
  let name = fallbackName;
  const disposition = response.headers.get('Content-Disposition') || '';
  const match = disposition.match(/filename="?([^";]+)"?/);
  if (match) name = match[1];
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = name;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 2000);
  return true;
}
async function exportCsv(path, name) {
  try { if (await downloadFile(path, name)) showToast('导出文件已开始下载'); }
  catch (error) { showToast(error.message, true); }
}
async function handleImportFile(event) {
  const file = event.target.files?.[0];
  event.target.value = '';
  if (!file) return;
  if (!confirm(`确定从「${file.name}」导入零部件吗？\n· 新编码会新增；已存在的编码会更新资料；\n· 每行要么整行成功，要么整行不生效。`)) return;
  const applyStock = confirm('导入时是否同时按 CSV 中的库存调整库存？\n\n点「确定」= 期初/盘点模式：新编码按期初库存入账，已存在编码按 CSV 库存做盘点调整（写入流水和审计）\n点「取消」= 仅资料模式（推荐）：不动任何库存，新编码期初库存为 0');
  try {
    const text = await file.text();
    const result = await api('/api/import/parts', { method: 'POST', body: JSON.stringify({ csv: text, apply_stock: applyStock }) });
    let message = `导入完成：新增 ${result.created} 条` + (result.initial ? `（其中期初库存 ${result.initial} 条）` : '') + `，更新 ${result.updated} 条` + (result.adjusted ? `，盘点调整 ${result.adjusted} 条` : '') + (result.duplicates ? `，重复行去重 ${result.duplicates} 条` : '') + (applyStock ? '' : '，仅资料模式未改动库存');
    if (result.warnings?.length) message += `，${result.warnings.length} 行提示（第 ${result.warnings[0].line} 行：${result.warnings[0].message}）`;
    if (result.errors.length) message += `，失败/跳过 ${result.errors.length} 条（第 ${result.errors[0].line} 行：${result.errors[0].message}）`;
    showToast(message, result.errors.length > 0);
    await loadDashboard();
  } catch (error) { showToast(error.message, true); }
}
function arrayBufferToBase64(buffer) {
  const bytes = new Uint8Array(buffer);
  let binary = '';
  const chunk = 0x8000;
  for (let index = 0; index < bytes.length; index += chunk) {
    binary += String.fromCharCode.apply(null, bytes.subarray(index, index + chunk));
  }
  return btoa(binary);
}
async function handleRestoreFile(event) {
  const file = event.target.files?.[0];
  event.target.value = '';
  if (!file) return;
  if (!confirm(`确定用备份文件「${file.name}」覆盖当前全部数据吗？\n当前数据会被替换，建议先点「备份」保存一份。`)) return;
  try {
    const buffer = await file.arrayBuffer();
    if (buffer.byteLength > 30 * 1024 * 1024) throw new Error('备份文件超过 30MB，无法通过网页恢复');
    const result = await api('/api/restore', { method: 'POST', body: JSON.stringify({ content_base64: arrayBufferToBase64(buffer) }) });
    showToast('数据已从备份恢复');
    await loadDashboard();
  } catch (error) { showToast(error.message, true); }
}

/* ---------------- 关于 / 帮助 ---------------- */
async function openAbout() {
  try {
    const about = await api('/api/about');
    state.about = about;
    $('#about-content').innerHTML = `
      <div class="about-row"><span>软件</span><b>${esc(about.name)} v${esc(about.version)}</b></div>
      <div class="about-row"><span>数据文件</span><code>${esc(about.db_path)}</code></div>
      <div class="about-row"><span>管理员口令</span><b>${about.auth_required ? '已启用（修改数据需解锁）' : '未设置（建议启动时加 --password）'}</b></div>
      <div class="about-row"><span>访问地址</span><div>${(about.urls || []).map((url) => `<code>${esc(url)}</code>`).join('<br>')}</div></div>
      <div class="about-row"><span>授权</span><span>${esc(about.license || '')}</span></div>`;
    $('#about-modal').classList.remove('hidden');
  } catch (error) { showToast(error.message, true); }
}

/* ---------------- 外部数据库对比（v4） ---------------- */
function externalState() {
  if (!state.external) state.external = { kind: 'sqlite', columns: [], mapping: {}, fieldDefs: [], records: [], compare: null, errors: [], selected: new Set(), sources: [] };
  return state.external;
}
function openExternal() {
  $('#external-modal').classList.remove('hidden');
  syncExternalKind();
  loadExternalSources();
}
function syncExternalKind() {
  const kind = $('#ext-kind').value; externalState().kind = kind;
  const isSqlite = kind === 'sqlite';
  $('#ext-path-wrap').classList.toggle('hidden', !isSqlite);
  $('#ext-schema-btn').classList.toggle('hidden', !isSqlite);
  $('#ext-table-wrap').classList.toggle('hidden', !isSqlite);
  $('#ext-query-wrap').classList.toggle('hidden', !isSqlite);
  $('#ext-file-wrap').classList.toggle('hidden', isSqlite);
  $('#ext-text-wrap').classList.toggle('hidden', isSqlite);
}
async function loadExternalSources() {
  try {
    const data = await api('/api/external/sources');
    externalState().sources = data.items || [];
    renderExternalSources();
  } catch (error) {
    $('#ext-sources').innerHTML = `<span class="muted">${esc(error.message)}</span>`;
  }
}
function renderExternalSources() {
  const items = externalState().sources; const box = $('#ext-sources');
  if (!items.length) { box.innerHTML = '<span class="muted">暂无保存的配置</span>'; return; }
  const kindLabel = { sqlite: 'SQLite', json: 'JSON', csv: 'CSV' };
  box.innerHTML = items.map((item) => `<div class="ext-source-item"><div><b>${esc(item.name)}</b><span class="meta">${esc(kindLabel[item.kind] || item.kind)} · ${esc(item.table_name || (item.path ? item.path : '粘贴文本'))}${item.query ? ' · 自定义查询' : ''}</span></div><div class="ops"><button class="button button-ghost" data-ext-load="${item.id}">载入</button><button class="button button-ghost" data-ext-del="${item.id}">删除</button></div></div>`).join('');
}
async function readExternalSchema() {
  const path = $('#ext-path').value.trim();
  if (!path) { showToast('请先填写 SQLite 文件路径', true); return; }
  try {
    $('#ext-status').textContent = '正在读取表结构…';
    const schema = await api('/api/external/schema', { method: 'POST', body: JSON.stringify({ kind: 'sqlite', path }) });
    const tables = schema.tables || [];
    $('#ext-table').innerHTML = '<option value="">（请选择数据表）</option>' + tables.map((t) => `<option value="${esc(t.name)}">${esc(t.name)}（${esc(t.row_count ?? 0)} 行）</option>`).join('');
    $('#ext-status').textContent = `读取到 ${tables.length} 个数据表，请选择后点击“读取数据并对比”。`;
  } catch (error) { $('#ext-status').textContent = ''; showToast(error.message, true); }
}
function currentExternalMapping() {
  const map = {};
  document.querySelectorAll('#ext-mapping select').forEach((sel) => { if (sel.value) map[sel.dataset.field] = sel.value; });
  return map;
}
function renderExternalMapping() {
  const ext = externalState(); const box = $('#ext-mapping-wrap');
  if (!ext.fieldDefs.length) { box.classList.add('hidden'); return; }
  box.classList.remove('hidden');
  $('#ext-mapping').innerHTML = ext.fieldDefs.map((def) => `<label class="ext-map-item"><span>${esc(def.label)}${def.required ? ' *' : ''}</span><select data-field="${esc(def.field)}"><option value="">（不映射）</option>${ext.columns.map((col) => `<option value="${esc(col)}" ${ext.mapping[def.field] === col ? 'selected' : ''}>${esc(col)}</option>`).join('')}</select></label>`).join('');
}
function fillExternalRead(read, kind) {
  const ext = externalState();
  ext.kind = kind; ext.columns = read.columns || []; ext.mapping = read.mapping || {}; ext.fieldDefs = read.field_defs || [];
  ext.records = read.records || []; ext.errors = read.errors || [];
  renderExternalMapping();
}
async function doExternalRead(useMapping) {
  const kind = $('#ext-kind').value; const ext = externalState();
  const payload = { kind, limit: 5000 };
  if (kind === 'sqlite') {
    payload.path = $('#ext-path').value.trim();
    payload.table = $('#ext-table').value || '';
    payload.query = $('#ext-query').value.trim();
    if (!payload.path) { showToast('请填写 SQLite 文件路径', true); return; }
    if (!payload.table && !payload.query) { showToast('请先点击“读取表结构”并选择数据表，或填写只读查询', true); return; }
  } else {
    payload.content = $('#ext-content').value;
    if (!payload.content.trim()) { showToast('请选择文件或粘贴 JSON / CSV 文本', true); return; }
  }
  if (useMapping) payload.mapping = currentExternalMapping();
  try {
    $('#ext-status').textContent = '正在读取外部数据…';
    const read = await api('/api/external/read', { method: 'POST', body: JSON.stringify(payload) });
    fillExternalRead(read, kind);
    if (!ext.records.length) {
      ext.compare = null; ext.selected.clear();
      $('#ext-result').classList.remove('hidden');
      $('#ext-summary').innerHTML = '';
      $('#ext-errors').innerHTML = ext.errors.length ? `<b>以下 ${ext.errors.length} 行未通过校验，已跳过：</b>` + ext.errors.slice(0, 12).map((e) => `<div>· ${esc(e.message)}</div>`).join('') : '';
      $('#ext-tbody').innerHTML = '<tr><td colspan="5" style="text-align:center;color:var(--muted);padding:22px">没有可对比的有效记录</td></tr>';
      $('#ext-local-only').textContent = ''; renderExternalApplyButton();
      $('#ext-status').textContent = `读取原始 ${read.raw_count} 行，映射后 0 条有效记录`;
      return;
    }
    await doExternalCompare(read);
  } catch (error) { $('#ext-status').textContent = ''; showToast(error.message, true); }
}
async function doExternalCompare(read) {
  const ext = externalState();
  try {
    $('#ext-status').textContent = '正在与本地库存对比…';
    const compare = await api('/api/compare', { method: 'POST', body: JSON.stringify({ records: ext.records }) });
    ext.compare = compare; ext.selected.clear();
    renderExternalCompare();
    $('#ext-status').textContent = `读取原始 ${read ? read.raw_count : ext.records.length} 行，映射后 ${ext.records.length} 条，跳过 ${ext.errors.length} 条`;
  } catch (error) { $('#ext-status').textContent = ''; showToast(error.message, true); }
}
function extValueText(value) { return value === null || value === undefined || value === '' ? '（空）' : String(value); }
function renderExternalCompare() {
  const ext = externalState(); const compare = ext.compare;
  if (!compare) return;
  $('#ext-result').classList.remove('hidden');
  $('#ext-summary').innerHTML = [
    `<span class="ext-chip">外部有效记录<b>${number(compare.external_count)}</b></span>`,
    `<span class="ext-chip">本地零部件<b>${number(compare.local_count)}</b></span>`,
    `<span class="ext-chip ok">一致<b>${number(compare.same_count)}</b></span>`,
    `<span class="ext-chip changed">有差异<b>${number(compare.changed_count)}</b></span>`,
    `<span class="ext-chip warn">仅外部有<b>${number(compare.external_only_count)}</b></span>`,
    `<span class="ext-chip">仅本地有<b>${number(compare.local_only_count)}</b></span>`,
  ].join('');
  $('#ext-errors').innerHTML = ext.errors.length ? `<b>以下 ${ext.errors.length} 行未通过校验，已跳过：</b>` + ext.errors.slice(0, 12).map((e) => `<div>· ${esc(e.message)}</div>`).join('') + (ext.errors.length > 12 ? '<div>…</div>' : '') : '';
  const items = compare.items || [];
  $('#ext-tbody').innerHTML = items.length ? items.map((item) => {
    const selectable = item.status === 'changed' || item.status === 'external_only';
    let detail = '';
    if (item.status === 'changed') {
      detail = Object.keys(item.differences || {}).map((field) => { const diff = item.differences[field]; return `<span class="ext-diff"><code>${esc(diff.label || field)}</code> 本地 <b>${esc(extValueText(diff.local))}</b> → 外部 <b>${esc(extValueText(diff.external))}</b></span>`; }).join('');
    } else if (item.status === 'external_only') {
      const record = item.external || {};
      detail = `<span class="ext-diff">仅外部存在：库存 <b>${esc(extValueText(record.stock))}</b>，仓库 <b>${esc(extValueText(record.warehouse))}</b>${record.supplier ? `，供应商 <b>${esc(record.supplier)}</b>` : ''}</span>`;
    } else { detail = '<span class="muted">已映射字段一致</span>'; }
    const badge = { changed: '有差异', external_only: '仅外部有 · 可新增', same: '一致' }[item.status] || item.status;
    return `<tr><td><input type="checkbox" class="ext-check" data-code="${esc(item.code)}" ${selectable ? '' : 'disabled'} ${ext.selected.has(item.code) ? 'checked' : ''}></td><td><code>${esc(item.code)}</code></td><td>${esc(item.name)}</td><td><span class="ext-badge ${esc(item.status)}">${badge}</span></td><td>${detail}</td></tr>`;
  }).join('') : '<tr><td colspan="5" style="text-align:center;color:var(--muted);padding:22px">暂无可对比记录</td></tr>';
  const localOnly = compare.local_only || [];
  $('#ext-local-only').textContent = localOnly.length ? `仅本地有的零部件 ${localOnly.length} 件（不会被修改）：` + localOnly.slice(0, 12).map((p) => `${p.code} ${p.name}（库存 ${p.stock}）`).join('、') + (localOnly.length > 12 ? ' …' : '') : '';
  renderExternalApplyButton();
}
function renderExternalApplyButton() {
  const ext = externalState(); const count = ext.selected.size;
  const btn = $('#ext-apply-btn'); btn.textContent = `确认导入所选（${count}）`; btn.disabled = count === 0;
  const boxes = [...document.querySelectorAll('#ext-tbody .ext-check:not(:disabled)')];
  const checked = boxes.filter((box) => box.checked).length;
  const master = $('#ext-select-all'); master.checked = boxes.length > 0 && checked === boxes.length; master.indeterminate = checked > 0 && checked < boxes.length; master.disabled = boxes.length === 0;
}
async function applyExternalSelection() {
  const ext = externalState();
  if (!ext.compare || !ext.records.length) return;
  const selected = [...ext.selected];
  if (!selected.length) { showToast('请先勾选要导入的记录', true); return; }
  const sourceName = $('#ext-source-name').value.trim() || '外部数据库';
  if (!confirm(`确定把选中的 ${selected.length} 条外部记录导入本系统吗？\n· 仅外部有 → 新增零部件\n· 有差异 → 更新资料 / 按盘点调整库存\n· 每次库存调整都会写入流水和审计\n· 来源标记：${sourceName}`)) return;
  try {
    const result = await api('/api/external/apply', { method: 'POST', body: JSON.stringify({ records: ext.records, selected, expected_local_version: ext.compare.local_version, source_label: sourceName }) });
    let msg = `外部导入完成：新增 ${result.created}，更新资料 ${result.updated}，盘点调整 ${result.adjusted}`;
    if (result.errors && result.errors.length) msg += `，失败 ${result.errors.length}（${result.errors[0].code}: ${result.errors[0].message}）`;
    showToast(msg, result.errors && result.errors.length > 0);
    await loadDashboard();
    await doExternalCompare();
  } catch (error) {
    showToast(error.message, true);
    if (/发生变化|版本|其他设备/.test(error.message)) { try { await loadDashboard(); } catch (e) { /* ignore */ } }
  }
}
async function saveExternalSource() {
  const name = $('#ext-source-name').value.trim();
  if (!name) { showToast('请先填写配置名称', true); return; }
  const kind = $('#ext-kind').value;
  const payload = { name, kind, path: $('#ext-path').value.trim(), table: $('#ext-table').value || '', query: $('#ext-query').value.trim(), mapping: currentExternalMapping() };
  try { await api('/api/external/sources', { method: 'POST', body: JSON.stringify(payload) }); showToast('配置已保存'); await loadExternalSources(); }
  catch (error) { showToast(error.message, true); }
}
async function doExternalReadWithMapping(mapping) {
  const kind = $('#ext-kind').value;
  const payload = { kind, limit: 5000, mapping: mapping || {} };
  if (kind === 'sqlite') {
    payload.path = $('#ext-path').value.trim(); payload.table = $('#ext-table').value || ''; payload.query = $('#ext-query').value.trim();
    if (!payload.path) { showToast('请填写 SQLite 文件路径', true); return; }
  } else {
    payload.content = $('#ext-content').value;
    if (!payload.content.trim()) { showToast('该配置为文件来源，请重新选择文件或粘贴内容后再读取', true); return; }
  }
  try {
    const read = await api('/api/external/read', { method: 'POST', body: JSON.stringify(payload) });
    fillExternalRead(read, kind);
    await doExternalCompare(read);
  } catch (error) { showToast(error.message, true); }
}
function loadExternalSource(source) {
  $('#ext-kind').value = source.kind; syncExternalKind();
  $('#ext-path').value = source.path || '';
  $('#ext-query').value = source.query || '';
  $('#ext-source-name').value = source.name || '';
  $('#ext-content').value = '';
  if (source.kind === 'sqlite' && source.table_name) $('#ext-table').innerHTML = `<option value="${esc(source.table_name)}">${esc(source.table_name)}</option>`;
  $('#ext-table').value = source.table_name || '';
  doExternalReadWithMapping(source.mapping || {});
}
async function deleteExternalSource(id) {
  if (!confirm('确定删除这条保存的映射配置吗？')) return;
  try { await api(`/api/external/sources/${id}`, { method: 'DELETE' }); showToast('配置已删除'); await loadExternalSources(); }
  catch (error) { showToast(error.message, true); }
}

/* ---------------- 事件绑定 ---------------- */
document.addEventListener('click', async (event) => {
  const edit = event.target.closest('[data-edit]');
  const movement = event.target.closest('[data-movement]');
  const remove = event.target.closest('[data-delete]');
  const copyButton = event.target.closest('[data-copy-url]');
  const kindButton = event.target.closest('#kind-buttons .kind-button');
  const closeButton = event.target.closest('[data-close-modal]');
  const unwatch = event.target.closest('[data-unwatch]');
  const watch = event.target.closest('[data-watch]');
  const postCount = event.target.closest('[data-count-post]');
  const reverseCount = event.target.closest('[data-count-reverse]');
  const retry = event.target.closest('[data-retry]');
  if (edit) openModal(state.parts.find((part) => part.id === Number(edit.dataset.edit)));
  if (movement) openMovement(Number(movement.dataset.movement));
  if (remove) deletePart(Number(remove.dataset.delete));
  if (copyButton) copyText(copyButton.dataset.copyUrl);
  if (kindButton) selectKind(kindButton.dataset.kind);
  if (closeButton) closeModal(closeButton.closest('.modal'));
  if (unwatch) { try { await api(`/api/watch-list/${unwatch.dataset.unwatch}`, { method: 'DELETE' }); await loadAlerts(); } catch (error) { showToast(error.message, true); } }
  if (watch) { try { await api('/api/watch-list', { method: 'POST', body: JSON.stringify({ part_id: Number(watch.dataset.watch) }) }); showToast('已加入关注清单'); await loadAlerts(); } catch (error) { showToast(error.message, true); } }
  if (postCount) {
    try {
      const sheet = await api(`/api/counts/${postCount.dataset.countPost}`);
      if (sheet.status !== 'draft') {
        await loadCounts();
        return showToast('盘点单状态已变化，请查看最新盘点列表', true);
      }
      const lines = [];
      for (const line of sheet.lines || []) {
        const detail = [line.location_code, line.batch, line.serial_no, line.expiry_date, line.status].filter(Boolean).join(' · ');
        const value = prompt(`${line.code} ${line.name}（${detail}），账面 ${line.book_quantity}，请输入实盘数量`, line.book_quantity);
        if (value === null) return;
        lines.push({ line_id: line.id, counted_quantity: Number(value) });
      }
      await api(`/api/counts/${sheet.id}/post`, { method: 'POST', body: JSON.stringify({ lines }) });
      showToast('盘点单已过账');
      await Promise.all([loadDashboard(), loadCounts()]);
    } catch (error) {
      if (error.status === 409) await Promise.allSettled([loadDashboard(), loadCounts()]);
      showToast(error.message, true);
    }
  }
  if (reverseCount && confirm('确定冲销这张盘点单吗？原盘点差异会生成反向流水。')) { try { await api(`/api/counts/${reverseCount.dataset.countReverse}/reverse`, { method: 'POST', body: '{}' }); showToast('盘点单已冲销'); await loadDashboard(); await loadCounts(); } catch (error) { showToast(error.message, true); } }
  if (retry?.dataset.retry === '#overdue-content') await loadOverdueLoans();
  else if (retry?.dataset.retry === '#expiry-content') await loadExpiryAlerts();
  else if (retry?.dataset.retry === '#fefo-content') await loadFefo();
  else if (retry?.dataset.retry === '#utilization-content') await loadLocationUtilization();
  else if (retry?.dataset.retry === '#trace-content') await loadTrace();
  else if (retry?.dataset.retry === '#slow-content') await loadSlowMoving();
  else if (retry?.dataset.retry === '#flow-content') await loadStockFlow();
  else if (retry) {
    const kind = Object.keys(V510_ANALYSIS).find(key => retry.dataset.retry === '#' + key + '-content');
    if (kind) await loadV510Analysis(kind);
    else await Promise.all([loadLocations(), loadAlerts(), loadReports(state.reportDays)]);
  }
  if (event.target.classList?.contains('modal')) closeModal(event.target);
});
document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape') document.querySelectorAll('.modal:not(.hidden)').forEach((modal) => closeModal(modal));
});

$('#add-button').addEventListener('click', () => openModal());
$('#onboarding-add').addEventListener('click', () => openModal());
$('#part-form').addEventListener('submit', submitPart);
$('#refresh-button').addEventListener('click', () => loadDashboard().then(() => showToast('数据已刷新')).catch((error) => showToast(error.message, true)));
$('#search-input').addEventListener('input', renderParts);
$('#search-input').addEventListener('keydown', async (event) => { if (event.key !== 'Enter') return; const code = $('#search-input').value.trim(); if (!code) return; try { const result = await api(`/api/scan?code=${encodeURIComponent(code)}`); if (result.type === 'part') { $('#search-input').value = result.part.code; renderParts(); showToast(`已定位 ${result.part.name}`); } else { showToast(`已定位库位 ${result.location.name}`); } } catch (error) { showToast(error.message, true); } });
$('#status-filter').addEventListener('change', renderParts);
$('#warehouse-filter').addEventListener('change', renderParts);
$('#inventory-refresh').addEventListener('click', loadLocations);
$('#utilization-refresh').addEventListener('click', loadLocationUtilization);
for (const kind of Object.keys(V510_ANALYSIS)) {
  $('#' + kind + '-form').addEventListener('submit', event => { event.preventDefault(); return loadV510Analysis(kind); });
  $('#' + kind + '-form').addEventListener('input', () => clearV510Analysis(kind));
  $('#export-' + kind).addEventListener('click', () => {
    if (state[kind + 'Query']) return exportCsv('/api/export/' + V510_ANALYSIS[kind].path + '.csv?' + state[kind + 'Query'], V510_ANALYSIS[kind].path + '.csv');
  });
}
$('#slow-form').addEventListener('submit', event => { event.preventDefault(); return loadSlowMoving(); });
$('#flow-form').addEventListener('submit', event => { event.preventDefault(); return loadStockFlow(); });
$('#slow-days').addEventListener('input', () => clearAnalysis('slow'));
$('#slow-cover-days').addEventListener('input', () => clearAnalysis('slow'));
$('#flow-months').addEventListener('input', () => clearAnalysis('flow'));
$('#slow-category').addEventListener('change', renderSlowMoving);
$('#export-slow').addEventListener('click', () => { if (state.slowMovingQuery) return exportCsv('/api/export/slow-moving.csv?' + state.slowMovingQuery, 'slow-moving.csv'); });
$('#export-flow').addEventListener('click', () => { if (state.stockFlowQuery) return exportCsv('/api/export/stock-flow.csv?' + state.stockFlowQuery, 'stock-flow.csv'); });
$('#export-utilization').addEventListener('click', () => exportCsv('/api/export/location-utilization.csv', 'location-utilization.csv'));
$('#trace-form').addEventListener('input', clearTrace);
$('#trace-form').addEventListener('submit', event => { event.preventDefault(); return loadTrace(); });
$('#capacity-form').addEventListener('submit', async event => {
  event.preventDefault();
  $('#capacity-error').textContent = '';
  const location = $('#capacity-location').value;
  const raw = $('#capacity-value').value.trim();
  if (!location) { $('#capacity-error').textContent = '请选择库位'; return; }
  try {
    await api('/api/locations/' + encodeURIComponent(location), {method: 'PUT', body: JSON.stringify({capacity: raw === '' ? null : Number(raw)})});
    await loadLocationUtilization();
    showToast('库位容量已保存');
  } catch (error) { $('#capacity-error').textContent = error.message; }
});
$('#alerts-refresh').addEventListener('click', loadAlerts);
const loadExpiryAlerts = bindDateReport('expiry', '/api/expiry/alerts', 'expiry-alerts.csv', renderExpiryAlerts);
const loadOverdueLoans = bindDateReport('overdue', '/api/loans/overdue', 'loans-overdue.csv', renderOverdueLoans);
$('#fefo-form').addEventListener('input', clearFefo);
$('#fefo-form').addEventListener('submit', (event) => {
  event.preventDefault();
  loadFefo();
});
$('#expiry-content').addEventListener('click', (event) => {
  const button = event.target.closest('[data-fefo]');
  if (!button) return;
  clearFefo();
  $('#fefo-part').value = button.dataset.fefo;
  $('#fefo-quantity').focus();
  $('#fefo-form').requestSubmit();
});
document.querySelectorAll('.report-days').forEach((button) => button.addEventListener('click', () => { document.querySelectorAll('.report-days').forEach((item) => item.className = item === button ? 'button button-primary report-days' : 'button button-ghost report-days'); loadReports(Number(button.dataset.days)); }));
$('#settings-external').addEventListener('click', openExternal);
$('#settings-about').addEventListener('click', openAbout);
$('#print-labels').addEventListener('click', async () => {
  const win = window.open('', '_blank');
  if (!win) return showToast('请允许弹窗后重试', true);
  try {
    const items = state.parts.map(part => ({ part_id: part.id, quantity: 1 }));
    if (!items.length) throw new Error('暂无可打印的零件');
    const pages = [];
    for (let start = 0; start < items.length; start += 200) {
      const batch = items.slice(start, start + 200);
      const page = await api('/api/labels/render', {
        method: 'POST', body: JSON.stringify({ items: batch })
      });
      if (!page.html || !page.labels_html || page.count !== batch.length) {
        throw new Error(page.error || '生成的标签不完整，已取消打印');
      }
      pages.push(page);
    }
    const warnings = pages.flatMap(page => page.warnings || []);
    if (warnings.length) showToast(warnings.join('。'));
    win.document.write(pages[0].html);
    win.document.close();
    const container = win.document.querySelector('.labels');
    for (const page of pages.slice(1)) container.insertAdjacentHTML('beforeend', page.labels_html);
    win.focus();
    win.print();
  } catch (error) {
    win.close();
    showToast(error.message, true);
  }
});
async function loadTransferStockItems() {
  const partId = $('#transfer-part').value;
  const source = $('#transfer-source').value;
  const select = $('#transfer-stock-item');
  if (!partId || !source) { select.innerHTML = '<option value="">按批次/明细顺序扣减（原样保留维度）</option>'; return; }
  try {
    const data = await api(`/api/stock?part_id=${encodeURIComponent(partId)}&location=${encodeURIComponent(source)}&include_children=0`);
    const rows = (data.items || []).filter((item) => item.location_code === source && item.status === 'available');
    select.innerHTML = '<option value="">按批次/明细顺序扣减（原样保留维度）</option>' + rows.map((item) => `<option value="${item.id}">明细#${item.id} · 批次 ${esc(item.batch || '无')} · 序列 ${esc(item.serial_no || '无')} · 效期 ${esc(item.expiry_date || '长期')} · 在库 ${item.quantity}</option>`).join('');
  } catch (error) { /* 明细列表加载失败时仍可按批次调拨 */ }
}
$('#transfer-part').addEventListener('change', loadTransferStockItems);
$('#transfer-source').addEventListener('change', loadTransferStockItems);
$('#transfer-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const data = Object.fromEntries(new FormData(form));
  data.part_id = Number(data.part_id);
  data.quantity = Number(data.quantity);
  if (data.stock_item_id) data.stock_item_id = Number(data.stock_item_id); else delete data.stock_item_id;
  if (!data.batch) delete data.batch;
  if (!data.serial_no) delete data.serial_no;
  if (!data.expiry_date) delete data.expiry_date;
  try { await api('/api/transfers', { method: 'POST', body: JSON.stringify(data) }); form.reset(); loadTransferStockItems(); showToast('调拨已过账'); await loadDashboard(); await loadTransfers(); } catch (error) { $('#transfer-error').textContent = error.message; }
});
$('#count-create').addEventListener('click', async () => { const ref = prompt('盘点单号（可留空自动生成）', ''); if (ref === null) return; try { await api('/api/counts', { method: 'POST', body: JSON.stringify({ ref_no: ref }) }); showToast('盘点单已创建'); await loadCounts(); } catch (error) { showToast(error.message, true); } });
$('#auth-form').addEventListener('submit', submitAuth);
$('#auth-button').addEventListener('click', handleAuthButton);
$('#help-button').addEventListener('click', () => $('#help-modal').classList.remove('hidden'));
$('#about-button').addEventListener('click', openAbout);
$('#adjust-link').addEventListener('click', () => { const id = Number($('#part-form').id.value); if (id) openAdjust(id); });
$('#movement-submit').addEventListener('click', submitMovement);
$('#adjust-submit').addEventListener('click', submitAdjust);
$('#audit-button').addEventListener('click', openAudit);
$('#audit-filter').addEventListener('change', () => loadAudit(true));
$('#audit-more').addEventListener('click', () => loadAudit(false));
$('#export-parts').addEventListener('click', () => exportCsv('/api/export/parts.csv', 'parts.csv'));
$('#export-movements').addEventListener('click', () => exportCsv('/api/export/movements.csv', 'movements.csv'));
$('#import-parts').addEventListener('click', () => $('#import-file').click());
$('#import-file').addEventListener('change', handleImportFile);
$('#backup-db').addEventListener('click', async () => { try { if (await downloadFile('/api/backup.db', 'warehouse-backup.db')) showToast('备份文件已开始下载'); } catch (error) { showToast(error.message, true); } });
$('#restore-btn').addEventListener('click', () => $('#restore-file').click());
$('#restore-file').addEventListener('change', handleRestoreFile);
$('#demo-button').addEventListener('click', async () => {
  if (!confirm('载入示例零部件（深沟球轴承、六角螺栓、温度传感器）？已存在的编码会跳过。')) return;
  try {
    const result = await api('/api/demo', { method: 'POST', body: JSON.stringify({}) });
    showToast(result.added ? `已载入示例数据：新增 ${result.added} 条` : '示例数据已存在，无需重复载入');
    await loadDashboard();
  } catch (error) { showToast(error.message, true); }
});
$('#copy-url').addEventListener('click', () => copyText(state.lanUrl || $('#access-url').textContent));
$('#toggle-all-urls').addEventListener('click', () => $('#access-all').classList.toggle('hidden'));
$('#qty-minus').addEventListener('click', () => { const input = $('#movement-quantity'); input.value = Math.max(1, (Number(input.value) || 1) - 1); });
$('#qty-plus').addEventListener('click', () => { const input = $('#movement-quantity'); input.value = Math.min(999999, (Number(input.value) || 0) + 1); });

$('#external-button').addEventListener('click', openExternal);
$('#ext-kind').addEventListener('change', () => { syncExternalKind(); $('#ext-result').classList.add('hidden'); $('#ext-mapping-wrap').classList.add('hidden'); $('#ext-status').textContent = ''; });
$('#ext-schema-btn').addEventListener('click', readExternalSchema);
$('#ext-read-btn').addEventListener('click', () => doExternalRead(false));
$('#ext-remap-btn').addEventListener('click', () => doExternalRead(true));
$('#ext-file').addEventListener('change', async (event) => { const file = event.target.files?.[0]; if (!file) return; $('#ext-content').value = await file.text(); showToast('已读取文件内容，可点击“读取数据并对比”'); });
$('#ext-apply-btn').addEventListener('click', applyExternalSelection);
$('#ext-save-source').addEventListener('click', saveExternalSource);
$('#ext-select-all').addEventListener('change', (event) => {
  const ext = externalState();
  document.querySelectorAll('#ext-tbody .ext-check:not(:disabled)').forEach((box) => { box.checked = event.target.checked; const code = box.dataset.code; if (box.checked) ext.selected.add(code); else ext.selected.delete(code); });
  renderExternalApplyButton();
});
document.addEventListener('change', (event) => {
  const box = event.target.closest?.('.ext-check');
  if (!box) return;
  const ext = externalState();
  if (box.checked) ext.selected.add(box.dataset.code); else ext.selected.delete(box.dataset.code);
  renderExternalApplyButton();
});
document.addEventListener('click', (event) => {
  const loadBtn = event.target.closest?.('[data-ext-load]');
  const delBtn = event.target.closest?.('[data-ext-del]');
  if (loadBtn) { const source = externalState().sources.find((item) => item.id === Number(loadBtn.dataset.extLoad)); if (source) loadExternalSource(source); }
  if (delBtn) deleteExternalSource(Number(delBtn.dataset.extDel));
});

function scheduleAnalysisReload() {
  const generation = ++state.analysisReloadId;
  const version = state.version, epoch = state.epoch;
  const saved = {...state.lastAnalysisQueries};
  const guards = {slow: state.slowMovingRequestId, flow: state.stockFlowRequestId};
  for (const kind of Object.keys(V510_ANALYSIS)) guards[kind] = state[kind + 'RequestId'];
  setTimeout(() => {
    if (generation !== state.analysisReloadId || version !== state.version || epoch !== state.epoch) return;
    const work = [];
    for (const [kind, query] of Object.entries(saved)) {
      const field = kind === 'slow' ? 'slowMovingRequestId' : kind === 'flow' ? 'stockFlowRequestId' : kind + 'RequestId';
      if (state[field] !== guards[kind]) continue;
      if (kind === 'slow') {
        const filters = new URLSearchParams(query);
        $('#slow-days').value = filters.get('days'); $('#slow-cover-days').value = filters.get('cover_days');
      } else if (kind === 'flow') $('#flow-months').value = new URLSearchParams(query).get('months');
      work.push(kind === 'slow' ? loadSlowMoving(query) : kind === 'flow' ? loadStockFlow(query) : loadV510Analysis(kind, query));
    }
    Promise.allSettled(work);
  }, 0);
}

function renderV511Analysis(kind, report) {
  const amount = value => value === null ? '成本缺失' : money(value);
  const percent = value => value === null ? '—' : esc((Number(value) * 100).toFixed(2)) + '%';
  if (kind === 'variance') {
    const labels = {gain: '盘盈', loss: '盘亏', equal: '一致'};
    const rows = report.items.map(item => '<tr class="variance-' + (item.classification === 'gain' ? 'gain' : item.classification === 'loss' ? 'loss' : 'equal') + '"><td>' +
      esc(item.ref_no) + '<small>' + esc(item.count_date) + ' · ' + esc(item.sheet_status) + '</small></td><td>' + esc(item.code) + '<small>' + esc(item.name) +
      '</small></td><td>' + esc(item.location_code) + '<small>' + esc(item.batch) + '</small></td><td>' + number(item.book_quantity) + '</td><td>' +
      number(item.counted_quantity) + '</td><td>' + number(item.difference) + '<small>' + esc(labels[item.classification] || item.classification) +
      '</small></td><td>' + percent(item.difference_rate) + '</td><td>' + amount(item.net_amount) + '</td></tr>');
    const groups = report.by_part.map(item => '<tr><td>' + esc(item.code) + '<small>' + esc(item.name) + '</small></td><td>' + number(item.gain_quantity) +
      '<small>' + money(item.gain_amount) + '</small></td><td>' + number(item.loss_quantity) + '<small>' + money(item.loss_amount) + '</small></td><td>' + money(item.net_amount) +
      '</td><td>' + percent(item.accuracy) + '</td></tr>');
    return '<p class="muted">已盘明细 ' + number(report.totals.line_count) + ' · 准确率 ' + percent(report.totals.accuracy) + ' · 盘盈 ' + money(report.totals.gain_amount) +
      ' · 盘亏 ' + money(report.totals.loss_amount) + ' · 净差异 ' + money(report.totals.net_amount) + ' · 缺成本差异数量 ' + number(report.totals.missing_cost_quantity) +
      ' · 未录实盘 ' + number(report.uncounted_lines) + '</p>' + (rows.length ? batchTable('盘点差异明细', ['盘点单 / 日期', '零部件', '库位 / 批次', '理论', '实盘', '差异', '差异率', '净差异金额'],rows) +
      batchTable('按零件汇总', ['零部件','盘盈量 / 金额','盘亏量 / 金额','净差异金额','准确率'],groups) : '<div class="empty-state">暂无盘点差异记录</div>') +
      '<p class="muted">' + esc(report.formula) + '</p>';
  }
  const rows = report.items.map(item => '<tr><td>' + esc(item.code) + '<small>' + esc(item.name) + '</small></td><td>' + number(item.quantity) + '</td><td>' +
    amount(item.book_amount) + '</td><td>' + percent(item.weighted_provision_rate) + '</td><td>' + amount(item.provision_amount) + '</td><td>' + amount(item.net_realizable) +
    '</td><td>' + number(item.unknown_age_quantity) + '<small>' + money(item.unknown_age_amount) + '</small></td><td>' + number(item.missing_cost_quantity) + '</td></tr>');
  return '<p class="muted">模型：' + esc(report.model === 'nrv' ? '参考净值减值（当前售价，未扣销售费用）' : '库龄比例管理估算') + ' · 独立净值减值 ' + money(report.totals.nrv_impairment_amount) + ' · 缺参考价数量 ' + number(report.totals.unpriced_quantity) + ' · 原因 ' + esc((report.totals.nrv_reasons || []).join('、')) + '</p><p class="muted">截至 ' + esc(report.as_of) + ' · 账面金额 ' + money(report.totals.book_amount) + ' · 建议计提 ' + money(report.totals.provision_amount) +
    ' · 净可变现估值 ' + money(report.totals.net_realizable) + ' · 未知库龄 ' + number(report.totals.unknown_age_quantity) + ' · 缺成本数量 ' + number(report.totals.missing_cost_quantity) + '</p>' +
    (rows.length ? batchTable('库存减值计提建议', ['零部件','数量','账面金额','加权比例','建议计提','净可变现估值','未知库龄 / 金额','缺成本数量'],rows) :
      '<div class="empty-state">暂无可计提库存</div>') + '<p class="muted">' + esc(report.formula) + '</p>';
}

function renderV512Analysis(kind, report) {
  const notices = (report.warnings || []).map(item => item.kind === 'insufficient_capacity'
    ? '目标库位 ' + item.location + ' 容量不足，零件 ID ' + item.part_id + ' 仍缺 ' + number(item.unmet_qty) + ' 件'
    : item.kind);
  const warnings = notices.length ? '<p class="capacity-risk">数据提示：' + esc(notices.join('、')) + '</p>' : '';
  if (kind === 'replenishment') {
    const labels = {stockout_risk: '缺货风险', below_rop: '低于再订货点', ok: '正常'};
    const rows = report.rows.map(item => '<tr class="' + (item.status === 'ok' ? 'advice-ok' : 'capacity-risk') + '"><td>' + esc(item.code) + '<small>' + esc(item.name) + '</small></td><td>' + number(item.stock) + '</td><td>' + number(item.avg_daily) + '<small>σ ' + number(item.sigma) + '</small></td><td>' + number(item.safety_stock) + '</td><td>' + number(item.rop) + '</td><td>' + (item.eoq === null ? '无法估算' : number(item.eoq)) + '<small>' + esc(item.eoq_reason || '') + '</small></td><td>' + number(item.suggested_qty) + '</td><td>' + esc(labels[item.status] || item.status) + '</td></tr>');
    return '<p class="muted">截至 ' + esc(report.as_of) + ' · 零件 ' + number(report.summary.part_count) + ' · 缺货风险 ' + number(report.summary.stockout_risk_count) + ' · 低于再订货点 ' + number(report.summary.below_rop_count) + '</p>' + warnings + (rows.length ? batchTable('补货建议', ['零部件','结余','日均 / 标准差','安全库存','再订货点','经济批量','建议订货量','状态'], rows) : '<div class="empty-state">窗口内暂无出库需求</div>') + '<p class="muted">' + esc(report.formula) + '</p>';
  }
  const rows = report.rows.map(item => '<tr' + (item.urgency === 'high' ? ' class="capacity-risk"' : '') + '><td>' + esc(item.code) + '<small>' + esc(item.name) + '</small></td><td>' + esc(item.from_location) + '<small>结余 ' + number(item.from_stock) + '</small></td><td>' + esc(item.to_location) + '<small>结余 ' + number(item.to_stock) + ' / ROP ' + number(item.to_rop) + '</small></td><td>' + number(item.qty) + '</td><td>' + esc(item.urgency === 'high' ? '高' : '普通') + '</td></tr>');
  return '<p class="muted">截至 ' + esc(report.as_of) + ' · 建议共 ' + number(report.total) + ' 条 · 当前显示 ' + number(report.rows.length) + (report.truncated ? '（已按上限截断）' : '') + ' · 盈余保留14天需求缓冲</p>' + warnings + (rows.length ? batchTable('调拨建议', ['零部件','来源库位','目标库位','建议数量','紧急度'], rows) : '<div class="empty-state">暂无可配对的跨库位盈余和缺口</div>') + '<p class="muted">' + esc(report.formula) + '</p>';
}

function planningCards(entries) {
  return '<div class="planning-cards">' + entries.map(([label, value]) =>
    `<div>${esc(label)}<strong>${esc(value)}</strong></div>`).join('') + '</div>';
}

function planningMetric(value) {
  return value == null ? '—' : esc(typeof value === 'number' ? value.toFixed(2) : value);
}

function planningExcluded(excluded) {
  return excluded.length ? `<details><summary>无出库的零件（${esc(number(excluded.length))}）</summary>
    <p class="muted">${esc(excluded.map(p => p.code).join('、'))}</p></details>` : '';
}

function renderStockout({summary, rows, excluded}, warnings) {
  const counts = summary.status_counts;
  const labels = {out_of_stock: '已缺货', critical: '紧急', warning: '预警', ok: '正常', insufficient_history: '历史不足'};
  const cards = planningCards([['已缺货', counts.out_of_stock], ['紧急', counts.critical], ['预警', counts.warning],
    ['正常', counts.ok], ['历史不足', counts.insufficient_history], ['建议订货合计', number(summary.total_suggested_units)]]);
  const qty = value => value == null ? '—' : esc(number(value));
  const detail = rows.map(item => {
    const urgent = ['out_of_stock', 'critical'].includes(item.status);
    const tone = urgent ? 'low' : item.status === 'ok' ? 'ok' : 'orange';
    const highlight = urgent ? 'capacity-risk' : item.status === 'warning' ? 'reorder-warning' : '';
    return `<tr class="${highlight}">
      <td>${esc(item.code)}<small>${esc(item.name)} · ${esc(item.unit)}</small></td>
      <td><span class="badge ${tone}">${esc(labels[item.status] || item.status)}</span></td>
      <td>${qty(item.stock)}</td><td>${planningMetric(item.forecast_daily)}</td><td>${qty(item.days_covered)}</td>
      <td>${qty(item.safety_stock_units)}</td><td>${qty(item.reorder_point_units)}</td>
      <td>${qty(item.target_units)}</td><td><b>${qty(item.suggested_order_units)}</b></td>
    </tr>`;
  });
  return `<p class="muted">出库窗口 ${esc(summary.window_start)} 至 ${esc(summary.window_end)} · 零件 ${qty(summary.product_count)}
    · 安全库存合计 ${qty(summary.total_safety_units)} · 再订货点合计 ${qty(summary.total_reorder_point_units)}</p>` +
    cards + warnings + (detail.length ? batchTable('缺货风险',
      ['零件','状态','可用量','每日预测','覆盖天数','安全库存','再订货点','目标库存','建议订货量'], detail)
      : '<div class="empty-state">窗口内暂无出库需求</div>') + planningExcluded(excluded);
}

function renderScorecard({summary, rows}, warnings) {
  const amount = cents => {
    const value = BigInt(cents);
    return '¥' + (value / 100n).toLocaleString('zh-CN') + '.' + String(value % 100n).padStart(2, '0');
  };
  const cards = planningCards([['符合条件的供应商', summary.supplier_count], ['全部 SKU', number(summary.total_sku_count)],
    ['可用库存总量', number(summary.total_stock_qty)], ['库存总金额', amount(summary.total_stock_value_cents)],
    ['出库总量', number(summary.total_outbound_qty)]]);
  const qty = value => esc(number(value));
  const detail = rows.map(item => `<tr>
    <td>${esc(item.supplier)}</td><td>${qty(item.sku_count)}<small>${planningMetric(item.sku_share_pct)}%</small></td>
    <td>${qty(item.stock_sku_count)}</td>
    <td>${item.stockout_sku_count ? '<span class="badge low">' + qty(item.stockout_sku_count) + '</span>' : '0'}</td>
    <td>${qty(item.stock_qty)}</td><td>${esc(amount(item.stock_value_cents))}<small>${planningMetric(item.value_share_pct)}%</small></td>
    <td>${qty(item.missing_cost_sku_count)}</td><td>${qty(item.outbound_qty)}</td>
    <td>${qty(item.outbound_sku_count)}</td><td>${qty(item.no_outbound_sku_count)}</td>
    <td>${esc(item.last_inbound_date || '—')}</td></tr>`);
  return `<p class="muted">出库窗口 ${esc(summary.window_start)} 至 ${esc(summary.window_end)}
    · ${summary.truncated ? '仅显示前 ' + qty(rows.length) + ' 家' : '显示全部符合条件的供应商'}</p>` +
    cards + warnings + (detail.length ? batchTable('供应商绩效',
      ['供应商','SKU / 占比','在库 SKU','缺货 SKU','可用量','库存金额 / 占比','缺成本 SKU','出库量','出库 SKU','有库存无出库 SKU','最近入库'], detail)
      : '<div class="empty-state">暂无符合条件的供应商</div>');
}

function renderPlanning(kind, report) {
  const {summary, rows} = report;
  const warnings = summary.warnings.length
    ? '<p class="capacity-risk">数据提示：' + esc([...new Set(summary.warnings.map(w => w.kind))].join('、')) + '</p>' : '';
  if (kind === 'stockout') return renderStockout(report, warnings);
  if (kind === 'scorecard') return renderScorecard(report, warnings);
  if (kind === 'forecast') {
    const metric = planningMetric;
    const cards = planningCards([['可预测零件', summary.ok_count], ['历史不足', summary.insufficient_count],
      ['无出库', summary.excluded_count], [`未来 ${summary.params.horizon} 天预测合计`, summary.total_forecast_units]]);
    const detail = rows.map(item => {
      const ok = item.status === 'ok';
      return `<tr>
        <td>${esc(item.code)}<small>${esc(item.name)} · ${esc(item.unit)}</small></td>
        <td><span class="badge ${ok ? 'ok' : 'orange'}">${ok ? '可预测' : '历史不足'}</span></td>
        <td>${number(item.nonzero_days)} / ${number(item.history_days)}<small>最近 ${esc(item.last_outbound_date)}</small></td>
        <td>${number(item.total_outbound)}<small>日均 ${metric(item.avg_daily)}</small></td>
        <td>${metric(item.forecast_daily)}</td><td><b>${metric(item.forecast_total)}</b></td>
        <td>${metric(item.mae)}</td><td>${metric(item.rmse)}</td>
        <td>${metric(item.mape_pct)}${item.mape_pct == null ? '' : '%'}</td><td>${metric(item.bias)}</td>
      </tr>`;
    });
    const excluded = planningExcluded(report.excluded);
    return `<p class="muted">历史窗口 ${esc(summary.window_start)} 至 ${esc(summary.window_end)}</p>` + cards + warnings +
      (detail.length ? batchTable('需求预测与回测', ['零件','状态','出库日 / 历史日','出库量','每日预测','预测总量','MAE','RMSE','MAPE','偏差'], detail) +
        '<p class="muted">MAE 为平均绝对误差，RMSE 为均方根误差。MAPE 只计算有出库的日期。偏差为正表示预测偏低。</p>'
        : '<div class="empty-state">窗口内暂无出库需求</div>') + excluded;
  }

  const cards = planningCards([['零件总数', summary.total_products], ['窗口内到期', summary.in_window_count],
    ['已逾期', summary.overdue_count], ['今日到期（已盘过）', summary.status_counts.due_today],
    ['从未盘点', summary.never_counted_count]]);
  const labels = {overdue: '已逾期', due_today: '今日到期', due_soon: '七天内到期', scheduled: '已排期', never_counted: '从未盘点'};
  const detail = rows.map(item => {
    const tone = item.status === 'overdue' ? 'low' : ['due_today', 'never_counted'].includes(item.status) ? 'orange' : 'ok';
    const color = item.abc_class === 'A' ? 'purple' : item.abc_class === 'B' ? 'blue' : 'ok';
    return `<tr>
      <td>${esc(item.code)}<small>${esc(item.name)}</small></td>
      <td><span class="badge ${color}">${esc(item.abc_class)}</span></td>
      <td><span class="badge ${tone}">${esc(labels[item.status] || item.status)}</span></td>
      <td>${number(item.stock)}<small>${number(item.amount_cents)} 分</small></td>
      <td>${number(item.interval_days)}</td><td>${esc(item.last_count_date || '—')}</td>
      <td>${esc(item.next_due_date)}<small>${item.in_window ? '窗口内' : '窗口外'}</small></td>
      <td>${number(item.overdue_days)}</td><td>${number(item.priority_score)}</td>
    </tr>`;
  });
  const shifts = report.schedule.map(day => `<tr><td>${esc(day.date)}</td><td>${number(day.count)}</td>
    <td>${number(day.class_counts.A)}</td><td>${number(day.class_counts.B)}</td><td>${number(day.class_counts.C)}</td></tr>`);
  const schedule = shifts.length ? '<details open><summary>按日排班（含逾期原到期日）</summary>' +
    batchTable('按日排班', ['到期日','零件数','A 类','B 类','C 类'], shifts) + '</details>'
    : '<p class="muted">计划窗口内暂无到期零件</p>';
  return cards + warnings + (detail.length ? schedule + batchTable('循环盘点计划',
    ['零件','类别','状态','库存 / 金额','间隔天数','最近盘点','下次到期','逾期天数','优先分'], detail)
    : '<div class="empty-state">暂无符合条件的盘点零件</div>');
}

(async function init() {
  try {
    await refreshAuthStatus();
    state.about = await api('/api/about');
    renderAccess();
    await loadDashboard();
    await Promise.all([loadTransfers(), loadCounts()]);
    await loadLocationUtilization();
  } catch (error) {
    $('#connection-label').textContent = '服务未连接';
    $('#footer-status').textContent = error.message;
    showToast(error.message, true);
  }
  setInterval(pollForChanges, SYNC_INTERVAL_MS);
  await Promise.all([loadSlowMoving(), loadStockFlow(), loadV510Analysis('aging'), loadV510Analysis('outstanding'), loadV510Analysis('variance'), loadV510Analysis('provision')]);
  document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') pollForChanges(); });
})();
