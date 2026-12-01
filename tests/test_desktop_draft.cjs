const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const asset = filename => readFileSync(path.join(__dirname, '../app/assets', filename), 'utf8');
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
  app.split(/\r?\n/).find(line => line.startsWith("$('boards').addEventListener('error'")),
].join('\n');
const desktop = asset('addons-v34.js');

test('retained ordinary and slot results link to the ZIP version displayed by each window', () => {
  const slot = asset('addons-v33.js');
  const start = slot.indexOf('renderResult=function()');
  const slotResult = slot.slice(start, slot.indexOf('function invalidatePrep', start));
  for (const operation of ['organize', 'export-only']) {
    const h = fixture(async () => assert.fail('rendering a download should not make a request'));
    vm.runInContext(section('function renderResult()', 'async function preview('), h.context);
    if (operation === 'export-only') vm.runInContext(slotResult, h.context);
    const displayed = {session_id:'draft', task_id:'old-job', status:'packaged',
      operation, image_count:1, colors:['Red'], slots:['MAIN'],
      zip_files:['C:/synthetic/old-name.zip']};
    const render = version => {
      h.S.job = {...displayed, zip_output:version};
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
        querySelector(selector) { return id === 'draft-discard-dialog' ? dialogLabels[selector] ?? null : null; },
        querySelectorAll() { return []; },
        replaceChildren() {},
        showModal() { this.open = true; },
        close(value = '') { this.open = false; this.returnValue = value; handlers.get('close')?.(); },
      });
    }
    return elements.get(id);
  };
  const timers = [], downloads = [], notes = [];
  function createElement(kind) {
    if (kind === 'a') return {click() { downloads.push({...this}); }, remove() {}};
    if (kind !== 'template') return {};
    const card = {dataset: {}, style: {setProperty() {}}, classList: {toggle() {}}};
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
          replaceWith(error) { card.img = null; card.error = error; },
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
    $, context, timers, downloads, notes, getBlob: () => blob, S: vm.runInContext('S', context),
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

test('ordinary output preview uses the CLI shared default set after the page loaded', async () => {
  const routes = [];
  const h = fixture((route, body) => {
    routes.push(route);
    if (route === '/api/settings') return {output_root:'C:/shared-from-cli'};
    assert.equal(route, '/api/preview');
    assert.equal(body.output_root, undefined);
    assert.equal(body.action, 'images');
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

test('reloading the same draft rebuilds a thumbnail that previously failed to load', () => {
  const h = fixture(async route => assert.fail('Unexpected request ' + route));
  h.context.setSession(draft());
  const card = () => vm.runInContext('imageCard(S.files[0])', h.context);
  const original = card();
  assert.ok(original.img);
  h.$('boards').handlers.get('error')({target: original.img});
  assert.equal(h.S.failed.has('one'), true);
  assert.equal(card().img, null);

  h.context.setSession(draft());
  assert.equal(h.S.failed.has('one'), false);
  assert.notEqual(card(), original);
  assert.ok(card().img);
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
    assert.equal(route, '/api/catalog');
    throw Error('synthetic report check failure');
  });
  vm.runInContext(section('async function catalogForVersion(', 'function setSession('), h.context);
  h.S.latestCatalog = pinned;
  await h.clickRecent('draft');
  assert.equal(h.S.catalog, pinned);
  assert.equal(h.S.session.catalog_version, pinned.version);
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
  h.context.fetch = async route => {
    assert.equal(route, '/api/export');
    return {ok:true, headers:new Map([['Content-Disposition', "attachment; filename*=UTF-8''" +
                                                     encodeURIComponent(filename)]]), blob:async () => new Blob(['{}'])};
  };
  vm.runInContext(section('async function saveOrderDownload(', 'function library('), h.context);
  await h.context.downloadOrder(false);
  assert.equal(h.downloads[0].download, filename);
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
