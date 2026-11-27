const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = readFileSync(path.join(__dirname, '../app/assets/addons-v33.js'), 'utf8');

function slotFixture(action, {sharedRoot = 'C:/shared-default', pickedRoot = null} = {}) {
  const elements = new Map(), calls = [];
  const $ = id => {
    if (!elements.has(id)) {
      const listeners = new Map();
      const back = {};
      elements.set(id, {
        open: false, back,
        addEventListener: (name, fn) => listeners.set(name, fn),
        querySelector: selector => selector === '[data-close]' ? back : null,
        querySelectorAll: () => [],
        showModal() { this.open = true; },
        close() { this.open = false; listeners.get('close')?.(); },
      });
    }
    return elements.get(id);
  };
  const plan = {
    session_id: 'imported', preview_id: 'frozen', action,
    colors: ['Red'], slots: ['PT03'], missing: [], asin_count: 1, output_count: 1,
    delivery_root: 'C:/approved/Frozen',
    entries: [{color: 'Red', slot: 'PT03', source: 'C:/synthetic/Red.png', target: 'B000000002.PT03.png'}],
  };
  const view = {
    $, window: {}, S: {session: {session_id: 'different'}, files: [], output_root:'C:/cached-default'},
    render() {}, renderResult() {}, setSession() {}, busy() {}, guarded: fn => fn,
    async flush() {}, scopeQueue: Promise.resolve(), esc: value => String(value ?? ''),
    async chooseOutput() {
      calls.push({route:'chooseOutput'});
      if (!pickedRoot) return false;
      view.S.output_root = sharedRoot = pickedRoot;
      return true;
    },
    async installSession(state) { view.S.session = state; },
    async submitBatch(request, onAccepted) { const result = await request(); onAccepted(); return result; },
    async api(route, body) {
      calls.push({route, body});
      if (route === '/api/settings') return {output_root:sharedRoot};
      if (route === '/api/slot-preview') return {...plan, delivery_root:sharedRoot + '/DEMO'};
      if (route === '/api/slot-from-order') return plan;
      if (route === '/api/session/imported') return {session_id:'imported'};
      if (route === '/api/run') return {session_id:'imported'};
      assert.fail('unexpected request ' + route);
    },
  };
  vm.runInContext(source, vm.createContext(view));
  const order = {format_version:5, kind:'confirmed', task_id:'imported'};
  const input = {value: 'selection.json', files: [{text: async () => JSON.stringify(order)}]};
  return {
    $, calls, view, input, order,
    restore: () => $('import-file').onchange({target: input}),
    preview() {
      $('slot-dialog').showModal();
      $('export-color-mode').value = 'all';
      $('export-slots').querySelectorAll = () => [{value:'PT03'}];
      return $(action === 'images' ? 'slot-images' : 'slot-zip').onclick();
    },
  };
}

test('a new slot preview uses the shared output directory updated since the page opened', async () => {
  const h = slotFixture('package');
  await h.preview();
  assert.deepEqual(h.calls.map(({route}) => route), ['/api/settings','/api/slot-preview']);
  assert.equal(h.calls[1].body.output_root, undefined);
  assert.equal(h.view.S.output_root, 'C:/shared-default');
  assert.equal(h.$('slot-preview-path').textContent, '输出：C:/shared-default/DEMO');
});

test('a new slot preview opens the output picker when the shared default is empty', async () => {
  const h = slotFixture('images', {sharedRoot:null, pickedRoot:'C:/picked'});
  await h.preview();
  assert.deepEqual(h.calls.map(({route}) => route), ['/api/settings','chooseOutput','/api/slot-preview']);
  assert.equal(h.$('slot-preview-path').textContent, '输出：C:/picked/DEMO');

  const canceled = slotFixture('images', {sharedRoot:null});
  await canceled.preview();
  assert.deepEqual(canceled.calls.map(({route}) => route), ['/api/settings','chooseOutput']);
  assert.equal(canceled.$('slot-preview-dialog').open, false);
});

for (const action of ['images','package']) {
  test('restored slot manifest confirms and runs its frozen ' + action + ' preview', async () => {
    const h = slotFixture(action);
    await h.restore();
    assert.deepEqual(h.calls.map(item => item.route), ['/api/slot-from-order','/api/session/imported']);
    assert.deepEqual(JSON.parse(JSON.stringify(h.calls[0].body.order)), h.order);
    assert.equal(h.$('slot-dialog').open, false);
    assert.equal(h.$('slot-preview-dialog').open, true);
    assert.equal(h.$('slot-preview-dialog').back.textContent, '关闭');
    assert.equal(h.$('slot-execute').textContent, action === 'images' ? '确认生成 ASIN 图片' : '确认生成 ZIP');
    assert.match(h.$('slot-preview-path').textContent, /approved\/Frozen/);
    assert.match(h.$('slot-preview-rows').innerHTML, /B000000002\.PT03\.png/);
    assert.equal(h.view.S.output_root, 'C:/cached-default');
    assert.equal(h.input.value, '');

    await h.$('slot-execute').onclick();
    assert.deepEqual(h.calls.map(item => item.route), ['/api/slot-from-order','/api/session/imported','/api/run']);
    assert.equal(h.calls[2].body.preview_id, 'frozen');
    assert.equal(h.$('slot-preview-dialog').open, false);
  });
}

test('closing a restored preview cancels it without offering a rebuilt plan', async () => {
  const h = slotFixture('package');
  await h.restore();
  h.$('slot-preview-dialog').close();
  await h.$('slot-execute').onclick();
  assert.deepEqual(h.calls.map(item => item.route), ['/api/slot-from-order','/api/session/imported']);
  assert.equal(h.$('slot-dialog').open, false);
});
