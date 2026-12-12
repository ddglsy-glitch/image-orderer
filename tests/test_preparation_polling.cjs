const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const asset = filename => readFileSync(path.join(__dirname, '../app/assets', filename), 'utf8');
const app = asset('app-v32.js');
const stateSource = app.match(/^const S=\{[\s\S]*?^};/m)[0];
const changeSource = app.match(/^function change\(fn\).*$/m)[0];
const recentSource = app.slice(app.indexOf('let recentRequest'), app.indexOf('function recent('));
const prepSource = asset('addons-v33.js');
const desktopSource = asset('addons-v34.js');
const batchId = 'prep-' + '1'.repeat(24);

function harness(api, save = state => assert.equal(state.saved, state.dirty)) {
  const elements = new Map();
  const $ = id => {
    if (!elements.has(id)) {
      elements.set(id, {
        dataset: {},
        hidden: true,
        hasAttribute: name => id === 'close' && name === 'data-close',
        addEventListener() {},
        append() {},
        querySelector() { return null; },
        querySelectorAll() { return []; },
      });
    }
    return elements.get(id);
  };
  const dialog = $('prep-dialog');
  const handlers = new Map();
  dialog.addEventListener = (kind, fn) => handlers.set(kind, fn);
  dialog.showModal = () => { dialog.open = true; };
  dialog.close = () => { dialog.open = false; };
  dialog.querySelectorAll = () => [$('close'), $('prep-preview'), $('prep-execute'), $('prep-mode'),
    ...(String($('prep-result').innerHTML).includes('data-prep-action="resume"') ? [$('resume')] : [])];
  $('resume').dataset.prepAction = 'resume';
  $('close').onclick = () => dialog.close();
  const notes = [], opened = [], drafts = new Map();
  const context = vm.createContext({
    $, api, esc: value => String(value ?? ''),
    render() {}, renderResult() {}, batchRunning() { return false; },
    canLeaveFailedSync() { return false; }, initializePage: async () => {},
    setSession(state) {
      const stateStore = vm.runInContext('S', context);
      Object.assign(stateStore, {
        session: state, files: state.files.map(row => ({...row})), history: [],
        scope: state.scope, active: state.active_color, extra: [...state.extra_colors],
        drag_behavior: state.drag_behavior || 'insert',
        checked: new Set(), failed: new Set(), dirty: 0, saved: 0,
      });
      context.render();
    },
    async loadSession(id) { opened.push(id); context.setSession({...drafts.get(id)}); },
    guarded: fn => fn, notice: message => notes.push(message), setTimeout: queueMicrotask,
    busy(value) { $('busy').hidden = !value; },
    scopeQueue: Promise.resolve(),
    async flush() { await save(vm.runInContext('S', context)); },
    document: {
      addEventListener() {}, createElement() { return {}; }, querySelectorAll() { return []; },
      querySelector(selector) { return selector === 'dialog[open]' && dialog.open ? dialog : null; },
    },
    window: {addEventListener() {}},
    paint() {},
    recent: async () => {},
  });
  vm.runInContext([stateSource, changeSource, recentSource].join('\n'), context);
  vm.runInContext(prepSource, context);
  vm.runInContext(desktopSource, context);
  const S = vm.runInContext('S', context);
  return {
    $, S, context, dialog, handlers, notes, opened, drafts,
    preview(data) { context.preview = data; vm.runInContext('T33.prepPreview = preview', context); },
    resume: () => $('prep-result').onclick({target: {closest: () => $('resume')}}),
    undo: () => $('prep-result').onclick({target: {closest: () => ({dataset: {prepAction: 'undo'}})}}),
    openDraft: id => $('recent').onclick({target: {closest: () => ({dataset: {session: id}})}}),
  };
}

test('an accepted preparation is retained through read failures and reattached without resubmission', async () => {
  let queries = 0, submissions = 0, available = false;
  const task = {task_id: batchId, status: 'queued', mode: 'merge', total: 2};
  const h = harness(async (route, body) => {
    if (route === '/api/prep-run') {
      assert.equal(body.preview_id, 'confirmed-preview');
      submissions++;
      return task;
    }
    if (route === '/api/prep-task/' + batchId) {
      queries++;
      if (!available) throw Error('synthetic query failure');
      return {...task, status: 'merge-ready', image_count: 2};
    }
    assert.ok(route === '/api/prep-recent?details=1' || route === '/api/recent?details=1');
    return [];
  });
  h.dialog.showModal();
  h.preview({preview_id: 'confirmed-preview', mode: 'merge'});
  await h.$('prep-execute').onclick();
  assert.equal(queries, 3);
  assert.match(h.$('prep-result').innerHTML, new RegExp(batchId));
  assert.match(h.$('prep-result').innerHTML, /synthetic query failure/);
  assert.equal(h.$('close').disabled, false);
  assert.equal(h.$('resume').disabled, false);
  assert.equal(h.$('prep-preview').disabled, true);
  h.handlers.get('cancel')({preventDefault: () => assert.fail('Escape must close after lookup fails')});
  h.$('close').onclick();

  await h.$('prep-button').onclick();
  assert.equal(h.dialog.open, true);
  assert.match(h.$('prep-result').innerHTML, new RegExp(batchId));
  available = true;
  await h.resume();
  assert.equal(queries, 4);
  assert.equal(submissions, 1);
  assert.match(h.$('prep-result').innerHTML, /合并完成/);
  assert.equal(h.$('prep-preview').disabled, false);
});

for (const readOnce of [false, true]) {
  test('a history entry that disappears ' + (readOnce ? 'after its first read' : 'before its first read') + ' releases the panel', async () => {
    let queries = 0, historyRequests = 0;
    const task = {task_id: batchId, status: 'running', total: 1, mode: 'suffix', destination: 'C:/synthetic'};
    const h = harness(async route => {
      if (route === '/api/prep-task/' + batchId) {
        if (++queries === 1 && readOnce) return task;
        throw Error('找不到文件夹准备批次');
      }
      assert.equal(route, '/api/prep-recent?details=1');
      return ++historyRequests === 1 ? [task] : [];
    });
    await h.$('prep-button').onclick();
    assert.match(h.$('prep-history').innerHTML, new RegExp(batchId));
    await h.$('prep-history').onclick({target: {closest: () => ({dataset: {prepHistory: batchId}})}});
    assert.equal(queries, readOnce ? 4 : 3);
    assert.match(h.notes[0], /找不到文件夹准备批次/);
    assert.match(h.$('prep-history').innerHTML, /没有可显示的准备记录/);
    assert.equal(h.$('prep-preview').disabled, false);
    assert.equal(vm.runInContext('T33.prepPending', h.context), null);
    h.$('close').onclick();

    await h.$('prep-button').onclick();
    assert.equal(h.dialog.open, true);
    assert.equal(h.$('prep-preview').disabled, false);
  });
}

test('a history list error leaves the preparation panel available', async () => {
  const h = harness(async route => {
    assert.equal(route, '/api/prep-recent?details=1');
    throw Error('synthetic unreadable history');
  });
  await h.$('prep-button').onclick();
  assert.equal(h.dialog.open, true);
  assert.match(h.$('prep-history').textContent, /synthetic unreadable history/);
  assert.equal(h.$('prep-preview').disabled, false);
});

test('completed preparation releases the workspace while its two recent lists are still loading', async () => {
  const delayed = [];
  const task = {task_id: batchId, status: 'merge-ready', image_count: 2, mode: 'merge'};
  const h = harness(async route => {
    if (route === '/api/prep-run') return task;
    return new Promise((resolve, reject) => delayed.push({route, resolve, reject}));
  });
  h.dialog.showModal();
  h.preview({preview_id: 'confirmed-preview', mode: 'merge'});
  const preparation = h.$('prep-execute').onclick();
  await new Promise(resolve => setImmediate(resolve));
  const working = h.S.working;
  assert.match(h.$('prep-result').innerHTML, /合并完成/);
  assert.deepEqual(delayed.map(item => item.route).sort(), ['/api/prep-recent?details=1', '/api/recent?details=1']);
  for (const request of delayed) {
    if (request.route === '/api/recent?details=1') request.reject(Error('synthetic recent draft error'));
    else request.resolve([]);
  }
  const error = await preparation.catch(error => error);
  assert.equal(working, false, 'completed preparation should release controls before either history reply');
  assert.equal(error, undefined);
  assert.match(h.$('prep-result').innerHTML, /合并完成/);
});

test('dropping two folders opens the preparation panel before its history replies', async () => {
  let releaseHistory;
  const h = harness(async route => {
    if (route === '/api/drop/preview') return {kind: 'merge', paths: ['C:/synthetic/one', 'C:/synthetic/two']};
    assert.equal(route, '/api/prep-recent?details=1');
    return new Promise(resolve => { releaseHistory = resolve; });
  });
  const received = h.context.receivePaths(['C:/synthetic/one', 'C:/synthetic/two']);
  await new Promise(resolve => setImmediate(resolve));
  const panelReady = h.dialog.open && h.$('busy').hidden;
  releaseHistory([]);
  await received;
  assert.equal(panelReady, true);
  assert.equal(h.$('prep-sources').value, 'C:/synthetic/one\nC:/synthetic/two');
});

test('an older preparation history reply does not replace the completed batch list', async () => {
  let releaseOlder;
  const h = harness(async route => {
    assert.equal(route, '/api/prep-recent?details=1');
    if (!releaseOlder) return new Promise(resolve => { releaseOlder = resolve; });
    return [{task_id: batchId, mode: 'merge', status: 'merge-ready', destination: 'C:/synthetic/result'}];
  });
  const older = h.context.prepHistory();
  await h.context.prepHistory();
  releaseOlder([]);
  await older;
  assert.match(h.$('prep-history').innerHTML, new RegExp(batchId));
});

const draft = (id, revision = 1, filename = 'Red-1.png') => ({
  session_id: id, root: 'C:/synthetic', revision, catalog_version: 'catalog',
  product: 'DEMO', active_color: 'Red', scope: {mode: 'all', colors: []}, extra_colors: [],
  files: [{id: 'photo', source_path: 'C:/synthetic/' + filename, file_id: [1, 2],
    sha256: 'unchanged', size: 20, color: 'Red', position: 2}],
});

function suffixHarness() {
  const task = {task_id: batchId, status: 'queued', mode: 'suffix', total: 1};
  let taskAvailable = false, draftAvailable = false, submissions = 0;
  const h = harness(async route => {
    if (route === '/api/prep-run') {
      submissions++;
      return task;
    }
    if (route === '/api/prep-task/' + batchId) {
      if (!taskAvailable) throw Error('synthetic unavailable task');
      return {...task, status: 'renamed', image_count: 1};
    }
    if (route === '/api/session/affected') {
      if (!draftAvailable) throw Error('synthetic unavailable draft');
      return draft('affected', 2, 'Red-1-.png');
    }
    if (route === '/api/recent?details=1' || route === '/api/prep-recent?details=1') return [];
    assert.fail('Unexpected request ' + route);
  });
  h.context.setSession(draft('affected'));
  h.preview({preview_id: 'suffix-preview', mode: 'suffix', session_revisions: {affected: 1, otherAffected: 4}});
  h.dialog.showModal();
  return Object.assign(h, {
    allowTask() { taskAvailable = true; },
    allowDraft() { draftAvailable = true; },
    submissions: () => submissions,
  });
}

test('suffix preview and completion disclose same-name replacements and leave a stale draft alone', async () => {
  const warning = '草稿 stale 的同名图片身份或内容已变化：C:/synthetic/Red.png。';
  const plan = {preview_id: 'confirmed', mode: 'suffix', rows: [], sources: ['C:/synthetic'], skipped_non_images: 0,
    destination: 'C:/synthetic', session_revisions: {stale: 1}, suffix_draft_warnings: [warning]};
  const h = harness(async route => {
    if (route === '/api/prep-preview') return plan;
    if (route === '/api/prep-run') return {task_id: batchId, mode: 'suffix', status: 'renamed',
      affected_session_ids: [], suffix_draft_warnings: [warning]};
    if (route === '/api/prep-recent?details=1' || route === '/api/recent?details=1') return [];
    assert.fail('Unexpected request ' + route);
  });
  const messages = [];
  h.context.busy = () => {};
  h.context.document.createElement = () => ({});
  h.$('prep-result').append = item => messages.push(item.textContent);
  h.context.setSession(draft('stale'));
  h.dialog.showModal();
  h.$('prep-mode').value = 'suffix';
  await h.$('prep-preview').onclick();
  assert.ok(h.$('prep-summary').textContent.includes(warning));
  await h.$('prep-execute').onclick();
  assert.ok(messages.includes(warning));
  assert.equal(h.S.working, false);
  assert.equal(h.S.session.revision, 1);
});

test('a suffix keeps the current layout read-only until its paths are synchronized', async () => {
  const h = suffixHarness();
  h.S.history.push({files: [{...h.S.files[0], position: 1}]});
  h.S.checked.add('photo');
  await h.$('prep-execute').onclick();
  assert.equal(h.S.working, true);
  assert.equal(h.S.batchWorking, false);
  assert.equal(h.$('close').disabled, false);
  assert.equal(h.$('resume').disabled, false);
  assert.match(h.$('drop-recovery-warning').textContent, /图片名称待同步/);
  h.$('close').onclick();
  assert.throws(() => vm.runInContext("change(() => assert.fail('editing must be locked'))", h.context), /请等待当前操作完成/);
  assert.equal(h.S.dirty, 0);

  await h.openDraft('affected');
  assert.equal(h.dialog.open, true);
  assert.equal(h.opened.length, 0);
  assert.equal(h.S.history.length, 1);
  h.allowTask();
  await h.resume();
  assert.equal(h.S.working, true, 'a terminal task cannot unlock the draft before its refresh succeeds');
  assert.match(h.$('prep-result').innerHTML, /synthetic unavailable draft/);
  h.allowDraft();
  await h.resume();
  assert.equal(h.S.working, false);
  assert.equal(h.S.session.revision, 2);
  assert.equal(h.S.files[0].source_path, 'C:/synthetic/Red-1-.png');
  assert.equal(h.S.files[0].position, 2);
  assert.equal(h.S.history[0].files[0].source_path, 'C:/synthetic/Red-1-.png');
  assert.equal(h.S.history[0].files[0].position, 1);
  assert.equal(h.S.checked.has('photo'), true);
  assert.equal(h.submissions(), 1);
});

test('affected draft IDs stay protected after navigation while other drafts can be edited', async () => {
  const h = suffixHarness();
  h.drafts.set('affected', draft('affected'));
  h.drafts.set('otherAffected', draft('otherAffected', 4));
  h.drafts.set('unrelated', draft('unrelated'));
  await h.$('prep-execute').onclick();
  h.$('close').onclick();
  await h.openDraft('unrelated');
  assert.equal(h.S.session.session_id, 'unrelated');
  assert.equal(h.S.working, false);
  await h.openDraft('otherAffected');
  assert.equal(h.S.session.session_id, 'otherAffected');
  assert.equal(h.S.working, true);
  await h.openDraft('affected');
  assert.equal(h.S.session.session_id, 'affected');
  assert.equal(h.S.working, true);
  assert.deepEqual(h.opened, ['unrelated', 'otherAffected', 'affected']);
});

test('suffix undo saves queued layout changes and protects the drafts it actually updated', async () => {
  const affected = 'openedAfterSuffix', previous = draft(affected, 1, 'Red-1-.png');
  const renamed = {task_id: batchId, status: 'renamed', mode: 'suffix', affected_session_ids: ['originalDraft']};
  let undone = false, draftAvailable = false;
  const events = [];
  const h = harness(async route => {
    if (route === '/api/prep-recent?details=1') return {tasks:[renamed],warnings:['another-private-batch']};
    if (route === '/api/recent?details=1') return [];
    if (route === '/api/prep-task/' + batchId) return renamed;
    if (route === '/api/prep-undo') {
      events.push('undo');
      undone = true;
      return {...renamed, status: 'undone', affected_session_ids: [affected, 'originalDraft']};
    }
    assert.equal(route, '/api/session/' + affected);
    if (!undone) return {...previous};
    if (!draftAvailable) throw Error('synthetic unavailable draft after undo');
    const latest = draft(affected, 3);
    latest.files[0].position = 3;
    return latest;
  }, state => {
    if (state.dirty === state.saved) return;
    events.push('save');
    state.session.revision++;
    state.saved = state.dirty;
  });
  h.context.setSession({...previous});
  await h.$('prep-button').onclick();
  assert.match(h.$('prep-history').innerHTML, /1 个准备批次暂时无法读取/);
  assert.doesNotMatch(h.$('prep-history').innerHTML, /another-private-batch/);
  await h.$('prep-history').onclick({target: {closest: () => ({dataset: {prepHistory: batchId}})}});
  h.S.history.push({files: [{...h.S.files[0]}]});
  let settleScope;
  h.context.scopeQueue = new Promise(resolve => {
    settleScope = () => {
      h.S.files[0].position = 3;
      h.S.dirty++;
      events.push('queued change');
      resolve();
    };
  });
  const request = h.undo();
  await Promise.resolve();
  assert.deepEqual(events, []);
  settleScope();
  await request;
  assert.deepEqual(events, ['queued change', 'save', 'undo']);
  assert.equal(h.S.working, true);
  assert.equal(h.S.files[0].position, 3);
  h.$('close').onclick();
  assert.throws(() => vm.runInContext('change(() => [])', h.context), /请等待当前操作完成/);

  await h.$('prep-button').onclick();
  draftAvailable = true;
  await h.resume();
  assert.equal(h.S.working, false);
  assert.equal(h.S.files[0].source_path, 'C:/synthetic/Red-1.png');
  assert.equal(h.S.files[0].position, 3);
  assert.equal(h.S.history[0].files[0].source_path, 'C:/synthetic/Red-1.png');
  assert.deepEqual(events, ['queued change', 'save', 'undo']);
});
