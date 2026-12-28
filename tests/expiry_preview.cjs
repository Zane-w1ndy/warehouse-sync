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
  if (!nodes.has(selector)) {
    const isSelect = new RegExp(`<select\\b[^>]*id="${selector.slice(1)}"`).test(html);
    let value = '';
    let markup = '';
    let options = [];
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
    textContent: '', dataset: {}, style: {}, focus() {},
    classList: {toggle() {}, add() {}, remove() {}},
    addEventListener(type, fn) { this[type] = fn; },
    requestSubmit() { this.submit({preventDefault() {}}); },
    });
  }
  return nodes.get(selector);
}
for (const id of ['expiry-board', 'expiry-date', 'expiry-days', 'expiry-filter', 'expiry-content',
                  'export-expiry', 'fefo-part', 'fefo-quantity', 'fefo-form', 'fefo-content']) {
  assert.ok(html.includes(`id="${id}"`), id);
}
const document = {visibilityState: 'visible', querySelector: select, querySelectorAll() { return []; }, addEventListener() {}};
const pending = [];
function fetch(url, init) {
  assert.equal(init.method || 'GET', 'GET');
  return new Promise(resolve => pending.push({url, settled: false, respond(data) {
    this.settled = true;
    resolve({ok: !data.error, json: async () => data});
  }}));
}
const startup = app.indexOf('(async function init()');
assert.ok(startup > 0);
const context = {document, window: {}, localStorage: {getItem() { return null; }}, fetch, URLSearchParams,
                 setTimeout() { return 0; }, clearTimeout() {}};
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
  state.parts.push({id: samples.noStock.part_id, code: samples.noStock.code, name: samples.noStock.name});
  context.updateFefoParts();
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
// 每个竞态场景使用独立 VM，运行磁盘上的 app.js 及其真实事件绑定和渲染函数。
function request(prefix) {
  const matches = pending.filter(item => !item.settled && item.url.startsWith(prefix));
  assert.equal(matches.length, 1, prefix);
  return matches[0];
}

async function settleDashboard(response, data) {
  response.respond(data);
  for (let turn = 0; turn < 8; ++turn) {
    await flush();
    const children = pending.filter(item => !item.settled && samples.responses[item.url.split('?')[0]]);
    if (!children.length) return;
    for (const child of children) child.respond(samples.responses[child.url.split('?')[0]]);
  }
  assert.fail('仪表盘附属请求未完成');
}

async function dashboard(data) {
  const task = context.loadDashboard();
  await settleDashboard(request('/api/dashboard?'), data);
  await task;
}

function chooseNewPart() {
  select('#fefo-part').value = '2';
  assert.equal(select('#fefo-part').value, '2');
  select('#fefo-quantity').value = '2';
}

async function newPlan() {
  chooseNewPart();
  const task = context.loadFefo();
  request('/api/parts/2/fefo?quantity=2').respond(samples.planNew);
  await task;
  assert.match(suggestion.innerHTML, /R6-NEW 新零件 · 需求 2/);
  assert.match(suggestion.innerHTML, /新批次/);
  assert.match(suggestion.innerHTML, /可用 3 · 建议出库 2 个 · 需求可满足/);
  return suggestion.innerHTML;
}

function assertNewDashboard(plan) {
  assert.equal(state.version, 3);
  assert.equal(state.summary.total_stock, 5);
  assert.equal(JSON.stringify(state.parts.map(part => [part.id, part.code, part.stock])),
               '[[1,"P1",2],[2,"R6-NEW",3]]');
  assert.equal(select('#version-label').textContent, 'v3');
  assert.equal(select('#total-stock').textContent, '5');
  assert.match(select('#parts-body').innerHTML, /R6-NEW/);
  assert.match(select('#activity-list').innerHTML, /R6-NEW/);
  assert.equal(select('#fefo-part').value, '2');
  assert.equal(suggestion.innerHTML, plan);
  assert.match(suggestion.innerHTML, /新批次/);
}

async function checkRace(scenario) {
  assert.equal(samples.dashboardBefore.version, 2);
  assert.equal(samples.dashboardAfter.version, 3);
  assert.equal(samples.dashboardChanged.version, 4);
  assert.equal(samples.dashboardRemoved.version, 6);
  if (scenario === 'dashboard-reverse' || scenario === 'dashboard-late-after-fefo') {
    let oldTask;
    if (scenario === 'dashboard-late-after-fefo') {
      state.version = 1;
      state.epoch = samples.dashboardBefore.epoch;
      oldTask = context.pollForChanges();
      request('/api/sync?since_version=1').respond({
        epoch: samples.dashboardBefore.epoch, current_version: 2, changes: [{version: 2}],
      });
      await flush();
    } else {
      oldTask = context.loadDashboard();
    }
    const oldResponse = request('/api/dashboard?');
    const newTask = select('#refresh-button').click();
    const responses = pending.filter(item => !item.settled && item.url.startsWith('/api/dashboard?'));
    assert.equal(responses.length, 2);
    await settleDashboard(responses[1], samples.dashboardAfter);
    await newTask;
    const plan = await newPlan();
    const requestCount = pending.length;
    const requestId = state.fefoRequestId;
    await settleDashboard(oldResponse, samples.dashboardBefore);
    await oldTask;
    assertNewDashboard(plan);
    assert.equal(state.fefoRequestId, requestId);
    assert.equal(pending.length, requestCount);
    assert.equal(state.polling, false);
  } else if (scenario === 'expiry-success-reverse') {
    select('#expiry-days').value = '90';
    form.requestSubmit();
    const oldResponse = request('/api/expiry/alerts?days=90');
    select('#expiry-days').value = '1';
    select('#expiry-date').value = '2032-02-28';
    form.requestSubmit();
    request('/api/expiry/alerts?days=1&as_of=2032-02-28').respond(samples.reportNew);
    await flush();
    assert.match(board.innerHTML, /共 2 条，数量 5/);
    assert.match(board.innerHTML, /新批次/);
    const current = board.innerHTML;
    oldResponse.respond(samples.reportOld);
    await flush();
    assert.equal(board.innerHTML, current);
    assert.match(board.innerHTML, /R6-NEW/);
    assert.equal(download.dataset.query, 'days=1&as_of=2032-02-28');
    assert.equal(download.disabled, false);
  } else if (scenario === 'fefo-error-after-success') {
    await dashboard(samples.dashboardAfter);
    chooseNewPart();
    const oldTask = context.loadFefo();
    const oldResponse = request('/api/parts/2/fefo?quantity=2');
    const newTask = context.loadFefo();
    pending.filter(item => !item.settled && item.url.includes('/fefo?'))[1].respond(samples.planNew);
    await newTask;
    assert.match(suggestion.innerHTML, /新批次/);
    assert.match(suggestion.innerHTML, /需求可满足/);
    const current = suggestion.innerHTML;
    oldResponse.respond({error: '旧 FEFO 请求失败'});
    await oldTask;
    assert.equal(suggestion.innerHTML, current);
    assert.doesNotMatch(suggestion.innerHTML, /load-error|旧 FEFO 请求失败/);
  } else if (scenario === 'part-inactive' || scenario === 'part-removed') {
    await dashboard(samples.dashboardAfter);
    await newPlan();
    const oldTask = context.loadFefo();
    const oldResponse = request('/api/parts/2/fefo?quantity=2');
    const requestId = state.fefoRequestId;
    if (scenario === 'part-inactive') {
      state.parts = state.parts.map(part => part.id === 2 ? {...part, active: 0} : part);
      context.updateFefoParts();
    } else {
      await dashboard(samples.dashboardRemoved);
      assert.equal(state.version, 6);
      assert.equal(JSON.stringify(state.parts.map(part => part.id)), '[1]');
    }
    assert.equal(select('#fefo-part').value, '');
    assert.doesNotMatch(select('#fefo-part').innerHTML, /value="2"/);
    assert.match(select('#fefo-part').innerHTML, /value="1"/);
    assert.equal(suggestion.innerHTML, '');
    assert.equal(state.fefoRequestId, requestId + 1);
    oldResponse.respond(samples.planNew);
    await oldTask;
    assert.equal(suggestion.innerHTML, '');
    select('#fefo-part').value = '99999';
    assert.equal(select('#fefo-part').value, '');
  } else if (scenario === 'dashboard-same-version') {
    await dashboard(samples.dashboardAfter);
    const plan = await newPlan();
    const requestId = state.fefoRequestId;
    await dashboard(samples.dashboardAfter);
    assertNewDashboard(plan);
    assert.equal(state.fefoRequestId, requestId);
    const task = context.loadFefo();
    const response = request('/api/parts/2/fefo?quantity=2');
    const pendingId = state.fefoRequestId;
    await dashboard(samples.dashboardAfter);
    assert.equal(state.fefoRequestId, pendingId);
    response.respond(samples.planNew);
    await task;
    assertNewDashboard(plan);
  } else if (scenario === 'dashboard-data-change') {
    await dashboard(samples.dashboardAfter);
    await newPlan();
    const oldTask = context.loadFefo();
    const oldResponse = request('/api/parts/2/fefo?quantity=2');
    await dashboard(samples.dashboardChanged);
    assert.equal(state.version, 4);
    assert.equal(state.parts.find(part => part.id === 2).stock, 7);
    assert.equal(select('#fefo-part').value, '2');
    assert.equal(suggestion.innerHTML, '');
    oldResponse.respond(samples.planNew);
    await oldTask;
    assert.equal(suggestion.innerHTML, '');
    const task = context.loadFefo();
    request('/api/parts/2/fefo?quantity=2').respond(samples.planChanged);
    await task;
    assert.match(suggestion.innerHTML, /可用 7 · 建议出库 2/);
    const restored = {...samples.dashboardAfter, epoch: 'restored-r6', version: 1,
      summary: {...samples.dashboardAfter.summary, epoch: 'restored-r6', version: 1}};
    await dashboard(restored);
    assert.equal(state.epoch, 'restored-r6');
    assert.equal(state.version, 1);
    assert.equal(select('#version-label').textContent, 'v1');
    assert.equal(suggestion.innerHTML, '');
    await newPlan();
    await dashboard({...restored, epoch: 'restored-again-r6'});
    assert.equal(state.epoch, 'restored-again-r6');
    assert.equal(suggestion.innerHTML, '');
  } else if (scenario === 'quantity-maximum') {
    assert.match(html, /<input\b(?=[^>]*id="fefo-quantity")(?=[^>]*max="9007199254740991")[^>]*>/);
    await dashboard(samples.dashboardAfter);
    chooseNewPart();
    select('#fefo-quantity').value = '9007199254740991';
    const task = context.loadFefo();
    request('/api/parts/2/fefo?quantity=9007199254740991').respond(samples.planMaximum);
    await task;
    assert.match(suggestion.innerHTML, /需求 9,007,199,254,740,991/);
    assert.match(suggestion.innerHTML, /缺口 9,007,199,254,740,988/);
  } else {
    assert.fail('未知场景 ' + scenario);
  }
  assert.equal(pending.filter(item => !item.settled).length, 0);
  console.log('expiry race OK ' + scenario);
}

const scenario = process.argv[2];
(scenario ? checkRace(scenario) : check()).catch(error => { console.error(error); process.exitCode = 1; });
