// 运行报表按钮的实际事件处理器，用临时库的响应控制请求完成顺序。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const samples = JSON.parse(fs.readFileSync(0, 'utf8'));
const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
const app = fs.readFileSync(path.join(__dirname, '..', 'app.js'), 'utf8');
const tabs = [...html.matchAll(/<button [^>]*report-days[^>]*data-days="(\d+)"/g)].map(([, days]) => ({
  dataset: {days}, addEventListener(type, handler) { this[type] = handler; },
}));
const analytics = {innerHTML: ''};
const reports = {innerHTML: ''};
const document = {
  addEventListener() {},
  querySelectorAll(selector) { return selector === '.report-days' ? tabs : []; },
  querySelector(selector) {
    if (selector === '#inventory-analytics') return analytics;
    if (selector === '#report-content') return reports;
    return {addEventListener() {}};
  },
};
const pending = new Map();
function fetch(url) {
  return new Promise(resolve => pending.set(url, data => resolve({ok: !data.error, json: async () => data})));
}
const startup = app.indexOf('(async function init()');
assert.ok(startup > 0);
vm.runInNewContext(app.slice(0, startup), {document, window: {}, localStorage: {getItem() { return null; }}, fetch});

function select(days) {
  const button = tabs.find(tab => tab.dataset.days === String(days));
  button.click();
  assert.deepEqual(tabs.filter(tab => tab.className.includes('button-primary')), [button]);
  const analysis = pending.get('/api/analytics?days=' + days);
  const report = pending.get('/api/reports?days=' + days);
  pending.clear();
  return async (data = samples[days]) => {
    analysis(data.analytics);
    report(data.reports);
    await new Promise(setImmediate);
  };
}

async function testReports() {
  for (const [days, score] of [[7, 70], [30, 85], [90, 100]]) {
    await select(days)();
    assert.ok(analytics.innerHTML.includes(score + ' / 100 分'));
    assert.equal((reports.innerHTML.match(/<i style=/g) || []).length, days);
  }
  const first = select(7);
  const other = select(30);
  await select(7)();
  const current = [analytics.innerHTML, reports.innerHTML];
  await other();
  await first({analytics: {error: '过期错误'}, reports: samples.empty.reports});
  assert.equal(analytics.innerHTML, current[0], '迟到的错误覆盖了分析');
  assert.equal(reports.innerHTML, current[1], '迟到的成功响应覆盖了报表');

  const retry = select(7);
  await select(7)({analytics: samples[7].analytics, reports: {error: '本次报表失败'}});
  await retry({analytics: samples.empty.analytics, reports: {error: '过期错误'}});
  assert.equal(analytics.innerHTML, current[0], '重复选择后分析被旧数据覆盖');
  assert.ok(reports.innerHTML.includes('本次报表失败'));
}

testReports().catch(error => { console.error(error.message); process.exitCode = 1; });
