'use strict';
const M=LayoutModel,$=id=>document.getElementById(id),esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const S={session:null,files:[],catalog:{products:{},sku_lookup:{},all_colors:[],basic_colors:[]},extra:[],active:null,mode:'drag',display:'numbers',history:[],checked:new Set(),preview:null,job:null,working:false,dirty:0,saved:0,failed:new Set()};
let saveTimer,noticeTimer,saveQueue=Promise.resolve(),dragId=null;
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
function notice(text,error=false){$('notice').textContent=text;$('notice').className='notice'+(error?' error':'');$('notice').hidden=false;clearTimeout(noticeTimer);noticeTimer=setTimeout(()=>$('notice').hidden=true,error?12000:4500);}
function busy(value,text='正在处理…'){ $('busy').hidden=!value;$('busy-text').textContent=text; }
async function apiJson(path,body){const response=await fetch(path,{method:body===undefined?'GET':'POST',headers:{'Content-Type':'application/json','X-Glassbox-Token':BOOT.token},body,credentials:'same-origin'});const value=await response.json();if(!response.ok)throw Error(value?.error||`请求失败 ${response.status}`);return value;}
function api(path,data){return apiJson(path,data===undefined?undefined:JSON.stringify(data));}
function batchRunning(job){return ['queued','running'].includes(job.status)||(job.status==='organized'&&job.action==='package');}
function titleOf(f){return f.source_path.split(/[\\/]/).pop();}
function paint(color){let h=0;for(const c of color||'')h=(31*h+c.codePointAt(0))>>>0;return `hsl(${h%360} 43% 38%)`;}
function productColors(){return Object.keys(S.catalog.products[S.session?.product]?.colors||{});}
function palette(){return [...new Set([...productColors(),...S.extra,...S.files.map(f=>f.color).filter(Boolean)])];}
function boardId(color){return color===null?'board-unknown':'board-color-'+encodeURIComponent(color);}
function remember(){S.history.push({files:M.clone(S.files),extra:[...S.extra],active:S.active,product:S.session.product});if(S.history.length>60)S.history.shift();}
function changed(){S.dirty++;S.preview=null;$('save-state').textContent='正在保存本机草稿…';clearTimeout(saveTimer);saveTimer=setTimeout(()=>flush().catch(e=>notice(e.message,true)),350);}
function change(fn){if(S.working)throw Error('请等待当前文件操作完成');const files=fn();remember();S.files=files;changed();render();}
async function flush(product=null){
  clearTimeout(saveTimer);
  const session=S.session;
  saveQueue=saveQueue.catch(()=>{}).then(async()=>{
    let choice=product;
    while(session&&S.session===session&&(S.saved!==S.dirty||choice!==null)){
      const epoch=S.dirty;
      const payload={session_id:session.session_id,revision:session.revision,
        layout:S.files.map(({id,color,position})=>({id,color,position})),extra_colors:S.extra,
        active_color:S.active,mode:S.mode,display:S.display,product:choice??session.product};
      const saved=await api('/api/save',payload);
      if(S.session!==session)return;
      if(choice!==null&&saved.product!==session.product){remember();S.preview=null;}
      session.revision=saved.revision;
      session.product=saved.product;
      if(Object.hasOwn(saved,'catalog_version'))session.catalog_version=saved.catalog_version;
      choice=null;
      S.saved=epoch;
      $('save-state').textContent=S.saved===S.dirty?'草稿已保存到本机':'仍有修改等待保存';
    }
    const version=session?.catalog_version;
    if(S.session===session&&version&&S.catalog?.version!==version){
      const current=()=>S.session===session&&session.catalog_version===version;
      try{await syncCatalog(session,current);if(current())render();}
      catch(error){if(current())notice('草稿已保存，暂时无法读取已绑定的报告：'+error.message,true);}
    }
  });
  return saveQueue;
}
async function recent(){
  const request = ++recentRequest, list = $('recent');
  try {
    const values = await api('/api/recent');
    if (request !== recentRequest) return;
    list.innerHTML=values.map(row=>`<button class="recent" data-session="${esc(row.session_id)}"><b>${esc(row.product||row.root.split(/[\\/]/).pop())}</b><br><small>${esc(row.root)}</small></button>`).join('')||'<small>尚无任务，先选择目录。</small>';
  } catch (error) {
    if (request !== recentRequest) return;
    let warning = list.querySelector('.recent-refresh-warning');
    if (!warning) {
      warning = document.createElement('small');
      warning.className = 'recent-refresh-warning';
      list.append(warning);
    }
    warning.textContent = '最近任务暂未刷新：' + error.message;
  }
}
let recentRequest = 0;
async function syncCatalog(state,current=()=>true){const catalog=await api('/api/catalog'+(state.catalog_version?'?version='+encodeURIComponent(state.catalog_version):'')).catch(unavailableCatalog);if(!current())return;S.catalog=catalog;$('products').innerHTML=Object.keys(catalog.products).map(p=>`<option value="${esc(p)}"></option>`).join('');}
function setSession(state){
  if(S.job&&S.job.session_id!==state.session_id){S.job=null;renderResult();}
  S.session=state;S.files=M.clone(state.files);S.extra=[...state.extra_colors];S.active=state.active_color;S.mode=state.mode;S.display=state.display;S.history=[];S.preview=null;S.checked.clear();S.failed.clear();S.dirty=0;S.saved=0;$('sku-input').value=state.product||'';$('display-mode').value=S.display;$('save-state').textContent='草稿自动保存到本机';try{window.desktopDraft?.opened(state.session_id);localStorage.setItem('glassbox-v3-last',state.session_id);}catch{}render();}
async function loadSession(id,explicit=false){
  if(S.working||(explicit&&!$('busy').hidden))return;
  const previous=S.session;
  S.working=true;render();busy(true,'正在读取本机任务…');
  try{
    try{await flush();}catch(error){
      if(!explicit||previous?.session_id!==id||error.message!=='页面数据已过期，请刷新任务后重试')throw error;
      if(S.session!==previous)return;
      if(S.dirty!==S.saved&&!window.confirm('本机草稿已有新版本。确定放弃此窗口尚未保存的排图，并重新加载吗？'))return;
    }
    const epoch=S.dirty,current=()=>S.session===previous&&S.dirty===epoch;
    if(!current())return;
    const state=await api('/api/session/'+id);
    if(!current())return;
    await syncCatalog(state,current);
    if(!current())return;
    setSession(state);
    await showSessionBatch(state);
  }finally{S.working=false;busy(false);render();}
}
async function showSessionBatch(state){
  if(S.session!==state)return;
  S.job=null;renderResult();
  const jobId=state.pending_job||state.last_job;
  if(!jobId)return;
  const job=await api('/api/task/'+jobId);
  if(S.session!==state)return;
  if(job.task_id!==jobId||job.session_id!==state.session_id)throw Error('批次记录与当前草稿不符');
  S.job=job;renderResult();
  if(batchRunning(job))await pollJob(jobId,state);
}
async function openFolder(){if(S.working)return;await flush();busy(true,'请选择商品图片目录，正在读取完整路径…');try{const state=await api('/api/open-folder',{});if(state.cancelled)return;await syncCatalog(state);setSession(state);S.job=null;renderResult();void recent();notice(`已读取 ${state.files.length} 张图片，默认前九格，额外图片保留在各颜色下方。`);}finally{busy(false);}}
let thumbnailRetry=0;
function thumbnailSource(f){
  return `/api/image/${encodeURIComponent(S.session.session_id)}/${encodeURIComponent(f.id)}?r=${S.session.revision}`;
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
function card(f){const checked=S.checked.has(f.id),n=f.position,label=n===null?'额外':S.display==='numbers'?n:M.slot(n);return `<article class="card ${n!==null?'marked':''} ${checked?'checked':''}" draggable="true" data-file="${esc(f.id)}" style="--paint:${paint(f.color)}"><input class="card-check" type="checkbox" data-check="${esc(f.id)}" aria-label="勾选 ${esc(titleOf(f))}" ${checked?'checked':''}><span class="badge">${esc(label)}</span>${f.supported&&!S.failed.has(f.id)?`<img src="${thumbnailSource(f)}" loading="lazy" draggable="false" alt="${esc(titleOf(f))}">`:`<div class="invalid">${thumbnailProblem(f)}</div>`}<div class="name">${esc(titleOf(f))}</div><div class="meta">${esc(f.color||'待指定颜色')} ${n===null?'· 不改名':`· ${M.slot(n)}`}</div><button class="zoom" data-zoom="${f.id}">放大</button><div style="clear:both"></div></article>`;}
function board(color){const rows=S.files.filter(f=>f.color===color),extras=rows.filter(f=>f.position===null),count=rows.length-extras.length;return `<section class="board ${color===null?'unknown':''}" id="${boardId(color)}"><div class="board-head"><h3><span class="dot" style="--paint:${paint(color)}"></span>${esc(color||'待指定颜色')}</h3><small>${count} 张入槽 · ${extras.length} 张额外</small></div>${color!==null?`<div class="slot-scroll"><div class="slots">${Array.from({length:9},(_,i)=>{const n=i+1,f=rows.find(f=>f.position===n);return `<div class="slot" data-drop="true" data-color="${esc(color)}" data-position="${n}"><div class="slot-label"><span>${M.slot(n)}</span><small>${n===1?'主图':`附图 ${n-1}`}</small></div>${f?card(f):'<div class="empty-slot">拖图片到这里</div>'}</div>`;}).join('')}</div></div>`:''}<div class="extra" data-drop="true" data-color="${esc(color||'')}" data-position=""><div class="extra-title"><b>${color===null?'待指定颜色 · 不改名、不进包':'额外图片 · 不改名、不进包'}</b><span>执行时移至上一级备用目录</span></div>${extras.length?`<div class="extra-cards">${extras.map(card).join('')}</div>`:'<div class="extra-placeholder">可把不使用的图片拖到这里；不会删除图片。</div>'}</div></section>`;}
function render(){const state=S.session,loaded=!!state;$('workspace').hidden=!loaded;$('empty').hidden=loaded;$('footer').hidden=!loaded;$('folder-title').textContent=loaded?state.root.split(/[\\/]/).pop():'把图片拖到你想要的位置。';$('root-path').textContent=loaded?state.root:'选目录后自动记录完整路径，无需再手动告诉 Codex。';$('mode-drag').classList.toggle('active',S.mode==='drag');$('mode-click').classList.toggle('active',S.mode==='click');$('undo-layout').disabled=!S.history.length||S.working;const version=state?.catalog_version;$('data-note').textContent=S.catalog.reportError||(version?`商品数据版本：${version}`:'尚未绑定报告，可让 Codex 导入商品数据。');$('colors').innerHTML=palette().map(color=>{const rows=S.files.filter(f=>f.color===color),n=rows.filter(f=>f.position!==null).length;return `<button class="color ${color===S.active?'active':''}" data-color="${esc(color)}"><span class="dot" style="--paint:${paint(color)}"></span><span class="color-info"><b>${esc(color)}</b><small>${n} / 9 个位置 · ${rows.length-n} 张额外</small></span></button>`;}).join('');if(!loaded)return;const selected=S.files.filter(f=>f.position!==null).length;$('counts').textContent=`${selected} 张入槽 · ${S.files.length-selected} 张额外 · ${palette().filter(c=>S.files.some(f=>f.color===c)).length} 个颜色`;$('checked-count').textContent=`已勾选 ${S.checked.size} 张`;$('check-all').checked=S.checked.size===S.files.length;$('check-all').indeterminate=S.checked.size>0&&S.checked.size<S.files.length;const colors=[...new Set(S.files.map(f=>f.color).filter(Boolean))];if(S.active&&!colors.includes(S.active))colors.push(S.active);$('boards').innerHTML=S.mode==='drag'?colors.map(board).join('')+(S.files.some(f=>!f.color)?board(null):''):`<div class="click-grid">${S.files.map(card).join('')}</div>`;for(const id of ['organize-package','organize-only','replace-preview','clear-color','clear-all','apply-batch','import-button','open-folder','mode-drag','mode-click','sku-button','add-color','display-mode','export-draft','check-all','uncheck','batch-slot','batch-color'])$(id).disabled=S.working;}
function zipDownloadWarning(job, index) {
  const unverified = job.zip_unverified?.includes(index) ??
    !(job.packages?.length || job.ordinary_receipt_version || job.pack_receipt_version ||
      job.pack_preview_id || job.operation === 'export-only');
  return unverified ? ' · 历史 ZIP 未校验' : '';
}
function renderResult(){
  const el=$('result'),job=S.job;if(!job){el.hidden=true;return;}el.hidden=false;
  const running=batchRunning(job),failed=job.status.endsWith('failed');el.className='result'+(failed?' error':'');
  const text=running?(job.stage==='packaging'||job.status==='organized'?'正在匹配 ASIN、写入并校验 ZIP…':'正在整理文件名和备用图片…'):job.status==='packaged'?`图包已生成：${job.image_count} 张上传图片。`:job.status==='organized'?'整理完成：图片已改名，额外图已归档。':job.status==='undone'?'本批已撤销，文件名和位置已恢复。':`执行失败：${job.error||job.status}`;
  el.innerHTML=`<b>${esc(text)}</b>${running?'<div class="progress-bar"><i></i></div>':''}${job.output?`<p class="path">记录与输出：${esc(job.output)}</p>`:''}<div class="actions">${job.status==='packaged'?(job.zip_files||[]).map((p,i)=>`<a href="/api/download/${job.task_id}/${i}">${esc(p.split(/[\\/]/).pop())} · 下载 ZIP${zipDownloadWarning(job,i)}</a>`).join(''):''}${!running?`<button data-job-action="open" class="small">打开输出文件夹</button>`:''}${!running&&['organized','packaged','package-failed'].includes(job.status)?'<button data-job-action="undo" class="small">撤销本批整理</button>':''}${job.status==='package-failed'?'<button data-job-action="retry" class="primary">只重试 ZIP</button>':''}${job.recovery_status==='needs-recovery'?'<button data-job-action="undo">恢复中断的整理</button>':''}</div>`;
}
async function preview(action,advanced=false){const session=S.session;if(!session)return;requireOutputProduct(action);if(!advanced&&S.files.some(f=>f.position!==null&&S.failed.has(f.id)))throw Error('有入槽图片无法预览，请移到额外区或检查原文件');await flush();if(S.session!==session)throw Error('页面数据已过期，请重新载入任务');const body={session_id:session.session_id,revision:session.revision,action};if(advanced){const ids=[...S.checked];if(!ids.length)throw Error('请先勾选图片');const find=$('find-text').value;if(!find)throw Error('查找内容不能为空');const isRegex=$('replace-mode').value==='regex',source=isRegex?find:find.replace(/[.*+?^${}()|[\]\\]/g,'\\$&'),regex=new RegExp(source,'g'+($('ignore-case').checked?'i':''));const replacement=$('replace-text').value;body.operation='rename-only';body.targets=S.files.filter(f=>ids.includes(f.id)).map(f=>{const name=titleOf(f),dot=name.lastIndexOf('.'),stem=name.slice(0,dot),ext=name.slice(dot);return {id:f.id,name:stem.replace(regex,isRegex?replacement:()=>replacement)+ext};});}busy(true,'正在预检文件名、位置和 ASIN…');try{requireOutputProduct(action);const plan=await api('/api/preview',body);if(S.session!==session||session.revision!==body.revision)throw Error('页面数据已过期，请重新载入任务');S.preview=plan;$('preview-title').textContent=advanced?'检查高级改名':action==='package'?'检查整理与 ASIN 图包':'检查本次整理';$('preview-root').textContent=S.preview.root;const selected=S.preview.summary.filter(r=>!r.extra).length,extras=S.preview.summary.filter(r=>r.extra).length;$('preview-summary').textContent=`${selected} 张处理，${extras} 张保留原名归档。${action==='package'?`预计 ${S.preview.asin_count} 个 ASIN、${S.preview.output_count} 张上传图片。`:'本次不生成 ZIP。'}`;$('preview-rows').innerHTML=S.preview.summary.map(r=>`<tr><td>${esc(r.old)}</td><td>${esc(r.new)}</td><td>${esc(r.color||'未指定')} ${r.extra?'额外 / 不改名':esc(r.slot||'文字替换')}</td></tr>`).join('');$('execute').textContent=action==='package'?'确认整理并生成 ZIP':'确认执行整理';$('preview-dialog').showModal();}finally{busy(false);}}
async function pollJob(id,session=S.session){
  if(!session||S.session!==session)return;
  S.working=true;render();let task;
  try{
    do{
      task=await api('/api/task/'+id);
      if(S.session!==session)return;
      if(task.session_id!==session.session_id||task.task_id!==id)throw Error('批次状态与当前草稿不一致');
      S.job=task;renderResult();
      if(!batchRunning(task))break;
      await new Promise(r=>setTimeout(r,400));
    }while(S.session===session);
    if(S.session!==session)return;
    const state=await api('/api/session/'+session.session_id);
    if(S.session!==session)return;
    if(state.session_id!==session.session_id)throw Error('批次状态与当前草稿不一致');
    setSession(state);S.job=task;renderResult();void recent();
    if(task.status.endsWith('failed'))notice(task.error||'执行失败',true);
  }finally{S.working=false;render();}
}

async function execute(){
  if(S.working)return;
  const session=S.session,preview=S.preview;if(!preview)throw Error('请重新预览');
  requireOutputProduct(preview.action);
  S.working=true;render();$('preview-dialog').close();
  try{
    const task=await api('/api/run',{preview_id:preview.preview_id});
    if(S.session!==session)return;
    if(task.session_id!==session.session_id)throw Error('批次状态与当前草稿不一致');
    await pollJob(task.task_id,session);
  }
  finally{S.working=false;render();}
}
async function downloadOrder(confirmed) {
  const session = S.session, preview = confirmed ? S.preview : null;
  if (!session) throw Error('请先选择图片目录');
  await flush();
  if (S.session !== session || S.saved !== S.dirty) throw Error('页面数据已过期，请重新载入任务');
  if (confirmed) {
    if (!preview || S.preview !== preview) throw Error('请重新预览本次操作');
    requireOutputProduct(preview.action);
  }
  const response=await fetch('/api/export',{method:'POST',headers:{'Content-Type':'application/json','X-Glassbox-Token':BOOT.token},body:JSON.stringify({session_id:session.session_id,revision:session.revision,kind:confirmed?'confirmed':'draft',preview_id:confirmed?preview?.preview_id:undefined})});if(!response.ok){const value=await response.json();throw Error(value.error||'导出失败');}const blob=await response.blob(),url=URL.createObjectURL(blob),a=document.createElement('a');a.href=url;const name=/filename\*=UTF-8''([^;]+)/i.exec(response.headers.get('Content-Disposition')||'');a.download=name?decodeURIComponent(name[1]):(confirmed?'图序-确认清单.json':'图序-草稿.json');document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),10000);notice('已导出，包含完整原图路径和任务 ID。');}
function library(){const text=$('color-search').value.trim().toLowerCase(),names=[...new Set([...S.catalog.basic_colors.map(r=>r[0]),...S.catalog.all_colors])];$('color-library').innerHTML=names.filter(c=>c.toLowerCase().includes(text)||(S.catalog.basic_colors.find(r=>r[0]===c)?.[1]||'').includes(text)).slice(0,150).map(c=>`<button data-color="${esc(c)}">${esc(c)} <small>${esc(S.catalog.basic_colors.find(r=>r[0]===c)?.[1]||'')}</small></button>`).join('')||'<small>没有匹配项，可直接使用输入的新名称。</small>';}
function useColor(color){if(S.working)throw Error('请等待文件操作完成');if(!M.key(color))throw Error('请输入颜色名');const chosen=color.trim();if(!palette().includes(chosen))S.extra.push(chosen);S.active=chosen;if(S.session)changed();$('color-dialog').close();render();}
function guarded(fn){return (...args)=>Promise.resolve().then(()=>fn(...args)).catch(e=>notice(e.message,true));}
$('open-folder').onclick=guarded(openFolder);$('open-empty').onclick=guarded(openFolder);$('help-button').onclick=()=>$('help-dialog').showModal();$('exit-button').onclick=guarded(async()=>{await flush();await api('/api/exit',{});busy(true,'本机工具已退出，可以关闭本页。');});
$('mode-drag').onclick=()=>{S.mode='drag';if(S.session)changed();render();};$('mode-click').onclick=()=>{S.mode='click';if(S.session)changed();render();};$('display-mode').onchange=e=>{S.display=e.target.value;changed();render();};
$('undo-layout').onclick=guarded(()=>{
  const old=S.history.pop();if(!old)return;
  S.files=old.files;S.extra=old.extra;S.active=old.active;
  if(S.session.product!==old.product){S.session.product=old.product;$('sku-input').value=old.product||'';}
  changed();render();
});$('clear-color').onclick=guarded(()=>change(()=>M.clear(S.files,S.active)));$('clear-all').onclick=guarded(()=>change(()=>M.clear(S.files)));
$('sku-button').onclick=guarded(async()=>{
  const session=S.session;
  if(!session)throw Error('请先选择图片目录');
  if(S.working||!$('busy').hidden)return;
  const input=$('sku-input'),raw=input.value.trim();
  if(!raw)throw Error('请输入完整款号或 seller SKU');
  S.working=true;
  render();
  try{
    await flush(raw);
    if(S.session===session&&input.value.trim()===raw)input.value=session.product;
  }finally{S.working=false;render();}
});
$('sku-input').onkeydown=e=>{if(e.key==='Enter')$('sku-button').click();};
$('colors').onclick=e=>{if(S.working)return;const b=e.target.closest('[data-color]');if(!b)return;S.active=b.dataset.color;if(S.session)changed();render();if(S.mode==='drag')document.getElementById(boardId(S.active))?.scrollIntoView({behavior:'smooth',block:'nearest'});};
$('add-color').onclick=()=>{$('color-search').value='';library();$('color-dialog').showModal();$('color-search').focus();};$('color-search').oninput=library;$('color-search').onkeydown=e=>{if(e.key==='Enter')guarded(()=>useColor(e.target.value))();};$('use-color').onclick=guarded(()=>useColor($('color-search').value));$('color-library').onclick=guarded(e=>{const b=e.target.closest('[data-color]');if(b)useColor(b.dataset.color);});
$('boards').addEventListener('dragstart',e=>{const card=e.target.closest('[data-file]');if(!card||S.working)return;dragId=card.dataset.file;e.dataTransfer.setData('application/x-glassbox-image',dragId);e.dataTransfer.setData('text/plain',dragId);e.dataTransfer.effectAllowed='move';card.classList.add('dragging');});$('boards').addEventListener('dragend',()=>{dragId=null;document.querySelectorAll('.dragging,.drop-hover').forEach(e=>e.classList.remove('dragging','drop-hover'));});$('boards').addEventListener('dragover',e=>{const target=e.target.closest('[data-drop]');if(!target||!dragId||S.working)return;e.preventDefault();e.dataTransfer.dropEffect='move';target.classList.add('drop-hover');});$('boards').addEventListener('dragleave',e=>{const target=e.target.closest('[data-drop]');if(target&&!target.contains(e.relatedTarget))target.classList.remove('drop-hover');});$('boards').addEventListener('drop',e=>{const target=e.target.closest('[data-drop]');if(!target||S.working)return;const id=e.dataTransfer.getData('application/x-glassbox-image')||dragId;if(!id||!S.files.some(f=>f.id===id))return;e.preventDefault();const color=target.dataset.color||null,n=target.dataset.position?Number(target.dataset.position):null;dragId=null;setTimeout(()=>guarded(()=>change(()=>M.drop(S.files,id,color,n)))(),0);});
$('boards').onchange=e=>{if(e.target.dataset.check){if(e.target.checked)S.checked.add(e.target.dataset.check);else S.checked.delete(e.target.dataset.check);render();}};$('boards').onclick=guarded(e=>{if(e.target.closest('input'))return;const retry=e.target.closest('[data-retry-thumbnail]');if(retry)return retryThumbnail(retry);const zoom=e.target.closest('[data-zoom]');if(zoom){const f=S.files.find(f=>f.id===zoom.dataset.zoom);$('zoom-name').textContent=titleOf(f);$('zoom-image').src=thumbnailSource(f);$('zoom-dialog').showModal();return;}const card=e.target.closest('[data-file]');if(card&&S.mode==='click')change(()=>M.toggle(S.files,card.dataset.file,S.active));});
$('batch-slot').innerHTML=Array.from({length:9},(_,i)=>`<option value="${i+1}">${M.slot(i+1)}</option>`).join('');$('check-all').onchange=e=>{S.checked=e.target.checked?new Set(S.files.map(f=>f.id)):new Set();render();};$('uncheck').onclick=()=>{S.checked.clear();render();};$('apply-batch').onclick=guarded(()=>change(()=>M.batch(S.files,[...S.checked],Number($('batch-slot').value),$('batch-color').value==='active'?S.active:null)));
$('organize-only').onclick=guarded(()=>preview('organize'));$('organize-package').onclick=guarded(()=>preview('package'));$('replace-preview').onclick=guarded(()=>preview('organize',true));$('execute').onclick=guarded(execute);$('export-draft').onclick=guarded(()=>downloadOrder(false));$('export-confirmed').onclick=guarded(()=>downloadOrder(true));
$('import-button').onclick=()=>{if(!S.session)return notice('请先选择原图片目录',true);$('import-file').click();};
$('import-file').onchange=guarded(async e=>{
  const file=e.target.files[0], session=S.session;
  if(!file||!session||S.working||!$('busy').hidden)return;
  S.working=true;render();
  busy(true,'正在恢复清单并核对图片…');
  try {
    await flush();
    const context=JSON.stringify({session_id:session.session_id,revision:session.revision});
    const order=(await file.text()).trim();
    JSON.parse(order);
    if(S.session!==session)throw Error('页面数据已过期，请重新载入任务');
    const restored=await apiJson('/api/import',context.slice(0,-1)+',"order":'+order+'}');
    const current=()=>S.session===session;
    if(!current())return;
    let state=restored,batchError='';
    try{
      const latest=await api('/api/session/'+restored.session_id);
      if(latest.session_id!==restored.session_id)throw Error('草稿标识与清单不一致');
      state=latest;
    }catch(error){batchError=error.message;}
    if(!current())return;
    await syncCatalog(state,current);
    if(!current())return;
    setSession(state);S.job=null;renderResult();
    if(!batchError){
      try{await showSessionBatch(state);}catch(error){batchError=error.message;}
    }
    if(S.session?.session_id!==state.session_id)return;
    const message=[restored.restore_warning,batchError&&'已恢复排图，批次暂时无法读取：'+batchError+'。请从最近任务重新打开草稿。'].filter(Boolean).join('\n');
    notice(message||'已恢复，原位置和空格均已保留。',Boolean(message));
  }finally{e.target.value='';S.working=false;busy(false);render();}
});
$('recent').onclick=guarded(e=>{const button=e.target.closest('[data-session]');if(button)return loadSession(button.dataset.session,true);});
$('result').onclick=guarded(async e=>{
  const action=e.target.closest('[data-job-action]')?.dataset.jobAction;
  const job=S.job,session=S.session;
  if(!action||!session||!job||job.session_id!==session.session_id||S.working||!$('busy').hidden)return;
  if(action==='open')return api('/api/open-output',{job_id:job.task_id});
  if(action!=='retry'&&action!=='undo')return;
  S.working=true;
  busy(true,action==='retry'?'正在保存排图并核对重试条件…':'正在保存排图并撤销整理…');
  render();
  try{
    await flush();
    if(S.session!==session||S.job?.task_id!==job.task_id||S.job.session_id!==session.session_id)return;
    if(action==='retry'){
      const task=await api('/api/retry',{job_id:job.task_id});
      if(S.session!==session)return;
      if(task.session_id!==session.session_id||task.task_id!==job.task_id)throw Error('批次状态与当前草稿不一致');
      await pollJob(task.task_id,session);
    }else{
      const state=await api('/api/undo',{job_id:job.task_id});
      const latest=await api('/api/task/'+job.task_id);
      if(S.session!==session)return;
      if(state.session_id!==session.session_id||latest.session_id!==session.session_id||latest.task_id!==job.task_id)
        throw Error('批次状态与当前草稿不一致');
      setSession(state);
      S.job=latest;renderResult();void recent();
    }
  }finally{S.working=false;busy(false);render();}
});
document.querySelectorAll('[data-close]').forEach(b=>b.onclick=()=>b.closest('dialog').close());document.addEventListener('keydown',e=>{if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='z'&&!document.querySelector('dialog[open]')&&!/INPUT|TEXTAREA/.test(e.target.tagName)){e.preventDefault();$('undo-layout').click();}});window.addEventListener('beforeunload',e=>{if(S.dirty!==S.saved||S.working){e.preventDefault();e.returnValue='';}});
(async()=>{busy(true,'正在载入本机工具…');try{history.replaceState(null,'',location.pathname);let last=null;try{last = window.desktopDraft ? window.desktopDraft.last('glassbox-v3-last') : localStorage.getItem('glassbox-v3-last');}catch{}S.catalog=await api('/api/catalog').catch(unavailableCatalog);$('products').innerHTML=Object.keys(S.catalog.products).map(p=>`<option value="${esc(p)}"></option>`).join('');void recent();if(last)await loadSession(last);render();if(BOOT.resumeWarning)notice(BOOT.resumeWarning,true);}finally{busy(false);}})().catch(e=>notice(e.message,true));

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
