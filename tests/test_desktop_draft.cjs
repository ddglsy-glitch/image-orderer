const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const asset = filename => readFileSync(path.join(__dirname, '../app/assets', filename), 'utf8');
test('a launcher tab retains its credential on refresh and a fresh tab starts without it', () => {
  const values = new Map();
  const storage = {setItem: (k, v) => values.set(k, v), getItem: k => values.get(k) ?? null};
  function open(token, sessionStorage) {
    const context = {window: {}, BOOT: {token}, sessionStorage};
    vm.runInNewContext(asset('desktop-session.js'), context);
    return context.BOOT.token;
  }
  assert.equal(open('synthetic-write', storage), 'synthetic-write');
  assert.equal(open(null, storage), 'synthetic-write');
  assert.equal(open(null, {getItem: () => null}), null);
  assert.equal(open('synthetic-write', undefined), 'synthetic-write');
});

test('workspace navigation serializes open and end and honors an explicitly cleared bookmark', async () => {
  const calls = [];
  let releaseFirst;
  const first = new Promise(resolve => { releaseFirst = resolve; });
  const context = {window: {}, BOOT: {token: 'synthetic'}, localStorage: {getItem: () => 'old-port'},
    notice: assert.fail, async fetch(route, options) {
      assert.equal(route, '/api/desktop-session');
      const body = JSON.parse(options.body);
      calls.push(body);
      if (calls.length === 1) await first;
      return {ok: true, json: async () => ({lastSession: body.end ? null : body.session_id})};
    }};
  vm.runInNewContext(asset('desktop-session.js'), context);
  const cursor = context.window.desktopDraft;
  assert.equal(cursor.last('previous-key'), 'old-port');
  cursor.opened('A');
  cursor.opened('A');
  cursor.opened('B');
  const ended = cursor.ended('B');
  await Promise.resolve();
  assert.equal(calls.length, 1);
  releaseFirst();
  await ended;
  assert.deepEqual(calls, [{session_id: 'A', end: false}, {session_id: 'B', end: false}, {session_id: 'B', end: true}]);
  assert.equal(cursor.last('previous-key'), null);
});
const app = asset('app-v32.js');
const section = (from, to) => app.slice(app.indexOf(from), app.indexOf(to, app.indexOf(from)));
const core = [
  section('const S=', 'function notice('),
  section('function outputVersion(', 'function paint('),
  section('let retryStatusEpoch', 'async function finishBatchView('),
  section('async function flush(', 'function recent('),
  section('function setSession(', 'async function openFolder('),
  section('function cardMeta(', 'function colorBoard('),
  section('async function preview(', 'async function pollJob('),
  section('async function chooseOutput(', "$('choose-output').onclick"),
  section("$('result').onclick", 'document.querySelectorAll(\'[data-close]'),
  section("$('boards').addEventListener('error'", 'let switchPreview'),
].join('\n');
const desktop = asset('addons-v34.js');

test('retained 3.1, 3.2 and slot results link to the ZIP version displayed by each window', () => {
  const legacy = asset('app-v31.js');
  const legacyStart = legacy.indexOf('function outputVersion(');
  const legacyResult = legacy.slice(legacyStart, legacy.indexOf('async function preview(', legacyStart));
  const slot = asset('addons-v33.js');
  const start = slot.indexOf('renderResult=function()');
  const slotResult = slot.slice(start, slot.indexOf('function invalidatePrep', start));
  for (const [result, operation] of [[legacyResult,'organize'], [null,'organize'], [null,'export-only']]) {
    const h = fixture(async () => assert.fail('rendering a download should not make a request'));
    vm.runInContext(result ?? section('function renderResult()', 'async function preview('), h.context);
    if (operation === 'export-only') vm.runInContext(slotResult, h.context);
    const displayed = {session_id:'draft', task_id:'old-job', status:'packaged',
      operation, image_count:1, colors:['Red'], slots:['MAIN'],
      zip_files:['C:/synthetic/old-name.zip']};
    const render = (version, unverified = []) => {
      h.S.job = {...displayed, zip_output:version, zip_unverified:unverified};
      h.context.renderResult();
      const markup = h.$('result').innerHTML;
      assert.match(markup, /old-name\.zip · 下载/);
      return markup.match(/href="([^"]+)"/)[1];
    };
    const old = render('C:/synthetic/ZIP-0123456789ab');
    assert.equal(old, '/api/download/old-job/0?version=ZIP-0123456789ab');
    assert.equal(render('C:/synthetic/ZIP-abcdef012345'), '/api/download/old-job/0?version=ZIP-abcdef012345');
    assert.equal(render('C:\\synthetic\\ZIP-恢复 &保留#1'), '/api/download/old-job/0?version=' + encodeURIComponent('ZIP-恢复 &保留#1'));
    assert.equal(render(undefined), '/api/download/old-job/0');
    assert.doesNotMatch(h.$('result').innerHTML, /历史 ZIP 未校验/);
    render(undefined, [0]);
    assert.match(h.$('result').innerHTML, /old-name\.zip · 下载 · 历史 ZIP 未校验<\/a>/);
  }
});

function fixture(api) {
  const elements = new Map();
  const $ = id => {
    if (!elements.has(id)) {
      const handlers = new Map();
      const dialogLabels = {
        p:{textContent:'是否保留当前排图？'},
        h2:{textContent:'放弃尚未保存的排图？'},
        '[data-close]':{textContent:'保留当前排图'},
      };
      elements.set(id, {
        hidden: true, dataset: {}, handlers,
        addEventListener(name, handler) { handlers.set(name, handler); },
        removeEventListener(name, handler) { if (handlers.get(name) === handler) handlers.delete(name); },
        querySelector(selector) {
          return ['draft-discard-dialog','pack-dialog','preview-dialog','slot-preview-dialog'].includes(id) ? dialogLabels[selector] ?? null : null;
        },
        querySelectorAll() { return []; },
        replaceChildren() {},
        showModal() { this.open = true; },
        close(value = '') { this.open = false; this.returnValue = value; handlers.get('close')?.(); },
      });
    }
    return elements.get(id);
  };
  const timers = [], downloads = [], notes = [], loadedImages = [];
  function createElement(kind) {
    if (kind === 'a') return {click() { downloads.push({...this}); }, remove() {}};
    if (kind === 'img') {
      const image = {};
      loadedImages.push(image);
      return image;
    }
    if (kind !== 'template') return {};
    const card = {dataset: {}, isConnected: true, contains(node) { return this.error === node; }, style: {setProperty() {}}, classList: {toggle() {}}};
    const parts = new Map();
    card.querySelector = selector => {
      if (selector === 'img') return card.img;
      if (!parts.has(selector)) parts.set(selector, {});
      return parts.get(selector);
    };
    return {
      content: {firstElementChild: card},
      set innerHTML(markup) {
        card.dataset.file = markup.match(/data-file="([^"]+)"/)[1];
        card.img = !markup.includes('<img ') ? null : {
          tagName: 'IMG',
          closest() { return card; },
          replaceWith(error) {
            card.img = null;
            card.error = error;
            error.replaceWith = image => {card.error = null;card.img = image;};
          },
        };
      },
    };
  }
  let blob;
  class MockURL extends URL {
    static createObjectURL(data) { blob = data; return 'blob:local/synthetic'; }
    static revokeObjectURL() {}
  }
  const context = vm.createContext({
    $, api, AbortController, Blob, esc: value => String(value ?? ''),
    M: {
      clone: rows => rows.map(row => ({...row})), allows: () => true,
      slot: n => n === 1 ? 'MAIN' : 'PT0' + (n - 1),
    },
    guarded: fn => fn,
    paint() {},
    titleOf: entry => entry.source_path.split('/').at(-1),
    busy(value) { $('busy').hidden = !value; },
    render() {}, renderResult() {}, syncCatalog: async () => {}, recent: async () => {},
    initializePage: async () => {}, scopeQueue: Promise.resolve(),
    submitBatch: async request => request(),
    notice: message => notes.push(message),
    localStorage: {setItem() {}, removeItem() {}},
    setTimeout(run, delay) {
      const timer = {run, delay, canceled:false};
      timers.push(timer);
      return timer;
    },
    clearTimeout(timer) { if (timer) timer.canceled = true; },
    document: {
      createElement, body: {append() {}}, addEventListener() {}, querySelectorAll() { return []; },
      querySelector(selector) {
        if (selector === 'dialog[open]') return [...elements.values()].find(el => el.open) || null;
        return null;
      },
    },
    window: {addEventListener() {}, scrollTo() {}},
    URL: MockURL,
    crypto: {randomUUID: () => '11111111-1111-4111-8111-111111111111'},
  });
  vm.runInContext(core, context);
  vm.runInContext(desktop, context);
  return {
    $, context, timers, downloads, notes, loadedImages, getBlob: () => blob, S: vm.runInContext('S', context),
    flush: () => vm.runInContext('flush()', context),
    clickRecent: id => $('recent').onclick({target: {closest: () => ({dataset: {session: id}})}}),
  };
}

const draft = (id = 'draft', revision = 1) => ({
  session_id: id, revision, root: 'C:/synthetic', product: 'DEMO', extra_colors: [],
  visible_job: null, files: [{id: 'one', color: 'Red', position: 1, supported: true,
    source_path: 'C:/synthetic/Red.png', sha256: 'synthetic'}],
});
const tick = () => new Promise(resolve => setImmediate(resolve));

test('current desktop saves and restores the result of swapping a colored extra across boards', async () => {
  const original = {
    ...draft(),
    drag_behavior: 'swap',
    files: [
      {id: 'extra', color: 'Red', position: null, supported: true},
      {id: 'at-slot', color: 'Blue', position: 2, supported: true},
    ],
    scope: {mode: 'colors', colors: ['Red', 'Blue']},
  };
  let restored;
  const h = fixture(async (route, data) => {
    assert.equal(route, '/api/save');
    assert.equal(data.revision, 1);
    assert.equal(data.drag_behavior, 'swap');
    assert.deepEqual(Array.from(data.layout, row => ({...row})), [
      {id: 'extra', color: 'Blue', position: 2},
      {id: 'at-slot', color: 'Red', position: null},
    ]);
    restored = {...original, revision: 2, files: original.files.map((row, index) => ({...row, ...data.layout[index]}))};
    return restored;
  });
  h.context.M = require('../app/assets/order-model-v32.js');
  vm.runInContext(section('function remember()', 'let retryStatusEpoch') +
    section("$('boards').addEventListener('dragstart'", "document.addEventListener('dragend'"), h.context);
  h.context.setSession(original);
  let accepted = false;
  h.$('boards').handlers.get('drop')({
    target: {closest: () => ({dataset: {color: 'Blue', position: '2'}})},
    dataTransfer: {getData: () => 'extra'},
    preventDefault() { accepted = true; },
  });
  assert.equal(accepted, true);
  h.timers.find(timer => timer.delay === 0).run();
  assert.equal(h.S.dirty, 1);
  await h.flush();
  assert.equal(h.$('save-state').textContent, '草稿已保存到本机');

  h.context.setSession(restored);
  assert.equal(h.S.drag_behavior, 'swap');
  assert.equal(h.S.history.length, 0);
  assert.equal(h.S.files.find(row => row.id === 'at-slot').color, 'Red');
  assert.equal(h.S.files.find(row => row.id === 'at-slot').position, null);
});

test('selected empty colors stay available for editing without appearing in export colors', () => {
  const h = fixture(async () => assert.fail('rendering the scope should not make a request'));
  h.context.M.aliasKey = color => color.toLowerCase();
  h.context.M.sameColor = (left, right) => h.context.M.aliasKey(left) === h.context.M.aliasKey(right);
  vm.runInContext(section('function productColors()', 'function colorRows(') +
    section('function renderScope()', 'let scopeQueue='), h.context);
  h.S.scope = {mode:'colors', colors:['Red','Blue']};
  h.S.files = [{color:'Blue'}, {color:'Blue'}, {color:'Green'}];
  assert.equal(h.context.layoutColors().join(','), 'Blue,Green,Red');
  assert.equal(h.context.palette().join(','), 'Blue,Green,Red');
  assert.equal(h.context.actualColors().join(','), 'Blue,Green');
  h.context.renderScope();
  assert.match(h.$('scope-colors').innerHTML, /data-scope-color="Red" checked/);
  h.S.scope = {mode:'all', colors:[]};
  h.context.renderScope();
  assert.equal(h.context.layoutColors().join(','), 'Blue,Green');
  assert.doesNotMatch(h.$('scope-colors').innerHTML, /data-scope-color="Red"/);
});

test('scope offers empty draft and current-product colors while slot exports require images',()=>{
  const h=fixture(async route=>assert.fail(route));
  h.context.M.aliasKey=c=>String(c||'').toLowerCase();
  h.context.M.sameColor=(a,b)=>h.context.M.aliasKey(a)===h.context.M.aliasKey(b);
  vm.runInContext(section('function productColors()', 'function colorRows(')+section('function renderScope()', 'let scopeQueue='),h.context);
  h.S.session={product:'DEMO'};
  h.S.catalog={products:{DEMO:{colors:{Red:[],Blue:[]}},OTHER:{colors:{Silver:[]}}},all_colors:['Scarlet','Silver']};
  h.S.files=[{color:'Red'}];h.S.extra=['Custom'];h.S.scope={mode:'colors',colors:['Red']};
  h.context.renderScope();
  for(const label of ['Red','Blue','Custom'])assert.ok(h.$('scope-colors').innerHTML.includes('data-scope-color="'+label+'"'),label);
  assert.doesNotMatch(h.$('scope-colors').innerHTML,/Silver|Scarlet/);
  assert.deepEqual([...h.context.actualColors()],['Red']);
  assert.deepEqual([...h.context.layoutColors()],['Red']);
});

test('a revision conflict retains the layout, permits backup, and requires consent to leave', async () => {
  const requests = [];
  let latestAvailable = false;
  const h = fixture(async (route, body) => {
    requests.push({route, body});
    if (route === '/api/save') throw Error('页面数据已过期，请重新载入任务');
    if (route === '/api/session/draft' && latestAvailable) return draft('draft', 2);
    if (route === '/api/session/other') return draft('other', 1);
    throw Error('synthetic draft unavailable');
  });
  h.context.setSession(draft());
  h.S.files[0].position = 2;
  h.S.dirty++;
  await assert.rejects(h.flush(), /页面数据已过期/);
  assert.equal(h.S.working, true);
  assert.equal(h.$('draft-save-conflict').hidden, false);
  assert.equal(h.$('draft-backup').hidden, false);
  assert.equal(h.S.files[0].position, 2);

  await h.$('draft-backup').onclick();
  assert.match(h.downloads[0].download, /未保存排图-查看备份\.json$/);
  const backup = JSON.parse(await h.getBlob().text());
  assert.equal(backup.format, 'glassbox-layout-reference');
  assert.deepEqual(backup.files, [{source_path:'C:/synthetic/Red.png', color:'Red', slot:'PT01'}]);
  assert.equal(backup.draft_revision, 1);

  let navigation = h.clickRecent('other');
  await tick();
  assert.equal(h.$('draft-discard-dialog').open, true);
  h.$('draft-discard-dialog').close();
  await navigation;
  assert.equal(h.S.session.session_id, 'draft');
  assert.equal(h.S.dirty, 1);
  assert.equal(h.S.files[0].position, 2);
  assert.deepEqual(requests.map(request => request.route), ['/api/save']);

  navigation = h.$('draft-reload').onclick();
  const failedReload = assert.rejects(navigation, /draft unavailable/);
  await tick();
  h.$('draft-discard-confirm').onclick();
  await failedReload;
  assert.equal(h.S.files[0].position, 2);
  assert.equal(h.S.dirty, 1);

  latestAvailable = true;
  navigation = h.$('draft-reload').onclick();
  await tick();
  h.$('draft-discard-confirm').onclick();
  await navigation;
  assert.equal(h.S.session.revision, 2);
  assert.equal(h.S.files[0].position, 1);
  assert.equal(h.S.working, false);
  assert.equal(h.$('draft-save-conflict').hidden, true);
  assert.deepEqual(requests.map(request => request.route), ['/api/save','/api/session/draft','/api/session/draft']);
});

test('confirming a switch opens the chosen draft without resending the rejected save', async () => {
  const requests = [];
  const h = fixture(async (route, body) => {
    requests.push({route, body});
    if (route === '/api/save') throw Error('页面数据已过期，请重新载入任务');
    assert.equal(route, '/api/session/other');
    return draft('other', 2);
  });
  h.context.setSession(draft());
  h.S.files[0].position = 2;
  h.S.dirty++;
  const switchDraft = h.clickRecent('other');
  await tick();
  h.$('draft-discard-confirm').onclick();
  await switchDraft;
  assert.equal(h.S.session.session_id, 'other');
  assert.equal(h.S.saved, h.S.dirty);
  assert.deepEqual(requests.map(request => request.route), ['/api/save','/api/session/other']);
  assert.equal(requests[0].body.revision, 1);
});

test('opening a different folder requests consent before preparing the new task', async () => {
  const routes = [];
  const h = fixture(async (route, body) => {
    routes.push(route);
    if (route === '/api/save') throw Error('页面数据已过期，请重新载入任务');
    if (route === '/api/drop/preview') {
      assert.equal(body.session_id, undefined);
      assert.equal(body.paths[0], 'C:/other');
      return {kind:'open', preview_id:'open-other'};
    }
    if (route === '/api/drop/apply') return {session:draft('other', 1), added_count:1};
    assert.equal(route, '/api/recent?details=1');
    return [];
  });
  h.context.setSession(draft());
  h.S.files[0].position = 2;
  h.S.dirty++;
  h.$('input-path').value = 'C:/other';
  let navigation = h.$('open-path').onclick();
  await tick();
  h.$('draft-discard-dialog').close();
  await navigation;
  assert.deepEqual(routes, ['/api/save']);
  assert.equal(h.S.files[0].position, 2);

  navigation = h.$('open-path').onclick();
  await tick();
  h.$('draft-discard-confirm').onclick();
  await navigation;
  assert.equal(h.S.session.session_id, 'other');
  assert.deepEqual(routes, ['/api/save','/api/drop/preview','/api/drop/apply','/api/recent?details=1']);
});

test('ending a conflicting draft retains changes when canceled and accurately reports a confirmed exit', async () => {
  const h = fixture(async route => {
    if (route === '/api/save') throw Error('页面数据已过期，请重新载入任务');
    assert.equal(route, '/api/recent?details=1');
    return [];
  });
  h.context.setSession(draft());
  h.S.files[0].position = 2;
  h.S.dirty++;
  let leave = h.$('end-session').onclick();
  await tick();
  h.$('draft-discard-dialog').close();
  await leave;
  assert.equal(h.S.files[0].position, 2);

  leave = h.$('end-session').onclick();
  await tick();
  h.$('draft-discard-confirm').onclick();
  await leave;
  assert.equal(h.S.session, null);
  assert.match(h.notes.at(-1), /本次已结束/);
  assert.equal(h.$('draft-save-conflict').hidden, true);
});

test('ending a saved draft releases navigation even while the recent list is unavailable', async () => {
  let rejectList, warning;
  const ended = [];
  const h = fixture(async route => {
    assert.equal(route, '/api/recent?details=1');
    return new Promise((resolve, reject) => { rejectList = reject; });
  });
  h.context.window.desktopDraft = {ended: async id => ended.push(id)};
  const list = h.$('recent');
  list.innerHTML = 'existing drafts';
  list.querySelector = () => warning;
  list.append = item => { warning = item; };
  h.context.setSession(draft());
  const leaving = h.$('end-session').onclick();
  await tick();
  assert.deepEqual(ended, ['draft']);
  assert.equal(h.S.session, null);
  assert.equal(h.context.mayReceiveDrop(), true);
  assert.match(h.notes.at(-1), /本次已保存/);
  rejectList(Error('temporary list failure'));
  await leaving;
  await tick();
  assert.equal(list.innerHTML, 'existing drafts');
  assert.match(warning.textContent, /最近任务暂未刷新.*temporary list failure/);
  assert.match(h.notes.at(-1), /本次已保存/);
});

test('a completed batch unlocks the draft and keeps its own failure while the recent list is unavailable', async () => {
  let rejectRecent, warning;
  const latest = draft();
  const h = fixture(async route => {
    if (route === '/api/session/draft') return latest;
    if (route === '/api/recent?details=1') return new Promise((_, reject) => { rejectRecent = reject; });
    assert.fail('Unexpected request ' + route);
  });
  h.$('recent').innerHTML = 'previous drafts';
  h.$('recent').append = node => { warning = node; };
  h.context.setSession(draft());
  vm.runInContext(section('function renderResult()', 'async function preview(') +
    section('async function finishBatchView(', 'async function flush(') +
    section('async function pollJob(', 'async function execute('), h.context);
  h.context.job = {task_id:'failed',session_id:'draft',status:'package-failed',error:'synthetic archive error'};
  const completion = vm.runInContext('submitBatch(() => Promise.resolve(job))', h.context);
  const result = completion.then(() => null, error => error.message);
  await tick();
  assert.equal(typeof rejectRecent, 'function');
  const lockedWhileRefreshing = h.S.working;
  rejectRecent(Error('temporary history error'));
  const submissionError = await result;
  await tick();
  assert.equal(lockedWhileRefreshing, false);
  assert.equal(submissionError, null);
  assert.match(h.$('result').innerHTML, /synthetic archive error/);
  assert.equal(h.$('recent').innerHTML, 'previous drafts');
  assert.match(warning.textContent, /最近任务暂未刷新.*temporary history error/);
});

function nativeClose(h) {
  const messages = [];
  h.context.closeBridge = {
    postMessage(message) { messages.push(JSON.parse(JSON.stringify(message))); },
  };
  return {
    messages,
    request(id) {
      h.context.closeId = id;
      return vm.runInContext('requestNativeClose(closeId, closeBridge)', h.context);
    },
    cancel(id) {
      h.context.closeId = id;
      vm.runInContext('cancelNativeClose(closeId)', h.context);
    },
    expireSave() {
      const timer = h.timers.findLast(timer => timer.delay === 10000 && !timer.canceled);
      assert.ok(timer, 'native close has an active save timer');
      timer.run();
    },
  };
}

test('native close settles queued edits, waits for the save response, and ignores a repeated request', async () => {
  let save, scopeDone;
  const h = fixture((route, body) => {
    assert.equal(route, '/api/save');
    assert.equal(body.layout[0].position, 2);
    assert.equal(save, undefined);
    return new Promise(resolve => { save = resolve; });
  });
  h.context.setSession(draft());
  h.context.scopeQueue = new Promise(resolve => { scopeDone = resolve; });
  const close = nativeClose(h);
  const pending = close.request('first');
  await close.request('repeat');
  assert.deepEqual(close.messages, [{kind:'glassbox-close-started', request_id:'first'}]);
  assert.equal(save, undefined);
  h.S.files[0].position = 2;
  h.S.dirty++;
  scopeDone();
  await tick();
  assert.equal(h.$('busy').hidden, false);
  assert.equal(close.messages.length, 1);
  assert.equal(h.S.saved, 0);

  save(draft('draft', 2));
  await pending;
  assert.deepEqual(close.messages.at(-1), {kind:'glassbox-close-result', request_id:'first', approved:true});
  assert.equal(h.S.saved, h.S.dirty);
  assert.equal(h.$('busy').hidden, false);
});

test('desktop Exit uses the same close path as X and a read-only preview can stay open', async () => {
  const h = fixture(async () => assert.fail('the last window stops the service after it actually closes'));
  const close = nativeClose(h);
  h.context.window.GLASSBOX_WINDOW_ID = 'a'.repeat(32);
  h.context.window.chrome = {webview:h.context.closeBridge};
  await h.$('exit-button').onclick();
  assert.deepEqual(close.messages, [{kind:'glassbox-exit-requested'}]);
  h.$('preview-dialog').showModal();
  await close.request('preview');
  assert.deepEqual(close.messages.at(-1), {kind:'glassbox-close-result',request_id:'preview',approved:true});
});

test('one close waits for active work, then finishes without a second click', async () => {
  for (const phase of ['organize','liquidation','drop']) {
    const h = fixture(async () => assert.fail('unexpected request'));
    const close = nativeClose(h);
    function running(on) {
      if (phase === 'organize') h.S.working = on;
      if (phase === 'drop') vm.runInContext('nativeDrop.busy = ' + on, h.context);
      if (phase === 'liquidation') {
        h.$('liquidation-dialog').open = true;
        h.$('liquidation-status').hidden = !on;
      }
    }
    running(true);
    const pending = close.request(phase);
    await tick();
    assert.ok(h.$('exit-wait-dialog').open);
    await close.request('duplicate');
    assert.equal(close.messages.at(-1).kind, 'glassbox-close-choice');
    running(false);
    h.timers.findLast(timer => timer.delay === 150).run();
    await pending;
    assert.equal(h.$('exit-wait-dialog').open, false);
    assert.deepEqual(close.messages.at(-1), {kind:'glassbox-close-result',request_id:phase,approved:true});
  }
});

test('canceling a delayed exit leaves the running task alone', async () => {
  const h = fixture(async () => assert.fail('unexpected request'));
  const close = nativeClose(h);
  h.S.working = true;
  const pending = close.request('during-work');
  h.$('exit-wait-dialog').close();
  h.timers.findLast(timer => timer.delay === 150).run();
  await pending;
  assert.equal(h.S.working, true);
  assert.equal(close.messages.at(-1).approved, false);
  h.S.working = false;
  await close.request('finished');
  assert.equal(close.messages.at(-1).approved, true);
});

test('a failed batch or ZIP generation cancels a queued exit and preserves the error', async () => {
  for (const kind of ['batch','liquidation']) {
    const h = fixture(async () => assert.fail('unexpected request'));
    const close = nativeClose(h);
    if (kind === 'batch') h.S.working = true;
    else {
      h.$('liquidation-dialog').showModal();
      h.$('liquidation-status').hidden = false;
    }
    const pending = close.request(kind);
    assert.ok(h.$('exit-wait-dialog').open);
    if (kind === 'batch') {
      h.S.job = {status:'package-failed'};
      h.S.working = false;
    } else {
      h.$('liquidation-error').hidden = false;
      h.$('liquidation-status').hidden = true;
    }
    h.timers.findLast(timer => timer.delay === 150).run();
    await pending;
    assert.equal(close.messages.at(-1).approved, false);
    if (kind === 'liquidation') assert.ok(h.$('liquidation-dialog').open);
  }
});

test('closing during automatic report recognition waits for activation or keeps the failed selection', async () => {
  for (const success of [false, true]) {
    let finish;
    const h = fixture(async route => {
      if (route === '/api/select') return {path:'report.txt'};
      if (route === '/api/report/preview') return new Promise(resolve => { finish = resolve; });
      if (route === '/api/report/apply') return {version:'v2'};
      if (route === '/api/catalog') return {version:'v2'};
      assert.fail(route);
    });
    vm.runInContext(section('const reportDialog =', "$('switch-catalog').onclick"), h.context);
    h.$('report-button').onclick();
    const select = h.$('report-select').onclick();
    await tick();
    const close = nativeClose(h);
    const pending = close.request('import');
    assert.ok(h.$('exit-wait-dialog').open);
    finish({source_name:'report.txt', preview_id:'id', headers:['SKU','ASIN'], sheets:[], sku_column:0,
            asin_column:1, records:2, products:1, usable_mappings:success ? 1 : 0,
            changes:{added:1,removed:0,changed:0},change_details:{}});
    await select;
    h.timers.findLast(timer => timer.delay === 150).run();
    await pending;
    assert.equal(close.messages.at(-1).approved, success);
    assert.equal(h.$('report-dialog').open, !success);
  }
});

test('closing distinguishes pending ASIN edits from a passive review', async () => {
  for (const kind of ['sku','liquidation','product']) {
    const h = fixture(async () => assert.fail('unexpected request'));
    const close = nativeClose(h);
    h.context.setSession(draft());
    if (kind === 'sku') {
      h.$('sku-review-dialog').showModal();
      h.$('sku-review-dialog').dataset.edited = 'true';
    } else if (kind === 'liquidation') {
      h.$('liquidation-dialog').showModal();
      h.$('liquidation-setup').hidden = false;
      h.$('liquidation-input').value = 'B000000001';
    } else h.$('sku-input').value = 'OTHER';
    const pending = close.request(kind);
    const choice = h.$('draft-discard-dialog');
    assert.ok(choice.open);
    choice.close();
    await pending;
    assert.equal(close.messages.at(-1).approved, false);
    const accepted = close.request('discard');
    choice.close('discard');
    await accepted;
    assert.equal(close.messages.at(-1).approved, true);
  }
});

test('native close offers to keep or explicitly discard unsaved layout after a fast save failure', async () => {
  let saves = 0;
  const h = fixture(async (route, body) => {
    assert.equal(route, '/api/save');
    assert.equal(body.layout[0].position, 2);
    saves++;
    throw Error('synthetic save failure');
  });
  h.context.setSession(draft());
  h.S.files[0].position = 2;
  h.S.dirty++;
  const close = nativeClose(h);
  const first = close.request('first');
  await tick();
  const dialog = h.$('draft-discard-dialog');
  assert.equal(dialog.open, true);
  assert.match(dialog.querySelector('p').textContent, /保存失败（synthetic save failure）/);
  assert.deepEqual(close.messages.at(-1), {kind:'glassbox-close-choice', request_id:'first'});
  await close.request('repeat');
  assert.equal(saves, 1);
  dialog.close();
  await first;
  assert.deepEqual(close.messages.at(-1), {kind:'glassbox-close-result', request_id:'first', approved:false});
  assert.equal(h.S.files[0].position, 2);
  assert.equal(h.S.dirty, 1);
  assert.equal(h.S.saved, 0);
  assert.equal(h.$('busy').hidden, true);
  assert.equal(h.S.working, false);

  const next = close.request('retry');
  await tick();
  assert.equal(dialog.open, true);
  assert.deepEqual(close.messages.at(-1), {kind:'glassbox-close-choice', request_id:'retry'});
  h.$('draft-discard-confirm').onclick();
  await next;
  assert.deepEqual(close.messages.at(-1), {kind:'glassbox-close-result', request_id:'retry', approved:true});
  assert.equal(saves, 2);
});

test('after a close timeout, a late save keeps the window open until a fresh request', async () => {
  let finishSave, saves = 0;
  const h = fixture((route, body) => {
    assert.equal(route, '/api/save');
    assert.equal(body.layout[0].position, 2);
    saves++;
    return new Promise(resolve => { finishSave = resolve; });
  });
  h.context.setSession(draft());
  h.S.files[0].position = 2;
  h.S.dirty++;
  const close = nativeClose(h);
  const pending = close.request('timed-out');
  await tick();
  close.expireSave();
  await tick();
  assert.equal(h.$('draft-discard-dialog').open, true);
  assert.deepEqual(close.messages.at(-1), {kind:'glassbox-close-choice', request_id:'timed-out'});
  assert.equal(h.S.files[0].position, 2);

  finishSave(draft('draft', 2));
  await tick();
  assert.equal(h.S.saved, h.S.dirty);
  assert.equal(h.$('draft-discard-dialog').open, true);
  assert.equal(close.messages.length, 2);
  h.$('draft-discard-dialog').close();
  await pending;
  assert.deepEqual(close.messages.at(-1), {kind:'glassbox-close-result', request_id:'timed-out', approved:false});
  assert.equal(h.S.working, false);

  await close.request('after-save');
  assert.deepEqual(close.messages.at(-1), {kind:'glassbox-close-result', request_id:'after-save', approved:true});
  assert.equal(saves, 1);
});

test('repeated native close can explicitly discard a stalled save without sending a second save', async () => {
  let finishSave, saves = 0;
  const h = fixture(route => {
    assert.equal(route, '/api/save');
    saves++;
    return new Promise(resolve => { finishSave = resolve; });
  });
  h.context.setSession(draft());
  h.S.files[0].position = 2;
  h.S.dirty++;
  const close = nativeClose(h);
  const first = close.request('first');
  await tick();
  close.expireSave();
  await tick();
  h.$('draft-discard-dialog').close();
  await first;
  assert.deepEqual(close.messages.at(-1), {kind:'glassbox-close-result', request_id:'first', approved:false});
  assert.equal(h.S.saved, 0);
  assert.equal(h.S.files[0].position, 2);

  const next = close.request('discard');
  await tick();
  assert.equal(h.$('draft-discard-dialog').open, true);
  h.$('draft-discard-confirm').onclick();
  await next;
  assert.deepEqual(close.messages.at(-1), {kind:'glassbox-close-result', request_id:'discard', approved:true});
  assert.equal(saves, 1);
  finishSave(draft('draft', 2));
  await tick();
  assert.equal(close.messages.length, 6);
});

test('a host-canceled native close sends no result and ignores stale cancellation of a fresh request', async () => {
  let finishSave, saves = 0;
  const h = fixture(route => {
    assert.equal(route, '/api/save');
    saves++;
    return new Promise(resolve => { finishSave = resolve; });
  });
  h.context.setSession(draft());
  h.S.files[0].position = 2;
  h.S.dirty++;
  const close = nativeClose(h);
  const first = close.request('expired-host');
  await tick();
  close.cancel('expired-host');
  await first;
  assert.deepEqual(close.messages, [{kind:'glassbox-close-started', request_id:'expired-host'}]);

  const next = close.request('current');
  await tick();
  close.cancel('expired-host');
  finishSave(draft('draft', 2));
  await next;
  assert.deepEqual(close.messages, [
    {kind:'glassbox-close-started', request_id:'expired-host'},
    {kind:'glassbox-close-started', request_id:'current'},
    {kind:'glassbox-close-result', request_id:'current', approved:true},
  ]);
  assert.equal(saves, 1);
});

test('native close asks before discarding a conflicting layout and keeps it when canceled', async () => {
  let saves = 0;
  const h = fixture(async route => {
    assert.equal(route, '/api/save');
    saves++;
    throw Error('页面数据已过期，请重新载入任务');
  });
  h.context.setSession(draft());
  h.S.files[0].position = 2;
  h.S.dirty++;
  const close = nativeClose(h);
  let pending = close.request('first');
  await tick();
  assert.equal(h.$('draft-discard-dialog').open, true);
  assert.deepEqual(close.messages.at(-1), {kind:'glassbox-close-choice', request_id:'first'});
  h.$('draft-discard-dialog').close();
  await pending;
  assert.deepEqual(close.messages.at(-1), {kind:'glassbox-close-result', request_id:'first', approved:false});
  assert.equal(h.S.files[0].position, 2);
  assert.equal(h.$('busy').hidden, true);

  pending = close.request('second');
  await tick();
  h.$('draft-discard-confirm').onclick();
  await pending;
  assert.deepEqual(close.messages.at(-1), {kind:'glassbox-close-result', request_id:'second', approved:true});
  assert.equal(saves, 1);
});

test('native close waits for page Exit to receive the shutdown confirmation and then skips a second save', async () => {
  const routes = [];
  let save, stopped;
  const h = fixture(route => {
    routes.push(route);
    if (route === '/api/save') return new Promise(resolve => { save = resolve; });
    assert.equal(route, '/api/exit');
    return new Promise(resolve => { stopped = resolve; });
  });
  h.context.setSession(draft());
  h.S.files[0].position = 2;
  h.S.dirty++;
  const exit = h.$('exit-button').onclick();
  await tick();
  const close = nativeClose(h);
  await close.request('while-saving');
  assert.deepEqual(close.messages.at(-1), {kind:'glassbox-close-result', request_id:'while-saving', approved:false});
  assert.deepEqual(routes, ['/api/save']);

  save(draft('draft', 2));
  await tick();
  assert.deepEqual(routes, ['/api/save','/api/exit']);
  await close.request('while-stopping');
  assert.deepEqual(close.messages.at(-1), {kind:'glassbox-close-result', request_id:'while-stopping', approved:false});

  stopped({status:'stopping'});
  await exit;
  assert.equal(h.$('busy').hidden, false);
  assert.equal(h.S.working, true);
  await close.request('after-stopping');
  assert.deepEqual(close.messages.at(-1), {kind:'glassbox-close-result', request_id:'after-stopping', approved:true});
  assert.deepEqual(routes, ['/api/save','/api/exit']);
});

test('a page Exit with a stalled save offers the same native close choice and abandons the shutdown request', async () => {
  let finishSave;
  const calls = [];
  const h = fixture((route, body) => {
    calls.push(route);
    assert.equal(route, '/api/save');
    assert.equal(body.layout[0].position, 2);
    return new Promise(resolve => { finishSave = resolve; });
  });
  h.context.setSession(draft());
  h.S.files[0].position = 2;
  h.S.dirty++;
  const exit = h.$('exit-button').onclick();
  const close = nativeClose(h);
  await tick();
  close.expireSave();
  await exit;

  const first = close.request('keep-pending-save');
  await tick();
  const dialog = h.$('draft-discard-dialog');
  assert.equal(dialog.open, true);
  assert.match(dialog.querySelector('p').textContent, /保存尚未收到回执/);
  assert.deepEqual(close.messages.at(-1), {kind:'glassbox-close-choice', request_id:'keep-pending-save'});
  dialog.close();
  await first;
  assert.deepEqual(close.messages.at(-1), {kind:'glassbox-close-result', request_id:'keep-pending-save', approved:false});
  assert.equal(h.S.saved, 0);
  assert.equal(h.S.files[0].position, 2);

  const second = close.request('leave-pending-save');
  await tick();
  assert.equal(dialog.open, true);
  h.$('draft-discard-confirm').onclick();
  await second;
  assert.deepEqual(close.messages.at(-1), {kind:'glassbox-close-result', request_id:'leave-pending-save', approved:true});
  finishSave(draft('draft', 2));
  await tick();
  assert.deepEqual(calls, ['/api/save']);
  assert.equal(close.messages.length, 6);
});

test('a stalled service Exit offers an explicit close without resaving or treating a late receipt as consent', async () => {
  let stopService;
  const calls = [];
  const h = fixture(route => {
    calls.push(route);
    if (route === '/api/save') return draft('draft', 2);
    assert.equal(route, '/api/exit');
    return new Promise(resolve => { stopService = resolve; });
  });
  h.context.setSession(draft());
  h.S.files[0].position = 2;
  h.S.dirty++;
  const exit = h.$('exit-button').onclick();
  await tick();
  const close = nativeClose(h);
  close.expireSave();
  const pending = close.request('keep-after-exit-timeout');
  await tick();
  const dialog = h.$('draft-discard-dialog');
  assert.equal(dialog.open, true);
  assert.match(dialog.querySelector('p').textContent, /当前排图已保存/);
  assert.equal(dialog.querySelector('h2').textContent, '退出本机服务尚未确认');
  assert.equal(dialog.querySelector('[data-close]').textContent, '继续等待');
  assert.equal(h.$('draft-discard-confirm').textContent, '关闭窗口');
  assert.deepEqual(close.messages.at(-1), {kind:'glassbox-close-choice', request_id:'keep-after-exit-timeout'});
  stopService({status:'stopping'});
  await exit;
  assert.equal(dialog.open, true);
  assert.equal(close.messages.length, 2);
  dialog.close();
  await pending;
  assert.deepEqual(close.messages.at(-1), {kind:'glassbox-close-result', request_id:'keep-after-exit-timeout', approved:false});
  assert.equal(dialog.querySelector('h2').textContent, '放弃尚未保存的排图？');
  await close.request('fresh-after-confirmation');
  assert.deepEqual(close.messages.at(-1), {kind:'glassbox-close-result', request_id:'fresh-after-confirmation', approved:true});
  assert.deepEqual(calls, ['/api/save', '/api/exit']);
});

test('a timed-out Exit does not authorize future loss of unsaved edits', async () => {
  const routes = [];
  const h = fixture(async route => {
    routes.push(route);
    if (route === '/api/exit') throw Error('synthetic Exit timeout');
    assert.equal(route, '/api/save');
    throw Error('synthetic save timeout');
  });
  h.context.setSession(draft());
  await assert.rejects(h.$('exit-button').onclick(), /Exit timeout/);
  assert.equal(h.$('busy').hidden, true);
  assert.equal(h.S.working, false);

  h.S.files[0].position = 2;
  h.S.dirty++;
  await assert.rejects(h.$('exit-button').onclick(), /save timeout/);
  const close = nativeClose(h);
  const pending = close.request('after-timeout');
  await tick();
  assert.equal(h.$('draft-discard-dialog').open, true);
  assert.deepEqual(close.messages.at(-1), {kind:'glassbox-close-choice', request_id:'after-timeout'});
  h.$('draft-discard-dialog').close();
  await pending;
  assert.deepEqual(close.messages.at(-1), {kind:'glassbox-close-result', request_id:'after-timeout', approved:false});
  assert.equal(h.S.files[0].position, 2);
  assert.equal(h.S.dirty, 1);
  assert.deepEqual(routes, ['/api/exit','/api/save','/api/save']);
});

test('desktop Exit identifies only its own window and can close that window after a shared-service refusal', async () => {
  const requests = [];
  const id = 'b'.repeat(32);
  const h = fixture(async (route, body) => {
    requests.push(route);
    assert.equal(route, '/api/exit');
    assert.equal(body.window_id, id);
    throw Error('还有其他图序窗口在使用后台');
  });
  h.context.window.GLASSBOX_WINDOW_ID = id;
  h.context.setSession(draft());
  await assert.rejects(h.$('exit-button').onclick(), /其他图序窗口/);
  assert.equal(h.S.working, false);
  assert.equal(h.$('busy').hidden, true);
  const close = nativeClose(h);
  await close.request('this-window');
  assert.deepEqual(close.messages.at(-1), {kind:'glassbox-close-result', request_id:'this-window', approved:true});
  assert.deepEqual(requests, ['/api/exit']);
});

test('preview and export wait for the requested color selection, including either save failure', async () => {
  for (const failedAttempt of [1, 2]) {
    let saves = 0, revision = 1;
    const plans = [];
    const h = fixture(async (route, body) => {
      if (route === '/api/save') {
        if (++saves === failedAttempt) throw Error('草稿暂时无法写入');
        return {revision:++revision, content_revision:revision};
      }
      if (route === '/api/preview') {
        plans.push(body.scope);
        throw Error('已收到合成预览');
      }
      assert.fail('Unexpected request ' + route);
    });
    h.context.setSession(draft());
    h.S.files.push({...h.S.files[0], id:'blue', color:'Blue'});
    h.S.dirty = 1;
    h.context.palette = () => ['Red','Blue'];
    h.context.colorRows = color => h.S.files.filter(f => f.color === color);
    h.context.M.sameColor = (a,b) => a === b;
    h.context.changed = () => { h.S.dirty++; };
    let downloads = 0;
    h.context.fetch = () => { downloads++; throw Error('Unexpected export'); };
    vm.runInContext(section('let scopeQueue=', "$('scope-mode').onchange"), h.context);
    vm.runInContext(section('async function saveOrderDownload(', 'function library('), h.context);
    const selection = {mode:'colors', colors:['Red']};
    await Promise.all([
      assert.rejects(h.context.setScope(selection), /草稿暂时无法写入/),
      assert.rejects(h.context.preview('organize'), /草稿暂时无法写入/),
      assert.rejects(h.context.downloadOrder(false), /草稿暂时无法写入/),
    ]);
    assert.equal(plans.length, 0);
    assert.equal(downloads, 0);
    assert.equal(h.S.scope.mode, failedAttempt === 1 ? 'all' : 'colors');
    await h.context.setScope(selection);
    await assert.rejects(h.context.preview('organize'), /已收到合成预览/);
    assert.deepEqual(plans, [selection]);
  }
});

test('ordinary output preview uses the CLI shared default set after the page loaded', async () => {
  const routes = [];
  const h = fixture((route, body) => {
    routes.push(route);
    if (route === '/api/settings') return {output_root:'C:/shared-from-cli'};
    assert.equal(route, '/api/preview');
    assert.equal(body.output_root, undefined);
    assert.equal(body.action, 'images');
    assert.equal(body.session_id, 'draft');
    assert.equal(body.revision, 1);
    return {delivery_root:'C:/shared-from-cli/DEMO'};
  });
  h.context.setSession(draft());
  h.context.window.drawOrganizePreview34 = () => {};
  h.S.output_root = null;
  await h.context.preview('images');
  assert.deepEqual(routes, ['/api/settings', '/api/preview']);
  assert.equal(h.S.output_root, 'C:/shared-from-cli');
  assert.equal(h.S.preview.delivery_root, 'C:/shared-from-cli/DEMO');
  assert.equal(h.$('preview-dialog').open, true);
});

test('ordinary output opens the picker only if the fresh shared default is absent', async () => {
  const routes = [];
  const h = fixture((route, body) => {
    routes.push(route);
    if (route === '/api/settings') return {output_root:null};
    assert.equal(route, '/api/select');
    assert.equal(body.kind, 'output');
    return {path:null};
  });
  h.context.setSession(draft());
  h.S.output_root = 'C:/old-cached-setting';
  await h.context.preview('package');
  assert.deepEqual(routes, ['/api/settings', '/api/select']);
  assert.equal(h.S.output_root, null);
  assert.equal(h.$('preview-dialog').open, undefined);
});

test('advanced rename submits its local targets with the revision saved in the requesting window', async () => {
  const h = fixture((route, body) => {
    if (route === '/api/save') return {...draft('draft', 2), files:[]};
    assert.equal(route, '/api/preview');
    assert.equal(body.session_id, 'draft');
    assert.equal(body.revision, 2);
    assert.equal(body.operation, 'rename-only');
    assert.equal(body.targets[0].name, 'Renamed.png');
    throw Error('页面数据已过期，请重新载入任务');
  });
  h.context.setSession(draft());
  h.S.dirty++;
  h.S.checked.add('one');
  h.$('find-text').value = 'Red';
  h.$('replace-text').value = 'Renamed';
  await assert.rejects(h.context.preview('organize', true), /请重新载入任务/);
  assert.equal(h.S.session.revision, 2);
  assert.equal(h.$('preview-dialog').open, undefined);
});

test('ordinary preview does not display a reply after switching to another draft', async () => {
  let reply;
  const h = fixture((route) => {
    assert.equal(route, '/api/preview');
    return new Promise(resolve => { reply = resolve; });
  });
  h.context.setSession(draft());
  const pending = h.context.preview('organize');
  await tick();
  h.context.setSession(draft('other', 3));
  reply({preview_id:'old-preview'});
  await assert.rejects(pending, /请重新载入任务/);
  assert.equal(h.S.preview, null);
  assert.equal(h.$('preview-dialog').open, undefined);
});

for (const version of ['v31','v32']) {
  test(`${version} reloads a failed thumbnail and reuses a healthy card in the same draft`, () => {
    const h = fixture(async route => assert.fail('Unexpected request ' + route));
    const source = asset('app-' + version + '.js');
    const extract = (start, end) => source.slice(source.indexOf(start), source.indexOf(end, source.indexOf(start)));
    if (version === 'v31') {
      vm.runInContext([
        extract('function setSession(', 'async function loadSession('),
        extract('function thumbnailSource(', 'function board('),
        extract('function imageCard(', 'function colorBoard('),
        extract("$('boards').addEventListener('error'", 'let switchPreview'),
      ].join('\n'), h.context);
    }
    h.context.setSession(draft());
    const card = () => vm.runInContext('imageCard(S.files[0])', h.context);
    const original = card();
    assert.ok(original.img);
    h.context.setSession(draft());
    assert.equal(card(), original);
    h.$('boards').handlers.get('error')({target: original.img});
    assert.equal(h.S.failed.has('one'), true);
    assert.equal(card().img, null);

    h.context.setSession(draft());
    assert.equal(h.S.failed.has('one'), false);
    const recovered = card();
    assert.notEqual(recovered, original);
    assert.ok(recovered.img);
    h.context.setSession(draft());
    assert.equal(card(), recovered);
  });
}

for (const version of ['v3','v31','v32']) {
  test(`${version} retries a single thumbnail without losing its slot or clearing a persistent failure`, async () => {
    const h = fixture(async route => assert.fail('Unexpected request ' + route));
    const source = asset('app-' + version + '.js');
    const extract = (start, end) => source.slice(source.indexOf(start), source.indexOf(end, source.indexOf(start)));
    if (version!=='v32') vm.runInContext([
      extract('function thumbnailSource(', 'function board('),
      source.slice(source.indexOf("$('boards').addEventListener('error'"), version==='v31' ? source.indexOf('let switchPreview') : undefined),
    ].join('\n'), h.context);
    vm.runInContext(extract("$('boards').onchange", "$('batch-slot').innerHTML"), h.context);
    h.context.setSession(draft());
    const card = vm.runInContext("(() => { const t=document.createElement('template'); t.innerHTML=card(S.files[0]);return t.content.firstElementChild;})()", h.context);
    h.$('boards').handlers.get('error')({target:card.img});
    assert.match(card.error.innerHTML,/重试预览/);
    const button = {parentElement:card.error, disabled:false, closest:() => card};
    const click = () => h.$('boards').onclick({target:{
      closest: selector => selector==='[data-retry-thumbnail]' ? button : selector==='[data-file]' ? card : null,
    }});
    await click();
    await click();
    assert.equal(h.loadedImages.length,1);
    assert.equal(button.disabled,true);
    assert.equal(h.S.failed.has('one'),true);
    await assert.rejects(h.context.preview('organize'),/无法预览/);
    assert.equal(h.S.files[0].position,1);

    const unsuccessful = h.loadedImages[0];
    assert.match(unsuccessful.src,/^\/api\/image\/draft\/one\?/);
    unsuccessful.onerror();
    assert.equal(button.disabled,false);
    assert.equal(h.S.failed.has('one'),true);

    await click();
    const recovered = h.loadedImages[1];
    assert.notEqual(recovered.src,unsuccessful.src);
    recovered.onload();
    assert.equal(card.img,recovered);
    assert.equal(h.S.failed.has('one'),false);
    assert.equal(h.S.files[0].position,1);
    assert.equal(h.S.dirty,h.S.saved);
    const unsupported=draft();
    unsupported.files[0].supported=false;
    h.context.setSession(unsupported);
    const markup=vm.runInContext('card(S.files[0])',h.context);
    assert.doesNotMatch(markup,/data-retry-thumbnail/);
    assert.match(markup,/只能保留原名归档/);
  });
}

function restoreDraftIn(h, state = draft()) {
  vm.runInContext(section("$('import-button').onclick", "$('recent').onclick"), h.context);
  h.context.setSession(state);
  h.context.apiJson = (route, body) => h.context.api(route, JSON.parse(body));
  const input = {value:'approved.json', files:[{text:async ()=>' {"format_version":4} '}]};
  return {start: () => h.$('import-file').onchange({target:input}), input};
}

test('restoring a layout reloads the older naming undo and latest failed slot output', async () => {
  const restored = {...draft('draft',2), visible_job:'slot', undo_job:'rename', retry_job:'slot'};
  const slot = {session_id:'draft', task_id:'slot', operation:'export-only', status:'package-failed',
    slots:['MAIN'], colors:['Red'], error:'synthetic ZIP failure'};
  const routes=[];
  const h = fixture(async (route,body) => {
    routes.push(route);
    if(route==='/api/import') {
      assert.equal(body.revision,1);
      return {...draft('draft',2),last_job:'rename'};
    }
    if(route==='/api/session/draft') return restored;
    if(route==='/api/task/slot') return slot;
    if(route==='/api/retry') { assert.equal(body.job_id,'slot'); return slot; }
    assert.fail('Unexpected request '+route);
  });
  const input = restoreDraftIn(h);
  await input.start();
  assert.deepEqual(routes, ['/api/import','/api/session/draft','/api/task/slot']);
  assert.equal(h.S.session.undo_job,'rename');
  assert.equal(h.S.session.retry_job,'slot');
  assert.equal(h.S.job.task_id,'slot');
  assert.match(h.$('result').innerHTML,/data-job-action="undo-naming"/);
  assert.match(h.$('result').innerHTML,/data-job-action="retry"/);
  await h.$('result').onclick({target:{closest:()=>({dataset:{jobAction:'retry'}})}});
  assert.equal(routes.at(-1),'/api/retry');
  assert.equal(input.input.value,'');
});

test('the legacy overflow warning remains visible after fetching the restored batch links', async () => {
  const restored=draft('draft',2);
  restored.files[0].position=null;
  const warning='旧清单有 1 张图片超出九格，已按清单顺序放在额外区。';
  const h=fixture(async route=>{
    if(route==='/api/import')return {...restored,restore_warning:warning};
    if(route==='/api/session/draft')return restored;
    assert.fail('Unexpected '+route);
  });
  const input=restoreDraftIn(h);
  input.input.files[0].text=async()=>'{"format_version":2}';
  await input.start();
  assert.equal(h.S.files[0].position,null);
  assert.equal(h.notes.at(-1),warning);
  assert.equal(Object.hasOwn(h.S.session,'restore_warning'),false);
});

test('a failed batch refresh leaves the restored layout visible and retries independently', async () => {
  const restored = draft('draft',2);
  restored.files[0].position=4;
  let reads=0;
  const h = fixture(async route => {
    if(route==='/api/import') return restored;
    if(route==='/api/session/draft') {
      if(++reads===1) throw Error('synthetic refresh failure');
      return {...restored, undo_job:'rename'};
    }
    assert.fail('Unexpected request '+route);
  });
  const input=restoreDraftIn(h);
  await input.start();
  assert.equal(h.S.files[0].position,4);
  assert.equal(h.S.session.retry_status_unavailable,true);
  assert.equal(h.S.working,false);
  assert.match(h.notes.at(-1),/清单已恢复.*后台重试/);
  await h.timers.find(timer=>timer.delay===500).run();
  assert.equal(h.S.session.undo_job,'rename');
  assert.equal(h.S.session.retry_status_unavailable,false);
});

test('a late restoration link read cannot reopen the previous draft', async () => {
  let deliver;
  const h=fixture(async route=>{
    if(route==='/api/import') return draft('draft',2);
    if(route==='/api/session/draft') return new Promise(resolve=>{deliver=resolve;});
    assert.fail('Unexpected request '+route);
  });
  const input=restoreDraftIn(h);
  const pending=input.start();
  await tick();
  const next=draft('other',3);
  h.context.setSession(next);
  deliver(draft('draft',2));
  await pending;
  assert.equal(h.S.session,next);
  assert.equal(input.input.value,'');
});

test('a selected-image manifest opens the original subset and its own report and batch', async () => {
  const subset = {...draft('subset',6),catalog_version:'subset-report',visible_job:'subset-batch',undo_job:'earlier'};
  const task = {task_id:'subset-batch',session_id:'subset',status:'organized'};
  const catalog = {version:'subset-report',products:{SUBSET:{}}};
  const h = fixture(async (route,body)=>{
    if(route==='/api/import') {
      assert.equal(body.session_id,'parent');
      assert.equal(body.order.format_version,6);
      return {...subset,visible_job:undefined};
    }
    if(route==='/api/session/subset')return subset;
    if(route==='/api/task/subset-batch')return task;
    if(route==='/api/catalog')return {version:'parent-report',products:{PARENT:{}}};
    if(route==='/api/catalog?version=subset-report')return catalog;
    assert.fail('Unexpected '+route);
  });
  vm.runInContext(section('async function catalogForVersion(', 'function setSession('),h.context);
  const input=restoreDraftIn(h,{...draft('parent',2),catalog_version:'parent-report'});
  input.input.files[0].text=async()=>'{"format_version":6}';
  await input.start();
  assert.equal(h.S.session,subset);
  assert.equal(h.S.job,task);
  assert.equal(h.S.catalog,catalog);
  assert.equal(h.S.session.undo_job,'earlier');
});

test('the recent draft list keeps healthy drafts and shows only the unreadable count', async () => {
  const h = fixture(async route => {
    assert.equal(route, '/api/recent?details=1');
    return {drafts:[{session_id:'healthy', root:'C:/synthetic'}],
      warnings:[{session_id:'broken-private'}]};
  });
  await h.context.recent();
  assert.match(h.$('recent').innerHTML, /data-session="healthy"/);
  assert.match(h.$('recent').innerHTML, /1 个草稿暂时无法读取/);
  assert.doesNotMatch(h.$('recent').innerHTML, /broken-private/);
});

test('reopening a draft reads the CLI latest report and keeps the pinned report for editing', async () => {
  const pinned = {version:'original-report', products:{OLD:{}}};
  const latest = {version:'cli-report', products:{NEW:{}}};
  const original = {...draft(), catalog_version:pinned.version};
  const routes = [];
  const h = fixture(async route => {
    routes.push(route);
    if (route === '/api/session/draft') return original;
    if (route === '/api/catalog') return latest;
    if (route === '/api/catalog?version=original-report') return pinned;
    assert.fail('Unexpected request ' + route);
  });
  vm.runInContext(section('async function catalogForVersion(', 'function setSession('), h.context);
  h.S.latestCatalog = pinned;
  h.context.showCatalog(pinned);
  h.context.setSession(original);
  await h.clickRecent('draft');
  assert.deepEqual(routes, ['/api/session/draft','/api/catalog','/api/catalog?version=original-report']);
  assert.equal(h.S.latestCatalog.version, latest.version);
  assert.equal(h.S.session.catalog_version, pinned.version);
  assert.equal(h.S.catalog.version, pinned.version);
  assert.match(h.$('products').innerHTML, /OLD/);
  assert.doesNotMatch(h.$('products').innerHTML, /NEW/);
});

test('a failure to refresh the default report leaves the pinned draft usable', async () => {
  const pinned = {version:'original-report', products:{OLD:{}}};
  const original = {...draft(), catalog_version:pinned.version};
  const h = fixture(async route => {
    if (route === '/api/session/draft') return original;
    if (route === '/api/catalog?version=original-report') return pinned;
    assert.equal(route, '/api/catalog');
    throw Error('synthetic report check failure');
  });
  vm.runInContext(section('async function catalogForVersion(', 'function setSession('), h.context);
  h.S.latestCatalog = pinned;
  await h.clickRecent('draft');
  assert.equal(h.S.catalog, pinned);
  assert.equal(h.S.session.catalog_version, pinned.version);
});

function initializeWithLastDraft(h, last) {
  vm.runInContext(section('async function catalogForVersion(', 'function setSession(') +
    section('async function initializePage()', "if (!$('external-drop-hint'))"),h.context);
  h.context.history={replaceState(){}};
  h.context.location={pathname:'/'};
  h.context.localStorage.getItem=()=>last;
  return h.context.initializePage();
}

test('startup still lists drafts and reopens the historical selection when the default report fails', async () => {
  const historical={...draft('selected',2),catalog_version:'pinned',input_mode:'selected-files',visible_job:'zip'};
  const pinned={version:'pinned',products:{KNOWN:{}}};
  const job={task_id:'zip',session_id:'selected',status:'packaged',zip_files:['recognized.zip']};
  const calls=[];
  const h=fixture(async route=>{
    calls.push(route);
    if(route==='/api/settings')return {output_root:'C:/shared-output'};
    if(route==='/api/catalog')throw Error('synthetic default report unreadable');
    if(route==='/api/recent?details=1')return {drafts:[historical],warnings:[]};
    if(route==='/api/session/selected')return historical;
    if(route==='/api/task/zip')return job;
    if(route==='/api/catalog?version=pinned')return pinned;
    assert.fail('Unexpected '+route);
  });
  await initializeWithLastDraft(h,'selected');
  assert.equal(h.S.session,historical);
  assert.equal(h.S.catalog,pinned);
  assert.equal(h.S.job,job);
  assert.equal(h.S.output_root,'C:/shared-output');
  assert.match(h.$('recent').innerHTML,/data-session="selected"/);
  assert.match(h.$('result').innerHTML,/recognized\.zip/);
  assert.match(h.notes.at(-1),/默认商品报告暂时无法读取/);
  assert.equal(calls.filter(route=>route==='/api/catalog').length,1);
  assert.equal(h.$('busy').hidden,true);
});

test('late startup catalog leaves a newly opened draft and its report selected', async () => {
  let deliver;
  const h=fixture(async route=>{
    if(route==='/api/settings')return {};
    if(route==='/api/recent?details=1')return [];
    if(route==='/api/catalog')return new Promise(resolve=>{deliver=resolve;});
    assert.fail('Unexpected late auto-reopen '+route);
  });
  const starting=initializeWithLastDraft(h,'old');
  const next={...draft('active'),catalog_version:'active-report'};
  h.context.setSession(next);
  const catalog={version:'active-report',products:{ACTIVE:{}}};
  h.context.showCatalog(catalog);
  deliver({version:'obsolete-default',products:{OLD:{}}});
  await starting;
  assert.equal(h.S.session,next);
  assert.equal(h.S.catalog,catalog);
});

test('startup restores the last draft while the recent list is waiting', async () => {
  const historical = {...draft(),catalog_version:'known'};
  let deliverRecent;
  const h = fixture(async route => {
    if (route === '/api/settings') return {};
    if (route === '/api/catalog') return {version:'known',products:{}};
    if (route === '/api/recent?details=1') return new Promise(resolve => { deliverRecent = resolve; });
    if (route === '/api/session/draft') return historical;
    assert.fail('Unexpected '+route);
  });
  const started = initializeWithLastDraft(h,'draft');
  await tick();
  const selected = h.S.session, waiting = !h.$('busy').hidden;
  deliverRecent([historical]);
  await started;
  assert.equal(selected,historical);
  assert.equal(waiting,false);
  assert.match(h.$('recent').innerHTML,/data-session="draft"/);
});

for (const [label, endpoint] of [['directory picker', '/api/open-folder'], ['typed path', '/api/open-path']]) {
  test(`retained 3.2 and 3.3 ${label} releases the opened draft before the recent list replies`, async () => {
    let reply;
    const opened = draft('opened');
    const h = fixture(async route => {
      if (route === endpoint) return opened;
      if (route === '/api/recent?details=1') return new Promise(resolve => { reply = resolve; });
      assert.fail(route);
    });
    vm.runInContext(section('async function openFolder()', 'function cardMeta(') +
      section("$('open-path').onclick", 'function reportMappingChanges('), h.context);
    h.$('input-path').value = opened.root;
    const operation = endpoint === '/api/open-folder' ? h.context.openFolder() : h.$('open-path').onclick();
    await tick();
    const released = h.$('busy').hidden;
    assert.equal(h.S.session, opened);
    reply([]);
    await operation;
    assert.equal(released, true);
  });
}

test('a failure to list recent tasks leaves the previous list and independently opens the last draft', async () => {
  const historical={...draft(),catalog_version:'known'};
  const reported={version:'known',products:{}};
  let warning;
  const h=fixture(async route=>{
    if(route==='/api/settings')return {};
    if(route==='/api/catalog')return reported;
    if(route==='/api/recent?details=1')throw Error('synthetic recent list failure');
    if(route==='/api/session/draft')return historical;
    assert.fail('Unexpected '+route);
  });
  h.$('recent').innerHTML='previous list';
  h.$('recent').append = node => { warning = node; };
  await initializeWithLastDraft(h,'draft');
  assert.equal(h.$('recent').innerHTML,'previous list');
  assert.equal(h.S.session,historical);
  assert.match(warning.textContent,/最近任务暂未刷新.*synthetic recent list failure/);
});

function installReportSwitch(h, state) {
  vm.runInContext('let switchPreview = null;\n' +
    section('async function catalogForVersion(', 'function setSession(') +
    section('function reportMappingChanges(', 'function reportSelection(') +
    section("$('switch-catalog').onclick", 'async function inspectOutput('), h.context);
  h.context.showCatalog({version:state.catalog_version,products:{DEMO:{}}});
  h.context.setSession(state);
}

test('switching reports restores the separate naming undo behind the visible slot ZIP', async () => {
  const prior = {...draft(), catalog_version:'old-report', undo_job:'rename-batch'};
  const switched = {...draft('draft', 2), catalog_version:'new-report'};
  const undone = {...draft('draft', 3), catalog_version:'new-report'};
  const preview = {session_id:'draft', revision:1, version:'new-report', source:{name:'Synthetic'},
    changes:{added:0,removed:0,changed:1}, change_details:{}};
  const slot = {session_id:'draft', task_id:'slot-batch', operation:'export-only', status:'packaged',
    slots:['MAIN'], colors:['Red'], zip_files:['C:/synthetic/archive.zip']};
  let undoRequest;
  const routes = [];
  const h = fixture(async (route, body) => {
    routes.push(route);
    if (route === '/api/catalog-switch/preview') return preview;
    if (route === '/api/catalog-switch/apply') return {...switched};
    if (route === '/api/catalog?version=new-report') return {version:'new-report',products:{DEMO:{}}};
    if (route === '/api/session/draft') return undoRequest ? undone : {...switched, undo_job:'rename-batch'};
    if (route === '/api/recent?details=1') return [];
    if (route === '/api/task/slot-batch') return slot;
    if (route === '/api/undo') { undoRequest = body.job_id; return {...undone}; }
    assert.fail('Unexpected request ' + route);
  });
  installReportSwitch(h, prior);
  h.S.job=slot;
  await h.$('switch-catalog').onclick();
  await h.$('switch-apply').onclick();
  assert.equal(h.S.catalog.version,'new-report');
  assert.deepEqual(routes, ['/api/catalog-switch/preview','/api/catalog-switch/apply',
    '/api/catalog?version=new-report','/api/session/draft','/api/recent?details=1']);
  assert.equal(h.S.session.undo_job,'rename-batch');
  assert.match(h.$('result').innerHTML, /data-job-action="undo-naming"/);
  assert.match(h.$('result').innerHTML, /archive\.zip/);
  await h.$('result').onclick({target:{closest:()=>({dataset:{jobAction:'undo-naming'}})}});
  assert.equal(undoRequest,'rename-batch');
  assert.equal(h.S.job.task_id,'slot-batch');
  assert.doesNotMatch(h.$('result').innerHTML, /data-job-action="undo-naming"/);
});

test('a report preview from a newer draft cannot authorize switching the visible layout',async()=>{
  let requests=0;
  const h=fixture(async route=>{
    assert.equal(route,'/api/catalog-switch/preview');
    requests++;
    return {session_id:'draft',revision:2,version:'next',source:{name:'synthetic'},changes:{},change_details:{}};
  });
  installReportSwitch(h,{...draft('draft',1),catalog_version:'old-report'});
  await assert.rejects(h.$('switch-catalog').onclick(),/过期/);
  assert.notEqual(h.$('switch-dialog').open,true);
  await h.$('switch-apply').onclick();
  assert.equal(requests,1);
  assert.equal(h.S.session.revision,1);
});

test('a late report switch cannot install the previous draft or its catalog', async () => {
  const prior = {...draft(), catalog_version:'old-report'};
  const switched = {...draft('draft', 2), catalog_version:'new-report'};
  const next = {...draft('other', 5), catalog_version:'other-report'};
  let deliverCatalog;
  const h = fixture(async route => {
    if (route === '/api/catalog-switch/preview') return {session_id:'draft',revision:1,version:'new-report',
      source:{name:'Synthetic'},changes:{added:0,removed:0,changed:1},change_details:{}};
    if (route === '/api/catalog-switch/apply') return switched;
    if (route === '/api/catalog?version=new-report') return new Promise(resolve=>{deliverCatalog=resolve;});
    assert.fail('Unexpected request ' + route);
  });
  installReportSwitch(h, prior);
  await h.$('switch-catalog').onclick();
  const changing = h.$('switch-apply').onclick();
  await tick();
  h.context.setSession(next);
  const currentCatalog={version:'other-report',products:{OTHER:{}}};
  h.context.showCatalog(currentCatalog);
  deliverCatalog({version:'new-report',products:{DEMO:{}}});
  await changing;
  assert.equal(h.S.session,next);
  assert.equal(h.S.catalog,currentCatalog);
});

test('a ZIP link starts a native attachment and reports errors inside the original draft', async () => {
  const h = fixture(async route => {
    assert.equal(route, '/api/download-status/11111111111141118111111111111111');
    return {status: 'failed', error: 'ZIP 已变化'};
  });
  h.context.setSession(draft());
  const bridge = [];
  h.context.window.chrome = {webview:{postMessage(message) {
    bridge.push([message.kind, message.request_id, h.downloads.length]);
  }}};
  h.S.dirty = 1;
  h.S.files[0].position = 2;
  h.S.job = {session_id:'draft', task_id:'job', status:'packaged',
    zip_output:'C:/synthetic/version', zip_files:['C:/synthetic/version/ME42_ASIN_01.zip']};
  h.context.renderResult();
  const href = h.$('result').innerHTML.match(/data-zip-download download href="([^"]+)"/)[1];
  let prevented = false;
  h.$('result').handlers.get('click')({
    target: {closest: () => ({href: new URL(href, 'http://127.0.0.1').href})},
    preventDefault() { prevented = true; },
  });
  assert.equal(prevented, true);
  await tick();
  assert.equal(h.downloads.length, 1);
  assert.equal(h.downloads[0].download, '');
  const link = new URL(h.downloads[0].href);
  assert.equal(link.pathname, '/api/download/job/0');
  assert.equal(link.searchParams.get('version'), 'version');
  assert.equal(link.searchParams.get('request'), '11111111111141118111111111111111');
  assert.deepEqual(bridge, [
    ['glassbox-zip-requested', '11111111111141118111111111111111', 0],
    ['glassbox-zip-failed', '11111111111141118111111111111111', 1],
  ]);
  assert.match(h.notes.at(-1), /下载 ZIP 失败：ZIP 已变化/);
  assert.equal(h.S.session.session_id, 'draft');
  assert.equal(h.S.files[0].position, 2);
  assert.equal(h.S.dirty, 1);
});

test('a server download-started status leaves the native tracking request in place', async () => {
  const messages = [];
  const h = fixture(async () => ({status:'started'}));
  h.context.window.chrome = {webview:{postMessage(message) { messages.push(message.kind); }}};
  await h.context.downloadZip({href:'http://127.0.0.1/api/download/demo/0'});
  assert.deepEqual(messages, ['glassbox-zip-requested']);
});

test('a ZIP status error reports unavailable status without marking the download failed', async () => {
  const messages = [];
  const h = fixture(async route => {
    assert.match(route, /^\/api\/download-status\//);
    throw Error('synthetic status connection error');
  });
  h.context.window.chrome = {webview:{postMessage(message) { messages.push(message); }}};
  await assert.rejects(h.context.downloadZip({href:'http://127.0.0.1/api/download/demo/0'}), {
    message: /暂时无法确认 ZIP 下载状态，下载可能仍在进行。synthetic status connection error/,
  });
  assert.deepEqual(messages.map(message => message.kind), ['glassbox-zip-requested', 'glassbox-zip-status-unavailable']);
  assert.equal(messages[0].request_id, messages[1].request_id);
  assert.equal(h.downloads.length, 1);
  assert.ok(h.timers.find(timer => timer.delay === 180000).canceled);
});

test('the ZIP deadline aborts a stalled status request without marking the download failed', async () => {
  const messages = [];
  let pollSignal;
  const h = fixture((route, body, signal) => {
    assert.match(route, /^\/api\/download-status\//);
    assert.equal(body, undefined);
    pollSignal = signal;
    return new Promise((resolve, reject) => signal.addEventListener('abort', () => reject(signal.reason), {once:true}));
  });
  h.context.window.chrome = {webview:{postMessage(message) { messages.push(message.kind); }}};
  const pending = h.context.downloadZip({href:'http://127.0.0.1/api/download/demo/0'});
  assert.ok(pollSignal);
  assert.equal(pollSignal.aborted, false);
  h.timers.find(timer => timer.delay === 180000).run();
  await assert.rejects(pending, /暂时无法确认 ZIP 下载状态，下载可能仍在进行。等待 ZIP 校验超时/);
  assert.equal(pollSignal.aborted, true);
  assert.equal(h.downloads.length, 1);
  assert.deepEqual(messages, ['glassbox-zip-requested', 'glassbox-zip-status-unavailable']);
});

test('a native click that throws reports that the ZIP download could not be started', async () => {
  const messages = [];
  const h = fixture(async route => assert.fail('Unexpected polling after a launch error: ' + route));
  h.context.document.createElement = () => ({
    click() { throw Error('synthetic native click error'); },
    remove() {},
  });
  h.context.window.chrome = {webview:{postMessage(message) { messages.push(message.kind); }}};
  h.$('result').handlers.get('click')({
    target:{closest:() => ({href:'http://127.0.0.1/api/download/demo/0'})},
    preventDefault() {},
  });
  await tick();
  assert.equal(h.notes.at(-1), '无法发起 ZIP 下载：synthetic native click error');
  assert.deepEqual(messages, ['glassbox-zip-requested', 'glassbox-zip-failed']);
});

test('desktop export uses the server download filename rather than the full source folder name', async () => {
  const h = fixture(async route => assert.fail('Unexpected request ' + route));
  h.context.setSession({...draft(), root:'C:/synthetic/' + 'x'.repeat(252)});
  h.context.BOOT = {token:'synthetic'};
  const filename = '合成-草稿.json';
  h.context.fetch = async (route, options) => {
    assert.equal(route, '/api/export');
    assert.deepEqual(JSON.parse(options.body), {session_id:'draft', revision:1, kind:'draft'});
    return {ok:true, headers:new Map([['Content-Disposition', "attachment; filename*=UTF-8''" +
                                                     encodeURIComponent(filename)]]), blob:async () => new Blob(['{}'])};
  };
  vm.runInContext(section('async function saveOrderDownload(', 'function library('), h.context);
  await h.context.downloadOrder(false);
  assert.equal(h.downloads[0].download, filename);
});

test('a confirmed supplement keeps undo when recent refresh fails and the receipt is replayed', async () => {
  let dropped = 0, releaseCopy, rejectList;
  const plan = {kind:'append', base_revision:1, added_count:1, preview_id:'synthetic-copy'};
  const saved = {...draft('draft', 2), drop_receipts:[plan.preview_id]};
  saved.files.push({...saved.files[0], id:'added', position:null});
  const h = fixture(async route => {
    if (route === '/api/drop/apply') {
      dropped++;
      if (dropped === 1) await new Promise(resolve => { releaseCopy = resolve; });
      return {session:saved, added_count:1};
    }
    if (route === '/api/recent?details=1') return new Promise((resolve, reject) => { rejectList = reject; });
    assert.fail('Unexpected request ' + route);
  });
  h.context.setSession(draft());
  h.S.history.push({files:[{...h.S.files[0], position:2}]});
  h.context.plan = plan;
  vm.runInContext('nativeDrop.plan = plan', h.context);
  const dialog = h.$('drop-dialog'), list = h.$('recent');
  let warning;
  list.innerHTML = 'earlier drafts';
  list.querySelector = () => warning;
  list.append = item => { warning = item; };
  dialog.showModal();
  const first = h.$('drop-apply').onclick();
  await h.$('drop-apply').onclick();
  assert.equal(dropped, 1);
  releaseCopy();
  await tick();
  assert.equal(dialog.open, false, 'the recent list must not keep the accepted confirmation open');
  await first;
  assert.match(h.notes.at(-1), /已补入 1 张/);
  assert.deepEqual([...h.S.history[0].files].map(f => f.id), ['one','added']);
  rejectList(Error('temporary list failure'));
  await tick();
  assert.equal(list.innerHTML, 'earlier drafts');
  assert.match(warning.textContent, /最近任务暂未刷新.*temporary list failure/);
  await h.$('drop-apply').onclick();
  assert.equal(dropped, 1);
  await h.context.applyDrop(plan); // The backend can return the same durable receipt.
  assert.equal(h.S.files.length, 2);
  assert.equal(h.S.history.length, 1);
  assert.equal(h.S.history[0].files[0].position, 2);
  rejectList(Error('another list failure'));
  await tick();
});

test('a rejected supplement stays open and a committed resume reports a later draft read failure', async () => {
  let accept = false, refreshes = 0;
  const h = fixture(async route => {
    if (route === '/api/drop/apply') {
      if (accept) return {session:draft(), added_count:0};
      throw Error('copy was refused');
    }
    if (route === '/api/session/draft') throw Error('draft read failed');
    if (route === '/api/recent?details=1') {
      refreshes++;
      return {drafts:[{session_id:'draft', root:'C:/synthetic/recovered', files:[]}], warnings:[]};
    }
    assert.fail('Unexpected request ' + route);
  });
  h.context.setSession(draft());
  h.S.history.push({files:[...h.S.files]});
  const plan = {kind:'resume', preview_id:'synthetic'};
  h.$('drop-dialog').showModal();
  await assert.rejects(h.context.applyDrop(plan, 'resume'), /copy was refused/);
  assert.equal(h.$('drop-dialog').open, true);
  assert.equal(h.notes.length, 0);
  assert.equal(refreshes, 0);
  accept = true;
  await assert.rejects(h.context.applyDrop(plan, 'resume'), /已登记本次操作.*draft read failed/);
  assert.equal(h.$('drop-dialog').open, false);
  assert.equal(h.S.history.length, 1);
  assert.equal(refreshes, 1);
  assert.match(h.$('recent').innerHTML, /data-session="draft"/);
});

test('supplementing the same draft revision keeps undo while a newer layout retires it', async () => {
  for (const baseRevision of [1, 2]) {
    const h = fixture(async route => {
      assert.equal(route, '/api/recent?details=1');
      return [];
    });
    h.context.setSession(draft());
    h.S.files[0].position = 2;
    h.S.history.push({files:[{...h.S.files[0], position:1}]});
    const snapshot = draft('draft', baseRevision + 1);
    snapshot.files[0].position = baseRevision === 1 ? 2 : 3;
    snapshot.files.push({...snapshot.files[0], id:'added', position:null});
    h.context.snapshot = snapshot;
    h.context.dropPlan = {kind:'append', base_revision:baseRevision, added_count:1};
    await vm.runInContext('installDropSession(dropPlan, snapshot)', h.context);
    assert.equal(h.S.session.revision, baseRevision + 1);
    assert.equal(h.S.files[0].position, baseRevision === 1 ? 2 : 3);
    if (baseRevision === 1) {
      assert.equal(h.S.history.length, 1);
      assert.equal(h.S.history[0].files[0].position, 1);
      assert.equal(h.S.history[0].files[1].id, 'added');
    } else {
      assert.equal(h.S.history.length, 0);
    }
  }
});

for (const eligible of [true, false]) {
  test('appending pictures uses current batch eligibility with server retry ' + (eligible ? 'allowed' : 'denied'), async () => {
    const requests = [];
    const h = fixture(async (route, body) => {
      requests.push({route, body});
      if (route === '/api/recent?details=1') return [];
      if (route === '/api/session/draft') return {...draft('draft', 2), retry_job: eligible ? 'failed' : null};
      if (route === '/api/retry' && eligible) return {};
      assert.fail('Unexpected request ' + route);
    });
    h.context.setSession({...draft(), retry_job: 'failed'});
    h.S.job = {session_id: 'draft', task_id: 'failed', status: 'package-failed',
      operation: 'export-only', slots:['MAIN'], colors:['Red']};
    const augmented = draft('draft', 2);
    augmented.files.push({...augmented.files[0], id: 'two', position:null, source_path:'C:/synthetic/Red-2.png'});
    h.context.augmented = augmented;
    await vm.runInContext("installDropSession({kind:'append', base_revision:1, added_count:1}, augmented)", h.context);
    assert.equal(h.S.files.length, 2);
    assert.equal(h.S.session.retry_status_unavailable, true);
    assert.doesNotMatch(h.$('result').innerHTML, /data-job-action="retry"/);
    await h.timers.find(timer => timer.delay === 500).run();
    assert.equal(h.S.session.retry_status_unavailable, false);
    if (eligible) {
      assert.match(h.$('result').innerHTML, /data-job-action="retry"/);
      await h.$('result').onclick({target: {closest: () => ({dataset: {jobAction:'retry'}})}});
      assert.equal(requests.at(-1).route, '/api/retry');
      assert.equal(requests.at(-1).body.job_id, 'failed');
    } else {
      assert.doesNotMatch(h.$('result').innerHTML, /data-job-action="retry"/);
      assert.match(h.$('result').innerHTML, /请重新预览生成/);
    }
  });
}

test('the latest ZIP stays visible when the result panel undoes earlier naming', async () => {
  const zipJob = {task_id:'latest', session_id:'draft', status:'packaged', operation:'export-only',
    slots:['MAIN'], colors:['Red'], zip_files:['C:/synthetic/delivery/package.zip']};
  const requests = [];
  const h = fixture(async (route, body) => {
    requests.push({route, body});
    if (route === '/api/undo') return draft('draft', 2);
    if (route === '/api/task/latest') return zipJob;
    if (route === '/api/session/draft') return {...draft('draft', 2), retry_job:null, undo_job:null};
    if (route === '/api/recent?details=1') return [];
    assert.fail('Unexpected request ' + route);
  });
  h.context.setSession({...draft(), undo_job:'named'});
  h.S.job = zipJob;
  h.context.renderResult();
  assert.match(h.$('result').innerHTML, /data-job-action="undo-naming"/);
  assert.match(h.$('result').innerHTML, /\/api\/download\/latest\/0/);
  await h.$('result').onclick({target:{closest:() => ({dataset:{jobAction:'undo-naming'}})}});
  assert.equal(requests[0].route, '/api/undo');
  assert.equal(requests[0].body.job_id, 'named');
  assert.equal(h.S.job.task_id, 'latest');
  assert.match(h.$('result').innerHTML, /\/api\/download\/latest\/0/);
  assert.doesNotMatch(h.$('result').innerHTML, /data-job-action="undo-naming"/);
});

test('the retained and modern batch panels use the confirmed kind of undo', () => {
  const slot = asset('addons-v33.js');
  const start = slot.indexOf('renderResult=function()');
  const slotRenderer = slot.slice(start, slot.indexOf('function invalidatePrep',start));
  const renderers = [section('function renderResult()', 'async function preview('),slotRenderer,null];
  for(const renderer of renderers) {
    const h=fixture(async route=>assert.fail('Unexpected '+route));
    h.context.setSession({...draft(),undo_job:'archive',undo_kind:'organize'});
    if(renderer)vm.runInContext(renderer,h.context);
    const afterSlot=renderer===slotRenderer;
    h.S.job=afterSlot ? {task_id:'slot',session_id:'draft',status:'packaged',operation:'export-only',slots:['MAIN'],colors:['Red']} :
      {task_id:'archive',session_id:'draft',status:'organized',operation:'organize'};
    h.context.renderResult();
    assert.match(h.$('result').innerHTML,/data-job-action="undo-organize">撤销整理并移回原图/);
    h.context.presentRetryStatus(h.S.session,{undo_job:'archive'});
    assert.match(h.$('result').innerHTML,afterSlot ? /data-job-action="undo-naming">撤销上一次命名/ : /data-job-action="undo">撤销本批命名/);
    assert.equal(h.S.session.undo_kind,null);
    h.context.presentRetryStatus(h.S.session,{undo_job:null,undo_kind:'organize'});
    assert.doesNotMatch(h.$('result').innerHTML,/data-job-action="undo/);
    assert.equal(h.S.session.undo_kind,null);
  }
});

test('historical complete undo explicitly confirms and preserves a later slot output', async () => {
  const slot={task_id:'slot',session_id:'draft',operation:'export-only',status:'packaged',
    slots:['MAIN'],colors:['Red'],zip_files:['C:/synthetic/package.zip']};
  const calls=[],prompts=[];
  let accept=false;
  const h=fixture(async(route,body)=>{
    calls.push(route);
    if(route==='/api/undo') { assert.equal(body.job_id,'legacy');return draft('draft',2); }
    if(route==='/api/task/slot')return slot;
    if(route==='/api/session/draft')return {...draft('draft',2),undo_job:null};
    if(route==='/api/recent?details=1')return [];
    assert.fail('Unexpected '+route);
  });
  h.context.window.confirm=message=>{prompts.push(message);return accept;};
  h.context.setSession({...draft(),undo_job:'legacy',undo_kind:'organize'});
  h.S.job=slot;
  const click=()=>h.$('result').onclick({target:{closest:()=>({dataset:{jobAction:'undo-organize'}})}});
  await click();
  assert.match(prompts[0],/移回原来的文件夹.*恢复原文件名/);
  assert.deepEqual(calls,[]);
  accept=true;
  await click();
  assert.deepEqual(calls,['/api/undo','/api/task/slot','/api/session/draft','/api/recent?details=1']);
  assert.equal(h.S.job,slot);
  assert.match(h.$('result').innerHTML,/package\.zip/);
  assert.match(h.notes.at(-1),/已撤销整理.*移回原来的文件夹/);
  assert.doesNotMatch(h.$('result').innerHTML,/data-job-action="undo/);
});

test('a save that changes the eligible undo kind invalidates the historical confirmation', async () => {
  const h=fixture(async(route,body)=>{
    if(route==='/api/save') {
      assert.equal(body.include_retry_job,true);
      return {revision:2,product:'DEMO',undo_job:'archive',retry_job:null};
    }
    assert.fail('Unexpected '+route);
  });
  h.context.setSession({...draft(),undo_job:'archive',undo_kind:'organize'});
  h.S.job={task_id:'archive',session_id:'draft',status:'organized'};
  h.S.dirty++;
  h.context.window.confirm=()=>true;
  await assert.rejects(h.$('result').onclick({target:{closest:()=>({dataset:{jobAction:'undo-organize'}})}}),/可撤销的批次已变化/);
  assert.equal(h.S.session.undo_kind,null);
  assert.match(h.$('result').innerHTML,/撤销本批命名/);
});

test('a legacy color conflict stays visible on save rejection and clears after correcting the layout', async () => {
  const warning='旧草稿有同色重复槽位，请在全量排图中调整。';
  const h=fixture(async(route,body)=>{
    assert.equal(route,'/api/save');
    if(body.layout[0].position===1)throw Error('同色同位置有多张图片');
    return {revision:2,product:'DEMO'};
  });
  h.context.setSession({...draft(),color_layout_warning:warning});
  h.S.dirty++;
  await assert.rejects(h.flush(),/同色同位置/);
  assert.equal(h.S.session.color_layout_warning,warning);
  h.S.files[0].position=2;
  await h.flush();
  assert.equal(h.S.session.color_layout_warning,null);
  assert.equal(h.S.saved,h.S.dirty);
});

test('reviewed ZIP failure keeps the same batch naming undo beside the packaging action', () => {
  const h = fixture(async route => assert.fail('Unexpected request ' + route));
  h.context.setSession({...draft(), undo_job:'named'});
  h.S.job = {task_id:'named', session_id:'draft', status:'review-pack-failed', images_dir:'C:/synthetic/images'};
  h.context.renderResult();
  assert.match(h.$('result').innerHTML, /data-job-action="pack"/);
  assert.match(h.$('result').innerHTML, /data-job-action="undo"/);
  assert.doesNotMatch(h.$('result').innerHTML, /data-job-action="undo-naming"/);
  h.S.session.pending_job = 'recovering';
  h.context.renderResult();
  assert.doesNotMatch(h.$('result').innerHTML, /data-job-action="undo"/);
});

test('returning from an output preview cancels a pending save and stays disabled after submission',async()=>{
  for(const slot of [false,true]){
    for(const stopAt of ['save','rejected','accepted']){
      const routes=[];
      let releaseSave,reply;
      const h=fixture(async(route)=>{
        routes.push(route);
        if(route==='/api/save')return new Promise(resolve=>{releaseSave=()=>resolve({revision:2,product:'DEMO'});});
        assert.equal(route,'/api/run');
        return new Promise((resolve,reject)=>{reply=()=>stopAt==='rejected'?reject(Error('synthetic rejection')):resolve({session_id:'draft'});});
      });
      vm.runInContext(section('async function submitBatch(', 'async function saveOrderDownload('),h.context);
      const dialog=h.$(slot?'slot-preview-dialog':'preview-dialog');
      const back=dialog.querySelector('[data-close]');
      h.context.pollJob=async()=>{};
      h.context.setSession(draft());
      const plan={action:'package',preview_id:'review'};
      h.S.preview=plan;
      if(slot){
        const addon=asset('addons-v33.js');
        h.context.T33={slotPreview:plan,slotOwner:h.S.session};
        vm.runInContext(addon.slice(addon.indexOf('function visibleSlotPreview('),addon.indexOf('function slotButtons('))+
          addon.slice(addon.indexOf("$('slot-execute').onclick"),addon.indexOf("$('slot-export-order').onclick")),h.context);
      }
      const confirm=slot?h.$('slot-execute').onclick:h.context.execute;
      dialog.showModal();h.S.dirty++;
      const confirming=confirm();await tick();
      assert.deepEqual(routes,['/api/save']);
      if(stopAt==='save')dialog.close();
      releaseSave();await tick();
      if(stopAt==='save'){
        await confirming;assert.deepEqual(routes,['/api/save']);
        continue;
      }
      assert.equal(back.disabled,true);
      let prevented=false;
      dialog.handlers.get('cancel')({preventDefault(){prevented=true;}});
      assert.equal(prevented,true);
      await confirm();
      assert.deepEqual(routes,['/api/save','/api/run']);
      reply();
      if(stopAt==='rejected')await assert.rejects(confirming,/synthetic rejection/);
      else await confirming;
      assert.equal(back.disabled,false);
      assert.equal(dialog.handlers.has('cancel'),false);
      assert.equal(dialog.open,stopAt==='rejected');
    }
  }
});

test('a reviewed ZIP preview and confirmation belong to the visible draft and batch', async () => {
  let resolvePreview,packageCalls=0;
  const h=fixture(async (route,body)=>{
    if(route==='/api/output/preview')return new Promise(resolve=>{resolvePreview=resolve;});
    assert.equal(route,'/api/output/package');
    assert.equal(body.preview_id,'synthetic-reviewed');
    packageCalls++;
  });
  vm.runInContext('let packPreview=null,packInspecting=false;\n'+section('async function inspectOutput(', 'function renderScope('),h.context);
  h.context.submitBatch=async (request,accepted,confirmed=()=>true)=>{if(confirmed()){await request();accepted();}};
  const batch={session_id:'draft',task_id:'images',status:'images-ready'};
  const reply={preview_id:'synthetic-reviewed',images_dir:'C:/synthetic',image_count:1,changes:{added:[],removed:[],changed:[]}};
  h.context.setSession(draft());
  h.S.job=batch;
  let pending=h.context.inspectOutput();
  h.context.setSession(draft('other'));
  resolvePreview(reply);
  await pending;
  assert.equal(h.$('pack-dialog').open,undefined);
  h.context.setSession(draft());
  h.S.job=batch;
  pending=h.context.inspectOutput();
  resolvePreview(reply);
  await pending;
  assert.equal(h.$('pack-dialog').open,true);
  h.S.job={...batch,zip_output:'C:/synthetic/ZIP-new'};
  await assert.rejects(h.$('pack-apply').onclick(),/请重新检查成品/);
  assert.equal(packageCalls,0);
  h.S.job={...batch};
  await h.$('pack-apply').onclick();
  assert.equal(packageCalls,1);
  assert.equal(h.$('pack-dialog').open,false);
});

test('the desktop requests one reviewed ZIP preview and honors cancellation during the draft save', async () => {
  let resolvePreview,finishSave;
  const routes=[];
  const h=fixture(async (route)=>{
    routes.push(route);
    if(route==='/api/output/preview')return new Promise(resolve=>{resolvePreview=resolve;});
    assert.equal(route,'/api/save');
    return new Promise(resolve=>{finishSave=()=>resolve({revision:2,product:'DEMO'});});
  });
  vm.runInContext('let packPreview=null,packInspecting=false;\n'+section('async function inspectOutput(', 'function renderScope(')+
    section('async function submitBatch(', 'async function execute('),h.context);
  h.context.setSession(draft());
  h.S.job={session_id:'draft',task_id:'images',status:'images-ready'};
  const clickInspect=()=>h.$('result').onclick({target:{closest:()=>({dataset:{jobAction:'pack'}})}});
  const preview=clickInspect();
  h.$('busy').hidden=true; // An unrelated completed action may also clear the shared progress overlay.
  const duplicate=clickInspect();
  const repeated=routes.length;
  resolvePreview({preview_id:'synthetic-reviewed',images_dir:'C:/synthetic',image_count:1,changes:{added:[],removed:[],changed:[]}});
  assert.equal(repeated,1);
  await Promise.all([preview,duplicate]);
  const dialog=h.$('pack-dialog');
  assert.equal(dialog.open,true);
  h.S.dirty++;
  const confirm=h.$('pack-apply').onclick();
  await tick();
  assert.equal(dialog.querySelector('[data-close]').disabled,undefined);
  dialog.close();
  finishSave();
  await confirm;
  assert.deepEqual(routes,['/api/output/preview','/api/save']);
  assert.equal(h.S.saved,h.S.dirty);
  assert.equal(h.S.working,false);
});

test('late output errors leave the desktop ZIP lock with the save or submission that owns it',async()=>{
  const errors=[],submissions=[];
  let finishSave;
  const h=fixture(async(route,body)=>{
    if(route==='/api/open-output')return new Promise((_,reject)=>errors.push(()=>reject(Error('directory unavailable'))));
    if(route==='/api/save')return new Promise(resolve=>{finishSave=()=>resolve({revision:2,product:'DEMO'});});
    if(route==='/api/output/preview')return {preview_id:'review',images_dir:'synthetic',image_count:1,
      changes:{added:[],changed:[],removed:[]}};
    assert.equal(route,'/api/output/package');
    assert.equal(body.preview_id,'review');
    return new Promise((resolve,reject)=>submissions.push({resolve,reject}));
  });
  vm.runInContext([
    section('function guarded(',"$('open-folder').onclick"),
    section("$('result').onclick","document.querySelectorAll('[data-close]')"),
    'let packPreview=null,packInspecting=false;',
    section('async function inspectOutput(', 'function renderScope('),
    section('async function submitBatch(', 'async function execute('),
  ].join('\n'),h.context);
  h.context.pollJob=async()=>{};
  h.context.setSession(draft());
  h.S.job={task_id:'batch',session_id:'draft',status:'images-ready',images_dir:'synthetic'};
  const act=jobAction=>h.$('result').onclick({target:{closest:()=>({dataset:{jobAction}})}});
  const opens=[act('images'),act('images')];
  await act('pack');
  const dialog=h.$('pack-dialog');
  h.S.dirty++;
  const saving=h.$('pack-apply').onclick();
  await tick();
  dialog.close();
  errors[0]();await opens[0];
  assert.equal(h.S.working,true);
  finishSave();await saving;
  assert.equal(submissions.length,0);
  assert.equal(h.S.working,false);

  await act('pack');
  const first=h.$('pack-apply').onclick();
  await tick();
  errors[1]();await opens[1];
  assert.equal(h.S.working,true);
  assert.equal(dialog.querySelector('[data-close]').disabled,true);
  await h.$('pack-apply').onclick();
  assert.equal(submissions.length,1);
  submissions[0].reject(Error('admission rejected'));await first;
  assert.equal(h.S.working,false);
  assert.equal(dialog.open,true);
  assert.equal(dialog.querySelector('[data-close]').disabled,false);
  const retry=h.$('pack-apply').onclick();await tick();
  submissions[1].resolve({task_id:'batch',session_id:'draft'});await retry;
  assert.equal(h.S.working,false);
  assert.equal(dialog.open,false);
});

test('v3 keeps the retry overlay and layout locked when an earlier directory request fails',async()=>{
  let failOpen;
  const retries=[];
  const h=fixture(async route=>{
    if(route==='/api/open-output')return new Promise((_,reject)=>{failOpen=()=>reject(Error('directory unavailable'));});
    assert.equal(route,'/api/retry');
    return new Promise((_,reject)=>retries.push(()=>reject(Error('retry rejected'))));
  });
  const old=asset('app-v3.js');
  const extract=(start,end)=>old.slice(old.indexOf(start),old.indexOf(end,old.indexOf(start)));
  vm.runInContext(extract('function guarded(',"$('open-folder').onclick")+
    extract("$('result').onclick","document.querySelectorAll('[data-close]')"),h.context);
  h.context.setSession(draft());
  h.S.job={task_id:'batch',session_id:'draft',status:'package-failed'};
  const act=jobAction=>h.$('result').onclick({target:{closest:()=>({dataset:{jobAction}})}});
  const opening=act('open'),retry=act('retry');
  await tick();
  failOpen();await opening;
  assert.equal(h.S.working,true);
  assert.equal(h.$('busy').hidden,false);
  await act('retry');
  assert.equal(retries.length,1);
  retries[0]();await retry;
  assert.equal(h.S.working,false);
  assert.equal(h.$('busy').hidden,true);
  const explicit=act('retry');await tick();
  retries[1]();await explicit;
  assert.equal(h.S.working,false);
});

test('unconfirmed SKU blocks output before preview, including changes while the folder picker is open', async () => {
  const calls = [];
  let finishPicker;
  const h = fixture(async route => {
    calls.push(route);
    if (route === '/api/settings') return {output_root:null};
    if (route === '/api/select') return new Promise(resolve => { finishPicker = resolve; });
    if (route === '/api/output-root') return {output_root:'C:/synthetic/output'};
    assert.fail('unexpected '+route);
  });
  h.context.setSession(draft());
  h.$('sku-input').value = 'SECOND';
  for (const kind of ['images','package']) await assert.rejects(h.context.preview(kind), /确认款号/);
  assert.deepEqual(calls, []);
  h.$('sku-input').value = ' DEMO ';
  const preview = h.context.preview('images');
  await tick();
  h.$('sku-input').value = 'SECOND';
  finishPicker({path:'C:/synthetic/output'});
  await assert.rejects(preview, /确认款号/);
  assert.deepEqual(calls, ['/api/settings','/api/select','/api/output-root']);
});

test('an unreadable pinned report clears the previous product mapping and keeps the draft and undo usable', async () => {
  const historical = {...draft('historical', 3), catalog_version:'lost', undo_job:'batch', visible_job:'batch'};
  const previous = {version:'lost', products:{WRONG:{}}};
  const other = {version:'default', products:{OTHER:{}}};
  let undone = false, replaced = false;
  const h = fixture(async (route,body) => {
    if (route === '/api/recent?details=1') return [];
    if (route === '/api/session/historical') return {...historical, undo_job:undone ? null : 'batch'};
    if (route === '/api/catalog') return other;
    if (route === '/api/catalog?version=lost') {
      if (!replaced) throw Error('synthetic missing snapshot');
      return {version:'lost',products:{DEMO:{}}};
    }
    if (route === '/api/task/batch') return {task_id:'batch',session_id:'historical',status:undone?'undone':'organized',action:'organize'};
    if (route === '/api/undo') { assert.equal(body.job_id,'batch'); undone = true; return {...historical, undo_job:null}; }
    assert.fail('unexpected '+route);
  });
  vm.runInContext(section('async function catalogForVersion(', 'function setSession('), h.context);
  h.context.showCatalog(previous);
  h.S.latestCatalog = previous;
  await h.clickRecent('historical');
  assert.equal(h.S.session.session_id,'historical');
  assert.equal(h.S.session.catalog_version,'lost');
  assert.equal(h.S.job.task_id,'batch');
  assert.equal(h.$('products').innerHTML,'');
  assert.deepEqual(Object.keys(h.S.catalog.products),[]);
  assert.match(h.S.catalog.reportError,/synthetic missing snapshot/);
  await assert.rejects(h.context.preview('package'), /报告暂时无法读取/);
  await h.$('result').onclick({target:{closest:()=>({dataset:{jobAction:'undo'}})}});
  assert.equal(undone,true);
  replaced = true;
  await h.clickRecent('historical');
  assert.equal(h.S.catalog.version,'lost');
  assert.match(h.$('products').innerHTML,/DEMO/);
  assert.doesNotMatch(h.$('products').innerHTML,/OTHER|WRONG/);
});


test('3.2 and 3.3 expose the eligible failed output behind a more recent organizing batch',()=>{
  const slotSource=asset('addons-v33.js');
  const start=slotSource.indexOf('renderResult=function()');
  for(const slot of [false,true]){
    const h=fixture(async route=>assert.fail(route));
    vm.runInContext(section('function renderResult()', 'async function preview('),h.context);
    if(slot)vm.runInContext('const renderResult32=renderResult;\n'+slotSource.slice(start,slotSource.indexOf('function invalidatePrep',start)),h.context);
    h.context.setSession({...draft(),retry_job:'failed'});
    h.S.job={session_id:'draft',task_id:'latest',status:'organized',action:'organize'};
    if(!slot){
      h.context.renderResult();
      assert.match(h.$('result').innerHTML,/data-job-action="retry-output"/);
    }else Object.assign(h.S.job,{operation:'export-only',status:'packaged',colors:['Red'],slots:['MAIN']});
    h.S.session.retry_job=null;h.context.renderResult();
    assert.doesNotMatch(h.$('result').innerHTML,/data-job-action="retry/);
    h.S.job.status='package-failed';h.context.renderResult();
    assert.doesNotMatch(h.$('result').innerHTML,/data-job-action="retry/);
    h.S.session.retry_job='latest';h.context.renderResult();
    assert.match(h.$('result').innerHTML,/data-job-action="retry"/);
    h.S.session.retry_status_unavailable=true;h.context.renderResult();
    assert.doesNotMatch(h.$('result').innerHTML,/data-job-action="retry/);
  }
});


test('returning home releases global buttons disabled by a conflicting or unsynchronized draft',()=>{
  const h=fixture(async route=>assert.fail(route));
  const controls=['import-button','open-folder','open-path','report-button','choose-output'];
  for(const id of controls)h.$(id).disabled=true;
  for(const id of ['mode-drag','mode-click'])h.$(id).classList={toggle(){}};
  h.context.palette=()=>[];
  vm.runInContext(section('function render(){','function renderResult(){'),h.context);
  h.context.render();
  for(const id of controls)assert.equal(h.$(id).disabled,false,id);
});

test('recent drafts distinguish same-named folders and display actionable output states', async () => {
  const h = fixture(async () => ({drafts:[
    {session_id:'one',root:'C:/May/AA1',product:'AA1',last_status:'packaged',pending_count:2},
    {session_id:'two',root:'C:/June/AA1',product:'AA1',last_status:'package-failed'},
  ], warnings:[]}));
  await h.context.recent();
  const list = h.$('recent').innerHTML;
  assert.match(list, /<b>May\/AA1<\/b>.*待补 2 项/);
  assert.match(list, /<b>June\/AA1<\/b>.*上次输出失败/);
});

test('opening a different dropped folder saves the current draft and never confirms the supplement', async () => {
  const calls = [];
  const h = fixture(async (route, body) => {
    calls.push({route,body});
    if (route === '/api/save') return draft('draft',2);
    if (route === '/api/drop/preview') return {kind:'open',preview_id:'other-folder'};
    if (route === '/api/drop/apply') return {session:{...draft('other'), product:'BB2',root:'C:/BB2'}};
    if (route === '/api/recent?details=1') return [];
    assert.fail(route);
  });
  h.context.setSession(draft());
  h.S.dirty++;
  h.context.describeDrop({kind:'append', paths:['C:/BB2'], copy_count:2,
    single_folder:true, preview_id:'old-preview', copy_to:'C:/synthetic/copies', conflicts:[]});
  assert.equal(h.$('drop-open-folder').hidden, false);
  assert.match(h.$('drop-summary').textContent, /DEMO[\s\S]*BB2/);
  await h.$('drop-open-folder').onclick();
  assert.deepEqual(calls.map(item=>item.route), ['/api/save','/api/drop/preview','/api/drop/apply','/api/recent?details=1']);
  assert.equal(calls[1].body.session_id, undefined);
  assert.equal(calls[2].body.preview_id, 'other-folder');
  assert.equal(h.S.session.session_id, 'other');
});

test('partial output displays product, missing slots and the one-click pending review action', async () => {
  const h = fixture(async route => assert.fail(route));
  h.context.setSession(draft());
  h.S.job = {session_id:'draft',task_id:'partial',operation:'export-only',product:'DEMO',
    status:'packaged',colors:['Black','White'],slots:['MAIN','PT01'],zip_files:[],
    pending_count:2, missing:[{color:'White', slots:['PT01']}],asin_count:5};
  let resumed;
  h.context.window.resumePendingMappings = job => {resumed = job;};
  h.context.renderResult();
  const markup = h.$('result').innerHTML;
  assert.match(markup, /DEMO.*5 个 ASIN.*White 缺 PT01.*待补 2 项/);
  assert.match(markup, /data-job-action="resume-mapping"/);
  await h.$('result').onclick({target:{closest:()=>({dataset:{jobAction:'resume-mapping'}})}});
  assert.equal(resumed, h.S.job);
});

test('unchanged draft revision refreshes pending SKU links after a supplement', async () => {
  const next = {task_id:'supplement', session_id:'draft', status:'packaged', operation:'export-only',
    colors:['Red'], slots:['PT01'], pending_count:0, zip_files:[]};
  const latest = {...draft(), visible_job:next.task_id, last_output_job:next.task_id};
  const h = fixture(async route => {
    if (route === '/api/session/draft') return latest;
    if (route === '/api/task/supplement') return next;
    assert.fail(route);
  });
  h.context.window.resumePendingMappings = () => assert.fail('no old continuation should be available');
  const prior = {...draft(), last_output_job:'partial', pending_sku_task:'partial', pending_count:1};
  h.context.setSession(prior);
  h.S.job = next;
  prior.batch_sync_pending = true;
  await h.context.refreshRetryStatus(prior);
  assert.equal(h.S.session, prior);
  assert.equal(prior.last_output_job, 'supplement');
  assert.equal(prior.pending_sku_task, undefined);
  assert.equal(prior.pending_count, 0);
  assert.equal(h.$('sku-resume-button').hidden, true);
  assert.doesNotMatch(h.$('result').innerHTML, /待补|resume-mapping/);
  h.S.job = {...next, task_id:'partial', pending_count:1};
  h.context.renderResult();
  assert.doesNotMatch(h.$('result').innerHTML, /待补|resume-mapping/);
  Object.assign(latest, {pending_sku_task:'supplement', pending_count:2});
  h.context.presentRetryStatus(prior, latest);
  assert.equal(prior.pending_sku_task, 'supplement');
  assert.equal(h.$('sku-resume-button').hidden, false);
  h.S.job = next;
  h.context.renderResult();
  assert.equal(h.$('sku-resume-button').hidden, true);
  assert.match(h.$('result').innerHTML, /待补 2 项/);
});

test('ordinary generation only submits the approved SKU review for the current saved draft', async () => {
  const calls = [];
  const h = fixture(async (route, body) => {
    if (route === '/api/settings') return {output_root:'C:/exports'};
    assert.equal(route, '/api/preview');
    calls.push(body);
    return {summary:[], handled_colors:[], untouched_colors:[], output_count:1, asin_count:1};
  });
  h.context.setSession(draft());
  let selection = false;
  h.context.window.reviewSkuOutput = async body => {
    assert.equal(h.$('busy').hidden, true);
    assert.equal(body.scope.mode, 'all');
    assert.equal(body.revision, 1);
    return selection;
  };
  await h.context.preview('package');
  assert.equal(calls.length, 0);
  selection = 'synthetic-review';
  await h.context.preview('package');
  assert.equal(calls.length, 1);
  assert.equal(calls[0].review_id, selection);
  h.context.window.reviewSkuOutput = async () => {
    h.S.session.revision++;
    return selection;
  };
  await assert.rejects(h.context.preview('package'), /已过期/);
  assert.equal(calls.length, 1);
});
