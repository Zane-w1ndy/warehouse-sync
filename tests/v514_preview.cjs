// 用既有 DOM 夹具加载生产脚本，显式控制请求完成和重载的先后次序。
const base = require('node:fs').readFileSync(require('node:path').join(__dirname, 'v59_preview.cjs'), 'utf8');
const clicks = [];
const harness = base.slice(0, base.indexOf('async function check()'))
  .replace('addEventListener() {}', 'addEventListener(type, fn) { if (type === "click") clicks.push(fn); }');

async function checkPanels() {
  const timers = [];
  context.setTimeout = (fn, delay) => { if (!delay) timers.push(fn); };
  const panels = {
    stockout: {path: 'stockout-risk', query: 'days=14&alpha=0.50&min_history=2&lead_days=7&review_days=14&safety_days=3',
      optional: 'location', suffix: '&location_id=1'},
    scorecard: {path: 'supplier-scorecard', query: 'days=14&min_sku=1',
      optional: 'top', suffix: '&top_n=5&min_sku=1'}
  };
  select('#stockout-alpha').value = '0.50';
  select('#stockout-min').value = '2';
  for (const [kind, panel] of Object.entries(panels)) {
    const {path, query, optional, suffix} = panel;
    const form = select('#' + kind + '-form'), content = select('#' + kind + '-content');
    const button = select('#export-' + kind), field = select('#' + kind + '-' + optional);
    for (const id of [kind + '-form', kind + '-content', kind + '-' + optional, 'export-' + kind]) {
      assert.ok(html.includes('id="' + id + '"'), id);
    }
    select('#' + kind + '-days').value = '14';
    const data = clone(samples[kind]);
    data.summary.warnings.push({kind: '<提示>'});
    if (kind === 'stockout') {
      Object.assign(data.rows[0], {name: '<名称>', code: '<编码>', unit: '<单位>'});
      data.excluded.push({code: '<排除>'});
      data.rows[0].target_units = '18446744073709551616';
    } else {
      Object.assign(data.rows[0], {supplier: '<供应商>&', last_inbound_date: '<日期>',
        stock_value_cents: '18446744073709551616'});
      data.summary.truncated = true;
    }
    const start = () => form.submit(submit);
    const respond = async body => {
      const task = start();
      pending.at(-1).respond(body);
      await task;
    };
    const old = start(), slow = pending.at(-1);
    assert.equal(slow.url, '/api/analytics/' + path + '?' + query);
    assert.equal(button.disabled, true);
    await respond(data);
    const rendered = content.innerHTML;
    assert.match(rendered, /生效条件：days=14/);
    assert.match(rendered, /planning-cards/);
    assert.match(rendered, /&lt;提示&gt;/);
    assert.doesNotMatch(rendered, /<提示>|<名称>|<编码>|<供应商>|<日期>|<单位>|<排除>/);
    if (kind === 'stockout') {
      for (const label of ['名称', '编码', '单位', '排除']) assert.ok(rendered.includes('&lt;' + label + '&gt;'));
      assert.match(rendered, /reorder-warning.*预警.*6\.00.*96.*历史不足/s);
      assert.match(rendered, /18,446,744,073,709,551,616/);
    } else {
      assert.match(rendered, /&lt;供应商&gt;&amp;/);
      assert.match(rendered, /&lt;日期&gt;/);
      assert.match(rendered, /184,467,440,737,095,516\.16/);
      assert.match(rendered, /仅显示前 1 家/);
      assert.match(rendered, /100\.00%/);
      assert.match(rendered, /badge low">1/);
    }
    slow.respond({error: '迟到'});
    await old;
    assert.equal(content.innerHTML, rendered);
    assert.equal(button.disabled, false);
    const stale = start(), late = pending.at(-1);
    form.input();
    late.respond(data);
    await stale;
    assert.match(content.innerHTML, /重新查询/);
    assert.equal(state[kind + 'Query'], null);
    await respond({...data, rows: []});
    assert.match(content.innerHTML, /暂无/);
    assert.equal(button.disabled, true);
    await respond({error: '<错误>'});
    assert.match(content.innerHTML, /&lt;错误&gt;/);
    assert.equal(button.disabled, true);
    const retry = content.innerHTML.match(/data-retry="([^"]+)"/)[1];
    const task = clicks[0]({target: {closest: key => key === '[data-retry]' ? {dataset: {retry}} : null}});
    assert.equal(pending.at(-1).url, slow.url);
    pending.at(-1).respond(data);
    await task;
    assert.equal(button.disabled, false);
    field.value = kind === 'stockout' ? '1' : '5';
    await respond(data);
    const saved = kind === 'stockout' ? query + suffix : 'days=14' + suffix;
    assert.equal(state[kind + 'Query'], saved);
    Object.assign(panel, {data, form, content, button, field, saved, respond, original: field.value});
    field.value = '77';
    console.log('v5.14 ' + kind + ' OK');
  }

  context.invalidateInventoryPanels();
  context.scheduleAnalysisReload();
  const before = pending.length;
  timers.shift()();
  assert.equal(pending.length - before, 2);
  for (const panel of Object.values(panels)) {
    const load = pending.slice(before).find(req => req.url === '/api/analytics/' + panel.path + '?' + panel.saved);
    assert.ok(load);
    assert.equal(panel.field.value, panel.original);
    load.respond(panel.data);
  }
  await new Promise(setImmediate);
  for (const [kind, panel] of Object.entries(panels)) {
    assert.ok(panel.content.innerHTML.includes(kind === 'stockout' ? 'location_id=1' : 'top_n=5'));
  }
  for (const [kind, panel] of Object.entries(panels)) {
    const other = panels[kind === 'stockout' ? 'scorecard' : 'stockout'];
    await panel.respond(panel.data);
    const task = panel.button.click(), req = pending.at(-1);
    assert.equal(req.url, '/api/export/' + panel.path + '.csv?' + panel.saved);
    other.form.input();
    req.respond({});
    await task;
    assert.equal(downloads.at(-1).download, panel.path + '.csv');
    const count = downloads.length;
    const stale = panel.button.click(), late = pending.at(-1);
    panel.form.input();
    late.respond({});
    await stale;
    assert.equal(downloads.length, count);
    assert.equal(panel.button.disabled, true);
  }
  const capacity = context.renderV512Analysis('transferAdvice', {
    warnings: [{kind: 'insufficient_capacity', location: '<B>', part_id: 1, unmet_qty: 10}],
    rows: [], total: 0, formula: '', as_of: '2032-03-15'
  });
  assert.match(capacity, /&lt;B&gt; 容量不足.*仍缺 10 件/);
  console.log('v5.14 reload and downloads OK');
}

const deadline = setTimeout(() => { console.error('v5.14 incomplete'); process.exitCode = 1; }, 5000);
eval(harness + '(' + checkPanels.toString() +
  ')().catch(error => { console.error(error); process.exitCode = 1; }).finally(() => clearTimeout(deadline));');
