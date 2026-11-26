const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = readFileSync(path.join(__dirname, '../app/assets/addons-v33.js'), 'utf8');
const task = {task_id: 'prep-' + '1'.repeat(24), status: 'queued', mode: 'merge', total: 2};

for (const entry of ['accepted submission', 'history entry']) {
  test(`failed status polling can leave and reattach the same ${entry}`, async () => {
    const elements = new Map();
    const $ = id => {
      if (!elements.has(id)) elements.set(id, {dataset: {}, hasAttribute: name => id === 'close' && name === 'data-close'});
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
    let queries = 0, requests = 0, available = false;
    const context = vm.createContext({
      $, S: {working: false, session: {}},
      render() {}, renderResult() {}, setSession() {}, esc: value => String(value ?? ''),
      guarded: fn => fn, notice() {}, recent: async () => {}, setTimeout: queueMicrotask,
      async flush() { assert.fail('must open the original batch without touching any draft'); },
      async api(route, body) {
        if (route === '/api/prep-run') {
          assert.equal(body.preview_id, 'confirmed-preview');
          requests++;
          return task;
        }
        if (route === '/api/prep-task/' + task.task_id) {
          queries++;
          if (!available) throw Error('synthetic query failure');
          return {...task, status: 'merge-ready', image_count: 2};
        }
        if (route === '/api/prep-recent' && available) return [];
        assert.fail(`unexpected request ${route}`);
      },
    });
    vm.runInContext(source, context);
    dialog.showModal();
    if (entry === 'accepted submission') {
      vm.runInContext("T33.prepPreview = {preview_id: 'confirmed-preview'}", context);
      await $('prep-execute').onclick();
    } else {
      await $('prep-history').onclick({target: {closest: () => ({dataset: {prepHistory: task.task_id}})}});
    }
    assert.equal(queries, 3);
    assert.match($('prep-result').innerHTML, new RegExp(task.task_id));
    assert.match($('prep-result').innerHTML, /synthetic query failure/);
    assert.equal($('close').disabled, false);
    assert.equal($('resume').disabled, false);
    assert.equal($('prep-preview').disabled, true);
    assert.equal($('prep-execute').disabled, true);
    handlers.get('cancel')({preventDefault: () => assert.fail('Escape must remain available after lookup fails')});
    $('close').onclick();
    assert.equal(dialog.open, false);

    await $('prep-button').onclick();
    assert.equal(dialog.open, true);
    assert.match($('prep-result').innerHTML, new RegExp(task.task_id));
    available = true;
    await $('prep-result').onclick({target: {closest: () => $('resume')}});
    assert.equal(queries, 4);
    assert.equal(requests, entry === 'accepted submission' ? 1 : 0);
    assert.match($('prep-result').innerHTML, /合并完成/);
    assert.equal(vm.runInContext('T33.prepPending', context), null);
    assert.equal($('prep-preview').disabled, false);
  });
}
