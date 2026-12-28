// 在 Node 中驱动报表页实际绑定的筛选和导出事件，响应来自测试临时库。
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
    dataset: {}, value: '', addEventListener(type, handler) { this[type] = handler; },
  });
  return nodes.get(selector);
}
for (const id of ['overdue-filter', 'overdue-date', 'overdue-days', 'overdue-content', 'export-overdue']) {
  assert.ok(html.includes('id="' + id + '"'), id);
}
const document = {querySelector: select, querySelectorAll() { return []; }, addEventListener() {}};
const requests = [];
const fetch = url => new Promise(resolve => requests.push({
  url, respond(data) { resolve({ok: !data.error, json: async () => data}); },
}));
const start = app.indexOf('(async function init()');
assert.ok(start > 0);
vm.runInNewContext(app.slice(0, start), {document, window: {}, localStorage: {getItem() { return null; }},
                                        fetch, URLSearchParams});
const form = select('#overdue-filter');
const board = select('#overdue-content');
const download = select('#export-overdue');
const submit = () => form.submit({preventDefault() {}});
const flush = () => new Promise(setImmediate);

async function testBoard() {
  select('#overdue-days').value = '1';
  submit();
  assert.equal(requests[0].url, '/api/loans/overdue?days=1');
  select('#overdue-date').value = samples.due.as_of;
  select('#overdue-days').value = '0';
  submit();
  assert.equal(requests[1].url, '/api/loans/overdue?days=0&as_of=2024-03-01');
  requests[1].respond(samples.due);
  await flush();
  const current = board.innerHTML;
  for (const field of ['借用人', '编号', '单号', '批次']) {
    assert.ok(current.includes('&lt;' + field + '&gt;'), field);
    assert.ok(!current.includes('<' + field + '>'), field);
  }
  assert.match(current, /A&amp;B/);
  assert.match(current, /未还 2 件/);
  assert.match(current, /当日到期/);
  requests[0].respond({error: '迟到的错误'});
  await flush();
  assert.equal(board.innerHTML, current);
  assert.equal(download.disabled, false);
  download.click({currentTarget: download});
  assert.equal(requests[2].url, '/api/export/loans-overdue.csv?days=0&as_of=2024-03-01');
  select('#overdue-days').value = '1';
  form.input();
  assert.equal(download.disabled, true);
  submit();
  requests[3].respond(samples.empty);
  await flush();
  assert.match(board.innerHTML, /暂无待催还/);
  assert.equal(download.disabled, true);
  submit();
  requests[4].respond({error: '<失败>'});
  await flush();
  assert.match(board.innerHTML, /&lt;失败&gt;/);
  assert.match(board.innerHTML, /data-retry="#overdue-content"/);
}

testBoard().catch(error => { console.error(error); process.exitCode = 1; });
