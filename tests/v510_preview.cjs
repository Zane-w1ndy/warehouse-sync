// 共用既有 VM/DOM 夹具，业务代码始终读取磁盘 app.js。
const fs510 = require('node:fs');
const path510 = require('node:path');
const harness510 = fs510.readFileSync(path510.join(__dirname, 'v59_preview.cjs'), 'utf8');
async function check510() {
  const originalFetch = context.fetch;
  context.fetch = (url, init) => /api\/(loans\/overdue|expiry\/alerts)/.test(url)
    ? Promise.resolve({ok: false, status: 400, json: async () => ({error: '辅助看板测试隔离'})})
    : originalFetch(url, init);
  for (const name of ['renderWarehouse','renderLoss','renderParts','renderAudit','updateWarehouses','updateFefoParts',
    'loadLocations','loadAlerts','loadReports','loadOverdueLoans','loadExpiryAlerts']) context[name] = async () => {};
  const dashboard = {version: 2, epoch: 'E1', parts: [], audit: {items: []}, summary: {part_count: 1}};
  state.version = 1; state.epoch = 'E1';
  select('#slow-days').value = '30'; select('#slow-cover-days').value = '30'; select('#flow-months').value = '3';
  const oldSlow = select('#slow-form').submit(submit), oldSlowRequest = pending.at(-1);
  const oldFlow = select('#flow-form').submit(submit), oldFlowRequest = pending.at(-1);
  const oldUtil = context.loadLocationUtilization(), oldUtilRequest = pending.at(-1);
  const changed = context.loadDashboard(), dashboardRequest = pending.at(-1);
  dashboardRequest.respond(dashboard);
  await changed;
  console.log('r8 version invalidation verified');
  const clearedSlow = select('#slow-content').innerHTML, clearedFlow = select('#flow-content').innerHTML;
  assert.match(clearedSlow, /重新查询/); assert.match(clearedFlow, /重新查询/);
  assert.match(select('#utilization-content').innerHTML, /库存已变化/);
  oldSlowRequest.respond(samples.slow); oldFlowRequest.respond({error: '<旧趋势>'});
  oldUtilRequest.respond({items: [], totals: {}}); await Promise.all([oldSlow, oldFlow, oldUtil]);
  assert.equal(select('#slow-content').innerHTML, clearedSlow);
  assert.equal(select('#flow-content').innerHTML, clearedFlow);
  assert.equal(state.slowMovingQuery, null); assert.equal(state.stockFlowQuery, null);
  assert.equal(select('#export-utilization').disabled, true);
  await slowResponse(samples.slow); assert.equal(select('#export-slow').disabled, false);
  const lateDownload = select('#export-slow').click(), lateDownloadRequest = pending.at(-1);
  const restore = context.loadDashboard(), restoreRequest = pending.at(-1);
  restoreRequest.respond({...dashboard, epoch: 'E2'}); await restore;
  lateDownloadRequest.respond({}); await lateDownload;
  console.log('r8 epoch invalidation verified');
  assert.equal(downloads.length, 0);
  assert.equal(state.slowMovingReport, null); assert.equal(state.slowMovingQuery, null);
  await slowResponse(samples.slow);
  const oldCsv = select('#export-slow').click(), oldCsvRequest = pending.at(-1);
  const newCsv = select('#export-slow').click(), newCsvRequest = pending.at(-1);
  newCsvRequest.respond({}); await newCsv;
  assert.equal(downloads.length, 1);
  oldCsvRequest.respond({}); await oldCsv;
  console.log('r8 download sequence verified');
  assert.equal(downloads.length, 1);
  const parameterCsv = select('#export-slow').click(), parameterRequest = pending.at(-1);
  select('#slow-cover-days').value = '10'; select('#slow-cover-days').input();
  parameterRequest.respond({}); await parameterCsv;
  assert.equal(downloads.length, 1);
  await slowResponse(samples.slow);
  let resolveBlob;
  context.fetch = async () => ({ok: true, blob: () => new Promise(resolve => { resolveBlob = resolve; }), headers: {get() { return null; }}});
  const blobCsv = select('#export-slow').click();
  await new Promise(setImmediate);
  select('#slow-days').input();
  select('#toast').textContent = 'unchanged'; resolveBlob({}); await blobCsv;
  assert.equal(downloads.length, 1); assert.equal(select('#toast').textContent, 'unchanged');
  console.log('r8 frontend OK');
  context.fetch = originalFetch;
  select('#aging-buckets').value = '30,60,90'; select('#aging-group').value = 'part';
  select('#outstanding-days').value = '30';
  for (const kind of ['aging', 'outstanding']) {
    assert.ok(html.includes('id="' + kind + '-form"'));
    const older = select('#' + kind + '-form').submit(submit), olderRequest = pending.at(-1);
    const newer = select('#' + kind + '-form').submit(submit), newerRequest = pending.at(-1);
    const report = clone(samples[kind]);
    report.items[0].code = '<编码>'; report.items[0].name = '<名称>&'; report.items[0].borrower = '<借用人>';
    newerRequest.respond(report); await newer;
    const rendered = select('#' + kind + '-content').innerHTML;
    assert.match(rendered, /&lt;编码&gt;/); assert.match(rendered, /&lt;名称&gt;&amp;/);
    assert.doesNotMatch(rendered, /<编码>|<名称>/);
    if (kind === 'outstanding') { assert.match(rendered, /&lt;借用人&gt;/); assert.match(rendered, /capacity-risk/); }
    olderRequest.respond({error: '<旧错误>'}); await older;
    assert.equal(select('#' + kind + '-content').innerHTML, rendered);
    const csv = select('#export-' + kind).click(), csvRequest = pending.at(-1);
    assert.match(csvRequest.url, kind === 'aging' ? /api\/export\/aging.csv\?buckets=30%2C60%2C90/ : /api\/export\/loans-outstanding.csv\?overdue_days=30/);
    csvRequest.respond({}); await csv;
    assert.equal(downloads.at(-1).download, kind === 'aging' ? 'aging.csv' : 'loans-outstanding.csv');
    const stale = select('#' + kind + '-form').submit(submit), staleRequest = pending.at(-1);
    select('#' + kind + '-form').input(); staleRequest.respond(report); await stale;
    assert.equal(state[kind + 'Query'], null);
    assert.match(select('#' + kind + '-content').innerHTML, /重新查询/);
    const empty = select('#' + kind + '-form').submit(submit);
    pending.at(-1).respond({...report, items: []}); await empty;
    assert.match(select('#' + kind + '-content').innerHTML, kind === 'aging' ? /暂无在库批次/ : /暂无未归还借出/);
    const failed = select('#' + kind + '-form').submit(submit);
    pending.at(-1).respond({error: '<当前错误>'}); await failed;
    assert.match(select('#' + kind + '-content').innerHTML, /&lt;当前错误&gt;/);
    assert.equal(select('#export-' + kind).disabled, true);
  }
  console.log('v5.10 frontend OK');
}
const deadline510 = setTimeout(() => { console.error('r8 frontend unfinished'); process.exitCode = 1; }, 3000);
eval(harness510.slice(0, harness510.indexOf('async function check()')) + '(' + check510.toString() + ')().catch(error => { console.error(error); process.exitCode = 1; }).finally(() => clearTimeout(deadline510));');
