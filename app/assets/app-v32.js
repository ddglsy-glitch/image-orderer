'use strict';
const M=LayoutModel,$=id=>document.getElementById(id),esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const S={scope:{mode:"all",colors:[]},session:null,files:[],catalog:{products:{},sku_lookup:{},all_colors:[],basic_colors:[]},extra:[],active:null,mode:'drag',display:'numbers',history:[],checked:new Set(),preview:null,job:null,foregroundWorking:false,dirty:0,saved:0,failed:new Set(),
  get batchWorking() { return this.foregroundWorking || Boolean(this.session?.batch_sync_pending ||
    (this.session?.retry_status_unavailable && this.job?.session_id === this.session.session_id && batchRunning(this.job))); },
  get working() { return this.batchWorking || Boolean(this.session?.preparation_sync_pending || this.session?.save_conflict); },
  set working(value) { this.foregroundWorking = value; },
};
let saveTimer,noticeTimer,saveQueue=Promise.resolve(),dragId=null;
const DRAFT_REVISION_CONFLICT='页面数据已过期，请重新载入任务';
function unavailableCatalog(error) {
  return {products:{}, sku_lookup:{}, all_colors:[], basic_colors:[],
    reportError:'商品报告暂时无法读取：'+error.message+'。可查看草稿或撤销本批整理。恢复报告后请重新打开草稿。'};
}
function requireOutputProduct(action) {
  if (action !== 'images' && action !== 'package') return;
  if (($('sku-input').value || '').trim() !== (S.session?.product || ''))
    throw Error('款号输入与当前草稿不一致，请先点击「确认款号」或恢复原款号。');
  if (S.catalog?.reportError) throw Error(S.catalog.reportError);
}
function notice(text,error=false){
  if (error) S.alertRevision = (S.alertRevision || 0) + 1;
  $('notice').textContent=text;$('notice').className='notice'+(error?' error':'');$('notice').hidden=false;
  clearTimeout(noticeTimer);noticeTimer=setTimeout(()=>$('notice').hidden=true,error?12000:4500);
}
function busy(value,text='正在处理…'){ $('busy').hidden=!value;$('busy-text').textContent=text; }
async function apiJson(path, body, signal) {
  const response = await fetch(path, {
    method:body === undefined ? 'GET' : 'POST',
    headers:{'Content-Type':'application/json','X-Glassbox-Token':BOOT.token},
    body, credentials:'same-origin', signal,
  });
  const value = await response.json();
  if (!response.ok) throw Error(value.error || `请求失败 ${response.status}`);
  M.registerColorKeys(value?.color_keys ?? value?.session?.color_keys);
  return value;
}
async function api(path, data, signal) {
  return apiJson(path, data === undefined ? undefined : JSON.stringify(data), signal);
}
function titleOf(f){return f.source_path.split(/[\\/]/).pop();}
function outputVersion(job) { return job.zip_output?.split(/[\\/]/).pop(); }
function zipDownloadUrl(job, index) {
  const target = `/api/download/${encodeURIComponent(job.task_id)}/${index}`;
  const version = outputVersion(job);
  return version ? target + '?version=' + encodeURIComponent(version) : target;
}
function zipDownloadWarning(job, index) {
  const unverified = job.zip_unverified?.includes(index) ??
    !(job.packages?.length || job.ordinary_receipt_version || job.pack_receipt_version ||
      job.pack_preview_id || job.operation === 'export-only');
  return unverified ? ' · 历史 ZIP 未校验' : '';
}
function paint(color){let h=0;for(const c of color||'')h=(31*h+c.codePointAt(0))>>>0;return `hsl(${h%360} 43% 38%)`;}
function productColors(){return Object.keys(S.catalog.products[S.session?.product]?.colors||{});}
function distinctColorLabels(labels){
  const seen=new Set();
  return labels.filter(color=>{
    if(!color)return false;
    const key=M.aliasKey(color);
    if(seen.has(key))return false;
    seen.add(key);
    return true;
  });
}
function palette(){return distinctColorLabels([...productColors(),...S.extra,...S.files.map(f=>f.color),...S.scope.colors]);}
function actualColors(){
  const display=new Map(palette().map(color=>[M.aliasKey(color),color]));
  return distinctColorLabels(S.files.map(f=>f.color)).map(color=>display.get(M.aliasKey(color)));
}
function layoutColors(){return distinctColorLabels([...actualColors(),...S.scope.colors]);}
function colorRows(color){return S.files.filter(f=>M.sameColor(f.color,color));}
function boardId(color){return 'board-'+encodeURIComponent(M.aliasKey(color));}
function remember(){S.history.push({files:M.clone(S.files),extra:[...S.extra],active:S.active,drag_behavior:S.drag_behavior});if(S.history.length>60)S.history.shift();}
function changed(){S.dirty++;S.preview=null;$('save-state').textContent='正在保存本机草稿…';if(S.job)renderResult();clearTimeout(saveTimer);saveTimer=setTimeout(()=>flush().catch(e=>notice(e.message,true)),350);}
function repairingColorLayout(){return Boolean(S.session?.color_layout_warning);}
function change(fn){if(S.working||!$('busy').hidden)throw Error('请等待当前操作完成');const files=M.checkScope(S.files,fn(),S.scope);if(files===S.files)return;remember();S.files=files;changed();render();}
let retryStatusEpoch = 0;
function batchRunning(job) {
  return ['queued','running'].includes(job?.status) || (job?.status === 'organized' && job.action === 'package');
}
function canLeaveFailedSync() {
  return Boolean(S.session?.batch_sync_error) && !S.foregroundWorking;
}
function showTrackedBatch(session, job, syncing) {
  const wasWorking = S.working;
  const hadSyncError = Boolean(session.batch_sync_error);
  S.job = job;
  session.batch_sync_pending = syncing;
  session.batch_sync_error = null;
  if (S.working !== wasWorking || hadSyncError) render();
  renderResult();
}
function showBatchSyncError(session, error) {
  if (error.message === session.batch_sync_error) return;
  session.batch_sync_error = error.message;
  render();
  renderResult();
}
function draftPredatesBatch(state, job) {
  return job?.session_id === state.session_id && (
    (Number.isInteger(job.revision_after) && job.revision_after > state.revision) ||
    ((job.status === 'undone' || job.naming_undo_status === 'undone') && state.history?.includes(job.task_id))
  );
}
function refreshRetryStatus(session, deferred = false) {
  const request = ++retryStatusEpoch, epoch = S.dirty, revision = session.revision;
  const current = () => request === retryStatusEpoch && S.session === session && S.dirty === epoch &&
    S.saved === epoch && session.revision === revision && session.retry_status_unavailable;
  const workingBeforeRefresh = S.working;
  session.retry_status_unavailable = true;
  if (S.working !== workingBeforeRefresh) render();
  renderResult();
  async function read(delay = 500, foreground = false) {
    const idle = () => foreground || ($('busy').hidden && !S.foregroundWorking);
    const again = (wait = delay) => {
      if (current()) setTimeout(() => read(Math.min(delay * 2, 8000)), wait);
    };
    if (!current()) return;
    if (!idle()) return again(500);
    try {
      let latest;
      if (!S.job || batchRunning(S.job)) {
        let jobId = S.job?.task_id;
        if (!jobId) {
          latest = await api('/api/session/'+session.session_id);
          if (!current()) return;
          if (!idle()) return again(500);
          jobId = visibleSessionJob(latest);
        }
        const job = jobId ? await api('/api/task/'+jobId) : null;
        if (!current()) return;
        if (!idle()) return again(500);
        if (job && (job.task_id !== jobId || job.session_id !== session.session_id)) throw Error('本机批次不属于当前草稿');
        const running = batchRunning(job);
        showTrackedBatch(session, job, Boolean(job) && !running);
        if (running) return again(500);
      }
      if (!latest || session.batch_sync_pending) latest = await api('/api/session/'+session.session_id);
      if (!current()) return;
      if (!idle()) return again(500);
      if (session.batch_sync_pending) {
        const previous = S.job;
        const visibleId = latest.pending_job || visibleSessionJob(latest);
        if (visibleId) {
          const next = await api('/api/task/'+visibleId);
          if (!current()) return;
          if (!idle()) return again(500);
          if (next.task_id !== visibleId || next.session_id !== session.session_id) throw Error('本机批次不属于当前草稿');
          const running = batchRunning(next);
          showTrackedBatch(session, next, !running);
          if (running) return again(500);
          if (['task_id','status','started_at','pack_preview_id','revision_after','naming_undo_status','recovery_status']
            .some(key => next[key] !== previous?.[key]))
            return again(0);
        }
        if (draftPredatesBatch(latest, S.job)) throw Error('草稿版本落后于已完成的批次，请重新同步');
        if (latest.revision !== session.revision) {
          if (latest.catalog_version !== session.catalog_version) {
            const catalog = await catalogForVersion(latest.catalog_version);
            if (!current()) return;
            if (!idle()) return again(500);
            showCatalog(catalog);
          }
          setSession(latest);
        }
        showTrackedBatch(S.session, S.job, false);
      }
      if (latest.retry_status_unavailable) {
        syncOutputLinks(S.session, latest);
        renderResult();
        again();
      } else {
        presentRetryStatus(S.session, latest);
      }
    } catch (error) {
      if (current() && idle() && (session.batch_sync_pending || batchRunning(S.job)))
        showBatchSyncError(session, error);
      again();
    }
  }
  if (deferred) setTimeout(() => read(), 500);
  else return read(500, true);
}
function applyRetryStatus(session, latest) {
  if (session.batch_sync_pending || latest.retry_status_unavailable || (!S.job && latest.retry_job)
      || (session.retry_status_unavailable && (!S.job || batchRunning(S.job)))) {
    refreshRetryStatus(session, true);
  } else {
    presentRetryStatus(session, latest);
  }
}
function syncOutputLinks(session, latest) {
  // Slot-only output changes the latest delivery without changing the layout revision.
  session.last_output_job = latest.last_output_job;
  session.pending_sku_task = latest.pending_sku_task;
  session.pending_count = latest.pending_count ?? 0;
}
function presentRetryStatus(session, latest) {
  syncOutputLinks(session, latest);
  session.retry_job = latest.retry_job;
  session.undo_job = latest.undo_job ?? null;
  session.undo_kind = session.undo_job && latest.undo_kind === 'organize' ? 'organize' : null;
  if (Object.hasOwn(latest, 'pending_job')) session.pending_job = latest.pending_job;
  session.retry_status_unavailable = false;
  renderResult();
}
function batchRetryAction(job) {
  const session = S.session, target = session?.retry_job;
  if (!target || job.session_id !== session.session_id || session.pending_job ||
      session.retry_status_unavailable || session.batch_sync_pending || S.saved !== S.dirty ||
      batchRunning(job) || job.recovery_status === 'needs-recovery') return null;
  if (target === job.task_id) return job.status === 'package-failed' ? {action:'retry', label:'只重试输出'} : null;
  return {action:'retry-output', label:'重试上一次失败输出'};
}
function batchUndoAction(job) {
  const session = S.session;
  if (!session || job.session_id !== session.session_id || !session.undo_job || session.pending_job ||
      session.retry_status_unavailable || session.batch_sync_pending || S.saved !== S.dirty ||
      batchRunning(job) || job.recovery_status === 'needs-recovery') return null;
  const previous = session.undo_job !== job.task_id;
  if (session.undo_kind === 'organize') return {action:'undo-organize', label:'撤销整理并移回原图', previous};
  return previous ? {action:'undo-naming', label:'撤销上一次命名', previous} :
    {action:'undo', label:'撤销本批命名', previous};
}
async function finishBatchView(task, session) {
  if (S.session !== session || session.session_id !== task.session_id) return;
  if (S.saved !== S.dirty) {
    S.job = task;
    renderResult();
    await flush();
    if (S.session !== session) return;
  }
  showTrackedBatch(session, task, true);
  return refreshRetryStatus(session);
}
async function flush(confirmedProduct = null) {
  clearTimeout(saveTimer);
  const session = S.session;
  saveQueue = saveQueue.catch(() => {}).then(async () => {
    if (S.session === session && session?.save_conflict) throw Error(DRAFT_REVISION_CONFLICT);
    let choice = confirmedProduct;
    while (session && S.session === session && (S.saved !== S.dirty || choice !== null)) {
      const epoch = S.dirty;
      let saved;
      try {
        saved = await api('/api/save', {
          session_id: session.session_id, revision: session.revision,
          drag_behavior: S.drag_behavior, scope: S.scope,
          layout: S.files.map(({id,color,position}) => ({id,color,position})),
          extra_colors: S.extra, active_color: S.active, mode: S.mode, display: S.display,
          product: choice ?? session.product, confirm_product: choice !== null,
          include_retry_job: S.job?.session_id === session.session_id || session.retry_status_unavailable === true
        });
      } catch (error) {
        if (S.session === session && error.message === DRAFT_REVISION_CONFLICT) {
          session.save_conflict = true;
          $('save-state').textContent = S.saved === S.dirty ? '请重新载入本机草稿' : '当前排图未能保存';
          render();
        }
        throw error;
      }
      if (S.session !== session) return;
      session.revision = saved.revision;
      if (choice !== null || !session.product_warning || saved.product_warning) {
        session.product = saved.product;
        session.product_warning = saved.product_warning;
      }
      choice = null;
      session.content_revision = saved.content_revision;
      if (Object.hasOwn(saved, 'catalog_version')) session.catalog_version = saved.catalog_version;
      S.saved = epoch;
      if (Object.hasOwn(saved, 'retry_job') || saved.retry_status_unavailable) applyRetryStatus(session, saved);
      $('save-state').textContent = S.saved === S.dirty ? '草稿已保存到本机' : '仍有修改等待保存';
      const layoutWarning = saved.color_layout_warning ?? null;
      if ((session.color_layout_warning ?? null) !== layoutWarning) {
        session.color_layout_warning = layoutWarning;
        render();
      }
    }
    const version = session?.catalog_version;
    if (S.session === session && version && S.catalog.version !== version) {
      try {
        const catalog = await catalogForVersion(version);
        if (S.session !== session || session.catalog_version !== version) return;
        showCatalog(catalog);
        render();
      } catch (error) {
        if (S.session === session) notice('草稿已保存，报告暂时无法显示：'+error.message,true);
      }
    }
  });
  return saveQueue;
}
function confirmDraftDiscard(message, {title, stay, leave} = {}) {
  const dialog = $('draft-discard-dialog');
  if (!dialog) return window.confirm(message || '本机草稿已有新版本。确定要放弃此窗口尚未保存的排图？');
  const labels = [[dialog.querySelector('p'), message], [dialog.querySelector('h2'), title],
                  [dialog.querySelector('[data-close]'), stay], [$('draft-discard-confirm'), leave]];
  const original = labels.filter(([element, text]) => element && text).map(([element, text]) => {
    const prior = element.textContent;
    element.textContent = text;
    return [element, prior];
  });
  dialog.returnValue = '';
  return new Promise(resolve => {
    dialog.addEventListener('close', () => {
      for (const [element, text] of original) element.textContent = text;
      resolve(dialog.returnValue === 'discard');
    }, {once:true});
    dialog.showModal();
  });
}
async function flushBeforeLeaving(){
  try {
    await flush();
  } catch (error) {
    if (!S.session?.save_conflict || error.message !== DRAFT_REVISION_CONFLICT) throw error;
    if (S.saved !== S.dirty) return confirmDraftDiscard();
  }
  return true;
}
let recentRequest = 0;
async function renderRecentDrafts(card, showListError = false){
  const request = ++recentRequest;
  try {
    const response = await api('/api/recent?details=1');
    if (request !== recentRequest) return;
    const {drafts, warnings} = Array.isArray(response) ? {drafts:response, warnings:[]} : response;
    const history = drafts.map(card).join('') || '<small>没有可显示的最近任务。</small>';
    $('recent').innerHTML = history + (warnings?.length ? `<p class="muted"><small>${warnings.length} 个草稿暂时无法读取。</small></p>` : '');
  } catch (error) {
    if (!showListError) throw error;
    if (request !== recentRequest) return;
    const list = $('recent');
    let warning = list.querySelector('.recent-refresh-warning');
    if (!warning) {
      warning = document.createElement('small');
      warning.className = 'recent-refresh-warning';
      list.append(warning);
    }
    warning.textContent = '最近任务暂未刷新：' + error.message;
  }
}
function recent(showListError = false) {
  return renderRecentDrafts(row=>`<button class="recent" data-session="${esc(row.session_id)}"><b>${esc(row.product||row.root.split(/[\\/]/).pop())}</b><br><small>${esc(row.root)}</small></button>`, showListError);
}
async function catalogForVersion(version) {
  try { return await api('/api/catalog'+(version ? '?version='+encodeURIComponent(version) : '')); }
  catch (error) { return unavailableCatalog(error); }
}
function showCatalog(catalog) {
  S.catalog = catalog;
  $('products').innerHTML = Object.keys(catalog.products).map(p=>`<option value="${esc(p)}"></option>`).join('');
}
async function syncCatalog(state, refreshLatest = false, current = () => true) {
  if (refreshLatest) {
    const latest = await catalogForVersion(null);
    if (!current()) return;
    S.latestCatalog = latest;
    if (!state.catalog_version || latest.version === state.catalog_version) return showCatalog(latest);
  }
  const catalog = await catalogForVersion(state.catalog_version);
  if (current()) showCatalog(catalog);
}
function setSession(state){
  if (S.session?.session_id !== state.session_id) {
    S.job = null;
    renderResult();
  }
  S.session=state;S.files=M.clone(state.files);S.extra=[...state.extra_colors];S.active=state.active_color;S.mode=state.mode;S.display=state.display;S.drag_behavior=state.drag_behavior||'insert';S.scope=state.scope||{mode:'all',colors:[]};S.history=[];S.preview=null;S.checked.clear();S.failed.clear();S.dirty=0;S.saved=0;$('sku-input').value=state.product||'';$('input-path').value=state.root;$('display-mode').value=S.display;try{window.desktopDraft?.opened(state.session_id);localStorage.setItem('glassbox-v32-last',state.session_id);}catch{}
  $('save-state').textContent='草稿自动保存到本机';
  render();
  if (state.retry_status_unavailable) refreshRetryStatus(state, true);
}
function visibleSessionJob(state){
  return Object.hasOwn(state,'visible_job') ? state.visible_job :
    state.pending_job||state.retry_job||state.last_output_job||state.last_job;
}
async function installSession(state, previous = S.session, refreshLatest = true){
  const current = () => S.session === previous;
  const jobId = visibleSessionJob(state);
  let job = null, jobError = null;
  if (jobId) {
    try { job = await api('/api/task/'+jobId); }
    catch (error) { jobError = error.message; }
  }
  if (!current()) return false;
  if (job?.session_id !== state.session_id) job = null;
  const staleLayout = draftPredatesBatch(state, job);
  if (staleLayout) state.batch_sync_pending = true;
  if (!refreshLatest && !state.catalog_version) showCatalog(S.latestCatalog);
  else await syncCatalog(state, refreshLatest, current);
  if (!current()) return false;
  setSession(state);
  S.job = job;
  renderResult();
  if ((jobError || staleLayout || batchRunning(job)) && !state.retry_status_unavailable) refreshRetryStatus(state, true);
  if (jobError) notice('已打开草稿，批次记录暂时无法读取：'+jobError,true);
  else if (state.batch_status_warnings?.length) notice('已打开草稿，有 '+state.batch_status_warnings.length+' 条批次记录暂时无法读取。',true);
  return true;
}
async function loadSession(id, refreshLatest = true){
  if(S.foregroundWorking)return;
  const previous = S.session;
  busy(true,'正在读取本机任务…');
  try {
    await scopeQueue.catch(()=>{});
    if (S.session !== previous) return;
    if (!await flushBeforeLeaving() || S.session !== previous) return;
    const state = await api('/api/session/'+id);
    if (S.session === previous) await installSession(state, previous, refreshLatest);
  } finally { busy(false); }
}
async function openFolder(){if(S.working)return;await flush();busy(true,'请选择商品图片目录，正在读取完整路径…');try{const state=await api('/api/open-folder',{});if(state.cancelled)return;await syncCatalog(state);setSession(state);S.job=null;renderResult();void recent(true);notice(`已读取 ${state.files.length} 张图片，默认前九格，额外图片保留在各颜色下方。`);}finally{busy(false);}}
function cardMeta(f) {
  const candidates = Array.isArray(f.color_candidates) ? f.color_candidates : [];
  const color = f.color || (candidates.length ? `待确认颜色：${candidates.join(' / ')}` : '待指定颜色');
  return color + (f.position === null ? ' · 不改名' : ' · ' + M.slot(f.position));
}
let thumbnailRetry=0;
function thumbnailSource(f){
  return `/api/image/${encodeURIComponent(S.session.session_id)}/${encodeURIComponent(f.id)}?v=${encodeURIComponent(f.sha256||f.id)}`;
}
function thumbnailProblem(f){
  return f.supported
    ? '图片无法预览<br><button type="button" data-retry-thumbnail>重试预览</button>'
    : `${esc(f.preview_error||'格式不支持或无法预览')}<br>只能保留原名归档`;
}
function retryThumbnail(button){
  const card=button.closest('[data-file]'),session=S.session;
  const f=S.files.find(row=>row.id===card?.dataset.file);
  if(!session||!f?.supported||!S.failed.has(f.id)||button.disabled)return;
  const problem=button.parentElement,image=document.createElement('img');
  const current=()=>S.session===session&&card.isConnected&&card.contains(problem);
  button.disabled=true;button.textContent='正在重试…';
  image.alt=titleOf(f);image.draggable=false;
  image.onload=()=>{
    if(!current())return;
    S.failed.delete(f.id);
    problem.replaceWith(image);
    notice('已恢复预览：'+titleOf(f));
  };
  image.onerror=()=>{
    if(!current())return;
    button.disabled=false;button.textContent='重试预览';
    notice('仍无法预览，请检查原文件：'+titleOf(f),true);
  };
  image.src=thumbnailSource(f)+'&retry='+ ++thumbnailRetry;
}
function card(f){const checked=S.checked.has(f.id),n=f.position,label=n===null?'额外':S.display==='numbers'?n:M.slot(n);return `<article class="card ${n!==null?'marked':''} ${checked?'checked':''}" draggable="true" data-file="${esc(f.id)}" style="--paint:${paint(f.color)}"><input class="card-check" type="checkbox" data-check="${esc(f.id)}" aria-label="勾选 ${esc(titleOf(f))}" ${checked?'checked':''}><span class="badge">${esc(label)}</span>${f.supported&&!S.failed.has(f.id)?`<img src="${thumbnailSource(f)}" loading="lazy" draggable="false" alt="${esc(titleOf(f))}">`:`<div class="invalid">${thumbnailProblem(f)}</div>`}<div class="name">${esc(titleOf(f))}</div><div class="meta">${esc(cardMeta(f))}</div><button class="zoom" data-zoom="${f.id}">放大</button><div style="clear:both"></div></article>`;}

const cardCache=new Map(),boardCache=new Map();let cacheSession=null;
function reconcile(parent,nodes){
  const keep=new Set(nodes);for(const child of [...parent.children])if(!keep.has(child))child.remove();
  nodes.forEach((node,i)=>{if(parent.children[i]!==node)parent.insertBefore(node,parent.children[i]||null);});
}
function imageCard(f){
  let node=cardCache.get(f.id);
  const canPreview=Boolean(f.supported&&!S.failed.has(f.id)), previewVersion=f.sha256||f.id;
  if(!node||Boolean(node.querySelector('img'))!==canPreview||node.dataset.previewVersion!==previewVersion){
    const template=document.createElement('template');
    template.innerHTML=card(f);
    node=template.content.firstElementChild;
    node.dataset.previewVersion=previewVersion;
    cardCache.set(f.id,node);
  }
  node.draggable=M.allows(S.scope,f.color);node.classList.toggle('scope-locked',!node.draggable);
  node.classList.toggle('checked',S.checked.has(f.id));node.classList.toggle('marked',f.position!==null);
  node.style.setProperty('--paint',paint(f.color));
  node.querySelector('.card-check').disabled=S.working||!M.allows(S.scope,f.color);
  node.querySelector('.card-check').checked=S.checked.has(f.id);
  node.querySelector('.badge').textContent=f.position===null?'额外':S.display==='numbers'?f.position:M.slot(f.position);
  const name=node.querySelector('.name');
  name.title=name.textContent=titleOf(f);
  node.querySelector('.zoom').ariaLabel='放大 '+name.textContent;
  node.querySelector('.meta').textContent=cardMeta(f);
  return node;
}
function colorBoard(color){
  const k=M.aliasKey(color);let el=boardCache.get(k);
  if(!el){
    el=document.createElement('section');el.className='board'+(color===null?' unknown':'');el.id=boardId(color);
    el.innerHTML=`<div class="board-head"><h3><span class="dot"></span><b></b></h3><small></small></div><div class="slot-scroll"><div class="slots"></div></div><div class="extra" data-drop="true" data-position=""><div class="extra-title"><b></b><span>整理时移至上一级备用目录</span></div><div class="extra-cards"></div></div>`;
    const slots=el.querySelector('.slots');
    if(color!==null)for(let n=1;n<=9;n++){const cell=document.createElement('div');cell.className='slot';cell.dataset.drop='true';cell.dataset.color=color;cell.dataset.position=n;cell.innerHTML=`<div class="slot-label"><span>${M.slot(n)}</span><small>${n===1?'主图':'附图 '+(n-1)}</small></div><div class="slot-body"></div>`;slots.append(cell);}
    else el.querySelector('.slot-scroll').hidden=true;
    boardCache.set(k,el);
  }
  const rows=colorRows(color),extras=rows.filter(f=>f.position===null);
  el.classList.toggle('scope-locked',!M.allows(S.scope,color));
  el.querySelector('.board-head b').textContent=color||'待指定颜色';el.querySelector('.dot').style.setProperty('--paint',paint(color));
  el.querySelector('.board-head small').textContent=`${rows.length-extras.length} 张入槽 · ${extras.length} 张额外`;
  const extra=el.querySelector('.extra');extra.dataset.color=color||'';extra.querySelector('.extra-title span').textContent=M.allows(S.scope,color)?'整理时移至上一级备用目录':'本次保持原处，不归档';
  extra.querySelector('.extra-title b').textContent=color===null?'待指定颜色 · 不改名、不进包':'额外图片 · 不改名、不进包';
  for(const cell of el.querySelectorAll('.slot')){
    cell.dataset.color=color;
    const occupants=rows.filter(f=>f.position===Number(cell.dataset.position)),body=cell.querySelector('.slot-body');
    if(occupants.length)reconcile(body,occupants.map(imageCard));
    else if(!body.querySelector('.empty-slot')){const empty=document.createElement('div');empty.className='empty-slot';empty.textContent='拖图片到这里';reconcile(body,[empty]);}
  }
  reconcile(extra.querySelector('.extra-cards'),extras.map(imageCard));
  return el;
}
function render(){
  const state=S.session,loaded=!!state;
  if(cacheSession!==state?.session_id){cardCache.clear();boardCache.clear();cacheSession=state?.session_id;$('boards').replaceChildren();}
  $('workspace').hidden=!loaded;$('empty').hidden=loaded;$('footer').hidden=!loaded;
  $('folder-title').textContent=loaded?state.root.split(/[\\/]/).pop():'把图片拖到你想要的位置。';
  $('root-path').textContent=loaded?state.root:'选择图片目录或粘贴完整路径打开。';
  $('mode-drag').classList.toggle('active',S.mode==='drag');$('mode-click').classList.toggle('active',S.mode==='click');
  $('undo-layout').disabled=!S.history.length||S.working;$('drag-behavior').value=S.drag_behavior||'insert';
  $('output-path').textContent=S.output_root?'输出：'+S.output_root:'尚未选择输出目录';
  const src=S.catalog.source||{},latest=S.latestCatalog;
  const reportNote=state?.catalog_version?`当前任务报告：${src.name||state.catalog_version}\n导入：${src.imported_at?new Date(src.imported_at).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai'}):'未记录'}\n版本：${state.catalog_version}`:'本任务尚未绑定商品报告。';
  const olderReport = state?.catalog_version && latest?.version && latest.version !== state.catalog_version;
  $('data-note').textContent=[reportNote,olderReport && '已有新报告，本任务仍使用原报告。',S.catalog.reportError,state?.color_layout_warning].filter(Boolean).join('\n\n');
  $('switch-catalog').hidden=!loaded||!latest?.version||latest.version===state.catalog_version;
  $('colors').innerHTML=palette().map(color=>{const rows=colorRows(color),n=rows.filter(f=>f.position!==null).length;return `<button class="color ${M.sameColor(color,S.active)?'active':''}" data-color="${esc(color)}"><span class="dot" style="--paint:${paint(color)}"></span><span class="color-info"><b>${esc(color)}</b><small>${n} / 9 个位置 · ${rows.length-n} 张额外</small></span></button>`;}).join('');
  for(const id of ['open-folder','open-path','import-button','report-button','choose-output'])$(id).disabled=S.working;
  if(!loaded)return;
  renderScope();
  const within=S.files.filter(f=>M.allows(S.scope,f.color)),selected=within.filter(f=>f.position!==null).length;
  $('counts').textContent=`${selected} 张入槽 · ${within.length-selected} 张额外 · ${S.files.length-within.length} 张保持不动`;
  $('checked-count').textContent=`已勾选 ${S.checked.size} 张`;$('check-all').checked=S.checked.size===within.length&&within.length>0;$('check-all').indeterminate=S.checked.size>0&&S.checked.size<within.length;
  if(S.mode==='drag'){
    const colors=layoutColors();if(S.active&&!colors.some(color=>M.sameColor(color,S.active)))colors.push(S.active);
    const boards=colors.map(colorBoard);if(S.files.some(f=>!f.color))boards.push(colorBoard(null));reconcile($('boards'),boards);
  }else{let grid=$('boards').querySelector('.click-grid');if(!grid){grid=document.createElement('div');grid.className='click-grid';}reconcile(grid,S.files.map(imageCard));reconcile($('boards'),[grid]);}
  for(const id of ['organize-package','generate-images','organize-only','replace-preview','clear-color','clear-all','apply-batch','mode-drag','mode-click','sku-button','add-color','display-mode','export-draft','check-all','uncheck','batch-slot','batch-color','drag-behavior','switch-catalog','scope-mode'])$(id).disabled=S.working;
  for(const id of ['organize-only','organize-package','generate-images'])$(id).disabled=S.working||(S.scope.mode==='colors'&&!S.scope.colors.length);
  $('clear-color').disabled=S.working||!M.allows(S.scope,S.active);
}


function renderResult(){
 const el=$('result'),job=S.job;if(!job){el.hidden=true;return;}el.hidden=false;
 const running=batchRunning(job),failed=job.status.endsWith('failed');el.className='result'+(failed?' error':'');
 let text=job.status==='packaged'?`图包已生成：${job.image_count} 张图片。`:job.status==='images-ready'?`ASIN 图片已生成：${job.image_count} 张，可先打开文件夹检查。`:job.status==='organized'?'原图整理完成。':job.status==='undone'?'旧批次已恢复。':running?'正在处理并校验文件…':`本批未完成：${job.error||job.status}`;
 if(job.naming_undo_status==='undone')text+=' 本批命名已撤销，成品保留。';
 if(job.warning)text+=' '+job.warning;
 const jobScope=job.scope||{mode:'all',colors:[]};text+=jobScope.mode==='all'?' 本批处理全部颜色。':' 本批颜色：'+jobScope.colors.join('、')+'。';
 const undo = batchUndoAction(job), retry = batchRetryAction(job);
 el.innerHTML=`<b>${esc(text)}</b>${running?'<div class="progress-bar"><i></i></div>':''}<p class="path">${esc(job.images_dir||job.zip_output||job.output||'')}</p><div class="actions">${(job.zip_files||[]).map((p,i)=>`<a href="${esc(zipDownloadUrl(job,i))}">${esc(p.split(/[\\/]/).pop())} · 下载${zipDownloadWarning(job,i)}</a>`).join('')}${!running?'<button data-job-action="open">打开输出目录</button>':''}${job.images_dir&&!running?'<button data-job-action="images">打开 ASIN 图片</button><button data-job-action="pack" class="primary">检查本批图片并生成 ZIP</button>':''}${undo?`<button data-job-action="${undo.action}">${undo.label}</button>`:''}${retry?`<button data-job-action="${retry.action}">${retry.label}</button>`:''}${job.recovery_status==='needs-recovery'?'<button data-job-action="undo">恢复中断操作</button>':''}</div>`;
}

async function preview(action, advanced = false) {
  const session=S.session;
  if (!session || S.working || !$('busy').hidden) return;
  requireOutputProduct(action);
  busy(true, '正在预检文件名、位置和 ASIN…');
  try {
    await scopeQueue;
    if (S.scope.mode === 'colors' && !S.scope.colors.length) throw Error('请至少选择一个处理颜色');
    if (!advanced && S.files.some(f => M.allows(S.scope, f.color) && f.position !== null && S.failed.has(f.id)))
      throw Error('有入槽图片无法预览，请移到额外区或检查原文件');
    await flush();
    if (S.session!==session) throw Error(DRAFT_REVISION_CONFLICT);
    if (session.color_layout_warning) throw Error('请先在全量排图中解决剩余槽位冲突。');
    if (action !== 'organize') {
      const {output_root} = await api('/api/settings');
      if (S.output_root !== output_root) { S.output_root = output_root; render(); }
      if (!output_root && !await chooseOutput()) return;
    }
    if (S.session!==session) throw Error(DRAFT_REVISION_CONFLICT);
    const body={session_id:session.session_id,revision:session.revision,action,scope:S.scope};if(advanced){const ids=[...S.checked];if(!ids.length)throw Error('请先勾选图片');const find=$('find-text').value;if(!find)throw Error('查找内容不能为空');const isRegex=$('replace-mode').value==='regex',source=isRegex?find:find.replace(/[.*+?^${}()|[\]\\]/g,'\\$&'),regex=new RegExp(source,'g'+($('ignore-case').checked?'i':''));const replacement=$('replace-text').value;body.operation='rename-only';body.targets=S.files.filter(f=>ids.includes(f.id)).map(f=>{const name=titleOf(f),dot=name.lastIndexOf('.'),stem=name.slice(0,dot),ext=name.slice(dot);return {id:f.id,name:stem.replace(regex,isRegex?replacement:()=>replacement)+ext};});}
    requireOutputProduct(action);
    if (!advanced && action !== 'organize' && window.reviewSkuOutput) {
      busy(false);
      body.review_id = await window.reviewSkuOutput(body);
      if (body.review_id === false) return;
      if (S.session !== session || session.revision !== body.revision || S.dirty !== S.saved)
        throw Error(DRAFT_REVISION_CONFLICT);
      requireOutputProduct(action);
      busy(true, '正在生成预览…');
    }
    const plan=await api('/api/preview',body);if(S.session!==session||session.revision!==body.revision)throw Error(DRAFT_REVISION_CONFLICT);S.preview=plan;$('preview-title').textContent=advanced?'检查高级改名':action==='package'?'检查整理与 ASIN 图包':action==='images'?'检查整理与 ASIN 图片':'检查本次整理';if (window.drawOrganizePreview34) window.drawOrganizePreview34(S.preview, action); else {$('preview-root').textContent=S.preview.root+(S.preview.delivery_root?'\n输出：'+S.preview.delivery_root:'');const selected=S.preview.summary.filter(r=>!r.extra).length,extras=S.preview.summary.filter(r=>r.extra).length;$('preview-summary').textContent=`处理颜色：${S.preview.handled_colors.map(c=>c||'待指定颜色').join('、')}；保持不动：${S.preview.untouched_colors.map(c=>c||'待指定颜色').join('、')||'无'}。\n${selected} 张处理，${extras} 张保留原名归档。${action!=='organize'?`预计 ${S.preview.asin_count} 个 ASIN、${S.preview.output_count} 张上传图片。`:'本次不生成 ZIP。'}`;$('preview-rows').innerHTML=S.preview.summary.map(r=>`<tr><td>${esc(r.old)}</td><td>${esc(r.new)}</td><td>${esc(r.color||'未指定')} ${r.extra?'额外 / 不改名':esc(r.slot||'文字替换')}</td></tr>`).join('');}$('execute').textContent=action==='package'?'确认整理并生成 ZIP':action==='images'?'确认整理并生成 ASIN 图片':'确认执行整理';$('preview-dialog').showModal();
  } finally { busy(false); }
}

async function pollJob(task, session = S.session) {
  if (!session || S.session !== session || task.session_id !== session.session_id) return;
  const id = task.task_id;
  session.retry_status_unavailable = true;
  showTrackedBatch(session, task, !batchRunning(task));
  while (batchRunning(task)) {
    if (S.session !== session) return;
    try {
      const next = await api('/api/task/'+id);
      if (S.session !== session) return;
      if (next.task_id !== id || next.session_id !== session.session_id) throw Error('批次状态与提交的草稿不一致');
      task = next;
      showTrackedBatch(session, task, !batchRunning(task));
    } catch (error) {
      if (S.session !== session) return;
      showBatchSyncError(session, error);
      refreshRetryStatus(session, true);
      return;
    }
    if (batchRunning(task)) await new Promise(resolve => setTimeout(resolve,400));
  }
  await finishBatchView(task, session);
  void recent(true);
  if (S.session?.session_id === task.session_id && task.status.endsWith('failed'))
    notice(task.error || '执行失败',true);
}

async function submitBatch(request, onAccepted, stillConfirmed = () => true, reviewDialog = null) {
  const session = S.session;
  if (!session || S.working) return;
  const preventCancel = event => event.preventDefault();
  const back = reviewDialog?.querySelector('[data-close]');
  S.working = true;
  render();
  try {
    await flush();
    if (S.session !== session || !stillConfirmed() || (reviewDialog && !reviewDialog.open)) return;
    if (reviewDialog) {
      back.disabled = true;
      reviewDialog.addEventListener('cancel', preventCancel);
    }
    const task = await request();
    if (S.session !== session) return;
    if (task.session_id !== session.session_id) throw Error('提交的批次不属于当前草稿');
    onAccepted?.();
    await pollJob(task, session);
  } finally {
    if (reviewDialog) {
      back.disabled = false;
      reviewDialog.removeEventListener('cancel', preventCancel);
    }
    S.working = false;
    render();
    renderResult();
  }
}
async function execute(){
  if(S.working)return;
  if(!S.preview)throw Error('请重新预览');
  const plan=S.preview;
  return submitBatch(() => {
    requireOutputProduct(plan.action);
    return api('/api/run',{preview_id:plan.preview_id});
  }, () => $('preview-dialog').close(), () => S.preview === plan, $('preview-dialog'));
}
async function saveOrderDownload(response, fallbackName) {
  if (!response.ok) {
    const value = await response.json();
    throw Error(value.error || '导出失败');
  }
  const filename = /filename\*=UTF-8''([^;]+)/i.exec(response.headers.get('Content-Disposition') || '');
  const url = URL.createObjectURL(await response.blob());
  const link = document.createElement('a');
  link.href = url;
  link.download = filename ? decodeURIComponent(filename[1]) : fallbackName;
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
}
async function downloadOrder(confirmed) {
  const session = S.session, preview = confirmed ? S.preview : null;
  if (!session) throw Error('请先选择图片目录');
  await scopeQueue;
  await flush();
  if (S.session !== session || S.saved !== S.dirty) throw Error('页面数据已过期，请重新载入任务');
  if (confirmed) {
    if (!preview || S.preview !== preview) throw Error('请重新预览本次操作');
    requireOutputProduct(preview.action);
  }
  const response = await fetch('/api/export', {
    method:'POST', headers:{'Content-Type':'application/json','X-Glassbox-Token':BOOT.token},
    body:JSON.stringify({session_id:session.session_id,revision:session.revision, kind:confirmed ? 'confirmed' : 'draft',
                         preview_id:confirmed ? preview?.preview_id : undefined}),
  });
  await saveOrderDownload(response, confirmed ? '图序-确认清单.json' : '图序-草稿.json');
  notice('已导出，包含完整原图路径和任务 ID。');
}
function library(){const text=$('color-search').value.trim().toLowerCase(),names=[...new Set([...S.catalog.basic_colors.map(r=>r[0]),...S.catalog.all_colors])];$('color-library').innerHTML=names.filter(c=>c.toLowerCase().includes(text)||(S.catalog.basic_colors.find(r=>r[0]===c)?.[1]||'').includes(text)).slice(0,150).map(c=>`<button data-color="${esc(c)}">${esc(c)} <small>${esc(S.catalog.basic_colors.find(r=>r[0]===c)?.[1]||'')}</small></button>`).join('')||'<small>没有匹配项，可直接使用输入的新名称。</small>';}
async function useColor(color){
  if(S.working)throw Error('请等待文件操作完成');
  const label=color.trim(),dialog=$('color-dialog'),session=S.session;
  if(!label)throw Error('请输入颜色名');
  if(BOOT.colorKeys&&!M.knowsColor(label)){
    await api('/api/color-key',{label});
    if(S.working||S.session!==session||!dialog.open)return;
  }
  if(!M.key(label))throw Error('请输入颜色名');
  const existing=palette().find(c=>M.sameColor(c,label));
  S.active=existing||label;
  if(!existing)S.extra.push(S.active);
  if(S.session)changed();
  dialog.close();
  render();
}
function guarded(fn){return (...args)=>Promise.resolve().then(()=>fn(...args)).catch(e=>notice(e.message,true));}
$('open-folder').onclick=guarded(openFolder);$('open-empty').onclick=guarded(openFolder);$('help-button').onclick=()=>$('help-dialog').showModal();$('exit-button').onclick=guarded(async()=>{await flush();await api('/api/exit',{});busy(true,'本机工具已退出，可以关闭本页。');});
$('mode-drag').onclick=()=>{S.mode='drag';if(S.session)changed();render();};$('mode-click').onclick=()=>{S.mode='click';if(S.session)changed();render();};$('display-mode').onchange=e=>{S.display=e.target.value;changed();render();};
$('undo-layout').onclick=guarded(()=>{
  if(S.working||!$('busy').hidden)return;
  const old=S.history.at(-1);if(!old)return;
  M.validateEdit(S.files,old.files,S.scope,repairingColorLayout());
  S.history.pop();S.files=old.files;S.extra=old.extra;S.active=old.active;S.drag_behavior=old.drag_behavior||S.drag_behavior;changed();render();
});$('clear-color').onclick=guarded(()=>change(()=>M.clear(S.files,S.active,S.scope,repairingColorLayout())));$('clear-all').onclick=guarded(()=>change(()=>M.clear(S.files,undefined,S.scope,repairingColorLayout())));
$('sku-button').onclick = guarded(async () => {
  const session = S.session;
  if (!session) throw Error('请先选择图片目录');
  if (S.working || !$('busy').hidden) return;
  const input = $('sku-input');
  const raw = input.value.trim();
  if (!raw) throw Error('请输入完整款号或 seller SKU');
  await flush(raw);
  if (session !== S.session) return;
  if (input.value.trim() === raw) input.value = session.product;
  render();
});
$('sku-input').onkeydown = e => { if (e.key === 'Enter') $('sku-button').click(); };
$('colors').onclick=e=>{if(S.working)return;const b=e.target.closest('[data-color]');if(!b)return;S.active=b.dataset.color;if(S.session)changed();render();if(S.mode==='drag')$(boardId(S.active))?.scrollIntoView({behavior:'smooth',block:'nearest'});};
$('add-color').onclick=()=>{$('color-search').value='';library();$('color-dialog').showModal();$('color-search').focus();};$('color-search').oninput=library;$('color-search').onkeydown=e=>{if(e.key==='Enter')guarded(()=>useColor(e.target.value))();};$('use-color').onclick=guarded(()=>useColor($('color-search').value));$('color-library').onclick=guarded(e=>{const b=e.target.closest('[data-color]');if(b)return useColor(b.dataset.color);});
function clearColorDrop(){
  for(const button of $('colors').querySelectorAll('.color-drop-ready,.color-drop-blocked')){
    button.classList.remove('color-drop-ready','color-drop-blocked');
    const caption=button.querySelector('.color-info small');
    if(caption&&button.dataset.dropCaption!==undefined)caption.textContent=button.dataset.dropCaption;
    delete button.dataset.dropCaption;
  }
}
function colorDropTarget(id,color){return M.appendTarget(S.files,id,color,S.scope,!S.failed.has(id));}
function showColorDrop(button){
  clearColorDrop();const caption=button.querySelector('.color-info small');
  if(caption)button.dataset.dropCaption=caption.textContent;
  try{
    const target=colorDropTarget(dragId,button.dataset.color);
    button.classList.add('color-drop-ready');
    if(caption)caption.textContent=target.unchanged?'已属此色 · 保持原位':target.position===null?'追加到额外区末尾':'追加到 '+M.slot(target.position);
    return true;
  }catch(error){button.classList.add('color-drop-blocked');if(caption)caption.textContent=error.message;return false;}
}
$('colors').addEventListener('dragover',e=>{
  const button=e.target.closest('button[data-color]');if(!button)return;
  e.preventDefault();if(!dragId||!S.session||S.working){e.dataTransfer.dropEffect='none';return;}
  e.dataTransfer.dropEffect=showColorDrop(button)?'move':'none';
});
$('colors').addEventListener('dragleave',e=>{const button=e.target.closest('button[data-color]');if(button&&!button.contains(e.relatedTarget))clearColorDrop();});
$('colors').addEventListener('drop',e=>{
  e.preventDefault();const button=e.target.closest('button[data-color]'),id=dragId;
  clearColorDrop();
  if(!button||!id||S.working||e.dataTransfer.getData('application/x-glassbox-image')!==id)return;
  const color=button.dataset.color;dragId=null;
  setTimeout(()=>guarded(()=>{
    const target=colorDropTarget(id,color);
    if(target.unchanged){notice('图片已属于 '+color+'，位置保持不变');return;}
    change(()=>M.appendToColor(S.files,id,color,S.scope,!S.failed.has(id),repairingColorLayout()));
    notice('已移到 '+color+' · '+(target.position===null?'额外区末尾':M.slot(target.position)));
  })(),0);
});
$('boards').addEventListener('dragstart',e=>{clearColorDrop();const card=e.target.closest('[data-file]');if(!card||S.working)return;if(!M.allows(S.scope,S.files.find(f=>f.id===card.dataset.file)?.color)){e.preventDefault();return;}dragId=card.dataset.file;e.dataTransfer.setData('application/x-glassbox-image',dragId);e.dataTransfer.setData('text/plain',dragId);e.dataTransfer.effectAllowed='move';card.classList.add('dragging');});$('boards').addEventListener('dragend',()=>{dragId=null;clearColorDrop();document.querySelectorAll('.dragging,.drop-hover').forEach(e=>e.classList.remove('dragging','drop-hover'));});$('boards').addEventListener('dragover',e=>{const target=e.target.closest('[data-drop]');if(!target||!dragId||S.working)return;e.preventDefault();e.dataTransfer.dropEffect='move';target.classList.add('drop-hover');});$('boards').addEventListener('dragleave',e=>{const target=e.target.closest('[data-drop]');if(target&&!target.contains(e.relatedTarget))target.classList.remove('drop-hover');});$('boards').addEventListener('drop',e=>{const target=e.target.closest('[data-drop]');if(!target||S.working)return;const id=e.dataTransfer.getData('application/x-glassbox-image')||dragId;if(!id||!S.files.some(f=>f.id===id))return;e.preventDefault();const color=target.dataset.color||null,n=target.dataset.position?Number(target.dataset.position):null;dragId=null;setTimeout(()=>guarded(()=>change(()=>M.drop(S.files,id,color,n,S.drag_behavior,S.scope,repairingColorLayout())))(),0);});
document.addEventListener('dragend',()=>{dragId=null;clearColorDrop();});
document.addEventListener('drop',e=>{if(!e.target.closest('#colors'))clearColorDrop();});
$('boards').onchange=e=>{if(e.target.dataset.check){if(e.target.checked)S.checked.add(e.target.dataset.check);else S.checked.delete(e.target.dataset.check);render();}};$('boards').onclick=guarded(e=>{if(e.target.closest('input'))return;const retry=e.target.closest('[data-retry-thumbnail]');if(retry)return retryThumbnail(retry);const zoom=e.target.closest('[data-zoom]');if(zoom){const f=S.files.find(f=>f.id===zoom.dataset.zoom);$('zoom-name').textContent=titleOf(f);$('zoom-image').src=thumbnailSource(f);$('zoom-dialog').showModal();return;}const card=e.target.closest('[data-file]');if(card&&S.mode==='click')change(()=>M.toggle(S.files,card.dataset.file,S.active,S.scope,repairingColorLayout()));});
$('batch-slot').innerHTML=Array.from({length:9},(_,i)=>`<option value="${i+1}">${M.slot(i+1)}</option>`).join('');$('check-all').onchange=e=>{S.checked=e.target.checked?new Set(S.files.filter(f=>M.allows(S.scope,f.color)).map(f=>f.id)):new Set();render();};$('uncheck').onclick=()=>{S.checked.clear();render();};$('apply-batch').onclick=guarded(()=>change(()=>M.batch(S.files,[...S.checked],Number($('batch-slot').value),$('batch-color').value==='active'?S.active:null,S.scope,repairingColorLayout())));
$('organize-only').onclick=guarded(()=>preview('organize'));$('organize-package').onclick=guarded(()=>preview('package'));$('replace-preview').onclick=guarded(()=>preview('organize',true));$('execute').onclick=guarded(execute);$('export-draft').onclick=guarded(()=>downloadOrder(false));$('export-confirmed').onclick=guarded(()=>downloadOrder(true));
$('import-button').onclick=()=>$('import-file').click();
$('import-file').onchange=guarded(async (e, rawOrder = null, session = S.session)=>{
  const file = e.target.files[0];
  if (!file) return;
  busy(true,'正在恢复清单并核对图片…');
  try {
    if (!session) throw Error('请先选择原图片目录');
    await scopeQueue.catch(()=>{});
    if (S.session !== session) throw Error(DRAFT_REVISION_CONFLICT);
    await flush();
    if (S.session !== session) throw Error(DRAFT_REVISION_CONFLICT);
    const context = JSON.stringify({session_id: session.session_id, revision: session.revision});
    const order = rawOrder ?? (await file.text()).trim();
    if (rawOrder === null) JSON.parse(order);
    if (S.session !== session) throw Error(DRAFT_REVISION_CONFLICT);
    // Keep all digits of the file IDs when forwarding the validated JSON.
    const state = await apiJson('/api/import', context.slice(0,-1) + ',"order":' + order + '}');
    if (S.session !== session) return;
    const latest = await api('/api/session/'+state.session_id).catch(()=>null);
    if (S.session !== session) return;
    const refreshed = latest?.session_id === state.session_id;
    const restored = refreshed ? latest : {...state, visible_job:null, retry_status_unavailable:true};
    if (!await installSession(restored, session)) return;
    const status = !refreshed ? '清单已恢复，批次状态暂时无法读取，正在后台重试。' :
      latest.revision !== state.revision ? '清单已恢复，当前显示草稿的最新版本。' : '';
    const message = [state.restore_warning,status].filter(Boolean).join('\n');
    notice(message || '已恢复，原位置和空格均已保留。',Boolean(state.restore_warning) || !refreshed);
  } finally { e.target.value=''; busy(false); }
});
$('recent').onclick=guarded(e=>{const b=e.target.closest('[data-session]');if(b)return loadSession(b.dataset.session);});
$('result').onclick=guarded(async e=>{
  const action = e.target.closest('[data-job-action]')?.dataset.jobAction;
  const job = S.job;
  const session = S.session;
  if (!action || !job || job.session_id !== session?.session_id || !$('busy').hidden) return;
  if (action === 'sync-draft') {
    if (canLeaveFailedSync()) await refreshRetryStatus(session);
    return;
  }
  const opensOutput = action === 'open' || action === 'images';
  if (S.working && !(opensOutput && session.batch_sync_pending && !batchRunning(job))) return;
  if (action === 'resume-mapping') return window.resumePendingMappings(job);
  const undoNaming = action === 'undo-naming';
  const undoOrganize = action === 'undo-organize';
  const linkedUndo = undoNaming || undoOrganize;
  const jobId = action === 'retry-output' ? session.retry_job : linkedUndo ? session.undo_job : job.task_id;
  if (!jobId) return;
  if (opensOutput) {
    await api('/api/open-output',{job_id:jobId,...(action === 'images' ? {which:'images'} : {version:outputVersion(job)})});
  } else if (action === 'pack') {
    await inspectOutput();
  } else if (action === 'retry' || action === 'retry-output') {
    await submitBatch(() => {
      if (S.session.retry_status_unavailable) throw Error('正在核对输出重试条件，请稍候。');
      if (S.session.retry_job !== jobId) throw Error('本批原图片、位置或映射已变化，请重新预览。');
      return api('/api/retry',{job_id:jobId});
    });
  } else if (action === 'undo' || linkedUndo) {
    if (undoOrganize && !window.confirm('将把本批整理过的原图移回原来的文件夹，并恢复原文件名。确定撤销整理吗？')) return;
    busy(true,undoOrganize ? '正在移回原图并恢复原名…' : '正在恢复文件名…');
    try {
      await scopeQueue.catch(()=>{});
      await flush();
      if (S.session !== session) return;
      if ((linkedUndo && (session.undo_job !== jobId || batchUndoAction(job)?.action !== action)) ||
          (!linkedUndo && session.undo_kind === 'organize' && session.undo_job === jobId && job.recovery_status !== 'needs-recovery')) {
        throw Error('可撤销的批次已变化，请刷新草稿。');
      }
      const state = await api('/api/undo',{job_id:jobId});
      if (S.session !== session) return;
      setSession(state);
      const shownJob = linkedUndo ? job.task_id : jobId;
      const [task, latest] = await Promise.all([api('/api/task/'+shownJob),api('/api/session/'+state.session_id)]);
      if (S.session !== state) return;
      S.job = task;
      applyRetryStatus(state, latest);
      if (undoOrganize) notice('已撤销整理，原图已移回原来的文件夹并恢复原名。');
      else if (undoNaming) notice('已撤销上一次命名。');
      void recent(true);
    } finally { busy(false); }
  }
});
document.querySelectorAll('[data-close]').forEach(b=>b.onclick=()=>b.closest('dialog').close());document.addEventListener('keydown',e=>{if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='z'&&!document.querySelector('dialog[open]')&&!/INPUT|TEXTAREA/.test(e.target.tagName)){e.preventDefault();$('undo-layout').click();}});window.addEventListener('beforeunload',e=>{if(S.dirty!==S.saved||S.working){e.preventDefault();e.returnValue='';}});
async function initializePage(){
  const previous = S.session;
  S.latestCatalog ??= S.catalog;
  busy(true,'正在载入本机工具…');
  try {
    history.replaceState(null,'',location.pathname);
    let last = null;
    try { last = window.desktopDraft ? window.desktopDraft.last('glassbox-v32-last') : localStorage.getItem('glassbox-v32-last'); } catch {}
    void recent(true);
    const [settings, catalog] = await Promise.allSettled([api('/api/settings'),api('/api/catalog')]);
    if (S.session !== previous) return;
    const warnings = (typeof BOOT !== 'undefined' && BOOT.resumeWarning) ? [BOOT.resumeWarning] : [];
    if (settings.status === 'fulfilled') S.output_root = settings.value.output_root;
    else warnings.push('输出目录设置暂时无法读取：'+settings.reason.message);
    if (catalog.status === 'fulfilled') {
      S.latestCatalog = catalog.value;
      if (!previous) showCatalog(catalog.value);
    } else {
      S.latestCatalog = unavailableCatalog(catalog.reason);
      if (!previous) showCatalog(S.latestCatalog);
      warnings.push('默认商品报告暂时无法读取：'+catalog.reason.message);
    }
    if (last && !previous) {
      try { await loadSession(last, false); }
      catch (error) { warnings.push('上次草稿暂时无法打开：'+error.message); }
    }
    render();
    if (warnings.length) notice(warnings.join('\n'),true);
  } finally { busy(false); }
}
if (!$('external-drop-hint')) initializePage().catch(e=>notice(e.message,true));

$('boards').addEventListener('error',e=>{
  if(e.target.tagName!=='IMG')return;
  const card=e.target.closest('[data-file]');
  const f=S.files.find(row=>row.id===card?.dataset.file);
  if(!f?.supported||S.failed.has(f.id))return;
  S.failed.add(f.id);
  const label=document.createElement('div');
  label.className='invalid';label.innerHTML=thumbnailProblem(f);
  e.target.replaceWith(label);
  notice('无法预览：'+titleOf(f),true);
},true);

let switchPreview=null,packPreview=null,packInspecting=false;
async function chooseOutput(){const chosen=await api('/api/select',{kind:'output'});if(!chosen.path)return false;S.output_root=(await api('/api/output-root',{path:chosen.path})).output_root;S.preview=null;render();return true;}
$('choose-output').onclick=guarded(chooseOutput);
$('open-path').onclick=guarded(async()=>{if(S.working)return;await flush();busy(true,'正在读取图片目录…');try{const state=await api('/api/open-path',{path:$('input-path').value});await syncCatalog(state);setSession(state);S.job=null;renderResult();void recent(true);}finally{busy(false);}});
$('input-path').onkeydown=e=>{if(e.key==='Enter')$('open-path').click();};
$('drag-behavior').onchange=e=>{remember();S.drag_behavior=e.target.value;changed();render();};
$('generate-images').onclick=guarded(()=>preview('images'));
const reportDialog = $('report-dialog');
const reportFields = ['report-sheet', 'report-sku', 'report-asin'];
let reportPreview = null, reportRequest = 0, reportApplying = false, reportReading = null;

function reportMappingChanges(changes) {
  const added = changes.mapping_conflicts_added || 0, removed = changes.mapping_conflicts_removed || 0;
  return added || removed ? `\n款号映射冲突新增 ${added} 条，解除 ${removed} 条。` : '';
}
function reportChangeSummary(report) {
  const counts = report.changes;
  const lines = [`新增 ${counts.added}，移除 ${counts.removed}，变化 ${counts.changed}` + reportMappingChanges(counts)];
  const details = report.change_details || {};
  for (const row of (details.mapping_conflicts_added || []).slice(0, 3))
    lines.push(`${row.product}　${row.reason}`);
  return lines.join('\n');
}
function reportSelection() {
  return {path: $('report-path').value, sheet: $('report-sheet').value,
          sku_column: $('report-sku').value, asin_column: $('report-asin').value};
}
function sameReportSelection(selection) {
  const current = reportSelection();
  return Object.entries(selection).every(([field, value]) => current[field] === value);
}
function invalidateReportPreview() {
  reportPreview = null;
  reportReading = null;
  $('report-apply').disabled = true;
  return ++reportRequest;
}
function resetReport() {
  invalidateReportPreview();
  for (const id of reportFields) $(id).innerHTML = '<option value="">自动识别</option>';
  if ($('report-options')) $('report-options').open = false;
  $('report-summary').textContent = $('report-path').value.trim()
    ? '点击「识别并预览」核对粘贴的路径。' : '请选择文件或粘贴报告路径。';
}
function reportRequestIsCurrent(request, selection) {
  return reportDialog.open && reportRequest === request && sameReportSelection(selection);
}
$('report-button').onclick = () => {
  if (reportDialog.open || reportApplying) return;
  $('report-path').value = '';
  resetReport();
  reportDialog.showModal();
};
if ($('home-report-select')) $('home-report-select').onclick = () => {
  if (S.working || reportDialog.open || reportApplying) return;
  $('report-button').click();
  $('report-select').click();
};
reportDialog.addEventListener('close', () => {
  if (!reportDialog.open) invalidateReportPreview();
});
reportDialog.addEventListener('cancel', e => {
  if (reportApplying) e.preventDefault();
});
$('report-path').oninput = resetReport;
for (const id of reportFields) $(id).onchange = () => {
  invalidateReportPreview();
  if (id === 'report-sheet') for (const field of reportFields.slice(1)) $(field).value = '';
  $('report-summary').textContent = '选择已更改，请重新识别并预览。';
};
$('report-select').onclick = guarded(async () => {
  if (reportApplying || !reportDialog.open) return;
  const selection = reportSelection(), request = invalidateReportPreview();
  $('report-summary').textContent = '正在选择商品报告…';
  let chosen;
  try {
    chosen = await api('/api/select', {kind: 'report'});
  } catch (error) {
    if (reportRequestIsCurrent(request, selection)) $('report-summary').textContent = error.message;
    return;
  }
  if (!reportRequestIsCurrent(request, selection)) return;
  if (chosen.path) {
    $('report-path').value = chosen.path;
    resetReport();
    await previewReport(true);
  } else {
    $('report-summary').textContent = selection.path ? '请重新识别并预览当前报告。' : '请选择文件或粘贴报告路径。';
  }
});
$('report-preview').onclick = guarded(() => previewReport(false));
async function previewReport(autoApply) {
  if (reportApplying || !reportDialog.open) return;
  const selection = reportSelection(), request = invalidateReportPreview();
  const body = {path: selection.path};
  if (selection.sheet) body.sheet = selection.sheet;
  for (const column of ['sku_column', 'asin_column']) {
    if (selection[column] !== '') body[column] = Number(selection[column]);
  }
  $('report-summary').textContent = '正在识别报告并比较数据…';
  let value;
  reportReading = request;
  try {
    value = await api('/api/report/preview', body);
  } catch (error) {
    if (reportRequestIsCurrent(request, selection)) $('report-summary').textContent = error.message;
    return;
  } finally {
    if (reportReading === request) reportReading = null;
  }
  if (!reportRequestIsCurrent(request, selection)) return;
  for (const [id, selected] of [['report-sku', value.sku_column], ['report-asin', value.asin_column]]) {
    $(id).innerHTML = '<option value="">请选择 / 自动识别</option>' +
      value.headers.map((h, i) => `<option value="${i}">${i + 1}. ${esc(h || '(空表头)')}</option>`).join('');
    $(id).value = selected == null ? '' : String(selected);
  }
  $('report-sheet').innerHTML = value.sheets.length ?
    value.sheets.map(sheet => `<option value="${esc(sheet)}">${esc(sheet)}</option>`).join('') : '<option value="">文本报告</option>';
  $('report-sheet').value = value.sheet ?? '';
  if ($('report-options') && (value.needs_columns || value.sheets.length > 1)) $('report-options').open = true;
  if (value.needs_columns) {
    $('report-summary').textContent = value.message || '未能唯一识别，请选择 SKU 和子 ASIN 对应列，再点“识别并预览”。';
    return;
  }
  const usableMappings = value.usable_mappings ?? value.usable;
  const lines = [value.source_name];
  if (value.sheets.length > 1) lines.push(`已识别多个工作表，请确认使用「${value.sheet}」。`);
  lines.push(`共 ${value.records} 行，识别 ${value.products} 个款号，可用款号颜色组合 ${usableMappings} 个。`);
  lines.push(reportChangeSummary(value));
  if (value.issues || value.conflicts)
    lines.push(`待核对 ${value.issues} 行，存在冲突的款号 ${value.conflicts} 个。`);
  if (!usableMappings) {
    if ($('report-options')) $('report-options').open = true;
    lines.push('没有可用映射，请核对字段或更换报告。');
  }
  $('report-summary').textContent = lines.join('\n');
  if (value.preview_id && usableMappings) {
    reportPreview = {id: value.preview_id, selection: reportSelection()};
    if (autoApply && value.sheets.length <= 1) return applyReport();
    $('report-apply').disabled = false;
  }
}
$('report-apply').onclick = guarded(applyReport);
async function applyReport() {
  if (reportApplying || !reportDialog.open) return;
  if (!reportPreview || !sameReportSelection(reportPreview.selection)) {
    invalidateReportPreview();
    throw Error('请重新识别并预览当前选择。');
  }
  const previewId = reportPreview.id;
  reportApplying = true;
  $('report-summary').textContent = '正在核验并启用商品报告…';
  const controls = Array.from(reportDialog.querySelectorAll('input, select, button'), element => [element, element.disabled]);
  for (const [element] of controls) element.disabled = true;
  try {
    const activated = await api('/api/report/apply', {preview_id: previewId});
    invalidateReportPreview();
    let message = '新报告已启用。';
    try {
      S.latestCatalog = await api('/api/catalog');
    } catch (error) {
      S.latestCatalog = {...unavailableCatalog(error), version:activated.version};
      message = '新报告已启用。暂时无法读取新报告的商品列表：' + error.message + '。请重新打开页面刷新。';
    }
    if (!S.latestCatalog.reportError) {
      if (S.session && S.session.catalog_version !== S.latestCatalog.version)
        message += '当前草稿仍使用原报告，可在左侧查看差异并切换。';
      else if (!S.session) message += '可以拖入商品文件夹开始排图。';
    }
    if (!S.session) S.catalog = S.latestCatalog;
    render();
    reportDialog.close();
    notice(message, Boolean(S.latestCatalog.reportError));
  } catch (error) {
    invalidateReportPreview();
    $('report-summary').textContent = error.message;
    throw error;
  } finally {
    reportApplying = false;
    for (const [element, disabled] of controls) element.disabled = disabled;
    $('report-apply').disabled = !reportPreview || !sameReportSelection(reportPreview.selection);
  }
}
$('switch-catalog').onclick=guarded(async()=>{
  const session = S.session;
  if (!session || S.working || !$('busy').hidden) return;
  switchPreview = null;
  busy(true,'正在核对商品报告变更…');
  try {
    await scopeQueue.catch(()=>{});
    await flush();
    if (S.session !== session) return;
    const preview = await api('/api/catalog-switch/preview',{session_id:session.session_id});
    if (S.session !== session) return;
    if (preview.session_id !== session.session_id || preview.revision !== session.revision || S.dirty !== S.saved)
      throw Error(DRAFT_REVISION_CONFLICT);
    switchPreview = preview;
    $('switch-summary').textContent = `新报告　${switchPreview.source.name}\n${reportChangeSummary(switchPreview)}\n切换后请重新预览输出。`;
    $('switch-dialog').showModal();
  } finally { busy(false); }
});
$('switch-apply').onclick=guarded(async()=>{
  const session = S.session, preview = switchPreview;
  if (!session || !preview || !$('switch-dialog').open || S.working || !$('busy').hidden) return;
  if (preview.session_id !== session.session_id || preview.revision !== session.revision || S.dirty !== S.saved)
    throw Error(DRAFT_REVISION_CONFLICT);
  busy(true,'正在切换商品报告…');
  $('switch-apply').disabled=true;
  try {
    const state=await api('/api/catalog-switch/apply',preview);
    if (S.session !== session || state.session_id !== session.session_id) return;
    const catalog = await catalogForVersion(state.catalog_version);
    if (S.session !== session) return;
    showCatalog(catalog);
    setSession(state);
    switchPreview=null;
    $('switch-dialog').close();
    await refreshRetryStatus(state);
    if (S.session === state) {
      notice('本任务已切换商品数据，图片位置保持不变。');
      void recent(true);
    }
  } finally { $('switch-apply').disabled=false; busy(false); }
});
async function inspectOutput(){
  const session=S.session,job=S.job;
  if(!session||!job||packInspecting||$('pack-dialog').open||!$('busy').hidden)return;
  packInspecting=true;
  busy(true,'正在检查成品…');
  try{
    const preview=await api('/api/output/preview',{job_id:job.task_id});
    if(S.session!==session||S.job?.task_id!==job.task_id||outputVersion(S.job)!==outputVersion(job))return;
    packPreview={session,job,preview};
    $('pack-path').textContent=preview.images_dir;
    const c=preview.changes;
    $('pack-summary').textContent=`按当前文件夹打包 ${preview.image_count} 张图片。\n新增 ${c.added.length}：${c.added.join('、')||'无'}\n删除 ${c.removed.length}：${c.removed.join('、')||'无'}\n内容变化 ${c.changed.length}：${c.changed.join('、')||'无'}\n不重新整理原图。`;
    $('pack-dialog').showModal();
  }finally{
    packInspecting=false;
    busy(false);
  }
}
$('pack-apply').onclick=guarded(async()=>{
  const reviewed=packPreview,dialog=$('pack-dialog');
  if(S.working||!reviewed||!dialog.open)return;
  const cancel=dialog.querySelector('[data-close]');
  const {session,job,preview}=reviewed;
  $('pack-apply').disabled=true;
  try{
    await submitBatch(() => {
      if(S.session!==session||S.job?.task_id!==job.task_id||outputVersion(S.job)!==outputVersion(job))
        throw Error('当前草稿或批次已变化，请重新检查成品。');
      cancel.disabled=true;
      return api('/api/output/package',{preview_id:preview.preview_id});
    }, () => {
      packPreview=null;
      dialog.close();
    }, () => dialog.open);
  }finally{
    cancel.disabled=false;
    $('pack-apply').disabled=false;
  }
});
$('pack-dialog').addEventListener('cancel',event=>{
  if($('pack-dialog').querySelector('[data-close]').disabled)event.preventDefault();
});
document.addEventListener('keydown',event=>{
  if(event.key!=='Escape')return;
  const dialog=$('pack-dialog');
  if(dialog.open&&dialog.querySelector('[data-close]').disabled)event.preventDefault();
},true);

function renderScope(){
 $('scope-mode').value=S.scope.mode;$('scope-colors').hidden=S.scope.mode!=='colors';
 const colors=S.scope.mode==='colors'?palette():[];
 $('scope-colors').innerHTML=colors.map(c=>`<label><input type="checkbox" data-scope-color="${esc(c)}" ${S.scope.colors.some(v=>M.sameColor(v,c))?'checked':''} ${S.working?'disabled':''}> ${esc(c)}</label>`).join('');
 $('scope-summary').textContent=S.scope.mode==='all'?'本次处理全部颜色；额外图按原规则归档。':S.scope.colors.length?'本次仅处理：'+S.scope.colors.join('、')+'。其他颜色只读，原图与额外图保持原处。':'请勾选本次处理的颜色。';
}
let scopeQueue=Promise.resolve();
function setScope(next) {
  const pending = scopeQueue.catch(() => {}).then(async () => {
    if (S.working) throw Error('请等待文件操作完成');
    await flush();
    if (next.mode === 'colors') {
      const known = palette();
      for (const color of next.colors) {
        if (known.some(c => M.sameColor(c,color)) && !colorRows(color).length && !S.extra.some(c => M.sameColor(c,color)))
          S.extra.push(color);
      }
    }
    S.scope = next;
    S.history = [];
    S.checked.clear();
    changed();
    render();
    await flush();
  });
  scopeQueue = pending;
  pending.catch(() => {
    if (scopeQueue === pending) {
      scopeQueue = Promise.resolve();
      render(); // Reset the controls if the preceding layout could not be saved.
    }
  });
  return pending;
}
$('scope-mode').onchange=guarded(e=>setScope({mode:e.target.value,colors:[]}));
$('scope-colors').onchange=guarded(()=>setScope({mode:'colors',colors:[...$('scope-colors').querySelectorAll('input:checked')].map(el=>el.dataset.scopeColor)}));
