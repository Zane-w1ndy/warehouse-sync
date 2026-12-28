// 运行真实前端的筛选、导出、FEFO 事件，主动打乱临时库响应的到达顺序。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const samples = JSON.parse(fs.readFileSync(0, 'utf8'));
const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
const app = fs.readFileSync(path.join(__dirname, '..', 'app.js'), 'utf8');
const nodes = new Map();
function select(selector) {
  if (!nodes.has(selector)) nodes.set(selector, {
    value: '', dataset: {}, focus() {},
    addEventListener(type, fn) { this[type] = fn; },
    requestSubmit() { this.submit({preventDefault() {}}); },
  });
  return nodes.get(selector);
}
for (const id of ['expiry-board', 'expiry-date', 'expiry-days', 'expiry-filter', 'expiry-content',
                  'export-expiry', 'fefo-part', 'fefo-quantity', 'fefo-form', 'fefo-content']) {
  assert.ok(html.includes(`id="${id}"`), id);
}
const document = {querySelector: select, querySelectorAll() { return []; }, addEventListener() {}};
const pending = [];
function fetch(url, init) {
  assert.equal(init.method || 'GET', 'GET');
  return new Promise(resolve => pending.push({url, respond(data) {
    resolve({ok: !data.error, json: async () => data});
  }}));
}
const startup = app.indexOf('(async function init()');
assert.ok(startup > 0);
const context = {document, window: {}, localStorage: {getItem() { return null; }}, fetch, URLSearchParams};
const state = vm.runInNewContext(app.slice(0, startup) + 'state;', context);
const board = select('#expiry-content');
const form = select('#expiry-filter');
const download = select('#export-expiry');
const suggestion = select('#fefo-content');
const flush = () => new Promise(setImmediate);

async function check() {
  state.parts = [samples.part];
  context.updateFefoParts();
  assert.match(select('#fefo-part').innerHTML, /&lt;编码&gt; · A&amp;B/);
  select('#expiry-days').value = '90';
  form.requestSubmit();
  assert.equal(pending[0].url, '/api/expiry/alerts?days=90');
  select('#expiry-date').value = samples.report.as_of;
  select('#expiry-days').value = '1';
  form.requestSubmit();
  assert.equal(pending[1].url, '/api/expiry/alerts?days=1&as_of=2032-02-29');
  pending[1].respond(samples.report);
  await flush();
  const rendered = board.innerHTML;
  for (const field of ['编码', '规格', '库位', '批次', '序号', '件']) {
    assert.ok(rendered.includes(`&lt;${field}&gt;`), field);
    assert.ok(!rendered.includes(`<${field}>`), field);
  }
  assert.match(rendered, /预警 1 条，数量 3/);
  assert.match(rendered, /按零部件汇总/);
  assert.match(rendered, /按库位汇总/);
  pending[0].respond({error: '迟到的错误'});
  await flush();
  assert.equal(board.innerHTML, rendered);
  assert.equal(download.disabled, false);
  download.click({currentTarget: download});
  assert.equal(pending[2].url, '/api/export/expiry-alerts.csv?days=1&as_of=2032-02-29');
  form.input();
  assert.equal(download.disabled, true);

  const id = String(samples.part.id);
  assert.ok(rendered.includes(`data-fefo="${id}"`));
  select('#fefo-quantity').value = '4';
  board.click({target: {closest() { return {dataset: {fefo: id}}; }}});
  assert.equal(pending[3].url, `/api/parts/${id}/fefo?quantity=4`);
  select('#fefo-form').requestSubmit();
  pending[4].respond(samples.plan);
  await flush();
  assert.match(suggestion.innerHTML, /缺口 1 &lt;件&gt;/);
  assert.match(suggestion.innerHTML, /&lt;批次&gt;/);
  assert.match(suggestion.innerHTML, /建议出库 3/);
  const current = suggestion.innerHTML;
  pending[3].respond(samples.noStock);
  await flush();
  assert.equal(suggestion.innerHTML, current);
  select('#fefo-form').input();
  assert.equal(suggestion.innerHTML, '');
  select('#fefo-part').value = String(samples.noStock.part_id);
  select('#fefo-form').requestSubmit();
  pending[5].respond(samples.noStock);
  await flush();
  assert.match(suggestion.innerHTML, /暂无可用批次/);
  assert.match(suggestion.innerHTML, /缺口 4/);

  select('#expiry-date').value = '';
  select('#expiry-days').value = '90';
  form.requestSubmit();
  pending[6].respond(samples.empty);
  await flush();
  assert.match(board.innerHTML, /暂无有效期/);
  assert.equal(download.disabled, true);
  form.requestSubmit();
  pending[7].respond({error: '<失败>'});
  await flush();
  assert.match(board.innerHTML, /&lt;失败&gt;/);
  assert.match(board.innerHTML, /data-retry="#expiry-content"/);
  console.log('expiry board OK');
}
check().catch(error => { console.error(error); process.exitCode = 1; });
