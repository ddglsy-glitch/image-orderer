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
function remember(){S.history.push({files:M.clone(S.files),extra:[...S.extra],active:S.active,product:S.session.product,drag_behavior:S.drag_behavior});if(S.history.length>60)S.history.shift();}
function changed(){S.dirty++;S.preview=null;$('save-state').textContent='正在保存本机草稿…';clearTimeout(saveTimer);saveTimer=setTimeout(()=>flush().catch(e=>notice(e.message,true)),350);}
function change(fn){if(S.working)throw Error('请等待当前文件操作完成');const files=fn();remember();S.files=files;changed();render();}
async function flush(product=null){
  clearTimeout(saveTimer);
  const session=S.session;
  saveQueue=saveQueue.catch(()=>{}).then(async()=>{
    let choice=product;
    while(session&&S.session===session&&(S.saved!==S.dirty||choice!==null)){
      const epoch=S.dirty;
      const payload={session_id:session.session_id,revision:session.revision,drag_behavior:S.drag_behavior,
        layout:S.files.map(({id,color,position})=>({id,color,position})),extra_colors:S.extra,
        active_color:S.active,mode:S.mode,display:S.display,product:choice??session.product};
      const saved=await api('/api/save',payload);
      if(S.session!==session)return;
      if(choice!==null&&saved.product!==session.product){remember();S.preview=null;}
      session.revision=saved.revision;
      session.product=saved.product;
      session.content_revision=saved.content_revision;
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
  S.session=state;S.files=M.clone(state.files);S.extra=[...state.extra_colors];S.active=state.active_color;S.mode=state.mode;S.display=state.display;S.drag_behavior=state.drag_behavior||'insert';S.history=[];S.preview=null;S.checked.clear();S.failed.clear();S.dirty=0;S.saved=0;$('sku-input').value=state.product||'';$('input-path').value=state.root;$('display-mode').value=S.display;$('save-state').textContent='草稿自动保存到本机';try{window.desktopDraft?.opened(state.session_id);localStorage.setItem('glassbox-v31-last',state.session_id);}catch{}render();}
async function loadSession(id,explicit=false){
  if(S.working||(explicit&&!$('busy').hidden))return;
  const previous=S.session;
  S.working=true;render();busy(true,'正在读取本机任务…');
  try{
    try{await flush();}catch(error){
      if(!explicit||previous?.session_id!==id||error.message!=='页面数据已过期，请重新载入任务')throw error;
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
  const jobId=state.pending_job||state.last_output_job||state.last_job;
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
function card(f){const checked=S.checked.has(f.id),n=f.position,label=n===null?'额外':S.display==='numbers'?n:M.slot(n);return `<article class="card ${n!==null?'marked':''} ${checked?'checked':''}" draggable="true" data-file="${esc(f.id)}" style="--paint:${paint(f.color)}"><input class="card-check" type="checkbox" data-check="${esc(f.id)}" aria-label="勾选 ${esc(titleOf(f))}" ${checked?'checked':''}><span class="badge">${esc(label)}</span>${f.supported&&!S.failed.has(f.id)?`<img src="${thumbnailSource(f)}" loading="lazy" draggable="false" alt="${esc(titleOf(f))}">`:`<div class="invalid">${thumbnailProblem(f)}</div>`}<div class="name">${esc(titleOf(f))}</div><div class="meta">${esc(f.color||'待指定颜色')} ${n===null?'· 不改名':`· ${M.slot(n)}`}</div><button class="zoom" data-zoom="${f.id}">放大</button><div style="clear:both"></div></article>`;}
function board(color){const rows=S.files.filter(f=>f.color===color),extras=rows.filter(f=>f.position===null),count=rows.length-extras.length;return `<section class="board ${color===null?'unknown':''}" id="board-${color===null?'unknown':M.key(color)}"><div class="board-head"><h3><span class="dot" style="--paint:${paint(color)}"></span>${esc(color||'待指定颜色')}</h3><small>${count} 张入槽 · ${extras.length} 张额外</small></div>${color!==null?`<div class="slot-scroll"><div class="slots">${Array.from({length:9},(_,i)=>{const n=i+1,f=rows.find(f=>f.position===n);return `<div class="slot" data-drop="true" data-color="${esc(color)}" data-position="${n}"><div class="slot-label"><span>${M.slot(n)}</span><small>${n===1?'主图':`附图 ${n-1}`}</small></div>${f?card(f):'<div class="empty-slot">拖图片到这里</div>'}</div>`;}).join('')}</div></div>`:''}<div class="extra" data-drop="true" data-color="${esc(color||'')}" data-position=""><div class="extra-title"><b>${color===null?'待指定颜色 · 不改名、不进包':'额外图片 · 不改名、不进包'}</b><span>执行时移至上一级备用目录</span></div>${extras.length?`<div class="extra-cards">${extras.map(card).join('')}</div>`:'<div class="extra-placeholder">可把不使用的图片拖到这里；不会删除图片。</div>'}</div></section>`;}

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
  node.classList.toggle('checked',S.checked.has(f.id));node.classList.toggle('marked',f.position!==null);
  node.style.setProperty('--paint',paint(f.color));
  node.querySelector('.card-check').checked=S.checked.has(f.id);
  node.querySelector('.badge').textContent=f.position===null?'额外':S.display==='numbers'?f.position:M.slot(f.position);
  node.querySelector('.name').textContent=titleOf(f);
  node.querySelector('.meta').textContent=(f.color||'待指定颜色')+(f.position===null?' · 不改名':' · '+M.slot(f.position));
  return node;
}
function colorBoard(color){
  let el=boardCache.get(color);
  if(!el){
    el=document.createElement('section');el.className='board'+(color===null?' unknown':'');el.id=boardId(color);
    el.innerHTML=`<div class="board-head"><h3><span class="dot"></span><b></b></h3><small></small></div><div class="slot-scroll"><div class="slots"></div></div><div class="extra" data-drop="true" data-position=""><div class="extra-title"><b></b><span>执行时移至上一级备用目录</span></div><div class="extra-cards"></div></div>`;
    const slots=el.querySelector('.slots');
    if(color!==null)for(let n=1;n<=9;n++){const cell=document.createElement('div');cell.className='slot';cell.dataset.drop='true';cell.dataset.color=color;cell.dataset.position=n;cell.innerHTML=`<div class="slot-label"><span>${M.slot(n)}</span><small>${n===1?'主图':'附图 '+(n-1)}</small></div><div class="slot-body"></div>`;slots.append(cell);}
    else el.querySelector('.slot-scroll').hidden=true;
    boardCache.set(color,el);
  }
  const rows=S.files.filter(f=>f.color===color),extras=rows.filter(f=>f.position===null);
  el.querySelector('.board-head b').textContent=color||'待指定颜色';el.querySelector('.dot').style.setProperty('--paint',paint(color));
  el.querySelector('.board-head small').textContent=`${rows.length-extras.length} 张入槽 · ${extras.length} 张额外`;
  const extra=el.querySelector('.extra');extra.dataset.color=color||'';
  extra.querySelector('.extra-title b').textContent=color===null?'待指定颜色 · 不改名、不进包':'额外图片 · 不改名、不进包';
  for(const cell of el.querySelectorAll('.slot')){
    const f=rows.find(f=>f.position===Number(cell.dataset.position)),body=cell.querySelector('.slot-body');
    if(f)reconcile(body,[imageCard(f)]);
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
  $('data-note').textContent=S.catalog.reportError||(state?.catalog_version?`当前任务报告：${src.name||state.catalog_version}\n导入：${src.imported_at?new Date(src.imported_at).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai'}):'未记录'}\n版本：${state.catalog_version}`:'本任务尚未绑定商品报告。');
  $('switch-catalog').hidden=!loaded||!latest?.version||latest.version===state.catalog_version;
  $('colors').innerHTML=palette().map(color=>{const rows=S.files.filter(f=>f.color===color),n=rows.filter(f=>f.position!==null).length;return `<button class="color ${color===S.active?'active':''}" data-color="${esc(color)}"><span class="dot" style="--paint:${paint(color)}"></span><span class="color-info"><b>${esc(color)}</b><small>${n} / 9 个位置 · ${rows.length-n} 张额外</small></span></button>`;}).join('');
  if(!loaded)return;
  const selected=S.files.filter(f=>f.position!==null).length;
  $('counts').textContent=`${selected} 张入槽 · ${S.files.length-selected} 张额外`;
  $('checked-count').textContent=`已勾选 ${S.checked.size} 张`;$('check-all').checked=S.checked.size===S.files.length;$('check-all').indeterminate=S.checked.size>0&&S.checked.size<S.files.length;
  if(S.mode==='drag'){
    const colors=[...new Set(S.files.map(f=>f.color).filter(Boolean))];if(S.active&&!colors.includes(S.active))colors.push(S.active);
    const boards=colors.map(colorBoard);if(S.files.some(f=>!f.color))boards.push(colorBoard(null));reconcile($('boards'),boards);
  }else{let grid=$('boards').querySelector('.click-grid');if(!grid){grid=document.createElement('div');grid.className='click-grid';}reconcile(grid,S.files.map(imageCard));reconcile($('boards'),[grid]);}
  for(const id of ['organize-package','generate-images','organize-only','replace-preview','clear-color','clear-all','apply-batch','import-button','open-folder','open-path','mode-drag','mode-click','sku-button','add-color','display-mode','export-draft','check-all','uncheck','batch-slot','batch-color','drag-behavior','report-button','choose-output','switch-catalog'])$(id).disabled=S.working;
}


function outputVersion(job){return job.zip_output?.split(/[\\/]/).pop();}
function zipDownloadUrl(job, index){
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
function renderResult(){
 const el=$('result'),job=S.job;if(!job){el.hidden=true;return;}el.hidden=false;
 const running=batchRunning(job),failed=job.status.endsWith('failed');el.className='result'+(failed?' error':'');
 let text=running?'正在处理并校验文件…':job.status==='packaged'?`图包已生成：${job.image_count} 张图片。`:job.status==='images-ready'?`ASIN 图片已生成：${job.image_count} 张，可先打开文件夹检查。`:job.status==='organized'?'原图整理完成。':job.status==='undone'?'旧批次已恢复。':`本批未完成：${job.error||job.status}`;
 if(job.naming_undo_status==='undone')text+=' 本批命名已撤销，成品保留。';
 if(job.warning)text+=' '+job.warning;
 el.innerHTML=`<b>${esc(text)}</b>${running?'<div class="progress-bar"><i></i></div>':''}<p class="path">${esc(job.images_dir||job.zip_output||job.output||'')}</p><div class="actions">${(job.zip_files||[]).map((p,i)=>`<a href="${esc(zipDownloadUrl(job,i))}">${esc(p.split(/[\\/]/).pop())} · 下载${zipDownloadWarning(job,i)}</a>`).join('')}${!running?'<button data-job-action="open">打开输出目录</button>':''}${job.images_dir&&!running?'<button data-job-action="images">打开 ASIN 图片</button><button data-job-action="pack" class="primary">检查本批图片并生成 ZIP</button>':''}${!running&&['organized','packaged','images-ready','package-failed'].includes(job.status)&&job.naming_undo_status!=='undone'?'<button data-job-action="undo">撤销本批命名</button>':''}${job.status==='package-failed'&&!job.images_dir?'<button data-job-action="retry">只重试输出</button>':''}${job.recovery_status==='needs-recovery'?'<button data-job-action="undo">恢复中断操作</button>':''}</div>`;
}

async function preview(action,advanced=false){const session=S.session;if(!session)return;requireOutputProduct(action);if(action!=='organize'&&!S.output_root){if(!await chooseOutput())return;}if(!advanced&&S.files.some(f=>f.position!==null&&S.failed.has(f.id)))throw Error('有入槽图片无法预览，请移到额外区或检查原文件');await flush();if(S.session!==session)throw Error('页面数据已过期，请重新载入任务');const body={session_id:session.session_id,revision:session.revision,action};if(advanced){const ids=[...S.checked];if(!ids.length)throw Error('请先勾选图片');const find=$('find-text').value;if(!find)throw Error('查找内容不能为空');const isRegex=$('replace-mode').value==='regex',source=isRegex?find:find.replace(/[.*+?^${}()|[\]\\]/g,'\\$&'),regex=new RegExp(source,'g'+($('ignore-case').checked?'i':''));const replacement=$('replace-text').value;body.operation='rename-only';body.targets=S.files.filter(f=>ids.includes(f.id)).map(f=>{const name=titleOf(f),dot=name.lastIndexOf('.'),stem=name.slice(0,dot),ext=name.slice(dot);return {id:f.id,name:stem.replace(regex,isRegex?replacement:()=>replacement)+ext};});}busy(true,'正在预检文件名、位置和 ASIN…');try{requireOutputProduct(action);const plan=await api('/api/preview',body);if(S.session!==session||session.revision!==body.revision)throw Error('页面数据已过期，请重新载入任务');S.preview=plan;$('preview-title').textContent=advanced?'检查高级改名':action==='package'?'检查整理与 ASIN 图包':action==='images'?'检查整理与 ASIN 图片':'检查本次整理';$('preview-root').textContent=S.preview.root+(S.preview.delivery_root?'\n输出：'+S.preview.delivery_root:'');const selected=S.preview.summary.filter(r=>!r.extra).length,extras=S.preview.summary.filter(r=>r.extra).length;$('preview-summary').textContent=`${selected} 张处理，${extras} 张保留原名归档。${action!=='organize'?`预计 ${S.preview.asin_count} 个 ASIN、${S.preview.output_count} 张上传图片。`:'本次不生成 ZIP。'}`;$('preview-rows').innerHTML=S.preview.summary.map(r=>`<tr><td>${esc(r.old)}</td><td>${esc(r.new)}</td><td>${esc(r.color||'未指定')} ${r.extra?'额外 / 不改名':esc(r.slot||'文字替换')}</td></tr>`).join('');$('execute').textContent=action==='package'?'确认整理并生成 ZIP':action==='images'?'确认整理并生成 ASIN 图片':'确认执行整理';$('preview-dialog').showModal();}finally{busy(false);}}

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
  S.files=old.files;S.extra=old.extra;S.active=old.active;S.drag_behavior=old.drag_behavior||S.drag_behavior;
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
$('boards').addEventListener('dragstart',e=>{const card=e.target.closest('[data-file]');if(!card||S.working)return;dragId=card.dataset.file;e.dataTransfer.setData('application/x-glassbox-image',dragId);e.dataTransfer.setData('text/plain',dragId);e.dataTransfer.effectAllowed='move';card.classList.add('dragging');});$('boards').addEventListener('dragend',()=>{dragId=null;document.querySelectorAll('.dragging,.drop-hover').forEach(e=>e.classList.remove('dragging','drop-hover'));});$('boards').addEventListener('dragover',e=>{const target=e.target.closest('[data-drop]');if(!target||!dragId||S.working)return;e.preventDefault();e.dataTransfer.dropEffect='move';target.classList.add('drop-hover');});$('boards').addEventListener('dragleave',e=>{const target=e.target.closest('[data-drop]');if(target&&!target.contains(e.relatedTarget))target.classList.remove('drop-hover');});$('boards').addEventListener('drop',e=>{const target=e.target.closest('[data-drop]');if(!target||S.working)return;const id=e.dataTransfer.getData('application/x-glassbox-image')||dragId;if(!id||!S.files.some(f=>f.id===id))return;e.preventDefault();const color=target.dataset.color||null,n=target.dataset.position?Number(target.dataset.position):null;dragId=null;setTimeout(()=>guarded(()=>change(()=>M.drop(S.files,id,color,n,S.drag_behavior)))(),0);});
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
  if(action==='open')return api('/api/open-output',{job_id:job.task_id,version:outputVersion(job)});
  if(action==='images')return api('/api/open-output',{job_id:job.task_id,which:'images'});
  if(action==='pack')return inspectOutput();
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
(async()=>{busy(true,'正在载入本机工具…');try{history.replaceState(null,'',location.pathname);S.output_root=(await api('/api/settings')).output_root;S.latestCatalog=await api('/api/catalog').catch(unavailableCatalog);S.catalog=S.latestCatalog;void recent();let last=null;try{last = window.desktopDraft ? window.desktopDraft.last('glassbox-v31-last') : localStorage.getItem('glassbox-v31-last');}catch{}if(last)await loadSession(last);render();if(BOOT.resumeWarning)notice(BOOT.resumeWarning,true);}finally{busy(false);}})().catch(e=>notice(e.message,true));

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
$('open-path').onclick=guarded(async()=>{if(S.working)return;await flush();busy(true,'正在读取图片目录…');try{const state=await api('/api/open-path',{path:$('input-path').value});await syncCatalog(state);setSession(state);S.job=null;renderResult();void recent();}finally{busy(false);}});
$('input-path').onkeydown=e=>{if(e.key==='Enter')$('open-path').click();};
$('drag-behavior').onchange=e=>{remember();S.drag_behavior=e.target.value;changed();render();};
$('generate-images').onclick=guarded(()=>preview('images'));
const reportDialog = $('report-dialog');
const reportFields = ['report-sheet', 'report-sku', 'report-asin'];
let reportPreview = null, reportRequest = 0, reportApplying = false;

function reportMappingChanges(changes) {
  const added = changes.mapping_conflicts_added || 0, removed = changes.mapping_conflicts_removed || 0;
  return added || removed ? `\n款号映射冲突新增 ${added} 条，解除 ${removed} 条。` : '';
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
  $('report-apply').disabled = true;
  return ++reportRequest;
}
function resetReport() {
  invalidateReportPreview();
  for (const id of reportFields) $(id).innerHTML = '<option value="">自动识别</option>';
  $('report-summary').textContent = '选择完整商品报告，先查看字段和差异。';
}
function reportRequestIsCurrent(request, selection) {
  return reportDialog.open && reportRequest === request && sameReportSelection(selection);
}
$('report-button').onclick = () => {
  if (reportDialog.open || reportApplying) return;
  resetReport();
  reportDialog.showModal();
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
  } else {
    $('report-summary').textContent = '请识别并预览当前商品报告。';
  }
});
$('report-preview').onclick = guarded(async () => {
  if (reportApplying || !reportDialog.open) return;
  const selection = reportSelection(), request = invalidateReportPreview();
  const body = {path: selection.path};
  if (selection.sheet) body.sheet = selection.sheet;
  for (const column of ['sku_column', 'asin_column']) {
    if (selection[column] !== '') body[column] = Number(selection[column]);
  }
  $('report-summary').textContent = '正在识别报告并比较数据…';
  let value;
  try {
    value = await api('/api/report/preview', body);
  } catch (error) {
    if (reportRequestIsCurrent(request, selection)) $('report-summary').textContent = error.message;
    return;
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
  if (value.needs_columns) {
    $('report-summary').textContent = value.message || '未能唯一识别，请选择 SKU 和子 ASIN 对应列，再点“识别并预览”。';
    return;
  }
  const usableMappings = value.usable_mappings ?? value.usable;
  $('report-summary').textContent = `${value.source_name}\n记录 ${value.records}，可用款号颜色映射 ${usableMappings}，款号 ${value.products}\n待核对行 ${value.issues}，存在冲突的款号 ${value.conflicts}\n新增 ${value.changes.added}，消失 ${value.changes.removed}，变化 ${value.changes.changed}${reportMappingChanges(value.changes)}\n确认后完整更新默认报告；当前任务数据不自动切换。` +
    '\n差异明细（每类最多50条）：' + JSON.stringify(value.change_details) +
    '\n冲突：' + JSON.stringify(value.conflict_details) +
    '\n待核对行（最多50条）：' + JSON.stringify(value.issue_details);
  if (!usableMappings) $('report-summary').textContent += '\n没有可用映射，请先纠正报告。';
  if (value.preview_id && usableMappings) {
    reportPreview = {id: value.preview_id, selection: reportSelection()};
    $('report-apply').disabled = false;
  }
});
$('report-apply').onclick = guarded(async () => {
  if (reportApplying || !reportDialog.open) return;
  if (!reportPreview || !sameReportSelection(reportPreview.selection)) {
    invalidateReportPreview();
    throw Error('请重新识别并预览当前选择。');
  }
  const previewId = reportPreview.id;
  reportApplying = true;
  const controls = Array.from(reportDialog.querySelectorAll('input, select, button'), element => [element, element.disabled]);
  for (const [element] of controls) element.disabled = true;
  try {
    const activated = await api('/api/report/apply', {preview_id: previewId});
    invalidateReportPreview();
    let message = '新报告已启用。当前任务可查看差异后另行切换。';
    try {
      S.latestCatalog = await api('/api/catalog');
    } catch (error) {
      S.latestCatalog = {...unavailableCatalog(error), version:activated.version};
      message = '新报告已启用。暂时无法读取新报告的商品列表：' + error.message + '。请重新打开页面刷新。';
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
});
$('switch-catalog').onclick=guarded(async()=>{
  const session=S.session;
  if(!session||S.working||!$('busy').hidden)return;
  S.working=true;render();busy(true,'正在核对商品报告变更…');
  try{
    await flush();
    if(S.session!==session)return;
    const preview=await api('/api/catalog-switch/preview',{session_id:session.session_id});
    if(S.session!==session)return;
    if(preview.session_id!==session.session_id||preview.revision!==session.revision)
      throw Error('页面数据已过期，请重新载入任务');
    switchPreview=preview;
    $('switch-summary').textContent=`新报告：${preview.source.name}\n新增 ${preview.changes.added}，消失 ${preview.changes.removed}，变化 ${preview.changes.changed}${reportMappingChanges(preview.changes)}\n差异明细（每类最多50条）：${JSON.stringify(preview.change_details)}\n排图保持原样；切换后请重新预览输出。`;
    $('switch-dialog').showModal();
  }finally{S.working=false;busy(false);render();}
});
$('switch-apply').onclick=guarded(async()=>{
  const session=S.session,preview=switchPreview,dialog=$('switch-dialog');
  if(!session||!preview||S.working||!$('busy').hidden||!dialog.open)return;
  if(preview.session_id!==session.session_id||preview.revision!==session.revision||S.dirty!==S.saved)
    throw Error('排图已变化，请返回后重新预览报告切换。');
  S.working=true;render();busy(true,'正在切换商品报告…');
  try{
    const state=await api('/api/catalog-switch/apply',preview);
    const current=()=>S.session===session&&state.session_id===session.session_id;
    if(!current())return;
    await syncCatalog(state,current);
    if(!current())return;
    setSession(state);switchPreview=null;dialog.close();
    notice('本任务已切换商品数据，图片位置保持不变。');
  }finally{S.working=false;busy(false);render();}
});
async function inspectOutput(){
  const session=S.session,job=S.job;
  if(!session||!job||job.session_id!==session.session_id||S.working||packInspecting||!$('busy').hidden||$('pack-dialog').open)return;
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
  }finally{packInspecting=false;busy(false);}
}
$('pack-apply').onclick=guarded(async()=>{
  const reviewed=packPreview,dialog=$('pack-dialog');
  if(!reviewed||S.working||!dialog.open)return;
  const cancel=dialog.querySelector('[data-close]');
  const {session,job,preview}=reviewed;
  const current=()=>S.session===session&&S.job?.session_id===session.session_id&&S.job.task_id===job.task_id&&outputVersion(S.job)===outputVersion(job);
  if(!current())throw Error('当前草稿或批次已变化，请重新检查成品。');
  S.working=true;
  $('pack-apply').disabled=true;
  render();
  try{
    await flush();
    if(!current()||!dialog.open)return;
    cancel.disabled=true;
    const task=await api('/api/output/package',{preview_id:preview.preview_id});
    if(!current())return;
    if(task.session_id!==session.session_id||task.task_id!==job.task_id)throw Error('提交的批次与当前草稿不一致');
    packPreview=null;
    dialog.close();
    await pollJob(task.task_id,session);
  }finally{
    cancel.disabled=false;
    $('pack-apply').disabled=false;
    S.working=false;
    render();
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
