const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const M = require('../app/assets/order-model-v32.js');

const asset = name => readFileSync(join(__dirname, '../app/assets', name), 'utf8');
const desktop = asset('addons-v34.js');
const slots = asset('addons-v33.js');
const base = asset('app-v32.js');
const section = (source, from, to) => source.slice(source.indexOf(from), source.indexOf(to, source.indexOf(from)));

function fixture() {
  function node(tag) {
    const events = {};
    let label = '', boxes = [];
    return {
      tag, children: [], classList: {toggle(name, enabled) { this[name] = enabled; }},
      set textContent(value) { label = value; this.children = []; },
      get textContent() { return label + this.children.map(child => child.textContent ?? child).join(''); },
      setAttribute(name, value) { this[name] = value; },
      set innerHTML(value) {
        boxes = [...value.matchAll(/<input type="checkbox" value="([^"]+)"([^>]*)>/g)]
          .map(([,value,attributes]) => ({value, checked: attributes.includes('checked')}));
      },
      append(...nodes) { this.children.push(...nodes); },
      replaceChildren(...nodes) { label = ''; this.children = nodes; },
      showModal() { this.open = true; },
      addEventListener(type, fn) { events[type] = fn; },
      dispatch(type, event) { events[type](event); },
      querySelectorAll(selector) { return selector === 'input' ? boxes : boxes.filter(box => box.checked); },
      querySelector(selector) { return this.querySelectorAll(selector)[0]; },
      focus() { this.focused = true; },
    };
  }
  const elements = new Map();
  const $ = id => {
    if (!elements.has(id)) elements.set(id, node(id));
    return elements.get(id);
  };
  const S = {
    session: { session_id: 'task-id' },
    scope: { mode: 'colors', colors: ['r Ed', 'Green'] },
    files: [
      {id:'one', source_path:'C:/AA1/a/cover.jpg', color:'Red', position:1, sha256:'hash-1'},
      {id:'two', source_path:'C:/AA1/b/cover.jpg', color:'Blue', position:2, sha256:'hash-2'},
      {id:'extra', source_path:'C:/AA1/extra.jpg', color:null, position:null, sha256:'hash-3'},
    ],
  };
  const document = {...node('document'), createElement:node};
  const context = { $, S, M, document, T33:{slotEpoch:0}, guarded:fn => fn, esc:String,
    actualColors:() => ['Red','Blue'] };
  context.window = context;
  vm.runInNewContext([
    asset('reorder-review.js'),
    section(desktop, 'const fileName =', 'const colorSwatches'),
    section(base, 'function thumbnailSource(', 'function thumbnailProblem('),
    section(slots, 'function resetSlotPreview(', 'function showSlotPreview('),
    section(slots, "$('slot-preview-dialog').addEventListener('close'", "$('slot-images').onclick"),
    section(desktop, 'function toggleBatchTools(', 'let visibleSessionId'),
    section(desktop, 'function fileLabels(', 'function drawPreparationPreview34('),
  ].join('\n'), context);
  return context;
}

test('review distinguishes a rewritten image from a replacement with identical bytes', () => {
  const { $, showReorderReview } = fixture();
  showReorderReview({
    changed_files: [
      {file:'Blue-2.png', content_changed:true, identity_changed:false},
      {file:'a & b/Red-1.png', content_changed:false, identity_changed:true},
    ],
    changes: [{color:'Blue', slot:'MAIN', before:[], after:['Blue-2.png'], from_slots:[]}],
    unplaced:['Red-9.png'], missing_files:['Blue-7.png'], previous_colors:['Red'],
    previous_product:'AA1', product:'AA1', catalog_changed:true,
  });
  assert.match($('drop-title').textContent, /1 个颜色的主图/);
  assert.match($('drop-summary').textContent, /Red.*全部颜色/);
  assert.match($('drop-summary').textContent, /不同版本的商品报告/);
  const panel = $('drop-conflicts');
  assert.match(panel.textContent, /Blue-2.png（内容已变化）/);
  assert.match(panel.textContent, /a & b\/Red-1.png（文件身份已变化）/);
  assert.match(panel.textContent, /转为额外图.*Red-9.png/);
  assert.match(panel.textContent, /未找到.*Blue-7.png/);
  const check = panel.children.at(-1).children[0];
  assert.equal(check.id, 'confirm-reorder');
  for (const checked of [false, true, false]) {
    check.checked = checked;
    check.onchange();
    assert.equal($('drop-new').disabled, !checked);
  }
});

test('desktop path, batch and rename controls start collapsed and the batch panel returns keyboard focus', () => {
  const html = asset('image-orderer-v34.html');
  const ids = [...html.matchAll(/\bid="([^"]+)"/g)].map(match => match[1]);
  assert.equal(ids.length, new Set(ids).size);
  assert.match(html, /<details id="paths">[\s\S]*?id="input-path"[\s\S]*?id="choose-output"/);
  assert.match(html, /<section id="batch-tools" hidden>[\s\S]*?<details class="advanced">/);
  assert.match(html, /id="slot-button"[^<]+<small>不改动原图/);
  assert.match(html, /id="organize-package"[^<]+<small>原图改名 · 额外图归档/);
  const { $, document } = fixture();
  $('batch-tools').hidden = true;
  $('batch-toggle').onclick();
  assert.equal($('batch-tools').hidden, false);
  assert.equal($('batch-toggle').ariaExpanded, 'true');
  document.dispatch('keydown', { key:'Escape', target:{closest:() => $('batch-tools')} });
  assert.equal($('batch-tools').hidden, true);
  assert.equal($('batch-toggle').ariaExpanded, 'false');
  assert.equal($('batch-toggle').focused, true);
});

test('slot selection starts with the task scope and can independently expand and restore it', () => {
  const { $, S, T33, showSlotSelection } = fixture();
  const initial = structuredClone(S);
  showSlotSelection();
  assert.equal($('export-color-mode').value, 'colors');
  assert.equal($('export-colors-box').hidden, false);
  assert.deepEqual($('export-colors').querySelectorAll('input:checked').map(box => box.value), ['Red']);
  assert.deepEqual($('export-slots').querySelectorAll('input:checked').map(box => box.value), ['MAIN']);
  assert.equal($('slot-scope').classList.warning, false);
  $('export-color-mode').value = 'all';
  $('export-color-mode').onchange();
  assert.equal($('slot-scope').classList.warning, true);
  assert.match($('slot-scope-note').textContent, /Blue/);
  $('export-slots').querySelectorAll('input')[3].checked = true;
  T33.slotPreview = {preview_id:'old'};
  const before = T33.slotEpoch;
  $('use-task-scope').onclick();
  assert.equal($('export-color-mode').value, 'colors');
  assert.equal($('export-colors-box').hidden, false);
  assert.deepEqual($('export-colors').querySelectorAll('input:checked').map(box => box.value), ['Red']);
  assert.deepEqual($('export-slots').querySelectorAll('input:checked').map(box => box.value), ['MAIN','PT03']);
  assert.equal($('slot-scope').classList.warning, false);
  assert.equal(T33.slotPreview, null);
  assert.ok(T33.slotEpoch > before);
  $('export-colors-all').onclick();
  assert.equal($('slot-scope').classList.warning, true);
  $('export-colors-none').onclick();
  assert.equal($('slot-zip').disabled, true);
  assert.equal($('slot-images').disabled, true);
  assert.deepEqual(S, initial);
  showSlotSelection();
  assert.equal($('export-color-mode').value, 'colors');
  assert.deepEqual($('export-colors').querySelectorAll('input:checked').map(box => box.value), ['Red']);
});

test('the shortcut cannot silently broaden an empty task scope', () => {
  const { $, S, showSlotSelection } = fixture();
  S.scope.colors = ['Green'];
  showSlotSelection();
  assert.equal($('slot-zip').disabled, true);
  assert.equal($('use-task-scope').disabled, true);
  assert.match($('slot-scope-note').textContent, /没有可选/);
  S.scope = {mode:'all', colors:[]};
  showSlotSelection();
  assert.equal($('slot-scope').hidden, true);
  assert.equal($('export-color-mode').value, 'all');
  assert.equal($('export-colors-box').hidden, true);
  assert.ok(!$('slot-zip').disabled);
});

test('a queued close event after returning to the selection does not cancel the new preview request', () => {
  const { $, T33, showSlotSelection, resetSlotPreview } = fixture();
  showSlotSelection();
  const dialog = $('slot-preview-dialog');
  T33.slotPreview = {preview_id:'old'};
  dialog.open = false;
  $('use-task-scope').onclick();
  resetSlotPreview(); // first step of the next preview request
  const epoch = T33.slotEpoch;
  dialog.dispatch('close');
  assert.equal(T33.slotEpoch, epoch);
  T33.slotPreview = {preview_id:'new'};
  dialog.dispatch('close');
  assert.equal(T33.slotPreview, null);
});

test('slot review keeps a color with no output and never promotes an attachment to MAIN', () => {
  const { $, S, drawSlotPreview34 } = fixture();
  const red = S.files[0];
  const plan = {
    colors:['Red','Blue'], slots:['MAIN'], missing:[{color:'Blue', slots:['MAIN']}],
    asin_count:2, output_count:2, delivery_root:'C:/out/AA1',
    entries:['B012345671','B012345672'].map(asin => ({...red,source:red.source_path,slot:'MAIN',asin})),
  };
  drawSlotPreview34(plan);
  const [first, second] = $('slot-preview-rows').children;
  assert.match($('slot-scope-warning').textContent, /Blue/);
  assert.match(first.textContent, /Red · 1 张源图 · 2 个 ASIN · 2 张成品/);
  assert.match(first.textContent, /B012345671、B012345672/);
  assert.match(second.textContent, /缺主图.*Blue.*0 张成品.*空位 MAIN/);
  const photo = first.children[0].children[0].children[0];
  assert.equal(photo.children[0].src, '/api/image/task-id/one?v=hash-1');
  photo.children[0].onerror();
  assert.equal(photo.textContent, '主图无法预览');
  plan.entries = [{...S.files[1],source:S.files[1].source_path,slot:'PT01',asin:'B012345673'}];
  drawSlotPreview34({...plan, colors:['Blue'], slots:['PT01'], missing:[], asin_count:1, output_count:1});
  assert.match($('slot-preview-rows').textContent, /未选主图/);
  assert.doesNotMatch($('slot-preview-rows').textContent, /缺主图|空位/);
});

test('restored slot confirmations use the approved ID and decline a different file at the same path', () => {
  const { $, S, drawSlotPreview34 } = fixture();
  const file = S.files[0];
  const entry = {...file, source:file.source_path, slot:'MAIN', asin:'B012345671'};
  const plan = {colors:['Red'], slots:['MAIN'], entries:[entry], missing:[], asin_count:1, output_count:1};
  file.sha256 = 'changed';
  drawSlotPreview34(plan);
  assert.match($('slot-preview-rows').textContent, /主图无法预览/);
  assert.equal($('slot-scope-warning').hidden, true);
  file.sha256 = entry.sha256;
  file.id = 'other';
  drawSlotPreview34(plan);
  assert.match($('slot-preview-rows').textContent, /主图无法预览/);
});

test('organizing identifies duplicate basenames, archived originals, returns and missing MAIN by color', () => {
  const { $, S, drawOrganizePreview34 } = fixture();
  const [red,blue,extra] = S.files;
  blue.source_path = 'C:/archive/old/b/cover.jpg';
  const plan = {
    operation:'organize', root:'C:/AA1', archive_root:'C:/archive/now', delivery_root:'C:/out/AA1',
    handled_colors:['Red','Blue',null], untouched_colors:['Green'],
    asin_by_color:{Red:['B012345671'],Blue:['B012345672']}, output_count:2, asin_count:2,
    summary:[
      {id:red.id,old:red.source_path,new:'C:/AA1/a/Red-1.jpg',color:'Red',slot:'MAIN'},
      {id:blue.id,old:blue.source_path,new:'C:/AA1/b/Blue-2.jpg',color:'Blue',slot:'PT01'},
      {id:extra.id,old:extra.source_path,new:'C:/archive/now/extra.jpg',color:null,extra:true},
    ],
  };
  drawOrganizePreview34(plan, 'package');
  const [first, second, third] = $('preview-rows').children;
  assert.match(first.textContent, /主图 MAIN · a\/cover.jpg/);
  assert.match(second.textContent, /缺主图.*取回 1 张.*B012345672.*空位 MAIN、PT02/);
  assert.match(third.textContent, /待指定颜色.*移入备用目录 1 张/);
  assert.doesNotMatch(third.textContent, /空位|缺主图/);
  assert.match($('preview-summary').textContent, /改名 2 张 · 移入备用目录 1 张.*取回 1 张\n本次跳过 Green/);
  for (const group of [second,third]) {
    group.open = true;
    group.dispatch('toggle');
    group.dispatch('toggle');
    assert.equal(group.children.length, 2);
  }
  assert.match(second.textContent, /b\/cover.jpg → 从备用目录取回 · PT01 · Blue-2.jpg/);
  assert.match(third.textContent, /C:\/AA1\/extra.jpg → C:\/archive\/now\/extra.jpg/);
  drawOrganizePreview34({...plan, operation:'rename-only', handled_colors:['Blue'], summary:[{
    ...plan.summary[1],new:'C:/archive/old/b/other.jpg',
  }]}, 'organize');
  assert.doesNotMatch($('preview-rows').textContent, /取回|空位|ASIN|归档/);
  assert.match($('preview-summary').textContent, /只替换勾选图片/);
});
