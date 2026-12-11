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

let recentRequest = 0;
recent = async function(showListError = false) {
  const request = ++recentRequest;
  const current = () => recentRequest === request;
  try {
    await renderRecentDrafts(row => {
      const name = fileName(row.root), sku = row.product && name !== row.product ? row.product + ' · ' : '';
      return `<button class="recent" data-session="${esc(row.session_id)}" title="${esc(row.root)}"><b>${esc(name)}</b><br><small>${esc(sku + prettyTime(row.updated_at))}</small></button>`;
    }, current);
  } catch (error) {
    if (!showListError) throw error;
    if (!current()) return;
    const list = $('recent');
    let warning = list.querySelector('.recent-refresh-warning');
    if (!warning) {
      warning = document.createElement('small');
      warning.className = 'recent-refresh-warning';
      list.append(warning);
    }
    warning.textContent = '最近任务暂未刷新：' + error.message;
  }
};

const previousRender34 = render;
render = function() {
  previousRender34();
  $('task-heading').hidden = $('task-sidebar').hidden = !S.session;
  const navigationLocked = (S.batchWorking && !canLeaveFailedSync()) || nativeDrop.busy || serviceExitState !== 'idle';
  $('end-session').disabled = navigationLocked;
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
    $('root-path').textContent = S.session.root;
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

function showReviewGroups(mount, rows) {
  const groups = new Map(), labels = fileLabels(rows.map(row => row.source));
  for (const row of rows) {
    const color = row.color || '待指定颜色';
    if (!groups.has(color)) groups.set(color,[]);
    groups.get(color).push(row);
  }
  mount.replaceChildren();
  for (const [color,files] of groups) {
    const group = document.createElement('details'), heading = document.createElement('summary');
    group.className = 'review-group';
    const count = files.reduce((total,row) => total + (row.asins?.length || 0),0);
    heading.textContent = `${color} · ${files.length} 张源图` + (count ? ` → ${count} 张成品` : '');
    group.append(heading);
    group.addEventListener('toggle', () => {
      if (!group.open || group.children.length > 1) return;
      const ul = document.createElement('ul');
      ul.className = 'review-files';
      for (const row of files) {
        const li = document.createElement('li');
        li.textContent = labels.get(row.source) + ' → ' + row.description;
        if (row.asins?.length) li.append(asinDetails(row.asins));
        ul.append(li);
      }
      group.append(ul);
    });
    mount.append(group);
  }
}

function drawOrganizePreview34(plan, action) {
  const rows = plan.summary;
  const renamed = rows.filter(r => fileName(r.old) !== fileName(r.new)).length;
  const moving = rows.filter(r => r.extra && r.old !== r.new).length;
  const archived = rows.filter(r => r.extra && r.old === r.new).length;
  const restoring = rows.filter(r => !r.extra && r.old !== r.new &&
    r.old.split(/[\\/]/).slice(0,-1).join('/') !== r.new.split(/[\\/]/).slice(0,-1).join('/')).length;
  const lines = [`${plan.handled_colors.map(c=>c||'待指定颜色').join('、')} · ${rows.length} 张源图`];
  if (action !== 'organize') lines[0] += ` → ${plan.asin_count} 个 ASIN、${plan.output_count} 张成品`;
  lines.push(`改名 ${renamed} 张 · 移入备用目录 ${moving} 张 · 已在备用目录 ${archived} 张` +
    (restoring ? ` · 从备用目录取回 ${restoring} 张` : ''));
  if (plan.untouched_colors.length) lines.push('本次跳过 ' + plan.untouched_colors.map(c=>c||'待指定颜色').join('、'));
  $('preview-summary').textContent = lines.join('\n');
  $('preview-root').textContent = (plan.delivery_root ? '输出目录 ' + plan.delivery_root : '原图目录 ' + plan.root);
  showReviewGroups($('preview-rows'), rows.map(r => {
    let description = fileName(r.new);
    if (r.extra) description = r.old === r.new ? '已在备用目录' : '移入备用目录';
    else if (r.slot) description = `${r.slot} · ${description}`;
    return {color:r.color,source:r.old,description,asins:!r.extra && action !== 'organize' ? plan.asin_by_color?.[r.color] : []};
  }));
}

function drawSlotPreview34(plan) {
  const rows = new Map();
  for (const e of plan.entries) {
    if (!rows.has(e.id)) rows.set(e.id,{source:e.source,color:e.color,description:e.slot,asins:[]});
    rows.get(e.id).asins.push(e.asin);
  }
  const summary = [
    `仅生成 ${plan.slots.join('、')} · ${plan.colors.length} 个颜色 · ${rows.size} 张源图 → ${plan.asin_count} 个 ASIN、${plan.output_count} 张成品`,
    plan.missing.length ? '缺位 ' + plan.missing.map(m=>m.color+' 缺 '+m.slots.join('、')).join('；') + '。本次只生成已有位置。' : '所选位置齐全。'
  ];
  $('slot-preview-summary').textContent = summary.join('\n');
  $('slot-preview-path').textContent = '输出目录 ' + plan.delivery_root;
  showReviewGroups($('slot-preview-rows'), [...rows.values()]);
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
  if (job.recovery_status === 'needs-recovery' && job.operation !== 'export-only')
    primary.push(button('undo',job.naming_undo_status === 'needs-recovery' ? '继续撤销本批命名' : '恢复中断操作'));
  if (retryKnown && !running && job.recovery_status !== 'needs-recovery' && S.session?.retry_job && S.session.retry_job !== job.task_id)
    primary.push(button('retry-output','重试上一次失败输出'));
  if (undo?.previous) primary.push(button(undo.action,undo.label));
  const version = outputVersion(job);
  const query = version ? '?version=' + encodeURIComponent(version) : '';
  const links = zips.map((p,i) => `<a data-zip-download download href="/api/download/${esc(job.task_id)}/${i}${esc(query)}">${esc(fileName(p))}</a>`);
  if (job.images_dir && status === 'packaged') links.push(button('images','打开 ASIN 图片'),button('pack','检查后再打包'));
  if (undo && !undo.previous) links.push(button(undo.action,undo.label));
  const isOpen = el.dataset.task === job.task_id && el.querySelector('.result-info')?.open;
  el.dataset.task = job.task_id;
  el.hidden = false;
  el.className = 'result' + (failed ? ' error' : '');
  el.innerHTML = `<div class="result-head"><b>${esc(message)}</b><div class="result-actions">${primary.join('')}</div></div>` +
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
  $('external-drop-hint').textContent = S.session ? '松手，给当前款补图' : '松手，打开拖入的素材';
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
    if (!bridge?.postMessageWithAdditionalObjects) throw Error('请用图序 3.4.9 启动入口直接拖入，或点击“选择图片目录”。');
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
  const result = await api('/api/drop/apply',{preview_id:plan.preview_id,...(choice ? {choice} : {})});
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
  $('drop-title').textContent = resume ? '这个文件夹有排图草稿' : plan.kind === 'append' ? '确认补入当前款' : '将所选图片复制到新任务';
  $('drop-resume').hidden = $('drop-new').hidden = !resume;
  $('drop-apply').hidden = resume;
  $('drop-apply').textContent = plan.kind === 'append' ? '确认补图' : '确认复制并开始排图';
  $('drop-summary').textContent = resume
    ? `${fileName(plan.root)}\n上次排图 ${prettyTime(plan.recent?.updated_at)}`
    : `新增 ${plan.added_count} 张 · 其中 ${plan.copy_count} 张从外部复制 · ${plan.collision_count} 张避让重名\n复制位置 ${plan.copy_to}`;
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
      await prepHistory();
    } else if (plan.kind === 'resume' || plan.copy_count > 0) {
      describeDrop(plan);
    } else if (plan.kind === 'append' && !plan.added_count) {
      notice('没有新图片');
    } else await applyDrop(plan);
  } finally {
    nativeDrop.busy = false;
    busy(false); render();
  }
}

for (const [id,choice] of [['drop-new','new'],['drop-resume','resume'],['drop-apply',null]]) {
  $(id).onclick = guarded(async () => {
    if (!nativeDrop.plan || nativeDrop.busy) return;
    nativeDrop.busy = true;
    const buttons = [...$('drop-dialog').querySelectorAll('button')];
    for (const b of buttons) b.disabled = true;
    try { await applyDrop(nativeDrop.plan,choice); }
    finally { for (const b of buttons) b.disabled = false; nativeDrop.busy = false; render(); }
  });
}
$('drop-dialog').addEventListener('cancel', e => { if (nativeDrop.busy) e.preventDefault(); });
$('drop-dialog').addEventListener('close', () => { nativeDrop.plan = null; });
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
  releaseNativeCloseControls();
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
    if (serviceExitState === 'pending' || (!nativeCloseSave && !mayLeaveSession())) {
      notice('请完成或关闭当前操作后，再关闭图序窗口。', true);
      return;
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
