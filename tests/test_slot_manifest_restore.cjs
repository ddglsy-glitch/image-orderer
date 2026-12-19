const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = readFileSync(path.join(__dirname, '../app/assets/addons-v33.js'), 'utf8');
const baseSource = readFileSync(path.join(__dirname, '../app/assets/app-v32.js'), 'utf8');
const importStart = baseSource.indexOf("$('import-button').onclick");
const baseImport = baseSource.slice(importStart, baseSource.indexOf("$('recent').onclick", importStart));

function slotFixture(action, {sharedRoot = 'C:/shared-default', pickedRoot = null} = {}) {
  const elements = new Map(), calls = [], jsonCalls = [];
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
    $, window: {}, S: {session: {session_id: 'different', revision: 4}, files: [], output_root:'C:/cached-default'},
    DRAFT_REVISION_CONFLICT: '页面数据已过期，请重新载入任务',
    render() {}, renderResult() {}, setSession() {}, busy() {}, notice() {}, guarded: fn => fn,
    async flush() {}, scopeQueue: Promise.resolve(), esc: value => String(value ?? ''),
    async chooseOutput() {
      calls.push({route:'chooseOutput'});
      if (!pickedRoot) return false;
      view.S.output_root = sharedRoot = pickedRoot;
      return true;
    },
    async installSession(state) { view.S.session = state; return true; },
    async submitBatch(request, onAccepted) { const result = await request(); onAccepted(); return result; },
    async apiJson(route, body) {
      jsonCalls.push({route, body});
      return view.api(route, JSON.parse(body));
    },
    async api(route, body) {
      calls.push({route, body});
      if (route === '/api/settings') return {output_root:sharedRoot};
      if (route === '/api/slot-preview') return {...plan, session_id:body.session_id, action:body.action, delivery_root:sharedRoot + '/DEMO'};
      if (route === '/api/slot-from-order') return plan;
      if (route === '/api/session/imported') return {session_id:'imported'};
      if (route === '/api/session/different') return {session_id:'different'};
      if (route === '/api/import') return {session_id:'different'};
      if (route === '/api/run') return {session_id:'imported'};
      assert.fail('unexpected request ' + route);
    },
  };
  const outputGuard = baseSource.slice(baseSource.indexOf('function requireOutputProduct('), baseSource.indexOf('function notice('));
  vm.runInContext(outputGuard + baseImport + source, vm.createContext(view));
  const order = {format_version:5, kind:'confirmed', task_id:'imported'};
  const input = {value: 'selection.json', files: [{text: async () => JSON.stringify(order)}]};
  return {
    $, calls, jsonCalls, view, input, order,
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
  assert.equal(h.calls[1].body.session_id, 'different');
  assert.equal(h.calls[1].body.revision, 4);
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

test('slot SKU review receives the exact requested slots and can cancel or confirm a partial selection', async () => {
  for (const review of [false, 'synthetic-review']) {
    const h = slotFixture('package');
    h.view.window.reviewSkuOutput = async body => {
      assert.equal(body.session_id, 'different');
      assert.equal(body.revision, 4);
      assert.deepEqual(Array.from(body.slots), ['PT03']);
      assert.equal(body.colors, null);
      return review;
    };
    await h.preview();
    if (!review) {
      assert.equal(h.calls.length, 1);
      assert.equal(h.$('slot-preview-dialog').open, false);
    } else {
      assert.equal(h.calls[1].body.review_id, review);
      assert.equal(h.$('slot-preview-dialog').open, true);
    }
  }
});

test('a slot preview uses the local saved revision and ignores a reply for a replaced draft', async () => {
  const h = slotFixture('images');
  const api = h.view.api;
  let reply;
  h.view.api = async (route, body) => {
    if (route !== '/api/slot-preview') return api(route, body);
    assert.equal(body.session_id, 'different');
    assert.equal(body.revision, 5);
    return new Promise(resolve => { reply = resolve; });
  };
  h.view.flush = async () => { h.view.S.session.revision = 5; };
  const pending = h.preview();
  await new Promise(resolve => setImmediate(resolve));
  h.view.S.session = {session_id:'new-draft', revision:0};
  reply({session_id:'different', preview_id:'old-preview'});
  await pending;
  assert.equal(h.$('slot-preview-dialog').open, false);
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

test('Restore opens the picker from the home screen and a v5 manifest loads its own draft', async () => {
  const h = slotFixture('package');
  h.view.S.session = null;
  let picked = false;
  h.$('import-file').click = () => { picked = true; };
  h.$('import-button').onclick();
  assert.equal(picked, true);
  await h.restore();
  assert.equal(h.view.S.session.session_id, 'imported');
  assert.equal(h.$('slot-preview-dialog').open, true);
  assert.match(h.$('slot-preview-path').textContent, /approved\/Frozen/);
  assert.deepEqual(h.calls.map(item => item.route), ['/api/slot-from-order','/api/session/imported']);
});

test('another manifest format still requires an open draft and resets the selected file', async () => {
  const h = slotFixture('images');
  h.view.S.session = null;
  h.input.files = [{text: async () => JSON.stringify({format_version:4, kind:'confirmed'})}];
  await assert.rejects(h.restore(), /请先选择原图片目录/);
  assert.deepEqual(h.calls, []);
  assert.equal(h.input.value, '');
});

for (const format of [3, 4, 5, 6]) {
  test('format ' + format + ' sends Windows file identities without rounding', async () => {
    const h = slotFixture('images');
    const manifest = '{"format_version":'+format+',"files":[{"file_id":[1,202943458208441961]}]}';
    h.input.files = [{text: async () => manifest}];
    await h.restore();
    const request = h.jsonCalls[0];
    assert.equal(request.route, format === 5 ? '/api/slot-from-order' : '/api/import');
    assert.ok(request.body.includes('"order":' + manifest));
    assert.notEqual(JSON.stringify(JSON.parse(manifest)), manifest);
    if (format !== 5) {
      assert.equal(h.calls[0].body.session_id, 'different');
      assert.equal(h.calls[0].body.revision, 4);
    }
  });
}

test('draft restore uses the revision returned by its own pending save', async () => {
  const h = slotFixture('images');
  h.input.files = [{text: async () => '{"format_version":4,"revision":1}'}];
  h.view.flush = async () => { h.view.S.session.revision = 5; };
  await h.restore();
  assert.deepEqual(h.calls.map(({route}) => route), ['/api/import','/api/session/different']);
  assert.equal(h.calls[0].body.revision, 5);
  assert.equal(h.calls[0].body.order.revision, 1);
});

test('draft restore aborts if another draft gets installed while reading the manifest', async () => {
  const h = slotFixture('images');
  let read;
  h.input.files = [{text: () => new Promise(resolve => { read = resolve; })}];
  const pending = h.restore();
  h.view.S.session = {session_id: 'switched', revision: 7};
  read('{"format_version":4}');
  await assert.rejects(pending, /请重新载入任务/);
  assert.deepEqual(h.calls, []);
  assert.equal(h.input.value, '');
});

test('closing a restored preview cancels it without offering a rebuilt plan', async () => {
  const h = slotFixture('package');
  await h.restore();
  h.$('slot-preview-dialog').close();
  await h.$('slot-execute').onclick();
  assert.deepEqual(h.calls.map(item => item.route), ['/api/slot-from-order','/api/session/imported']);
  assert.equal(h.$('slot-dialog').open, false);
});

test('slot images, ZIP, reimported confirmation, and manifest export honor the visible product', async () => {
  for (const action of ['images','package']) {
    const h = slotFixture(action);
    h.view.S.session.product = 'SAVED';
    h.$('sku-input').value = 'CANDIDATE';
    await assert.rejects(h.preview(), /确认款号/);
    assert.deepEqual(h.calls, []);
    await h.restore();
    h.view.S.session.product = 'SAVED';
    h.$('sku-input').value = 'CANDIDATE';
    await assert.rejects(h.$('slot-execute').onclick(), /确认款号/);
    await assert.rejects(h.$('slot-export-order').onclick(), /确认款号/);
    assert.equal(h.calls.some(call=>call.route==='/api/run'),false);
    h.$('sku-input').value = 'SAVED';
    h.view.S.catalog = {reportError:'synthetic missing report'};
    await assert.rejects(h.$('slot-execute').onclick(),/missing report/);
    h.view.S.catalog = {products:{SAVED:{}}};
    await h.$('slot-execute').onclick();
    assert.equal(h.calls.at(-1).route,'/api/run');
  }
});


test('the last slot output choice owns confirmation despite reversed replies and failures',async()=>{
  for(const staleFails of [false,true]){
    const h=slotFixture('images'),pending=new Map(),calls=[];
    const api=h.view.api;h.view.api=async(route,body)=>{
      if(route!=='/api/slot-preview')return api(route,body);
      return new Promise((resolve,reject)=>pending.set(body.action,{resolve,reject,body}));
    };
    const first=h.preview();await new Promise(resolve=>setImmediate(resolve));
    const last=h.$('slot-zip').onclick();await new Promise(resolve=>setImmediate(resolve));
    const reply=async action=>({...await api('/api/slot-preview',pending.get(action).body),preview_id:'chosen-'+action,action});
    pending.get('package').resolve(await reply('package'));await last;
    if(staleFails)pending.get('images').reject(Error('obsolete read failure'));
    else pending.get('images').resolve(await reply('images'));
    await first;
    assert.match(h.$('slot-execute').textContent,/ZIP/);
    h.view.BOOT={token:'synthetic'};h.view.fetch=async(url,options)=>{calls.push([url,JSON.parse(options.body)]);return {ok:true};};
    h.view.saveOrderDownload=()=>{};await h.$('slot-export-order').onclick();
    assert.deepEqual(calls,[['/api/slot-manifest',{preview_id:'chosen-package'}]]);
    await h.$('slot-execute').onclick();assert.equal(h.calls.at(-1).body.preview_id,'chosen-package');
  }
});

test('closing or changing slot choices while saving cancels the earlier action before it can issue a preview',async()=>{
  for(const stop of ['selection','close','switch']){
    const h=slotFixture('images');let ready;
    h.view.flush=()=>new Promise(resolve=>{ready=resolve;});
    const reading=h.preview();
    if(stop==='selection')h.$('export-slots').onchange();
    if(stop==='close'){h.$('slot-dialog').close();h.$('slot-dialog').showModal();}
    if(stop==='switch')h.view.S.session={session_id:'other',revision:4};
    ready();await reading;
    assert.deepEqual(h.calls,[],stop);
    assert.equal(h.$('slot-preview-dialog').open,false);
  }
});

test('a late imported slot receipt or changed owner cannot authorize a different visible draft',async()=>{
  const h=slotFixture('images'),api=h.view.api;let reply;
  h.view.api=async(route,body)=>{
    if(route!=='/api/slot-from-order')return api(route,body);
    await new Promise(resolve=>{reply=resolve;});return api(route,body);
  };
  const reading=h.restore();await new Promise(resolve=>setImmediate(resolve));
  h.view.S.session={session_id:'other',revision:1};reply();
  await assert.rejects(reading,/过期/);
  assert.equal(h.view.S.session.session_id,'other');assert.equal(h.$('slot-preview-dialog').open,false);
  h.view.api=api;await h.restore();assert.equal(h.$('slot-preview-dialog').open,true);
  h.view.S.session={session_id:'other',revision:1};
  await h.$('slot-execute').onclick();assert.equal(h.calls.some(x=>x.route==='/api/run'),false);
  await assert.rejects(h.$('slot-export-order').onclick(),/重新预览/);
});
