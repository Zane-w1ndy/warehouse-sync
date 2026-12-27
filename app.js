const state = {
  parts: [],
  summary: null,
  audit: { items: [], total: 0, has_more: false, offset: 0 },
  version: 0,
  polling: false,
  token: localStorage.getItem('warehouse_auth_token') || '',
  authRequired: false,
  authenticated: false,
  about: null,
  movement: { partId: null, kind: 'inbound' },
  adjustPartId: null,
};
const SYNC_INTERVAL_MS = 2000;
const $ = (selector) => document.querySelector(selector);
const esc = (value) => String(value ?? '').replace(/[&<>'"]/g, (char) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;' }[char]));
const number = (value) => Number(value || 0).toLocaleString('zh-CN');
const money = (value) => '¥' + Number(value || 0).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const ACTION_LABELS = { create: '新增零部件', update: '更新零部件', delete: '删除零部件', movement: '登记库存变更', adjust: '盘点调整', restore: '恢复备份', import: '导入 CSV' };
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
    throw new Error(data.error || `请求失败 ${response.status}`);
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
  const [summary, parts, audit] = await Promise.all([api('/api/summary'), api('/api/parts'), api('/api/audit?limit=6')]);
  state.summary = summary;
  state.parts = parts.items;
  state.version = summary.version;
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
  renderAudit(audit.items.slice(0, 5));
  updateWarehouses(summary.warehouses);
}

async function pollForChanges() {
  if (state.polling || document.visibilityState === 'hidden') return;
  state.polling = true;
  try {
    const result = await api(`/api/sync?since_version=${encodeURIComponent(state.version)}`);
    if (result.current_version > state.version && result.changes?.length) {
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
    return (!search || haystack.includes(search)) && (!warehouse || part.warehouse === warehouse) && (!status || part.stock <= part.safe_stock);
  });
}
function renderParts() {
  const rows = filteredParts();
  $('#empty-state').classList.toggle('hidden', rows.length > 0);
  $('#parts-body').innerHTML = rows.map((part) => {
    const low = part.stock <= part.safe_stock;
    const supplier = part.supplier ? ` · 供应商 ${esc(part.supplier)}` : '';
    return `<tr>
      <td><div class="part-title">${esc(part.name)}</div><div class="part-code">${esc(part.code)} · ${esc(part.spec || '未填写规格')}${supplier}</div></td>
      <td>${esc(part.warehouse)}<div class="part-code">批次 ${esc(part.batch || '—')} · 库位 ${esc(part.location || '—')}</div></td>
      <td><span class="stock-number ${low ? 'low' : ''}">${number(part.stock)}</span> <small class="unit">${esc(part.unit || '件')}</small><div class="stock-sub">${low ? '需要补货' : '库存正常'}</div></td>
      <td>${number(part.safe_stock)}</td>
      <td>${money(part.unit_price)}</td>
      <td>${part.loss ? `<span class="badge low">${number(part.loss)} 件</span>` : '<span class="badge ok">无损耗</span>'}</td>
      <td>${esc(String(part.updated_at || '').replace('T', ' ').replace('Z', ''))}<div class="part-code">${esc(part.updated_by)}</div></td>
      <td><div class="row-actions">
        <button class="icon-button" title="登记入库 / 出库 / 损耗" data-movement="${part.id}">↕</button>
        <button class="icon-button" title="编辑资料" data-edit="${part.id}">✎</button>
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
  form.unit_price.value = part?.unit_price ?? 0;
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
  ['safe_stock', 'unit_price', 'version'].forEach((key) => { if (data[key] !== '') data[key] = Number(data[key]); });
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
  } catch (error) {
    $('#form-error').textContent = error.message;
  }
}
async function deletePart(id) {
  const part = state.parts.find((item) => item.id === id);
  if (!part) return;
  if (!confirm(`确定删除「${part.name}」（${part.code}）吗？\n删除后列表不再显示，但审计记录会保留。`)) return;
  try {
    await api(`/api/parts/${id}`, { method: 'DELETE' });
    showToast('零部件已删除');
    await loadDashboard();
  } catch (error) { showToast(error.message, true); }
}

/* ---------------- 入库 / 出库 / 损耗 ---------------- */
function updateReasonOptions() {
  const kind = state.movement.kind;
  const select = $('#movement-reason');
  select.innerHTML = (REASONS[kind] || []).map((reason) => `<option value="${esc(reason)}">${esc(reason)}</option>`).join('');
}
function openMovement(id) {
  const part = state.parts.find((item) => item.id === id);
  if (!part) return;
  state.movement = { partId: id, kind: 'inbound' };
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
      body: JSON.stringify({ kind: state.movement.kind, quantity, reason, note, version: part.version, request_id: `web-${Date.now()}-${part.id}` }),
    });
    closeModal($('#movement-modal'));
    showToast(`${KIND_LABELS[state.movement.kind]} ${quantity} ${part.unit || '件'} 已记录`);
    await loadDashboard();
  } catch (error) {
    $('#movement-error').textContent = error.message;
    if (/其他设备|版本/.test(error.message)) { try { await loadDashboard(); } catch (e) { /* ignore */ } }
  }
}

/* ---------------- 盘点调整 ---------------- */
function openAdjust(id) {
  const part = state.parts.find((item) => item.id === id);
  if (!part) return;
  state.adjustPartId = id;
  $('#adjust-part').textContent = `${part.name}（${part.code}） · 当前账面库存 ${part.stock} ${part.unit || '件'}`;
  $('#adjust-stock').value = part.stock;
  $('#adjust-reason').value = '';
  $('#adjust-error').textContent = '';
  closeModal($('#part-modal'));
  $('#adjust-modal').classList.remove('hidden');
  setTimeout(() => $('#adjust-stock').focus(), 60);
}
async function submitAdjust() {
  const part = state.parts.find((item) => item.id === state.adjustPartId);
  if (!part) { $('#adjust-error').textContent = '零部件不存在，请刷新'; return; }
  const stock = Number($('#adjust-stock').value);
  if (!Number.isInteger(stock) || stock < 0) { $('#adjust-error').textContent = '盘点数量必须是 ≥ 0 的整数'; return; }
  try {
    await api(`/api/parts/${part.id}/adjust`, {
      method: 'POST',
      body: JSON.stringify({ stock, reason: $('#adjust-reason').value.trim(), version: part.version }),
    });
    closeModal($('#adjust-modal'));
    showToast(`盘点调整完成：${part.stock} → ${stock}`);
    await loadDashboard();
  } catch (error) {
    $('#adjust-error').textContent = error.message;
    if (/其他设备|版本/.test(error.message)) { try { await loadDashboard(); } catch (e) { /* ignore */ } }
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
  const headers = {};
  if (state.token) headers['X-Auth-Token'] = state.token;
  const response = await fetch(path, { headers });
  if (!response.ok) {
    let message = `下载失败（${response.status}）`;
    try { message = (await response.json()).error || message; } catch (error) { /* ignore */ }
    if (response.status === 401) openAuthModal();
    throw new Error(message);
  }
  const blob = await response.blob();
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
}
async function exportCsv(path, name) {
  try { await downloadFile(path, name); showToast('导出文件已开始下载'); }
  catch (error) { showToast(error.message, true); }
}
async function handleImportFile(event) {
  const file = event.target.files?.[0];
  event.target.value = '';
  if (!file) return;
  if (!confirm(`确定从「${file.name}」导入零部件吗？\n· 新编码会新增；已存在的编码会更新资料；\n· 库存不一致会按盘点调整写入流水和审计。`)) return;
  try {
    const text = await file.text();
    const result = await api('/api/import/parts', { method: 'POST', body: JSON.stringify({ csv: text }) });
    let message = `导入完成：新增 ${result.created} 条，更新 ${result.updated} 条`;
    if (result.errors.length) message += `，失败 ${result.errors.length} 条（第 ${result.errors[0].line} 行：${result.errors[0].message}）`;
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

/* ---------------- 事件绑定 ---------------- */
document.addEventListener('click', async (event) => {
  const edit = event.target.closest('[data-edit]');
  const movement = event.target.closest('[data-movement]');
  const remove = event.target.closest('[data-delete]');
  const copyButton = event.target.closest('[data-copy-url]');
  const kindButton = event.target.closest('#kind-buttons .kind-button');
  const closeButton = event.target.closest('[data-close-modal]');
  if (edit) openModal(state.parts.find((part) => part.id === Number(edit.dataset.edit)));
  if (movement) openMovement(Number(movement.dataset.movement));
  if (remove) deletePart(Number(remove.dataset.delete));
  if (copyButton) copyText(copyButton.dataset.copyUrl);
  if (kindButton) selectKind(kindButton.dataset.kind);
  if (closeButton) closeModal(closeButton.closest('.modal'));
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
$('#status-filter').addEventListener('change', renderParts);
$('#warehouse-filter').addEventListener('change', renderParts);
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
$('#backup-db').addEventListener('click', async () => { try { await downloadFile('/api/backup.db', 'warehouse-backup.db'); showToast('备份文件已开始下载'); } catch (error) { showToast(error.message, true); } });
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

(async function init() {
  try {
    await refreshAuthStatus();
    state.about = await api('/api/about');
    renderAccess();
    await loadDashboard();
  } catch (error) {
    $('#connection-label').textContent = '服务未连接';
    $('#footer-status').textContent = error.message;
    showToast(error.message, true);
  }
  setInterval(pollForChanges, SYNC_INTERVAL_MS);
  document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') pollForChanges(); });
})();
