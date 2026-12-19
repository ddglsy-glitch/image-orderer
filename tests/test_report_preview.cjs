const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const path = require('node:path');
const nodeTest = require('node:test');
const vm = require('node:vm');

function dialogFixture(app) {
  const source = app.slice(app.indexOf('const reportDialog ='), app.indexOf("$('switch-catalog').onclick"));
  const controls = ['report-path', 'report-sheet', 'report-sku', 'report-asin', 'report-select',
    'report-preview', 'report-apply', 'report-close'];
  const elements = new Map();
  function $(id) {
    if (!elements.has(id)) {
      elements.set(id, {
        value: '', disabled: false, open: false,
        set innerHTML(content) { this.markup = content; this.value = ''; },
        get innerHTML() { return this.markup; },
      });
    }
    return elements.get(id);
  }
  const events = new Map();
  const dialog = $('report-dialog');
  dialog.addEventListener = (name, fn) => events.set(name, fn);
  dialog.showModal = () => { dialog.open = true; };
  dialog.close = () => { dialog.open = false; events.get('close')(); };
  dialog.querySelectorAll = () => controls.map($);

  const calls = [];
  const notices = [];
  const context = vm.createContext({
    $, S: {}, guarded: fn => fn, render() {}, notice: message => notices.push(message),
    unavailableCatalog: error => ({products:{},reportError:error.message}),
    esc: value => String(value).replaceAll('&', '&amp;').replaceAll('"', '&quot;'),
    api(route, body) {
      return new Promise((resolve, reject) => calls.push({route, body, resolve, reject}));
    },
  });
  vm.runInContext(source, context);
  return {$, dialog, controls, events, calls, notices};
}

function report(id, extra = {}) {
  return {source_name: id + '.xlsx', preview_id: id, headers: ['SKU', 'ASIN', 'Other'],
    sheets: ['First', 'Second'], sheet: 'First', sku_column: 0, asin_column: 1,
    records: 1, usable_mappings: 1, products: 1, issues: 0, conflicts: 0,
    changes: {added: 1, removed: 0, changed: 0}, change_details: {}, issue_details: [], conflict_details: {},
    ...extra};
}

function test(name, run) {
  for (const version of ['v31', 'v32']) {
    nodeTest(version + ' ' + name, () => {
      const app = readFileSync(path.join(__dirname, '../app/assets', 'app-' + version + '.js'), 'utf8');
      return run(() => dialogFixture(app));
    });
  }
}

test('only the newest preview for the current path can enable confirmation', async fixture => {
  const {$, calls} = fixture();
  $('report-button').onclick();
  $('report-path').value = 'Old.xlsx';
  const old = $('report-preview').onclick();
  $('report-path').value = 'New.xlsx';
  $('report-path').oninput();
  const pendingNew = $('report-preview').onclick();
  const newest = $('report-preview').onclick();
  assert.deepEqual(calls.map(call => call.body.path), ['Old.xlsx', 'New.xlsx', 'New.xlsx']);
  assert.equal($('report-apply').disabled, true);

  calls[2].resolve(report('newest'));
  await newest;
  calls[1].resolve(report('earlier'));
  calls[0].resolve(report('old'));
  await Promise.all([old, pendingNew]);
  assert.match($('report-summary').textContent, /newest/);
  assert.equal($('report-apply').disabled, false);

  $('report-path').value = 'Changed without an input event.xlsx';
  await assert.rejects($('report-apply').onclick(), /重新识别/);
  assert.equal(calls.length, 3);
});

test('a sheet or column change invalidates its pending response and the reopened dialog', async fixture => {
  const {$, dialog, calls} = fixture();
  $('report-button').onclick();
  $('report-path').value = 'Multiple.xlsx';
  const initial = $('report-preview').onclick();
  calls[0].resolve(report('initial'));
  await initial;

  $('report-sheet').value = 'Second';
  $('report-sheet').onchange();
  assert.equal($('report-sku').value, '');
  assert.equal($('report-asin').value, '');
  const second = $('report-preview').onclick();
  assert.equal(calls[1].body.sheet, 'Second');
  $('report-sku').value = '2';
  $('report-sku').onchange();
  calls[1].resolve(report('wrong-columns', {sheet: 'Second'}));
  await second;
  assert.equal($('report-sku').value, '2');
  assert.equal($('report-apply').disabled, true);

  const closing = $('report-preview').onclick();
  assert.equal(calls[2].body.sku_column, 2);
  dialog.close();
  $('report-button').onclick();
  calls[2].resolve(report('closed-dialog', {sheet: 'Second', sku_column: 2}));
  await closing;
  assert.equal($('report-sheet').value, '');
  assert.equal($('report-apply').disabled, true);
  assert.doesNotMatch($('report-summary').textContent, /closed-dialog/);
});

test('a blank worksheet exposes available sheets without arming the confirmation', async fixture => {
  const {$, calls} = fixture();
  $('report-button').onclick();
  $('report-path').value = 'Multiple.xlsx';
  const empty = $('report-preview').onclick();
  calls[0].resolve({needs_columns: true, empty_sheet: true, message: '工作表没有数据行',
    sheets: ['Blank', ' Report '], sheet: 'Blank', headers: [], sku_column: null, asin_column: null});
  await empty;
  assert.match($('report-summary').textContent, /没有数据行/);
  assert.match($('report-sheet').innerHTML, /value=" Report "/);
  assert.equal($('report-apply').disabled, true);
  $('report-sheet').value = ' Report ';
  $('report-sheet').onchange();
  const valid = $('report-preview').onclick();
  assert.equal(calls[1].body.sheet, ' Report ');
  calls[1].resolve(report('valid', {sheet: ' Report ', sheets: ['Blank', ' Report ']}));
  await valid;
  assert.equal($('report-apply').disabled, false);
});

test('an invalid worksheet keeps its headers visible and lets a different sheet be approved', async fixture => {
  const {$, calls} = fixture();
  $('report-button').onclick();
  $('report-path').value = 'Multiple.xlsx';
  const invalid = $('report-preview').onclick();
  calls[0].resolve({needs_columns: true, message: '未识别到款号与颜色',
    sheets: ['Invalid','Second'], sheet: 'Invalid', headers: ['SKU','ASIN','Notes'], sku_column: 0, asin_column: 1});
  await invalid;
  assert.match($('report-summary').textContent, /未识别到款号与颜色/);
  assert.match($('report-asin').innerHTML, /ASIN/);
  assert.match($('report-sheet').innerHTML, /Second/);
  assert.equal($('report-apply').disabled, true);
  await assert.rejects($('report-apply').onclick(), /重新识别/);
  assert.equal(calls.length, 1);

  $('report-sheet').value = 'Second';
  $('report-sheet').onchange();
  const next = $('report-preview').onclick();
  assert.equal(calls[1].body.sheet, 'Second');
  assert.equal(calls[1].body.asin_column, undefined);
  calls[1].resolve(report('valid-report', {sheet: 'Second', sheets: ['Invalid','Second']}));
  await next;
  assert.equal($('report-apply').disabled, false);
});

test('apply locks the approved selection and submits its preview exactly once', async fixture => {
  const {$, dialog, controls, events, calls, notices} = fixture();
  $('report-button').onclick();
  $('report-path').value = 'Report.xlsx';
  const found = $('report-preview').onclick();
  calls[0].resolve(report('confirmed'));
  await found;

  const apply = $('report-apply').onclick();
  assert.equal(calls[1].route, '/api/report/apply');
  assert.equal(calls[1].body.preview_id, 'confirmed');
  assert(controls.every(id => $(id).disabled));
  let prevented = false;
  events.get('cancel')({preventDefault() { prevented = true; }});
  assert.equal(prevented, true);
  await Promise.all([$('report-apply').onclick(), $('report-preview').onclick(), $('report-select').onclick()]);
  assert.equal(calls.length, 2);

  calls[1].resolve({});
  await new Promise(setImmediate);
  assert.equal(calls[2].route, '/api/catalog');
  calls[2].resolve({version: 'published'});
  await apply;
  assert.equal(dialog.open, false);
  assert.equal($('report-apply').disabled, true);
  assert.equal($('report-path').disabled, false);
  assert.match(notices[0], /新报告已启用/);
});

test('an old picker response cannot replace a newer manually entered path', async fixture => {
  const {$, calls} = fixture();
  $('report-button').onclick();
  const selecting = $('report-select').onclick();
  $('report-path').value = 'Manually selected.xlsx';
  $('report-path').oninput();
  calls[0].resolve({path: 'Older selection.xlsx'});
  await selecting;
  assert.equal($('report-path').value, 'Manually selected.xlsx');
  assert.equal($('report-apply').disabled, true);
});

test('a failed apply requires a fresh report preview', async fixture => {
  const {$, dialog, calls} = fixture();
  $('report-button').onclick();
  $('report-path').value = 'Report.xlsx';
  const found = $('report-preview').onclick();
  calls[0].resolve(report('now-stale'));
  await found;
  const apply = $('report-apply').onclick();
  calls[1].reject(Error('报告在预览后发生变化'));
  await assert.rejects(apply, /发生变化/);
  assert.equal(dialog.open, true);
  assert.equal($('report-apply').disabled, true);
  assert.equal($('report-preview').disabled, false);
  await assert.rejects($('report-apply').onclick(), /重新识别/);
  assert.equal(calls.length, 2);
});


test('mapping conflicts alone appear in the approval summary',async fixture=>{
  const {$,calls}=fixture();$('report-button').onclick();
  const pending=$('report-preview').onclick();
  calls[0].resolve(report('conflicts',{changes:{added:0,removed:0,changed:0,mapping_conflicts_added:1,mapping_conflicts_removed:2},
    change_details:{mapping_conflicts_added:[{product:'ME1',reason:'Synthetic'}]}}));
  await pending;
  assert.match($('report-summary').textContent,/款号映射冲突新增 1 条，解除 2 条/);
  assert.match($('report-summary').textContent,/Synthetic/);
});


test('a failed catalog refresh preserves the receipt for an activated report',async fixture=>{
  const {$,dialog,calls,notices}=fixture();$('report-button').onclick();
  const preview=$('report-preview').onclick();calls[0].resolve(report('new'));await preview;
  const apply=$('report-apply').onclick();calls[1].resolve({version:'new'});await new Promise(setImmediate);
  calls[2].reject(Error('read failed'));await apply;
  assert.equal(dialog.open,false);assert.equal($('report-apply').disabled,true);
  assert.match(notices.at(-1),/新报告已启用.*read failed/);
});

const currentDialog = () => dialogFixture(readFileSync(path.join(__dirname, '../app/assets/app-v32.js'), 'utf8'));

nodeTest('picking a single usable sheet activates it once, despite unrelated issue rows', async () => {
  const {$, calls, dialog, notices} = currentDialog();
  $('report-button').onclick();
  const pick = $('report-select').onclick();
  calls[0].resolve({path:'C:/catalog.tsv'});
  await new Promise(setImmediate);
  assert.equal(calls[1].route, '/api/report/preview');
  assert.equal(calls[1].body.path, 'C:/catalog.tsv');
  calls[1].resolve(report('verified', {sheets:[], sheet:null, issues:3, conflicts:1}));
  await new Promise(setImmediate);
  assert.equal(calls[2].route, '/api/report/apply');
  assert.equal(calls[2].body.preview_id, 'verified');
  assert.equal($('report-preview').disabled, true);
  calls[2].resolve({version:'new'});
  await new Promise(setImmediate);
  assert.equal(calls[3].route, '/api/catalog');
  calls[3].resolve({version:'new', products:{}});
  await pick;
  assert.equal(calls.length, 4);
  assert.equal(dialog.open, false);
  assert.match(notices[0], /新报告已启用.*拖入商品文件夹/);
});

nodeTest('multiple sheets or unresolved headers stop auto-activation and expose the field controls', async () => {
  for (const [options, disabled] of [
    [{sheets:['First','Second']}, false],
    [{sheets:[], sheet:null, needs_columns:true, sku_column:null}, true],
    [{sheets:['First'], usable_mappings:0}, true],
  ]) {
    const {$, calls, dialog} = currentDialog();
    $('report-button').onclick();
    const pick = $('report-select').onclick();
    calls[0].resolve({path:'C:/report.xlsx'});
    await new Promise(setImmediate);
    calls[1].resolve(report('selected', options));
    await pick;
    assert.equal(calls.length, 2);
    assert.equal(dialog.open, true);
    assert.equal($('report-options').open, true);
    assert.equal($('report-apply').disabled, disabled);
  }
});

nodeTest('abandoning an automatic preview prevents its delayed reply from activating an older file', async () => {
  const {$, calls} = currentDialog();
  $('report-button').onclick();
  const pick = $('report-select').onclick();
  calls[0].resolve({path:'C:/old.tsv'});
  await new Promise(setImmediate);
  $('report-path').value = 'C:/new.tsv';
  $('report-path').oninput();
  calls[1].resolve(report('outdated', {sheets:[], sheet:null}));
  await pick;
  assert.equal(calls.length, 2);
  assert.equal($('report-apply').disabled, true);
});
