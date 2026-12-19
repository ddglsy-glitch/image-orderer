const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const M = require('../app/assets/order-model-v32.js');

const source = readFileSync(path.join(__dirname, '../app/assets/liquidation.js'), 'utf8');

function fixture(preview) {
  const elements = new Map();
  const makeElement = () => ({
    children: [], value: '', textContent: '',
    addEventListener() {}, focus() {}, removeAttribute() {}, querySelectorAll() { return []; },
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = nodes; },
    showModal() { this.open = true; },
    close() { this.open = false; },
  });
  function $(id) {
    if (!elements.has(id)) elements.set(id, makeElement());
    return elements.get(id);
  }
  let selected;
  $('liquidation-mode').querySelector = selector => {
    if (selector === ':checked') return {value: selected};
    const value = selector.match(/value="(.+?)"/)[1];
    return {set checked(flag) { if (flag) selected = value; }};
  };
  const requests = [];
  const window = {addEventListener() {}};
  const context = {
    $, window, document: {createElement: makeElement}, S: {}, M, mayReceiveDrop: () => true,
    async api(route, body) {
      if (route === '/api/settings') return {output_root: 'out'};
      if (route === '/api/liquidation/template') return {is_default:true, format:'JPEG'};
      if (route === '/api/liquidation/preview') {
        requests.push(body);
        return {mode: body.mode, slots: body.slots, output_root: 'out', groups: [], problems: [], ...preview(body)};
      }
      if (route === '/api/liquidation/run' && body.preview_id === 'complete') {
        const slots = requests.at(-1).slots;
        return {archives: [], slots, asin_count:2, image_count:2*slots.length, zip_count:1, output_dir:'out/complete'};
      }
      throw Error('Unexpected API call ' + route);
    },
  };
  vm.runInNewContext(source, context);
  return {$, requests, window};
}

const complete = {
  preview_id:'complete', asin_count:2, image_count:18, zip_count:1,
  groups:[{product:'AA12345678', parent_asin:'B000000001', asins:['B000000001','B000000002']}],
};

test('liquidation presets, custom positions, back navigation and reset on reopen', async () => {
  const {$, requests} = fixture(body => ({...complete, image_count:2*body.slots.length}));
  await $('liquidation-button').onclick();
  const slots = $('liquidation-slots').children.map(label => label.children[0]);
  const checked = () => slots.filter(box => box.checked).map(box => box.value);
  const all = Array.from({length:9}, (_, i) => M.slot(i+1));
  assert.deepEqual(checked(), all);
  assert.match($('liquidation-slot-count').textContent, /9\/9/);
  $('liquidation-input').value = 'B000000001 B000000002';
  $('liquidation-slots-main').onclick();
  assert.deepEqual(checked(), ['MAIN']);
  $('liquidation-slots-aux').onclick();
  assert.deepEqual(checked(), all.slice(1));
  $('liquidation-slots-none').onclick();
  assert.equal($('liquidation-preview').disabled, true);
  assert.match($('liquidation-slot-count').textContent, /至少选择/);
  slots[3].checked = slots[6].checked = true;
  $('liquidation-slots').onchange();
  assert.match($('liquidation-slot-count').textContent, /2\/9/);
  assert.equal($('liquidation-preview').disabled, false);
  await $('liquidation-preview').onclick();
  assert.deepEqual([...requests[0].slots], ['PT03', 'PT06']);
  assert.match($('liquidation-review-summary').textContent, /4 张图片[\s\S]*附图3（PT03）.*附图6（PT06）/);
  $('liquidation-back').onclick();
  assert.deepEqual(checked(), ['PT03', 'PT06']);
  $('liquidation-slots-all').onclick();
  assert.deepEqual(checked(), all);
  $('liquidation-slots-main').onclick();
  await $('liquidation-preview').onclick();
  await $('liquidation-run').onclick();
  assert.match($('liquidation-result-summary').textContent, /2 张图片[\s\S]*主图（MAIN）/);
  $('liquidation-close').onclick();
  await $('liquidation-button').onclick();
  assert.deepEqual(checked(), all);
});

test('refuses a preview that expands selected slots to all nine', async () => {
  const {$} = fixture(() => ({...complete, slots:Array.from({length:9}, (_, i) => M.slot(i+1))}));
  await $('liquidation-button').onclick();
  $('liquidation-input').value = 'B000000001';
  $('liquidation-slots-main').onclick();
  await $('liquidation-preview').onclick();
  assert.match($('liquidation-error').textContent, /位置与选择不一致/);
  assert.equal($('liquidation-run').disabled, true);
});

test('manual input reminds users about parents and distinguishes 10-character product codes', async () => {
  const {$, requests} = fixture(body => {
    if (body.mode === 'product') return complete;
    if (body.confirm_asins) return {preview_id:'explicit', asin_count:1, image_count:9, zip_count:1};
    return {problems:[{input: body.values, message:'与已知款号相同', looks_like_product:true}]};
  });
  await $('liquidation-button').onclick();
  assert.match($('liquidation-input-tip').textContent, /整款清算.*父 ASIN/);
  $('liquidation-input').value = 'AA12345678';
  await $('liquidation-preview').onclick();
  assert.match($('liquidation-review-hint').textContent, /父 ASIN/);
  assert.equal($('liquidation-run').disabled, true);
  assert.equal($('liquidation-as-asins').hidden, false);
  await $('liquidation-as-asins').onclick();
  assert.equal($('liquidation-run').disabled, false);
  $('liquidation-back').onclick();
  await $('liquidation-preview').onclick();
  await $('liquidation-as-products').onclick();
  assert.deepEqual(requests.map(req => [req.mode, req.confirm_asins]),
    [['asin', false], ['asin', true], ['asin', false], ['product', false]]);
  assert.match($('liquidation-review-summary').textContent, /1 个父 ASIN，1 个子 ASIN/);
});

test('partial selection is explicit and keeps the skipped product available for follow-up', async () => {
  const {$, requests} = fixture(body => body.values.includes('BB2')
    ? {...complete, preview_id:null, problems:[{input:'BB2', product:'BB2', message:'存在 T02'}]} : complete);
  await $('liquidation-button').onclick();
  $('liquidation-mode').querySelector('[value="product"]').checked = true;
  $('liquidation-input').value = 'AA12345678 BB2';
  $('liquidation-slots-main').onclick();
  await $('liquidation-preview').onclick();
  assert.equal($('liquidation-run').disabled, true);
  assert.equal($('liquidation-complete-only').hidden, false);
  await $('liquidation-complete-only').onclick();
  assert.equal(requests[1].values, 'AA12345678');
  assert.deepEqual(requests.map(req => [...req.slots]), [['MAIN'], ['MAIN']]);
  assert.match($('liquidation-review-summary').textContent, /跳过.*BB2/);
  assert.equal($('liquidation-run').disabled, false);
  await $('liquidation-run').onclick();
  assert.match($('liquidation-result-summary').textContent, /跳过.*BB2/);
  assert.equal($('liquidation-remaining').hidden, false);
  $('liquidation-remaining').onclick();
  assert.equal($('liquidation-input').value, 'BB2');
  assert.match($('liquidation-slot-count').textContent, /1\/9/);
  assert.equal($('liquidation-setup').hidden, false);
});

test('reviewing a T02 choice opens the matching product and refreshes the original request', async () => {
  let fixed = false;
  const {$, requests, window} = fixture(() => fixed ? complete : {
    problems: [{input:'aa12345678', product:'AA12345678', message:'存在 T02'}],
  });
  window.reviewLiquidationProduct = async product => {
    assert.equal(product, 'AA12345678');
    fixed = true;
    return true;
  };
  await $('liquidation-button').onclick();
  $('liquidation-mode').querySelector('[value="product"]').checked = true;
  $('liquidation-input').value = 'aa12345678';
  await $('liquidation-preview').onclick();
  assert.equal($('liquidation-run').disabled, true);
  const button = $('liquidation-problem-list').children[0].children.at(-1);
  await button.onclick();
  assert.deepEqual(requests.map(req => req.values), ['aa12345678', 'aa12345678']);
  assert.equal($('liquidation-run').disabled, false);
});
