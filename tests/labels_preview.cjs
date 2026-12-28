// 执行标签页的实际事件处理器。手动安排响应顺序，覆盖异步请求和延迟打印之间的队列变化。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '..', 'labels.html'), 'utf8');
const elements = new Map();
function element(id) {
  assert.ok(html.includes('id="' + id + '"'), id);
  if (!elements.has(id)) elements.set(id, {
    value: '', content: '',
    addEventListener(event, handler) { this[event] = handler; },
    get textContent() { return this.content; },
    set textContent(text) { this.content = String(text); },
    get innerHTML() { return this.content; },
    set innerHTML(text) { this.content = text; },
  });
  return elements.get(id);
}
const pending = [];
function fetch(url, options) {
  if (url !== '/api/labels/render') return Promise.resolve({json: async () => ({})});
  return new Promise(resolve => pending.push({
    body: JSON.parse(options.body),
    respond(label, error, extra = {}) {
      resolve({ok: !error, json: async () => error ? {error} : {count: 1, labels_html: label, html: label, ...extra}});
    },
  }));
}
const timers = [];
const calls = [];
const window = {open() {
  calls.push('open');
  return {document: {write(data) { calls.push(data); }, close() {},
    querySelector(selector) {
      assert.equal(selector, '.labels');
      return {insertAdjacentHTML(position, markup) {
        assert.equal(position, 'beforeend');
        calls.push(markup);
      }};
    }}, focus() {},
    close() { calls.push('close'); }, print() { calls.push('print'); }};
}};
const init = vm.runInNewContext(html.split('<script>')[1].split('</script>')[0], {
  document: {getElementById: element}, fetch, window, setTimeout: fn => timers.push(fn),
});
function add(id, name) {
  element('part-select').selectedOptions = [{value: String(id), textContent: name}];
  element('label-qty').value = '1';
  element('add-queue').click();
}
function remove() { element('queue-body').click({target: {dataset: {i: '0'}}}); }

async function previewQueue() {
  await init;
  const size = element('label-size');
  size.value = '60x40';
  add(1, 'A');
  const first = element('preview-btn').click();
  pending.shift().respond('标签A', null, {warnings: ['仅可扫描二维码']});
  await first;
  assert.equal(element('preview').innerHTML, '标签A');
  assert.equal(element('error-box').textContent, '仅可扫描二维码');
  assert.equal(element('count-label').textContent, '1');
  remove();
  assert.equal(element('count-label').textContent, '0');
  assert.equal(element('error-box').textContent, '');
  assert.ok(!element('preview').innerHTML.includes('标签A'));
  add(2, 'B');
  assert.ok(!element('preview').innerHTML.includes('标签A'));
  size.value = '40x30';
  const earlier = size.change();
  size.value = '70x50';
  const later = size.change();
  assert.deepEqual(pending[0].body, {items:[{part_id:2, quantity:1}], size:'40x30'});
  assert.deepEqual(pending[1].body, {items:[{part_id:2, quantity:1}], size:'70x50'});
  pending.pop().respond('标签B大');
  await later;
  pending.shift().respond('标签B小');
  await earlier;
  assert.equal(element('preview').innerHTML, '标签B大');
  const oldError = element('preview-btn').click();
  const latest = element('preview-btn').click();
  pending.pop().respond('标签B新');
  await latest;
  pending.shift().respond(null, '过时的错误');
  await oldError;
  assert.equal(element('preview').innerHTML, '标签B新');
  assert.equal(element('error-box').textContent, '');
  add(1, 'A');
  assert.equal(element('count-label').textContent, '0');
  assert.ok(!element('preview').innerHTML.includes('标签B新'));
  element('queue-body').click({target: {dataset: {i: '1'}}});
  const failed = element('print-btn').click();
  pending.shift().respond(null, '两个条码均无法生成');
  await failed;
  assert.match(element('error-box').textContent, /均无法生成/);
  assert.equal(element('count-label').textContent, '0');
  assert.deepEqual(calls, []);
  add(1, 'A');
  const incomplete = element('print-btn').click();
  assert.equal(pending[0].body.items.length, 2);
  pending.shift().respond('只生成了标签B');
  await incomplete;
  assert.match(element('error-box').textContent, /不完整/);
  assert.equal(element('count-label').textContent, '0');
  assert.deepEqual(calls, []);
  remove();
  const stale = element('print-btn').click();
  remove();
  pending.shift().respond('标签A');
  await stale;
  assert.deepEqual(calls, []);
  add(2, 'B');
  const changed = element('print-btn').click();
  pending.shift().respond('标签B');
  await changed;
  remove();
  timers.shift()();
  assert.deepEqual(calls, ['open', '标签B', 'close']);
  add(1, 'A');
  const valid = element('print-btn').click();
  pending.shift().respond('标签A');
  await valid;
  timers.shift()();
  assert.equal(pending.length, 0);
  assert.equal(timers.length, 0);
  return calls;
}

async function dashboardPrint() {
  const app = fs.readFileSync(path.join(__dirname, '..', 'app.js'), 'utf8');
  const startup = app.indexOf('(async function init()');
  assert.ok(startup > 0);
  const button = {addEventListener(event, handler) { this[event] = handler; }};
  const toast = {style: {}, classList: {remove() {}}};
  const document = {
    addEventListener() {}, querySelectorAll() { return []; },
    querySelector(selector) {
      if (selector === '#print-labels') return button;
      if (selector === '#toast') return toast;
      return {addEventListener() {}};
    },
  };
  const batches = [];
  let lastPage;
  async function request(url, options) {
    assert.equal(url, '/api/labels/render');
    const {items} = JSON.parse(options.body);
    batches.push(items.map(item => item.part_id));
    const data = items.length === 200 ? {count: 200, html: '首页', labels_html: '首页内容'} : lastPage;
    return {ok: !data.error, json: async () => data};
  }
  // 运行生产事件绑定和 api，跳过与打印无关的首页自动加载及轮询。
  const state = vm.runInNewContext(app.slice(0, startup) + 'state;', {
    document, window, fetch: request, localStorage: {getItem() { return null; }}, setTimeout() {}, clearTimeout() {},
  });
  state.parts = Array.from({length: 202}, (_, i) => ({id: i + 1}));
  for (const page of [{error: '两个条码均无法生成'}, {count: 1, html: '缺页', labels_html: '部分内容'}]) {
    lastPage = page;
    await button.click();
    assert.deepEqual(batches.splice(0), [state.parts.slice(0, 200).map(p => p.id), [201, 202]]);
    assert.deepEqual(calls.splice(0), ['open', 'close']);
    assert.match(toast.textContent, page.error ? /均无法生成/ : /不完整/);
  }
  lastPage = {count: 2, html: '末页', labels_html: '末页内容', warnings: ['仅可扫描一维码']};
  await button.click();
  assert.equal(toast.textContent, '仅可扫描一维码');
  return calls;
}

// 未完成的 Promise 可能让 Node 直接退出。只有执行到末尾才能成功。
process.exitCode = 1;
const run = {preview: previewQueue, dashboard: dashboardPrint}[process.argv[2] || 'preview'];
run().then(events => {
  console.log(JSON.stringify(events));
  process.exitCode = 0;
}).catch(error => { console.error(error); });
