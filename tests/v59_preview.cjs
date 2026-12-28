// 运行磁盘真实 app.js 的事件与渲染，响应顺序由测试控制。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '..', 'app.js'), 'utf8');
const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
const samples = JSON.parse(fs.readFileSync(0, 'utf8'));
const nodes = new Map(), pending = [], downloads = [];
function select(selector) {
  if (nodes.has(selector)) return nodes.get(selector);
  const id = selector.slice(1);
  const selectMatch = html.match(new RegExp('<select\\b[^>]*id="' + id + '"[^>]*>([\\s\\S]*?)</select>'));
  const inputMatch = html.match(new RegExp('<input\\b[^>]*id="' + id + '"[^>]*>'));
  let markup = selectMatch?.[1] || '', value = inputMatch?.[0].match(/value="([^"]*)"/)?.[1] || '';
  let options = Array.from(markup.matchAll(/<option\b[^>]*value="([^"]*)"/g), match => match[1]);
  const node = {
    get value() { return value; },
    set value(next) { value = !selectMatch || options.includes(String(next)) ? String(next) : ''; },
    get innerHTML() { return markup; },
    set innerHTML(next) {
      markup = String(next);
      if (selectMatch) {
        options = Array.from(markup.matchAll(/<option\b[^>]*value="([^"]*)"/g), match => match[1]);
        value = options[0] || '';
      }
    },
    textContent: '', disabled: false, dataset: {}, style: {},
    classList: {add() {}, remove() {}, toggle() {}},
    addEventListener(type, callback) { this[type] = callback; },
  };
  nodes.set(selector, node);
  return node;
}
const context = {document: {querySelector: select, querySelectorAll() { return []; }, addEventListener() {},
    body: {appendChild(link) { downloads.push(link); }}, createElement() { return {click() {}, remove() {}}; }},
  localStorage: {getItem() { return null; }}, window: {}, URLSearchParams,
  URL: {createObjectURL() { return 'blob:fixture'; }, revokeObjectURL() {}}, setTimeout() {}, clearTimeout() {},
  fetch(url, init) { return new Promise(resolve => pending.push({url, init, respond(data) {
    resolve({ok: !data.error, status: data.error ? 400 : 200, json: async () => data,
      blob: async () => ({}), headers: {get() { return null; }}});
  }})); }};
const state = vm.runInNewContext(source.slice(0, source.indexOf('(async function init()')) + 'state;', context);
const submit = {preventDefault() {}};
const clone = value => JSON.parse(JSON.stringify(value));
async function slowResponse(data) {
  const work = select('#slow-form').submit(submit);
  pending.at(-1).respond(data);
  await work;
}
async function flowResponse(data) {
  const work = select('#flow-form').submit(submit);
  pending.at(-1).respond(data);
  await work;
}
async function check() {
  for (const id of ['slow-form', 'slow-days', 'slow-cover-days', 'slow-category', 'slow-content', 'export-slow',
    'flow-form', 'flow-months', 'flow-content', 'export-flow']) assert.ok(html.includes('id="' + id + '"'), id);
  select('#slow-days').value = '90';
  select('#slow-cover-days').value = '30';
  const older = select('#slow-form').submit(submit), oldRequest = pending.at(-1);
  select('#slow-days').value = '30';
  const newer = select('#slow-form').submit(submit), newRequest = pending.at(-1);
  assert.equal(newRequest.url, '/api/analytics/slow-moving?days=30&cover_days=30');
  const slow = clone(samples.slow);
  slow.items[0].name = '<零件>&'; slow.items[0].batch = '<批次>'; slow.items[0].basis = '<来源>';
  newRequest.respond(slow); await newer;
  const rendered = select('#slow-content').innerHTML;
  assert.match(rendered, /&lt;零件&gt;&amp;/);
  assert.match(rendered, /&lt;批次&gt;/);
  assert.match(rendered, /&lt;来源&gt;/);
  assert.doesNotMatch(rendered, /<零件>|<批次>|<来源>/);
  oldRequest.respond({...slow, items: []}); await older;
  assert.equal(select('#slow-content').innerHTML, rendered);
  assert.equal(state.slowMovingQuery, 'days=30&cover_days=30');
  select('#slow-category').value = 'dead'; select('#slow-category').change();
  assert.match(select('#slow-content').innerHTML, /暂无符合条件的库存/);
  select('#slow-category').value = 'overstock'; select('#slow-category').change();
  assert.match(select('#slow-content').innerHTML, /超储/);
  const download = select('#export-slow').click();
  assert.equal(pending.at(-1).url, '/api/export/slow-moving.csv?days=30&cover_days=30');
  pending.at(-1).respond({}); await download;
  assert.equal(downloads.at(-1).download, 'slow-moving.csv');
  const lateError = select('#slow-form').submit(submit), lateErrorRequest = pending.at(-1);
  await slowResponse(slow); const success = select('#slow-content').innerHTML;
  lateErrorRequest.respond({error: '<旧错误>'}); await lateError;
  assert.equal(select('#slow-content').innerHTML, success);
  await slowResponse({error: '<当前错误>'});
  assert.match(select('#slow-content').innerHTML, /&lt;当前错误&gt;/);
  assert.equal(select('#export-slow').disabled, true);
  await slowResponse({...slow, items: [], totals: {...slow.totals, count: 0}});
  assert.match(select('#slow-content').innerHTML, /暂无符合条件的库存/);
  assert.equal(select('#export-slow').disabled, true);
  const changed = select('#slow-form').submit(submit), changedRequest = pending.at(-1);
  select('#slow-days').value = '12'; select('#slow-days').input();
  changedRequest.respond(slow); await changed;
  assert.match(select('#slow-content').innerHTML, /参数已更改/);
  assert.equal(state.slowMovingQuery, null);
  select('#slow-days').value = '0'; const before = pending.length;
  await select('#slow-form').submit(submit);
  assert.equal(pending.length, before);
  assert.match(select('#slow-content').innerHTML, /3650/);
  select('#flow-months').value = '3';
  const oldFlow = select('#flow-form').submit(submit), oldFlowRequest = pending.at(-1);
  select('#flow-months').value = '1';
  const newFlow = select('#flow-form').submit(submit), newFlowRequest = pending.at(-1);
  assert.equal(newFlowRequest.url, '/api/analytics/stock-flow?months=1');
  const flow = clone(samples.flow);
  flow.items[0].month = '<月份>'; flow.items[0].unknown_kinds = ['<类型>'];
  newFlowRequest.respond(flow); await newFlow;
  const flowHTML = select('#flow-content').innerHTML;
  assert.match(flowHTML, /&lt;月份&gt;/); assert.match(flowHTML, /&lt;类型&gt;/);
  assert.match(flowHTML, /无活动/); assert.match(flowHTML, /42.5/);
  assert.doesNotMatch(flowHTML, /<月份>|<类型>|NaN/);
  oldFlowRequest.respond({...flow, items: []}); await oldFlow;
  assert.equal(select('#flow-content').innerHTML, flowHTML);
  const flowDownload = select('#export-flow').click();
  assert.equal(pending.at(-1).url, '/api/export/stock-flow.csv?months=1');
  pending.at(-1).respond({}); await flowDownload;
  assert.equal(downloads.at(-1).download, 'stock-flow.csv');
  const staleFlow = select('#flow-form').submit(submit), staleFlowRequest = pending.at(-1);
  await flowResponse(flow); const currentFlow = select('#flow-content').innerHTML;
  staleFlowRequest.respond({error: '<旧趋势错误>'}); await staleFlow;
  assert.equal(select('#flow-content').innerHTML, currentFlow);
  await flowResponse({error: '<趋势错误>'});
  assert.match(select('#flow-content').innerHTML, /&lt;趋势错误&gt;/);
  assert.equal(select('#export-flow').disabled, true);
  await flowResponse({...flow, items: [], history_complete: false, unresolved_quantity: 2});
  assert.match(select('#flow-content').innerHTML, /暂无流转数据/);
  assert.match(select('#flow-content').innerHTML, /历史不完整/);
  const invalidated = select('#flow-form').submit(submit), invalidatedRequest = pending.at(-1);
  select('#flow-months').input(); invalidatedRequest.respond(flow); await invalidated;
  assert.equal(state.stockFlowQuery, null);
  assert.match(select('#flow-content').innerHTML, /参数已更改/);
  select('#flow-months').value = '25'; const requestsBefore = pending.length;
  await select('#flow-form').submit(submit);
  assert.equal(pending.length, requestsBefore);
  assert.match(select('#flow-content').innerHTML, /24/);
  console.log('v5.9 frontend OK');
}
check().catch(error => { console.error(error); process.exitCode = 1; });
