const state = { parts: [], summary: null, audit: [], version: 0, polling: false };
const SYNC_INTERVAL_MS = 2000;
const $ = (selector) => document.querySelector(selector);
const esc = (value) => String(value ?? '').replace(/[&<>'"]/g, (char) => ({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[char]));
const number = (value) => Number(value || 0).toLocaleString('zh-CN');

async function api(path, options = {}) {
  const response = await fetch(path, { headers: { 'Content-Type': 'application/json', ...(options.headers || {}) }, ...options });
  const data = await response.json().catch(() => ({ error: '服务返回了无效数据' }));
  if (!response.ok) throw new Error(data.error || `请求失败 ${response.status}`);
  return data;
}

function showToast(message, error = false) {
  const toast = $('#toast'); toast.textContent = message; toast.style.background = error ? '#c84f59' : '#142033'; toast.classList.remove('hidden');
  clearTimeout(showToast.timer); showToast.timer = setTimeout(() => toast.classList.add('hidden'), 2600);
}

async function loadDashboard() {
  const [summary, parts, audit] = await Promise.all([api('/api/summary'), api('/api/parts'), api('/api/audit?limit=6')]);
  state.summary = summary; state.parts = parts.items; state.audit = audit.items; state.version = summary.version;
  $('#part-count').textContent = number(summary.part_count); $('#total-stock').textContent = number(summary.total_stock); $('#low-count').textContent = number(summary.low_count); $('#total-loss').textContent = number(summary.total_loss); $('#version-label').textContent = `v${summary.version}`; $('#connection-label').textContent = '局域网同步正常'; $('#footer-status').textContent = `最后同步 ${new Date().toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })}`;
  renderWarehouse(summary.warehouses); renderLoss(summary.loss_reasons); renderParts(); renderAudit(audit.items); updateWarehouses(summary.warehouses);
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

function renderWarehouse(items) { const max = Math.max(...items.map((item) => item.stock), 1); $('#warehouse-chart').innerHTML = items.length ? items.map((item) => `<div class="bar-item"><b>${number(item.stock)}</b><div class="bar" style="height:${Math.max(5, item.stock / max * 100)}%"></div><small>${esc(item.warehouse)}</small></div>`).join('') : '<div class="empty-state">暂无仓库数据</div>'; }
function renderLoss(items) { const max = Math.max(...items.map((item) => item.quantity), 1); $('#loss-list').innerHTML = items.length ? items.map((item) => `<div class="loss-row"><span>${esc(item.reason)}</span><div class="loss-track"><i style="width:${item.quantity / max * 100}%"></i></div><b>${number(item.quantity)}</b></div>`).join('') : '<div class="empty-state">暂无损耗记录</div>'; }
function updateWarehouses(items) { const select = $('#warehouse-filter'); const current = select.value; select.innerHTML = '<option value="">全部仓库</option>' + items.map((item) => `<option value="${esc(item.warehouse)}">${esc(item.warehouse)}</option>`).join(''); select.value = current; }
function filteredParts() { const search = $('#search-input').value.trim().toLowerCase(); const status = $('#status-filter').value; const warehouse = $('#warehouse-filter').value; return state.parts.filter((part) => (!search || [part.code, part.name, part.spec].join(' ').toLowerCase().includes(search)) && (!warehouse || part.warehouse === warehouse) && (!status || part.stock <= part.safe_stock)); }
function renderParts() { const rows = filteredParts(); $('#empty-state').classList.toggle('hidden', rows.length > 0); $('#parts-body').innerHTML = rows.map((part) => `<tr><td><div class="part-title">${esc(part.name)}</div><div class="part-code">${esc(part.code)} · ${esc(part.spec || '未填写规格')}</div></td><td>${esc(part.warehouse)}<div class="part-code">批次 ${esc(part.batch || '—')}</div></td><td><span class="stock-number ${part.stock <= part.safe_stock ? 'low' : ''}">${number(part.stock)}</span><div class="stock-sub">${part.stock <= part.safe_stock ? '需要补货' : '库存正常'}</div></td><td>${number(part.safe_stock)}</td><td>${part.loss ? `<span class="badge low">${number(part.loss)} 件</span>` : '<span class="badge ok">无损耗</span>'}</td><td>${esc(part.updated_at.replace('T', ' ').replace('Z', ''))}<div class="part-code">${esc(part.updated_by)}</div></td><td><div class="row-actions"><button class="icon-button" title="编辑" data-edit="${part.id}">✎</button><button class="icon-button" title="登记变更" data-movement="${part.id}">↕</button></div></td></tr>`).join(''); }
function renderAudit(items) { const labels = { create: '新增零部件', update: '更新零部件', delete: '删除零部件', movement: '登记库存变更' }; $('#activity-list').innerHTML = items.length ? items.slice(0, 5).map((item) => `<div class="activity-row"><i class="activity-dot"></i><div class="activity-main"><b>${labels[item.action] || item.action}</b><small>${esc(item.entity_type)} #${item.entity_id || '—'} · ${esc(item.operator)}</small></div><time>${esc(item.created_at.replace('T', ' ').replace('Z', ''))}</time></div>`).join('') : '<div class="empty-state">暂无变更记录</div>'; }

function openModal(part = null) { const form = $('#part-form'); form.reset(); form.id.value = part?.id || ''; form.version.value = part?.version || ''; form.code.value = part?.code || ''; form.name.value = part?.name || ''; form.spec.value = part?.spec || ''; form.warehouse.value = part?.warehouse || '主仓'; form.batch.value = part?.batch || ''; form.safe_stock.value = part?.safe_stock ?? 0; form.stock.value = part?.stock ?? 0; $('#modal-title').textContent = part ? '编辑零部件' : '新增零部件'; $('#form-error').textContent = ''; $('#part-modal').classList.remove('hidden'); }
function closeModal() { $('#part-modal').classList.add('hidden'); }
async function submitPart(event) { event.preventDefault(); const form = event.currentTarget; const data = Object.fromEntries(new FormData(form)); ['stock', 'safe_stock', 'version'].forEach((key) => { if (data[key] !== '') data[key] = Number(data[key]); }); try { const id = data.id; delete data.id; const result = await api(id ? `/api/parts/${id}` : '/api/parts', { method: id ? 'PUT' : 'POST', body: JSON.stringify(data) }); closeModal(); showToast(id ? '零部件已更新' : '零部件已创建'); await loadDashboard(); } catch (error) { $('#form-error').textContent = error.message; } }
async function addMovement(id) { const kind = prompt('输入变更类型：inbound 入库 / outbound 出库 / loss 损耗', 'outbound'); if (!kind || !['inbound', 'outbound', 'loss'].includes(kind)) return; const quantity = prompt('输入数量', '1'); if (!quantity || Number(quantity) < 1) return; const reason = prompt('原因（可选）', kind === 'loss' ? '登记损耗' : ''); try { const part = state.parts.find((item) => item.id === id); await api(`/api/parts/${id}/movements`, { method: 'POST', body: JSON.stringify({ kind, quantity: Number(quantity), reason, version: part.version, request_id: `web-${Date.now()}-${id}` }) }); showToast('库存变更已记录'); await loadDashboard(); } catch (error) { showToast(error.message, true); } }
async function deletePart(id) { const part = state.parts.find((item) => item.id === id); if (!part || !confirm(`确定删除「${part.name}」吗？`)) return; try { await api(`/api/parts/${id}`, { method: 'DELETE' }); showToast('零部件已删除'); await loadDashboard(); } catch (error) { showToast(error.message, true); } }

document.addEventListener('click', (event) => { const edit = event.target.closest('[data-edit]'); const movement = event.target.closest('[data-movement]'); if (edit) openModal(state.parts.find((part) => part.id === Number(edit.dataset.edit))); if (movement) addMovement(Number(movement.dataset.movement)); if (event.target.matches('[data-close-modal]')) closeModal(); });
$('#add-button').addEventListener('click', () => openModal()); $('#part-form').addEventListener('submit', submitPart); $('#refresh-button').addEventListener('click', () => loadDashboard().then(() => showToast('数据已刷新')).catch((error) => showToast(error.message, true))); $('#search-input').addEventListener('input', renderParts); $('#status-filter').addEventListener('change', renderParts); $('#warehouse-filter').addEventListener('change', renderParts); $('#part-modal').addEventListener('click', (event) => { if (event.target.id === 'part-modal') closeModal(); });
loadDashboard().catch((error) => { $('#connection-label').textContent = '服务未连接'; $('#footer-status').textContent = error.message; showToast(error.message, true); });
setInterval(pollForChanges, SYNC_INTERVAL_MS);
document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') pollForChanges(); });
