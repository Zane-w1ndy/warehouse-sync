// 复用原有 DOM 夹具，记录文档级事件并执行磁盘中的 app.js。
const fs513 = require('node:fs');
const path513 = require('node:path');
const base513 = fs513.readFileSync(path513.join(__dirname, 'v59_preview.cjs'), 'utf8');
const harness513 = base513.slice(0, base513.indexOf('async function check()'))
  .replace('addEventListener() {}', 'addEventListener(type, fn) { if (type === "click") clicks513.push(fn); }');
const clicks513 = [];
async function check513() {
  const timers = [];
  context.setTimeout = (callback, delay) => { if (delay === 0) timers.push(callback); };
  const config = {
    forecast: {endpoint: 'demand-forecast', values: {days: '14', horizon: '3', alpha: '0.50', min: '2'},
      query: 'days=14&horizon=3&alpha=0.50&min_history=2', input: 'days'},
    cyclePlan: {endpoint: 'cycle-count-plan', values: {include: '1'},
      query: 'a_days=7&b_days=14&c_days=30&lookback_days=180&horizon_days=30&include_never_counted=1', input: 'a'}
  };
  const panels = {};
  for (const [kind, {endpoint, values, query, input}] of Object.entries(config)) {
    const form = select('#' + kind + '-form');
    const target = select('#' + kind + '-content');
    const download = select('#export-' + kind);
    const field = select('#' + kind + '-' + input);
    for (const id of [kind + '-form', kind + '-content', 'export-' + kind, kind + '-location']) {
      assert.ok(html.includes('id="' + id + '"'), id);
    }
    for (const [key, value] of Object.entries(values)) select('#' + kind + '-' + key).value = value;
    const data = clone(samples[kind]);
    data.rows[0].code = '<编码>';
    data.rows[0].name = '<名称>&';
    data.summary.warnings.push({kind: '<提示>'});
    if (kind === 'forecast') {
      data.excluded.push({code: '<排除项>'});
      data.rows[0].unit = '<单位>';
      data.rows[0].total_outbound = '18446744073709551616';
    } else {
      data.schedule[0].date = '<排班日期>';
      data.rows[0].amount_cents = '18446744073709551616';
    }
    const start = () => form.submit(submit);
    const respond = async payload => {
      const task = start();
      pending.at(-1).respond(payload);
      await task;
    };
    const old = start(), olderRequest = pending.at(-1);
    const task = start(), req = pending.at(-1);
    assert.equal(req.url, '/api/analytics/' + endpoint + '?' + query);
    assert.equal(download.disabled, true);
    req.respond(data);
    await task;
    const content = target.innerHTML;
    assert.match(content, /生效条件/);
    assert.match(content, /&lt;编码&gt;/);
    assert.match(content, /&lt;名称&gt;&amp;/);
    assert.match(content, /&lt;提示&gt;/);
    assert.doesNotMatch(content, /<编码>|<名称>|<排班日期>|<提示>/);
    assert.match(content, /18,446,744,073,709,551,616/);
    if (kind === 'forecast') {
      assert.match(content, /&lt;排除项&gt;/);
      assert.match(content, /&lt;单位&gt;/);
      assert.match(content, /历史不足/);
      assert.match(content, /可预测/);
      assert.match(content, /0\.92.*2\.48/s);
      assert.match(content, /90\.00%/);
      assert.match(content, /18\.00/);
    } else {
      assert.match(content, /&lt;排班日期&gt;/);
      assert.match(content, /按日排班/);
      assert.match(content, /已逾期/);
      assert.match(content, /从未盘点/);
      assert.match(content, /badge purple">A/);
      assert.equal(select('#cyclePlan-as-of').value, '2032-03-15');
      assert.match(content, /as_of=2032-03-15/);
    }
    assert.equal(download.disabled, false);
    olderRequest.respond({error: '迟到的错误'});
    await old;
    assert.equal(target.innerHTML, content);
    const late = start(), lateReq = pending.at(-1);
    form.input();
    lateReq.respond(data);
    await late;
    assert.equal(state[kind + 'Query'], null);
    assert.match(target.innerHTML, /重新查询/);
    await respond({...data, rows: [], schedule: []});
    assert.match(target.innerHTML, /暂无/);
    assert.equal(download.disabled, true);
    await respond({error: '<错误>'});
    assert.match(target.innerHTML, /&lt;错误&gt;/);
    assert.equal(download.disabled, true);
    const selector = target.innerHTML.match(/data-retry="([^"]+)"/)[1];
    const retry = clicks513[0]({target: {closest(key) {
      return key === '[data-retry]' ? {dataset: {retry: selector}} : null;
    }}});
    assert.ok(pending.at(-1).url.startsWith('/api/analytics/' + endpoint + '?'));
    pending.at(-1).respond(data);
    await retry;
    assert.match(target.innerHTML, /生效条件/);
    const saved = state[kind + 'Query'];
    assert.equal(saved, query + (kind === 'cyclePlan' ? '&as_of=2032-03-15' : ''));
    state.lastAnalysisQueries = {[kind]: saved};
    const original = field.value;
    field.value = '66';
    context.invalidateInventoryPanels();
    context.scheduleAnalysisReload();
    timers.shift()();
    assert.equal(pending.at(-1).url, '/api/analytics/' + endpoint + '?' + saved);
    assert.equal(field.value, original);
    pending.at(-1).respond(data);
    await new Promise(setImmediate);
    assert.equal(state[kind + 'Query'], saved);
    assert.match(target.innerHTML, kind === 'forecast' ? /days=14/ : /a_days=7/);
    context.scheduleAnalysisReload();
    const requests = pending.length;
    form.input();
    timers.shift()();
    assert.equal(pending.length, requests);
    const stale = start(), staleRequest = pending.at(-1);
    state.epoch = kind;
    context.invalidateInventoryPanels();
    const cleared = target.innerHTML;
    staleRequest.respond(data);
    await stale;
    assert.equal(target.innerHTML, cleared);
    select('#' + kind + '-location').value = '1';
    await respond(data);
    assert.match(pending.at(-1).url, /location_id=1/);
    panels[kind] = {respond, data, form, download, endpoint};
    console.log('v5.13 ' + kind + ' OK');
  }
  for (const [kind, panel] of Object.entries(panels)) {
    const other = panels[kind === 'forecast' ? 'cyclePlan' : 'forecast'];
    await panel.respond(panel.data);
    const started = panel.download.click(), req = pending.at(-1);
    assert.equal(req.url, '/api/export/' + panel.endpoint + '.csv?' + state[kind + 'Query']);
    assert.match(req.url, /location_id=1/);
    other.form.input();
    req.respond({});
    await started;
    assert.equal(downloads.at(-1).download, panel.endpoint + '.csv');
    const stale = panel.download.click(), late = pending.at(-1);
    const before = downloads.length;
    panel.form.input();
    late.respond({});
    await stale;
    assert.equal(downloads.length, before);
    assert.equal(panel.download.disabled, true);
    assert.equal(state[kind + 'Query'], null);
  }
  console.log('v5.13 downloads OK');
}
const deadline513 = setTimeout(() => { console.error('v5.13 incomplete'); process.exitCode = 1; }, 5000);
eval(harness513 + '(' + check513.toString() +
  ')().catch(error => { console.error(error); process.exitCode = 1; }).finally(() => clearTimeout(deadline513));');
