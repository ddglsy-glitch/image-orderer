'use strict';

const nativeDrop = {busy: false, plan: null, depth: 0};
const nativeCloseSaveTimeout = 10000;
let nativeCloseRequest, nativeCloseSave, nativeCloseLocked = false;
let serviceExitState = 'idle';
const fileName = path => String(path || '').split(/[\\/]/).pop();

const colorSwatches = {
  black:'#252525', white:'#fdfdfa', cream:'#f4e6c9', ivory:'#f9f5e5', offwhite:'#f1efe6',
  apricot:'#e8b999', beige:'#d7c5a7', khaki:'#beaa80', camel:'#bb8c62', tan:'#ccab86',
  red:'#b9343d', burgundy:'#791d37', wine:'#7f2945', winered:'#82233a', brickred:'#a54737',
  blue:'#3f70b2', royalblue:'#3155b5', lightblue:'#a4cde7', navy:'#263650', navyblue:'#263650',
  skyblue:'#8bc4e6', denim:'#52768f', teal:'#307e83', turquoise:'#4eafa8',
  green:'#478058', darkgreen:'#315646', olive:'#828452', sage:'#9aa98b', forestgreen:'#335e47',
  armygreen:'#6c7352', mint:'#addaca', grey:'#919598', gray:'#919598', charcoal:'#52575a',
  lightgray:'#c9cccd', lightgrey:'#c9cccd', darkgrey:'#64696c', darkgray:'#64696c',
  brown:'#82583e', coffee:'#76503d', chocolate:'#623e32', pink:'#e4a1b8', hotpink:'#d45f95',
  blush:'#e7baba', rose:'#c97b8f', purple:'#806096', lavender:'#b1a0cd', lilac:'#bea6d3',
  yellow:'#e4c854', mustard:'#b79b36', orange:'#df9853', coral:'#d78372', silver:'#b4bdc2', gold:'#c4a558',
  黑:'#252525', 白:'#fdfdfa', 杏:'#e8b999', 米:'#d7c5a7', 卡其:'#beaa80', 棕:'#82583e',
  红:'#b9343d', 酒红:'#7f2945', 蓝:'#3f70b2', 浅蓝:'#a4cde7', 藏蓝:'#263650', 深蓝:'#263650',
  绿:'#478058', 灰:'#919598', 浅灰:'#c9cccd', 粉:'#e4a1b8', 紫:'#806096', 黄:'#e4c854', 橙:'#df9853'
};
paint = function(color) {
  const key = String(color || '').toLowerCase().replace(/[\s_-]/g,'').replace(/色$/,'');
  return Object.hasOwn(colorSwatches,key) ? colorSwatches[key] : '#90958e';
};

function prettyTime(value) {
  if (!value) return '';
  const date = new Date(value);
  return Number.isNaN(+date) ? '' : date.toLocaleString('zh-CN', {hour12:false, timeZone:'Asia/Shanghai'});
}

function recentStatus(row) {
  const status = row.last_status;
  if (['queued', 'running'].includes(status)) return '处理中';
  if (status?.endsWith('failed')) return '上次输出失败';
  if (row.pending_count) return `待补 ${row.pending_count} 项`;
  if (status === 'packaged') return '已生成 ZIP';
  if (status === 'images-ready') return '已生成图片';
  if (status === 'organized') return '已整理原图';
  if (status === 'undone') return '已撤销整理';
  return '排图草稿';
}

recent = function(showListError = false) {
  let labels;
  return renderRecentDrafts((row, index, drafts) => {
    labels ??= fileLabels(drafts.map(item => item.root));
    const name = labels.get(row.root);
    const sku = row.product && fileName(row.root) !== row.product ? row.product + ' · ' : '';
    return `<button class="recent" data-session="${esc(row.session_id)}" title="${esc(row.root)}"><b>${esc(name)}</b><br><small>${esc(sku + recentStatus(row))}<br>${esc(prettyTime(row.updated_at))}</small></button>`;
  }, showListError);
};

function toggleBatchTools(expanded) {
  $('batch-tools').hidden = !expanded;
  $('batch-toggle').ariaExpanded = String(expanded);
}

$('batch-toggle').onclick = () => toggleBatchTools($('batch-tools').hidden);
$('change-output').onclick = () => $('choose-output').click();
document.addEventListener('click', event => {
  if (!event.target.closest('#paths')) $('paths').open = false;
});
document.addEventListener('keydown', event => {
  if (event.key !== 'Escape' || document.querySelector('dialog[open]')) return;
  for (const id of ['more-actions', 'paths']) {
    if (!$(id).open) continue;
    $(id).open = false;
    $(id).querySelector('summary').focus();
    return;
  }
  if (!$('batch-tools').hidden && event.target.closest('#batch-tools, #batch-toggle')) {
    toggleBatchTools(false);
    $('batch-toggle').focus();
  }
});
// Reserve exactly the space taken by the result and toolbar, even when they wrap.
if (window.ResizeObserver) {
  new ResizeObserver(() => {
    const footer = $('footer');
    const height = getComputedStyle(footer).position === 'fixed' ? footer.offsetHeight : 0;
    document.documentElement.style.setProperty('--footer-height', height + 'px');
  }).observe($('footer'));
}

let visibleSessionId;
function renderPendingSkuAction() {
  const button = $('sku-resume-button');
  if (!button) return;
  button.hidden = !S.session?.pending_sku_task || S.job?.task_id === S.session.pending_sku_task;
  button.disabled = S.working || nativeDrop.busy || serviceExitState !== 'idle';
}
const previousRender34 = render;
render = function() {
  previousRender34();
  if (visibleSessionId !== S.session?.session_id) {
    visibleSessionId = S.session?.session_id;
    $('paths').open = false;
    toggleBatchTools(false);
  }
  $('task-heading').hidden = $('task-sidebar').hidden = !S.session;
  const report = S.latestCatalog || S.catalog || {};
  $('home-report').hidden = Boolean(S.session);
  $('home-report-select').hidden = Boolean(S.session || report.version);
  if (!S.session) {
    const source = report.source;
    $('home-report').textContent = report.reportError || (report.version
      ? ['已启用报告', source?.name || report.version, prettyTime(source?.imported_at)].filter(Boolean).join('\n')
      : '首次生成商品图片，请先导入「所有商品报告」。');
    $('home-report-select').disabled = S.working;
  }
  const navigationLocked = (S.batchWorking && !canLeaveFailedSync()) || nativeDrop.busy || serviceExitState !== 'idle';
  $('end-session').disabled = navigationLocked;
  if ($('sku-manual-button')) $('sku-manual-button').disabled = navigationLocked || S.working;
  renderPendingSkuAction();
  for (const button of $('recent').querySelectorAll('button')) button.disabled = navigationLocked;
  const conflict = Boolean(S.session?.save_conflict);
  $('draft-save-conflict').hidden = !conflict;
  if (conflict) {
    const unsaved = S.saved !== S.dirty;
    $('draft-conflict-message').textContent = unsaved ? '本机草稿已有新版本。这个窗口里的排图修改尚未保存。' : '本机草稿已有新版本，请重新载入任务。';
    $('draft-backup').hidden = !unsaved;
    $('draft-backup').disabled = navigationLocked;
    $('draft-reload').disabled = navigationLocked;
    for (const id of ['open-folder','open-path']) $(id).disabled = navigationLocked;
  }
  const recovery = $('drop-recovery-warning');
  recovery.textContent = [
    S.session?.drop_recovery_warning,
    S.session?.preparation_sync_pending && '这个草稿的图片名称待同步。请在「文件夹准备」继续核对本批，再编辑草稿。',
  ].filter(Boolean).join(' ');
  recovery.hidden = !recovery.textContent;
  if (S.session) {
    $('folder-title').textContent = S.session.product || fileName(S.session.root);
    $('folder-title').title = S.session.root;
    $('root-path').textContent = '当前原图目录 ' + S.session.root;
    $('output-name').textContent = S.output_root ? fileName(S.output_root) || S.output_root : '未设置';
    $('output-name').title = S.output_root || '';
    $('change-output').disabled = $('choose-output').disabled;
    $('checked-count').hidden = !S.checked.size;
    $('mode-drag').ariaPressed = String(S.mode === 'drag');
    $('mode-click').ariaPressed = String(S.mode === 'click');
    $('sku-input').placeholder = S.session.product_warning ? '图片来源已变化，请重新确认款号' : '输入款号 / seller SKU';
  }
};

const baseNotice34 = notice;
notice = function(message, error=false) {
  const dialog = document.activeElement?.closest('dialog[open]') || [...document.querySelectorAll('dialog[open]')].pop();
  if (error && dialog) {
    let alert = dialog.querySelector('.dialog-error');
    if (!alert) {
      alert = document.createElement('p');
      alert.className = 'dialog-error';
      alert.setAttribute('role','alert');
      const buttons = [...dialog.children].findLast(node => node.classList.contains('actions'));
      dialog.insertBefore(alert, buttons || null);
    }
    alert.textContent = message;
    alert.scrollIntoView({block:'nearest'});
    return;
  }
  if (error && S.job?.status?.endsWith('failed') && !$('result').hidden && message === S.job.error) {
    $('notice').hidden = true;
    return;
  }
  baseNotice34(message,error);
};
for (const dialog of document.querySelectorAll('dialog')) {
  dialog.addEventListener('close', () => dialog.querySelector('.dialog-error')?.remove());
  dialog.addEventListener('click', event => {
    if (event.target.closest('button')) dialog.querySelector('.dialog-error')?.remove();
  }, true);
}

// Use the shortest unambiguous end of each path, including parent directories only for homonyms.
function fileLabels(paths) {
  const names = new Map(), labels = new Map();
  for (const path of new Set(paths)) {
    const key = fileName(path).toLowerCase(), group = names.get(key) || [];
    group.push({path,parts:path.split(/[\\/]/)});
    names.set(key,group);
  }
  for (const group of names.values()) {
    for (const item of group) {
      let n = 1;
      while (n < item.parts.length && group.some(other => other !== item &&
          other.parts.slice(-n).join('/').toLowerCase() === item.parts.slice(-n).join('/').toLowerCase())) n++;
      labels.set(item.path,item.parts.slice(-n).join('/'));
    }
  }
  return labels;
}

function asinDetails(values) {
  const list = document.createElement('details'), summary = document.createElement('summary');
  list.className = 'asin-list';
  summary.textContent = values.length + ' 个 ASIN';
  list.append(summary);
  list.addEventListener('toggle', () => {
    if (!list.open || list.children.length > 1) return;
    const names = document.createElement('small');
    names.textContent = values.join('、');
    list.append(names);
  });
  return list;
}

// The slot dialog has its own selection. Compare using the same color keys as
// the board and only offer colors that are present in this task.
function outsideTaskScope(colors) {
  return colors.filter(color => !M.allows(S.scope, color));
}

function drawSlotScope34() {
  const panel = $('slot-scope');
  panel.hidden = S.scope.mode !== 'colors';
  if (panel.hidden) return;
  const all = $('export-color-mode').value === 'all';
  const boxes = [...$('export-colors').querySelectorAll('input')];
  const current = boxes.filter(box => all || box.checked).map(box => box.value);
  const extra = outsideTaskScope(current);
  const available = boxes.filter(box => M.allows(S.scope, box.value));
  const same = !extra.length && current.length === available.length;
  panel.classList.toggle('warning', !!extra.length);
  $('use-task-scope').disabled = !available.length || same;
  const main = S.scope.colors.join('、') || '未选颜色';
  const note = extra.length ? '本次另选了 ' + extra.join('、') + '。' :
    same && available.length ? '本次已选中该范围内全部有图颜色。' : '本次独立选择颜色。';
  $('slot-scope-note').textContent = '主界面范围为 ' + main + '。' + note +
    (!available.length ? '当前范围内没有可选的有图颜色。' : '');
}

$('use-task-scope').onclick = () => {
  if (S.working || S.scope.mode !== 'colors' || !$('slot-dialog').open) return;
  for (const box of $('export-colors').querySelectorAll('input')) box.checked = M.allows(S.scope, box.value);
  $('export-color-mode').value = 'colors';
  $('export-color-mode').onchange(); // also invalidate any in-flight preview
};

function reviewText(tag, text, style = '') {
  const node = document.createElement(tag);
  node.className = style;
  node.textContent = text;
  return node;
}

function reviewPhoto(row, file, fallback) {
  const tile = reviewText('span', fallback, 'review-photo');
  if (!row) return tile;
  // A restored confirmation can refer to a different set of slots. Never
  // substitute the picture that happens to occupy MAIN in the visible draft.
  const unavailable = '主图无法预览';
  if (!file || file.source_path !== row.source || (row.sha256 && file.sha256 !== row.sha256)) {
    tile.textContent = unavailable;
    return tile;
  }
  const image = document.createElement('img');
  image.loading = 'lazy';
  image.alt = row.color + ' 主图 ' + fileName(row.source);
  image.onerror = () => { tile.textContent = unavailable; };
  image.src = thumbnailSource(file);
  tile.replaceChildren(image);
  return tile;
}

function showReviewGroups(mount, rows, {colors, slots, missing, output, renameOnly = false}) {
  const groups = new Map(colors.map(color => [color, []]));
  const labels = fileLabels(rows.map(row => row.source));
  const byId = new Map(S.files.map(file => [file.id, file]));
  for (const row of rows) groups.get(row.color).push(row);
  mount.replaceChildren();
  for (const [color, files] of groups) {
    const group = document.createElement('details'), heading = document.createElement('summary');
    group.className = 'review-group';
    const main = files.find(row => row.slot === 'MAIN');
    const checkMain = !!color && slots.includes('MAIN');
    const empty = missing ? (missing.get(color) || []) :
      color ? slots.filter(slot => !files.some(row => row.slot === slot)) : [];
    const asins = [...new Set(files.flatMap(row => row.asins || []))];
    const count = files.reduce((total, row) => total + (row.asins?.length || 0), 0);
    const moves = files.filter(row => row.moving).length;
    const restores = files.filter(row => row.restoring).length;
    const names = files.filter(row => row.renamed).length;
    const title = [color || '待指定颜色', files.length + ' 张源图'];
    if (output) title.push(asins.length + ' 个 ASIN', count + ' 张成品');
    if (names) title.push('改名 ' + names + ' 张');
    if (moves) title.push('移入备用目录 ' + moves + ' 张');
    if (restores) title.push('取回 ' + restores + ' 张');
    const overview = reviewText('span', '', 'review-overview');
    const fallback = renameOnly ? '仅改名' : !color ? '未分色' : checkMain ? '缺主图' : '未选主图';
    overview.append(reviewPhoto(main, byId.get(main?.id), fallback));
    const info = document.createElement('span');
    info.append(reviewText('b', title.join(' · ')));
    if (main) info.append(reviewText('small', '主图 MAIN · ' + labels.get(main.source)));
    if (asins.length) info.append(reviewText('small', 'ASIN  ' + asins.slice(0, 3).join('、') +
      (asins.length > 3 ? ' … 展开查看全部' : '')));
    if (empty.length) info.append(reviewText('small', '空位 ' + empty.join('、') +
      (files.length ? '' : ' · 本色不生成'), empty.includes('MAIN') ? 'warning' : ''));
    overview.append(info);
    heading.append(overview);
    group.append(heading);
    group.addEventListener('toggle', () => {
      if (!group.open || group.children.length > 1) return;
      const ul = document.createElement('ul');
      ul.className = 'review-files';
      if (asins.length > 3) ul.append(reviewText('li', '全部 ASIN  ' + asins.join('、')));
      if (!files.length) ul.append(reviewText('li', '所选位置均无图片，将跳过这个颜色。'));
      for (const row of files) {
        const li = reviewText('li', labels.get(row.source) + ' → ' + row.description);
        if (row.asins?.length) li.append(asinDetails(row.asins));
        if (row.moving || row.restoring) li.append(reviewText('small', row.source + ' → ' + row.target, 'path'));
        ul.append(li);
      }
      group.append(ul);
    });
    mount.append(group);
  }
}

function appendMappingSummary(lines, plan) {
  if (plan.pending_count) lines.push(`本批还有 ${plan.pending_count} 项待确认，可在生成后继续补图。`);
  if (S.latestCatalog?.version && S.session?.catalog_version && S.latestCatalog.version !== S.session.catalog_version)
    lines.push('本批使用草稿绑定的旧报告。需要改用新报告时，请返回排图，在左侧查看差异并切换。');
}

function drawOrganizePreview34(plan, action) {
  const renameOnly = plan.operation === 'rename-only', output = action !== 'organize';
  const rows = plan.summary.map(row => {
    const moving = row.extra && row.old !== row.new;
    const restoring = !row.extra && row.old.split(/[\\/]/).slice(0, -1).join('/') !==
      row.new.split(/[\\/]/).slice(0, -1).join('/');
    const renamed = fileName(row.old) !== fileName(row.new);
    const description = row.extra ? (moving ? '移入备用目录' : '已在备用目录') :
      [restoring && '从备用目录取回', !renameOnly && row.slot, fileName(row.new)].filter(Boolean).join(' · ');
    const asins = output && !row.extra && Object.hasOwn(plan.asin_by_color, row.color) ?
      plan.asin_by_color[row.color] : [];
    return {id:row.id, color:row.color, source:row.old, target:row.new, slot:row.slot,
      moving, restoring, renamed, description, asins};
  });
  const renamed = rows.filter(row => row.renamed).length;
  const moving = rows.filter(row => row.moving).length;
  const archived = plan.summary.filter(row => row.extra && row.old === row.new).length;
  const restoring = rows.filter(row => row.restoring).length;
  const lines = [plan.handled_colors.map(c => c || '待指定颜色').join('、') + ' · ' + rows.length + ' 张源图'];
  if (output) lines[0] += ' → ' + plan.asin_count + ' 个 ASIN、' + plan.output_count + ' 张成品';
  if (renameOnly) lines.push('只替换勾选图片的文件名，改名 ' + renamed + ' 张，不归档其他图片。');
  else lines.push('原图改名 ' + renamed + ' 张 · 移入备用目录 ' + moving + ' 张 · 已在备用目录 ' + archived + ' 张' +
    (restoring ? ' · 从备用目录取回 ' + restoring + ' 张' : ''));
  if (plan.untouched_colors.length) lines.push('本次跳过 ' + plan.untouched_colors.map(c => c || '待指定颜色').join('、'));
  if (output) appendMappingSummary(lines, plan);
  $('preview-summary').textContent = lines.join('\n');
  const paths = ['原图目录 ' + plan.root];
  if (moving) paths.push('备用目录 ' + plan.archive_root);
  if (plan.delivery_root) paths.push('输出目录 ' + plan.delivery_root);
  $('preview-root').textContent = paths.join('\n');
  const slots = renameOnly ? [] : Array.from({length:9}, (_, i) => M.slot(i + 1));
  showReviewGroups($('preview-rows'), rows, {colors:plan.handled_colors, slots, output, renameOnly});
}

function drawSlotPreview34(plan) {
  const rows = new Map();
  for (const entry of plan.entries) {
    if (!rows.has(entry.id)) rows.set(entry.id, {id:entry.id, source:entry.source, color:entry.color,
      sha256:entry.sha256, slot:entry.slot, description:entry.slot, asins:[]});
    rows.get(entry.id).asins.push(entry.asin);
  }
  const summary = [
    '原图不改名、不移动。仅生成 ' + plan.slots.join('、') + ' · ' + plan.colors.length + ' 个颜色 · ' +
      rows.size + ' 张源图 → ' + plan.asin_count + ' 个 ASIN、' + plan.output_count + ' 张成品',
    plan.missing.length ? '缺位 ' + plan.missing.map(m => m.color + ' 缺 ' + m.slots.join('、')).join('，') +
      '。本次只生成已有位置。' : '所选位置齐全。'
  ];
  const extra = outsideTaskScope(plan.colors);
  appendMappingSummary(summary, plan);
  const warning = $('slot-scope-warning');
  warning.hidden = !extra.length;
  warning.textContent = extra.length ? '本次还选了主界面范围外的颜色 ' + extra.join('、') + '。请核对下方实际成品数。' : '';
  $('slot-preview-summary').textContent = summary.join('\n');
  $('slot-preview-path').textContent = '输出目录 ' + plan.delivery_root;
  const missing = new Map(plan.missing.map(item => [item.color, item.slots]));
  showReviewGroups($('slot-preview-rows'), [...rows.values()], {colors:plan.colors, slots:plan.slots, missing, output:true});
}

function drawPreparationPreview34(plan) {
  const merge = plan.mode === 'merge', names = fileLabels(plan.rows.map(r=>r.source));
  const changed = plan.rows.filter(r=>fileName(r.source) !== fileName(r.destination)).length;
  $('prep-summary').textContent = merge
    ? `${plan.sources.length} 个源文件夹 · 复制 ${plan.rows.length} 张图片 · ${changed} 张避让重名 · 跳过 ${plan.skipped_non_images} 个非图片文件\n合并目录 ${plan.destination}`
    : `将给 ${changed} 张图片加后缀 · 跳过 ${plan.skipped_non_images} 个非图片文件\n原图目录 ${plan.sources[0]}`;
  if (!merge && plan.catalog_warning) $('prep-summary').textContent += '\n' + plan.catalog_warning;
  if (merge && Object.hasOwn(plan, 'merge_product')) {
    const candidates = plan.merge_product_candidates || [];
    const hint = candidates.length ? `（来源款号：${candidates.join('、')}）` : '';
    $('prep-summary').textContent += plan.merge_product_warning
      ? `\n${plan.merge_product_warning}`
      : plan.merge_product
        ? `\n合并后沿用款号 ${plan.merge_product}`
        : `\n合并后请先选择款号再出包${hint}`;
  }
  $('prep-table').open = false;
  $('prep-rows').replaceChildren();
  $('prep-table').ontoggle = () => {
    if (!$('prep-table').open || $('prep-rows').childElementCount) return;
    for (const r of plan.rows) {
      const li = document.createElement('li');
      li.textContent = `${names.get(r.source)} → ${fileName(r.destination)}`;
      $('prep-rows').append(li);
    }
  };
}

renderResult = function() {
  renderPendingSkuAction();
  const el = $('result'), job = S.job;
  if (!job) { el.hidden = true; el.replaceChildren(); return; }
  const running = batchRunning(job), status = job.status, failed = status.endsWith('failed');
  const imageCount = job.image_count ?? 0, zips = job.zip_files || [];
  const reviewed = status === 'review-pack-failed', retry = status === 'package-failed';
  const retryKnown = !S.session?.retry_status_unavailable && !S.session?.batch_sync_pending && S.saved === S.dirty;
  const undo = batchUndoAction(job);
  const scope = job.operation === 'export-only'
    ? `仅生成 ${job.slots.join('、')} · ${job.colors.join('、')}`
    : job.scope?.mode === 'colors' ? '处理颜色 ' + job.scope.colors.join('、') : '本批处理全部颜色';
  const path = status === 'packaged' ? (job.zip_output || job.delivery_root)
    : job.images_dir || job.delivery_root;
  let message;
  if (running) message = job.stage === 'organizing' ? '正在整理原图…' : '正在处理并校验文件…';
  else if (status === 'packaged') message = `已生成 ${zips.length} 个 ZIP · 共 ${imageCount} 张图`;
  else if (status === 'images-ready') message = `已生成 ${imageCount} 张 ASIN 图片`;
  else if (status === 'organized') message = '原图整理完成';
  else if (status === 'undone') message = '已撤销本批操作';
  else if (retry) message = (job.operation === 'export-only' ? '成品输出失败' : '已整理原图，成品输出失败') + ' · ' + job.error;
  else if (reviewed) message = '检查后打包失败 · ' + job.error;
  else message = '本批未完成 · ' + (job.error || status);
  const pending = S.session?.last_output_job
    ? (S.session.pending_sku_task === job.task_id ? S.session.pending_count : 0)
    : job.pending_count;
  const published = status === 'packaged' || status === 'images-ready';
  const details = [];
  if (published) {
    if (job.product) details.push(job.product);
    const asinCount = job.asin_count ?? job.allowed_asins?.length;
    if (asinCount) details.push(asinCount + ' 个 ASIN');
    if (job.operation === 'export-only' || job.scope?.mode === 'colors') details.push(scope);
    if (job.missing?.length) {
      const skipped = job.missing.map(row => row.color + ' 缺 ' + row.slots.join('、'));
      details.push('已跳过空位　' + skipped.join('，'));
    }
    if (pending) details.push(`待补 ${pending} 项`);
  }
  if (retry && retryKnown && S.session?.retry_job !== job.task_id) message += ' · 请重新预览生成';
  if (S.session?.batch_sync_error) message += ' · 同步失败：' + S.session.batch_sync_error;
  else if (S.session?.batch_sync_pending) message += ' · 正在同步草稿…';
  else if (S.session?.retry_status_unavailable) message += ' · 正在核对输出重试条件…';
  if (job.naming_undo_status === 'undone') message += ' · 本批命名已撤销';
  const button = (action,label) => {
    const waiting = S.session?.batch_sync_pending && !['open','images','sync-draft'].includes(action);
    return `<button data-job-action="${action}"${waiting ? ' disabled' : ''}>${label}</button>`;
  };
  const primary = [];
  if (retry && retryKnown && S.session?.retry_job === job.task_id) primary.push(button('retry','只重试输出'));
  if (reviewed) primary.push(button('pack','重新检查并打包'));
  if (canLeaveFailedSync()) primary.push(button('sync-draft','重试同步草稿'));
  if (status === 'packaged') primary.push(button('open','打开输出目录'));
  if (status === 'images-ready') primary.push(button('images','打开 ASIN 图片'),button('pack','检查后生成 ZIP'));
  if (published && pending && window.resumePendingMappings) primary.push(button('resume-mapping','继续补生成'));
  if (job.recovery_status === 'needs-recovery' && job.operation !== 'export-only')
    primary.push(button('undo',job.naming_undo_status === 'needs-recovery' ? '继续撤销本批命名' : '恢复中断操作'));
  if (retryKnown && !running && job.recovery_status !== 'needs-recovery' && S.session?.retry_job && S.session.retry_job !== job.task_id)
    primary.push(button('retry-output','重试上一次失败输出'));
  if (undo?.previous) primary.push(button(undo.action,undo.label));
  const version = outputVersion(job);
  const query = version ? '?version=' + encodeURIComponent(version) : '';
  const links = zips.map((p,i) => `<a data-zip-download download href="/api/download/${esc(job.task_id)}/${i}${esc(query)}">${esc(fileName(p))}${zipDownloadWarning(job,i)}</a>`);
  if (job.images_dir && status === 'packaged') links.push(button('images','打开 ASIN 图片'),button('pack','检查后再打包'));
  if (undo && !undo.previous) links.push(button(undo.action,undo.label));
  const isOpen = el.dataset.task === job.task_id && el.querySelector('.result-info')?.open;
  el.dataset.task = job.task_id;
  el.hidden = false;
  el.className = 'result' + (failed ? ' error' : '');
  el.innerHTML = `<div class="result-head"><b>${esc(message)}</b><div class="result-actions">${primary.join('')}</div></div>` +
    (details.length ? `<p>${esc(details.join(' · '))}</p>` : '') +
    (job.warning ? `<p>${esc(job.warning)}</p>` : '') +
    (running ? '<div class="progress-bar"><i></i></div>' :
      `<details class="result-info"${isOpen ? ' open':''}><summary>本批详情</summary><p>${esc(scope)}</p>${path?`<p class="path">${esc(path)}</p>`:''}<div class="actions">${links.join('')}</div></details>`);
};

async function downloadZip(link) {
  const bridge = window.chrome?.webview;
  const statusRequest = new AbortController();
  let request, deadline, phase = 'launch';
  const report = kind => { if (request) bridge?.postMessage({kind, request_id:request}); };
  try {
    request = crypto.randomUUID().replaceAll('-', '');
    const url = new URL(link.href);
    url.searchParams.set('request', request);
    const nativeLink = document.createElement('a');
    nativeLink.href = url.href;
    nativeLink.download = '';
    document.body.append(nativeLink);
    try {
      report('glassbox-zip-requested');
      nativeLink.click();
    } finally { nativeLink.remove(); }
    phase = 'status';
    deadline = setTimeout(() => statusRequest.abort(Error('等待 ZIP 校验超时，请检查本机服务或从输出目录打开。')), 180000);
    while (!statusRequest.signal.aborted) {
      const result = await api('/api/download-status/' + request, undefined, statusRequest.signal);
      if (result.status === 'started') {
        phase = 'started';
        return;
      }
      if (result.status === 'failed') {
        phase = 'failed';
        throw Error(result.error || 'ZIP 无法下载');
      }
      await new Promise(resolve => setTimeout(resolve, 500));
    }
    throw statusRequest.signal.reason;
  } catch (error) {
    const detail = (statusRequest.signal.aborted ? statusRequest.signal.reason : error).message;
    if (phase === 'status') throw Error('暂时无法确认 ZIP 下载状态，下载可能仍在进行。' + detail);
    if (phase === 'failed') throw Error('下载 ZIP 失败：' + detail);
    throw Error('无法发起 ZIP 下载：' + detail);
  } finally {
    clearTimeout(deadline);
    if (phase !== 'started') report(phase === 'status' ? 'glassbox-zip-status-unavailable' : 'glassbox-zip-failed');
  }
}
$('result').addEventListener('click', event => {
  const link = event.target.closest('[data-zip-download]');
  if (!link) return;
  event.preventDefault();
  downloadZip(link).catch(error => notice(error.message, true));
});

function hideDropHint() {
  nativeDrop.depth = 0;
  $('external-drop-hint').hidden = true;
}
function externalFiles(event) {
  const types = [...(event.dataTransfer?.types || [])];
  return types.includes('Files') && !types.includes('application/x-glassbox-image') && !dragId;
}
function mayReceiveDrop() {
  return serviceExitState === 'idle' && !S.working && !nativeDrop.busy && $('busy').hidden && !document.querySelector('dialog[open]');
}
function mayLeaveSession() {
  return serviceExitState === 'idle' && (!S.batchWorking || canLeaveFailedSync()) && !nativeDrop.busy &&
    $('busy').hidden && !document.querySelector('dialog[open]');
}
function mayOpenFolder() {
  return S.session?.save_conflict ? mayLeaveSession() : mayReceiveDrop();
}
document.addEventListener('dragenter', event => {
  if (!externalFiles(event)) return;
  event.preventDefault();
  if (!mayReceiveDrop()) return;
  nativeDrop.depth++;
  $('external-drop-hint').textContent = S.session ? '松手补图，拖入其他文件夹可选择换款' : '松手，打开拖入的素材';
  $('external-drop-hint').hidden = false;
},true);
document.addEventListener('dragover', event => {
  if (!externalFiles(event)) return;
  event.preventDefault();
  event.stopPropagation();
  event.dataTransfer.dropEffect = mayReceiveDrop() ? 'copy' : 'none';
},true);
document.addEventListener('dragleave', event => {
  if (externalFiles(event) && --nativeDrop.depth <= 0) hideDropHint();
},true);
document.addEventListener('dragend', hideDropHint);
window.addEventListener('blur',hideDropHint);
document.addEventListener('drop', event => {
  if (!externalFiles(event)) return;
  event.preventDefault();
  event.stopPropagation();
  hideDropHint();
  if (!mayReceiveDrop()) return;
  try {
    const bridge = window.chrome?.webview;
    if (!bridge?.postMessageWithAdditionalObjects) throw Error('请用图序启动入口直接拖入，或点击“选择图片目录”。');
    const files = [...event.dataTransfer.files];
    if (!files.length) throw Error('没有读到可用的本地文件或文件夹，请从资源管理器重新拖入。');
    bridge.postMessageWithAdditionalObjects({kind:'glassbox-drop'},files);
  } catch (error) { notice(error.message,true); }
},true);

async function installDropSession(plan, state) {
  if (plan.kind === 'append' && S.session?.session_id === state.session_id) {
    if (S.session.revision === state.revision && S.session.drop_receipts?.includes(plan.preview_id)) return;
    const base = plan.base_revision;
    const retainHistory = Number.isInteger(base) && S.session.revision === base &&
      state.revision === base + (plan.added_count > 0 ? 1 : 0);
    if (state.catalog_version !== S.session.catalog_version) await syncCatalog(state);
    if (retainHistory) {
      const previous = new Set(S.files.map(f=>f.id)), history = S.history;
      const checked = new Set(S.checked), failed = new Set(S.failed);
      const added = state.files.filter(f=>!previous.has(f.id));
      setSession(state);
      // Undoing an earlier layout change must keep newly registered files.
      S.history = history.map(h => ({...h, files:[...h.files,...M.clone(added)]}));
      S.checked = checked;
      S.failed = failed;
      render();
    } else {
      setSession(state);
    }
    refreshRetryStatus(state, true);
  } else {
    await installSession(state);
    window.scrollTo({top:0});
  }
}

async function applyDrop(plan, choice) {
  const request = {preview_id:plan.preview_id,...(choice ? {choice} : {})};
  if (choice === 'new' && plan.review_id) {
    if (!$('confirm-reorder')?.checked) throw Error('请先核对重排变化。');
    request.review_id = plan.review_id;
  }
  const result = await api('/api/drop/apply',request);
  if (result.reorder_review) {
    showReorderReview(result.reorder_review);
    plan.review_id = result.reorder_review.review_id;
    return;
  }
  nativeDrop.plan = null;
  let state = result.session;
  try {
    if (choice === 'resume') state = await api('/api/session/' + state.session_id);
    await installDropSession(plan, state);
  } catch (error) {
    const recovery = choice === 'resume' ? '请从最近任务继续，或重新拖入同一目录并选择继续。' : '请从最近任务继续。';
    throw Error('已登记本次操作，但草稿暂时未能载入。' + recovery + error.message);
  } finally {
    if ($('drop-dialog').open) $('drop-dialog').close();
    void recent(true);
  }
  const count = result.added_count;
  if (result.deferred_count) {
    notice(`已继续上次排图。${result.deferred_count} 张新图片暂未补入，请先处理旧批次，再拖入原目录。`);
    return;
  }
  if (state.product_warning) {
    notice(state.product_warning,true);
    return;
  }
  notice(plan.kind === 'append' ? (count ? `已补入 ${count} 张图片，原有排位已保留。` : '没有新图片')
    : choice === 'resume' ? '已继续上次排图' : `已打开 ${result.session.files.length} 张图片`);
}

function describeDrop(plan) {
  nativeDrop.plan = plan;
  const resume = plan.kind === 'resume';
  const switchFolder = plan.kind === 'append' && plan.single_folder;
  $('drop-title').textContent = resume ? '这个文件夹有排图草稿' : plan.kind === 'append' ? '确认补入当前款' : '将所选图片复制到新任务';
  $('drop-open-folder').hidden = !switchFolder;
  $('drop-resume').hidden = $('drop-new').hidden = !resume;
  $('drop-new').textContent = '重新按文件名排';
  $('drop-apply').hidden = resume;
  $('drop-apply').textContent = plan.kind === 'append' ? '确认补图' : '确认复制并开始排图';
  $('drop-summary').textContent = resume
    ? `${fileName(plan.root)}\n上次排图 ${prettyTime(plan.recent?.updated_at)}\n继续上次排图可保留空位。重新排序会按文件名连续填格。`
    : `新增 ${plan.added_count} 张 · 其中 ${plan.copy_count} 张从外部复制 · ${plan.collision_count} 张避让重名\n复制位置 ${plan.copy_to}`;
  if (switchFolder) {
    $('drop-title').textContent = '打开新款，还是给当前款补图？';
    const current = S.session.product || fileName(S.session.root);
    const source = plan.paths[0];
    const target = plan.product_conflicts?.find(item => item.source === source)?.product;
    const sourceLabel = target ? target + '　' + source : source;
    const supplement = plan.copy_count ? `补入当前款将复制 ${plan.copy_count} 张图片到 ${plan.copy_to}` :
      `补入当前款将登记 ${plan.added_count} 张图片`;
    $('drop-summary').textContent = `当前款　${current}\n拖入目录　${sourceLabel}\n${supplement}`;
    if (plan.collision_count) $('drop-summary').textContent += `\n其中 ${plan.collision_count} 张会自动避让重名。`;
    $('drop-apply').textContent = '补入当前款';
  }
  if (plan.product_conflicts?.length) {
    const sources = plan.product_conflicts.map(row => `${fileName(row.source)}（${row.product}）`);
    $('drop-summary').textContent += '\n补图来源款号有冲突：' + sources.join('、') +
      '。出包前请核对图片并确认目标款号。';
  }
  const changes = plan.conflicts || [];
  $('drop-conflicts').replaceChildren();
  if (changes.length) {
    const info = document.createElement('details'), title = document.createElement('summary');
    title.textContent = '查看重名对照';
    const list = document.createElement('ul'), labels = fileLabels(changes.map(c=>c.source));
    for (const c of changes) {
      const li = document.createElement('li'); li.textContent = `${labels.get(c.source)} → ${fileName(c.name)}`; list.append(li);
    }
    info.append(title,list);
    $('drop-conflicts').append(info);
  }
  $('drop-dialog').showModal();
}

async function receivePaths(paths, append=true) {
  if (!(append ? mayReceiveDrop() : mayOpenFolder())) return;
  if (!Array.isArray(paths) || !paths.length || paths.some(p=>typeof p !== 'string' || !p.trim())) throw Error('请拖入本地图片或文件夹。');
  nativeDrop.busy = true;
  busy(true,'正在读取拖入的素材…');
  try {
    await scopeQueue.catch(()=>{});
    if (append) await flush();
    else if (!await flushBeforeLeaving()) return;
    const plan = await api('/api/drop/preview',{paths,session_id:append ? S.session?.session_id : undefined});
    if (plan.kind === 'merge') {
      if (showPendingPreparation()) return;
      $('prep-mode').value = 'merge';
      $('prep-sources').value = plan.paths.join('\n');
      $('prep-summary').textContent = '选择合并副本的保存位置，然后预览。';
      $('prep-table').hidden = true;
      T33.prepTask = null;
      prepMode(); renderPrepTask();
      $('prep-dialog').showModal();
      void prepHistory();
    } else if (plan.kind === 'resume' || plan.copy_count > 0 || plan.single_folder) {
      describeDrop(plan);
    } else if (plan.kind === 'append' && !plan.added_count) {
      notice('没有新图片');
    } else await applyDrop(plan);
  } finally {
    nativeDrop.busy = false;
    busy(false); render();
  }
}

$('drop-open-folder').onclick = guarded(async () => {
  const plan = nativeDrop.plan;
  if (nativeDrop.busy || !plan?.single_folder || !$('drop-dialog').open) return;
  $('drop-dialog').close();
  await receivePaths(plan.paths, false);
});

for (const [id,choice] of [['drop-new','new'],['drop-resume','resume'],['drop-apply',null]]) {
  $(id).onclick = guarded(async () => {
    if (!nativeDrop.plan || nativeDrop.busy) return;
    nativeDrop.busy = true;
    const buttons = [...$('drop-dialog').querySelectorAll('button')];
    for (const b of buttons) b.disabled = true;
    try { await applyDrop(nativeDrop.plan,choice); }
    finally {
      for (const b of buttons) b.disabled = false;
      if (nativeDrop.plan?.review_id) $('drop-new').disabled = !$('confirm-reorder')?.checked;
      nativeDrop.busy = false;
      render();
    }
  });
}
$('drop-dialog').addEventListener('cancel', e => { if (nativeDrop.busy) e.preventDefault(); });
$('drop-dialog').addEventListener('close', () => {
  if ($('drop-dialog').open) return;
  nativeDrop.plan = null;
  $('drop-new').disabled = false;
});
function releaseNativeCloseControls() {
  if (nativeCloseRequest || nativeCloseSave || serviceExitState !== 'idle' || !nativeCloseLocked) return;
  nativeCloseLocked = false;
  S.working = false;
  busy(false);
  render();
}

function beginNativeCloseSave(message = '正在保存当前排图…') {
  if (nativeCloseSave) return nativeCloseSave;
  nativeCloseLocked = true;
  busy(true, message);
  const save = {timedOut:false};
  nativeCloseSave = save;
  save.outcome = scopeQueue.catch(()=>{}).then(async () => {
    S.working = true;
    render();
    await flush();
    await window.desktopDraft?.settled?.();
  }).then(
    () => ({saved:true}),
    error => ({error}),
  ).then(outcome => {
    nativeCloseSave = null;
    releaseNativeCloseControls();
    return outcome;
  });
  return save;
}

async function waitForCloseSave(save, canceled) {
  if (save.timedOut) return {timedOut:true};
  let timer;
  const timeout = new Promise(resolve => {
    timer = setTimeout(() => {
      save.timedOut = true;
      resolve({timedOut:true});
    }, nativeCloseSaveTimeout);
  });
  try {
    return await Promise.race(canceled ? [save.outcome, timeout, canceled] : [save.outcome, timeout]);
  } finally { clearTimeout(timer); }
}

function cancelNativeClose(request) {
  const attempt = nativeCloseRequest;
  if (!attempt || attempt.id !== request) return;
  nativeCloseRequest = null;
  attempt.cancel({canceled:true});
  const dialog = $('draft-discard-dialog');
  if (attempt.choosing && dialog?.open) dialog.close();
  if (attempt.waiting && $('exit-wait-dialog').open) $('exit-wait-dialog').close();
  releaseNativeCloseControls();
}

function readingReport() {
  return (typeof reportReading !== 'undefined' && reportReading !== null) ||
    (typeof reportApplying !== 'undefined' && reportApplying);
}

function operationBeforeClose() {
  if ($('sku-review-dialog').open) return $('sku-review-ok').disabled;
  return (S.batchWorking && !canLeaveFailedSync()) || nativeDrop.busy || !$('busy').hidden ||
    ($('liquidation-dialog').open && !$('liquidation-status').hidden) ||
    readingReport();
}

async function waitForOperationBeforeClose(attempt, bridge) {
  const dialog = $('exit-wait-dialog');
  const alertBefore = S.alertRevision;
  const report = readingReport();
  const liquidating = $('liquidation-dialog').open;
  const working = S.batchWorking;
  attempt.waiting = true;
  bridge.postMessage({kind:'glassbox-close-choice', request_id:attempt.id});
  dialog.showModal();
  try {
    while (dialog.open && operationBeforeClose())
      await new Promise(resolve => setTimeout(resolve, 150));
    if (!dialog.open || nativeCloseRequest !== attempt) return false;
    // Never hide a failed operation, or a report requiring a sheet/column choice.
    if (S.alertRevision !== alertBefore || (report && $('report-dialog').open) ||
        (liquidating && !$('liquidation-error').hidden) ||
        ($('sku-review-dialog').open && !$('sku-review-error').hidden) ||
        (working && (S.session?.batch_sync_error || S.job?.status?.endsWith('failed'))) ||
        (working && typeof T33 !== 'undefined' && T33.prepError)) return false;
    bridge.postMessage({kind:'glassbox-close-started', request_id:attempt.id});
    return true;
  } finally {
    attempt.waiting = false;
    if (nativeCloseRequest === attempt && dialog.open) dialog.close();
  }
}

function unsubmittedInput() {
  if ($('sku-review-dialog').open && $('sku-review-dialog').dataset.edited)
    return '核对窗口里还有未应用的 ASIN 调整。';
  if ($('liquidation-dialog').open && !$('liquidation-setup').hidden && $('liquidation-input').value.trim())
    return '已输入的清算款号或 ASIN 尚未生成图包。';
  const product = $('sku-input').value?.trim();
  if (S.session && product && product !== S.session.product) return '输入的新款号还没有确认。';
  return '';
}

async function confirmNativePageClose(attempt, bridge, canceled, message, labels) {
  attempt.choosing = true;
  const choice = confirmDraftDiscard(message, labels);
  bridge.postMessage({kind:'glassbox-close-choice', request_id:attempt.id});
  return await Promise.race([choice, canceled]) === true;
}

async function requestNativeClose(request, bridge) {
  if (typeof request !== 'string' || nativeCloseRequest) return;
  const attempt = {id:request, choosing:false};
  const canceled = new Promise(resolve => { attempt.cancel = resolve; });
  nativeCloseRequest = attempt;
  let approved = false;
  try {
    bridge.postMessage({kind:'glassbox-close-started', request_id:request});
    if (serviceExitState === 'confirmed') {
      approved = true;
      return;
    }
    if (serviceExitState === 'unconfirmed') {
      approved = await confirmNativePageClose(attempt, bridge, canceled,
        '当前排图已保存。退出本机服务尚未收到回执，可以保留窗口继续等待，也可以关闭窗口。',
        {title:'退出本机服务尚未确认', stay:'继续等待', leave:'关闭窗口'});
      return;
    }
    if (serviceExitState === 'pending' || $('draft-discard-dialog').open) return;
    if (!nativeCloseSave && operationBeforeClose() && !await waitForOperationBeforeClose(attempt, bridge)) return;
    const unsaved = unsubmittedInput();
    if (unsaved) {
      const discard = await confirmNativePageClose(attempt, bridge, canceled,
        unsaved + '退出会放弃这部分输入，已排好的图片仍会保存。',
        {title:'还有未提交的内容', stay:'返回继续', leave:'放弃输入并退出'});
      if (!discard || nativeCloseRequest !== attempt) return;
      bridge.postMessage({kind:'glassbox-close-started', request_id:request});
    }
    const outcome = await waitForCloseSave(beginNativeCloseSave(), canceled);
    if (outcome.canceled || nativeCloseRequest !== attempt) return;
    const conflict = S.session?.save_conflict && outcome.error?.message === DRAFT_REVISION_CONFLICT;
    if (outcome.saved || (conflict && S.saved === S.dirty)) {
      approved = true;
      return;
    }
    let message;
    if (outcome.timedOut) {
      busy(true, '保存仍在等待回执。可再次点击关闭窗口。');
      message = '保存尚未收到回执。你可以保留当前排图并稍后再关闭，或停止等待并关闭窗口。已发出的保存请求仍可能完成。';
    } else if (!conflict) {
      if (S.saved === S.dirty) throw outcome.error;
      message = '保存失败（' + outcome.error.message + '）。可以保留当前排图稍后重试，或放弃尚未保存的修改并关闭窗口。';
    }
    approved = await confirmNativePageClose(attempt, bridge, canceled, message);
  } catch (error) {
    notice('当前排图保存失败，窗口保持打开：' + error.message, true);
  } finally {
    if (nativeCloseRequest === attempt) {
      try {
        bridge.postMessage({kind:'glassbox-close-result', request_id:request, approved});
      } catch (error) {
        approved = false;
        notice('暂时无法关闭图序窗口：' + error.message, true);
      }
      if (!approved) cancelNativeClose(request);
    }
  }
}
window.chrome?.webview?.addEventListener('message', event => {
  const message = event.data;
  if (message?.kind === 'glassbox-close-request') void requestNativeClose(message.request_id, window.chrome.webview);
  if (message?.kind === 'glassbox-close-canceled') cancelNativeClose(message.request_id);
  if (message?.kind === 'glassbox-paths') receivePaths(message.paths).catch(e=>notice(e.message,true));
  if (message?.kind === 'glassbox-drop-error') notice(message.error,true);
});

async function pickFolder34() {
  if (!mayOpenFolder()) return;
  busy(true,'请选择商品图片目录…');
  let selection;
  try { selection = await api('/api/select',{kind:'images'}); }
  finally { busy(false); }
  if (selection.path) await receivePaths([selection.path],false);
}
$('open-folder').onclick = $('open-empty').onclick = guarded(pickFolder34);
$('open-path').onclick = guarded(() => receivePaths([$('input-path').value.trim().replace(/^"|"$/g,'')],false));
$('recent').onclick = guarded(e => {
  const button = e.target.closest('[data-session]');
  if (!button || !mayLeaveSession()) return;
  if (S.session?.preparation_sync_pending && button.dataset.session === S.session.session_id) return showPendingPreparation();
  return loadSession(button.dataset.session);
});
$('draft-discard-confirm').onclick = () => $('draft-discard-dialog').close('discard');
$('draft-reload').onclick = guarded(() => {
  if (S.session?.save_conflict && mayLeaveSession()) return loadSession(S.session.session_id);
});
$('draft-backup').onclick = guarded(() => {
  const session = S.session;
  if (!session?.save_conflict || S.saved === S.dirty) return;
  const backup = {
    format: 'glassbox-layout-reference',
    purpose: '未保存排图查看备份，供手工对照',
    exported_at: new Date().toISOString(),
    task_id: session.session_id,
    source_root: session.root,
    draft_revision: session.revision,
    product: session.product,
    scope: S.scope,
    extra_colors: S.extra,
    files: S.files.map(f => ({
      source_path: f.source_path, color: f.color, slot: f.position === null ? null : M.slot(f.position),
    })),
  };
  const url = URL.createObjectURL(new Blob([JSON.stringify(backup, null, 2)], {type:'application/json'}));
  const link = document.createElement('a');
  link.href = url;
  link.download = fileName(session.root) + '-未保存排图-查看备份.json';
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
  notice('已下载排图查看备份，供手工对照。');
});

$('exit-button').onclick = guarded(async () => {
  if (window.chrome?.webview && window.GLASSBOX_WINDOW_ID) {
    window.chrome.webview.postMessage({kind:'glassbox-exit-requested'});
    return;
  }
  if (!mayLeaveSession()) return;
  serviceExitState = 'pending';
  let timer;
  try {
    const save = await waitForCloseSave(beginNativeCloseSave('正在保存排图并退出本机服务…'));
    if (save.timedOut) {
      busy(true, '保存尚未收到回执。点击窗口关闭按钮可选择是否继续等待。');
      return;
    }
    if (!save.saved) throw save.error;
    busy(true, '正在退出本机服务…');
    timer = setTimeout(() => {
      serviceExitState = 'unconfirmed';
      busy(true, '排图已保存，退出本机服务尚未收到回执。可以关闭窗口或继续等待。');
    }, nativeCloseSaveTimeout);
    const result = await api('/api/exit', {window_id:window.GLASSBOX_WINDOW_ID});
    if (result.status !== 'stopping') throw Error('本机服务没有确认退出。');
    serviceExitState = 'confirmed';
    busy(true, '本机工具已退出，可以关闭窗口。');
  } finally {
    clearTimeout(timer);
    if (serviceExitState !== 'confirmed') {
      serviceExitState = 'idle';
      releaseNativeCloseControls();
    }
  }
});

$('end-session').onclick = guarded(async () => {
  if (!S.session || !mayLeaveSession()) return;
  nativeDrop.busy = true;
  busy(true,'正在保存本次排图…');
  try {
    await scopeQueue.catch(()=>{});
    if (!await flushBeforeLeaving()) return;
    const conflict = S.session.save_conflict;
    await window.desktopDraft?.ended(S.session.session_id);
    try { localStorage.removeItem('glassbox-v32-last'); } catch {}
    S.session = null;
    S.files = []; S.extra = []; S.history = [];
    S.active = null; S.job = null; S.preview = null; S.checked.clear(); S.failed.clear();
    S.scope = {mode:'all',colors:[]}; S.catalog = S.latestCatalog; S.dirty = S.saved = 0;
    $('input-path').value = $('sku-input').value = '';
    $('more-actions').open = false;
    renderResult(); render();
    window.scrollTo({top:0});
    void recent(true);
    notice(conflict ? '本次已结束，可以拖入下一款。' : '本次已保存，可以拖入下一款。');
  } finally { nativeDrop.busy = false; busy(false); render(); }
});

$('more-actions').addEventListener('click', e => { if (e.target.closest('button')) $('more-actions').open = false; });
document.addEventListener('click', e => { if (!e.target.closest('#more-actions')) $('more-actions').open = false; });
render();
initializePage().catch(e=>notice(e.message,true));
