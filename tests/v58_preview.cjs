// 在隔离 VM 中执行磁盘 app.js，控制响应顺序验证 v5.8 真实事件和渲染。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const samples = JSON.parse(fs.readFileSync(0, 'utf8'));
const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
const source = fs.readFileSync(path.join(__dirname, '..', 'app.js'), 'utf8');
const nodes = new Map();
const pending = [];
function select(selector) {
  if (!nodes.has(selector)) {
    const isSelect = new RegExp('<select\\b[^>]*id="' + selector.slice(1) + '"').test(html);
    let value = '', markup = '', options = [];
    nodes.set(selector, {
      get value() { return value; },
      set value(next) { value = !isSelect || options.includes(String(next)) ? String(next) : ''; },
      get innerHTML() { return markup; },
      set innerHTML(next) {
        markup = next;
        if (isSelect) {
          options = Array.from(next.matchAll(/<option\b[^>]*value="([^"]*)"/g), match => match[1]);
          value = options[0] ?? '';
        }
      },
      dataset: {}, style: {}, textContent: '', classList: {add() {}, remove() {}, toggle() {}},
      addEventListener(type, handler) { this[type] = handler; },
    });
  }
  return nodes.get(selector);
}
const context = {document: {querySelector: select, querySelectorAll() { return []; }, addEventListener() {}},
  localStorage: {getItem() { return null; }}, window: {}, URLSearchParams, setTimeout() {}, clearTimeout() {},
  fetch(url, init) {
    return new Promise(resolve => pending.push({url, init, respond(data) {
      resolve({ok: !data.error, json: async () => data});
    }}));
  }};
const state = vm.runInNewContext(source.slice(0, source.indexOf('(async function init()')) + 'state;', context);
const event = {preventDefault() {}};
const flush = () => new Promise(setImmediate);

async function check() {
  for (const id of ['utilization-refresh', 'utilization-content', 'export-utilization', 'capacity-form',
    'capacity-location', 'capacity-value', 'trace-form', 'trace-part', 'trace-kind', 'trace-value', 'trace-content']) {
    assert.ok(html.includes('id="' + id + '"'), id);
  }
  state.parts = [samples.part];
  context.updateTraceParts();
  assert.match(select('#trace-part').innerHTML, /&lt;编码&gt; · A&amp;B/);
  assert.doesNotMatch(select('#trace-part').innerHTML, /<编码>/);
  select('#trace-part').value = '1';
  select('#trace-kind').innerHTML = '<option value="batch">批次</option><option value="serial">序列</option>';
  select('#trace-kind').value = 'batch';
  select('#trace-value').value = 'B';

  const older = select('#utilization-refresh').click();
  const newer = select('#utilization-refresh').click();
  assert.equal(pending[0].url, '/api/analytics/location-utilization');
  pending[1].respond(samples.utilization);
  await newer;
  const utilization = select('#utilization-content').innerHTML;
  assert.match(utilization, /90%/);
  assert.match(utilization, /接近满载/);
  assert.match(utilization, /不限制/);
  assert.match(utilization, /&lt;货架&gt;/);
  assert.doesNotMatch(utilization, /<货架>/);
  assert.equal(select('#export-utilization').disabled, false);
  pending[0].respond({error: '迟到错误'});
  await older;
  assert.equal(select('#utilization-content').innerHTML, utilization);
  assert.equal(select('#export-utilization').disabled, false);

  const oldTrace = select('#trace-form').submit(event);
  const newTrace = select('#trace-form').submit(event);
  assert.equal(pending[2].url, '/api/parts/1/trace?batch=B');
  pending[3].respond(samples.trace);
  await newTrace;
  const trace = select('#trace-content').innerHTML;
  assert.match(trace, /当前在库 9 个/);
  assert.match(trace, /&lt;序列&gt;/);
  assert.doesNotMatch(trace, /<序列>/);
  assert.match(trace, /MOV-1/);
  pending[2].respond(samples.empty);
  await oldTrace;
  assert.equal(select('#trace-content').innerHTML, trace);
  const late = select('#trace-form').submit(event);
  select('#trace-form').input();
  pending[4].respond({error: '<旧错误>'});
  await late;
  assert.equal(select('#trace-content').innerHTML, '');
  const empty = select('#trace-form').submit(event);
  pending[5].respond(samples.empty);
  await empty;
  assert.match(select('#trace-content').innerHTML, /暂无追溯记录/);
  const error = select('#trace-form').submit(event);
  pending[6].respond({error: '<失败>'});
  await error;
  assert.match(select('#trace-content').innerHTML, /&lt;失败&gt;/);

  select('#trace-kind').value = 'serial';
  select('#trace-value').value = '<序列>';
  const serial = select('#trace-form').submit(event);
  assert.equal(pending[7].url, '/api/parts/1/trace?serial=%3C%E5%BA%8F%E5%88%97%3E');
  pending[7].respond(samples.trace);
  await serial;
  select('#capacity-location').value = '3';
  assert.equal(select('#capacity-location').value, '3');
  select('#capacity-value').value = '';
  const save = select('#capacity-form').submit(event);
  assert.equal(pending[8].url, '/api/locations/3');
  assert.equal(pending[8].init.method, 'PUT');
  assert.deepEqual(JSON.parse(pending[8].init.body), {capacity: null});
  pending[8].respond({id: 3, capacity: null});
  await flush();
  assert.equal(pending[9].url, '/api/analytics/location-utilization');
  pending[9].respond(samples.utilization);
  await save;
  assert.equal(select('#capacity-error').textContent, '');
  const fail = select('#utilization-refresh').click();
  pending[10].respond({error: '<利用率失败>'});
  await fail;
  assert.match(select('#utilization-content').innerHTML, /&lt;利用率失败&gt;/);
  assert.equal(select('#export-utilization').disabled, true);
  const noLocations = select('#utilization-refresh').click();
  pending[11].respond({items: [], totals: {location_count: 0, over_capacity_count: 0, unlimited_count: 0}});
  await noLocations;
  assert.match(select('#utilization-content').innerHTML, /暂无库位/);
  assert.equal(select('#export-utilization').disabled, true);
  const reloaded = select('#utilization-refresh').click();
  pending[12].respond(samples.utilization);
  await reloaded;
  assert.equal(select('#export-utilization').disabled, false);
  select('#export-utilization').click();
  assert.equal(pending[13].url, '/api/export/location-utilization.csv');
  console.log('v5.8 frontend OK');
}
check().catch(error => { console.error(error); process.exitCode = 1; });
